"""SP-0a (Move D): one execution receipt contract behind both transports.

The rented machine path (:mod:`astrid.core.execution.machine_host`, RunPod) and
the local job path (:mod:`astrid.packs.vibecomfy.local_job`) keep separate
implementations, but they settle against one shared receipt, content-digest and
lifecycle-outcome contract. These tests pin that contract from both sides, so a
breaking schema change fails both transports or neither.
"""
from __future__ import annotations

import copy
import hashlib
from pathlib import Path

import pytest

from astrid.core.execution import machine_host
from astrid.packs.vibecomfy import local_job
from astrid.sdk.execution_receipt import (
    EXECUTION_LIFECYCLE_OUTCOMES,
    EXECUTION_RECEIPT_SCHEMA,
    EXECUTION_TRANSPORTS,
    LOCAL_TRANSPORT,
    NOT_FETCHED,
    RENTED_TRANSPORT,
    SETTLED,
    ExecutionOutputDigest,
    ExecutionReceipt,
    ExecutionReceiptError,
    content_digest,
    execution_request_digest,
    normalize_execution_receipt,
)

REQUEST = {
    "schema_version": 1,
    "workflow": {"id": "test.contract", "contract_digest": "sha256:workflow", "required_bindings": []},
    "inputs": [],
    "target": {"kind": "profile", "id": "profile-1"},
}
OUTPUTS = ("artifacts/clip.mp4", "artifacts/poster.png")
TASK_ID = "task-1"
ATTEMPT_ID = "attempt-1"


def _task_data(request: dict = REQUEST) -> dict:
    """The host task snapshot the rented path reads its admitted request from."""
    return {"task_id": TASK_ID, "attempt_id": ATTEMPT_ID, "execution_request": request}


def _publish(root: Path) -> None:
    for index, name in enumerate(OUTPUTS):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"produced-output-{index}".encode())


def _rented_fetched(root: Path) -> dict:
    """A fetched RunPod run: the digest-verified ``{relative path: local path}`` inventory."""
    return {
        "files": {name: str(root / name) for name in OUTPUTS},
        "manifest_sha256": "sha256:" + "b" * 64,
        "process_id": 4242,
        "returncode": 0,
    }


def _local_result(root: Path) -> dict:
    """A local run: the universal result manifest ``_run_and_settle`` writes at ``out``."""
    return {
        "schema_version": 2,
        "kind": "vibecomfy.run",
        "inputs": {"workflow": "workflow.py"},
        "outputs": [
            {
                "path": name,
                "name": "vibecomfy_run",
                "ordinal": index,
                "role": "result",
                "is_primary": index == 0,
                "media_type": "video/mp4",
                "content_hash": content_digest((root / name).read_bytes()),
                "bytes": (root / name).stat().st_size,
            }
            for index, name in enumerate(OUTPUTS)
        ],
        "created": "2026-01-01T00:00:00+00:00",
        "warnings": [],
    }


def _rented(root: Path, *, fetched: dict | None = None, outcome: str = SETTLED,
            request: dict = REQUEST) -> dict:
    return machine_host.execution_receipt(
        _task_data(request), fetched, outcome=outcome, task_id=TASK_ID, attempt_id=ATTEMPT_ID,
    )


def _local(*, result: dict | None = None, outcome: str = SETTLED,
           request: dict = REQUEST) -> dict:
    return local_job.execution_receipt(
        result, request=request, task_identity=TASK_ID,
        attempt_identity=ATTEMPT_ID, outcome=outcome,
    )


def _receipts(root: Path) -> dict[str, dict]:
    """One settled execution, as each transport emits it."""
    _publish(root)
    return {
        RENTED_TRANSPORT: _rented(root, fetched=_rented_fetched(root)),
        LOCAL_TRANSPORT: _local(result=_local_result(root)),
    }


def _digests(receipt: dict) -> dict[str, str]:
    return {row["path"]: row["content_digest"] for row in receipt["outputs"]}


def test_both_transports_settle_one_validated_receipt(tmp_path) -> None:
    receipts = _receipts(tmp_path)
    assert set(receipts) == EXECUTION_TRANSPORTS

    for transport, receipt in receipts.items():
        # The single shared validator accepts both transports' own composition.
        assert receipt == normalize_execution_receipt(receipt)
        assert receipt["schema"] == EXECUTION_RECEIPT_SCHEMA
        assert receipt["transport"] == transport
        assert receipt["outcome"] == SETTLED
        assert receipt["task_id"] == TASK_ID

    # One schema: identical keys, identical admitted request identity, identical digests.
    assert len({tuple(sorted(receipt)) for receipt in receipts.values()}) == 1
    rented, local = receipts[RENTED_TRANSPORT], receipts[LOCAL_TRANSPORT]
    assert rented["request_digest"] == local["request_digest"] == execution_request_digest(REQUEST)
    assert _digests(rented) == _digests(local)
    assert set(_digests(local)) == set(OUTPUTS)


def _drop_transport(receipt: dict) -> dict:
    del receipt["transport"]
    return receipt


def _drop_content_digest(receipt: dict) -> dict:
    del receipt["outputs"][0]["content_digest"]
    return receipt


def _unknown_outcome(receipt: dict) -> dict:
    receipt["outcome"] = "exploded"
    return receipt


def _unknown_transport(receipt: dict) -> dict:
    receipt["transport"] = "cloud"
    return receipt


def _bump_schema_version(receipt: dict) -> dict:
    receipt["schema_version"] = 2
    return receipt


def _settled_without_outputs(receipt: dict) -> dict:
    receipt["outputs"] = []
    return receipt


def _repeat_an_output(receipt: dict) -> dict:
    receipt["outputs"] = [receipt["outputs"][0], copy.deepcopy(receipt["outputs"][0])]
    return receipt


def _add_unexpected_field(receipt: dict) -> dict:
    receipt["callback_url"] = "https://example.invalid"
    return receipt


def _unprefixed_digest(receipt: dict) -> dict:
    receipt["outputs"][0]["content_digest"] = "f" * 64
    return receipt


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(_drop_transport, id="missing-required-field"),
        pytest.param(_drop_content_digest, id="omitted-content-digest"),
        pytest.param(_unknown_outcome, id="unknown-outcome"),
        pytest.param(_unknown_transport, id="unknown-transport"),
        pytest.param(_bump_schema_version, id="schema-version-bump"),
        pytest.param(_settled_without_outputs, id="settled-without-outputs"),
        pytest.param(_repeat_an_output, id="repeated-output"),
        pytest.param(_add_unexpected_field, id="unexpected-field"),
        pytest.param(_unprefixed_digest, id="unprefixed-content-digest"),
    ],
)
def test_one_broken_field_fails_both_transports(tmp_path, mutate) -> None:
    receipts = _receipts(tmp_path)
    assert len(receipts) == len(EXECUTION_TRANSPORTS)
    for transport, receipt in receipts.items():
        with pytest.raises(ExecutionReceiptError):
            normalize_execution_receipt(mutate(copy.deepcopy(receipt)))
        # The break is in the one shared schema, not in a transport's spelling.
        assert receipt["schema"] == EXECUTION_RECEIPT_SCHEMA, transport
        assert receipt == normalize_execution_receipt(receipt), transport


def test_missing_execution_identity_is_refused_by_the_shared_contract(tmp_path) -> None:
    receipts = _receipts(tmp_path)
    for receipt in receipts.values():
        broken = copy.deepcopy(receipt)
        broken["request_digest"] = None
        broken["task_id"] = None
        with pytest.raises(ExecutionReceiptError, match="request_digest or task_id"):
            normalize_execution_receipt(broken)


def test_content_digest_equality_is_pinned(tmp_path) -> None:
    _publish(tmp_path)
    manifest = _local_result(tmp_path)
    receipts = {
        RENTED_TRANSPORT: _rented(tmp_path, fetched=_rented_fetched(tmp_path)),
        LOCAL_TRANSPORT: _local(result=manifest),
    }
    for name in OUTPUTS:
        produced = (tmp_path / name).read_bytes()
        expected = "sha256:" + hashlib.sha256(produced).hexdigest()
        assert content_digest(produced) == expected
        for receipt in receipts.values():
            assert _digests(receipt)[name] == expected
            row = next(entry for entry in receipt["outputs"] if entry["path"] == name)
            assert row["size_bytes"] == len(produced)

    # Replacing the bytes moves their digest: two different outputs can never
    # collapse onto one identity. The local transport records the digest its
    # run verified at the store boundary and never reads the bytes again
    # (RS1.12), so the same manifest still settles with the same identity even
    # though the file on disk has changed.
    changed = tmp_path / OUTPUTS[0]
    changed.write_bytes(changed.read_bytes() + b"!")
    assert content_digest(changed.read_bytes()) != _digests(receipts[RENTED_TRANSPORT])[OUTPUTS[0]]
    assert _digests(_local(result=manifest))[OUTPUTS[0]] == _digests(receipts[LOCAL_TRANSPORT])[OUTPUTS[0]]


def test_local_receipt_adopts_the_runs_verified_declarations(tmp_path) -> None:
    """RS1.12: the local receipt never re-reads output bytes.

    The run that produced the manifest verified every published output against
    its declaration at the store boundary (``validate_result_manifest``), then
    moved those bytes into place. Composing the receipt touches no output bytes:
    here the bytes are gone and the receipt is unchanged.
    """
    _publish(tmp_path)
    manifest = _local_result(tmp_path)
    for name in OUTPUTS:
        (tmp_path / name).unlink()
    receipt = _local(result=manifest)
    assert _digests(receipt) == {row["path"]: row["content_hash"] for row in manifest["outputs"]}
    assert receipt == normalize_execution_receipt(receipt)


def test_local_receipt_requires_each_output_to_declare_a_content_hash(tmp_path) -> None:
    _publish(tmp_path)
    manifest = _local_result(tmp_path)
    del manifest["outputs"][0]["content_hash"]
    with pytest.raises(ExecutionReceiptError, match="content_hash"):
        _local(result=manifest)


def test_local_result_none_receipt_needs_a_non_publishing_outcome(tmp_path) -> None:
    """RS1.13: the documented ``result=None`` local-receipt path.

    A run that published no result manifest passes ``result=None``; the receipt
    then carries no outputs, which the shared contract accepts only for a
    non-publishing outcome. With the default ``settled`` outcome — the only one
    ``run_owned_action`` composes — it is refused rather than silently empty.
    """
    _publish(tmp_path)
    receipt = _local(result=None, outcome=NOT_FETCHED)
    assert receipt["outputs"] == []
    assert receipt == normalize_execution_receipt(receipt)
    with pytest.raises(ExecutionReceiptError, match=SETTLED):
        _local(result=None)


@pytest.mark.parametrize("outcome", sorted(EXECUTION_LIFECYCLE_OUTCOMES))
def test_lifecycle_outcomes_are_one_contract(tmp_path, outcome) -> None:
    _publish(tmp_path)
    published = outcome == SETTLED
    receipts = {
        RENTED_TRANSPORT: _rented(
            tmp_path, fetched=_rented_fetched(tmp_path) if published else None, outcome=outcome,
        ),
        LOCAL_TRANSPORT: _local(
            result=_local_result(tmp_path) if published else None, outcome=outcome,
        ),
    }
    for transport, receipt in receipts.items():
        assert receipt == normalize_execution_receipt(receipt)
        assert receipt["transport"] == transport
        assert receipt["outcome"] == outcome
        # Published outputs prove `settled`; every other outcome proves none.
        assert bool(receipt["outputs"]) is published


def test_unpublished_outcome_cannot_carry_published_outputs(tmp_path) -> None:
    _publish(tmp_path)
    with pytest.raises(ExecutionReceiptError, match=NOT_FETCHED):
        _rented(tmp_path, fetched=_rented_fetched(tmp_path), outcome=NOT_FETCHED)


def test_request_identity_follows_the_admitted_request_not_the_transport(tmp_path) -> None:
    receipts = _receipts(tmp_path)
    assert receipts[RENTED_TRANSPORT]["request_digest"] == receipts[LOCAL_TRANSPORT]["request_digest"]

    other = {**REQUEST, "target": {"kind": "machine", "id": "machine-9"}}
    changed = _rented(tmp_path, fetched=_rented_fetched(tmp_path), request=other)
    assert changed["request_digest"] != receipts[RENTED_TRANSPORT]["request_digest"]
    assert changed == normalize_execution_receipt(changed)


def test_the_validator_accepts_the_typed_contract_itself() -> None:
    receipt = ExecutionReceipt(
        transport=LOCAL_TRANSPORT,
        outcome=SETTLED,
        request_digest=execution_request_digest(REQUEST),
        task_id=TASK_ID,
        outputs=(
            ExecutionOutputDigest(path="artifacts/clip.mp4", content_digest=content_digest(b"x")),
        ),
    )
    assert normalize_execution_receipt(receipt) == receipt.to_dict()
