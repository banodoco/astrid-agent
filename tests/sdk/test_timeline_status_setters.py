import json
from pathlib import Path

import pytest

from astrid.sdk.timeline_checkout import Checkout, TimelineEditError


@pytest.fixture
def timeline():
    fixture = Path(__file__).resolve().parents[1] / "fixtures/timeline_editing/tiny.json"
    bundle = json.loads(fixture.read_text(encoding="utf-8"))
    bundle["parent"]["config"]["meta"] = {"astrid": {"statuses": [{
        "id": "x-workprint", "label": "Workprint", "colour": "#704214",
        "renders": False, "description": "A temporary cut.",
    }]}}
    return Checkout(bundle)


@pytest.mark.parametrize("status", ["guide", "output", "x-workprint"])
def test_clip_tag_sets_and_clears_row_status(timeline, status):
    clip = timeline.clip("c1.rocket")
    assert clip.tag(status=status, style="rough") is clip
    assert clip.data["status"] == status
    assert clip.data["app"]["astrid"]["style"] == "rough"
    assert "status" not in clip.data["app"]["astrid"]

    clip.tag(status=None)
    assert "status" not in clip.data
    assert clip.data["app"]["astrid"]["style"] == "rough"


@pytest.mark.parametrize("unknown", ["source", "x-undeclared", ["draft"]])
def test_clip_tag_refuses_unknown_status_with_allowed_list(timeline, unknown):
    clip = timeline.clip("c1.rocket")
    before = timeline.document()
    with pytest.raises(TimelineEditError) as error:
        clip.tag(style="rough", status=unknown)
    message = str(error.value)
    assert repr(unknown) in message
    allowed = message.split("allowed: ")[1].split(", ")
    assert {"output", "reference", "previs", "guide", "draft", "x-workprint"} <= set(allowed)
    assert timeline.document() == before
