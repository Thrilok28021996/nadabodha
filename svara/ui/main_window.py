"""Svara's main window: record, import, dictate, transcribe, summarize."""

from __future__ import annotations

import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from PySide6.QtCore import QEventLoop, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressDialog,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from .. import capture, feedback, paths
from ..dictation import DictationController
from ..hotkey import CarbonHotkey
from ..logging_setup import AppLogger
from ..macos import accessibility_trusted, display_hotkey, open_accessibility_settings, request_accessibility
from ..partials import PartialStreamer
from ..notes import (
    Note,
    NoteError,
    append_dictation,
    create_import_note,
    create_meeting_note,
    delete_note,
    ensure_root,
    read_note,
    write_summary,
    write_transcript,
)
from ..paste import CLIPBOARD_ONLY, FAILED, NO_ACCESSIBILITY, PASTED, SECURE_INPUT, copy_to_clipboard, paste_at_cursor
from ..recorder import SAMPLE_RATE, Recorder, RecorderError, persist_recording
from ..settings import Settings
from ..summarizer import Summarizer
from ..system_audio import SystemAudioError, SystemAudioRecorder, mix_wavs
from ..transcriber import Segment, Transcriber, TranscriptionResult
from ..exports import build_srt, build_vtt
from .library_dialog import LibraryDialog
from .settings_dialog import SettingsDialog
from .theme import stylesheet as theme_stylesheet
from .banner import ERROR as BANNER_ERROR
from .banner import SUCCESS as BANNER_SUCCESS
from .banner import StatusBanner
from .native_pill import NativePill
from .toast import PasteToast
from ..watch import WatchFolder

AUDIO_FILTER = "Audio (*.wav *.mp3 *.m4a *.ogg *.flac *.aac *.aiff *.wma)"
AUDIO_SUFFIXES = {".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac", ".aiff", ".wma"}


def transcribe_options(origin: str, settings: Settings) -> dict:
    """Per-origin transcription flags.

    Dictation is a few seconds long and only ever pasted as plain text, so two
    fixed per-call costs can go: Whisper's language-detection pass (skipped by
    pinning the language) and timestamp-token decoding. Minutes-long recordings
    and imports keep timestamps because SRT/VTT export depends on them, and they
    keep auto-detection because they may not be English.

    Everything runs on the Apple GPU. Meeting audio used to stay on the CPU path
    for its beam search and VAD, but that path measured roughly 2-3x slower for
    95% of the same words, and much slower again on hour-long takes
    (``scripts/bench_models.py``). ``stt_backend=cpu`` restores it.
    """
    if origin != "dictation":
        return {"allow_gpu": True}
    options: dict = {"without_timestamps": True, "allow_gpu": True}
    language = (settings.dictation_language or "").strip()
    if language and language.lower() != "auto":
        options["language"] = language
    return options


class _TranscribeWorker(QThread):
    ready = Signal(object)
    failed = Signal(str)

    def __init__(
        self,
        transcriber: Transcriber,
        audio: Path,
        options: dict | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._transcriber = transcriber
        self._audio = audio
        self._options = dict(options or {})

    def run(self) -> None:  # noqa: D401 - Qt override
        try:
            self.ready.emit(self._transcriber.transcribe_result(self._audio, **self._options))
        except Exception as error:  # noqa: BLE001 - surfaced in the UI
            self.failed.emit(str(error))


class _PreloadWorker(QThread):
    """Load the speech model off the UI thread so the first take is fast."""

    done = Signal(str)

    def __init__(
        self,
        transcriber: Transcriber,
        allow_gpu: bool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._transcriber = transcriber
        self._allow_gpu = allow_gpu

    def run(self) -> None:  # noqa: D401 - Qt override
        try:
            # Only warm a model that is already on disk. Probing the cache can
            # import mlx, which is too slow for the Qt main thread.
            if not self._transcriber.is_cached(self._allow_gpu):
                self.done.emit("")
                return
            self._transcriber.preload(self._allow_gpu)
        except Exception as error:  # noqa: BLE001 - preloading is an optimisation
            self.done.emit(str(error))
            return
        self.done.emit("")


class _SummaryWorker(QThread):
    ready = Signal(str)
    failed = Signal(str)

    def __init__(self, summarizer: Summarizer, transcript: str, template: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._summarizer = summarizer
        self._transcript = transcript
        self._template = template

    def run(self) -> None:  # noqa: D401 - Qt override
        try:
            self.ready.emit(self._summarizer.summarize(self._transcript, self._template))
        except Exception as error:  # noqa: BLE001 - surfaced in the UI
            self.failed.emit(str(error))


class _ModelDownloadWorker(QThread):
    total = Signal(int)
    ok = Signal()
    failed = Signal(str)

    def __init__(
        self,
        transcriber: Transcriber,
        allow_gpu: bool | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._transcriber = transcriber
        self._allow_gpu = allow_gpu

    def run(self) -> None:  # noqa: D401 - Qt override
        try:
            size = self._transcriber.expected_bytes(self._allow_gpu)
            if size:
                self.total.emit(size)
            self._transcriber.download(self._allow_gpu)
            self.ok.emit()
        except Exception as error:  # noqa: BLE001 - surfaced in the UI
            self.failed.emit(str(error))


class MainWindow(QMainWindow):
    #: Carbon dispatches a registered hotkey itself, not through Qt, so the
    #: callback reaches the handler from outside the GUI thread. Dictation has
    #: always marshalled this through a queued connection; the recording hotkey
    #: did not, and touched widgets and a QTimer from wherever it arrived.
    recording_hotkey_pressed = Signal()

    def __init__(
        self,
        settings: Settings,
        settings_path: Path,
        logger: AppLogger,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.settings = settings
        self.settings_path = Path(settings_path)
        self.log = logger
        self.recorder = Recorder(input_device=settings.input_device)
        self.recorder.set_default_root(paths.staging_dir())
        self.system_recorder = SystemAudioRecorder()
        self._transcriber_instance: Transcriber | None = None
        self._transcriber_key: tuple[str, str, str] | None = None
        self._preload_worker: _PreloadWorker | None = None
        self._transcribe_worker: _TranscribeWorker | None = None
        self._summary_worker: _SummaryWorker | None = None
        self._model_worker: _ModelDownloadWorker | None = None
        self._mode: str | None = None  # 'record' while a manual recording is open
        self._busy = False
        self._recording_hotkey: CarbonHotkey | None = None
        self._toast: PasteToast | None = None
        self._banner: StatusBanner | None = None
        self._native_pill: NativePill | None = None
        self._pill_ready_logged = False
        self._pill_logged = False
        self._accessibility_prompted = False
        self._started_at = 0.0
        self._saved_transcript = ""
        self._saved_transcript_path: Path | None = None
        self._watch_queue: list[Path] = []
        self._segments: list[Segment] = []
        self._record_sources: list[str] = []
        self._capture_session: Path | None = None
        self._current_note: Note | None = None
        self._partial_logged = False
        self._dictation_audio: Path | None = None

        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._refresh_elapsed)

        self.setWindowTitle("Svara")
        self.resize(1120, 780)
        self.setMinimumSize(880, 620)
        self.setAcceptDrops(True)
        self.setStyleSheet(theme_stylesheet(settings.theme))
        self._build_ui()
        self._build_menu()

        self.dictation = DictationController(self.recorder, settings.dictation_hotkey, self)
        self.dictation.set_guard(lambda: not self._busy and self._mode is None)
        self.dictation.started.connect(self._on_dictation_started)
        self.dictation.finished.connect(self._on_dictation_finished)
        self.dictation.failed.connect(self._on_dictation_failed)
        self.dictation.listening_changed.connect(self._on_dictation_listening_changed)

        self.partials = PartialStreamer(SAMPLE_RATE, self)
        self.partials.text_changed.connect(self._on_partial_text)

        self.watch = WatchFolder(self)
        self.watch.file_ready.connect(self._on_watch_file)

        self.recording_hotkey_pressed.connect(
            self._on_recording_hotkey, Qt.ConnectionType.QueuedConnection
        )
        self._apply_settings()
        self._prepare_output_folder()
        self._set_idle_status("Ready")

        self._permission_timer = QTimer(self)
        self._permission_timer.setInterval(2000)
        self._permission_timer.timeout.connect(self._refresh_permissions)
        self._permission_timer.start()
        self._permission_untrusted = False
        self._refresh_permissions()

        self.log.info("ui", "Main window ready")
        # After the event loop starts, so the prompt has a parent window to sit on.
        QTimer.singleShot(400, self._recover_unfinished_capture)

    # ------------------------------------------------------------------ UI

    def _build_ui(self) -> None:
        central = QWidget(self)
        central.setObjectName("root")
        layout = QVBoxLayout(central)
        layout.setContentsMargins(22, 20, 22, 16)
        layout.setSpacing(14)

        header = QHBoxLayout()
        header.setSpacing(8)
        titles = QVBoxLayout()
        titles.setSpacing(1)
        title = QLabel("Svara")
        title.setObjectName("title")
        subtitle = QLabel("Private local dictation and transcription")
        subtitle.setObjectName("subtitle")
        titles.addWidget(title)
        titles.addWidget(subtitle)
        header.addLayout(titles)
        header.addStretch(1)
        self.logs_button = QPushButton("Logs")
        self.logs_button.setObjectName("subtle")
        self.logs_button.clicked.connect(self._open_logs)
        self.library_button = QPushButton("Library")
        self.library_button.setObjectName("ghost")
        self.library_button.clicked.connect(self._open_library)
        self.settings_button = QPushButton("Settings")
        self.settings_button.setObjectName("ghost")
        self.settings_button.clicked.connect(self._open_settings)
        header.addWidget(self.logs_button)
        header.addWidget(self.library_button)
        header.addWidget(self.settings_button)
        layout.addLayout(header)

        hero = QFrame()
        hero.setObjectName("card")
        hero_layout = QVBoxLayout(hero)
        hero_layout.setContentsMargins(18, 14, 18, 14)
        hero_layout.setSpacing(8)
        status_row = QHBoxLayout()
        status_row.setSpacing(10)
        self.status_dot = QLabel()
        self.status_dot.setObjectName("statusDot")
        self.status_dot.setProperty("state", "idle")
        self.status_dot.setFixedSize(10, 10)
        self.status_label = QLabel("Ready")
        self.status_label.setObjectName("status")
        self.status_label.setWordWrap(True)
        self.elapsed_label = QLabel("00:00")
        self.elapsed_label.setObjectName("elapsed")
        status_row.addWidget(self.status_dot)
        status_row.addWidget(self.status_label, 1)
        status_row.addWidget(self.elapsed_label)
        hero_layout.addLayout(status_row)
        self.hint_label = QLabel("")
        self.hint_label.setObjectName("hint")
        self.hint_label.setWordWrap(True)
        hero_layout.addWidget(self.hint_label)

        self.permission_row = QWidget()
        permission_layout = QHBoxLayout(self.permission_row)
        permission_layout.setContentsMargins(0, 0, 0, 0)
        permission_layout.setSpacing(10)
        self.permission_label = QLabel("Paste needs Accessibility permission for Svara.")
        self.permission_label.setObjectName("hint")
        self.permission_button = QPushButton("Enable…")
        self.permission_button.setObjectName("ghost")
        self.permission_button.clicked.connect(self._enable_accessibility)
        permission_layout.addWidget(self.permission_label, 1)
        permission_layout.addWidget(self.permission_button)
        self.permission_row.setVisible(False)
        hero_layout.addWidget(self.permission_row)

        layout.addWidget(hero)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.record_button = QPushButton("Start recording")
        self.record_button.setObjectName("primary")
        self.record_button.setMinimumWidth(160)
        self.record_button.clicked.connect(self._on_record_clicked)
        self.import_button = QPushButton("Import audio")
        self.import_button.setObjectName("ghost")
        self.import_button.clicked.connect(self._on_import)
        self.dictate_button = QPushButton("Dictate")
        self.dictate_button.setObjectName("ghost")
        self.dictate_button.clicked.connect(self.dictation_toggle)
        self.summarize_button = QPushButton("Summarize")
        self.summarize_button.setObjectName("ghost")
        self.summarize_button.clicked.connect(self._on_summarize)
        self.copy_button = QPushButton("Copy")
        self.copy_button.setObjectName("subtle")
        self.copy_button.clicked.connect(self._on_copy)
        self.save_button = QPushButton("Save")
        self.save_button.setObjectName("subtle")
        self.save_button.clicked.connect(self._on_save)
        actions.addWidget(self.record_button)
        actions.addWidget(self.import_button)
        actions.addWidget(self.dictate_button)
        actions.addStretch(1)
        actions.addWidget(self.summarize_button)
        actions.addWidget(self.copy_button)
        actions.addWidget(self.save_button)
        layout.addLayout(actions)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setHandleWidth(12)
        splitter.setChildrenCollapsible(False)

        transcript_panel = QFrame()
        transcript_panel.setObjectName("card")
        transcript_layout = QVBoxLayout(transcript_panel)
        transcript_layout.setContentsMargins(16, 14, 16, 14)
        transcript_layout.setSpacing(8)
        transcript_head = QHBoxLayout()
        transcript_title = QLabel("TRANSCRIPT")
        transcript_title.setObjectName("sectionTitle")
        self.transcript_meta = QLabel("0 words")
        self.transcript_meta.setObjectName("meta")
        transcript_head.addWidget(transcript_title)
        transcript_head.addStretch(1)
        transcript_head.addWidget(self.transcript_meta)
        self.transcript = QPlainTextEdit()
        self.transcript.setObjectName("transcript")
        self.transcript.setPlaceholderText("Your transcript will appear here…")
        self.transcript.textChanged.connect(self._update_word_count)
        transcript_layout.addLayout(transcript_head)
        transcript_layout.addWidget(self.transcript, 1)

        summary_panel = QFrame()
        summary_panel.setObjectName("card")
        summary_layout = QVBoxLayout(summary_panel)
        summary_layout.setContentsMargins(16, 14, 16, 14)
        summary_layout.setSpacing(8)
        summary_head = QHBoxLayout()
        summary_title = QLabel("SUMMARY")
        summary_title.setObjectName("sectionTitle")
        summary_hint = QLabel("Markdown")
        summary_hint.setObjectName("meta")
        summary_head.addWidget(summary_title)
        summary_head.addStretch(1)
        summary_head.addWidget(summary_hint)
        self.summary = QPlainTextEdit()
        self.summary.setObjectName("summary")
        self.summary.setReadOnly(True)
        self.summary.setPlaceholderText("A Markdown summary will appear here…")
        summary_layout.addLayout(summary_head)
        summary_layout.addWidget(self.summary, 1)

        splitter.addWidget(transcript_panel)
        splitter.addWidget(summary_panel)
        splitter.setSizes([600, 420])
        layout.addWidget(splitter, 1)

        self.setCentralWidget(central)
        self.statusBar().showMessage(str(paths.user_data_dir()))

    def _build_menu(self) -> None:
        bar = self.menuBar()
        file_menu = bar.addMenu("File")
        settings_action = QAction("Settings…", self)
        settings_action.setShortcut(QKeySequence("Ctrl+,"))
        settings_action.triggered.connect(self._open_settings)
        file_menu.addAction(settings_action)
        library_action = QAction("Library…", self)
        library_action.setShortcut(QKeySequence("Ctrl+L"))
        library_action.triggered.connect(self._open_library)
        file_menu.addAction(library_action)
        file_menu.addSeparator()
        import_action = QAction("Import Audio…", self)
        import_action.setShortcut(QKeySequence("Ctrl+O"))
        import_action.triggered.connect(self._on_import)
        file_menu.addAction(import_action)
        record_action = QAction("Start/Stop Recording", self)
        record_action.setShortcut(QKeySequence("Ctrl+R"))
        record_action.triggered.connect(self._on_record_clicked)
        file_menu.addAction(record_action)
        file_menu.addSeparator()
        save_action = QAction("Save Transcript…", self)
        save_action.setShortcut(QKeySequence("Ctrl+S"))
        save_action.triggered.connect(self._on_save)
        file_menu.addAction(save_action)
        copy_action = QAction("Copy Transcript", self)
        copy_action.setShortcut(QKeySequence("Ctrl+Shift+C"))
        copy_action.triggered.connect(self._on_copy)
        file_menu.addAction(copy_action)
        summarize_action = QAction("Summarize", self)
        summarize_action.setShortcut(QKeySequence("Ctrl+Return"))
        summarize_action.triggered.connect(self._on_summarize)
        file_menu.addAction(summarize_action)
        file_menu.addSeparator()
        export_srt = QAction("Export SRT…", self)
        export_srt.triggered.connect(lambda: self._export_timed("srt"))
        file_menu.addAction(export_srt)
        export_vtt = QAction("Export VTT…", self)
        export_vtt.triggered.connect(lambda: self._export_timed("vtt"))
        file_menu.addAction(export_vtt)
        self.export_srt_action = export_srt
        self.export_vtt_action = export_vtt
        file_menu.addSeparator()
        quit_action = QAction("Quit Svara", self)
        quit_action.setShortcut(QKeySequence("Ctrl+Q"))
        quit_action.triggered.connect(self.close)
        file_menu.addAction(quit_action)

        help_menu = bar.addMenu("Help")
        logs_action = QAction("Open Log Folder", self)
        logs_action.triggered.connect(self._open_logs)
        help_menu.addAction(logs_action)

    # --------------------------------------------------------- settings/app

    def _apply_settings(self) -> None:
        previous_key = self._transcriber_key
        self.recorder.set_input_device(self.settings.input_device)
        self.watch.set_folder(self.settings.watch_folder)
        self.dictation.apply(self.settings.dictation_hotkey, self.settings.dictation_enabled)
        self._apply_recording_hotkey()
        self._update_hint()
        self._update_buttons()
        if previous_key is not None and previous_key != self._transcriber_key and self.settings.preload_model:
            # The model or engine changed, so the old instance is no longer the
            # one dictation will use: warm the new one instead of leaving the
            # first take after a settings change to pay the load.
            self.preload_speech_model()

    def _apply_recording_hotkey(self) -> None:
        if self._recording_hotkey is not None:
            self._recording_hotkey.stop()
            self._recording_hotkey = None
        hotkey = (self.settings.recording_hotkey or "").strip()
        if not hotkey:
            return
        try:
            handle = CarbonHotkey(hotkey, self.recording_hotkey_pressed.emit)
            handle.start()
        except Exception as error:  # noqa: BLE001 - reported in the log
            self.log.warn("hotkey", f"Recording hotkey unavailable: {error}", {"hotkey": hotkey})
            return
        self._recording_hotkey = handle
        self.log.info("hotkey", "Recording hotkey registered", {"hotkey": hotkey})

    def _on_recording_hotkey(self) -> None:
        # Logged first, on purpose: "the key did nothing" has three very
        # different causes -- Carbon never delivered it, it was ignored, or the
        # recorder refused -- and only this record separates the first from the
        # other two.
        self.log.info("hotkey", "Recording hotkey pressed")
        if self.dictation.dictating:
            self.log.info("hotkey", "Recording hotkey ignored while dictating")
            return
        if self._busy:
            self.log.info("hotkey", "Recording hotkey ignored while busy")
            return
        if self._mode == "record":
            self._stop_recording()
        else:
            self._start_recording()

    def _update_hint(self) -> None:
        lines: list[str] = []
        if self.settings.recording_hotkey:
            recording = display_hotkey(self.settings.recording_hotkey)
            lines.append(f"Press {recording} to start or stop recording.")
        if not self.settings.dictation_enabled:
            lines.append("Global dictation is disabled in Settings.")
        else:
            hotkey = display_hotkey(self.settings.dictation_hotkey)
            suffix = "the text is pasted at the cursor." if self.settings.dictation_paste_enabled else ""
            lines.append(f"Press {hotkey} anywhere to dictate; press it again to finish. {suffix}".rstrip())
        self.hint_label.setText("\n".join(lines))

    def _open_settings(self) -> None:
        dialog = SettingsDialog(self.settings, self)
        if dialog.exec() == SettingsDialog.DialogCode.Accepted:
            self.settings = dialog.result_settings()
            try:
                self.settings.save(self.settings_path)
            except OSError as error:
                self.log.error("settings", "Could not save settings", error)
                QMessageBox.critical(self, "Settings", f"Could not save settings: {error}")
                return
            self.log.info("settings", "Settings saved", {"model": self.settings.model_repo})
            self._apply_settings()
            self._prepare_output_folder()
            sheet = theme_stylesheet(self.settings.theme)
            self.setStyleSheet(sheet)
            application = QApplication.instance()
            if application is not None:
                application.setStyleSheet(sheet)
            from .theme import apply_native_appearance

            apply_native_appearance(self.settings.theme)

    def _open_library(self) -> None:
        dialog = LibraryDialog(self._output_root(), self)
        dialog.open_note.connect(self._load_transcript_file)
        dialog.transcribe_requested.connect(self._retranscribe_note)
        dialog.summarize_requested.connect(self._summarize_transcript_file)
        dialog.delete_requested.connect(self._delete_note)
        dialog.exec()

    def _load_transcript_file(self, path: str) -> None:
        try:
            note = read_note(Path(path))
        except NoteError as error:
            self.log.error("library", "Could not read the note", error)
            QMessageBox.warning(self, "Library", f"Could not read {Path(path).name}: {error}")
            return
        self._current_note = note
        self._segments = []
        self.transcript.setPlainText(note.transcript)
        self.summary.setPlainText(note.summary)
        self._saved_transcript = note.transcript
        self._saved_transcript_path = note.path
        self._update_buttons()
        self._set_idle_status(f"Loaded {note.title or note.name}", kind="success")

    def _retranscribe_note(self, path: str) -> None:
        if self._busy:
            return
        try:
            note = read_note(Path(path))
        except NoteError as error:
            QMessageBox.warning(self, "Re-transcribe", str(error))
            return
        if note.audio is None:
            QMessageBox.information(self, "Re-transcribe", "This note has no audio to re-transcribe.")
            return
        self._current_note = note
        self._segments = []
        self.transcript.clear()
        self.summary.clear()
        self._set_idle_status(f"Re-transcribing {note.name}…", kind="busy")
        self._transcribe(note.audio, origin="transcription")

    def _delete_note(self, path: str) -> None:
        try:
            note = read_note(Path(path))
        except NoteError as error:
            QMessageBox.warning(self, "Delete", str(error))
            return
        extra = " and its audio" if note.audio else ""
        answer = QMessageBox.question(
            self,
            "Delete note",
            f"Delete “{note.title or note.name}”{extra}?\n\nThis cannot be undone.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            delete_note(note)
        except NoteError as error:
            QMessageBox.warning(self, "Delete", str(error))
            return
        if self._current_note is not None and self._current_note.path == note.path:
            self._current_note = None
            self._saved_transcript_path = None
            self._saved_transcript = ""
            self.transcript.clear()
            self.summary.clear()
        self.log.info("library", "Note deleted", {"path": str(note.path)})
        self._set_idle_status(f"Deleted {note.title or note.name}", kind="success")

    def _summarize_transcript_file(self, path: str) -> None:
        if self._busy:
            return
        self._load_transcript_file(path)
        if self.transcript.toPlainText().strip():
            self._start_summary(auto=False)

    def _enable_accessibility(self) -> None:
        request_accessibility()
        open_accessibility_settings()
        self._set_idle_status("Enable Svara in the Accessibility list; this banner disappears when it is on.")

    def _refresh_permissions(self) -> None:
        row = getattr(self, "permission_row", None)
        if row is None:
            return
        trusted = accessibility_trusted()
        wanted = self.settings.dictation_enabled and self.settings.dictation_paste_enabled
        row.setVisible(bool(wanted and not trusted))
        if trusted and self._permission_untrusted:
            self.log.info("permissions", "Accessibility granted")
            self._set_idle_status("Accessibility granted — dictation now pastes at the cursor.", kind="success")
        self._permission_untrusted = not trusted

    def _open_logs(self) -> None:
        log_path = self.log.path
        try:
            if sys.platform == "darwin":
                subprocess.run(["open", "-R", str(log_path)], check=False, timeout=5)
            elif sys.platform.startswith("win"):
                subprocess.run(["explorer", "/select,", str(log_path)], check=False, timeout=5)
            else:
                subprocess.run(["xdg-open", str(log_path.parent)], check=False, timeout=5)
        except (OSError, subprocess.SubprocessError) as error:
            self.log.error("ui", "Could not open the log folder", error)

    # ------------------------------------------------------------- recording

    def _on_record_clicked(self) -> None:
        if self._mode == "record":
            self._stop_recording()
        else:
            self._start_recording()

    def _start_recording(self) -> None:
        if (
            self._busy
            or self._mode
            or self.dictation.dictating
            or self.recorder.is_recording
            or self.system_recorder.recording
        ):
            self.log.info(
                "recorder",
                "Recording not started",
                {
                    "busy": self._busy,
                    "mode": self._mode,
                    "dictating": self.dictation.dictating,
                    "mic_recording": self.recorder.is_recording,
                    "system_recording": self.system_recorder.recording,
                },
            )
            return
        source = self.settings.audio_source if self.settings.audio_source in {"microphone", "system", "both"} else "microphone"
        started: list[str] = []
        session: Path | None = None
        started_at = datetime.now(timezone.utc)
        try:
            # One session directory for the whole take, so a crash leaves both
            # tracks together and recovery can find them.
            session = capture.new_session(paths.staging_dir())
            if source in {"microphone", "both"}:
                self.recorder.start(directory=session)
                started.append("microphone")
            if source in {"system", "both"}:
                self.system_recorder.start(directory=session)
                started.append("system")
        except (RecorderError, SystemAudioError, OSError) as error:
            self.log.error("recorder", "Could not start recording", error)
            if "microphone" in started:
                self.recorder.cancel()
            if "system" in started:
                try:
                    self.system_recorder.stop()
                except SystemAudioError:
                    pass
                self.system_recorder.cleanup()
            if session is not None:
                capture.discard(session)
            self._set_idle_status(str(error), kind="error")
            QMessageBox.warning(self, "Recording", str(error))
            return
        except Exception as error:  # noqa: BLE001 - see below
            # Anything unexpected here used to escape into the Carbon callback,
            # which swallows it: the microphone stayed open, _mode stayed None,
            # and every later press was refused with no explanation.
            import traceback

            self.log.error(
                "recorder",
                "Recording could not start",
                {"type": type(error).__name__, "message": str(error), "traceback": traceback.format_exc()},
            )
            if "microphone" in started:
                self.recorder.cancel()
            if "system" in started:
                try:
                    self.system_recorder.stop()
                except SystemAudioError:
                    pass
                self.system_recorder.cleanup()
            if session is not None:
                capture.discard(session)
            self._set_idle_status(f"Recording could not start: {error}", kind="error")
            return
        self._capture_session = session
        try:
            capture.write_meta(
                session,
                started_at=started_at,
                sample_rate=SAMPLE_RATE,
                sources=started,
                first_sample_times={
                    "microphone": self.recorder.first_sample_time,
                    "system": self.system_recorder.first_sample_time,
                },
            )
        except OSError:
            pass
        self._record_sources = started
        self._mode = "record"
        self._started_at = time.monotonic()
        self._timer.start()
        self.record_button.setText("Stop recording")
        self.record_button.setObjectName("danger")
        self._restyle(self.record_button)
        detail = {"source": source}
        self._set_idle_status("Recording…", kind="recording")
        self._update_buttons()
        self.log.info("recorder", "Recording started", detail)

    def _stop_recording(self) -> None:
        self._mode = None
        self._timer.stop()
        self._reset_record_button()
        mic_path = None
        system_path = None
        problems: list[str] = []
        if "microphone" in getattr(self, "_record_sources", []):
            try:
                mic_path = self.recorder.stop()
            except RecorderError as error:
                problems.append(str(error))
        if "system" in getattr(self, "_record_sources", []):
            try:
                system_path = self.system_recorder.stop()
            except SystemAudioError as error:
                problems.append(str(error))
        self._record_sources = []
        if not mic_path and not system_path:
            message = problems[0] if problems else "The recording produced no audio."
            self.log.error("recorder", "Recording failed", message)
            self._set_idle_status(message, kind="error")
            QMessageBox.warning(self, "Recording", message)
            return
        if problems:
            self.log.warn("recorder", "Part of the recording failed", {"problems": problems})
        session = self._capture_session
        try:
            if mic_path and system_path:
                offsets = capture.audio_offsets(
                    [self.recorder.first_sample_time, self.system_recorder.first_sample_time],
                    sample_rate=SAMPLE_RATE,
                )
                target = (session or mic_path.parent) / "mixed.wav"
                recorded = mix_wavs([mic_path, system_path], target, offsets=offsets)
                self.log.info(
                    "recorder",
                    "Aligned and mixed microphone with system audio",
                    {
                        "offsets_samples": offsets,
                        "offset_ms": [round(value * 1000 / SAMPLE_RATE, 1) for value in offsets],
                    },
                )
            else:
                recorded = mic_path or system_path
            assert recorded is not None
        except (SystemAudioError, OSError, EOFError) as error:
            self.log.error("recorder", "Could not combine microphone and system audio", error)
            self._set_idle_status(f"Could not combine audio: {error}", kind="error")
            QMessageBox.warning(self, "Recording", f"Could not combine audio: {error}")
            return
        self._handle_completed_recording(recorded, origin="transcription")

    def _output_root(self) -> Path:
        configured = (self.settings.output_dir or "").strip()
        return Path(configured).expanduser() if configured else paths.user_data_dir() / "output"

    def _recover_unfinished_capture(self) -> None:
        """Offer to finish a take that a crash interrupted.

        Capture is streamed to a staging session, so whatever was recorded before
        the app died is still on disk. The newest session is offered here; the
        rest are left for the next launch rather than queued silently.
        """
        try:
            takes = capture.find_unfinished(paths.staging_dir())
        except OSError as error:
            self.log.warn("recorder", "Could not scan for unfinished recordings", str(error))
            return
        if not takes:
            return
        take = takes[-1]
        when = take.started_at.strftime("%Y-%m-%d %H:%M") if take.started_at else "an earlier session"
        answer = QMessageBox.question(
            self,
            "Unfinished recording",
            f"Svara was recording when it last stopped at {when}.\n\nTranscribe the audio it captured?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.log.info("recorder", "Recovery declined", {"session": str(take.session)})
            return
        try:
            audio = capture.recover_audio(take, sample_rate=SAMPLE_RATE)
        except (OSError, ValueError, SystemAudioError) as error:
            self.log.error("recorder", "Could not recover the unfinished recording", error)
            self._set_idle_status(f"Could not recover the unfinished recording: {error}", kind="error")
            return
        self.log.info(
            "recorder",
            "Recovered unfinished recording",
            {"session": str(take.session), "audio": str(audio)},
        )
        self._handle_completed_recording(audio, origin="transcription")
        capture.mark_finished(take.session)
        capture.discard(take.session)

    def _prepare_output_folder(self) -> None:
        try:
            root = ensure_root(self._output_root())
        except NoteError as error:
            self.log.warn("output", str(error))
            self._set_idle_status(str(error))
            return
        self.log.info("output", "Output folder ready", {"path": str(root)})

    def _handle_completed_recording(self, recorded: Path, origin: str) -> None:
        if origin == "dictation":
            # Dictation keeps no audio: the take is transcribed straight from its
            # staging session, which is discarded once the text has landed.
            self._dictation_audio = Path(recorded)
            self._transcribe(Path(recorded), origin=origin)
            return
        try:
            note = create_meeting_note(
                self._output_root(), datetime.now(timezone.utc), audio_source=recorded
            )
            self._current_note = note
            self.log.info("output", "Note created", {"path": str(note.path), "origin": origin})
            self._set_idle_status(f"Recording saved to {note.path.parent}")
        except (NoteError, OSError) as error:
            self.log.warn("output", f"Output folder unavailable: {error}")
            try:
                saved = persist_recording(recorded, paths.recordings_dir())
            except (RecorderError, OSError) as fallback_error:
                self.log.error("recorder", f"Recording could not be saved: {recorded}", fallback_error)
                message = f"Recording could not be saved: {fallback_error}"
                self._set_idle_status(message)
                QMessageBox.warning(self, "Recording", message)
                return
            self.log.info("recorder", "Recording saved to app storage", {"path": str(saved)})
            self._set_idle_status(f"Output folder unavailable — saved to {saved}")
            self._release_capture(recorded)
            self._transcribe(saved, origin=origin)
            return
        self._release_capture(recorded)
        assert note.audio is not None
        self._transcribe(note.audio, origin=origin)

    def _release_capture(self, recorded: Path) -> None:
        self.recorder.cleanup_after_persist(recorded)
        self.system_recorder.cleanup()
        session, self._capture_session = self._capture_session, None
        if session is None:
            parent = Path(recorded).parent
            session = parent if parent.name.startswith(capture.SESSION_PREFIX) else None
        if session is not None and session.exists():
            # The window owns the session (it is shared by both recorders), so
            # releasing it here covers the case the recorder itself never ran.
            capture.mark_finished(session)
            capture.discard(session)

    def _reset_record_button(self) -> None:
        self.record_button.setText("Start recording")
        self.record_button.setObjectName("primary")
        self._restyle(self.record_button)
        self.elapsed_label.setText("00:00")

    @staticmethod
    def _restyle(widget: QWidget) -> None:
        widget.style().unpolish(widget)
        widget.style().polish(widget)

    def _refresh_elapsed(self) -> None:
        if self._started_at is None:
            return
        elapsed = int(time.monotonic() - self._started_at)
        self.elapsed_label.setText(f"{elapsed // 60:02d}:{elapsed % 60:02d}")
        limit = self.settings.max_recording_minutes * 60
        if self._mode == "record" and limit and elapsed >= limit:
            self.log.info("recorder", "Maximum recording length reached", {"minutes": self.settings.max_recording_minutes})
            self._stop_recording()

    # ------------------------------------------------------------ dictation

    def dictation_toggle(self) -> None:
        if self._busy or self._mode:
            return
        self.dictation.toggle()

    def _on_dictation_started(self) -> None:
        self._started_at = time.monotonic()
        self._timer.start()
        self.dictate_button.setText("Stop dictation")
        self._partial_logged = False
        if self.settings.dictation_partials:
            self.partials.start(
                self._transcriber(), self.recorder, transcribe_options("dictation", self.settings)
            )
        self.log.info("dictation", "Dictation started", {"partials": self.partials.running})
        self._set_idle_status("Dictating…", kind="recording")
        self._update_buttons()

    def _on_dictation_finished(self, recorded: str) -> None:
        # Stop the preview first: its decode holds the one MLX thread, and the
        # final pass must not queue behind a stale one.
        self.partials.stop()
        self.log.info("dictation", "Dictation finished", {"recording": recorded})
        self.dictate_button.setText("Dictate")
        self._timer.stop()
        self.elapsed_label.setText("00:00")
        self._update_buttons()
        self._banner_message("Transcribing…")
        self._handle_completed_recording(Path(recorded), origin="dictation")

    def _on_dictation_failed(self, message: str) -> None:
        self.partials.stop()
        self.dictate_button.setText("Dictate")
        self._timer.stop()
        self.elapsed_label.setText("00:00")
        self.log.error("dictation", message)
        self._set_idle_status(message, kind="error")
        self._update_buttons()

    def _on_dictation_listening_changed(self, listening: bool, message: str) -> None:
        if listening:
            self.log.info("dictation", "Global hotkey registered", {"hotkey": self.settings.dictation_hotkey})
            return
        if message:
            self.log.warn("dictation", message)
            self.hint_label.setText(f"{message} Use the Dictate button instead.")

    def _insert_dictation(self, text: str) -> None:
        text = text.strip()
        if not text:
            self._banner_message("No speech detected", BANNER_ERROR, 4000)
            self._set_idle_status(self._empty_dictation_message(), kind="error")
            return
        try:
            log_path = append_dictation(self._output_root(), datetime.now(timezone.utc), text)
            log_text = log_path.read_text(encoding="utf-8")
            self.transcript.setPlainText(log_text)
            self._saved_transcript = log_text
            self._saved_transcript_path = log_path
            self.log.info("dictation", "Appended to the daily log", {"path": str(log_path)})
        except (NoteError, OSError) as error:
            # The paste still matters even when the log cannot be written: the
            # text is on its way to another app either way.
            self.log.warn("output", "Could not append to the dictation log", str(error))
            self._set_idle_status(f"Dictated text not logged: {error}", kind="error")
        self._update_buttons()
        if not self.settings.dictation_paste_enabled:
            self._dictation_feedback(text, copied=False)
            self._banner_message("Added to the transcript", BANNER_SUCCESS, 2000)
            self._set_idle_status("Dictated text added to the transcript.")
            return
        if self.isActiveWindow():
            self.log.info("dictation", "Svara is focused; appended in-app", {"chars": len(text)})
            try:
                copy_to_clipboard(text)
                self._dictation_feedback(text, copied=True)
                self._banner_message("Added and copied — press ⌘V", BANNER_SUCCESS, 2500)
                self._set_idle_status("Dictated text added to the transcript and copied to the clipboard.")
            except (OSError, subprocess.SubprocessError) as error:
                self.log.warn("dictation", "Could not copy dictated text", str(error))
                self._banner_message("Added to the transcript", BANNER_SUCCESS, 2000)
                self._set_idle_status("Dictated text added to the transcript.")
            return
        result = paste_at_cursor(text)
        self.log.info("dictation", "Paste result", {"result": result, "chars": len(text)})
        if result == PASTED:
            self._dictation_feedback(text, copied=False)
            self._banner_message("Pasted", BANNER_SUCCESS, 1400)
            self._set_idle_status("Dictated and pasted at the cursor.", kind="success")
            return
        if result == SECURE_INPUT:
            self._banner_message("Copied — secure input blocked the paste", BANNER_SUCCESS, 3200)
            self._set_idle_status("Secure input is active — dictated text was copied to the clipboard.")
        elif result == NO_ACCESSIBILITY:
            self._banner_message("Copied — grant Accessibility to paste automatically", BANNER_SUCCESS, 4000)
            self._set_idle_status(
                "Dictated text was copied to the clipboard. Grant Accessibility to Svara to paste automatically."
            )
        elif result == CLIPBOARD_ONLY:
            self._banner_message("Copied — press ⌘V", BANNER_SUCCESS, 3200)
            self._set_idle_status("Dictated text was copied to the clipboard; paste it with Cmd+V.")
        else:
            self._banner_message("Could not copy the text", BANNER_ERROR, 4000)
        self._dictation_feedback(text, copied=(result != FAILED), failed=(result == FAILED))
        self._show_paste_toast(text, result)

    def _on_partial_text(self, text: str) -> None:
        """Live preview while speaking. Pill only: nothing is typed yet."""
        if not self.dictation.dictating:
            return
        if not self._partial_logged:
            # One record per take: the difference between "previews are off",
            # "no decode finished" and "the pill is not visible" is otherwise
            # impossible to tell from outside.
            self._partial_logged = True
            self.log.info("dictation", "First preview shown", {"chars": len(text)})
        self._banner_message(f"Listening… {text}", timeout_ms=0)

    def _write_note_transcript(self, text: str) -> Path | None:
        note = self._current_note
        if note is None:
            return None
        note = write_transcript(note, text, model=self._transcriber().active_repo)
        self._current_note = note
        self._saved_transcript = text
        self._saved_transcript_path = note.path
        self.log.info("output", "Transcript written to note", {"path": str(note.path)})
        return note.path

    def _discard_dictation_take(self) -> None:
        audio, self._dictation_audio = self._dictation_audio, None
        if audio is None:
            return
        session = Path(audio).parent
        if session.name.startswith(capture.SESSION_PREFIX):
            capture.discard(session)
            self.log.info("dictation", "Discarded the dictation audio", {"session": str(session)})
            return
        try:
            Path(audio).unlink(missing_ok=True)
        except OSError:
            pass

    def _empty_dictation_message(self) -> str:
        if self.recorder.last_rms < 0.001:
            return (
                "No audio reached Svara — check the microphone: System Settings → Privacy & Security → "
                "Microphone, and pick an input device in Sound."
            )
        return "No speech was detected in the recording."

    def _banner_message(self, text: str, kind: str = "busy", timeout_ms: int = 0) -> None:
        if self._native_pill is None:
            # Native NSPanel: the only window class macOS lets sit over another
            # app's fullscreen Space. Built lazily so headless runs never touch it.
            self._native_pill = NativePill()
            if not self._native_pill.available:
                self.log.warn("banner", "Native pill unavailable; falling back to a Qt window")
            elif not self._pill_ready_logged:
                self._pill_ready_logged = True
                self.log.info("banner", "Native pill built", self._native_pill.diagnostics())
        if self._native_pill.available:
            self._native_pill.show_message(text, kind, timeout_ms)
            if not self._pill_logged:
                # Logged after the first show, so the record carries visible and
                # on_active_space as they are on screen -- the two fields that
                # actually say whether the pill can be seen.
                self._pill_logged = True
                self.log.info("banner", "Native pill shown", self._native_pill.diagnostics())
            return
        if self._banner is None:
            self._banner = StatusBanner()
        self._banner.show_message(text, kind, timeout_ms)

    def _dictation_feedback(self, text: str, *, copied: bool, failed: bool = False) -> None:
        if self.settings.dictation_chime:
            feedback.play_chime("error" if failed else "ready")
        if copied and not failed and self.settings.dictation_notification:
            sent = feedback.notify("Dictation ready — press ⌘V", feedback.preview(text))
            self.log.info("dictation", "Notification sent", {"ok": sent})

    def _show_paste_toast(self, text: str, result: str) -> None:
        messages = {
            NO_ACCESSIBILITY: (
                "Automatic paste is blocked because Svara lacks Accessibility permission. "
                "The text is on the clipboard — press ⌘V to paste it."
            ),
            SECURE_INPUT: (
                "Secure input is active (a password field has focus), so Svara did not paste. "
                "The text is on the clipboard — press ⌘V to paste it."
            ),
            CLIPBOARD_ONLY: (
                "Svara could not paste automatically. The text is on the clipboard — press ⌘V to paste it."
            ),
            FAILED: "The text could not be copied to the clipboard. It is in the transcript window.",
        }
        message = messages.get(result, "Dictation is ready. Press ⌘V to paste it.")
        if result == NO_ACCESSIBILITY and not self._accessibility_prompted:
            self._accessibility_prompted = True
            request_accessibility()
            self.log.info("dictation", "Requested Accessibility permission")
        if self._toast is not None:
            self._toast.close()
            self._toast = None
        self._toast = PasteToast(
            text,
            message,
            show_accessibility_button=(result == NO_ACCESSIBILITY),
            on_open_accessibility=open_accessibility_settings,
            on_copy=lambda: self._copy_dictation_again(text),
        )
        self._toast.show_near_cursor()
        self.log.info("dictation", "Paste toast shown", {"result": result})

    def _copy_dictation_again(self, text: str) -> None:
        try:
            copy_to_clipboard(text)
        except (OSError, subprocess.SubprocessError) as error:
            self.log.error("dictation", "Could not copy dictated text", error)
            if self._toast is not None:
                self._toast.set_message("Copy failed. Select the text in the transcript window instead.")
            return
        if self._toast is not None:
            self._toast.set_message("Copied to the clipboard — press ⌘V to paste.")

    # ---------------------------------------------------------- transcription

    def _transcriber(self) -> Transcriber:
        # Rebuild only when the model or its cache actually changed. Dropping
        # the instance unconditionally cost a full model reload (seconds, plus
        # 1.6 GB of re-allocation) every time Settings was saved, even for an
        # unrelated change such as the theme.
        key = (self.settings.model_repo, self.settings.stt_cache_dir, self.settings.stt_backend)
        if self._transcriber_instance is None or self._transcriber_key != key:
            self._transcriber_instance = Transcriber(
                model_repo=self.settings.model_repo,
                cache_dir=self.settings.stt_cache_dir,
                backend=self.settings.stt_backend,
            )
            self._transcriber_key = key
        return self._transcriber_instance

    def preload_speech_model(self) -> None:
        """Warm the model in the background so the first dictation is fast.

        Called by ``python3 -m svara`` after the window is shown. It is not
        started from the constructor so the headless self-test never loads a
        1.6 GB model while merely asserting that the window builds.
        """
        if not self.settings.preload_model or self._preload_worker is not None:
            return
        worker = _PreloadWorker(self._transcriber(), True, self)
        worker.done.connect(self._on_preload_done)
        worker.finished.connect(worker.deleteLater)
        self._preload_worker = worker
        self.log.info("transcription", "Preloading speech model")
        worker.start()

    def _on_preload_done(self, error: str) -> None:
        self._preload_worker = None
        if error:
            # Preloading is an optimisation; a failure here is not a failure of
            # transcription, which loads the model on demand instead.
            self.log.warn("transcription", "Speech model preload failed", error)
            return
        self.log.info("transcription", "Speech model preloaded")

    def _ensure_model_ready(self, origin: str) -> bool:
        transcriber = self._transcriber()
        # Dictation may use the GPU model while recordings use the CPU one, so
        # the preflight has to ask about the model this operation will load.
        allow_gpu = transcribe_options(origin, self.settings).get("allow_gpu")
        use_mlx, repo, _filename = transcriber.plan(allow_gpu)
        if transcriber.is_cached(allow_gpu):
            return True
        engine = "Apple GPU" if use_mlx else "CPU"
        answer = QMessageBox.question(
            self,
            "Speech model",
            (
                f"The speech model for {engine} transcription ({repo}) is not downloaded yet.\n\n"
                "Download it now? It is about 1.6 GB and only needed once."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self._set_idle_status("Transcription cancelled: the speech model is not downloaded.")
            return False
        return self._download_model(transcriber, allow_gpu)

    def _download_model(self, transcriber: Transcriber, allow_gpu: bool | None = None) -> bool:
        dialog = QProgressDialog("Preparing download…", None, 0, 100, self)
        dialog.setWindowTitle("Downloading speech model")
        dialog.setWindowModality(Qt.WindowModality.WindowModal)
        dialog.setMinimumDuration(0)
        dialog.setAutoClose(False)
        dialog.setAutoReset(False)
        dialog.setCancelButton(None)

        expected = {"bytes": 0}
        success = {"value": False}
        worker = _ModelDownloadWorker(transcriber, allow_gpu, self)
        self._model_worker = worker
        worker.total.connect(lambda value: expected.__setitem__("bytes", value))
        loop = QEventLoop(self)

        def finished_ok() -> None:
            success["value"] = True
            loop.quit()

        def failed(message: str) -> None:
            self.log.error("model", "Model download failed", message)
            QMessageBox.warning(self, "Speech model", message)
            loop.quit()

        worker.ok.connect(finished_ok)
        worker.failed.connect(failed)

        timer = QTimer(self)

        def tick() -> None:
            done = transcriber.cached_bytes(allow_gpu)
            total = expected["bytes"] or 1_620_000_000
            percent = min(99, int(done * 100 / total)) if total else 0
            dialog.setValue(percent)
            dialog.setLabelText(
                f"Downloading speech model… {done / 1e9:.2f} GB of {total / 1e9:.2f} GB"
            )

        timer.timeout.connect(tick)
        timer.start(500)
        dialog.show()
        worker.start()
        loop.exec()
        timer.stop()
        worker.wait(2000)
        dialog.close()
        self._model_worker = None
        if success["value"]:
            self.log.info("model", "Model downloaded", {"repo": transcriber.plan(allow_gpu)[1]})
            self._set_idle_status("Speech model downloaded.")
        return success["value"]

    def _transcribe(self, audio: Path, origin: str) -> None:
        if not self._ensure_model_ready(origin):
            return
        self._set_busy(True)
        self._set_idle_status(f"Transcribing {Path(audio).name}…", kind="busy")
        worker = _TranscribeWorker(self._transcriber(), Path(audio), transcribe_options(origin, self.settings), self)
        worker.ready.connect(lambda result: self._on_transcribed(result, origin))
        worker.failed.connect(lambda message: self._on_transcribe_failed(message, origin))
        worker.finished.connect(worker.deleteLater)
        self._transcribe_worker = worker
        worker.start()

    def _on_transcribed(self, result: TranscriptionResult, origin: str) -> None:
        text = result.text
        self._set_busy(False)
        self._transcribe_worker = None
        self.log.info("transcription", "Transcription completed", {"origin": origin, "chars": len(text)})
        if origin == "dictation":
            self._insert_dictation(text)
            self._discard_dictation_take()
            return
        self._segments = list(result.segments)
        self.transcript.setPlainText(text)
        self._update_buttons()
        if not text.strip():
            self._set_idle_status(self._empty_dictation_message())
            return
        status = "Transcript ready."
        try:
            saved = self._write_note_transcript(text)
            status = f"Transcript ready — saved to {saved}" if saved else status
        except (NoteError, OSError) as error:
            self.log.warn("output", "Could not write the note", str(error))
        self._set_idle_status(status, kind="success")
        if self._should_auto_summarize():
            self._start_summary(auto=True)
        self._schedule_watch_drain()

    def _on_transcribe_failed(self, message: str, origin: str) -> None:
        self._set_busy(False)
        self._transcribe_worker = None
        self.log.error("transcription", "Transcription failed", message)
        self._set_idle_status(f"Transcription failed: {message}", kind="error")
        if origin == "dictation":
            # Dictation happens in another app: a modal here steals focus from
            # the user's work, so the banner carries the failure instead.
            self._banner_message("Transcription failed", BANNER_ERROR, 5000)
            self._discard_dictation_take()
        else:
            QMessageBox.warning(self, "Transcription", message)
        self._schedule_watch_drain()

    def _should_auto_summarize(self) -> bool:
        settings = self.settings
        return bool(
            settings.summarization_enabled
            and settings.auto_summarize
            and settings.llm_base_url.strip()
            and settings.llm_model.strip()
            and self.transcript.toPlainText().strip()
        )

    # ------------------------------------------------------------- summary

    def _on_summarize(self) -> None:
        if not self.transcript.toPlainText().strip():
            QMessageBox.information(self, "Summary", "Transcribe something first.")
            return
        if not self.settings.summarization_enabled:
            QMessageBox.information(self, "Summary", "Summaries are disabled in Settings.")
            return
        self._start_summary(auto=False)

    def _start_summary(self, auto: bool) -> None:
        if self._busy or self._summary_worker is not None:
            return
        summarizer = Summarizer(
            self.settings.llm_base_url,
            self.settings.llm_model,
            self.settings.llm_api_key,
            max_tokens=self.settings.llm_max_tokens,
        )
        self.summarize_button.setEnabled(False)
        self._set_idle_status("Summarizing…")
        worker = _SummaryWorker(
            summarizer,
            self.transcript.toPlainText(),
            self.settings.prompt_template,
            self,
        )
        worker.ready.connect(self._on_summary_ready)
        worker.failed.connect(lambda message: self._on_summary_failed(message, auto))
        worker.finished.connect(worker.deleteLater)
        self._summary_worker = worker
        worker.start()

    def _on_summary_ready(self, text: str) -> None:
        self._summary_worker = None
        self.summary.setPlainText(text)
        status = "Summary ready."
        if self._current_note is not None:
            try:
                self._current_note = write_summary(self._current_note, text)
                self.log.info("output", "Summary saved", {"path": str(self._current_note.path)})
                status = f"Summary ready — saved to {self._current_note.path}"
            except (NoteError, OSError) as error:
                self.log.warn("output", "Could not save summary", str(error))
        self._set_idle_status(status, kind="success")
        self.log.info("summary", "Summary completed", {"chars": len(text)})
        self._update_buttons()

    def _on_summary_failed(self, message: str, auto: bool) -> None:
        self._summary_worker = None
        self.log.error("summary", "Summary failed", message)
        self._set_idle_status(f"Summary failed: {message}", kind="error")
        self._update_buttons()
        if not auto:
            QMessageBox.warning(self, "Summary", message)

    # ------------------------------------------------------------ actions

    # ------------------------------------------------------------- drag/drop

    @staticmethod
    def _dropped_audio(mime) -> Path | None:
        if not mime.hasUrls():
            return None
        for url in mime.urls():
            if not url.isLocalFile():
                continue
            path = Path(url.toLocalFile())
            if path.suffix.lower() in AUDIO_SUFFIXES and path.is_file():
                return path
        return None

    def dragEnterEvent(self, event) -> None:  # noqa: N802 - Qt override
        if self._dropped_audio(event.mimeData()) is not None:
            event.acceptProposedAction()
            self._set_idle_status("Drop the audio file to transcribe it.")
        else:
            event.ignore()

    def dropEvent(self, event) -> None:  # noqa: N802 - Qt override
        path = self._dropped_audio(event.mimeData())
        if path is None:
            event.ignore()
            return
        event.acceptProposedAction()
        self.log.info("import", "Dropped audio", {"path": str(path)})
        if self._busy or self._mode or self.dictation.dictating:
            self._watch_queue.append(path)
            self._set_idle_status(f"Queued {path.name}")
            return
        self._start_import(path)

    def _on_import(self) -> None:
        if self._busy:
            return
        file_path, _ = QFileDialog.getOpenFileName(self, "Import audio", str(Path.home()), AUDIO_FILTER)
        if not file_path:
            return
        path = Path(file_path)
        if path.suffix.lower() not in AUDIO_SUFFIXES:
            QMessageBox.warning(self, "Import", f"Unsupported audio format: {path.suffix or 'unknown'}")
            return
        if not path.is_file():
            QMessageBox.warning(self, "Import", "That file no longer exists.")
            return
        self._start_import(path)

    def _schedule_watch_drain(self) -> None:
        if self._watch_queue:
            QTimer.singleShot(0, self._drain_watch_queue)

    def _start_import(self, path: Path) -> None:
        self._segments = []
        self.transcript.clear()
        self.summary.clear()
        try:
            note = create_import_note(
                self._output_root(), datetime.now(timezone.utc), path.name, audio_source=path
            )
        except (NoteError, OSError) as error:
            self.log.error("import", "Could not import the file", error)
            self._set_idle_status(f"Could not import {path.name}: {error}", kind="error")
            QMessageBox.warning(self, "Import", f"Could not import {path.name}: {error}")
            self._schedule_watch_drain()
            return
        self._current_note = note
        self.log.info("import", "Importing audio", {"path": str(path), "note": str(note.path)})
        assert note.audio is not None
        self._transcribe(note.audio, origin="transcription")

    def _on_watch_file(self, path: str) -> None:
        audio = Path(path)
        if self._busy or self._mode or self.dictation.dictating:
            self._watch_queue.append(audio)
            self.log.info("watch", "Queued audio from watch folder", {"path": str(audio)})
            self._set_idle_status(f"Watch folder: queued {audio.name}")
            return
        self.log.info("watch", "Importing audio from watch folder", {"path": str(audio)})
        self._set_idle_status(f"Watch folder: importing {audio.name}…", kind="busy")
        self._start_import(audio)

    def _drain_watch_queue(self) -> None:
        if self._busy or self._mode or self.dictation.dictating or not self._watch_queue:
            return
        audio = self._watch_queue.pop(0)
        if audio.is_file():
            self.log.info("watch", "Importing queued audio", {"path": str(audio)})
            self._start_import(audio)

    def _export_timed(self, kind: str) -> None:
        if not self._segments:
            QMessageBox.information(self, "Export", "Transcribe audio first — there are no timed segments yet.")
            return
        suffix = "srt" if kind == "srt" else "vtt"
        default_dir = self._output_root() / "transcripts"
        try:
            default_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            default_dir = Path.home()
        default_path = default_dir / f"transcript-{time.strftime('%Y%m%d-%H%M%S')}.{suffix}"
        path, _ = QFileDialog.getSaveFileName(
            self,
            f"Export {suffix.upper()}",
            str(default_path),
            f"{suffix.upper()} (*.{suffix})",
        )
        if not path:
            return
        content = build_srt(self._segments) if kind == "srt" else build_vtt(self._segments)
        try:
            Path(path).write_text(content, encoding="utf-8")
        except OSError as error:
            self.log.error("export", f"Could not write {suffix}", error)
            QMessageBox.warning(self, "Export", f"Could not write the file: {error}")
            return
        self.log.info("export", f"{suffix.upper()} exported", {"path": path, "segments": len(self._segments)})
        self._set_idle_status(f"{suffix.upper()} saved to {path}", kind="success")

    def _on_copy(self) -> None:
        text = self.transcript.toPlainText()
        if not text:
            return
        from PySide6.QtGui import QGuiApplication

        QGuiApplication.clipboard().setText(text)
        self._set_idle_status("Transcript copied.")

    def _on_save(self) -> None:
        text = self.transcript.toPlainText()
        if not text:
            QMessageBox.information(self, "Save", "There is no transcript to save.")
            return
        default_dir = self._output_root() / "transcripts"
        try:
            default_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            default_dir = Path.home()
        default_path = default_dir / f"transcript-{time.strftime('%Y%m%d-%H%M%S')}.txt"
        file_path, _ = QFileDialog.getSaveFileName(self, "Save transcript", str(default_path), "Text (*.txt)")
        if not file_path:
            return
        try:
            Path(file_path).write_text(text, encoding="utf-8")
        except OSError as error:
            self.log.error("transcript", "Could not save transcript", error)
            QMessageBox.warning(self, "Save", f"Could not save the transcript: {error}")
            return
        self._saved_transcript = text
        self._saved_transcript_path = Path(file_path)
        self._set_idle_status(f"Transcript saved to {file_path}")
        self.log.info("transcript", "Transcript saved", {"path": file_path})

    # ------------------------------------------------------------ state

    def _set_busy(self, busy: bool) -> None:
        self._busy = busy
        self._update_buttons()

    def _update_buttons(self) -> None:
        recording = self._mode == "record"
        dictating = self.dictation.dictating
        busy = self._busy
        self.record_button.setEnabled(not busy and not dictating)
        self.import_button.setEnabled(not busy and not recording and not dictating)
        self.dictate_button.setEnabled(not busy and not recording)
        has_text = bool(self.transcript.toPlainText().strip())
        self.copy_button.setEnabled(has_text)
        self.save_button.setEnabled(has_text)
        self.summarize_button.setEnabled(has_text and not busy and self._summary_worker is None)
        self.settings_button.setEnabled(not recording and not dictating)
        if hasattr(self, "export_srt_action"):
            timed = bool(self._segments)
            self.export_srt_action.setEnabled(timed)
            self.export_vtt_action.setEnabled(timed)

    def _set_idle_status(self, message: str, kind: str = "idle") -> None:
        self.status_label.setText(message)
        self._set_status_kind(kind)

    def _set_status_kind(self, kind: str) -> None:
        dot = getattr(self, "status_dot", None)
        if dot is None:
            return
        dot.setProperty("state", kind)
        style = dot.style()
        style.unpolish(dot)
        style.polish(dot)

    def _update_word_count(self) -> None:
        meta = getattr(self, "transcript_meta", None)
        if meta is None:
            return
        words = len(self.transcript.toPlainText().split())
        meta.setText(f"{words} word" if words == 1 else f"{words} words")

    # ------------------------------------------------------------ shutdown

    def _autosave_transcript(self) -> None:
        text = self.transcript.toPlainText()
        if not text.strip():
            return
        try:
            if self._current_note is not None:
                self._current_note = write_transcript(self._current_note, text)
                self._saved_transcript = text
                self._saved_transcript_path = self._current_note.path
                return
            if self._saved_transcript_path is not None:
                self._saved_transcript_path.write_text(text, encoding="utf-8")
                self._saved_transcript = text
        except (OSError, NoteError) as error:
            self.log.warn("output", "Could not autosave the note", str(error))

    def _confirm_transcript_saved(self) -> bool:
        text = self.transcript.toPlainText()
        if not text.strip() or text == self._saved_transcript:
            return True
        choice = QMessageBox.warning(
            self,
            "Unsaved transcript",
            "Save changes to the transcript before closing?",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if choice == QMessageBox.StandardButton.Cancel:
            return False
        if choice == QMessageBox.StandardButton.Discard:
            return True
        return self._save_transcript_now()

    def _save_transcript_now(self) -> bool:
        text = self.transcript.toPlainText()
        try:
            if self._current_note is not None:
                self._current_note = write_transcript(self._current_note, text)
                self._saved_transcript = text
                self._saved_transcript_path = self._current_note.path
            elif self._saved_transcript_path is not None:
                self._saved_transcript_path.write_text(text, encoding="utf-8")
                self._saved_transcript = text
            else:
                raise NoteError("there is no note to save this text into")
        except (OSError, NoteError) as error:
            self.log.error("transcript", "Could not save the note", error)
            QMessageBox.warning(self, "Save", f"Could not save the transcript: {error}")
            return False
        self._set_idle_status(f"Transcript saved to {self._saved_transcript_path}")
        return True

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt override
        if not self._confirm_transcript_saved():
            event.ignore()
            return
        try:
            self.partials.stop()
            if self.dictation.dictating:
                self.dictation.cancel()
            if self.recorder.is_recording:
                self.recorder.cancel()
            if self.system_recorder.recording:
                try:
                    self.system_recorder.stop()
                except SystemAudioError:
                    pass
                self.system_recorder.cleanup()
            self.dictation.stop_listening()
            if self._recording_hotkey is not None:
                self._recording_hotkey.stop()
                self._recording_hotkey = None
            if self._toast is not None:
                self._toast.close()
                self._toast = None
            if self._native_pill is not None:
                self._native_pill.close()
            if self._banner is not None:
                self._banner.close()
            for worker in (self._transcribe_worker, self._summary_worker, self._preload_worker):
                if worker is None:
                    continue
                if worker.isRunning():
                    # Detach from the window so Qt does not destroy a running
                    # QThread; it finishes on its own and its signals are
                    # disconnected when this window is destroyed.
                    worker.setParent(QApplication.instance())
                    self.log.warn(
                        "ui",
                        "Closing while a background worker is still running",
                        {"worker": type(worker).__name__},
                    )
                else:
                    worker.wait(1000)
            self.log.info("ui", "Main window closed")
        finally:
            event.accept()
