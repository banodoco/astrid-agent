"""Status selectors use each placement's effective status in every timeline view."""
from __future__ import annotations

import copy

import pytest

from astrid.sdk.timeline.commit_session import open as open_timeline
from astrid.sdk.timeline.selection import SelectorError
from astrid.sdk.timeline_checkout import Checkout
from tests.sdk.test_timeline_status_setters import installed_pack_status  # noqa: F401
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


def test_installed_pack_document_status_selects_and_exports(installed_pack_status):
    from astrid.core.timeline.banodoco_composer import Timeline

    parent = {
        "config": {
            "tracks": [{"id": "main", "kind": "visual", "label": "Main"}],
            "meta": {"astrid": {"statuses": [dict(installed_pack_status)]}},
        },
        "clips": [
            {"id": "output-clip", "track": "main", "at": 0, "hold": 1},
            {"id": "custom-clip", "track": "main", "at": 1, "hold": 1, "status": "x-pack-final"},
            {"id": "draft-clip", "track": "main", "at": 2, "hold": 1, "status": "draft"},
        ],
    }
    timeline = Checkout({
        "project_id": "p", "timeline_id": "t", "base_parent": {"revision_id": "r0"},
        "parent": parent, "placements": [], "shots": {},
    })

    def document():
        parent = timeline.bundle["parent"]
        return {**parent["config"], "clips": parent["clips"]}

    def kept(payload):
        return [clip["id"] for clip in Timeline(payload).for_render().to_json_data()["clips"]]

    assert kept(document()) == ["output-clip", "custom-clip"]
    clips = {clip.id: clip for clip in timeline.clips}
    clips["output-clip"].tag(status="output")
    clips["custom-clip"].tag(status="x-pack-final")
    assert _located(timeline.clips(status="output")) == [("output-clip", 0)]
    assert _located(timeline.clips("status=x-pack-final")) == [("custom-clip", 1)]
    assert _located(timeline.clips(status="x-pack-final")) == [("custom-clip", 1)]
    assert kept(document()) == ["output-clip", "custom-clip"]

    # RS1.7: installed packs alone cannot grant export permission.
    without_meta = copy.deepcopy(document())
    without_meta.pop("meta")
    assert kept(without_meta) == ["output-clip"]

    # A genuinely conflicting declaration still refuses even a built-in selector.
    document()["meta"]["astrid"]["statuses"][0]["renders"] = False
    before = copy.deepcopy(timeline.bundle)
    for status in ("output", "x-pack-final"):
        with pytest.raises(SelectorError, match=r"pack 'rs112status'.*duplicate vocabulary id 'x-pack-final'"):
            timeline.clips(status=status)
    assert timeline.bundle == before
