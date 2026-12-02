"""Live dictation preview: only text two decodes agree on reaches the pill."""

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pytest
from PySide6.QtCore import QCoreApplication

from svara import partials as partials_module
from svara.partials import PartialStreamer, confirmed_prefix, preview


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
    def __init__(self, samples: int) -> None:
        self._samples = samples

    def recent_audio(self, seconds: float = 15.0) -> np.ndarray:
        return np.zeros(self._samples, dtype=np.int16)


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
