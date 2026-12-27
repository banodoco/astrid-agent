"""HIST-1: sealed historical verification cannot feed execution.

The isolated verifier returns only a digest string. Every executable route
(public admission, canonical generation, and the three prepared-request
callers) still refuses the retired ``continuation`` flag for both values.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared.compile import CompilationError, _resolved_request
from astrid.packs.h3_av.shared.prepare import validate_resolved_job
from astrid.packs.h3_av.shared.request import H3Request, H3RequestError, normalize_request
from astrid.packs.h3_av.shared.request_v2 import (
    json_times,
    read_prepared_request,
    verify_historical_request,
)
from astrid.packs.h3_av.shared.spec import canonical_spec
from astrid.packs.h3_av.shared.stages import STATE_NAME, load_build_state, stable_digest

FIXTURE = Path(__file__).parent / "fixtures/pre_sr1_sealed.json"


def _sealed() -> tuple[dict, str]:
    sealed = json.loads(FIXTURE.read_text())
    return sealed["request"], sealed["request_digest"]


def _flagged(flag: bool) -> tuple[dict, str]:
    raw, digest = _sealed()
    raw = copy.deepcopy(raw)
    raw["continuation"] = flag
    return raw, digest


def test_historical_verifier_returns_only_a_digest() -> None:
    raw, digest = _sealed()
    before = copy.deepcopy(raw)
    result = verify_historical_request(raw, digest)
    assert type(result) is str
    assert result == digest
    assert not isinstance(result, H3Request)
    assert not hasattr(result, "value")
    # Input is unchanged: model tag and retired flag remain as saved.
    assert raw == before
    assert raw["media"][0]["model_tag"] == "<Audio 1>"
    assert raw["continuation"] is False


@pytest.mark.parametrize("tamper", ["prompt", "seed", "flag_flip", "flag_removed"])
def test_historical_verifier_refuses_tampering(tamper: str) -> None:
    raw, digest = _sealed()
    raw = copy.deepcopy(raw)
    if tamper == "prompt":
        raw["prompt"] = "tampered"
    elif tamper == "seed":
        raw["settings"]["seed"] = 42
    elif tamper == "flag_flip":
        raw["continuation"] = True
    else:
        del raw["continuation"]
    with pytest.raises(H3RequestError, match="digest"):
        verify_historical_request(raw, digest)


def test_historical_verifier_refuses_model_tag_tampering() -> None:
    raw, digest = _sealed()
    raw = copy.deepcopy(raw)
    raw["media"][0]["model_tag"] = "<Audio 2>"
    with pytest.raises(H3RequestError, match="model tag"):
        verify_historical_request(raw, digest)


def test_historical_verifier_rejects_non_historical_shapes() -> None:
    raw, digest = _sealed()
    clean = normalize_request({
        "version": 2, "prompt": "A speaker", "duration": 2,
        "media": [{"id": "voice", "asset": "voice.wav", "role": "reference", "modality": "audio"}],
    })
    with pytest.raises(H3RequestError, match="sealed historical"):
        verify_historical_request(json.loads(json.dumps(json_times(clean.value))), clean.digest)
    with pytest.raises(H3RequestError, match="digest"):
        verify_historical_request(copy.deepcopy(raw), "not-a-digest")
    with pytest.raises(H3RequestError, match="digest"):
        verify_historical_request(copy.deepcopy(raw), "0" * 64)


@pytest.mark.parametrize("flag", [False, True])
def test_executable_routes_refuse_both_retired_flag_values(
    flag: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw, digest = _flagged(flag)

    # Public admission.
    with pytest.raises(H3RequestError, match="continuation"):
        normalize_request(copy.deepcopy(raw))
    # Canonical generation admits through normalize_request first.
    with pytest.raises(H3RequestError, match="continuation"):
        canonical_spec(normalize_request(copy.deepcopy(raw)))
    # Prepared generation (the shared executable reader).
    with pytest.raises(H3RequestError, match="continuation"):
        read_prepared_request(copy.deepcopy(raw), digest, require_normalized_v2=True)
    # Compile caller: prepare.py:1016's sibling in compile.py:54.
    preparation = {
        "kind": "h3_av_preparation", "status": "prepared",
        "runtime_submission": "eligible",
        "request": copy.deepcopy(raw), "request_digest": digest,
    }
    with pytest.raises(CompilationError, match="continuation"):
        _resolved_request(preparation)
    # Prepare caller: validate_resolved_job reaches its read_prepared_request
    # call; only the unrelated provider-snapshot check is stubbed.
    monkeypatch.setattr(
        "astrid.packs.h3_av.shared.contributions.snapshot_from_job",
        lambda job: None,
    )
    envelope = {
        "job": {"canvas": {}, "placed": [], "grants": [], "conditioning": [],
                "prompt": "x", "model": {}, "sampling": {}},
        "occurrence_bindings": [], "measurements": {},
        "intent": copy.deepcopy(raw), "intent_digest": digest,
    }
    with pytest.raises(H3RequestError, match="continuation"):
        validate_resolved_job({**envelope, "job_digest": stable_digest(envelope)})
    # Stages caller: load_build_state restores preparation["request"] through
    # read_prepared_request; resolved-job envelope checks are prepare's own
    # test surface, so only that sibling validation is stubbed here.
    monkeypatch.setattr(
        "astrid.packs.h3_av.shared.prepare.validate_resolved_job",
        lambda preparation: None,
    )
    authored = {
        "version": 2, "prompt": "A speaker", "duration": 2,
        "media": [{"id": "voice", "asset": "voice.wav", "role": "reference", "modality": "audio"}],
    }
    clean = normalize_request(authored)
    clean_value = json.loads(json.dumps(json_times(clean.value)))
    state = {
        "request": authored, "request_digest": clean.digest,
        "preparation": {
            "request": copy.deepcopy(raw), "request_digest": digest,
            "intent": clean_value, "intent_digest": clean.digest,
        },
    }
    (tmp_path / STATE_NAME).write_text(json.dumps(state))
    with pytest.raises(H3RequestError, match="continuation"):
        load_build_state(tmp_path)
