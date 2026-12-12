from __future__ import annotations



import copy
import json
from pathlib import Path

import pytest

from astrid.core.timeline.duration import clip_end_frame, clip_start_frame, clip_timeline_duration
from astrid.core.timeline.shot_composition import (
    MissingDependencyError,
    ShotCompositionValidationError,
    validate_shot_composition,
)
from astrid.core.timeline.shot_composition_projection import (
    ShotCompositionProjectionError,
    _build_track_group,
    project_shot_composition,
)
from astrid.core.timeline.validators.meta import MetaValidationError
from astrid.sdk.timeline_editing import _clip_duration

FIXTURE = Path(__file__).parents[1] / "fixtures" / "timeline" / "shot_composition.json"
ORDER_FIXTURE = FIXTURE.with_name("shot_track_order.json")
MEDIA_PROJECTION_FIXTURE = Path(__file__).parents[1] / "editing_conformance" / "fixtures" / "occurrence_media_projection.json"


def graph() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def test_occurrence_timing_is_media_specific_and_matches_shared_projection_vectors() -> None:
    vectors = json.loads(MEDIA_PROJECTION_FIXTURE.read_text(encoding="utf-8"))
    source = graph()
    source["occurrences"][0].update(vectors["occurrence"])
    source["occurrences"][1].update(vectors["next_occurrence"])
    revision = next(
        item for item in source["shot_revisions"]
        if item["shot_id"] == "shot-alpha" and item["revision_id"] == "rev-a"
    )
    timeline = revision["internal_timeline_revision"]["timeline"]
    timeline["tracks"] = copy.deepcopy(vectors["tracks"])
    timeline["clips"] = copy.deepcopy(vectors["clips"])
    revision["assets"] = copy.deepcopy(vectors["assets"])

    parent_config = {
        "output": {"resolution": "1280x720", "fps": 30, "file": "canonical.mp4"},
        "tracks": [{"id": "parent-visual-lane", "kind": "visual", "label": "Shots"}],
        "clips": [copy.deepcopy(vectors["parent_clip"])],
        "registry": {"assets": {"standalone-source": {"object_id": "object-standalone-source", "type": "image/png"}}},
    }
    projected = project_shot_composition(source, base_config=parent_config)
    clips = {
        clip["app"]["astrid_shot_composition"]["source_clip_id"]: clip
        for clip in projected.config["clips"]
        if clip.get("shot_occurrence_id") == "occ-1"
    }

    for clip_id, expected in vectors["expected"].items():
        clip = clips[clip_id]
        assert clip["at"] == pytest.approx(expected["at"]), clip_id
        assert clip["from"] == pytest.approx(expected["from"]), clip_id
        if "to" in expected:
            assert clip["to"] == pytest.approx(expected["to"]), clip_id
        if "hold" in expected:
            assert clip["hold"] == pytest.approx(expected["hold"]), clip_id
        assert clip.get("speed") == expected.get("speed"), clip_id
        assert _clip_duration(clip) == pytest.approx(expected["timeline_duration"]), clip_id
    assert clips["audio-track-inherited"]["app"]["astrid_shot_composition"]["source_offset"] == 350
    assert clips["audio-track-inherited"]["app"]["astrid_shot_composition"]["speed"] == 1.5
    assert projected.config["clips"][0] == vectors["parent_clip"]
    tracks = {track["id"]: track for track in projected.config["tracks"]}
    assert all(clip["track"] in tracks for clip in projected.config["clips"])
    assert tracks[clips["collision-parent-kind-wins"]["track"]]["kind"] == "audio"
    assert timeline["clips"] == vectors["clips"]
    assert projected.registry["assets"]["lane-audio-source"]["type"] == "audio"


def test_asset_media_classification_requires_an_exact_asset_id() -> None:
    from astrid.core.timeline.shot_composition_projection import _audio_clip

    assert not _audio_clip(
        {"asset_id": "picture-source", "track": "untyped"},
        track_definitions=[{"id": "untyped"}],
        revision={"assets": [{"media_type": "audio/wav"}]},
    )


def test_shot_visual_group_keeps_inner_order_properties_and_audio_suffix():
    fixture = json.loads(ORDER_FIXTURE.read_text(encoding="utf-8"))
    config = {"tracks": copy.deepcopy(fixture["film_tracks"])}
    shot_tracks = fixture["shot_tracks"]
    _build_track_group(config, {"tracks": shot_tracks}, {"occurrence_id": "occ", "track": "picture"}, [])
    assert [track["id"] for track in config["tracks"]] == [
        "occ~chrome", "occ~type", "occ~fx", "occ~sprite", "occ~plate",
        "picture", "sprite", "plate", "vo", "music", "sfx",
    ]
    assert config["tracks"][2] == {
        **shot_tracks[2], "id": "occ~fx",
        "app": {"group": {"id": "occ", "sourceTrack": "fx"}},
    }
    assert config["tracks"][-1] == shot_tracks[-1]


def test_projection_preserves_frames_trim_audio_and_occurrence_placement() -> None:
    source = graph()
    revision = next(item for item in source["shot_revisions"] if item["shot_id"] == "shot-alpha" and item["revision_id"] == "rev-a")
    revision["internal_timeline_revision"]["timeline"]["clips"][0].pop("duration_ms")
    revision["internal_timeline_revision"]["timeline"]["clips"][0].update({"from": 2, "to": 10, "speed": 2})
    occurrence = source["occurrences"][0]
    occurrence.update({"duration_ms": 1000, "source_offset": 7, "speed": 1.5, "gain": 0.5, "muted": True})

    projected = project_shot_composition(source)
    video = next(item for item in projected.config["clips"] if item["shot_occurrence_id"] == "occ-1" and item["app"]["astrid_shot_composition"]["source_clip_id"] == "alpha-video")
    assert video["at"] == 0
    assert video["from"] == pytest.approx(2.007)
    assert video["to"] == pytest.approx(4.007)  # one second of the two-times-speed source remains
    assert video["volume"] == 0
    assert video["app"]["astrid_shot_composition"]["source_offset"] == 7
    assert video["app"]["astrid_shot_composition"]["speed"] == 1.5
    assert video["app"]["astrid_shot_composition"]["muted"] is True
    assert clip_start_frame(video, 30) == 0
    assert clip_end_frame(video, 30) == 30

    audio = next(item for item in projected.config["clips"] if item["shot_occurrence_id"] == "occ-1" and item["app"]["astrid_shot_composition"]["source_clip_id"] == "alpha-audio")
    assert audio["track"] == "audio"
    assert audio["hold"] == 1


def test_projection_canonicalizes_stored_legacy_registry_without_mutating_graph() -> None:
    source = graph()
    revision = next(item for item in source["shot_revisions"] if item["shot_id"] == "shot-alpha")
    legacy_source = {"media_id": "m-image", "width": 1672, "height": 941, "resolution": "1672x941"}
    asset = copy.deepcopy(revision["assets"][0])
    asset.update(asset_id="legacy-image", object_id="m-image", media_type="image/png", source=legacy_source)
    revision["assets"] = [asset]
    projected = project_shot_composition(source)
    occurrence_entry = projected.registry["assets"]["legacy-image"]
    assert occurrence_entry["media_id"] == "m-image"
    assert occurrence_entry["resolution"] == "1672x941"
    assert "width" not in occurrence_entry and "height" not in occurrence_entry
    assert revision["assets"][0]["source"] == legacy_source


def test_linked_occurrences_remain_distinct_and_export_metadata_is_qualified() -> None:
    projected = project_shot_composition(graph())
    linked = [item for item in projected.config["clips"] if item.get("shot_id") == "shot-alpha"]
    assert {item["shot_occurrence_id"] for item in linked} >= {"occ-1", "occ-2", "occ-3"}
    assert len({item["id"] for item in linked}) == len(linked)
    assert projected.outputs[0]["output_identity"].endswith("occurrence/occ-1/output/final-video")
    assert projected.outputs[0]["output_identity"] != projected.outputs[1]["output_identity"]
    assert projected.config["app"]["astrid_shot_composition"]["outputs"][0]["occurrence_id"] == "occ-1"


def test_projection_reports_missing_dependency_before_downstream_reads() -> None:
    source = graph()
    source["shot_revisions"][1]["dependencies"] = [{"shot_id": "missing", "revision_id": "rev-x", "required": True}]
    with pytest.raises(MissingDependencyError):
        project_shot_composition(source)


def test_shot_payload_meta_is_validated_by_canonical_and_projection_entrypoints() -> None:
    source = graph()
    source["shot_revisions"][0]["payload"] = {"meta": {"org.example.notes": None}}

    with pytest.raises(MetaValidationError, match=r"shot_revisions\[0\].payload.meta"):
        validate_shot_composition(source)
    with pytest.raises(MetaValidationError, match=r"shot_revisions\[0\].payload.meta"):
        project_shot_composition(source)


def test_deeper_nesting_and_unsupported_compositing_fail_closed() -> None:
    nested = graph()
    nested["shot_revisions"][0]["internal_timeline_revision"]["timeline"]["clips"][0]["clip_type"] = "shot"
    with pytest.raises(ShotCompositionProjectionError, match="deeper shot nesting"):
        project_shot_composition(nested)

    compositing = graph()
    compositing["shot_revisions"][0]["internal_timeline_revision"]["timeline"]["compositing"] = "screen"
    with pytest.raises(ShotCompositionProjectionError, match="unsupported compositing"):
        project_shot_composition(compositing)


def test_blank_child_keeps_bounded_occurrence_and_blank_output_metadata() -> None:
    source = graph()
    revision = next(item for item in source["shot_revisions"] if item["shot_id"] == "shot-beta")
    revision["internal_timeline_revision"]["timeline"]["clips"] = []
    projected = project_shot_composition(source)
    output = next(item for item in projected.outputs if item["occurrence_id"] == "occ-4")
    assert output["blank"] is True
    assert output["duration_ms"] == 1200
    assert not any(item.get("shot_occurrence_id") == "occ-4" for item in projected.config["clips"])
    occurrence = next(item for item in projected.config["app"]["astrid_shot_composition"]["occurrences"] if item["occurrence_id"] == "occ-4")
    assert occurrence["blank"] is True
    assert occurrence["duration_seconds"] == 1.2


def test_projects_all_child_audio_clips_and_preserves_legacy_audio_as_read_only_metadata() -> None:
    source = graph()
    revision = next(item for item in source["shot_revisions"] if item["shot_id"] == "shot-alpha" and item["revision_id"] == "rev-a")
    timeline = revision["internal_timeline_revision"]["timeline"]
    timeline["clips"].append({
        "id": "alpha-audio-second",
        "clip_type": "media",
        "track": "audio",
        "at_ms": 500,
        "duration_ms": 700,
        "asset_id": "alpha-image",
    })
    legacy_audio = copy.deepcopy(revision["audio"])

    projected = project_shot_composition(source)
    child_audio = [clip for clip in projected.config["clips"] if clip["track"] == "audio"]

    assert {clip["id"] for clip in child_audio} >= {"occ-1:alpha-audio", "occ-1:alpha-audio-second"}
    assert projected.graph["shot_revisions"][1]["audio"] == legacy_audio
    assert "audio" not in projected.config


def test_managed_media_type_is_authoritative_and_unknown_media_stays_unknown() -> None:
    source = graph()
    revision = next(item for item in source["shot_revisions"] if item["shot_id"] == "shot-alpha" and item["revision_id"] == "rev-a")
    revision["assets"][0]["media_type"] = "image/png"
    revision["assets"][0]["type"] = "video"
    revision["assets"].append({
        "asset_id": "future-media",
        "object_id": "object-future-media",
        "digest": "sha256:" + "a" * 64,
        "scope": {"project_id": "project-001"},
        "role": "image",
        "media_type": "application/x-future",
    })
    revision["assets"].append({
        "asset_id": "missing-kind",
        "object_id": "object-missing-kind",
        "digest": "sha256:" + "b" * 64,
        "scope": {"project_id": "project-001"},
        "role": "image",
    })

    projected = project_shot_composition(source)

    assert projected.registry["assets"]["alpha-image"]["type"] == "image"
    assert projected.registry["assets"]["future-media"]["type"] == "unknown"
    assert projected.registry["assets"]["missing-kind"]["type"] == "unknown"


def test_invalid_present_managed_media_type_is_rejected() -> None:
    source = graph()
    revision = next(item for item in source["shot_revisions"] if item["shot_id"] == "shot-alpha" and item["revision_id"] == "rev-a")
    revision["assets"][0]["media_type"] = {"type": "image/png"}

    with pytest.raises(ShotCompositionProjectionError, match="media_type must be a non-empty string"):
        project_shot_composition(source)


@pytest.mark.parametrize(
    ("vector_id", "clip", "expected_duration", "expected_frames"),
    [
        ("hold-plain", {"id": "hold-plain", "at": 0.125, "hold": 0.5, "speed": 1}, 0.5, (4, 19)),
        ("duration-ms-fast", {"id": "duration-ms-fast", "at": 0.001, "hold": 0.017, "speed": 2}, 0.0085, (0, 1)),
        ("trim-slow", {"id": "trim-slow", "at": 0.1, "from": 2, "to": 3, "speed": 0.5}, 2, (3, 63)),
        ("trim-fast", {"id": "trim-fast", "at": 0.1, "from": 2, "to": 6, "speed": 2}, 2, (3, 63)),
        ("hold-fast-clipped", {"id": "hold-fast-clipped", "at": 0.25, "hold": 1.5, "speed": 2}, 0.75, (8, 31)),
        ("hold-slow-clipped", {"id": "hold-slow-clipped", "at": 0, "hold": 0.625, "speed": 0.5}, 1.25, (0, 38)),
    ],
)
def test_shared_visible_time_vectors_match_sdk_and_renderer_rounding(
    vector_id: str,
    clip: dict,
    expected_duration: float,
    expected_frames: tuple[int, int],
) -> None:
    assert _clip_duration(clip) == pytest.approx(expected_duration), vector_id
    assert clip_timeline_duration(clip) == pytest.approx(expected_duration), vector_id
    assert (clip_start_frame(clip, 30), clip_end_frame(clip, 30)) == expected_frames


@pytest.mark.parametrize(
    ("speed", "source_hold", "occurrence_duration", "expected_source_hold"),
    [
        (2, 4, 0.75, 1.5),
        (0.5, 1, 1.25, 0.625),
    ],
)
def test_projection_caps_visible_time_without_applying_speed_twice_or_mutating_source(
    speed: float,
    source_hold: float,
    occurrence_duration: float,
    expected_source_hold: float,
) -> None:
    source = graph()
    first_occurrence = source["occurrences"][0]
    source["occurrences"] = [first_occurrence]
    first_occurrence["duration_ms"] = round(occurrence_duration * 1000)
    revision = next(
        item for item in source["shot_revisions"]
        if item["shot_id"] == first_occurrence["shot_id"] and item["revision_id"] == first_occurrence["revision_id"]
    )
    timeline = revision["internal_timeline_revision"]["timeline"]
    original_clip = copy.deepcopy(timeline["clips"][0])
    timeline["clips"] = [{
        **original_clip,
        "id": "speed-vector",
        "at_ms": 0,
        "hold": source_hold,
        "speed": speed,
    }]
    timeline["clips"][0].pop("duration_ms", None)

    projected = project_shot_composition(source)
    clip = projected.config["clips"][0]

    assert clip["hold"] == pytest.approx(expected_source_hold)
    assert clip_timeline_duration(clip) == pytest.approx(occurrence_duration)
    assert timeline["clips"][0]["hold"] == source_hold
    assert timeline["clips"][0]["speed"] == speed


# Parent coverage retained during the Release-1 + Timeline merge.
def test_shot_only_layer_merge_matches_chapter_render_order_and_keeps_properties():
    from astrid.core.timeline.shot_composition_projection import _track_merge

    fixture = json.loads(ORDER_FIXTURE.read_text(encoding="utf-8"))
    config = {"tracks": copy.deepcopy(fixture["film_tracks"])}
    shot_tracks = fixture["shot_tracks"]
    _track_merge(config, {"tracks": shot_tracks})
    assert [track["id"] for track in config["tracks"]] == fixture["expected_order"]
    assert config["tracks"][3] == shot_tracks[2]


# RS1.11: use the same film fixture and declaration in all three repositories.
def _status_placement_case(renders=True):
    cases = json.loads(FIXTURE.with_name("shot-layering-v1.json").read_text())["cases"]
    source = next(case["input"] for case in cases if case["id"] == "film-picture-over-type")
    child = source["shot_revisions"][0]["internal_timeline_revision"]["timeline"]
    declaration = {"id": "x-final", "label": "Final", "colour": "#123456", "renders": renders, "description": "Final picture"}
    child["meta"] = {"astrid": {"statuses": [declaration]}}
    next(clip for clip in child["clips"] if clip["id"] == "vision-plate")["status"] = "x-final"
    original = source["occurrences"][0]
    repeated = copy.deepcopy(original)
    repeated.update(occurrence_id="occ-repeat", at_ms=40000, ordinal=1)
    for key in ("stable_deep_link", "output_identity"):
        repeated[key] = repeated[key].replace("occ-vision", "occ-repeat")
    source["occurrences"].append(repeated)
    return source, child, declaration


def _status_placement_projection(source, runtime):
    if not runtime:
        return project_shot_composition(source).config
    from astrid.core.timeline.shot_composition_projection import project_runtime_parent_composition

    return project_runtime_parent_composition(
        {"project_id": source["project"]["project_id"],
         "timeline_id": source["primary_timeline"]["document_id"],
         "revision_id": source["primary_timeline"]["head"]["revision_id"],
         "payload": {**source["parent_composition"], "occurrences": source["occurrences"]}},
        shot_revisions=[
            {**revision, "internal_timeline_revision_id": revision["internal_timeline_revision"]["revision_id"]}
            for revision in source["shot_revisions"]
        ],
        internal_timeline_revisions=[
            {"revision_id": revision["internal_timeline_revision"]["revision_id"],
             "payload": revision["internal_timeline_revision"]["timeline"]}
            for revision in source["shot_revisions"]
        ],
    ).config


@pytest.mark.parametrize("runtime", [False, True], ids=["graph", "runtime-closure"])
@pytest.mark.parametrize("rows,field,value", [
    ("occurrences", "role", "source"),
    ("occurrences", "status", "bogus"),
    ("clips", "role", "source"),
    ("tracks", "role", "source"),
    ("clips", "status", None),
    ("tracks", "status", "bogus"),
])
def test_projection_refuses_invalid_authored_rows_before_inheritance(runtime, rows, field, value):
    source, child, _ = _status_placement_case()
    for track in child["tracks"]:
        track["status"] = "output"
    owner = source if rows == "occurrences" else child
    owner[rows][0][field] = value
    before = copy.deepcopy(source)
    with pytest.raises(ShotCompositionValidationError, match=rf"{rows}\[0\]\.{field}"):
        _status_placement_projection(source, runtime)
    assert source == before


@pytest.mark.parametrize("runtime", [False, True], ids=["graph", "runtime-closure"])
@pytest.mark.parametrize("status", ["output", "reference", "previs", "guide", "draft", "x-review-2"])
def test_projection_keeps_valid_occurrence_status_and_explicit_overrides(runtime, status):
    from astrid.core.timeline.banodoco_composer import _exclude_source_tracks

    source, child, _ = _status_placement_case()
    source["occurrences"][0].update(status=status, meta={"notes": {"role": "source"}})
    child["clips"][0]["meta"] = {"notes": {"role": "source"}}
    projected = _status_placement_projection(source, runtime)
    _exclude_source_tracks(projected)
    ids = {clip["id"] for clip in projected["clips"]}
    assert "occ-vision:vision-plate" in ids  # Explicit, declared x-final.
    assert ("occ-vision:vision-title" in ids) == (status == "output")
    assert "occ-repeat:vision-title" in ids


@pytest.mark.parametrize("runtime", [False, True], ids=["graph", "runtime-closure"])
@pytest.mark.parametrize("renders", [True, False])
def test_child_status_declaration_survives_repeated_placement(runtime, renders):
    from astrid.core.timeline.banodoco_composer import _exclude_source_tracks

    source, child, declaration = _status_placement_case(renders)
    parent = source["parent_composition"]["config"]
    parent["meta"] = {"astrid": {"retained": "parent"}, "other": {"value": 1}}
    before = copy.deepcopy(source)
    standalone = copy.deepcopy(child)
    _exclude_source_tracks(standalone)
    expected = {clip["id"] for clip in standalone["clips"]}
    assert ("vision-plate" in expected) == renders
    projected = _status_placement_projection(source, runtime)
    assert projected["meta"] == {"astrid": {"retained": "parent", "statuses": [declaration]}, "other": {"value": 1}}
    _exclude_source_tracks(projected)
    actual = {clip["id"] for clip in projected["clips"]}
    for occurrence in ("occ-vision", "occ-repeat"):
        assert {clip_id.split(":", 1)[1] for clip_id in actual if clip_id.startswith(occurrence + ":")} == expected
    assert "clip-0" in actual
    assert source == before


@pytest.mark.parametrize("runtime", [False, True], ids=["graph", "runtime-closure"])
@pytest.mark.parametrize("owner", ["parent", "sibling", "undeclared-parent"])
def test_child_status_declaration_conflicts_are_explicit(runtime, owner):
    source, child, declaration = _status_placement_case()
    parent = source["parent_composition"]["config"]
    conflict = {**declaration, "renders": False}
    message = "conflicting timeline status declaration: x-final"
    if owner == "parent":
        parent["meta"] = {"astrid": {"statuses": [conflict]}}
    elif owner == "sibling":
        sibling = copy.deepcopy(source["shot_revisions"][0])
        sibling["revision_id"] = "vision-rev-2"
        sibling["internal_timeline_revision"]["revision_id"] = "vision-timeline-2"
        sibling["internal_timeline_revision"]["timeline"]["meta"]["astrid"]["statuses"] = [conflict]
        source["shot_revisions"].append(sibling)
        repeated = source["occurrences"][1]
        repeated["revision_id"] = "vision-rev-2"
        repeated["stable_deep_link"] = repeated["stable_deep_link"].replace("vision-rev-1", "vision-rev-2")
    else:
        parent["clips"][0]["status"] = "x-final"
        message = "conflicting timeline status ownership: x-final"
    before = copy.deepcopy(source)
    with pytest.raises(ShotCompositionProjectionError, match=message):
        _status_placement_projection(source, runtime)
    assert source == before
