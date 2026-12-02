"""Notes: one Markdown file per meeting or import, plus a daily dictation log.

A note is a single ``.md`` file. Its audio, when it has any, sits beside it with
the same stem, so a note is identified by its filename rather than by a
database: ``meeting-17-03.md`` and ``meeting-17-03.wav`` are one note.

Layout under the configured output folder::

    <root>/2026-12-01/dictation.md        one file per day, one heading per take
    <root>/2026-12-01/meeting-17-03.md
    <root>/2026-12-01/meeting-17-03.wav
    <root>/imported/2026-12-01-customer-call.md
    <root>/imported/2026-12-01-customer-call.wav

Every note starts with a small frontmatter block (title, created, source,
model, duration) so a title survives being edited or moved in Finder, and then
holds ``## Transcript`` and ``## Summary`` sections. Dictation is the exception:
it keeps no audio and accumulates in the day's log under ``## HH:MM`` headings.
"""

from __future__ import annotations

import re
import shutil
import wave
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

DAY_FORMAT = "%Y-%m-%d"
DICTATION_NAME = "dictation.md"
IMPORTED_DIR = "imported"
TRANSCRIPT_HEADING = "## Transcript"
SUMMARY_HEADING = "## Summary"
DEFAULT_TITLE_PREFIX = "Meeting"

SOURCE_MEETING = "meeting"
SOURCE_IMPORT = "import"
SOURCE_DICTATION = "dictation"

_DAY_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SLUG_KEEP = re.compile(r"[^a-z0-9]+")


class NoteError(RuntimeError):
    """A note could not be written or read."""


@dataclass(frozen=True)
class Note:
    """One Markdown note and everything beside it on disk."""

    path: Path
    title: str = ""
    source: str = SOURCE_MEETING
    created: datetime | None = None
    transcript: str = ""
    summary: str = ""
    audio: Path | None = None
    duration: float | None = None
    model: str = ""

    @property
    def day(self) -> date | None:
        return self.created.date() if self.created else None

    @property
    def name(self) -> str:
        return self.path.name

    @property
    def text(self) -> str:
        """Transcript and summary together, as the note reads on screen."""
        parts = [part for part in (self.transcript.strip(), self.summary.strip()) if part]
        return "\n\n".join(parts)


# -- layout ---------------------------------------------------------------


def ensure_root(root: Path) -> Path:
    root = Path(root).expanduser()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise NoteError(f"Output folder is unavailable: {root} ({error})") from error
    return root


def day_dir(root: Path, when: datetime) -> Path:
    return Path(root) / when.strftime(DAY_FORMAT)


def dictation_path(root: Path, when: datetime) -> Path:
    return day_dir(root, when) / DICTATION_NAME


def meeting_path(root: Path, when: datetime) -> Path:
    """``<day>/meeting-HH-MM.md``, suffixed if that minute is taken."""
    stem = f"{DEFAULT_TITLE_PREFIX.lower()}-{when.strftime('%H-%M')}"
    directory = day_dir(root, when)
    return _unique(directory / f"{stem}.md")


def import_path(root: Path, when: datetime, source_name: str) -> Path:
    """``imported/<date>-<slug>.md`` for a file the user dropped in."""
    stem_name = Path(source_name).stem or source_name
    stem = f"{when.strftime(DAY_FORMAT)}-{slugify(stem_name)}"
    return _unique(Path(root) / IMPORTED_DIR / f"{stem}.md")


def _unique(path: Path) -> Path:
    if not path.exists():
        return path
    suffix = 1
    while True:
        candidate = path.with_name(f"{path.stem}-{suffix}{path.suffix}")
        if not candidate.exists():
            return candidate
        suffix += 1


def slugify(value: str, limit: int = 40) -> str:
    cleaned = _SLUG_KEEP.sub("-", (value or "").lower()).strip("-")
    cleaned = cleaned[:limit].strip("-")
    return cleaned or "audio"


def audio_for(note_path: Path) -> Path:
    """The audio file that belongs to a note: same stem, audio suffix."""
    return Path(note_path).with_suffix(".wav")


def wav_duration(path: Path) -> float | None:
    try:
        with wave.open(str(path), "rb") as handle:
            rate = handle.getframerate()
            frames = handle.getnframes()
    except (wave.Error, EOFError, OSError):
        return None
    if not rate:
        return None
    return frames / float(rate)


# -- writing --------------------------------------------------------------


def create_meeting_note(
    root: Path,
    when: datetime,
    *,
    title: str = "",
    source: str = SOURCE_MEETING,
    audio_source: Path | None = None,
) -> Note:
    """Create an empty note, optionally copying the take in beside it."""
    root = ensure_root(root)
    path = meeting_path(root, when)
    note_audio = None
    if audio_source is not None:
        note_audio = _copy_audio(Path(audio_source), audio_for(path))
    heading = title or f"{DEFAULT_TITLE_PREFIX} {when.strftime('%H:%M')}"
    note = Note(
        path=path,
        title=heading,
        source=source,
        created=when,
        audio=note_audio,
        duration=wav_duration(note_audio) if note_audio else None,
    )
    _write(note, transcript="", summary="")
    return note


def create_import_note(
    root: Path,
    when: datetime,
    source_name: str,
    *,
    audio_source: Path | None = None,
) -> Note:
    """Create a note for an imported file, copying the file in beside it."""
    root = ensure_root(root)
    path = import_path(root, when, source_name)
    note_audio = None
    if audio_source is not None:
        note_audio = _copy_audio(Path(audio_source), audio_for(path))
    note = Note(
        path=path,
        title=title_from_filename(source_name),
        source=SOURCE_IMPORT,
        created=when,
        audio=note_audio,
        duration=wav_duration(note_audio) if note_audio else None,
    )
    _write(note, transcript="", summary="")
    return note


def title_from_filename(name: str) -> str:
    path = Path(name)
    # A bare extension such as ".wav" is not a name: Path(".wav").stem is ".wav".
    stem = path.stem if path.suffix else ("" if name.startswith(".") else path.stem)
    stem = stem.replace("_", " ").replace("-", " ").strip()
    cleaned = " ".join(stem.split())
    return cleaned.title() if cleaned else "Imported audio"


def _copy_audio(source: Path, destination: Path) -> Path:
    if not source.is_file() or source.stat().st_size <= 0:
        raise NoteError("The audio file is empty or unavailable")
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        # An imported file keeps its own suffix (the transcriber decodes it by
        # content); a recorded take is always WAV.
        destination = destination.with_suffix(source.suffix.lower() or ".wav")
        shutil.copyfile(source, destination)
    except OSError as error:
        raise NoteError(f"Could not save the audio: {error}") from error
    return destination


def write_transcript(note: Note | Path, text: str, *, model: str = "") -> Note:
    # The file is the source of truth: a stale Note object passed in by a caller
    # would otherwise clobber the section it does not carry.
    current = read_note(note.path if isinstance(note, Note) else note)
    return _write(current, transcript=text, summary=current.summary, model=model or current.model)


def write_summary(note: Note | Path, summary: str) -> Note:
    current = read_note(note.path if isinstance(note, Note) else note)
    return _write(current, transcript=current.transcript, summary=summary)


def append_dictation(
    root: Path,
    when: datetime,
    text: str,
    *,
    title_heading: str | None = None,
) -> Path:
    """Append one take to the day's log under a ``## HH:MM`` heading."""
    root = ensure_root(root)
    path = dictation_path(root, when)
    body = (text or "").strip()
    if not body:
        raise NoteError("There is no dictated text to save")
    heading = title_heading or when.strftime("%H:%M")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text(f"# {when.strftime(DAY_FORMAT)}\n\n## {heading}\n\n{body}\n", encoding="utf-8")
            return path
        # Two takes inside the same minute simply share a heading.
        existing = path.read_text(encoding="utf-8").rstrip()
        path.write_text(f"{existing}\n\n## {heading}\n\n{body}\n", encoding="utf-8")
    except OSError as error:
        raise NoteError(f"Could not write the dictation log: {error}") from error
    return path


def _write(note: Note, *, transcript: str, summary: str, model: str = "") -> Note:
    body = [
        "# " + (note.title or "Note"),
        "",
        TRANSCRIPT_HEADING,
        "",
        (transcript or "").strip(),
        "",
        SUMMARY_HEADING,
        "",
        (summary or "").strip(),
        "",
    ]
    front = _frontmatter(note, model=model or note.model)
    text = front + "\n".join(body)
    try:
        note.path.parent.mkdir(parents=True, exist_ok=True)
        note.path.write_text(text, encoding="utf-8")
    except OSError as error:
        raise NoteError(f"Could not write {note.path.name}: {error}") from error
    return Note(
        path=note.path,
        title=note.title,
        source=note.source,
        created=note.created,
        transcript=(transcript or "").strip(),
        summary=(summary or "").strip(),
        audio=note.audio,
        duration=note.duration,
        model=model or note.model,
    )


def _frontmatter(note: Note, *, model: str) -> str:
    lines = ["---"]
    lines.append(f"title: {note.title}")
    lines.append(f"created: {(note.created or datetime.now(timezone.utc)).isoformat()}")
    lines.append(f"source: {note.source}")
    if model:
        lines.append(f"model: {model}")
    if note.duration is not None:
        lines.append(f"duration: {note.duration:.1f}")
    lines.append("---")
    lines.append("")
    return "\n".join(lines) + "\n"


# -- reading --------------------------------------------------------------


AUDIO_SUFFIXES = (".wav", ".mp3", ".m4a", ".ogg", ".flac", ".aac", ".aiff", ".wma")


def _audio_beside(note_path: Path) -> Path | None:
    """The audio that belongs to a note, whatever format it was imported as."""
    for suffix in AUDIO_SUFFIXES:
        candidate = Path(note_path).with_suffix(suffix)
        if candidate.is_file():
            return candidate
    return None


def _dictation_text(body: str) -> str:
    """The log without its day heading: the takes and their ``## HH:MM`` marks."""
    lines = [line for line in body.splitlines() if not line.startswith("# ")]
    return "\n".join(lines).strip()


def read_note(path: Path) -> Note:
    path = Path(path)
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as error:
        raise NoteError(f"Could not read {path.name}: {error}") from error
    meta, body = _split_frontmatter(raw)
    title, transcript, summary = _split_body(body)
    if path.name == DICTATION_NAME:
        return Note(
            path=path,
            title=title or path.parent.name,
            source=SOURCE_DICTATION,
            created=_as_datetime(meta.get("created")) or _mtime(path),
            transcript=_dictation_text(body),
            audio=None,
        )
    audio = _audio_beside(path)
    duration = _as_float(meta.get("duration"))
    if duration is None and audio is not None and audio.is_file():
        duration = wav_duration(audio)
    return Note(
        path=path,
        title=title or _as_text(meta.get("title")) or path.stem,
        source=_as_text(meta.get("source")) or SOURCE_MEETING,
        created=_as_datetime(meta.get("created")) or _mtime(path),
        transcript=transcript,
        summary=summary,
        audio=audio,
        duration=duration,
        model=_as_text(meta.get("model")),
    )


def _split_frontmatter(raw: str) -> tuple[dict[str, str], str]:
    if not raw.startswith("---"):
        return {}, raw
    parts = raw.split("---", 2)
    if len(parts) < 3:
        return {}, raw
    meta: dict[str, str] = {}
    for line in parts[1].splitlines():
        key, separator, value = line.partition(":")
        if separator:
            meta[key.strip()] = value.strip()
    return meta, parts[2].lstrip("\n")


def _split_body(body: str) -> tuple[str, str, str]:
    title = ""
    for line in body.splitlines():
        if line.startswith("# "):
            title = line[2:].strip()
            break
    transcript = ""
    summary = ""
    index = body.find(TRANSCRIPT_HEADING)
    if index >= 0:
        rest = body[index + len(TRANSCRIPT_HEADING) :]
        stop = rest.find(SUMMARY_HEADING)
        transcript = (rest if stop < 0 else rest[:stop]).strip()
        if stop >= 0:
            summary = rest[stop + len(SUMMARY_HEADING) :].strip()
    return title, transcript, summary


def _as_text(value: object) -> str:
    return value.strip() if isinstance(value, str) else ""


def _as_float(value: object) -> float | None:
    try:
        return float(str(value))
    except (TypeError, ValueError):
        return None


def _as_datetime(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    except OSError:
        return None


def list_notes(root: Path, limit: int = 300) -> list[Note]:
    """Every note in the output folder, newest first.

    Day folders hold meetings and the daily dictation log; ``imported/`` holds
    files the user dropped in. Anything else is ignored rather than guessed at.
    """
    root = Path(root)
    if not root.is_dir():
        return []
    paths: list[Path] = []
    try:
        for entry in root.iterdir():
            if entry.is_dir():
                if entry.name == IMPORTED_DIR or _DAY_PATTERN.match(entry.name):
                    paths.extend(sorted(entry.glob("*.md")))
    except OSError:
        return []
    notes: list[Note] = []
    for path in paths:
        try:
            notes.append(read_note(path))
        except NoteError:
            continue
    notes.sort(key=lambda note: (note.created or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
    return notes[:limit]


def delete_note(note: Note) -> None:
    """Remove a note and its audio. The caller is expected to have confirmed."""
    for path in (note.path, note.audio):
        if path is None:
            continue
        try:
            Path(path).unlink(missing_ok=True)
        except OSError as error:
            raise NoteError(f"Could not delete {Path(path).name}: {error}") from error
