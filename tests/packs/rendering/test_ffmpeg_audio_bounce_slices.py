"""A partial audio bounce must equal the same range cut from the full bounce.

The host windows a timeline by rewriting each clip's ``at``/``from``/``to`` (and
``hold``) onto the window's clock. The picture render and the audio-only bounce
share one mix graph, so a sliced clip must keep its source span, its playback
tempo and the phase of its fades.

The source tone has a fixed pitch and an amplitude that rises linearly with
*source* time. Pitch-preserving tempo changes keep that amplitude ramp, so the
RMS of each 100 ms block is a direct read of which source seconds a block played,
independent of the exact sample alignment of the tempo filter.

Every bounce here is the renderer's own protocol path (``_protocol_render``): the
window is applied by the Three.js timeline algebra in ``_window_for_assembly`` and
the host's own record of each cut clip reaches the mix graph from there. Nothing
in this file slices a timeline or supplies slice origins by hand to render one.
"""
from __future__ import annotations

import json
import subprocess
import wave
from pathlib import Path

import numpy as np
import pytest

from astrid.core.rendering.contracts import SCHEMA_VERSION, FrameWindow, RenderProfile, RenderRequest
from astrid.core.rendering.service import RenderService
from astrid.packs.rendering.rendering.renderers.ffmpeg import command
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run

pytestmark = pytest.mark.ffmpeg

RATE, FPS, SOURCE_SECONDS, BLOCK = 48000, 30, 12, 4800
CONTAINERS = ["wav", "flac"]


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


def _timeline(clip: dict, *, clip_type: str = "media") -> dict:
    return {
        "theme_overrides": {"visual": {"canvas": {"width": 640, "height": 360, "fps": FPS}}},
        "tracks": [{"id": "a", "kind": "audio", "volume": 1}],
        "clips": [{"id": "sound", "track": "a", "asset": "src", "clipType": clip_type, **clip}],
    }


def _profile(container: str) -> RenderProfile:
    """The declared lossless audio-only profile of the 640x360@30 fixture."""
    codec = {"wav": "pcm_s16le", "flac": "flac"}[container]
    return RenderProfile.from_dict({
        "width": 640, "height": 360, "fps_rational": [FPS, 1], "time_base": [1, RATE], "container": container,
        "video_codec": "none", "video_profile": None, "video_level": None, "pixel_format": "none",
        "audio_codec": codec, "audio_sample_rate": RATE, "audio_channel_layout": "stereo", "duration_tolerance": 1,
    })


def _bounce(tmp_path: Path, source: Path, timeline: dict, name: str, *, window: FrameWindow | None = None,
            container: str = "wav") -> np.ndarray:
    """One bounce through the renderer's protocol path, decoded to its left channel as float samples.

    A ``window`` is handed to the renderer as the request's own frame window, exactly as
    ``astrid timelines render --range`` does: the adapter windows the timeline and records each
    cut clip's origin itself.
    """
    workspace = tmp_path / name
    workspace.mkdir()
    (workspace / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")
    (workspace / "assets.json").write_text(json.dumps(
        {"assets": {"src": {"file": str(source), "type": "audio/wav", "duration": SOURCE_SECONDS}}}), encoding="utf-8")
    request = RenderRequest(
        schema_version=SCHEMA_VERSION, timeline_path=str(workspace / "timeline.json"),
        assets_registry_path=str(workspace / "assets.json"), output_name=f"{name}.{container}", window=window,
        profile=_profile(container), backend_config={ffmpeg_run.BACKEND_ID: {}},
    )
    result = ffmpeg_run._protocol_render(request, workspace=workspace)
    fragment = result.backend_fragments[ffmpeg_run.BACKEND_ID]
    assert fragment["render_path"] == "audio_only"
    assert fragment.get("source_window") == (window.to_dict() if window is not None else None)
    decoded = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(workspace / result.video.path), "-f", "s16le", "-ac", "2", "-ar", str(RATE), "-"],
        check=True, capture_output=True,
    ).stdout
    return np.frombuffer(decoded, dtype="<i2").reshape(-1, 2)[:, 0].astype(float) / 32768


def _blocks(samples: np.ndarray) -> np.ndarray:
    count = len(samples) // BLOCK
    return np.sqrt((samples[: count * BLOCK].reshape(count, BLOCK) ** 2).mean(axis=1))


def _host_slice(timeline: dict, start: int, end: int) -> tuple[dict, dict]:
    """The host's cut timeline and its record of the originals (for the unit checks of that record only)."""
    window = FrameWindow(start, end, (FPS, 1))
    return RenderService._window_timeline(timeline, window), RenderService._window_origins(timeline, window)


def _assert_slice_matches_full_cut(tmp_path: Path, clip: dict, start: int, end: int, *, ramp: bool = True,
                                   clip_type: str = "media", container: str = "wav") -> None:
    source = _source(tmp_path / "source.wav", ramp=ramp)
    timeline = _timeline(clip, clip_type=clip_type)
    full = _bounce(tmp_path, source, timeline, "full", container=container)
    sliced = _bounce(tmp_path, source, timeline, "sliced", window=FrameWindow(start, end, (FPS, 1)), container=container)

    cut = full[start * RATE // FPS : end * RATE // FPS]
    assert len(sliced) == pytest.approx(len(cut), abs=RATE // 20)
    expected, actual = _blocks(cut), _blocks(sliced)
    count = min(len(expected), len(actual))
    assert count >= 8
    # Skip the first and last block: the tempo filter's window edges differ by a few ms.
    assert actual[1 : count - 1] == pytest.approx(expected[1 : count - 1], abs=0.03, rel=0.1)
    assert expected[1 : count - 1].max() > 0.05, "the comparison needs a signal in the window"


@pytest.mark.parametrize("container", CONTAINERS)
@pytest.mark.parametrize("speed", [0.5, 1, 2], ids=["half-speed", "unit-speed", "double-speed"])
def test_partial_bounce_of_a_bounded_clip_equals_the_full_bounce_cut(tmp_path, speed, container):
    # source seconds 2..10 play on the timeline from t=1; the window starts and ends inside the clip
    clip = {"at": 1, "from": 2, "to": 10, "speed": speed}
    duration = 8 / speed
    start, end = int((1 + duration * 0.3) * FPS), int((1 + duration * 0.8) * FPS)
    _assert_slice_matches_full_cut(tmp_path, clip, start, end, container=container)


def test_partial_bounce_at_double_speed_plays_the_advanced_source_span(tmp_path):
    # the reviewed case: window [25,26) s of at=4, from=10, speed=2 is source [52,54) of a longer file
    source = _source(tmp_path / "source.wav", ramp=True)
    clip = {"at": 0.5, "from": 1, "to": 9, "speed": 2}  # timeline 0.5..4.5 s, source 1..9 s
    window = FrameWindow(int(1.5 * FPS), int(2.5 * FPS), (FPS, 1))  # timeline 1.5..2.5 -> source 3..5
    audio = _bounce(tmp_path, source, _timeline(clip), "sliced", window=window)
    assert len(audio) == pytest.approx(RATE, abs=RATE // 20)
    levels = _blocks(audio)
    # amplitude ramps 0.9/12 per source second; blocks 1 and -2 average source 3.3 s and 4.7 s
    assert levels[1] == pytest.approx(0.9 * 3.3 / SOURCE_SECONDS / np.sqrt(2), abs=0.01)
    assert levels[-2] == pytest.approx(0.9 * 4.7 / SOURCE_SECONDS / np.sqrt(2), abs=0.01)


@pytest.mark.parametrize("container", CONTAINERS)
@pytest.mark.parametrize("clip_type", ["audio", "media"])
def test_partial_bounce_of_a_hold_only_clip_equals_the_full_bounce_cut(tmp_path, clip_type, container):
    # no from/to: the hold is the source span (4 s) played at 2x -> 2 s of timeline
    clip = {"at": 1, "hold": 4, "speed": 2}
    _assert_slice_matches_full_cut(tmp_path, clip, int(1.4 * FPS), int(2.6 * FPS), clip_type=clip_type, container=container)


@pytest.mark.parametrize("container", CONTAINERS)
@pytest.mark.parametrize("clip_type", ["audio", "media"])
def test_partial_bounce_of_a_held_clip_with_a_longer_to_plays_the_hold(tmp_path, clip_type, container):
    # hold wins over ``to``: source 2..6 plays, not 2..10. A slice must not stretch back out to ``to``.
    clip = {"at": 1, "from": 2, "to": 10, "hold": 4, "speed": 2}
    _assert_slice_matches_full_cut(tmp_path, clip, int(1.3 * FPS), int(2.7 * FPS), clip_type=clip_type, container=container)


def test_a_held_media_slice_keeps_its_hold_in_step_with_its_source_window():
    timeline = _timeline({"at": 0, "from": 0, "to": 8, "hold": 8, "speed": 2})
    clip = RenderService._window_timeline(timeline, FrameWindow(30, 60, (FPS, 1)))["clips"][0]
    assert (clip["from"], clip["to"], clip["hold"]) == (2.0, 4.0, 2.0)


@pytest.mark.parametrize("container", CONTAINERS)
def test_a_one_frame_half_speed_slice_keeps_its_source_samples(tmp_path, container):
    # 30 fps at half speed: frame [75, 76) plays source frames [37.5, 38), less than one source frame
    source = _source(tmp_path / "source.wav", ramp=True)
    timeline = _timeline({"at": 0, "from": 0, "to": 10, "speed": 0.5})
    full = _bounce(tmp_path, source, timeline, "full", container=container)
    sliced = _bounce(tmp_path, source, timeline, "sliced", window=FrameWindow(75, 76, (FPS, 1)), container=container)
    cut = full[75 * RATE // FPS : 76 * RATE // FPS]
    assert len(sliced) == pytest.approx(RATE // FPS, abs=RATE // 100)
    rms = lambda samples: float(np.sqrt((samples**2).mean()))  # noqa: E731
    assert rms(cut) > 0.05, "the comparison needs a signal in the frame"
    assert rms(sliced) == pytest.approx(rms(cut), rel=0.25)


def test_partial_bounce_in_the_middle_of_a_fade_keeps_the_original_fade_phase(tmp_path):
    clip = {"at": 0, "from": 0, "to": 6, "params": {"fadeIn": 2, "fadeOut": 2}}
    # 1.5 s..5.5 s covers the end of the fade-in and the start of the fade-out
    _assert_slice_matches_full_cut(tmp_path, clip, int(1.5 * FPS), int(5.5 * FPS), ramp=False)


@pytest.mark.parametrize("clip_type", ["audio", "media"])
def test_partial_bounce_in_a_held_clips_fade_out_keeps_the_original_end(tmp_path, clip_type):
    # a hold-only clip has no ``to``: the slice must still know where the original clip ends
    clip = {"at": 0, "hold": 6, "params": {"fadeOut": 2}}
    _assert_slice_matches_full_cut(tmp_path, clip, int(3.5 * FPS), int(5.5 * FPS), ramp=False, clip_type=clip_type)


def test_a_mid_fade_slice_is_phased_by_the_hosts_own_record_of_its_original():
    timeline = _timeline({"at": 0, "from": 0, "to": 6, "params": {"fadeIn": 2}})
    sliced, origins = _host_slice(timeline, 45, 135)
    clip = sliced["clips"][0]
    assert command._slice_phase(clip, origins[clip["id"]], FPS) == (1.5, 6.0)
    assert command._slice_phase(clip, None, FPS) is None
    assert command._slice_phase({**clip, "from": -1}, origins[clip["id"]], FPS) is None


def test_authored_slice_origin_on_an_unsliced_clip_never_moves_its_fade(tmp_path):
    source = _source(tmp_path / "source.wav", ramp=False)
    clip = {"id": "bed_1", "at": 0, "from": 4, "to": 10, "params": {"fadeIn": 2}}
    honest = _timeline(clip)
    # a claim of being cut from "bed" would, if believed, put the fade-in 4 s into its past
    spoofed = _timeline({**clip, "app": {"astrid_slice_origin": {"id": "bed", "at": 0, "from": 0, "to": 100}}})
    for timeline in (honest, spoofed):
        timeline["clips"][0]["id"] = "bed_1"
    assert _audio_filter_of(honest) == _audio_filter_of(spoofed)
    plain = _bounce(tmp_path, source, honest, "honest")
    forged = _bounce(tmp_path, source, spoofed, "forged")
    assert np.array_equal(plain, forged)
    assert _blocks(plain)[0] < 0.5 * _blocks(plain)[len(_blocks(plain)) // 2], "the real fade-in is still there"


def _audio_filter_of(timeline: dict) -> str:
    (clip,) = timeline["clips"]
    return command._audio_filter(clip, timeline["tracks"][0], 0, FPS, RATE, "a0")
