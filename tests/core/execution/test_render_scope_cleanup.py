from __future__ import annotations

import json
import logging
import threading
import time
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
        self.cancels = []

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

    def cancel(self, *args, **kwargs):
        # A cancellation is a terminal mutation like any other; recording it is
        # enough for the host's guard abort to reach its settlement.
        self.cancels.append((args, kwargs))
        return {"ok": True}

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


class _ReconcilingRuntime(_Runtime):
    """A runtime whose terminal publication commits but loses its reply.

    ``settle`` records the exact mutation and then reports the acknowledgement
    as lost, so the host must keep its spool and reconcile the verdict out of
    band. ``verdicts`` scripts that readback; its last entry repeats.
    """

    def __init__(self, task, *, verdicts, gate_first=False):
        super().__init__(task)
        self.verdicts = [dict(verdict) for verdict in verdicts]
        self.gate_first = gate_first
        self.readbacks = 0
        self.observed = threading.Event()
        self.release = threading.Event()
        self.settles = []

    def settle(self, *args, **kwargs):
        # The mutation may have committed; its acknowledgement never arrived.
        self.settles.append((args, kwargs))
        raise OSError("publication acknowledgement unavailable")

    def task(self, _task_id, **_kwargs):
        if not threading.current_thread().name.startswith("astrid-reconcile-"):
            # The lease pump reads the same endpoint while the publication owner
            # is reconciling: it must keep seeing the attempt as ours and still
            # running, exactly as a real runtime reports until the verdict lands.
            return {"task": {**self._task["task"], "status": "running"}}
        verdict = self.verdicts[min(self.readbacks, len(self.verdicts) - 1)]
        if self.gate_first and self.readbacks == 0:
            # Park the first readback so a test can inspect the spool while the
            # verdict is still unresolved.
            self.observed.set()
            assert self.release.wait(5), "test never released the reconciliation readback"
        self.readbacks += 1
        return {"task": dict(verdict)}


def _task_document(task_id, attempt_id, capability="test.scope"):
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


def _write_blob_executor(root: Path) -> None:
    root.mkdir()
    (root / "executor.yaml").write_text(json.dumps({
        "schema_version": 1, "id": "test.scope.blob", "name": "Scope cleanup fixture",
        "kind": "external", "version": "1.0",
        "command": {"argv": ["{python_exec}", "-c",
                             "import sys; open(sys.argv[1] + '/scratch.bin', 'wb').write(b'y' * 4096)",
                             "{out}"]},
        "outputs": [], "metadata": {"resource_keys": ["cpu"]}}), encoding="utf-8")


def _run_pending_attempt(host, task, *, lease="lease"):
    """Run one attempt whose publication reply is lost, then await reconciliation."""
    with pytest.raises(OSError, match="acknowledgement"):
        host.run_task(task, lease_token=lease)
    deadline = time.monotonic() + 5
    while host._reconciliation_owners and time.monotonic() < deadline:
        for owner in list(host._reconciliation_owners.values()):
            owner.join(timeout=0.05)
    # The host deregisters a reconciliation only after it has finished, so an
    # empty registry means the terminal verdict has been settled locally.
    assert not host._reconciliation_owners


def test_reconciled_failed_attempt_reclaims_the_scratch_it_wrote(tmp_path, monkeypatch):
    monkeypatch.setattr(generic_host, "process_birth_identity", lambda *_args, **_kwargs: "fixture-birth")
    _write_blob_executor(tmp_path / "pack")
    task = _task_document("task-failed", "attempt-failed", "test.scope.blob")
    runtime = _ReconcilingRuntime(task, verdicts=[{"id": "task-failed", "status": "failed"}])
    attempt_base = tmp_path / "attempts"
    host = GenericPackHost(pack_roots=[tmp_path], client=runtime, attempt_base=attempt_base)
    host.discover()
    root = attempt_base / "task-failed-attempt-failed"

    _run_pending_attempt(host, task)

    # Runtime holds the failure, so the host's own spool is no longer needed as
    # recovery evidence and is reclaimed.
    assert not root.exists()
    assert len(runtime.settles) == 1
    assert runtime.failures == []
    receipt = host.last_cleanup_receipt
    assert receipt["path"] == str(root)
    assert receipt["intended_disposition"] == "deleted"
    assert receipt["status"] == "deleted"
    assert receipt["observed_absent"] is True
    assert list(attempt_base.iterdir()) == []


def test_reconciled_cancelled_attempt_reclaims_the_scratch_it_wrote(tmp_path, monkeypatch):
    monkeypatch.setattr(generic_host, "process_birth_identity", lambda *_args, **_kwargs: "fixture-birth")
    _write_blob_executor(tmp_path / "pack")
    task = _task_document("task-cancelled", "attempt-cancelled", "test.scope.blob")
    runtime = _ReconcilingRuntime(task, verdicts=[{"id": "task-cancelled", "status": "cancelled"}])
    attempt_base = tmp_path / "attempts"
    host = GenericPackHost(pack_roots=[tmp_path], client=runtime, attempt_base=attempt_base)
    host.discover()
    root = attempt_base / "task-cancelled-attempt-cancelled"

    _run_pending_attempt(host, task)

    assert not root.exists()
    assert host.last_cleanup_receipt["status"] == "deleted"
    assert list(attempt_base.iterdir()) == []


def test_runtime_verdict_after_reconciliation_reclaims_only_settled_scratch(tmp_path, monkeypatch):
    monkeypatch.setattr(generic_host, "process_birth_identity", lambda *_args, **_kwargs: "fixture-birth")
    _write_blob_executor(tmp_path / "pack")
    task = _task_document("task-settled", "attempt-settled", "test.scope.blob")
    runtime = _ReconcilingRuntime(
        task, verdicts=[{"id": "task-settled", "status": "succeeded"}], gate_first=True)
    attempt_base = tmp_path / "attempts"
    host = GenericPackHost(pack_roots=[tmp_path], client=runtime, attempt_base=attempt_base)
    host.discover()
    root = attempt_base / "task-settled-attempt-settled"

    with pytest.raises(OSError, match="acknowledgement"):
        host.run_task(task, lease_token="lease")

    # While the verdict is unresolved the spool stays exactly as written: it is
    # the evidence a recovering owner replays (#1475).
    assert runtime.observed.wait(5)
    assert (root / "outputs" / "scratch.bin").read_bytes() == b"y" * 4096
    owner = host._reconciliation_owners["attempt-settled"]

    runtime.release.set()
    owner.join(timeout=5)
    assert not owner.is_alive()

    # Once Runtime holds the verdict, nothing needs this attempt's scratch.
    assert not root.exists()
    assert host.last_cleanup_receipt["status"] == "deleted"
    assert list(attempt_base.iterdir()) == []


def test_lost_lease_before_a_recorded_verdict_keeps_recovery_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(generic_host, "process_birth_identity", lambda *_args, **_kwargs: "fixture-birth")
    _write_blob_executor(tmp_path / "pack")
    task = _task_document("task-lost", "attempt-lost", "test.scope.blob")
    runtime = _ReconcilingRuntime(task, verdicts=[
        {"id": "task-lost", "status": "failed", "attempt_id": "replacement-attempt", "fence": 2}])
    attempt_base = tmp_path / "attempts"
    host = GenericPackHost(pack_roots=[tmp_path], client=runtime, attempt_base=attempt_base)
    host.discover()
    root = attempt_base / "task-lost-attempt-lost"

    _run_pending_attempt(host, task)

    # Another attempt owns the task now: this host's custody is unresolved and
    # the retained scratch is what lets the owner recover the record.
    assert root.is_dir()
    assert (root / "outputs" / "scratch.bin").read_bytes() == b"y" * 4096
    receipt = host.last_cleanup_receipt
    assert receipt["status"] == "uncertain"
    assert receipt["observed_exists"] is True
    assert receipt["bytes"] > 0
    assert "publication pending" in "; ".join(receipt["errors"])
    result = json.loads((root / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "failed"
    assert result["lease_diagnostic"]["category"] == "publication_owner_changed"


def test_lost_lease_during_reconciliation_keeps_recovery_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(generic_host, "process_birth_identity", lambda *_args, **_kwargs: "fixture-birth")
    _write_blob_executor(tmp_path / "pack")
    task = _task_document("task-mid", "attempt-mid", "test.scope.blob")
    runtime = _ReconcilingRuntime(task, verdicts=[
        # First readback: the attempt is still ours and unresolved, so the host
        # must not reclaim anything yet...
        {"id": "task-mid", "status": "running", "attempt_id": "attempt-mid", "fence": 1},
        # ...then the lease is lost mid-reconciliation: custody is unresolved.
        {"id": "task-mid", "status": "failed", "attempt_id": "replacement", "fence": 3},
    ])
    attempt_base = tmp_path / "attempts"
    host = GenericPackHost(pack_roots=[tmp_path], client=runtime, attempt_base=attempt_base)
    host.discover()
    root = attempt_base / "task-mid-attempt-mid"

    _run_pending_attempt(host, task)

    assert runtime.readbacks >= 2
    assert root.is_dir()
    assert (root / "outputs" / "scratch.bin").read_bytes() == b"y" * 4096
    assert host.last_cleanup_receipt["status"] == "uncertain"


def test_repeat_reclamation_admits_the_next_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(generic_host, "process_birth_identity", lambda *_args, **_kwargs: "fixture-birth")
    _write_blob_executor(tmp_path / "pack")
    attempt_base = tmp_path / "attempts"
    task1 = _task_document("task-again-1", "attempt-again-1", "test.scope.blob")
    runtime1 = _ReconcilingRuntime(task1, verdicts=[{"id": "task-again-1", "status": "failed"}])
    host = GenericPackHost(pack_roots=[tmp_path], client=runtime1, attempt_base=attempt_base)
    host.discover()
    terminals = []
    original_impl = host._run_task_impl

    def capture(*args, _terminal, **kwargs):
        terminals.append(_terminal)
        return original_impl(*args, _terminal=_terminal, **kwargs)

    monkeypatch.setattr(host, "_run_task_impl", capture)
    root1 = attempt_base / "task-again-1-attempt-again-1"

    _run_pending_attempt(host, task1, lease="lease-1")
    assert not root1.exists()

    # Reclaiming an attempt that is already gone is a plain repeat of the same
    # verification: no error, no second deletion and no drift in the spool.
    host._reclaim_settled_attempt_scratch(terminals[0])
    assert list(attempt_base.iterdir()) == []

    # The host keeps admitting work, and the next attempt's own scratch is
    # reclaimed the same way without resurrecting the earlier root.
    task2 = _task_document("task-again-2", "attempt-again-2", "test.scope.blob")
    runtime2 = _ReconcilingRuntime(task2, verdicts=[{"id": "task-again-2", "status": "cancelled"}])
    host.client = runtime2
    _run_pending_attempt(host, task2, lease="lease-2")

    assert not (attempt_base / "task-again-2-attempt-again-2").exists()
    assert not root1.exists()
    assert list(attempt_base.iterdir()) == []


def test_reclaim_keeps_caller_owned_and_sibling_attempt_roots(tmp_path, monkeypatch):
    monkeypatch.setattr(generic_host, "process_birth_identity", lambda *_args, **_kwargs: "fixture-birth")
    _write_blob_executor(tmp_path / "pack")
    attempt_base = tmp_path / "attempts"
    # Another attempt's root sits in the same spool: it is not this attempt's
    # scratch, so no reclaim may touch it.
    neighbour = attempt_base / "task-neighbour-attempt-neighbour"
    (neighbour / "outputs").mkdir(parents=True)
    (neighbour / "outputs" / "scratch.bin").write_bytes(b"n" * 1024)

    task = _task_document("task-own", "attempt-own", "test.scope.blob")
    runtime = _ReconcilingRuntime(task, verdicts=[{"id": "task-own", "status": "failed"}])
    host = GenericPackHost(pack_roots=[tmp_path], client=runtime, attempt_base=attempt_base)
    host.discover()

    _run_pending_attempt(host, task)

    assert not (attempt_base / "task-own-attempt-own").exists()
    assert (neighbour / "outputs" / "scratch.bin").read_bytes() == b"n" * 1024
    assert sorted(path.name for path in attempt_base.iterdir()) == [neighbour.name]

    # A caller-owned root is never host scratch, even once its verdict is
    # recorded: the caller keeps the spool and its receipt.
    caller_root = tmp_path / "caller-owned"
    runtime2 = _ReconcilingRuntime(task, verdicts=[{"id": "task-own", "status": "failed"}])
    host2 = GenericPackHost(pack_roots=[tmp_path], client=runtime2, attempt_root=caller_root)
    host2.discover()

    _run_pending_attempt(host2, task, lease="lease-2")

    assert (caller_root / "outputs" / "scratch.bin").read_bytes() == b"y" * 4096
    assert json.loads((caller_root / "result.json").read_text(encoding="utf-8"))["status"] == "failed"
    # The receipt keeps the caller-owned intent and, because the publication
    # was pending, records that custody was never the host's to settle.
    assert host2.last_cleanup_receipt["intended_disposition"] == "caller_owned"
    assert host2.last_cleanup_receipt["status"] != "deleted"
