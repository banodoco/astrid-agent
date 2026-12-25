"""Continuation take: lead-in (drop/keep), range derivation, and output cardinality."""
from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from copy import deepcopy
from pathlib import Path
from types import ModuleType

import jsonschema
import pytest

from astrid.core.execution.build_commitment import retain_context
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.packs.h3_av.shared import take
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request
from astrid.packs.h3_av.shared.request_v2 import normalize_v2
from tests.packs.h3_av.test_request_contract import SCHEMA, _request
from tests.v10.test_media_trim import _source

PACK = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av"
SCHEMA_V2 = json.loads((PACK / "schemas/request.v2.json").read_text())


def _continue(**output: object) -> dict[str, object]:
    return _v2(**({"output": output} if output else {}))


def _v2(**extra: object) -> dict[str, object]:
    # A typed continuation: the source is placed at frame zero for 3.25 s of an
    # 8 s output, leaving a generated suffix. No continuation switch exists.
    raw = {"version": 2, "prompt": "Continue.", "duration": 8,
           "media": [{"id": "src", "asset": "source.mp4", "role": "timeline", "modality": "video", "at": {"frame": 0},
                      "range": [0, 3.25]}],
           "settings": {}}
    raw.update(extra)
    return raw


def _generation(**extra: object) -> dict[str, object]:
    """A non-continuation: source-free generation with no placed video."""
    return _v2(media=[], **extra)


def _full_length(**extra: object) -> dict[str, object]:
    """A non-continuation: the whole source is placed, leaving no generated suffix."""
    return _v2(media=[{"id": "src", "asset": "source.mp4", "role": "timeline", "modality": "video",
                       "at": {"frame": 0}, "range": [0, 8]}], **extra)


# -- request knobs ----------------------------------------------------------


def test_lead_in_defaults_to_drop_and_leaves_existing_digests_alone() -> None:
    plain = normalize_request(_continue())
    assert "lead_in" not in plain.value.get("output", {})
    assert take.lead_in_of(plain.value) == "drop"
    assert plain.digest == normalize_request(_continue()).digest
    keep = normalize_request(_continue(lead_in="keep"))
    assert keep.value["output"]["lead_in"] == "keep"
    assert take.lead_in_of(keep.value) == "keep"
    assert keep.digest != plain.digest


def test_lead_in_validates_and_schema_agrees() -> None:
    jsonschema.validate(_continue(lead_in="keep"), SCHEMA_V2)
    with pytest.raises(H3RequestError, match="one of"):
        normalize_request(_continue(lead_in="trim"))
    # A full-length placement is not a continuation once its range resolves.
    full_length = _full_length(output={"lead_in": "keep"})
    with pytest.raises(H3RequestError, match="only for a continuation"):
        normalize_request(full_length)
    # The schema settles structure only: a generation output has no placed video.
    generation = _generation(output={"lead_in": "keep"})
    with pytest.raises(H3RequestError, match="only for a continuation"):
        normalize_request(generation)
    with pytest.raises(Exception):
        jsonschema.validate(generation, SCHEMA_V2)


@pytest.mark.parametrize("flag", [True, False])
def test_clip_lead_in_is_refused_by_requests_and_schemas(flag) -> None:
    legacy = _request(output={"duration": 8, "clip_lead_in": flag})
    with pytest.raises(H3RequestError) as caught:
        normalize_request(legacy)
    assert str(caught.value) == "Request version 1 is no longer supported; rewrite it as request v2."
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(legacy, SCHEMA)
    for normalize, raw, schema in (
        (normalize_v2, _v2(output={"clip_lead_in": flag}), SCHEMA_V2),
    ):
        with pytest.raises(H3RequestError, match=r"unsupported field.*clip_lead_in.*astrid media trim"):
            normalize(raw)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(raw, schema)


def test_v2_output_is_continuation_only() -> None:
    value = normalize_v2(_v2(output={"lead_in": "keep"}))
    assert value.value["output"] == {"lead_in": "keep"}
    jsonschema.validate(_v2(output={"lead_in": "keep"}), SCHEMA_V2)
    # A full-length placement is not a continuation once its range resolves.
    full_length = _full_length(output={"lead_in": "keep"})
    with pytest.raises(H3RequestError, match="only for a continuation"):
        normalize_v2(full_length)
    # The schema settles structure only: a generation output has no placed video.
    generation = _generation(output={"lead_in": "keep"})
    with pytest.raises(H3RequestError, match="only for a continuation"):
        normalize_v2(generation)
    with pytest.raises(Exception):
        jsonschema.validate(generation, SCHEMA_V2)


# -- range derivation -------------------------------------------------------


def _manifest(video=((3.25, 6.5),)) -> dict:
    return {"kind": "h3_av_composition", "changed_permissions": {"video": [list(v) for v in video], "audio": []}}


def test_drop_range_is_the_generated_span_and_keep_is_the_whole_file() -> None:
    assert take.take_range(_manifest(), lead_in="drop", media_duration=8.0) == [3.25, 6.5]
    assert take.take_range(_manifest(), lead_in="keep", media_duration=8.0) == [0.0, 8.0]


@pytest.mark.parametrize("video, message", [
    (((0.0, 1.0), (2.0, 3.0)), "exactly one"),
    ((), "exactly one"),
    (((5.0, 5.0),), "forward range"),
])
def test_drop_refuses_ambiguous_spans(video, message) -> None:
    with pytest.raises(take.TakeError, match=message):
        take.take_range(_manifest(video), lead_in="drop", media_duration=8.0)


def test_range_needs_a_composition_manifest() -> None:
    with pytest.raises(take.TakeError, match="composition manifest"):
        take.take_range({"kind": "other"}, lead_in="drop", media_duration=8.0)


# -- the hook: verify the whole take first, then report ----------------------


def _install_hook_fakes(monkeypatch, tmp_path: Path, candidate: Path, calls: list[str], document: dict):
    spec = importlib.util.spec_from_file_location(
        "h3_lead_in_hooks", PACK / "extensions/vibecomfy.workflows/hooks.py")
    hooks = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(hooks)
    hooks._pack()  # registers the private package the hook's shared modules load from

    document = deepcopy(document)
    request_path = tmp_path / "request.json"
    request_path.write_text(json.dumps(document))
    built = hooks.build({"request": str(request_path), "asset_map": {"source.mp4": str(candidate)}},
                       {}, tmp_path / "job", engine=comfyui_facts())
    admitted = retain_context({"build_commitment": built["transport"].build_commitment},
                              task_id="take-task", attempt_id="take-attempt")
    composition = {**_manifest(), "candidate": {"path": str(candidate)}}

    compose = ModuleType("fake_compose")
    compose.compose_candidate = lambda **kwargs: composition
    verify = ModuleType("fake_verify")

    def verify_candidate(**kwargs):
        calls.append("verify")
        assert kwargs["candidate"] == str(candidate)
        assert not (tmp_path / "job" / "h3" / "take.json").exists(), "range written before verification"
        return {"status": "verified"}

    verify.verify_candidate = verify_candidate
    for name, module in {"compose": compose, "verify": verify}.items():
        monkeypatch.setitem(sys.modules, f"_h3_av_pack.shared.{name}", module)
    return hooks, admitted.for_role("vibecomfy_run:0")


def test_after_outputs_returns_one_file_per_output_and_writes_take_json(tmp_path, monkeypatch) -> None:
    source = _source(tmp_path / "candidate.mkv")
    before = source.read_bytes()
    job = tmp_path / "job"
    job.mkdir()
    calls: list[str] = []
    hooks, context = _install_hook_fakes(monkeypatch, tmp_path, source, calls, _continue())
    outputs = hooks.after_outputs(str(job), {}, {}, ["generated.mkv"], execution_context=context)

    assert calls == ["verify"]
    assert outputs == [str(source)]
    assert source.read_bytes() == before, "the full take is never rewritten"
    report = json.loads((job / "h3" / "take.json").read_text())
    assert report["range"] == [3.25, 6.5] and report["lead_in"] == "drop"
    assert not (job / "h3" / "take-clip.mp4").exists()


# -- review fixes: always report, never fail a verified job, keep end, digests ----


def _run_hook(tmp_path, monkeypatch, document, composition_video=((3.25, 6.5),)):
    source = _source(tmp_path / "candidate.mkv")
    job = tmp_path / "job"
    job.mkdir()
    hooks, context = _install_hook_fakes(monkeypatch, tmp_path, source, [], document)
    compose = sys.modules["_h3_av_pack.shared.compose"]
    compose.compose_candidate = lambda **kwargs: {**_manifest(composition_video),
                                                  "candidate": {"path": str(source)}}
    outputs = hooks.after_outputs(str(job), {}, {}, [str(source)], execution_context=context)
    report = json.loads((job / "h3" / "take.json").read_text())
    return source, outputs, report


@pytest.mark.parametrize("mode, expected", [("drop", [3.25, 6.5]), ("keep", [0.0, 8.0])])
def test_take_json_is_written_for_every_continuation(tmp_path, monkeypatch, mode, expected) -> None:
    source, outputs, report = _run_hook(tmp_path, monkeypatch, _continue(lead_in=mode))
    assert outputs == [str(source)]
    assert report["range"] == expected and report["lead_in"] == mode
    assert "clip" not in report and "error" not in report


def test_no_take_json_for_a_non_continuation(tmp_path, monkeypatch) -> None:
    source = _source(tmp_path / "candidate.mkv")
    job = tmp_path / "job"
    job.mkdir()
    hooks, context = _install_hook_fakes(monkeypatch, tmp_path, source, [], _generation())
    outputs = hooks.after_outputs(str(job), {}, {}, [str(source)], execution_context=context)
    assert outputs == [str(source)]
    assert not (job / "h3" / "take.json").exists()


def test_two_generated_spans_are_recorded_not_fatal(tmp_path, monkeypatch) -> None:
    source, outputs, report = _run_hook(tmp_path, monkeypatch, _continue(), ((0.0, 1.0), (2.0, 3.0)))
    assert outputs == [str(source)]
    assert "TakeError" in report["error"] and "exactly one" in report["error"]
    assert "range" not in report and "clip" not in report


def test_keep_ends_at_the_last_video_frame_not_the_container(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    audio_long = SimpleNamespace(frames=192, fps_rational=(24, 1), duration_seconds=8.04)
    assert take.video_duration(audio_long) == 8.0
    assert take.video_duration(SimpleNamespace(frames=None, fps_rational=(24, 1), duration_seconds=8.04)) == 8.04
    source = _source(tmp_path / "candidate.mkv")
    job = tmp_path / "job"
    job.mkdir()
    hooks, context = _install_hook_fakes(monkeypatch, tmp_path, source, [], _continue(lead_in="keep"))
    facts = comfyui_facts()
    real = facts.probe_media

    def probe(path):
        found = real(path)
        found.frames, found.duration_seconds = 192, 8.04
        return found

    engine = importlib.import_module("_h3_av_pack.shared.engine_facts")
    engine.install(type(facts)(**{**facts.__dict__, "probe_media": probe}) if hasattr(facts, "__dict__")
                   else facts)
    hooks.after_outputs(str(job), {}, {}, [str(source)], execution_context=context)
    report = json.loads((job / "h3" / "take.json").read_text())
    assert report["range"] == [0.0, 8.0] and "error" not in report


def test_explicit_drop_keeps_the_digest_of_the_default() -> None:
    plain = normalize_request(_continue())
    explicit = normalize_request(_continue(lead_in="drop"))
    assert explicit.digest == plain.digest and explicit.value == plain.value
    assert normalize_request(_continue(lead_in="keep")).digest != plain.digest
    plain2, explicit2 = normalize_v2(_v2()), normalize_v2(_v2(output={"lead_in": "drop"}))
    assert explicit2.digest == plain2.digest and "output" not in explicit2.value
    with pytest.raises(H3RequestError, match="one of"):
        normalize_request(_continue(lead_in="nope"))
