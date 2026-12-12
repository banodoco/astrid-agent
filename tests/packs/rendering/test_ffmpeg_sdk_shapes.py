"""rendering.ffmpeg accepts what the SDK writes, on the canonical integer frame clock.

Rows come from the real ``_placement_commands`` of ``astrid.sdk.timeline.media_add``
(video: ``hold`` + ``from``/``to``; image: ``hold`` only; audio: ``clipType: 'audio'``),
and timing is checked against ``astrid.core.timeline.duration`` and against the
composition package's own clock in Node.
"""

from __future__ import annotations

import json
import os
import random
import subprocess
from fractions import Fraction
from pathlib import Path

import pytest

from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.core.timeline.duration import (
    clip_end_frame,
    clip_start_frame,
    timeline_duration_frames,
)
from astrid.packs.rendering.rendering.renderers.ffmpeg import command
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import (
    _clip_range,
    structural_reasons,
)
from astrid.sdk.timeline.media_add import _placement_commands

ROOT = Path(__file__).resolve().parents[3]
REMOTION = ROOT / "remotion"
FPS_VALUES = (24, 25, 30, 60)


def _canvas(fps: int, width: int = 320, height: int = 180) -> dict:
    return {"visual": {"canvas": {"width": width, "height": height, "fps": fps}}}


def _sdk_rows(media_type: str, *, on: float, duration: float, track: str | None, clip_id: str):
    """Track rows and the clip row exactly as ``timelines add-media`` authors them."""
    commands = _placement_commands(
        {"parent": {"config": {"tracks": [], "clips": []}}},
        {"asset": clip_id},
        {"media_type": media_type},
        on=on,
        duration=duration,
        track=track,
        clip_id=clip_id,
    )
    tracks = [c["args"]["row"] for c in commands if c["op"] == "track.create"]
    clip = next(c["args"]["row"] for c in commands if c["op"] == "clip.add-media")
    return tracks, clip


def _sdk_cut_list(fps: int, frame_counts: list[int], *, audio: bool = True) -> dict:
    """Video clips as the SDK places them: ``at`` accumulated in float, ``hold``/``to`` at 6 decimals."""
    tracks: list[dict] = []
    clips: list[dict] = []
    at = 0.0
    for index, frames in enumerate(frame_counts):
        duration = frames / fps
        new_tracks, clip = _sdk_rows(
            "video/mp4", on=at, duration=round(duration, 6), track="V1", clip_id=f"v{index}"
        )
        tracks = tracks or new_tracks
        clips.append(clip)
        at += duration
    if audio:
        new_tracks, clip = _sdk_rows(
            "audio/wav", on=0, duration=round(at, 6), track=None, clip_id="music"
        )
        tracks += new_tracks
        clips.append(clip)
    return {"theme_overrides": _canvas(fps), "tracks": tracks, "clips": clips}


# --- SDK shape conformance -------------------------------------------------


def _write_inputs(tmp_path: Path, timeline: dict, assets: dict) -> RenderRequest:
    (tmp_path / "timeline.json").write_text(json.dumps(timeline), encoding="utf-8")
    (tmp_path / "assets.json").write_text(json.dumps({"assets": assets}), encoding="utf-8")
    (tmp_path / "outputs").mkdir(exist_ok=True)
    return RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(tmp_path / "timeline.json"),
        assets_registry_path=str(tmp_path / "assets.json"),
        output_name="out.mp4",
        backend_config={"rendering.ffmpeg": {}},
    )


def test_sdk_video_and_audio_rows_are_accepted(tmp_path: Path) -> None:
    timeline = _sdk_cut_list(30, [30, 45])
    assert [c["clipType"] for c in timeline["clips"]] == ["media", "media", "audio"]
    assert structural_reasons(timeline) == []
    assets = {
        "v0": {"file": "v0.mp4", "type": "video/mp4", "duration": 5},
        "v1": {"file": "v1.mp4", "type": "video/mp4", "duration": 5},
        "music": {"file": "music.wav", "type": "audio/wav", "duration": 5},
    }
    argv = command.build_render_command(_write_inputs(tmp_path, timeline, assets), tmp_path)
    assert argv[0] == "ffmpeg"
    assert "[aout]" in argv  # the 'audio' clip is mixed, not dropped


def test_sdk_image_row_is_a_held_still(tmp_path: Path) -> None:
    """An image row (``hold`` only) is the static overlay: top visual track, whole picture."""
    tracks, video = _sdk_rows("video/mp4", on=0, duration=2.0, track="V1", clip_id="v0")
    overlay_tracks, image = _sdk_rows("image/png", on=0, duration=2.0, track="V2", clip_id="logo")
    assert "from" not in image and "to" not in image and image["hold"] == 2.0
    timeline = {
        "theme_overrides": _canvas(30),
        "tracks": [*overlay_tracks, *tracks],  # first visual track is the top layer
        "clips": [image, video],
    }
    assert structural_reasons(timeline) == []
    assets = {
        "v0": {"file": "v0.mp4", "type": "video/mp4", "duration": 5},
        "logo": {"file": "logo.png", "type": "image/png"},
    }
    argv = command.build_render_command(_write_inputs(tmp_path, timeline, assets), tmp_path)
    assert argv[0] == "ffmpeg"


def test_audio_clip_type_is_refused_on_a_visual_track() -> None:
    timeline = _sdk_cut_list(30, [30], audio=False)
    timeline["clips"].append({**timeline["clips"][0], "id": "odd", "clipType": "audio", "at": 1.0})
    assert any("unsupported clip kind 'audio'" in r for r in structural_reasons(timeline))


def test_hold_with_source_bounds_is_a_trimmed_clip_and_hold_wins() -> None:
    """hold + from/to is how the SDK writes video; hold is the duration, ``to`` only the source."""
    timeline = _sdk_cut_list(30, [30], audio=False)
    clip = timeline["clips"][0]
    clip.update({"hold": 1.0, "from": 2.0, "to": 9.0})  # to - from disagrees with hold
    assert structural_reasons(timeline) == []
    assert _clip_range(clip, 30).end - _clip_range(clip, 30).start == 30
    assert _clip_range(clip, 30).source_to == 3.0  # from + duration, not ``to``


def test_audio_must_not_overrun_the_picture_in_frames() -> None:
    timeline = _sdk_cut_list(30, [30])
    timeline["clips"][-1]["hold"] = timeline["clips"][-1]["to"] = 1.1  # 33 frames > 30
    assert any("ends outside the visual frame bounds" in r for r in structural_reasons(timeline))


def test_a_one_frame_gap_is_supported() -> None:
    timeline = _sdk_cut_list(30, [30, 30], audio=False)
    timeline["clips"][1]["at"] = 1.0 + 1 / 30
    assert not any("Visual gap" in r for r in structural_reasons(timeline))


# --- Float accumulation ------------------------------------------------------


@pytest.mark.parametrize("fps", FPS_VALUES)
def test_float_accumulated_cut_lists_have_no_gap_or_overlap(fps: int) -> None:
    for seed in range(50):  # 4 fps x 50 = 200 cut lists
        rng = random.Random(f"{fps}:{seed}")
        counts = [rng.randint(1, 4 * fps) for _ in range(rng.randint(2, 12))]
        timeline = _sdk_cut_list(fps, counts)
        assert structural_reasons(timeline) == [], (fps, counts)
        starts = [clip_start_frame(c, fps) for c in timeline["clips"][:-1]]
        assert starts == [sum(counts[:i]) for i in range(len(counts))], (fps, counts)
        assert timeline_duration_frames(timeline, fps) == sum(counts), (fps, counts)


# --- Clock parity --------------------------------------------------------------

_SHAPES = {
    "hold only": {"hold": 1.5},
    "from/to only": {"from": 0.25, "to": 2.0},
    "from/to, no from": {"to": 2.0},
    "hold and from/to": {"hold": 1.5, "from": 0.25, "to": 2.0},
    "hold disagrees with to-from": {"hold": 0.4, "from": 0, "to": 5},
    "speed 1": {"from": 0, "to": 1.2, "speed": 1},
    "tiny hold": {"hold": 0.001},
    "rounded 6 decimals": {"hold": 1.133333, "from": 0, "to": 1.133333},
    "half-frame hold": {"hold": 1.5 / 60},
}
_AT = (0, 0.5, 1.1, 2.2, 1 / 60, 3.3333333333)
_PARITY_CASES = [
    {"name": f"{name} @{at} fps{fps}", "fps": fps,
     "clip": {"id": "c", "clipType": "media", "track": "V1", "asset": "a", "at": at, **shape}}
    for name, shape in _SHAPES.items()
    for at in _AT
    for fps in FPS_VALUES
]


def _is_spine_clip(clip: dict) -> bool:
    """A held still (``hold`` without ``from``/``to``) is the static overlay, not a spine clip."""
    return not ("hold" in clip and "from" not in clip and "to" not in clip)


def _backend_frames(case: dict) -> int:
    """The frame count the backend's filter chain cuts the clip to."""
    fps = case["fps"]
    inputs = command.RenderCommandInputs(
        timeline_path=Path("t.json"), assets_path=Path("a.json"), output_path=Path("o.mp4"),
        timeline_data={"theme_overrides": _canvas(fps),
                       "tracks": [{"id": "V1", "kind": "visual"}], "clips": [case["clip"]]},
        registry={"assets": {"a": {"file": "a.mp4", "type": "video/mp4"}}},
    )
    filters, _ = command.build_filter_graph(inputs)
    # A clip starting after zero also gets a background trimmed to the
    # timeline end. Check the source clip's duration, excluding that gap.
    chain = next(f for f in filters if f.startswith("[0:v]") and "trim=end_frame=" in f)
    return int(chain.split("trim=end_frame=")[1].split(",")[0])


def _core_clock(case: dict) -> tuple[int, int]:
    clip, fps = case["clip"], case["fps"]
    start = clip_start_frame(clip, fps)
    return start, clip_end_frame(clip, fps) - start


def test_backend_clock_matches_core_duration() -> None:
    spine = [case for case in _PARITY_CASES if _is_spine_clip(case["clip"])]
    assert len(spine) > 100
    for case in spine:
        assert _backend_frames(case) == _core_clock(case)[1], case["name"]
        assert _clip_range(case["clip"], case["fps"]).start == _core_clock(case)[0], case["name"]


_NODE_SCRIPT = """
import {getTimelineDurationInFrames} from '@banodoco/timeline-composition';
const cases = JSON.parse(await new Promise((ok) => { let s = ''; process.stdin.on('data', (d) => s += d); process.stdin.on('end', () => ok(s)); }));
console.log(JSON.stringify(cases.map(({clip, fps}) => {
  const end = getTimelineDurationInFrames({clips: [clip]}, fps);
  const length = getTimelineDurationInFrames({clips: [{...clip, at: 0}]}, fps);
  return [end - length, length];
})));
"""


@pytest.mark.remotion
def test_clock_matches_the_composition_package_in_node() -> None:
    # getTimelineDurationInFrames is max(1, start + length): with at=0 it is the clip length, so
    # the difference is the start frame.  (The /evaluation entry point does not export it.)
    done = subprocess.run(
        [os.environ.get("ASTRID_NODE_EXECUTABLE") or "node", "--input-type=module", "-e", _NODE_SCRIPT],
        input=json.dumps([{"clip": c["clip"], "fps": c["fps"]} for c in _PARITY_CASES]),
        cwd=REMOTION, capture_output=True, text=True, check=True, timeout=120,
    )
    node = json.loads(done.stdout)
    assert len(node) == len(_PARITY_CASES)
    for case, node_clock in zip(_PARITY_CASES, node):
        assert _core_clock(case) == tuple(node_clock), case["name"]


# --- Real ffmpeg -----------------------------------------------------------------


@pytest.mark.ffmpeg
@pytest.mark.parametrize("fps", FPS_VALUES)
def test_real_render_has_the_canonical_frame_count_and_audio(tmp_path: Path, fps: int) -> None:
    sources = {}
    for index, rate in enumerate((25, 30, 24)):
        path = tmp_path / f"v{index}.mp4"
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
             f"testsrc=duration=3:size=160x90:rate={rate}", "-pix_fmt", "yuv420p", str(path)],
            check=True,
        )
        sources[f"v{index}"] = {"file": path.name, "type": "video/mp4", "duration": 3,
                                "resolution": "160x90", "fps": rate}
    wav = tmp_path / "music.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=6",
         "-ar", "48000", str(wav)],
        check=True,
    )
    sources["music"] = {"file": wav.name, "type": "audio/wav", "duration": 6}

    counts = [round(1.1 * fps), round(1.1 * fps), round(0.9333333 * fps)]
    timeline = _sdk_cut_list(fps, counts)
    for clip in timeline["clips"]:
        clip["asset"] = clip["id"]
    request = _write_inputs(tmp_path, timeline, sources)
    total = timeline_duration_frames(timeline, fps)
    assert total == sum(counts)

    argv = command.build_render_command(request, tmp_path)
    subprocess.run(argv, check=True, capture_output=True)
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_entries",
         "stream=codec_type,nb_frames,nb_read_frames,avg_frame_rate,duration_ts,time_base", "-of", "json",
         str(tmp_path / "outputs" / "out.mp4")],
        check=True, capture_output=True, text=True,
    ).stdout)
    video = next(s for s in probe["streams"] if s["codec_type"] == "video")
    assert int(video["nb_frames"]) == int(video["nb_read_frames"]) == total
    # All frames can decode even when the last sample has no duration.
    assert Fraction(video["avg_frame_rate"]) == fps
    assert int(video["duration_ts"]) * Fraction(video["time_base"]) == Fraction(total, fps)
    assert any(s["codec_type"] == "audio" for s in probe["streams"])
