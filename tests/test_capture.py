"""Crash recovery for capture sessions (Stage 1)."""

import json
import wave
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from svara import capture


def _raw(session: Path, samples: int = 160, value: int = 900) -> Path:
    path = session / capture.RAW_NAME
    path.write_bytes(np.full(samples, value, dtype=np.int16).tobytes())
    return path


def test_new_session_lives_under_the_given_root(tmp_path):
    session = capture.new_session(tmp_path)
    assert session.parent == tmp_path
    assert session.name.startswith(capture.SESSION_PREFIX)
    assert session.is_dir()


def test_a_crashed_session_is_offered_for_recovery(tmp_path):
    session = capture.new_session(tmp_path)
    _raw(session)
    capture.write_meta(session, started_at=datetime(2026, 12, 1, 17, 3, tzinfo=timezone.utc))

    unfinished = capture.find_unfinished(tmp_path)

    assert [take.session for take in unfinished] == [session]
    assert unfinished[0].started_at == datetime(2026, 12, 1, 17, 3, tzinfo=timezone.utc)


def test_a_finished_session_is_not_offered_again(tmp_path):
    session = capture.new_session(tmp_path)
    wav = session / "recording.wav"
    capture.finalize_raw(_raw(session), wav)
    capture.mark_finished(session)

    assert capture.find_unfinished(tmp_path) == []


def test_recovery_turns_raw_audio_into_a_playable_wav(tmp_path):
    session = capture.new_session(tmp_path)
    raw = _raw(session, samples=1600)

    wav = capture.finalize_raw(raw, session / "recording.wav")

    with wave.open(str(wav), "rb") as handle:
        assert handle.getframerate() == 16000
        assert handle.getnchannels() == 1
        assert handle.getsampwidth() == 2
        assert handle.getnframes() == 1600
    assert not raw.exists(), "the raw file is consumed by finalising"


def test_an_empty_session_is_not_offered_for_recovery(tmp_path):
    session = capture.new_session(tmp_path)
    _raw(session, samples=0)
    capture.write_meta(session, started_at=datetime.now(timezone.utc))
    assert capture.find_unfinished(tmp_path) == []


# -- alignment -------------------------------------------------------------


def test_offsets_pad_the_later_track():
    # The second track started 0.5 s after the first at 16 kHz, so it is
    # padded by 8000 samples and the first track is not padded at all.
    offsets = capture.audio_offsets([8000.0, 8000.5], sample_rate=16000)
    assert offsets == [0, 8000]


def test_offsets_are_zero_when_one_track_has_no_timestamp():
    assert capture.audio_offsets([None, None], sample_rate=16000) == [0, 0]
    assert capture.audio_offsets([100.0, None], sample_rate=16000) == [0, 0]


def test_offsets_never_go_negative():
    offsets = capture.audio_offsets([5.0, 4.0], sample_rate=16000)
    assert all(value >= 0 for value in offsets)
    assert offsets == [16000, 0]
