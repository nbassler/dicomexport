import os
import shutil
from decimal import Decimal
from pathlib import Path
from subprocess import CompletedProcess
from typing import Any, ClassVar
from unittest.mock import Mock

import pytest

from dicomexport.config import DEFAULTS_DIR, ENV_VAR, find_config_dir, init_config_dir


@pytest.fixture
def site_config(tmp_path, monkeypatch):
    site = tmp_path / "site"
    init_config_dir(site)
    tables = site / "ct_to_material"
    shutil.copyfile(tables / "HUtoMaterialSchneider.txt", tables / "HUtoMaterialSite.txt")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(ENV_VAR, "site")
    return site


class TestGuiConfig:
    """The GUIs list the configuration directory in effect (issue #112)."""

    def test_lists_the_shipped_defaults_without_a_site_directory(self):
        from dicomexport.gui.utils import by_name, gui_config
        cfg = gui_config()
        assert cfg.path == DEFAULTS_DIR
        assert "HUtoMaterialSchneider.txt" in by_name(cfg.ct_to_material_tables())
        assert cfg.default_beam_model().name == "DCPT_beam_model__v5.csv"

    def test_lists_a_site_directory(self, tmp_path, monkeypatch):
        from dicomexport.gui.utils import by_name, gui_config
        (tmp_path / "beam_models").mkdir()
        (tmp_path / "beam_models" / "SITE_bm.csv").write_text("70,70,1,1,1,1\n")
        monkeypatch.setenv(ENV_VAR, str(tmp_path))
        assert list(by_name(gui_config().beam_models())) == ["SITE_bm.csv"]


class TestQtWindow:
    _app: ClassVar[Any] = None
    _window: ClassVar[Any] = None

    @classmethod
    def setup_class(cls):
        try:
            import PyQt6  # noqa: F401
        except ImportError:
            return
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        from PyQt6.QtWidgets import QApplication
        from dicomexport.gui.qt_app import MainWindow
        cls._app = QApplication.instance() or QApplication([])
        cls._window = MainWindow(find_config_dir(DEFAULTS_DIR))

    def setup_method(self):
        if self._window is None:
            pytest.skip("PyQt6 not installed")

    def test_window_creates(self):
        assert self._window is not None

    def test_window_title_contains_version(self):
        from dicomexport.__version__ import __version__
        assert __version__ in self._window.windowTitle()

    def test_comboboxes_populated(self):
        assert self._window.beam_model.count() > 0
        assert self._window.ct_table.count() > 0

    def test_output_preview_updates_with_base_path_and_field_selection(self):
        from dicomexport.gui import qt_app

        window = qt_app.MainWindow(find_config_dir(DEFAULTS_DIR))
        window.output_base.setText(str(Path("results") / "plan.v2.dcm"))
        assert window.field_nr.text() == "All fields"
        assert window.output_preview.text() == "One file per field, e.g. plan.v2_field01.txt, plan.v2_field02.txt"

        window.field_nr.setValue(7)
        assert window.output_preview.text() == "Writes plan.v2_field07.txt"
        window.output_base.setText("other")
        assert window.output_preview.text() == "Writes other_field07.txt"
        assert window.output_preview.styleSheet() == ""
        window.output_base.clear()
        assert window.output_preview.text() == "Enter a base path for the TOPAS files."
        assert window.output_preview.styleSheet() == qt_app.ERROR_STYLE

    @pytest.mark.parametrize("entry", ["", "   ", "."])
    def test_output_base_without_a_file_name_blocks_export(self, entry, tmp_path, monkeypatch):
        from dicomexport.gui import qt_app

        worker = Mock()
        monkeypatch.setattr(qt_app, "ExportWorker", worker)
        window = qt_app.MainWindow(find_config_dir(DEFAULTS_DIR))
        window.study_dir.setText(str(tmp_path))
        window.output_base.setText(entry)
        window.btn_run.click()

        worker.assert_not_called()
        assert "ERROR: Enter a base path for the TOPAS files." in window.log_output.toPlainText()

    def test_output_base_is_passed_without_surrounding_spaces(self, tmp_path, monkeypatch):
        from dicomexport.gui import qt_app

        worker = Mock()
        monkeypatch.setattr(qt_app, "ExportWorker", worker)
        window = qt_app.MainWindow(find_config_dir(DEFAULTS_DIR))
        window.study_dir.setText(str(tmp_path))
        window.output_base.setText("  plan.txt ")
        window.btn_run.click()
        assert worker.call_args.args[0][1] == "plan.txt"

    def test_advanced_options_match_cli_defaults(self):
        from dicomexport.parser_main import create_parser
        from dicomexport.parser_topas_options import options_from_args

        defaults = options_from_args(create_parser().parse_args([]))
        window = self._window
        assert window.spot_mode.currentData() == defaults.spot_mode
        labels = [window.spot_mode.itemText(i) for i in range(window.spot_mode.count())]
        assert labels == ["sources", "timefeature (slower)"]
        assert window.batches.isEnabled() == (defaults.spot_mode == "sources")
        assert window.batches.value() == defaults.n_batches
        assert window.nr_threads.value() == defaults.nr_threads
        assert window.dose_cube_bits.currentData() == (16 if defaults.dose_cube_16bit else 32)
        assert window.dlet.isChecked() == defaults.dlet
        assert window.tlet.isChecked() == defaults.tlet

    @pytest.mark.parametrize("timefeature", [False, True])
    def test_advanced_options_are_passed_to_export(self, timefeature, tmp_path, monkeypatch):
        from dicomexport.gui import qt_app
        from dicomexport.parser_main import create_parser
        from dicomexport.parser_topas_options import options_from_args

        worker = Mock()
        monkeypatch.setattr(qt_app, "ExportWorker", worker)
        window = qt_app.MainWindow(find_config_dir(DEFAULTS_DIR))
        window.study_dir.setText(str(tmp_path))
        window.batches.setValue(3)
        window.spot_mode.setCurrentIndex(window.spot_mode.findData("timefeature"))
        assert not window.batches.isEnabled()
        window.spot_mode.setCurrentIndex(window.spot_mode.findData("sources"))
        assert window.batches.isEnabled()
        assert window.batches.value() == 3
        window.spot_mode.setCurrentIndex(window.spot_mode.findData("timefeature" if timefeature else "sources"))
        window.nr_threads.setValue(-1)
        assert window.nr_threads_hint.text() == "All but one core"
        dose_bits = 16 if timefeature else 32
        window.dose_cube_bits.setCurrentIndex(window.dose_cube_bits.findData(dose_bits))
        window.dlet.setChecked(not timefeature)
        window.tlet.setChecked(timefeature)

        window.btn_run.click()
        args = worker.call_args.args[0]
        options = options_from_args(create_parser().parse_args(args))
        assert options.spot_mode == ("timefeature" if timefeature else "sources")
        assert options.batches == (None if timefeature else 3)
        assert options.nr_threads == -1
        assert options.dose_cube_16bit == (dose_bits == 16)
        assert options.dlet is not timefeature
        assert options.tlet is timefeature

    @pytest.mark.parametrize(
        "entry, mantissa, exponent, expected",
        [
            ("2.5e9", "2.5", 9, 2_500_000_000),
            ("10000000000", "1", 10, 10_000_000_000),
            ("10000000001", "1.0000000001", 10, 10_000_000_001),
        ],
    )
    def test_target_protons_preview_and_export(self, entry, mantissa, exponent, expected, tmp_path, monkeypatch):
        from PyQt6.QtCore import Qt
        from PyQt6.QtTest import QTest

        from dicomexport.gui import qt_app
        from dicomexport.parser_main import create_parser

        worker = Mock()
        monkeypatch.setattr(qt_app, "ExportWorker", worker)
        window = qt_app.MainWindow(find_config_dir(DEFAULTS_DIR))
        window.study_dir.setText(str(tmp_path))
        assert Decimal(window.nstat.text()) == create_parser().get_default("nstat")

        # Key events go to the line edit directly, so the test needs no window focus.
        window.nstat.selectAll()
        QTest.keyClicks(window.nstat, entry)
        assert window.nstat_preview.text() == f"{mantissa} × 10<sup>{exponent}</sup> protons per field"
        assert window.nstat_preview.styleSheet() == ""
        QTest.keyClick(window.nstat, Qt.Key.Key_Return)  # ends editing, as leaving the field does
        assert window.nstat.text() == f"{mantissa}e{exponent}"
        window.btn_run.click()
        args = worker.call_args.args[0]
        assert args[args.index("-N") + 1] == str(expected)

    @pytest.mark.parametrize("entry", ["2.5e", "1000.00000000000001", "1e1000000"])
    def test_invalid_target_protons_blocks_export(self, entry, tmp_path, monkeypatch):
        from dicomexport.gui import qt_app

        worker = Mock()
        monkeypatch.setattr(qt_app, "ExportWorker", worker)
        window = qt_app.MainWindow(find_config_dir(DEFAULTS_DIR))
        window.study_dir.setText(str(tmp_path))
        window.nstat.setText(entry)
        window.btn_run.click()

        worker.assert_not_called()
        assert f"ERROR: {window.nstat_preview.text()}" in window.log_output.toPlainText()
        assert window.nstat_preview.styleSheet() == qt_app.ERROR_STYLE

    @pytest.mark.parametrize("count, hint", [(0, "All cores"), (-1, "All but one core"),
                                             (-4, "All but 4 cores"), (1, "1 thread"), (8, "8 threads")])
    def test_thread_hint(self, count, hint):
        self._window.nr_threads.setValue(count)
        assert self._window.nr_threads_hint.text() == hint

    def test_export_requires_an_explicit_choice_for_ambiguous_files(self, site_config, monkeypatch):
        from dicomexport.gui import qt_app

        worker = Mock()
        monkeypatch.setattr(qt_app, "ExportWorker", worker)
        window = qt_app.MainWindow()
        assert window.beam_model.currentIndex() == -1
        assert window.ct_table.currentIndex() == -1
        window.study_dir.setText(str(site_config.parent))

        window.btn_run.click()
        worker.assert_not_called()
        assert "Please select a beam model and a CT-number-to-material table." in window.log_output.toPlainText()

        window.beam_model.setCurrentText("DCPT_beam_model__v5.csv")
        window.btn_run.click()
        worker.assert_not_called()
        window.ct_table.setCurrentText("HUtoMaterialSite.txt")
        window.btn_run.click()
        args = worker.call_args.args[0]
        assert args[args.index("-b") + 1] == str(site_config / "beam_models" / "DCPT_beam_model__v5.csv")
        assert args[args.index("-s") + 1] == str(site_config / "ct_to_material" / "HUtoMaterialSite.txt")


@pytest.fixture
def streamlit_app(monkeypatch):
    testing = pytest.importorskip("streamlit.testing.v1")
    app_path = Path(__file__).resolve().parents[1] / "dicomexport" / "gui" / "app.py"
    app = testing.AppTest.from_file(str(app_path)).run()
    assert not app.exception
    run = Mock(return_value=CompletedProcess(args=[], returncode=0, stdout="", stderr=""))
    monkeypatch.setattr("subprocess.run", run)
    return app, run


def test_streamlit_uses_the_beam_model_position_unless_overridden(streamlit_app, tmp_path):
    app, run = streamlit_app
    assert app.selectbox[0].value == "DCPT_beam_model__v5.csv"
    app.text_input[0].set_value(str(tmp_path))
    app.button[0].click().run()
    assert "-p" not in run.call_args.args[0]

    app.checkbox[0].check().run()
    app.number_input[0].set_value(650.0)
    app.button[0].click().run()
    args = run.call_args.args[0]
    assert args[args.index("-p") + 1] == "650.0"


def test_streamlit_requires_an_explicit_choice_for_ambiguous_files(site_config, streamlit_app):
    app, run = streamlit_app
    assert app.selectbox[0].value is None
    assert app.selectbox[1].value is None
    app.text_input[0].set_value(str(site_config.parent))
    app.button[0].click().run()
    run.assert_not_called()
    assert len(app.error) == 2

    app.selectbox[0].set_value("DCPT_beam_model__v5.csv")
    app.button[0].click().run()
    run.assert_not_called()
    app.selectbox[1].set_value("HUtoMaterialSite.txt")
    app.button[0].click().run()
    args = run.call_args.args[0]
    assert args[args.index("-b") + 1] == str(site_config / "beam_models" / "DCPT_beam_model__v5.csv")
    assert args[args.index("-s") + 1] == str(site_config / "ct_to_material" / "HUtoMaterialSite.txt")


def test_streamlit_passes_a_typed_table_path_verbatim(streamlit_app, tmp_path, monkeypatch):
    app, run = streamlit_app
    monkeypatch.setenv(ENV_VAR, str(tmp_path))
    app.run()
    app.text_input[0].set_value(str(tmp_path))
    app.text_input[1].set_value(str(DEFAULTS_DIR / "beam_models" / "DCPT_beam_model__v5.csv"))
    app.text_input[2].set_value("./node-only/table.txt")
    app.button[0].click().run()
    args = run.call_args.args[0]
    assert args[args.index("-s") + 1] == "./node-only/table.txt"
