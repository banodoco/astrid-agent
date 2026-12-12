"""TS-19 phase 1: Minkhole-structure fixture and Agent output-only export.

Lane/status mapping is the ruled authored choice recorded in
build_fixture.py and structure.json: approved take -> ``output``, any
other take -> ``draft``, plan inputs -> ``guide``, previs -> ``previs``
(within a shot the last take is the approved one).  The Agent export of
the Output-only view is the same projection the source-role tests use:
``Timeline.load(...).for_render().to_json_data()`` (the path behind
``_serialize_timeline`` in the rendering backend).  Its clips list is
the render report asserted here.  The exported video is a frame-exact
concat of the output placeholders; its framemd5 is printed for the
phase-2 App preview comparison.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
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


def test_export_video_frames_are_exactly_the_output_placeholders(built) -> None:
    exported = built["exported"]
    digests = builder.framemd5_digests(exported["framemd5"])
    outputs = builder.output_occurrences(STRUCTURE)
    expected_frames = sum(int(round(occ["duration_s"] * builder.FPS)) for occ in outputs)
    assert len(digests) == expected_frames

    expected_digests: list[str] = []
    for occ in outputs:
        rel = builder.placeholder_relpath(occ["object_id"], occ["duration_s"])
        expected_digests.extend(builder.framemd5_digests(builder.framemd5_of(built["out_dir"] / rel)))
    assert digests == expected_digests

    framemd5_path = Path(exported["framemd5_path"])
    print(f"TS19_FRAME_MD5_PATH={framemd5_path}")
    print(f"TS19_FRAME_MD5_SHA256={hashlib.sha256(framemd5_path.read_bytes()).hexdigest()}")
    print(f"TS19_EXPORT_SHA256={hashlib.sha256(Path(exported['export_path']).read_bytes()).hexdigest()}")
    print(f"TS19_EXPORT_FRAMES={len(digests)}")


def test_placeholders_and_export_carry_bt709_color_tags(built) -> None:
    expected = {
        "color_space": "bt709",
        "color_primaries": "bt709",
        "color_transfer": "bt709",
        "color_range": "tv",
    }
    media_files = sorted((built["out_dir"] / "media").glob("*.mp4"))
    assert len(media_files) == 82
    for media_path in media_files:
        assert builder.probe_video_color_tags(media_path) == expected, media_path.name
    # The Agent export is a stream copy of the placeholders; it keeps the tags.
    assert builder.probe_video_color_tags(Path(built["exported"]["export_path"])) == expected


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
