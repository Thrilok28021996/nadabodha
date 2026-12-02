"""The note format: day folders, one Markdown file per note, daily dictation log."""

import wave
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from svara import notes
from svara.notes import NoteError

NOW = datetime(2026, 12, 1, 17, 3, 4, tzinfo=timezone.utc)


def _wav(path: Path, seconds: float = 1.0, rate: int = 16000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(np.zeros(int(seconds * rate), dtype=np.int16).tobytes())
    return path


def test_ensure_root_creates_the_directory(tmp_path):
    root = tmp_path / "meetings"
    assert notes.ensure_root(root) == root
    assert root.is_dir()


def test_unavailable_root_raises(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    with pytest.raises(NoteError):
        notes.ensure_root(blocker / "meetings")


# -- meetings --------------------------------------------------------------


def test_a_meeting_note_lands_in_its_day_folder(tmp_path):
    source = _wav(tmp_path / "take.wav", seconds=2)
    note = notes.create_meeting_note(tmp_path, NOW, audio_source=source)

    assert note.path == tmp_path / "2026-12-01" / "meeting-17-03.md"
    assert note.audio == tmp_path / "2026-12-01" / "meeting-17-03.wav"
    assert note.audio.is_file()
    assert note.duration == pytest.approx(2.0)
    assert note.source == "meeting"


def test_a_second_meeting_in_the_same_minute_does_not_overwrite(tmp_path):
    first = notes.create_meeting_note(tmp_path, NOW)
    second = notes.create_meeting_note(tmp_path, NOW)
    assert first.path != second.path
    assert second.path.name == "meeting-17-03-1.md"


def test_transcript_and_summary_live_in_the_same_file(tmp_path):
    note = notes.create_meeting_note(tmp_path, NOW)
    notes.write_transcript(note, "we shipped it", model="mlx-community/whisper-large-v3-turbo")
    notes.write_summary(note, "## Overview\nDone.")

    reloaded = notes.read_note(note.path)
    assert reloaded.transcript == "we shipped it"
    assert reloaded.summary == "## Overview\nDone."
    assert reloaded.model == "mlx-community/whisper-large-v3-turbo"
    assert reloaded.title == "Meeting 17:03"
    assert reloaded.created == NOW

    raw = note.path.read_text(encoding="utf-8")
    assert raw.startswith("---")
    assert "## Transcript" in raw and "## Summary" in raw
    assert raw.index("## Transcript") < raw.index("## Summary")


def test_writing_a_summary_keeps_the_transcript(tmp_path):
    note = notes.create_meeting_note(tmp_path, NOW)
    notes.write_transcript(note, "spoken words")
    notes.write_summary(note, "summary words")
    assert notes.read_note(note.path).transcript == "spoken words"


def test_note_audio_is_found_whatever_its_suffix(tmp_path):
    source = tmp_path / "voice memo.mp3"
    source.write_bytes(b"not really audio")
    note = notes.create_import_note(tmp_path, NOW, source.name, audio_source=source)
    assert note.audio is not None and note.audio.suffix == ".mp3"
    assert notes.read_note(note.path).audio == note.audio


# -- imports ---------------------------------------------------------------


def test_an_import_is_copied_and_named_by_date_and_file(tmp_path):
    source = _wav(tmp_path / "Customer Call.wav")
    importer = notes.create_import_note(tmp_path, NOW, source.name, audio_source=source)

    assert importer.path == tmp_path / "imported" / "2026-12-01-customer-call.md"
    assert importer.source == "import"
    assert importer.title == "Customer Call"
    assert importer.audio == tmp_path / "imported" / "2026-12-01-customer-call.wav"
    assert importer.audio.is_file()
    # The user's own file is never moved or modified.
    assert source.is_file()


def test_import_without_audio_is_still_a_note(tmp_path):
    note = notes.create_import_note(tmp_path, NOW, "notes.txt")
    assert note.audio is None
    assert note.path.is_file()


def test_slugify_is_filename_safe():
    assert notes.slugify("Recording 2026-12-01 17.03.m4a") == "recording-2026-12-01-17-03-m4a"
    assert notes.slugify("") == "audio"
    assert notes.slugify("///") == "audio"
    assert len(notes.slugify("x" * 200)) <= 40


def test_title_from_filename_reads_like_a_title():
    assert notes.title_from_filename("customer_call.wav") == "Customer Call"
    assert notes.title_from_filename(".wav") == "Imported audio"


# -- dictation log ---------------------------------------------------------


def test_the_first_dictation_of_a_day_writes_the_date_heading(tmp_path):
    path = notes.append_dictation(tmp_path, NOW, "hello there")
    raw = path.read_text(encoding="utf-8")
    assert path == tmp_path / "2026-12-01" / "dictation.md"
    assert raw.startswith("# 2026-12-01")
    assert "## 17:03" in raw
    assert raw.rstrip().endswith("hello there")


def test_later_dictations_append_under_their_own_heading(tmp_path):
    notes.append_dictation(tmp_path, NOW, "first take")
    later = NOW.replace(hour=18, minute=5)
    path = notes.append_dictation(tmp_path, later, "second take")
    raw = path.read_text(encoding="utf-8")
    assert raw.index("## 17:03") < raw.index("## 18:05")
    assert "first take" in raw and "second take" in raw
    assert raw.count("# 2026-12-01") == 1, "the day heading is written once"


def test_empty_dictation_is_rejected(tmp_path):
    with pytest.raises(NoteError):
        notes.append_dictation(tmp_path, NOW, "   ")


# -- listing ---------------------------------------------------------------


def test_listing_returns_notes_newest_first(tmp_path):
    older = notes.create_meeting_note(tmp_path, NOW.replace(day=30))
    newer = notes.create_meeting_note(tmp_path, NOW)
    notes.append_dictation(tmp_path, NOW, "dictated")

    listed = notes.list_notes(tmp_path)
    titles = [note.title for note in listed]
    assert newer.path in [note.path for note in listed]
    assert older.path in [note.path for note in listed]
    assert "Meeting 17:03" in titles
    # 30 December is newer than 1 December, so it sorts first.
    assert listed[0].path.parent.name == "2026-12-30"


def test_listing_ignores_other_files_and_missing_folders(tmp_path):
    (tmp_path / "2026-12-01").mkdir()
    (tmp_path / "2026-12-01" / "notes.pdf").write_text("x", encoding="utf-8")
    (tmp_path / "unrelated").mkdir()
    (tmp_path / "unrelated" / "x.md").write_text("x", encoding="utf-8")
    assert notes.list_notes(tmp_path) == []
    assert notes.list_notes(tmp_path / "missing") == []


def test_listing_limits(tmp_path):
    for day in range(1, 4):
        notes.create_meeting_note(tmp_path, NOW.replace(day=day))
    assert len(notes.list_notes(tmp_path, limit=2)) == 2


def test_delete_removes_the_note_and_its_audio(tmp_path):
    source = _wav(tmp_path / "take.wav")
    note = notes.create_meeting_note(tmp_path, NOW, audio_source=source)
    notes.delete_note(note)
    assert not note.path.exists()
    assert note.audio is not None and not note.audio.exists()


def test_reading_a_missing_note_raises(tmp_path):
    with pytest.raises(NoteError):
        notes.read_note(tmp_path / "nope.md")
