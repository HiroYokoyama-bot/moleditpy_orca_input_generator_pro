"""Blocks tab: template catalog and builder/main-dialog text sync.

The catalog tests load constants.py and orca_blocks.py directly (no Qt
needed). The dialog tests reuse the real-Qt module copy from
test_main_dialog_extended and skip where real PySide6/RDKit are
unavailable.
"""

import importlib.util
import os
import sys
import types
import unittest

import pytest

_REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))


def _load(name, filename):
    path = os.path.join(_REPO_ROOT, "orca_input_generator_pro", filename)
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


_saved_pkg = sys.modules.get("orca_input_generator_pro")
_pkg = types.ModuleType("orca_input_generator_pro")
_pkg.__path__ = [os.path.join(_REPO_ROOT, "orca_input_generator_pro")]
sys.modules["orca_input_generator_pro"] = _pkg
try:
    C = _load("orca_input_generator_pro.constants", "constants.py")
    B = _load("orca_input_generator_pro.orca_blocks", "orca_blocks.py")
finally:
    # Do not shadow the real package for other test modules.
    if _saved_pkg is not None:
        sys.modules["orca_input_generator_pro"] = _saved_pkg
    else:
        del sys.modules["orca_input_generator_pro"]
    sys.modules.pop("orca_input_generator_pro.constants", None)
    sys.modules.pop("orca_input_generator_pro.orca_blocks", None)
V = C.OrcaVersion


def _template(name):
    for template in B.BLOCK_TEMPLATES:
        if template.name == name:
            return template
    raise AssertionError(f"{name} not in BLOCK_TEMPLATES")


class TestBlockTemplateCatalog(unittest.TestCase):
    def test_unique_names(self):
        names = [t.name for t in B.BLOCK_TEMPLATES]
        self.assertEqual(len(names), len(set(names)))

    def test_version_bounds_are_sane(self):
        for template in B.BLOCK_TEMPLATES:
            for bound in (template.min_version, template.max_version):
                if bound is not None:
                    self.assertIn(bound, C.ORCA_VERSIONS, template)
            if template.min_version is not None and template.max_version is not None:
                self.assertLessEqual(
                    template.min_version, template.max_version, template
                )
            self.assertTrue(
                any(template.available_in(v) for v in C.ORCA_VERSIONS), template
            )

    def test_targets_are_pre_or_post(self):
        for template in B.BLOCK_TEMPLATES:
            self.assertIn(template.target, ("pre", "post"), template)

    def test_documented_version_tags(self):
        self.assertEqual(_template("DFT Grid (DefGrid2)").min_version, V.V5)
        self.assertEqual(_template("%compound ... EndRun").min_version, V.V6)
        self.assertEqual(_template("%docker ... end").min_version, V.V6)
        self.assertEqual(_template("%solvator ... end").min_version, V.V6)
        self.assertFalse(_template("%docker ... end").available_in(V.V5))
        self.assertTrue(_template("%docker ... end").available_in(V.V7))

    def test_audit_templates_present_with_tags(self):
        expected = {
            "%irc ... end": None,
            "%moist ... end": V.V7,
            "%goat ... end": V.V6,
            "%dhs ... end": V.V7,
            "%nbo ... end": None,
            "%symmetry ... end": None,
            "%xtb ... end": None,
            "%vpt2 ... end": None,
            "%mecp ... end": None,
            "%conical ... end": None,
            "%eda ... end": None,
            "%method (GPU)": V.V7,
        }
        for name, min_version in expected.items():
            self.assertEqual(_template(name).min_version, min_version, name)
        self.assertFalse(_template("%moist ... end").available_in(V.V6))
        self.assertFalse(_template("%goat ... end").available_in(V.V5))
        self.assertEqual(len(B.BLOCK_TEMPLATES), 38)

    def test_frag_template_orca7_ghostfrags_form(self):
        text = _template("%frag (BSSE/Counterpoise)").text
        # Active (uncommented) GhostFrags sits inside the %frag block;
        # the pre-7 %geom form is present only as a comment.
        active = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
        self.assertTrue(any("GhostFrags {2} end" in ln for ln in active))
        self.assertFalse(any(ln.strip() == "%geom" for ln in active))
        self.assertIn("# %geom", text)

    def test_usesym_catalog_keywords(self):
        entries = {e.keyword: e for e in C.ORCA_SEARCH_CATALOG}
        for keyword in ("UseSym", "NoUseSym"):
            self.assertIn(keyword, entries)
            self.assertIsNone(entries[keyword].min_version)
            self.assertIsNone(entries[keyword].max_version)

    def test_post_coord_templates(self):
        self.assertEqual(_template("%eprnmr (NMR/J-coupling)").target, "post")
        self.assertEqual(_template("%frag (BSSE/Counterpoise)").target, "post")

    def test_templates_are_nonempty(self):
        for template in B.BLOCK_TEMPLATES:
            self.assertTrue(template.text.strip(), template)
            self.assertTrue(template.description.strip(), template)


try:
    from .test_main_dialog_extended import (
        _RealDialogTestCase,
        keyword_builder_mod,
        main_dialog_mod,
    )
except BaseException:  # real PySide6/RDKit unavailable (module skips itself)
    keyword_builder_mod = None
    _RealDialogTestCase = unittest.TestCase
    main_dialog_mod = None


@pytest.mark.skipif(keyword_builder_mod is None, reason="real Qt unavailable")
class TestBlocksTab(unittest.TestCase):
    def _dialog(self, **kw):
        return keyword_builder_mod.OrcaKeywordBuilderDialog(
            None, "! B3LYP def2-SVP", **kw
        )

    def _row(self, name):
        from orca_input_generator_pro.orca_blocks import BLOCK_TEMPLATES

        return [t.name for t in BLOCK_TEMPLATES].index(name)

    def test_initial_texts_shown(self):
        dlg = self._dialog(blocks_text="%scf\nend\n", post_blocks_text="%freq\nend\n")
        self.assertEqual(dlg.get_blocks(), "%scf\nend\n")
        self.assertEqual(dlg.get_post_blocks(), "%freq\nend\n")

    def test_insert_appends_to_pre_coord_by_default(self):
        dlg = self._dialog()
        row = self._row("%scf ... end")
        dlg._on_block_row_clicked(row, 0)
        self.assertEqual(dlg.block_target_combo.currentText(), "Pre-Coord")
        dlg._insert_block_template(row)
        self.assertIn("%scf", dlg.get_blocks())
        self.assertEqual(dlg.get_post_blocks(), "")
        self.assertIn("%scf ... end", dlg.inserted_block_templates)

    def test_insert_post_coord_template_defaults_to_post(self):
        dlg = self._dialog()
        row = self._row("%frag (BSSE/Counterpoise)")
        dlg._on_block_row_clicked(row, 0)
        self.assertEqual(dlg.block_target_combo.currentText(), "Post-Coord")
        dlg._insert_block_template(row)
        self.assertIn("%frag", dlg.get_post_blocks())
        self.assertEqual(dlg.get_blocks(), "")

    def test_insert_target_can_be_overridden(self):
        dlg = self._dialog()
        row = self._row("%frag (BSSE/Counterpoise)")
        dlg._on_block_row_clicked(row, 0)
        dlg.block_target_combo.setCurrentText("Pre-Coord")
        dlg._insert_block_template(row)
        self.assertIn("%frag", dlg.get_blocks())

    def test_greying_follows_version(self):
        dlg = self._dialog()
        row = self._row("%docker ... end")
        self.assertNotIn("[ORCA", dlg.block_table.item(row, 1).text())
        dlg.orca_version.setCurrentText("ORCA 4")
        self.assertIn("[ORCA 6+]", dlg.block_table.item(row, 1).text())
        from PySide6.QtGui import QColor

        color = dlg.block_table.item(row, 0).foreground().color()
        grey = QColor(keyword_builder_mod.Qt.GlobalColor.gray)
        self.assertEqual(color.name(), grey.name())
        # Greyed templates still insert.
        dlg._on_block_row_clicked(row, 0)
        dlg._insert_block_template(row)
        self.assertIn("%docker", dlg.get_blocks())

    def test_store_restore_round_trip(self):
        dlg = self._dialog(blocks_text="%scf\nend\n")
        dlg.store_state()
        dlg.set_blocks_texts("changed", "changed post")
        dlg.restore_state()
        self.assertEqual(dlg.get_blocks(), "%scf\nend\n")
        self.assertEqual(dlg.get_post_blocks(), "")


@pytest.mark.skipif(keyword_builder_mod is None, reason="real Qt unavailable")
class TestBlocksSyncWithMainDialog(_RealDialogTestCase):
    def _main_dialog(self):
        dialog = self._make_dialog()
        self.addCleanup(dialog.deleteLater)
        return dialog

    def test_accept_writes_both_texts_back(self):
        from PySide6.QtWidgets import QDialog

        dialog = self._main_dialog()
        dialog.adv_edit.setPlainText("%scf\nend\n")
        builder = keyword_builder_mod.OrcaKeywordBuilderDialog(
            None,
            dialog.keywords_edit.toPlainText(),
            blocks_text=dialog.adv_edit.toPlainText(),
            post_blocks_text=dialog.post_adv_edit.toPlainText(),
        )
        self.addCleanup(builder.deleteLater)
        builder.blocks_edit.setPlainText("%geom\nend\n")
        builder.post_blocks_edit.setPlainText("%freq\nend\n")
        dialog.builder_dialog = builder
        dialog.on_builder_finished(QDialog.DialogCode.Accepted)
        self.assertEqual(dialog.adv_edit.toPlainText(), "%geom\nend\n")
        self.assertEqual(dialog.post_adv_edit.toPlainText(), "%freq\nend\n")

    def test_cancel_leaves_both_texts_unchanged(self):
        from PySide6.QtWidgets import QDialog

        dialog = self._main_dialog()
        dialog.adv_edit.setPlainText("%scf\nend\n")
        dialog.post_adv_edit.setPlainText("%freq\nend\n")
        builder = keyword_builder_mod.OrcaKeywordBuilderDialog(
            None,
            dialog.keywords_edit.toPlainText(),
            blocks_text=dialog.adv_edit.toPlainText(),
            post_blocks_text=dialog.post_adv_edit.toPlainText(),
        )
        self.addCleanup(builder.deleteLater)
        builder.blocks_edit.setPlainText("discarded")
        builder.post_blocks_edit.setPlainText("discarded post")
        dialog.builder_dialog = builder
        dialog.on_builder_finished(QDialog.DialogCode.Rejected)
        self.assertEqual(dialog.adv_edit.toPlainText(), "%scf\nend\n")
        self.assertEqual(dialog.post_adv_edit.toPlainText(), "%freq\nend\n")


@pytest.mark.skipif(keyword_builder_mod is None, reason="real Qt unavailable")
class TestSearchBlocks(unittest.TestCase):
    def _dialog(self, **kw):
        return keyword_builder_mod.OrcaKeywordBuilderDialog(
            None, "! B3LYP def2-SVP", **kw
        )

    def _search_rows(self, dlg, query):
        dlg.search_filter_input.setText(query)
        return [
            (dlg.search_table.item(r, 0).text(), dlg.search_table.item(r, 1).text())
            for r in range(dlg.search_table.rowCount())
            if not dlg.search_table.isRowHidden(r)
        ]

    def test_search_finds_block_by_name_and_description(self):
        dlg = self._dialog()
        rows = self._search_rows(dlg, "eprnmr")
        self.assertIn(("Blocks", "%eprnmr (NMR/J-coupling)"), rows)
        rows = self._search_rows(dlg, "geom")
        self.assertIn(("Blocks", "%geom ... end"), rows)

    def test_apply_appends_once_and_focuses_blocks_tab(self):
        dlg = self._dialog(blocks_text="%scf\n  MaxIter 999  # edited\nend\n")
        dlg._apply_search_item("%geom ... end", "Blocks")
        text = dlg.get_blocks()
        self.assertTrue(text.startswith("%scf\n  MaxIter 999  # edited\nend\n"))
        self.assertEqual(text.count("%geom"), 1)
        self.assertIs(dlg.tabs.currentWidget(), dlg.tab_blocks)
        self.assertIs(dlg.block_text_tabs.currentWidget(), dlg.blocks_edit)
        cursor = dlg.blocks_edit.textCursor()
        self.assertTrue(text[cursor.position() :].startswith("%geom"))

    def test_greyed_block_template_still_applies(self):
        dlg = self._dialog()
        dlg.orca_version.setCurrentText("ORCA 4")
        rows = self._search_rows(dlg, "docker")
        self.assertIn(("Blocks", "%docker ... end"), rows)
        dlg._apply_search_item("%docker ... end", "Blocks")
        self.assertIn("%docker", dlg.get_blocks())

    def test_edited_text_preserved_on_reopen(self):
        edited = "%geom\n  MaxIter 42  # my edit\nend\n\n# trailing note"
        dlg = self._dialog(blocks_text=edited)
        self.assertEqual(dlg.get_blocks(), edited)
        dlg.set_blocks_texts(edited, "")
        self.assertEqual(dlg.get_blocks(), edited)


@pytest.mark.skipif(keyword_builder_mod is None, reason="real Qt unavailable")
class TestAutoInsertBlocks(unittest.TestCase):
    def _dialog(self, route="! B3LYP def2-SVP Opt", **kw):
        return keyword_builder_mod.OrcaKeywordBuilderDialog(None, route, **kw)

    def test_neb_inserted_once_then_edited_kept(self):
        dlg = self._dialog()
        dlg.job_type.setCurrentText("NEB (Nudged Elastic Band)")
        self.assertEqual(dlg.get_blocks().count("%neb"), 1)
        edited = dlg.get_blocks().replace('"product.xyz"', '"my_product.xyz"')
        dlg.blocks_edit.setPlainText(edited)
        dlg.job_type.setCurrentText("Optimization Only (Opt)")
        dlg.job_type.setCurrentText("NEB (Nudged Elastic Band)")
        self.assertEqual(dlg.get_blocks(), edited)

    def test_deleted_auto_block_not_readded_until_job_rechosen(self):
        dlg = self._dialog()
        dlg.job_type.setCurrentText("NEB (Nudged Elastic Band)")
        self.assertIn("%neb", dlg.get_blocks())
        dlg.blocks_edit.setPlainText("")
        # Reopen with the same job: deletion sticks.
        dlg.parse_route("! B3LYP def2-SVP NEB-TS")
        self.assertNotIn("%neb", dlg.get_blocks())
        # Switch away and back: newly chosen, inserted again.
        dlg.job_type.setCurrentText("Optimization Only (Opt)")
        dlg.job_type.setCurrentText("NEB (Nudged Elastic Band)")
        self.assertEqual(dlg.get_blocks().count("%neb"), 1)

    def test_existing_block_in_post_box_not_duplicated(self):
        dlg = self._dialog(post_blocks_text="%neb\n  Product x.xyz\nend\n")
        dlg.job_type.setCurrentText("NEB (Nudged Elastic Band)")
        self.assertNotIn("%neb", dlg.get_blocks())

    def test_md_inserted_into_blocks_tab(self):
        dlg = self._dialog()
        dlg.job_type.setCurrentText("MD (Molecular Dynamics)")
        self.assertEqual(dlg.get_blocks().count("%md"), 1)

    def test_irc_inserted_once_and_deletion_sticks(self):
        dlg = self._dialog()
        dlg.job_type.setCurrentText("IRC (Intrinsic Reaction Coordinate)")
        self.assertEqual(dlg.get_blocks().count("%irc"), 1)
        dlg.blocks_edit.setPlainText("")
        dlg.parse_route("! B3LYP def2-SVP IRC")
        self.assertNotIn("%irc", dlg.get_blocks())
        dlg.job_type.setCurrentText("Optimization Only (Opt)")
        dlg.job_type.setCurrentText("IRC (Intrinsic Reaction Coordinate)")
        self.assertEqual(dlg.get_blocks().count("%irc"), 1)

    def test_loaded_neb_route_does_not_auto_insert(self):
        # Route from loading an input: no magic insertion on open.
        dlg = self._dialog(route="! B3LYP def2-SVP NEB-TS")
        self.assertNotIn("%neb", dlg.get_blocks())
