"""The export clock filters status without changing authored inspection."""
from copy import deepcopy

import pytest

from astrid.core.timeline.duration import (
    timeline_duration_frames,
    timeline_export_duration_frames,
    timeline_render_duration_frames,
)
from astrid.packs.rendering.actions.timeline_visualize.composed_frame import (
    visualized_duration_frames,
)


def test_draft_tail_is_still_authored_and_visualized() -> None:
    timeline = {
        "tracks": [{"id": "v", "kind": "visual"}],
        "clips": [
            {"id": "output", "track": "v", "at": 0, "hold": 2, "status": "output"},
            {"id": "draft", "track": "v", "at": 4, "hold": 1, "status": "draft"},
        ],
    }
    before = deepcopy(timeline)
    assert timeline_export_duration_frames(timeline, 30) == 60
    assert timeline_duration_frames(timeline, 30) == 150
    assert timeline_render_duration_frames(timeline, 30) == 150
    assert visualized_duration_frames(timeline, 30) == 150
    assert timeline == before


@pytest.mark.parametrize("status", ["draft", "guide", "reference", "previs", "x-workprint"])
def test_export_clock_uses_effective_render_status(status: str) -> None:
    timeline = {
        "meta": {"astrid": {"statuses": [{
            "id": "x-workprint", "label": "Workprint", "colour": "#704214",
            "renders": False, "description": "A temporary cut.",
        }]}},
        "tracks": [
            {"id": "v", "kind": "visual"},
            {"id": "alternate", "kind": "visual", "status": status},
        ],
        "clips": [
            {"track": "v", "at": 0, "hold": 2},
            {"track": "alternate", "at": 8, "hold": 2},
            {"track": "v", "at": 10, "hold": 2, "status": status},
        ],
    }
    assert timeline_export_duration_frames(timeline, 30) == 60
    timeline["clips"].append(
        {"track": "alternate", "at": 3, "hold": 2, "status": "output"}
    )
    assert timeline_export_duration_frames(timeline, 30) == 150
    timeline["clips"] = timeline["clips"][1:3]
    assert timeline_export_duration_frames(timeline, 30) == 1


@pytest.mark.parametrize("row", ["tracks", "clips"])
@pytest.mark.parametrize(
    "invalid,match",
    [({"role": "source"}, "legacy timeline role"), ({"status": "unknown"}, "unknown status")],
)
def test_export_clock_matches_render_status_refusals(row, invalid, match) -> None:
    timeline = {
        "tracks": [{"id": "v", "kind": "visual"}],
        "clips": [{"track": "v", "at": 0, "hold": 1}],
    }
    timeline[row][0].update(invalid)
    with pytest.raises(ValueError, match=match):
        timeline_export_duration_frames(timeline, 30)
