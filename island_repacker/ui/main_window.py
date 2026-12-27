from __future__ import annotations

from pathlib import Path
import sys
import traceback

from PIL import Image
from PIL.ImageQt import ImageQt

from PySide6.QtCore import QObject, QProcess, QRunnable, QThreadPool, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QActionGroup, QDesktopServices, QIcon, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSlider,
    QSplitter,
    QTabWidget,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.audio import (
    AudioAsset,
    create_audio_preview,
    export_audio_original,
    export_audio_wav,
    scan_audio,
)
from ..core.code_text import (
    CodeTextError,
    count_translations,
    export_code_text_to_xlsx,
    find_code_file,
    import_code_text_xlsx,
)
from ..core.config import ProjectConfig
from ..core.ctrtool import extract_game
from ..core.media import (
    ImageAsset,
    VideoAsset,
    create_video_preview,
    decode_asset,
    export_assets,
    export_asset,
    import_asset_to_mod,
    detect_colour_orders,
    import_png_plan,
    plan_png_folder,
    single_export_name,
    modded_arc_path,
    scan_images,
    scan_videos,
    video_preview_name,
)
from ..core.movie import DEFAULT_BITRATE_KBPS, export_usm_for_editing, import_video_to_usm
from ..i18n import current_language, resolve, save_choice, saved_choice, t
from ..core.patches import PatchError, apply_common_patch
from ..core.engine_patches import EnginePatchError, apply_engine_patches_to_mod
from ..core.resources import resource_path
from ..core.scripts import ImportIssue, export_scripts_to_xlsx, import_xlsx_to_mod


class WorkerSignals(QObject):
    result = Signal(object)
    error = Signal(str)
    finished = Signal()
    progress = Signal(str)


class Worker(QRunnable):
    def __init__(self, function, *args, **kwargs) -> None:
        super().__init__()
        self.function = function
        self.args = args
        self.kwargs = kwargs
        self.signals = WorkerSignals()

    @Slot()
    def run(self) -> None:
        try:
            if "callback" in self.function.__code__.co_varnames and "callback" not in self.kwargs:
                self.kwargs["callback"] = self.signals.progress.emit
            result = self.function(*self.args, **self.kwargs)
        except Exception as exc:  # noqa: BLE001 - surfaced in the GUI
            detail = "".join(traceback.format_exception_only(type(exc), exc)).strip()
            self.signals.error.emit(detail)
        else:
            self.signals.result.emit(result)
        finally:
            self.signals.finished.emit()


class PathRow(QWidget):
    def __init__(self, mode: str = "file", file_filter: str = "All files (*)") -> None:
        super().__init__()
        self.mode = mode
        self.file_filter = t(file_filter)
        self.edit = QLineEdit()
        self.button = QPushButton(t("Browse…"))
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.edit, 1)
        layout.addWidget(self.button)
        self.button.clicked.connect(self.browse)

    def browse(self) -> None:
        initial = self.edit.text().strip() or str(Path.home())
        if self.mode == "directory":
            selected = QFileDialog.getExistingDirectory(self, t("Select folder"), initial)
        elif self.mode == "save":
            selected, _ = QFileDialog.getSaveFileName(self, t("Save file"), initial, self.file_filter)
        else:
            selected, _ = QFileDialog.getOpenFileName(self, t("Select file"), initial, self.file_filter)
        if selected:
            self.edit.setText(selected)

    def text(self) -> str:
        return self.edit.text().strip()

    def setText(self, value: str) -> None:  # noqa: N802 - Qt-style convenience
        self.edit.setText(value)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(t("Island Days 3DS Translation Repacker"))
        icon_path = resource_path("resources/prog.ico")
        if icon_path.exists():
            self.setWindowIcon(QIcon(str(icon_path)))
        self.resize(1250, 800)

        self.thread_pool = QThreadPool.globalInstance()
        self.config = ProjectConfig()
        self.image_assets: list[ImageAsset] = []
        self.video_assets: list[VideoAsset] = []
        self.audio_assets: list[AudioAsset] = []
        self.media_cache_dir: Path | None = None
        self.audio_cache_dir: Path | None = None
        self._audio_preview_worker: Worker | None = None
        self._pending_audio_preview_key: tuple[str, int | None] | None = None
        self._script_export_worker: Worker | None = None
        self._script_import_worker: Worker | None = None
        self._code_export_worker: Worker | None = None
        self._code_import_worker: Worker | None = None
        self._pending_video_preview: Path | None = None
        self._video_conversions: set[Path] = set()
        self._folder_import_worker: Worker | None = None

        self.tabs = QTabWidget()
        self.setCentralWidget(self.tabs)
        self._build_project_tab()
        self._build_scripts_tab()
        self._build_code_text_tab()
        self._build_media_tab()
        self._build_audio_tab()
        self._build_output_tab()
        self._build_language_menu()
        self.statusBar().showMessage(t("Ready"))

    # ------------------------------------------------------------------ Language
    def _build_language_menu(self) -> None:
        menu = self.menuBar().addMenu(t("Language"))
        group = QActionGroup(self)
        group.setExclusive(True)
        chosen = saved_choice()
        for code, label in (("auto", t("Automatic (system)")), ("en", "English"), ("es", "Español")):
            action = menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(code == chosen)
            action.triggered.connect(lambda _checked=False, value=code: self.change_language(value))
            group.addAction(action)

    def change_language(self, choice: str) -> None:
        save_choice(choice)
        if resolve(choice) == current_language():
            return
        answer = QMessageBox.question(
            self,
            t("Language"),
            t("The new language is applied when the program restarts. Restart now?"),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes,
        )
        if answer != QMessageBox.Yes:
            return
        arguments = sys.argv[1:] if getattr(sys, "frozen", False) else sys.argv[:]
        arguments = [value for value in arguments if not value.startswith("--project=")]
        config = self._config_from_fields()
        if config.work_root:
            try:
                config.save()
                arguments.append(f"--project={config.config_path}")
            except OSError:
                pass
        if QProcess.startDetached(sys.executable, arguments):
            QApplication.instance().quit()
        else:
            QMessageBox.warning(self, t("Language"), t("Could not restart automatically. Close and open the program again."))

    def open_project_file(self, path: str) -> None:
        try:
            self.config = ProjectConfig.load(path)
        except Exception:  # noqa: BLE001 - a missing project simply opens empty
            return
        self._load_fields_from_config()

    # ------------------------------------------------------------------ Project
    def _build_project_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        paths_group = QGroupBox(t("Project paths"))
        form = QFormLayout(paths_group)
        self.game_path = PathRow("file", "Nintendo 3DS image (*.3ds *.cci *.3dz);;All files (*)")
        self.work_path = PathRow("directory")
        self.mods_path = PathRow("directory")
        self.ctrtool_path = PathRow("file", "ctrtool (ctrtool.exe);;Executables (*.exe);;All files (*)")
        form.addRow(t("Game .3ds:"), self.game_path)
        form.addRow(t("Parent folder for 3DS_WORK:"), self.work_path)
        form.addRow(t("Azahar game mod folder:"), self.mods_path)
        form.addRow(t("External ctrtool override (optional):"), self.ctrtool_path)
        layout.addWidget(paths_group)

        button_row = QHBoxLayout()
        self.extract_button = QPushButton(t("Extract / rebuild 3DS_WORK"))
        self.load_project_button = QPushButton(t("Load existing project JSON"))
        self.save_project_button = QPushButton(t("Save project"))
        button_row.addWidget(self.extract_button)
        button_row.addWidget(self.load_project_button)
        button_row.addWidget(self.save_project_button)
        button_row.addStretch(1)
        layout.addLayout(button_row)

        self.project_summary = QLabel(t("No project loaded."))
        self.project_summary.setWordWrap(True)
        layout.addWidget(self.project_summary)

        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setPlaceholderText(t("ctrtool and processing logs appear here."))
        layout.addWidget(self.log, 1)

        self.extract_button.clicked.connect(self.extract_project)
        self.save_project_button.clicked.connect(self.save_project)
        self.load_project_button.clicked.connect(self.load_project)
        self.tabs.addTab(tab, t("Project"))

    def _config_from_fields(self) -> ProjectConfig:
        previous = self.config
        config = ProjectConfig(
            game_3ds=self.game_path.text(),
            work_root=self.work_path.text(),
            mod_game_root=self.mods_path.text(),
            title_id=previous.title_id,
            main_app=previous.main_app,
        )
        return config

    def _load_fields_from_config(self) -> None:
        self.game_path.setText(self.config.game_3ds)
        self.work_path.setText(self.config.work_root)
        self.mods_path.setText(self.config.mod_game_root)
        self.refresh_summary()

    def save_project(self) -> None:
        self.config = self._config_from_fields()
        if not self.config.work_root:
            QMessageBox.warning(self, t("Missing path"), t("Select the parent folder for 3DS_WORK."))
            return
        self.config.save()
        self.refresh_summary()
        self.statusBar().showMessage(t("Project saved: {0}", self.config.config_path), 5000)

    def load_project(self) -> None:
        selected, _ = QFileDialog.getOpenFileName(
            self,
            t("Open Island Days project"),
            str(Path.home()),
            t("Project JSON (island_days_project.json *.json)"),
        )
        if not selected:
            return
        try:
            self.config = ProjectConfig.load(selected)
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, t("Could not load project"), str(exc))
            return
        self._load_fields_from_config()

    def extract_project(self) -> None:
        self.config = self._config_from_fields()
        if not self.config.game_3ds or not self.config.work_root:
            QMessageBox.warning(self, t("Missing paths"), t("Select the game and the 3DS_WORK parent folder."))
            return
        self.log.clear()
        self.extract_button.setEnabled(False)
        worker = Worker(
            extract_game,
            self.config,
            self.ctrtool_path.text() or None,
        )
        worker.signals.progress.connect(self.log.append)
        worker.signals.error.connect(lambda error: QMessageBox.critical(self, t("Extraction failed"), error))
        worker.signals.result.connect(self._extraction_finished)
        worker.signals.finished.connect(lambda: self.extract_button.setEnabled(True))
        self.thread_pool.start(worker)

    def _extraction_finished(self, result) -> None:
        self.config.title_id = result.title_id
        self.config.main_app = str(result.main_app)
        self.config.save()
        self.refresh_summary()
        self.statusBar().showMessage(t("Extraction completed."), 6000)
        QMessageBox.information(
            self,
            t("Extraction complete"),
            t("RomFS: {0}\nExeFS: {1}\nTitle ID: {2}", result.romfs_dir, result.exefs_dir, result.title_id or 'not detected'),
        )

    def refresh_summary(self) -> None:
        romfs = self.config.romfs_dir
        exefs = self.config.exefs_dir
        mod = self.config.mod_romfs_dir if self.config.mod_game_root else Path("(not configured)")
        self.project_summary.setText(
            t("Title ID: {0}\nRomFS: {1} {2}\nExeFS: {3} {4}\nMod output: {5}", self.config.title_id or 'unknown', romfs, '✓' if romfs.exists() else '✗', exefs, '✓' if exefs.exists() else '✗', mod)
        )

    # ------------------------------------------------------------------ Scripts
    def _build_scripts_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        info = QLabel(
            t("Excel import rules: normal Spanish is accepted; use <br>, [br] or a real cell line break. "
            "Breaks do not count. At 64 visible characters the remaining text is appended as a new "
            "settext/bwait page.")
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        paths_group = QGroupBox(t("Workbook"))
        form = QFormLayout(paths_group)
        self.xlsx_export_path = PathRow("save", "Excel workbook (*.xlsx)")
        self.xlsx_import_path = PathRow("file", "Excel workbook (*.xlsx)")
        form.addRow(t("Export to:"), self.xlsx_export_path)
        form.addRow(t("Import from:"), self.xlsx_import_path)
        layout.addWidget(paths_group)

        buttons = QHBoxLayout()
        self.export_scripts_button = QPushButton(t("Export scripts to XLSX"))
        self.import_scripts_button = QPushButton(t("Import / overwrite XLSX into mod"))
        self.import_scripts_button.setToolTip(
            t("Rebuild translated script files from the original RomFS and overwrite the current mod output. "
            "Generated continuation pages never stack between imports.")
        )
        self.patch_on_import = QCheckBox(t("Apply Spanish font + long-name patch after import"))
        self.patch_on_import.setChecked(True)
        self.patch_selection_cleanup = QCheckBox(t("Patch animated selection branches"))
        self.patch_selection_cleanup.setChecked(True)
        self.patch_selection_cleanup.setToolTip(
            t("Clear the selector rendering state on choice branches that animate or wait before their next text. "
            "The patch is applied even when that script has no translated rows.")
        )
        buttons.addWidget(self.export_scripts_button)
        buttons.addWidget(self.import_scripts_button)
        buttons.addWidget(self.patch_on_import)
        buttons.addWidget(self.patch_selection_cleanup)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.script_report = QTextEdit()
        self.script_report.setReadOnly(True)
        layout.addWidget(self.script_report, 1)

        self.export_scripts_button.clicked.connect(self.export_scripts)
        self.import_scripts_button.clicked.connect(self.import_scripts)
        self.tabs.addTab(tab, t("Scripts / Excel"))

    def _validate_ready(self, require_mod: bool = False) -> bool:
        self.config = self._config_from_fields()
        if not self.config.romfs_dir.exists():
            QMessageBox.warning(self, t("RomFS missing"), t("Extract or load a project with a valid RomFS first."))
            return False
        if require_mod and not self.config.mod_game_root:
            QMessageBox.warning(self, t("Mod path missing"), t("Select Azahar's game mod folder on the Project tab."))
            return False
        return True

    def _set_script_export_busy(self, busy: bool) -> None:
        self.export_scripts_button.setEnabled(not busy)
        self.export_scripts_button.setText(t("Exporting XLSX…") if busy else t("Export scripts to XLSX"))

    def export_scripts(self) -> None:
        if self._script_export_worker is not None:
            return
        if not self._validate_ready():
            return
        output = self.xlsx_export_path.text()
        if not output:
            default = self.config.work_dir / "IslandDays_Translation.xlsx"
            self.xlsx_export_path.setText(str(default))
            output = str(default)
        worker = Worker(export_scripts_to_xlsx, self.config.romfs_dir, Path(output))
        self._script_export_worker = worker
        self._set_script_export_busy(True)
        worker.signals.error.connect(self._script_export_failed)
        worker.signals.result.connect(self._scripts_exported)
        worker.signals.finished.connect(self._script_export_finished)
        self.thread_pool.start(worker)

    def _script_export_failed(self, error: str) -> None:
        self._set_script_export_busy(False)
        QMessageBox.critical(self, t("Export failed"), error)

    def _script_export_finished(self) -> None:
        self._set_script_export_busy(False)
        self._script_export_worker = None

    def _scripts_exported(self, result) -> None:
        self._set_script_export_busy(False)
        files, rows = result
        self.script_report.append(t("Exported {0:,} translatable rows from {1:,} script files.", rows, files))
        self.statusBar().showMessage(t("Excel export completed."), 5000)

    def _set_script_import_busy(self, busy: bool) -> None:
        self.import_scripts_button.setEnabled(not busy)
        self.import_scripts_button.setText(
            t("Importing XLSX…") if busy else t("Import / overwrite XLSX into mod")
        )

    def import_scripts(self) -> None:
        if self._script_import_worker is not None:
            return
        if not self._validate_ready(require_mod=True):
            return
        workbook = Path(self.xlsx_import_path.text())
        if not workbook.is_file():
            QMessageBox.warning(self, t("Workbook missing"), t("Select a valid .xlsx workbook."))
            return
        worker = Worker(
            import_xlsx_to_mod,
            self.config.romfs_dir,
            workbook,
            self.config.mod_romfs_dir,
            self.patch_selection_cleanup.isChecked(),
        )
        # Keep a Python reference until all queued Qt signals have been delivered.
        # This also makes repeated imports reliable in frozen PyInstaller builds.
        self._script_import_worker = worker
        self._set_script_import_busy(True)
        worker.signals.error.connect(self._script_import_failed)
        worker.signals.result.connect(self._scripts_imported)
        worker.signals.finished.connect(self._script_import_finished)
        self.thread_pool.start(worker)

    def _script_import_failed(self, error: str) -> None:
        # Re-enable before displaying a modal message, so the control never remains
        # disabled if signal delivery order differs between source and frozen builds.
        self._set_script_import_busy(False)
        QMessageBox.critical(self, t("Import failed"), error)

    def _script_import_finished(self) -> None:
        self._set_script_import_busy(False)
        self._script_import_worker = None

    def _scripts_imported(self, report) -> None:
        # result is emitted before finished; re-enable immediately before any modal
        # QMessageBox is opened. finished remains a second safety net.
        self._set_script_import_busy(False)
        font_patch_note = ""
        if self.patch_on_import.isChecked():
            try:
                patch_result = apply_common_patch(self.config.romfs_dir, self.config.mod_romfs_dir)
                if not patch_result.already_applied:
                    report.written_files.append("Layout/common.arc")
                font_patch_note = patch_result.summary()
                if apply_engine_patches_to_mod(self.config.exefs_dir, self.config.mod_exefs_dir):
                    font_patch_note += "\n" + "Backlog fix for long names applied to exefs/code.bin."
                for path in patch_result.dropped_edits:
                    report.issues.append(
                        ImportIssue("Warning", "common.arc", None, f"Edited resource {path} could not be kept.")
                    )
            except (PatchError, EnginePatchError) as exc:
                report.issues.append(ImportIssue("Error", "common.arc", None, str(exc)))

        self.script_report.clear()
        self.script_report.append(t("Translated rows: {0:,}", report.translated_rows))
        self.script_report.append(t("Extra pages generated: {0:,}", report.generated_pages))
        self.script_report.append(t("Animated selection routes patched: {0:,}", report.selection_routes_patched))
        self.script_report.append(t("Files written: {0:,}", len(report.written_files)))
        self.script_report.append(t("Files reverted to original: {0:,}", len(report.removed_files)))
        if font_patch_note:
            self.script_report.append(font_patch_note)
        if report.selection_patch_details:
            self.script_report.append(t("\nSelection cleanup patches:"))
            for detail in report.selection_patch_details:
                self.script_report.append("- " + detail)
        if report.written_files:
            self.script_report.append(t("\nWritten files:\n") + "\n".join(sorted(set(report.written_files))))
        if report.removed_files:
            self.script_report.append(
                t("\nRemoved mod overrides (the game now falls back to the original):\n")
                + "\n".join(sorted(set(report.removed_files)))
            )
        if report.issues:
            self.script_report.append(t("\nValidation report:"))
            for issue in report.issues:
                line = f" line {issue.line_id}" if issue.line_id else ""
                self.script_report.append(f"[{t(issue.severity)}] {issue.file}{line}: {issue.message}")
        if report.has_errors:
            QMessageBox.warning(self, t("Import completed with errors"), t("Review the validation report before testing."))
        else:
            QMessageBox.information(self, t("Import complete"), t("The translated scripts were written to the mod folder."))

    # -------------------------------------------------------- Executable text
    def _build_code_text_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        info = QLabel(
            t("Exports Japanese UTF-16LE strings embedded in the decompressed ExeFS code.bin. "
            "Write normal Spanish in Translation; import converts ASCII to full-width and maps "
            "áéíóúüñ¿¡ through the patched common.arc glyphs. Executable strings use fixed slots, "
            "so each translation must fit the Max chars value shown in Excel.")
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        paths_group = QGroupBox(t("Executable workbook"))
        form = QFormLayout(paths_group)
        self.code_xlsx_export_path = PathRow("save", "Excel workbook (*.xlsx)")
        self.code_xlsx_import_path = PathRow("file", "Excel workbook (*.xlsx)")
        form.addRow(t("Export to:"), self.code_xlsx_export_path)
        form.addRow(t("Import from:"), self.code_xlsx_import_path)
        wrap_row = QHBoxLayout()
        self.code_wrap_width = QSpinBox()
        self.code_wrap_width.setRange(0, 80)
        self.code_wrap_width.setValue(29)
        self.code_wrap_width.setSpecialValueText(t("Off"))
        self.code_wrap_width.setSuffix(t(" chars"))
        self.code_wrap_width.setToolTip(
            t("Lines longer than this are broken at the last space that fits (words are never cut "
            "unless a single word is longer). Manual breaks: <br>, [br] or Alt+Enter in the cell.")
        )
        self.code_max_lines = QSpinBox()
        self.code_max_lines.setRange(1, 9)
        self.code_max_lines.setValue(2)
        self.code_max_lines.setToolTip(
            t("Maximum lines per text. Texts that already have more lines in the original keep that count.")
        )
        wrap_row.addWidget(QLabel(t("Wrap at")))
        wrap_row.addWidget(self.code_wrap_width)
        wrap_row.addWidget(QLabel(t("Max lines")))
        wrap_row.addWidget(self.code_max_lines)
        wrap_row.addStretch(1)
        form.addRow(t("Line breaks:"), wrap_row)
        layout.addWidget(paths_group)

        buttons = QHBoxLayout()
        self.export_code_text_button = QPushButton(t("Export code.bin text to XLSX"))
        self.import_code_text_button = QPushButton(t("Import / overwrite XLSX into mod ExeFS"))
        self.patch_font_on_code_import = QCheckBox(t("Apply Spanish font patch after import"))
        self.patch_font_on_code_import.setChecked(True)
        buttons.addWidget(self.export_code_text_button)
        buttons.addWidget(self.import_code_text_button)
        buttons.addWidget(self.patch_font_on_code_import)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.code_text_report = QTextEdit()
        self.code_text_report.setReadOnly(True)
        self.code_text_report.setPlaceholderText(
            t("Export/import status and fixed-slot validation errors appear here.")
        )
        layout.addWidget(self.code_text_report, 1)

        self.export_code_text_button.clicked.connect(self.export_code_text)
        self.import_code_text_button.clicked.connect(self.import_code_text)
        self.tabs.addTab(tab, t("Executable text"))

    def _set_code_export_busy(self, busy: bool) -> None:
        self.export_code_text_button.setEnabled(not busy)
        self.export_code_text_button.setText(
            t("Exporting code text…") if busy else t("Export code.bin text to XLSX")
        )

    def _set_code_import_busy(self, busy: bool) -> None:
        self.import_code_text_button.setEnabled(not busy)
        self.import_code_text_button.setText(
            t("Importing code text…") if busy else t("Import / overwrite XLSX into mod ExeFS")
        )

    def export_code_text(self) -> None:
        if self._code_export_worker is not None:
            return
        if not self._validate_ready():
            return
        try:
            find_code_file(self.config.exefs_dir)
        except CodeTextError as exc:
            QMessageBox.warning(self, t("code.bin missing"), str(exc))
            return

        output = self.code_xlsx_export_path.text()
        if not output:
            default = self.config.work_dir / "IslandDays_CodeText.xlsx"
            self.code_xlsx_export_path.setText(str(default))
            output = str(default)

        previous = None
        candidates = [Path(text) for text in (self.code_xlsx_import_path.text(), output) if text]
        existing = next((path for path in candidates if path.is_file()), None)
        if existing is not None:
            answer = QMessageBox.question(
                self,
                t("Keep translations?"),
                t("Carry over the translations from an existing workbook?\n\n{0}\n\nRows are matched by offset and only when the original text is unchanged. Choose No to export an empty workbook.", existing),
                QMessageBox.Yes | QMessageBox.No | QMessageBox.Cancel,
                QMessageBox.Yes,
            )
            if answer == QMessageBox.Cancel:
                return
            if answer == QMessageBox.Yes:
                previous = existing
        destination_path = Path(output)
        if previous is None and destination_path.is_file():
            filled = count_translations(destination_path)
            if filled:
                confirm = QMessageBox.warning(
                    self,
                    t("Overwrite translated workbook?"),
                    t("{0} already contains {1:,} translations.\n\nExporting without carrying them over will REPLACE it with an empty workbook. Continue?", destination_path.name, filled),
                    QMessageBox.Yes | QMessageBox.No,
                    QMessageBox.No,
                )
                if confirm != QMessageBox.Yes:
                    return

        worker = Worker(export_code_text_to_xlsx, self.config.exefs_dir, Path(output), previous_workbook=previous)
        self._code_export_worker = worker
        self._set_code_export_busy(True)
        worker.signals.progress.connect(self.code_text_report.append)
        worker.signals.error.connect(self._code_export_failed)
        worker.signals.result.connect(self._code_exported)
        worker.signals.finished.connect(self._code_export_finished)
        self.thread_pool.start(worker)

    def _code_export_failed(self, error: str) -> None:
        self._set_code_export_busy(False)
        self.code_text_report.append(t("Export error: ") + error)
        QMessageBox.critical(self, t("Executable text export failed"), error)

    def _code_exported(self, result) -> None:
        self._set_code_export_busy(False)
        destination, count = result
        self.code_text_report.append(
            t("Exported {0:,} Japanese executable strings to {1}", count, destination)
        )
        self.statusBar().showMessage(t("code.bin text export completed."), 5000)

    def _code_export_finished(self) -> None:
        self._set_code_export_busy(False)
        self._code_export_worker = None

    def import_code_text(self) -> None:
        if self._code_import_worker is not None:
            return
        if not self._validate_ready(require_mod=True):
            return
        workbook = Path(self.code_xlsx_import_path.text())
        if not workbook.is_file():
            QMessageBox.warning(self, t("Workbook missing"), t("Select a valid executable-text .xlsx workbook."))
            return
        try:
            find_code_file(self.config.exefs_dir)
        except CodeTextError as exc:
            QMessageBox.warning(self, t("code.bin missing"), str(exc))
            return

        worker = Worker(
            import_code_text_xlsx,
            self.config.exefs_dir,
            workbook,
            self.config.mod_exefs_dir,
            wrap_width=self.code_wrap_width.value(),
            max_lines=self.code_max_lines.value(),
        )
        self._code_import_worker = worker
        self._set_code_import_busy(True)
        worker.signals.progress.connect(self.code_text_report.append)
        worker.signals.error.connect(self._code_import_failed)
        worker.signals.result.connect(self._code_imported)
        worker.signals.finished.connect(self._code_import_finished)
        self.thread_pool.start(worker)

    def _code_import_failed(self, error: str) -> None:
        self._set_code_import_busy(False)
        self.code_text_report.append(t("Import error: ") + error)
        QMessageBox.critical(self, t("Executable text import failed"), error)

    def _code_imported(self, report) -> None:
        # Restore the control before any modal dialog. finished repeats this as
        # a safety net, matching the hardened scenario-script worker lifecycle.
        self._set_code_import_busy(False)
        self.code_text_report.clear()
        self.code_text_report.append(t("Translated rows: {0:,}", report.translated_rows))
        if report.free_space_total:
            self.code_text_report.append(
                t("Longer texts moved to free space: {0:,} ({1:,}/{2:,} bytes used)", report.moved_rows, report.free_space_used, report.free_space_total)
            )
        self.code_text_report.append(t("Source SHA-256: {0}", report.source_sha256))
        if report.output_path:
            self.code_text_report.append(t("Written: {0}", report.output_path))
            if report.backup_path:
                self.code_text_report.append(t("Previous mod code.bin saved as: {0}", report.backup_path))
            self.code_text_report.append(t("Output SHA-256: {0}", report.output_sha256))
        if report.issues:
            self.code_text_report.append(t("\nValidation report:"))
            for issue in report.issues:
                location = f"0x{issue.offset:08X}" if issue.offset is not None else "row"
                self.code_text_report.append(f"[{t(issue.severity)}] {location}: {issue.message}")

        if report.has_errors:
            QMessageBox.warning(
                self,
                t("Executable text not written"),
                t("One or more translations exceed their fixed code.bin slots or failed validation. "
                "Review the report, shorten them and import again."),
            )
            return

        if self.patch_font_on_code_import.isChecked():
            try:
                patch_result = apply_common_patch(self.config.romfs_dir, self.config.mod_romfs_dir)
                self.code_text_report.append(t("Font patch: ") + patch_result.summary())
            except PatchError as exc:
                self.code_text_report.append(t("Font patch error: ") + str(exc))
                QMessageBox.warning(
                    self,
                    t("Executable text imported; font patch failed"),
                    str(exc),
                )
                return

        QMessageBox.information(
            self,
            t("Executable text import complete"),
            t("The translated code.bin was rebuilt from the original and written to the mod ExeFS folder."),
        )

    def _code_import_finished(self) -> None:
        self._set_code_import_busy(False)
        self._code_import_worker = None

    # ------------------------------------------------------------------ Media
    def _build_media_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        toolbar = QHBoxLayout()
        self.scan_media_button = QPushButton(t("Scan RomFS media"))
        self.export_media_button = QPushButton(t("Export selected PNG(s)"))
        self.export_media_button.setToolTip(
            t("Ctrl/Shift-click several images, or select an archive/folder node to export everything under it.")
        )
        self.export_all_media_button = QPushButton(t("Export all PNGs"))
        self.import_media_button = QPushButton(t("Import PNG into mod"))
        self.import_media_folder_button = QPushButton(t("Import PNG folder into mod"))
        self.import_media_folder_button.setToolTip(
            t("Import every edited PNG of a folder: exported structure or loose PNGs named like the "
            "resource (dialog.png, timg__dialog.png). Untouched PNGs are skipped and earlier edits "
            "in the mod are kept.")
        )
        toolbar.addWidget(self.scan_media_button)
        toolbar.addWidget(self.export_media_button)
        toolbar.addWidget(self.export_all_media_button)
        toolbar.addWidget(self.import_media_button)
        toolbar.addWidget(self.import_media_folder_button)
        toolbar.addStretch(1)
        layout.addLayout(toolbar)

        video_toolbar = QHBoxLayout()
        self.export_video_edit_button = QPushButton(t("Export video for editing (MP4)"))
        self.export_video_edit_button.setToolTip(
            t("Select a .usm video (e.g. ID_OP.usm) and export an MP4 you can edit in any video editor.")
        )
        self.import_video_button = QPushButton(t("Import edited video into mod (USM)"))
        self.import_video_button.setToolTip(
            t("Re-encode an edited MP4 to the original Sofdec format (MPEG-1 + ADX) and write the USM "
            "to the mod folder. The original audio is kept by default.")
        )
        video_toolbar.addWidget(QLabel(t("Video:")))
        video_toolbar.addWidget(self.export_video_edit_button)
        video_toolbar.addWidget(self.import_video_button)
        video_toolbar.addStretch(1)
        layout.addLayout(video_toolbar)

        media_info = QLabel(
            t("Scans BCLIM images in Layout ARC files, embedded CGFX/BCMDL textures in Model, "
            "and game videos. Layout images keep their existing import support; model textures "
            "are preview/export only.")
        )
        media_info.setWordWrap(True)
        layout.addWidget(media_info)

        splitter = QSplitter()
        self.media_tree = QTreeWidget()
        self.media_tree.setHeaderLabels([t("Resource"), t("Dimensions / format"), t("Import")])
        self.media_tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.media_tree.setColumnWidth(0, 520)
        splitter.addWidget(self.media_tree)

        preview_container = QWidget()
        preview_layout = QVBoxLayout(preview_container)
        self.media_meta = QLabel(t("Select an image or video."))
        self.media_meta.setWordWrap(True)
        preview_layout.addWidget(self.media_meta)
        self.image_preview = QLabel()
        self.image_preview.setAlignment(Qt.AlignCenter)
        self.image_preview.setMinimumSize(400, 300)
        self.image_preview.setStyleSheet("QLabel { background: #202020; border: 1px solid #555; }")
        preview_layout.addWidget(self.image_preview, 1)

        self.video_widget = QVideoWidget()
        self.video_widget.hide()
        preview_layout.addWidget(self.video_widget, 1)
        self.audio_output = QAudioOutput(self)
        self.media_player = QMediaPlayer(self)
        self.media_player.setAudioOutput(self.audio_output)
        self.media_player.setVideoOutput(self.video_widget)
        video_controls = QHBoxLayout()
        self.play_video_button = QPushButton(t("Play / pause video"))
        self.stop_video_button = QPushButton(t("Stop"))
        video_controls.addWidget(self.play_video_button)
        video_controls.addWidget(self.stop_video_button)
        video_controls.addStretch(1)
        preview_layout.addLayout(video_controls)
        splitter.addWidget(preview_container)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)

        self.media_status = QTextEdit()
        self.media_status.setReadOnly(True)
        self.media_status.setMaximumHeight(130)
        layout.addWidget(self.media_status)

        self.scan_media_button.clicked.connect(self.scan_media)
        self.media_tree.currentItemChanged.connect(self.preview_current_media)
        self.export_media_button.clicked.connect(self.export_selected_image)
        self.export_all_media_button.clicked.connect(self.export_all_images)
        self.import_media_button.clicked.connect(self.import_selected_image)
        self.import_media_folder_button.clicked.connect(self.import_image_folder)
        self.export_video_edit_button.clicked.connect(self.export_video_for_editing)
        self.import_video_button.clicked.connect(self.import_edited_video)
        self.play_video_button.clicked.connect(self.toggle_video)
        self.stop_video_button.clicked.connect(self.media_player.stop)
        self.tabs.addTab(tab, t("Images / Video"))

    def scan_media(self) -> None:
        if not self._validate_ready():
            return
        self.scan_media_button.setEnabled(False)
        self.media_status.clear()

        def operation():
            images, warnings = scan_images(self.config.romfs_dir)
            videos = scan_videos(self.config.romfs_dir)
            return images, videos, warnings

        worker = Worker(operation)
        worker.signals.error.connect(lambda error: QMessageBox.critical(self, t("Media scan failed"), error))
        worker.signals.result.connect(self._media_scanned)
        worker.signals.finished.connect(lambda: self.scan_media_button.setEnabled(True))
        self.thread_pool.start(worker)

    def _media_scanned(self, result) -> None:
        self.image_assets, self.video_assets, warnings = result
        self.media_tree.clear()
        layout_assets = [asset for asset in self.image_assets if asset.source_kind == "layout"]
        model_assets = [asset for asset in self.image_assets if asset.source_kind == "model"]

        images_root = QTreeWidgetItem([t("Images ({0})", len(self.image_assets)), "", ""])
        images_root.setExpanded(True)
        layout_root = QTreeWidgetItem([t("Layout ARC images ({0})", len(layout_assets)), "", ""])
        layout_root.setExpanded(True)
        model_root = QTreeWidgetItem([t("Model / CGFX textures ({0})", len(model_assets)), "", ""])
        model_root.setExpanded(True)
        images_root.addChild(layout_root)
        images_root.addChild(model_root)

        videos_root = QTreeWidgetItem([t("Videos ({0})", len(self.video_assets)), "", ""])
        videos_root.setExpanded(True)
        self.media_tree.addTopLevelItem(images_root)
        self.media_tree.addTopLevelItem(videos_root)

        source_nodes: dict[tuple[str, str], QTreeWidgetItem] = {}
        for index, asset in enumerate(self.image_assets):
            key = (asset.source_kind, asset.relative_source_path)
            parent = source_nodes.get(key)
            if parent is None:
                parent = QTreeWidgetItem([asset.relative_source_path, "", ""])
                (model_root if asset.source_kind == "model" else layout_root).addChild(parent)
                source_nodes[key] = parent
            import_state = "Yes" if asset.info.importable else "Preview / export"
            item = QTreeWidgetItem(
                [
                    asset.internal_path,
                    f"{asset.info.width}×{asset.info.height} | {asset.info.format_name}",
                    import_state,
                ]
            )
            item.setData(0, Qt.UserRole, ("image", index))
            parent.addChild(item)

        for index, asset in enumerate(self.video_assets):
            item = QTreeWidgetItem([asset.relative_path, asset.path.suffix.upper(), t("No")])
            item.setData(0, Qt.UserRole, ("video", index))
            videos_root.addChild(item)

        self.media_status.append(
            t("Found {0:,} Layout images, {1:,} embedded model textures and {2:,} videos.", len(layout_assets), len(model_assets), len(self.video_assets))
        )
        if model_assets:
            formats: dict[str, int] = {}
            for asset in model_assets:
                formats[asset.info.format_name] = formats.get(asset.info.format_name, 0) + 1
            self.media_status.append(
                t("Model texture formats: ")
                + ", ".join(f"{name}: {count:,}" for name, count in sorted(formats.items()))
            )
        for warning in warnings:
            self.media_status.append(t("Warning: ") + warning)

    def _current_asset(self):
        item = self.media_tree.currentItem()
        if item is None:
            return None, None
        data = item.data(0, Qt.UserRole)
        if not data:
            return None, None
        kind, index = data
        return kind, self.image_assets[index] if kind == "image" else self.video_assets[index]

    def preview_current_media(self) -> None:
        kind, asset = self._current_asset()
        if kind is None:
            return
        self.media_player.stop()
        if kind == "image":
            self._pending_video_preview = None
            self.video_widget.hide()
            self.image_preview.show()
            try:
                mod_root = self.config.mod_romfs_dir if self.config.mod_game_root else None
                image = decode_asset(asset, mod_root)
                qimage = ImageQt(image)
                pixmap = QPixmap.fromImage(qimage)
                self.image_preview.setPixmap(
                    pixmap.scaled(self.image_preview.size(), Qt.KeepAspectRatio, Qt.SmoothTransformation)
                )
                extra = ""
                if modded_arc_path(asset, mod_root) is not None:
                    extra = "\nShowing the mod-folder version (exports still use the original)."
                if asset.source_kind == "model":
                    mipmaps = getattr(asset.info, "mipmap_levels", 1)
                    extra = (
                        f"\nSource: embedded CGFX/BCMDL texture"
                        f"\nMipmaps: {mipmaps} | Import: preview/export only"
                    )
                self.media_meta.setText(
                    t("{0}\n{1}×{2}, {3}, packed {4:,} bytes", asset.display_name, asset.info.width, asset.info.height, asset.info.format_name, asset.info.data_size) + extra
                )
            except Exception as exc:  # noqa: BLE001
                self.image_preview.setText(str(exc))
                self.media_meta.setText(asset.display_name)
        else:
            self.image_preview.hide()
            self.video_widget.show()
            self.media_meta.setText(asset.display_name + t("\nPreparing a temporary preview…"))
            self.prepare_video(asset)

    def _modded_video_path(self, asset: VideoAsset) -> Path | None:
        if not self.config.mod_game_root:
            return None
        candidate = self.config.mod_romfs_dir / asset.relative_path
        return candidate if candidate.is_file() else None

    def prepare_video(self, asset: VideoAsset) -> None:
        self.media_cache_dir = self.config.work_dir / "cache" / "video"
        source = self._modded_video_path(asset) or asset.path
        name = video_preview_name(asset)
        if source != asset.path:
            name = name.replace("_preview.mp4", "_mod_preview.mp4")
            self.media_meta.setText(self.media_meta.text() + t("\nShowing the mod-folder version."))
        destination = self.media_cache_dir / name
        # Only the most recently selected video may start playing.
        self._pending_video_preview = destination
        if destination.exists() and destination.stat().st_mtime >= source.stat().st_mtime:
            self._play_preview(destination)
            return
        if destination in self._video_conversions:
            return  # already converting; its result will play if still selected
        self._video_conversions.add(destination)
        worker = Worker(create_video_preview, source, destination)
        worker.signals.error.connect(lambda error: self._video_preview_failed(asset, destination, error))
        worker.signals.result.connect(self._video_preview_ready)
        worker.signals.finished.connect(lambda: self._video_conversions.discard(destination))
        self.thread_pool.start(worker)

    def _selected_usm(self) -> VideoAsset | None:
        kind, asset = self._current_asset()
        if kind != "video" or asset.path.suffix.lower() != ".usm":
            QMessageBox.information(self, t("Select a USM video"), t("Select a .usm video (e.g. ID_OP.usm) in the tree."))
            return None
        return asset

    def export_video_for_editing(self) -> None:
        asset = self._selected_usm()
        if asset is None:
            return
        selected, _ = QFileDialog.getSaveFileName(
            self, t("Export video for editing"), t("{0}_edit.mp4", asset.path.stem), t("MP4 video (*.mp4)")
        )
        if not selected:
            return
        self.export_video_edit_button.setEnabled(False)
        worker = Worker(export_usm_for_editing, asset.path, Path(selected))
        worker.signals.progress.connect(self.media_status.append)
        worker.signals.error.connect(lambda error: QMessageBox.critical(self, t("Video export failed"), error))
        worker.signals.result.connect(lambda path: self.media_status.append(t("Editing copy written: {0}", path)))
        worker.signals.finished.connect(lambda: self.export_video_edit_button.setEnabled(True))
        self.thread_pool.start(worker)

    def import_edited_video(self) -> None:
        asset = self._selected_usm()
        if asset is None or not self._validate_ready(require_mod=True):
            return
        selected, _ = QFileDialog.getOpenFileName(
            self, t("Edited video"), "", t("Video files (*.mp4 *.mov *.mkv *.avi *.m4v *.webm);;All files (*)")
        )
        if not selected:
            return

        dialog = QDialog(self)
        dialog.setWindowTitle(t("Import into {0}", asset.path.name))
        form = QFormLayout(dialog)
        replace_audio = QCheckBox(t("Use the edited file's audio (re-encode to ADX)"))
        replace_audio.setToolTip(
            t("Off: the original ADX audio is reused byte for byte and the video keeps the original "
            "frame count, so sync cannot drift. Turn on only if you changed the song.")
        )
        bitrate = QSpinBox()
        bitrate.setRange(500, 3000)
        bitrate.setSingleStep(100)
        bitrate.setSuffix(t(" kbps"))
        bitrate.setValue(DEFAULT_BITRATE_KBPS)
        bitrate.setToolTip(t("Average MPEG-1 bitrate. The original averages ~970 kbps."))
        form.addRow(QLabel(
            t("The video is scaled to the original size and frame rate, encoded as Sofdec MPEG-1\n"
            "(11-bit DC, original keyframes) and written to the mod folder.")
        ))
        form.addRow(t("Audio"), replace_audio)
        form.addRow(t("Video bitrate"), bitrate)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() != QDialog.Accepted:
            return

        destination = self.config.mod_romfs_dir / asset.relative_path
        self.import_video_button.setEnabled(False)
        self.import_video_button.setText(t("Encoding video…"))
        worker = Worker(
            import_video_to_usm,
            asset.path,
            Path(selected),
            destination,
            not replace_audio.isChecked(),
            bitrate.value(),
        )
        worker.signals.progress.connect(self.media_status.append)
        worker.signals.error.connect(lambda error: QMessageBox.critical(self, t("Video import failed"), error))
        worker.signals.result.connect(self._edited_video_imported)
        worker.signals.finished.connect(self._edited_video_import_finished)
        self.thread_pool.start(worker)

    def _edited_video_import_finished(self) -> None:
        self.import_video_button.setEnabled(True)
        self.import_video_button.setText(t("Import edited video into mod (USM)"))

    def _edited_video_imported(self, result) -> None:
        text = (
            f"USM written: {result.destination}\n"
            f"Frames: {result.frames:,} (original {result.original_frames:,}) | Audio: {result.audio}\n"
            f"Size: {result.size / 1048576:.1f} MiB (original {result.original_size / 1048576:.1f} MiB)"
        )
        self.media_status.append(text)
        for warning in result.warnings:
            self.media_status.append(t("Warning: ") + warning)
        if result.warnings:
            QMessageBox.warning(self, t("Video imported with warnings"), text + "\n\n" + "\n".join(result.warnings))
        else:
            QMessageBox.information(self, t("Video imported"), text + t("\n\nTest it in Azahar."))
        self.preview_current_media()

    def _video_preview_failed(self, asset: VideoAsset, destination: Path, error: str) -> None:
        if destination == self._pending_video_preview:
            self.media_meta.setText(asset.display_name + "\n" + error)

    def _video_preview_ready(self, path: Path) -> None:
        if Path(path) != self._pending_video_preview:
            return
        self._play_preview(Path(path))

    def _play_preview(self, path: Path) -> None:
        self.media_player.setSource(QUrl.fromLocalFile(str(path)))
        self.media_meta.setText(t("Preview: {0}", path.name))
        self.media_player.play()

    def toggle_video(self) -> None:
        if self.media_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.media_player.pause()
        else:
            self.media_player.play()

    def _selected_image_assets(self) -> list[ImageAsset]:
        """Images under every selected tree item (leaf images or whole groups)."""

        indices: list[int] = []
        seen: set[int] = set()

        def collect(item: QTreeWidgetItem) -> None:
            data = item.data(0, Qt.UserRole)
            if data and data[0] == "image":
                if data[1] not in seen:
                    seen.add(data[1])
                    indices.append(data[1])
                return
            for child_index in range(item.childCount()):
                collect(item.child(child_index))

        for item in self.media_tree.selectedItems():
            collect(item)
        return [self.image_assets[index] for index in indices]

    def export_selected_image(self) -> None:
        assets = self._selected_image_assets()
        if not assets:
            QMessageBox.information(self, t("Select images"), t("Select one or more images (or an archive node) in the tree."))
            return
        selected_items = self.media_tree.selectedItems()
        single_leaf = (
            len(assets) == 1
            and len(selected_items) == 1
            and (selected_items[0].data(0, Qt.UserRole) or (None,))[0] == "image"
        )
        if single_leaf:
            asset = assets[0]
            selected, _ = QFileDialog.getSaveFileName(
                self, t("Export PNG"), single_export_name(asset), t("PNG image (*.png)")
            )
            if not selected:
                return
            try:
                export_asset(asset, Path(selected))
            except Exception as exc:  # noqa: BLE001
                QMessageBox.critical(self, t("Export failed"), str(exc))
                return
            self.statusBar().showMessage(t("Exported {0}", selected), 5000)
            return

        selected = QFileDialog.getExistingDirectory(self, t("Export {0:,} selected PNGs", len(assets)))
        if not selected:
            return
        self._start_png_export(assets, Path(selected))

    def _start_png_export(self, assets: list[ImageAsset], destination: Path) -> None:
        self.export_media_button.setEnabled(False)
        self.export_all_media_button.setEnabled(False)
        worker = Worker(export_assets, list(assets), destination)
        worker.signals.progress.connect(self.media_status.append)
        worker.signals.error.connect(lambda error: QMessageBox.critical(self, t("Export failed"), error))
        worker.signals.result.connect(self._all_images_exported)
        worker.signals.finished.connect(lambda: self.export_media_button.setEnabled(True))
        worker.signals.finished.connect(lambda: self.export_all_media_button.setEnabled(True))
        self.thread_pool.start(worker)

    def export_all_images(self) -> None:
        if not self.image_assets:
            QMessageBox.information(self, t("Nothing scanned"), t("Scan RomFS media first."))
            return
        selected = QFileDialog.getExistingDirectory(self, t("Export all PNGs"))
        if not selected:
            return
        self._start_png_export(self.image_assets, Path(selected))

    def _all_images_exported(self, result) -> None:
        count, errors = result
        self.media_status.append(t("Exported {0:,} PNG images.", count))
        for error in errors:
            self.media_status.append(t("Error: ") + error)

    def import_image_folder(self) -> None:
        if self._folder_import_worker is not None:
            return
        if not self._validate_ready(require_mod=True):
            return
        if not self.image_assets:
            QMessageBox.information(self, t("Nothing scanned"), t("Scan RomFS media first."))
            return
        selected = QFileDialog.getExistingDirectory(
            self, t("Import PNG folder (exported structure or loose PNGs)")
        )
        if not selected:
            return
        try:
            plan = plan_png_folder(list(self.image_assets), Path(selected))
        except OSError as exc:
            QMessageBox.critical(self, t("Folder import failed"), str(exc))
            return
        if plan.ambiguous and not self._resolve_ambiguous_pngs(plan):
            return
        self.media_status.append(
            t("Folder scan: {0:,} PNGs to check, {1:,} untouched, {2:,} unmatched.", len(plan.matches), plan.unchanged, len(plan.unmatched))
        )
        self._start_folder_worker(
            self._folder_colours_detected, detect_colour_orders, plan, self.config.romfs_dir
        )

    def _resolve_ambiguous_pngs(self, plan) -> bool:
        """Ask where each PNG goes when several resources share its name."""

        dialog = QDialog(self)
        dialog.setWindowTitle(t("Several resources share these names"))
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            QLabel(
                t("These PNGs match more than one resource. Choose where each one goes, or Skip it.\n"
                "Tip: putting a PNG inside a folder named after its archive (e.g. common/) avoids this.")
            )
        )
        host = QWidget()
        form = QFormLayout(host)
        combos: dict[str, QComboBox] = {}
        for relative, candidates in sorted(plan.ambiguous.items()):
            try:
                with Image.open(plan.folder / relative) as image:
                    png_size = image.size
            except OSError:
                png_size = None
            combo = QComboBox()
            combo.addItem(t("Skip"), None)
            same_size = []
            for asset in candidates:
                combo.addItem(
                    f"{asset.display_name}  ({asset.info.width}×{asset.info.height} {asset.info.format_name})",
                    asset,
                )
                if png_size == (asset.info.width, asset.info.height):
                    same_size.append(combo.count() - 1)
            if len(same_size) == 1:
                combo.setCurrentIndex(same_size[0])
            form.addRow(relative, combo)
            combos[relative] = combo
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(host)
        layout.addWidget(scroll)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        dialog.resize(820, min(560, 170 + 36 * len(combos)))
        if dialog.exec() != QDialog.Accepted:
            return False
        for relative, combo in combos.items():
            plan.resolve(relative, combo.currentData())
        return True

    def _start_folder_worker(self, on_result, function, *args) -> None:
        worker = Worker(function, *args)
        self._folder_import_worker = worker
        self.import_media_folder_button.setEnabled(False)
        self.import_media_folder_button.setText(t("Importing folder…"))
        worker.signals.progress.connect(self.media_status.append)
        worker.signals.error.connect(self._image_folder_import_failed)
        worker.signals.result.connect(on_result)
        self.thread_pool.start(worker)

    def _folder_colours_detected(self, plan) -> None:
        default_legacy = False
        undecided = plan.needs_colour_answer()
        if undecided:
            names = "\n".join(match.relative for match in undecided[:15])
            if len(undecided) > 15:
                names += f"\n…and {len(undecided) - 15:,} more"
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Question)
            box.setWindowTitle(t("Which version exported these PNGs?"))
            box.setText(
                t("The colour order of these PNGs could not be detected automatically:\n\n{0}\n\nVersion 1.0 exported RGBA5551, RGBA4, LA4, LA8 and HILO8 with a different channel order. Choose where these files came from.", names)
            )
            legacy_button = box.addButton(t("Exported with v1.0"), QMessageBox.AcceptRole)
            current_button = box.addButton(t("Exported with v1.1 or later"), QMessageBox.AcceptRole)
            box.addButton(QMessageBox.Cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked is legacy_button:
                default_legacy = True
            elif clicked is not current_button:
                self._image_folder_import_finished()
                return
        self._start_folder_worker(
            self._image_folder_imported,
            import_png_plan,
            plan,
            self.config.romfs_dir,
            self.config.mod_romfs_dir,
            default_legacy,
        )

    def _image_folder_import_finished(self) -> None:
        self.import_media_folder_button.setEnabled(True)
        self.import_media_folder_button.setText(t("Import PNG folder into mod"))
        self._folder_import_worker = None

    def _image_folder_import_failed(self, error: str) -> None:
        self._image_folder_import_finished()
        QMessageBox.critical(self, t("Folder import failed"), error)

    def _image_folder_imported(self, report) -> None:
        self._image_folder_import_finished()
        self.media_status.append(
            t("Folder import: {0:,} images imported, {1:,} unchanged, {2:,} archives written.", len(report.imported), report.unchanged, len(report.written_archives))
        )
        v10 = set(report.imported_v10)
        for name in report.imported:
            self.media_status.append(t("Imported: ") + name + (t(" (v1.0 colour order)") if name in v10 else ""))
        for archive in report.written_archives:
            self.media_status.append(t("Updated mod archive: ") + archive)
        for error in report.errors:
            self.media_status.append(t("Error: ") + error)
        sections = (
            ("Read-only, not imported: ", report.skipped_read_only),
            ("Skipped (name matches several resources): ", report.skipped_ambiguous),
            ("PNG not matched to any resource: ", report.unmatched_pngs),
        )
        for prefix, items in sections:
            for name in items[:50]:
                self.media_status.append(prefix + name)
            if len(items) > 50:
                self.media_status.append(t("…and {0:,} more.", len(items) - 50))

        summary = (
            f"Imported {len(report.imported):,} images into {len(report.written_archives):,} archives.\n"
            f"Unchanged: {report.unchanged:,}"
        )
        notes = (
            len(report.errors),
            len(report.skipped_read_only),
            len(report.skipped_ambiguous),
            len(report.unmatched_pngs),
        )
        if any(notes):
            summary += (
                f"\nErrors: {notes[0]:,} | Read-only: {notes[1]:,} | Skipped: {notes[2]:,} | "
                f"Unmatched: {notes[3]:,}\n\nSee the log below for details."
            )
            QMessageBox.warning(self, t("Folder import finished with notes"), summary)
        else:
            QMessageBox.information(self, t("Folder import complete"), summary)
        self.preview_current_media()

    def import_selected_image(self) -> None:
        if not self._validate_ready(require_mod=True):
            return
        kind, asset = self._current_asset()
        if kind != "image":
            QMessageBox.information(self, t("Select an image"), t("Select an image in the tree."))
            return
        if asset.source_kind == "model":
            QMessageBox.warning(
                self,
                t("Model texture is read-only"),
                t("CGFX/BCMDL textures can be previewed and exported, but model texture import "
                "is not enabled yet."),
            )
            return
        if not asset.info.importable:
            QMessageBox.warning(self, t("Read-only format"), t("Import is not supported for {0} yet.", asset.info.format_name))
            return
        selected, _ = QFileDialog.getOpenFileName(self, t("Import replacement PNG"), str(Path.home()), t("PNG image (*.png)"))
        if not selected:
            return
        try:
            destination = import_asset_to_mod(
                asset,
                Path(selected),
                self.config.romfs_dir,
                self.config.mod_romfs_dir,
            )
        except Exception as exc:  # noqa: BLE001
            QMessageBox.critical(self, t("Import failed"), str(exc))
            return
        self.media_status.append(t("Updated mod archive: {0}", destination))
        self.preview_current_media()

    # ------------------------------------------------------------------ Audio
    def _build_audio_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)

        info = QLabel(
            t("Browse the CRI cue sheets (music, voices and sound effects), loose audio, "
            "the opening audio track and directly embedded Nintendo CWAV/CSTM streams. "
            "BCWAV PCM/DSP audio is decoded natively; other formats use FFmpeg when supported. "
            "Exports never modify the RomFS.")
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        toolbar = QHBoxLayout()
        self.scan_audio_button = QPushButton(t("Scan all game audio"))
        self.audio_search = QLineEdit()
        self.audio_search.setPlaceholderText(t("Filter by cue name, sheet, ID or category…"))
        self.export_audio_original_button = QPushButton(t("Export selected originals"))
        self.export_audio_wav_button = QPushButton(t("Export selected as WAV"))
        self.export_all_audio_button = QPushButton(t("Export all as WAV"))
        toolbar.addWidget(self.scan_audio_button)
        toolbar.addWidget(QLabel(t("Search:")))
        toolbar.addWidget(self.audio_search, 1)
        toolbar.addWidget(self.export_audio_original_button)
        toolbar.addWidget(self.export_audio_wav_button)
        toolbar.addWidget(self.export_all_audio_button)
        layout.addLayout(toolbar)

        splitter = QSplitter()
        self.audio_tree = QTreeWidget()
        self.audio_tree.setHeaderLabels(
            [t("Cue / resource"), t("ID"), t("Duration"), t("Codec"), t("Rate / channels"), t("Stored size")]
        )
        self.audio_tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.audio_tree.setColumnWidth(0, 430)
        self.audio_tree.setColumnWidth(1, 90)
        self.audio_tree.setColumnWidth(2, 90)
        self.audio_tree.setColumnWidth(3, 100)
        self.audio_tree.setColumnWidth(4, 140)
        splitter.addWidget(self.audio_tree)

        preview = QWidget()
        preview_layout = QVBoxLayout(preview)
        self.audio_meta = QLabel(t("Scan the RomFS and select an audio cue."))
        self.audio_meta.setWordWrap(True)
        self.audio_meta.setTextInteractionFlags(Qt.TextSelectableByMouse)
        preview_layout.addWidget(self.audio_meta)

        self.audio_now_playing = QLabel(t("Nothing playing."))
        self.audio_now_playing.setWordWrap(True)
        self.audio_now_playing.setAlignment(Qt.AlignCenter)
        self.audio_now_playing.setMinimumHeight(100)
        self.audio_now_playing.setStyleSheet(
            "QLabel { background: #202020; border: 1px solid #555; padding: 14px; font-size: 15px; }"
        )
        preview_layout.addWidget(self.audio_now_playing, 1)

        controls = QHBoxLayout()
        self.play_audio_button = QPushButton(t("Play / pause"))
        self.stop_audio_button = QPushButton(t("Stop"))
        self.audio_volume = QSlider(Qt.Horizontal)
        self.audio_volume.setRange(0, 100)
        self.audio_volume.setValue(80)
        self.audio_volume.setMaximumWidth(220)
        controls.addWidget(self.play_audio_button)
        controls.addWidget(self.stop_audio_button)
        controls.addWidget(QLabel(t("Volume:")))
        controls.addWidget(self.audio_volume)
        controls.addStretch(1)
        preview_layout.addLayout(controls)

        self.audio_player_output = QAudioOutput(self)
        self.audio_player_output.setVolume(0.8)
        self.audio_player = QMediaPlayer(self)
        self.audio_player.setAudioOutput(self.audio_player_output)

        splitter.addWidget(preview)
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)

        self.audio_status = QTextEdit()
        self.audio_status.setReadOnly(True)
        self.audio_status.setMaximumHeight(145)
        layout.addWidget(self.audio_status)

        self.scan_audio_button.clicked.connect(self.scan_game_audio)
        self.audio_search.textChanged.connect(self.filter_audio_tree)
        self.audio_tree.currentItemChanged.connect(self.audio_selection_changed)
        self.audio_tree.itemDoubleClicked.connect(lambda _item, _column: self.prepare_selected_audio())
        self.play_audio_button.clicked.connect(self.toggle_audio)
        self.stop_audio_button.clicked.connect(self.audio_player.stop)
        self.audio_volume.valueChanged.connect(
            lambda value: self.audio_player_output.setVolume(value / 100.0)
        )
        self.export_audio_original_button.clicked.connect(self.export_selected_audio_originals)
        self.export_audio_wav_button.clicked.connect(self.export_selected_audio_wavs)
        self.export_all_audio_button.clicked.connect(self.export_all_audio_wavs)
        self.tabs.addTab(tab, t("Audio Browser"))

    def scan_game_audio(self) -> None:
        if not self._validate_ready():
            return
        self.scan_audio_button.setEnabled(False)
        self.audio_status.clear()
        self.audio_tree.clear()
        self.audio_player.stop()
        worker = Worker(scan_audio, self.config.romfs_dir)
        worker.signals.progress.connect(self.audio_status.append)
        worker.signals.error.connect(lambda error: QMessageBox.critical(self, t("Audio scan failed"), error))
        worker.signals.result.connect(self._audio_scanned)
        worker.signals.finished.connect(lambda: self.scan_audio_button.setEnabled(True))
        self.thread_pool.start(worker)

    def _audio_scanned(self, result) -> None:
        self.audio_assets, warnings = result
        self.audio_tree.clear()
        category_nodes: dict[str, QTreeWidgetItem] = {}
        sheet_nodes: dict[tuple[str, str], QTreeWidgetItem] = {}
        for index, asset in enumerate(self.audio_assets):
            category = category_nodes.get(asset.category)
            if category is None:
                category = QTreeWidgetItem([asset.category, "", "", "", "", ""])
                category.setExpanded(True)
                self.audio_tree.addTopLevelItem(category)
                category_nodes[asset.category] = category
            sheet_key = (asset.category, asset.cue_sheet)
            sheet = sheet_nodes.get(sheet_key)
            if sheet is None:
                sheet = QTreeWidgetItem([asset.cue_sheet, "", "", "", "", ""])
                category.addChild(sheet)
                sheet_nodes[sheet_key] = sheet

            duration = self._format_duration(asset.duration_seconds)
            identifier = ""
            if asset.file_id is not None:
                identifier = str(asset.file_id)
            if asset.cue_id is not None and asset.cue_id != asset.file_id:
                identifier = f"AWB {asset.file_id} / cue {asset.cue_id}"
            rate_channels = ""
            if asset.sample_rate:
                rate_channels = f"{asset.sample_rate:,} Hz"
            if asset.channels:
                rate_channels += (" | " if rate_channels else "") + f"{asset.channels} ch"
            item = QTreeWidgetItem(
                [
                    asset.display_name,
                    identifier,
                    duration,
                    asset.codec,
                    rate_channels,
                    self._format_size(asset.size),
                ]
            )
            item.setData(0, Qt.UserRole, index)
            tooltip = asset.relative_source_path
            if asset.aliases:
                tooltip += "\nAliases: " + ", ".join(asset.aliases)
            item.setToolTip(0, tooltip)
            sheet.addChild(item)

        for sheet in sheet_nodes.values():
            sheet.setText(0, f"{sheet.text(0)} ({sheet.childCount():,})")
        for category in category_nodes.values():
            count = sum(category.child(i).childCount() for i in range(category.childCount()))
            category.setText(0, f"{category.text(0)} ({count:,})")

        self.audio_status.append(t("Found {0:,} playable/exportable audio resources.", len(self.audio_assets)))
        by_category: dict[str, int] = {}
        for asset in self.audio_assets:
            by_category[asset.category] = by_category.get(asset.category, 0) + 1
        if by_category:
            self.audio_status.append(
                " | ".join(f"{category}: {count:,}" for category, count in sorted(by_category.items()))
            )
        for warning in warnings:
            self.audio_status.append(t("Warning: ") + warning)
        if not self.audio_assets:
            QMessageBox.information(self, t("No audio found"), t("No supported audio resources were found in RomFS/sound."))

    @staticmethod
    def _format_duration(seconds: float | None) -> str:
        if seconds is None:
            return ""
        total_ms = max(0, int(round(seconds * 1000)))
        minutes, remainder = divmod(total_ms, 60_000)
        whole_seconds, milliseconds = divmod(remainder, 1000)
        return f"{minutes}:{whole_seconds:02d}.{milliseconds:03d}"

    @staticmethod
    def _format_size(size: int) -> str:
        if size >= 1024 * 1024:
            return f"{size / (1024 * 1024):.2f} MiB"
        if size >= 1024:
            return f"{size / 1024:.1f} KiB"
        return f"{size} B"

    def filter_audio_tree(self, query: str) -> None:
        query = query.strip().casefold()
        root = self.audio_tree.invisibleRootItem()
        for category_index in range(root.childCount()):
            category = root.child(category_index)
            category_visible = False
            for sheet_index in range(category.childCount()):
                sheet = category.child(sheet_index)
                sheet_visible = False
                for item_index in range(sheet.childCount()):
                    item = sheet.child(item_index)
                    asset_index = item.data(0, Qt.UserRole)
                    asset = self.audio_assets[asset_index] if isinstance(asset_index, int) else None
                    searchable = " ".join(item.text(column) for column in range(item.columnCount()))
                    if asset is not None:
                        searchable += " " + asset.relative_source_path + " " + " ".join(asset.aliases)
                    visible = not query or query in searchable.casefold()
                    item.setHidden(not visible)
                    sheet_visible = sheet_visible or visible
                sheet.setHidden(not sheet_visible)
                sheet_visible = sheet_visible or (not query or query in sheet.text(0).casefold())
                if sheet_visible and sheet.isHidden():
                    sheet.setHidden(False)
                category_visible = category_visible or sheet_visible
            category.setHidden(not category_visible)

    def _current_audio_asset(self) -> AudioAsset | None:
        item = self.audio_tree.currentItem()
        if item is None:
            return None
        index = item.data(0, Qt.UserRole)
        if not isinstance(index, int) or not (0 <= index < len(self.audio_assets)):
            return None
        return self.audio_assets[index]

    def _selected_audio_assets(self) -> list[AudioAsset]:
        assets: list[AudioAsset] = []
        seen: set[int] = set()
        for item in self.audio_tree.selectedItems():
            index = item.data(0, Qt.UserRole)
            if isinstance(index, int) and 0 <= index < len(self.audio_assets) and index not in seen:
                seen.add(index)
                assets.append(self.audio_assets[index])
        if not assets:
            current = self._current_audio_asset()
            if current is not None:
                assets.append(current)
        return assets

    def audio_selection_changed(self) -> None:
        asset = self._current_audio_asset()
        if asset is None:
            return
        aliases = ", ".join(asset.aliases) if asset.aliases else "None"
        self.audio_meta.setText(
            t("Cue: {0}\nCategory / sheet: {1} / {2}\nAWB file ID: {3} | Cue ID: {4}\nCodec: {5} | Duration: {6}\nSample rate: {7} | Channels: {8}\nStored size: {9:,} bytes\nSource: {10}\nAliases: {11}", asset.display_name, asset.category, asset.cue_sheet, asset.file_id if asset.file_id is not None else 'n/a', asset.cue_id if asset.cue_id is not None else 'n/a', asset.codec, self._format_duration(asset.duration_seconds) or 'unknown', asset.sample_rate or 'unknown', asset.channels or 'unknown', asset.size, asset.relative_source_path, aliases)
        )

    def prepare_selected_audio(self) -> None:
        asset = self._current_audio_asset()
        if asset is None:
            QMessageBox.information(self, t("Select audio"), t("Select an individual audio cue first."))
            return
        self.audio_player.stop()
        self.audio_cache_dir = self.config.work_dir / "cache" / "audio" / asset.cue_sheet
        destination = self.audio_cache_dir / f"{asset.safe_stem}.wav"
        key = (asset.relative_source_path, asset.file_id)
        self._pending_audio_preview_key = key
        self.audio_now_playing.setText(t("Preparing preview…\n{0}", asset.display_name))
        worker = Worker(create_audio_preview, asset, destination)
        self._audio_preview_worker = worker
        worker.signals.error.connect(lambda error: self._audio_preview_failed(key, error))
        worker.signals.result.connect(lambda path: self._play_audio_preview(key, asset, path))
        worker.signals.finished.connect(self._audio_preview_finished)
        self.thread_pool.start(worker)

    def _audio_preview_failed(self, key, error: str) -> None:
        if key == self._pending_audio_preview_key:
            self.audio_now_playing.setText(t("Preview failed:\n{0}", error))

    def _audio_preview_finished(self) -> None:
        self._audio_preview_worker = None

    def _play_audio_preview(self, key, asset: AudioAsset, path: Path) -> None:
        if key != self._pending_audio_preview_key:
            return
        self.audio_player.setSource(QUrl.fromLocalFile(str(path)))
        self.audio_now_playing.setText(
            t("Now playing\n{0}\n{1} / {2}", asset.display_name, asset.category, asset.cue_sheet)
        )
        self.audio_player.play()

    def toggle_audio(self) -> None:
        if self.audio_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.audio_player.pause()
            return
        if self.audio_player.source().isEmpty():
            self.prepare_selected_audio()
        else:
            self.audio_player.play()

    def export_selected_audio_originals(self) -> None:
        assets = self._selected_audio_assets()
        if not assets:
            QMessageBox.information(self, t("Select audio"), t("Select one or more audio cues first."))
            return
        if len(assets) == 1:
            asset = assets[0]
            default = asset.safe_stem + asset.original_suffix
            selected, _ = QFileDialog.getSaveFileName(self, t("Export original audio"), default, t("All files (*)"))
            if not selected:
                return
            try:
                export_audio_original(asset, Path(selected))
            except Exception as exc:  # noqa: BLE001
                QMessageBox.critical(self, t("Audio export failed"), str(exc))
                return
            self.audio_status.append(t("Exported original: {0}", selected))
            return
        folder = QFileDialog.getExistingDirectory(self, t("Export selected original audio"))
        if folder:
            self._export_audio_batch(assets, Path(folder), as_wav=False)

    def export_selected_audio_wavs(self) -> None:
        assets = self._selected_audio_assets()
        if not assets:
            QMessageBox.information(self, t("Select audio"), t("Select one or more audio cues first."))
            return
        if len(assets) == 1:
            asset = assets[0]
            selected, _ = QFileDialog.getSaveFileName(
                self, t("Export audio as WAV"), asset.safe_stem + t(".wav"), t("WAV audio (*.wav)")
            )
            if not selected:
                return
            worker = Worker(export_audio_wav, asset, Path(selected), self.config.work_dir / "cache" / "audio_export")
            worker.signals.error.connect(lambda error: QMessageBox.critical(self, t("Audio export failed"), error))
            worker.signals.result.connect(lambda path: self.audio_status.append(t("Exported WAV: {0}", path)))
            self.thread_pool.start(worker)
            return
        folder = QFileDialog.getExistingDirectory(self, t("Export selected audio as WAV"))
        if folder:
            self._export_audio_batch(assets, Path(folder), as_wav=True)

    def export_all_audio_wavs(self) -> None:
        if not self.audio_assets:
            QMessageBox.information(self, t("Nothing scanned"), t("Scan the game audio first."))
            return
        folder = QFileDialog.getExistingDirectory(self, t("Export all game audio as WAV"))
        if folder:
            self._export_audio_batch(self.audio_assets, Path(folder), as_wav=True)

    def _export_audio_batch(self, assets: list[AudioAsset], destination: Path, as_wav: bool) -> None:
        destination.mkdir(parents=True, exist_ok=True)
        cache_dir = self.config.work_dir / "cache" / "audio_export"
        self.export_audio_original_button.setEnabled(False)
        self.export_audio_wav_button.setEnabled(False)
        self.export_all_audio_button.setEnabled(False)

        def operation(callback=None):
            exported = 0
            errors: list[str] = []
            for number, asset in enumerate(assets, 1):
                if callback and (number == 1 or number % 100 == 0 or number == len(assets)):
                    callback(t("Exporting audio {0:,}/{1:,}: {2}", number, len(assets), asset.display_name))
                folder = destination / asset.category / asset.cue_sheet
                try:
                    if as_wav:
                        output = folder / f"{asset.safe_stem}.wav"
                        export_audio_wav(asset, output, cache_dir)
                    else:
                        output = folder / f"{asset.safe_stem}{asset.original_suffix}"
                        export_audio_original(asset, output)
                    exported += 1
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{asset.display_name}: {exc}")
            return exported, errors, destination

        worker = Worker(operation)
        worker.signals.progress.connect(self.audio_status.append)
        worker.signals.error.connect(lambda error: QMessageBox.critical(self, t("Audio export failed"), error))
        worker.signals.result.connect(self._audio_batch_exported)
        worker.signals.finished.connect(self._audio_export_finished)
        self.thread_pool.start(worker)

    def _audio_export_finished(self) -> None:
        self.export_audio_original_button.setEnabled(True)
        self.export_audio_wav_button.setEnabled(True)
        self.export_all_audio_button.setEnabled(True)

    def _audio_batch_exported(self, result) -> None:
        exported, errors, destination = result
        self.audio_status.append(t("Exported {0:,} audio files to {1}", exported, destination))
        for error in errors[:100]:
            self.audio_status.append(t("Error: ") + error)
        if len(errors) > 100:
            self.audio_status.append(t("…and {0:,} additional errors.", len(errors) - 100))
        if errors:
            QMessageBox.warning(
                self,
                t("Audio export completed with errors"),
                t("Exported {0:,} files; {1:,} failed. Review the Audio Browser report.", exported, len(errors)),
            )
        else:
            QMessageBox.information(self, t("Audio export complete"), t("Exported {0:,} audio files.", exported))

    # ------------------------------------------------------------------ Output
    def _build_output_tab(self) -> None:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        info = QLabel(
            t("The build output is a LayeredFS-compatible romfs folder. The original .3ds is never modified.")
        )
        info.setWordWrap(True)
        layout.addWidget(info)

        buttons = QHBoxLayout()
        self.apply_patch_button = QPushButton(t("Apply Spanish font + long-name patch"))
        self.open_mod_button = QPushButton(t("Open mod folder"))
        self.open_work_button = QPushButton(t("Open 3DS_WORK"))
        buttons.addWidget(self.apply_patch_button)
        buttons.addWidget(self.open_mod_button)
        buttons.addWidget(self.open_work_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)

        self.output_status = QTextEdit()
        self.output_status.setReadOnly(True)
        layout.addWidget(self.output_status, 1)

        self.apply_patch_button.clicked.connect(self.apply_patch)
        self.open_mod_button.clicked.connect(lambda: self.open_folder(self.config.mod_game_root))
        self.open_work_button.clicked.connect(lambda: self.open_folder(str(self.config.work_dir)))
        self.tabs.addTab(tab, t("Mod output"))

    def apply_patch(self) -> None:
        if not self._validate_ready(require_mod=True):
            return
        try:
            patch_result = apply_common_patch(self.config.romfs_dir, self.config.mod_romfs_dir)
            engine_changed = apply_engine_patches_to_mod(self.config.exefs_dir, self.config.mod_exefs_dir)
        except (PatchError, EnginePatchError) as exc:
            QMessageBox.critical(self, t("Patch failed"), str(exc))
            return
        self.output_status.append(patch_result.summary())
        if engine_changed:
            self.output_status.append(t("Backlog fix for long names applied to exefs/code.bin."))
        QMessageBox.information(self, t("Patch applied"), t("Spanish glyphs and the expanded name field are ready in the mod folder."))

    def open_folder(self, folder: str) -> None:
        if not folder:
            QMessageBox.warning(self, t("Folder missing"), t("Configure this folder on the Project tab first."))
            return
        path = Path(folder)
        path.mkdir(parents=True, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
