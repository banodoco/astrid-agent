from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from astrid.core.execution import generic_host
from astrid.core.execution.generic_host import (
    CommandCleanupUnresolved,
    GenericPackHost,
    HostError,
)


class _Runtime:
    schema_digest = "sha256:" + "1" * 64

    def __init__(self, task):
        self._task = task
        self.failures = []

    def health(self):
        return {
            "status": "ok",
            "protocol": "workspace.v1",
            "schema_digest": self.schema_digest,
            "runtime_epoch": 1,
            "instance_id": "scope-cleanup-test",
            "runtime_instance_id": "scope-cleanup-test",
            "coordinator_epoch": "scope-cleanup-test",
        }

    def task(self, _task_id):
        return self._task

    def heartbeat(self, *_args, **_kwargs):
        return None

    def fail(self, *args, **kwargs):
        self.failures.append((args, kwargs))

    def settle(self, *_args, **_kwargs):
        raise AssertionError("unresolved command scope must not settle")

    def upload_object(self, *_args, **_kwargs):
        raise AssertionError("unresolved command scope must not upload")


def _write_executor(root: Path) -> None:
    root.mkdir()
    (root / "executor.yaml").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "id": "test.scope",
                "name": "Scope cleanup fixture",
                "kind": "external",
                "version": "1.0",
                "command": {"argv": ["{python_exec}", "-c", "pass"]},
                "outputs": [],
                "metadata": {"resource_keys": ["cpu"]},
            }
        ),
        encoding="utf-8",
    )


def test_unresolved_command_scope_retains_attempt_and_records_receipt(tmp_path, monkeypatch):
    monkeypatch.setattr(generic_host, "process_birth_identity", lambda *_args, **_kwargs: "fixture-birth")
    _write_executor(tmp_path / "pack")
    task = {
        "task": {
            "id": "task-scope",
            "capability": "test.scope",
            "project_id": "test",
            "attempt_id": "attempt-scope",
            "fence": 1,
            "spec": {"spec": {"inputs": {}}},
        }
    }
    runtime = _Runtime(task)
    attempt_base = tmp_path / "attempts"
    host = GenericPackHost(
        pack_roots=[tmp_path],
        client=runtime,
        attempt_base=attempt_base,
    )
    host.discover()

    def unresolved(*_args, **_kwargs):
        original = generic_host.StorageEnvelopeError("original storage failure", diagnostic={"guard": "storage_envelope", "category": "scratch_overrun"})
        raise CommandCleanupUnresolved("fixture task scope unresolved", execution_error=original)

    monkeypatch.setattr(host, "_run_command_definition", unresolved)
    attempt = attempt_base / "task-scope-attempt-scope"
    with pytest.raises(HostError, match="owned cleanup incomplete"):
        host.run_task(task, lease_token="lease")

    assert attempt.is_dir()
    receipt = host.last_cleanup_receipt
    assert receipt is not None
    assert receipt["intended_disposition"] == "retained"
    assert receipt["status"] == "uncertain"
    assert "unresolved command task scope; attempt retained" in receipt["errors"]
    assert runtime.failures
    assert runtime.failures[0][1]["failure_diagnostic"]["category"] == "scratch_overrun"


def test_shutdown_signal_logs_reason_and_redacts_exception_text(caplog):
    class Host:
        def shutdown(self):
            raise RuntimeError("private-token-should-not-appear")

    with caplog.at_level(logging.WARNING, logger=generic_host.__name__):
        with pytest.raises(RuntimeError):
            generic_host._handle_host_shutdown_signal(Host(), generic_host.signal.SIGTERM)

    rendered = caplog.text
    assert "signal=15" in rendered
    assert "reason=SIGTERM" in rendered
    assert "shutdown cleanup failed" in rendered
    assert "RuntimeError" in rendered
    assert "private-token-should-not-appear" not in rendered


def test_cli_exit_failure_log_omits_exception_text(caplog):
    with caplog.at_level(logging.ERROR, logger=generic_host.__name__):
        generic_host._log_cli_exit_failure(RuntimeError("private-token-should-not-appear"))

    assert "RuntimeError" in caplog.text
    assert "private-token-should-not-appear" not in caplog.text


def test_cli_exit_failure_log_includes_only_explicit_safe_host_context(caplog, tmp_path):
    error = generic_host.HostError(
        "private-token-should-not-appear",
        safe_message=f"field=capability_matrix path={tmp_path / 'matrix.json'}",
    )
    with caplog.at_level(logging.ERROR, logger=generic_host.__name__):
        generic_host._log_cli_exit_failure(error)

    assert "field=capability_matrix" in caplog.text
    assert str(tmp_path / "matrix.json") in caplog.text
    assert "private-token-should-not-appear" not in caplog.text


def test_runtime_receives_owned_root_and_bytes_for_each_retained_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(generic_host, "process_birth_identity", lambda *_args, **_kwargs: "fixture-birth")
    _write_executor(tmp_path / "pack")
    (tmp_path / "blob-pack").mkdir()
    (tmp_path / "blob-pack" / "executor.yaml").write_text(json.dumps({
        "schema_version": 1, "id": "test.scope.blob", "name": "Scope cleanup fixture",
        "kind": "external", "version": "1.0",
        "command": {"argv": ["{python_exec}", "-c",
                             "import sys; open(sys.argv[1] + '/scratch.bin', 'wb').write(b'y' * 4096)",
                             "{out}"]},
        "outputs": [], "metadata": {"resource_keys": ["cpu"]}}), encoding="utf-8")

    class RecordingRuntime(_Runtime):
        """A runtime that accepts the success settlement and records it verbatim."""

        def __init__(self, task):
            super().__init__(task)
            self.settlements = []

        def settle(self, *args, **kwargs):
            self.settlements.append((args, kwargs))
            return None

    def task_for(task_id, attempt_id, capability="test.scope"):
        return {
            "task": {
                "id": task_id,
                "capability": capability,
                "project_id": "test",
                "attempt_id": attempt_id,
                "fence": 1,
                "spec": {"spec": {"inputs": {}}},
            }
        }

    task1 = task_for("task-keep-1", "attempt-keep-1")
    task2 = task_for("task-keep-2", "attempt-keep-2", "test.scope.blob")
    runtime1 = RecordingRuntime(task1)
    runtime2 = RecordingRuntime(task2)

    attempt_base = tmp_path / "attempts"
    # One host serves both attempts so they share a single execution policy and
    # evidence budget; a run-wide total would then surface as double counting.
    host = GenericPackHost(
        pack_roots=[tmp_path],
        client=runtime1,
        attempt_base=attempt_base,
    )
    host.discover()

    host.run_task(task1, lease_token="lease-1", keep_attempt=True)
    receipt1 = host.last_cleanup_receipt
    # Swap in the second attempt's runtime so each attempt's single settle is
    # attributable to the task it serves.
    host.client = runtime2
    host.run_task(task2, lease_token="lease-2", keep_attempt=True)
    receipt2 = host.last_cleanup_receipt

    root1 = attempt_base / "task-keep-1-attempt-keep-1"
    root2 = attempt_base / "task-keep-2-attempt-keep-2"

    assert len(runtime1.settlements) == 1
    assert len(runtime2.settlements) == 1
    guards1 = runtime1.settlements[0][1]["result"]["execution_guards"]
    guards2 = runtime2.settlements[0][1]["result"]["execution_guards"]

    assert guards1["cleanup_path"] == str(root1)
    assert guards1["retained_owner"] == "generic-pack-host"
    assert guards1["scratch_disposition"] == "retention_pending"
    assert guards2["cleanup_path"] == str(root2)
    assert guards2["retained_owner"] == "generic-pack-host"
    assert guards2["scratch_disposition"] == "retention_pending"

    assert receipt1 is not None
    assert receipt2 is not None
    assert receipt1["path"] == str(root1)
    assert receipt2["path"] == str(root2)
    assert receipt1["intended_disposition"] == "retained"
    assert receipt2["intended_disposition"] == "retained"
    assert receipt1["status"] == "retained"
    assert receipt2["status"] == "retained"
    assert receipt1["observed_exists"] is True
    assert receipt2["observed_exists"] is True

    # Each attempt reports its own root, measured when its terminal result is
    # published: never zero, never the other attempt's bytes and never a
    # run-wide total. Only the second attempt writes the 4096-byte scratch
    # file, so exactly that difference separates the two reports. The cleanup
    # receipt measures the same root again after the host's own receipt files
    # are written, so each report stays below its receipt.
    assert guards1["retained_bytes"] > 0
    assert guards2["retained_bytes"] - guards1["retained_bytes"] == 4096
    assert guards1["retained_bytes"] <= receipt1["bytes"]
    assert guards2["retained_bytes"] <= receipt2["bytes"]

    assert root1.is_dir()
    assert root2.is_dir()


def test_failed_attempts_report_each_retained_root_to_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(generic_host, "process_birth_identity", lambda *_args, **_kwargs: "fixture-birth")
    _write_executor(tmp_path / "pack")
    attempt_base = tmp_path / "attempts"
    reports = []
    roots = []
    for count in (1, 2):
        task = {
            "task": {
                "id": f"task-scope-{count}",
                "capability": "test.scope",
                "project_id": "test",
                "attempt_id": f"attempt-scope-{count}",
                "fence": 1,
                "spec": {"spec": {"inputs": {}}},
            }
        }
        runtime = _Runtime(task)
        host = GenericPackHost(pack_roots=[tmp_path], client=runtime, attempt_base=attempt_base)
        host.discover()
        root = attempt_base / f"task-scope-{count}-attempt-scope-{count}"

        def unresolved(*_args, _count=count, **_kwargs):
            # Each failing attempt leaves its own scratch behind before its
            # command scope becomes unresolved.
            (root / "outputs").mkdir(parents=True, exist_ok=True)
            (root / "outputs" / "frame.bin").write_bytes(b"x" * (512 * _count))
            original = generic_host.StorageEnvelopeError(
                "original storage failure",
                diagnostic={"guard": "storage_envelope", "category": "scratch_overrun"})
            raise CommandCleanupUnresolved("fixture task scope unresolved", execution_error=original)

        monkeypatch.setattr(host, "_run_command_definition", unresolved)
        with pytest.raises(HostError, match="owned cleanup incomplete"):
            host.run_task(task, lease_token="lease")
        roots.append(root)
        reports.append((runtime.failures[0][1]["result"]["execution_guards"], dict(host.last_cleanup_receipt)))

    for count, (guards, receipt) in enumerate(reports, start=1):
        assert guards["cleanup_path"] == str(roots[count - 1])
        assert guards["retained_owner"] == "generic-pack-host"
        assert guards["scratch_disposition"] == "retention_pending"
        assert 0 < guards["retained_bytes"] <= receipt["bytes"]
    # The second attempt kept 512 more scratch bytes than the first: each
    # report counts its own root only, never the earlier attempt's bytes.
    assert reports[1][0]["retained_bytes"] - reports[0][0]["retained_bytes"] == 512
    assert all(root.is_dir() for root in roots)
