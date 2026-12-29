"""CT-6: publish verified results before reset, retaining exact pod custody.

The host runs its real task/receipt lifecycle. Its CPU child boundary invokes
the real machine job seam; only the provider, pod transport and Runtime are fake.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from astrid.core.execution import generic_host, machine_run
from astrid.core.execution.machine_run import run_on_machine
from astrid.packs.runpod import failure_receipt, remote_placement as rp
from astrid.packs.runpod import machine as rm
from astrid.packs.runpod.worker_owner import RunPodWorkerOwnerError
from tests.packs.runpod.test_generation_preparation import retained as retained  # noqa: F401
from tests.packs.runpod.test_machine import _claim_machine, machine_case as machine_case  # noqa: F401
from tests.packs.runpod.test_remote_placement import sources as sources  # noqa: F401
from tests.packs.runpod.test_target_selection import case as case  # noqa: F401
from tests.packs.runpod.test_warm_session import (  # noqa: F401
    lease_selection_case as lease_selection_case, small_lease as small_lease,
)
from tests.test_generic_host_result_json import (
    _assert_artifact, _legacy_output, _read_result, host_case as host_case,  # noqa: F401
)


@pytest.fixture(autouse=True)
def _arming_clock(machine_case, monkeypatch):
    # M6 arming derives remaining lifetime from wall time, but the offline
    # fixture's paid deadline is on its simulated clock. Point only the
    # placement module's time view at that clock; global time is untouched.
    simulated = SimpleNamespace(**vars(time))
    simulated.time = machine_case.clock
    monkeypatch.setattr(rp, "time", simulated)


@pytest.fixture
def deferred_case(machine_case, host_case, tmp_path, monkeypatch):
    c, host = machine_case, host_case
    _claim_machine(c)
    events, attempt = [], {}
    c.host_case, c.events, c.terminal = host, events, attempt
    producer = tmp_path / "pod-producer"
    _legacy_output(host, producer)
    produced = {name: (producer / name).read_bytes() for name in ("answer.txt", "manifest.json")}

    def generate(_command):
        root = c.pod.active_job["run_dir"]
        c.pod.files[f"{root}/progress.json"] = b'{"phase": "fetch"}'
        c.pod.files.update({f"{root}/out/{name}": data for name, data in produced.items()})
        files = {name: {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                 for name, data in produced.items()}
        body = (json.dumps({"schema_version": 1, "files": files}, sort_keys=True) + "\n").encode()
        c.pod.files[f"{root}/out/{rp.MANIFEST_NAME}"] = body
        return (f'{rp.RESULT_MARK}{{"status": "succeeded"}}\n'
                f"{rp.MANIFEST_MARK}{hashlib.sha256(body).hexdigest()}\n")

    monkeypatch.setattr(c.pod, "_generate", generate)
    poll = c.pod.job_poll
    monkeypatch.setattr(c.pod, "job_poll", lambda job_id: {**poll(job_id), "pid": 12345})
    selected = SimpleNamespace(lifecycle=None, paid=None, for_host=lambda *a, **k: c.machine)
    monkeypatch.setattr(machine_run, "resolve_machine", lambda *_: pytest.fail("second machine lookup"))
    monkeypatch.setattr(failure_receipt, "failures_root", lambda: tmp_path / "failures")
    monkeypatch.setenv("ASTRID_MACHINE_POLL_SECONDS", "0")
    context = SimpleNamespace(get=lambda **k: c.adapter, begin=lambda *a: None, done=lambda *a: None)
    run_task_impl = host.host._run_task_impl

    def capture_attempt(*args, **kwargs):
        attempt["state"] = kwargs["_terminal"]
        return run_task_impl(*args, **kwargs)

    monkeypatch.setattr(host.host, "_run_task_impl", capture_attempt)

    def execute(_record, _inputs, output_root, _attempt, **kwargs):
        job = c.job()
        return host.host._run_machine_job(
            SimpleNamespace(id="vibecomfy.run"),
            {"generation_intent": {"metadata": {"model": "cpu-image", "mode": "t2i"}}},
            job.policy, (context, selected), dict(job.inputs),
            root=host.root, output_root=output_root, cancelled=kwargs["cancelled"],
            cancel_signal=None, task_id="task-result", attempt_id="attempt-result", fence=3,
            terminal=attempt["state"],
        )

    monkeypatch.setattr(host.host, "_run_command_definition", execute)
    canonical = c.adapter.placement._canonical_installed

    def verify(*args, **kwargs):
        result = canonical(*args, **kwargs)
        events.append("installation_verified")
        return result

    monkeypatch.setattr(c.adapter.placement, "_canonical_installed", verify)
    fetch = c.machine.fetch

    def collect(*args, **kwargs):
        result = fetch(*args, **kwargs)
        events.append("outputs_verified")
        return result

    monkeypatch.setattr(c.machine, "fetch", collect)
    settle, fail = host.runtime.settle, host.runtime.fail

    def publish(task_id, lease_token, **payload):
        result = settle(task_id, lease_token, **payload)
        host.task["task"]["status"] = "completed"
        c.published = copy.deepcopy(payload)
        events.append("settled")
        return result

    def publish_failure(task_id, lease_token, error, **kwargs):
        result = fail(task_id, lease_token, error, **kwargs)
        host.task["task"]["status"] = "failed"
        events.append("failed")
        return result

    monkeypatch.setattr(host.runtime, "settle", publish)
    monkeypatch.setattr(host.runtime, "fail", publish_failure)
    reset = c.machine._reset

    def cleanup(*args, **kwargs):
        events.append("reset_started")
        c.reset_recorded = attempt["state"].get("recorded")
        c.reset_lease_state = c.read()["lease"]["state"]
        receipt = host.root / "result.json"
        c.receipt_before_reset = json.loads(receipt.read_text()) if receipt.exists() else None
        return reset(*args, **kwargs)

    monkeypatch.setattr(c.machine, "_reset", cleanup)
    return c


def _run_host(c):
    return c.host_case.host.run_task(c.host_case.task, lease_token="lease-result")


def _assert_published_result(c, settlement):
    host = c.host_case
    receipt = _read_result(host, "succeeded")
    _assert_artifact(receipt)
    assert receipt["raw_result"] == c.published["result"] == host.runtime.settlements[0][2]["result"]
    assert receipt["publication"] == {"status": "settled", "receipt": settlement, "effect": None}
    assert c.receipt_before_reset["raw_result"] == receipt["raw_result"]
    assert (host.root / "outputs" / "manifest.json").read_bytes() == host.legacy_bytes
    assert (host.root / "outputs" / "answer.txt").read_bytes() == b"complete output\n"
    assert "machine_finalizer" not in json.dumps(receipt)
    assert not host.runtime.failures


def test_task_settles_before_reset_starts(deferred_case):
    c = deferred_case
    settlement = _run_host(c)

    assert c.events[-3:] == ["outputs_verified", "settled", "reset_started"]
    assert c.events.index("installation_verified") < c.events.index("settled")
    assert "installation_verified" not in c.events[c.events.index("settled"):]
    assert c.reset_recorded is True and c.reset_lease_state == "active"
    assert c.read()["lease"]["state"] == "idle"
    assert [reset["ok"] for reset in c.pod.resets] == [True, True]
    assert [kind for kind, _ in c.active] == ["begin", "done"]
    _assert_published_result(c, settlement)


def test_reset_failure_after_settlement_releases_and_records(deferred_case):
    c = deferred_case
    c.pod.fail_jobs = {"--run-dir"}
    settlement = _run_host(c)

    assert c.events[-2:] == ["settled", "reset_started"]
    assert c.reset_recorded is True and c.reset_lease_state == "active"
    assert [reset["ok"] for reset in c.pod.resets] == [True, False]
    record = c.read()
    assert record["state"] == "cleanup_complete"
    assert record["lease"]["ended"] == "reset_failed"
    assert record["lease"]["job"]["state"] == "exited"
    assert c.deletes == ["pod-1"]
    _assert_published_result(c, settlement)


def test_no_second_job_is_admitted_until_reset_finishes(deferred_case, monkeypatch):
    c = deferred_case
    entered, finish = threading.Event(), threading.Event()
    reset = c.machine._reset

    def blocked_reset(*args, **kwargs):
        entered.set()
        if not finish.wait(30):
            raise TimeoutError("test did not release reset")
        return reset(*args, **kwargs)

    monkeypatch.setattr(c.machine, "_reset", blocked_reset)
    with ThreadPoolExecutor(max_workers=1) as workers:
        run = workers.submit(_run_host, c)
        try:
            assert entered.wait(30)
            assert len(c.host_case.runtime.settlements) == 1
            assert c.host_case.task["task"]["status"] == "completed"
            assert c.terminal["state"]["recorded"] is True
            assert c.read()["lease"]["state"] == "active"
            assert [kind for kind, _ in c.active] == ["begin"]
            jobs = list(c.pod.job_log)
            with pytest.raises(RunPodWorkerOwnerError, match="prevents admission"):
                c.machine.claim(c.job(2))
            assert c.pod.job_log == jobs and c.creates == 1
        finally:
            finish.set()
        settlement = run.result(timeout=30)
    assert c.read()["lease"]["state"] == "idle"
    _assert_published_result(c, settlement)
    # The next job now reuses the same pod and still performs its own reset.
    c.machine.defer_cleanup(lambda finalizer: finalizer(True))
    job = c.job(3)
    run_on_machine(c.machine, job, destination=job.scratch / "outputs", cancelled=lambda: False)
    assert [reset["ok"] for reset in c.pod.resets] == [True, True, True]
    assert c.read()["lease"]["state"] == "idle" and c.creates == 1


def test_failed_job_is_verified_and_published_before_reset(deferred_case):
    c = deferred_case
    c.pod.fail_jobs = {" generate cpu-image "}
    with pytest.raises(rm.MachineError):
        _run_host(c)

    assert c.events[-3:] == ["installation_verified", "failed", "reset_started"]
    assert c.reset_recorded is True and c.reset_lease_state == "active"
    assert c.read()["lease"]["last_job"]["outcome"] == "failed"
    assert c.read()["lease"]["state"] == "idle" and c.deletes == []
    assert [reset["ok"] for reset in c.pod.resets] == [True, True]
    assert len(c.host_case.runtime.failures) == 1 and not c.host_case.runtime.settlements
    assert _read_result(c.host_case, "failed")["ok"] is False


def test_corrupt_output_fails_before_publication_and_releases(deferred_case):
    c = deferred_case
    c.pod.corrupt_get = "answer.txt"
    with pytest.raises(rm.DigestMismatch):
        _run_host(c)

    assert "outputs_verified" not in c.events and "settled" not in c.events
    assert "reset_started" not in c.events
    assert c.events[-1] == "failed"
    assert c.read()["state"] == "cleanup_complete"
    assert c.read()["lease"]["ended"] == "output_digest_mismatch"
    assert c.deletes == ["pod-1"] and not c.host_case.runtime.settlements
    assert len(c.host_case.runtime.failures) == 1


def test_unconfirmed_publication_releases_exact_pod_without_reset(machine_case):
    c = machine_case
    _claim_machine(c)
    pending = []
    c.machine.defer_cleanup(pending.append)
    job = c.job()
    run_on_machine(c.machine, job, destination=job.scratch / "outputs", cancelled=lambda: False)
    assert len(pending) == 1 and c.read()["lease"]["state"] == "active"
    assert len(c.pod.resets) == 1

    pending[0](False)
    assert c.read()["state"] == "cleanup_complete"
    assert c.read()["lease"]["ended"] == "settlement_unverified"
    assert c.deletes == ["pod-1"] and len(c.pod.resets) == 1
    pending[0](True)
    assert c.deletes == ["pod-1"] and len(c.pod.resets) == 1


def test_unknown_settlement_releases_before_exact_publication_replay(deferred_case, monkeypatch):
    c, calls = deferred_case, []
    host = c.host_case
    host.task["task"].update(status="running", runtime_epoch=7)
    heartbeat = host.runtime.heartbeat

    def renew(task_id, lease_token, **kwargs):
        heartbeat(task_id, lease_token, **kwargs)
        return SimpleNamespace(task_id=task_id, lease_id=lease_token, attempt_id=kwargs["attempt_id"],
                               fence=kwargs["fence"], runtime_epoch=7,
                               lease_expires_at="2099-01-01T00:00:00+00:00")

    monkeypatch.setattr(host.runtime, "heartbeat", renew)
    monkeypatch.setattr(generic_host, "_TERMINAL_RECONCILE_POLL_SECONDS", 0.01)
    publish = host.runtime.settle
    replay_started, allow_replay = threading.Event(), threading.Event()

    def uncertain(*args, **kwargs):
        calls.append(copy.deepcopy((args, kwargs)))
        if len(calls) == 1:
            raise TimeoutError("settlement reply unavailable")
        replay_started.set()
        if not allow_replay.wait(10):
            raise TimeoutError("test did not release publication replay")
        return publish(*args, **kwargs)

    monkeypatch.setattr(host.runtime, "settle", uncertain)
    try:
        with pytest.raises(TimeoutError, match="settlement reply unavailable"):
            _run_host(c)
        assert replay_started.wait(5)
        assert c.read()["state"] == "cleanup_complete"
        assert c.read()["lease"]["ended"] == "settlement_unverified"
        assert c.deletes == ["pod-1"] and len(c.pod.resets) == 1
        assert "reset_started" not in c.events and not host.runtime.settlements
        assert "machine_finalizer" not in c.terminal["state"]
    finally:
        allow_replay.set()
        for owner in list(host.host._reconciliation_owners.values()):
            owner.join(timeout=5)
    assert not host.host._reconciliation_owners
    assert len(calls) == 2 and calls[0] == calls[1]
    assert len(host.runtime.settlements) == 1 and not host.runtime.failures
    receipt = _read_result(host, "succeeded")
    _assert_artifact(receipt)
    assert receipt["raw_result"] == calls[0][1]["result"] == host.runtime.settlements[0][2]["result"]
    assert receipt["publication"]["status"] == "settled"
    assert c.deletes == ["pod-1"] and len(c.pod.resets) == 1


def test_deferred_reset_cannot_extend_original_paid_limit(machine_case):
    c = machine_case
    _claim_machine(c)
    pending = []
    c.machine.defer_cleanup(pending.append)
    job = c.job()
    run_on_machine(c.machine, job, destination=job.scratch / "outputs", cancelled=lambda: False)
    record = c.read()
    # Expire the original authority without running the independent watchdog.
    c.clock.now = record["lease"]["paid_expires_at"] + 1
    pending[0](True)
    assert c.read()["state"] == "cleanup_complete"
    assert c.read()["lease"]["ended"] == "reset_failed"
    assert c.read()["lease"]["paid_expires_at"] == record["lease"]["paid_expires_at"]
    assert c.deletes == ["pod-1"] and len(c.pod.resets) == 1


def test_failed_finalizer_registration_does_not_strand_lease(machine_case):
    c = machine_case
    _claim_machine(c)

    def broken_registration(_finalizer):
        raise RuntimeError("registration failed")

    c.machine.defer_cleanup(broken_registration)
    job = c.job()
    with pytest.raises(RuntimeError, match="registration failed"):
        run_on_machine(c.machine, job, destination=job.scratch / "outputs", cancelled=lambda: False)
    assert c.read()["state"] == "cleanup_complete"
    assert c.read()["lease"]["ended"] == "settlement_unverified"
    assert c.deletes == ["pod-1"] and len(c.pod.resets) == 1


def test_release_race_reserves_verification_and_deferred_reset_once(machine_case, monkeypatch):
    c = machine_case
    _claim_machine(c)
    job = c.job()
    entered, finish = threading.Event(), threading.Event()
    pending, leases = [], []
    c.machine.defer_cleanup(pending.append)
    release = c.machine._release_impl

    def verifying(lease, *args, **kwargs):
        leases.append(lease)
        entered.set()
        assert finish.wait(20)
        return release(lease, *args, **kwargs)

    monkeypatch.setattr(c.machine, "_release_impl", verifying)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(run_on_machine, c.machine, job,
                              destination=job.scratch / "outputs", cancelled=lambda: False)
        try:
            assert entered.wait(20)
            c.machine.release(leases[0], False, failure=rm.MachineError("late cancellation"))
            assert len(leases) == 1 and not pending
        finally:
            finish.set()
        running.result(timeout=20)
    assert len(pending) == 1 and c.read()["lease"]["state"] == "active"
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(pending[0], [True, True]))
    assert [reset["ok"] for reset in c.pod.resets] == [True, True]
    assert c.read()["lease"]["state"] == "idle" and c.deletes == []
    assert [kind for kind, _ in c.active] == ["begin", "done"]


def test_claimed_legacy_machine_carries_host_identity_before_deferred_reset(machine_case, monkeypatch):
    from astrid.core.execution.guards import ExecutionGuardPolicy

    c = machine_case
    _claim_machine(c)
    monkeypatch.setenv("ASTRID_MACHINE_POLL_SECONDS", "0")
    job = c.job()
    selected = machine_run.resolve_machine("runpod")
    owner = SimpleNamespace(get=lambda **kwargs: c.adapter, begin=lambda *args: None, done=lambda *args: None)
    canonical = job.scratch.parent / "canonical"
    terminal = {"machine_input_baseline": ExecutionGuardPolicy().immutable_input_baseline(canonical)}
    task = {"project_id": "project", "generation_intent": {"metadata": {
        "model": job.entry, "mode": job.mode, "align": "check", "code_approvals": []}}}
    generic_host.GenericPackHost._run_machine_job_in_scope(
        SimpleNamespace(), SimpleNamespace(id="vibecomfy.run"), task, job.policy, (owner, selected),
        job.inputs, root=job.scratch, output_root=job.scratch / "outputs", cancelled=lambda: False,
        cancel_signal=None, task_id=job.task_id, attempt_id=job.attempt_id, fence=4, terminal=terminal)
    try:
        body = json.loads((job.scratch / "machine" / rm.JOB_NAME).read_text())
        assert body["admission"]["fence"] == 4 and body["admission"]["placement_class"] == "runpod"
        assert body["admission"]["requirements"]["engine"] == "comfyui"
        assert body["align"] == "check" and body["attempt_identity"] == job.attempt_id
        assert body["admission"]["input_identity"]["python"] == hashlib.sha256(
            (canonical / "workflow.py").read_bytes()).hexdigest()
        assert c.read()["lease"]["state"] == "active"
    finally:
        terminal["machine_finalizer"](True)
    assert c.read()["lease"]["state"] == "idle" and c.creates == 1
