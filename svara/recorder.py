"""Microphone recording through PortAudio (``sounddevice``).

ffmpeg's avfoundation input on this macOS build delivers only a fraction of the
captured samples (an 8 s take produced ~2.2 s of audio), so capture goes
through PortAudio/CoreAudio instead, which records the full duration. ffmpeg is
still used by the transcriber for format conversion.

Takes are written to a private temporary directory and copied into the app's
recordings folder before transcription, so a later failure can never lose the
audio.
"""

from __future__ import annotations

import collections
import queue
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from . import capture

MICROPHONE_DENIED_MESSAGE = (
    "Microphone access denied. Allow it in System Settings > Privacy & Security > "
    "Microphone, then try again."
)

SAMPLE_RATE = 16000
CHANNELS = 1
MIN_FREE_BYTES = 200 * 1024 * 1024


class RecorderError(RuntimeError):
    """Recording could not start, stop, or produced no usable audio."""


def _device_selector(device: str):
    """PortAudio wants an int index or a name; settings store indices as text."""
    selector = (device or "").strip()
    if not selector:
        return None
    return int(selector) if selector.isdigit() else selector


def _open_stream(samplerate: int, channels: int, callback, device: str = "") -> object:  # type: ignore[no-untyped-def]
    """Open and start a PortAudio input stream (monkeypatched in tests)."""
    try:
        import sounddevice as sd
    except ImportError as error:
        raise RecorderError(
            "Recording needs the sounddevice package. Run: pip install sounddevice"
        ) from error
    kwargs = {"samplerate": samplerate, "channels": channels, "dtype": "int16", "callback": callback}
    selector = _device_selector(device)
    if selector is not None:
        kwargs["device"] = selector
    stream = sd.InputStream(**kwargs)
    stream.start()
    return stream


def _permission_message(detail: str) -> str:
    lowered = detail.lower()
    if "permission" in lowered or "denied" in lowered or "not permitted" in lowered or "-9986" in lowered:
        return MICROPHONE_DENIED_MESSAGE
    return f"Could not start the microphone: {detail}"


class Recorder:
    """Captures one take, streaming it to disk as a 16 kHz mono WAV.

    Samples reach disk while the take is still running, so a crash leaves
    recoverable audio instead of losing everything held in memory. Capture is
    written as raw PCM and wrapped into a WAV on stop: raw bytes are valid the
    moment they land, a half-written WAV header is not.
    """

    def __init__(self, sample_rate: int = SAMPLE_RATE, channels: int = CHANNELS, input_device: str = "") -> None:
        self._sample_rate = sample_rate
        self._channels = channels
        self._input_device = (input_device or "").strip()
        self._stream = None
        self._status = ""
        self._session: Path | None = None
        self._raw_path: Path | None = None
        self._raw_file = None
        self._queue: queue.Queue = queue.Queue()
        self._writer: threading.Thread | None = None
        self._write_error = ""
        self._samples = 0
        self._sumsq = 0.0
        #: Recent PCM, so a live preview can decode what was just said without
        #: re-reading the file being written to.
        self._recent: collections.deque = collections.deque()
        self._recent_samples = 0
        self._recent_limit = int(30 * sample_rate)
        self._recent_lock = threading.Lock()
        self._output: Path | None = None
        self._started_at: float | None = None
        self._default_root: Path | None = None
        self.first_sample_time: float | None = None
        self.last_rms = 0.0

    # -- state -------------------------------------------------------------

    @property
    def is_recording(self) -> bool:
        return self._stream is not None

    @property
    def started_at(self) -> float | None:
        return self._started_at

    def elapsed_seconds(self) -> float:
        if self._started_at is None:
            return 0.0
        return max(0.0, time.monotonic() - self._started_at)

    # -- capture -----------------------------------------------------------

    def set_default_root(self, root: Path | None) -> None:
        """Where takes are staged when no directory is passed explicitly."""
        self._default_root = Path(root) if root is not None else None

    def start(self, directory: Path | None = None, kind: str = "recording") -> Path:
        if self._stream is not None:
            raise RecorderError("Recording already in progress")
        if directory is not None:
            session = Path(directory)
            try:
                session.mkdir(parents=True, exist_ok=True)
            except OSError as error:
                raise RecorderError(f"Could not create a capture session: {error}") from error
        else:
            try:
                session = capture.new_session(self._default_root or Path(tempfile.gettempdir()))
            except OSError as error:
                raise RecorderError(f"Could not create a capture session: {error}") from error
        self._session = session
        self._output = session / f"recording-{int(time.time() * 1000)}.wav"
        self._raw_path = session / capture.RAW_NAME
        self._status = ""
        self._write_error = ""
        self._samples = 0
        self._sumsq = 0.0
        with self._recent_lock:
            self._recent.clear()
            self._recent_samples = 0
        self._queue = queue.Queue()
        self.first_sample_time = None
        try:
            free = shutil.disk_usage(session).free
        except OSError:
            free = 0
        if free and free < MIN_FREE_BYTES:
            self._cleanup_session()
            raise RecorderError(
                f"Not enough free disk space to record: {free / 1e6:.0f} MB available, need 200 MB."
            )
        try:
            self._raw_file = self._raw_path.open("wb")
        except OSError as error:
            self._cleanup_session()
            raise RecorderError(f"Could not open the recording file: {error}") from error
        self._writer = threading.Thread(target=self._drain, name="svara-capture", daemon=True)
        self._writer.start()

        def callback(indata, _frames, _time_info, status) -> None:  # noqa: ANN001 - PortAudio API
            if status:
                self._status = str(status)
            if self.first_sample_time is None:
                self.first_sample_time = capture.now()
            # Never touch the disk from the audio callback: queue the block and
            # let the writer thread stream it, so a slow write cannot cause an
            # input overrun.
            self._queue.put(indata.copy())

        try:
            self._stream = _open_stream(self._sample_rate, self._channels, callback, self._input_device)
        except RecorderError:
            self._abandon_capture()
            raise
        except Exception as error:  # noqa: BLE001 - PortAudio raises its own error type
            self._abandon_capture()
            raise RecorderError(_permission_message(str(error))) from error

        self._started_at = time.monotonic()
        try:
            capture.write_meta(
                session,
                started_at=datetime.now(timezone.utc),
                sample_rate=self._sample_rate,
                channels=self._channels,
                sources=["microphone"],
                kind=kind,
            )
        except OSError:
            # Metadata is only needed to describe a recovered take; losing it
            # must not fail a recording that is otherwise running fine.
            pass
        return self._output

    def stop(self) -> Path:
        stream, self._stream = self._stream, None
        output = self._output
        raw = self._raw_path
        if stream is None or output is None or raw is None:
            raise RecorderError("Not recording")
        self._close_stream(stream)
        self._started_at = None
        self._finish_writer()
        if self._samples == 0:
            detail = f" ({self._status})" if self._status else ""
            self._cleanup_session()
            raise RecorderError(f"Recording failed: no audio was captured{detail}")
        self.last_rms = float(np.sqrt(self._sumsq / self._samples))
        try:
            capture.finalize_raw(raw, output, self._sample_rate, self._channels)
        except (OSError, ValueError) as error:
            detail = f" ({self._write_error})" if self._write_error else ""
            raise RecorderError(f"Could not write the recording: {error}{detail}") from error
        return output

    def recent_audio(self, seconds: float = 15.0) -> np.ndarray:
        """The most recent ``seconds`` of captured audio, for a live preview."""
        wanted = max(0, int(seconds * self._sample_rate))
        with self._recent_lock:
            blocks = list(self._recent)
        if not blocks:
            return np.zeros(0, dtype=np.int16)
        samples = np.concatenate(blocks)
        return samples[-wanted:] if wanted and samples.size > wanted else samples

    def cancel(self) -> None:
        stream, self._stream = self._stream, None
        self._started_at = None
        if stream is not None:
            self._close_stream(stream)
        self._abandon_capture()
        self._output = None

    # -- streaming ---------------------------------------------------------

    def _drain(self) -> None:
        """Write queued blocks to disk and accumulate the RMS as they arrive."""
        handle = self._raw_file
        while True:
            block = self._queue.get()
            if block is None:
                break
            if handle is None:
                continue
            try:
                handle.write(np.ascontiguousarray(block, dtype=np.int16).tobytes())
                # Flush per block: the whole point is that the audio is on disk
                # while the take is still running, not in a buffer at crash time.
                handle.flush()
            except (OSError, ValueError) as error:
                self._write_error = str(error)
                continue
            if block.size:
                flat = block.reshape(-1)
                values = flat.astype(np.float64) / 32768.0
                self._samples += int(values.size)
                self._sumsq += float(values @ values)
                with self._recent_lock:
                    self._recent.append(flat.copy())
                    self._recent_samples += int(flat.size)
                    while self._recent_samples > self._recent_limit and self._recent:
                        self._recent_samples -= int(self._recent.popleft().size)
        if handle is not None:
            try:
                handle.flush()
            except OSError:
                pass

    def _finish_writer(self) -> None:
        writer, self._writer = self._writer, None
        if writer is not None:
            self._queue.put(None)
            writer.join(timeout=10)
        handle, self._raw_file = self._raw_file, None
        if handle is not None:
            try:
                handle.flush()
                handle.close()
            except OSError:
                pass

    def _abandon_capture(self) -> None:
        self._finish_writer()
        self._cleanup_session()

    def _cleanup_session(self) -> None:
        session, self._session = self._session, None
        self._raw_path = None
        if session is not None and session.exists():
            shutil.rmtree(session, ignore_errors=True)

    # -- internals ---------------------------------------------------------

    @staticmethod
    def _close_stream(stream) -> None:  # type: ignore[no-untyped-def]
        try:
            stream.stop()
        except Exception:  # noqa: BLE001 - already stopped
            pass
        try:
            stream.close()
        except Exception:  # noqa: BLE001 - already closed
            pass

    def cleanup_after_persist(self, recorded_path: Path) -> None:
        """Discard the capture session once the take has been filed."""
        parent = Path(recorded_path).parent
        if self._session is not None and parent == self._session:
            capture.mark_finished(parent)
            self._cleanup_session()

    def set_input_device(self, device: str) -> None:
        self._input_device = (device or "").strip()


def cleanup_stale_temp_dirs(max_age_hours: float = 24.0) -> int:
    """Remove abandoned ``svara-*`` take directories from previous crashes."""
    root = Path(tempfile.gettempdir())
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    try:
        candidates = list(root.glob("svara-*"))
    except OSError:
        return 0
    for path in candidates:
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def persist_recording(source: Path, directory: Path, now: datetime | None = None) -> Path:
    """Copy a finished take into durable storage and return the new path."""
    source = Path(source)
    directory = Path(directory)
    if not source.is_file() or source.stat().st_size <= 0:
        raise RecorderError("Recording file is empty or unavailable")
    directory.mkdir(parents=True, exist_ok=True)
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H-%M-%S-%f")
    destination = directory / f"recording-{stamp}.wav"
    suffix = 1
    while destination.exists():
        destination = directory / f"recording-{stamp}-{suffix}.wav"
        suffix += 1
    shutil.copyfile(source, destination)
    if destination.stat().st_size <= 0:
        destination.unlink(missing_ok=True)
        raise RecorderError("Recording copy is empty")
    return destination
