"""RN-8: use Runtime's lease policy and expose the accepted renewal's bounds."""
from __future__ import annotations

import inspect
import json
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from astrid.core.execution import generic_host
from astrid_runtime_client import ApiError, WorkspaceClient
from tests.core.execution.test_lease_pump_logging_rn7 import (
    _ack, _capture_lease_logs, _hold_executor_until, lease_pump_case,
)
from tests.test_generic_host_result_json import _success_boundary, host_case


@pytest.mark.parametrize("remaining", [None, 0.05, 30.0])
def test_host_heartbeat_uses_server_lease_and_bounded_transport(monkeypatch, remaining):
    calls = []

    class Generated:
        def __init__(self, *_args, timeout=30.0):
            self.timeout = timeout

        def health(self):
            return {"runtime_epoch": 7}

        def heartbeat_attempt(self, attempt_id, **payload):
            calls.append((attempt_id, payload, self.timeout))
            return payload

    monkeypatch.setattr("astrid_runtime_client.WorkspaceClient", Generated)
    client = generic_host.RuntimeProtocolClient("http://127.0.0.1:8765", "test-worker")
    client._attempt_runtime_epochs["attempt-rn8"] = 7
    original_timeout = client.generated.timeout
    deadline = None if remaining is None else time.monotonic() + remaining

    client.heartbeat("task-rn8", "lease-rn8", attempt_id="attempt-rn8", fence=3,
                     progress={"phase": "encoding"}, deadline=deadline)

    assert len(calls) == 1
    attempt_id, payload, timeout = calls[0]
    assert attempt_id == "attempt-rn8"
    assert "lease_seconds" not in payload
    assert payload["runtime_epoch"] == 7 and payload["fence"] == 3
    assert payload["progress"] == {"phase": "encoding"}
    assert 0 < timeout <= client.execution_policy.authority_window_seconds / 150
    if remaining is not None:
        assert timeout <= remaining
    assert client.generated.timeout == original_timeout


def test_generated_heartbeat_has_no_client_lease_duration(monkeypatch):
    assert "lease_seconds" not in inspect.signature(WorkspaceClient.heartbeat_attempt).parameters
    client = WorkspaceClient("http://127.0.0.1:8765", "test-worker")
    requests = []

    def request(method, path, **kwargs):
        requests.append((method, path, json.loads(kwargs["body"])))
        return 200, {}, b'{"data":{},"receipt":{}}'

    monkeypatch.setattr(client, "_request", request)
    client.heartbeat_attempt("attempt-rn8", lease_id="lease-rn8", fence=3,
                             runtime_epoch=7, idempotency_key="heartbeat-rn8")

    assert requests == [("POST", "/v1/attempts/attempt-rn8/heartbeat",
                         {"lease_id": "lease-rn8", "fence": 3, "runtime_epoch": 7})]


def test_ack_logs_effective_attempt_deadline_and_exact_lease_expiry(
    lease_pump_case, monkeypatch, capsys,
):
    case = lease_pump_case
    deadline = datetime.now(timezone.utc) + timedelta(minutes=10)
    case.task["task"]["deadline_at"] = deadline.isoformat()
    expiry = (datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()

    def heartbeat(*args, **kwargs):
        result = _ack(*args, **kwargs)
        result.lease_expires_at = expiry
        return result

    monkeypatch.setattr(case.runtime, "heartbeat", heartbeat)
    rows, ack_seen = _capture_lease_logs(monkeypatch, "heartbeat_acknowledged")
    _success_boundary(case, monkeypatch)
    _hold_executor_until(case.host, ack_seen)
    result = case.host.run_task(case.task, lease_token="lease-result")

    assert result["task"]["status"] == "completed"
    acknowledgements = [row for row in rows if row["category"] == "heartbeat_acknowledged"]
    assert acknowledgements
    for row in acknowledgements:
        assert row["lease_expires_at"] == expiry
        assert abs((datetime.fromisoformat(row["deadline_at"]) - deadline).total_seconds()) < 0.1
        assert 0 < row["deadline_remaining_seconds"] <= 600
    stderr = capsys.readouterr().err
    serialized = [json.loads(line.removeprefix("generic host: lease-pump "))
                  for line in stderr.splitlines() if line.startswith("generic host: lease-pump ")]
    assert any(row.get("lease_expires_at") == expiry and row.get("deadline_at")
               for row in serialized if row["category"] == "heartbeat_acknowledged")
    assert "lease-result" not in stderr


def test_deadline_diagnostics_failure_cannot_stop_renewal(lease_pump_case, monkeypatch):
    case = lease_pump_case
    renewed = threading.Event()

    def heartbeat(*args, **kwargs):
        result = _ack(*args, **kwargs)
        renewed.set()
        return result

    def broken_log(**_kwargs):
        raise OSError("test diagnostic sink unavailable")

    monkeypatch.setattr(case.runtime, "heartbeat", heartbeat)
    monkeypatch.setattr(generic_host, "log_lease_diagnostic", broken_log)
    _success_boundary(case, monkeypatch)
    _hold_executor_until(case.host, renewed)

    result = case.host.run_task(case.task, lease_token="lease-result")

    assert renewed.is_set()
    assert result["task"]["status"] == "completed"


class _LoadedRuntime:
    """FakeRuntime facade whose store mutex is shared by reads, writes and load.

    The real Runtime serializes task reads and heartbeat mutations behind one
    store lock; unrelated requests (render input serving) can hold it long
    enough to starve a renewal. ``LEASE`` scales the production 30 s lease down
    while the host keeps its 0.05 s poll.
    """

    LEASE = 0.6

    def __init__(self, runtime, *, hold_seconds, period_seconds,
                 dark_after_acks=None, dark_hold_seconds=0.0):
        self.runtime = runtime
        self._original_fail = runtime.fail
        self.mutex = threading.Lock()
        self.hold_seconds = hold_seconds
        self.period_seconds = period_seconds
        self.dark_after_acks = dark_after_acks
        self.dark_hold_seconds = dark_hold_seconds
        self.dark_done = False
        self.lease_started = time.monotonic()
        self.lease_expiry = self.lease_started + self.LEASE
        self.acks = []          # (monotonic_acquired, lock_wait_seconds, held_seconds)
        self.ack_walls = []     # wall-clock ISO stamp recorded inside the same hold
        self.expired = []       # (monotonic, lease_expiry) for fenced heartbeats
        self.read_waits = []    # store-lock wait paid by task reads
        self._stop = threading.Event()
        self._dark_request = threading.Event()
        self._dark_acquired = threading.Event()
        self._thread = threading.Thread(
            target=self._load_loop, name="astrid-test-store-load", daemon=True)

    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=5)
        assert not self._thread.is_alive()

    def _load_loop(self):
        while not self._stop.is_set():
            if self.dark_after_acks is not None and not self.dark_done:
                if not self._dark_request.wait(0.01):
                    continue
                if not self.mutex.acquire(timeout=1.0):
                    continue
                try:
                    self.dark_done = True
                    self._dark_acquired.set()
                    time.sleep(self.dark_hold_seconds)
                finally:
                    self.mutex.release()
                return
            if not self.mutex.acquire(timeout=0.5):
                continue
            try:
                time.sleep(self.hold_seconds)
            finally:
                self.mutex.release()
            self._stop.wait(self.period_seconds)

    def task(self, task_id):
        wait_started = time.monotonic()
        with self.mutex:
            self.read_waits.append(time.monotonic() - wait_started)
            snapshot = self.runtime.tasks[task_id]
        if (self.dark_after_acks is not None and not self.dark_done
                and len(self.acks) >= self.dark_after_acks):
            # Hand the store to the load thread between this read and the
            # renewal that follows it, so the heartbeat is the stalled request.
            self._dark_request.set()
            if not self._dark_acquired.wait(2.0):
                raise TimeoutError("test load thread did not take the runtime store")
        return snapshot

    def heartbeat(self, task_id, lease_token, *, attempt_id, fence, progress=None):
        wait_started = time.monotonic()
        with self.mutex:
            wait = time.monotonic() - wait_started
            held_started = time.monotonic()
            now = time.monotonic()
            if now > self.lease_expiry:
                self.expired.append((now, self.lease_expiry))
                raise ApiError(409, "lease_fenced", "attempt lease has expired")
            self.lease_expiry = now + self.LEASE
            result = _ack(task_id, lease_token, attempt_id=attempt_id, fence=fence)
            result.lease_expires_at = (datetime.now(timezone.utc)
                                       + timedelta(seconds=self.LEASE)).isoformat()
            self.acks.append((now, wait, time.monotonic() - held_started))
            self.ack_walls.append(datetime.now(timezone.utc).isoformat())
            return result

    def fail(self, task_id, lease_token, error, **kwargs):
        record = self._original_fail(task_id, lease_token, error, **kwargs)
        self.runtime.tasks[task_id]["task"]["status"] = "failed"
        return record


def _install_loaded_runtime(case, monkeypatch, **load):
    loaded = _LoadedRuntime(case.runtime, **load)
    monkeypatch.setattr(generic_host, "_LEASE_POLL_SECONDS", 0.05)
    monkeypatch.setattr(case.runtime, "task", loaded.task)
    monkeypatch.setattr(case.runtime, "heartbeat", loaded.heartbeat)
    monkeypatch.setattr(case.runtime, "fail", loaded.fail)
    return loaded


def _max_ack_gap(loaded):
    stamps = [loaded.lease_started, *(ack[0] for ack in loaded.acks)]
    return max(later - earlier for earlier, later in zip(stamps, stamps[1:]))


def test_render_keeps_lease_while_unrelated_requests_hold_runtime_lock(
    lease_pump_case, monkeypatch,
):
    case = lease_pump_case
    loaded = _install_loaded_runtime(
        case, monkeypatch, hold_seconds=0.15, period_seconds=0.2).start()
    rows, _signal = _capture_lease_logs(monkeypatch)
    _success_boundary(case, monkeypatch)
    boundary = case.host._run_command_definition

    def execute(*args, **kwargs):
        time.sleep(1.5)
        return boundary(*args, **kwargs)

    monkeypatch.setattr(case.host, "_run_command_definition", execute)
    try:
        result = case.host.run_task(case.task, lease_token="lease-result")
    finally:
        loaded.stop()

    assert result["task"]["status"] == "completed"
    assert not loaded.expired
    assert not case.runtime.failures
    assert len(loaded.acks) >= 5, loaded.acks
    max_gap = _max_ack_gap(loaded)
    assert max_gap < loaded.LEASE, (max_gap, loaded.acks)
    acknowledged = [row for row in rows if row["category"] == "heartbeat_acknowledged"]
    assert len(acknowledged) >= 5, acknowledged
    assert any(row["wait_seconds"] >= 0.05 for row in acknowledged), acknowledged
    assert all(row["last_acknowledged_heartbeat"] is not None for row in acknowledged[1:])
    last_logged = acknowledged[-1]["last_acknowledged_heartbeat"]
    parsed = datetime.fromisoformat(last_logged)
    assert parsed.tzinfo is not None
    # A final Runtime ack may land after the pump stopped and so go unlogged:
    # the logged last acknowledgement is one of the last two Runtime acks.
    runtime_acks = [datetime.fromisoformat(wall) for wall in loaded.ack_walls]
    assert runtime_acks[-2] <= parsed <= runtime_acks[-1] + timedelta(seconds=1.0)


def test_genuine_lease_loss_reports_last_ack_and_keeps_completed_output(
    lease_pump_case, monkeypatch,
):
    case = lease_pump_case
    loaded = _install_loaded_runtime(
        case, monkeypatch, hold_seconds=0.0, period_seconds=0.2,
        dark_after_acks=2, dark_hold_seconds=1.2).start()
    rows, _signal = _capture_lease_logs(monkeypatch)
    _success_boundary(case, monkeypatch)
    boundary = case.host._run_command_definition

    def execute(*args, **kwargs):
        boundary(*args, **kwargs)
        deadline = time.monotonic() + 3
        while case.task["task"]["status"] != "failed" and time.monotonic() < deadline:
            time.sleep(0.01)
        raise generic_host.HostCancelled("lease observer contained executor")

    monkeypatch.setattr(case.host, "_run_command_definition", execute)
    try:
        with pytest.raises(generic_host.HostError, match="lease lost"):
            case.host.run_task(case.task, lease_token="lease-result")
    finally:
        loaded.stop()

    assert len(loaded.expired) == 1, loaded.expired
    assert len(case.runtime.failures) == 1, case.runtime.failures
    task_id, lease_token, error, kwargs = case.runtime.failures[0]
    assert task_id == "task-result" and lease_token == "lease-result"
    diagnostic = kwargs["failure_diagnostic"]
    assert isinstance(diagnostic["category"], str) and diagnostic["category"]
    last_ack = datetime.fromisoformat(diagnostic["last_successful_heartbeat_at_utc"])
    assert last_ack.tzinfo is not None and last_ack.utcoffset() == timedelta(0)
    assert diagnostic["last_successful_heartbeat_expiry"]
    assert diagnostic["observed_at_utc"]
    failed = [row for row in rows if row["category"] == "heartbeat_failed"]
    assert failed, rows
    assert all(isinstance(row["wait_seconds"], (int, float)) for row in failed)
    assert max(row["wait_seconds"] for row in failed) >= 0.3, failed
    outputs = sorted(case.root.rglob("answer.txt"))
    assert outputs, sorted(case.root.rglob("*"))
    assert not case.runtime.settlements


def test_a_claim_that_already_covers_the_job_renews_nothing(lease_pump_case, monkeypatch):
    """LS-7: a Runtime that grants the lease with the claim needs no renewal.

    The lease handed over at claim time already covers this attempt, so the
    warm path must make no heartbeat transaction at all — not at admission and
    not on the pump's later cycles.
    """
    case = lease_pump_case
    case.task["task"]["lease_expires_at"] = (
        datetime.now(timezone.utc) + timedelta(seconds=30)).isoformat()
    monkeypatch.setattr(case.runtime, "supports_task_waits", lambda: True, raising=False)
    renewals = []
    original = case.runtime.heartbeat

    def heartbeat(*args, **kwargs):
        renewals.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(case.runtime, "heartbeat", heartbeat)
    _success_boundary(case, monkeypatch)

    result = case.host.run_task(case.task, lease_token="lease-result")

    assert result["task"]["status"] == "completed"
    assert renewals == [], "the fresh covering lease was renewed"


def test_a_claim_whose_lease_is_already_due_is_renewed(lease_pump_case, monkeypatch):
    """The renewal rule only skips a lease that still covers the attempt."""
    case = lease_pump_case
    case.task["task"]["lease_expires_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    monkeypatch.setattr(case.runtime, "supports_task_waits", lambda: True, raising=False)
    renewals = []
    original = case.runtime.heartbeat

    def heartbeat(*args, **kwargs):
        renewals.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(case.runtime, "heartbeat", heartbeat)
    _success_boundary(case, monkeypatch)

    result = case.host.run_task(case.task, lease_token="lease-result")

    assert result["task"]["status"] == "completed"
    assert renewals, "a claim whose lease was already due went unrenewed"
