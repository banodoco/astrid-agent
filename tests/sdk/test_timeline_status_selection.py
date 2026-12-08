"""Status selectors use each placement's effective status in every timeline view."""
from __future__ import annotations

import copy

import pytest

from astrid.sdk.timeline.commit_session import open as open_timeline
from astrid.sdk.timeline.selection import SelectorError
from astrid.sdk.timeline_checkout import Checkout
from tests.sdk.test_timeline_sync import connected, open_session  # noqa: F401


def _clip(identity, track, at, **fields):
    return {"id": identity, "track": track, "clipType": "am-type", "at": at,
            "hold": 0.25, "params": {"text": identity}, **fields}


def _bundle():
    return {
        "project_id": "p", "timeline_id": "t", "base_parent": {"revision_id": "r0"},
        "parent": {
            "config": {
                "output": {"fps": 30},
                "tracks": [
                    {"id": "parent-guide-track", "kind": "visual", "status": "guide"},
                    {"id": "parent-plain", "kind": "visual"},
                ],
                "meta": {"astrid": {"statuses": [{
                    "id": "x-workprint", "label": "Workprint", "colour": "#704214",
                    "renders": False, "description": "A temporary cut.",
                }]}},
            },
            "clips": [
                _clip("parent-guide", "parent-guide-track", 0.25),
                _clip("parent-output", "parent-guide-track", 0.5, status="output"),
                _clip("parent-default", "parent-plain", 0.75),
            ],
        },
        # Reverse storage order: neither first stored nor first chronological
        # occurrence can stand for both uses of the same source clip.
        "placements": [
            {"shot_id": "shared", "occurrence_id": "occ-B", "status": "output",
             "placement": {"start_ms": 4000}, "duration_ms": 4000},
            {"shot_id": "shared", "occurrence_id": "occ-A", "status": "guide",
             "placement": {"start_ms": 0}, "duration_ms": 4000},
        ],
        "shots": {"shared": {
            "payload": {"name": "Shared shot"},
            "internal_timeline": {
                "tracks": [
                    {"id": "plain", "kind": "visual"},
                    {"id": "guide-track", "kind": "visual", "status": "guide"},
                    {"id": "output-track", "kind": "visual", "status": "output"},
                ],
                "clips": [
                    _clip("inherited", "plain", 0),
                    _clip("track-guide", "guide-track", 0.5),
                    _clip("track-output", "output-track", 0.75),
                    _clip("clip-guide", "output-track", 1, status="guide"),
                    _clip("clip-output", "guide-track", 1.25, status="output"),
                    _clip("custom", "plain", 1.5, status="x-workprint"),
                ],
            },
        }},
    }


def _located(clips):
    return [(clip.id, clip.start) for clip in clips]


@pytest.mark.parametrize("mode", ["detached", "connected", "attached"])
def test_status_selects_exact_occurrences_and_inheritance(mode, connected):
    bundle = _bundle()
    if mode == "detached":
        timeline = Checkout(bundle)
    else:
        client, generated, path = connected
        generated.bundles["r0"] = bundle
        timeline = (open_timeline("project-slug", "timeline-slug", client=client, outbox_path=path)
                    if mode == "connected" else Checkout.attach(open_session(connected)))

    before = copy.deepcopy(timeline.bundle)
    guide = [
        ("inherited", 0), ("parent-guide", 0.25), ("track-guide", 0.5),
        ("clip-guide", 1), ("track-guide", 4.5), ("clip-guide", 5),
    ]
    output = [
        ("parent-output", 0.5), ("parent-default", 0.75), ("track-output", 0.75),
        ("clip-output", 1.25), ("inherited", 4), ("track-output", 4.75),
        ("clip-output", 5.25),
    ]
    assert len(timeline.clips) == 15
    assert _located(timeline.clips(status="guide")) == guide
    assert _located(timeline.clips("status=guide")) == guide
    assert _located(timeline.clips(status="output")) == output
    assert _located(timeline.clips("status=guide track=plain")) == [("inherited", 0)]
    assert _located(timeline.clips("status=guide")("track=plain")) == [("inherited", 0)]
    assert _located(timeline.clips("status=guide,x-workprint track=plain")) == [
        ("inherited", 0), ("custom", 1.5), ("custom", 5.5)]
    assert timeline.clips(status="draft") == []
    with pytest.raises(SelectorError, match="unknown status 'typo'; allowed: "):
        timeline.clips(status="typo")
    assert timeline.bundle == before
