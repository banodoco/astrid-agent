"""Known-answer H3 CPU media (marked frames, a middle-range audio pulse) and their readers.

Lifted from the removed donor test ``tests/packs/h3_av/test_handle_build_compose``.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np


def _source_markers_and_pulse(path: Path) -> None:
    """Write 96 independently marked video frames and a known middle-range audio pulse."""
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
         "-f", "lavfi", "-i",
         "nullsrc=s=1024x576:r=24:d=4,format=yuv444p,geq=lum='20+2*N':cb=128:cr=128",
         "-f", "lavfi", "-i",
         "aevalsrc=0.15*sin(2*PI*440*t)+0.6*sin(2*PI*880*t)*between(t\\,1.5\\,1.75):s=48000:d=4",
         "-map", "0:v:0", "-map", "1:a:0", "-c:v", "libx264", "-preset", "ultrafast",
         "-crf", "0", "-pix_fmt", "yuv444p", "-c:a", "aac", "-ar", "48000", str(path)],
        check=True, capture_output=True, text=True, timeout=60,
    )


def _generated(path: Path) -> None:
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "color=c=white:s=1024x576:r=24:d=2", "-frames:v", "48", "-c:v", "ffv1",
         "-pix_fmt", "yuv444p", str(path)],
        check=True, capture_output=True, text=True, timeout=60,
    )


def _gray_markers(path: Path) -> np.ndarray:
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:v:0",
         "-vsync", "0", "-f", "rawvideo", "-pix_fmt", "gray", "-"],
        check=True, capture_output=True, timeout=30,
    )
    frame_size = 1024 * 576
    assert len(result.stdout) % frame_size == 0
    return np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, 576, 1024)


def _pulse_peak(path: Path, start: float) -> float:
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(path), "-map", "0:a:0",
         "-ac", "1", "-ar", "48000", "-f", "f32le", "-"],
        check=True, capture_output=True, timeout=30,
    )
    samples = np.frombuffer(result.stdout, dtype=np.float32)
    window = samples[round(start * 48000):round(start * 48000) + 4800]
    assert len(window) == 4800
    spectrum = np.abs(np.fft.rfft(window * np.hanning(len(window))))
    frequencies = np.fft.rfftfreq(len(window), d=1 / 48000)
    band = (frequencies >= 300) & (frequencies <= 1200)
    return float(frequencies[band][np.argmax(spectrum[band])])
