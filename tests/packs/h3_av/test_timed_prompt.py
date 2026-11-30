"""CS-2/CS-6: native v2 timed prompt and reference label contract."""

import json
from pathlib import Path

import jsonschema
import pytest

from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request
from astrid.packs.h3_av.shared.request_v2 import json_times, read_prepared_request


SCHEMA = json.loads((Path(__file__).resolve().parents[3] / "astrid/packs/h3_av/schemas/request.v2.json").read_text())


def _request(prompt, media=None, **extra):
    return {"version": 2, "prompt": prompt, "duration": 5,
            "media": media or [], "settings": {}, **extra}


def test_timed_prompt_normalization_retains_authored_order_overlap_gap_and_text():
    segments = [
        {"during": [3, "end"], "text": "  A café scene.\n"},
        {"during": [{"frame": 0}, "1/3"], "text": "Opening."},
        {"during": ["1/4", 1], "text": "An overlapping instruction."},
    ]
    raw = _request(segments)
    jsonschema.validate(raw, SCHEMA)
    request = normalize_request(raw)
    assert json_times(request.value["prompt"]) == segments
    restored = read_prepared_request(json_times(request.value), request.digest)
    assert restored.digest == request.digest
    assert json_times(restored.value["prompt"]) == segments
    reordered = normalize_request(_request(list(reversed(segments))))
    assert reordered.digest != request.digest


def test_timed_prompt_refuses_named_segment_past_duration():
    raw = _request([
        {"during": [0, 3], "text": "First."},
        {"during": [3, 6], "text": "Beyond the end."},
    ])
    with pytest.raises(H3RequestError, match=r"prompt\[1\]\.during\[1\].*past the measured end"):
        normalize_request(raw)


def test_timed_prompt_uses_reference_only_tag_rule():
    timeline = {"asset": "placed.mp4", "role": "timeline", "modality": "video",
                "at": 0, "range": [0, 5]}
    reference = {"asset": "look.png", "role": "reference", "modality": "image"}
    valid = _request([{"during": [0, 5], "text": "Use <Picture 1>."}], [timeline, reference])
    assert normalize_request(valid).value["prompt"][0]["text"] == "Use <Picture 1>."
    invalid = _request([{"during": [0, 5], "text": "Use <Video 1>."}], [timeline, reference])
    with pytest.raises(H3RequestError, match=r"prompt\[0\]\.text: <Video 1> names no reference"):
        normalize_request(invalid)


def test_reference_labels_preserve_occurrence_identity_without_prompt_inference():
    media = [
        {"id": "speaker-a", "asset": "a.wav", "role": "reference", "modality": "audio", "for": "left"},
        {"id": "speaker-b", "asset": "b.wav", "role": "reference", "modality": "audio", "for": "right"},
        {"id": "video", "asset": "video.mp4", "role": "reference", "modality": "video", "for": "narrator"},
    ]
    raw = _request("A scene with no character names.", media)
    jsonschema.validate(raw, SCHEMA)
    request = normalize_request(raw)
    assert [(row["occurrence_id"], row["for"]) for row in request.value["media"]] == [
        ("occurrence-1", "left"), ("occurrence-2", "right"), ("occurrence-3", "narrator"),
    ]
    changed = [dict(row) for row in media]
    changed[0]["for"] = "right"
    assert normalize_request(_request(raw["prompt"], changed)).digest != request.digest
