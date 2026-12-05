import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Optional

from PyQt6 import uic
from PyQt6.QtCore import QThread, pyqtSignal
from PyQt6.QtWidgets import QApplication, QFileDialog, QMainWindow, QMessageBox

from dicomexport.__version__ import __version__
from dicomexport.beam_model import read_bmodpos
from dicomexport.config import ConfigError
from dicomexport.export_study_topas import study_output_path
from dicomexport.gui.utils import by_name, gui_config
from dicomexport.main import main as dicomexport_main
from dicomexport.model_plan import field_label
from dicomexport.parser_main import create_parser
from dicomexport.parser_topas_options import options_from_args
from dicomexport.topas_export_options import SPOT_MODES

if getattr(sys, "frozen", False):
    UI_FILE = Path(sys._MEIPASS) / "dicomexport" / "gui" / "main_window.ui"
else:
    UI_FILE = Path(__file__).parent / "main_window.ui"

# Keep the target within the range where the exporter can represent every integer
# as a float during scaling. TOPAS's 32-bit limit applies per spot and per run, so it
# depends on the plan and the batches; the exporter checks it (issue #140).
MAX_TARGET_PROTONS = 2 ** 53

# Dropdown text per --spot-mode value. timefeature merges every scorer after every spot,
# which usually makes it much slower than sources (issue #88).
SPOT_MODE_LABELS = {"sources": "sources", "timefeature": "timefeature (slower)"}

# Text colour of a hint label that reports invalid input.
ERROR_STYLE = "color: #b00020;"


def _parse_target_protons(text: str) -> int:
    text = text.strip()
    if not re.fullmatch(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?", text):
        raise ValueError("Enter a whole number or use scientific notation such as 2.5e9.")
    try:
        count = Decimal(text)
    except InvalidOperation as error:
        raise ValueError("Target proton count is out of range.") from error
    if count < 1_000:
        raise ValueError("Enter at least 1,000 protons.")
    if count > MAX_TARGET_PROTONS:
        raise ValueError("Target proton count is too large.")
    if count != count.to_integral_value():
        raise ValueError("Enter a whole number of protons.")
    return int(count)


def _set_hint(label, text: str, error: bool = False) -> None:
    label.setText(text)
    label.setStyleSheet(ERROR_STYLE if error else "")


def _scientific_parts(count: int) -> tuple[str, int]:
    mantissa, exponent = format(Decimal(count), "E").split("E")
    return mantissa.rstrip("0").rstrip("."), int(exponent)


class ExportWorker(QThread):
    """Runs dicomexport_main in a background thread."""
    finished = pyqtSignal(int)   # exit code
    log = pyqtSignal(str)        # log line

    def __init__(self, args: list):
        super().__init__()
        self._args = args

    def run(self):
        import logging

        class QtHandler(logging.Handler):
            def __init__(self, signal):
                super().__init__()
                self._signal = signal

            def emit(self, record):
                self._signal.emit(self.format(record))

        handler = QtHandler(self.log)
        handler.setFormatter(logging.Formatter("%(levelname)s: %(message)s"))
        logger = logging.getLogger("dicomexport")
        prev_level = logger.level
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)

        try:
            rc = dicomexport_main(self._args)
        except Exception as e:
            self.log.emit(f"ERROR: {e}")
            rc = 1
        finally:
            logger.removeHandler(handler)
            logger.setLevel(prev_level)

        self.finished.emit(rc)


class MainWindow(QMainWindow):
    def __init__(self, cfg=None):
        super().__init__()
        uic.loadUi(UI_FILE, self)
        self.setWindowTitle(f"DICOM Export {__version__}")

        # The configuration directory in effect (issue #112). It is passed on as --config-dir,
        # so the export also takes its range shifter catalog from the directory listed here.
        self._cfg = cfg if cfg is not None else gui_config()
        self._beam_models = by_name(self._cfg.beam_models())
        self._ct_tables = by_name(self._cfg.ct_to_material_tables())

        self.beam_model.addItems(self._beam_models.keys())
        self.ct_table.addItems(self._ct_tables.keys())
        default_bm = self._cfg.default_beam_model()
        default_table = self._cfg.default_ct_to_material_table()
        self.beam_model.setPlaceholderText("Select a beam model")
        self.ct_table.setPlaceholderText("Select a CT-number-to-material table")
        self.beam_model.setCurrentIndex(self.beam_model.findText(default_bm.name) if default_bm else -1)
        self.ct_table.setCurrentIndex(self.ct_table.findText(default_table.name) if default_table else -1)
        self.log_output.append(f"Configuration directory: {self._cfg}")

        # Populate defaults from the parser (single source of truth)
        defaults = create_parser().parse_args([])
        options = options_from_args(defaults)
        self.field_nr.setValue(defaults.field_nr)
        self.nstat.textChanged.connect(self._update_nstat_preview)
        self.nstat.editingFinished.connect(self._normalize_nstat_input)
        mantissa, exponent = _scientific_parts(options.nstat)
        self.nstat.setText(f"{mantissa}e{exponent}")
        self.output_base.setText(str(defaults.output_base_path))
        self.output_base.textChanged.connect(self._update_output_preview)
        self.field_nr.valueChanged.connect(self._update_output_preview)
        self._update_output_preview()
        for mode in SPOT_MODES:
            self.spot_mode.addItem(SPOT_MODE_LABELS.get(mode, mode), mode)
        self.spot_mode.setCurrentIndex(self.spot_mode.findData(options.spot_mode))
        self.batches.setValue(options.n_batches)
        self.spot_mode.currentIndexChanged.connect(self._on_spot_mode_changed)
        self._on_spot_mode_changed()
        self.nr_threads.setValue(options.nr_threads)
        self.nr_threads.valueChanged.connect(self._update_thread_hint)
        self._update_thread_hint(self.nr_threads.value())
        self.dose_cube_bits.addItem("32-bit", 32)
        self.dose_cube_bits.addItem("16-bit", 16)
        self.dose_cube_bits.setCurrentIndex(self.dose_cube_bits.findData(16 if options.dose_cube_16bit else 32))
        self.dlet.setChecked(options.dlet)
        self.tlet.setChecked(options.tlet)

        self.beam_model.currentIndexChanged.connect(self._on_beam_model_changed)
        self._on_beam_model_changed()  # populate position for the initial selection

        self.btn_study_dir.clicked.connect(self._browse_study_dir)
        self.btn_run.clicked.connect(self._run_export)
        self.action_about.triggered.connect(self._show_about)

        self._worker = None

    def _show_about(self):
        QMessageBox.about(
            self,
            "About DICOM Export",
            f"<p><b>DICOM Export</b><br>Version {__version__}</p>"
            "<p>Exports DICOM proton therapy studies to TOPAS input files.</p>"
            "<p>Developed by Niels Bassler<br>Danish Centre for Particle Therapy (DCPT)</p>"
            '<p>MIT license · <a href="https://github.com/nbassler/dicomexport">Project on GitHub</a></p>',
        )

    def _on_beam_model_changed(self):
        bm_path = self._beam_models.get(self.beam_model.currentText())
        if bm_path:
            pos = read_bmodpos(bm_path)
            self.bm_position.setValue(pos if pos is not None else 500.0)

    def _browse_study_dir(self):
        path = QFileDialog.getExistingDirectory(self, "Select study directory")
        if path:
            self.study_dir.setText(path)

    def _on_spot_mode_changed(self):
        # dicomexport refuses batches > 1 in timefeature mode, which runs one spot per run.
        self.batches.setEnabled(self.spot_mode.currentData() == "sources")

    def _output_base_path(self) -> Optional[Path]:
        """The output base path, or None if no TOPAS file name can be made from it."""
        text = self.output_base.text().strip()
        if not text:
            return None
        try:
            study_output_path(Path(text), field_label(1))
        except ValueError:  # no file name in it, such as "."
            return None
        return Path(text)

    def _update_output_preview(self):
        base_path = self._output_base_path()
        if base_path is None:
            _set_hint(self.output_preview, "Enter a base path for the TOPAS files.", error=True)
            return

        field_number = self.field_nr.value()
        if field_number:
            filename = study_output_path(base_path, field_label(field_number)).name
            preview = f"Writes {filename}"
        else:
            first = study_output_path(base_path, field_label(1)).name
            second = study_output_path(base_path, field_label(2)).name
            preview = f"One file per field, e.g. {first}, {second}"
        _set_hint(self.output_preview, preview)

    def _update_thread_hint(self, count: int):
        if count == 0:
            hint = "All cores"
        elif count == -1:
            hint = "All but one core"
        elif count < 0:
            hint = f"All but {-count:,} cores"
        elif count == 1:
            hint = "1 thread"
        else:
            hint = f"{count:,} threads"
        self.nr_threads_hint.setText(hint)

    def _update_nstat_preview(self, text: str):
        try:
            count = _parse_target_protons(text)
        except ValueError as error:
            _set_hint(self.nstat_preview, str(error), error=True)
        else:
            mantissa, exponent = _scientific_parts(count)
            _set_hint(self.nstat_preview, f"{mantissa} × 10<sup>{exponent}</sup> protons per field")

    def _normalize_nstat_input(self):
        text = self.nstat.text()
        try:
            count = _parse_target_protons(text)
        except ValueError:
            return
        mantissa, exponent = _scientific_parts(count)
        normalized = f"{mantissa}e{exponent}"
        if normalized != text:
            self.nstat.setText(normalized)

    def _run_export(self):
        study_dir = self.study_dir.text().strip()
        if not study_dir:
            self.log_output.append("ERROR: Please select a study directory.")
            return

        beam_model = self._beam_models.get(self.beam_model.currentText())
        ct_table = self._ct_tables.get(self.ct_table.currentText())
        if beam_model is None or ct_table is None:
            self.log_output.append("ERROR: Please select a beam model and a CT-number-to-material table.")
            return

        output_base = self._output_base_path()
        if output_base is None:
            self.log_output.append("ERROR: Enter a base path for the TOPAS files.")
            self.output_base.setFocus()
            return

        try:
            nstat = _parse_target_protons(self.nstat.text())
        except ValueError as error:
            self.log_output.append(f"ERROR: {error}")
            self.nstat.setFocus()
            return

        spot_mode = self.spot_mode.currentData()
        args = [
            study_dir,
            str(output_base),
            "-b", str(beam_model),
            "-s", str(ct_table),
            "--config-dir", str(self._cfg.path),
            "-p", str(self.bm_position.value()),
            "-f", str(self.field_nr.value()),
            "-N", str(nstat),
            "--spot-mode", spot_mode,
            "--threads", str(self.nr_threads.value()),
        ]
        if spot_mode == "sources":
            args.extend(("--batches", str(self.batches.value())))
        if self.dose_cube_bits.currentData() == 16:
            args.append("--dose-cube-16bit")
        if self.dlet.isChecked():
            args.append("--dlet")
        if self.tlet.isChecked():
            args.append("--tlet")

        self.log_output.clear()
        self.btn_run.setEnabled(False)

        self._worker = ExportWorker(args)
        self._worker.log.connect(self.log_output.append)
        self._worker.finished.connect(self._on_finished)
        self._worker.start()

    def _on_finished(self, rc: int):
        if rc == 0:
            self.log_output.append("Export completed successfully.")
        else:
            self.log_output.append(f"Export failed (exit code {rc}).")
        self.btn_run.setEnabled(True)


def main():
    app = QApplication(sys.argv)
    try:
        cfg = gui_config()
    except ConfigError as e:
        QMessageBox.critical(None, "Configuration directory", str(e))
        sys.exit(1)
    if not cfg.beam_models() or not cfg.ct_to_material_tables():
        QMessageBox.critical(
            None, "Missing data",
            f"The configuration directory {cfg} has no beam models or no "
            f"CT-number-to-material tables.\n\n"
            "With the shipped defaults, the installation is incomplete: in a standalone "
            "build, the 'defaults' folder must be in the same folder as the executable.")
        sys.exit(1)
    window = MainWindow(cfg)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
