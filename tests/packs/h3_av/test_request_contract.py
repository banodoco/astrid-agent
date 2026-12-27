from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
import yaml

from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request


PACK = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av"
SCHEMA = json.loads((PACK / "schemas/request.v1.json").read_text())
V2_SCHEMA = json.loads((PACK / "schemas/request.v2.json").read_text())


def _request(operation: str = "continue", **extra: object) -> dict[str, object]:
    request: dict[str, object] = {
        "version": 1,
        "operation": operation,
        "source": {"asset": "source.mp4", "range": [0, 4]},
        "output": {"duration": 8},
        "content": {"prompt": "Continue the source-backed audiovisual scene."},
        "changes": {
            "video": [{"during": [4, 8], "area": {"full_frame": True}, "action": "generate"}],
            "audio": [{"during": [4, 8], "action": "generate"}],
        },
        "references": [],
        "overrides": {},
    }
    request.update(extra)
    return request


def _v2_request(operation: str = "continue", **extra: object) -> dict[str, object]:
    timeline = {"id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video",
                "at": {"frame": 0}, "range": [0, 4]}
    if operation == "edit":
        timeline["edit"] = [
            {"stream": "video", "during": [4, 8], "mask": {"full_frame": True}},
            {"stream": "audio", "during": [4, 8]},
        ]
    request = {"version": 2, "duration": 8,
               "prompt": "Continue the source-backed audiovisual scene.",
               "media": [timeline], "settings": {}}
    request.update(extra)
    return request


@pytest.mark.parametrize("operation", ["edit", "continue"])
def test_source_backed_operations_are_normalized(operation: str) -> None:
    jsonschema.validate(_v2_request(operation=operation), V2_SCHEMA)
    request = normalize_request(_v2_request(operation=operation))
    assert "continuation" not in request.value
    assert request.value["media"][0]["asset"] == "source.mp4"
    assert request.value["media"][0]["range"] == [0.0, 4.0]


@pytest.mark.parametrize("flag", [True, False])
def test_public_continuation_flag_is_refused(flag: bool) -> None:
    assert "continuation" not in V2_SCHEMA["properties"]
    raw = _v2_request(continuation=flag)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(raw, V2_SCHEMA)
    with pytest.raises(H3RequestError) as caught:
        normalize_request(raw)
    assert str(caught.value) == "request contains unsupported field(s): continuation"


def test_source_free_generate_is_admitted_with_a_bounded_output() -> None:
    raw = _v2_request(operation="generate", media=[
        {"asset": "image", "role": "reference", "modality": "image"},
    ])
    jsonschema.validate(raw, V2_SCHEMA)
    assert normalize_request(raw).canonical.source is None


def test_prompt_whitespace_is_part_of_request_identity() -> None:
    prompt = " \tA café scene.  \n"
    raw = _v2_request(prompt=prompt)
    raw["media"][0]["asset"] = " source.mp4 "
    normalized = normalize_request(raw)
    assert normalized.value["prompt"].encode("utf-8") == prompt.encode("utf-8")
    assert normalized.value["media"][0]["asset"] == "source.mp4"
    assert normalized.digest != normalize_request(_v2_request(prompt=prompt.strip())).digest
    assert normalized.digest == normalize_request(raw).digest


@pytest.mark.parametrize("prompt", ["", " \t\n", None, 42, ["text"]])
def test_blank_or_non_string_prompt_is_rejected(prompt: object) -> None:
    with pytest.raises(H3RequestError) as caught:
        normalize_request(_v2_request(prompt=prompt))
    assert str(caught.value) == "prompt must be a non-empty string"


def test_fixture_specific_reference_strategy_is_rejected() -> None:
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(_v2_request(reference_strategy="chain"), V2_SCHEMA)
    with pytest.raises(H3RequestError, match="unsupported field.*reference_strategy"):
        normalize_request(_v2_request(reference_strategy="chain"))


@pytest.mark.parametrize("operation", ["edit", "continue"])
@pytest.mark.parametrize("missing", [False, True])
def test_source_is_required_by_schema_and_runtime(operation: str, missing: bool) -> None:
    request = _request(operation=operation, source=None)
    if missing:
        del request["source"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(request, SCHEMA)
    with pytest.raises(H3RequestError) as caught:
        normalize_request(request)
    assert str(caught.value) == "Request version 1 is no longer supported; rewrite it as request v2."

    public = _v2_request(operation=operation)
    if missing:
        del public["media"][0]["asset"]
    else:
        public["media"][0]["asset"] = None
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(public, V2_SCHEMA)
    with pytest.raises(H3RequestError) as caught:
        normalize_request(public)
    assert str(caught.value) == "media[0].asset must be a non-empty string"


def test_profile_and_schema_agree_on_operations_and_route_capacity() -> None:
    profile = yaml.safe_load((PACK / "profiles/native-v1.yaml").read_text())
    assert set(profile["operations"]) == set(SCHEMA["properties"]["operation"]["enum"]) == {"edit", "continue", "generate"}
    assert profile["reference_capacity"] == 2
    assert profile["source_free_generation"]["reference_capacity"] == 9


def test_compile_rejects_source_free_masks_before_assets(tmp_path: Path, monkeypatch) -> None:
    from astrid.packs.h3_av.shared import compile as compiler

    # The retired v1 oracle is covered by the exact single-pass refusal below.
    # A source-free v2 reference cannot carry a timeline edit or mask.
    raw = {"version": 2, "duration": 8, "prompt": "Generate a scene.", "media": [{
        "id": "image", "asset": "missing.png", "modality": "image", "role": "reference",
        "edit": [{"stream": "video", "during": [0, 8], "mask": {"full_frame": True}}],
    }]}

    def assets_must_not_be_read(*args, **kwargs):
        pytest.fail("invalid source-free edit reached asset resolution")

    monkeypatch.setattr(compiler, "_asset_paths", assets_must_not_be_read)
    with pytest.raises(CompilationError) as caught:
        compile_preparation(
            {"kind": "h3_av_preparation", "status": "prepared", "runtime_submission": "eligible",
             "request": raw, "request_digest": "0" * 64},
            out_dir=tmp_path / "compiled",
        )
    assert str(caught.value) == "media[0] reference entries cannot contain placement or edit fields"
    assert not (tmp_path / "compiled").exists()


@pytest.mark.parametrize("changes", [
    {"video": [], "audio": []},
    {"video": [{"during": [1, 2], "area": {"full_frame": True}, "action": "generate"}], "audio": []},
])
def test_public_loader_refuses_v1_without_ordered_passes(tmp_path: Path, changes) -> None:
    from astrid.packs.h3_av.shared.request import load_request_document

    raw = _request(operation="edit", output={"duration": 4}, changes=changes)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(raw))
    with pytest.raises(H3RequestError) as caught:
        load_request_document(path)
    assert str(caught.value) == "Request version 1 is no longer supported; rewrite it as request v2."


def test_public_loader_retains_only_ordered_v1_root(tmp_path: Path, valid_h3_av_source: Path) -> None:
    from astrid.packs.h3_av.shared.request import load_request_document
    from astrid.packs.h3_av.shared.spec import canonical_spec

    raw = _request(operation="edit", output={"duration": 4}, changes={"video": [
        {"during": [1, 2], "area": {"full_frame": True}, "action": "generate"},
        {"during": [2, 3], "area": {"full_frame": True}, "action": "generate"},
    ], "audio": []})
    path = tmp_path / "ordered.json"
    path.write_text(json.dumps(raw))
    assert load_request_document(path) == raw
    assert len(canonical_spec(normalize_request(raw)).sampling_passes()) == 2
    from astrid.packs.h3_av.shared.planner import plan_request
    from astrid.packs.h3_av.shared.request import load_request
    source = valid_h3_av_source
    plan = plan_request(load_request(path), asset_map={"source.mp4": str(source)}, out_dir=tmp_path / "plan")
    assert plan["pass_count"] == 2
    assert [item["reads"] for item in plan["passes"]] == ["source", "previous_verified_output"]
    assert plan["runtime_submission"] == "eligible"


def test_lifecycle_direct_normalization_refuses_single_pass_v1() -> None:
    raw = _request(operation="edit", output={"duration": 4}, changes={"video": [
        {"during": [1, 2], "area": {"full_frame": True}, "action": "generate"},
    ], "audio": []})
    with pytest.raises(H3RequestError) as caught:
        normalize_request(raw)
    assert str(caught.value) == "Request version 1 is no longer supported; rewrite it as request v2."
