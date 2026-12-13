import json
import logging
import math
import os
import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QFont, QKeySequence, QPalette, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)
from rdkit import Chem
from rdkit.Chem import rdMolTransforms

from . import (
    PLUGIN_NAME,
    PLUGIN_VERSION,
    SETTINGS_FILE,
    cluster_link,
    oniom,
    orca_blocks,
)
from .constants import (
    BASIS_MODE_BARE,
    BASIS_MODE_CUSTOM,
    BASIS_MODE_DEFAULT,
    BASIS_MODES,
    BASIS_MODES_ATOM,
    BASIS_MODES_GHOST,
    GHOST_BARE_BASIS,
    LEGACY_BASIS_MODES,
    ORCA_VERSIONS,
)
from .highlighter import OrcaSyntaxHighlighter
from .input_loading import InputLoadingMixin, coordinates_for_route, write_input
from .keyword_builder import OrcaKeywordBuilderDialog
from .oniom_dialog import OniomLayerDialog
from .wheel_guard import install_wheel_guard

# Degrees from 0/180 within which a Z-matrix reference angle is treated as
# collinear. Below that the three atoms defining the dihedral's plane are on a
# line, so the dihedral carries no information.
_ZM_LINEAR_TOL_DEG = 8.0

# What the Job Manager plugin's relay feature looks for and replaces with a
# resolved filename at submit time -- see that plugin's structure_relay.py.
# Editable and saveable per-user because the extension has to match whatever
# the source job actually wrote, which this plugin has no way to know.
DEFAULT_RELAY_TAG = "[prevfile:.xyz]"


def _zm_well_conditioned(angle_deg: float) -> bool:
    """True when *angle_deg* defines a usable Z-matrix reference plane."""
    return _ZM_LINEAR_TOL_DEG < angle_deg < 180.0 - _ZM_LINEAR_TOL_DEG


def _is_ghost_symbol(symbol: str) -> bool:
    """El: (ORCA ghost), Bq / El-Bq (Gaussian) and DA carry no electrons."""
    s = symbol.strip().upper()
    return s.endswith(":") or s == "BQ" or s.endswith("-BQ") or s == "DA"


def _electron_count(mol, charge: int) -> int:
    """Electrons of the neutral-minus-charge system, ghosts excluded.

    XYZ Editor stores an "H:" ghost as a hydrogen carrying custom_symbol, so
    summing atomic numbers would count a proton per ghost and flip the
    parity check for every counterpoise or NICS input.
    """
    protons = 0
    for atom in mol.GetAtoms():
        if atom.HasProp("custom_symbol") and _is_ghost_symbol(
            atom.GetProp("custom_symbol")
        ):
            continue
        protons += atom.GetAtomicNum()
    return protons - charge


def _index_runs(sorted_indices):
    """Coalesce sorted indices into (start, end) runs."""
    runs = []
    for idx in sorted_indices:
        if runs and idx == runs[-1][1] + 1:
            runs[-1][1] = idx
        else:
            runs.append([idx, idx])
    return [(start, end) for start, end in runs]


def _charge_signature(mol):
    """What calc_initial_charge_mult reads; a change means recompute."""
    return tuple(
        (
            a.GetAtomicNum(),
            a.GetFormalCharge(),
            a.GetNumRadicalElectrons(),
            a.GetProp("custom_symbol") if a.HasProp("custom_symbol") else "",
        )
        for a in mol.GetAtoms()
    )


_GHOST_TOOLTIP = (
    "Default: the basis the route line gives this element.\n"
    "Bare: " + GHOST_BARE_BASIS + "\n"
    "Custom: appended to the coordinate line as typed."
)

_ATOM_TOOLTIP = (
    "Default: the basis the route line gives this element.\n"
    "Custom: appended to the coordinate line as typed, e.g.\n"
    '  NewGTO "def2-TZVP" end'
)


class OrcaSetupDialogPro(QDialog, InputLoadingMixin):
    INPUT_KIND = "orca"
    """
    ORCA Input Generator Pro
    """

    def __init__(
        self,
        parent=None,
        mol=None,
        filename=None,
        persistent_settings=None,
        mark_modified=None,
        get_molecule=None,
        display_molecule=None,
    ):
        QDialog.__init__(self, parent)
        self.main_window = parent
        self.oniom_qm_atoms = set()
        self.oniom_layer_dialog = None
        self._layer_colors_on = False
        self._colored_atoms = set()
        self.setWindowTitle(f"{PLUGIN_NAME} v{PLUGIN_VERSION}")
        self.resize(1100, 800)
        self.setWindowFlags(self.windowFlags() | Qt.WindowType.WindowMinMaxButtonsHint)
        self.setSizeGripEnabled(True)
        self.mol = mol
        self.filename = filename
        self.persistent_settings = persistent_settings
        self.mark_modified = mark_modified
        self.get_molecule = get_molecule
        self.display_molecule = display_molecule
        saved_text = (persistent_settings or {}).get("input_text")
        saved_charge_mult = (persistent_settings or {}).get("generated_charge_mult")
        self._text_override = False
        self.current_inp_file = None  # path of the .inp file last saved/opened
        self._saved_inp_content = None  # content at last save (for dirty detection)
        self._current_content = ""  # cached output of the most recent generate
        self.ui_ready = False
        self.setup_ui()
        ctrl_s = QShortcut(QKeySequence.StandardKey.Save, self)
        ctrl_s.activated.connect(self._on_ctrl_s)
        self.load_presets_from_file()
        self.load_persistent_settings()
        self.calc_initial_charge_mult()
        self._restore_generated_charge_mult(saved_charge_mult)
        self.ui_ready = True
        if isinstance(saved_text, str):
            self.restore_input_text(saved_text, restore_structure=False)
        else:
            self.update_preview()

    def setup_ui(self):
        main_layout = QVBoxLayout()
        file_actions = QHBoxLayout()
        file_actions.addStretch()
        self.load_btn = QPushButton("Load Input File...")
        self.load_btn.clicked.connect(self.load_input_file)
        file_actions.addWidget(self.load_btn)
        main_layout.addLayout(file_actions)

        # --- Horizontal Split Layer ---
        content_layout = QHBoxLayout()

        # --- Right Side: Settings (Scrollable) ---
        scroll_area = QScrollArea()
        scroll_area.setWidgetResizable(True)
        scroll_area.setFrameShape(QScrollArea.Shape.NoFrame)

        settings_container = QWidget()
        self.input_settings_widget = settings_container
        settings_layout = QVBoxLayout(settings_container)

        # --- 0. Preset Management ---
        preset_group = QGroupBox("Preset Management")
        preset_layout = QHBoxLayout()
        self.preset_combo = QComboBox()
        self.preset_combo.currentIndexChanged.connect(self.apply_selected_preset)
        preset_layout.addWidget(QLabel("Preset:"))
        preset_layout.addWidget(self.preset_combo, 1)
        self.btn_save_preset = QPushButton("Save New...")
        self.btn_save_preset.clicked.connect(self.save_preset_dialog)
        preset_layout.addWidget(self.btn_save_preset)
        self.btn_del_preset = QPushButton("Delete")
        self.btn_del_preset.clicked.connect(self.delete_preset)
        preset_layout.addWidget(self.btn_del_preset)
        preset_group.setLayout(preset_layout)
        settings_layout.addWidget(preset_group)

        # --- 0.5 Comment Section ---
        comment_group = QGroupBox("Comment (#)")
        comment_layout = QVBoxLayout()
        self.comment_edit = QLineEdit(
            "Generated by MoleditPy ORCA Input Generator Pro Plugin"
        )
        self.comment_edit.textChanged.connect(self.update_preview)
        comment_layout.addWidget(self.comment_edit)
        comment_group.setLayout(comment_layout)
        settings_layout.addWidget(comment_group)

        # --- 1. Resource Configuration ---
        res_group = QGroupBox("Resources (%pal, %maxcore)")
        res_layout = QFormLayout()
        res_h1 = QHBoxLayout()
        self.nproc_spin = QSpinBox()
        self.nproc_spin.setRange(1, 128)
        self.nproc_spin.setValue(4)
        self.nproc_spin.valueChanged.connect(self.update_preview)
        btn_auto_proc = QPushButton("Auto")
        btn_auto_proc.setFixedWidth(50)
        btn_auto_proc.clicked.connect(self.auto_detect_nproc)
        res_h1.addWidget(self.nproc_spin)
        res_h1.addWidget(btn_auto_proc)
        res_layout.addRow("Processors:", res_h1)

        res_h2 = QHBoxLayout()
        self.mem_spin = QSpinBox()
        self.mem_spin.setRange(100, 999999)
        self.mem_spin.setValue(2000)
        self.mem_spin.setSuffix(" MB")
        self.mem_spin.valueChanged.connect(self.update_preview)
        btn_auto_mem = QPushButton("Auto")
        btn_auto_mem.setFixedWidth(50)
        btn_auto_mem.clicked.connect(self.auto_detect_mem)
        res_h2.addWidget(self.mem_spin)
        res_h2.addWidget(btn_auto_mem)
        res_layout.addRow("MaxCore:", res_h2)
        res_group.setLayout(res_layout)
        settings_layout.addWidget(res_group)

        # --- 2. Simple Input Line ---
        kw_group = QGroupBox("Simple Input Line (!)")
        kw_layout = QVBoxLayout()
        kw_h_layout = QHBoxLayout()
        self.keywords_edit = QTextEdit("! B3LYP def2-SVP RIJCOSX Def2/J Opt Freq")
        self.keywords_edit.setFixedHeight(70)
        self.keywords_edit.textChanged.connect(self.update_preview)
        self.kw_highlighter = OrcaSyntaxHighlighter(self.keywords_edit.document())
        self.btn_route = QPushButton("Builder...")
        self.btn_route.clicked.connect(self.open_keyword_builder)
        kw_h_layout.addWidget(self.keywords_edit)
        kw_h_layout.addWidget(self.btn_route)
        kw_layout.addWidget(QLabel("Keywords:"))
        kw_layout.addLayout(kw_h_layout)
        kw_group.setLayout(kw_layout)
        settings_layout.addWidget(kw_group)

        # --- 3. Molecular State ---
        mol_group = QGroupBox("Molecular Specification")
        mol_layout = QHBoxLayout()
        self.charge_spin = QSpinBox()
        self.charge_spin.setRange(-10, 10)
        self.charge_spin.valueChanged.connect(self.validate_charge_mult)
        self.mult_spin = QSpinBox()
        self.mult_spin.setRange(1, 10)
        self.mult_spin.valueChanged.connect(self.validate_charge_mult)
        mol_layout.addWidget(QLabel("Charge:"))
        mol_layout.addWidget(self.charge_spin)
        mol_layout.addWidget(QLabel("Mult:"))
        mol_layout.addWidget(self.mult_spin)
        self.default_palette = self.charge_spin.palette()
        mol_group.setLayout(mol_layout)
        settings_layout.addWidget(mol_group)

        # --- 3a. ONIOM (QM/QM2) ---
        oniom_group = QGroupBox("ONIOM (QM/QM2)")
        oniom_layout = QVBoxLayout()
        self.oniom_enable = QCheckBox(
            "Two-layer ONIOM: QM region at the level above, rest at QM2"
        )
        self.oniom_enable.setToolTip(
            "ORCA's subtractive QM/QM2 scheme. The QM2 keyword goes on the "
            "simple-input line and the QM region is listed in a %qmmm block. "
            "Charge/Mult above then describe the QM region; the whole-system "
            "values are written as Charge_Total / Mult_Total."
        )
        self.oniom_enable.toggled.connect(self._on_oniom_enable_toggled)
        self.oniom_enable.toggled.connect(self._sync_oniom_ui)
        self.oniom_enable.toggled.connect(self.update_preview)
        oniom_layout.addWidget(self.oniom_enable)

        self.oniom_container = QWidget()
        oniom_inner = QVBoxLayout(self.oniom_container)
        oniom_inner.setContentsMargins(0, 4, 0, 0)

        qm2_form = QFormLayout()
        self.oniom_qm2_combo = QComboBox()
        self.oniom_qm2_combo.addItems(
            list(oniom.BUILTIN_QM2_KEYWORDS) + [oniom.CUSTOM_QM2_KEYWORD]
        )
        self.oniom_qm2_combo.currentTextChanged.connect(self._sync_oniom_ui)
        self.oniom_qm2_combo.currentTextChanged.connect(self.update_preview)
        qm2_form.addRow("QM2 method:", self.oniom_qm2_combo)
        self.oniom_custom_edit = QLineEdit()
        self.oniom_custom_edit.setPlaceholderText(
            'Custom QM2 method, e.g. PBE D3BJ'
        )
        self.oniom_custom_edit.textChanged.connect(self.update_preview)
        self.oniom_custom_row = QWidget()
        custom_row_layout = QHBoxLayout(self.oniom_custom_row)
        custom_row_layout.setContentsMargins(0, 0, 0, 0)
        custom_row_layout.addWidget(self.oniom_custom_edit)
        qm2_form.addRow("QM2CUSTOMMETHOD:", self.oniom_custom_row)
        self.oniom_custom_basis_edit = QLineEdit()
        self.oniom_custom_basis_edit.setPlaceholderText(
            "Custom QM2 basis, e.g. def2-SVP def2/J"
        )
        self.oniom_custom_basis_edit.setToolTip(
            "Written as QM2CUSTOMBASIS. The ORCA manual gives the method and "
            "the basis set (with its auxiliary basis) separately."
        )
        self.oniom_custom_basis_edit.textChanged.connect(self.update_preview)
        self.oniom_custom_basis_row = QWidget()
        basis_row_layout = QHBoxLayout(self.oniom_custom_basis_row)
        basis_row_layout.setContentsMargins(0, 0, 0, 0)
        basis_row_layout.addWidget(self.oniom_custom_basis_edit)
        qm2_form.addRow("QM2CUSTOMBASIS:", self.oniom_custom_basis_row)
        self._oniom_custom_labels = [
            qm2_form.labelForField(self.oniom_custom_row),
            qm2_form.labelForField(self.oniom_custom_basis_row),
        ]
        oniom_inner.addLayout(qm2_form)

        total_form = QFormLayout()
        total_row = QHBoxLayout()
        self.oniom_total_charge_spin = QSpinBox()
        self.oniom_total_charge_spin.setRange(-10, 10)
        self.oniom_total_charge_spin.valueChanged.connect(self.update_preview)
        self.oniom_total_mult_spin = QSpinBox()
        self.oniom_total_mult_spin.setRange(1, 10)
        self.oniom_total_mult_spin.setValue(1)
        self.oniom_total_mult_spin.valueChanged.connect(self.update_preview)
        total_row.addWidget(QLabel("Charge:"))
        total_row.addWidget(self.oniom_total_charge_spin)
        total_row.addWidget(QLabel("Mult:"))
        total_row.addWidget(self.oniom_total_mult_spin)
        total_form.addRow("Whole system (Total):", total_row)
        oniom_inner.addLayout(total_form)

        pick_row = QHBoxLayout()
        self.oniom_assign_btn = QPushButton("Assign QM Region...")
        self.oniom_assign_btn.setToolTip(
            "Open a dialog for picking the QM region (the high level) in the "
            "3D view. Picking is active only while it is open."
        )
        self.oniom_assign_btn.clicked.connect(self.open_oniom_layer_dialog)
        pick_row.addWidget(self.oniom_assign_btn)
        self.oniom_clear_btn = QPushButton("Clear")
        self.oniom_clear_btn.setToolTip("Return every atom to QM2.")
        self.oniom_clear_btn.clicked.connect(self._clear_oniom_selection)
        pick_row.addWidget(self.oniom_clear_btn)
        pick_row.addSpacing(12)
        self.oniom_color_btn = QPushButton("Color by Layer")
        self.oniom_color_btn.setToolTip(
            "Color the atoms in the 3D view: QM region red, QM2 blue. The "
            "colors follow later picks until Reset."
        )
        self.oniom_color_btn.clicked.connect(self.oniom_color_layers)
        pick_row.addWidget(self.oniom_color_btn)
        self.oniom_reset_colors_btn = QPushButton("Reset Colors")
        self.oniom_reset_colors_btn.setToolTip(
            "Remove the layer colors from the 3D view."
        )
        self.oniom_reset_colors_btn.clicked.connect(self.oniom_reset_colors)
        pick_row.addWidget(self.oniom_reset_colors_btn)
        pick_row.addStretch()
        oniom_inner.addLayout(pick_row)
        region_note = QLabel(
            "You pick the QM region (high level, written to QMATOMS), not "
            "the MM/QM2 side: every atom you do not pick is computed at QM2."
        )
        region_note.setWordWrap(True)
        oniom_inner.addWidget(region_note)

        self.oniom_atoms_edit = QLineEdit()
        self.oniom_atoms_edit.setPlaceholderText(
            "QM atom indices (0-based, as in QMATOMS), e.g. 0-3, 6, 12-15"
        )
        self.oniom_atoms_edit.textChanged.connect(self._on_oniom_atoms_edited)
        oniom_inner.addWidget(self.oniom_atoms_edit)
        self.oniom_summary_label = QLabel("No QM atoms selected; all atoms are QM2.")
        self.oniom_summary_label.setWordWrap(True)
        oniom_inner.addWidget(self.oniom_summary_label)
        oniom_note = QLabel(
            "Note: ONIOM frequencies need NumFreq; there is no analytic Hessian."
        )
        oniom_note.setWordWrap(True)
        oniom_note.setStyleSheet("color: #B45309; font-size: 11px;")
        oniom_inner.addWidget(oniom_note)

        self.oniom_container.setVisible(False)
        oniom_layout.addWidget(self.oniom_container)
        oniom_group.setLayout(oniom_layout)
        # Added to the layout further down, just above Second Job.
        self.oniom_group = oniom_group

        # --- 3b. Coordinate Format ---
        coord_group = QGroupBox("Coordinate Format")
        coord_vbox = QVBoxLayout()
        self.coord_format_combo = QComboBox()
        self.coord_format_combo.addItems(
            [
                "Cartesian (XYZ)",
                "XYZ File (xyzfile)",
                "None (no coordinates)",
                "Internal (* int)",
                "Internal (* gzmt)",
            ]
        )
        self.coord_format_combo.currentIndexChanged.connect(
            self._on_coord_format_changed
        )
        coord_vbox.addWidget(self.coord_format_combo)

        # XYZ file name field (visible only for "XYZ File" mode)
        xyzfile_row = QHBoxLayout()
        xyzfile_row.addWidget(QLabel("XYZ file:"))
        self.xyzfile_name_edit = QLineEdit()
        self.xyzfile_name_edit.setPlaceholderText("molecule.xyz")
        self.xyzfile_name_edit.textChanged.connect(self.update_preview)
        xyzfile_row.addWidget(self.xyzfile_name_edit)
        self.xyzfile_row_widget = QWidget()
        self.xyzfile_row_widget.setLayout(xyzfile_row)
        self.xyzfile_row_widget.setVisible(False)
        coord_vbox.addWidget(self.xyzfile_row_widget)

        # Job Manager relay tag: fills the XYZ file field above with a tag
        # the Job Manager plugin resolves to a filename at submit time, once
        # the source job you pick there has produced it, instead of a
        # literal name typed here that has to be guessed correct in advance.
        relay_outer = QVBoxLayout()
        self.relay_tag_cb = QCheckBox("Use Job Manager relay tag")
        self.relay_tag_cb.setToolTip(
            "This is a Job Manager plugin tag. Fill the XYZ file field "
            "above with it instead of a literal filename -- Job Manager "
            "replaces it with the resolved filename when this input is "
            "submitted through that plugin; pick the source job there, not "
            "here."
        )
        self.relay_tag_cb.toggled.connect(self._on_relay_tag_toggled)
        relay_outer.addWidget(self.relay_tag_cb)

        relay_settings_row = QHBoxLayout()
        self.relay_tag_edit = QLineEdit(DEFAULT_RELAY_TAG)
        self.relay_tag_edit.setToolTip(
            "This is a Job Manager plugin tag. The extension has to match "
            "whatever the source job actually writes -- this plugin has no "
            "way to know that."
        )
        self.relay_tag_edit.textChanged.connect(self._on_relay_tag_text_changed)
        relay_settings_row.addWidget(self.relay_tag_edit, 1)
        self.relay_tag_save_btn = QPushButton("Save as Default")
        self.relay_tag_save_btn.setToolTip(
            "Remember this Job Manager plugin tag for new documents."
        )
        self.relay_tag_save_btn.clicked.connect(self._save_relay_tag_default)
        relay_settings_row.addWidget(self.relay_tag_save_btn)
        self.relay_tag_settings_widget = QWidget()
        self.relay_tag_settings_widget.setLayout(relay_settings_row)
        self.relay_tag_settings_widget.setVisible(False)
        relay_outer.addWidget(self.relay_tag_settings_widget)

        self.relay_tag_row_widget = QWidget()
        self.relay_tag_row_widget.setLayout(relay_outer)
        self.relay_tag_row_widget.setVisible(False)
        coord_vbox.addWidget(self.relay_tag_row_widget)

        coord_group.setLayout(coord_vbox)
        settings_layout.addWidget(coord_group)

        # --- 4. Advanced/Blocks ---
        adv_group = QGroupBox("Advanced Blocks")
        adv_layout = QVBoxLayout()
        blk_h_layout = QHBoxLayout()
        self.block_combo = QComboBox()
        self.block_combo.addItems(
            [
                "Select Block to Insert...",
                "%output (Basis/MOs)",
                "%eprnmr (NMR/J-coupling)",
                "%scf ... end",
                "%geom ... end",
                "%elprop ... end",
                "%plots ... end",
                "%tddft ... end",
                "%cis ... end",
                "%rocis ... end",
                "%mrci ... end",
                "%casscf ... end",
                "%mdci ... end",
                "%neb ... end",
                "%md ... end",
                "%compound ... EndRun",
                "%basis ... end",
                "%cpcm ... end",
                "%rel ... end",
                "%mp2 ... end",
                "DFT Grid (DefGrid2)",
                "%frag (BSSE/Counterpoise)",
                "%freq ... end",
                "%loc ... end",
                "%esd ... end",
            ]
        )
        blk_h_layout.addWidget(self.block_combo, 1)
        self.btn_insert_block = QPushButton("Insert")
        self.btn_insert_block.clicked.connect(self.insert_block_template)
        blk_h_layout.addWidget(self.btn_insert_block)
        adv_layout.addLayout(blk_h_layout)
        self.adv_tabs = QTabWidget()
        self.adv_tabs.setFixedHeight(120)
        self.adv_edit = QTextEdit()
        self.adv_edit.textChanged.connect(self.update_preview)
        self.adv_tabs.addTab(self.adv_edit, "Pre-Coord")
        self.post_adv_edit = QTextEdit()
        self.post_adv_edit.textChanged.connect(self.update_preview)
        self.adv_tabs.addTab(self.post_adv_edit, "Post-Coord")
        adv_layout.addWidget(self.adv_tabs)
        adv_group.setLayout(adv_layout)
        settings_layout.addWidget(adv_group)

        self._build_basis_group()
        settings_layout.addWidget(self.basis_group)

        # --- 5. Second Job ($new_job) ---
        sj_group = QGroupBox("Second Job  ($new_job)")
        sj_outer = QVBoxLayout()

        self.second_job_enable = QCheckBox(
            "Enable Second Job  (appends $new_job to input)"
        )
        self.second_job_enable.toggled.connect(self._update_second_job_ui)
        self.second_job_enable.toggled.connect(self.update_preview)
        sj_outer.addWidget(self.second_job_enable)

        self.second_job_container = QWidget()
        sj_inner = QVBoxLayout(self.second_job_container)
        sj_inner.setContentsMargins(0, 4, 0, 0)

        # Resources for Job 2 — %pal nprocs inherits from Job 1 (MPI is fixed at launch)
        sj_res_group = QGroupBox("%maxcore for Job 2")
        sj_res_form = QFormLayout()
        sj_res_note = QLabel(
            "Processors: inherited from Job 1  (MPI is fixed at launch — $new_job cannot change nprocs)\n"
            "Note: $new_job is deprecated in ORCA 6; consider %Compound for new workflows."
        )
        sj_res_note.setWordWrap(True)
        sj_res_note.setStyleSheet("color: #B45309; font-size: 11px;")
        sj_res_form.addRow(sj_res_note)
        sj_h2 = QHBoxLayout()
        self.second_job_mem_spin = QSpinBox()
        self.second_job_mem_spin.setRange(100, 999999)
        self.second_job_mem_spin.setValue(2000)
        self.second_job_mem_spin.setSuffix(" MB")
        self.second_job_mem_spin.valueChanged.connect(self.update_preview)
        sj_h2.addWidget(self.second_job_mem_spin)
        sj_res_form.addRow("MaxCore:", sj_h2)
        sj_res_group.setLayout(sj_res_form)
        sj_inner.addWidget(sj_res_group)

        # Keywords for Job 2
        sj_kw_group = QGroupBox("Simple Input Line (!)")
        sj_kw_layout = QVBoxLayout()
        self.second_job_keywords = QTextEdit()
        self.second_job_keywords.setPlainText("! DLPNO-CCSD(T) def2-TZVP TightSCF")
        self.second_job_keywords.setFixedHeight(60)
        self.second_job_keywords.textChanged.connect(self.update_preview)
        sj_kw_layout.addWidget(self.second_job_keywords)
        sj_kw_group.setLayout(sj_kw_layout)
        sj_inner.addWidget(sj_kw_group)

        # Coordinate source for Job 2
        sj_coord_group = QGroupBox("Coordinates")
        sj_coord_form = QFormLayout()
        self.second_job_coord_src = QComboBox()
        self.second_job_coord_src.addItems(
            [
                "xyzfile  (optimized geometry from Job 1)",
                "Copy Job 1 coordinates  (same geometry)",
            ]
        )
        self.second_job_coord_src.currentIndexChanged.connect(
            self._update_second_job_ui
        )
        self.second_job_coord_src.currentIndexChanged.connect(self.update_preview)
        sj_coord_form.addRow("Source:", self.second_job_coord_src)
        sj_xyz_row = QHBoxLayout()
        self.second_job_xyz_name = QLineEdit()
        self.second_job_xyz_name.setPlaceholderText(
            "e.g.  myjob.xyz   (ORCA .xyz output from Job 1)"
        )
        self.second_job_xyz_name.textChanged.connect(self.update_preview)
        sj_xyz_row.addWidget(self.second_job_xyz_name)
        self.second_job_xyz_auto = QPushButton("Auto")
        self.second_job_xyz_auto.setFixedWidth(50)
        self.second_job_xyz_auto.setToolTip("Derive filename from source molecule path")
        self.second_job_xyz_auto.clicked.connect(self._auto_fill_second_job_xyz)
        sj_xyz_row.addWidget(self.second_job_xyz_auto)
        sj_coord_form.addRow("XYZ file:", sj_xyz_row)
        sj_coord_group.setLayout(sj_coord_form)
        sj_inner.addWidget(sj_coord_group)

        # Optional % blocks for Job 2
        sj_adv_group = QGroupBox("% Blocks  (optional)")
        sj_adv_layout = QVBoxLayout()
        self.second_job_adv = QTextEdit()
        self.second_job_adv.setFixedHeight(80)
        self.second_job_adv.setPlaceholderText(
            "Optional % blocks for Job 2 only\ne.g.  %geom MaxIter 500 end"
        )
        self.second_job_adv.textChanged.connect(self.update_preview)
        sj_adv_layout.addWidget(self.second_job_adv)
        sj_adv_group.setLayout(sj_adv_layout)
        sj_inner.addWidget(sj_adv_group)

        self.second_job_container.setVisible(False)
        sj_outer.addWidget(self.second_job_container)
        sj_group.setLayout(sj_outer)
        settings_layout.addWidget(self.oniom_group)
        settings_layout.addWidget(sj_group)

        settings_layout.addStretch()
        scroll_area.setWidget(settings_container)
        install_wheel_guard(settings_container)
        content_layout.addWidget(scroll_area, 3)  # Left side settings

        # --- Right Side: Preview ---
        preview_group = QGroupBox("Input Preview")
        preview_layout = QVBoxLayout()
        self.preview_text = QTextEdit()
        self.preview_text.textChanged.connect(self._input_text_edited)
        self.preview_text.setReadOnly(False)
        self.preview_text.setFont(QFont("Courier New", 10))
        self.preview_text.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self.highlighter = OrcaSyntaxHighlighter(self.preview_text.document())
        preview_layout.addWidget(self.preview_text)
        self.input_notice = QLabel(
            "Full input text is authoritative. Edit Preview directly; Reset/Refresh regenerates from settings."
        )
        self.input_notice.setWordWrap(True)
        self.input_notice.hide()
        preview_layout.addWidget(self.input_notice)
        recover_btn = QPushButton("Recover Conditions from Text")
        recover_btn.clicked.connect(self.recover_input_conditions)
        preview_layout.addWidget(recover_btn)
        btn_refresh = QPushButton("Reset/Refresh Preview")
        btn_refresh.clicked.connect(self.refresh_input_preview)
        preview_layout.addWidget(btn_refresh)
        preview_group.setLayout(preview_layout)
        content_layout.addWidget(preview_group, 4)  # Right side preview

        main_layout.addLayout(content_layout)

        # --- Bottom Options ---
        cb_layout = QHBoxLayout()
        cb_layout.addStretch()
        self.auto_suffix_cb = QCheckBox("Auto Suffix")
        self.auto_suffix_cb.setChecked(True)
        self.auto_suffix_cb.stateChanged.connect(self.update_preview)
        self.auto_suffix_cb.stateChanged.connect(self.save_global_settings)
        cb_layout.addWidget(self.auto_suffix_cb)
        main_layout.addLayout(cb_layout)

        # --- Bottom Buttons ---
        btn_layout = QHBoxLayout()
        self.btn_close = QPushButton("Close")
        self.btn_close.clicked.connect(self.reject)
        self.btn_close.setStyleSheet("padding: 8px; font-size: 14px;")
        self.btn_close.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )

        self.save_btn = QPushButton("Save ORCA Input File...")
        self.save_btn.clicked.connect(self.save_file)
        self.save_btn.setStyleSheet("font-weight: bold; padding: 8px; font-size: 14px;")
        self.save_btn.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )

        self.submit_btn = QPushButton("Submit to Cluster...")
        self.submit_btn.clicked.connect(self.submit_to_cluster)
        self.submit_btn.setStyleSheet("padding: 8px; font-size: 14px;")
        self.submit_btn.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.submit_btn.setToolTip(
            "Save the input and hand it to the Job Manager plugin, which uploads "
            "and submits it to a remote cluster."
        )
        # Only meaningful with Job Manager installed; otherwise it is not shown.
        self.submit_btn.setVisible(cluster_link.is_available(self.parent()))

        btn_layout.addWidget(self.btn_close)
        btn_layout.addWidget(self.submit_btn)
        btn_layout.addWidget(self.save_btn)

        main_layout.addLayout(btn_layout)

        self.setLayout(main_layout)
        self.update_preview()

    # ------------------------------------------------------------------
    # Second Job (multi-job / $new_job) helpers
    # ------------------------------------------------------------------

    def _update_second_job_ui(self):
        """Toggle visibility / enabled state of Job 2 controls."""
        enabled = self.second_job_enable.isChecked()
        self.second_job_container.setVisible(enabled)
        if enabled:
            use_xyz = "xyzfile" in self.second_job_coord_src.currentText()
            self.second_job_xyz_name.setEnabled(use_xyz)
            self.second_job_xyz_auto.setEnabled(use_xyz)

    def _job1_basename(self):
        """Basename ORCA gives Job 1's outputs: that of the .inp file.

        ORCA writes the optimized geometry to <input base>.xyz. The molecule's
        own file name is the wrong source: with Auto Suffix the input is
        mol-opt.inp, and a mol.xyz next to it is the *starting* geometry.
        """
        if self.current_inp_file:
            return os.path.splitext(os.path.basename(self.current_inp_file))[0]
        saved_base = (getattr(self, "persistent_settings", None) or {}).get(
            "job1_basename"
        )
        if isinstance(saved_base, str) and saved_base:
            return saved_base
        return self._default_inp_basename()

    # ------------------------------------------------------------------
    # ONIOM (QM/QM2)
    # ------------------------------------------------------------------

    def _on_oniom_enable_toggled(self, checked):
        """Seed the whole-system charge/mult from the main spins the first
        time ONIOM is switched on: those spins hold the auto-detected
        values for the whole molecule, which with ONIOM become
        Charge_Total / Mult_Total while the main spins describe the QM
        region."""
        if not checked or getattr(self, "_oniom_totals_seeded", False):
            return
        if getattr(self, "_restoring_oniom", False):
            return
        self._oniom_totals_seeded = True
        self.oniom_total_charge_spin.setValue(self.charge_spin.value())
        self.oniom_total_mult_spin.setValue(self.mult_spin.value())

    def _sync_oniom_ui(self):
        enabled = self.oniom_enable.isChecked()
        self.oniom_container.setVisible(enabled)
        custom = self.oniom_qm2_combo.currentText() == oniom.CUSTOM_QM2_KEYWORD
        self.oniom_custom_row.setVisible(custom)
        self.oniom_custom_basis_row.setVisible(custom)
        for label in getattr(self, "_oniom_custom_labels", []):
            if label is not None:
                label.setVisible(custom)
        if not enabled:
            self._close_oniom_layer_dialog()
        self._refresh_oniom_display()

    def _oniom_three_layer(self):
        """ORCA's QM/QM2 has two layers; the layer dialog asks this."""
        return False

    def _plugin_context(self):
        import sys

        return getattr(sys.modules.get(__package__), "_context", None)

    def open_oniom_layer_dialog(self):
        """Open (or raise) the non-modal QM-region picking dialog."""
        self._resolve_live_mol()
        builder = getattr(self, "builder_dialog", None)
        if builder is not None and getattr(builder, "picking_enabled", False):
            # One picker per 3D view: the builder's constraint picking
            # would act on the same clicks.
            builder.disable_picking()
        if self.oniom_layer_dialog is None:
            self.oniom_layer_dialog = OniomLayerDialog(self, self.main_window)
        self.oniom_layer_dialog.show()
        self.oniom_layer_dialog.raise_()
        self.oniom_layer_dialog.activateWindow()
        return self.oniom_layer_dialog

    def _close_oniom_layer_dialog(self):
        dialog = getattr(self, "oniom_layer_dialog", None)
        if dialog is not None:
            dialog.close()

    def oniom_layer_labels(self):
        return [(idx, "QM") for idx in sorted(self._oniom_atoms_in_range())]

    LAYER_COLORS = {"H": "#E5484D", "L": "#4C8DF6"}

    def _apply_atom_colors(self, colors):
        if not colors:
            return
        context = self._plugin_context()
        set_colors = getattr(context, "set_atom_colors", None)
        try:
            if set_colors is not None:
                set_colors(colors)
                return
            v3d = getattr(self.main_window, "view_3d_manager", None)
            if v3d is not None:
                v3d.update_atom_color_overrides(colors)
                if getattr(v3d, "plotter", None) is not None:
                    v3d.plotter.render()
        except Exception as exc:
            logging.warning("ONIOM layer colors failed: %s", exc)

    def oniom_color_layers(self):
        """Color every atom QM or QM2 and keep doing so as picks change."""
        mol = self._resolve_live_mol()
        if mol is None:
            return
        colors = {
            idx: self.LAYER_COLORS["H" if idx in self.oniom_qm_atoms else "L"]
            for idx in range(mol.GetNumAtoms())
        }
        self._layer_colors_on = True
        self._colored_atoms = set(colors)
        self._apply_atom_colors(colors)

    def oniom_reset_colors(self):
        """Remove the layer colors (only the overrides this panel set)."""
        self._layer_colors_on = False
        colored, self._colored_atoms = self._colored_atoms, set()
        if colored:
            self._apply_atom_colors({idx: None for idx in colored})

    def _oniom_atoms_in_range(self):
        """QM atoms that exist in the current molecule (indices typed by
        hand, or kept from an edit that removed atoms, may not)."""
        mol = self._resolve_live_mol()
        if mol is None:
            return set()
        n = mol.GetNumAtoms()
        return {i for i in self.oniom_qm_atoms if 0 <= i < n}

    def _oniom_active(self):
        return (
            getattr(self, "oniom_enable", None) is not None
            and self.oniom_enable.isChecked()
            and bool(self._oniom_atoms_in_range())
        )

    def _refresh_oniom_display(self):
        from PySide6.QtCore import QSignalBlocker

        atoms = sorted(self.oniom_qm_atoms)
        text = ", ".join(
            f"{start}-{end}" if start != end else str(start)
            for start, end in _index_runs(atoms)
        )
        if not self.oniom_atoms_edit.hasFocus():
            blocker = QSignalBlocker(self.oniom_atoms_edit)
            self.oniom_atoms_edit.setText(text)
            del blocker
        mol = self._resolve_live_mol()
        total = mol.GetNumAtoms() if mol is not None else 0
        valid = sorted(self._oniom_atoms_in_range())
        self._after_oniom_change()
        if not atoms:
            self.oniom_summary_label.setText(
                "No QM atoms selected; ONIOM is not written until the QM "
                "region has at least one atom."
            )
            self._refresh_layer_dialog()
            return
        summary = f"QM region: {len(valid)} of {total} atoms."
        dropped = len(atoms) - len(valid)
        if dropped:
            summary += (
                f" {dropped} index(es) beyond the molecule's {total} atoms "
                "are ignored."
            )
        if mol is not None and valid:
            crossing = oniom.boundary_bonds(mol, valid)
            if crossing:
                pairs = ", ".join(f"{i}-{j}" for i, j in crossing)
                summary += f" Boundary bonds (0-based): {pairs}."
            summary += (
                " Formal charge of the QM atoms: "
                f"{oniom.region_formal_charge(mol, valid):+d} "
                "(the Charge above is the QM region's)."
            )
        self.oniom_summary_label.setText(summary)
        self._refresh_layer_dialog()

    def _after_oniom_change(self):
        if getattr(self, "_layer_colors_on", False):
            self.oniom_color_layers()

    def _refresh_layer_dialog(self):
        dialog = getattr(self, "oniom_layer_dialog", None)
        if dialog is not None:
            dialog.refresh()

    def _on_oniom_atoms_edited(self, text):
        atoms = set()
        try:
            for part in text.replace(";", ",").split(","):
                part = part.strip()
                if not part:
                    continue
                if "-" in part[1:]:
                    start, _, end = part.partition("-")
                    atoms.update(range(int(start), int(end) + 1))
                else:
                    atoms.add(int(part))
        except ValueError:
            return
        self.oniom_qm_atoms = {i for i in atoms if i >= 0}
        self._refresh_oniom_display()
        self.update_preview()

    def _clear_oniom_selection(self):
        self.oniom_qm_atoms = set()
        self._refresh_oniom_display()
        self.update_preview()

    def oniom_assign_box(self, atoms, mode, _target="H"):
        """Box selection from the layer dialog: add the boxed atoms (in
        molecule mode, their whole molecules) to the QM region."""
        if getattr(self, "oniom_enable", None) is None or not self.oniom_enable.isChecked():
            return
        mol = self._resolve_live_mol()
        if mol is None or not atoms:
            return
        n = mol.GetNumAtoms()
        atoms = {i for i in atoms if 0 <= i < n}
        if mode == "molecule":
            grown = set()
            for idx in atoms:
                if idx not in grown:
                    grown |= oniom.connected_group(mol, idx)
            atoms = grown
        self.oniom_qm_atoms = set(self.oniom_qm_atoms) | atoms
        self._refresh_oniom_display()
        self.update_preview()

    def oniom_apply_pick(self, atom_idx, mode, _target="H"):
        """One pick from the layer dialog (mode "molecule"/"atom")."""
        if getattr(self, "oniom_enable", None) is None or not self.oniom_enable.isChecked():
            return
        mol = self._resolve_live_mol()
        if mol is None:
            return
        self.oniom_qm_atoms = oniom.apply_pick(
            self.oniom_qm_atoms, mol, atom_idx, mode
        )
        self._refresh_oniom_display()
        self.update_preview()

    def _apply_oniom_settings(self, p):
        if "oniom_enabled" in p:
            self._restoring_oniom = True
            try:
                self.oniom_enable.setChecked(bool(p["oniom_enabled"]))
            finally:
                self._restoring_oniom = False
            if "oniom_total_charge" in p or "oniom_total_mult" in p:
                self._oniom_totals_seeded = True
        if p.get("oniom_qm2"):
            self.oniom_qm2_combo.setCurrentText(p["oniom_qm2"])
        if "oniom_custom_method" in p:
            self.oniom_custom_edit.setText(p["oniom_custom_method"])
        if "oniom_custom_basis" in p:
            self.oniom_custom_basis_edit.setText(p["oniom_custom_basis"] or "")
        if "oniom_total_charge" in p:
            self._restore_spin_value(
                self.oniom_total_charge_spin, p["oniom_total_charge"]
            )
        if "oniom_total_mult" in p:
            self._restore_spin_value(self.oniom_total_mult_spin, p["oniom_total_mult"])
        if "oniom_qm_atoms" in p:
            restored = set()
            for value in p["oniom_qm_atoms"] or []:
                try:
                    restored.add(int(value))
                except (TypeError, ValueError):
                    continue
            self.oniom_qm_atoms = {i for i in restored if i >= 0}
        self._sync_oniom_ui()

    def _auto_fill_second_job_xyz(self):
        """Fill the xyz filename Job 1 will write."""
        self.second_job_xyz_name.setText(f"{self._job1_basename()}.xyz")

    @staticmethod
    def _rewrite_second_job_xyz(content, base_name):
        """Point Job 2's '* xyzfile' at <base_name>.xyz (text after $new_job)."""
        head, sep, tail = content.partition("$new_job")
        if not sep:
            return content
        tail = re.sub(
            r"^(\s*\*\s*xyzfile\s+-?\d+\s+\d+\s+)\S+",
            lambda m: m.group(1) + f"{base_name}.xyz",
            tail,
            count=1,
            flags=re.MULTILINE | re.IGNORECASE,
        )
        return head + sep + tail

    def generate_second_job_content(self):
        """Return the text block placed after the $new_job separator."""
        parts = []

        # nprocs inherited from Job 1 (MPI is fixed at launch)
        nprocs = self.nproc_spin.value()
        if nprocs > 1:
            parts.append(f"%pal nprocs {nprocs} end")
        parts.append(f"%maxcore {self.second_job_mem_spin.value()}")

        kw = self.second_job_keywords.toPlainText().strip()
        if kw:
            if not kw.startswith("!"):
                kw = "! " + kw
            parts.append(f"\n{kw}")

        adv2 = self.second_job_adv.toPlainText().strip()
        if adv2:
            parts.append(f"\n{adv2}")

        charge = self.charge_spin.value()
        mult = self.mult_spin.value()
        if "xyzfile" in self.second_job_coord_src.currentText():
            xyz = self.second_job_xyz_name.text().strip()
            if not xyz:
                xyz = f"{self._job1_basename()}.xyz"
            parts.append(f"\n* xyzfile {charge} {mult} {xyz}")
        else:
            coord_lines = coordinates_for_route(self.get_coords_lines(), "orca", kw)
            parts.append(f"\n* xyz {charge} {mult}")
            parts.extend(coord_lines)
            parts.append("*")

        return "\n".join(parts)

    # ------------------------------------------------------------------

    def _resolve_live_mol(self):
        """Prefer the currently active molecule via the context API callback."""
        try:
            if self.get_molecule is not None:
                live = self.get_molecule()
            else:
                live = getattr(self.parent(), "current_mol", None)
            if live is not None:
                self.mol = live
        except Exception as _e:
            logging.warning("_resolve_live_mol failed: %s", _e)
        return self.mol

    def _on_coord_format_changed(self):
        is_xyzfile = "xyzfile" in self.coord_format_combo.currentText()
        self.xyzfile_row_widget.setVisible(is_xyzfile)
        self.relay_tag_row_widget.setVisible(is_xyzfile)
        self.update_preview()

    def _on_relay_tag_toggled(self, checked: bool) -> None:
        self.relay_tag_settings_widget.setVisible(checked)
        if checked:
            self._xyzfile_name_before_relay = self.xyzfile_name_edit.text()
            self.xyzfile_name_edit.setText(self.relay_tag_edit.text())
            self.xyzfile_name_edit.setReadOnly(True)
        else:
            self.xyzfile_name_edit.setReadOnly(False)
            self.xyzfile_name_edit.setText(
                getattr(self, "_xyzfile_name_before_relay", "")
            )
        self.update_preview()

    def _on_relay_tag_text_changed(self, text: str) -> None:
        if self.relay_tag_cb.isChecked():
            self.xyzfile_name_edit.setText(text)

    def _save_relay_tag_default(self) -> None:
        if not hasattr(self, "presets_data"):
            self.presets_data = {}
        self.presets_data.setdefault("Global", {})["relay_tag"] = (
            self.relay_tag_edit.text().strip() or DEFAULT_RELAY_TAG
        )
        self.save_presets_to_file()

    def _refresh_charge_mult_if_molecule_changed(self):
        """Recompute charge/mult when the live molecule is no longer the one
        they were derived from.

        Coordinates are read live on every preview, so without this an edit
        made while the dialog is open (a proton removed, a charge added)
        would be written with the charge of the molecule as it was.
        """
        if not self._resolve_live_mol():
            return
        try:
            signature = _charge_signature(self.mol)
        except Exception as _e:
            logging.warning("charge signature failed: %s", _e)
            return
        if signature != getattr(self, "_charge_signature", None):
            self.calc_initial_charge_mult()

    def update_preview(self):
        if not getattr(self, "ui_ready", False):
            return
        if getattr(self, "_text_override", False):
            return

        self._refresh_charge_mult_if_molecule_changed()
        self._sync_basis_group()

        # Update persistent settings
        if self.persistent_settings is not None:
            p = self.persistent_settings
            self._store_generated_charge_mult()
            p["nproc"] = self.nproc_spin.value()
            p["maxcore"] = self.mem_spin.value()
            p["route"] = self.keywords_edit.toPlainText()
            p["adv"] = self.adv_edit.toPlainText()
            p["adv_post"] = self.post_adv_edit.toPlainText()
            p["comment"] = self.comment_edit.text()
            p["coord_format"] = self.coord_format_combo.currentText()
            p["xyzfile"] = self.xyzfile_name_edit.text()
            p["second_job_enabled"] = self.second_job_enable.isChecked()
            p["second_job_maxcore"] = self.second_job_mem_spin.value()
            p["second_job_keywords"] = self.second_job_keywords.toPlainText()
            p["second_job_coord_src"] = self.second_job_coord_src.currentText()
            p["second_job_xyz_name"] = self.second_job_xyz_name.text()
            p["second_job_adv"] = self.second_job_adv.toPlainText()
            p["atom_basis"] = {sym: list(val) for sym, val in self.atom_basis.items()}
            p["oniom_enabled"] = self.oniom_enable.isChecked()
            p["oniom_qm2"] = self.oniom_qm2_combo.currentText()
            p["oniom_custom_method"] = self.oniom_custom_edit.text()
            p["oniom_custom_basis"] = self.oniom_custom_basis_edit.text()
            p["oniom_total_charge"] = self.oniom_total_charge_spin.value()
            p["oniom_total_mult"] = self.oniom_total_mult_spin.value()
            p["oniom_qm_atoms"] = sorted(self.oniom_qm_atoms)

        self._current_content = self.generate_input_content()
        if hasattr(self, "input_settings_widget"):
            self._write_generated_preview(self._current_content)
        else:
            self.preview_text.setText(self._current_content)
        self._update_title()

        if self.mark_modified is not None:
            try:
                self.mark_modified()
            except Exception as _e:
                logging.warning("mark_modified failed: %s", _e)

    def load_persistent_settings(self):
        if not self.persistent_settings:
            return
        # Temporarily block signals to avoid redundant updates
        self.blockSignals(True)
        try:
            p = self.persistent_settings
            if "nproc" in p:
                self._restore_spin_value(self.nproc_spin, p["nproc"])
            if "maxcore" in p:
                self._restore_spin_value(self.mem_spin, p["maxcore"])
            if "route" in p:
                self.keywords_edit.setPlainText(p["route"])
            if "adv" in p:
                self.adv_edit.setPlainText(p["adv"])
            if "adv_post" in p:
                self.post_adv_edit.setPlainText(p["adv_post"])
            if "comment" in p:
                self.comment_edit.setText(p["comment"])
            if "coord_format" in p:
                self.coord_format_combo.setCurrentText(p["coord_format"])
            if "xyzfile" in p:
                self.xyzfile_name_edit.setText(p["xyzfile"])
            if "second_job_enabled" in p:
                self.second_job_enable.setChecked(p["second_job_enabled"])
            if "second_job_maxcore" in p:
                self._restore_spin_value(
                    self.second_job_mem_spin, p["second_job_maxcore"]
                )
            if "second_job_keywords" in p:
                self.second_job_keywords.setPlainText(p["second_job_keywords"])
            if "second_job_coord_src" in p:
                self.second_job_coord_src.setCurrentText(p["second_job_coord_src"])
            if "second_job_xyz_name" in p:
                self.second_job_xyz_name.setText(p["second_job_xyz_name"])
            if "second_job_adv" in p:
                self.second_job_adv.setPlainText(p["second_job_adv"])
            if "atom_basis" in p or "ghost_basis" in p:
                self._restore_atom_basis(p.get("atom_basis", p.get("ghost_basis", {})))
            self._apply_oniom_settings(p)
            self._update_second_job_ui()
        finally:
            self.blockSignals(False)

    def auto_detect_nproc(self):
        cpus = None
        try:
            import psutil

            cpus = psutil.cpu_count(logical=False)  # physical cores only
        except Exception:
            pass
        if cpus is None:
            cpus = os.cpu_count()  # last resort (no psutil)
        if cpus:
            self.nproc_spin.setValue(cpus)

    def auto_detect_mem(self):
        # Default fallback
        total_mb = 8000
        try:
            import psutil

            # Total system memory
            total_mb = psutil.virtual_memory().total // (1024 * 1024)
        except Exception as _e:
            logging.warning("auto_detect_mem failed: %s", _e)

        # Use roughly 75-80% of total memory to be safe, divided by nprocs
        nprocs = self.nproc_spin.value()
        rec_core = int((total_mb * 0.80) / nprocs)
        self.mem_spin.setValue(max(500, rec_core))

    def preview_file(self):
        # Legacy stub
        self.update_preview()

    def save_file(self):
        # 1. 座標データの取得 (Check for error first)
        coord_style = self.coord_format_combo.currentText()
        if (
            getattr(self, "_text_override", False)
            or "None" in coord_style
            or "xyzfile" in coord_style
        ):
            lines = []  # no inline coordinates to validate
        elif "XYZ" in coord_style:
            lines = self.get_coords_lines()
        elif "gzmt" in coord_style:
            lines = self.get_zmatrix_gzmt_lines()
        else:
            lines = self.get_zmatrix_standard_lines()

        if any("Error" in line for line in lines):
            err = "\n".join(line for line in lines if "Error" in line)
            QMessageBox.critical(self, "Error", f"Coordinate Generation Failed:\n{err}")
            return

        # 2. ファイル保存ダイアログ
        default_dir = os.getcwd()
        if self.filename and os.path.isabs(self.filename):
            default_dir = os.path.dirname(self.filename)
        default_full = os.path.join(default_dir, self._default_inp_basename() + ".inp")

        file_path, _ = QFileDialog.getSaveFileName(
            self, "Save ORCA Input", default_full, "ORCA Input (*.inp);;All Files (*)"
        )

        if file_path:
            try:
                # Use content from preview (editable)
                content = self.preview_text.toPlainText()
                # Job 2 reads what Job 1 writes, <saved base>.xyz; the name
                # in the preview was only a guess until the file was named.
                if (
                    not getattr(self, "_text_override", False)
                    and self.second_job_enable.isChecked()
                    and "xyzfile" in self.second_job_coord_src.currentText()
                    and not self.second_job_xyz_name.text().strip()
                ):
                    saved_base = os.path.splitext(os.path.basename(file_path))[0]
                    content = self._rewrite_second_job_xyz(content, saved_base)
                write_input(file_path, content)
                if not getattr(self, "_text_override", False):
                    self._write_generated_preview(content)

                self.current_inp_file = file_path
                self._remember_generated_reference(
                    "job1_basename", os.path.splitext(os.path.basename(file_path))[0]
                )
                self._saved_inp_content = content
                self._update_title()
            except Exception as e:
                QMessageBox.critical(self, "Error", f"Failed to save file:\n{e!s}")

    def _default_inp_basename(self):
        """Suggested .inp basename (no extension), Auto Suffix applied."""
        default_base = "orca_job"

        if self.filename:
            # Normalize and extract filename to avoid leading underscores from path separators
            norm_name = self.filename.replace("\\", "/")
            base_name = norm_name.split("/")[-1]
            if base_name:
                # Remove extension
                default_base = os.path.splitext(base_name)[0]

        # Ensure default_base doesn't have invalid chars
        default_base = re.sub(r'[\\/*?:"<>|]', "_", default_base).strip()
        # Remove any leading underscores that might have come from path separators
        default_base = default_base.lstrip("_")
        if not default_base:
            default_base = "orca_job"

        if default_base.lower().endswith(".inp"):
            default_base = default_base[:-4]

        # Apply Auto Suffix logic
        if getattr(self, "auto_suffix_cb", None) and self.auto_suffix_cb.isChecked():
            kw = self.keywords_edit.toPlainText().lower()
            adv = self.adv_edit.toPlainText().lower()
            adv_post = self.post_adv_edit.toPlainText().lower()

            suffix = ""
            if "opt" in kw:
                suffix = "-opt"
            elif "freq" in kw:
                suffix = "-freq"
            elif "nmr" in kw or "eprnmr" in adv or "eprnmr" in adv_post:
                suffix = "-nmr"
            elif "scan" in kw or "scan" in adv or "scan" in adv_post:
                suffix = "-scan"
            elif (
                "tddft" in kw
                or "cis" in kw
                or "casscf" in kw
                or "tddft" in adv
                or "cis" in adv
                or "casscf" in adv
            ):
                suffix = "-vex"

            if suffix and not default_base.endswith(suffix):
                default_base += suffix

        return default_base

    def submit_to_cluster(self):
        """Hand the saved .inp to Job Manager. Saves first when needed."""
        if self.current_inp_file is None or self._is_modified():
            self.save_file()
        if not self.current_inp_file or not os.path.isfile(self.current_inp_file):
            return  # the user cancelled the save dialog
        name = os.path.splitext(os.path.basename(self.current_inp_file))[0]
        if not cluster_link.submit_to_cluster(
            self.parent(), self.current_inp_file, name=name
        ):
            QMessageBox.warning(
                self,
                PLUGIN_NAME,
                "Job Manager could not accept the file. Check that the plugin is "
                "installed and enabled.",
            )
        else:
            if hasattr(self, "accept"):
                self.accept()

    def insert_block_template(self):
        txt = self.block_combo.currentText()
        if "Select" in txt:
            return

        template = ""
        if "%scf" in txt:
            template = (
                "%scf\n"
                "  MaxIter      125          # max SCF cycles\n"
                "  # Convergence Tight       # threshold preset (Sloppy/Loose/Normal/Strong/Tight/VeryTight/Extreme)\n"
                "  # Guess       PModel      # initial guess (PModel/Hueckel/HCore/MORead)\n"
                "  # DIIS        true\n"
                "  # SOSCF       true        # second-order SCF (helps open-shell)\n"
                "end\n"
            )
        elif "%output" in txt:
            template = (
                "%output\n"
                "  Print[P_Basis] 2   # print basis set info\n"
                "  Print[P_Mos]   1   # print MO coefficients\n"
                "  # Print[P_Overlap] 1\n"
                "end\n"
            )
        elif "%geom" in txt:
            template = (
                "%geom\n"
                "  MaxIter      256          # max geometry steps (default 50)\n"
                "  Calc_Hess    true         # compute exact Hessian at start\n"
                "  Recalc_Hess  5            # recalculate every N steps\n"
                "  # Trust       0.3         # initial trust radius (Å)\n"
                "  # Coordsys    Internal    # Internal / Cartesian / Delocalized\n"
                "end\n"
            )
        elif "%elprop" in txt:
            template = (
                "%elprop\n"
                "  Dipole      true   # electric dipole moment\n"
                "  Quadrupole  true   # electric quadrupole\n"
                "  # Polarizability true\n"
                "end\n"
            )
        elif "%plots" in txt:
            template = (
                "%plots\n"
                "  Format      Gaussian_Cube   # Gaussian_Cube / MOPlot\n"
                '  # MO("homo.cube", 0, 0, 1, homo, 80, 80, 80)     # plot HOMO\n'
                '  # MO("lumo.cube", 0, 0, 1, lumo, 80, 80, 80)     # plot LUMO\n'
                '  # ElDens("density.cube", 0, 0, 1, 80, 80, 80)    # electron density\n'
                "end\n"
            )
        elif "%tddft" in txt:
            template = (
                "%tddft\n"
                "  NRoots    10       # number of excited states to compute\n"
                "  MaxDim    50       # Davidson subspace size (≥5×NRoots)\n"
                "  TDA       true     # Tamm-Dancoff Approximation\n"
                "  IRoot     1        # state of interest for gradient/relaxation\n"
                "  Triplets  false    # include triplet states\n"
                "  DoQuad    true     # quadrupole transition intensities\n"
                "end\n"
            )
        elif "%cis" in txt:
            template = (
                "%cis\n"
                "  NRoots    10       # number of CIS excited states\n"
                "  MaxDim    50       # Davidson subspace size\n"
                "  # MaxCore  2000\n"
                "end\n"
            )
        elif "%rocis" in txt:
            template = (
                "%rocis\n"
                "  NRoots    10       # number of excited states\n"
                "  MaxDim    50       # Davidson subspace size\n"
                "  DoQuad    true     # quadrupole intensities (for XAS/XES)\n"
                "  # DoCD    true     # circular dichroism\n"
                "  # DoCIS   true     # include CIS correction\n"
                "end\n"
            )
        elif "%mrci" in txt:
            template = (
                "%mrci\n"
                "  CIType    MRCI          # MRCI / ACPF / AQCC / CEPA\n"
                "  newblock  1  *          # spin multiplicity block\n"
                "    refs cas(2,2) end     # reference space: (N_el, N_orb)\n"
                "    nroots  5\n"
                "  end\n"
                "end\n"
            )
        elif "%casscf" in txt:
            template = (
                "%casscf\n"
                "  Nel    2       # number of active electrons\n"
                "  Norb   2       # number of active orbitals\n"
                "  Mult   1       # spin multiplicity (1=singlet, 2=doublet, 3=triplet)\n"
                "  nroots 5       # number of roots per multiplicity\n"
                "  # Weights = 1,1,1,1,1   # state-average weights\n"
                "end\n"
            )
        elif "%mdci" in txt:
            template = (
                "%mdci\n"
                "  TCutPNO   1e-7   # TightPNO: 1e-7, NormalPNO: 3.3e-7, LoosePNO: 1e-6\n"
                "  TCutPairs 1e-5   # TightPNO: 1e-5, NormalPNO: 1e-4,  LoosePNO: 1e-3\n"
                "  TCutMKN   1e-4   # TightPNO: 1e-4, NormalPNO: 1e-3,  LoosePNO: 1e-3\n"
                "end\n"
            )
        elif "%neb" in txt:
            template = (
                "%neb\n"
                '  Product        "product.xyz"   # REQUIRED: xyz file of product geometry\n'
                "  NImages        8               # images between endpoints (6–12 typical)\n"
                "  # SpringConst  0.01            # spring constant in Eh/Bohr²\n"
                "  # Opt_Method   LBFGS           # LBFGS / VPO / FIRE\n"
                "  # Interpolation IDPP           # IDPP / linear / XTB0 / XTB1 / XTB2\n"
                "  # MaxIter      500             # max NEB cycles\n"
                "  # Free_End     false           # relax product endpoint\n"
                "  # PrintLevel   1               # 0–4 verbosity\n"
                "end\n"
            )
        elif "%md" in txt:
            template = (
                "%md\n"
                "  Timestep    0.5_fs   # integration step\n"
                "  Initvel     300_K    # Maxwell-Boltzmann velocities\n"
                "  Thermostat  NHC 300_K Timecon 10.0_fs\n"
                "  Run         2000     # 1000 fs\n"
                "end\n"
            )
        elif "%compound" in txt:
            template = (
                "# Multi-step job (ORCA 6 %Compound replaces deprecated $new_job)\n"
                "%Compound\n"
                "New_Step                              # --- Step 1: Geometry opt ---\n"
                "  ! B3LYP def2-SVP Opt TightSCF\n"
                "  * xyzfile 0 1 start.xyz\n"
                "Step_End\n"
                "Read_Geom(1);                         # geometry from step 1\n"
                "\n"
                "New_Step                              # --- Step 2: Single-point ---\n"
                "  ! DLPNO-CCSD(T) def2-TZVP TightSCF\n"
                "Step_End\n"
                "End\n"
            )
        elif "%basis" in txt:
            template = (
                "%basis\n"
                '  Basis      "def2-TZVP"               # global basis override\n'
                '  # AuxBasis "def2/J"                  # global auxiliary basis\n'
                '  # NewGTO  26 "def2-TZVP" end         # element-specific (Fe here)\n'
                '  # NewAuxGTO 26 "def2/J" end\n'
                "end\n"
            )
        elif "%cpcm" in txt:
            template = (
                "%cpcm\n"
                "  Epsilon    80.4    # dielectric constant (80.4 = water, 37.5 = DMSO, 8.93 = DCM)\n"
                "  Refrac     1.33    # refractive index  (1.33 = water)\n"
                "  # SurfType Gaussian\n"
                "end\n"
            )
        elif "%rel" in txt:
            template = (
                "%rel\n"
                "  method DKH          # DKH / ZORA / ZORA-4\n"
                "  order  2            # 2 = DKH2 (standard)\n"
                "  # UseSOCS true      # spin-orbit for ZORA/DKH geometry opt\n"
                "end\n"
            )
        elif "%mp2" in txt:
            template = (
                "%mp2\n"
                "  RI          true      # RI approximation (faster, needs aux basis)\n"
                "  Density     relaxed   # relaxed / unrelaxed electron density\n"
                "  # RI_MP2_ALG 0        # 0=conventional, 1=semi-direct\n"
                "end\n"
            )
        elif "%dft" in txt or "DFT Grid" in txt:
            template = (
                "! DefGrid2\n"
                "# Global integration grid preset, including COSX GridX.\n"
                "# Use DefGrid3 for a finer preset; no %dft block is needed.\n"
            )
        elif "%frag" in txt:
            template = (
                "# Counterpoise (BSSE) correction — ORCA 6 fragment approach\n"
                "# Define fragments; run 3 jobs: dimer, ghost-frag-2, ghost-frag-1\n"
                "%frag\n"
                "  Definition\n"
                "    1 {0 1 2} end         # edit atom indices for fragment 1\n"
                "    2 {3 4 5} end         # edit atom indices for fragment 2\n"
                "  end\n"
                "end\n"
                "\n"
                "# For monomer A calculation (fragment 2 as ghost basis only):\n"
                "%geom\n"
                "  GhostFrags {2} end      # fragment 2 atoms become ghost atoms\n"
                "end\n"
            )
        elif "%freq" in txt:
            template = (
                "%freq\n"
                "  Temp        298.15   # K   — temperature for thermochemistry\n"
                "  Pressure    1.0      # atm — pressure for thermochemistry\n"
                "  # AnFreq    true     # analytical frequencies (if available)\n"
                "  # doVCD     true     # vibrational circular dichroism (needs AnFreq)\n"
                "  # doROA     true     # Raman optical activity (needs AnFreq)\n"
                "  # dx        0.005    # displacement step for NumFreq (Bohr)\n"
                "  # Central   true     # central differences (more accurate NumFreq)\n"
                "end\n"
            )
        elif "%loc" in txt:
            template = (
                "%loc\n"
                "  LocMet  PipekMezey   # PipekMezey / FB (Foster-Boys) / IAOIBO / NEWBOYS\n"
                "  OCC     true         # localise occupied orbitals\n"
                "  # VIRT   true        # localise virtual orbitals\n"
                "end\n"
            )
        elif "%esd" in txt:
            template = (
                "%esd\n"
                "  ESDFLAG    ABS              # ABS (absorption) or FLUOR (fluorescence)\n"
                '  GSHESSIAN  "gs.hess"        # ground-state Hessian file\n'
                '  ESHESSIAN  "es.hess"        # excited-state Hessian file\n'
                "  HESSFLAG   VG               # VG (Vertical Gradient) or AHAS / AH\n"
                "  DOHT       true             # Herzberg-Teller correction\n"
                "  # STATES   0,1             # ground→excited transition to plot\n"
                "end\n"
            )
        elif "%eprnmr" in txt:
            template = (
                "%eprnmr\n"
                "  NUCLEI = ALL H  {SHIFT, SSALL}   # NMR shifts + all SS couplings for H\n"
                "  # NUCLEI = ALL C {SHIFT}          # 13C shifts\n"
                "  # NUCLEI = ALL   {SHIFT}          # all nuclei\n"
                "  # Ori    = CenterOfMass\n"
                "  # gtensor true                    # EPR g-tensor\n"
                "  # HFC    true                     # hyperfine couplings\n"
                "end\n"
            )
            # Switch to Post-Coordinate tab automatically
            self.adv_tabs.setCurrentWidget(self.post_adv_edit)

        if "%frag" in txt:
            self.adv_tabs.setCurrentWidget(self.post_adv_edit)
        elif "%compound" in txt:
            self.coord_format_combo.setCurrentText("None (no coordinates)")
            self.keywords_edit.clear()

        current_widget = self.adv_tabs.currentWidget()
        if isinstance(current_widget, QTextEdit):
            cursor = current_widget.textCursor()
            cursor.insertText(template)

    def open_keyword_builder(self):
        self._resolve_live_mol()
        # The builder picks atoms in the same 3D view (constraints, scans);
        # two pickers on one view would both act on every click.
        self._close_oniom_layer_dialog()
        # Pass mol and main_window (self.parent()) for picking
        if (
            getattr(self, "builder_dialog", None) is not None
            and self.builder_dialog is not None
        ):
            # Sync builder with current keywords
            self.builder_dialog.parse_route(self.keywords_edit.toPlainText())
            self.builder_dialog.mol = self.mol
            self.builder_dialog.store_state()
            self.builder_dialog.show()
            self.builder_dialog.raise_()
            self.builder_dialog.activateWindow()
            return

        self.builder_dialog = OrcaKeywordBuilderDialog(
            self,
            self.keywords_edit.toPlainText(),
            mol=self.mol,
            main_window=self.parent(),
            orca_version=getattr(self, "_orca_version_pref", None),
        )
        self.builder_dialog.orca_version.currentIndexChanged.connect(
            self._on_builder_orca_version_changed
        )
        self.builder_dialog.store_state()
        self.builder_dialog.finished.connect(lambda r: self.on_builder_finished(r))
        self.builder_dialog.show()

    def _on_builder_orca_version_changed(self, _index):
        # The builder's ORCA version is an app-level preference, saved
        # as soon as it changes (also on Cancel).
        self._orca_version_pref = self.builder_dialog.orca_version_value()
        self.save_global_settings()

    def on_builder_finished(self, result):
        if result == QDialog.DialogCode.Accepted:
            if getattr(self, "builder_dialog", None) is not None:
                route = self.builder_dialog.get_route()
                self.keywords_edit.setPlainText(route)
                self._auto_insert_blocks_for_route(route)

        self.update_preview()

    def _auto_insert_blocks_for_route(self, route):
        """Insert required % blocks when certain job types are chosen in the builder."""
        upper_tokens = set(route.upper().split())
        combined = (
            self.adv_edit.toPlainText() + "\n" + self.post_adv_edit.toPlainText()
        ).lower()

        inserts = []
        _NEB_VARIANTS = {
            "NEB",
            "NEB-CI",
            "NEB-TS",
            "FAST-NEB-TS",
            "LOOSE-NEB-TS",
            "TIGHT-NEB-TS",
            "ZOOM-NEB",
            "ZOOM-NEB-CI",
            "ZOOM-NEB-TS",
            "NEB-IDPP",
        }
        if any(v in upper_tokens for v in _NEB_VARIANTS) and "%neb" not in combined:
            inserts.append('%neb\n  Product   "product.xyz"\n  NImages    8\nend\n')
        if "MD" in upper_tokens and "%md" not in combined:
            inserts.append(
                "%md\n"
                "  Timestep    0.5_fs   # integration step\n"
                "  Initvel     300_K\n"
                "  Thermostat  NHC 300_K Timecon 10.0_fs\n"
                "  Run         2000     # 1000 fs\n"
                "end\n"
            )

        if inserts:
            current = self.adv_edit.toPlainText()
            addition = "\n".join(inserts)
            new_text = (
                (current.rstrip() + "\n" + addition).lstrip()
                if current.strip()
                else addition
            )
            self.adv_edit.setPlainText(new_text)

    # --- Ghost atom basis -------------------------------------------------
    # A ghost ("El:") means three different things depending on what the user
    # is doing -- counterpoise wants the full basis, a NICS probe wants none,
    # midbond functions want a specific one -- and nothing in the molecule
    # says which.  So the treatment is chosen here, per ghost symbol, rather
    # than guessed.

    def _build_basis_group(self):
        self.atom_basis = {}
        self._basis_symbols_shown = None

        self.basis_group = QGroupBox("Per-atom Basis  (NewGTO)")
        basis_layout = QVBoxLayout()

        hint = QLabel(
            "Override the basis on one element without touching the route "
            "line. Ghosts (El:) are listed first: ORCA keeps the element's "
            "full basis on them, which is what counterpoise needs and what "
            "makes a NICS probe perturb its own reading."
        )
        hint.setWordWrap(True)
        basis_layout.addWidget(hint)

        self.basis_table = QTableWidget(0, 3)
        self.basis_table.setHorizontalHeaderLabels(
            ["Atom", "Treatment", "Custom basis (appended verbatim)"]
        )
        self.basis_table.verticalHeader().setVisible(False)
        self.basis_table.horizontalHeader().setSectionResizeMode(
            2, QHeaderView.ResizeMode.Stretch
        )
        self.basis_table.setMaximumHeight(150)
        basis_layout.addWidget(self.basis_table)

        self.basis_group.setLayout(basis_layout)
        self.basis_group.setVisible(False)

    def _atom_symbols(self):
        """Every symbol written to a coordinate line, with its atom count."""
        counts = {}
        if not self._resolve_live_mol():
            return counts
        try:
            for atom in self.mol.GetAtoms():
                if atom.HasProp("custom_symbol"):
                    symbol = atom.GetProp("custom_symbol").strip()
                else:
                    symbol = atom.GetSymbol()
                counts[symbol] = counts.get(symbol, 0) + 1
        except Exception as exc:
            logging.warning("atom scan failed: %s", exc)
        return counts

    @staticmethod
    def _is_ghost(symbol):
        return symbol.endswith(":")

    def _sort_key(self, symbol):
        """Ghosts first -- they are the ones with a non-obvious default."""
        return (not self._is_ghost(symbol), symbol)

    def _sync_basis_group(self):
        """Rebuild the per-atom basis table when the molecule's species change."""
        counts = self._atom_symbols()
        if counts == self._basis_symbols_shown:
            return
        self._basis_symbols_shown = counts

        for symbol in list(self.atom_basis):
            if symbol not in counts:
                del self.atom_basis[symbol]

        if counts:
            self._populate_basis_table(counts)
        self.basis_group.setVisible(bool(counts))

    def _populate_basis_table(self, counts):
        self.basis_table.setRowCount(len(counts))
        for row, symbol in enumerate(sorted(counts, key=self._sort_key)):
            mode, custom = self.atom_basis.get(symbol, (BASIS_MODE_DEFAULT, ""))
            is_ghost = self._is_ghost(symbol)

            label = QTableWidgetItem("%s  x%d" % (symbol, counts[symbol]))
            label.setFlags(label.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.basis_table.setItem(row, 0, label)

            combo = QComboBox()
            combo.addItems(BASIS_MODES_GHOST if is_ghost else BASIS_MODES_ATOM)
            combo.setCurrentText(mode)
            combo.setToolTip(_GHOST_TOOLTIP if is_ghost else _ATOM_TOOLTIP)
            combo.currentTextChanged.connect(
                lambda text, s=symbol: self._set_basis_mode(s, text)
            )
            self.basis_table.setCellWidget(row, 1, combo)

            edit = QLineEdit(custom)
            edit.setPlaceholderText('NewGTO "def2-TZVP" end')
            edit.setEnabled(mode == BASIS_MODE_CUSTOM)
            edit.textChanged.connect(
                lambda text, s=symbol: self._set_basis_custom(s, text)
            )
            self.basis_table.setCellWidget(row, 2, edit)

    def _set_basis_mode(self, symbol, mode):
        _, custom = self.atom_basis.get(symbol, (BASIS_MODE_DEFAULT, ""))
        self.atom_basis[symbol] = (mode, custom)
        for row in range(self.basis_table.rowCount()):
            item = self.basis_table.item(row, 0)
            if item is not None and item.text().startswith(symbol + " "):
                edit = self.basis_table.cellWidget(row, 2)
                if edit is not None:
                    edit.setEnabled(mode == BASIS_MODE_CUSTOM)
        self.update_preview()

    def _set_basis_custom(self, symbol, text):
        mode, _ = self.atom_basis.get(symbol, (BASIS_MODE_DEFAULT, ""))
        self.atom_basis[symbol] = (mode, text)
        if mode == BASIS_MODE_CUSTOM:
            self.update_preview()

    def _restore_atom_basis(self, stored):
        """Adopt a saved {symbol: [mode, custom]} map, ignoring anything odd."""
        restored = {}
        try:
            for symbol, value in (stored or {}).items():
                mode, custom = (list(value) + ["", ""])[:2]
                mode = LEGACY_BASIS_MODES.get(mode, mode)
                if mode in BASIS_MODES:
                    restored[str(symbol)] = (mode, str(custom))
        except (AttributeError, TypeError, ValueError) as exc:
            logging.warning("ignoring malformed atom_basis setting: %s", exc)
            return
        self.atom_basis = restored
        self._basis_symbols_shown = None

    def _basis_suffix(self, symbol):
        """What to append to this symbol's coordinate line, '' for default."""
        mode, custom = getattr(self, "atom_basis", {}).get(
            symbol, (BASIS_MODE_DEFAULT, "")
        )
        if mode == BASIS_MODE_BARE and self._is_ghost(symbol):
            return "  " + GHOST_BARE_BASIS
        if mode == BASIS_MODE_CUSTOM and custom.strip():
            return "  " + custom.strip()
        return ""

    def _basis_needs_xyz(self):
        """True when any symbol carries an override only XYZ can emit."""
        return any(
            self._basis_suffix(symbol) for symbol in getattr(self, "atom_basis", {})
        )

    def get_coords_lines(self):
        if not self._resolve_live_mol():
            return []
        lines = []
        try:
            conf = self.mol.GetConformer()
            for i in range(self.mol.GetNumAtoms()):
                pos = conf.GetAtomPosition(i)
                if not all(math.isfinite(v) for v in (pos.x, pos.y, pos.z)):
                    raise ValueError("Coordinates must be finite.")
                atom = self.mol.GetAtomWithIdx(i)
                # Use custom symbol from XYZ Editor if present, otherwise element symbol
                symbol = (
                    atom.GetProp("custom_symbol")
                    if atom.HasProp("custom_symbol")
                    else atom.GetSymbol()
                )
                lines.append(
                    f"  {symbol: <4} {pos.x: >12.6f} {pos.y: >12.6f} {pos.z: >12.6f}"
                    f"{self._basis_suffix(symbol)}"
                )
        except Exception as e:
            return [f"# Error: {e}"]
        return lines

    def _build_zmatrix_data(self):
        """Helper to build Z-Matrix connectivity and values."""
        if not self._resolve_live_mol():
            return None
        atoms = list(self.mol.GetAtoms())
        conf = self.mol.GetConformer()

        def get_dist(i, j):
            return rdMolTransforms.GetBondLength(conf, i, j)

        def get_angle(i, j, k):
            return rdMolTransforms.GetAngleDeg(conf, i, j, k)

        def get_dihedral(i, j, k, m):
            return rdMolTransforms.GetDihedralDeg(conf, i, j, k, m)

        defined = []
        z_data = []  # List of dicts for each atom

        for i, atom in enumerate(atoms):
            # Use custom symbol from XYZ Editor if present, otherwise element symbol
            symbol = (
                atom.GetProp("custom_symbol")
                if atom.HasProp("custom_symbol")
                else atom.GetSymbol()
            )

            # Atom 0
            if i == 0:
                z_data.append({"symbol": symbol, "refs": []})
                defined.append(i)
                continue

            # Find neighbors in defined set
            neighbors = [n.GetIdx() for n in atom.GetNeighbors()]
            candidates = [n for n in neighbors if n in defined]
            if not candidates:
                candidates = defined[:]  # Fallback

            refs = []
            # Ref 1 (Distance)
            if candidates:
                refs.append(candidates[-1])
            else:
                refs.append(0)

            # Ref 2 (Angle): a reference collinear with i-ref1 leaves the
            # dihedral below undefined, so prefer a bent one when one exists.
            candidates_2 = [x for x in defined if x != refs[0]]
            if candidates_2:
                pick = candidates_2[-1]
                if not _zm_well_conditioned(get_angle(i, refs[0], pick)):
                    for cand in reversed(candidates_2):
                        if _zm_well_conditioned(get_angle(i, refs[0], cand)):
                            pick = cand
                            break
                refs.append(pick)

            # Ref 3 (Dihedral): the reference plane also degenerates when
            # ref3 is collinear with ref1-ref2.
            candidates_3 = [x for x in defined if x not in refs]
            if candidates_3:
                pick = candidates_3[-1]
                if not _zm_well_conditioned(get_angle(refs[0], refs[1], pick)):
                    for cand in reversed(candidates_3):
                        if _zm_well_conditioned(get_angle(refs[0], refs[1], cand)):
                            pick = cand
                            break
                refs.append(pick)

            # Calculate Values
            row = {"symbol": symbol, "refs": [], "values": []}

            if len(refs) >= 1:
                row["refs"].append(refs[0])  # 0-based index for calculation
                row["values"].append(get_dist(i, refs[0]))

            if len(refs) >= 2:
                row["refs"].append(refs[1])
                row["values"].append(get_angle(i, refs[0], refs[1]))

            if len(refs) >= 3:
                row["refs"].append(refs[2])
                row["values"].append(get_dihedral(i, refs[0], refs[1], refs[2]))

            if not all(math.isfinite(value) for value in row["values"]):
                raise ValueError(
                    "A linear reference plane cannot define this Z-matrix."
                )
            z_data.append(row)
            defined.append(i)

        return z_data

    def get_zmatrix_standard_lines(self):
        """
        Generates * int style lines.
        Format: Symbol Ref1 Ref2 Ref3 R Angle Dihed
        Refs are 1-based integers. Missing refs/values are 0/0.0.
        """
        try:
            data = self._build_zmatrix_data()
            if not data:
                return []

            lines = []
            if self._basis_needs_xyz():
                lines.append(
                    "  # NOTE: a per-atom ghost basis was configured, but ORCA"
                    " takes it only on Cartesian lines."
                )
                lines.append(
                    "  #       Switch the coordinate format to XYZ to emit it."
                )
            for i, row in enumerate(data):
                symbol = row["symbol"]

                # Prepare 3 refs (1-based) and 3 values
                refs_out = [0, 0, 0]
                vals_out = [0.0, 0.0, 0.0]

                current_refs = row["refs"]
                current_vals = row.get("values", [])

                for k in range(min(3, len(current_refs))):
                    refs_out[k] = current_refs[k] + 1  # Convert to 1-based
                    vals_out[k] = current_vals[k]

                line = (
                    f"  {symbol: <3} {refs_out[0]: >3} {refs_out[1]: >3} {refs_out[2]: >3} "
                    f"{vals_out[0]: >10.6f} {vals_out[1]: >10.6f} {vals_out[2]: >10.6f}"
                )
                lines.append(line)
            return lines
        except Exception as e:
            return [f"# Error generating Standard Z-Matrix: {e}"]

    def get_zmatrix_gzmt_lines(self):
        """
        Generates * gzmt style lines (Compact).
        Format: Symbol Ref1 R Ref2 Angle Ref3 Dihed
        Refs are 1-based.
        """
        try:
            data = self._build_zmatrix_data()
            if not data:
                return []

            lines = []
            if self._basis_needs_xyz():
                lines.append(
                    "  # NOTE: a per-atom ghost basis was configured, but ORCA"
                    " takes it only on Cartesian lines."
                )
                lines.append(
                    "  #       Switch the coordinate format to XYZ to emit it."
                )
            for i, row in enumerate(data):
                symbol = row["symbol"]
                line = f"  {symbol: <3}"

                current_refs = row["refs"]
                current_vals = row.get("values", [])

                # Z-Matrix logic:
                # Atom 1: Symbol
                # Atom 2: Symbol Ref1 R
                # Atom 3: Symbol Ref1 R Ref2 A
                # Atom 4: Symbol Ref1 R Ref2 A Ref3 D

                if i == 0:
                    pass
                else:
                    count = len(current_refs)
                    if count >= 1:
                        line += f"  {current_refs[0] + 1: >3} {current_vals[0]: .6f}"
                    if count >= 2:
                        line += f"  {current_refs[1] + 1: >3} {current_vals[1]: .6f}"
                    if count >= 3:
                        line += f"  {current_refs[2] + 1: >3} {current_vals[2]: .6f}"

                lines.append(line)
            return lines
        except Exception as e:
            return [f"# Error generating GZMT Z-Matrix: {e}"]

    def generate_input_content(self):
        """Generates the full content of the input file as a string."""
        content = []

        comment = self.comment_edit.text().strip()
        if comment:
            content.append(f"# {comment}")

        # 1. Resources (from UI)
        nprocs = self.nproc_spin.value()
        if nprocs > 1:
            content.append(f"%pal nprocs {nprocs} end")
        content.append(f"%maxcore {self.mem_spin.value()}")

        # 2. KeywordsLine (!)
        kw = self.keywords_edit.toPlainText().strip()
        oniom_on = self._oniom_active()
        oniom_atoms = self._oniom_atoms_in_range() if oniom_on else set()
        if (
            not oniom_on
            and getattr(self, "oniom_enable", None) is not None
            and self.oniom_enable.isChecked()
        ):
            content.append(
                "# WARNING: ONIOM is enabled but no QM atoms are selected; "
                "this is a plain single-layer input."
            )
        if oniom_on:
            kw = oniom.apply_qm_keyword(kw, self.oniom_qm2_combo.currentText())
            if re.search(r"(?i)(?<![\w-])Freq\b", kw):
                content.append(
                    "# WARNING: ONIOM has no analytic Hessian; use NumFreq "
                    "instead of Freq."
                )
        if kw:
            if not kw.startswith("!"):
                kw = "! " + kw
            content.append(f"\n{kw}")

        # 3. Advanced Blocks (%)
        adv = self.adv_edit.toPlainText().strip()
        if oniom_on:
            custom = custom_basis = ""
            if self.oniom_qm2_combo.currentText() == oniom.CUSTOM_QM2_KEYWORD:
                custom = self.oniom_custom_edit.text()
                custom_basis = self.oniom_custom_basis_edit.text()
            block = oniom.build_qmmm_block(
                oniom_atoms,
                custom_method=custom,
                charge_total=self.oniom_total_charge_spin.value(),
                mult_total=self.oniom_total_mult_spin.value(),
                custom_basis=custom_basis,
            )
            adv = f"{adv}\n{block}".strip() if adv else block
        if adv:
            content.append(f"\n{adv}")

        # --- Coordinates ---
        coord_style = self.coord_format_combo.currentText()
        content.append("")  # Spacer

        charge = self.charge_spin.value()
        mult = self.mult_spin.value()

        if "None" in coord_style:
            pass  # no coordinate block — used for %compound / EndRun style jobs
        elif "xyzfile" in coord_style:
            xyz = getattr(self, "xyzfile_name_edit", None)
            xyz_name = xyz.text().strip() if xyz else ""
            if not xyz_name:
                xyz_name = "molecule.xyz"
            content.append(f"* xyzfile {charge} {mult} {xyz_name}")
        elif "Cartesian" in coord_style:
            content.append(f"* xyz {charge} {mult}")
            content.extend(coordinates_for_route(self.get_coords_lines(), "orca", kw))
            content.append("*")
        else:
            is_gzmt = "gzmt" in coord_style
            if is_gzmt:
                header = "* gzmt"
                zmat_lines = self.get_zmatrix_gzmt_lines()
            else:
                header = "* int"
                zmat_lines = self.get_zmatrix_standard_lines()

            if any("Error" in line for line in zmat_lines):
                content.append(
                    "# ERROR: Z-Matrix generation failed. Falling back to XYZ."
                )
                content.append(f"* xyz {charge} {mult}")
                content.extend(
                    coordinates_for_route(self.get_coords_lines(), "orca", kw)
                )
                content.append("*")
            else:
                content.append(f"{header} {charge} {mult}")
                content.extend(
                    coordinates_for_route(zmat_lines, "orca", kw, coord_style)
                )
                content.append("*")

        # 4. Post-Coordinate Blocks (%) - Move here
        adv_post = self.post_adv_edit.toPlainText().strip()
        if adv_post:
            content.append("")  # Spacer
            content.append(adv_post)

        # 5. Final Consolidation (Merge blocks, dedup MaxIter etc.)
        full_text = "\n".join(content)
        result = self.consolidate_orca_blocks(full_text)

        # 6. Second job — appended after consolidation so $new_job boundary is clean
        if (
            getattr(self, "second_job_enable", None)
            and self.second_job_enable.isChecked()
        ):
            second_content = self.generate_second_job_content()
            result = result.rstrip("\n") + "\n\n$new_job\n\n" + second_content + "\n"

        return result

    def consolidate_orca_blocks(self, text):
        """
        Merge redundant % blocks, deduplicate keywords, and ensure blank line spacing.
        Distinguishes between pre-coordinate and post-coordinate blocks.
        """
        lines = text.splitlines()

        # 1. Split into Pre-Coord, Coords, and Post-Coord zones
        # The coordinate section is "* xyz|int|gzmt c m" ... "*", or a single
        # "* xyzfile|pdbfile" line. A "*" line inside a block is not one.
        coord_start = -1
        coord_end = -1
        idx = 0
        while idx < len(lines):
            line = lines[idx]
            stripped = line.strip()
            if (
                stripped.startswith("%")
                and not orca_blocks.is_single_line_directive(stripped)
                and orca_blocks.one_liner_body(stripped) is None
            ):
                idx, _body = orca_blocks.read_block(lines, idx)
                continue
            m = re.match(
                r"^\s*\*\s*(xyzfile|pdbfile|xyz|int|internal|gzmt)\b",
                line,
                re.IGNORECASE,
            )
            if m:
                coord_start = idx
                coord_end = idx
                if m.group(1).lower() not in ("xyzfile", "pdbfile"):
                    for j in range(idx + 1, len(lines)):
                        if lines[j].split("#", 1)[0].strip() == "*":
                            coord_end = j
                            break
                break
            idx += 1

        if coord_start != -1:
            pre_lines = lines[:coord_start]
            coord_part = lines[coord_start : coord_end + 1]
            post_lines = lines[coord_end + 1 :]
        else:
            pre_lines = lines
            coord_part = []
            post_lines = []

        def parse_zone(zone_lines):
            comments = []
            headers = []
            pal = None
            maxcore = None
            blocks = {}
            others = []
            i = 0
            while i < len(zone_lines):
                line = zone_lines[i]
                s = line.strip()
                if not s:
                    i += 1
                    continue
                if s.startswith("#"):
                    comments.append(line)
                    i += 1
                    continue
                if s.startswith("!"):
                    headers.append(line)
                    i += 1
                    continue
                if s.lower().startswith("%pal"):
                    if " end" in s.lower() or s.lower().endswith("end"):
                        pal = s
                        i += 1
                    else:
                        pal = line
                        i += 1
                        while i < len(zone_lines):
                            pal += "\n" + zone_lines[i]
                            if zone_lines[i].split("#", 1)[0].strip().lower() == "end":
                                i += 1
                                break
                            i += 1
                    continue
                if s.lower().startswith("%maxcore"):
                    maxcore = s
                    i += 1
                    continue
                if orca_blocks.is_single_line_directive(s):
                    # %moinp "prev.gbw", %base "job", %pointcharges "x.pc",
                    # %compound "a.cmp" ... have no "end". Read as a block,
                    # one would swallow every following block up to their
                    # "end" and lose its own argument.
                    others.append(line)
                    i += 1
                    continue
                if s.startswith("%"):
                    # One-liner
                    m_single = re.match(r"^%(\w+)\s+(.*)\s+end", s, re.IGNORECASE)
                    if m_single:
                        bname = m_single.group(1).lower()
                        if bname not in blocks:
                            blocks[bname] = []
                        blocks[bname].append(m_single.group(2))
                        i += 1
                        continue
                    # Multi-liner
                    m_start = re.match(r"^%(\w+)", s, re.IGNORECASE)
                    if m_start:
                        bname = m_start.group(1).lower()
                        if bname not in blocks:
                            blocks[bname] = []
                        # Sub-blocks (Constraints ... end) are tracked by
                        # name, so their "end" closes them whatever its
                        # indentation.
                        i, body = orca_blocks.read_block(zone_lines, i)
                        blocks[bname].extend(body)
                        continue
                others.append(line)
                i += 1
            return comments, headers, pal, maxcore, blocks, others

        pre_c, pre_h, pre_pal, pre_mc, pre_b, pre_o = parse_zone(pre_lines)
        post_c, post_h, post_pal, post_mc, post_b, post_o = parse_zone(post_lines)

        # Merge blocks (Move post to pre if they share name, or keep separate?)
        # For simplicity and to satisfy "merge", we merge them.
        # But we keep track of which blocks should stay post-coord if they were ONLY there.
        final_pre_blocks = pre_b
        final_post_blocks = {}
        for bname in post_b:
            if bname in final_pre_blocks:
                final_pre_blocks[bname].extend(post_b[bname])
            else:
                final_post_blocks[bname] = post_b[bname]

        # Deduplicate keywords in merged blocks
        def dedup_block(bname, lines):
            d_keys = []
            if bname in ["scf", "geom"]:
                d_keys.append("maxiter")
            if bname in ["tddft", "cis"]:
                d_keys.append("nroots")
            if bname == "tddft":
                d_keys.extend(["maxdim", "iroot"])
            if not d_keys:
                return lines
            k_map = {}
            filtered = []
            for line in lines:
                m = re.match(
                    r"^\s*(" + "|".join(d_keys) + r")\b\s+(.*)$", line, re.IGNORECASE
                )
                if m:
                    k_map[m.group(1).lower()] = line
                else:
                    filtered.append(line)
            return list(k_map.values()) + filtered

        for bn in final_pre_blocks:
            final_pre_blocks[bn] = dedup_block(bn, final_pre_blocks[bn])
        for bn in final_post_blocks:
            final_post_blocks[bn] = dedup_block(bn, final_post_blocks[bn])

        # Deduplicate ! keywords
        def dedup_h(h_lines):
            res = []
            for line in h_lines:
                tokens = line.split()
                unique = []
                seen = set()
                # Remove redundant Opt if more specific keyword exists
                upper_tokens = [t.upper() for t in tokens]
                has_specific_opt = any(
                    ks in upper_tokens
                    for ks in ["TIGHTOPT", "VERYTIGHTOPT", "LOOSEOPT"]
                )
                for t in tokens:
                    tu = t.upper()
                    if tu == "!":
                        unique.append(t)
                    elif tu == "OPT" and has_specific_opt:
                        continue
                    elif tu not in seen:
                        unique.append(t)
                        seen.add(tu)
                res.append(" ".join(unique))
            return res

        final_h = dedup_h(pre_h + post_h)

        # Reconstruct
        def rebuild_zone(c, h, pal, mc, blocks, others):
            pieces = []

            # Combine comments, pal and maxcore into one piece to keep them connected
            header_p = []
            if c:
                header_p.append("\n".join(c))
            if pal:
                header_p.append(pal)
            if mc:
                header_p.append(mc)
            if header_p:
                pieces.append("\n".join(header_p))

            if h:
                pieces.append("\n".join(h))
            for bname in sorted(blocks.keys()):
                inner_content = "\n".join(blocks[bname])
                pieces.append(f"%{bname}\n{inner_content}\nend")
            if others:
                pieces.append("\n".join(others))
            return pieces

        final_pre_pieces = rebuild_zone(
            pre_c,
            final_h,
            pre_pal or post_pal,
            pre_mc or post_mc,
            final_pre_blocks,
            pre_o,
        )
        final_post_pieces = rebuild_zone(
            post_c, [], None, None, final_post_blocks, post_o
        )

        all_pieces = final_pre_pieces
        if coord_part:
            all_pieces.append("\n".join(coord_part))
        all_pieces.extend(final_post_pieces)

        return "\n\n".join(all_pieces).strip() + "\n"

    # --- Preset Management ---
    def load_presets_from_file(self):
        self.presets_data = {}
        if os.path.exists(SETTINGS_FILE):
            try:
                with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
                    self.presets_data = json.load(f)
            except Exception as e:
                logging.warning("Error loading presets: %s", e)

        if "Default" not in self.presets_data:
            self.presets_data["Default"] = {
                "nproc": 4,
                "maxcore": 2000,
                "route": "! B3LYP def2-SVP RIJCOSX Def2/J Opt Freq",
                "adv": "",
                "adv_post": "",
                "coord_format": "Cartesian (XYZ)",
            }

        if "Global" in self.presets_data:
            global_cfg = self.presets_data["Global"]
            if hasattr(self, "auto_suffix_cb") and "auto_suffix" in global_cfg:
                self.auto_suffix_cb.setChecked(global_cfg["auto_suffix"])
            if hasattr(self, "relay_tag_edit") and "relay_tag" in global_cfg:
                self.relay_tag_edit.setText(global_cfg["relay_tag"])
            if global_cfg.get("orca_version") in [int(v) for v in ORCA_VERSIONS]:
                self._orca_version_pref = global_cfg["orca_version"]

        self.update_preset_combo()

    def update_preset_combo(self):
        current = self.preset_combo.currentText()
        self.preset_combo.blockSignals(True)
        self.preset_combo.clear()

        # Add all presets except Global
        keys = [k for k in self.presets_data.keys() if k != "Global"]
        self.preset_combo.addItems(sorted(keys))
        if current in self.presets_data:
            self.preset_combo.setCurrentText(current)
        elif "Default" in self.presets_data:
            self.preset_combo.setCurrentText("Default")
        self.preset_combo.blockSignals(False)
        self.apply_selected_preset()

    def apply_selected_preset(self):
        name = self.preset_combo.currentText()
        if name not in self.presets_data:
            return
        data = self.presets_data[name]
        self.nproc_spin.setValue(data.get("nproc", 4))
        self.mem_spin.setValue(data.get("maxcore", 2000))
        self.keywords_edit.setText(
            data.get("route", "! B3LYP def2-SVP RIJCOSX Def2/J Opt Freq")
        )
        self.adv_edit.setPlainText(data.get("adv", ""))
        self.post_adv_edit.setPlainText(data.get("adv_post", ""))
        self.coord_format_combo.setCurrentText(
            data.get("coord_format", "Cartesian (XYZ)")
        )
        self.second_job_enable.setChecked(data.get("second_job_enabled", False))
        self.second_job_mem_spin.setValue(data.get("second_job_maxcore", 2000))
        self.second_job_keywords.setPlainText(
            data.get("second_job_keywords", "! DLPNO-CCSD(T) def2-TZVP TightSCF")
        )
        src = data.get("second_job_coord_src", "")
        if src:
            self.second_job_coord_src.setCurrentText(src)
        self.second_job_xyz_name.setText(data.get("second_job_xyz_name", ""))
        self.second_job_adv.setPlainText(data.get("second_job_adv", ""))
        self._restore_atom_basis(data.get("atom_basis", data.get("ghost_basis", {})))
        # Presets saved before the version selector have no field; those
        # leave the current/global version alone.
        if data.get("orca_version") in [int(v) for v in ORCA_VERSIONS]:
            self._orca_version_pref = data["orca_version"]
            builder = getattr(self, "builder_dialog", None)
            if builder is not None:
                builder.orca_version.setCurrentText(
                    f"ORCA {data['orca_version']}"
                )
        self._update_second_job_ui()

        self.update_preview()

    def save_preset_dialog(self):
        name, ok = QInputDialog.getText(self, "Save Preset", "Preset Name:")
        if ok and name:
            self.presets_data[name] = {
                "nproc": self.nproc_spin.value(),
                "maxcore": self.mem_spin.value(),
                "route": self.keywords_edit.toPlainText(),
                "adv": self.adv_edit.toPlainText(),
                "adv_post": self.post_adv_edit.toPlainText(),
                "coord_format": self.coord_format_combo.currentText(),
                "second_job_enabled": self.second_job_enable.isChecked(),
                "second_job_maxcore": self.second_job_mem_spin.value(),
                "second_job_keywords": self.second_job_keywords.toPlainText(),
                "second_job_coord_src": self.second_job_coord_src.currentText(),
                "second_job_xyz_name": self.second_job_xyz_name.text(),
                "second_job_adv": self.second_job_adv.toPlainText(),
                "atom_basis": {sym: list(val) for sym, val in self.atom_basis.items()},
                "orca_version": getattr(self, "_orca_version_pref", None)
                or int(ORCA_VERSIONS[0]),
            }
            self.save_presets_to_file()
            self.update_preset_combo()
            self.preset_combo.setCurrentText(name)

    def delete_preset(self):
        name = self.preset_combo.currentText()
        if name == "Default":
            QMessageBox.warning(self, "Warning", "Cannot delete Default preset.")
            return
        confirm = QMessageBox.question(self, "Confirm", f"Delete preset '{name}'?")
        if confirm == QMessageBox.StandardButton.Yes:
            del self.presets_data[name]
            self.save_presets_to_file()
            self.update_preset_combo()

    def save_presets_to_file(self):
        try:
            with open(SETTINGS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.presets_data, f, indent=4)
        except OSError as e:
            QMessageBox.warning(self, "Error", f"Failed to save presets: {e}")

    def save_global_settings(self):
        if not getattr(self, "ui_ready", False):
            return
        if not hasattr(self, "presets_data"):
            self.presets_data = {}
        if "Global" not in self.presets_data:
            self.presets_data["Global"] = {}
        if hasattr(self, "auto_suffix_cb"):
            self.presets_data["Global"]["auto_suffix"] = self.auto_suffix_cb.isChecked()
        if getattr(self, "_orca_version_pref", None) is not None:
            self.presets_data["Global"]["orca_version"] = self._orca_version_pref
        self.save_presets_to_file()

    # --- Charge/Mult Logic ---
    def calc_initial_charge_mult(self):
        """Auto-detect charge/mult from molecule. Always runs as requested."""
        if not self._resolve_live_mol():
            return

        try:
            self._charge_signature = _charge_signature(self.mol)
            try:
                charge = Chem.GetFormalCharge(self.mol)
            except Exception:
                charge = 0
            num_radical = sum(
                atom.GetNumRadicalElectrons() for atom in self.mol.GetAtoms()
            )
            mult = num_radical + 1
            self.charge_spin.setValue(int(charge))
            self.mult_spin.setValue(int(mult))
            self.validate_charge_mult()
        except Exception as _e:
            logging.warning("calc_initial_charge_mult failed: %s", _e)

    def validate_charge_mult(self):
        if not self._resolve_live_mol():
            return
        try:
            charge = self.charge_spin.value()
            mult = self.mult_spin.value()
            total_electrons = _electron_count(self.mol, charge)
            is_valid = (
                0 <= mult - 1 <= total_electrons
                and (total_electrons - mult + 1) % 2 == 0
            )
            if is_valid:
                self.charge_spin.setPalette(self.default_palette)
                self.mult_spin.setPalette(self.default_palette)
            else:
                p = self.charge_spin.palette()
                p.setColor(QPalette.ColorRole.Base, QColor("#FFDDDD"))
                p.setColor(QPalette.ColorRole.Text, Qt.GlobalColor.red)
                self.charge_spin.setPalette(p)
                self.mult_spin.setPalette(p)
            self.update_preview()
        except Exception as _e:
            logging.warning("validate_charge_mult failed: %s", _e)

    def _confirm_discard(self):
        """True when it is safe to close: saved, unchanged, or the user said so."""
        if not (self.current_inp_file and self._is_modified()):
            return True
        name = os.path.basename(self.current_inp_file)
        reply = QMessageBox.question(
            self,
            "Unsaved Changes",
            f'Save changes to "{name}"?',
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
        )
        if reply == QMessageBox.StandardButton.Save:
            self._save_current_file()
            return not self._is_modified()  # False when the save failed
        return reply != QMessageBox.StandardButton.Cancel

    def _stop_oniom_picking(self):
        """Close the layer dialog (detaching its picker) and remove the
        layer colors this dialog put on the host's 3D view."""
        self._close_oniom_layer_dialog()
        self.oniom_reset_colors()

    def _close_builder(self):
        if getattr(self, "builder_dialog", None) is not None and self.builder_dialog:
            self.builder_dialog.close()

    def closeEvent(self, event):
        if not self._confirm_discard():
            event.ignore()
            return
        # After the question, not before: cancelling the close used to leave the
        # builder window already shut behind a dialog that stayed open.
        self._close_builder()
        self._stop_oniom_picking()
        # Accepted rather than delegated: QDialog's own closeEvent calls
        # reject(), which now asks the same question again.
        event.accept()

    def _is_modified(self):
        """True when the current preview differs from the last-saved snapshot.

        Uses the in-memory snapshot for speed: it is called on every UI change,
        and on every repaint of the title bar.
        """
        if self.current_inp_file is None or self._saved_inp_content is None:
            return False
        return self.preview_text.toPlainText() != self._saved_inp_content

    def _update_title(self):
        base = f"{PLUGIN_NAME} v{PLUGIN_VERSION}"
        if getattr(self, "_project_detached", False):
            base += " — Detached input"
        if self.current_inp_file:
            name = os.path.basename(self.current_inp_file)
            dirty = " *" if self._is_modified() else ""
            self.setWindowTitle(f"{name}{dirty} — {base}")
        else:
            self.setWindowTitle(f"{base} *")

    def _save_current_file(self):
        """Overwrite current_inp_file with the current preview content."""
        if not self.current_inp_file:
            return
        try:
            content = self.preview_text.toPlainText()
            write_input(self.current_inp_file, content)
            self._saved_inp_content = content
            self._current_content = content
            self._update_title()
        except Exception as e:
            QMessageBox.critical(self, "Save Error", f"Could not save file:\n{e}")

    def _on_ctrl_s(self):
        if self.current_inp_file:
            self._save_current_file()
        else:
            self.save_file()  # show SaveAs dialog

    def accept(self):
        self._close_builder()
        super().accept()

    def reject(self):
        # Esc and the window's own Close both arrive here without a closeEvent,
        # so the unsaved-changes question has to be asked here too. It was not:
        # one press of Esc threw away an edited input file with no prompt at
        # all, while closing the same window with the X button asked.
        if not self._confirm_discard():
            return
        self._close_builder()
        self._stop_oniom_picking()
        super().reject()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            focused = self.focusWidget()
            if isinstance(focused, (QLineEdit, QComboBox, QSpinBox, QTextEdit)):
                focused.clearFocus()
                return
        super().keyPressEvent(event)
