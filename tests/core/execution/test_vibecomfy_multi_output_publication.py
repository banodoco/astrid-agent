"""A multi-result ``vibecomfy.run`` must settle with unique Runtime associations.

Regression: a workflow that emits two ``SaveVideo``/``SaveImage`` results
(``ordinal`` 0 and 1) produced two host-derived thumbnails that both lacked an
ordinal, so both collapsed onto the ``("thumbnail", "default", "0", 0)``
association and Runtime refused the settlement with
``outputs must not contain duplicate associations``.
"""
from __future__ import annotations

import hashlib
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from astrid.core._shared.result_manifest import harvest_staged_outputs
from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
from runtime_protocol.service import RuntimeService
from runtime_protocol.store import RealmStore

CAPABILITY = "vibecomfy.multi_output_fixture"
DEFINITION_DIGEST = "sha256:" + "3" * 64


@pytest.fixture(autouse=True)
def _internal_invocation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")


def _association_key(row: dict) -> tuple[str, str, str, int]:
    """Mirror Runtime's canonical ``(output_port, group_key, variant_key, ordinal)``."""
    output_port = row.get("output_port", row.get("name", "output"))
    group_key = row.get("group_key", "default")
    ordinal = row.get("ordinal")
    variant_key = row.get("variant_key", str(ordinal if ordinal is not None else 0))
    return (output_port, group_key, variant_key, ordinal if ordinal is not None else 0)


def _evidence_reference(root: Path, relative_path: str, filename: str, data: bytes) -> dict:
    path = root / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return {
        "path": relative_path,
        "sha256": hashlib.sha256(data).hexdigest(),
        "bytes": len(data),
        "filename": filename,
    }


def _two_result_payload(root: Path, *, task_id: str, attempt_id: str) -> dict:
    media = {}
    for name, colour in (("pose.png", (10, 40, 90)), ("overlay.png", (200, 30, 30))):
        path = root / "outputs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), colour).save(path)
        media[name] = path.read_bytes()
    return {
        "schema_version": 1,
        "kind": "managed-generation-result.v1",
        "inputs": {
            "prompt": "two save nodes",
            "source": _evidence_reference(root, "evidence/source.bin", "submitted.bin", b"\x00src\xff"),
            "effective_settings": _evidence_reference(
                root, "evidence/settings.json", "settings.json", b'{"seed":7}\n'
            ),
            "values": {"seed": 7},
        },
        "outputs": [
            {
                "producer_output_id": "engine:video:0",
                "output_port": "video",
                "ordinal": 0,
                "path": "outputs/pose.png",
                "media_type": "image/png",
                "bytes": len(media["pose.png"]),
                "sha256": hashlib.sha256(media["pose.png"]).hexdigest(),
            },
            {
                "producer_output_id": "engine:video:1",
                "output_port": "video",
                "ordinal": 1,
                "path": "outputs/overlay.png",
                "media_type": "image/png",
                "bytes": len(media["overlay.png"]),
                "sha256": hashlib.sha256(media["overlay.png"]).hexdigest(),
            },
        ],
        "created": "2026-09-21T12:00:00Z",
        "warnings": [],
        "task_id": task_id,
        "attempt_id": attempt_id,
        "producer_run_id": "producer-1",
        "outcomes": {
            "execution": {"status": "succeeded"},
            "retrieval": {"status": "succeeded"},
            "verification": {"status": "succeeded"},
            "publication": {"status": "not_started"},
        },
        "evidence": {
            "producer": {"engine": {"name": "test-engine"}},
            "transport": {"location": {"opaque": True}},
        },
    }


def test_two_result_vibecomfy_run_settles_with_unique_associations(tmp_path: Path) -> None:
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")

    realm = tmp_path / "realm"
    RealmStore.initialize(realm).close()
    service = RuntimeService(realm)
    try:
        project = service.create_project({"slug": "multi", "name": "Multi"}, idempotency_key="project")
        service.register_capability({"capability_id": CAPABILITY, "definition_digest": DEFINITION_DIGEST})
        service.register_executor(
            {"executor_id": "multi-worker", "capabilities": [CAPABILITY]}, idempotency_key="worker"
        )
        created = service.create_task(
            {
                "capability_id": CAPABILITY,
                "capability_digest": DEFINITION_DIGEST,
                "project": project["id"],
                "spec": {},
                "idempotency_key": "task",
            }
        )
        attempt = service.claim_next(
            {
                "executor_id": "multi-worker",
                "capability_ids": [CAPABILITY],
                "runtime_epoch": service.health()["runtime_epoch"],
            },
            idempotency_key="claim",
        )
        task_id, attempt_id = created["task"]["id"], attempt["attempt_id"]

        producer = tmp_path / "producer"
        payload = _two_result_payload(producer, task_id=task_id, attempt_id=attempt_id)
        envelope = producer / "managed-generation-result.json"
        envelope.write_text(json.dumps(payload), encoding="utf-8")
        production = SimpleNamespace(
            outputs=(producer / "outputs" / "pose.png", producer / "outputs" / "overlay.png"),
            managed_generation_result_path=envelope,
            managed_generation_result=payload,
        )

        spool = tmp_path / "spool"
        manifest = run._materialize_managed_generation_result(
            spool,
            production,
            task_identity=task_id,
            attempt_identity=attempt_id,
            workflow_path=tmp_path / "unused-workflow.json",
        )
        results = [row for row in manifest["outputs"] if row["role"] == "result"]
        assert sorted(row["ordinal"] for row in results) == [0, 1]
        assert any(row["role"] == "manifest" for row in manifest["outputs"])
        assert any(row["role"] == "auxiliary" for row in manifest["outputs"])

        class Generated:
            def health(self) -> dict:
                return service.health()

            def get_task(self, task_id: str) -> dict:
                task = service.task(task_id)["task"]
                return {**task, "version": int(task["attempt"]) + 1}

            def settle_attempt(self, attempt_id, body, *, idempotency_key):
                return service.settle_attempt(attempt_id, body, idempotency_key=idempotency_key)

            def fail_attempt(self, attempt_id, *, idempotency_key, **body):
                return service.fail_attempt(attempt_id, body, idempotency_key=idempotency_key)

            def cancel_task(self, task_id, *, idempotency_key, **body):
                return service.cancel_task_canonical(task_id, body, idempotency_key=idempotency_key)

        protocol = RuntimeProtocolClient.__new__(RuntimeProtocolClient)
        protocol.generated = Generated()
        protocol._attempt_runtime_epochs = {attempt_id: attempt["runtime_epoch"]}
        host = GenericPackHost.__new__(GenericPackHost)
        host.client = protocol
        record = SimpleNamespace(
            definition=SimpleNamespace(
                outputs=[
                    SimpleNamespace(name="vibecomfy_run", artifact_type=None),
                    SimpleNamespace(name="result_manifest", artifact_type=None),
                ]
            )
        )

        descriptors = harvest_staged_outputs(spool)
        host._validate_producer_evidence(
            descriptors, output_root=spool, task_id=task_id, attempt_id=attempt_id
        )
        typed = host._typed_outputs(record, descriptors, spool)
        thumbnails, diagnostics = host._generation_thumbnail_outputs(
            typed,
            attempt_root=spool,
            task_data={"expected_effect": {"effect_type": "generation.publish_v1"}},
        )
        assert diagnostics == []
        assert len(thumbnails) == 2
        typed.extend(thumbnails)

        outputs = host._upload_outputs(
            typed,
            project_id=project["id"],
            run_id=created["run"]["id"],
            task_id=task_id,
            attempt_id=attempt_id,
            lease_id=attempt["lease_id"],
            fence=attempt["fence"],
            runtime_epoch=attempt["runtime_epoch"],
        )

        keys = [_association_key(row) for row in outputs]
        assert len(set(keys)) == len(keys)
        # Two results, two auxiliary evidence files, one manifest, two thumbnails.
        assert len(outputs) == 7

        manifest_row = next(row for row in outputs if row["name"] == "result_manifest")
        result = {"manifest_ref": {"object_id": manifest_row["digest"], "size": manifest_row["size"]}}
        protocol.settle(
            task_id,
            attempt["lease_id"],
            result=result,
            outputs=outputs,
            effect=None,
            attempt_id=attempt_id,
            fence=attempt["fence"],
        )
        associations = service.managed_outputs(task_id)
        assert len(associations) == len(outputs)
        assert len({row["association_id"] for row in associations}) == len(associations)
    finally:
        service.close()
