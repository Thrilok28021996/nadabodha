"""The Library lists notes, one row each, and never mixes files up."""

import wave
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from svara import notes
from svara.library import detail, scan_library, source_label

NOW = datetime(2026, 12, 1, 17, 3, 4, tzinfo=timezone.utc)


def _wav(path: Path, seconds: float = 2.0, rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(np.zeros(int(seconds * rate), dtype=np.int16).tobytes())
    return path


def test_scan_lists_one_row_per_note(tmp_path):
    source = _wav(tmp_path / "take.wav", seconds=2)
    meeting = notes.create_meeting_note(tmp_path, NOW, audio_source=source)
    notes.write_transcript(meeting, "hello")
    importer = notes.create_import_note(tmp_path, NOW, "call.wav")
    notes.append_dictation(tmp_path, NOW, "dictated text")

    listed = scan_library(tmp_path)

    assert len(listed) == 3, "a note is one row, not one row per file"
    kinds = {source_label(note) for note in listed}
    assert kinds == {"Meeting", "Import", "Dictation"}
    assert importer.path in [note.path for note in listed]


def test_scan_is_newest_first_and_limited(tmp_path):
    notes.create_meeting_note(tmp_path, NOW.replace(day=29))
    notes.create_meeting_note(tmp_path, NOW)
    listed = scan_library(tmp_path)
    assert listed[0].created > listed[1].created
    assert len(scan_library(tmp_path, limit=1)) == 1


def test_scan_ignores_unknown_files_and_missing_folders(tmp_path):
    (tmp_path / "2026-12-01").mkdir()
    (tmp_path / "2026-12-01" / "notes.pdf").write_text("x", encoding="utf-8")
    assert scan_library(tmp_path) == []
    assert scan_library(tmp_path / "missing") == []


def test_detail_shows_duration_for_audio_and_words_otherwise(tmp_path):
    source = _wav(tmp_path / "take.wav", seconds=75)
    meeting = notes.create_meeting_note(tmp_path, NOW, audio_source=source)
    assert detail(meeting) == "1:15"

    notes.write_transcript(meeting, "one two three")
    assert detail(notes.read_note(meeting.path)) == "1:15"


def test_detail_falls_back_to_word_count(tmp_path):
    importer = notes.create_import_note(tmp_path, NOW, "x.txt")
    notes.write_transcript(importer, "one two three")
    assert detail(notes.read_note(importer.path)) == "3 words"
    empty = notes.create_import_note(tmp_path, NOW, "y.txt")
    assert detail(empty) == "—"
