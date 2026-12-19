"""Plan 133, M4: reattach, cancel and fetch without publishing twice.

The real pinned SDK (``modal==1.7.0``) drives the recorded gRPC stand-in from
M3, and the host's own journal and per-call runner arbitrate every case. Each
test interrupts the host before or after the call ID became durable, then
restarts it over the same provider. No credential, network, upload, deployment
or spend is real. A "spawn" is a ``FunctionMap`` call.
"""

import base64
import functools
import hashlib
import json
import pickle
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import modal.client
import modal.exception
import modal_proto.api_pb2 as pb
import pytest
from google.protobuf.empty_pb2 import Empty

from astrid.core.execution.host_errors import HostError  # noqa: E402
from astrid.core.execution.machine_attempts import (  # noqa: E402
    SubmissionUncertain,
    paid_submission_pending,
    run_per_call,
)
from astrid.core.execution.machine_host import (  # noqa: E402
    SQLiteMachineAttemptJournal,
    _PaidCallJournal,
)
from astrid.core.execution.machine_run import MachineRunCancelled, MachineRunError  # noqa: E402
from astrid.packs.cloud_tools.transport import (  # noqa: E402
    CallNotSucceededError,
    CancelUnconfirmedError,
    CallState,
    UnknownCallError,
)
from tests.packs.cloud_tools.test_submit import (  # noqa: E402
    LIMIT_READS,
    LOOKUPS,
    Stub,
    pin,  # noqa: F401  (pytest fixture)
    setup,  # noqa: F401  (pytest fixture)
)

ALLOWED = {*LOOKUPS, *LIMIT_READS, "FunctionMap", "FunctionPutInputs", "FunctionGetOutputs", "FunctionCallCancel"}
CLIP = b"offline clip"
NO_CANCELLATION = lambda: False  # noqa: E731
ASKED_TO_CANCEL = lambda: True  # noqa: E731


class HostLost(BaseException):
    """The host process died where the test says it did."""


class PollingNeverEnded(BaseException):
    """The host polled a running call past every bound this test allows."""


CANCELLED_BY_PROVIDER = "cancelled by user or a failure"  # Modal's report of a stopped call


class WorkerRefused(Exception):
    """An exception class of the worker's own, delivered pickled."""


class RecoveryStub(Stub):
    """M3's stand-in with the recovery dials.

    ``script`` holds the states of the next outputs polls (``state`` persists
    after it runs out). ``known`` is the set of call IDs the provider holds.
    ``cancels`` records the call ID of every cancel RPC and ``stops`` the
    same with the container flag it carried. ``downloads`` counts the outputs
    polls that delivered the result. ``clients_opened`` and
    ``clients_closed`` count the clients the SDK was asked to open and did
    close. ``on_outputs`` runs before an outputs poll, ``on_cancel`` when a
    cancel RPC arrives.
    """

    def __init__(self):
        super().__init__()
        self.script = []
        self.known = {"fc-1"}
        self.cancels = []
        self.stops = []
        self.outputs_polls = 0
        self.downloads = 0
        self.clients_opened = []
        self.clients_closed = []
        self.on_outputs = None
        self.on_cancel = None
        self.lose_cancel = False
        self.lose_outputs = 0  # outputs polls whose response is lost

    def _delivered(self, response):
        if response.outputs and response.outputs[0].result.data:
            self.downloads += 1
        return response

    def _FunctionGetOutputs(self, request):
        self.outputs_polls += 1
        if self.on_outputs is not None:
            self.on_outputs()
        if self.lose_outputs:
            self.lose_outputs -= 1
            raise modal.exception.ConnectionError("lost")
        if self.script:
            self.state = self.script.pop(0)
        if request.function_call_id not in self.known or self.state == "unknown":
            raise modal.exception.NotFoundError("Lookup failed for FunctionCall")
        if self.state == "no_outputs":  # finished, but its result expired before it was fetched
            return pb.FunctionGetOutputsResponse(num_unfinished_inputs=0)
        if self.state in ("timeout", "terminated", "cancelled", "cancelled_failure", "raised"):
            item = pb.FunctionGetOutputsItem()
            status, exception = {
                "timeout": (pb.GenericResult.GENERIC_STATUS_TIMEOUT, "deadline"),
                "terminated": (pb.GenericResult.GENERIC_STATUS_TERMINATED, "stopped"),
                # A stopped call, as the provider reports it after the stop: with or without a traceback.
                "cancelled": (pb.GenericResult.GENERIC_STATUS_TERMINATED, CANCELLED_BY_PROVIDER),
                "cancelled_failure": (pb.GenericResult.GENERIC_STATUS_FAILURE, CANCELLED_BY_PROVIDER),
                "raised": (pb.GenericResult.GENERIC_STATUS_FAILURE, None),
            }[self.state]
            item.result.status = status
            if self.state == "raised":
                item.result.data = pickle.dumps(self.result, protocol=4)
                item.data_format = pb.DATA_FORMAT_PICKLE
            else:
                item.result.exception = exception
            return pb.FunctionGetOutputsResponse(outputs=[item])
        return self._delivered(Stub._FunctionGetOutputs(self, request))

    def _FunctionCallCancel(self, request):
        self.cancels.append(request.function_call_id)  # the RPC reached the provider
        self.stops.append((request.function_call_id, request.terminate_containers))
        if self.lose_cancel:
            raise modal.exception.ConnectionError("lost")
        if self.on_cancel is not None:
            self.on_cancel()
        return Empty()


@pytest.fixture
def stub(monkeypatch):
    stand_in = RecoveryStub()
    client = modal.client._Client("https://fake.invalid", pb.CLIENT_TYPE_CLIENT, ("id", "secret"))
    client._control_plane_stub = stand_in
    client.close = lambda: stand_in.clients_closed.append(client)  # the SDK's close is synchronous
    monkeypatch.setattr(modal.client.Client, "from_credentials", classmethod(
        lambda cls, token_id, token_secret: stand_in.clients_opened.append(client) or client))
    return stand_in


@pytest.fixture
def recovery(setup, stub, monkeypatch):  # noqa: F811  (pytest fixtures)
    """The admitted attempt with a way to restart the host and count what it does."""
    s = setup
    s.job.scratch.mkdir()  # the host's run directory exists before the run starts
    s.output = s.job.scratch / "outputs"
    s.publications, s.claims, s.fetches = [], [], []
    rename, fetch = Path.rename, s.pin._Driver.fetch

    def publishing(path, destination):
        if Path(destination) == s.output:
            s.publications.append(destination)
        return rename(path, destination)

    def fetched(self, call_id, destination):
        s.fetches.append(call_id)
        return fetch(self, call_id, destination)

    def restart(*, cancelled=NO_CANCELLATION):
        """A new host process over the same provider: a fresh journal handle and driver."""
        host = s.selected.for_host(s.owner, attempt=s.attempt)
        journal = _PaidCallJournal(s.attempt, approval_ref=s.policy["approval_ref"],
                                  excluded_roots=(s.job.scratch,))
        return run_per_call(host, s.job, journal=journal, destination=s.output, cancelled=cancelled,
                            poll_seconds=0.01, sleep=lambda seconds: None, on_claim=s.claims.append, on_failure=None)

    def state():
        with s.journal._transaction(s.attempt) as db:
            row = s.journal._row(db, s.attempt)
            return {"call_id": row["call_id"], "cancellation": row["cancellation"], "receipt": row["receipt"]}

    monkeypatch.setattr(Path, "rename", publishing)
    monkeypatch.setattr(s.pin._Driver, "fetch", fetched)
    # The stop is requested once the attempt is submitted: a request before the
    # spawn is refused before the provider is called.
    s.cancel_after_submission = lambda: stub.spawns > 0
    s.restart, s.state = restart, state
    return s


def result_document(s, content=CLIP, *, path="clip.mp4", manifest=None, outputs=None, **changes):
    """A successful worker result that the host's manifest checks accept."""
    entry = {"path": path, "content_hash": "sha256:" + hashlib.sha256(content).hexdigest(),
             "bytes": len(content)}
    body = {"schema": s.pin.RESULT_SCHEMA, "process_id": 4242, "returncode": 0,
            "manifest": {"schema_version": 2, "kind": "vibecomfy.run", "created": "now", "inputs": {},
                         "warnings": [], "task_id": s.job.task_id, "attempt_id": s.job.attempt_id,
                         "fence": s.attempt.fence, "outputs": [entry]},
            "outputs": [{"path": path, "content_b64": base64.b64encode(content).decode()}]}
    if manifest is not None:
        body["manifest"].update(manifest)
    if outputs is not None:
        body["outputs"] = outputs
    body.update(changes)
    return json.dumps(body).encode("utf-8")


def succeed(s, stub):
    stub.state = "succeeded"
    stub.result = result_document(s)


def journaled_but_unread(s, stub):
    """The host submitted, then lost the poll response: the call ID is durable, nothing else is."""
    stub.lose_outputs = 1
    with pytest.raises(modal.exception.ConnectionError):
        s.restart()
    assert s.state()["call_id"] == "fc-1" and s.publications == []


@pytest.mark.parametrize("lost", ["spawn_acknowledgement", "before_the_id_was_journaled"])
def test_interrupt_before_the_call_id_is_durable_exposes_an_unknown_state(
        recovery, stub, monkeypatch, lost):
    s = recovery
    if lost == "spawn_acknowledgement":
        stub.lose_inputs = True
        with pytest.raises(SubmissionUncertain, match="no authenticated recovery"):
            s.restart()
    else:
        def crash(journal, attempt, call_id):
            raise HostLost

        with monkeypatch.context() as patch:
            patch.setattr(SQLiteMachineAttemptJournal, "commit_call_id", crash)
            with pytest.raises(HostLost):
                s.restart()
    assert stub.spawns == 1 and s.journal.call_id(s.attempt) is None

    # The pinned SDK has no lookup of a call by attempt: the restart reports what it
    # knows, guesses no call ID and never submits the attempt a second time.
    for cancelled in (NO_CANCELLATION, ASKED_TO_CANCEL):
        with pytest.raises(SubmissionUncertain, match="no authenticated recovery"):
            s.restart(cancelled=cancelled)
    assert stub.spawns == 1 and stub.outputs_polls == 0 and stub.cancels == []
    assert paid_submission_pending(s.policy["approval_ref"], attempt=s.attempt) is True
    assert s.fetches == [] and s.publications == [] and not s.output.exists()


@pytest.mark.parametrize("interrupted, fetches", [
    ("after_the_id_was_journaled", 1), ("after_the_fetch", 2), ("after_the_install", 1)])
def test_interrupt_after_the_call_id_is_durable_reattaches_by_id_and_publishes_once(
        recovery, stub, monkeypatch, interrupted, fetches):
    s = recovery
    succeed(s, stub)
    if interrupted == "after_the_id_was_journaled":
        # The journal holds the ID but the host died before it could poll; the call
        # is still running when the restart arrives, then finishes.
        stub.state, stub.script = "running", ["succeeded"]
        target, name = SQLiteMachineAttemptJournal, "commit_call_id"
    elif interrupted == "after_the_fetch":
        target, name = s.pin._Driver, "fetch"
    else:
        target, name = SQLiteMachineAttemptJournal, "commit_publication"
    original = getattr(target, name)

    @functools.wraps(original)
    def died(*args, **kwargs):
        original(*args, **kwargs)
        raise HostLost

    with monkeypatch.context() as patch:
        patch.setattr(target, name, died)
        with pytest.raises(HostLost):
            s.restart()

    # The result arrives, or is delivered again, under the same call ID.
    result = s.restart()
    assert (result["process_id"], result["returncode"]) == (4242, 0)
    assert (s.output / "clip.mp4").read_bytes() == CLIP
    assert s.publications == [s.output] and stub.spawns == 1
    settled = s.state()
    assert (settled["call_id"], settled["cancellation"]) == ("fc-1", None) and settled["receipt"]
    assert s.claims and set(s.claims) == {"fc-1"}
    assert len(s.fetches) == fetches and stub.cancels == []

    # The publication is durable: another restart fetches and publishes nothing.
    assert s.restart()["files"] == result["files"]
    assert s.state() == settled
    assert len(s.fetches) == fetches and s.publications == [s.output] and stub.spawns == 1
    assert set(stub.calls) <= ALLOWED
    assert not hasattr(s.pin._Driver, "release") and not hasattr(s.pin.MACHINE, "release")


def test_a_lost_poll_response_is_not_a_failed_call_and_the_late_success_publishes_once(recovery, stub):
    s = recovery
    succeed(s, stub)
    journaled_but_unread(s, stub)
    assert stub.spawns == 1

    assert s.restart()["process_id"] == 4242
    assert s.publications == [s.output] and len(s.fetches) == 1 and stub.cancels == []
    assert s.state()["call_id"] == "fc-1" and stub.spawns == 1


@pytest.mark.parametrize("raised", [WorkerRefused("graph refused"), RuntimeError("graph refused")])
def test_a_worker_exception_of_its_own_class_is_a_failed_call(recovery, stub, raised):
    """Any exception the worker raised, of its own class or a builtin, is the call's failure."""
    s = recovery
    stub.state, stub.result = "raised", raised
    for _ in range(2):
        with pytest.raises(MachineRunError, match="graph refused"):
            s.restart()
    assert stub.spawns == 1 and s.fetches == [] and s.publications == []


@pytest.mark.parametrize("expiry", ["deadline", "result_expired_before_the_reattach"])
def test_an_expired_call_is_reported_and_never_resubmitted(recovery, stub, expiry):
    s = recovery
    stub.state = "timeout" if expiry == "deadline" else "succeeded"
    if expiry == "result_expired_before_the_reattach":
        # The call succeeded, the host lost the poll response, and the provider dropped
        # the result before the host came back.
        journaled_but_unread(s, stub)
        stub.state = "no_outputs"
    for _ in range(2):
        with pytest.raises(MachineRunError, match="expired"):
            s.restart()
    assert stub.spawns == 1 and s.publications == [] and s.state()["receipt"] is None
    # An expired call has already ended: a stop request sends no cancel.
    assert s.owner.transport().cancel("fc-1").state is CallState.EXPIRED
    assert stub.cancels == [] and set(stub.calls) <= ALLOWED


@pytest.mark.parametrize("finished, stops", [("before_the_stop", 0), ("during_the_stop", 1)])
def test_cancellation_racing_completion_is_never_reported_as_confirmed(recovery, stub, finished, stops):
    s = recovery
    succeed(s, stub)
    if finished == "during_the_stop":
        stub.state = "running"
        stub.on_cancel = lambda: setattr(stub, "state", "succeeded")
    with pytest.raises(MachineRunError, match="cancellation was not confirmed"):
        s.restart(cancelled=s.cancel_after_submission)
    assert stub.cancels == ["fc-1"] * stops and s.state()["cancellation"] == "pending"

    # The provider holds a late success. It is never fetched or published, and the
    # stop is neither repeated nor forgotten.
    stub.state = "succeeded"
    for cancelled in (NO_CANCELLATION, ASKED_TO_CANCEL):
        with pytest.raises(MachineRunError, match="uncertain"):
            s.restart(cancelled=cancelled)
    assert stub.cancels == ["fc-1"] * stops
    assert s.fetches == [] and s.publications == [] and s.state()["receipt"] is None


def test_a_cancel_whose_acknowledgement_is_lost_stays_unconfirmed(recovery, stub):
    s = recovery
    stub.state, stub.lose_cancel = "running", True
    with pytest.raises(CancelUnconfirmedError) as lost:
        s.restart(cancelled=s.cancel_after_submission)
    assert lost.value.call_id == "fc-1"
    assert isinstance(lost.value.__cause__, modal.exception.ConnectionError)
    assert stub.cancels == ["fc-1"] and s.state()["cancellation"] == "pending"
    assert len(stub.clients_closed) == len(stub.clients_opened)  # closed after a lost stop too

    stub.state = "succeeded"
    for cancelled in (ASKED_TO_CANCEL, NO_CANCELLATION):
        with pytest.raises(MachineRunError, match="uncertain"):
            s.restart(cancelled=cancelled)
    assert stub.cancels == ["fc-1"] and s.fetches == [] and s.publications == []


def test_a_confirmed_cancellation_stops_the_call_once_and_publishes_nothing(recovery, stub):
    s = recovery
    stub.state = "running"
    stub.on_cancel = lambda: setattr(stub, "state", "terminated")
    with pytest.raises(MachineRunCancelled, match="confirmed"):
        s.restart(cancelled=s.cancel_after_submission)
    assert stub.cancels == ["fc-1"] and stub.stops == [("fc-1", True)] and stub.spawns == 1
    # The submit, the poll and the stop used one client, which is closed after the stop.
    assert len(stub.clients_opened) == 1 and len(stub.clients_closed) == 1
    assert s.state() == {"call_id": "fc-1", "cancellation": "confirmed", "receipt": None}

    # A result that arrives later, or another stop request, changes nothing.
    stub.state = "succeeded"
    for cancelled in (ASKED_TO_CANCEL, NO_CANCELLATION):
        with pytest.raises(MachineRunCancelled, match="already confirmed"):
            s.restart(cancelled=cancelled)
    assert stub.cancels == ["fc-1"] and s.fetches == [] and s.publications == []


@pytest.mark.parametrize("report", ["cancelled", "cancelled_failure"])
def test_a_stop_the_provider_acknowledged_stays_cancelled_however_it_is_reported(recovery, stub, report):
    """Live MS3-T: after our own cancel the provider first reads running, then reports the stop.

    That later report is the confirmed cancellation, not a failure. The same
    report about a call nobody here stopped stays a failure.
    """
    s = recovery
    stub.state, stub.script = "running", ["running"]
    sdk = s.owner.transport()
    assert sdk.status("fc-1").state is CallState.RUNNING
    assert sdk.cancel("fc-1").state is CallState.CANCELLED
    assert stub.stops == [("fc-1", True)]  # the container stops with the call
    stub.state = report
    settled = sdk.status("fc-1")
    assert settled.state is CallState.CANCELLED and CANCELLED_BY_PROVIDER in settled.error
    with pytest.raises(CallNotSucceededError) as refused:
        sdk.fetch("fc-1")
    assert refused.value.state is CallState.CANCELLED
    assert stub.cancels == ["fc-1"]
    s.owner.release()

    stub.state = report
    stranger = s.owner.transport()
    assert stranger.status("fc-1").state is CallState.FAILED
    assert stranger.cancel("fc-1").state is CallState.FAILED
    assert stub.cancels == ["fc-1"]
    s.owner.release()


def test_the_host_poll_loop_has_its_own_deadline(recovery, stub, monkeypatch):
    """Live MS3-T: a call the provider never settles ends the run instead of polling forever."""
    s = recovery
    clock = SimpleNamespace(now=0.0)

    def monotonic():
        clock.now += 20.0
        return clock.now

    monkeypatch.setattr(s.pin, "time", SimpleNamespace(monotonic=monotonic))
    stub.state = "running"

    def never_settles():
        if stub.outputs_polls > 50:
            raise PollingNeverEnded

    stub.on_outputs = never_settles
    with pytest.raises(MachineRunError, match="poll deadline of 160s"):
        s.restart()
    assert stub.outputs_polls == 9 and stub.spawns == 1
    assert s.fetches == [] and s.publications == [] and s.state()["receipt"] is None
    assert len(stub.clients_opened) == 1 and len(stub.clients_closed) == 1


def test_one_client_serves_the_attempt_and_is_closed_after_use(recovery, stub):
    """Live MS3-T: polls no longer open a client each and leave it open."""
    s = recovery
    succeed(s, stub)
    stub.script = ["running"] * 30 + ["succeeded"]  # 30 polls read running, the 31st the result
    assert s.restart()["returncode"] == 0
    assert stub.outputs_polls == 31 and s.fetches == ["fc-1"]
    assert s.publications == [s.output] and stub.spawns == 1
    assert len(stub.clients_opened) == 1 and stub.clients_closed == stub.clients_opened

    # A published attempt is reconciled from the journal: it opens no client.
    s.restart()
    assert len(stub.clients_opened) == 1 and len(stub.clients_closed) == 1


def test_a_result_is_downloaded_once_however_often_it_is_polled_or_fetched(recovery, stub):
    """Live MS3-T: a status poll downloaded the whole result, and the fetch downloaded it again."""
    s = recovery
    succeed(s, stub)
    sdk = s.owner.transport()  # the run's own transport
    assert s.restart()["returncode"] == 0
    assert stub.downloads == 1 and s.fetches == ["fc-1"]
    # A terminal call is not polled or downloaded again, before or after the client was released.
    for _ in range(3):
        assert sdk.status("fc-1").state is CallState.SUCCEEDED
    assert sdk.fetch("fc-1").payload == stub.result
    assert stub.downloads == 1 and stub.outputs_polls == 1 and len(stub.clients_opened) == 1
    s.owner.release()


def test_an_unknown_call_id_is_reported_and_never_replaced_or_cancelled(recovery, stub):
    s = recovery
    journaled_but_unread(s, stub)
    stub.known = set()  # the provider no longer holds the call
    for cancelled in (NO_CANCELLATION, ASKED_TO_CANCEL):
        with pytest.raises(UnknownCallError):
            s.restart(cancelled=cancelled)
    with pytest.raises(UnknownCallError):
        s.owner.transport().cancel("fc-404")
    assert stub.spawns == 1 and stub.cancels == [] and s.fetches == [] and s.publications == []
    assert s.state()["call_id"] == "fc-1"


def test_a_call_id_that_is_not_a_call_is_never_polled_or_replaced(recovery, stub):
    s = recovery
    journaled_but_unread(s, stub)
    with s.journal._transaction(s.attempt) as db:
        db.execute("UPDATE attempts SET call_id = 'not-a-call'")
    polled = stub.outputs_polls
    with pytest.raises(Exception):
        s.restart()
    assert stub.spawns == 1 and stub.outputs_polls == polled and stub.cancels == []
    assert s.publications == []


@pytest.mark.parametrize("change", [{"fence": 2}, {"approval_sha256": "b" * 64}, {"account_id": "other"}])
def test_another_owner_fence_or_approval_never_reaches_the_provider(recovery, stub, change):
    s = recovery
    succeed(s, stub)
    s.restart()
    calls = list(stub.calls)
    other = replace(s.attempt, **change)
    with pytest.raises(HostError):
        run_per_call(s.selected.for_host(s.owner, attempt=other), replace(s.job, attempt=other),
                     journal=_PaidCallJournal(other, approval_ref=s.policy["approval_ref"],
                                              excluded_roots=(s.job.scratch,)),
                     destination=s.output, cancelled=ASKED_TO_CANCEL, poll_seconds=0.01,
                     sleep=lambda seconds: None, on_claim=None, on_failure=None)
    assert stub.calls == calls and stub.cancels == []
    assert s.publications == [s.output] and (s.output / "clip.mp4").read_bytes() == CLIP


CORRUPT = [
    "not_json", "wrong_schema", "undeclared_output", "repeated_output", "repeated_manifest_entry",
    "omitted_output", "content_differs", "bad_base64", "traversal_path", "absolute_path",
    "result_manifest", "failed_worker",
]


def corrupt_result(s, kind):
    """A worker result that is corrupt in the given way."""
    clip = {"path": "clip.mp4", "content_b64": base64.b64encode(CLIP).decode()}
    if kind == "not_json":
        return b"\xffnot json"
    if kind == "repeated_output":
        return result_document(s, outputs=[clip, clip])
    if kind == "repeated_manifest_entry":
        body = json.loads(result_document(s))
        body["manifest"]["outputs"] *= 2
        return json.dumps(body).encode()
    changes = {
        "wrong_schema": {"schema": "other"},
        "undeclared_output": {"outputs": [{"path": "extra.mp4", "content_b64": ""}]},
        "omitted_output": {"outputs": []},
        "content_differs": {"outputs": [{**clip, "content_b64": base64.b64encode(b"evil").decode()}]},
        "bad_base64": {"outputs": [{**clip, "content_b64": "not base64!"}]},
        "traversal_path": {"path": "../evil.mp4"},
        "absolute_path": {"path": "/tmp/evil.mp4"},
        "result_manifest": {"path": "manifest.json"},
        "failed_worker": {"returncode": 1},
    }[kind]
    return result_document(s, **changes)


REFUSAL = {
    "not_json": "not JSON", "wrong_schema": "agreed result document",
    "undeclared_output": "undeclared output", "repeated_output": "repeats an output",
    "repeated_manifest_entry": "repeats an output", "omitted_output": "omits a declared output",
    "content_differs": "differs from its manifest entry", "bad_base64": "not base64 text",
    "traversal_path": "unsafe output path", "absolute_path": "unsafe output path",
    "result_manifest": "may not deliver the result manifest", "failed_worker": "nonzero exit code",
}


@pytest.mark.parametrize("kind", CORRUPT)
def test_a_corrupt_result_publishes_nothing_and_the_call_stays_reattachable(recovery, stub, kind):
    s = recovery
    stub.state = "succeeded"
    stub.result = corrupt_result(s, kind)

    with pytest.raises(MachineRunError, match=REFUSAL[kind]):
        s.restart()
    assert stub.spawns == 1 and s.publications == []
    assert not s.output.exists() and sorted(p.name for p in s.job.scratch.iterdir()) == []
    assert s.journal.publication(s.attempt, "fc-1", s.output) is None

    # The corrupt document is that call's own result: a restart reattaches, is refused
    # again, and the attempt is never submitted a second time.
    with pytest.raises(MachineRunError, match=REFUSAL[kind]):
        s.restart()
    assert s.fetches == ["fc-1", "fc-1"] and s.publications == []
    assert s.state()["receipt"] is None and stub.spawns == 1
