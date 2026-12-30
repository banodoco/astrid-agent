"""Plan 25 C25-03. One host approval binds one remote step before any transfer."""
import json
import sqlite3
from types import SimpleNamespace

import pytest

from astrid.core.execution import remote_step
from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal, SubmissionUncertain
from astrid.core.execution.machine_run import MachineRunCancelled, MachineRunError
from astrid.core.execution.remote_step import (
    RemoteStep,
    RemoteStepRefused,
    accept_reply,
    cancel_remote_step,
    submit_remote_step,
)
from astrid.core.foundation.hash import canonical_json_digest


class Host:
    """Only this double issues approvals, independently of any SDK request data."""

    def __init__(self, tmp_path, monkeypatch):
        self.now = 10_000
        self.directory = tmp_path / "host-state" / "machine-attempts"
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(self.directory.parent))
        monkeypatch.setattr(remote_step, "time", lambda: self.now)

    def write(self, name, body):
        path = self.directory / name
        path.write_text(json.dumps(body))
        path.chmod(0o600)
        return path

    def issue(self, *, omit=(), **changes):
        record = dict(account_id="account", project_id="project", task_id="task", attempt_id="attempt", fence=3,
                      provider="cloud", operation="flux-dev.text_to_image",
                      input_digests={"prompt": "a" * 64},
                      outbound={"endpoint": "https://api.fal.ai/fal-ai/flux/dev",
                                "prompt": "a red fox", "num_images": 1},
                      operation_usd_micros=25_000, storage_usd_micros=0, transfer_usd_micros=0,
                      max_usd_micros=30_000, expires_at=10_060, storage_expires_at=12_000)
        record.update(changes)
        for name in ((omit,) if isinstance(omit, str) else omit):
            del record[name]
        reference = canonical_json_digest(record)
        self.write("cloud.account.json", {"account_id": record["account_id"]})
        self.write(f"{reference}.step.json", record)
        return reference


class Provider:
    """What the paid service accepted outlives any host process."""

    def __init__(self):
        self.calls = {}
        self.lookup = True


class Transport:
    """The host's transport for one approved step. It declares what it performs."""

    def __init__(self, remote, *, lose_ack=False, provider="cloud", operation="flux-dev.text_to_image"):
        self.remote, self.lose_ack, self.events = remote, lose_ack, []
        self.provider, self.operation = provider, operation

    def submit(self, outbound, *, cancelled):
        if cancelled():
            raise MachineRunCancelled("cancelled before transport")
        call_id = f"call-{len(self.remote.calls) + 1}"
        self.remote.calls[call_id] = dict(outbound)
        self.events.append(("submit", call_id))
        if self.lose_ack:
            raise ConnectionError("lost acknowledgement")
        return call_id

    def recover(self, attempt):
        self.events.append(("recover", attempt.task_id, attempt.attempt_id))
        if not self.remote.lookup or not self.remote.calls:
            raise LookupError("no such attempt")
        return next(iter(self.remote.calls))

    def cancel(self, call_id):
        self.events.append(("cancel", call_id))


def rows(store, table):
    with sqlite3.connect(store.as_uri() + "?mode=ro", uri=True) as db:
        return [tuple(row) for row in db.execute(f"SELECT * FROM {table}")]


@pytest.fixture
def bound(tmp_path, monkeypatch):
    host = Host(tmp_path, monkeypatch)
    reference = host.issue()
    excluded = (tmp_path / "attempt",)

    def bind(reference=reference, **live):
        live = {"project_id": "project", "task_id": "task", "attempt_id": "attempt", "fence": 3, **live}
        return RemoteStep.bind(reference, excluded_roots=excluded, **live)

    step = bind()
    approval = step.approval
    return SimpleNamespace(
        host=host, reference=reference, bind=bind, step=step, excluded=excluded,
        journal=lambda step=step: SQLiteMachineAttemptJournal(step.attempt, excluded_roots=excluded),
        outbound=dict(approval.outbound), input_digests=dict(approval.input_digests),
        store=host.directory / "attempts.sqlite3",
    )


def submit(bound, transport, *, step=None, cancelled=lambda: False, **request):
    step = step or bound.step
    outbound = request.pop("outbound", bound.outbound)
    input_digests = request.pop("input_digests", bound.input_digests)
    claims = []
    call_id = submit_remote_step(step, bound.journal(step), transport, outbound=outbound,
                                 input_digests=input_digests, cancelled=cancelled, on_claim=claims.append)
    return call_id, claims


def test_one_approval_binds_the_attempt_and_the_exact_outbound_fields(bound):
    step, approval = bound.step, bound.step.approval
    assert approval.reference == bound.reference == canonical_json_digest(approval.document())
    attempt = step.attempt
    assert (attempt.account_id, attempt.project_id, attempt.task_id, attempt.attempt_id, attempt.fence) == (
        "account", "project", "task", "attempt", 3)
    assert (attempt.approval_sha256, attempt.provider_binding) == (
        bound.reference, canonical_json_digest(["cloud", "flux-dev.text_to_image"]))
    assert (approval.max_usd_micros, approval.storage_expires_at, approval.expires_at) == (30_000, 12_000, 10_060)
    assert approval.input_digests == {"prompt": "a" * 64}

    provider = Provider()
    call_id, claims = submit(bound, Transport(provider))
    assert (call_id, claims) == ("call-1", ["call-1"])
    # The provider receives exactly the approved fields: no identity, approval or cost travels.
    assert provider.calls == {"call-1": bound.outbound}
    assert dict(approval.outbound) == bound.outbound
    assert rows(bound.store, "attempts") == [(
        attempt.idempotency_key, canonical_json_digest(["task", "attempt"]), bound.reference, 3, "call-1",
        None, None, None, None)]
    assert rows(bound.store, "remote_steps") == [(bound.reference, attempt.idempotency_key, bound.reference, 3)]


@pytest.mark.parametrize("field, value", [
    ("project_id", "another"), ("task_id", "another"), ("attempt_id", "another"), ("fence", 4),
    ("provider", "wavespeed"), ("operation", "minimax-music-3.0.music"),
    ("input_digests", {"prompt": "b" * 64}), ("outbound", {"prompt": "a red fox", "num_images": 2}),
    ("operation_usd_micros", 20_000), ("max_usd_micros", 40_000), ("storage_expires_at", 13_000),
])
def test_every_bound_field_is_covered_by_the_approval_digest(bound, field, value):
    record = json.loads((bound.host.directory / f"{bound.reference}.step.json").read_text())
    record[field] = value
    bound.host.write(f"{bound.reference}.step.json", record)
    with pytest.raises(RemoteStepRefused, match="approval changed"):
        bound.bind()


@pytest.mark.parametrize("live", [
    {"project_id": "another"}, {"task_id": "another"}, {"attempt_id": "another"}, {"fence": 4},
])
def test_approval_bound_to_another_live_attempt_is_refused(bound, live):
    with pytest.raises(RemoteStepRefused, match="bound to another project, task, attempt or fence"):
        bound.bind(**live)
    assert not bound.store.exists()


@pytest.mark.parametrize("changes", [
    {"omit": "operation_usd_micros"}, {"omit": "storage_usd_micros"}, {"omit": "transfer_usd_micros"},
    {"omit": "max_usd_micros"}, {"operation_usd_micros": None}, {"transfer_usd_micros": -1},
    {"storage_usd_micros": True}, {"max_usd_micros": 0}, {"max_usd_micros": 24_999},
    {"expires_at": 10_000}, {"storage_expires_at": 10_000}, {"fence": 0},
    {"input_digests": {"prompt": "not-a-digest"}}, {"outbound": {"prompt": float("nan")}},
])
def test_unknown_cost_or_missing_limit_is_refused_before_transfer(bound, changes):
    with pytest.raises(RemoteStepRefused, match="remote step"):
        bound.bind(bound.host.issue(**changes))
    assert not bound.store.exists()


@pytest.mark.parametrize("mutation", ["field", "extra", "missing", "input", "extra_input", "bool", "float"])
def test_request_differing_from_the_approval_is_refused_before_any_durable_write(bound, mutation):
    outbound, input_digests = dict(bound.outbound), dict(bound.input_digests)
    if mutation == "field":
        outbound["prompt"] = "a blue fox"
    elif mutation in ("bool", "float"):
        # Equal to the approved 1 under dict equality, but not the approved bytes.
        outbound["num_images"] = True if mutation == "bool" else 1.0
    elif mutation == "extra":
        outbound["api_key"] = "secret"
    elif mutation == "missing":
        del outbound["num_images"]
    elif mutation == "input":
        input_digests["prompt"] = "b" * 64
    else:
        input_digests["reference"] = "c" * 64
    transport = Transport(Provider())
    with pytest.raises(RemoteStepRefused, match="differs from the approved"):
        submit(bound, transport, outbound=outbound, input_digests=input_digests)
    assert transport.events == []
    assert rows(bound.store, "attempts") == []


def test_journal_of_another_attempt_cannot_submit(bound):
    other = bound.bind(bound.host.issue(attempt_id="another"), attempt_id="another")
    transport = Transport(Provider())
    with pytest.raises(RemoteStepRefused, match="host's journal"):
        submit_remote_step(bound.step, bound.journal(other), transport, outbound=bound.outbound,
                           input_digests=bound.input_digests)
    assert transport.events == []
    assert rows(bound.store, "attempts") == []


@pytest.mark.parametrize("lost", ["before_id_commit", "after_id_commit"])
def test_restart_reattaches_to_the_durable_call_without_a_second_submission(bound, monkeypatch, lost):
    class HostLost(BaseException):
        pass

    provider = Provider()
    commit = SQLiteMachineAttemptJournal.commit_call_id

    def interrupted(self, attempt, call_id):
        if lost == "after_id_commit":
            commit(self, attempt, call_id)
        raise HostLost

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteMachineAttemptJournal, "commit_call_id", interrupted)
        with pytest.raises(HostLost):
            submit(bound, Transport(provider))
    assert list(provider.calls) == ["call-1"]

    # A new process rereads the same approval and opens the same store.
    step = bound.bind()
    transport = Transport(provider)
    call_id, claims = submit(bound, transport, step=step)
    assert (call_id, claims) == ("call-1", ["call-1"])
    assert transport.events == ([("recover", "task", "attempt")] if lost == "before_id_commit" else [])
    assert list(provider.calls) == ["call-1"]
    assert rows(bound.store, "attempts")[0][4] == "call-1"


def test_lost_id_without_authenticated_recovery_reports_uncertainty_and_never_resubmits(bound):
    provider = Provider()
    provider.lookup = False
    for _ in range(3):  # the submission, then two restarts
        with pytest.raises(SubmissionUncertain, match="uncertain.*Do not resubmit"):
            submit(bound, Transport(provider, lose_ack=True), step=bound.bind())
    assert list(provider.calls) == ["call-1"]
    # The outstanding call stays unresolved in the store: no ID, so nothing can poll or publish it.
    assert rows(bound.store, "attempts")[0][4] is None


@pytest.mark.parametrize("boundary", ["reservation", "cancellation_callback"])
@pytest.mark.parametrize("change", ["record", "expiry", "storage_expiry", "account"])
def test_approval_change_racing_durable_submission_is_refused_before_transfer(
        bound, monkeypatch, boundary, change):
    record_path = bound.host.directory / f"{bound.reference}.step.json"
    record = json.loads(record_path.read_text())

    def delay():
        if change == "record":
            bound.host.write(record_path.name, {**record, "max_usd_micros": 40_000})
        elif change == "expiry":
            bound.host.now += 60
        elif change == "storage_expiry":
            bound.host.now = 12_000
        else:
            bound.host.write("cloud.account.json", {"account_id": "replaced"})

    reserve = SQLiteMachineAttemptJournal.reserve_submit

    def delayed_reservation(journal, attempt):
        assert reserve(journal, attempt)
        delay()
        return True

    if boundary == "reservation":

        def cancelled():
            return False

    else:
        delays = []

        def cancelled():
            if not delays:
                delay()
            delays.append(boundary)
            return False

    # The patch lives only for the refused submission; the restart runs the real reservation.
    with monkeypatch.context() as patch, pytest.raises(RemoteStepRefused, match="remote step"):
        if boundary == "reservation":
            patch.setattr(SQLiteMachineAttemptJournal, "reserve_submit", delayed_reservation)
        transport = Transport(Provider())
        submit(bound, transport, cancelled=cancelled)
    assert transport.events == []
    assert transport.remote.calls == {}
    # Intent alone is durable. No provider call may be acknowledged or repeated.
    assert [row[4] for row in rows(bound.store, "attempts")] == [None]

    # Restoring the record, clock and account cannot transfer: recovery finds nothing, so it is uncertain.
    bound.host.now = 10_000
    bound.host.write(record_path.name, record)
    bound.host.write("cloud.account.json", {"account_id": "account"})
    with pytest.raises(SubmissionUncertain, match="uncertain"):
        submit(bound, Transport(Provider()), step=bound.bind())
    assert rows(bound.store, "attempts")[0][4] is None


def test_one_approval_cannot_be_replaced_for_the_same_attempt_after_a_restart(bound, monkeypatch):
    reference = bound.reference

    def expired_reservation(journal, attempt):
        bound.host.now += 60
        return True

    transport = Transport(Provider())
    with monkeypatch.context() as patch, pytest.raises(RemoteStepRefused, match="expired"):
        patch.setattr(SQLiteMachineAttemptJournal, "reserve_submit", expired_reservation)
        submit(bound, transport)
    assert transport.events == []
    bound.host.now = 10_000

    # A new valid approval for the same attempt, and the original one, both meet the first binding.
    other = bound.bind(bound.host.issue(max_usd_micros=40_000))
    transport = Transport(Provider())
    with pytest.raises(RemoteStepRefused, match="already bound"):
        submit(bound, transport, step=other)
    assert transport.events == []
    assert rows(bound.store, "remote_steps") == [(reference, bound.step.attempt.idempotency_key, reference, 3)]


def test_late_replies_are_fenced(bound):
    attempt = bound.step.attempt
    call_id, _ = submit(bound, Transport(Provider()))
    reply = {"id": call_id, "status": "succeeded", "task_id": "task", "attempt_id": "attempt", "fence": 3,
             "idempotency_key": attempt.idempotency_key, "result": {"images": 1}}

    assert accept_reply(bound.step, bound.journal(), call_id, reply) is True
    assert accept_reply(bound.step, bound.journal(), call_id, reply) is False  # A replay changes nothing.
    assert rows(bound.store, "remote_replies") == [(
        attempt.idempotency_key, call_id, canonical_json_digest(reply))]

    for late in (
            {**reply, "status": "failed"},  # another reply for the same call
            {**reply, "id": "call-2"},  # another call
            {**reply, "task_id": "another"}, {**reply, "fence": 2},  # a stale identity or fence
            {**reply, "result": {"images": 2, "attempt_id": "another"}},  # a nested stale identity
    ):
        with pytest.raises(MachineRunError):
            accept_reply(bound.step, bound.journal(), call_id, late)

    # After a confirmed stop, a late success reply is fenced across restarts.
    transport = Transport(Provider())
    cancel_remote_step(bound.step, bound.journal(), transport, call_id)
    assert transport.events == [("cancel", call_id)]
    for journal in (bound.journal(), bound.journal()):
        with pytest.raises(MachineRunCancelled, match="already confirmed"):
            accept_reply(bound.step, journal, call_id, reply)

    # A later fence is another attempt. The earlier call's reply cannot settle it, even without its identity.
    later = bound.bind(bound.host.issue(fence=4), fence=4)
    with pytest.raises(MachineRunError, match="fenced"):
        accept_reply(later, bound.journal(later), call_id, reply)
    with pytest.raises(MachineRunError, match="mismatch"):
        accept_reply(later, bound.journal(later), call_id, {"id": call_id, "status": "succeeded"})


@pytest.mark.parametrize("declared", [
    {"provider": "wavespeed"}, {"operation": "minimax-music-3.0.music"},
    {"provider": None}, {"operation": None}, {"provider": "cloud", "operation": None},
])
def test_transport_of_another_provider_or_operation_is_refused_before_transfer(bound, declared):
    remote = Provider()
    transport = Transport(remote, **declared)
    with pytest.raises(RemoteStepRefused, match="approved provider and operation"):
        submit(bound, transport)
    assert transport.events == [] and remote.calls == {}
    # No approval was bound and no intent was written: nothing may be recovered later.
    assert rows(bound.store, "attempts") == []


def test_transport_that_declares_no_approved_step_is_refused_before_transfer(bound):
    transport = SimpleNamespace()  # Performs nothing and declares nothing.
    with pytest.raises(RemoteStepRefused, match="approved provider and operation"):
        submit(bound, transport)
    assert rows(bound.store, "attempts") == []


def test_cancellation_by_another_transport_is_refused_before_the_durable_stop(bound):
    call_id, _ = submit(bound, Transport(Provider()))
    transport = Transport(Provider(), operation="minimax-music-3.0.music")
    with pytest.raises(RemoteStepRefused, match="approved provider and operation"):
        cancel_remote_step(bound.step, bound.journal(), transport, call_id)
    assert transport.events == []
    assert [row[5] for row in rows(bound.store, "attempts")] == [None]


def test_a_reply_must_name_the_admitted_call(bound):
    call_id, _ = submit(bound, Transport(Provider()))
    reply = {"id": call_id, "status": "succeeded"}
    assert accept_reply(bound.step, bound.journal(), call_id, reply) is True
    for late in ({"status": "failed"}, {"id": ""}, {"id": "call-2"}, {"id": call_id.encode()}, {}):
        with pytest.raises(MachineRunError, match="admitted call"):
            accept_reply(bound.step, bound.journal(), call_id, late)
    # A reply that names the call but is not the accepted one is still refused, and never replaces it.
    with pytest.raises(MachineRunError, match="accepted reply"):
        accept_reply(bound.step, bound.journal(), call_id, {"id": call_id, "status": "failed"})
    assert rows(bound.store, "remote_replies") == [(
        bound.step.attempt.idempotency_key, call_id, canonical_json_digest(reply))]
