"""RP-21: a panel's own ``app`` on a placed clip survives the Agent's validation and apply.

The App's panel placement sends exactly one commit of ``track.create`` and ``clip.add-media``
whose row carries the writer's own ``app`` namespace (the Recorder pack writes
``app.recorder = {take_id, mark_id}``). This is that operation, for a video and for a
voice-only WAV, through the registered provider the App talks to — the same
``create_runtime_commit_service`` boundary the App's commit crosses.
"""
from __future__ import annotations

import copy

import pytest

from tests.editing_conformance.test_recipe_m2_parent_media import parent_inputs
from tests.editing_conformance.test_recipe_occurrence_media import MediaRealm
from tests.sdk.test_timeline_commit_provider import runtime_abi  # noqa: F401 -- autouse detached ABI fixture

TAKE_APP = {"recorder": {"take_id": "take-7", "mark_id": "mark-3"}}

# case, new track, track kind, hold seconds, the media kind the project stores
CASES = [
    ("video", "V9", "visual", 4.0, "video"),
    ("wav", "A9", "audio", 2.0, "audio"),
]


def panel_case(kind):
    """The registered fixture for this media kind, always carrying an intrinsic duration."""
    document, _, media, verified = parent_inputs(kind)
    for pin in verified:
        pin["duration_seconds"] = 6
    return document, media, verified


def track_create(track_id, kind):
    return {"schema_version": 1, "op": "track.create", "version": "1", "select": "parent",
            "args": {"row": {"id": track_id, "kind": kind, "label": track_id}}}


def panel_row(media, clip_type, track_id, hold):
    """The complete literal row the App sends: whole clip, placehead hold, its own ``app``."""
    return {"id": "take-clip", "clipType": clip_type, "asset": media["asset"], "track": track_id,
            "at": 0.0, "hold": hold, "from": 0.0, "to": hold, "speed": 1,
            "app": copy.deepcopy(TAKE_APP)}


def add_media(row, media):
    return {"schema_version": 1, "op": "clip.add-media", "version": "1", "select": "parent",
            "args": {"row": copy.deepcopy(row), "media": copy.deepcopy(media)}}


@pytest.mark.parametrize("case,track_id,track_kind,hold,media_type", CASES)
def test_a_panels_app_reaches_the_clip_the_agent_stores(case, track_id, track_kind, hold, media_type):
    document, media, verified = panel_case(media_type)
    row = panel_row(media, "video" if case == "video" else "audio", track_id, hold)
    realm = MediaRealm(document, verified)

    result = realm.call([track_create(track_id, track_kind), add_media(row, media)],
                        base=copy.deepcopy(realm.head))

    assert result["data"]["status"] == "accepted", result
    payload = result["data"]["canonical_document"]["parent_revision"]["payload"]
    assert any(track["id"] == track_id for track in payload["config"]["tracks"])
    stored = [clip for clip in payload["config"]["clips"] if clip["id"] == row["id"]]
    assert len(stored) == 1, payload["config"]["clips"]
    # The writer's own namespace comes back whole, on the clip the App will read next.
    assert stored[0]["app"] == TAKE_APP
    assert (stored[0]["track"], stored[0]["asset"], stored[0]["clipType"]) == (
        track_id, media["asset"], row["clipType"])
    assert stored[0]["hold"] == hold
