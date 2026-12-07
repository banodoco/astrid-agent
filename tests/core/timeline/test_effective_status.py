import pytest

from astrid.core.timeline.effective_status import effective_status


@pytest.mark.parametrize("status", ["output", "draft", "x-temp-vo"])
def test_clip_status_overrides_track_and_occurrence(status):
    clip = {"id": "take", "track": "picture", "status": status}
    track = {"id": "picture", "status": "guide"}
    occurrence = {"occurrence_id": "first", "status": "previs"}

    assert effective_status(clip, track, occurrence) == status


@pytest.mark.parametrize("status", ["output", "guide"])
def test_track_status_overrides_occurrence(status):
    clip = {"id": "take", "track": "picture"}
    track = {"id": "picture", "status": status}

    assert effective_status(clip, track, {"status": "draft"}) == status
    assert effective_status(clip, track) == status


def test_shot_status_belongs_to_each_occurrence():
    clip = {"id": "take", "track": "picture"}
    track = {"id": "picture"}
    first = {"occurrence_id": "first", "shot_id": "shared", "status": "previs"}
    second = {"occurrence_id": "second", "shot_id": "shared", "status": "x-workprint"}

    assert effective_status(clip, track, first) == "previs"
    assert effective_status(clip, track, second) == "x-workprint"
    assert "status" not in clip and "status" not in track


def test_output_when_no_row_sets_status():
    clip = {"id": "take", "track": "picture", "app": {"astrid": {"role": "label"}}}
    track = {"id": "picture"}

    assert effective_status(clip, track, {"occurrence_id": "first"}) == "output"
    assert effective_status(clip) == "output"
