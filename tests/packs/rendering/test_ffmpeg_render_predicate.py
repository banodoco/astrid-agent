"""R1.1: the FFmpeg export route applies the shared render predicate.

``rendering.ffmpeg`` composes whatever is in the request's timeline JSON.  The
Agent projection (``Timeline.for_render()``) keeps only the clips whose
effective status renders, but neither the facade ``render(...,
selector="rendering.ffmpeg")`` nor the managed ``timelines render`` route hands
it that projection: both materialise the authored timeline, draft, guide and
previs clips included.  The renderer boundary now applies the same predicate
(``_exclude_source_tracks``) to its own detached copy, so a clip that does not
render is absent from the picture, the export length and the audio inputs on
every route, with no filtering before the render.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import numpy as np
import pytest

from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.core.rendering.routing import choose_renderer
from astrid.core.timeline.banodoco_composer import Timeline
from astrid.core.timeline.duration import timeline_export_duration_frames
from astrid.packs.rendering.actions.render import run as render_facade
from astrid.packs.rendering.rendering.renderers.ffmpeg import command
from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "timeline-status" / "minkhole_structure"

WIDTH, HEIGHT, FPS = 64, 36, 10
_BT709 = ("-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709")

pytestmark = pytest.mark.ffmpeg


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True, capture_output=True)


def _source(path: Path, colour: str, seconds: float = 2.0) -> Path:
    _ffmpeg(
        "-f", "lavfi", "-i", f"color={colour}:s={WIDTH}x{HEIGHT}:r={FPS}:d={seconds}",
        "-c:v", "libx264", "-crf", "0", "-pix_fmt", "yuv420p", *_BT709, "-color_range", "tv",
        str(path),
    )
    return path


def _tone(path: Path, frequency: int) -> Path:
    _ffmpeg("-f", "lavfi", "-i", f"sine=frequency={frequency}:duration=2", str(path))
    return path


def _clip(clip_id: str, track: str, asset: str, *, at: float, to: float, status: str) -> dict:
    return {
        "id": clip_id, "track": track, "clipType": "media", "asset": asset,
        "at": at, "from": 0, "to": to - at, "hold": to - at, "status": status,
    }


def _timeline(*clips: dict, tracks: list[dict] | None = None) -> dict:
    return {
        "theme": "banodoco-default",
        "theme_overrides": {"visual": {"canvas": {"width": WIDTH, "height": HEIGHT, "fps": FPS}}},
        "tracks": tracks if tracks is not None else [
            {"id": "V1", "kind": "visual", "label": "V1"},
            {"id": "V2", "kind": "visual", "label": "V2"},
        ],
        "clips": list(clips),
    }


def _workspace(root: Path, timeline: dict, assets: dict[str, dict]) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    timeline_path = root / "timeline.json"
    assets_path = root / "assets.json"
    timeline_path.write_text(json.dumps(timeline), encoding="utf-8")
    assets_path.write_text(json.dumps({"assets": assets}), encoding="utf-8")
    return timeline_path, assets_path


def _request(timeline_path: Path, assets_path: Path) -> RenderRequest:
    return RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(timeline_path),
        assets_registry_path=str(assets_path),
        output_name="out.mp4",
        backend_config={"rendering.ffmpeg": {}},
    )


def _frame_count(path: Path) -> int:
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout)
    return int(probe["streams"][0]["nb_read_frames"])


def _centre_pixel(path: Path, at: float) -> list[int]:
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-ss", str(at), "-i", str(path), "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        check=True, capture_output=True,
    ).stdout
    frame = np.frombuffer(raw, dtype=np.uint8).reshape(HEIGHT, WIDTH, 3)
    return [int(value) for value in frame[HEIGHT // 2, WIDTH // 2]]


def _has_audio(path: Path) -> bool:
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "a",
         "-show_entries", "stream=codec_type", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout)
    return bool(probe["streams"])


def _colours(tmp_path: Path) -> dict[str, dict]:
    return {
        "take-draft": {"file": str(_source(tmp_path / "draft.mp4", "blue")), "type": "video", "duration": 2.0},
        "take-out": {"file": str(_source(tmp_path / "out.mp4", "red")), "type": "video", "duration": 2.0},
    }


def test_a_draft_above_an_output_clip_keeps_the_output_pixel(tmp_path) -> None:
    """V1 is topmost; a draft take there must not cover the output take on V2."""
    timeline_path, assets_path = _workspace(
        tmp_path / "project",
        _timeline(
            _clip("take-draft", "V1", "take-draft", at=0, to=2, status="draft"),
            _clip("take-out", "V2", "take-out", at=0, to=2, status="output"),
        ),
        _colours(tmp_path),
    )
    projection = Timeline.load(timeline_path).for_render().to_json_data()
    assert [clip["id"] for clip in projection["clips"]] == ["take-out"]

    out_path = tmp_path / "out" / "film.mp4"
    render_facade.render(timeline_path, assets_path, out_path, selector="rendering.ffmpeg")

    pixel = _centre_pixel(out_path, 1.0)
    print(f"R1_1_CENTRE_PIXEL t=1s rgb={pixel}")
    red, green, blue = pixel
    assert red > 150 and blue < 80 and green < 80, pixel


def test_a_draft_after_an_output_clip_does_not_extend_the_export(tmp_path) -> None:
    """TS-8 D2: the export length counts only rendering clips."""
    timeline_path, assets_path = _workspace(
        tmp_path / "project",
        _timeline(
            _clip("take-out", "V2", "take-out", at=0, to=1, status="output"),
            _clip("take-draft", "V1", "take-draft", at=1, to=2, status="draft"),
        ),
        _colours(tmp_path),
    )
    projection = Timeline.load(timeline_path).for_render().to_json_data()
    expected = timeline_export_duration_frames(projection, FPS)
    assert expected == FPS

    out_path = tmp_path / "out" / "film.mp4"
    render_facade.render(timeline_path, assets_path, out_path, selector="rendering.ffmpeg")

    frames = _frame_count(out_path)
    print(f"R1_1_EXPORT_FRAMES expected={expected} got={frames}")
    assert frames == expected
    # The export still holds the output clip, and no frame after it.
    red, green, blue = _centre_pixel(out_path, 0.5)
    assert red > 150 and blue < 80, _centre_pixel(out_path, 0.5)


def test_no_draft_audio_input_reaches_the_ffmpeg_argv(tmp_path, monkeypatch) -> None:
    """A draft clip on an audio track is neither an ffmpeg input nor in the output."""
    tones = {
        "tone-out": {"file": str(_tone(tmp_path / "tone-out.wav", 440)), "type": "audio", "duration": 2.0},
        "tone-draft": {"file": str(_tone(tmp_path / "tone-draft.wav", 880)), "type": "audio", "duration": 2.0},
    }
    assets = {**_colours(tmp_path), **tones}
    timeline_path, assets_path = _workspace(
        tmp_path / "project",
        _timeline(
            _clip("take-out", "V2", "take-out", at=0, to=2, status="output"),
            _clip("audio-out", "A1", "tone-out", at=0, to=1, status="output"),
            _clip("audio-draft", "A1", "tone-draft", at=1, to=2, status="draft"),
            tracks=[
                {"id": "V1", "kind": "visual", "label": "V1"},
                {"id": "V2", "kind": "visual", "label": "V2"},
                {"id": "A1", "kind": "audio", "label": "A1"},
            ],
        ),
        assets,
    )
    workspace = tmp_path / "render"
    (workspace / "outputs").mkdir(parents=True)
    request = _request(timeline_path, assets_path)
    request_path = workspace / "request.json"
    result_path = workspace / "render-result.json"
    request_path.write_text(json.dumps(request.to_dict()), encoding="utf-8")

    argvs: list[list[str]] = []
    real_run = subprocess.run

    def capture(argv, *args, **kwargs):
        if isinstance(argv, list) and argv and argv[0] == "ffmpeg":
            argvs.append(list(argv))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(ffmpeg_run.subprocess, "run", capture)
    assert ffmpeg_run.main(["render", "--request", str(request_path), "--result", str(result_path)]) == 0
    assert not json.loads(result_path.read_text(encoding="utf-8")).get("error")

    assert len(argvs) == 1
    inputs = [argvs[0][index + 1] for index, item in enumerate(argvs[0]) if item == "-i"]
    print(f"R1_1_FFMPEG_INPUTS {inputs}")
    assert any(item.endswith("tone-out.wav") for item in inputs)
    assert not any("tone-draft" in item for item in argvs[0])
    # The builder the renderer used agrees, and the output keeps the rendering audio only.
    rebuilt = command.build_render_command(request, workspace, scratch_dir=workspace)
    assert not any("tone-draft" in item for item in rebuilt)
    assert _has_audio(workspace / "outputs" / "out.mp4")
    assert _frame_count(workspace / "outputs" / "out.mp4") == 2 * FPS


def _load_builder():
    spec = importlib.util.spec_from_file_location(
        "minkhole_build_fixture_predicate", FIXTURE_DIR / "build_fixture.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = _load_builder()
STRUCTURE = builder.load_structure(FIXTURE_DIR / "structure.json")


@pytest.fixture(scope="module")
def unfiltered_export(tmp_path_factory) -> dict:
    """The authored fixture timeline, with every draft, guide and previs clip, through rendering.ffmpeg."""
    out_dir = tmp_path_factory.mktemp("minkhole-unfiltered")
    built = builder.build_fixture(STRUCTURE, out_dir)
    exported = builder.export_output_video(STRUCTURE, built)
    workspace = out_dir / "agent-render"
    (workspace / "outputs").mkdir(parents=True)
    # No for_render() pre-pass: the authored document as the managed route materialises it.
    authored = json.loads(Path(built["timeline_path"]).read_text(encoding="utf-8"))
    authored["output"] = {"resolution": "640x360", "fps": 24, "file": "export.mp4"}
    (workspace / "timeline.json").write_text(json.dumps(authored), encoding="utf-8")
    assets = {}
    for clip in authored["clips"]:
        stem = clip["asset"]
        assets.setdefault(stem, {
            "type": "video",
            "file": str((out_dir / "media" / f"{stem}.mp4").resolve()),
            "duration": clip["hold"],
        })
    (workspace / "assets.json").write_text(json.dumps({"assets": assets}), encoding="utf-8")
    request = _request(workspace / "timeline.json", workspace / "assets.json")
    request_path = workspace / "request.json"
    result_path = workspace / "render-result.json"
    request_path.write_text(json.dumps(request.to_dict()), encoding="utf-8")
    assert ffmpeg_run.main(["render", "--request", str(request_path), "--result", str(result_path)]) == 0
    result = json.loads(result_path.read_text(encoding="utf-8"))
    assert result.get("video"), result
    scratch = out_dir / "scratch"
    scratch.mkdir()
    return {
        "authored": authored,
        "exported": exported,
        "workspace": workspace,
        "request": request,
        "argv": command.build_render_command(request, workspace, scratch_dir=scratch),
    }


def test_the_unfiltered_fixture_routes_to_ffmpeg_and_exports_the_projection_length(unfiltered_export) -> None:
    authored = unfiltered_export["authored"]
    assert len(authored["clips"]) == 94
    assert choose_renderer(authored, remotion_ok=True) == ("rendering.ffmpeg", None)
    frames = _frame_count(unfiltered_export["workspace"] / "outputs" / "out.mp4")
    projection = Timeline.load(Path(unfiltered_export["workspace"] / "timeline.json")).for_render().to_json_data()
    print(f"R1_1_MINKHOLE_FRAMES expected={timeline_export_duration_frames(projection, 24)} got={frames}")
    assert frames == timeline_export_duration_frames(projection, 24) == 1269


def test_the_unfiltered_fixture_exports_the_projection_frames(unfiltered_export) -> None:
    """Every frame the renderer composes is the projection's frame at that index.

    The renderer's own filter graph is run to framemd5 instead of libx264 and
    compared with the builder's stream-copy export of the Output-only
    projection.
    """
    argv = unfiltered_export["argv"]
    graph_argv = argv[: argv.index("-c:v")] + ["-f", "framemd5", "-"]
    digests = builder.framemd5_digests(
        subprocess.run(graph_argv, check=True, capture_output=True, text=True).stdout
    )
    expected = builder.framemd5_digests(
        Path(unfiltered_export["exported"]["framemd5_path"]).read_text(encoding="utf-8")
    )
    assert len(digests) == len(expected) == 1269
    differing = [index for index, (got, want) in enumerate(zip(digests, expected)) if got != want]
    assert not differing, f"{len(differing)} of 1269 frames differ from the projection (first: {differing[:12]})"
