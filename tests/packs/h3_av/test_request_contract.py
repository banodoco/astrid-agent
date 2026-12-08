from __future__ import annotations

import json
from pathlib import Path

import jsonschema
import pytest
import yaml

from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request


PACK = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av"
V2_SCHEMA = json.loads((PACK / "schemas/request.v2.json").read_text())


def _retired_v1_request(operation: str = "continue", **extra: object) -> dict[str, object]:
    """A retired request version 1 document; every one is refused."""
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
    """``continue`` places a 4 s prefix in 8 s; ``edit`` places the whole 8 s source and edits it."""
    timeline = {"id": "source", "asset": "source.mp4", "role": "timeline", "modality": "video",
                "at": {"frame": 0}, "range": [0, 4]}
    if operation == "edit":
        timeline["range"] = [0, 8]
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
    assert request.value["media"][0]["range"] == ([0.0, 4.0] if operation == "continue" else [0.0, 8.0])
    # A continuation is the placement itself: its prefix ends before the duration.
    prefix = request.value["media"][0]["resolved_range"]
    assert (prefix[1] < 8 * 24) is (operation == "continue")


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
    request = _retired_v1_request(operation=operation, source=None)
    if missing:
        del request["source"]
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(request, V2_SCHEMA)
    with pytest.raises(H3RequestError) as caught:
        normalize_request(request)
    assert str(caught.value) == "Request version 1 is no longer supported; rewrite it as request v2."
    assert caught.value.field == "version"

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


def test_only_the_v2_profile_and_schema_are_published() -> None:
    assert sorted(path.name for path in (PACK / "profiles").iterdir()) == ["native-v2.yaml"]
    assert sorted(path.name for path in (PACK / "schemas").iterdir()) == ["request.v2.json"]
    profile = yaml.safe_load((PACK / "profiles/native-v2.yaml").read_text())
    assert profile["profile"] == "h3_av.native.v2"
    assert profile["operations"] == ["transform"]
    assert V2_SCHEMA["properties"]["version"] == {"const": 2}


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
    # Ordered multi-pass roots were the last admitted version 1 shape.
    {"video": [{"during": [1, 2], "area": {"full_frame": True}, "action": "generate"},
               {"during": [2, 3], "area": {"full_frame": True}, "action": "generate"}], "audio": []},
])
def test_public_loader_refuses_every_v1_request(tmp_path: Path, changes) -> None:
    from astrid.packs.h3_av.shared.request import load_request, load_request_document

    raw = _retired_v1_request(operation="edit", output={"duration": 4}, changes=changes)
    path = tmp_path / "request.json"
    path.write_text(json.dumps(raw))
    for loader in (load_request_document, load_request):
        with pytest.raises(H3RequestError) as caught:
            loader(path)
        assert str(caught.value) == "Request version 1 is no longer supported; rewrite it as request v2."
        assert caught.value.fix == "Rewrite the request as request v2 (schemas/request.v2.json)"


@pytest.mark.parametrize("video", [
    [{"during": [1, 2], "area": {"full_frame": True}, "action": "generate"}],
    [{"during": [1, 2], "area": {"full_frame": True}, "action": "generate"},
     {"during": [2, 3], "area": {"full_frame": True}, "action": "generate"}],
])
def test_lifecycle_direct_normalization_refuses_v1(video) -> None:
    raw = _retired_v1_request(operation="edit", output={"duration": 4}, changes={"video": video, "audio": []})
    with pytest.raises(H3RequestError) as caught:
        normalize_request(raw)
    assert str(caught.value) == "Request version 1 is no longer supported; rewrite it as request v2."
