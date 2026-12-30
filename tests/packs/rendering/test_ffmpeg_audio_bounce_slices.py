"""A partial audio bounce must equal the same range cut from the full bounce.

The host windows a timeline by rewriting each clip's ``at``/``from``/``to`` (and
``hold``) onto the window's clock. The picture render and the audio-only bounce
share one mix graph, so a sliced clip must keep its source span, its playback
tempo and the phase of its fades.

The source tone has a fixed pitch and an amplitude that rises linearly with
*source* time. Pitch-preserving tempo changes keep that amplitude ramp, so the
RMS of each 100 ms block is a direct read of which source seconds a block played,
independent of the exact sample alignment of the tempo filter.
"""
from __future__ import annotations

import shutil
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

from astrid.core.rendering.contracts import FrameWindow
from astrid.core.rendering.service import RenderService
from astrid.packs.rendering.rendering.renderers.ffmpeg import command

pytestmark = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg not installed")

RATE, FPS, SOURCE_SECONDS, BLOCK = 48000, 30, 12, 4800


def _source(path: Path, *, ramp: bool) -> Path:
    t = np.arange(SOURCE_SECONDS * RATE) / RATE
    amplitude = 0.9 * t / SOURCE_SECONDS if ramp else np.full_like(t, 0.5)
    tone = (amplitude * np.sin(2 * np.pi * 440 * t) * 32767).astype("<i2")
    samples = np.repeat(tone, 2)  # stereo, so the mix's stereo format adds no upmix gain
    with wave.open(str(path), "wb") as out:
        out.setnchannels(2)
        out.setsampwidth(2)
        out.setframerate(RATE)
        out.writeframes(samples.tobytes())
    return path


def _timeline(clip: dict) -> dict:
    return {
        "theme_overrides": {"visual": {"canvas": {"width": 640, "height": 360, "fps": FPS}}},
        "tracks": [{"id": "a", "kind": "audio", "volume": 1}],
        "clips": [{"id": "sound", "track": "a", "asset": "src", "clipType": "media", **clip}],
    }


def _bounce(tmp_path: Path, source: Path, timeline: dict, name: str, *, window: FrameWindow | None = None) -> np.ndarray:
    out = tmp_path / f"{name}.wav"
    inputs = command.RenderCommandInputs(
        timeline_path=tmp_path / "timeline.json",
        assets_path=tmp_path / "assets.json",
        output_path=out,
        timeline_data=timeline,
        registry={"assets": {"src": {"file": str(source), "type": "audio/wav", "duration": SOURCE_SECONDS}}},
        audio_sample_rate=RATE,
        window=window,
        audio_container="wav",
    )
    subprocess.run(command.build_audio_only_command(inputs), check=True, capture_output=True)
    with wave.open(str(out)) as reader:
        assert reader.getframerate() == RATE
        data = np.frombuffer(reader.readframes(reader.getnframes()), dtype="<i2")
    return data.reshape(-1, reader.getnchannels())[:, 0].astype(float) / 32768


def _blocks(samples: np.ndarray) -> np.ndarray:
    count = len(samples) // BLOCK
    return np.sqrt((samples[: count * BLOCK].reshape(count, BLOCK) ** 2).mean(axis=1))


def _assert_slice_matches_full_cut(tmp_path: Path, clip: dict, start: int, end: int, *, ramp: bool = True) -> None:
    source = _source(tmp_path / "source.wav", ramp=ramp)
    timeline = _timeline(clip)
    window = FrameWindow(start, end, (FPS, 1))
    full = _bounce(tmp_path, source, timeline, "full")
    sliced_timeline = RenderService._window_timeline(timeline, window)
    sliced = _bounce(tmp_path, source, sliced_timeline, "sliced")

    cut = full[start * RATE // FPS : end * RATE // FPS]
    assert len(sliced) == pytest.approx(len(cut), abs=RATE // 20)
    expected, actual = _blocks(cut), _blocks(sliced)
    count = min(len(expected), len(actual))
    assert count >= 8
    # Skip the first and last block: the tempo filter's window edges differ by a few ms.
    assert actual[1 : count - 1] == pytest.approx(expected[1 : count - 1], abs=0.03, rel=0.1)
    assert expected[1 : count - 1].max() > 0.05, "the comparison needs a signal in the window"


@pytest.mark.parametrize("speed", [0.5, 1, 2], ids=["half-speed", "unit-speed", "double-speed"])
def test_partial_bounce_of_a_bounded_clip_equals_the_full_bounce_cut(tmp_path, speed):
    # source seconds 2..10 play on the timeline from t=1; the window starts and ends inside the clip
    clip = {"at": 1, "from": 2, "to": 10, "speed": speed}
    duration = 8 / speed
    start, end = int((1 + duration * 0.3) * FPS), int((1 + duration * 0.8) * FPS)
    _assert_slice_matches_full_cut(tmp_path, clip, start, end)


def test_partial_bounce_at_double_speed_plays_the_advanced_source_span(tmp_path):
    # the reviewed case: window [25,26) s of at=4, from=10, speed=2 is source [52,54) of a longer file
    source = _source(tmp_path / "source.wav", ramp=True)
    clip = {"at": 0.5, "from": 1, "to": 9, "speed": 2}  # timeline 0.5..4.5 s, source 1..9 s
    window = FrameWindow(int(1.5 * FPS), int(2.5 * FPS), (FPS, 1))  # timeline 1.5..2.5 -> source 3..5
    sliced = _bounce(tmp_path, source, RenderService._window_timeline(_timeline(clip), window), "sliced")
    assert len(sliced) == pytest.approx(RATE, abs=RATE // 20)
    levels = _blocks(sliced)
    # amplitude ramps 0.9/12 per source second; blocks 1 and -2 average source 3.3 s and 4.7 s
    assert levels[1] == pytest.approx(0.9 * 3.3 / SOURCE_SECONDS / np.sqrt(2), abs=0.01)
    assert levels[-2] == pytest.approx(0.9 * 4.7 / SOURCE_SECONDS / np.sqrt(2), abs=0.01)


def test_partial_bounce_of_a_hold_only_clip_equals_the_full_bounce_cut(tmp_path):
    # no from/to: the hold is the source span (4 s) played at 2x -> 2 s of timeline
    clip = {"clipType": "audio", "at": 1, "hold": 4, "speed": 2}
    _assert_slice_matches_full_cut(tmp_path, clip, int(1.4 * FPS), int(2.6 * FPS))


def test_partial_bounce_in_the_middle_of_a_fade_keeps_the_original_fade_phase(tmp_path):
    clip = {"at": 0, "from": 0, "to": 6, "params": {"fadeIn": 2, "fadeOut": 2}}
    # 1.5 s..5.5 s covers the end of the fade-in and the start of the fade-out
    _assert_slice_matches_full_cut(tmp_path, clip, int(1.5 * FPS), int(5.5 * FPS), ramp=False)


def test_partial_bounce_in_a_held_clips_fade_out_keeps_the_original_end(tmp_path):
    # a hold-only clip has no ``to``: the slice must still know where the original clip ends
    clip = {"clipType": "audio", "at": 0, "hold": 6, "params": {"fadeOut": 2}}
    _assert_slice_matches_full_cut(tmp_path, clip, int(3.5 * FPS), int(5.5 * FPS), ramp=False)


def test_a_mid_fade_slice_names_the_original_clip_and_a_forged_record_is_ignored():
    timeline = _timeline({"at": 0, "from": 0, "to": 6, "params": {"fadeIn": 2}})
    window = FrameWindow(45, 135, (FPS, 1))
    clip = RenderService._window_timeline(timeline, window)["clips"][0]
    assert command._slice_phase(clip, FPS) == (1.5, 6.0)
    forged = {**clip, "app": {"astrid_slice_origin": {"id": "other", "at": 0, "from": 0, "to": 100}}}
    assert command._slice_phase(forged, FPS) is None
    assert command._slice_phase({**clip, "from": -1}, FPS) is None
