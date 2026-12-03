import wave
from pathlib import Path

import numpy as np
import pytest

from svara import system_audio
from svara.settings import Settings
from svara.system_audio import SystemAudioError, mix_wavs


def _write(path: Path, samples) -> None:
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16000)
        handle.writeframes(np.array(samples, dtype=np.int16).tobytes())


def test_mix_wavs_sums_and_pads(tmp_path):
    first = tmp_path / "first.wav"
    second = tmp_path / "second.wav"
    output = tmp_path / "mixed.wav"
    _write(first, [1000, -1000, 2000])
    _write(second, [500, 500])
    mix_wavs([first, second], output)
    with wave.open(str(output)) as handle:
        samples = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)
    assert samples.tolist() == [1500, -500, 2000]


def test_mix_wavs_clips(tmp_path):
    first = tmp_path / "a.wav"
    second = tmp_path / "b.wav"
    output = tmp_path / "mixed.wav"
    _write(first, [30000, -30000])
    _write(second, [10000, -10000])
    mix_wavs([first, second], output)
    with wave.open(str(output)) as handle:
        samples = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)
    assert samples.tolist() == [32767, -32768]


def test_mix_wavs_rejects_wrong_format(tmp_path):
    path = tmp_path / "odd.wav"
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(2)
        handle.setsampwidth(2)
        handle.setframerate(44100)
        handle.writeframes(b"\x00\x00" * 8)
    with pytest.raises(SystemAudioError):
        mix_wavs([path], tmp_path / "out.wav")


def test_helper_path_missing_in_empty_bundle(monkeypatch, tmp_path):
    monkeypatch.setattr(system_audio, "helper_path", lambda: None)
    monkeypatch.setattr(system_audio.sys, "platform", "darwin")
    assert system_audio.available() is False


def test_audio_source_defaults_and_validation():
    assert Settings().audio_source == "microphone"
    assert Settings.from_dict({"audio_source": "both"}).audio_source == "both"
    assert Settings.from_dict({"audio_source": "nonsense"}).audio_source == "microphone"


# -- Stage 1: alignment ----------------------------------------------------
#
# The mic and the ScreenCaptureKit helper start at different moments, so the
# mix has to pad the later track instead of summing both from index 0.


def test_mix_wavs_aligns_tracks_by_sample_offset(tmp_path):
    first = tmp_path / "mic.wav"
    second = tmp_path / "system.wav"
    output = tmp_path / "mixed.wav"
    _write(first, [100, 200, 300, 400])
    _write(second, [1000, 2000])
    mix_wavs([first, second], output, offsets=[0, 2])
    with wave.open(str(output)) as handle:
        samples = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)
    assert samples.tolist() == [100, 200, 1300, 2400]


def test_mix_wavs_rejects_a_mismatched_offset_count(tmp_path):
    path = tmp_path / "a.wav"
    _write(path, [1, 2])
    with pytest.raises(SystemAudioError):
        mix_wavs([path], tmp_path / "out.wav", offsets=[0, 5])


def test_first_buffer_time_is_read_from_the_helper_output():
    from svara.system_audio import parse_first_buffer_time

    output = [
        "screen capture access=true",
        "first-buffer 7412.5321",
        "recording",
    ]
    assert parse_first_buffer_time(output) == pytest.approx(7412.5321)
    assert parse_first_buffer_time(["first-buffer not-a-number"]) is None
    assert parse_first_buffer_time([]) is None


# -- the call site and the signature have to agree -------------------------
#
# main_window passes the capture session to start(); the class only took it in
# __init__, so every "Record from: System/Both" take raised TypeError *after*
# the microphone had already opened.


def test_start_accepts_a_capture_session(monkeypatch, tmp_path):
    import io

    class FakeProcess:
        def __init__(self, args, **kwargs):
            self.args = args
            self.stderr = io.StringIO("screen capture access=true\nfirst-buffer 1.5\nrecording\n")
            self.returncode = None

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

    monkeypatch.setattr(system_audio, "available", lambda: True)
    monkeypatch.setattr(system_audio.time, "sleep", lambda _s: None)
    monkeypatch.setattr(system_audio.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(system_audio, "helper_path", lambda: tmp_path / "helper")

    session = tmp_path / "svara-session"
    recorder = system_audio.SystemAudioRecorder(helper=tmp_path / "helper")
    path = recorder.start(directory=session)

    assert path.parent == session, "system audio must join the take's session"
    assert path == session / "system.wav"
    assert session.is_dir()
    recorder.cleanup()
    assert session.is_dir(), "a caller's session is never deleted by the recorder"


def test_start_without_a_directory_uses_its_own(tmp_path, monkeypatch):
    import io

    class FakeProcess:
        def __init__(self, args, **kwargs):
            self.args = args
            self.stderr = io.StringIO("recording\n")
            self.returncode = None

        def poll(self):
            return None

        def terminate(self):
            pass

        def kill(self):
            pass

        def wait(self, timeout=None):
            self.returncode = 0
            return 0

    monkeypatch.setattr(system_audio, "available", lambda: True)
    monkeypatch.setattr(system_audio.time, "sleep", lambda _s: None)
    monkeypatch.setattr(system_audio.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(system_audio, "helper_path", lambda: tmp_path / "helper")

    recorder = system_audio.SystemAudioRecorder(helper=tmp_path / "helper")
    path = recorder.start()
    assert path.parent.name.startswith("svara-system-")
    session = path.parent
    recorder.cleanup()
    assert not session.exists(), "a directory the recorder owns is removed on cleanup"
