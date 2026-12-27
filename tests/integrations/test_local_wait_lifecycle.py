"""Plan 55. Qualify negotiated CPU task waits with a real worker and SDK."""
from __future__ import annotations

import json
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
from astrid.sdk.client import AstridClient
from astrid.sdk.host_bootstrap import PACK_HOST_ACTOR
from astrid.sdk.invocation import _wait_for_kernel_task
from astrid_runtime_client import WorkspaceClient
from astrid_runtime_client.contract_metadata import SCHEMA_DIGEST
from tests.integrations.test_generic_host_runtime_restart import _lease_executor

pytestmark = pytest.mark.integration


@contextmanager
def _parked_worker(tmp_path, real_runtime, monkeypatch, *, capacity=1, checkpoint=False):
    script = "from pathlib import Path; import json; "
    if checkpoint:
        script += ("p=Path('{out}').parent/'.astrid-progress.json'; "
                   "p.write_text(json.dumps(dict(phase='complete',percent=100))); ")
    script += "Path('{out}/answer.txt').write_text('recorded')"
    pack = tmp_path / "pack"
    _lease_executor(pack, script)
    daemon = real_runtime(tmp_path / "realm", support_root=tmp_path / "support")
    client = RuntimeProtocolClient(daemon.endpoint, daemon.worker_credential_path.read_text().strip(),
                                   credential_file=daemon.worker_credential_path)
    host = GenericPackHost(pack_roots=[pack], executor_id=PACK_HOST_ACTOR, client=client,
                           max_concurrency=capacity, attempt_base=tmp_path / "attempts")
    record = host.discover()[0]
    host.register()
    assert host._uses_task_waits()
    assert daemon.service.health()["schema_digest"] == SCHEMA_DIGEST
    # Neither a claim nor orderly shutdown should require a maintenance tick.
    monkeypatch.setattr(host, "_pack_refresh_delay", lambda: 25.0)
    condition = daemon.service.store._committed_changes.condition
    original = condition.wait
    entered = threading.Event()
    parked = set()

    def park(seconds):
        parked.add(threading.current_thread())
        if len(parked) >= capacity:
            entered.set()
        return original(seconds)

    monkeypatch.setattr(condition, "wait", park)
    transport = WorkspaceClient._request
    requests, heartbeats = [], []
    renewal_at = None

    def wire(self, method, path, **kwargs):
        nonlocal renewal_at
        requests.append((threading.current_thread(), path.split("?")[0]))
        heartbeat = path.endswith("/heartbeat")
        if heartbeat:
            heartbeats.append((json.loads(kwargs["body"]).get("progress"),
                               datetime.now(timezone.utc), renewal_at))
        response = transport(self, method, path, **kwargs)
        if path == "/v1/tasks/claim" or heartbeat:
            body = json.loads(response[2])
            expiry = (body["data"] if heartbeat else body)["lease_expires_at"]
            # Reserve half each acknowledged lease. A slower test machine may
            # legitimately reach this deadline while the command is running.
            now = datetime.now(timezone.utc)
            renewal_at = now + (datetime.fromisoformat(expiry.replace("Z", "+00:00")) - now) / 2
        return response

    monkeypatch.setattr(WorkspaceClient, "_request", wire)
    errors, results = [], []

    def serve():
        try:
            # Exercise the serving loop without scheduling provider maintenance.
            results.extend(host._run_claim_loop(once=False, poll_seconds=10.0, max_tasks=capacity))
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=serve, name="local-worker", daemon=True)
    thread.start()
    try:
        assert entered.wait(12), errors
        assert not any(path == "/v1/tasks/claim" for _, path in requests)
        yield SimpleNamespace(daemon=daemon, host=host, thread=thread, errors=errors,
                              results=results, record=record, requests=requests, heartbeats=heartbeats)
    finally:
        daemon.service.close_task_waits()
        host.shutdown()
        thread.join(8)


@pytest.mark.parametrize("capacity", [1, 2])
def test_shutdown_releases_parked_workers(tmp_path, real_runtime, monkeypatch, capacity):
    with _parked_worker(tmp_path, real_runtime, monkeypatch, capacity=capacity) as run:
        run.host.shutdown()
        run.thread.join(1)
        assert not run.thread.is_alive()
        assert not run.errors and not run.results
        assert not any(path == "/v1/tasks/claim" for _, path in run.requests)


def test_host_and_sdk_consume_committed_snapshots(tmp_path, real_runtime, monkeypatch):
    checkpoint = False
    with _parked_worker(tmp_path, real_runtime, monkeypatch, checkpoint=checkpoint) as run:
        daemon, service = run.daemon, run.daemon.service
        with AstridClient.open(endpoint=daemon.endpoint, credential=daemon.credential_path,
                               realm_id=service.realm["id"], actor_id="owner", client_name="ls7-cpu",
                               client_version="1", protocol_version="workspace.v1") as sdk:
            assert sdk.tasks.supports_wait()
            project = sdk.projects.create(slug="local", name="Local", idempotency_key="test-project")
            assert project.ok, project.error
            project_id = project.data.get("project_id") or project.data["id"]
            commits = []
            service.store.conn.set_trace_callback(lambda sql: commits.append(sql) if sql == "COMMIT" else None)
            try:
                admitted = sdk.tasks.create(project_id=project_id, capability=run.record.id, spec={},
                                            idempotency_key="local-job", capability_digest=run.record.capability_digest)
                assert admitted.ok, admitted.error
                task_id = admitted.data.get("task_id") or admitted.data["id"]
                raw, ok, attempt_id = _wait_for_kernel_task(
                    sdk, task_id=task_id, run_id=admitted.data["run_id"], timeout_seconds=30,
                    poll_seconds=10, read_managed_outputs=True, expects_outputs=True)
                assert ok and attempt_id, raw.get("error")
                run.thread.join(8)
                assert not run.thread.is_alive() and not run.errors, run.errors
            finally:
                service.store.conn.set_trace_callback(None)
            assert len(run.results) == 1
            progress = [value for value, _, _ in run.heartbeats if value is not None]
            assert progress == ([{"phase": "complete", "percent": 100}] if checkpoint else [])
            for value, sent, due in run.heartbeats:
                if value is None:
                    assert due is not None and sent >= due, "premature lease renewal"
            assert len(commits) == 3 + len(run.heartbeats)
            paths = [path for _, path in run.requests]
            assert paths.count("/v1/tasks/claim") == 1
            assert sum(path.endswith("/heartbeat") for path in paths) == len(run.heartbeats)
            assert f"/v1/tasks/{task_id}/wait" in paths
            caller = threading.current_thread()
            assert not any(t is caller and path in {f"/v1/tasks/{task_id}", f"/v1/tasks/{task_id}/managed-outputs"}
                           for t, path in run.requests)
            state = service._task_resource(service.store.get_task(task_id))
            assert state["state"] == "succeeded"
            assert state.get("progress") == ({"phase": "complete", "percent": 100} if checkpoint else None)
            answers = [row for row in raw["managed_outputs"] if row["output_port"] == "answer"]
            assert len(answers) == 1
            assert service.cas.read(answers[0]["object_id"].removeprefix("sha256:")) == b"recorded"
