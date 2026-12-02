#!/usr/bin/env python3
"""Compare the speech models Svara can run, on real recordings.

This exists to answer one question with evidence: does moving the transcription
off Whisper cost or buy accuracy, and what does it cost in wall clock? It prints
the transcripts side by side rather than scoring them — there is no
ground-truth transcript for these recordings, so a WER number here would only
measure agreement with whichever backend you declared correct.

    python3 scripts/bench_models.py --recordings-dir /Volumes/personal/meetings/recordings
    python3 scripts/bench_models.py --max-seconds 300 --limit 4

Backends:
    whisper-mlx    the current dictation path: MLX, greedy, no timestamps
    whisper-cpu    the current meeting path: CTranslate2, beam 5, VAD
    fluid-pro      Fluid Speech Pro 8-bit on MLX (chunked for long audio)
    fluid-clean    the same, with filler words and stutters removed
"""

from __future__ import annotations

import argparse
import glob
import os
import sys
import time
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEFAULT_RECORDINGS = "/Volumes/personal/meetings/recordings"
#: Long audio is decoded in windows: a single pass over a long file asks Metal
#: for a buffer larger than it will grant (measured: 11.8 GB requested for a
#: one-hour take).
CHUNK_SECONDS = 120.0


def wav_seconds(path: Path) -> float:
    with wave.open(str(path), "rb") as handle:
        rate = handle.getframerate() or 1
        return handle.getnframes() / float(rate)


def peak(path: Path) -> int:
    with wave.open(str(path), "rb") as handle:
        samples = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)
    return int(np.abs(samples).max()) if samples.size else 0


def pick_files(directory: str, limit: int, max_seconds: float, min_peak: int, longest_first: bool) -> list[Path]:
    """Real speech only: a near-silent take says nothing about accuracy."""
    files = []
    for name in glob.glob(os.path.join(directory, "*.wav")):
        path = Path(name)
        seconds = wav_seconds(path)
        if not 0 < seconds <= max_seconds:
            continue
        if peak(path) < min_peak:
            continue
        files.append(path)
    files.sort(key=wav_seconds, reverse=longest_first)
    return files[:limit]


class FluidBackend:
    """Fluid Speech Pro on MLX, through the loader the model repository ships."""

    def __init__(self, clean: bool = False) -> None:
        self.clean = clean
        self.name = "fluid-clean" if clean else "fluid-pro"
        self._model = None
        self._snapshot = None

    def _snapshot_dir(self) -> Path:
        from huggingface_hub import snapshot_download

        return Path(
            snapshot_download(
                repo_id="FluidVoice-Labs/fluid-speech-pro-mlx",
                cache_dir=str(Path(os.environ.get("HF_HOME", Path.home() / ".cache/huggingface")) / "hub"),
                allow_patterns=[
                    "model.8bit.safetensors",
                    "clean-mode.safetensors",
                    "config.json",
                    "fluid_speech_mlx.py",
                ],
            )
        )

    def warm(self) -> None:
        if self._model is not None:
            return
        self._snapshot = self._snapshot_dir()
        sys.path.insert(0, str(self._snapshot))
        from fluid_speech_mlx import load  # noqa: PLC0415 - needs the snapshot on sys.path

        self._model = load(str(self._snapshot), bits=8, clean_mode=self.clean)

    def transcribe(self, path: Path) -> str:
        self.warm()
        result = self._model.transcribe(str(path), chunk_duration=CHUNK_SECONDS)
        return (result.text or "").strip()


class WhisperBackend:
    def __init__(self, backend: str) -> None:
        self.backend = backend
        self.name = f"whisper-{backend}"
        self._transcriber = None

    def warm(self) -> None:
        if self._transcriber is None:
            from svara.settings import Settings  # noqa: PLC0415 - script-only import
            from svara.transcriber import Transcriber  # noqa: PLC0415

            settings = Settings.load(ROOT / "settings.json") if (ROOT / "settings.json").exists() else Settings()
            self._transcriber = Transcriber(
                model_repo=settings.model_repo,
                cache_dir=settings.stt_cache_dir,
                backend=self.backend,
            )
            self._transcriber.preload()

    def transcribe(self, path: Path) -> str:
        self.warm()
        if self.backend == "mlx":
            # Exactly what dictation asks for today.
            return self._transcriber.transcribe(path, language="en", without_timestamps=True).strip()
        # Exactly what meetings ask for today.
        return self._transcriber.transcribe(path, allow_gpu=False).strip()


def _warm_up_clip() -> Path:
    import tempfile

    handle, name = tempfile.mkstemp(prefix="svara-bench-warmup-", suffix=".wav")
    os.close(handle)
    path = Path(name)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(16000)
        wav.writeframes(np.zeros(16000, dtype=np.int16).tobytes())
    return path


def build_backends(names: list[str]) -> list[object]:
    registry = {
        "whisper-mlx": lambda: WhisperBackend("mlx"),
        "whisper-cpu": lambda: WhisperBackend("cpu"),
        "fluid-pro": lambda: FluidBackend(clean=False),
        "fluid-clean": lambda: FluidBackend(clean=True),
    }
    return [registry[name]() for name in names]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--recordings-dir", default=DEFAULT_RECORDINGS)
    parser.add_argument("--limit", type=int, default=4, help="how many files to compare")
    parser.add_argument("--max-seconds", type=float, default=300.0, help="skip longer files (CPU beam-5 is slow)")
    parser.add_argument(
        "--backends",
        default="whisper-mlx,whisper-cpu,fluid-pro,fluid-clean",
        help="comma-separated subset of whisper-mlx, whisper-cpu, fluid-pro, fluid-clean",
    )
    parser.add_argument("--min-peak", type=int, default=1000, help="skip near-silent takes")
    parser.add_argument("--shortest-first", action="store_true", help="default is longest first")
    parser.add_argument("--report", help="write the full side-by-side report here")
    args = parser.parse_args(argv)

    files = pick_files(
        args.recordings_dir, args.limit, args.max_seconds, args.min_peak, not args.shortest_first
    )
    if not files:
        print(f"No .wav files under {args.recordings_dir} shorter than {args.max_seconds}s")
        return 1
    backends = build_backends([name.strip() for name in args.backends.split(",") if name.strip()])

    print(f"Comparing {len(files)} recordings across {len(backends)} backends\n")
    warm_file = _warm_up_clip()
    for backend in backends:
        started = time.monotonic()
        backend.warm()
        # The first real transcribe materialises buffers the loader does not, so
        # warm that too or the first file's number is a start-up cost.
        backend.transcribe(warm_file)
        print(f"warmed {backend.name:12} in {time.monotonic() - started:6.2f}s")
    warm_file.unlink(missing_ok=True)

    lines: list[str] = []
    summary: list[tuple[str, float, float]] = []
    for path in files:
        seconds = wav_seconds(path)
        header = f"\n=== {path.name}  ({seconds:.1f}s) ==="
        print(header)
        lines.append(header)
        for backend in backends:
            started = time.monotonic()
            try:
                text = backend.transcribe(path)
                elapsed = time.monotonic() - started
            except Exception as error:  # noqa: BLE001 - a failed backend must not stop the run
                print(f"  {backend.name:12} FAILED: {error}")
                lines.append(f"  {backend.name:12} FAILED: {error}")
                continue
            rtf = elapsed / seconds if seconds else 0.0
            summary.append((f"{path.name}/{backend.name}", seconds, elapsed))
            print(f"  {backend.name:12} {elapsed:6.2f}s  RTF {rtf:.3f}  {len(text):5d} chars")
            lines.append(f"  {backend.name:12} {elapsed:6.2f}s  RTF {rtf:.3f}\n    {text}\n")

    print("\n=== wall clock ===")
    for label, seconds, elapsed in summary:
        print(f"  {label:58} {seconds:7.1f}s audio -> {elapsed:7.2f}s  RTF {elapsed / seconds:.3f}")

    if args.report:
        Path(args.report).write_text("\n".join(lines), encoding="utf-8")
        print(f"\nFull transcripts written to {args.report}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
