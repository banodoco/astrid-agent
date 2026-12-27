"""SP-15: a local Runtime admits and returns work without the caller/host polling.

The card's CPU proof is "no sleep between admission and result".  Both the host
that picks work up (``GenericPackHost``) and the caller that reads the result
(``_wait_for_kernel_task_loop``) must consume one committed observation instead
of sleeping between status reads whenever the Runtime negotiated the wait.
"""
from __future__ import annotations

import threading
from types import SimpleNamespace
from typing import Any

import pytest

from astrid.core.execution import generic_host
from astrid.core.execution.generic_host import GenericPackHost
from astrid.sdk import invocation
from astrid.sdk.contracts import DomainResult, ErrorObject
from astrid.sdk.exceptions import CapabilityInvocationError
from tests.core.execution.test_generic_host_claim_loop import Backend, Client, world


# --- Result side: the caller blocks on the Runtime snapshot, never polls. ---

def test_result_wait_has_no_status_or_output_poll_and_keeps_cursor(monkeypatch):
    calls = []
    task = {"task_id": "task", "run_id": "run", "attempt_id": "attempt", "state": "running"}
    output = {"association_id": "managed", "object_id": "sha256:" + "1" * 64}
    snapshots = iter([
        {"task": task, "cursor": "before", "managed_outputs": {"items": []}},
        {"task": {**task, "state": "succeeded", "result": {"outputs": [output]}},
         "cursor": "after", "managed_outputs": {"items": [output]}},
    ])

    def wait(task_id, **kwargs):
        calls.append((task_id, kwargs))
        return next(snapshots)

    def forbidden(*args, **kwargs):
        pytest.fail("negotiated success path polled or slept")

    client = SimpleNamespace(tasks=SimpleNamespace(show=forbidden, wait=wait,
        supports_wait=lambda: True, list_managed_outputs=forbidden))
    monkeypatch.setattr(invocation.time, "sleep", forbidden)
    result, ok, attempt = invocation._wait_for_kernel_task_loop(client, task_id="task", run_id="run",
        timeout_seconds=30, poll_seconds=10, read_managed_outputs=True, expects_outputs=True)
    assert ok and attempt == "attempt" and result["managed_outputs"] == [output]
    assert [item[1]["cursor"] for item in calls] == [None, "before"]
    assert len(calls) == 2


def test_terminal_snapshot_without_required_associations_is_refused_without_poll(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("missing committed association was hidden by a poll")

    client = SimpleNamespace(tasks=SimpleNamespace(show=forbidden, supports_wait=lambda: True,
        wait=lambda *args, **kwargs: {"task": {"task_id": "task", "state": "succeeded", "result": {}},
                                     "cursor": "terminal", "managed_outputs": {"items": []}},
        list_managed_outputs=forbidden))
    monkeypatch.setattr(invocation.time, "sleep", forbidden)
    with pytest.raises(CapabilityInvocationError, match="committed snapshot lists no managed outputs"):
        invocation._wait_for_kernel_task_loop(client, task_id="task", run_id="run", timeout_seconds=30,
            poll_seconds=1, read_managed_outputs=True, expects_outputs=True)


def test_disconnected_subscription_reauthenticates_and_resumes_same_task_and_cursor(monkeypatch):
    calls, authentications, delays = [], [], []
    task = {"task_id": "task", "run_id": "run", "attempt_id": "attempt", "state": "running"}
    output = {"association_id": "managed", "object_id": "sha256:" + "1" * 64}
    observations = iter([
        {"task": task, "cursor": "before", "managed_outputs": {"items": []}},
        DomainResult.failure(ErrorObject("transport_error", "lost response", {})),
        {"task": {**task, "state": "succeeded", "result": {"outputs": [output]}},
         "cursor": "after-reconnect", "managed_outputs": {"items": [output]}},
    ])

    def wait(task_id, **kwargs):
        calls.append((task_id, kwargs["cursor"]))
        return next(observations)

    def supported(*, refresh=False):
        authentications.append(refresh)
        return True

    def forbidden(*args, **kwargs):
        pytest.fail("reconnect created work or replaced event waiting with polling")

    tasks = SimpleNamespace(show=forbidden, create=forbidden, list_managed_outputs=forbidden,
                            supports_wait=supported, wait=wait)
    monkeypatch.setattr(invocation.time, "sleep", delays.append)
    result, ok, attempt = invocation._wait_for_kernel_task_loop(SimpleNamespace(tasks=tasks),
        task_id="task", run_id="run", timeout_seconds=30, poll_seconds=10,
        read_managed_outputs=True, expects_outputs=True)
    assert ok and attempt == "attempt" and result["managed_outputs"] == [output]
    assert calls == [("task", None), ("task", "before"), ("task", "before")]
    assert authentications == [False, True]
    assert delays == [.05]


@pytest.mark.parametrize("code", ["unauthorized", "wait_cancelled", "invalid_response"])
def test_subscription_refusal_is_not_retried_as_a_disconnect(monkeypatch, code):
    calls = []

    def wait(*args, **kwargs):
        calls.append((args, kwargs))
        return DomainResult.failure(ErrorObject(code, "refused", {}))

    def forbidden(*args, **kwargs):
        pytest.fail("a refusal was polled or retried")

    monkeypatch.setattr(invocation.time, "sleep", forbidden)
    tasks = SimpleNamespace(show=forbidden, wait=wait, supports_wait=lambda: True)
    result, ok, _ = invocation._wait_for_kernel_task_loop(SimpleNamespace(tasks=tasks),
        task_id="task", run_id="run", timeout_seconds=30, poll_seconds=1)
    assert not ok and result["error"]["details"]["code"] == code
    assert len(calls) == 1


@pytest.mark.parametrize("code", ["transport_error", "transport_timeout"])
def test_reconnect_repairs_are_bounded_by_the_callers_deadline(monkeypatch, code):
    """A Runtime restart outlives a fixed retry count (LS-7.1).

    The repair used to stop after three attempts over 0.35 s, which every
    restart beats. Only the caller's own wait budget ends it now, and each
    repair keeps the admitted task and the last cursor.
    """
    calls, authentications, delays = [], [], []

    def wait(task_id, **kwargs):
        calls.append((task_id, kwargs["cursor"]))
        return DomainResult.failure(ErrorObject(code, "offline", {}))

    def supported(*, refresh=False):
        authentications.append(refresh)
        return True

    def forbidden(*args, **kwargs):
        pytest.fail("reconnect attempted another admission or status poll")

    tasks = SimpleNamespace(show=forbidden, create=forbidden, supports_wait=supported, wait=wait)
    monkeypatch.setattr(invocation.time, "sleep", delays.append)
    result, ok, _ = invocation._wait_for_kernel_task_loop(SimpleNamespace(tasks=tasks),
        task_id="task", run_id="run", timeout_seconds=0.6, poll_seconds=1)
    assert not ok and result["kernel_task_id"] == "task"
    assert len(delays) > 3, "a fixed three-attempt budget is still in force"
    # Every resubscribe keeps the admitted task and cursor: one read per repair.
    assert calls == [("task", None)] * len(calls)
    assert len(calls) == len(delays) + 1
    assert all(refresh for refresh in authentications[1:])
    assert delays == sorted(delays) and delays[-1] > delays[0]


class _RestartingRuntime:
    """A Runtime that stops, comes back on a new port, and resumes its results."""

    def __init__(self, observations, *, unavailable_attempts):
        self.observations = iter(observations)
        self.unavailable_attempts = unavailable_attempts
        self.endpoint = "http://127.0.0.1:41001"
        self.reconnects = 0
        self.calls: list[tuple[str, Any]] = []
        self.tasks = self._operations()

    def _operations(self):
        runtime = self

        def show(*args, **kwargs):
            pytest.fail("the caller polled status instead of resubscribing")

        def wait(task_id, *, cursor=None, timeout_seconds=25.0):
            runtime.calls.append((task_id, cursor))
            return next(runtime.observations)

        return SimpleNamespace(show=show, wait=wait, supports_wait=lambda *, refresh=False: True,
                               list_managed_outputs=show)

    def reconnect(self):
        """Rediscover the restarted Runtime; it is unreachable for a while."""
        self.reconnects += 1
        if self.reconnects <= self.unavailable_attempts:
            return False
        # The restart bound a different port: nothing cached may be reused.
        self.endpoint = "http://127.0.0.1:41002"
        self.tasks = self._operations()
        return True


def test_caller_gets_its_result_through_a_runtime_restart(monkeypatch):
    """LS-7.1 / astrid-dev#5289: a restart mid-wait is repaired, never failed.

    The Runtime binds a different port when it returns, so the caller has to
    rediscover it through bounded pack-host rediscovery (never a fixed or
    cached endpoint) and resubscribe with the same admitted task and cursor.
    The new instance is unreachable for longer than the old 0.35 s budget.
    """
    task = {"task_id": "task", "run_id": "run", "attempt_id": "attempt", "state": "running"}
    output = {"association_id": "managed", "object_id": "sha256:" + "1" * 64}
    client = _RestartingRuntime([
        {"task": task, "cursor": "before", "managed_outputs": {"items": []}},
        # The Runtime stops: its reply is a disconnect, not a result.
        {"reason": "shutdown", "cursor": None, "managed_outputs": {"items": []}},
        # Still unreachable on the old connection.
        DomainResult.failure(ErrorObject("transport_error", "connection refused", {})),
        # Back on a new port with this task's committed terminal snapshot.
        {"task": {**task, "state": "succeeded", "result": {"outputs": [output]}},
         "cursor": "after-restart", "managed_outputs": {"items": [output]}},
    ], unavailable_attempts=3)
    delays: list[float] = []
    monkeypatch.setattr(invocation.time, "sleep", delays.append)
    result, ok, attempt = invocation._wait_for_kernel_task_loop(
        client, task_id="task", run_id="run", timeout_seconds=30, poll_seconds=10,
        read_managed_outputs=True, expects_outputs=True)
    assert ok and attempt == "attempt" and result["managed_outputs"] == [output]
    # The repair spanned longer than the old three-repair (0.35 s) budget.
    assert sum(delays) > 0.35, delays
    assert client.endpoint == "http://127.0.0.1:41002"
    assert client.reconnects > 3
    # One admitted task, the same cursor, and no status poll across the restart.
    assert client.calls == [("task", None), ("task", "before"), ("task", "before"), ("task", "before")]


# --- Admission side: the host waits on the Runtime, never sleeps between claims. ---

class WaitingClient(Client):
    """A local Runtime that holds the host until work is eligible."""

    def __init__(self, backend):
        super().__init__(backend)
        self.closed = False

    def supports_task_waits(self):
        return True

    def fork_for_host_slot(self):
        client = WaitingClient(self.backend)
        self.backend.clients.append(client)
        return client

    def wait_for_work(self, *, capability_ids, timeout_seconds, **kwargs):
        with self.backend.condition:
            self.backend.wait_entered.set()
            self.backend.condition.wait_for(lambda: self.closed or self.backend.tasks, timeout_seconds)
            return {"available": bool(self.backend.tasks) and not self.closed,
                    "capability_ids": list(capability_ids),
                    "reason": "shutdown" if self.closed else "changed"}

    def cancel_waits(self):
        with self.backend.condition:
            self.closed = True
            self.backend.condition.notify_all()


@pytest.mark.parametrize("capacity", [1, 2])
def test_host_waits_without_empty_claims_or_success_path_sleep(world, monkeypatch, capacity):
    backend = Backend(0)
    backend.wait_entered = threading.Event()
    backend.release.set()
    host = GenericPackHost(pack_roots=[world], client=WaitingClient(backend), max_concurrency=capacity,
                           attempt_base=world.parent / "attempts")
    host.discover()
    # Keep unrelated provider maintenance out of the CPU claim-loop proof.
    monkeypatch.setattr(host, "_start_machine_reaper", lambda: None)
    outcome = []

    def run():
        try:
            outcome.append(host.run(max_tasks=capacity, poll_seconds=10))
        except BaseException as error:
            outcome.append(error)

    monkeypatch.setattr(generic_host.time, "sleep", lambda _: pytest.fail("success path slept"))
    thread = threading.Thread(target=run)
    thread.start()
    try:
        assert backend.wait_entered.wait(1)
        # The host is parked in the Runtime wait, not asking for absent work.
        assert backend.claim_entries == 0
        with backend.condition:
            backend.tasks.extend(str(index) for index in range(capacity))
            backend.condition.notify_all()
        thread.join(2)
        assert not thread.is_alive(), "claim waited for the old polling interval"
        assert outcome and isinstance(outcome[0], list) and len(outcome[0]) == capacity
        # Exactly one claim per delivered task: no empty polls in between.
        assert backend.claim_entries == capacity
    finally:
        host.shutdown()
        thread.join(3)


@pytest.mark.parametrize(("supported", "remaining", "renewals"), [(True, 120, 0), (True, -1, 1), (False, 120, 1)])
def test_generated_claim_preserves_lease_expiry(world, monkeypatch, supported, remaining, renewals):
    """The generated AttemptFence and the mapping wire path must carry the same lease."""
    from datetime import datetime, timedelta, timezone

    from astrid_runtime_client import AttemptFence

    client = WaitingClient(Backend(0))
    heartbeats = []
    monkeypatch.setattr(client, "supports_task_waits", lambda: supported)
    monkeypatch.setattr(client, "heartbeat", lambda *args, **kwargs: heartbeats.append((args, kwargs)))
    host = GenericPackHost(pack_roots=[world], client=client, attempt_base=world.parent / "attempts")

    def capture(task, **kwargs):
        assert "_setup_error" not in kwargs, kwargs.get("_setup_error")
        return task["task"]

    monkeypatch.setattr(host, "run_task", capture)
    expiry = (datetime.now(timezone.utc) + timedelta(seconds=remaining)).isoformat()
    claim = AttemptFence(task_id="task", run_id="run", lease_id="lease", attempt_id="attempt",
                         lease_expires_at=expiry, runtime_epoch=1, fence=1, spec={}, input_object_ids=[])
    task = host._execute_claimed_task(claim)
    assert task["lease_expires_at"] == expiry
    assert len(heartbeats) == renewals


def test_shutdown_fences_every_slot_before_cancelling_only_parked_waits(caplog):
    """A failed cancellation must leave other parked slots able to exit."""
    cancelled = []

    def make_slot(name, parked):
        def cancel():
            assert all(slot._shutdown.is_set() and slot._handoff_claim_gate_closed for slot in slots)
            assert root._claim_loop_wake.is_set()
            cancelled.append(name)
            if name == "first":
                raise OSError("private diagnostic")

        return SimpleNamespace(
            managed_tool_session=SimpleNamespace(_lock=threading.Lock()),
            _shutdown=threading.Event(),
            _handoff_condition=threading.Condition(),
            _handoff_claim_gate_closed=False,
            _waiting_for_work=parked,
            client=SimpleNamespace(cancel_waits=cancel),
        )

    root = make_slot("owner", False)
    root._claim_loop_wake = threading.Event()
    root._claim_slots = (make_slot("first", True), make_slot("busy", False), make_slot("last", True))
    slots = (root, *root._claim_slots)
    GenericPackHost._begin_shutdown(root)
    assert cancelled == ["first", "last"]
    assert "OSError" in caplog.text and "private diagnostic" not in caplog.text
