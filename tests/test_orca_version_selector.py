"""ORCA version selector: catalog data model and builder behaviour.

The catalog tests load constants.py directly (no Qt needed). The dialog
tests reuse the real-Qt module copy from test_main_dialog_extended and
skip where real PySide6/RDKit are unavailable.
"""

import importlib.util
import os
import unittest

import pytest

_REPO_ROOT = os.path.normpath(os.path.join(os.path.dirname(__file__), ".."))


def _load_constants():
    path = os.path.join(_REPO_ROOT, "orca_input_generator_pro", "constants.py")
    spec = importlib.util.spec_from_file_location(
        "orca_input_generator_pro.constants", path
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


C = _load_constants()
V = C.OrcaVersion


def _entry(keyword):
    for entry in C.ORCA_SEARCH_CATALOG:
        if entry.keyword == keyword:
            return entry
    raise AssertionError(f"{keyword} not in catalog")


class TestCatalogInvariants(unittest.TestCase):
    def test_no_duplicate_category_keyword(self):
        seen = [(e.category, e.keyword) for e in C.ORCA_SEARCH_CATALOG]
        self.assertEqual(len(seen), len(set(seen)))

    def test_version_bounds_are_sane(self):
        for entry in C.ORCA_SEARCH_CATALOG:
            for bound in (entry.min_version, entry.max_version):
                if bound is not None:
                    self.assertIn(bound, C.ORCA_VERSIONS, entry)
            if entry.min_version is not None and entry.max_version is not None:
                self.assertLessEqual(entry.min_version, entry.max_version, entry)

    def test_every_entry_reachable_in_some_version(self):
        for entry in C.ORCA_SEARCH_CATALOG:
            self.assertTrue(
                any(entry.available_in(v) for v in C.ORCA_VERSIONS), entry
            )

    def test_versions_newest_first(self):
        self.assertEqual(
            list(C.ORCA_VERSIONS), sorted(C.ORCA_VERSIONS, reverse=True)
        )


class TestVersionAvailability(unittest.TestCase):
    def test_legacy_grid_keywords_are_orca4_only(self):
        for keyword in ("Grid4", "Grid5", "Grid6", "NoFinalGrid"):
            entry = _entry(keyword)
            self.assertTrue(entry.available_in(V.V4), keyword)
            for version in (V.V5, V.V6, V.V7):
                self.assertFalse(entry.available_in(version), keyword)
            self.assertEqual(entry.version_label(), "ORCA 4 only")

    def test_defgrid_from_orca5(self):
        for keyword in ("defgrid1", "defgrid2", "defgrid3"):
            entry = _entry(keyword)
            self.assertFalse(entry.available_in(V.V4), keyword)
            for version in (V.V5, V.V6, V.V7):
                self.assertTrue(entry.available_in(version), keyword)
            self.assertEqual(entry.version_label(), "ORCA 5+")

    def test_goat_from_orca6(self):
        entry = _entry("GOAT")
        self.assertFalse(entry.available_in(V.V4))
        self.assertFalse(entry.available_in(V.V5))
        self.assertTrue(entry.available_in(V.V6))
        self.assertTrue(entry.available_in(V.V7))
        self.assertEqual(entry.version_label(), "ORCA 6+")

    def test_orca5_additions(self):
        for keyword in ("D4", "TRAH", "NoTRAH"):
            entry = _entry(keyword)
            self.assertFalse(entry.available_in(V.V4), keyword)
            for version in (V.V5, V.V6, V.V7):
                self.assertTrue(entry.available_in(version), keyword)

    def test_orca6_additions(self):
        for keyword in (
            "QUICKDOCK",
            "DOCK(GFN2-XTB)",
            "DELTASCF",
            "r2SCAN0",
            "wB97X-3c",
            "B3LYP-3c",
            "GOAT-COARSE",
            "MD-L-OptH",
            "HGBS-5",
            "vDZP",
            "pcX-1",
            "aug-pcH-4",
            "CRENBL",
        ):
            entry = _entry(keyword)
            self.assertFalse(entry.available_in(V.V5), keyword)
            self.assertTrue(entry.available_in(V.V6), keyword)
            self.assertTrue(entry.available_in(V.V7), keyword)

    def test_orca7_additions(self):
        for keyword in (
            "COACH",
            "SKALA",
            "SURFF",
            "g-xTB",
            "RIJK-MP2",
            "CSF-ROPT2",
            "NormalPNO/2026",
            "TightPNO/2026",
            "SmartSCF",
            "COSX26",
            "IEFPCM",
            "GSOLV",
            "LooseIRC",
            "DHS-TS",
            "pecS-1",
            "SIGMADZ2",
            "qavg-vSZPs",
            "lcecp-1-TZVP",
            "LibXC(LAK)",
            "LibXC(SSB)",
            "LibXC(CF22D)",
            "LibXC(FX175-WPBE)",
            "LibXC(M06-HF)",
            "LibXC(MN12L)",
            "LibXC(wB97X-2)",
        ):
            entry = _entry(keyword)
            self.assertFalse(entry.available_in(V.V6), keyword)
            self.assertTrue(entry.available_in(V.V7), keyword)
            self.assertEqual(entry.version_label(), "ORCA 7+", keyword)

    def test_never_valid_keywords_stay_out(self):
        keywords = {e.keyword for e in C.ORCA_SEARCH_CATALOG}
        for keyword in (
            "NoGrid",
            "NoAux",
            "Hessian",
            "NumHess",
            "SOMO",
            "OptRot",
            "EPRNMR",
            "RI-J",
            "COSX",
            "AutoTRAH",
            "LibXC(PBE0)",
        ):
            self.assertNotIn(keyword, keywords)
        for method in ("PM6", "SSB-D", "wPBE", "MN12-L"):
            self.assertNotIn(method, C.ALL_ORCA_METHODS)

    def test_new_methods_and_basis_sets_listed(self):
        for method in ("COACH", "SKALA", "SURFF", "B3LYP-3c", "r2SCANh"):
            self.assertIn(method, C.ALL_ORCA_METHODS)
        for basis in ("HGBS-5", "CRENBL", "pecS-1", "SIGMAQZ0", "lcecp-2-QZVPP"):
            self.assertIn(basis, C.ALL_ORCA_BASIS_SETS)
        # Kept valid for every version by decision, despite its absence
        # from the ORCA 7.0 manual basis-set table.
        self.assertIn("ma-def2-QZVP", C.ALL_ORCA_BASIS_SETS)
        for version in C.ORCA_VERSIONS:
            self.assertTrue(C.keyword_available_in("ma-def2-QZVP", version))

    def test_untagged_entries_available_everywhere(self):
        entry = _entry("Opt")
        for version in C.ORCA_VERSIONS:
            self.assertTrue(entry.available_in(version))
        self.assertEqual(entry.version_label(), "")

    def test_catalog_for_version_is_pure_filter(self):
        for version in C.ORCA_VERSIONS:
            filtered = C.catalog_for_version(C.ORCA_SEARCH_CATALOG, version)
            self.assertTrue(all(e.available_in(version) for e in filtered))
            self.assertEqual(
                len(filtered),
                sum(1 for e in C.ORCA_SEARCH_CATALOG if e.available_in(version)),
            )

    def test_keyword_available_in_outside_catalog(self):
        # Methods/basis sets/free text are not version-tagged.
        for version in C.ORCA_VERSIONS:
            self.assertTrue(C.keyword_available_in("B3LYP", version))
        self.assertFalse(C.keyword_available_in("grid5", V.V7))
        self.assertTrue(C.keyword_available_in("GRID5", V.V4))

    def test_grid_keywords_per_version(self):
        self.assertEqual(
            C.grid_keywords_for_version(V.V4), ["Grid4", "Grid5", "Grid6"]
        )
        for version in (V.V5, V.V6, V.V7):
            self.assertEqual(
                C.grid_keywords_for_version(version),
                ["defgrid1", "defgrid2", "defgrid3"],
            )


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
class TestBuilderVersionSelector(unittest.TestCase):
    def _dialog(self, route=""):
        return keyword_builder_mod.OrcaKeywordBuilderDialog(None, route)

    def _search_row(self, dlg, keyword):
        for row in range(dlg.search_table.rowCount()):
            if dlg.search_table.item(row, 1).text() == keyword:
                return row
        return None

    def _is_greyed(self, dlg, keyword):
        row = self._search_row(dlg, keyword)
        self.assertIsNotNone(row, keyword)
        from PySide6.QtGui import QColor

        color = dlg.search_table.item(row, 1).foreground().color()
        grey = QColor(keyword_builder_mod.Qt.GlobalColor.gray)
        return color.name() == grey.name()

    def test_default_is_orca7_with_defgrid_combo(self):
        dlg = self._dialog()
        self.assertEqual(dlg.orca_version.currentText(), "ORCA 7")
        items = [dlg.grid_combo.itemText(i) for i in range(dlg.grid_combo.count())]
        self.assertEqual(items, ["Default", "defgrid1", "defgrid2", "defgrid3"])

    def test_search_tab_shows_all_and_greys_invalid(self):
        dlg = self._dialog()
        rows_before = dlg.search_table.rowCount()
        # ORCA 7: legacy grid greyed and labelled, defgrid plain.
        self.assertTrue(self._is_greyed(dlg, "Grid5"))
        self.assertFalse(self._is_greyed(dlg, "defgrid3"))
        row = self._search_row(dlg, "Grid5")
        self.assertIn("[ORCA 4 only]", dlg.search_table.item(row, 2).text())

        dlg.orca_version.setCurrentText("ORCA 4")
        self.assertEqual(dlg.search_table.rowCount(), rows_before)
        self.assertFalse(self._is_greyed(dlg, "Grid5"))
        self.assertTrue(self._is_greyed(dlg, "defgrid3"))
        row = self._search_row(dlg, "defgrid3")
        self.assertIn("[ORCA 5+]", dlg.search_table.item(row, 2).text())
        items = [dlg.grid_combo.itemText(i) for i in range(dlg.grid_combo.count())]
        self.assertEqual(items, ["Default", "Grid4", "Grid5", "Grid6"])

        dlg.orca_version.setCurrentText("ORCA 7")
        self.assertTrue(self._is_greyed(dlg, "Grid5"))
        self.assertFalse(self._is_greyed(dlg, "defgrid3"))

    def test_orca7_keyword_greyed_below_7(self):
        dlg = self._dialog()
        self.assertFalse(self._is_greyed(dlg, "COACH"))
        self.assertFalse(self._is_greyed(dlg, "LibXC(LAK)"))
        dlg.orca_version.setCurrentText("ORCA 6")
        self.assertTrue(self._is_greyed(dlg, "COACH"))
        self.assertTrue(self._is_greyed(dlg, "LibXC(LAK)"))
        self.assertFalse(self._is_greyed(dlg, "GOAT"))
        dlg.orca_version.setCurrentText("ORCA 5")
        self.assertTrue(self._is_greyed(dlg, "GOAT"))
        self.assertFalse(self._is_greyed(dlg, "D4"))
        dlg.orca_version.setCurrentText("ORCA 4")
        self.assertTrue(self._is_greyed(dlg, "D4"))
        self.assertFalse(self._is_greyed(dlg, "NoFinalGrid"))

    def test_switch_keeps_pno_2026_selection_in_route(self):
        dlg = self._dialog("! DLPNO-CCSD(T) def2-TZVP TightPNO/2026 Opt")
        self.assertEqual(dlg.pno_preset.currentText(), "TightPNO/2026")
        dlg.orca_version.setCurrentText("ORCA 6")
        self.assertEqual(dlg.pno_preset.currentText(), "Default")
        self.assertIn("TightPNO/2026", dlg.get_route())

    def test_applying_greyed_keyword_still_works(self):
        dlg = self._dialog("! B3LYP def2-SVP Opt")
        dlg._apply_search_item("Grid5", "Convergence & Grids")
        self.assertIn("Grid5", dlg.get_route())

    def test_switch_keeps_unavailable_selection_in_route(self):
        dlg = self._dialog("! B3LYP def2-SVP defgrid3 Opt")
        self.assertEqual(dlg.grid_combo.currentText(), "defgrid3")
        dlg.orca_version.setCurrentText("ORCA 4")
        self.assertEqual(dlg.grid_combo.currentText(), "Default")
        self.assertIn("defgrid3", dlg.get_route())

    def test_switch_keeps_goat_job_in_route(self):
        dlg = self._dialog()
        dlg.job_type.setCurrentText("GOAT (Global Search)")
        dlg.orca_version.setCurrentText("ORCA 5")
        self.assertIn("GOAT", dlg.get_route())

    def test_legacy_route_loads_regardless_of_selector(self):
        dlg = self._dialog("! B3LYP def2-SVP Grid5 Opt")
        self.assertEqual(dlg.orca_version.currentText(), "ORCA 7")
        self.assertIn("Grid5", dlg.get_route())

    def test_version_choice_persists_with_builder_state(self):
        dlg = self._dialog()
        dlg.orca_version.setCurrentText("ORCA 4")
        dlg.store_state()
        dlg.orca_version.setCurrentText("ORCA 7")
        dlg.restore_state()
        self.assertEqual(dlg.orca_version.currentText(), "ORCA 4")


    def test_initial_version_from_host_preference(self):
        dlg = keyword_builder_mod.OrcaKeywordBuilderDialog(
            None, "! B3LYP def2-SVP Grid5 Opt", orca_version=4
        )
        self.assertEqual(dlg.orca_version.currentText(), "ORCA 4")
        self.assertEqual(dlg.orca_version_value(), 4)
        self.assertEqual(dlg.grid_combo.currentText(), "Grid5")
        self.assertIn("Grid5", dlg.get_route())


@pytest.mark.skipif(keyword_builder_mod is None, reason="real Qt unavailable")
class TestPresetOrcaVersion(_RealDialogTestCase):
    def _preset(self, **extra):
        data = {
            "nproc": 4,
            "maxcore": 2000,
            "route": "! B3LYP def2-SVP Opt",
            "adv": "",
            "adv_post": "",
            "coord_format": "Cartesian (XYZ)",
        }
        data.update(extra)
        return data

    def test_preset_with_version_sets_selector(self):
        dlg = self._make_dialog()
        dlg.open_keyword_builder()
        self.assertEqual(dlg.builder_dialog.orca_version.currentText(), "ORCA 7")
        dlg.presets_data["Legacy"] = self._preset(orca_version=4)
        dlg.update_preset_combo()
        dlg.preset_combo.setCurrentText("Legacy")
        self.assertEqual(dlg.builder_dialog.orca_version.currentText(), "ORCA 4")
        # Loading a preset must not overwrite the Global preference.
        self.assertNotEqual(
            dlg.presets_data.get("Global", {}).get("orca_version"), 4
        )

    def test_old_preset_without_version_leaves_selector(self):
        dlg = self._make_dialog()
        dlg._orca_version_pref = 5
        dlg.open_keyword_builder()
        self.assertEqual(dlg.builder_dialog.orca_version.currentText(), "ORCA 5")
        dlg.presets_data["Old"] = self._preset()
        dlg.update_preset_combo()
        dlg.preset_combo.setCurrentText("Old")
        self.assertEqual(dlg.builder_dialog.orca_version.currentText(), "ORCA 5")
        self.assertEqual(dlg._orca_version_pref, 5)

    def test_saved_preset_stores_version(self):
        from unittest.mock import patch

        dlg = self._make_dialog()
        dlg._orca_version_pref = 4
        with patch.object(
            main_dialog_mod.QInputDialog, "getText", return_value=("P4", True)
        ):
            dlg.save_preset_dialog()
        self.assertEqual(dlg.presets_data["P4"]["orca_version"], 4)

    def test_non_int_version_rejected(self):
        dlg = self._make_dialog()
        dlg.presets_data["Float"] = self._preset(orca_version=4.0)
        dlg.presets_data["Bool"] = self._preset(orca_version=True)
        dlg.update_preset_combo()
        dlg.open_keyword_builder()
        before = dlg.builder_dialog.orca_version.currentText()
        dlg.preset_combo.setCurrentText("Float")
        self.assertEqual(dlg.builder_dialog.orca_version.currentText(), before)
        dlg.preset_combo.setCurrentText("Bool")
        self.assertEqual(dlg.builder_dialog.orca_version.currentText(), before)

    def test_global_version_round_trip(self):
        # Global settings are written when the main dialog closes, not
        # when the version changes or the builder closes.
        import json

        dlg = self._make_dialog()
        dlg.open_keyword_builder()
        dlg.builder_dialog.orca_version.setCurrentText("ORCA 4")
        dlg.builder_dialog.reject()
        dlg.auto_suffix_cb.setChecked(False)
        if os.path.exists(self._settings_path):
            with open(self._settings_path, encoding="utf-8") as f:
                self.assertNotEqual(
                    json.load(f).get("Global", {}).get("orca_version"), 4
                )
        dlg.reject()
        with open(self._settings_path, encoding="utf-8") as f:
            global_cfg = json.load(f)["Global"]
        self.assertEqual(global_cfg["orca_version"], 4)
        self.assertFalse(global_cfg["auto_suffix"])
        dlg2 = self._make_dialog()
        self.assertEqual(dlg2._orca_version_pref, 4)


class TestAuditDataFixes(unittest.TestCase):
    def test_retagged_to_v6(self):
        for kw in (
            "LibXC(CASE21)", "LibXC(HSE06)", "ADFT", "ADFT(XAlpha)",
            "ADFT(HF)", "ADFT(CC)", "XFit/1", "XFit/2", "RPAC",
        ):
            self.assertEqual(_entry(kw).min_version, V.V6, kw)

    def test_libxc_b5050lyp_v7(self):
        self.assertEqual(_entry("LibXC(B5050LYP)").min_version, V.V7)

    def test_l_opt_untagged(self):
        self.assertIsNone(_entry("L-Opt").min_version)
        self.assertIsNone(_entry("L-OptH").min_version)

    def test_hgbs_bare_removed_suffixed_v6(self):
        for bare in ("HGBS", "HGBSP", "AHGBS", "AHGBSP"):
            self.assertNotIn(bare, C.ALL_ORCA_BASIS_SETS)
            with self.assertRaises(AssertionError):
                _entry(bare)
        suffixed = [b for b in C.ALL_ORCA_BASIS_SETS if "HGBS" in b]
        self.assertEqual(len(suffixed), 24)
        for name in suffixed:
            self.assertEqual(_entry(name).min_version, V.V6, name)

    def test_calendar_basis_v5(self):
        calendar = [
            b for b in C.ALL_ORCA_BASIS_SETS
            if b.split("-")[0] in ("apr", "jul", "jun", "may")
        ]
        self.assertEqual(len(calendar), 9)
        for name in calendar:
            self.assertEqual(_entry(name).min_version, V.V5, name)

    def test_crenbl_ecp_removed(self):
        self.assertNotIn("CRENBL-ECP", C.ALL_ORCA_BASIS_SETS)
        with self.assertRaises(AssertionError):
            _entry("CRENBL-ECP")
        self.assertEqual(_entry("CRENBL").min_version, V.V6)

    def test_scanfunc(self):
        self.assertIn("SCANfunc", C.ALL_ORCA_METHODS)
        self.assertNotIn("SCAN", C.ALL_ORCA_METHODS)
        _entry("SCANfunc")
        self.assertEqual(C.LEGACY_METHOD_ALIASES["SCAN"], "SCANfunc")

    def test_gradient_catalog_entry_removed(self):
        with self.assertRaises(AssertionError):
            _entry("Gradient")
        _entry("EnGrad")

    def test_new_tags(self):
        self.assertEqual(_entry("X2C").min_version, V.V6)
        for kw in ("LC-PBE", "r2SCAN", "r2SCAN-3c", "wB97X-D4"):
            self.assertEqual(_entry(kw).min_version, V.V5, kw)

    def test_nmr_single_entry(self):
        nmr = [e for e in C.ORCA_SEARCH_CATALOG if e.keyword == "NMR"]
        self.assertEqual(len(nmr), 1)

    def test_gfn_case_duplicates_removed(self):
        self.assertEqual(C.ALL_ORCA_METHODS.count("GFN1-XTB"), 1)
        self.assertEqual(C.ALL_ORCA_METHODS.count("GFN2-XTB"), 1)
        self.assertNotIn("GFN1-xTB", C.ALL_ORCA_METHODS)
        self.assertNotIn("GFN2-xTB", C.ALL_ORCA_METHODS)
        lowered = [m.lower() for m in C.ALL_ORCA_METHODS]
        self.assertEqual(len(lowered), len(set(lowered)))


@pytest.mark.skipif(keyword_builder_mod is None, reason="real Qt unavailable")
class TestAuditImplementationFixes(unittest.TestCase):
    def _dialog(self, route="! B3LYP def2-SVP Opt", **kw):
        return keyword_builder_mod.OrcaKeywordBuilderDialog(None, route, **kw)

    def test_grid_reclaimed_on_switch_back_no_duplicate(self):
        dlg = self._dialog()
        dlg.orca_version.setCurrentText("ORCA 4")
        dlg.grid_combo.setCurrentText("Grid6")
        dlg.orca_version.setCurrentText("ORCA 7")
        self.assertIn("Grid6", dlg.get_route())
        dlg.grid_combo.setCurrentText("defgrid2")
        route = dlg.get_route()
        self.assertIn("defgrid2", route)
        self.assertNotIn("Grid6", route)

    def test_grid_switch_back_reclaims_into_combo(self):
        dlg = self._dialog()
        dlg.orca_version.setCurrentText("ORCA 4")
        dlg.grid_combo.setCurrentText("Grid5")
        dlg.orca_version.setCurrentText("ORCA 7")
        dlg.orca_version.setCurrentText("ORCA 4")
        self.assertEqual(dlg.grid_combo.currentText(), "Grid5")
        self.assertEqual(dlg.get_route().count("Grid5"), 1)
        dlg.grid_combo.setCurrentText("Default")
        self.assertNotIn("Grid5", dlg.get_route())

    def test_d4_removable_after_switch_back(self):
        dlg = self._dialog()
        dlg.dispersion.setCurrentText("D4")
        dlg.orca_version.setCurrentText("ORCA 4")
        self.assertIn("D4", dlg.get_route())
        dlg.orca_version.setCurrentText("ORCA 7")
        self.assertEqual(dlg.dispersion.currentText(), "D4")
        dlg.dispersion.setCurrentText("None")
        self.assertNotIn("D4", dlg.get_route().split())

    def test_goat_reclaimed_and_pno_gating(self):
        dlg = self._dialog(route="! DLPNO-CCSD(T) def2-TZVP TightPNO/2026")
        dlg.orca_version.setCurrentText("ORCA 6")
        self.assertIn("TightPNO/2026", dlg.get_route())
        dlg.method_name.setCurrentText("B3LYP")
        dlg.update_preview()
        self.assertNotIn("TightPNO/2026", dlg.get_route())
        dlg.orca_version.setCurrentText("ORCA 7")
        dlg.job_type.setCurrentText("GOAT (Global Search)")
        dlg.orca_version.setCurrentText("ORCA 5")
        self.assertIn("GOAT", dlg.get_route())
        dlg.orca_version.setCurrentText("ORCA 6")
        self.assertEqual(dlg.job_type.currentText(), "GOAT (Global Search)")
        self.assertEqual(dlg.get_route().count("GOAT"), 1)

    def test_raman_verbatim_at_orca7_elprop_below(self):
        dlg = self._dialog(route="! B3LYP def2-SVP Freq Raman")
        self.assertIn("Raman", dlg.get_route().split())
        self.assertNotIn("Polar", dlg.get_route())
        dlg.orca_version.setCurrentText("ORCA 6")
        self.assertNotIn("Raman", dlg.get_route().split())
        self.assertIn("Polar true", dlg.get_route())
        dlg.orca_version.setCurrentText("ORCA 7")
        self.assertIn("Raman", dlg.get_route().split())

    def test_raman_search_apply_at_orca7(self):
        dlg = self._dialog()
        dlg._apply_search_item("Raman", "Job Types")
        self.assertIn("Raman", dlg.get_route().split())
        self.assertNotIn("Polar", dlg.get_route())

    def test_libxc_method_recognized_and_replaced(self):
        dlg = self._dialog(route="! LibXC(PBE) def2-SVP Opt")
        self.assertEqual(dlg.method_name.currentText(), "LibXC(PBE)")
        self.assertEqual(dlg.get_route().count("LibXC(PBE)"), 1)
        dlg.method_name.setCurrentText("B3LYP")
        dlg.update_preview()
        self.assertNotIn("LibXC", dlg.get_route())

    def test_empty_route_clears_stale_state(self):
        dlg = self._dialog(route="! B3LYP def2-SVP Opt D3BJ")
        dlg._add_search_keyword("COACH")
        dlg.update_preview()
        self.assertIn("COACH", dlg.get_route())
        dlg.parse_route("")
        self.assertNotIn("COACH", dlg.get_route())
        self.assertNotIn("D3BJ", dlg.get_route())

    def test_restore_state_does_not_pollute_extra(self):
        dlg = self._dialog()
        dlg.orca_version.setCurrentText("ORCA 4")
        dlg.grid_combo.setCurrentText("Grid5")
        dlg.store_state()
        dlg.orca_version.setCurrentText("ORCA 7")
        dlg.grid_combo.setCurrentText("defgrid3")
        dlg.restore_state()
        self.assertEqual(dlg.orca_version.currentText(), "ORCA 4")
        self.assertEqual(dlg.grid_combo.currentText(), "Grid5")
        route = dlg.get_route()
        self.assertEqual(route.count("Grid5"), 1)
        self.assertNotIn("defgrid3", route)

    def test_parse_old_version_greyed_selected_consistent(self):
        dlg = self._dialog(route="! B3LYP def2-SVP GOAT", orca_version=5)
        self.assertIn("GOAT", dlg.get_route())
        dlg.orca_version.setCurrentText("ORCA 6")
        self.assertEqual(dlg.get_route().count("GOAT"), 1)
        dlg.orca_version.setCurrentText("ORCA 5")
        self.assertEqual(dlg.get_route().count("GOAT"), 1)
