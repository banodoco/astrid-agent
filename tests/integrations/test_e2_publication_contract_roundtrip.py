"""One bounded synthetic producer-to-managed-output publication proof."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from astrid_runtime_client import WorkspaceClient

from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
from astrid.core.execution.guards import ExecutionGuardPolicy

pytestmark = pytest.mark.integration  # needs the Runtime from a second checkout


FIXTURE_FILENAME = "publication-contract-fixture.mp4"
MANIFEST_FILENAME = "publication-contract-manifest.json"
FIXTURE_BYTES = b"publication-contract-fixture-v1\n"
MANIFEST_BYTES = b"publication-contract-manifest-v1\n"
CAPABILITY_ID = "publication_contract.render"
SOURCE_COVERAGE = {
    "sampling": {
        "mode": "interval",
        "range": {"start": 0, "end": 24},
        "step_frames_rational": {"numerator": 12, "denominator": 1},
        "every": 0.5,
        "cards": [{
            "frame": 0,
            "time_seconds": 0.0,
            "time_rational": {"numerator": 0, "denominator": 1},
            "sample_reasons": ["interval"],
        }],
    },
}


def _write_pack(root: Path) -> Path:
    executor_root = root / "executors" / "render"
    executor_root.mkdir(parents=True)
    (root / "pack.yaml").write_text(
        json.dumps(
            {
                "schema_version": 3,
                "id": "publication_contract_pack",
                "name": "Publication Contract Pack",
                "version": "1.0.0",
                "pack_api": "2.0",
                "description": "Bounded synthetic publication-contract producer pack.",
                "capabilities": ["render"],
                "resources": [
                    {"kind": "implementation", "path": "executors/render/executor.yaml"},
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    command = (
        "from pathlib import Path; import hashlib, json; "
        f"data={FIXTURE_BYTES!r}; metadata={MANIFEST_BYTES!r}; "
        f"root=Path('{{out}}'); target=root / '{FIXTURE_FILENAME}'; metadata_target=root / '{MANIFEST_FILENAME}'; "
        "target.write_bytes(data); metadata_target.write_bytes(metadata); "
        "(root / 'manifest.json').write_text(json.dumps({"
        "'schema_version': 1, 'kind': 'publication-contract', 'inputs': {}, "
        "'outputs': [{'name': 'video', 'path': target.name, "
        "'content_hash': 'sha256:' + hashlib.sha256(data).hexdigest(), "
        "'bytes': len(data), 'ordinal': 0, 'role': 'result', 'is_primary': True, 'durability': 'durable', "
        f"'coverage': {SOURCE_COVERAGE!r}}}, "
        "{'name': 'manifest', 'path': metadata_target.name, "
        "'content_hash': 'sha256:' + hashlib.sha256(metadata).hexdigest(), "
        f"'bytes': len(metadata), 'ordinal': 1, 'role': 'auxiliary', 'is_primary': False, 'durability': 'temporary', 'coverage': {SOURCE_COVERAGE!r}}}], "
        "'created': '2026-09-11T00:00:00Z', 'warnings': []}), encoding='utf-8')"
    )
    (executor_root / "executor.yaml").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": CAPABILITY_ID,
                "name": "Publication Contract Render",
                "kind": "external",
                "version": "1.0",
                "command": {"argv": ["{python_exec}", "-c", command]},
                "outputs": [
                    {
                        "name": "video",
                        "type": "file",
                        "path_template": f"{{out}}/{FIXTURE_FILENAME}",
                        "artifact_type": "video/mp4",
                    },
                    {
                        "name": "manifest",
                        "type": "file",
                        "path_template": f"{{out}}/{MANIFEST_FILENAME}",
                        "artifact_type": "metadata/result-manifest",
                    },
                ],
                "metadata": {"resource_keys": ["cpu"]},
            }
        ),
        encoding="utf-8",
    )
    return root


def test_publication_contract_producer_upload_fenced_settlement_roundtrip(tmp_path: Path, real_runtime) -> None:
    pack_root = _write_pack(tmp_path / "publication_contract_pack")
    daemon = real_runtime()
    host: GenericPackHost | None = None
    try:
        owner = WorkspaceClient(daemon.endpoint, daemon.token)
        worker = RuntimeProtocolClient(
            daemon.endpoint,
            Path(daemon.worker_credential_path).read_text(encoding="utf-8").strip(),
        )
        # The RRP host keeps inline settlement as its safe default.  This
        # bounded proof selects its existing object-upload branch so the
        # Runtime ingest HTTP call is part of the observed producer seam.
        # Transport media types are MIME (the manifest travels as application/json); the
        # metadata/result-manifest artifact type stays internal to the capability definition.
        worker.INLINE_SETTLEMENT_OUTPUTS = False
        uploads: list[tuple[str, dict[str, Any]]] = []
        real_upload = worker.upload_object

        def record_upload(path: Path, **kwargs: Any) -> Any:
            uploads.append((Path(path).name, dict(kwargs)))
            return real_upload(path, **kwargs)

        worker.upload_object = record_upload  # type: ignore[method-assign]
        host = GenericPackHost(
            pack_roots=[pack_root],
            client=worker,
            attempt_root=tmp_path / "attempts",
            execution_policy=ExecutionGuardPolicy(
                evidence_cap_bytes=1024 * 1024,
                deadline_seconds=30.0,
            ),
        )
        records = {record.id: record for record in host.discover()}
        assert CAPABILITY_ID in records
        host.preflight(CAPABILITY_ID)
        host.register()

        admitted = owner.admit_task(
            capability_id=CAPABILITY_ID,
            capability_digest=records[CAPABILITY_ID].capability_digest,
            input_object_ids=[],
            idempotency_key="publication-contract-task-v1",
            spec={"inputs": {}},
            settlement_effect=None,
        )
        task_id = str(admitted["task_id"])
        outcome = host.claim_once()
        assert outcome is not None

        completed = owner.get_task(task_id)
        assert completed.state == "succeeded"
        assert completed.result is not None
        settled_outputs = completed.result["outputs"]
        assert len(settled_outputs) == 4
        settled_by_filename = {output["filename"]: output for output in settled_outputs}
        assert set(settled_by_filename) == {
            FIXTURE_FILENAME,
            MANIFEST_FILENAME,
            "job.stdout.log",
            "job.stderr.log",
        }
        settled_logs = {
            output["variant_key"]: output
            for output in settled_outputs
            if output.get("role") == "log"
        }
        assert set(settled_logs) == {"job.stdout", "job.stderr"}
        for variant_key, settled_log in settled_logs.items():
            assert settled_log["filename"] == f"{variant_key}.log"
            assert settled_log["name"] == variant_key
            assert settled_log["output_port"] == "logs"
            assert settled_log["media_type"] == "text/plain"
            assert settled_log["size"] == 0
            assert settled_log["digest"] == "sha256:" + hashlib.sha256(b"").hexdigest()
            assert settled_log.get("durability", "durable") == "durable"
        expected_digest = "sha256:" + hashlib.sha256(FIXTURE_BYTES).hexdigest()
        expected_manifest_digest = "sha256:" + hashlib.sha256(MANIFEST_BYTES).hexdigest()
        assert len(uploads) == 4
        uploads_by_filename = {filename: kwargs for filename, kwargs in uploads}
        assert set(uploads_by_filename) == {
            FIXTURE_FILENAME,
            MANIFEST_FILENAME,
            "job.stdout.log",
            "job.stderr.log",
        }
        for filename, media_type, output_port in (
            (FIXTURE_FILENAME, "video/mp4", "video"),
            (MANIFEST_FILENAME, "application/json", "manifest"),
        ):
            upload_kwargs = uploads_by_filename[filename]
            assert upload_kwargs["project_id"] is None
            assert upload_kwargs["media_type"] == media_type
            assert upload_kwargs["filename"] == filename
            assert upload_kwargs["run_id"] == completed.run_id
            assert upload_kwargs["task_id"] == task_id
            assert upload_kwargs["attempt_id"] == completed.attempt_id
            assert upload_kwargs["output_key"] == output_port
            assert upload_kwargs["output_port"] == output_port
            assert upload_kwargs["fence"] >= 1
            assert upload_kwargs["runtime_epoch"] == completed.runtime_epoch
        for variant_key in ("job.stdout", "job.stderr"):
            upload_kwargs = uploads_by_filename[f"{variant_key}.log"]
            assert upload_kwargs["project_id"] is None
            assert upload_kwargs["media_type"] == "text/plain"
            assert upload_kwargs["filename"] == f"{variant_key}.log"
            assert upload_kwargs["run_id"] == completed.run_id
            assert upload_kwargs["task_id"] == task_id
            assert upload_kwargs["attempt_id"] == completed.attempt_id
            assert upload_kwargs["output_key"] == variant_key
            assert upload_kwargs["output_port"] == "logs"
            assert upload_kwargs["fence"] >= 1
            assert upload_kwargs["runtime_epoch"] == completed.runtime_epoch
        settled = settled_by_filename[FIXTURE_FILENAME]
        settled_manifest = settled_by_filename[MANIFEST_FILENAME]
        assert settled["digest"] == expected_digest
        assert settled["filename"] == FIXTURE_FILENAME
        assert settled["media_type"] == "video/mp4"
        assert settled["size"] == len(FIXTURE_BYTES)
        assert settled["role"] == "result"
        assert settled["is_primary"] is True
        assert settled.get("durability", "durable") == "durable"
        assert settled["coverage"] == SOURCE_COVERAGE
        assert settled_manifest["digest"] == expected_manifest_digest
        assert settled_manifest["filename"] == MANIFEST_FILENAME
        assert settled_manifest["media_type"] == "application/json"
        assert settled_manifest["size"] == len(MANIFEST_BYTES)
        assert settled_manifest["role"] == "auxiliary"
        assert settled_manifest["is_primary"] is False
        assert settled_manifest["durability"] == "temporary"
        assert settled_manifest["coverage"] == SOURCE_COVERAGE
        assert owner.get_object(expected_digest).data == FIXTURE_BYTES

        managed_outputs, cursor = owner.list_managed_outputs(task_id)
        assert cursor is None
        assert len(managed_outputs) == 4
        managed_by_filename = {output.filename: output for output in managed_outputs}
        assert set(managed_by_filename) == {
            FIXTURE_FILENAME,
            MANIFEST_FILENAME,
            "job.stdout.log",
            "job.stderr.log",
        }
        managed_logs = {
            output.variant_key: output
            for output in managed_outputs
            if output.role == "log"
        }
        assert set(managed_logs) == {"job.stdout", "job.stderr"}
        for filename, digest, media_type, role, primary, durability, size in (
            (FIXTURE_FILENAME, expected_digest, "video/mp4", "result", True, "durable", len(FIXTURE_BYTES)),
            (MANIFEST_FILENAME, expected_manifest_digest, "application/json", "auxiliary", False, "temporary", len(MANIFEST_BYTES)),
        ):
            managed = managed_by_filename[filename]
            reread = owner.get_managed_output(managed.association_id)
            assert reread == managed
            assert managed.task_id == task_id
            assert managed.project_id is None
            assert managed.object_id == digest
            assert managed.digest == digest
            assert managed.filename == filename
            assert "/" not in managed.filename
            assert managed.media_type == media_type
            assert managed.size == size
            assert managed.manifest_ref is None
            assert managed.generation_id is None
            assert managed.role == role
            assert managed.durability == durability
            assert managed.state == ("temporary" if durability == "temporary" else "available")
            assert managed.producer["capability_id"] == CAPABILITY_ID
            assert managed.provenance["task_id"] == task_id
            assert managed.provenance["attempt_id"] == managed.attempt_id
            assert isinstance(managed.provenance["fence"], int)
            assert managed.coverage == SOURCE_COVERAGE
            assert reread.coverage == SOURCE_COVERAGE
        for variant_key, managed_log in managed_logs.items():
            assert managed_log.task_id == task_id
            assert managed_log.project_id is None
            assert managed_log.object_id == managed_log.digest
            assert managed_log.digest == "sha256:" + hashlib.sha256(b"").hexdigest()
            assert managed_log.filename == f"{variant_key}.log"
            assert "/" not in managed_log.filename
            assert managed_log.media_type == "text/plain"
            assert managed_log.size == 0
            assert managed_log.manifest_ref is None
            assert managed_log.generation_id is None
            assert managed_log.role == "log"
            assert managed_log.output_port == "logs"
            assert managed_log.durability == "durable"
            assert managed_log.state == "available"
            assert managed_log.producer["capability_id"] == CAPABILITY_ID
            assert managed_log.provenance["task_id"] == task_id
            assert managed_log.provenance["attempt_id"] == managed_log.attempt_id
            assert isinstance(managed_log.provenance["fence"], int)
            assert managed_log.coverage is None

        generations = daemon.service.store.conn.execute(
            "SELECT COUNT(*) AS count FROM generations"
        ).fetchone()
        variants = daemon.service.store.conn.execute(
            "SELECT COUNT(*) AS count FROM generation_variants"
        ).fetchone()
        assert int(generations["count"]) == 0
        assert int(variants["count"]) == 0
    finally:
        if host is not None:
            host.shutdown()
        daemon.stop()
