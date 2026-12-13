import logging
import re

from PySide6 import QtCore
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QDialog,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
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
from rdkit.Chem import rdMolTransforms

from . import orca_blocks
from .constants import (
    ALL_ORCA_BASIS_SETS,
    ALL_ORCA_METHODS,
    ALPB_UNSUPPORTED_SOLVENTS,
    LEGACY_METHOD_ALIASES,
    ORCA_SEARCH_CATALOG,
    ORCA_VERSIONS,
    KeywordEntry,
    OrcaVersion,
    grid_keywords_for_version,
    keyword_available_in,
)
from .mixins import Dialog3DPickingMixin
from .wheel_guard import install_wheel_guard


def _restore_apply_button(button):
    try:
        button.setText("Apply")
    except RuntimeError:
        pass


def _bang_tokens(text):
    """Keywords on every '!' line of *text*, comments stripped."""
    tokens = []
    for line in (text or "").splitlines():
        s = line.strip()
        if s.startswith("!"):
            tokens.extend(s[1:].split("#", 1)[0].split())
    return tokens


# Simple keywords the builder wrote before 4.1.6 that ORCA does not have. The
# parser turns each into its control, which now writes the %-block form, so the
# old token must not be carried through as well.
_LEGACY_ROUTE_TOKENS = {"RAMAN", "POLARIZABILITY", "HYPERPOL", "EPR", "ZFS"}

_POPLE_NO_COMMA = re.compile(r"^(6-311?\+{0,2}G)\((\d?DF?)(\d?PD?)\)$", re.IGNORECASE)


def _modern_method_or_basis(token):
    """The ORCA spelling of a method or Pople basis written by an old version."""
    alias = LEGACY_METHOD_ALIASES.get(token.upper())
    if alias:
        return alias
    m = _POPLE_NO_COMMA.match(token)
    if m:
        return f"{m.group(1)}({m.group(2)},{m.group(3)})"
    return token


def _compute_route_residual(dialog, route):
    """Record what *route* has that the rebuilt route (preview_str) lost.

    The builder regenerates the route from its controls, so a keyword or a
    %-block line with no control (D3, UKS, DefGrid3, gCP(...), %scf MaxIter,
    ...) would otherwise vanish on OK. They are carried through verbatim.
    """
    dialog._route_passthrough = []
    dialog._route_passthrough_blocks = []
    rebuilt = getattr(dialog, "preview_str", "") or ""

    have = {t.upper() for t in _bang_tokens(rebuilt)}
    for token in _bang_tokens(route):
        if token.upper() in ("CALCFC", "CALCHESS") and "Calc_Hess true" in rebuilt:
            continue
        if token.upper() in _LEGACY_ROUTE_TOKENS:
            continue
        if _modern_method_or_basis(token).upper() in have:
            continue
        if token.upper() not in have and token not in dialog._route_passthrough:
            dialog._route_passthrough.append(token)

    rebuilt_units = {}
    for name, header, units in orca_blocks.iter_blocks(rebuilt):
        keys = rebuilt_units.setdefault(name, set())
        for unit in units if units is not None else [[header]]:
            keys.add(orca_blocks.unit_key(unit))

    for name, header, units in orca_blocks.iter_blocks(route):
        keys = rebuilt_units.get(name, set())
        if units is None:
            if orca_blocks.unit_key([header]) not in keys:
                dialog._route_passthrough_blocks.append(header.strip())
            continue
        missing = [u for u in units if orca_blocks.unit_key(u) not in keys]
        if missing:
            body = "\n".join(line for unit in missing for line in unit)
            dialog._route_passthrough_blocks.append(f"%{name}\n{body}\nend")


def _restrict_solvents_to_model(dialog, model):
    """Grey out the solvents ALPB lacks, and leave none of them selected."""
    is_alpb = model == "ALPB"
    items = getattr(dialog.solvent, "model", lambda: None)()
    if items is not None and hasattr(items, "item"):
        for i in range(dialog.solvent.count()):
            item = items.item(i)
            if item is not None:
                item.setEnabled(
                    not (is_alpb and item.text() in ALPB_UNSUPPORTED_SOLVENTS)
                )
    if is_alpb and dialog.solvent.currentText() in ALPB_UNSUPPORTED_SOLVENTS:
        dialog.solvent.setCurrentText("Water")


def _set_combo_item_enabled(combo, text, enabled):
    """Grey out one combo item, the way _restrict_solvents_to_model does."""
    model = combo.model() if hasattr(combo, "model") else None
    if model is None or not hasattr(model, "item"):
        return
    for i in range(combo.count()):
        item = model.item(i)
        if item is not None and combo.itemText(i) == text:
            item.setEnabled(enabled)


class OrcaKeywordBuilderDialog(Dialog3DPickingMixin, QDialog):
    """
    Dialog to construct the ORCA Job keywords line.
    """

    def __init__(
        self, parent=None, current_route="", mol=None, main_window=None,
        orca_version=None, blocks_text="", post_blocks_text="",
    ):
        QDialog.__init__(self, parent)
        Dialog3DPickingMixin.__init__(self)
        self.setWindowTitle("ORCA Keyword Builder")
        self.resize(800, 700)
        self.setModal(False)
        self.ui_ready = False
        self.current_route = current_route
        self.mol = mol
        self.main_window = main_window
        self.selected_atoms = []
        # Preserve searchable keywords that have no dedicated UI control.
        self._search_extra_keywords = []
        # What parse_route read but no control can express: route keywords
        # and %-block content carried through verbatim, so rebuilding the
        # route never drops them.
        self._route_passthrough = []
        self._route_passthrough_blocks = []
        self.constraints = []  # List of (type, indices, value, start, end, steps, is_scan)
        # Names of block templates inserted during this session; the
        # main dialog reacts to %compound on accept.
        self.inserted_block_templates = []
        # Job types whose required block was already on offer; see
        # _auto_insert_blocks_for_job_type.
        self._auto_insert_seen_triggers = set()
        self.setup_ui()
        self.set_blocks_texts(blocks_text, post_blocks_text)
        if orca_version is not None:
            # Before parse_route, so its grid matching sees this
            # version's Grid combo items.
            self.orca_version.setCurrentText(f"ORCA {int(orca_version)}")
        self.parse_route(current_route)

        # Connect tab change to picking trigger
        self.tabs.currentChanged.connect(self.on_tab_changed)

    def setup_ui(self):
        layout = QVBoxLayout()

        # Target ORCA major version. Search-tab entries the selected
        # version does not accept are greyed and labelled, not hidden;
        # version-dependent controls re-offer their options. Stored and
        # restored with the other combos by store_state()/restore_state().
        version_row = QHBoxLayout()
        version_row.addWidget(QLabel("ORCA version:"))
        self.orca_version = QComboBox()
        self.orca_version.addItems([f"ORCA {int(v)}" for v in ORCA_VERSIONS])
        self.orca_version.setToolTip(
            "Keywords only some ORCA versions accept are greyed in the "
            "Search tab (e.g. Grid5 is ORCA 4 only, GOAT is ORCA 6+)"
        )
        self.orca_version.currentIndexChanged.connect(self._apply_orca_version)
        version_row.addWidget(self.orca_version)
        version_row.addStretch()
        layout.addLayout(version_row)

        self.tabs = QTabWidget()

        # --- Tab 1: Job Type ---
        self.tab_job = QWidget()
        self.setup_job_tab()
        self.tabs.addTab(self.tab_job, "Job Type")

        # --- Tab 2: Method & Basis ---
        self.tab_method = QWidget()
        self.setup_method_tab()
        self.tabs.addTab(self.tab_method, "Method/Basis")

        # --- Tab 3: Solvation & Disp ---
        self.tab_solvation = QWidget()
        self.setup_solvation_tab()
        self.tabs.addTab(self.tab_solvation, "Solvation/Dispersion")

        # --- Tab 4: TD-DFT ---
        self.tab_tddft = QWidget()
        self.setup_tddft_tab()
        self.tabs.addTab(self.tab_tddft, "TD-DFT")

        # --- Tab 5: Constraints/Scan ---
        self.tab_constraints = QWidget()
        self.setup_constraints_tab()
        self.tabs.addTab(self.tab_constraints, "Constraints/Scan")

        # --- Tab 6: Advanced (formerly Properties) ---
        self.tab_props = QWidget()
        self.setup_props_tab()
        self.tabs.addTab(self.tab_props, "Advanced")

        # --- Tab 7: Blocks ---
        self.tab_blocks = QWidget()
        self.setup_blocks_tab()
        self.tabs.addTab(self.tab_blocks, "Blocks")

        # --- Tab 8: Search ---
        self.tab_search = QWidget()
        if hasattr(self, "setup_search_tab"):
            self.setup_search_tab()
        self.tabs.addTab(self.tab_search, "Search")

        layout.addWidget(self.tabs)

        # --- Preview ---
        preview_group = QGroupBox("Keyword Preview")
        preview_layout = QVBoxLayout()
        self.preview_label = QLabel()
        self.preview_label.setWordWrap(True)
        self.preview_label.setStyleSheet(
            "font-weight: bold; color: blue; font-size: 14px;"
        )
        preview_layout.addWidget(self.preview_label)
        preview_group.setLayout(preview_layout)
        layout.addWidget(preview_group)

        # --- Buttons ---
        btn_layout = QHBoxLayout()
        self.btn_cancel = QPushButton("Close")
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_cancel.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )

        self.btn_ok = QPushButton("Apply")
        self.btn_ok.clicked.connect(self.accept)
        self.btn_ok.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )

        btn_layout.addWidget(self.btn_cancel)
        btn_layout.addWidget(self.btn_ok)
        layout.addLayout(btn_layout)

        self.setLayout(layout)

        self.connect_signals()
        self.ui_ready = True
        self.update_ui_state()  # Initial UI state update
        self.update_preview()

    def _capture_constraints(self):
        data = []
        for r in range(self.constraint_table.rowCount()):
            c_type = self.constraint_table.item(r, 0).text()
            idx_str = self.constraint_table.item(r, 1).text()
            val = self.constraint_table.item(r, 2).text()
            chk_widget = self.constraint_table.cellWidget(r, 3)
            is_scan = (
                chk_widget.findChild(QCheckBox).isChecked() if chk_widget else False
            )
            start = self.constraint_table.item(r, 4).text()
            end = self.constraint_table.item(r, 5).text()
            steps = self.constraint_table.item(r, 6).text()
            data.append((c_type, idx_str, val, is_scan, start, end, steps))
        return data

    def _restore_constraints(self, data):
        self.constraint_table.setRowCount(0)
        for row_data in data:
            c_type, idx_str, val, is_scan, start, end, steps = row_data
            row = self.constraint_table.rowCount()
            self.constraint_table.insertRow(row)

            def create_centered_item(text):
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                return item

            self.constraint_table.setItem(row, 0, create_centered_item(c_type))
            self.constraint_table.setItem(row, 1, create_centered_item(idx_str))
            self.constraint_table.setItem(row, 2, create_centered_item(val))

            chk_scan = QCheckBox()
            chk_scan.setChecked(is_scan)
            chk_widget = QWidget()
            chk_layout = QHBoxLayout(chk_widget)
            chk_layout.addWidget(chk_scan)
            chk_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            chk_layout.setContentsMargins(0, 0, 0, 0)
            self.constraint_table.setCellWidget(row, 3, chk_widget)

            self.constraint_table.setItem(row, 4, create_centered_item(start))
            self.constraint_table.setItem(row, 5, create_centered_item(end))
            self.constraint_table.setItem(row, 6, create_centered_item(steps))

            def sync_scan_state(r=row, chk=chk_scan):
                self.on_scan_checkbox_state_changed(r, chk)
                self.update_preview()

            chk_scan.stateChanged.connect(sync_scan_state)
            sync_scan_state()

    def store_state(self):
        self._saved_state = {}
        for name, widget in self.__dict__.items():
            if isinstance(widget, QComboBox):
                self._saved_state[name] = widget.currentText()
            elif isinstance(widget, QCheckBox):
                self._saved_state[name] = widget.isChecked()
            elif isinstance(widget, QSpinBox):
                self._saved_state[name] = widget.value()
        self._saved_constraints = self._capture_constraints()
        self._saved_extra_keywords = list(
            getattr(self, "_search_extra_keywords", [])
        )
        self._saved_passthrough = list(getattr(self, "_route_passthrough", []))
        self._saved_passthrough_blocks = list(
            getattr(self, "_route_passthrough_blocks", [])
        )
        if hasattr(self, "blocks_edit"):
            self._saved_blocks = (self.get_blocks(), self.get_post_blocks())
            self._saved_inserted_templates = list(
                self.inserted_block_templates
            )

    def restore_state(self):
        if getattr(self, "_saved_state", None) is None:
            return
        self.ui_ready = False
        version_widget = getattr(self, "orca_version", None)
        if version_widget is not None and "orca_version" in self._saved_state:
            version_widget.blockSignals(True)
            version_widget.setCurrentText(self._saved_state["orca_version"])
            version_widget.blockSignals(False)
            self._apply_orca_version()
        for name, val in self._saved_state.items():
            if name == "orca_version":
                continue
            widget = getattr(self, name, None)
            if not widget:
                continue
            if isinstance(widget, QComboBox):
                widget.setCurrentText(val)
            elif isinstance(widget, QCheckBox):
                widget.setChecked(val)
            elif isinstance(widget, QSpinBox):
                widget.setValue(val)
        if getattr(self, "_saved_constraints", None) is not None:
            self._restore_constraints(self._saved_constraints)
        if getattr(self, "_saved_extra_keywords", None) is not None:
            self._search_extra_keywords = list(self._saved_extra_keywords)
            self._route_passthrough = list(self._saved_passthrough)
            self._route_passthrough_blocks = list(
                self._saved_passthrough_blocks
            )
        if getattr(self, "_saved_blocks", None) is not None:
            self.set_blocks_texts(*self._saved_blocks)
            self.inserted_block_templates = list(
                getattr(self, "_saved_inserted_templates", [])
            )
        self.ui_ready = True
        self.update_preview()

    def orca_version_value(self):
        """Selected ORCA major version, as an int."""
        return int(self._selected_orca_version())

    def _selected_orca_version(self):
        combo = getattr(self, "orca_version", None)
        if combo is not None:
            for version in ORCA_VERSIONS:
                if combo.currentText() == f"ORCA {int(version)}":
                    return version
        return ORCA_VERSIONS[0]

    def _apply_orca_version(self, *_signal_args):
        """Re-offer the version-dependent controls for the selected ORCA.

        A selection the new version does not accept is not dropped: it
        moves to the extra keywords, so it stays in the route as typed
        and the user decides whether to keep it.
        """
        version = self._selected_orca_version()
        self._applying_orca_version = True
        try:
            self._apply_orca_version_controls(version)
        finally:
            self._applying_orca_version = False

    def _apply_orca_version_controls(self, version):
        grid_items = ["Default"] + grid_keywords_for_version(version)
        if [self.grid_combo.itemText(i) for i in range(self.grid_combo.count())] != (
            grid_items
        ):
            current_grid = self.grid_combo.currentText()
            if current_grid not in grid_items:
                if current_grid != "Default":
                    self._add_search_keyword(current_grid)
                current_grid = "Default"
            self.grid_combo.blockSignals(True)
            self.grid_combo.clear()
            self.grid_combo.addItems(grid_items)
            self.grid_combo.setCurrentText(current_grid)
            self.grid_combo.blockSignals(False)

        d4_ok = keyword_available_in("D4", version)
        _set_combo_item_enabled(self.dispersion, "D4", d4_ok)
        if not d4_ok and self.dispersion.currentText() == "D4":
            self._add_search_keyword("D4")
            self.dispersion.setCurrentText("None")

        goat_ok = keyword_available_in("GOAT", version)
        _set_combo_item_enabled(self.job_type, "GOAT (Global Search)", goat_ok)
        if not goat_ok and "GOAT" in self.job_type.currentText():
            self._add_search_keyword("GOAT")
            self.job_type.setCurrentText("Single Point Energy (SP)")

        for pno in ("NormalPNO/2026", "TightPNO/2026"):
            pno_ok = keyword_available_in(pno, version)
            _set_combo_item_enabled(self.pno_preset, pno, pno_ok)
            if not pno_ok and self.pno_preset.currentText() == pno:
                self._add_search_keyword(pno)
                self.pno_preset.setCurrentText("Default")

        self._reclaim_extra_keywords(version)
        if hasattr(self, "search_table"):
            self._recolor_search_table()
        if hasattr(self, "block_table"):
            self._refresh_block_templates()
        if getattr(self, "ui_ready", False):
            self.update_preview()

    # Keyword families a control owns. A copy parked in the extra
    # keywords by a version switch must not outlive the control
    # accepting it again, or a new selection in that control.
    _EXTRA_FAMILIES = {
        "grid": {"grid4", "grid5", "grid6", "defgrid1", "defgrid2", "defgrid3"},
        "dispersion": {"d4"},
        "solvation": set(),  # ALPB(...) matched by prefix below
        "job": {"goat"},
        "pno": {"normalpno/2026", "tightpno/2026"},
    }

    @classmethod
    def _extra_family(cls, keyword):
        folded = keyword.casefold()
        if folded.startswith("alpb("):
            return "solvation"
        for family, members in cls._EXTRA_FAMILIES.items():
            if folded in members:
                return family
        return None

    def _drop_extra_family(self, family):
        extra = getattr(self, "_search_extra_keywords", None)
        if extra:
            self._search_extra_keywords = [
                kw for kw in extra if self._extra_family(kw) != family
            ]

    def _on_control_family_changed(self, family):
        # A new selection supersedes any parked copy of that family.
        if getattr(self, "ui_ready", False) and not getattr(
            self, "_applying_orca_version", False
        ):
            self._drop_extra_family(family)

    def _reclaim_extra_keywords(self, version):
        """Move parked keywords back into controls that accept them."""
        extra = getattr(self, "_search_extra_keywords", [])
        if not extra:
            return
        for keyword in list(extra):
            family = self._extra_family(keyword)
            if family is None or not keyword_available_in(keyword, version):
                continue
            reclaimed = False
            if family == "grid" and self.grid_combo.currentText() == "Default":
                for i in range(self.grid_combo.count()):
                    if self.grid_combo.itemText(i).casefold() == keyword.casefold():
                        self.grid_combo.blockSignals(True)
                        self.grid_combo.setCurrentIndex(i)
                        self.grid_combo.blockSignals(False)
                        reclaimed = True
            elif family == "dispersion" and self.dispersion.currentText() == "None":
                self.dispersion.blockSignals(True)
                self.dispersion.setCurrentText("D4")
                self.dispersion.blockSignals(False)
                reclaimed = True
            elif family == "solvation" and self.solv_model.currentText() == "None":
                solvent = keyword[keyword.index("(") + 1 :].rstrip(")")
                self.solv_model.blockSignals(True)
                self.solv_model.setCurrentText("ALPB")
                if self.solvent.findText(solvent) >= 0:
                    self.solvent.setCurrentText(solvent)
                self.solv_model.blockSignals(False)
                reclaimed = True
            elif family == "job" and "GOAT" not in self.job_type.currentText():
                if self.job_type.currentText() == "Single Point Energy (SP)":
                    self.job_type.blockSignals(True)
                    self.job_type.setCurrentText("GOAT (Global Search)")
                    self.job_type.blockSignals(False)
                    reclaimed = True
            elif family == "pno" and self.pno_preset.currentText() == "Default":
                self.pno_preset.blockSignals(True)
                self.pno_preset.setCurrentText(keyword)
                self.pno_preset.blockSignals(False)
                reclaimed = True
            if reclaimed:
                self._search_extra_keywords.remove(keyword)

    def get_inferred_category(self, text):
        if not text:
            return "All Methods"
        text_upper = text.upper()
        if text_upper.startswith("LIBXC("):
            return "DFT (GGA/Hybrid/Meta)"

        if text_upper in [
            m.upper()
            for m in [
                "CAM-B3LYP",
                "LC-PBE",
                "wB97",
                "wB97M-V",
                "wB97X",
                "wB97X-D3",
                "wB97X-D4",
                "wB97X-V",
            ]
        ]:
            return "DFT (Range-Separated)"
        elif text_upper in [
            m.upper()
            for m in [
                "B2GP-PLYP",
                "B2PLYP",
                "DSD-BLYP",
                "DSD-PBEP86",
                "mPW2PLYP",
                "PWPB95",
            ]
        ]:
            return "DFT (Double Hybrid)"
        elif text_upper in [
            m.upper()
            for m in [
                "B3LYP",
                "B3PW91",
                "B97-3c",
                "B97M-V",
                "BHandHLYP",
                "BLYP",
                "BP",
                "BP86",
                "M06",
                "M062X",
                "M06L",
                "MN15",
                "O3LYP",
                "OPBE",
                "PBE",
                "PBE0",
                "PBEh-3c",
                "PW91",
                "r2SCAN",
                "r2SCAN-3c",
                "revPBE",
                "revPBE0",
                "SCANfunc",
                "TPSS",
                "TPSSh",
                "X3LYP",
            ]
        ]:
            return "DFT (GGA/Hybrid/Meta)"
        elif text_upper in [
            m.upper()
            for m in [
                "HF",
                "MP2",
                "MP3",
                "DLPNO-MP2",
                "DLPNO-SCS-MP2",
                "DLPNO-SOS-MP2",
                "F12-DLPNO-MP2",
                "F12-MP2",
                "F12-RI-MP2",
                "F12/D-DLPNO-MP2",
                "F12/D-RI-MP2",
                "OO-RI-MP2",
                "OO-RI-SCS-MP2",
                "OO-RI-SOS-MP2",
                "RI-MP2",
                "RI-SCS-MP2",
                "RI-SOS-MP2",
                "ROCIS",
                "ROHF",
                "SCS-MP2",
                "SCS-MP3",
                "UHF",
            ]
        ]:
            return "Wavefunction (HF/MP2)"
        elif text_upper in [
            m.upper()
            for m in [
                "ACPF",
                "AQCC",
                "BD",
                "CCSD",
                "CCSD(T)",
                "CCSD(T)-F12",
                "CCSD(T)-F12/RI",
                "CCSD(T)-F12D/RI",
                "CCSD-F12",
                "CCSD-F12/RI",
                "CCSD-F12D/RI",
                "CEPA/1",
                "CEPA/2",
                "CEPA/3",
                "DLPNO-CCSD",
                "DLPNO-CCSD(T)",
                "DLPNO-CCSD(T)-F12",
                "DLPNO-CCSD(T)-F12/D",
                "DLPNO-CCSD(T1)",
                "DLPNO-CCSD(T1)-F12",
                "DLPNO-CCSD(T1)-F12/D",
                "DLPNO-CCSD-F12",
                "DLPNO-CCSD-F12/D",
                "bt-PNO-EOM-CCSD",
                "EA-EOM-CCSD",
                "EOM-CCSD",
                "IP-EOM-CCSD",
                "NCEPA/1",
                "NCPF/1",
                "QCISD",
                "QCISD(T)",
                "QCISD(T)-F12",
                "QCISD(T)-F12/RI",
                "QCISD-F12",
                "QCISD-F12/RI",
                "RI-CEPA/1-F12",
                "STEOM-CCSD",
                "STEOM-DLPNO-CCSD",
            ]
        ]:
            return "Wavefunction (Coupled Cluster)"
        elif text_upper in [
            m.upper() for m in ["CASSCF", "NEVPT2", "DLPNO-NEVPT2", "MRCI"]
        ]:
            return "Wavefunction (Multireference)"
        elif text_upper in [
            m.upper()
            for m in [
                "AM1",
                "GFN-FF",
                "GFN0-XTB",
                "GFN1-XTB",
                "GFN2-XTB",
                "MNDO",
                "NATIVE-GFN-XTB",
                "NATIVE-GFN1-XTB",
                "NATIVE-GFN2-XTB",
                "NATIVE-spGFN-XTB",
                "NATIVE-spGFN1-XTB",
                "NATIVE-spGFN2-XTB",
                "NATIVE-spXTB",
                "NATIVE-spXTB1",
                "NATIVE-spXTB2",
                "NATIVE-XTB",
                "NATIVE-XTB1",
                "NATIVE-XTB2",
                "PM3",
                "XTB",
                "XTB0",
                "XTB1",
                "XTB2",
                "XTBFF",
                "ZINDO/1",
                "ZINDO/2",
                "ZINDO/S",
                "ZNDDO/1",
                "ZNDDO/2",
            ]
        ]:
            return "Semi-Empirical"

        return "All Methods"

    def setup_method_tab(self):
        layout = QFormLayout()

        self.method_type = QComboBox()
        self.method_type.addItems(
            [
                "DFT (GGA/Hybrid/Meta)",
                "DFT (Range-Separated)",
                "DFT (Double Hybrid)",
                "Wavefunction (HF/MP2)",
                "Wavefunction (Coupled Cluster)",
                "Wavefunction (Multireference)",
                "Semi-Empirical",
                "All Methods",
            ]
        )
        self.method_type.currentIndexChanged.connect(self.update_method_list)
        layout.addRow("Method Type:", self.method_type)

        self.method_name = QComboBox()
        self.method_name.setEditable(True)
        m_completer = QCompleter(ALL_ORCA_METHODS, self)
        m_completer.setCaseSensitivity(QtCore.Qt.CaseSensitivity.CaseInsensitive)
        m_completer.setFilterMode(QtCore.Qt.MatchFlag.MatchContains)
        self.method_name.setCompleter(m_completer)
        self.update_method_list()
        layout.addRow("Method:", self.method_name)

        self.basis_set = QComboBox()
        self.basis_set.setEditable(True)
        self.basis_set.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        basis_groups = [
            "--- Karlsruhe (Def2) ---",
            "def2-SV(P)",
            "def2-SVP",
            "def2-TZVP",
            "def2-QZVP",
            "def2-SVPD",
            "def2-TZVPD",
            "def2-QZVPD",
            "ma-def2-SVP",
            "ma-def2-TZVP",
            "ma-def2-QZVP",
            "def2-TZVPP",
            "def2-QZVPP",
            "def2-TZVPPD",
            "def2-QZVPPD",
            "--- Dunning (cc-pV) ---",
            "cc-pVDZ",
            "cc-pVTZ",
            "cc-pVQZ",
            "cc-pV5Z",
            "aug-cc-pVDZ",
            "aug-cc-pVTZ",
            "aug-cc-pVQZ",
            "aug-cc-pV5Z",
            "--- Pople ---",
            "6-31G",
            "6-31G*",
            "6-311G",
            "6-311G*",
            "6-311G**",
            "6-31+G*",
            "6-311+G**",
            "6-31++G**",
            "--- Jensen (pc) ---",
            "pc-0",
            "pc-1",
            "pc-2",
            "pc-3",
            "aug-pc-1",
            "aug-pc-2",
            "--- Other ---",
            "EPR-II",
            "EPR-III",
            "IGLO-II",
            "IGLO-III",
        ]
        self.basis_set.addItems(basis_groups)
        b_completer = QCompleter(ALL_ORCA_BASIS_SETS, self)
        b_completer.setCaseSensitivity(QtCore.Qt.CaseSensitivity.CaseInsensitive)
        b_completer.setFilterMode(QtCore.Qt.MatchFlag.MatchContains)
        self.basis_set.setCompleter(b_completer)
        self.basis_set.setCurrentText("def2-SVP")
        layout.addRow("Basis Set:", self.basis_set)

        # Auxiliary Basis (RI/RIJCOSX)
        self.aux_basis = QComboBox()
        self.aux_basis.addItems(
            ["Auto (Def2/J, etc)", "None", "Def2/J", "Def2/JK", "AutoAux"]
        )
        layout.addRow("Aux Basis (RI):", self.aux_basis)

        self.cabs_basis = QComboBox()
        self.cabs_basis.addItems(
            [
                "None",
                "cc-pVDZ-F12-CABS",
                "cc-pVTZ-F12-CABS",
                "cc-pVQZ-F12-CABS",
            ]
        )
        layout.addRow("CABS Basis (F12):", self.cabs_basis)

        self.tab_method.setLayout(layout)

    def update_method_list(self):
        mtype = self.method_type.currentText()
        current_text = self.method_name.currentText()

        self.method_name.blockSignals(True)
        self.method_name.clear()

        if "GGA/Hybrid" in mtype:
            self.method_name.addItems(
                [
                    "B3LYP",
                    "B3PW91",
                    "B97-3c",
                    "B97M-V",
                    "BHandHLYP",
                    "BLYP",
                    "BP",
                    "BP86",
                    "M06",
                    "M062X",
                    "M06L",
                    "MN15",
                    "O3LYP",
                    "OPBE",
                    "PBE",
                    "PBE0",
                    "PBEh-3c",
                    "PW91",
                    "r2SCAN",
                    "r2SCAN-3c",
                    "revPBE",
                    "revPBE0",
                    "SCANfunc",
                    "TPSS",
                    "TPSSh",
                    "X3LYP",
                ]
            )
        elif "Range-Separated" in mtype:
            self.method_name.addItems(
                [
                    "CAM-B3LYP",
                    "LC-PBE",
                    "wB97",
                    "wB97M-V",
                    "wB97X",
                    "wB97X-D3",
                    "wB97X-D4",
                    "wB97X-V",
                ]
            )
        elif "Double Hybrid" in mtype:
            self.method_name.addItems(
                [
                    "B2GP-PLYP",
                    "B2PLYP",
                    "DSD-BLYP",
                    "DSD-PBEP86",
                    "mPW2PLYP",
                    "PWPB95",
                ]
            )
        elif "HF/MP2" in mtype:
            self.method_name.addItems(
                [
                    "HF",
                    "ROHF",
                    "UHF",
                    "MP2",
                    "MP3",
                    "ROCIS",
                    "DLPNO-MP2",
                    "DLPNO-SCS-MP2",
                    "DLPNO-SOS-MP2",
                    "F12-DLPNO-MP2",
                    "F12-MP2",
                    "F12-RI-MP2",
                    "F12/D-DLPNO-MP2",
                    "F12/D-RI-MP2",
                    "OO-RI-MP2",
                    "OO-RI-SCS-MP2",
                    "OO-RI-SOS-MP2",
                    "RI-MP2",
                    "RI-SCS-MP2",
                    "RI-SOS-MP2",
                    "SCS-MP2",
                    "SCS-MP3",
                ]
            )
        elif "Coupled Cluster" in mtype:
            self.method_name.addItems(
                [
                    "CCSD",
                    "CCSD(T)",
                    "DLPNO-CCSD",
                    "DLPNO-CCSD(T)",
                    "DLPNO-CCSD(T1)",
                    "EOM-CCSD",
                    "bt-PNO-EOM-CCSD",
                    "IP-EOM-CCSD",
                    "EA-EOM-CCSD",
                    "STEOM-CCSD",
                    "STEOM-DLPNO-CCSD",
                    "CCSD(T)-F12",
                    "CCSD(T)-F12/RI",
                    "CCSD(T)-F12D/RI",
                    "CCSD-F12",
                    "CCSD-F12/RI",
                    "CCSD-F12D/RI",
                    "DLPNO-CCSD(T)-F12",
                    "DLPNO-CCSD(T)-F12/D",
                    "DLPNO-CCSD(T1)-F12",
                    "DLPNO-CCSD(T1)-F12/D",
                    "DLPNO-CCSD-F12",
                    "DLPNO-CCSD-F12/D",
                    "ACPF",
                    "AQCC",
                    "BD",
                    "CEPA/1",
                    "CEPA/2",
                    "CEPA/3",
                    "NCEPA/1",
                    "NCPF/1",
                    "QCISD",
                    "QCISD(T)",
                    "QCISD(T)-F12",
                    "QCISD(T)-F12/RI",
                    "QCISD-F12",
                    "QCISD-F12/RI",
                    "RI-CEPA/1-F12",
                ]
            )
        elif "Multireference" in mtype:
            self.method_name.addItems(["CASSCF", "NEVPT2", "DLPNO-NEVPT2", "MRCI"])
        elif "Semi-Empirical" in mtype:
            self.method_name.addItems(
                [
                    "AM1",
                    "GFN-FF",
                    "GFN0-XTB",
                    "GFN1-XTB",
                        "GFN2-XTB",
                        "MNDO",
                    "NATIVE-GFN-XTB",
                    "NATIVE-GFN1-XTB",
                    "NATIVE-GFN2-XTB",
                    "NATIVE-spGFN-XTB",
                    "NATIVE-spGFN1-XTB",
                    "NATIVE-spGFN2-XTB",
                    "NATIVE-spXTB",
                    "NATIVE-spXTB1",
                    "NATIVE-spXTB2",
                    "NATIVE-XTB",
                    "NATIVE-XTB1",
                    "NATIVE-XTB2",
                    "PM3",
                    "XTB",
                    "XTB0",
                    "XTB1",
                    "XTB2",
                    "XTBFF",
                    "ZINDO/1",
                    "ZINDO/2",
                    "ZINDO/S",
                    "ZNDDO/1",
                    "ZNDDO/2",
                ]
            )
        elif mtype == "All Methods":
            self.method_name.addItems(ALL_ORCA_METHODS)

        if mtype == "All Methods":
            if current_text:
                self.method_name.setCurrentText(current_text)
        else:
            if self.method_name.count() > 0:
                self.method_name.setCurrentIndex(0)

        self.method_name.blockSignals(False)
        self.update_ui_state()
        self.update_preview()

    def setup_job_tab(self):
        layout = QVBoxLayout()

        self.job_type = QComboBox()
        self.job_type.addItems(
            [
                "Optimization + Freq (Opt Freq)",
                "Optimization Only (Opt)",
                "Optimize H Only (OptH)",
                "Frequency Only (Freq)",
                "Single Point Energy (SP)",
                "NMR",
                "Scan (Relaxed Surface)",
                "Transition State Opt (OptTS)",
                "GOAT (Global Search)",
                "NEB (Nudged Elastic Band)",
                "MD (Molecular Dynamics)",
                "IRC (Intrinsic Reaction Coordinate)",
                "EnGrad (Single Point + Gradient)",
                "NumGrad (Numerical Gradient)",
                "ESD(ABS) (Vibronic Absorption)",
                "ESD(FLUOR) (Vibronic Fluorescence)",
            ]
        )
        layout.addWidget(QLabel("Job Task:"))
        layout.addWidget(self.job_type)
        self.job_type.currentIndexChanged.connect(self.update_ui_state)
        self.job_type.currentIndexChanged.connect(
            self._auto_insert_blocks_for_job_type
        )

        # NEB sub-panel (visible only when NEB job is selected)
        self.neb_group = QGroupBox("NEB Variant")
        neb_vbox = QVBoxLayout()
        self.neb_variant = QComboBox()
        self.neb_variant.addItems(
            [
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
            ]
        )
        self.neb_variant.currentIndexChanged.connect(self.update_preview)
        neb_vbox.addWidget(self.neb_variant)
        self.neb_group.setLayout(neb_vbox)
        self.neb_group.setVisible(False)
        layout.addWidget(self.neb_group)

        # SCF Options (Moved to below Task)
        self.scf_group = QGroupBox("SCF Convergence")
        scf_layout = QGridLayout()

        self.scf_sloppy = QCheckBox("Sloppy")
        self.scf_loose = QCheckBox("Loose")
        self.scf_normal = QCheckBox("Normal")
        self.scf_strong = QCheckBox("Strong")
        self.scf_tight = QCheckBox("Tight")
        self.scf_verytight = QCheckBox("VeryTight")
        self.scf_extreme = QCheckBox("Extreme")
        self.scf_slowconv = QCheckBox("SlowConv")
        self.scf_veryslowconv = QCheckBox("VerySlowConv")

        # Row 1
        scf_layout.addWidget(self.scf_sloppy, 0, 0)
        scf_layout.addWidget(self.scf_loose, 0, 1)
        scf_layout.addWidget(self.scf_normal, 0, 2)
        scf_layout.addWidget(self.scf_strong, 0, 3)
        # Row 2
        scf_layout.addWidget(self.scf_tight, 1, 0)
        scf_layout.addWidget(self.scf_verytight, 1, 1)
        scf_layout.addWidget(self.scf_extreme, 1, 2)
        # Row 3: damping helpers (orthogonal to threshold)
        scf_layout.addWidget(self.scf_slowconv, 2, 0)
        scf_layout.addWidget(self.scf_veryslowconv, 2, 1)

        self.scf_group.setLayout(scf_layout)
        layout.addWidget(self.scf_group)

        # Opt Options
        self.opt_group = QGroupBox("Optimization Options")
        opt_layout = QGridLayout()
        self.opt_tight = QCheckBox("TightOpt")
        self.opt_verytight = QCheckBox("VeryTightOpt")
        self.opt_loose = QCheckBox("LooseOpt")
        self.opt_cart = QCheckBox("COpt (Cartesian)")
        self.opt_calcfc = QCheckBox("Calculate initial Hessian")
        self.opt_ts_mode = QCheckBox("Calculate initial Hessian (TS)")

        # Row 1: Convergence
        opt_layout.addWidget(self.opt_tight, 0, 0)
        opt_layout.addWidget(self.opt_verytight, 0, 1)
        opt_layout.addWidget(self.opt_loose, 0, 2)
        # Row 2: Methods/Hessian
        opt_layout.addWidget(self.opt_cart, 1, 0)
        opt_layout.addWidget(self.opt_calcfc, 1, 1)

        self.iter256_chk = QCheckBox("MaxIter 256")
        self.iter256_chk.stateChanged.connect(self.update_preview)
        opt_layout.addWidget(self.iter256_chk, 1, 2)

        # Row 3: Hessian (for TS / accurate opt)
        opt_layout.addWidget(self.opt_ts_mode, 2, 0)

        self.opt_group.setLayout(opt_layout)
        layout.addWidget(self.opt_group)

        # Freq Options
        self.freq_group = QGroupBox("Freq Options")
        freq_layout = QHBoxLayout()
        self.freq_num = QCheckBox("NumFreq")
        self.freq_raman = QCheckBox("Raman (!Raman on ORCA 7, %elprop Polar below)")
        freq_layout.addWidget(self.freq_num)
        freq_layout.addWidget(self.freq_raman)
        self.freq_group.setLayout(freq_layout)
        layout.addWidget(self.freq_group)

        layout.addStretch()
        self.tab_job.setLayout(layout)

    def setup_solvation_tab(self):
        layout = QFormLayout()

        self.solv_model = QComboBox()
        self.solv_model.addItems(["None", "CPCM", "SMD", "ALPB", "CPC(Water) (Short)"])
        self.solv_model.currentIndexChanged.connect(self.update_ui_state)
        layout.addRow("Solvation Model:", self.solv_model)

        self.solvent = QComboBox()
        solvents = [
            "Water",
            "Acetonitrile",
            "Methanol",
            "Ethanol",
            "Chloroform",
            "Dichloromethane",
            "Toluene",
            "THF",
            "DMSO",
            "Cyclohexane",
            "Benzene",
            "Acetone",
            "CCl4",
            "DMF",
            "Pyridine",
        ]
        self.solvent.addItems(solvents)
        layout.addRow("Solvent:", self.solvent)

        layout.addRow(QLabel(" "))

        self.dispersion = QComboBox()
        self.dispersion.addItems(["None", "D3BJ", "D3Zero", "D4", "D2", "NL"])
        layout.addRow("Dispersion Correction:", self.dispersion)

        self.tab_solvation.setLayout(layout)

    def setup_props_tab(self):
        inner = QWidget()
        layout = QFormLayout()

        self.rijcosx = QCheckBox("RIJCOSX / RI approximation")
        self.rijcosx.setChecked(True)
        layout.addRow(self.rijcosx)

        self.grid_combo = QComboBox()
        self.grid_combo.addItems(
            ["Default"] + grid_keywords_for_version(self._selected_orca_version())
        )
        self.grid_combo.setCurrentText("Default")
        layout.addRow("Grid:", self.grid_combo)

        self.relativistic = QComboBox()
        self.relativistic.addItems(["None", "DKH2", "ZORA", "X2C", "DKH"])
        layout.addRow("Relativistic:", self.relativistic)

        self.pno_preset = QComboBox()
        self.pno_preset.addItems(
            [
                "Default",
                "NormalPNO",
                "TightPNO",
                "LoosePNO",
                "NormalPNO/2026",
                "TightPNO/2026",
            ]
        )
        layout.addRow("PNO Preset (DLPNO):", self.pno_preset)

        layout.addRow(QLabel("— Population Analysis —"))
        self.pop_nbo = QCheckBox("NBO Analysis (! NBO)")
        layout.addRow(self.pop_nbo)
        self.pop_npa = QCheckBox("NPA Charges (! NPA)")
        layout.addRow(self.pop_npa)
        self.pop_chelpg = QCheckBox("CHELPG Charges (! CHELPG)")
        layout.addRow(self.pop_chelpg)
        self.pop_hirshfeld = QCheckBox("Hirshfeld Charges (! Hirshfeld)")
        layout.addRow(self.pop_hirshfeld)
        self.uco_chk = QCheckBox("UCO (Unrestricted Corresponding Orbitals)")
        layout.addRow(self.uco_chk)

        layout.addRow(QLabel("— Properties —"))
        self.pol_chk = QCheckBox("Polarizability (%elprop Polar)")
        layout.addRow(self.pol_chk)
        self.hyperpol_chk = QCheckBox("Hyperpolarizability (%elprop Hyperpol)")
        layout.addRow(self.hyperpol_chk)
        self.epr_chk = QCheckBox("EPR g-tensor (%eprnmr GTensor)")
        layout.addRow(self.epr_chk)
        self.zfs_chk = QCheckBox("Zero-Field Splitting (%eprnmr DTensor)")
        layout.addRow(self.zfs_chk)

        self.uno_chk = QCheckBox("UNO (Unrestricted Natural Orbitals)")
        layout.addRow(self.uno_chk)
        self.fod_chk = QCheckBox("FOD (Fractional Occupation Density)")
        layout.addRow(self.fod_chk)

        layout.addRow(QLabel("— Output Verbosity —"))
        self.print_level = QComboBox()
        self.print_level.addItems(["Default", "LargePrint", "MiniPrint", "PrintBasis"])
        layout.addRow("Print Level:", self.print_level)

        layout.addRow(QLabel("— RI / Core —"))
        self.nori_chk = QCheckBox("Disable RI (! NoRI)")
        layout.addRow(self.nori_chk)
        self.frozen_core_combo = QComboBox()
        self.frozen_core_combo.addItems(["Default", "FrozenCore", "NoFrozenCore"])
        layout.addRow("Frozen Core (CC):", self.frozen_core_combo)

        layout.addRow(QLabel("— Broken Symmetry (BS-DFT) —"))
        self.bs_chk = QCheckBox("Enable Broken Symmetry (adds UKS + %scf BrokenSym)")
        layout.addRow(self.bs_chk)
        self.bs_spins = QLineEdit("1,1")
        self.bs_spins.setPlaceholderText("α_flip,β_flip  e.g. 1,1")
        layout.addRow("Spin flips (α,β):", self.bs_spins)

        layout.addRow(QLabel("— Initial Guess —"))
        self.scf_guess = QComboBox()
        self.scf_guess.addItems(["Default", "PModel", "Hueckel", "HCore", "PAtom"])
        layout.addRow("SCF Guess (%scf):", self.scf_guess)
        self.moread_chk = QCheckBox("Read MOs from file (! MOREAD + %moinp)")
        layout.addRow(self.moread_chk)
        self.moread_file = QLineEdit()
        self.moread_file.setPlaceholderText("e.g.  previous.gbw")
        layout.addRow("MO File:", self.moread_file)

        layout.addRow(QLabel("— Spin-Orbit / File Retention —"))
        self.somf_chk = QCheckBox("RI-SOMF(1X) (spin-orbit coupling integrals)")
        layout.addRow(self.somf_chk)
        self.keepdens_chk = QCheckBox("KeepDens (retain density files on disk)")
        layout.addRow(self.keepdens_chk)
        self.keepints_chk = QCheckBox("KeepInts (retain integral file for reuse)")
        layout.addRow(self.keepints_chk)

        inner.setLayout(layout)

        scroll = QScrollArea()
        scroll.setWidget(inner)
        install_wheel_guard(inner)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)

        tab_layout = QVBoxLayout()
        tab_layout.setContentsMargins(0, 0, 0, 0)
        tab_layout.addWidget(scroll)
        self.tab_props.setLayout(tab_layout)

    def setup_tddft_tab(self):
        layout = QFormLayout()

        self.tddft_enable = QCheckBox("Enable TD-DFT (%)")
        self.tddft_enable.toggled.connect(self.update_preview)
        layout.addRow(self.tddft_enable)

        self.tddft_nroots = QSpinBox()
        self.tddft_nroots.setRange(1, 500)
        self.tddft_nroots.setValue(10)
        layout.addRow("Number of Roots (NRoots):", self.tddft_nroots)

        self.tddft_triplets = QCheckBox("Triplets")
        self.tddft_triplets.setChecked(False)
        layout.addRow("Triplet States:", self.tddft_triplets)

        self.tddft_tda = QCheckBox("Use TDA (Tamm-Dancoff Approximation)")
        self.tddft_tda.setChecked(True)
        layout.addRow(self.tddft_tda)

        self.tddft_iroot = QSpinBox()
        self.tddft_iroot.setRange(1, 500)
        self.tddft_iroot.setValue(1)
        layout.addRow("Root for Polar./Grad. (IRoot):", self.tddft_iroot)

        self.tab_tddft.setLayout(layout)

    def setup_constraints_tab(self):
        layout = QVBoxLayout()

        info_label = QLabel(
            "Select 1-4 atoms in the 3D view to add constraints or scans.\n"
            "1: Position, 2: Distance, 3: Angle, 4: Dihedral"
        )
        info_label.setWordWrap(True)
        layout.addWidget(info_label)

        self.selection_label = QLabel("Selected atoms: None")
        self.selection_label.setStyleSheet("font-weight: bold; color: #D32F2F;")
        layout.addWidget(self.selection_label)

        self.constraint_table = QTableWidget()
        self.constraint_table.setColumnCount(7)
        self.constraint_table.setHorizontalHeaderLabels(
            ["Type", "Indices", "Value", "Scan?", "Start", "End", "Steps"]
        )
        self.constraint_table.itemSelectionChanged.connect(
            self.update_selection_display
        )
        self.constraint_table.itemChanged.connect(self.update_preview)
        layout.addWidget(self.constraint_table)

        btn_layout = QHBoxLayout()
        self.btn_add_const = QPushButton("Add Constraint")
        self.btn_add_const.setEnabled(False)
        self.btn_add_const.clicked.connect(self.add_constraint)
        btn_layout.addWidget(self.btn_add_const)

        self.btn_remove_const = QPushButton("Remove Selected")
        self.btn_remove_const.clicked.connect(self.remove_constraint)
        btn_layout.addWidget(self.btn_remove_const)

        self.btn_clear_const = QPushButton("Clear All")
        self.btn_clear_const.clicked.connect(self.clear_all_constraints)
        btn_layout.addWidget(self.btn_clear_const)

        layout.addLayout(btn_layout)

        layout.addWidget(QLabel("<font color='gray'>Note: Indices are 0-based.</font>"))
        self.tab_constraints.setLayout(layout)

    def on_tab_changed(self, index):
        # Index 4 is Constraints/Scan (recently changed from 5)
        if self.tabs.currentWidget() == self.tab_constraints:
            self.enable_picking()
        else:
            self.disable_picking()

    def on_atom_picked(self, atom_idx):
        if atom_idx in self.selected_atoms:
            self.selected_atoms.remove(atom_idx)
        else:
            if len(self.selected_atoms) >= 4:
                self.selected_atoms.pop(0)
            self.selected_atoms.append(atom_idx)
        self.update_selection_display()

    def clear_selection(self):
        self.selected_atoms = []
        self.update_selection_display()

    def update_selection_display(self):
        all_to_label = []  # list of (idx, label_text)

        # 1. From active picking
        for i, idx in enumerate(self.selected_atoms):
            all_to_label.append((idx, f"P{i + 1}"))  # P for Picking

        # 2. From table selection
        selected_rows = set(
            index.row() for index in self.constraint_table.selectedIndexes()
        )
        for row in selected_rows:
            idx_item = self.constraint_table.item(row, 1)
            if idx_item:
                try:
                    row_indices = [int(i) for i in idx_item.text().split()]
                    for i, idx in enumerate(row_indices):
                        all_to_label.append((idx, f"C{row + 1}:A{i + 1}"))
                except Exception as _e:
                    logging.warning("update_selection_display: %s", _e)

        self.show_atom_labels_for(all_to_label, color="yellow")

        n = len(self.selected_atoms)
        txt = "None"
        can_add = False
        if n > 0:
            indices_txt = ", ".join(map(str, self.selected_atoms))
            types = {1: "Position", 2: "Distance", 3: "Angle", 4: "Dihedral"}
            txt = f"[{indices_txt}] ({types.get(n, 'Unknown')})"
            can_add = True

        self.selection_label.setText(f"Selected atoms: {txt}")
        self.btn_add_const.setEnabled(can_add)

    def add_constraint(self):
        n = len(self.selected_atoms)
        if n == 0 or not self.mol:
            return

        indices = tuple(self.selected_atoms)
        conf = self.mol.GetConformer()

        val = 0.0
        c_type = ""
        if n == 1:
            c_type = "Position"
            val = 0.0
        elif n == 2:
            c_type = "Distance"
            val = rdMolTransforms.GetBondLength(conf, *indices)
        elif n == 3:
            c_type = "Angle"
            val = rdMolTransforms.GetAngleDeg(conf, *indices)
        elif n == 4:
            c_type = "Dihedral"
            val = rdMolTransforms.GetDihedralDeg(conf, *indices)

        row = self.constraint_table.rowCount()
        self.constraint_table.insertRow(row)

        def create_centered_item(text):
            item = QTableWidgetItem(text)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            return item

        self.constraint_table.setItem(row, 0, create_centered_item(c_type))
        idx_str = " ".join(map(str, indices))
        self.constraint_table.setItem(row, 1, create_centered_item(idx_str))
        self.constraint_table.setItem(row, 2, create_centered_item(f"{val:.3f}"))

        chk_scan = QCheckBox()
        # Center checkbox
        chk_widget = QWidget()
        chk_layout = QHBoxLayout(chk_widget)
        chk_layout.addWidget(chk_scan)
        chk_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        chk_layout.setContentsMargins(0, 0, 0, 0)
        self.constraint_table.setCellWidget(row, 3, chk_widget)

        start_item = create_centered_item(f"{val:.3f}")
        end_item = create_centered_item(f"{val + 0.5:.3f}")
        steps_item = create_centered_item("10")

        self.constraint_table.setItem(row, 4, start_item)
        self.constraint_table.setItem(row, 5, end_item)
        self.constraint_table.setItem(row, 6, steps_item)

        def sync_scan_state():
            self.on_scan_checkbox_state_changed(row, chk_scan)
            self.update_preview()

        chk_scan.stateChanged.connect(sync_scan_state)
        sync_scan_state()

        self.selected_atoms = []
        self.update_selection_display()
        self.update_preview()

    def remove_constraint(self):
        rows = set(index.row() for index in self.constraint_table.selectedIndexes())
        for row in sorted(list(rows), reverse=True):
            self.constraint_table.removeRow(row)
        self.update_preview()

    def clear_all_constraints(self):
        self.constraint_table.setRowCount(0)
        self.update_preview()

    def get_constraints_text(self):
        """Builds ORCA %geom block parts for constraints and scans."""
        const_lines = []
        scan_lines = []

        for r in range(self.constraint_table.rowCount()):
            c_type_item = self.constraint_table.item(r, 0)
            idx_item = self.constraint_table.item(r, 1)
            if not c_type_item or not idx_item:
                continue

            c_type = c_type_item.text()
            idx_str = idx_item.text()
            val_item = self.constraint_table.item(r, 2)
            value = val_item.text() if val_item else "0.0"

            chk_widget = self.constraint_table.cellWidget(r, 3)
            if not chk_widget:
                continue  # Should have QCheckBox inside WIdget
            chk_scan = chk_widget.findChild(QCheckBox)
            if not chk_scan:
                continue
            is_scan = chk_scan.isChecked()

            prefix = {
                "Position": "C",
                "Distance": "B",
                "Angle": "A",
                "Dihedral": "D",
            }.get(c_type, "B")

            if is_scan:
                start_item = self.constraint_table.item(r, 4)
                end_item = self.constraint_table.item(r, 5)
                steps_item = self.constraint_table.item(r, 6)
                if not start_item or not end_item or not steps_item:
                    continue

                start = start_item.text()
                end = end_item.text()
                steps = steps_item.text()
                scan_lines.append(f"    {prefix} {idx_str} = {start}, {end}, {steps}")
            else:
                if c_type == "Position":
                    const_lines.append(f"    {{ {prefix} {idx_str} C }}")
                else:
                    const_lines.append(f"    {{ {prefix} {idx_str} {value} C }}")

        res = ""
        if const_lines:
            res += "  Constraints\n" + "\n".join(const_lines) + "\n  end\n"
        if scan_lines:
            res += "  Scan\n" + "\n".join(scan_lines) + "\n  end\n"

        return res

    def connect_signals(self):
        widgets = [
            self.method_type,
            self.method_name,
            self.basis_set,
            self.aux_basis,
            self.job_type,
            self.opt_tight,
            self.opt_verytight,
            self.opt_loose,
            self.opt_cart,
            self.opt_calcfc,
            self.opt_ts_mode,
            self.freq_num,
            self.freq_raman,
            self.solv_model,
            self.solvent,
            self.dispersion,
            self.rijcosx,
            self.grid_combo,
            self.scf_sloppy,
            self.scf_loose,
            self.scf_normal,
            self.scf_strong,
            self.scf_tight,
            self.scf_verytight,
            self.scf_extreme,
            self.scf_slowconv,
            self.scf_veryslowconv,
            self.cabs_basis,
            self.relativistic,
            self.pno_preset,
            self.frozen_core_combo,
            self.print_level,
            self.pop_nbo,
            self.pop_npa,
            self.pop_chelpg,
            self.pop_hirshfeld,
            self.uco_chk,
            self.uno_chk,
            self.fod_chk,
            self.pol_chk,
            self.hyperpol_chk,
            self.epr_chk,
            self.zfs_chk,
            self.nori_chk,
            self.bs_chk,
            self.scf_guess,
            self.moread_chk,
            self.somf_chk,
            self.keepdens_chk,
            self.keepints_chk,
            self.tddft_enable,
            self.tddft_nroots,
            self.tddft_triplets,
            self.tddft_tda,
            self.tddft_iroot,
        ]
        for combo, family in (
            (self.grid_combo, "grid"),
            (self.dispersion, "dispersion"),
            (self.solv_model, "solvation"),
            (self.job_type, "job"),
            (self.pno_preset, "pno"),
        ):
            combo.currentIndexChanged.connect(
                lambda _i, f=family: self._on_control_family_changed(f)
            )
        for w in widgets:
            if isinstance(w, QComboBox):
                w.currentIndexChanged.connect(self.update_preview)
                if w.isEditable():
                    w.currentTextChanged.connect(self.update_preview)
            elif isinstance(w, QCheckBox):
                w.toggled.connect(self.update_preview)
                # Mutual exclusivity for SCF
                if w in [
                    self.scf_sloppy,
                    self.scf_loose,
                    self.scf_normal,
                    self.scf_strong,
                    self.scf_tight,
                    self.scf_verytight,
                    self.scf_extreme,
                ]:
                    w.clicked.connect(self.enforce_scf_mutual_exclusion)
                if w in [self.scf_slowconv, self.scf_veryslowconv]:
                    w.clicked.connect(self.enforce_slowconv_mutual_exclusion)
                # Mutual exclusivity for Opt
                if w in [self.opt_tight, self.opt_verytight, self.opt_loose]:
                    w.clicked.connect(self.enforce_opt_mutual_exclusion)
            elif isinstance(w, QSpinBox):
                w.valueChanged.connect(self.update_preview)
            elif isinstance(w, (QTextEdit, QPlainTextEdit)):
                w.textChanged.connect(self.update_preview)
        self.moread_file.textChanged.connect(self.update_preview)
        self.bs_spins.textChanged.connect(self.update_preview)

    def update_ui_state(self):
        """Update usability of widgets based on current selection."""
        if not getattr(self, "ui_ready", False):
            return

        # 1. Method Dependent
        method_text = self.method_name.currentText()
        mtype = self.get_inferred_category(method_text)
        is_semi = "Semi-Empirical" in mtype
        is_3c = "3C" in method_text.upper()
        no_basis = is_semi or is_3c

        # Disable Basis Set, Aux Basis, and Dispersion for semi-empirical and 3c
        # (3c has D3 built-in; semi-empirical has own dispersion or none)
        self.basis_set.setEnabled(not no_basis)
        self.aux_basis.setEnabled(not no_basis)
        self.dispersion.setEnabled(not no_basis)

        # Handling RI / RIJCOSX
        if is_semi:
            self.rijcosx.setEnabled(False)
            self.rijcosx.setChecked(False)
            self.rijcosx.setText("RIJCOSX (N/A for semi-empirical)")
        elif is_3c:
            self.rijcosx.setEnabled(False)
            self.rijcosx.setChecked(False)
            self.rijcosx.setText("RIJCOSX (built-in for 3c methods)")
        else:
            self.rijcosx.setEnabled(True)
            if "Wavefunction" in mtype:
                self.rijcosx.setText("RI Approximation (! RI ...)")
            else:
                self.rijcosx.setText("RIJCOSX (Speed up Hybrid DFT)")

        # 2. Solvation
        # ALPB is xTB-only in ORCA 6 — auto-reset if a non-semi-empirical method is set
        if "XTB" not in method_text.upper() and self.solv_model.currentText() == "ALPB":
            self.solv_model.blockSignals(True)
            self.solv_model.setCurrentText("None")
            self.solv_model.blockSignals(False)

        solv = self.solv_model.currentText()
        is_solvated = solv != "None"
        self.solvent.setEnabled(is_solvated)
        _restrict_solvents_to_model(self, solv)
        if "CPC(Water)" in solv:
            self.solvent.setEnabled(False)  # Water is implied

        # 3. Job Type
        job_txt = self.job_type.currentText()
        is_opt = "Opt" in job_txt or "Scan" in job_txt
        is_freq = "Freq" in job_txt

        self.opt_group.setVisible(is_opt)
        self.freq_group.setVisible(is_freq)
        self.neb_group.setVisible("NEB" in job_txt)

        # CABS basis: only relevant for explicitly-correlated F12 methods
        is_f12 = "F12" in method_text.upper()
        self.cabs_basis.setEnabled(is_f12)

        # PNO preset: only for DLPNO methods
        is_dlpno = "DLPNO" in method_text.upper()
        self.pno_preset.setEnabled(is_dlpno)

        # 4. TD-DFT tab: only valid for DFT / HF-MP2 (not CC, MR, semi-empirical)
        tddft_ok = "DFT" in mtype or "HF/MP2" in mtype
        tab_idx = self.tabs.indexOf(self.tab_tddft)
        if tab_idx >= 0:
            self.tabs.setTabEnabled(tab_idx, tddft_ok)
            if not tddft_ok and getattr(self, "tddft_enable", None) is not None:
                self.tddft_enable.blockSignals(True)
                self.tddft_enable.setChecked(False)
                self.tddft_enable.blockSignals(False)

    def enforce_scf_mutual_exclusion(self):
        ctx = self.sender()
        if not ctx.isChecked():
            return
        scf_boxes = [
            self.scf_sloppy,
            self.scf_loose,
            self.scf_normal,
            self.scf_strong,
            self.scf_tight,
            self.scf_verytight,
            self.scf_extreme,
        ]
        for cb in scf_boxes:
            if cb != ctx:
                cb.blockSignals(True)
                cb.setChecked(False)
                cb.blockSignals(False)
        self.update_preview()

    def enforce_slowconv_mutual_exclusion(self):
        ctx = self.sender()
        if not ctx.isChecked():
            return
        for cb in [self.scf_slowconv, self.scf_veryslowconv]:
            if cb != ctx:
                cb.blockSignals(True)
                cb.setChecked(False)
                cb.blockSignals(False)
        self.update_preview()

    def enforce_opt_mutual_exclusion(self):
        ctx = self.sender()
        if not ctx.isChecked():
            return
        for cb in [self.opt_tight, self.opt_verytight, self.opt_loose]:
            if cb != ctx:
                cb.blockSignals(True)
                cb.setChecked(False)
                cb.blockSignals(False)
        self.update_preview()

    def update_preview(self):
        if not getattr(self, "ui_ready", False):
            return
        self.update_ui_state()

        route_parts = ["!"]

        # Method / Basis
        method = self.method_name.currentText()
        basis = self.basis_set.currentText()

        # 3c methods usually don't need basis set
        mtype = self.get_inferred_category(self.method_name.currentText())
        if "Semi-Empirical" in mtype:
            route_parts.append(method)
        elif "3C" in method.upper():
            route_parts.append(method)
        else:
            route_parts.append(method)
            route_parts.append(basis)

            # CABS basis for F12 methods
            if self.cabs_basis.isEnabled():
                cabs = self.cabs_basis.currentText()
                if cabs != "None":
                    route_parts.append(cabs)

            # RIJCOSX / RI
            if self.rijcosx.isEnabled() and self.rijcosx.isChecked():
                aux = self.aux_basis.currentText()
                if "Wavefunction" in mtype:
                    route_parts.append("RI")
                    # Def2/J and Def2/JK are Coulomb-only auxiliaries — wrong for WF RI
                    # correlation. Use exact comparison so "Auto (Def2/J, etc)" falls
                    # through to ORCA's default rather than being mapped to AutoAux.
                    if aux in ("Def2/J", "Def2/JK"):
                        route_parts.append("AutoAux")
                    elif aux == "AutoAux":
                        route_parts.append("AutoAux")
                    # "Auto (Def2/J, etc)" or "None" → let ORCA pick its default
                else:
                    route_parts.append("RIJCOSX")
                    if "Def2/JK" in aux:
                        route_parts.append("Def2/JK")
                    elif "Def2/J" in aux:
                        route_parts.append("Def2/J")
                    elif "AutoAux" in aux:
                        route_parts.append("AutoAux")

        # Job Type and Opt Options
        job_txt = self.job_type.currentText()
        is_opt_job = "Opt" in job_txt or "Scan" in job_txt

        # Determine convergence level
        opt_conv = ""
        if self.opt_tight.isChecked():
            opt_conv = "TightOpt"
        elif self.opt_verytight.isChecked():
            opt_conv = "VeryTightOpt"
        elif self.opt_loose.isChecked():
            opt_conv = "LooseOpt"

        if "Opt Freq" in job_txt:
            route_parts.append(opt_conv if opt_conv else "Opt")
            route_parts.append("Freq")
        elif "OptH" in job_txt:
            route_parts.append("OptH")
            if opt_conv:
                route_parts.append(opt_conv)
        elif "Only (Opt)" in job_txt:
            route_parts.append(opt_conv if opt_conv else "Opt")
        elif "OptTS" in job_txt:
            route_parts.append("OptTS")
            if opt_conv:
                route_parts.append(opt_conv)
        elif "Only (Freq)" in job_txt:
            route_parts.append("Freq")
        elif "Scan" in job_txt:
            # Relaxed Surface Scan in ORCA should use Opt header with %geom Scan block
            route_parts.append(opt_conv if opt_conv else "Opt")
        elif "EnGrad" in job_txt:
            route_parts.append("EnGrad")
        elif "NumGrad" in job_txt:
            route_parts.append("NumGrad")
        elif "ESD(ABS)" in job_txt:
            route_parts.append("ESD(ABS)")
        elif "ESD(FLUOR)" in job_txt:
            route_parts.append("ESD(FLUOR)")
        elif "NMR" in job_txt:
            route_parts.append("NMR")
        elif "GOAT" in job_txt:
            route_parts.append("GOAT")
        elif "NEB" in job_txt:
            route_parts.append(self.neb_variant.currentText())
        elif "Molecular Dynamics" in job_txt:
            route_parts.append("MD")
        elif "IRC" in job_txt:
            route_parts.append("IRC")
        elif "SP" in job_txt:
            pass  # No keyword

        # Other Opt Options (only if it's an opt job)
        if is_opt_job:
            if self.opt_cart.isChecked():
                route_parts.append("COpt")

        # Freq Options
        if (
            self.freq_raman.isChecked()
            and OrcaKeywordBuilderDialog._selected_orca_version(self) >= OrcaVersion.V7
        ):
            # ORCA 7 accepts !Raman directly; below 7 the %elprop
            # Polar form in get_extra_blocks_text is used instead.
            route_parts.append("Raman")
        if "Freq" in job_txt and self.freq_num.isChecked():
            route_parts = [part for part in route_parts if part != "Freq"]
            route_parts.append("NumFreq")

        # Solvation
        solv = self.solv_model.currentText()
        if solv != "None":
            if "CPC(Water)" in solv:
                route_parts.append("CPCM(Water)")
            else:
                solvent = self.solvent.currentText()
                if "CPCM" == solv:
                    route_parts.append(f"CPCM({solvent})")
                elif "SMD" == solv:
                    route_parts.append(f"SMD({solvent})")
                elif "ALPB" == solv:
                    route_parts.append(f"ALPB({solvent})")

        # Dispersion (skipped for 3c/semi-empirical where it is built-in or N/A)
        if self.dispersion.isEnabled():
            disp = self.dispersion.currentText()
            if disp != "None":
                route_parts.append(disp)

        # SCF / Grid
        if self.scf_sloppy.isChecked():
            route_parts.append("SloppySCF")
        elif self.scf_loose.isChecked():
            route_parts.append("LooseSCF")
        elif self.scf_normal.isChecked():
            route_parts.append("NormalSCF")
        elif self.scf_strong.isChecked():
            route_parts.append("StrongSCF")
        elif self.scf_tight.isChecked():
            route_parts.append("TightSCF")
        elif self.scf_verytight.isChecked():
            route_parts.append("VeryTightSCF")
        elif self.scf_extreme.isChecked():
            route_parts.append("ExtremeSCF")

        if self.scf_slowconv.isChecked():
            route_parts.append("SlowConv")
        elif self.scf_veryslowconv.isChecked():
            route_parts.append("VerySlowConv")

        grid = self.grid_combo.currentText()
        if grid != "Default":
            route_parts.append(grid)

        # Relativistic
        rel = self.relativistic.currentText()
        if rel != "None":
            route_parts.append(rel)

        # PNO preset (DLPNO only)
        if self.pno_preset.isEnabled():
            pno = self.pno_preset.currentText()
            if pno != "Default":
                route_parts.append(pno)

        # Population / charge analysis
        if self.pop_nbo.isChecked():
            route_parts.append("NBO")
        if self.pop_npa.isChecked():
            route_parts.append("NPA")
        if self.pop_chelpg.isChecked():
            route_parts.append("CHELPG")
        if self.pop_hirshfeld.isChecked():
            route_parts.append("Hirshfeld")

        # Properties
        if self.uco_chk.isChecked():
            route_parts.append("UCO")
        if self.uno_chk.isChecked():
            route_parts.append("UNO")
        if self.fod_chk.isChecked():
            route_parts.append("FOD")

        # Output verbosity
        pl = self.print_level.currentText()
        if pl != "Default":
            route_parts.append(pl)

        # RI / Core
        if self.nori_chk.isChecked():
            route_parts.append("NoRI")
        fc = self.frozen_core_combo.currentText()
        if fc != "Default":
            route_parts.append(fc)

        # Spin-orbit coupling
        if self.somf_chk.isChecked():
            route_parts.append("RI-SOMF(1X)")

        # File retention keywords
        if self.keepdens_chk.isChecked():
            route_parts.append("KeepDens")
        if self.keepints_chk.isChecked():
            route_parts.append("KeepInts")

        # Broken symmetry
        if self.bs_chk.isChecked():
            route_parts.append("UKS")

        # MOREAD (filename goes in %moinp directive, not on the route line)
        if self.moread_chk.isChecked():
            route_parts.append("MOREAD")

        for keyword in list(getattr(self, "_search_extra_keywords", [])) + list(
            getattr(self, "_route_passthrough", [])
        ):
            if (
                OrcaKeywordBuilderDialog._extra_family(keyword) == "pno"
                and not self.pno_preset.isEnabled()
            ):
                continue
            if keyword and not any(
                keyword.casefold() == part.casefold() for part in route_parts
            ):
                route_parts.append(keyword)
        self.route_line = " ".join(route_parts)
        self.preview_str = self.route_line

        extra = self.get_extra_blocks_text()
        kept_blocks = "\n\n".join(getattr(self, "_route_passthrough_blocks", []))
        extra = "\n\n".join(b for b in (extra, kept_blocks) if b)
        if extra:
            self.preview_str += "\n\n" + extra

        self.preview_label.setText(self.preview_str)
        # (Live sync to parent removed by request)

    def get_route(self):
        # When finishing, return the full route + blocks to be saved in the text box
        return self.preview_str

    def get_extra_blocks_text(self):
        """Returns all %blocks (TD-DFT, Geom Constraints/Scans) as a string."""
        blocks = []

        # 1. TD-DFT
        if (
            getattr(self, "tddft_enable", None) is not None
            and self.tddft_enable.isChecked()
        ):
            block = (
                f"%tddft\n"
                f"  NRoots {self.tddft_nroots.value()}\n"
                f"  Triplets {'true' if self.tddft_triplets.isChecked() else 'false'}\n"
                f"  TDA {'true' if self.tddft_tda.isChecked() else 'false'}\n"
                f"  IRoot {self.tddft_iroot.value()}\n"
                f"end"
            )
            blocks.append(block)

        # 2. Broken Symmetry %scf block
        if getattr(self, "bs_chk", None) is not None and self.bs_chk.isChecked():
            spins = self.bs_spins.text().strip() or "1,1"
            blocks.append(f"%scf\n  BrokenSym {spins}\nend")

        # 2b. SCF Guess (via %scf block)
        if getattr(self, "scf_guess", None) is not None:
            guess = self.scf_guess.currentText()
            if guess != "Default":
                blocks.append(f"%scf\n  Guess {guess}\nend")

        # 2b-2. Properties ORCA takes in a block, not as a simple keyword
        elprop = []
        if self.pol_chk.isChecked() or (
            "Freq" in self.job_type.currentText()
            and self.freq_raman.isChecked()
            and OrcaKeywordBuilderDialog._selected_orca_version(self) < OrcaVersion.V7
        ):
            elprop.append("  Polar true")
        if self.hyperpol_chk.isChecked():
            elprop.append("  Hyperpol true")
        if elprop:
            blocks.append("%elprop\n" + "\n".join(elprop) + "\nend")
        eprnmr = []
        if self.epr_chk.isChecked():
            eprnmr.append("  GTensor true")
        if self.zfs_chk.isChecked():
            eprnmr.append("  DTensor ssandso")
        if eprnmr:
            blocks.append("%eprnmr\n" + "\n".join(eprnmr) + "\nend")

        # 2c. MOREAD filename via %moinp directive
        if (
            getattr(self, "moread_chk", None) is not None
            and self.moread_chk.isChecked()
        ):
            mf = self.moread_file.text().strip()
            if mf:
                blocks.append(f'%moinp "{mf}"')

        # 3. Constraints & Scan
        geom_text = ""
        if getattr(self, "constraint_table", None) is not None:
            geom_text = self.get_constraints_text()
            # Add MaxIter 256 if checked
            if self.iter256_chk.isChecked():
                geom_text = "  MaxIter 256\n" + geom_text
        if (
            "Opt" in self.job_type.currentText()
            or "Scan" in self.job_type.currentText()
        ) and (self.opt_calcfc.isChecked() or self.opt_ts_mode.isChecked()):
            geom_text = "  Calc_Hess true\n" + geom_text
        if geom_text:
            blocks.append(f"%geom\n{geom_text}end")

        return "\n\n".join(blocks)

    def parse_route(self, route):
        route = route or ""
        # Everything the previous route carried is in *route* now; start
        # clean so a keyword the user deleted by hand is not resurrected.
        self._route_passthrough = []
        self._route_passthrough_blocks = []
        self._search_extra_keywords = []
        self.ui_ready = False

        # Reset defaults before parsing so we don't accumulate old checks
        self.opt_tight.setChecked(False)
        self.opt_verytight.setChecked(False)
        self.opt_loose.setChecked(False)
        self.opt_cart.setChecked(False)
        self.opt_calcfc.setChecked(False)
        self.opt_ts_mode.setChecked(False)
        self.iter256_chk.setChecked(False)

        self.freq_num.setChecked(False)
        self.freq_raman.setChecked(False)

        self.job_type.setCurrentText("Single Point Energy (SP)")
        self.neb_variant.setCurrentIndex(0)

        self.scf_sloppy.setChecked(False)
        self.scf_loose.setChecked(False)
        self.scf_normal.setChecked(False)
        self.scf_strong.setChecked(False)
        self.scf_tight.setChecked(False)
        self.scf_verytight.setChecked(False)
        self.scf_extreme.setChecked(False)
        self.scf_slowconv.setChecked(False)
        self.scf_veryslowconv.setChecked(False)

        self.dispersion.setCurrentText("None")
        self.solv_model.setCurrentText("None")
        self.rijcosx.setChecked(False)
        self.aux_basis.setCurrentText("Auto (Def2/J, etc)")
        self.grid_combo.setCurrentText("Default")
        self.cabs_basis.setCurrentText("None")
        self.relativistic.setCurrentText("None")
        self.pno_preset.setCurrentText("Default")
        self.frozen_core_combo.setCurrentText("Default")
        self.print_level.setCurrentText("Default")
        self.pop_nbo.setChecked(False)
        self.pop_npa.setChecked(False)
        self.pop_chelpg.setChecked(False)
        self.pop_hirshfeld.setChecked(False)
        self.uco_chk.setChecked(False)
        self.uno_chk.setChecked(False)
        self.fod_chk.setChecked(False)
        self.pol_chk.setChecked(False)
        self.hyperpol_chk.setChecked(False)
        self.epr_chk.setChecked(False)
        self.zfs_chk.setChecked(False)
        self.nori_chk.setChecked(False)
        self.bs_chk.setChecked(False)
        self.bs_spins.setText("1,1")
        self.scf_guess.setCurrentText("Default")
        self.moread_chk.setChecked(False)
        self.moread_file.setText("")
        self.somf_chk.setChecked(False)
        self.keepdens_chk.setChecked(False)
        self.keepints_chk.setChecked(False)
        self.tddft_enable.setChecked(False)
        self.constraint_table.setRowCount(0)

        # Normalize route
        cleaned_route = route.strip()
        if cleaned_route.startswith("!"):
            cleaned_route = cleaned_route[1:].strip()

        tokens = (
            _bang_tokens(route)
            if route.lstrip().startswith("!")
            else cleaned_route.split()
        )
        if not tokens:
            if hasattr(self, "_current_block_triggers"):
                self._auto_insert_seen_triggers = (
                    self._current_block_triggers()
                )
            self.ui_ready = True
            self.update_preview()
            return

        method_list_upper = [m.upper() for m in ALL_ORCA_METHODS]
        basis_list_upper = [b.upper() for b in ALL_ORCA_BASIS_SETS]

        found_method = False
        found_basis = False
        self.method_name.setCurrentText("")
        self.basis_set.setCurrentText("")

        for t in tokens:
            t = _modern_method_or_basis(t)
            tu = t.upper()

            # 1. Method & Basis (Priority)
            if not found_method and tu.startswith("LIBXC("):
                # LibXC functionals live in the Search catalog, not
                # ALL_ORCA_METHODS; the editable combo holds them.
                self.method_name.setCurrentText(t)
                self.method_name.setEditText(t)
                found_method = True
                continue
            elif not found_method and tu in method_list_upper:
                idx = method_list_upper.index(tu)
                self.method_name.setCurrentText(ALL_ORCA_METHODS[idx])
                found_method = True
                continue
            elif not found_basis and tu in basis_list_upper:
                idx = basis_list_upper.index(tu)
                self.basis_set.setCurrentText(ALL_ORCA_BASIS_SETS[idx])
                found_basis = True
                continue

            # 2. Job Types
            if tu in ["OPT", "TIGHTOPT", "VERYTIGHTOPT", "LOOSEOPT"]:
                if self.job_type.currentText() == "Frequency Only (Freq)":
                    self.job_type.setCurrentText("Optimization + Freq (Opt Freq)")
                else:
                    self.job_type.setCurrentText("Optimization Only (Opt)")
            elif tu in ("FREQ", "NUMFREQ"):
                if self.job_type.currentText() == "Optimization Only (Opt)":
                    self.job_type.setCurrentText("Optimization + Freq (Opt Freq)")
                else:
                    self.job_type.setCurrentText("Frequency Only (Freq)")
            elif tu == "OPTH":
                self.job_type.setCurrentText("Optimize H Only (OptH)")
            elif tu == "OPTTS":
                self.job_type.setCurrentText("Transition State Opt (OptTS)")
            elif tu == "NMR":
                self.job_type.setCurrentText("NMR")
            elif tu == "GRADIENT":
                # Gradient is only a %method RunTyp value; EnGrad is
                # the simple keyword.
                self.job_type.setCurrentText("EnGrad (Single Point + Gradient)")
            elif tu == "GOAT":
                self.job_type.setCurrentText("GOAT (Global Search)")
            elif tu in (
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
            ):
                self.job_type.setCurrentText("NEB (Nudged Elastic Band)")
                self.neb_variant.setCurrentText(tu)
            elif tu == "MD":
                self.job_type.setCurrentText("MD (Molecular Dynamics)")
            elif tu == "IRC":
                self.job_type.setCurrentText("IRC (Intrinsic Reaction Coordinate)")
            elif tu == "ENGRAD":
                self.job_type.setCurrentText("EnGrad (Single Point + Gradient)")
            elif tu == "NUMGRAD":
                self.job_type.setCurrentText("NumGrad (Numerical Gradient)")
            elif tu == "ESD(ABS)":
                self.job_type.setCurrentText("ESD(ABS) (Vibronic Absorption)")
            elif tu == "ESD(FLUOR)":
                self.job_type.setCurrentText("ESD(FLUOR) (Vibronic Fluorescence)")

            # 3. Opt Options
            if tu == "TIGHTOPT":
                self.opt_tight.setChecked(True)
            elif tu == "VERYTIGHTOPT":
                self.opt_verytight.setChecked(True)
            elif tu == "LOOSEOPT":
                self.opt_loose.setChecked(True)
            elif tu == "COPT":
                self.opt_cart.setChecked(True)
            elif tu == "CALCFC":
                self.opt_calcfc.setChecked(True)
            elif tu == "CALCHESS":
                self.opt_ts_mode.setChecked(True)

            # 4. Freq Options
            if tu == "NUMFREQ":
                self.freq_num.setChecked(True)
            if tu == "RAMAN":
                self.freq_raman.setChecked(True)

            # 5. Solvation
            if "(" in tu and any(x in tu for x in ["CPCM", "SMD", "ALPB"]):
                s_model = tu.split("(")[0]
                s_name = t.split("(")[1].split(")")[0]
                # ALPB has no such solvent: keep the token as typed
                # rather than load it into a combination ORCA refuses.
                if s_model == "ALPB" and s_name.upper() in {
                    name.upper() for name in ALPB_UNSUPPORTED_SOLVENTS
                }:
                    continue

                if s_model == "CPCM":
                    self.solv_model.setCurrentText("CPCM")
                elif s_model == "SMD":
                    self.solv_model.setCurrentText("SMD")
                elif s_model == "ALPB":
                    self.solv_model.setCurrentText("ALPB")

                for i in range(self.solvent.count()):
                    if self.solvent.itemText(i).upper() == s_name.upper():
                        self.solvent.setCurrentIndex(i)
                        break
            elif tu == "CPC(WATER)":
                self.solv_model.setCurrentText("CPC(Water) (Short)")
            elif tu == "SMD":
                # Bare SMD — ORCA 5 legacy format was "CPCM(X) SMD"; recognise it
                self.solv_model.setCurrentText("SMD")

            # 6. Dispersion
            _disp_names = {
                "D3BJ": "D3BJ",
                "D3ZERO": "D3Zero",
                "D4": "D4",
                "D2": "D2",
                "NL": "NL",
            }
            if tu in _disp_names:
                self.dispersion.setCurrentText(_disp_names[tu])

            # 7. RI / RIJCOSX
            if tu in ["RIJCOSX", "RI"]:
                self.rijcosx.setChecked(True)

            # 8. Aux Basis
            if tu == "DEF2/J":
                self.aux_basis.setCurrentText("Def2/J")
            elif tu == "DEF2/JK":
                self.aux_basis.setCurrentText("Def2/JK")
            elif tu == "AUTOAUX":
                self.aux_basis.setCurrentText("AutoAux")

            # 9. SCF / Grid
            for i in range(self.grid_combo.count()):
                if self.grid_combo.itemText(i).upper() == tu:
                    self.grid_combo.setCurrentIndex(i)
                    break
            if tu == "SLOPPYSCF":
                self.scf_sloppy.setChecked(True)
            elif tu == "LOOSESCF":
                self.scf_loose.setChecked(True)
            elif tu == "NORMALSCF":
                self.scf_normal.setChecked(True)
            elif tu == "STRONGSCF":
                self.scf_strong.setChecked(True)
            elif tu == "TIGHTSCF":
                self.scf_tight.setChecked(True)
            elif tu == "VERYTIGHTSCF":
                self.scf_verytight.setChecked(True)
            elif tu == "EXTREMESCF":
                self.scf_extreme.setChecked(True)

            # 9b. SCF damping helpers
            if tu == "SLOWCONV":
                self.scf_slowconv.setChecked(True)
            elif tu == "VERYSLOWCONV":
                self.scf_veryslowconv.setChecked(True)

            # 10. Population / charge analysis
            if tu == "NBO":
                self.pop_nbo.setChecked(True)
            elif tu == "NPA":
                self.pop_npa.setChecked(True)
            elif tu == "CHELPG":
                self.pop_chelpg.setChecked(True)
            elif tu == "HIRSHFELD":
                self.pop_hirshfeld.setChecked(True)
            elif tu == "UCO":
                self.uco_chk.setChecked(True)
            elif tu == "UNO":
                self.uno_chk.setChecked(True)
            elif tu == "FOD":
                self.fod_chk.setChecked(True)

            # 10b. Properties
            if tu == "POLARIZABILITY":
                self.pol_chk.setChecked(True)
            elif tu == "HYPERPOL":
                self.hyperpol_chk.setChecked(True)
            elif tu == "EPR":
                self.epr_chk.setChecked(True)
            elif tu == "ZFS":
                self.zfs_chk.setChecked(True)

            # 10c-ext. Output verbosity
            if tu in ["LARGEPRINT", "MINIPRINT", "PRINTBASIS"]:
                _pl_map = {
                    "LARGEPRINT": "LargePrint",
                    "MINIPRINT": "MiniPrint",
                    "PRINTBASIS": "PrintBasis",
                }
                self.print_level.setCurrentText(_pl_map[tu])

            # 10c. RI / Core
            if tu == "NORI":
                self.nori_chk.setChecked(True)
            elif tu == "FROZENCORE":
                self.frozen_core_combo.setCurrentText("FrozenCore")
            elif tu == "NOFROZENCORE":
                self.frozen_core_combo.setCurrentText("NoFrozenCore")

            # 11. Relativistic
            if tu in ["DKH2", "ZORA", "X2C", "DKH"]:
                self.relativistic.setCurrentText(tu)

            # 12. PNO preset
            _pno_map = {
                "NORMALPNO": "NormalPNO",
                "TIGHTPNO": "TightPNO",
                "LOOSEPNO": "LoosePNO",
                "NORMALPNO/2026": "NormalPNO/2026",
                "TIGHTPNO/2026": "TightPNO/2026",
            }
            if tu in _pno_map:
                self.pno_preset.setCurrentText(_pno_map[tu])

            # 13. MOREAD (filename is in a separate %moinp "..." directive)
            if tu == "MOREAD":
                self.moread_chk.setChecked(True)
                mo_match = re.search(r'%moinp\s+"([^"]+)"', route, re.IGNORECASE)
                if mo_match:
                    self.moread_file.setText(mo_match.group(1))

            # 15. Spin-orbit / file retention
            if tu == "RI-SOMF(1X)":
                self.somf_chk.setChecked(True)
            elif tu == "KEEPDENS":
                self.keepdens_chk.setChecked(True)
            elif tu == "KEEPINTS":
                self.keepints_chk.setChecked(True)

            # 14. CABS basis (not in ALL_ORCA_BASIS_SETS — check explicitly)
            _cabs_map = {
                "CC-PVDZ-F12-CABS": "cc-pVDZ-F12-CABS",
                "CC-PVTZ-F12-CABS": "cc-pVTZ-F12-CABS",
                "CC-PVQZ-F12-CABS": "cc-pVQZ-F12-CABS",
                "AUG-CC-PVDZ/C": "aug-cc-pVDZ/C",
                "AUG-CC-PVTZ/C": "aug-cc-pVTZ/C",
                "CC-PVTZ-F12-MP2FIT": "cc-pVTZ-F12-MP2Fit",
            }
            if tu in _cabs_map:
                self.cabs_basis.setCurrentText(_cabs_map[tu])

        # --- AFTER THE LOOP ends ---
        # 11. Detect MaxIter 256 in the whole input string
        if "MaxIter 256" in route:
            self.iter256_chk.setChecked(True)

        # 2. Parse Blocks (%geom, %tddft)
        # Split by % to get blocks (e.g. ['! ...', '%geom ...', '%scf ...'])
        block_sections = re.split(r"(?=%[a-zA-Z])", route)
        for section in block_sections:
            section = section.strip()
            if not section.startswith("%"):
                # Check for MaxIter 256 in the ! line or comments just in case
                if re.search(r"MaxIter\s+256", section, re.IGNORECASE):
                    self.iter256_chk.setChecked(True)
                continue

            # Extract block name and content
            m_block = re.match(r"%(\w+)\s+(.*)", section, re.DOTALL | re.IGNORECASE)
            if not m_block:
                continue

            bname = m_block.group(1).lower()
            bcontent = m_block.group(2).strip()

            # Strip the final 'end' of the block if it exists
            if bcontent.lower().endswith("end"):
                # Be careful not to strip 'end' of a sub-block if that's all there is
                # But since we split by %, this section should be exactly one block.
                # Find the LAST 'end' and strip it.
                last_end_idx = bcontent.lower().rfind("end")
                if last_end_idx != -1:
                    bcontent = bcontent[:last_end_idx].strip()

            if bname == "tddft":
                self.tddft_enable.setChecked(True)
                nr = re.search(r"NRoots\s+(\d+)", bcontent, re.IGNORECASE)
                if nr:
                    self.tddft_nroots.setValue(int(nr.group(1)))
                ir = re.search(r"IRoot\s+(\d+)", bcontent, re.IGNORECASE)
                if ir:
                    self.tddft_iroot.setValue(int(ir.group(1)))
                self.tddft_triplets.setChecked(
                    re.search(r"\bTriplets\s+true\b", bcontent, re.IGNORECASE)
                    is not None
                )
                # ORCA's default is TDA on: only an explicit "TDA false"
                # means full TDDFT. Reading absence as false would rewrite
                # the block as "TDA false" and change the method.
                self.tddft_tda.setChecked(
                    re.search(r"\bTDA\s+false\b", bcontent, re.IGNORECASE) is None
                )

            elif bname == "scf":
                bs_match = re.search(r"BrokenSym\s+([\d,]+)", bcontent, re.IGNORECASE)
                if bs_match:
                    self.bs_chk.setChecked(True)
                    self.bs_spins.setText(bs_match.group(1))
                guess_match = re.search(r"Guess\s+(\w+)", bcontent, re.IGNORECASE)
                if guess_match:
                    _gmap = {
                        "PMODEL": "PModel",
                        "HUECKEL": "Hueckel",
                        "HCORE": "HCore",
                        "PATOM": "PAtom",
                    }
                    self.scf_guess.setCurrentText(
                        _gmap.get(guess_match.group(1).upper(), "Default")
                    )

            elif bname == "elprop":
                if re.search(r"\bPolar\s+(true|1)\b", bcontent, re.IGNORECASE):
                    self.pol_chk.setChecked(True)
                if re.search(r"\bHyperpol\s+(true|1)\b", bcontent, re.IGNORECASE):
                    self.hyperpol_chk.setChecked(True)

            elif bname == "eprnmr":
                if re.search(r"\bGTensor\s+(true|1)\b", bcontent, re.IGNORECASE):
                    self.epr_chk.setChecked(True)
                if re.search(r"\bDTensor\s+ssandso\b", bcontent, re.IGNORECASE):
                    self.zfs_chk.setChecked(True)

            elif bname == "geom":
                if re.search(r"\bCalc_Hess\s+true\b", bcontent, re.IGNORECASE):
                    self.opt_calcfc.setChecked(True)
                if re.search(r"MaxIter\s+256", bcontent, re.IGNORECASE):
                    self.iter256_chk.setChecked(True)

                # Constraints sub-block
                const_match = re.search(
                    r"Constraints\s+(.*?)\s+end", bcontent, re.IGNORECASE | re.DOTALL
                )
                if const_match:
                    for line in const_match.group(1).splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        # { B 0 1 1.5 C } or { C 0 C }
                        m = re.search(
                            r"\{\s*(\w)\s+(.*?)\s+C\s*\}", line, re.IGNORECASE
                        )
                        if m:
                            c_type_char = m.group(1).upper()
                            parts = m.group(2).split()
                            if parts:
                                c_type = {
                                    "B": "Distance",
                                    "A": "Angle",
                                    "D": "Dihedral",
                                    "C": "Position",
                                }.get(c_type_char, "Distance")
                                if c_type == "Position":
                                    idx_str = " ".join(parts)
                                    val = "0.0"
                                else:
                                    val = parts[-1]
                                    idx_str = " ".join(parts[:-1])
                                self._add_parsed_constraint(c_type, idx_str, val, False)

                # Scan sub-block
                scan_match = re.search(
                    r"Scan\s+(.*?)\s+end", bcontent, re.IGNORECASE | re.DOTALL
                )
                if scan_match:
                    for line in scan_match.group(1).splitlines():
                        line = line.strip()
                        if not line:
                            continue
                        # B 0 1 = 1.0, 2.0, 10
                        m = re.search(
                            r"^([BADC])\s+(.*?)\s*=\s*([^,]+),\s*([^,]+),\s*(\d+)",
                            line,
                            re.IGNORECASE,
                        )
                        if m:
                            c_type_char = m.group(1).upper()
                            idx_str = m.group(2).strip()
                            start = m.group(3).strip()
                            end = m.group(4).strip()
                            steps = m.group(5).strip()
                            c_type = {
                                "B": "Distance",
                                "A": "Angle",
                                "D": "Dihedral",
                                "C": "Position",
                            }.get(c_type_char, "Distance")
                            self._add_parsed_constraint(
                                c_type, idx_str, start, True, end, steps
                            )

        # Post-parse: restore Scan job type if any scan entries exist in the table
        # (on_scan_checkbox_state_changed skips this while ui_ready=False)
        for r in range(self.constraint_table.rowCount()):
            chk_widget = self.constraint_table.cellWidget(r, 3)
            if chk_widget:
                chk = chk_widget.findChild(QCheckBox)
                if chk and chk.isChecked():
                    self.job_type.setCurrentText("Scan (Relaxed Surface)")
                    break

        if hasattr(self, "_current_block_triggers"):
            self._auto_insert_seen_triggers = self._current_block_triggers()
        self.ui_ready = True
        self.update_ui_state()
        self.update_preview()

        _compute_route_residual(self, route)
        self.update_preview()

    def _add_parsed_constraint(
        self, c_type, indices_str, value, is_scan, end="0.0", steps="10"
    ):
        row = self.constraint_table.rowCount()
        self.constraint_table.insertRow(row)

        def create_centered_item(text):
            item = QTableWidgetItem(text)
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            return item

        self.constraint_table.setItem(row, 0, create_centered_item(c_type))
        self.constraint_table.setItem(row, 1, create_centered_item(indices_str))
        self.constraint_table.setItem(row, 2, create_centered_item(value))

        chk_scan = QCheckBox()
        chk_widget = QWidget()
        chk_layout = QHBoxLayout(chk_widget)
        chk_layout.addWidget(chk_scan)
        chk_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        chk_layout.setContentsMargins(0, 0, 0, 0)
        self.constraint_table.setCellWidget(row, 3, chk_widget)

        self.constraint_table.setItem(row, 4, create_centered_item(value))
        self.constraint_table.setItem(row, 5, create_centered_item(end))
        self.constraint_table.setItem(row, 6, create_centered_item(steps))

        def sync_scan_state():
            self.on_scan_checkbox_state_changed(row, chk_scan)
            self.update_preview()

        chk_scan.stateChanged.connect(sync_scan_state)
        chk_scan.setChecked(is_scan)
        sync_scan_state()

    def on_scan_checkbox_state_changed(self, row, chk_scan):
        is_on = chk_scan.isChecked()
        for col in [4, 5, 6]:
            it = self.constraint_table.item(row, col)
            if it:
                if is_on:
                    it.setFlags(it.flags() | Qt.ItemFlag.ItemIsEnabled)
                    it.setForeground(Qt.GlobalColor.black)
                else:
                    it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEnabled)
                    it.setForeground(Qt.GlobalColor.gray)

        # If a scan is enabled, automatically switch the Job Type to "Scan"
        if is_on and getattr(self, "ui_ready", False):
            current_job = self.job_type.currentText()
            scan_text = "Scan (Relaxed Surface)"
            if current_job != scan_text:
                self.job_type.blockSignals(True)
                self.job_type.setCurrentText(scan_text)
                self.job_type.blockSignals(False)

    def setup_blocks_tab(self):
        layout = QVBoxLayout()

        hint = QLabel(
            "Insert a %-block template into the Pre-Coord or Post-Coord "
            "text below. Templates the selected ORCA version does not "
            "accept are greyed and labelled with their valid range."
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)

        self.block_table = QTableWidget(0, 3)
        self.block_table.setHorizontalHeaderLabels(
            ["Template", "Description", "Action"]
        )
        self.block_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self.block_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.block_table.verticalHeader().setVisible(False)
        self.block_table.cellClicked.connect(self._on_block_row_clicked)
        self.block_table.cellDoubleClicked.connect(
            lambda row, _col: self._insert_block_template(row)
        )
        layout.addWidget(self.block_table, 1)

        target_row = QHBoxLayout()
        target_row.addWidget(QLabel("Insert into:"))
        self.block_target_combo = QComboBox()
        self.block_target_combo.addItems(["Pre-Coord", "Post-Coord"])
        target_row.addWidget(self.block_target_combo)
        target_row.addStretch()
        layout.addLayout(target_row)

        # The block texts themselves, edited here and handed back to
        # the main dialog on Apply; Cancel leaves them unchanged there.
        self.block_text_tabs = QTabWidget()
        self.blocks_edit = QTextEdit()
        self.blocks_edit.setPlaceholderText(
            "%-blocks placed before the coordinates, e.g. %scf ... end"
        )
        self.post_blocks_edit = QTextEdit()
        self.post_blocks_edit.setPlaceholderText(
            "%-blocks placed after the coordinates, e.g. %eprnmr ... end"
        )
        for edit in (self.blocks_edit, self.post_blocks_edit):
            edit.setAcceptRichText(False)
        self.block_text_tabs.addTab(self.blocks_edit, "Pre-Coord")
        self.block_text_tabs.addTab(self.post_blocks_edit, "Post-Coord")
        layout.addWidget(self.block_text_tabs, 1)

        self.tab_blocks.setLayout(layout)
        self._refresh_block_templates()

    def _refresh_block_templates(self):
        """Rebuild the template table, greying version-invalid rows."""
        version = self._selected_orca_version()
        templates = orca_blocks.BLOCK_TEMPLATES
        self.block_table.setRowCount(len(templates))
        for row, template in enumerate(templates):
            valid = template.available_in(version)
            desc = template.description
            if not valid:
                desc = f"{desc} [{template.version_label()}]"
            item_name = QTableWidgetItem(template.name)
            item_desc = QTableWidgetItem(desc)
            if not valid:
                for item in (item_name, item_desc):
                    item.setForeground(Qt.GlobalColor.gray)
                    item.setToolTip(
                        f"Not accepted by ORCA {int(version)} "
                        f"({template.version_label()})"
                    )
            btn_insert = QPushButton("Insert")
            btn_insert.setMaximumWidth(70)
            btn_insert.clicked.connect(
                lambda _checked=False, r=row: self._insert_block_template(r)
            )
            self.block_table.setItem(row, 0, item_name)
            self.block_table.setItem(row, 1, item_desc)
            self.block_table.setCellWidget(row, 2, btn_insert)
        self.block_table.resizeColumnsToContents()
        self.block_table.horizontalHeader().setSectionResizeMode(
            1, self.block_table.horizontalHeader().ResizeMode.Stretch
        )

    def _on_block_row_clicked(self, row, _column):
        # Default the insert target to where this template belongs;
        # the user can still override it before pressing Insert.
        template = orca_blocks.BLOCK_TEMPLATES[row]
        self.block_target_combo.setCurrentText(
            "Post-Coord" if template.target == "post" else "Pre-Coord"
        )

    def _append_block_template(self, template, edit):
        """Append *template* to *edit*; edited text is never rewritten.

        Returns the cursor position where the template starts.
        """
        existing = edit.toPlainText()
        cursor = edit.textCursor()
        cursor.movePosition(cursor.MoveOperation.End)
        if existing and not existing.endswith("\n"):
            cursor.insertText("\n")
        start = cursor.position()
        cursor.insertText(template.text)
        cursor.setPosition(start)
        edit.setTextCursor(cursor)
        if template.name not in self.inserted_block_templates:
            self.inserted_block_templates.append(template.name)
        return start

    def _insert_block_template(self, row):
        template = orca_blocks.BLOCK_TEMPLATES[row]
        if self.block_target_combo.currentText() == "Post-Coord":
            edit = self.post_blocks_edit
        else:
            edit = self.blocks_edit
        self.block_text_tabs.setCurrentWidget(edit)
        self._append_block_template(template, edit)
        edit.setFocus()

    def _current_block_triggers(self):
        job_txt = self.job_type.currentText()
        triggers = set()
        if "NEB" in job_txt:
            triggers.add("neb")
        if "Molecular Dynamics" in job_txt:
            triggers.add("md")
        if "IRC" in job_txt:
            triggers.add("irc")
        return triggers

    def _auto_insert_blocks_for_job_type(self, *_signal_args):
        """Append the required block when NEB/MD/IRC is newly chosen.

        The block lands in the Blocks tab Pre-Coord box, visible and
        editable, and reaches the main dialog through the normal
        accept sync. It is appended only when absent from both boxes
        and the job type was not already selected, so an edited block
        is never duplicated or rewritten and deleting it sticks until
        the job type is chosen again. Version greying does not block
        it: the route already asks for that job type.
        """
        if not getattr(self, "ui_ready", False):
            return
        triggers = self._current_block_triggers()
        seen = getattr(self, "_auto_insert_seen_triggers", set())
        combined = (self.get_blocks() + "\n" + self.get_post_blocks()).lower()
        for trigger, template_name in (
            ("neb", "%neb ... end"),
            ("md", "%md ... end"),
            ("irc", "%irc ... end"),
        ):
            if trigger in triggers - seen and f"%{trigger}" not in combined:
                template = next(
                    t
                    for t in orca_blocks.BLOCK_TEMPLATES
                    if t.name == template_name
                )
                self._append_block_template(template, self.blocks_edit)
        self._auto_insert_seen_triggers = triggers

    def get_blocks(self):
        """Pre-Coord %-block text from the Blocks tab."""
        return self.blocks_edit.toPlainText()

    def get_post_blocks(self):
        """Post-Coord %-block text from the Blocks tab."""
        return self.post_blocks_edit.toPlainText()

    def set_blocks_texts(self, blocks_text, post_blocks_text):
        self.blocks_edit.setPlainText(blocks_text or "")
        self.post_blocks_edit.setPlainText(post_blocks_text or "")
        self.inserted_block_templates = []

    def setup_search_tab(self):
        layout = QVBoxLayout()

        filter_row = QHBoxLayout()
        self.search_filter_input = QLineEdit()
        self.search_filter_input.setPlaceholderText(
            "Type to search keywords, methods, basis sets, solvation, dispersion..."
        )
        self.search_filter_input.setClearButtonEnabled(True)
        self.search_filter_input.textChanged.connect(self._filter_search_table)

        self.search_category_combo = QComboBox()
        self.search_category_combo.addItems(
            [
                "All Categories",
                "Job Types",
                "Methods / Functionals",
                "Basis Sets",
                "Solvation",
                "Dispersion",
                "RI / Approximations",
                "Convergence & Grids",
                "Properties / Advanced",
                "Population & Output",
                "Relativistic & Core",
                "Blocks",
            ]
        )
        self.search_category_combo.currentIndexChanged.connect(
            self._filter_search_table
        )

        filter_row.addWidget(QLabel("Search:"))
        filter_row.addWidget(self.search_filter_input, 1)
        filter_row.addWidget(QLabel("Category:"))
        filter_row.addWidget(self.search_category_combo)
        layout.addLayout(filter_row)

        self.search_table = QTableWidget(0, 4)
        self.search_table.setHorizontalHeaderLabels(
            ["Category", "Keyword", "Description", "Action"]
        )
        self.search_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        self.search_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.search_table.horizontalHeader().setStretchLastSection(False)
        self.search_table.cellDoubleClicked.connect(self._on_search_row_double_clicked)

        layout.addWidget(self.search_table)
        self.tab_search.setLayout(layout)
        self._populate_search_database()

    def _populate_search_database(self):
        catalog = list(ORCA_SEARCH_CATALOG)
        existing_keywords = {entry.keyword for entry in catalog}
        for m in ALL_ORCA_METHODS:
            if m not in existing_keywords:
                catalog.append(
                    KeywordEntry("Methods / Functionals", m, f"ORCA method {m}")
                )
                existing_keywords.add(m)
        for b in ALL_ORCA_BASIS_SETS:
            if b not in existing_keywords:
                catalog.append(KeywordEntry("Basis Sets", b, f"ORCA basis set {b}"))
                existing_keywords.add(b)

        for template in orca_blocks.BLOCK_TEMPLATES:
            catalog.append(
                KeywordEntry(
                    "Blocks",
                    template.name,
                    template.description,
                    min_version=template.min_version,
                    max_version=template.max_version,
                )
            )

        self._search_catalog = catalog
        # Rows and Apply buttons are built once; filtering hides rows
        # and a version switch only recolors, so neither rebuilds the
        # thousand-row table.
        self.search_table.setRowCount(len(catalog))
        for row, entry in enumerate(catalog):
            self.search_table.setItem(row, 0, QTableWidgetItem(entry.category))
            self.search_table.setItem(row, 1, QTableWidgetItem(entry.keyword))
            self.search_table.setItem(row, 2, QTableWidgetItem(entry.description))
            btn_apply = QPushButton("Apply")
            btn_apply.setMaximumWidth(70)
            btn_apply.clicked.connect(
                lambda _, k=entry.keyword, c=entry.category, b=btn_apply: (
                    self._apply_search_item(k, c, b)
                )
            )
            self.search_table.setCellWidget(row, 3, btn_apply)
        self.search_table.resizeColumnsToContents()
        self.search_table.horizontalHeader().setStretchLastSection(False)
        self.search_table.horizontalHeader().setSectionResizeMode(
            2, self.search_table.horizontalHeader().ResizeMode.Stretch
        )
        self._recolor_search_table()
        self._filter_search_table()

    def _recolor_search_table(self):
        """Grey entries the selected ORCA version does not accept."""
        version = self._selected_orca_version()
        for row, entry in enumerate(getattr(self, "_search_catalog", [])):
            if entry.min_version is None and entry.max_version is None:
                continue
            valid = entry.available_in(version)
            desc_item = self.search_table.item(row, 2)
            if desc_item is not None:
                desc_item.setText(
                    entry.description
                    if valid
                    else f"{entry.description} [{entry.version_label()}]"
                )
            for col in range(3):
                item = self.search_table.item(row, col)
                if item is None:
                    continue
                item.setForeground(
                    Qt.GlobalColor.black if valid else Qt.GlobalColor.gray
                )
                item.setToolTip(
                    ""
                    if valid
                    else f"Not accepted by ORCA {int(version)} "
                    f"({entry.version_label()})"
                )

    def _filter_search_table(self, *_signal_args):
        query = (self.search_filter_input.text() or "").strip().lower()
        selected_cat = self.search_category_combo.currentText()
        for row, entry in enumerate(getattr(self, "_search_catalog", [])):
            visible = (
                selected_cat == "All Categories"
                or selected_cat == entry.category
            ) and (
                not query
                or query in entry.keyword.lower()
                or query in entry.description.lower()
                or query in entry.category.lower()
            )
            self.search_table.setRowHidden(row, not visible)

    def _on_search_row_double_clicked(self, row, column):
        item_kw = self.search_table.item(row, 1)
        item_cat = self.search_table.item(row, 0)
        btn = self.search_table.cellWidget(row, 3)
        if item_kw and item_cat:
            self._apply_search_item(item_kw.text(), item_cat.text(), btn)

    def _add_search_keyword(self, keyword):
        """Keep a catalog keyword that has no lossless widget mapping."""
        if not keyword:
            return
        if not hasattr(self, "_search_extra_keywords"):
            self._search_extra_keywords = []
        if keyword.casefold() not in {
            item.casefold() for item in self._search_extra_keywords
        }:
            self._search_extra_keywords.append(keyword)

    def _apply_block_template_from_search(self, name):
        """Append a block template to the Pre-Coord box and show it.

        Append only: edited text is never overwritten. The Blocks tab
        comes forward with focus in the Pre-Coord box, cursor at the
        appended template, so it can be edited immediately.
        """
        template = next(
            (t for t in orca_blocks.BLOCK_TEMPLATES if t.name == name), None
        )
        if template is None:
            return
        edit = self.blocks_edit
        self._append_block_template(template, edit)
        self.tabs.setCurrentWidget(self.tab_blocks)
        self.block_text_tabs.setCurrentWidget(edit)
        edit.setFocus()

    def _apply_search_item(self, keyword, category, btn=None):
        """Apply a search result without silently dropping unsupported terms."""
        if category == "Blocks":
            self._apply_block_template_from_search(keyword)
            if btn is not None and hasattr(btn, "setText"):
                btn.setText("Applied!")
                QtCore.QTimer.singleShot(
                    1000, lambda: _restore_apply_button(btn)
                )
            return
        applied_to_control = False
        job_types = {
            "opth": "Optimize H Only (OptH)",
            "opt": "Optimization Only (Opt)",
            "opt freq": "Optimization + Freq (Opt Freq)",
            "freq": "Frequency Only (Freq)",
            "sp": "Single Point Energy (SP)",
            "optts": "Transition State Opt (OptTS)",
            "scan": "Scan (Relaxed Surface)",
            "irc": "IRC (Intrinsic Reaction Coordinate)",
            "neb": "NEB (Nudged Elastic Band)",
        }
        normalized = keyword.casefold()
        if category == "Job Types" and normalized in job_types:
            self.job_type.setCurrentText(job_types[normalized])
            applied_to_control = True
        elif category == "Job Types" and keyword == "NumFreq":
            self.job_type.setCurrentText("Frequency Only (Freq)")
            self.freq_num.setChecked(True)
            applied_to_control = True
        elif category == "Job Types" and keyword in {
            "TightOpt",
            "VeryTightOpt",
            "LooseOpt",
            "CalcFC",
            "CalcHess",
        }:
            self.job_type.setCurrentText(
                "Transition State Opt (OptTS)"
                if keyword == "CalcHess"
                else "Optimization Only (Opt)"
            )
            getattr(
                self,
                {
                    "TightOpt": "opt_tight",
                    "VeryTightOpt": "opt_verytight",
                    "LooseOpt": "opt_loose",
                    "CalcFC": "opt_calcfc",
                    "CalcHess": "opt_ts_mode",
                }[keyword],
            ).setChecked(True)
            applied_to_control = True
        elif category == "Job Types" and keyword == "MaxIter 256":
            self.job_type.setCurrentText("Optimization Only (Opt)")
            self.iter256_chk.setChecked(True)
            applied_to_control = True
        elif category == "Job Types" and keyword == "Raman":
            self.job_type.setCurrentText("Frequency Only (Freq)")
            self.freq_raman.setChecked(True)
            applied_to_control = True
        elif category == "Methods / Functionals":
            self.method_name.setCurrentText(keyword)
            if self.method_name.isEditable():
                self.method_name.setEditText(keyword)
            applied_to_control = True
        elif category == "Basis Sets":
            self.basis_set.setCurrentText(keyword)
            if self.basis_set.isEditable():
                self.basis_set.setEditText(keyword)
            applied_to_control = True
        elif category == "Solvation":
            model, _, rest = keyword.partition("(")
            solvent = rest.removesuffix(")")
            model_text = "CPC(Water) (Short)" if keyword == "CPC(Water)" else model
            if self.solv_model.findText(model_text) >= 0:
                self.solv_model.setCurrentText(model_text)
                if solvent and self.solvent.findText(solvent) >= 0:
                    self.solvent.setCurrentText(solvent)
                applied_to_control = True
        elif category == "Dispersion" and self.dispersion.findText(keyword) >= 0:
            self.dispersion.setCurrentText(keyword)
            applied_to_control = True
        elif category == "Convergence & Grids":
            controls = {
                "SloppySCF": "scf_sloppy",
                "LooseSCF": "scf_loose",
                "NormalSCF": "scf_normal",
                "TightSCF": "scf_tight",
                "VeryTightSCF": "scf_verytight",
                "ExtremeSCF": "scf_extreme",
                "SlowConv": "scf_slowconv",
                "VerySlowConv": "scf_veryslowconv",
            }
            if keyword in controls:
                getattr(self, controls[keyword]).setChecked(True)
                applied_to_control = True
            elif self.grid_combo.findText(keyword) >= 0:
                self.grid_combo.setCurrentText(keyword)
                applied_to_control = True
        elif category == "RI / Approximations":
            if keyword == "RIJCOSX":
                self.rijcosx.setChecked(True)
                applied_to_control = True
            elif keyword == "NoRI":
                self.rijcosx.setChecked(False)
                self.nori_chk.setChecked(True)
                applied_to_control = True
            elif keyword == "RI-SOMF(1X)":
                self.somf_chk.setChecked(True)
                applied_to_control = True
        elif category == "Properties / Advanced":
            controls = {
                "EPR": "epr_chk",
                "ZFS": "zfs_chk",
                "Polarizability": "pol_chk",
                "Hyperpol": "hyperpol_chk",
                "UKS": "bs_chk",
            }
            if keyword == "NMR":
                self.job_type.setCurrentText("NMR")
                applied_to_control = True
            elif keyword == "MOREAD":
                # Route the checkbox, not a raw keyword: moread_chk is what
                # actually emits "MOREAD" (see generate_input_content), and
                # ticking it surfaces the MO File field the %moinp directive
                # needs -- a bare raw "MOREAD" left no clue a filename was
                # ever required.
                self.moread_chk.setChecked(True)
                applied_to_control = True
            elif keyword in controls:
                getattr(self, controls[keyword]).setChecked(True)
                applied_to_control = True
            elif keyword in {"TD-DFT", "TDA", "Singlets", "Triplets"}:
                self.tddft_enable.setChecked(True)
                if keyword == "TDA":
                    self.tddft_tda.setChecked(True)
                elif keyword == "Triplets":
                    self.tddft_triplets.setChecked(True)
                applied_to_control = True

        if not applied_to_control:
            self._add_search_keyword(keyword)
        self.update_preview()
        if btn is not None and hasattr(btn, "setText"):
            btn.setText("Applied!")
            QtCore.QTimer.singleShot(1000, lambda: _restore_apply_button(btn))

    def closeEvent(self, event):
        self.disable_picking()
        super().closeEvent(event)

    def accept(self):
        self.disable_picking()
        super().accept()

    def reject(self):
        self.disable_picking()
        super().reject()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            focused = self.focusWidget()
            if isinstance(focused, (QLineEdit, QComboBox, QSpinBox, QTextEdit)):
                focused.clearFocus()
                return
        super().keyPressEvent(event)
