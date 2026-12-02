"""Capture sessions: crash-safe staging and alignment for recorded takes.

A take is written into a session directory as it arrives, so a crash leaves
recoverable audio instead of an empty temp folder. The session also carries the
wall-clock reading of its first audio block, which is what lets the microphone
track be aligned against the system-audio track instead of being summed at
index 0.

Layout of one session::

    <root>/svara-<timestamp>/
        take.json     started_at, sample rate, channels
        audio.raw     microphone PCM, written continuously
        system.wav    system audio, written by the Swift helper
        recording.wav the finalised take
        finished      marker: this session has been filed, do not recover it
"""

from __future__ import annotations

import json
import shutil
import time
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SESSION_PREFIX = "svara-"
META_NAME = "take.json"
RAW_NAME = "audio.raw"
FINISHED_NAME = "finished"

#: A first-block difference larger than this is treated as a clock mismatch
#: (different clocks, process start skew) rather than a real offset. Padding by
#: it would garble the mix, so the tracks are summed unaligned instead.
MAX_ALIGN_SECONDS = 5.0


@dataclass(frozen=True)
class UnfinishedTake:
    """A session on disk that never reached a finalised take."""

    session: Path
    audio: Path
    started_at: datetime | None


def new_session(root: Path, now: datetime | None = None) -> Path:
    """Create a fresh session directory under ``root``."""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%d-%H%M%S-%f")
    session = root / f"{SESSION_PREFIX}{stamp}"
    session.mkdir(parents=True, exist_ok=False)
    return session


def write_meta(
    session: Path,
    *,
    started_at: datetime | None = None,
    sample_rate: int = 16000,
    channels: int = 1,
    sources: list[str] | None = None,
    first_sample_times: dict[str, float] | None = None,
    kind: str = "recording",
) -> Path:
    """Record what is needed to describe a take after a crash.

    ``first_sample_times`` keeps the shared-clock reading of each track's first
    block, which is what lets a recovered take still be aligned instead of
    mixing two tracks that started a second apart.
    """
    payload = {
        "started_at": (started_at or datetime.now(timezone.utc)).isoformat(),
        "sample_rate": int(sample_rate),
        "channels": int(channels),
        "sources": list(sources or []),
        "kind": kind,
        "first_sample_times": {
            str(name): float(value)
            for name, value in (first_sample_times or {}).items()
            if value is not None
        },
    }
    path = Path(session) / META_NAME
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def read_meta(session: Path) -> dict:
    """Best-effort metadata read; a missing or corrupt file yields ``{}``."""
    try:
        raw = json.loads((Path(session) / META_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _started_at(session: Path) -> datetime | None:
    value = read_meta(session).get("started_at")
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def finalize_raw(raw: Path, wav: Path, sample_rate: int = 16000, channels: int = 1) -> Path:
    """Wrap a raw 16-bit PCM capture into a WAV and remove the raw file.

    Capture writes raw samples so a crash cannot leave a half-written WAV header
    behind: raw bytes are valid the instant they land, a header is not.
    """
    raw = Path(raw)
    wav = Path(wav)
    if not raw.is_file():
        raise FileNotFoundError(raw)
    total = raw.stat().st_size
    if total % 2:
        total -= 1  # a torn final sample; the rest is still playable
    if total <= 0:
        raise ValueError("capture contains no samples")
    with raw.open("rb") as source, wave.open(str(wav), "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(sample_rate)
        remaining = total
        while remaining > 0:
            chunk = source.read(min(remaining, 65536))
            if not chunk:
                break
            handle.writeframes(chunk)
            remaining -= len(chunk)
    raw.unlink(missing_ok=True)
    return wav


def mark_finished(session: Path) -> None:
    """Mark a session as filed so recovery never offers it again."""
    try:
        (Path(session) / FINISHED_NAME).touch()
    except OSError:
        return


def _has_audio(session: Path) -> Path | None:
    """The audio file a recovery run should transcribe, if any."""
    system = session / "system.wav"
    if system.is_file() and system.stat().st_size > 44:
        return system
    raw = session / RAW_NAME
    if raw.is_file() and raw.stat().st_size >= 2:
        return raw
    for wav in sorted(session.glob("*.wav")):
        if wav.stat().st_size > 44:
            return wav
    return None


def recover_audio(take: UnfinishedTake, sample_rate: int = 16000) -> Path:
    """Turn an unfinished session into one playable WAV, keeping both tracks.

    A microphone + system-audio take has two halves. Recovering only the system
    track would silently drop the user's own voice, so both are finalised and
    aligned using the first-block readings stored in the session metadata.
    """
    session = take.session
    mic_raw = session / RAW_NAME
    system = session / "system.wav"
    mic: Path | None = None
    if mic_raw.is_file() and mic_raw.stat().st_size >= 2:
        try:
            mic = finalize_raw(mic_raw, session / "mic.wav", sample_rate)
        except (OSError, ValueError):
            mic = None
    system_ok = system.is_file() and system.stat().st_size > 44
    if mic is None and not system_ok:
        raise ValueError("the capture contains no usable audio")
    if mic is not None and system_ok:
        from .system_audio import mix_wavs  # local import: keeps module import acyclic

        readings = [None, None]
        times = read_meta(session).get("first_sample_times")
        if isinstance(times, dict):
            readings = [times.get("microphone"), times.get("system")]
        try:
            offsets = audio_offsets(
                [float(value) if value is not None else None for value in readings], sample_rate
            )
        except (TypeError, ValueError):
            offsets = [0, 0]
        return mix_wavs([mic, system], session / "recovered.wav", offsets=offsets)
    if mic is not None:
        return mic
    return system


def find_unfinished(root: Path) -> list[UnfinishedTake]:
    """Sessions under ``root`` that hold audio but were never filed."""
    root = Path(root)
    if not root.is_dir():
        return []
    takes: list[UnfinishedTake] = []
    try:
        candidates = sorted(root.glob(f"{SESSION_PREFIX}*"))
    except OSError:
        return []
    for session in candidates:
        if not session.is_dir() or (session / FINISHED_NAME).exists():
            continue
        # A dictation take is deleted once its text is delivered and never
        # becomes a note, so offering it for recovery would file it wrongly.
        if read_meta(session).get("kind") == "dictation":
            continue
        audio = _has_audio(session)
        if audio is None:
            continue
        takes.append(UnfinishedTake(session=session, audio=audio, started_at=_started_at(session)))
    takes.sort(key=lambda take: (take.started_at or datetime.min.replace(tzinfo=timezone.utc), take.session.name))
    return takes


def discard(session: Path) -> None:
    shutil.rmtree(Path(session), ignore_errors=True)


def audio_offsets(times: list[float | None], sample_rate: int) -> list[int]:
    """Sample offsets that align each track to the earliest one.

    ``times`` are first-block readings from a shared monotonic clock, one per
    track, in the same order as the tracks. If any reading is missing, or the
    spread looks like a clock mismatch rather than a start-up delay, every
    offset is zero and the tracks are summed as before.
    """
    if not times or any(value is None for value in times):
        return [0 for _ in times]
    known = [float(value) for value in times if value is not None]
    earliest = min(known)
    if max(known) - earliest > MAX_ALIGN_SECONDS:
        return [0 for _ in times]
    offsets: list[int] = []
    for value in known:
        delta = max(0.0, value - earliest)
        offsets.append(int(round(delta * sample_rate)))
    return offsets


def now() -> float:
    """A monotonic reading comparable with the Swift helper's uptime clock.

    On macOS ``time.monotonic()`` is ``clock_gettime(CLOCK_MONOTONIC)``, which
    is ``mach_absolute_time`` in seconds -- the same clock as the helper's
    ``CACurrentMediaTime()``, so readings from the two processes can be
    subtracted.
    """
    return time.monotonic()
