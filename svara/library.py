"""Browse the notes in the output folder.

A note is one Markdown file: a meeting, an import, or a day's dictation log.
Audio sits beside its note with the same stem, so the listing never has to guess
which transcript belongs to which recording.
"""

from __future__ import annotations

from pathlib import Path

from .notes import Note, list_notes

#: Suffixes the "Re-transcribe" action can read, kept next to the scan so the
#: dialog and the note format cannot drift apart.
AUDIO_SUFFIXES = (".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac", ".aiff", ".wma")

SOURCE_LABELS = {
    "meeting": "Meeting",
    "import": "Import",
    "dictation": "Dictation",
}


def scan_library(root: Path, limit: int = 300) -> list[Note]:
    return list_notes(root, limit=limit)


def source_label(note: Note) -> str:
    return SOURCE_LABELS.get(note.source, note.source.title() or "Note")


def detail(note: Note) -> str:
    """Short right-hand column: duration for audio, word count otherwise."""
    if note.duration:
        minutes, seconds = divmod(int(note.duration), 60)
        return f"{minutes}:{seconds:02d}"
    words = len(note.transcript.split())
    return f"{words} words" if words else "—"
