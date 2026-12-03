"""Live dictation preview: only text two decodes agree on reaches the pill."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication
from PySide6.QtTest import QTest

from svara import partials as partials_module
from svara.partials import PartialStreamer, confirmed_prefix, is_silent, preview


@pytest.fixture(scope="module")
def app():
    return QCoreApplication.instance() or QCoreApplication([])


# -- agreement -------------------------------------------------------------


def test_words_both_decodes_agree_on_are_confirmed():
    assert confirmed_prefix("we shipped it", "we shipped it today") == "we shipped it"


def test_a_retracted_word_is_never_emitted():
    # The second decode changed "their" to "there", so nothing past "put" holds.
    assert confirmed_prefix("we put their", "we put there") == "we put"


def test_agreement_survives_a_rewritten_tail():
    assert confirmed_prefix("hello my name is", "hello my name is Sam") == "hello my name is"


def test_first_decode_confirms_nothing_against_the_next():
    assert confirmed_prefix("", "hello there") == ""


def test_disagreeing_decodes_confirm_nothing():
    assert confirmed_prefix("completely different", "nothing alike") == ""


# -- preview ---------------------------------------------------------------


def test_preview_keeps_the_newest_words():
    text = " ".join(f"word{i}" for i in range(20))
    shown = preview(text, words=5)
    assert shown.endswith("word19")
    assert shown.startswith("…")


def test_short_text_is_shown_whole():
    assert preview("just a few words", words=12) == "just a few words"


# -- streaming -------------------------------------------------------------


class FakeRecorder:
    """Audible by default: silence is now skipped before any decode."""

    def __init__(self, samples: int, value: int = 9000) -> None:
        self._samples = samples
        self._value = value

    def recent_audio(self, seconds: float = 15.0) -> np.ndarray:
        return np.full(self._samples, self._value, dtype=np.int16)


class SilentRecorder(FakeRecorder):
    def __init__(self, samples: int) -> None:
        super().__init__(samples, value=0)


class FakeTranscriber:
    def __init__(self, answers) -> None:
        self.answers = list(answers)
        self.calls = 0

    def transcribe(self, path, **options):  # noqa: ANN001, ANN003 - matches Transcriber.transcribe
        self.calls += 1
        return self.answers.pop(0) if self.answers else ""


def _streamer(app, recorder, transcriber, monkeypatch=None):
    if monkeypatch is not None:
        # The production default withholds previews for the first seconds; the
        # streaming tests are about decode behaviour, not that delay.
        monkeypatch.setattr(partials_module, "PREVIEW_AFTER_SECONDS", 0.0)
    streamer = PartialStreamer(sample_rate=16000)
    seen: list[str] = []
    streamer.text_changed.connect(seen.append)
    streamer.start(transcriber, recorder, {})
    return streamer, seen


def test_no_decode_before_half_a_second_of_audio(app, monkeypatch):
    transcriber = FakeTranscriber(["hello"])
    streamer, seen = _streamer(app, FakeRecorder(samples=4000), transcriber, monkeypatch)
    streamer._tick()  # 0.25 s captured
    streamer.wait_for_idle()
    app.processEvents()
    assert transcriber.calls == 0
    assert seen == []


def test_the_pill_only_shows_confirmed_text(app, monkeypatch):
    transcriber = FakeTranscriber(["hello there my", "hello there my friend"])
    streamer, seen = _streamer(app, FakeRecorder(samples=32000), transcriber, monkeypatch)

    streamer._tick()
    streamer.wait_for_idle()
    app.processEvents()
    streamer._tick()
    streamer.wait_for_idle()
    app.processEvents()

    # The first decode agrees with nothing before it; the second confirms the
    # first three words and adds only what both share.
    assert seen[-1] == "hello there my"


def test_stop_halts_the_preview(app, monkeypatch):
    transcriber = FakeTranscriber(["hello there"])
    streamer, _seen = _streamer(app, FakeRecorder(samples=32000), transcriber, monkeypatch)
    streamer.stop()
    assert streamer.running is False
    streamer._tick()
    streamer.wait_for_idle()
    assert transcriber.calls == 0


def test_a_failing_decode_does_not_break_the_take(app, monkeypatch):
    class Broken:
        def transcribe(self, path, **options):  # noqa: ANN001, ANN003
            raise RuntimeError("model exploded")

    streamer, seen = _streamer(app, FakeRecorder(samples=32000), Broken(), monkeypatch)
    streamer._tick()
    streamer.wait_for_idle()
    app.processEvents()
    assert seen == []


def test_no_preview_during_the_first_seconds_of_a_take(app, monkeypatch):
    """A preview in flight costs the final paste ~0.92 s, so short utterances
    must never start one."""
    assert partials_module.PREVIEW_AFTER_SECONDS >= 2.0
    transcriber = FakeTranscriber(["hello there"])
    streamer, _seen = _streamer(app, FakeRecorder(samples=32000), transcriber)
    streamer._tick()  # 0 s into the take
    streamer.wait_for_idle()
    assert transcriber.calls == 0, "a short utterance must not start a preview"

    # After the delay has passed the preview does run.
    streamer._started_at -= partials_module.PREVIEW_AFTER_SECONDS + 0.1
    streamer._tick()
    streamer.wait_for_idle()
    assert transcriber.calls == 1
    streamer.stop()


def test_a_second_tick_survives_the_first_worker_being_deleted(app, monkeypatch):
    """Regression: a finished QThread is deleteLater()-ed, and touching the
    surviving wrapper raised "Internal C++ object already deleted" inside the
    timer slot. That killed the preview after its first decode, silently."""
    transcriber = FakeTranscriber(["hello there my", "hello there my friend"])
    streamer, seen = _streamer(app, FakeRecorder(samples=96000), transcriber, monkeypatch)

    streamer._tick()
    # Let the worker finish and be deleted *without* clearing the reference the
    # way wait_for_idle does -- this is what production does.
    for _ in range(50):
        app.processEvents()
        QTest.qWait(10)
        if streamer._in_flight == 0:
            break
    assert streamer._in_flight == 0

    streamer._tick()  # must not raise
    streamer.wait_for_idle()
    app.processEvents()
    assert transcriber.calls == 2
    assert seen, "the second decode has to be able to confirm text"


def test_in_flight_never_goes_negative(app, monkeypatch):
    transcriber = FakeTranscriber(["a b c"])
    streamer, _seen = _streamer(app, FakeRecorder(samples=96000), transcriber, monkeypatch)
    streamer._on_text("")  # a stray signal must not corrupt the counter
    assert streamer._in_flight == 0


# -- silence ---------------------------------------------------------------


def test_silence_is_recognised_from_the_tail():
    quiet = np.zeros(32000, dtype=np.int16)
    assert is_silent(quiet, 16000) is True
    loud = np.full(32000, 8000, dtype=np.int16)
    assert is_silent(loud, 16000) is False


def test_a_loud_past_with_a_silent_tail_is_silent():
    import numpy as np  # local import keeps the module import list honest

    samples = np.concatenate([np.full(32000, 12000, dtype=np.int16), np.zeros(32000, dtype=np.int16)])
    assert is_silent(samples, 16000) is True, "the question is whether the user is speaking now"


def test_a_silent_buffer_is_never_decoded(app, monkeypatch):
    """A silent window makes Whisper run its whole temperature fallback chain,
    which costs 5-6 s of the one MLX thread the final paste also needs."""
    transcriber = FakeTranscriber(["should not be called"])
    streamer, _seen = _streamer(app, SilentRecorder(samples=96000), transcriber, monkeypatch)
    streamer._tick()
    streamer.wait_for_idle()
    assert transcriber.calls == 0


def test_speech_is_still_decoded(app, monkeypatch):
    transcriber = FakeTranscriber(["hello there"])
    streamer, _seen = _streamer(app, FakeRecorder(samples=96000), transcriber, monkeypatch)
    streamer._tick()
    streamer.wait_for_idle()
    assert transcriber.calls == 1
