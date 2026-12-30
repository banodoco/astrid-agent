#!/usr/bin/env python3
"""The Recorder's sound check: what Opus at 256 kbps does to a voice.

Owner decision D5 asks whether a camera take loses meaningful quality against a
separate WAV of the same speech. This script answers that with measurements
instead of an opinion, and it judges nothing by ear — that stays the owner's
call, and the files it writes are left on disk to be listened to.

It is a script rather than a test on purpose: it needs ffmpeg, and real speech
needs `say` (macOS), neither of which the pack's own test lane has. Run it by
hand:

    # The self-check. Speaks a few sentences, keeps the WAV, encodes it to Opus
    # at 256 kbps in WebM exactly as a camera take does, decodes that back, and
    # measures the difference from the WAV it was made from. A control encode at
    # a low bit rate is measured too, so the number has a scale.
    python3 tests/packs/recorder/opus_quality.py

    # The real question. A take the browser wrote, whatever format it reported,
    # against the WAV of the same speech from the same microphone.
    python3 tests/packs/recorder/opus_quality.py --reference mic.wav --take take.webm

Everything is decoded to mono 48 kHz PCM, aligned by cross-correlation, and then
compared sample by sample. The difference is printed three ways: in dB below the
voice, as a percentage of its level, and as a correlation. A file that cannot be
decoded fails the run with exit code 2 — a track nobody can decode is not a take.

Needs ffmpeg and numpy (both already in this workspace: ffmpeg in the owner's
PATH, numpy in the plan venv). Nothing is uploaded and nothing outside --out (a
fresh temporary directory unless given) is written.
"""

from __future__ import annotations

import argparse
import math
import random
import shutil
import subprocess
import sys
import tempfile
import wave
from pathlib import Path

import numpy as np

SAMPLE_RATE = 48_000
SPEECH = (
    "This is the recorder's sound check. "
    "One take, spoken plainly, then the same words again, so the sound of the "
    "words can be measured rather than guessed at."
)


class SoundCheckError(Exception):
    """Something the check cannot do: no ffmpeg, or a file that will not decode."""


def run(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, capture_output=True, text=True, check=False)


def ffmpeg_path(given: str | None) -> str:
    found = shutil.which(given or "ffmpeg")
    if not found:
        raise SoundCheckError("ffmpeg is not on this machine's PATH; pass --ffmpeg <path>")
    return found


def to_pcm(ffmpeg: str, source: Path, destination: Path, what: str) -> Path:
    """One file, as mono 48 kHz 16-bit PCM — the shape everything here is read in."""
    result = run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
        "-c:a", "pcm_s16le", str(destination),
    ])
    if result.returncode != 0 or not destination.exists() or destination.stat().st_size == 0:
        raise SoundCheckError(f"{what} could not be decoded: {source}\n{result.stderr.strip()}")
    return destination


def read_pcm(path: Path) -> np.ndarray:
    """A 16-bit PCM WAV as floats in [-1, 1]."""
    with wave.open(str(path), "rb") as handle:
        if handle.getsampwidth() != 2 or handle.getnchannels() != 1:
            raise SoundCheckError(f"{path} is not mono 16-bit PCM")
        frames = handle.readframes(handle.getnframes())
    return np.frombuffer(frames, dtype="<i2").astype(np.float64) / 32_768.0


def spoken_reference(ffmpeg: str, work: Path, seconds: float) -> tuple[Path, str]:
    """A WAV of the check's own speech, and a word for how it was made."""
    spoken = shutil.which("say")
    if spoken:
        said = work / "spoken.aiff"
        result = run([spoken, "-o", str(said), SPEECH])
        if result.returncode == 0 and said.exists():
            wav = to_pcm(ffmpeg, said, work / "reference.wav", "the generated speech")
            return trim(wav, seconds), "say (macOS speech synthesis)"
    wav = work / "reference.wav"
    write_pcm(wav, speech_like(seconds))
    return wav, "a synthesised speech-like signal (no `say` on this machine)"


def trim(wav: Path, seconds: float) -> Path:
    samples = read_pcm(wav)[: int(seconds * SAMPLE_RATE)]
    write_pcm(wav, samples)
    return wav


def write_pcm(path: Path, samples: np.ndarray) -> None:
    clipped = np.clip(samples, -1.0, 1.0)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(SAMPLE_RATE)
        handle.writeframes((clipped * 32_767.0).astype("<i2").tobytes())


def speech_like(seconds: float, seed: int = 7) -> np.ndarray:
    """A voiced signal with speech's own shape: harmonics, syllables, pauses.

    Used only when there is no speech synthesiser to hand. It carries the two
    things a codec's loss shows up in — harmonics up to a few kHz and a
    syllable-rate envelope with quiet gaps — so an encoder that mangles a voice
    mangles this too.
    """
    rng = random.Random(seed)
    noise = np.random.default_rng(seed)
    samples = np.zeros(0)
    while len(samples) < seconds * SAMPLE_RATE:
        pitch = rng.uniform(95.0, 155.0)
        length = int(rng.uniform(0.13, 0.22) * SAMPLE_RATE)
        syllable = np.zeros(length)
        moment = np.arange(length) / SAMPLE_RATE
        envelope = np.minimum(1.0, moment / 0.02) * np.exp(-5.0 * moment)
        for harmonic in range(1, int(0.4 * SAMPLE_RATE / pitch)):
            frequency = harmonic * pitch
            closeness = sum(1.0 / (1.0 + ((frequency - formant) / 130.0) ** 2)
                            for formant in (650.0, 1180.0, 2550.0))
            if closeness < 0.05:
                continue
            weight = 0.3 * closeness / harmonic ** 0.6
            syllable += weight * np.sin(2 * math.pi * frequency * moment) * envelope
        if rng.random() < 0.3:  # a fricative: a short burst of noise, not a tone
            count = int(rng.uniform(0.02, 0.05) * SAMPLE_RATE)
            syllable[:count] += 0.08 * noise.standard_normal(count)
        samples = np.concatenate([samples, syllable, np.zeros(int(rng.uniform(0.05, 0.18) * SAMPLE_RATE))])
        if rng.random() < 0.25:
            samples = np.concatenate([samples, np.zeros(int(rng.uniform(0.3, 0.5) * SAMPLE_RATE))])
    return samples[: int(seconds * SAMPLE_RATE)]


def encode_opus(ffmpeg: str, wav: Path, webm: Path, bit_rate: int) -> Path:
    result = run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(wav), "-c:a", "libopus", "-b:a", str(bit_rate), "-f", "webm", str(webm),
    ])
    if result.returncode != 0 or not webm.exists():
        raise SoundCheckError(f"Opus at {bit_rate} bps could not be written: {result.stderr.strip()}")
    return webm


def align(reference: np.ndarray, take: np.ndarray, max_lag: int) -> int:
    """How far `take` must be moved to line up with `reference`, in samples."""
    size = 1 << (len(reference) + len(take) - 1).bit_length()
    correlation = np.fft.irfft(
        np.fft.rfft(reference, size) * np.conj(np.fft.rfft(take, size)), size
    )
    lags = np.concatenate([np.arange(-max_lag, 0), np.arange(0, max_lag + 1)])
    window = np.concatenate([correlation[size - max_lag:], correlation[: max_lag + 1]])
    return int(lags[int(np.argmax(window))])


def measure(reference: np.ndarray, take: np.ndarray, match_level: bool) -> dict[str, float]:
    """The difference between two lined-up signals, as numbers rather than adjectives."""
    lag = align(reference, take, SAMPLE_RATE // 20)
    if lag >= 0:
        ref_part, take_part = reference[lag:], take[: len(reference) - lag]
    else:
        ref_part, take_part = reference[: len(reference) + lag], take[-lag:]
    length = min(len(ref_part), len(take_part))
    ref_part, take_part = ref_part[:length], take_part[:length]
    if length < SAMPLE_RATE // 4:
        raise SoundCheckError("the two files overlap by less than a quarter of a second; nothing to compare")
    if match_level:
        ref_part = ref_part / max(np.sqrt(np.mean(ref_part ** 2)), 1e-9)
        take_part = take_part / max(np.sqrt(np.mean(take_part ** 2)), 1e-9)
    error = take_part - ref_part
    signal = float(np.sqrt(np.mean(ref_part ** 2)))
    noise = float(np.sqrt(np.mean(error ** 2)))
    return {
        "lag_ms": lag * 1000.0 / SAMPLE_RATE,
        "snr_db": 20 * math.log10(signal / noise) if noise > 0 else math.inf,
        "rms_error_percent": 100.0 * noise / signal if signal > 0 else math.inf,
        "peak_error_dbfs": 20 * math.log10(float(np.max(np.abs(error)))) if np.max(np.abs(error)) > 0 else -math.inf,
        "correlation": float(np.corrcoef(ref_part, take_part)[0, 1]),
    }


def report(label: str, result: dict[str, float]) -> None:
    print(f"{label:<12} difference {result['snr_db']:6.1f} dB below the voice "
          f"({result['rms_error_percent']:5.1f}% of its level), "
          f"peak {result['peak_error_dbfs']:6.1f} dBFS, "
          f"correlation {result['correlation']:.4f}, aligned at {result['lag_ms']:+.1f} ms")


def self_check(ffmpeg: str, work: Path, args: argparse.Namespace) -> int:
    reference_wav, source = spoken_reference(ffmpeg, work, args.seconds)
    reference = read_pcm(reference_wav)
    print(f"Reference: {reference_wav} — {len(reference) / SAMPLE_RATE:.2f} s, {source}")
    bit_rates = [args.bit_rate] + ([args.control_bit_rate] if args.control_bit_rate else [])
    for bit_rate in bit_rates:
        webm = encode_opus(ffmpeg, reference_wav, work / f"opus-{bit_rate // 1000}k.webm", bit_rate)
        decoded = to_pcm(ffmpeg, webm, work / f"opus-{bit_rate // 1000}k.wav", f"the {bit_rate // 1000} kbps track")
        report(f"{bit_rate // 1000} kbps", measure(reference, read_pcm(decoded), args.match_level))
        print(f"{'':<12} wrote {webm} ({webm.stat().st_size / 1024:.0f} KiB)")
    return 0


def compare_files(ffmpeg: str, work: Path, args: argparse.Namespace) -> int:
    reference = read_pcm(to_pcm(ffmpeg, Path(args.reference), work / "reference.wav", "--reference"))
    take = read_pcm(to_pcm(ffmpeg, Path(args.take), work / "take.wav", "--take"))
    print(f"Reference: {args.reference} — {len(reference) / SAMPLE_RATE:.2f} s")
    print(f"Take:      {args.take} — {len(take) / SAMPLE_RATE:.2f} s")
    if not args.match_level:
        print("Levels are left as recorded; pass --match-level if the two were captured at different gain.")
    report("measured", measure(reference, take, args.match_level))
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Measure what Opus at 256 kbps does to a voice (D5).")
    parser.add_argument("--reference", help="a WAV of the speech, to compare a real take against")
    parser.add_argument("--take", help="the recorded file to compare against --reference")
    parser.add_argument("--bit-rate", type=int, default=256_000, help="the encode to check (default 256000)")
    parser.add_argument("--control-bit-rate", type=int, default=32_000,
                        help="a second, deliberately poor encode to give the first a scale (0 for none)")
    parser.add_argument("--seconds", type=float, default=8.0, help="how much speech to generate (default 8)")
    parser.add_argument("--match-level", action="store_true",
                        help="compare at equal loudness (for two recordings of the same speech)")
    parser.add_argument("--ffmpeg", help="the ffmpeg to run, when PATH's is not the one wanted")
    parser.add_argument("--out", help="where to keep the files (default: a fresh temporary directory)")
    args = parser.parse_args(argv)

    if bool(args.reference) != bool(args.take):
        parser.error("--reference and --take are given together")
    work = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="opus-quality-"))
    work.mkdir(parents=True, exist_ok=True)
    try:
        ffmpeg = ffmpeg_path(args.ffmpeg)
        code = compare_files(ffmpeg, work, args) if args.reference else self_check(ffmpeg, work, args)
    except SoundCheckError as failure:
        print(f"FAILED: {failure}", file=sys.stderr)
        return 2
    print(f"Files kept in {work}")
    return code


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
