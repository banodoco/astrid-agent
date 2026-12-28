"""LS-7.1 / astrid-dev#5289: a caller waiting on a result survives a real Runtime restart.

A Runtime that stops replies to a parked committed-snapshot wait with ``reason: shutdown``. That is a
disconnect, not a result: the caller must re-resolve the Runtime through the launcher's own bounded
rediscovery — a restart may bind a *different* port, so no cached endpoint may be reused — and resubscribe
to the same admitted task and cursor. Before LS-7.1 the SDK spent a fixed three-reconnect (~0.35 s) budget
and then failed the wait, which every real restart beats.

This uses the launcher (``astrid-runtime``) that owns the workspace, so the caller's reconnect goes through
production discovery: ``AstridClient.open_from_launcher`` / ``reconnect`` under ``ASTRID_RUNTIME_DATA_ROOT``.
"""

from __future__ import annotations

import hashlib
import socket
import threading
import time
from pathlib import Path

import pytest

from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
from astrid.sdk.client import AstridClient
from astrid.sdk.host_bootstrap import PACK_HOST_ACTOR
from astrid.sdk.invocation import _wait_for_kernel_task
from astrid_runtime_client import WorkspaceClient
from tests.helpers.runtime import use_runtime
from tests.integrations.test_generic_host_runtime_restart import _executor

pytestmark = pytest.mark.integration  # needs the Runtime checkout and its launcher

_REPO = Path(__file__).resolve().parents[2]


def test_caller_receives_its_result_across_a_runtime_restart(tmp_path, monkeypatch, owned_process_groups):
    runtime_root = use_runtime()
    from astrid_runtime import (
        BootstrapConfig,
        LocalRuntimeBoundary,
        RuntimePaths,
        SourceProfile,
        bootstrap,
        configure_workspace,
    )
    from astrid.sdk.remote import RemoteTasks

    # One launcher-owned workspace on an explicit data root; the SDK client resolves that same root
    # through ASTRID_RUNTIME_DATA_ROOT, so its reconnect re-runs production discovery rather than a mock.
    # Pin the installed identity so the daemon does not re-hash both source checkouts at every start: the
    # provenance capture is unrelated to the wait path here and would race the test's own checkout reads.
    monkeypatch.setenv("ASTRID_INSTALL_RELEASE", "0")
    monkeypatch.setenv("ASTRID_INSTALL_MANAGED_BY", "")
    paths = RuntimePaths.current(tmp_path / "home", data_root=tmp_path / "data")
    paths.ensure_support_dirs()
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(paths.app_support))
    config = BootstrapConfig(source_profile=SourceProfile("astrid", str(runtime_root), str(_REPO)))
    boundary = LocalRuntimeBoundary()
    owned_process_groups.add_cleanup(boundary.stop)
    configure_workspace(paths, boundary, config, mode="create",
                        realm_root=paths.realms_dir / "realm", realm_id="realm")
    first = bootstrap(paths, boundary, config)

    pack = tmp_path / "pack"
    _executor(pack)

    def host_for(result):
        client = RuntimeProtocolClient(
            result.endpoint, result.worker_credential_file.read_text().strip(),
            credential_file=result.worker_credential_file,
        )
        client.bind_local_runtime(paths.discovery_path)
        return GenericPackHost(pack_roots=[pack], executor_id=PACK_HOST_ACTOR, client=client,
                               max_concurrency=1, attempt_base=tmp_path / "attempts")

    # The capability has to be registered before the task is admitted; this host only registers, it never
    # serves, so the admitted task stays queued across the restart and is executed afterwards.
    host_before = host_for(first)
    record = host_before.discover()[0]
    host_before.register()

    caller = AstridClient.open_from_launcher(client_name="ls7-1", client_version="1",
                                             start_pack_host=False)
    try:
        assert caller.tasks.supports_wait()
        project = caller.projects.create(slug="restart", name="Restart", idempotency_key="restart-project")
        assert project.ok, project.error
        project_id = project.data.get("project_id") or project.data["id"]
        admitted = caller.tasks.create(project_id=project_id, capability=record.id, spec={},
                                       idempotency_key="restart-task", capability_digest=record.capability_digest)
        assert admitted.ok, admitted.error
        task_id = admitted.data.get("task_id") or admitted.data["id"]
        run_id = admitted.data["run_id"]

        reasons: list[str] = []
        status_reads: list[tuple[str, str]] = []
        parked = threading.Event()
        read_wait = RemoteTasks.wait
        read_status = WorkspaceClient.get_task

        def record_wait(self, waited_task_id, *, cursor=None, timeout_seconds=25.0):
            # The caller follows the task through the Runtime's own committed-snapshot wait; track exactly
            # when it is parked so the restart below interrupts a live subscription.
            parked.set()
            try:
                observed = read_wait(self, waited_task_id, cursor=cursor, timeout_seconds=timeout_seconds)
            finally:
                parked.clear()
            data = getattr(observed, "data", None)
            # A stopping Runtime answers a parked subscription with ``reason: shutdown``. A stop can also
            # end the read itself (its own socket close races the release), so record that as a disconnect:
            # both are the Runtime going away mid-wait, never a result.
            reasons.append(str(data["reason"]) if isinstance(data, dict) and "reason" in data
                           else "disconnect" if getattr(observed, "ok", True) is False else "unexpected")
            return observed

        def record_status(self, read_task_id):
            # A bare status read is the poll this no-poll wait path must never use.
            status_reads.append((threading.current_thread().name, read_task_id))
            return read_status(self, read_task_id)

        monkeypatch.setattr(RemoteTasks, "wait", record_wait)
        monkeypatch.setattr(WorkspaceClient, "get_task", record_status)

        outcome: dict[str, object] = {}

        def follow():
            try:
                raw, ok, attempt = _wait_for_kernel_task(
                    caller, task_id=task_id, run_id=run_id, timeout_seconds=90, poll_seconds=10,
                    read_managed_outputs=True, expects_outputs=True)
                outcome.update(raw=raw, ok=ok, attempt=attempt)
            except BaseException as exc:  # noqa: BLE001 - a repair failure is the result under test
                outcome["error"] = exc

        def caller_is_parked(timeout=30.0, settle=0.25):
            """Whether one committed-snapshot wait has been parked without returning for ``settle``.

            The Runtime answers a stopping owner to a subscription it already accepted, but refuses a
            request still in flight, so the caller must be parked in a wait before the owner is stopped.
            A refused request returns at once; a settled one proves the wait was accepted.
            """
            deadline = time.monotonic() + timeout
            since = None
            while time.monotonic() < deadline:
                if reasons and parked.is_set():
                    since = since or time.monotonic()
                    if time.monotonic() - since >= settle:
                        return True
                else:
                    since = None
                time.sleep(0.005)
            return False

        thread = threading.Thread(target=follow, name="ls7-1-caller", daemon=True)
        thread.start()
        try:
            # Stop the owner while the caller is parked, so the Runtime's stopping reply is what ends the
            # subscription. Reserving the old port forces the restart onto a different port.
            assert caller_is_parked(), "the caller never parked on a committed-snapshot wait"
            old_port = int(first.endpoint.rsplit(":", 1)[1])
            boundary.stop()
            with socket.socket() as reserved:
                reserved.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                reserved.bind(("127.0.0.1", old_port))
                second = bootstrap(paths, boundary, config)
            assert second.runtime_instance_id != first.runtime_instance_id
            assert second.endpoint != first.endpoint, "the restart reused the old port"

            host_after = host_for(second)
            host_after.register()
            try:
                served = host_after.run(once=True, poll_seconds=0.05, max_tasks=1)
            finally:
                host_after.shutdown()
            assert served, "the restarted Runtime never served the admitted task"

            thread.join(90)
            assert not thread.is_alive(), outcome
            assert "error" not in outcome, outcome
            assert outcome.get("ok"), outcome

            # The stop was a disconnect, not a result: the caller saw it, repaired, and resubscribed to the
            # same admitted task with no re-admission and no status poll. The terminal snapshot is the task's.
            assert reasons[0] == "changed", reasons
            assert any(reason in {"shutdown", "disconnect"} for reason in reasons[1:]), reasons
            assert not [who for who, _ in status_reads if who == "ls7-1-caller"], status_reads
            outputs = outcome["raw"]["managed_outputs"]
            answer = [row for row in outputs if row.get("output_port") == "answer"]
            assert len(answer) == 1, outputs
            # The executor writes exactly b"hello"; the caller must have the committed result, not a stand-in.
            assert answer[0]["object_id"] == "sha256:" + hashlib.sha256(b"hello").hexdigest(), answer
        finally:
            thread.join(5)
    finally:
        host_before.shutdown()
