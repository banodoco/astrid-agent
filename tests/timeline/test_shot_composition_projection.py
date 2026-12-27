from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from astrid.core.timeline.duration import clip_end_frame, clip_start_frame, clip_timeline_duration
from astrid.core.timeline.shot_composition import (
    MissingDependencyError,
    ShotCompositionValidationError,
    stable_occurrence_deep_link,
    stable_output_identity,
    validate_shot_composition,
)
from astrid.core.timeline.shot_composition_projection import (
    ShotCompositionProjectionError,
    _build_track_group,
    project_runtime_parent_composition,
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
    # shot-alpha rev-a's child ``audio`` track is declared by several
    # occurrences, so each gets its own instance (Plan 136 SWN-5).
    assert audio["track"] == "occ-1~audio"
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
    child_audio = [clip for clip in projected.config["clips"] if clip["track"] == "occ-1~audio"]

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

# --- Plan 136 SWN-5: Agent audio vectors V1-V6, V8 and RS1.6 (audio.md) ---
# Decoded-sample readback is TF-1; these tests pin the projection contract:
# per-occurrence instances, clip/track settings, placement and status. The
# peak helper mirrors the renderers' effective gain (track muted silences,
# otherwise track volume by clip volume) with the vectors' 0.50 tone factor.

def _swn5_revision(source, shot_id, revision_id, *, audio_track, audio_clip_id,
                   audio_asset_id, audio_clip_extra=None, clip_ms=4000):
    template = next(
        item for item in source["shot_revisions"]
        if item["shot_id"] == "shot-alpha" and item["revision_id"] == "rev-a"
    )
    revision = copy.deepcopy(template)
    revision["shot_id"] = shot_id
    revision["revision_id"] = revision_id
    revision["internal_timeline_revision"]["revision_id"] = f"internal-{revision_id}"
    timeline = revision["internal_timeline_revision"]["timeline"]
    timeline["tracks"] = [{"id": "video", "kind": "visual"}, audio_track]
    audio_clip = {
        "id": audio_clip_id, "clip_type": "media", "track": "audio",
        "at_ms": 0, "duration_ms": clip_ms, "asset_id": audio_asset_id,
    }
    if audio_clip_extra:
        audio_clip.update(audio_clip_extra)
    timeline["clips"] = [
        {"id": f"{shot_id}-video", "clip_type": "media", "track": "video",
         "at_ms": 0, "duration_ms": clip_ms, "asset_id": "alpha-image"},
        audio_clip,
    ]
    return revision

def _swn5_graph(*, reverse=False, same_revision=False, cafe_track_volume=0.2,
                cafe_clip_extra=None, bar_track_extra=None, bar_clip_extra=None,
                u2_duration_ms=3000, u2_at_ms=3000, u2_status=None):
    source = graph()
    beta = next(r for r in source["shot_revisions"] if r["shot_id"] == "shot-beta")
    cafe_track = {"id": "audio", "kind": "audio"}
    if cafe_track_volume is not None:
        cafe_track["volume"] = cafe_track_volume
    cafe = _swn5_revision(
        source, "shot-cafe", "rev-a", audio_track=cafe_track,
        audio_clip_id="cafe-audio", audio_asset_id="tone-a",
        audio_clip_extra=cafe_clip_extra,
    )
    if same_revision:
        bar = None
        bar_specs = ("shot-cafe", "rev-a")
    else:
        bar_track = {"id": "audio", "kind": "audio"}
        if bar_track_extra:
            bar_track.update(bar_track_extra)
        bar = _swn5_revision(
            source, "shot-bar", "rev-b", audio_track=bar_track,
            audio_clip_id="bar-audio", audio_asset_id="tone-b",
            audio_clip_extra=bar_clip_extra,
        )
        bar_specs = ("shot-bar", "rev-b")
    # Beta first: the cafe revision's dependency is registered in order.
    source["shot_revisions"] = [beta, cafe] if bar is None else [beta, cafe, bar]
    originals = {row["occurrence_id"]: row for row in source["occurrences"]}
    rows = []
    for occurrence_id, shot_id, revision_id, at_ms, duration_ms in (
        ("occ-1", "shot-cafe", "rev-a", 0, 3000),
        ("occ-2", bar_specs[0], bar_specs[1], u2_at_ms, u2_duration_ms),
    ):
        row = copy.deepcopy(originals[occurrence_id])
        row.update({
            "shot_id": shot_id, "revision_id": revision_id,
            "at_ms": at_ms, "duration_ms": duration_ms, "track": "picture",
        })
        row["stable_deep_link"] = stable_occurrence_deep_link(
            "project-001", "document-primary", shot_id, revision_id, occurrence_id)
        row["output_identity"] = stable_output_identity(
            "project-001", "document-primary", occurrence_id)
        rows.append(row)
    if u2_status is not None:
        rows[1]["status"] = u2_status
    if reverse:
        rows.reverse()
    for index, row in enumerate(rows):
        row["ordinal"] = index
    source["occurrences"] = rows
    return source

def _swn5_base(*, loose_audio=False):
    tracks = [{"id": "picture", "kind": "visual"}, {"id": "score", "kind": "audio"}]
    clips = [{"id": "score", "clipType": "media", "track": "score",
              "at": 0, "hold": 6, "asset": "score-source"}]
    assets = {"score-source": {"type": "audio", "file": "score.wav"}}
    if loose_audio:
        # Audio.md V8c exactly: a plain parent track ``audio`` and a loose
        # clip carrying the settings (mute false, gain 0.5), gain spelled
        # ``volume``. The parent row then reads equal to a plain child row.
        tracks.append({"id": "audio", "kind": "audio"})
        clips.append({"id": "loose-220", "clipType": "media", "track": "audio",
                      "at": 0, "hold": 6, "asset": "loose-source",
                      "volume": 0.5, "muted": False})
        assets["loose-source"] = {"type": "audio", "file": "loose.wav"}
    return {
        "output": {"fps": 24, "resolution": "1280x720"},
        "tracks": tracks, "clips": clips, "registry": {"assets": assets},
    }

def _swn5_audio(projected, occurrence_id, source_clip_id):
    clip = next(
        item for item in projected.config["clips"]
        if item.get("shot_occurrence_id") == occurrence_id
        and item["app"]["astrid_shot_composition"]["source_clip_id"] == source_clip_id
    )
    tracks = {track["id"]: track for track in projected.config["tracks"]}
    return clip, tracks[clip["track"]]

def _swn5_peak(clip, track):
    if track.get("muted") is True:
        return 0.0
    return 0.5 * float(track.get("volume", 1)) * float(clip.get("volume", 1))

def _swn5_score(projected):
    return next(item for item in projected.config["clips"] if item["id"] == "score")

@pytest.mark.parametrize("reverse", [False, True])
def test_swn5_v1_v2_identity_reads_same_at_fixed_times(reverse):
    # V1 forward and V2 reversed ordinals: identical readback at fixed
    # times. Occurrence order carries no sound meaning (audio.md V1/V2).
    projected = project_shot_composition(_swn5_graph(reverse=reverse), base_config=_swn5_base())
    reads = {}
    for occurrence_id, source_clip_id, asset in (
        ("occ-1", "cafe-audio", "tone-a"),
        ("occ-2", "bar-audio", "tone-b"),
    ):
        clip, track = _swn5_audio(projected, occurrence_id, source_clip_id)
        assert clip.get("asset", clip.get("asset_id")) == asset
        assert track["kind"] == "audio"
        reads[occurrence_id] = (
            _swn5_peak(clip, track),
            clip_start_frame(clip, 24),
            clip_end_frame(clip, 24),
            clip["track"],
        )
    assert reads["occ-1"][:3] == (pytest.approx(0.10), 0, 72)
    assert reads["occ-2"][:3] == (pytest.approx(0.50), 72, 144)
    assert reads["occ-1"][3] != reads["occ-2"][3]
    score = _swn5_score(projected)
    assert score == _swn5_base()["clips"][0]

def test_swn5_v3_mutes_only_the_u2_instance():
    clip_muted = project_shot_composition(
        _swn5_graph(reverse=True, bar_clip_extra={"muted": True}),
        base_config=_swn5_base(),
    )
    clip, track = _swn5_audio(clip_muted, "occ-2", "bar-audio")
    assert clip["volume"] == 0
    assert _swn5_peak(clip, track) == 0
    assert (clip_start_frame(clip, 24), clip_end_frame(clip, 24)) == (72, 144)
    first_clip, first_track = _swn5_audio(clip_muted, "occ-1", "cafe-audio")
    assert _swn5_peak(first_clip, first_track) == pytest.approx(0.10)

    track_muted = project_shot_composition(
        _swn5_graph(reverse=True, bar_track_extra={"muted": True}),
        base_config=_swn5_base(),
    )
    clip, track = _swn5_audio(track_muted, "occ-2", "bar-audio")
    assert track.get("muted") is True
    assert _swn5_peak(clip, track) == 0
    assert (clip_start_frame(clip, 24), clip_end_frame(clip, 24)) == (72, 144)
    first_clip, first_track = _swn5_audio(track_muted, "occ-1", "cafe-audio")
    assert first_track.get("muted") is not True
    assert _swn5_peak(first_clip, first_track) == pytest.approx(0.10)

def test_swn5_v4_trims_only_u2_at_frame_132():
    base = _swn5_base()
    uncut = project_shot_composition(_swn5_graph(same_revision=True), base_config=base)
    before, _ = _swn5_audio(uncut, "occ-1", "cafe-audio")
    cut = project_shot_composition(
        _swn5_graph(same_revision=True, u2_duration_ms=2500), base_config=base)
    u2, _ = _swn5_audio(cut, "occ-2", "cafe-audio")
    assert (clip_start_frame(u2, 24), clip_end_frame(u2, 24)) == (72, 132)
    assert u2["at"] + clip_timeline_duration(u2) == pytest.approx(5.5)
    after, _ = _swn5_audio(cut, "occ-1", "cafe-audio")
    assert after == before
    assert (clip_start_frame(after, 24), clip_end_frame(after, 24)) == (0, 72)
    assert not any(
        item.get("shot_occurrence_id") == "occ-2"
        and item["app"]["astrid_shot_composition"]["source_clip_id"] == "cafe-audio"
        and item["at"] < 6.0
        and item["at"] + clip_timeline_duration(item) > 5.5
        for item in cut.config["clips"]
    )
    assert _swn5_score(cut) == _swn5_score(uncut)

def test_swn5_v6_free_score_invariant_under_trim_and_move():
    base = _swn5_base()
    uncut = project_shot_composition(_swn5_graph(same_revision=True), base_config=base)
    cut = project_shot_composition(
        _swn5_graph(same_revision=True, u2_duration_ms=2500), base_config=base)
    moved = project_shot_composition(
        _swn5_graph(same_revision=True, u2_duration_ms=2500, u2_at_ms=3500),
        base_config=base,
    )
    assert _swn5_score(cut) == _swn5_score(uncut) == _swn5_score(moved)
    u2, _ = _swn5_audio(moved, "occ-2", "cafe-audio")
    assert (clip_start_frame(u2, 24), clip_end_frame(u2, 24)) == (84, 144)
    assert not any(
        item.get("shot_occurrence_id") == "occ-2"
        and item["app"]["astrid_shot_composition"]["source_clip_id"] == "cafe-audio"
        and item["at"] < 3.5
        and item["at"] + clip_timeline_duration(item) > 3.0
        for item in moved.config["clips"]
    )

CLAP_SOURCE_SAMPLE = 240240  # first sample of source frame 150 at 30000/1001 fps, 48 kHz

def _swn5_clap_graph(u2_source_offset_ms):
    # Audio.md clap fixture: one shared revision; the child clip covers source
    # [0,300) (10.01 s) with the clap at source sample 240,240. u1 timeline
    # [0,120) source [60,180); u2 timeline [120,240) source [60,180), or
    # [90,210) after the in-point move. The only delta is u2's source offset.
    source = graph()
    beta = next(r for r in source["shot_revisions"] if r["shot_id"] == "shot-beta")
    template = next(
        item for item in source["shot_revisions"]
        if item["shot_id"] == "shot-alpha" and item["revision_id"] == "rev-a"
    )
    clap = copy.deepcopy(template)
    clap["shot_id"] = "shot-clap"
    clap["revision_id"] = "rev-a"
    clap["internal_timeline_revision"]["revision_id"] = "internal-clap-rev-a"
    timeline = clap["internal_timeline_revision"]["timeline"]
    timeline["tracks"] = [
        {"id": "video", "kind": "visual"}, {"id": "audio", "kind": "audio"}]
    timeline["clips"] = [
        {"id": "clap-picture", "clip_type": "media", "track": "video",
         "at": 0, "from": 0, "to": 10.01, "asset_id": "alpha-image"},
        {"id": "clap", "clip_type": "media", "track": "audio",
         "at": 0, "from": 0, "to": 10.01, "asset_id": "clap-source",
         "volume": 1.0, "muted": False},
    ]
    source["shot_revisions"] = [beta, clap]
    originals = {row["occurrence_id"]: row for row in source["occurrences"]}
    rows = []
    for occurrence_id, at_ms, source_offset_ms in (
        ("occ-1", 0, 2002), ("occ-2", 4004, u2_source_offset_ms)):
        row = copy.deepcopy(originals[occurrence_id])
        row.update({
            "shot_id": "shot-clap", "revision_id": "rev-a", "at_ms": at_ms,
            "duration_ms": 4004, "track": "picture", "source_offset": source_offset_ms,
        })
        row["stable_deep_link"] = stable_occurrence_deep_link(
            "project-001", "document-primary", "shot-clap", "rev-a", occurrence_id)
        row["output_identity"] = stable_output_identity(
            "project-001", "document-primary", occurrence_id)
        rows.append(row)
    for index, row in enumerate(rows):
        row["ordinal"] = index
    source["occurrences"] = rows
    return source

def _swn5_clap_peak(clip):
    # Timeline index of the clap: the clip's timeline start plus the clap's
    # distance from the clip's source in-point, in 48 kHz samples. The clap
    # must lie inside the played span or the vector reads silence.
    start = round(clip["at"] * 48000)
    source_from = round(clip["from"] * 48000)
    end = start + round((clip["to"] - clip["from"]) * 48000)
    peak = start + CLAP_SOURCE_SAMPLE - source_from
    assert source_from <= CLAP_SOURCE_SAMPLE and start <= peak < end
    return peak

def test_swn5_v5_clap_shift_is_exact_at_rational_fps():
    # Audio.md V5: raise u2's source in-point by 30 frames (2002 -> 3003 ms)
    # on the one shared revision; the window [120,240) is unchanged. Linked
    # audio takes the occurrence source offset on the source clock, so u2's
    # clap follows the picture frame it was recorded with.
    base = _swn5_base()
    base["clips"] = [{"id": "score", "clipType": "media", "track": "score",
                      "at": 0, "hold": 8.008, "asset": "score-source"}]
    before = project_shot_composition(_swn5_clap_graph(2002), base_config=base)
    after = project_shot_composition(_swn5_clap_graph(3003), base_config=base)
    fps = 30000 / 1001
    u1_before, _ = _swn5_audio(before, "occ-1", "clap")
    u2_before, _ = _swn5_audio(before, "occ-2", "clap")
    u1_after, _ = _swn5_audio(after, "occ-1", "clap")
    u2_after, _ = _swn5_audio(after, "occ-2", "clap")
    assert _swn5_clap_peak(u1_before) == 144144
    assert _swn5_clap_peak(u2_before) == 336336
    assert _swn5_clap_peak(u1_after) == 144144
    assert _swn5_clap_peak(u2_after) == 288288
    assert _swn5_clap_peak(u2_before) - _swn5_clap_peak(u2_after) == 48048
    # Frames 90 and 180 at 30000/1001 fps, both picture label 150.
    assert _swn5_clap_peak(u1_after) * fps / 48000 == pytest.approx(90)
    assert _swn5_clap_peak(u2_after) * fps / 48000 == pytest.approx(180)
    # Fixed times: windows unchanged, u1 untouched, score identical.
    assert (clip_start_frame(u2_after, fps), clip_end_frame(u2_after, fps)) == (120, 240)
    assert (clip_start_frame(u1_after, fps), clip_end_frame(u1_after, fps)) == (0, 120)
    assert u1_after == u1_before
    assert u2_after["from"] == pytest.approx(3.003)
    assert u2_before["from"] == pytest.approx(2.002)
    assert _swn5_score(after) == _swn5_score(before) == base["clips"][0]

@pytest.mark.parametrize("reverse", [False, True])
def test_swn5_v8_draft_occurrence_carries_status_on_its_audio_instance(reverse):
    # 126 RS1.3 / audio.md V8a: draft occurrence status applies to its audio.
    # The clip stays in the authored projection on an instance row carrying
    # the draft status; the other occurrence's row is unaffected.
    projected = project_shot_composition(
        _swn5_graph(reverse=reverse, u2_status="draft"), base_config=_swn5_base())
    clip, track = _swn5_audio(projected, "occ-2", "bar-audio")
    assert track.get("status") == "draft"
    assert (clip_start_frame(clip, 24), clip_end_frame(clip, 24)) == (72, 144)
    first_clip, first_track = _swn5_audio(projected, "occ-1", "cafe-audio")
    assert first_track.get("status") is None
    assert clip["track"] != first_clip["track"]
    assert _swn5_peak(first_clip, first_track) == pytest.approx(0.10)
    occurrence = next(
        row for row in projected.config["app"]["astrid_shot_composition"]["occurrences"]
        if row["occurrence_id"] == "occ-2"
    )
    assert occurrence.get("status") == "draft"

@pytest.mark.parametrize("reverse", [False, True])
def test_swn5_v8_guide_child_track_keeps_its_status(reverse):
    # Audio.md V8b: guide child audio track status survives the merge.
    projected = project_shot_composition(
        _swn5_graph(reverse=reverse, bar_track_extra={"status": "guide"}),
        base_config=_swn5_base(),
    )
    clip, track = _swn5_audio(projected, "occ-2", "bar-audio")
    assert track.get("status") == "guide"
    assert _swn5_peak(clip, track) == pytest.approx(0.50)
    first_clip, first_track = _swn5_audio(projected, "occ-1", "cafe-audio")
    assert first_track.get("status") is None
    assert clip["track"] != first_clip["track"]
    assert _swn5_peak(first_clip, first_track) == pytest.approx(0.10)

@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("cafe_gain_on", ["track", "clip"])
def test_swn5_v8_parent_loose_audio_lane_collides_with_nothing(reverse, cafe_gain_on):
    # Audio.md V8c: a parent loose track also id "audio" merges nothing;
    # child instances read as V1 while the parent stem keeps its own clip.
    # Bar's plain child row equals the plain parent row, and with Cafe's 0.2
    # on its clip so does Cafe's: equality never merges into a parent lane.
    graph_kwargs = {"reverse": reverse}
    if cafe_gain_on == "clip":
        graph_kwargs.update(cafe_track_volume=None, cafe_clip_extra={"volume": 0.2})
    base = _swn5_base(loose_audio=True)
    projected = project_shot_composition(_swn5_graph(**graph_kwargs), base_config=base)
    tracks = {track["id"]: track for track in projected.config["tracks"]}
    loose = next(item for item in projected.config["clips"] if item["id"] == "loose-220")
    assert loose["track"] == "audio"
    assert tracks["audio"] == {"id": "audio", "kind": "audio"}
    assert loose["volume"] == pytest.approx(0.5)
    assert _swn5_peak(loose, tracks["audio"]) == pytest.approx(0.25)
    assert (clip_start_frame(loose, 24), clip_end_frame(loose, 24)) == (0, 144)
    assert [item["id"] for item in projected.config["clips"]
            if item["track"] == "audio"] == ["loose-220"]
    first_clip, first_track = _swn5_audio(projected, "occ-1", "cafe-audio")
    second_clip, second_track = _swn5_audio(projected, "occ-2", "bar-audio")
    assert first_clip["track"] != "audio"
    assert second_clip["track"] != "audio"
    assert first_clip["track"] != second_clip["track"]
    assert _swn5_peak(first_clip, first_track) == pytest.approx(0.10)
    assert _swn5_peak(second_clip, second_track) == pytest.approx(0.50)
    assert (clip_start_frame(first_clip, 24), clip_end_frame(first_clip, 24)) == (0, 72)
    assert (clip_start_frame(second_clip, 24), clip_end_frame(second_clip, 24)) == (72, 144)
    assert first_clip["asset"] == "tone-a" and second_clip["asset"] == "tone-b"

@pytest.mark.parametrize(("child_extra", "expected"), [
    ({"volume": 0.2, "gain": 0.9}, 0.2),
    ({"gain": 0.9}, 1.0),
])
@pytest.mark.parametrize("occurrence_gain", [1, 0.5])
def test_swn5_rs16_child_gain_is_spelled_volume_only(child_extra, expected, occurrence_gain):
    # RS1.6 (Lead decision): child gain is spelled ``volume`` only. A child
    # clip ``gain`` is never read: with ``volume`` present it is ignored, and
    # with no ``volume`` the clip reads the unity default. Occurrence ``gain``
    # still multiplies.
    authored = _swn5_graph(
        same_revision=True, cafe_track_volume=None, cafe_clip_extra=child_extra)
    authored["occurrences"] = authored["occurrences"][:1]
    authored["occurrences"][0]["gain"] = occurrence_gain
    projected = project_shot_composition(authored, base_config=_swn5_base())
    clip, track = _swn5_audio(projected, "occ-1", "cafe-audio")
    assert float(clip.get("volume", 1)) == pytest.approx(expected * occurrence_gain)
    assert _swn5_peak(clip, track) == pytest.approx(0.5 * expected * occurrence_gain)

def test_swn5_rs16_child_volume_times_occurrence_gain_reads_peak_010():
    # RS1.6 shared spelling: child clip volume 0.2 by occurrence gain 0.5
    # reads 0.10 in both projections; child clip muted reads silence.
    authored = _swn5_graph(
        same_revision=True, cafe_track_volume=None,
        cafe_clip_extra={"volume": 0.2},
    )
    authored["occurrences"] = authored["occurrences"][:1]
    authored["occurrences"][0]["gain"] = 0.5
    projected = project_shot_composition(authored, base_config=_swn5_base())
    clip, _track = _swn5_audio(projected, "occ-1", "cafe-audio")
    assert clip["volume"] == pytest.approx(0.10)

    muted = _swn5_graph(
        same_revision=True, cafe_track_volume=None,
        cafe_clip_extra={"volume": 0.2, "muted": True},
    )
    muted["occurrences"] = muted["occurrences"][:1]
    muted["occurrences"][0]["gain"] = 0.5
    projected = project_shot_composition(muted, base_config=_swn5_base())
    clip, track = _swn5_audio(projected, "occ-1", "cafe-audio")
    assert clip["volume"] == 0
    assert clip["app"]["astrid_shot_composition"]["muted"] is True
    assert _swn5_peak(clip, track) == 0

@pytest.mark.parametrize("u2_duration_ms", [3000, 2500])
@pytest.mark.parametrize("reverse", [False, True])
def test_swn5_instance_key_matches_app_for_two_uses_of_one_revision(u2_duration_ms, reverse):
    # Parity with the App (SWN-6 ``occurrenceScopedAudioTrackIds``): a child
    # audio track id declared by more than one occurrence projects one lane
    # per occurrence, ``<occurrence>~<id>``, whether or not the definitions
    # are equal, and no bare ``audio`` lane. V4/V6 base: both uses of Cafe.
    projected = project_shot_composition(
        _swn5_graph(same_revision=True, reverse=reverse, u2_duration_ms=u2_duration_ms),
        base_config=_swn5_base(),
    )
    audio_lanes = sorted(
        track["id"] for track in projected.config["tracks"] if track["kind"] == "audio")
    assert audio_lanes == ["occ-1~audio", "occ-2~audio", "score"]
    assert not any(track["id"] == "audio" for track in projected.config["tracks"])
    tracks = {track["id"]: track for track in projected.config["tracks"]}
    for occurrence_id, window in (("occ-1", (0, 72)), ("occ-2", (72, 72 + u2_duration_ms * 24 // 1000))):
        clip, track = _swn5_audio(projected, occurrence_id, "cafe-audio")
        assert clip["track"] == f"{occurrence_id}~audio"
        assert tracks[clip["track"]] == {"id": f"{occurrence_id}~audio", "kind": "audio", "volume": 0.2}
        assert (clip_start_frame(clip, 24), clip_end_frame(clip, 24)) == window
        assert _swn5_peak(clip, track) == pytest.approx(0.10)

    # V1/V2 identity variant: the lane belongs to its occurrence, not to
    # whichever occurrence is first.
    identity = project_shot_composition(_swn5_graph(reverse=reverse), base_config=_swn5_base())
    assert _swn5_audio(identity, "occ-1", "cafe-audio")[0]["track"] == "occ-1~audio"
    assert _swn5_audio(identity, "occ-2", "bar-audio")[0]["track"] == "occ-2~audio"

def test_swn5_single_use_keeps_the_bare_child_audio_lane():
    # One declaring occurrence keeps the pinned rule: its own bare lane.
    authored = _swn5_graph(same_revision=True)
    authored["occurrences"] = authored["occurrences"][:1]
    projected = project_shot_composition(authored, base_config=_swn5_base())
    clip, _ = _swn5_audio(projected, "occ-1", "cafe-audio")
    assert clip["track"] == "audio"

@pytest.mark.parametrize("cafe_track_volume", [0.2, None])
def test_swn5_single_use_merges_onto_a_parent_audio_lane_like_the_app(cafe_track_volume):
    # Parity with the App (SWN-6 ``groupedTracksFor``/``projectClip``): a
    # child audio id declared by one occurrence merges onto the bare parent
    # lane of that id, even when the parent lane holds a loose clip or has a
    # different definition; the parent definition wins. Only ids declared by
    # more than one occurrence split (V8c is the two-occurrence case).
    authored = _swn5_graph(same_revision=True, cafe_track_volume=cafe_track_volume)
    authored["occurrences"] = authored["occurrences"][:1]
    base = _swn5_base(loose_audio=True)
    projected = project_shot_composition(authored, base_config=base)
    tracks = [track for track in projected.config["tracks"] if track["kind"] == "audio"]
    assert tracks == [{"id": "score", "kind": "audio"}, {"id": "audio", "kind": "audio"}]
    clip, _track = _swn5_audio(projected, "occ-1", "cafe-audio")
    assert clip["track"] == "audio"
    assert (clip_start_frame(clip, 24), clip_end_frame(clip, 24)) == (0, 72)
    loose = next(item for item in projected.config["clips"] if item["id"] == "loose-220")
    assert loose == base["clips"][1]

def test_swn5_v4_cut_round_trip_through_detached_realm():
    # SWN-5 round trip: submit the V4 cut (3000 -> 2500 ms on the second use)
    # through DetachedRealm, reload the landed document and project it.
    from astrid.sdk.timeline._command_state import present
    from astrid.sdk.timeline.commit import _digest, _manifest
    from tests.editing_conformance.test_doc_patch_v2 import change, patch, submit
    from tests.sdk.test_timeline_commit_provider import DetachedRealm
    from tests.sdk.test_timeline_commit_provider_document import document_fixture

    picture_media = "sha256:" + "1" * 64
    tone_media = "sha256:" + "3" * 64
    document = document_fixture()
    internal = document["internal_timeline_revisions"][0]
    payload = internal["payload"]
    payload["tracks"] = [
        {"id": "picture", "kind": "visual"},
        {"id": "audio", "kind": "audio", "volume": 0.2},
    ]
    payload["clips"].append({
        "id": "tone-a", "track": "audio", "asset": "tone-a",
        "clipType": "media", "at": 0, "hold": 3,
    })
    payload["registry"]["assets"]["tone-a"] = {
        "media_id": tone_media, "type": "audio", "file": "tone-a.wav",
    }
    internal["content_digest"] = _digest(payload)
    rows = document["parent_revision"]["payload"]["occurrences"]
    for row, start_ms in zip(rows, (0, 3000)):
        row["placement"]["start_ms"] = start_ms
        row["duration_ms"] = 3000
        row["source_offset"] = {"start": 0, "end": 3000}
    document["parent_revision"]["content_digest"] = _digest(
        document["parent_revision"]["payload"])
    document["dependency_manifest"] = _manifest(
        document["shot_revisions"], document["internal_timeline_revisions"],
        [
            {"media_id": picture_media, "content_digest": picture_media},
            {"media_id": tone_media, "content_digest": tone_media},
        ],
        [],
    )

    def project(document):
        return project_runtime_parent_composition(
            {
                **document["parent_revision"],
                "project_id": document["project_id"],
                "timeline_id": document["timeline_id"],
            },
            shot_revisions=document["shot_revisions"],
            internal_timeline_revisions=document["internal_timeline_revisions"],
        )

    realm = DetachedRealm(document)
    before_clip, _ = _swn5_audio(project(document), "occ-a", "tone-a")
    result = submit(
        realm,
        patch(change(
            ["occurrences", "occurrence_id:occ-b", "duration_ms"],
            present(3000), 2500)),
        reads=[],
    )
    assert result["data"]["status"] == "accepted"
    reloaded = realm.documents[realm.head["revision_id"]]
    landed = {
        row["occurrence_id"]: row
        for row in reloaded["parent_revision"]["payload"]["occurrences"]
    }
    assert landed["occ-b"]["duration_ms"] == 2500
    assert landed["occ-a"] == {
        row["occurrence_id"]: row for row in rows
    }["occ-a"]
    after = project(reloaded)
    first_clip, first_track = _swn5_audio(after, "occ-a", "tone-a")
    second_clip, second_track = _swn5_audio(after, "occ-b", "tone-a")
    assert (clip_start_frame(second_clip, 24), clip_end_frame(second_clip, 24)) == (72, 132)
    assert (clip_start_frame(first_clip, 24), clip_end_frame(first_clip, 24)) == (0, 72)
    # Placement fields are unchanged; provenance output identity follows the
    # landed parent revision, so it is not part of this comparison.
    placement = ("id", "at", "hold", "track", "asset")
    assert {key: first_clip.get(key) for key in placement} == {
        key: before_clip.get(key) for key in placement}
    assert _swn5_peak(first_clip, first_track) == pytest.approx(0.10)
    assert _swn5_peak(second_clip, second_track) == pytest.approx(0.10)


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
