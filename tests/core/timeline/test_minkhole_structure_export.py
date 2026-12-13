"""TS-19: Minkhole-structure fixture and Agent output-only export.

Lane/status mapping is the ruled authored choice recorded in
build_fixture.py and structure.json: approved take -> ``output``, any
other take -> ``draft``, plan inputs -> ``guide``, previs -> ``previs``
(within a shot the last take is the approved one).  The Agent export of
the Output-only view is the same projection the source-role tests use:
``Timeline.load(...).for_render().to_json_data()`` (the path behind
``_serialize_timeline`` in the rendering backend).  Its clips list is
the render report asserted here.

Phase 5: the exported video follows the projection at every absolute
frame index: output segments sit at their authored positions and the
two ranges no output clip covers (planned shots s05 and s14) are black,
1269 frames in total at 24 fps.  The phase-1 gapless concat (1095
frames) was the test harness's own construction, not the Agent
renderer; ``test_real_agent_renderer_keeps_gaps_black_at_authored_positions``
pins the real ``rendering.ffmpeg`` path to the same timing.

Phase 6: placeholders default to bt709 limited range (tv), matching
real creator media; ``pc`` remains an option in the builder (the
phase-4 experiment) and the colour-tag test asserts the tags for the
range actually built.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "timeline-status" / "minkhole_structure"


def _load_builder():
    spec = importlib.util.spec_from_file_location("minkhole_build_fixture", FIXTURE_DIR / "build_fixture.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = _load_builder()
STRUCTURE = builder.load_structure(FIXTURE_DIR / "structure.json")


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("minkhole-fixture")
    result = builder.build_fixture(STRUCTURE, out_dir)
    result["exported"] = builder.export_output_video(STRUCTURE, result)
    return result


def test_structure_counts_and_mapping() -> None:
    assert STRUCTURE["mapping"] == {
        "approved_take": "output", "other_take": "draft",
        "plan_input": "guide", "previs": "previs",
        "take_lane": "V1", "input_lane": "V2", "previs_lane": "V2",
    }
    assert "last take" in STRUCTURE["approved_take_rule"]
    counts = STRUCTURE["counts"]
    assert counts["shots"] == 17
    assert counts["placements"] == 17
    assert counts["occurrences"] == 94
    assert counts["by_status"] == {"draft": 7, "guide": 69, "output": 13, "previs": 5}
    assert counts["by_role"] == {"input": 69, "previs": 5, "take": 20}
    assert counts["distinct_objects"] == 66
    assert counts["distinct_output_objects"] == 9
    assert counts["skipped_null_inputs"] == 8
    assert len({shot["shot_id"] for shot in STRUCTURE["shots"]}) == 17
    assert len({occ["clip_id"] for occ in STRUCTURE["occurrences"]}) == 94
    assert all(occ["object_id"] for occ in STRUCTURE["occurrences"])


def test_placeholder_media_deterministic_sha256_twice(built, tmp_path) -> None:
    checked = 0
    represented = set()
    for occ in STRUCTURE["occurrences"]:
        if occ["status"] in represented:
            continue
        represented.add(occ["status"])
        rel = builder.placeholder_relpath(occ["object_id"], occ["duration_s"])
        original = (built["out_dir"] / rel).read_bytes()
        again_path = builder.make_placeholder(occ["object_id"], occ["duration_s"], tmp_path / rel)
        assert hashlib.sha256(again_path.read_bytes()).hexdigest() == hashlib.sha256(original).hexdigest()
        checked += 1
    assert checked == 4  # one representative per status

    # The pc option stays deterministic too (two encodes, one object).
    occ = STRUCTURE["occurrences"][0]
    rel = builder.placeholder_relpath(occ["object_id"], occ["duration_s"])
    first = builder.make_placeholder(occ["object_id"], occ["duration_s"], tmp_path / "pc-a" / rel, "pc")
    second = builder.make_placeholder(occ["object_id"], occ["duration_s"], tmp_path / "pc-b" / rel, "pc")
    assert hashlib.sha256(first.read_bytes()).hexdigest() == hashlib.sha256(second.read_bytes()).hexdigest()
    assert builder.probe_video_color_tags(first)["color_range"] == "pc"
    with pytest.raises(ValueError):
        builder.make_placeholder(occ["object_id"], occ["duration_s"], tmp_path / "bad.mp4", "bogus")


def test_agent_export_report_lists_only_output_clips(built) -> None:
    from astrid.core.timeline.banodoco_composer import Timeline

    timeline_path: Path = built["timeline_path"]
    before = hashlib.sha256(timeline_path.read_bytes()).hexdigest()
    stored = Timeline.load(timeline_path).to_json_data()
    assert len(stored["clips"]) == 94

    # The Agent Output-only export projection (render report = its clips).
    rendered = Timeline.load(timeline_path).for_render().to_json_data()
    expected_output_ids = [occ["clip_id"] for occ in STRUCTURE["occurrences"] if occ["status"] == "output"]
    assert len(expected_output_ids) == 13
    assert [clip["id"] for clip in rendered["clips"]] == expected_output_ids
    excluded_ids = {occ["clip_id"] for occ in STRUCTURE["occurrences"] if occ["status"] != "output"}
    assert excluded_ids.isdisjoint(clip["id"] for clip in rendered["clips"])
    assert {t["id"] for t in stored["tracks"]} == {t["id"] for t in rendered["tracks"]}
    # Export must not rewrite the authored document.
    assert hashlib.sha256(timeline_path.read_bytes()).hexdigest() == before


def test_export_video_frames_follow_projection_at_every_index(built) -> None:
    exported = built["exported"]
    digests = builder.framemd5_digests(exported["framemd5"])
    spans = builder.projection_spans(STRUCTURE)
    gaps = builder.projection_gaps(STRUCTURE)
    assert gaps == [(475, 571), (891, 969)]
    total = spans[-1][2]
    segment_frames = sum(end - start for _occ, start, end in spans)
    assert (total, segment_frames) == (1269, 1095)
    assert len(digests) == total

    # One black digest for every gap frame (both black segments agree).
    black_digests = set()
    for black_path in exported["black_segments"].values():
        black_digests.update(builder.framemd5_digests(builder.framemd5_of(black_path)))
    assert len(black_digests) == 1
    black_digest = black_digests.pop()

    # Expected frame at every absolute index: the segment's placeholder
    # frame inside a span, black inside a gap.
    expected_digests: list[str] = [black_digest] * total
    for occ, start, end in spans:
        rel = builder.placeholder_relpath(occ["object_id"], occ["duration_s"])
        placeholder_digests = builder.framemd5_digests(builder.framemd5_of(built["out_dir"] / rel))
        assert len(placeholder_digests) == end - start
        expected_digests[start:end] = placeholder_digests
    assert digests == expected_digests

    framemd5_path = Path(exported["framemd5_path"])
    print(f"TS19_FRAME_MD5_PATH={framemd5_path}")
    print(f"TS19_FRAME_MD5_SHA256={hashlib.sha256(framemd5_path.read_bytes()).hexdigest()}")
    print(f"TS19_EXPORT_SHA256={hashlib.sha256(Path(exported['export_path']).read_bytes()).hexdigest()}")
    print(f"TS19_EXPORT_FRAMES={len(digests)}")
    print(f"TS19_BLACK_DIGEST={black_digest}")


def _raw_frame_yuv420p(media_path: Path, index: int) -> bytes:
    return subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(media_path),
         "-vf", f"select='eq(n\\,{index})'", "-vsync", "vfr", "-frames:v", "1",
         "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"],
        check=True, capture_output=True,
    ).stdout


def test_real_agent_renderer_keeps_gaps_black_at_authored_positions(built, tmp_path) -> None:
    """The routed real renderer (rendering.ffmpeg) must not collapse s05/s14.

    Its stream-copy cut list requires clips tiling the frame line from 0
    without gap or overlap, so this projection takes the filter-graph
    path over a black base of the full authored duration, with each clip
    placed at its authored start frame.
    """
    from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
    from astrid.core.rendering.routing import choose_renderer
    from astrid.core.timeline.banodoco_composer import Timeline
    from astrid.packs.rendering.rendering.renderers.ffmpeg import command
    from astrid.packs.rendering.rendering.renderers.ffmpeg import run as ffmpeg_run

    workspace = tmp_path / "agent-render"
    (workspace / "outputs").mkdir(parents=True)
    rendered = Timeline.load(built["timeline_path"]).for_render().to_json_data()
    rendered["output"] = {"resolution": "640x360", "fps": 24, "file": "export.mp4"}
    (workspace / "timeline.json").write_text(json.dumps(rendered), encoding="utf-8")
    assets = {}
    for clip in rendered["clips"]:
        stem = clip["asset"]
        if stem not in assets:
            assets[stem] = {
                "type": "video",
                "file": str((built["out_dir"] / "media" / f"{stem}.mp4").resolve()),
                "duration": clip["hold"],
            }
    (workspace / "assets.json").write_text(json.dumps({"assets": assets}), encoding="utf-8")
    request = RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(workspace / "timeline.json"),
        assets_registry_path=str(workspace / "assets.json"),
        output_name="out.mp4",
        backend_config={"rendering.ffmpeg": {}},
    )

    # Routing: a structurally media-only projection goes to FFmpeg.
    assert choose_renderer(rendered, remotion_ok=True) == ("rendering.ffmpeg", None)

    report = ffmpeg_run.support(request, workspace=workspace)
    assert report.supported, report.reasons
    assert report.features["concat_copy"] is False
    assert report.features["stream_copy"] is False

    inputs = command.resolve_render_command_inputs(request, workspace)
    assert command.render_path(inputs) == "filter_graph"
    filters, copy_video_input = command.build_filter_graph(inputs)
    assert copy_video_input is None
    assert filters[0].startswith("color=c=black:s=640x360:r=24:d=52.875000")
    graph = ";".join(filters)
    # Authored starts after the two gaps (s06 at 571, s15 at 969).
    assert "+571/24/TB" in graph
    assert "+969/24/TB" in graph

    scratch = workspace / "scratch"
    scratch.mkdir()
    argv = command.build_render_command(request, workspace, scratch_dir=scratch)
    subprocess.run(argv, check=True, capture_output=True)
    out_path = workspace / "outputs" / "out.mp4"

    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
         "-show_entries", "stream=nb_read_frames", "-of", "json", str(out_path)],
        check=True, capture_output=True, text=True,
    ).stdout)
    assert int(probe["streams"][0]["nb_read_frames"]) == 1269

    # Gap frames are limited-range black (Y=16 everywhere); the frames
    # immediately before each gap are segment content, not black.
    luma_size = 640 * 360
    for gap_index in (475, 570, 891, 968):
        raw = _raw_frame_yuv420p(out_path, gap_index)
        assert len(raw) == luma_size * 3 // 2
        assert set(raw[:luma_size]) == {16}, gap_index
    for content_index in (474, 571, 890, 969):
        raw = _raw_frame_yuv420p(out_path, content_index)
        assert set(raw[:luma_size]) != {16}, content_index


def test_placeholders_and_export_carry_bt709_color_tags(built) -> None:
    # The built range is the builder default: limited (tv) since phase 6,
    # matching real creator media.  Assert the tags for the chosen range.
    chosen_range = built.get("color_range", builder.DEFAULT_COLOR_RANGE)
    assert chosen_range == builder.DEFAULT_COLOR_RANGE == "tv"
    expected = {
        "color_space": "bt709",
        "color_primaries": "bt709",
        "color_transfer": "bt709",
        "color_range": chosen_range,
    }
    media_files = sorted((built["out_dir"] / "media").glob("*.mp4"))
    assert len(media_files) == 82
    for media_path in media_files:
        assert builder.probe_video_color_tags(media_path) == expected, media_path.name
    # The Agent export is a stream copy of the placeholders; it keeps the tags.
    assert builder.probe_video_color_tags(Path(built["exported"]["export_path"])) == expected
    # Gap black segments carry the same range, keeping one coherent stream.
    for black_path in built["exported"]["black_segments"].values():
        assert builder.probe_video_color_tags(black_path) == expected


def test_fixture_timeline_json_is_valid_document(built) -> None:
    document = json.loads(Path(built["timeline_path"]).read_text(encoding="utf-8"))
    assert {track["id"] for track in document["tracks"]} == {
        "V1", "V2", "A1", "A2", "A3", "A4", "A5", "A6", "VO1",
    }
    by_clip = {clip["id"]: clip for clip in document["clips"]}
    for occ in STRUCTURE["occurrences"]:
        clip = by_clip[occ["clip_id"]]
        assert clip["status"] == occ["status"]
        assert clip["track"] == occ["lane"]
        assert clip["at"] == occ["at_s"]
        assert clip["hold"] == occ["duration_s"]
        assert (built["out_dir"] / "media" / f"{clip['asset']}.mp4").is_file()
    assert shutil.which("ffmpeg") is not None
