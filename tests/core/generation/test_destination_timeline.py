"""Plan 37 G3 — a destination's timeline part is checked before admission.

CPU only, on the in-process Runtime: every refusal is observed against a real
timeline, and a passing preflight admits nothing and commits nothing.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from astrid.core.generation.destination import (
    INACTIVE_TRACK,
    SINGLE_OUTPUT_REQUIRED,
    TIME_OUT_OF_RANGE,
    TRACK_KIND_MISMATCH,
    UNKNOWN_TIMELINE,
    UNKNOWN_TRACK,
    parse,
    preflight_timeline,
)
from astrid.sdk.exceptions import CapabilityPreconditionError
from astrid.sdk.timeline.sync import TimelineSession
from tests.editing_conformance import test_commit_runtime_m1 as m1
from tests.helpers.runtime import vendored_runtime_commit

pytestmark = pytest.mark.integration

TIMELINE = "film"


@pytest.fixture
def realm(tmp_path, monkeypatch, real_runtime):
    """A real Runtime daemon holding one project and one empty ``film`` timeline.

    The timeline boots with the product's default ``V1`` (visual) and ``A1``
    (audio) output tracks, so the refusals are observed against real state.
    """
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "client"))
    daemon = real_runtime(commit=vendored_runtime_commit(), authoring_profile="astrid")
    service = daemon.httpd.runtime
    project = service.create_project({"slug": "g3", "name": "G3"})["id"]
    service.create_timeline(project, TIMELINE, idempotency_key="g3-bootstrap")
    return SimpleNamespace(tmp=tmp_path, project=project, client=m1.open_client(daemon))


def destination(*, timeline=TIMELINE, track="V1", at=0.0, **extra):
    """A parsed destination whose only part is the timeline block under test."""
    return parse({"timeline": {"timeline": timeline, "track": track, "at": at, **extra}})


def text_clip(clip_id, track_id, at, hold):
    return {"schema_version": 1, "op": "clip.add", "version": "1", "select": "parent",
            "args": {"row": {"id": clip_id, "clipType": "text", "track": track_id, "at": at,
                             "hold": hold, "text": {"content": clip_id}}}}


def track(track_id, *, enabled=None):
    row = {"id": track_id, "kind": "visual", "label": track_id, "role": "output"}
    if enabled is not None:
        row["enabled"] = enabled
    return {"schema_version": 1, "op": "track.create", "version": "1", "select": "parent",
            "args": {"row": row}}


def seed(realm, commands, key):
    """Commit literal authored state through the ordinary session caller."""
    return TimelineSession.open(realm.project, TIMELINE, client=realm.client,
                                outbox_path=realm.tmp / (key + ".json")
                                ).commit_many(commands, idempotency_key=key)


def seed_uneven_film(realm):
    """V1 ends at 3 s and V2 at 10 s, so a track's end and the film's differ."""
    seed(realm, [track("V2"), text_clip("v1-clip", "V1", 0.0, 3.0),
                 text_clip("v2-clip", "V2", 0.0, 10.0)], "g3-extents")


def refusal(realm, value, *, modality="image", output_count=1):
    with pytest.raises(CapabilityPreconditionError) as error:
        preflight_timeline(realm.client, realm.project, value,
                           modality=modality, output_count=output_count)
    return error.value


def test_unknown_timeline_refuses_with_code(realm):
    failure = refusal(realm, destination(timeline="missing-film"))
    assert failure.details["code"] == UNKNOWN_TIMELINE
    assert "missing-film" in str(failure)


def test_unknown_track_names_the_existing_tracks(realm):
    failure = refusal(realm, destination(track="V9"))
    assert failure.details["code"] == UNKNOWN_TRACK
    assert "V9" in str(failure)
    # D3: the refusal names the tracks that do exist.
    assert "V1" in str(failure) and "A1" in str(failure)


def test_track_kind_mismatch_refuses_audio_onto_visual_and_the_reverse(realm):
    onto_visual = refusal(realm, destination(track="V1"), modality="audio")
    assert onto_visual.details["code"] == TRACK_KIND_MISMATCH
    onto_audio = refusal(realm, destination(track="A1"), modality="image")
    assert onto_audio.details["code"] == TRACK_KIND_MISMATCH


def test_inactive_track_refuses_with_code(realm):
    """A track the session already marks inactive is refused, naming it.

    No commit can carry the marker (the renderer's opener refuses a track with
    an unknown property), so it arrives as the session's own pending intent —
    the same projection ``media_add.add_media`` reads.
    """
    TimelineSession.open(realm.project, TIMELINE, client=realm.client).queue_many(
        [track("V2", enabled=False)])
    failure = refusal(realm, destination(track="V2"))
    assert failure.details["code"] == INACTIVE_TRACK
    assert "V2" in str(failure)


def test_single_output_required_refuses_several_outputs(realm):
    failure = refusal(realm, destination(), output_count=2)
    assert failure.details["code"] == SINGLE_OUTPUT_REQUIRED
    assert "2" in str(failure)


def test_time_out_of_range_refuses_and_names_the_end(realm):
    seed_uneven_film(realm)
    beyond = refusal(realm, destination(at=11.0))
    assert beyond.details["code"] == TIME_OUT_OF_RANGE
    assert "10" in str(beyond)  # D4: the refusal names the film's current end
    assert refusal(realm, destination(at=-0.5)).details["code"] == TIME_OUT_OF_RANGE
    assert refusal(realm, destination(at=float("inf"))).details["code"] == TIME_OUT_OF_RANGE


def test_end_resolves_to_track_end(realm):
    seed_uneven_film(realm)
    client, project = realm.client, realm.project
    on_v1 = preflight_timeline(client, project, destination(track="V1", at="end"),
                               modality="image", output_count=1)
    on_v2 = preflight_timeline(client, project, destination(track="V2", at="end"),
                               modality="video", output_count=1)
    assert (on_v1.at, on_v2.at) == (3.0, 10.0)
    # D4: the length defaults to 5 s for an image, the output's own duration otherwise.
    assert on_v1.length == 5.0 and on_v2.length is None
    assert preflight_timeline(client, project, destination(at=1.0, **{"for": 2.0}),
                              modality="video", output_count=1).length == 2.0
    # The film's own end is inclusive, and a start inside it is kept as given.
    assert preflight_timeline(client, project, destination(at=10.0),
                              modality="video", output_count=1).at == 10.0


def test_preflight_writes_nothing(realm):
    seed(realm, [text_clip("v1-clip", "V1", 0.0, 3.0)], "g3-quiet")
    session = TimelineSession.open(realm.project, TIMELINE, client=realm.client)
    outbox = session.outbox.path

    def observed():
        commits = realm.client.timelines.history(realm.project, TIMELINE, limit=100)
        assert commits.ok, commits.as_dict()
        return outbox.read_bytes(), commits.data["head"], len(commits.data["items"])

    before = observed()
    result = preflight_timeline(realm.client, realm.project, destination(at="end"),
                                modality="image", output_count=1)
    assert result.at == 3.0
    assert observed() == before
