"""Plan 133, M8: the Runtime host runs the reaper without anyone asking.

A serving host reaps at start and every ten minutes, for every registered
``generation.machine`` provider that contributes a reaper. Each provider here
is a real pack contribution whose ``reaper`` is the real ``ModalReaper`` over
a doubled account; the host, registry, journal and scheduler are real. No
credential, network, provider call or spend is real.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.generic_host import GenericPackHost
from astrid.core.execution.machine_attempts import _ProcessEvidence, SQLiteMachineAttemptJournal
from astrid.core.execution.machine_reaper import REAP_INTERVAL_S, MachineReapScheduler, read_call_records
from astrid.core.execution.machine_run import MachineAttempt, MachineJob, MachineRunError
from astrid.core.pack.identity import pack_digest
from astrid.sdk.storage_root import DATA_ROOT_ENV
from tests.packs.cloud_tools.test_submit import (  # noqa: E402,F401 - fixtures imported
    PRICED,
    pin,
    run,
    setup,
    stub,
)

GENERATION = Path(__file__).resolve().parents[3] / "astrid/packs/generation"
#: The shipped ``modal`` machine module. Its extension directory is named
#: ``generation.machine``, which no import statement can name, so the fixture
#: provider loads it by file path instead.
MODAL_MACHINE = (Path(__file__).resolve().parents[3]
                 / "astrid/packs/cloud_tools/extensions/generation.machine/machine.py")
LIFETIME = 100.0
T0 = 1_700_000_000.0

_DRIVER = '''
"""A ``generation.machine`` provider whose reaper is the real ``ModalReaper`` over a doubled account."""
import asyncio
import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

MACHINE_PY = {machine_py!r}


def _real_modal_machine():
    spec = importlib.util.spec_from_file_location("fixture_modal_machine", MACHINE_PY)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


ModalReaper = _real_modal_machine().ModalReaper

KIND = {kind!r}
TOKEN = KIND.upper() + "_TOKEN"
STATE = Path({state!r})


def _load():
    return json.loads(STATE.read_text(encoding="utf-8"))


def _save(state):
    spare = STATE.with_suffix(".tmp")
    spare.write_text(json.dumps(state), encoding="utf-8")
    os.replace(spare, STATE)


def _record(key, value):
    state = _load()
    state.setdefault(key, []).append(value)
    _save(state)
    return state


class Status:
    def __init__(self, terminal):
        self.is_terminal = terminal


class Stub:
    async def FunctionCallCancel(self, request):
        state = _record("cancels", [KIND, request.function_call_id, request.terminate_containers])
        if request.function_call_id in state["refuse"]:
            raise ConnectionError("provider unreachable")
        state = _load()
        state["calls"][request.function_call_id] = "cancelled"
        _save(state)
        return "stopped"


class Client:
    def __init__(self):
        self._stub = Stub()


class Transport:
    def status(self, call_id):
        state = _record("status", [KIND, call_id])
        if KIND in state["fail_listing"]:
            raise ConnectionError("provider unreachable")
        return Status(state["calls"].get(call_id, "exited") != "running")

    def _connect(self):
        return Client()

    def cancel(self, call_id):
        """Stop one call and report it stopped, the way ``ModalTransport.cancel`` reports.

        A call the provider already reports terminal is returned untouched, so no
        second stop is sent; otherwise the stop terminates the call's containers
        and the provider acknowledges it, which is what makes the status terminal.
        """
        if self.status(call_id).is_terminal:
            return Status(True)
        asyncio.run(self._connect()._stub.FunctionCallCancel(
            SimpleNamespace(function_call_id=call_id, terminate_containers=True)))
        return Status(True)


class Owner:
    def __init__(self, credentials):
        self._secret = credentials(TOKEN + "_SECRET")

    def transport(self):
        return Transport()

    def release(self):
        _record("released", KIND)


class Machine:
    def binding(self, *, pack_roots, holds, credentials, environ):
        if not credentials(TOKEN):
            raise ValueError("missing " + TOKEN + " credential")
        return Owner(credentials)

    def reaper(self, owner, records):
        return ModalReaper(owner.transport(), records)


MACHINE = Machine()
'''


def _until(predicate, timeout=15.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("fixture did not progress")
        time.sleep(0.01)


@pytest.fixture
def journal_root(tmp_path, monkeypatch):
    """The host journal lives under this test's data root.

    Point the shared resolver -- the one the journal, the reaper and
    ``PaidCallApproval`` all read -- at this test's root. Replacing the resolver
    itself would move only the journal and leave the approval where
    ``OfflineApprover`` wrote it, which is how a host refuses a paid call.
    """
    root = tmp_path / "host-state"
    monkeypatch.setenv(DATA_ROOT_ENV, str(root))
    return root


@pytest.fixture
def providers(tmp_path, monkeypatch):
    """Write registered ``generation.machine`` contributions whose account is a JSON file."""
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    state = tmp_path / "account.json"
    state.write_text(json.dumps({"calls": {}, "refuse": [], "fail_listing": []}), encoding="utf-8")
    generation = tmp_path / "machines"

    def create(kind):
        """A registered provider named ``kind`` in its own pack."""
        pack = kind + "_machines"
        root = generation / pack
        folder = root / "extensions/generation.machine"
        folder.mkdir(parents=True)
        (folder / "driver.py").write_text(
            _DRIVER.format(kind=kind, state=str(state), machine_py=str(MODAL_MACHINE)), encoding="utf-8")
        (folder / f"{kind}.yaml").write_text(
            "api: 2\nsummary: Run offline\nexample: test\neffects: edit\nentry: driver.py:MACHINE\n"
            "lifecycle: per_call\npaid: false\n", encoding="utf-8")
        (root / "pack.yaml").write_text(
            f"schema_version: 3\nid: {pack}\nname: Fixture\nversion: 1.0.0\ndescription: Test machine\n"
            "pack_api: '2.0'\npermissions: []\ndocumentation: {kind: none, reason: Test fixture}\n"
            "dependencies: {packs: [generation]}\n"
            f"resources:\n  - kind: extension\n    path: extensions/generation.machine/{kind}.yaml\n",
            encoding="utf-8")
        return SimpleNamespace(kind=kind, root=root, digest=pack_digest(root))

    return SimpleNamespace(create=create, state=lambda: json.loads(state.read_text(encoding="utf-8")),
                           write=lambda **changes: state.write_text(json.dumps({
                               **json.loads(state.read_text(encoding="utf-8")), **changes}), encoding="utf-8"))


def _host(*roots, credentials=True):
    source = {"SWEEPER_TOKEN": "id", "SWEEPER_TOKEN_SECRET": "secret",
              "ORBITER_TOKEN": "id", "ORBITER_TOKEN_SECRET": "secret"} if credentials else {}
    host = GenericPackHost(pack_roots=[*roots, GENERATION], credential_source=source)
    host.discover()
    return host


def _scheduler(host, clock, interval_s=REAP_INTERVAL_S):
    return MachineReapScheduler(host, interval_s=interval_s, now=lambda: clock[0])


def _attempt(name):
    return MachineAttempt(account_id="account", project_id="project", provider_binding="binding",
                          task_id="task-" + name, attempt_id="attempt-" + name,
                          approval_sha256=hashlib.sha256(name.encode()).hexdigest(), fence=1)


def _started(kind, name, *, reserved_at, lifetime=LIFETIME, finished=False, declared=True):
    """A host attempt that submitted a provider call: what its journal holds after ``commit_call_id``.

    ``finished`` marks an attempt whose publication was reserved, as a host that
    completed the call would hold it.
    """
    attempt = _attempt(name)
    job = MachineJob(entry=None, mode=None, policy={"kind": kind, **({"max_lifetime_s": lifetime} if declared else {})},
                     inputs={}, invocation_id="invocation-" + name, task_id=attempt.task_id, attempt_id=attempt.attempt_id,
                     scratch=Path("/nonexistent/scratch"), progress_path=Path("/nonexistent/progress"),
                     attempt=attempt)
    journal = SQLiteMachineAttemptJournal(attempt, excluded_roots=())
    assert journal.reserve_submit(attempt)
    journal.reserve_machine(job, reserved_at)
    call_id = "fc-" + name
    journal.commit_call_id(attempt, call_id)
    if finished:
        journal.reserve_publication(attempt, call_id, Path("/nonexistent/outputs"), "b" * 64,
                                    evidence=_ProcessEvidence(4321, 0))
    return call_id


def _running(*calls):
    return {"calls": {call: "running" for call in calls}}


def _stops(state):
    return [(kind, call) for kind, call, terminate in state["cancels"] if terminate is True]


# --- The feed: the journal's call records -------------------------------------#

def test_the_per_call_runner_records_the_call_it_may_start(journal_root, setup, stub):  # noqa: F811 - fixtures imported above
    """The real per-call runner over the pinned SDK's stand-in: the journal holds what the reaper needs."""
    class Claimed(Exception):
        """Stops the runner where a host would go on polling."""

    before = time.time()
    with pytest.raises(Claimed):
        run(setup, on_claim=lambda call_id: (_ for _ in ()).throw(Claimed()))
    (record,) = read_call_records()
    assert (record.kind, record.job_id, record.call_id, record.live) == (
        "modal", setup.attempt.idempotency_key, "fc-1", True)  # unfinished: the attempt owns its call
    assert record.max_lifetime_s == PRICED["max_run_seconds"]
    assert before <= record.reserved_at <= record.deadline == record.reserved_at + PRICED["max_run_seconds"]


def test_the_journal_shows_only_calls_with_a_recorded_lifetime(journal_root):
    assert read_call_records() == []  # no journal yet
    _started("sweeper", "plain", reserved_at=T0)
    _started("sweeper", "undeclared", reserved_at=T0, declared=False)
    assert [(r.call_id, r.deadline) for r in read_call_records()] == [("fc-plain", T0 + LIFETIME)]


# --- Runtime start and the ten-minute pass ------------------------------------#

def test_a_runtime_start_reaps_the_overdue_machine_a_crashed_client_left(journal_root, providers):
    crashed = _started("sweeper", "crashed", reserved_at=time.time() - LIFETIME - 3600)  # its client died hours ago
    fresh = _started("sweeper", "fresh", reserved_at=time.time())
    sweeper = providers.create("sweeper")
    providers.write(**_running(crashed, fresh))
    host = _host(sweeper.root)

    def receipts():
        reaper = host._machine_reaper
        return reaper.receipts if reaper is not None else []

    def serve():
        host.run(poll_seconds=0.01, max_tasks=1)  # the registered daemon's loop; the queue stays empty

    serving = threading.Thread(target=serve, daemon=True)
    serving.start()
    try:
        _until(lambda: len(receipts()) == 1)
        reaper = host._machine_reaper
        assert [(r.machine.id, r.reason, r.stopped) for r in reaper.receipts] == [(crashed, "overdue", True)]
    finally:
        host.shutdown()
    serving.join(timeout=15)
    assert not serving.is_alive() and host._machine_reaper is None
    _until(lambda: not any(t.name == "astrid-machine-reaper" and t.is_alive() for t in threading.enumerate()))
    assert _stops(providers.state()) == [("sweeper", crashed)]
    assert providers.state()["calls"]["fc-fresh"] == "running"


def test_the_ten_minute_pass_reaps_a_machine_that_goes_overdue_later(journal_root, providers):
    slow = _started("sweeper", "slow", reserved_at=T0)
    sweeper = providers.create("sweeper")
    providers.write(**_running(slow))
    clock, host = [T0 + LIFETIME / 2], _host(sweeper.root)
    assert REAP_INTERVAL_S == 600.0 and MachineReapScheduler(host)._interval_s == REAP_INTERVAL_S
    scheduler = _scheduler(host, clock, interval_s=0.02)
    scheduler.start()
    try:
        _until(lambda: providers.state().get("status"))  # the start pass listed the call
        assert scheduler.receipts == [] and providers.state()["calls"] == {"fc-slow": "running"}
        clock[0] = T0 + LIFETIME + 59  # within the grace: still the attempt's machine
        time.sleep(0.1)
        assert scheduler.receipts == []
        clock[0] = T0 + LIFETIME + 60  # the next pass finds it overdue
        _until(lambda: scheduler.receipts)
        assert [(r.machine.id, r.reason, r.stopped) for r in scheduler.receipts] == [("fc-slow", "overdue", True)]
    finally:
        scheduler.stop()
    assert not scheduler._thread and _stops(providers.state()) == [("sweeper", slow)]


def test_a_live_attempt_inside_its_deadline_is_never_stopped(journal_root, providers):
    live = _started("sweeper", "live", reserved_at=T0 - LIFETIME + 30)  # 30s of life left
    unowned = _started("sweeper", "published", reserved_at=T0, finished=True)
    other = _started("orbiter", "foreign", reserved_at=T0)  # another provider's call: never shown to sweeper
    sweeper = providers.create("sweeper")
    providers.write(**_running(live, unowned, other, "fc-untagged"))
    clock, host = [T0], _host(sweeper.root)
    assert [(r.machine.id, r.reason, r.stopped) for r in _scheduler(host, clock).reap_once()] == [(unowned, "unowned", True)]
    seen = [call for kind, call in providers.state()["status"]]
    assert sorted(set(seen)) == [live, unowned] and "fc-untagged" not in seen  # untagged at the provider: never listed
    assert providers.state()["calls"]["fc-live"] == "running" and providers.state()["calls"]["fc-untagged"] == "running"


def test_a_restart_mid_attempt_keeps_the_attempts_machine(journal_root, providers):
    live = _started("sweeper", "reattach", reserved_at=T0)
    providers.write(**_running(live))
    clock = [T0 + LIFETIME / 2]
    sweeper = providers.create("sweeper")
    first = _host(sweeper.root)
    assert _scheduler(first, clock).reap_once() == []
    # A new host process over the same journal: the attempt is unfinished, so its call is still owned.
    second = _host(sweeper.root)
    assert _scheduler(second, clock).reap_once() == []
    assert providers.state().get("cancels", []) == [] and providers.state()["calls"] == {"fc-reattach": "running"}
    clock[0] = T0 + LIFETIME + 60
    assert [(r.machine.id, r.reason, r.stopped) for r in _scheduler(second, clock).reap_once()] == [
        ("fc-reattach", "overdue", True)]  # past its lifetime, a live owner no longer protects it


def test_every_stop_leaves_a_receipt_even_when_the_provider_refuses(journal_root, providers):
    refused = _started("sweeper", "refused", reserved_at=T0, finished=True)
    confirmed = _started("sweeper", "confirmed", reserved_at=T0, finished=True)
    sweeper = providers.create("sweeper")
    providers.write(**_running(refused, confirmed), refuse=[refused])
    scheduler = _scheduler(_host(sweeper.root), [T0])
    receipts = scheduler.reap_once()
    assert [(r.machine.id, r.reason, r.stopped) for r in receipts] == [
        ("fc-refused", "unowned", False), ("fc-confirmed", "unowned", True)]
    assert scheduler.receipts == receipts  # one receipt per stop, failed or not
    assert providers.state()["calls"] == {"fc-confirmed": "cancelled", "fc-refused": "running"}


def test_one_provider_fault_does_not_end_the_pass_for_another(journal_root, providers):
    broken = _started("sweeper", "broken", reserved_at=T0, finished=True)
    healthy = _started("orbiter", "healthy", reserved_at=T0, finished=True)
    sweeper, orbiter = providers.create("sweeper"), providers.create("orbiter")
    providers.write(**_running(broken, healthy), fail_listing=["sweeper"])
    scheduler = _scheduler(_host(sweeper.root, orbiter.root), [T0])
    assert [(r.machine.id, r.stopped) for r in scheduler.reap_once()] == [("fc-healthy", True)]
    assert providers.state()["calls"] == {"fc-broken": "running", "fc-healthy": "cancelled"}
    providers.write(fail_listing=[])
    assert [(r.machine.id, r.stopped) for r in scheduler.reap_once()] == [("fc-broken", True)]
    assert sorted(providers.state()["released"]) == ["orbiter", "orbiter", "sweeper", "sweeper"]  # no owner outlives a pass


def test_no_reap_reaches_a_provider_without_a_token(journal_root, providers):
    overdue = _started("sweeper", "tokenless", reserved_at=T0 - LIFETIME - 3600)
    sweeper = providers.create("sweeper")
    providers.write(**_running(overdue))
    scheduler = _scheduler(_host(sweeper.root, credentials=False), [T0])
    assert scheduler.reap_once() == [] and scheduler.receipts == []
    state = providers.state()
    assert state["calls"] == {"fc-tokenless": "running"} and not {"status", "cancels"} & set(state)


def test_an_unreadable_journal_stops_nothing(journal_root, providers):
    overdue = _started("sweeper", "locked", reserved_at=T0 - LIFETIME - 3600)
    sweeper = providers.create("sweeper")
    providers.write(**_running(overdue))
    path = journal_root / "machine-attempts" / "attempts.sqlite3"
    path.chmod(0o644)  # no longer the owner's private journal
    try:
        with pytest.raises(MachineRunError, match="private"):
            _scheduler(_host(sweeper.root), [T0]).reap_once()
    finally:
        path.chmod(0o600)
    state = providers.state()
    assert state["calls"] == {"fc-locked": "running"} and not {"status", "cancels"} & set(state)


# --- Races --------------------------------------------------------------------#

def test_a_reap_racing_a_live_attempt_never_stops_its_machine(journal_root, providers):
    old = _started("sweeper", "old", reserved_at=T0, finished=True)
    sweeper = providers.create("sweeper")
    providers.write(**_running(old))
    scheduler = _scheduler(_host(sweeper.root), [T0 + 1000])
    outcome = {}
    racing = threading.Thread(target=lambda: outcome.update(receipts=scheduler.reap_once()), daemon=True)

    racing.start()
    # The pass has read the journal (it is listing the provider now) when another host thread
    # wins a submit slot and commits a call ID: not in this snapshot, so not listed, so not stopped.
    _until(lambda: providers.state().get("status"))
    late = _started("sweeper", "late", reserved_at=T0 + 1000)
    providers.write(calls={**providers.state()["calls"], late: "running"})
    racing.join(timeout=15)
    assert [(r.machine.id, r.reason) for r in outcome["receipts"]] == [(old, "unowned")]
    assert late not in [call for _, call in providers.state()["status"]]
    assert providers.state()["calls"][late] == "running"
    # The next pass sees it as a live attempt inside its deadline and leaves it alone.
    assert _scheduler(_host(sweeper.root), [T0 + 1001]).reap_once() == []
    assert providers.state()["calls"][late] == "running" and late in [call for _, call in providers.state()["status"]]


def test_a_restart_mid_attempt_survives_a_reap_in_flight(journal_root, providers):
    """Stop during a pass: the thread ends after it, and a new host reaps from the same journal."""
    live = _started("sweeper", "kept", reserved_at=T0)
    sweeper = providers.create("sweeper")
    providers.write(**_running(live))
    clock, host = [T0], _host(sweeper.root)
    scheduler = _scheduler(host, clock, interval_s=3600)
    scheduler.start()
    try:
        _until(lambda: providers.state().get("status"))
    finally:
        scheduler.stop()
    assert not scheduler._thread
    _until(lambda: not any(t.name == "astrid-machine-reaper" and t.is_alive() for t in threading.enumerate()))
    assert providers.state().get("cancels", []) == []
    clock[0] = T0 + LIFETIME + 60
    restarted = _scheduler(_host(sweeper.root), clock)
    assert [(r.machine.id, r.reason) for r in restarted.reap_once()] == [(live, "overdue")]
