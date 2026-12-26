from __future__ import annotations

import copy
import hashlib
import json
import subprocess
import urllib.request
from dataclasses import replace
from fractions import Fraction
from pathlib import Path

import jsonschema
import pytest

from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request
from astrid.packs.h3_av.shared.spec import (
    H3Spec,
    H3SpecError,
    Operation,
    Reference,
    Region,
    Source,
    normalize_spec,
)

PACK = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av"
CASES = json.loads((Path(__file__).parent / "fixtures/spec_min.json").read_text())

# Generated with the original normalizers read with git show from Agent base
# 1784da3e903cbe2943039e0c2c9f95cab9827e7d, before adding the canonical view.
# The two non-extension V2 pins now follow the removal of the
# continuation:false field. The extension fixture no longer carries the
# retired continuation:true switch (its frame-zero prefix is the typed
# continuation), so its V2 pin follows deleting only that entry.
LEGACY_DIGESTS = {
    "source_free_generate": (
        "de3ab4d9992d03c5b5005fa6134810f878a8f2e9d259d08d6e8e0f08f9bb4b12",
        "7ae44f832fdac10be6a2f10ccaa82fc8f84ea05ac1f365628048559233403220",
    ),
    "source_backed_regenerate": (
        "c5017b87fe2a1fba981c067cfe3d57b70824f7f9268a3cd094e27aa257d3919e",
        "d5b998932e0dc107c4c12f10881cd16f59a79023fb9012e02b38ee2939007721",
    ),
    "source_backed_extend": (
        "0207316b50a13d1e573cd0f5dc13c9d8a963688076b226d272020a6f6e97009b",
        "aa3c4a4092a8931b7ad2cbc2a6f6a77fbafe97bf141615e4ed4e78ffd517095e",
    ),
}
SCHEMA_DIGESTS = {
    1: "bfe29da1691178d78d3c7b6664909fdc7fa707ab1db6acca7e946bd0620b053b",
    2: "b0e47479e83abdf668a21129a75b940b608596f4f95bbab2d70666c926e057ff",
}

# Frozen pre-change identity evidence for the two non-extension cases. The
# old bytes are the compact sorted UTF-8 identity payloads pinned before the
# default continuation:false entry was removed; deleting only that entry
# must reproduce the new payload and digest byte for byte.
_FROZEN_OLD_IDENTITY = {
    "source_free_generate": (
        b'{"continuation":false,"duration":5,"media":[{"asset":"look.png","id":"look","modality":"image","occurrence_id":"occurrence-1","role":"reference"}],"prompt":"A quiet caf\xc3\xa9 scene.","settings":{"audio_shift":3.0,"cfg":1.0,"model":"minimax_h3_ref2va_pruned_int8_convrot.safetensors","sampler":"res_multistep","scheduler":"simple","seed":123456789,"steps":8,"turbo":{"enabled":true,"lora":"pika_flex_8step","strength":1.0},"video_shift":12.0},"version":2}',
        "38e6449e0e5e7e89d051f97bac5fdac5ada777d843f1574ca87dd9b45ccc340b",
        "7ae44f832fdac10be6a2f10ccaa82fc8f84ea05ac1f365628048559233403220",
    ),
    "source_backed_regenerate": (
        b'{"continuation":false,"duration":4,"media":[{"asset":"source.mp4","at":{"frame":0},"edit":[{"action":"generate","during":[1,2],"guides":["look"],"mask":{"polarity":"black_preserve_white_edit","rectangle":[8.0,12.0,32.0,24.0]},"stream":"video"}],"hard":false,"id":"source","modality":"video","occurrence_id":"occurrence-1","range":[0,4],"role":"timeline"},{"asset":"look.png","id":"look","modality":"image","occurrence_id":"occurrence-2","role":"reference"}],"prompt":"A quiet caf\xc3\xa9 scene.","settings":{"audio_shift":3.0,"cfg":1.0,"model":"minimax_h3_ref2va_pruned_int8_convrot.safetensors","sampler":"res_multistep","scheduler":"simple","seed":123456789,"steps":8,"turbo":{"enabled":true,"lora":"pika_flex_8step","strength":1.0},"video_shift":12.0},"version":2}',
        "e117dfea50f3ab8e1cb46b211d2fdd84c1b260a52759c8b65dddad9fe10e6a14",
        "d5b998932e0dc107c4c12f10881cd16f59a79023fb9012e02b38ee2939007721",
    ),
}
# Frozen pre-PL-3 identity payload of the extension case, when its fixture
# still sent the retired continuation:true switch.
_FROZEN_OLD_EXTEND_IDENTITY = (
    b'{"continuation":true,"duration":5,"media":[{"asset":"source.mp4","at":{"frame":0},"edit":[],"hard":false,"id":"source","modality":"video","occurrence_id":"occurrence-1","range":[0,2],"role":"timeline"},{"asset":"look.png","id":"look","modality":"image","occurrence_id":"occurrence-2","role":"reference"}],"prompt":"A quiet caf\xc3\xa9 scene.","settings":{"audio_shift":3.0,"cfg":1.0,"model":"minimax_h3_ref2va_pruned_int8_convrot.safetensors","sampler":"res_multistep","scheduler":"simple","seed":123456789,"steps":8,"turbo":{"enabled":true,"lora":"pika_flex_8step","strength":1.0},"video_shift":12.0},"version":2}'
)
_FROZEN_V2_SCHEMA_OLD_DIGEST = "9b56de39b35f7c527c53129116692d14b92e5a3ae1b0f9af3f2f48fb0978390a"
_FROZEN_V2_SCHEMA_NEW_IF = (
    b'  "if": {"not": {"properties": {"media": {"allOf": [\n'
    b'    {"contains": {"required": ["role"], "properties": {"role": {"const": "timeline"}}}, "minContains": 1, "maxContains": 1},\n'
    b'    {"contains": {"required": ["role"], "properties": {"role": {"const": "timeline"}, "modality": {"const": "video"}}}}\n'
    b'  ]}}}},\n'
)
_FROZEN_V2_SCHEMA_OLD_IF = (
    b'  "if": {"not": {"properties": {"continuation": {"const": true}}, "required": ["continuation"]}},' b"\n"
)
_FROZEN_V2_SCHEMA_DURATION_LINE = b'    "duration": {"type": ["number", "string"], "exclusiveMinimum": 0},\n'
_FROZEN_V2_SCHEMA_CONTINUATION_LINE = b'    "continuation": {"type": "boolean"},\n'
_FROZEN_V2_SCHEMA_MEDIA_LINE = b'    "media": {"type": "array", "items": {"$ref": "#/$defs/media"}}\n'
_FROZEN_V2_SCHEMA_PASSES_LINE = b'    "passes": {"type": "array", "minItems": 1, "items": {"type": "object", "additionalProperties": false, "required": ["id"], "properties": {"id": {"type": "string", "minLength": 1}, "init": {"type": "object", "additionalProperties": false, "required": ["pass", "output"], "properties": {"pass": {"type": "string", "minLength": 1}, "output": {"enum": ["latent", "decoded"]}}}, "sampling": {"type": "object", "additionalProperties": false, "properties": {"seed": {"type": "integer", "minimum": 0, "maximum": 18446744073709551615}, "steps": {"type": "integer", "minimum": 1, "maximum": 200}, "sampler": {"type": "string", "minLength": 1}, "scheduler": {"type": "string", "minLength": 1}}}, "denoise": {}, "providers": {"type": "array", "items": {"type": "string", "minLength": 1}, "uniqueItems": true}, "budget": {"type": "object", "additionalProperties": false, "required": ["max_frames", "max_model_calls"], "properties": {"max_frames": {"type": "integer", "minimum": 1}, "max_model_calls": {"type": "integer", "minimum": 1}}}, "actions": {"type": "array", "items": {"type": "object"}}, "repeat": {"type": "object", "additionalProperties": false, "required": ["count", "carry"], "properties": {"count": {"type": "integer", "minimum": 2, "maximum": 16}, "carry": {"type": "integer", "minimum": 0}}}}}}\n'
_FROZEN_V2_SCHEMA_MEDIA_AND_PASSES = (
    b'    "media": {"type": "array", "items": {"$ref": "#/$defs/media"}},\n'
    + _FROZEN_V2_SCHEMA_PASSES_LINE
)


def _typed_case(name: str) -> H3Spec:
    common = {"prompt": "A quiet café scene.", "refs": (Reference("look", "look.png"),)}
    if name == "source_free_generate":
        return H3Spec(
            **common, duration=5, ops=(Operation("generate", (0, 5), refs=("look",), stream="av"),)
        )
    if name == "source_backed_regenerate":
        return H3Spec(
            **common,
            duration=4,
            source=Source("source.mp4", (0, 4)),
            regions=(Region("subject", box=(8, 12, 32, 24)),),
            ops=(Operation("regenerate", (1, 2), region="subject", refs=("look",)),),
        )
    return H3Spec(
        **common,
        duration=5,
        source=Source("source.mp4", (0, 2)),
        ops=(Operation("extend", (2, 5), refs=("look",), stream="av"),),
    )


def _edit(*ops: Operation, regions: tuple[Region, ...] = ()) -> H3Spec:
    return H3Spec(
        "Change the declared pixels.", 4, Source("source.mp4", (0, 4)), regions=regions, ops=ops
    )


def test_exact_fraction_duration_keeps_node_limit_error_typed():
    accepted_duration = Fraction(3592, 24)
    accepted = H3Spec(
        "Exact boundary.",
        accepted_duration,
        ops=(Operation("generate", (Fraction(0), accepted_duration), stream="av"),),
    )
    assert normalize_spec(accepted).duration == accepted_duration

    one_frame_over = Fraction(3593, 24)
    with pytest.raises(H3SpecError, match="job length frames"):
        normalize_spec(H3Spec(
            "One frame beyond the node grid.",
            one_frame_over,
            ops=(Operation("generate", (Fraction(0), one_frame_over), stream="av"),),
        ))

    oversized_duration = Fraction(10**400)
    oversized = H3Spec(
        "Beyond node limit.",
        oversized_duration,
        ops=(Operation("generate", (Fraction(0), oversized_duration), stream="av"),),
    )
    with pytest.raises(H3SpecError, match="job length frames"):
        normalize_spec(oversized)


def _assert_g21(error: BaseException, code: str | None = None) -> None:
    assert isinstance(error, H3RequestError)
    envelope = error.to_envelope()
    for key in ("code", "message", "field", "fix"):
        assert isinstance(envelope[key], str) and envelope[key]
    if code is not None:
        assert envelope["code"] == f"h3.spec.{code}"


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["name"])
def test_v2_and_typed_spec_have_equal_semantics_without_changing_identity(case: dict) -> None:
    requests = [normalize_request(case["v2"])]
    snapshots = [copy.deepcopy(request.value) for request in requests]
    semantics = [request.canonical for request in requests]
    expected = normalize_spec(_typed_case(case["name"]))

    assert semantics == [expected]
    assert all(spec.sampling_passes() == expected.sampling_passes() for spec in semantics)
    assert normalize_spec(expected) == expected
    assert [request.value for request in requests] == snapshots
    assert requests[0].digest == LEGACY_DIGESTS[case["name"]][1]
    assert requests[0].value["version"] == 2
    assert expected.refs == (Reference("ref-1", "look.png"),)
    if case["name"] == "source_free_generate":
        assert expected.source is None
        assert expected.ops == (Operation("generate", (0, 5), refs=("ref-1",), stream="av"),)
    elif case["name"] == "source_backed_regenerate":
        assert expected.source == Source("source.mp4", (0, 4))
        assert expected.regions == (Region("region-1", box=(8, 12, 32, 24)),)
        assert expected.ops == (Operation("regenerate", (1, 2), "region-1", ("ref-1",)),)
    else:
        assert expected.source == Source("source.mp4", (0, 2))
        assert expected.ops == (Operation("extend", (2, 5), refs=("ref-1",), stream="av"),)


@pytest.mark.parametrize("version", (1, 2))
def test_versioned_schema_bytes_and_legacy_fixture_validation(version: int) -> None:
    data = (PACK / f"schemas/request.v{version}.json").read_bytes()
    assert hashlib.sha256(data).hexdigest() == SCHEMA_DIGESTS[version]
    schema = json.loads(data)
    for case in CASES:
        jsonschema.validate(case[f"v{version}"], schema)


@pytest.mark.parametrize("name", tuple(_FROZEN_OLD_IDENTITY))
def test_frozen_old_identity_bytes_derive_new_digest_by_deleting_only_default_false(
    name: str,
) -> None:
    from astrid.packs.h3_av.shared.request import _normalize_v1
    from astrid.packs.h3_av.shared.request_v2 import (
        _identity_value,
        json_times,
        read_prepared_request,
    )

    old_bytes, old_digest, new_digest = _FROZEN_OLD_IDENTITY[name]
    segment = b'"continuation":false,'
    assert hashlib.sha256(old_bytes).hexdigest() == old_digest
    assert old_digest != new_digest
    assert LEGACY_DIGESTS[name][1] == new_digest
    assert old_bytes.count(segment) == 1 and old_bytes.count(b"continuation") == 1
    derived = old_bytes.replace(segment, b"", 1)
    assert derived == b"{" + old_bytes[1 + len(segment) :]
    assert len(old_bytes) - len(derived) == len(segment) == 21
    assert b"continuation" not in derived
    assert hashlib.sha256(derived).hexdigest() == new_digest

    case = next(item for item in CASES if item["name"] == name)
    request = normalize_request(copy.deepcopy(case["v2"]))
    encoded = json.dumps(
        json_times(_identity_value(request.value)),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    assert encoded == derived
    assert request.digest == new_digest
    assert "continuation" not in request.value

    all_digests = [
        digest for _, old, new in _FROZEN_OLD_IDENTITY.values() for digest in (old, new)
    ]
    assert len(set(all_digests)) == 4
    assert request.digest not in {old_digest} | (set(all_digests) - {new_digest})
    for refused in sorted(set(all_digests) - {new_digest}):
        with pytest.raises(H3RequestError, match="digest does not match"):
            read_prepared_request(copy.deepcopy(request.value), refused)
    assert read_prepared_request(copy.deepcopy(request.value), new_digest).digest == new_digest
    assert _normalize_v1(copy.deepcopy(case["v1"])).digest == LEGACY_DIGESTS[name][0]


def test_unaffected_v1_and_extend_identities_are_preserved() -> None:
    from astrid.packs.h3_av.shared.request import _normalize_v1

    for case in CASES:
        assert _normalize_v1(copy.deepcopy(case["v1"])).digest == LEGACY_DIGESTS[case["name"]][0]
    assert LEGACY_DIGESTS["source_backed_extend"] == (
        "0207316b50a13d1e573cd0f5dc13c9d8a963688076b226d272020a6f6e97009b",
        "aa3c4a4092a8931b7ad2cbc2a6f6a77fbafe97bf141615e4ed4e78ffd517095e",
    )
    frozen = {digest for _, old, new in _FROZEN_OLD_IDENTITY.values() for digest in (old, new)}
    assert frozen.isdisjoint(LEGACY_DIGESTS["source_backed_extend"])
    # The extension V2 identity moved only by deleting the retired switch: the
    # pre-PL-3 bytes (digest c2661a32...) less '"continuation":true,' are the new payload.
    old_extend = _FROZEN_OLD_EXTEND_IDENTITY
    segment = b'"continuation":true,'
    assert hashlib.sha256(old_extend).hexdigest() == (
        "c2661a323a72a23c20353f6c211ee3b34d46d545dda80fe95ca5e0cd505be672")
    assert old_extend.count(segment) == 1 and old_extend.count(b"continuation") == 1
    derived = old_extend.replace(segment, b"", 1)
    assert hashlib.sha256(derived).hexdigest() == LEGACY_DIGESTS["source_backed_extend"][1]
    case = next(item for item in CASES if item["name"] == "source_backed_extend")
    assert "continuation" not in case["v2"]
    assert normalize_request(copy.deepcopy(case["v2"])).digest == LEGACY_DIGESTS["source_backed_extend"][1]


def test_v2_schema_change_is_exactly_three_separately_justified_hunks() -> None:
    data = (PACK / "schemas/request.v2.json").read_bytes()
    new_digest = hashlib.sha256(data).hexdigest()
    assert new_digest == SCHEMA_DIGESTS[2] == "b0e47479e83abdf668a21129a75b940b608596f4f95bbab2d70666c926e057ff"
    assert new_digest != _FROZEN_V2_SCHEMA_OLD_DIGEST
    assert data.count(_FROZEN_V2_SCHEMA_NEW_IF) == 1
    assert data.count(_FROZEN_V2_SCHEMA_DURATION_LINE) == 1
    assert data.count(_FROZEN_V2_SCHEMA_CONTINUATION_LINE) == 0
    assert data.count(_FROZEN_V2_SCHEMA_PASSES_LINE) == 1
    assert data.count(_FROZEN_V2_SCHEMA_MEDIA_AND_PASSES) == 1

    # The pre-pass bytes: reverse only the third (passes) hunk so the two
    # earlier hunks can be re-derived byte for byte against the frozen digests.
    before_passes = data.replace(
        _FROZEN_V2_SCHEMA_MEDIA_AND_PASSES, _FROZEN_V2_SCHEMA_MEDIA_LINE
    )
    assert before_passes.count(_FROZEN_V2_SCHEMA_MEDIA_LINE) == 1
    restored_boolean_only = before_passes.replace(
        _FROZEN_V2_SCHEMA_DURATION_LINE,
        _FROZEN_V2_SCHEMA_DURATION_LINE + _FROZEN_V2_SCHEMA_CONTINUATION_LINE,
    )
    assert hashlib.sha256(restored_boolean_only).hexdigest() == (
        "f6f37d3ddae67d6753b53cf4a0f9428e57a1548a5f4c650c669afb723f57388c"
    )
    restored_conditional_only = before_passes.replace(
        _FROZEN_V2_SCHEMA_NEW_IF, _FROZEN_V2_SCHEMA_OLD_IF
    )
    assert hashlib.sha256(restored_conditional_only).hexdigest() == (
        "5191aa8fabc36094d6c11ecea847433b5a7c6082229c33094c471c7c018dbc40"
    )
    old_bytes = restored_conditional_only.replace(
        _FROZEN_V2_SCHEMA_DURATION_LINE,
        _FROZEN_V2_SCHEMA_DURATION_LINE + _FROZEN_V2_SCHEMA_CONTINUATION_LINE,
    )
    assert hashlib.sha256(old_bytes).hexdigest() == _FROZEN_V2_SCHEMA_OLD_DIGEST
    assert old_bytes.replace(
        _FROZEN_V2_SCHEMA_OLD_IF, _FROZEN_V2_SCHEMA_NEW_IF
    ).replace(
        _FROZEN_V2_SCHEMA_DURATION_LINE + _FROZEN_V2_SCHEMA_CONTINUATION_LINE,
        _FROZEN_V2_SCHEMA_DURATION_LINE,
    ).replace(
        _FROZEN_V2_SCHEMA_MEDIA_LINE, _FROZEN_V2_SCHEMA_MEDIA_AND_PASSES
    ) == data

    new_schema = json.loads(data)
    old_schema = json.loads(old_bytes)
    assert "continuation" not in new_schema["properties"]
    assert old_schema["properties"]["continuation"] == {"type": "boolean"}
    assert old_schema["if"] == {
        "not": {
            "properties": {"continuation": {"const": True}},
            "required": ["continuation"],
        }
    }
    assert "media" in new_schema["if"]["not"]["properties"]
    assert new_schema["then"] == old_schema["then"]

    plain = copy.deepcopy(CASES[0]["v2"])
    for flag in (True, False):
        flagged = copy.deepcopy(plain)
        flagged["continuation"] = flag
        jsonschema.validate(flagged, old_schema)
        with pytest.raises(jsonschema.ValidationError):
            jsonschema.validate(flagged, new_schema)
    prefix = {
        "version": 2,
        "prompt": "Continue.",
        "duration": 5,
        "settings": {},
        "media": [
            {
                "id": "src",
                "asset": "src.mp4",
                "role": "timeline",
                "modality": "video",
                "at": {"frame": 0},
                "range": [0, 2],
            }
        ],
        "output": {"lead_in": "keep"},
    }
    jsonschema.validate(prefix, new_schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(prefix, old_schema)


def test_v2_schema_accepts_a_declared_passes_array_with_a_forward_init() -> None:
    schema = json.loads((PACK / "schemas/request.v2.json").read_text())
    request = {
        "version": 2,
        "prompt": "Two passes.",
        "duration": 5,
        "settings": {},
        "media": [],
        "passes": [
            {"id": "first"},
            {"id": "second", "init": {"pass": "first", "output": "latent"}},
        ],
    }
    jsonschema.validate(request, schema)
    assert schema["properties"]["passes"]["items"]["required"] == ["id"]


def _matrix_media(shape: str) -> list[dict]:
    def timeline(identifier: str, modality: str, at: object, span: object = None) -> dict:
        item = {
            "id": identifier,
            "asset": f"{identifier}.png" if modality == "image" else f"{identifier}.mp4",
            "role": "timeline",
            "modality": modality,
            "at": at,
        }
        if span is not None:
            item["range"] = span
        return item

    shapes = {
        "no_timeline": [{"id": "look", "asset": "look.png", "role": "reference", "modality": "image"}],
        "prefix_video": [timeline("src", "video", {"frame": 0}, [0, 2])],
        "full_span_video": [timeline("src", "video", {"frame": 0}, [0, 5])],
        "shifted_video": [timeline("src", "video", {"frame": 24}, [1, 3])],
        "timeline_image": [timeline("src", "image", {"frame": 0})],
        "timeline_audio": [
            {
                "id": "src",
                "asset": "src.wav",
                "role": "timeline",
                "modality": "audio",
                "at": {"frame": 0},
                "range": [0, 2],
            }
        ],
        "two_timelines": [
            timeline("first", "video", {"frame": 0}, [0, 2]),
            timeline("second", "video", {"frame": 0}, [0, 2]),
        ],
    }
    return copy.deepcopy(shapes[shape])


def test_v2_output_matrix_structural_shape_vs_resolved_prefix_eligibility(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Columns: output omitted, size only, lead_in drop, lead_in keep, size+keep.
    # Rows prove prefix geometry, omission, size, modality and cardinality.
    # Schema success describes a possible prefix shape only; normalization
    # re-derives eligibility from resolved placement and duration.
    outputs = {
        "omitted": None,
        "size_only": {"size": [1024, 576]},
        "lead_drop": {"lead_in": "drop"},
        "lead_keep": {"lead_in": "keep"},
        "size_lead_keep": {"size": [1024, 576], "lead_in": "keep"},
    }
    expected = {
        "no_timeline": [(True, True), (True, True), (False, False), (False, False), (False, False)],
        "prefix_video": [(True, True)] * 5,
        "full_span_video": [(True, True), (True, True), (True, False), (True, False), (True, False)],
        "shifted_video": [(True, True), (True, True), (True, False), (True, False), (True, False)],
        "timeline_image": [(True, True), (True, True), (False, False), (False, False), (False, False)],
        "timeline_audio": [(True, True), (True, True), (False, False), (False, False), (False, False)],
        "two_timelines": [(True, True), (True, True), (False, False), (False, False), (False, False)],
    }
    assert len(expected) == 7 and len(outputs) == 5
    schema = json.loads((PACK / "schemas/request.v2.json").read_text())

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("matrix admission attempted media or provider work")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    structure_only_failures = []
    for shape, cells in expected.items():
        for (output_name, output), (schema_pass, normalize_pass) in zip(outputs.items(), cells):
            raw = {
                "version": 2,
                "prompt": "Matrix probe.",
                "duration": 5,
                "media": _matrix_media(shape),
                "settings": {},
            }
            if output is not None:
                raw["output"] = copy.deepcopy(output)
            if schema_pass:
                jsonschema.validate(raw, schema)
            else:
                with pytest.raises(jsonschema.ValidationError):
                    jsonschema.validate(raw, schema)
            if normalize_pass:
                normalized = normalize_request(copy.deepcopy(raw))
                if output_name in ("lead_keep", "size_lead_keep"):
                    assert normalized.value["output"] == {"lead_in": "keep"}
                elif output_name == "lead_drop":
                    assert "lead_in" not in normalized.value.get("output", {})
            else:
                with pytest.raises(H3RequestError, match="only for a continuation"):
                    normalize_request(copy.deepcopy(raw))
            if schema_pass and not normalize_pass:
                structure_only_failures.append((shape, output_name))
    assert structure_only_failures == [
        ("full_span_video", "lead_drop"),
        ("full_span_video", "lead_keep"),
        ("full_span_video", "size_lead_keep"),
        ("shifted_video", "lead_drop"),
        ("shifted_video", "lead_keep"),
        ("shifted_video", "size_lead_keep"),
    ]
    assert len(structure_only_failures) == 6


@pytest.mark.parametrize("flag", (True, False))
def test_both_retired_flags_are_refused_by_schema_and_normalizer(flag: bool) -> None:
    from astrid.packs.h3_av.shared.request_v2 import read_prepared_request

    schema = json.loads((PACK / "schemas/request.v2.json").read_text())
    base = {
        "version": 2,
        "prompt": "Retired flags.",
        "duration": 5,
        "settings": {},
        "media": _matrix_media("prefix_video"),
    }
    flagged = copy.deepcopy(base)
    flagged["continuation"] = flag
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(flagged, schema)
    with pytest.raises(H3RequestError, match=r"unsupported field\(s\): continuation"):
        normalize_request(copy.deepcopy(flagged))

    prepared = normalize_request(copy.deepcopy(base))
    stale = copy.deepcopy(prepared.value)
    stale["continuation"] = flag
    with pytest.raises(H3RequestError, match=r"unsupported field\(s\): continuation"):
        read_prepared_request(stale, prepared.digest)

    clipped = copy.deepcopy(base)
    clipped["output"] = {"clip_lead_in": flag}
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(clipped, schema)
    with pytest.raises(H3RequestError, match=r"unsupported field\(s\): clip_lead_in.*astrid media trim"):
        normalize_request(copy.deepcopy(clipped))


def test_empty_output_omission_and_prefix_generate_edit_stay_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = json.loads((PACK / "schemas/request.v2.json").read_text())

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("admission attempted media or provider work")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    prefix_empty = {
        "version": 2,
        "prompt": "Empty output.",
        "duration": 5,
        "settings": {},
        "media": _matrix_media("prefix_video"),
        "output": {},
    }
    jsonschema.validate(prefix_empty, schema)
    normalize_request(copy.deepcopy(prefix_empty))

    plain_empty = copy.deepcopy(prefix_empty)
    plain_empty["media"] = _matrix_media("no_timeline")
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(plain_empty, schema)
    with pytest.raises(H3RequestError, match="generation output must declare size"):
        normalize_request(copy.deepcopy(plain_empty))

    edited_prefix = copy.deepcopy(prefix_empty)
    del edited_prefix["output"]
    edited_prefix["media"][0]["edit"] = [{"stream": "video", "during": [0, 1]}]
    jsonschema.validate(edited_prefix, schema)
    with pytest.raises(H3RequestError, match="overlaps the continuation prefix"):
        normalize_request(copy.deepcopy(edited_prefix))


def test_deferred_inspection_then_resolved_media_recheck_before_job_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from astrid.packs.h3_av.shared.prepare import PreparationError, _resolved_job
    from astrid.packs.h3_av.shared.request import H3Request

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("resolved recheck attempted media or provider work")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    deferred = {
        "version": 2,
        "prompt": "Deferred inspection.",
        "duration": 5,
        "settings": {},
        "media": [{"id": "src", "asset": "src.bin", "role": "timeline", "at": {"frame": 0}}],
        "output": {"lead_in": "keep"},
    }
    schema = json.loads((PACK / "schemas/request.v2.json").read_text())
    jsonschema.validate(deferred, schema)
    admitted = normalize_request(copy.deepcopy(deferred))
    assert admitted.value["media"][0].get("inspection") == "deferred"
    assert admitted.value["output"] == {"lead_in": "keep"}
    inspected_video = normalize_request(
        copy.deepcopy(deferred), asset_modalities={"src.bin": "video"}
    )
    assert inspected_video.digest == admitted.digest
    with pytest.raises(H3RequestError, match="only for a continuation"):
        normalize_request(copy.deepcopy(deferred), asset_modalities={"src.bin": "image"})

    def resolved_request(mutation: dict) -> H3Request:
        value = copy.deepcopy(admitted.value)
        value["media"][0].update(mutation)
        return H3Request(value=value, digest=admitted.digest)

    for mutation in (
        {"modality": "image"},
        {"modality": "video", "resolved_range": [0, 120]},
        {"modality": "audio", "resolved_range": [0, 240000]},
    ):
        with pytest.raises(PreparationError, match="only for a continuation"):
            _resolved_job(resolved_request(mutation), resolved_request(mutation), [], {}, None)
    try:
        _resolved_job(
            resolved_request({"modality": "video", "resolved_range": [0, 48]}),
            resolved_request({"modality": "video", "resolved_range": [0, 48]}),
            [],
            {},
            None,
        )
    except PreparationError as error:
        assert "only for a continuation" not in str(error)


def test_canonical_view_preserves_v2_prompt_bytes_and_digest() -> None:
    raw = copy.deepcopy(CASES[0]["v2"])
    raw["prompt"] = " \tA café scene.  \n"
    request = normalize_request(raw)
    digest = request.digest
    assert request.canonical.prompt.encode("utf-8") == raw["prompt"].encode("utf-8")
    trimmed = copy.deepcopy(raw)
    trimmed["prompt"] = raw["prompt"].strip()
    assert request.digest != normalize_request(trimmed).digest
    assert request.digest == digest
    assert request.digest != normalize_request(CASES[0]["v2"]).digest


def test_v2_edit_uses_native_model_and_keeps_sampling_defaults_and_explicit_settings() -> None:
    raw = copy.deepcopy(CASES[1]["v2"])
    raw["settings"] = {}
    legacy = normalize_request(raw).canonical
    native = normalize_request(CASES[1]["v2"]).canonical
    assert legacy.settings["model"] == native.settings["model"]
    assert legacy.settings["model"] == "minimax_h3_ref2va_pruned_int8_convrot.safetensors"
    assert legacy.settings["steps"] == 8
    assert legacy.settings["seed"] == 123456789
    assert legacy == native
    raw["settings"] = {"model": native.settings["model"], "steps": 12, "seed": 42}
    customized = normalize_request(raw).canonical
    assert customized.settings["model"] == native.settings["model"]
    assert customized.settings["steps"] == 12
    assert customized.settings["seed"] == 42
    assert customized != native


def test_typed_input_rejects_more_than_one_source_with_a_coded_error() -> None:
    spec = replace(
        _edit(Operation("regenerate", (0, 1))),
        source=(Source("a.mp4", (0, 4)), Source("b.mp4", (0, 4))),
    )
    with pytest.raises(H3SpecError) as error:
        normalize_spec(spec)
    _assert_g21(error.value, "source_count")


def test_legacy_v2_more_than_one_source_fails_canonical_import() -> None:
    raw = copy.deepcopy(CASES[1]["v2"])
    source = copy.deepcopy(raw["media"][0])
    source.update(id="second-source", at={"frame": 1}, edit=[])
    raw["media"].append(source)
    with pytest.raises(H3SpecError) as error:
        _ = normalize_request(raw).canonical
    _assert_g21(error.value, "source_count")


@pytest.mark.parametrize(
    ("operation", "code"),
    [
        (Operation("inpaint_future", (0, 1)), "unsupported_op"),
        (Operation("regenerate", (0, 1), region="missing"), "dangling_region"),
        (Operation("regenerate", (0, 1), refs=("missing",)), "dangling_reference"),
        (Operation("regenerate", (0, 1), stream="depth"), "unsupported_op"),
    ],
)
def test_unknown_operations_and_dangling_names_fail_closed(operation: Operation, code: str) -> None:
    with pytest.raises(H3SpecError) as error:
        normalize_spec(_edit(operation))
    _assert_g21(error.value, code)


def test_legacy_v2_dangling_guides_have_the_g21_error_fields() -> None:
    raw = copy.deepcopy(CASES[1]["v2"])
    raw["media"][0]["edit"][0]["guides"] = ["missing"]
    with pytest.raises(H3RequestError) as error:
        normalize_request(raw)
    _assert_g21(error.value)
    assert "dangling" in str(error.value)


def test_v2_import_rejects_overlapping_edit_and_preservation() -> None:
    raw = copy.deepcopy(CASES[1]["v2"])
    edits = raw["media"][0]["edit"]
    preserve = copy.deepcopy(edits[0])
    preserve["action"] = "preserve"
    preserve.pop("guides", None)
    edits.append(preserve)
    with pytest.raises(H3SpecError) as error:
        _ = normalize_request(raw).canonical
    _assert_g21(error.value, "conflicting_permissions")


def test_mask_file_v2_and_typed_spec_are_equivalent() -> None:
    v2 = copy.deepcopy(CASES[1]["v2"])
    v2["media"][0]["edit"][0]["mask"] = {"asset": "area.png"}
    typed = replace(
        _typed_case(CASES[1]["name"]), regions=(Region("subject", mask_asset="area.png"),)
    )
    assert (
        normalize_request(v2).canonical == normalize_spec(typed)
    )


@pytest.mark.parametrize("operation", ("generate", "preserve"))
def test_unrepresentable_reference_conditioning_is_not_silently_dropped(operation: str) -> None:
    refs = (Reference("first", "first.png"), Reference("second", "second.png"))
    if operation == "generate":
        spec = H3Spec(
            "Guidance.",
            4,
            refs=refs,
            ops=(Operation(operation, (0, 4), refs=("second",), stream="av"),),
        )
    else:
        spec = replace(_edit(Operation(operation, (0, 1), refs=("first",))), refs=refs)
    with pytest.raises(H3SpecError) as error:
        normalize_spec(spec)
    _assert_g21(error.value, "unsupported_reference")


@pytest.mark.parametrize(
    "regions",
    [
        (Region("edit", box=(0, 0, 10, 10)), Region("keep", box=(0, 0, 10, 10))),
        (Region("edit", box=(0, 0, 10, 10)), Region("keep", box=(9, 9, 10, 10))),
        (Region("edit", mask_asset="edit.png"), Region("keep", mask_asset="keep.png")),
        (Region("edit", mask_asset="edit.png"), Region("keep", box=(100, 100, 10, 10))),
    ],
    ids=("same-box", "overlapping-boxes", "ambiguous-files", "ambiguous-file-and-box"),
)
def test_explicit_preservation_conflicts_fail_without_inspecting_mask_pixels(
    regions: tuple[Region, ...],
) -> None:
    with pytest.raises(H3SpecError) as error:
        normalize_spec(
            _edit(
                Operation("regenerate", (0, 2), "edit"),
                Operation("preserve", (1, 3), "keep"),
                regions=regions,
            )
        )
    _assert_g21(error.value, "conflicting_permissions")


def test_full_frame_preservation_conflicts_with_regional_edit() -> None:
    with pytest.raises(H3SpecError) as error:
        normalize_spec(
            _edit(
                Operation("regenerate", (0, 1), "edit"),
                Operation("preserve", (0, 1)),
                regions=(Region("edit", box=(0, 0, 10, 10)),),
            )
        )
    _assert_g21(error.value, "conflicting_permissions")


@pytest.mark.parametrize(
    ("edit", "preserve", "regions"),
    [
        (
            Operation("regenerate", (0, 1), "edit"),
            Operation("preserve", (0, 1), "keep"),
            (Region("edit", box=(0, 0, 10, 10)), Region("keep", box=(10, 0, 10, 10))),
        ),
        (Operation("regenerate", (0, 1)), Operation("preserve", (1, 2)), ()),
        (Operation("regenerate", (0, 1)), Operation("preserve", (0, 1), stream="audio"), ()),
        (
            Operation("regenerate", (0, 1), "edit"),
            Operation("preserve", (1, 2), "keep"),
            (Region("edit", mask_asset="edit.png"), Region("keep", mask_asset="keep.png")),
        ),
    ],
    ids=("touching-boxes", "half-open-time", "independent-streams", "files-at-disjoint-times"),
)
def test_disjoint_permissions_are_allowed(
    edit: Operation, preserve: Operation, regions: tuple[Region, ...]
) -> None:
    spec = normalize_spec(_edit(edit, preserve, regions=regions))
    assert [op.op for op in spec.ops] == ["regenerate", "preserve"]
    assert len(spec.sampling_passes()) == 1


def test_two_overlapping_edits_keep_order_and_read_preceding_verified_output() -> None:
    spec = normalize_spec(
        _edit(
            Operation("regenerate", (0, 2), "first"),
            Operation("regenerate", (1, 3), "second"),
            regions=(Region("first", box=(0, 0, 10, 10)), Region("second", box=(5, 5, 10, 10))),
        )
    )
    passes = spec.sampling_passes()
    assert [item.operation for item in passes] == list(spec.ops)
    assert [item.reads for item in passes] == ["source", "previous_verified_output"]
    assert [item.operation.during for item in passes] == [(0, 2), (1, 3)]
    assert [spec.regions[index].box for index in range(2)] == [(0, 0, 10, 10), (5, 5, 10, 10)]


def test_preserve_is_original_source_constraint_without_a_sampling_pass() -> None:
    spec = normalize_spec(
        _edit(
            Operation("preserve", (0, 4), "original"),
            Operation("regenerate", (0, 2), "editable"),
            Operation("regenerate", (1, 3), "editable"),
            regions=(
                Region("original", box=(0, 0, 10, 10)),
                Region("editable", box=(20, 0, 10, 10)),
            ),
        )
    )
    preservation = spec.ops[0]
    passes = spec.sampling_passes()
    assert len(passes) == 2
    assert all(item.operation.op == "regenerate" for item in passes)
    assert all(item.preserves == (preservation,) for item in passes)
    assert all(item.preserve_reads == "original_source" for item in passes)
    assert [item.reads for item in passes] == ["source", "previous_verified_output"]
    assert normalize_spec(_edit(Operation("preserve", (0, 4)))).sampling_passes() == ()


def test_static_mask_file_is_represented_without_opening_the_asset() -> None:
    spec = normalize_spec(
        _edit(
            Operation("regenerate", (0, 1), "subject"),
            regions=(Region("subject", mask_asset="missing-mask.png"),),
        )
    )
    assert spec.regions == (Region("region-1", mask_asset="missing-mask.png"),)


def test_inspected_video_mask_is_not_a_static_region() -> None:
    spec = _edit(
        Operation("regenerate", (0, 1), "subject"),
        regions=(Region("subject", mask_asset="animated-mask"),),
    )
    with pytest.raises(H3SpecError) as error:
        normalize_spec(spec, asset_modalities={"animated-mask": "video"})
    _assert_g21(error.value, "unsupported_region")


@pytest.mark.parametrize(
    "mask",
    [
        {"rectangle": [0, 0, 10, 10], "track": {"kind": "future-frame"}},
        {"polygon": [[0, 0], [10, 0], [10, 10]]},
    ],
    ids=("tracked", "polygon"),
)
def test_legacy_regions_outside_static_subset_fail_explicitly(mask: dict) -> None:
    raw = copy.deepcopy(CASES[1]["v2"])
    raw["media"][0]["edit"][0]["mask"] = mask
    with pytest.raises(H3SpecError) as error:
        _ = normalize_request(raw).canonical
    _assert_g21(error.value, "unsupported_region")


def test_nonzero_source_placement_requires_unsupported_timeline_semantics() -> None:
    raw = copy.deepcopy(CASES[1]["v2"])
    raw["media"][0]["at"] = {"frame": 1}
    with pytest.raises(H3SpecError) as error:
        _ = normalize_request(raw).canonical
    _assert_g21(error.value, "unsupported_source")


@pytest.mark.parametrize(
    "spec",
    [
        H3Spec(
            "Future-frame edits.",
            5,
            Source("source.mp4", (0, 2)),
            ops=(Operation("regenerate", (2, 3)),),
        ),
        H3Spec(
            "Multiple sampling windows.",
            5,
            Source("source.mp4", (0, 2)),
            ops=(Operation("regenerate", (0, 1)), Operation("extend", (2, 5), stream="av")),
        ),
        H3Spec(
            "Source-free regional edit.",
            4,
            regions=(Region("box", box=(0, 0, 10, 10)),),
            ops=(Operation("regenerate", (0, 1), "box"),),
        ),
        _edit(Operation("regenerate", (0, 1), stream="audio")),
    ],
    ids=(
        "future-source-region",
        "regenerate-and-extend",
        "source-free-regenerate",
        "audio-regenerate",
    ),
)
def test_unimplemented_sampling_combinations_fail_closed(spec: H3Spec) -> None:
    with pytest.raises(H3SpecError) as error:
        normalize_spec(spec)
    _assert_g21(error.value)


@pytest.mark.parametrize(
    "spec",
    [
        replace(_edit(), refs=(Reference("", "look.png"),)),
        replace(_edit(), refs=(Reference(None, "look.png"),)),
        replace(_edit(), regions=(Region([], box=(0, 0, 10, 10)),)),
        replace(_edit(), ops=(Operation("regenerate", (0, 1), region=[]),)),
        replace(_edit(), ops=(Operation("regenerate", (0, 1), refs=(None,)),)),
    ],
    ids=(
        "blank-ref",
        "nonstring-ref",
        "unhashable-region",
        "unhashable-region-use",
        "nonstring-ref-use",
    ),
)
def test_malformed_typed_names_have_coded_errors(spec: H3Spec) -> None:
    with pytest.raises(H3SpecError) as error:
        normalize_spec(spec)
    _assert_g21(error.value)


@pytest.mark.parametrize(
    "name", ("source_free_generate", "source_backed_regenerate", "source_backed_extend")
)
def test_normalization_and_planning_do_no_media_or_provider_work_and_keep_capabilities_unavailable(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("CPU canonical normalization attempted media or provider work")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    monkeypatch.setattr(urllib.request, "urlopen", forbidden)
    monkeypatch.setattr(Path, "read_bytes", forbidden)
    spec = normalize_spec(_typed_case(name))
    passes = spec.sampling_passes()
    assert len(passes) == 1
    assert passes[0].reads == ("none" if spec.source is None else "source")
    assert set(spec.capabilities) == {"generate", "extend", "regenerate", "preserve"}
    assert all(capability["available"] is False for capability in spec.capabilities.values())
    assert all("GPU proof" in capability["reason"] for capability in spec.capabilities.values())
    changed = spec.capabilities
    changed["generate"]["available"] = True
    assert spec.capabilities["generate"]["available"] is False


def test_sampling_request_retains_v2_controls_and_rebinds_only_verified_source_window():
    from astrid.packs.h3_av.shared.spec import canonical_spec, sampling_request_document

    request = normalize_request({
        "version": 2, "duration": 2, "prompt": "Two bounded edits.",
        "media": [{"id": "clip", "asset": "source.mp4", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [4, 6], "edit": [
                       {"stream": "video", "during": [0.5, 1], "mask": {"rectangle": [0, 0, 256, 288]},
                        "seed": 17, "strength": 0.4},
                       {"stream": "video", "during": [0, 0.5], "mask": {"full_frame": True}, "action": "preserve"},
                       {"stream": "video", "during": [1, 2], "mask": {"rectangle": [512, 288, 256, 288]},
                        "seed": 23, "strength": 0.8},
                   ]}],
    })
    digest = request.digest
    first = canonical_spec(normalize_request(sampling_request_document(request, 0)))
    second = canonical_spec(normalize_request(sampling_request_document(request, 1, previous_verified_output=True)))
    assert first.source == Source("source.mp4", (4.0, 6.0))
    assert second.source == Source("source.mp4", (0.0, 2.0))
    assert [(spec.sampling_passes()[0].operation.seed, spec.sampling_passes()[0].operation.strength)
            for spec in (first, second)] == [(17, 0.4), (23, 0.8)]
    assert first.sampling_passes()[0].preserves == second.sampling_passes()[0].preserves
    assert len(first.sampling_passes()[0].preserves) == 1
    assert len(first.sampling_passes()) == len(second.sampling_passes()) == 1
    assert request.digest == digest


def test_reference_occurrences_preserve_trims_and_uses() -> None:
    from astrid.packs.h3_av.shared.spec import canonical_spec, sampling_request_document

    raw = {"version": 2, "prompt": "Replace a line", "duration": 4, "media": [
        {"id": "clip", "asset": "scene", "role": "timeline", "modality": "video",
         "at": {"frame": 0}, "range": [0, 4], "edit": [
             {"stream": "audio", "during": [0, 2], "guides": ["replacement"]}]},
        {"id": "replacement", "asset": "voice", "role": "reference", "modality": "audio", "range": [0, 2]},
        {"id": "speaker", "asset": "voice", "role": "reference", "modality": "audio", "range": [2, 4]},
        {"id": "performance", "asset": "movie", "role": "reference", "modality": "video", "audio": False, "range": [0, 2]},
    ]}
    request = normalize_request(raw)
    rows = request.value["media"]
    assert [r["occurrence_id"] for r in rows] == [f"occurrence-{i}" for i in range(1, 5)]
    assert [rows[1]["use"], rows[2]["use"]] == ["replacement", "conditioning"]
    assert rows[1]["range"] != rows[2]["range"]
    assert rows[3]["audio"] is False
    assert "model_tags" not in request.value and all("model_tag" not in row for row in rows)
    spec = canonical_spec(request)
    assert [(r.modality, r.range, r.use, r.audio) for r in spec.refs] == [
        ("audio", (0, 2), "replacement", None), ("audio", (2, 4), "conditioning", None),
        ("video", (0, 2), None, False)]
    rebuilt = normalize_request(sampling_request_document(request, 0))
    assert [(r.get("range"), r.get("use"), r.get("audio")) for r in rebuilt.value["media"][1:]] == [
        (r.get("range"), r.get("use"), r.get("audio")) for r in rows[1:]]


def test_pre_sr1_sealed_request_verifies_original_bytes() -> None:
    from astrid.packs.h3_av.shared.request_v2 import verify_historical_request
    fixture = json.loads((Path(__file__).parent / "fixtures/pre_sr1_sealed.json").read_text())
    assert verify_historical_request(fixture["request"], fixture["request_digest"]) == fixture["request_digest"]
    assert fixture["request"]["media"][0]["model_tag"] == "<Audio 1>"
    fixture["request"]["prompt"] = "tampered"
    with pytest.raises(H3RequestError, match="digest"):
        verify_historical_request(fixture["request"], fixture["request_digest"])


def test_identity_ignores_inspection_but_keeps_authored_intent() -> None:
    raw = {"version": 2, "prompt": "A speaker", "duration": 2,
           "media": [{"asset": "voice", "role": "reference"}]}
    assert normalize_request(raw).digest == normalize_request(raw, asset_modalities={"voice": "audio"}).digest
    changed = copy.deepcopy(raw)
    changed["media"][0]["modality"] = "audio"
    assert normalize_request(raw).digest != normalize_request(changed).digest


def test_old_inflight_request_requires_rebuild(tmp_path: Path) -> None:
    from astrid.packs.h3_av.shared.stages import STATE_NAME, load_build_state
    fixture = json.loads((Path(__file__).parent / "fixtures/pre_sr1_sealed.json").read_text())
    raw = {"version": 2, "prompt": "A speaker", "duration": 2,
           "media": [{"id": "voice", "asset": "voice.wav", "role": "reference", "modality": "audio"}]}
    (tmp_path / STATE_NAME).write_text(json.dumps({"request": raw, "request_digest": fixture["request_digest"]}))
    with pytest.raises(ValueError, match="rebuild this request"):
        load_build_state(tmp_path)


def test_pre_sr1_settled_receipt_returns_existing_result(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace

    from astrid.sdk.invocation import _resume_receipt_invocation
    from astrid.sdk.recovery import AdmissionReceipt
    from astrid.sdk.results import _reconstruct_generation_result
    from astrid.packs.h3_av.shared.request_v2 import verify_historical_request
    import astrid.packs.h3_av.shared.request as request_module

    sealed = json.loads((Path(__file__).parent / "fixtures/pre_sr1_sealed.json").read_text())
    # Verify the exact stored pre-break format before attempting result readback.
    assert verify_historical_request(sealed["request"], sealed["request_digest"]) == sealed["request_digest"]
    saved_result = {"seed_used": 42, "model_actual": "old-h3", "manifest": {"request_digest": sealed["request_digest"], "outputs": []}}
    task = {"task_id": "old-task", "run_id": "old-run", "state": "succeeded",
            "capability_id": "h3", "result": {"payload": {"generation_result": saved_result}, "outputs": []}}
    reads = []
    def show(task_id):
        reads.append(task_id)
        return SimpleNamespace(ok=True, data=task)
    client = SimpleNamespace(handshake=lambda *_: {"realm_id": "test-realm"},
                             tasks=SimpleNamespace(show=show))
    path = tmp_path / "old-receipt.json"
    admission = {"capability_id": "h3", "idempotency_key": "old-key", "sealed_request": sealed}
    metadata = {"capability_id": "h3", "capability_type": "executor", "native_kind": "executor"}
    with AdmissionReceipt(path, request=sealed, client=client, resume=False) as receipt:
        receipt.freeze(admission, metadata=metadata)
        receipt.locate(task)
    # Resuming a settled task must use the stored result rather than rebuild it.
    monkeypatch.setattr(request_module, "normalize_request", lambda *_a, **_k: pytest.fail("renormalized settled request"))
    with AdmissionReceipt(path, request=sealed, client=client, resume=True) as receipt:
        observed = _resume_receipt_invocation(receipt, client=client, wait=False,
                                             timeout_seconds=1, poll_seconds=0.001)
    result = _reconstruct_generation_result(observed)
    assert reads == ["old-task"]
    assert result.seed_used == 42 and result.model_actual == "old-h3"
    assert result.manifest == saved_result["manifest"]


def test_rectangle_authored_canvas_survives_request_and_typed_round_trip():
    document = copy.deepcopy(next(case["v2"] for case in CASES if case["name"] == "source_backed_regenerate"))
    edit = next(item for item in document["media"] if item.get("edit"))["edit"][0]
    edit["mask"]["canvas"] = [640, 360]
    request = normalize_request(document)
    assert request.canonical.regions[0].canvas == (640, 360)
    assert normalize_spec(request.canonical).regions[0].canvas == (640, 360)


@pytest.mark.parametrize("canvas", [42, (0, 10), (10, True), (10, 1.5)])
def test_typed_rectangle_rejects_invalid_canvas(canvas):
    with pytest.raises(H3RequestError):
        normalize_spec(_edit(Operation("regenerate", (0, 1), region="r"),
                             regions=(Region("r", box=(0, 0, 1, 1), canvas=canvas),)))


def test_multi_pass_planner_preserves_requested_canvas(tmp_path):
    import json
    from astrid.packs.h3_av.shared.planner import plan_request
    from tests.packs.h3_av.test_moving_masks import _fixtures

    source, _ = _fixtures(tmp_path)
    import subprocess
    resized = tmp_path / "resized.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
                    "-vf", "scale=512:288", "-c:v", "ffv1", "-c:a", "copy", str(resized)],
                   check=True, capture_output=True)
    source = resized
    request = normalize_request({"version": 2, "prompt": "Two edits", "duration": 1,
        "output": {"size": [512, 288]},
        "media": [{"asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 1], "edit": [
                       {"stream": "video", "during": [0, 1], "mask": {"rectangle": [0, 0, 256, 144]}},
                       {"stream": "video", "during": [0, 1], "mask": {"rectangle": [512, 288, 256, 144]}}]}]})
    plan = plan_request(request, asset_map={"source": str(source)}, out_dir=tmp_path / "plan")
    assert plan["pass_count"] == 1
    # Owner ruling 21 Nov: 3badab4d6, 461c4d91f, Plan 64 R1.1.
    assert request.value["canvas"] == {"width": 512, "height": 288}
    assert plan["compilation"]["status"] == "compiled"
    assert plan["compilation"]["size"] == {"width": 512, "height": 288}
    from vibecomfy.cli_loader import load_workflow_any
    manifest = json.loads(Path(plan["compilation"]["manifest_path"]).read_text())
    workflow = load_workflow_any(manifest["workflow"]["workflow.py"]["path"])
    graph = workflow.compile("api", run_inputs=plan["compilation"]["workflow_inputs"])
    assert sum(node["class_type"] == "SamplerCustomAdvanced" for node in graph.values()) == 1
    for index in (1, 2):
        child = json.loads((tmp_path / "plan" / "passes" / f"{index:02d}" / "preparation.json").read_text())
        assert child["request"]["canvas"] == {"width": 512, "height": 288}
        assert child["runtime_submission"] == "blocked_inspection_only"


def test_multi_pass_root_preparation_rejects_composition_and_verification(tmp_path):
    import json
    import subprocess
    from pathlib import Path
    from astrid.packs.h3_av.shared.planner import plan_request
    from tests.packs.h3_av.test_moving_masks import _fixtures

    source, generated = _fixtures(tmp_path)
    resized = tmp_path / "resized.mkv"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-i", str(source),
                    "-vf", "scale=512:288", "-c:v", "ffv1", "-c:a", "copy", str(resized)],
                   check=True, capture_output=True)
    request = normalize_request({"version": 2, "prompt": "Two edits", "duration": 1,
        "output": {"size": [512, 288]},
        "media": [{"asset": "source", "role": "timeline", "modality": "video",
                   "at": {"frame": 0}, "range": [0, 1], "edit": [
                       {"stream": "video", "during": [0, 1], "mask": {"rectangle": [32, 32, 64, 64]}},
                       {"stream": "video", "during": [0, 1], "mask": {"rectangle": [160, 32, 64, 64]}}]}]})
    plan = plan_request(request, asset_map={"source": str(resized)}, out_dir=tmp_path / "plan")
    # Owner ruling 21 Nov: 3badab4d6, 461c4d91f, Plan 64 R1.1.
    assert request.value["canvas"] == {"width": 512, "height": 288}
    assert plan["compilation"]["status"] == "compiled"
    assert plan["compilation"]["size"] == {"width": 512, "height": 288}
    for index in (1, 2):
        handoff = json.loads((tmp_path / "plan" / "passes" / f"{index:02d}" / "preparation.json").read_text())
        assert handoff["request"]["canvas"] == {"width": 512, "height": 288}
        assert handoff["runtime_submission"] == "blocked_inspection_only"
