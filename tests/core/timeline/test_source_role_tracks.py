"""Track statuses survive storage and determine which tracks and clips render."""

from __future__ import annotations

import jsonschema
import pytest

from astrid.core.timeline.banodoco_composer import Timeline
from astrid.core.timeline.banodoco_schema import load_vendored_timeline_schema


def _config(status: str | None) -> dict:
    reference = {"id": "reference", "kind": "visual", "label": "Reference"}
    if status is not None:
        reference["status"] = status
    return {
        "tracks": [{"id": "main", "kind": "visual", "label": "Main"}, reference],
        "clips": [
            {"id": "keep", "at": 0.0, "track": "main", "clipType": "text", "hold": 2.0,
             "text": {"content": "OUTPUT"}, "params": {}},
            {"id": "ref", "at": 0.0, "track": "reference", "clipType": "text", "hold": 2.0,
             "text": {"content": "SOURCE"}, "params": {}},
        ],
    }


def test_vendored_schema_declares_the_timeline_status_enum() -> None:
    schema = load_vendored_timeline_schema()
    track = schema["properties"]["tracks"]["items"]
    clip = schema["definitions"]["TimelineClip"]
    status = schema["definitions"]["TimelineStatus"]
    for row in (track, clip):
        assert row["properties"]["status"] == {"$ref": "#/definitions/TimelineStatus"}
        assert "status" not in row["required"]
    assert "role" not in track["properties"]
    assert track["additionalProperties"] is False
    builtin, custom = status["anyOf"]
    assert builtin["enum"] == ["output", "reference", "previs", "guide", "draft"]
    assert custom == {"type": "string", "pattern": "^x-[a-z0-9][a-z0-9-]*$"}
    assert "default" not in status


def test_source_track_is_stored_but_not_rendered() -> None:
    timeline = Timeline(_config("reference"))
    assert {t["id"] for t in timeline.to_json_data()["tracks"]} == {"main", "reference"}
    rendered = timeline.for_render().to_json_data()
    assert [t["id"] for t in rendered["tracks"]] == ["main"]
    assert [c["id"] for c in rendered["clips"]] == ["keep"]


@pytest.mark.parametrize("status", [None, "output"])
def test_output_and_unset_statuses_render_everything(status: str | None) -> None:
    rendered = Timeline(_config(status)).for_render().to_json_data()
    assert [t["id"] for t in rendered["tracks"]] == ["main", "reference"]
    assert [c["id"] for c in rendered["clips"]] == ["keep", "ref"]


def test_unknown_status_is_rejected() -> None:
    with pytest.raises((ValueError, jsonschema.ValidationError)):
        Timeline(_config("preview"))
