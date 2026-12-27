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


@pytest.mark.parametrize(("segments", "expected", "intervals", "indices"), [
    ([{"during": [3, "end"], "text": "Finish."}, {"during": [0, 2], "text": "Open."}],
     "[Shot 1] Open.\n[Shot 2] At 00:03.000, Finish.", [[0, 48], [72, 120]], [1, 0]),
    ([{"during": [{"frame": 1}, 2], "text": "Look up."}],
     "[Shot 1] No opening is specified.\n[Shot 2] At 00:00.042, Look up.", [[1, 48]], [0]),
    ([{"during": [1, 4], "text": "First equal start."},
      {"during": [0, 2], "text": "Open."},
      {"during": [{"frame": 24}, "end"], "text": "Second equal start."},
      {"during": [-1, "end"], "text": "Finish."}],
     "[Shot 1] Open.\n[Shot 2] At 00:01.000, First equal start.; Second equal start.\n[Shot 3] At 00:04.000, Finish.",
     [[0, 48], [24, 96], [24, 120], [96, 120]], [1, 0, 2, 3]),
])
def test_timed_prompt_sealed_dispatch_and_dry_run(tmp_path, segments, expected, intervals, indices):
    from copy import deepcopy

    from PIL import Image
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.compile import compile_preparation
    from astrid.packs.h3_av.shared.generation import LIMITS
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.stages import _sealed_plan

    picture = tmp_path / "look.png"
    Image.new("RGB", (32, 32)).save(picture)
    media = [{"asset": "look.png", "role": "reference", "modality": "image"}]
    request = normalize_request(_request(segments, media))
    prepared = prepare_request(request, asset_map={"look.png": str(picture)})
    assert prepared["intent_digest"] == request.digest
    assert json_times(prepared["intent"]["prompt"]) == segments
    before = deepcopy({key: prepared[key] for key in ("intent", "intent_digest", "job", "job_digest", "request", "request_digest")})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    assert {key: prepared[key] for key in before} == before
    assert compiled["request_digest"] == before["request_digest"]
    assert compiled["workflow_inputs"]["prompt"] == expected
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(row for row in api.values() if row["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert target["inputs"]["prompt"] == expected
    view = _sealed_plan(compiled, preparation=prepared)["resolved_job_view"]
    assert view["request_digest"] == request.digest
    assert view["prompt"] == expected
    assert view["prompt_timing"]["status"] == "soft"
    assert view["prompt_timing"]["interval_semantics"] == "half_open"
    assert view["prompt_timing"]["fps"] == 24
    assert [row["interval"] for row in view["prompt_timing"]["segments"]] == intervals
    assert [row["authored_index"] for row in view["prompt_timing"]["segments"]] == indices
    assert [row["text"] for row in view["prompt_timing"]["segments"]] == [segments[i]["text"] for i in indices]
    assert LIMITS["prompt"]["params"]["during"]["status"] == "soft"


def test_plain_prompt_dispatch_keeps_original_utf8_bytes(tmp_path):
    from PIL import Image
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.compile import compile_preparation
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.stages import _sealed_plan

    text = "  A café scene.\n Keep <Picture 1> unchanged.  "
    picture = tmp_path / "look.png"
    Image.new("RGB", (32, 32)).save(picture)
    request = normalize_request(_request(text, [{"asset": "look.png", "role": "reference", "modality": "image"}]))
    prepared = prepare_request(request, asset_map={"look.png": str(picture)})
    compiled = compile_preparation(prepared, out_dir=tmp_path / "compiled")
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    api = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    target = next(row for row in api.values() if row["class_type"] == "MiniMaxH3ReferenceToVideo")
    assert prepared["intent_digest"] == request.digest
    assert prepared["intent"]["prompt"].encode("utf-8") == text.encode("utf-8")
    assert compiled["workflow_inputs"]["prompt"].encode("utf-8") == text.encode("utf-8")
    assert target["inputs"]["prompt"].encode("utf-8") == text.encode("utf-8")
    view = _sealed_plan(compiled, preparation=prepared)["resolved_job_view"]
    assert "prompt_timing" not in view
    assert view["tag_bindings"][0]["for"] is None


def test_timed_prompt_malformed_span_reports_exact_reason():
    with pytest.raises(H3RequestError) as caught:
        normalize_request(_request([{"during": [2, 1], "text": "Impossible."}]))
    assert str(caught.value) == "prompt[0].during must have end > start"


@pytest.mark.ffmpeg
def test_timed_prompt_refuses_beyond_deferred_measured_end(tmp_path, valid_h3_av_source):
    from astrid.packs.h3_av.shared.errors import PreparationError
    from astrid.packs.h3_av.shared.prepare import prepare_request

    raw = _request([{"during": [0, 5], "text": "Beyond measured end."}],
                   [{"asset": "source.mp4", "role": "timeline", "modality": "video", "at": 0}])
    del raw["duration"]
    request = normalize_request(raw)
    assert request.value["duration"] is None
    with pytest.raises(PreparationError) as caught:
        prepare_request(request, asset_map={"source.mp4": str(valid_h3_av_source)})
    assert str(caught.value) == "prompt[0].during[1] is past the measured end or before zero"


@pytest.mark.parametrize("segments", [
    [],
    [{"text": "Missing span."}],
    [{"during": [0, 1]}],
    [{"during": [0, 1], "text": "Extra field.", "extra": True}],
    [{"during": [0, 1, 2], "text": "Wrong interval shape."}],
    [{"during": [0, 1], "text": 42}],
])
def test_timed_prompt_invalid_segment_shape_rejected_by_schema_and_normalizer(segments):
    raw = _request(segments)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(raw, SCHEMA)
    with pytest.raises(H3RequestError):
        normalize_request(raw)


def test_timed_prompt_public_plan_reports_spans_and_dispatch_text(tmp_path, capsys):
    from PIL import Image
    from astrid.packs.h3_av.cli import main

    picture = tmp_path / "look.png"
    Image.new("RGB", (32, 32)).save(picture)
    segments = [
        {"during": [{"samples": 144000}, "end"], "text": "Return to <Picture 1>."},
        {"during": [{"frame": 0}, "1/3"], "text": "Open on <Picture 1>."},
    ]
    raw = _request(segments, [{"asset": "look.png", "role": "reference", "modality": "image"}])
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(raw), encoding="utf-8")
    assets_path = tmp_path / "assets.json"
    assets_path.write_text(json.dumps({"look.png": str(picture)}), encoding="utf-8")

    assert main(["plan", "--spec", str(request_path), "--asset-map", str(assets_path),
                 "--out", str(tmp_path / "plan")]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["runtime_submission"] == "eligible"
    assert plan["request_digest"] == normalize_request(raw).digest
    assert plan["resolved_job"]["prompt"] == [
        {"authored_index": 1, "interval": [0, 8], "text": segments[1]["text"]},
        {"authored_index": 0, "interval": [72, 120], "text": segments[0]["text"]},
    ]
    assert plan["compilation"]["workflow_inputs"]["prompt"] == (
        "[Shot 1] Open on <Picture 1>.\n[Shot 2] At 00:03.000, Return to <Picture 1>."
    )


@pytest.mark.ffmpeg
def test_timed_prompt_resolves_end_relative_spans_against_measured_duration(valid_h3_av_source):
    from astrid.packs.h3_av.shared.prepare import prepare_request

    segments = [
        {"during": [-1, "end"], "text": "End."},
        {"during": [0, "1/2"], "text": "Open."},
    ]
    raw = _request(segments, [
        {"asset": "source.mp4", "role": "timeline", "modality": "video", "at": 0,
         "edit": [{"stream": "video", "during": [1, 2], "mask": {"full_frame": True}}]},
    ])
    del raw["duration"]
    request = normalize_request(raw)
    assert request.value["duration"] is None
    prepared = prepare_request(request, asset_map={"source.mp4": str(valid_h3_av_source)})
    assert prepared["intent_digest"] == request.digest
    assert json_times(prepared["intent"]["prompt"]) == segments
    assert prepared["job"]["canvas"]["frames"] == 96
    assert prepared["job"]["prompt"] == [
        {"authored_index": 1, "interval": [0, 12], "text": "Open."},
        {"authored_index": 0, "interval": [72, 96], "text": "End."},
    ]
