"""Live partial text while an utterance is still being spoken.

The preview lives in the floating pill and nowhere else: nothing is typed into
the target app until the take ends and the batch pass produces the final string.
Two decodes of the same growing audio never agree word-for-word, so only the
prefix they both produced is shown (LocalAgreement-2). That way the pill never
displays text the next decode takes back, which reads as the app changing its
mind mid-sentence.

Cost, measured on this machine: one MLX Whisper decode is ~990 ms whatever the
buffer length, so a partial cannot appear sooner than that. The pill therefore
targets ~1.3 s for its first line, not the 700 ms the plan asked for, which the
model cannot reach (see PLAN.md, Stage 4).
"""

from __future__ import annotations

import os
import tempfile
import time
import wave
from pathlib import Path

import numpy as np
from PySide6.QtCore import QCoreApplication, QObject, QThread, QTimer, Signal

#: How much audio a partial decode looks at. Whisper's window is 30 s; keeping
#: this shorter means a partial costs the same fixed ~1 s but stays current.
WINDOW_SECONDS = 15.0
#: Delay between attempts. A decode takes ~1 s, so this is effectively "as often
#: as one finishes without ever queueing a second".
INTERVAL_MS = 700
#: Previews stay off for the first seconds of a take. A decode in flight when the
#: user stops costs ~0.92 s on the final paste (1.12 s -> 2.05 s, measured), which
#: would double the wait on a short utterance -- the one case where the latency
#: bar matters. A take long enough to want a preview is long enough to absorb it.
PREVIEW_AFTER_SECONDS = 4.0
#: RMS below which the recent audio counts as silence. A silent buffer is not
#: free: Whisper falls back through every temperature when a window has no
#: speech, and one preview then holds the MLX thread for 5-6 s (measured), which
#: the final paste has to wait behind. Nothing to show, so do not decode.
SILENCE_RMS = 0.003
#: Only the tail is checked, because the question is "is the user speaking now".
SILENCE_TAIL_SECONDS = 2.0
#: Words shown in the pill. More than this does not fit and the user is looking
#: at their own app, not at a paragraph.
PREVIEW_WORDS = 12


def confirmed_prefix(previous: str, current: str) -> str:
    """The words both decodes agree on, from the start of the utterance."""
    old = previous.split()
    new = current.split()
    agreed = 0
    while agreed < min(len(old), len(new)) and old[agreed] == new[agreed]:
        agreed += 1
    return " ".join(new[:agreed])


def is_silent(samples, sample_rate: int) -> bool:
    """True when the tail of the buffer holds no audible signal."""
    tail = samples[-int(sample_rate * SILENCE_TAIL_SECONDS) :]
    if tail.size == 0:
        return True
    values = tail.astype(np.float32) / 32768.0
    return float(np.sqrt((values * values).mean())) < SILENCE_RMS


def preview(text: str, words: int = PREVIEW_WORDS) -> str:
    """The tail of the text, so the newest words are what the pill shows."""
    parts = text.split()
    if len(parts) <= words:
        return " ".join(parts)
    return "… " + " ".join(parts[-words:])


class _PartialWorker(QThread):
    """Decode one buffer off the UI thread."""

    done = Signal(str)

    def __init__(self, transcriber, samples: np.ndarray, options: dict, sample_rate: int, parent=None) -> None:
        super().__init__(parent)
        self._transcriber = transcriber
        self._samples = samples
        self._options = dict(options)
        self._sample_rate = sample_rate

    def run(self) -> None:  # noqa: D401 - Qt override
        handle, name = tempfile.mkstemp(prefix="svara-partial-", suffix=".wav")
        os.close(handle)
        path = Path(name)
        try:
            with wave.open(str(path), "wb") as wav:
                wav.setnchannels(1)
                wav.setsampwidth(2)
                wav.setframerate(self._sample_rate)
                wav.writeframes(np.ascontiguousarray(self._samples, dtype=np.int16).tobytes())
            text = self._transcriber.transcribe(path, **self._options)
        except Exception:  # noqa: BLE001 - a partial is best-effort by definition
            text = ""
        finally:
            path.unlink(missing_ok=True)
        self.done.emit(text or "")


class PartialStreamer(QObject):
    """Drive the pill's live text while a dictation take is running.

    One decode at a time, always of the most recent audio: if a decode is still
    running when the next tick fires, the tick is skipped rather than queued, so
    the final batch pass is never stuck behind a backlog of stale previews.
    """

    text_changed = Signal(str)

    def __init__(self, sample_rate: int = 16000, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._sample_rate = sample_rate
        self._transcriber = None
        self._recorder = None
        self._options: dict = {}
        #: Decodes in flight. Deliberately a counter, not a reference to the
        #: worker: a finished QThread is deleteLater()-ed, and touching the
        #: surviving Python wrapper raises "Internal C++ object already deleted"
        #: inside the timer slot, which silently kills the preview.
        self._in_flight = 0
        self._previous = ""
        self._latest = ""
        self._started_at = 0.0
        self._timer = QTimer(self)
        self._timer.setInterval(INTERVAL_MS)
        self._timer.timeout.connect(self._tick)

    @property
    def running(self) -> bool:
        return self._timer.isActive()

    def start(self, transcriber, recorder, options: dict | None = None) -> None:
        if self.running:
            return
        self._transcriber = transcriber
        self._recorder = recorder
        self._options = dict(options or {})
        # One temperature: a preview must not spend 6 s walking Whisper's
        # fallback ladder on a window that turns out to be noise.
        self._options["temperature"] = 0.0
        self._previous = ""
        self._latest = ""
        self._in_flight = 0
        self._started_at = time.monotonic()
        self._timer.start()

    def stop(self) -> None:
        self._timer.stop()
        self._transcriber = None
        self._recorder = None
        self._latest = ""

    def wait_for_idle(self, timeout_ms: int = 5000) -> None:
        """Let an in-flight decode finish (used by tests and by shutdown)."""
        deadline = time.monotonic() + timeout_ms / 1000.0
        while self._in_flight and time.monotonic() < deadline:
            QCoreApplication.processEvents()
            time.sleep(0.01)

    def _tick(self) -> None:
        if self._transcriber is None or self._recorder is None:
            return
        if time.monotonic() - self._started_at < PREVIEW_AFTER_SECONDS:
            return
        if self._in_flight:
            return  # one decode at a time; never queue a stale preview
        samples = self._recent_samples()
        if samples.size < self._sample_rate // 2:
            return  # less than half a second of audio: nothing to decode yet
        if is_silent(samples, self._sample_rate):
            return  # a silent window costs 5-6 s to decode and yields nothing
        worker = _PartialWorker(self._transcriber, samples, self._options, self._sample_rate, self)
        worker.done.connect(self._on_text)
        worker.finished.connect(worker.deleteLater)
        self._in_flight += 1
        worker.start()

    def _recent_samples(self) -> np.ndarray:
        getter = getattr(self._recorder, "recent_audio", None)
        if getter is None:
            return np.zeros(0, dtype=np.int16)
        try:
            return getter(WINDOW_SECONDS)
        except Exception:  # noqa: BLE001 - a preview must never break a take
            return np.zeros(0, dtype=np.int16)

    def _on_text(self, text: str) -> None:
        self._in_flight = max(0, self._in_flight - 1)
        if not text.strip():
            return
        self._latest = confirmed_prefix(self._previous, text.strip())
        self._previous = text.strip()
        if self._latest:
            self.text_changed.emit(preview(self._latest))
