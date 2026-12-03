"""Wiring: a finished take becomes a note, and dictation becomes a log entry.

No model runs here. ``_transcribe`` is replaced so the test only asserts where
audio goes and what lands on disk, which is what Stage 2 changed.
"""

import os
import wave
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication  # noqa: E402

from svara import capture, notes  # noqa: E402
from svara.logging_setup import init_logging  # noqa: E402
from svara.settings import Settings  # noqa: E402
from svara.transcriber import Segment, TranscriptionResult  # noqa: E402
from svara.ui import main_window as main_window_module  # noqa: E402
from svara.ui.main_window import MainWindow  # noqa: E402


def _wav(path: Path, seconds: float = 1.0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(np.zeros(int(seconds * 16000), dtype=np.int16).tobytes())
    return path


@pytest.fixture
def window(tmp_path, monkeypatch):
    monkeypatch.setenv("SVARA_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(MainWindow, "_recover_unfinished_capture", lambda self: None)
    monkeypatch.setattr(main_window_module, "paste_at_cursor", lambda text: "pasted")
    app = QApplication.instance() or QApplication([])
    settings = Settings()
    settings.output_dir = str(tmp_path / "meetings")
    settings.dictation_paste_enabled = False
    settings.dictation_chime = False
    settings.dictation_notification = False
    settings.dictation_enabled = False
    settings.recording_hotkey = ""
    settings.preload_model = False
    logger = init_logging(tmp_path / "data" / "logs" / "svara.log")
    window = MainWindow(settings=settings, settings_path=tmp_path / "settings.json", logger=logger)
    transcribed: list[tuple[Path, str]] = []
    monkeypatch.setattr(window, "_transcribe", lambda audio, origin: transcribed.append((Path(audio), origin)))
    window.transcribed = transcribed
    yield window
    window.deleteLater()
    app.processEvents()


def test_a_finished_recording_becomes_one_note_with_its_audio(window, tmp_path):
    session = capture.new_session(tmp_path / "data" / "staging")
    take = _wav(session / "recording-1.wav", seconds=2)
    capture.write_meta(session, started_at=datetime.now(timezone.utc), kind="meeting")

    window._handle_completed_recording(take, origin="transcription")

    note = window._current_note
    assert note is not None
    assert note.path.parent.name == datetime.now(timezone.utc).strftime("%Y-%m-%d")
    assert note.path.name.startswith("meeting-")
    assert note.audio is not None and note.audio.is_file()
    assert not session.exists(), "the staging session is released once the note holds the audio"
    audio, origin = window.transcribed[-1]
    assert audio == note.audio, "transcription reads the copy inside the note folder"
    assert origin == "transcription"


def test_the_transcript_and_summary_are_written_into_that_one_file(window, tmp_path):
    session = capture.new_session(tmp_path / "data" / "staging")
    take = _wav(session / "recording-1.wav")
    window._handle_completed_recording(take, origin="transcription")

    window._on_transcribed(TranscriptionResult("we shipped it", [Segment(0.0, 1.0, "we shipped it")]), "transcription")
    window._on_summary_ready("## Overview\nDone.")

    raw = window._current_note.path.read_text(encoding="utf-8")
    assert "we shipped it" in raw
    assert "## Overview" in raw
    assert raw.index("we shipped it") < raw.index("## Overview"), "transcript comes before the summary"
    assert len(list((tmp_path / "meetings").rglob("*.md"))) == 1


def test_a_dictation_take_appends_to_the_daily_log_and_keeps_no_audio(window, tmp_path):
    session = capture.new_session(tmp_path / "data" / "staging")
    take = _wav(session / "recording-1.wav")
    capture.write_meta(session, started_at=datetime.now(timezone.utc), kind="dictation")

    window._handle_completed_recording(take, origin="dictation")
    assert window._current_note is None, "dictation never creates a note"
    audio, origin = window.transcribed[-1]
    assert audio == take and origin == "dictation"

    window._on_transcribed(TranscriptionResult("hello there", []), "dictation")

    log = notes.dictation_path(Path(window.settings.output_dir), datetime.now(timezone.utc))
    raw = log.read_text(encoding="utf-8")
    assert "hello there" in raw
    assert "## " in raw, "each take gets its own time heading"
    assert not session.exists(), "dictation audio is deleted once the text lands"
    assert list((tmp_path / "meetings").rglob("*.wav")) == [], "dictation keeps no audio"


def test_an_imported_file_is_copied_into_the_imported_folder(window, tmp_path):
    source = _wav(tmp_path / "Customer Call.wav", seconds=2)

    window._start_import(source)

    note = window._current_note
    assert note is not None
    assert note.path.parent.name == "imported"
    assert note.path.name == "2026-12-01-customer-call.md" or note.path.name.endswith("-customer-call.md")
    assert note.title == "Customer Call"
    assert note.audio is not None and note.audio.is_file()
    assert source.is_file(), "the user's own file is left where it was"
    audio, _origin = window.transcribed[-1]
    assert audio == note.audio


# -- the recording hotkey is marshalled onto the GUI thread ----------------
#
# Carbon dispatches the registered hotkey itself, not through Qt. Dictation has
# always re-entered the GUI thread through a queued signal; the recording hotkey
# did not, and touched widgets from wherever the callback arrived.


def test_recording_hotkey_re_enters_through_a_queued_signal(window, monkeypatch):
    captured = {}

    class FakeHotkey:
        def __init__(self, hotkey, callback):
            captured["hotkey"] = hotkey
            captured["callback"] = callback

        def start(self):
            captured["started"] = True

        def stop(self):
            pass

    monkeypatch.setattr(main_window_module, "CarbonHotkey", FakeHotkey)
    window.settings.recording_hotkey = "<cmd>+<shift>+r"
    window._apply_recording_hotkey()

    assert captured["started"] is True
    assert captured["callback"] == window.recording_hotkey_pressed.emit, (
        "the Carbon callback must emit the signal, not call the handler directly"
    )


def test_a_press_does_not_run_the_handler_synchronously(window, monkeypatch):
    """Queued, so the handler runs on the event loop rather than inside Carbon."""
    calls = []
    monkeypatch.setattr(window, "_on_recording_hotkey", lambda: calls.append(1))
    window.recording_hotkey_pressed.emit()
    assert calls == [], "the handler must be deferred to the GUI thread"
    QApplication.processEvents()
    assert calls == [1]


def test_recording_with_both_sources_uses_one_session(window, tmp_path, monkeypatch):
    """The call site passes a session to both recorders. This is the path that
    raised TypeError after the microphone opened, and no test covered it."""
    created = {}

    def fake_mic_start(directory=None, kind="recording"):
        created["mic"] = directory
        session = Path(directory)
        session.mkdir(parents=True, exist_ok=True)
        wav = session / "recording-1.wav"
        _wav(wav, seconds=1)
        return wav

    def fake_system_start(directory=None):
        created["system"] = directory
        return Path(directory) / "system.wav"

    monkeypatch.setattr(window.recorder, "start", fake_mic_start)
    monkeypatch.setattr(window.system_recorder, "start", fake_system_start)
    window.settings.audio_source = "both"

    window._start_recording()

    assert window._mode == "record", "a both-source take must actually start"
    assert created["mic"] is not None
    assert created["mic"] == created["system"], "one session directory for the take"
    window._mode = None
