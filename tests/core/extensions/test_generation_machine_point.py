"""Plan 32 T5: the generation.machine point, its RunPod contribution and the core driver."""

from __future__ import annotations

import inspect
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution import machine_run
from astrid.core.execution.machine_run import (
    MachineAttempt,
    MachineJob,
    MachineRunCancelled,
    MachineRunError,
    run_on_machine,
)
from astrid.core.extensions import registry as reg
from astrid.core.extensions.registry import ExtensionRegistry, ExtensionUnavailable
from tests.test_generic_host_result_json import host_case as host_case

REQUIRED = ("claim", "start", "poll", "cancel", "fetch", "release")


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> ExtensionRegistry:
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())
    return ExtensionRegistry().load()


def test_generation_machine_point_is_declared_on_the_agent_side(registry: ExtensionRegistry) -> None:
    point = next(p for p in registry.points() if p.id == "generation.machine")
    assert point.side == "agent"
    assert point.protocol is not None
    assert not [p for p in registry.problems() if "generation.machine" in str(getattr(p, "id", ""))]


def test_registry_resolves_the_runpod_machine_and_checks_the_protocol(registry: ExtensionRegistry) -> None:
    contribution = registry.resolve("generation.machine", "runpod")
    assert contribution.id == "runpod.runpod"
    machine = registry.entry(contribution)  # runs the protocol check; raises if a method is missing
    for name in REQUIRED:
        assert callable(getattr(machine, name)), name
    params = {n: list(inspect.signature(getattr(machine, n)).parameters) for n in REQUIRED}
    assert params["claim"] == ["job", "cancelled"]
    assert params["start"] == ["lease", "job", "cancelled"]
    assert params["poll"] == ["run"]
    assert params["cancel"] == ["run"]
    assert params["fetch"] == ["run", "destination"]
    assert params["release"][:2] == ["lease", "warm"]
    assert machine_run.resolve_machine("runpod", registry) is machine


def test_local_and_attached_are_built_in_not_contributions(registry: ExtensionRegistry) -> None:
    for kind in ("local", "attached"):
        with pytest.raises(MachineRunError, match="built-in"):
            machine_run.resolve_machine(kind, registry)


def test_a_machine_missing_a_method_fails_the_protocol(registry: ExtensionRegistry) -> None:
    point = next(p for p in registry.points() if p.id == "generation.machine")

    class _NoCancel:
        def claim(self, job): ...
        def start(self, lease, job): ...
        def poll(self, run): ...
        def fetch(self, run, destination): ...
        def release(self, lease, warm): ...

    with pytest.raises(reg._LoadFailure):
        registry._check_protocol(point, _NoCancel())


class RentedDirMachine:
    """A further machine kind: an in-memory 'rented' directory, through the same contract."""

    def __init__(self, polls_before_exit: int = 2) -> None:
        self.events: list[tuple] = []
        self.polls_before_exit = polls_before_exit
        self.released: list[bool] = []

    def claim(self, job):
        self.events.append(("claim", job.entry))
        return {"lease": 1, "released": False}

    def start(self, lease, job):
        self.events.append(("start",))
        return {"lease": lease, "job": job, "polls": 0}

    def poll(self, run):
        run["polls"] += 1
        Path(run["job"].progress_path).write_text(f'{{"phase": "executing", "current": {run["polls"]}}}')
        self.events.append(("poll", run["polls"]))
        return {"state": "exited" if run["polls"] >= self.polls_before_exit else "running"}

    def cancel(self, run):
        self.events.append(("cancel",))
        self.release(run["lease"], False)

    def fetch(self, run, destination):
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "out.txt").write_text("done")
        self.events.append(("fetch",))
        return {"files": {"out.txt": str(destination / "out.txt")}}

    def release(self, lease, warm):
        if lease["released"]:
            return
        lease["released"] = True
        self.released.append(warm)
        self.events.append(("release", warm))


def _job(tmp_path: Path) -> MachineJob:
    return MachineJob(entry="cpu-image", mode="t2i", policy={"kind": "test"}, inputs={},
                      invocation_id="t:a:1", task_id="t", attempt_id="a", scratch=tmp_path,
                      progress_path=tmp_path / ".astrid-progress.json")


def test_the_test_machine_runs_a_job_through_the_same_contract(registry, tmp_path) -> None:
    point = next(p for p in registry.points() if p.id == "generation.machine")
    machine = RentedDirMachine()
    registry._check_protocol(point, machine)
    fetched = run_on_machine(machine, _job(tmp_path), destination=tmp_path / "outputs",
                             cancelled=lambda: False, sleep=lambda s: None)
    assert fetched["files"] == {"out.txt": str(tmp_path / "outputs" / "out.txt")}
    assert [e[0] for e in machine.events] == ["claim", "start", "poll", "poll", "fetch", "release"]
    assert machine.released == [True]  # success settles warm
    assert '"current": 2' in (tmp_path / ".astrid-progress.json").read_text()


def test_machine_poll_backoff_reaches_default_cap(tmp_path) -> None:
    machine = RentedDirMachine(polls_before_exit=7)
    sleeps = []
    run_on_machine(machine, _job(tmp_path), destination=tmp_path / "outputs",
                   cancelled=lambda: False, sleep=sleeps.append)
    assert sleeps == [1.0, 1.5, 2.25, 3.375, 5.0, 5.0]
    assert len([event for event in machine.events if event[0] == "poll"]) == 7


def test_machine_poll_backoff_respects_subsecond_cap(tmp_path) -> None:
    machine = RentedDirMachine(polls_before_exit=7)
    sleeps = []
    run_on_machine(machine, _job(tmp_path), destination=tmp_path / "outputs",
                   cancelled=lambda: False, poll_seconds=0.05, sleep=sleeps.append)
    assert sleeps == [0.05] * 6


def test_machine_claim_can_receive_the_existing_cancel_callback(tmp_path) -> None:
    received = []

    class WaitingMachine(RentedDirMachine):
        def claim(self, job, *, cancelled=None):
            received.append(cancelled)
            return super().claim(job)

    callback = lambda: False
    machine = WaitingMachine()
    run_on_machine(machine, _job(tmp_path), destination=tmp_path / "outputs",
                   cancelled=callback, sleep=lambda seconds: None)
    assert received == [callback] and machine.released == [True]


def test_a_cancelled_run_stops_the_job_then_releases_cold(tmp_path) -> None:
    machine = RentedDirMachine(polls_before_exit=10)
    polls = iter([False, False, True])
    with pytest.raises(MachineRunCancelled):
        run_on_machine(machine, _job(tmp_path), destination=tmp_path / "outputs",
                       cancelled=lambda: next(polls), sleep=lambda s: None)
    assert [e[0] for e in machine.events] == ["claim", "start", "poll", "cancel", "release"]
    assert machine.released == [False]


def test_machine_start_receives_the_same_cancel_callback_as_claim(tmp_path) -> None:
    received = []

    class CancellableMachine(RentedDirMachine):
        def claim(self, job, *, cancelled=None):
            received.append(cancelled)
            return super().claim(job)

        def start(self, lease, job, *, cancelled=None):
            received.append(cancelled)
            return super().start(lease, job)

    callback = lambda: False
    machine = CancellableMachine()
    run_on_machine(machine, _job(tmp_path), destination=tmp_path / "outputs",
                   cancelled=callback, sleep=lambda seconds: None)
    assert received == [callback, callback]
    assert machine.released == [True]


def test_a_failed_fetch_releases_cold(tmp_path) -> None:
    machine = RentedDirMachine()

    def broken(run, destination):
        raise RuntimeError("digest mismatch")

    machine.fetch = broken
    with pytest.raises(RuntimeError, match="digest mismatch"):
        run_on_machine(machine, _job(tmp_path), destination=tmp_path / "outputs",
                       cancelled=lambda: False, sleep=lambda s: None)
    assert machine.released == [False]


# Plan 32 R18-1. Read the actual machine point and real contribution manifests.
# Only pack discovery and the in-memory provider implementations are fixtures.
@pytest.fixture
def machines(tmp_path, monkeypatch):
    folder = tmp_path / "cloud_tools" / "extensions" / machine_run.POINT
    folder.mkdir(parents=True)
    pack = Path(__file__).resolve().parents[3] / "astrid/packs/generation"
    records = [SimpleNamespace(id="generation", pack_dir=pack),
               SimpleNamespace(id="cloud_tools", pack_dir=folder.parents[1])]
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())

    def load(**rows):
        for kind, (api, entry, declarations) in rows.items():
            attr = f"fixture_{id(entry)}"
            monkeypatch.setattr(sys.modules[__name__], attr, entry, raising=False)
            (folder / f"{kind}.yaml").write_text(
                f"api: {api}\nsummary: Run a test job\nexample: test\neffects: edit\n"
                f"entry: {__name__}:{attr}\n{declarations}\n", encoding="utf-8"
            )
        return ExtensionRegistry(roots=(), sdk_root=tmp_path / "no-sdk",
                                 discover=lambda **kwargs: records).load()

    return load


RETAINED = "lifecycle: retained\npaid: true"
PER_CALL = "lifecycle: per_call\npaid: false"


class _Owner:
    def get(self, *, kind, engine, preferences, job):
        return self

    def close(self): ...
    def observe(self): ...
    def begin(self, lease, cancel): ...
    def done(self, lease): ...


class _Provider:
    def binding(self, *, pack_roots, holds, credentials, environ):
        self.events.append(("binding",))
        return _Owner()

    def validate_policy(self, policy):
        if policy.get("engine") == "unsupported":
            raise MachineRunError("unsupported engine")


class _Retained(_Provider, RentedDirMachine):
    def for_host(self, adapter, *, begin, done):
        return self

    def describe(self, lease):
        self.events.append(("describe",))
        return {"id": lease["lease"]}

    def claim(self, job, *, cancelled=None):
        return super().claim(job)

    def start(self, lease, job, *, cancelled=None):
        return super().start(lease, job)


class _Call(_Provider):
    def __init__(self):
        self.events = []
        self.calls = {}

    def for_host(self, adapter):
        return self

    def describe(self, call_id):
        self.events.append(("describe", call_id))
        return {"id": call_id}

    def submit(self, job, *, cancelled, before_paid_call=None):
        # The host's paid boundary is the last thing before transport, exactly
        # as a real driver crosses it, so a refusal records no submit at all.
        if callable(before_paid_call):
            before_paid_call()
        self.events.append(("submit", job.attempt.key, cancelled))
        self.calls[job.attempt.key] = "call-1"
        return "call-1"

    def recover(self, attempt):
        self.events.append(("recover", attempt.key))
        return self.calls.get(attempt.key)

    def poll(self, call_id):
        self.events.append(("poll", call_id))
        return {"state": "exited"}

    def fetch(self, call_id, destination):
        self.events.append(("fetch", call_id))
        return {"files": {}}

    def cancel(self, call_id):
        self.events.append(("cancel", call_id))
        return call_id in self.calls.values()


def _owner(machine):
    return machine.binding(pack_roots=(), holds=None, credentials=lambda name: None, environ={})


def _bind_retained(machine):
    return machine.for_host(object(), begin=lambda lease: None, done=lambda lease: None)


def test_runpod_host_still_binds_with_deferred_cleanup_and_failure_hooks(registry):
    machine = _bind_retained(machine_run.resolve_machine("runpod", registry))
    for name in (*REQUIRED, "describe", "defer_cleanup", "failure_recorder"):
        assert callable(getattr(machine, name)), name


@pytest.mark.parametrize("reverse", [False, True])
def test_machine_manifest_api_is_per_contribution_in_both_load_orders(machines, reverse):
    legacy, shared, call = RentedDirMachine(), _Retained(), _Call()
    registry = machines(old=(1, legacy, ""), wrong=(2, legacy, RETAINED),
                        compatible=(1, shared, ""), rented=(2, shared, RETAINED),
                        burst=(2, call, PER_CALL), wrong_old=(1, call, ""))
    point = next(p for p in registry.points() if p.id == machine_run.POINT)
    assert (point.version, point.min_supported) == (2, 1)
    names = ["old", "compatible", "wrong_old", "wrong", "rented", "burst"]
    if reverse:
        names.reverse()
    entries = {}
    for kind in names:
        if kind.startswith("wrong"):
            with pytest.raises(ExtensionUnavailable, match="protocol"):
                machine_run.resolve_machine(kind, registry)
        else:
            entries[kind] = machine_run.resolve_machine(kind, registry)
    for kind, entry in reversed(entries.items()):
        assert machine_run.resolve_machine(kind, registry) is entry
        assert entry.contribution.id == f"cloud_tools.{kind}"
    assert entries["compatible"].contribution.entry == entries["rented"].contribution.entry
    assert entries["compatible"].lifecycle is entries["compatible"].paid is None
    assert (entries["rented"].lifecycle, entries["rented"].paid) == ("retained", True)
    assert (entries["burst"].lifecycle, entries["burst"].paid) == ("per_call", False)
    assert legacy.events == shared.events == call.events == []


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize(("field", "changed"), [("paid", False), ("paid", 1), ("lifecycle", "per_call")])
def test_machine_refuses_changed_declarations_under_the_same_ref(machines, cached, field, changed):
    provider = _Retained()
    registry = machines(rented=(2, provider, RETAINED))
    resolved = registry.resolve(machine_run.POINT, "rented")
    ref = resolved.ref
    machine = registry.entry(resolved) if cached else None

    resolved.fields[field] = changed
    assert resolved.ref == ref
    with pytest.raises(ExtensionUnavailable) as caught:
        registry.entry(resolved)
    assert caught.value.reason == "custody"
    if cached:
        assert machine.contribution.ref == ref
        assert machine.contribution.fields == {"lifecycle": "retained", "paid": True}
        assert machine.lifecycle == "retained" and machine.paid is True

    registry.load(refresh=True)
    fresh = machine_run.resolve_machine("rented", registry)
    assert fresh.contribution.ref == ref
    assert fresh.lifecycle == "retained" and fresh.paid is True
    assert provider.events == []


def test_cached_machine_exposes_read_only_declarations(machines):
    provider = _Retained()
    registry = machines(rented=(2, provider, RETAINED))
    machine = machine_run.resolve_machine("rented", registry)
    with pytest.raises(TypeError):
        machine.contribution.fields["paid"] = False
    with pytest.raises(TypeError):
        machine.contribution.fields["lifecycle"] = "per_call"
    assert machine_run.resolve_machine("rented", registry) is machine
    assert machine.contribution.fields == {"lifecycle": "retained", "paid": True}
    assert machine.lifecycle == "retained" and machine.paid is True
    assert provider.events == []


def test_api_one_is_driver_compatible_without_granting_host_capabilities(machines, tmp_path):
    legacy = RentedDirMachine()
    registry = machines(old=(1, legacy, ""))
    machine = machine_run.resolve_machine("old", registry)
    with pytest.raises(MachineRunError, match="for_host"):
        _bind_retained(machine)
    with pytest.raises(MachineRunError, match="binding"):
        _owner(machine)
    with pytest.raises(MachineRunError, match="policy"):
        machine_run.resolve_machine("old", registry, policy={"kind": "old"})
    assert legacy.events == []
    run_on_machine(machine, _job(tmp_path), destination=tmp_path / "out",
                   cancelled=lambda: False, sleep=lambda seconds: None)
    assert legacy.released == [True]


def test_api_one_forwarding_fetch_wrapper_resolves_and_completes_a_job(machines, tmp_path):
    class ForwardingFetchMachine(RentedDirMachine):
        def fetch(self, *args, **kwargs):
            return super().fetch(*args, **kwargs)

    provider = ForwardingFetchMachine()
    registry = machines(forwarding=(1, provider, ""))
    machine = machine_run.resolve_machine("forwarding", registry)
    destination = tmp_path / "out"
    fetched = run_on_machine(machine, _job(tmp_path), destination=destination,
                             cancelled=lambda: False, sleep=lambda seconds: None)
    assert fetched["files"] == {"out.txt": str(destination / "out.txt")}
    assert (destination / "out.txt").read_text() == "done"
    assert provider.released == [True]
    assert [e[0] for e in provider.events] == ["claim", "start", "poll", "poll", "fetch", "release"]


def test_api_one_all_six_forwarding_wrappers_resolve_and_complete_a_job(machines, tmp_path):
    inner = RentedDirMachine()

    class ForwardingMachine:
        def claim(self, *args, **kwargs):
            return inner.claim(*args, **kwargs)

        def start(self, *args, **kwargs):
            return inner.start(*args, **kwargs)

        def poll(self, *args, **kwargs):
            return inner.poll(*args, **kwargs)

        def cancel(self, *args, **kwargs):
            return inner.cancel(*args, **kwargs)

        def fetch(self, *args, **kwargs):
            return inner.fetch(*args, **kwargs)

        def release(self, *args, **kwargs):
            return inner.release(*args, **kwargs)

    registry = machines(forwarding=(1, ForwardingMachine(), ""))
    machine = machine_run.resolve_machine("forwarding", registry)
    destination = tmp_path / "out"
    fetched = run_on_machine(machine, _job(tmp_path), destination=destination,
                             cancelled=lambda: False, sleep=lambda seconds: None)
    assert fetched["files"] == {"out.txt": str(destination / "out.txt")}
    assert (destination / "out.txt").read_text() == "done"
    assert inner.released == [True]
    assert [e[0] for e in inner.events] == ["claim", "start", "poll", "poll", "fetch", "release"]


def test_api_one_forwarding_wrapper_with_keyword_only_cancellation_completes_a_job(machines, tmp_path):
    received = []

    class ForwardingCancellableMachine(RentedDirMachine):
        def claim(self, *args, cancelled=None, **kwargs):
            received.append(cancelled)
            return super().claim(*args, **kwargs)

        def start(self, *args, cancelled=None, **kwargs):
            received.append(cancelled)
            return super().start(*args, **kwargs)

    provider = ForwardingCancellableMachine()
    registry = machines(forwarding=(1, provider, ""))
    machine = machine_run.resolve_machine("forwarding", registry)
    destination = tmp_path / "out"
    callback = lambda: False
    fetched = run_on_machine(machine, _job(tmp_path), destination=destination,
                             cancelled=callback, sleep=lambda seconds: None)
    assert received == [callback, callback]
    assert fetched["files"] == {"out.txt": str(destination / "out.txt")}
    assert (destination / "out.txt").read_text() == "done"
    assert provider.released == [True]
    assert [e[0] for e in provider.events] == ["claim", "start", "poll", "poll", "fetch", "release"]


@pytest.mark.parametrize(("name", "replacement"), [
    ("claim", lambda job, *cancelled, **kwargs: None),
    ("claim", lambda job, cancelled=None, /, **kwargs: None),
    ("start", lambda lease, job, *cancelled, **kwargs: None),
    ("start", lambda lease, job, cancelled=None, /, **kwargs: None),
])
def test_api_one_misleading_cancellation_controls_fail_the_protocol(machines, name, replacement):
    provider = RentedDirMachine()
    setattr(provider, name, replacement)
    registry = machines(misleading=(1, provider, ""))
    with pytest.raises(ExtensionUnavailable, match=name):
        machine_run.resolve_machine("misleading", registry)
    assert provider.events == []


def test_legacy_host_checks_description_and_cancellation_before_binding(machines):
    missing_description = _Retained()
    missing_description.describe = None
    missing_callback = _Retained()
    missing_callback.start = lambda lease, job: pytest.fail("unexpected start")
    registry = machines(first=(1, missing_description, ""), second=(1, missing_callback, ""))
    for kind, control in (("first", "describe"), ("second", "cancelled")):
        with pytest.raises(MachineRunError, match=control):
            _bind_retained(machine_run.resolve_machine(kind, registry))
    assert missing_description.events == missing_callback.events == []


@pytest.mark.parametrize("operation", [
    "start", "describe", "poll", "cancel", "fetch", "release", "defer_cleanup",
    "release_after_storage_refusal", "failure_recorder",
])
def test_unbound_retained_operations_never_reach_the_provider(machines, tmp_path, operation):
    provider = _Retained()
    provider.defer_cleanup = lambda register: provider.events.append(("defer_cleanup",))
    provider.release_after_storage_refusal = lambda machine, op: provider.events.append(("release",))
    provider.failure_recorder = lambda job, machine_of, timing: provider.events.append(("recorder",))
    entry = machine_run.resolve_machine("rented", machines(rented=(2, provider, RETAINED)))
    job = replace(_job(tmp_path), policy={"kind": "rented"})
    lease = {"lease": 1, "released": False}
    run = {"lease": lease, "job": job, "polls": 0}
    args = {
        "start": (lease, job), "describe": (lease,), "poll": (run,), "cancel": (run,),
        "fetch": (run, tmp_path), "release": (lease, False), "defer_cleanup": (lambda fn: None,),
        "release_after_storage_refusal": ("machine", "op"), "failure_recorder": (job, lambda: None, None),
    }
    with pytest.raises(MachineRunError, match="host binding"):
        getattr(entry, operation)(*args[operation])
    assert provider.events == []


@pytest.mark.parametrize("operation", ["describe", "poll", "cancel", "fetch", "failure_recorder"])
def test_unbound_per_call_operations_never_reach_the_provider(machines, tmp_path, operation):
    provider = _Call()
    provider.failure_recorder = lambda job, machine_of, timing: provider.events.append(("recorder",))
    entry = machine_run.resolve_machine("burst", machines(burst=(2, provider, PER_CALL)))
    args = {"fetch": ("call-1", tmp_path), "failure_recorder": (_job(tmp_path), lambda: None, None)}
    with pytest.raises(MachineRunError):
        getattr(entry, operation)(*args.get(operation, ("call-1",)))
    assert provider.events == []


@pytest.mark.parametrize(("driver", "fields"), [(_Retained, RETAINED), (_Call, PER_CALL)])
def test_api_two_local_preflight_needs_no_binding(machines, driver, fields):
    provider = driver()
    provider.entry_refusal = lambda entry: f"cannot ship {entry}"
    registry = machines(test=(2, provider, fields))
    entry = machine_run.resolve_machine("test", registry, policy={"kind": "test"})
    assert entry.entry_refusal("local") == "cannot ship local"
    assert provider.events == []


def test_retained_start_rechecks_binding_policy_and_cancellation(machines, tmp_path):
    provider = _Retained()
    entry = machine_run.resolve_machine("rented", machines(rented=(2, provider, RETAINED)))
    job = replace(_job(tmp_path), policy={"kind": "rented"})
    lease = {"lease": 1, "released": False}
    with pytest.raises(MachineRunError, match="host binding"):
        entry.start(lease, job, cancelled=lambda: False)
    machine = _bind_retained(entry)
    with pytest.raises(MachineRunError, match="policy"):
        machine.start(lease, _job(tmp_path), cancelled=lambda: False)
    with pytest.raises(MachineRunError, match="unsupported engine"):
        machine.start(lease, replace(job, policy={**job.policy, "engine": "unsupported"}),
                      cancelled=lambda: False)
    with pytest.raises(MachineRunError, match="cancellation"):
        machine.start(lease, job)
    with pytest.raises(MachineRunError, match="cancellation"):
        machine.start(lease, job, cancelled=None)
    with pytest.raises(MachineRunCancelled, match="before start"):
        machine.start(lease, job, cancelled=lambda: True)
    assert provider.events == []


@pytest.mark.parametrize(("api", "reply", "confirmed"), [
    (1, None, True),
    (2, True, True),
    (2, False, False),
    (2, None, False),
    (2, 1, False),
])
def test_running_job_cancellation_requires_api_two_acknowledgement(
    machines, tmp_path, api, reply, confirmed,
):
    class Provider(_Retained):
        def cancel(self, run):
            self.events.append(("cancel",))
            return reply

    provider = Provider()
    registry = machines(test=(api, provider, RETAINED if api == 2 else ""))
    machine = _bind_retained(machine_run.resolve_machine("test", registry))
    failures = []
    with pytest.raises(MachineRunError) as error:
        run_on_machine(machine, _job(tmp_path), destination=tmp_path / "out",
                       cancelled=lambda: ("poll", 1) in provider.events,
                       sleep=lambda seconds: None, on_failure=failures.append)
    if confirmed:
        assert isinstance(error.value, MachineRunCancelled)
        assert "remote job was stopped" in str(error.value)
    else:
        assert not isinstance(error.value, MachineRunCancelled)
        assert "cancellation was not confirmed" in str(error.value)
    assert [(f["stage"], f["failure"]) for f in failures] == [("cancel", error.value)]
    assert [event[0] for event in provider.events] == ["claim", "start", "poll", "cancel", "release"]
    assert provider.released == [False]


@pytest.mark.parametrize("handle", ["attribute", "mapping"])
@pytest.mark.parametrize(("job_id", "state", "confirmed"), [
    ("job-1", "cancelled", True),
    ("job-1", "exited", True),
    ("job-1", "running", False),
    ("job-2", "cancelled", False),
    (None, "cancelled", False),
])
def test_retained_stop_receipt_must_confirm_the_exact_job(machines, handle, job_id, state, confirmed):
    provider = _Retained()
    receipt = {"id": job_id, "state": state}
    provider.cancel = lambda run: receipt
    registry = machines(test=(2, provider, RETAINED))
    machine = _bind_retained(machine_run.resolve_machine("test", registry))
    identity = "job-1" if job_id else None
    run = {"job_id": identity} if handle == "mapping" else SimpleNamespace(job_id=identity)
    if confirmed:
        assert machine.cancel(run) == receipt
    else:
        with pytest.raises(MachineRunError, match="cancellation was not confirmed"):
            machine.cancel(run)


@pytest.mark.parametrize(("run", "receipt_id"), [
    ({}, "job-1"),
    ({"job_id": ""}, ""),
    ({"job_id": "  "}, "  "),
    ({"job_id": None}, None),
    ({"job_id": 123}, 123),
])
def test_retained_stop_receipt_rejects_mapping_runs_without_a_nonempty_job_id(machines, run, receipt_id):
    provider = _Retained()
    provider.cancel = lambda run: {"id": receipt_id, "state": "cancelled"}
    registry = machines(test=(2, provider, RETAINED))
    machine = _bind_retained(machine_run.resolve_machine("test", registry))
    with pytest.raises(MachineRunError, match="cancellation was not confirmed"):
        machine.cancel(run)


def test_documented_mapping_run_confirms_cancellation_by_receipt(machines, tmp_path):
    class Provider(_Retained):
        def start(self, lease, job, *, cancelled=None):
            self.events.append(("start",))
            return {"lease": lease, "job": job, "polls": 0, "job_id": "job-1"}

        def cancel(self, run):
            self.events.append(("cancel", run["job_id"]))
            return {"id": run["job_id"], "state": "cancelled"}

    provider = Provider()
    registry = machines(test=(2, provider, RETAINED))
    machine = _bind_retained(machine_run.resolve_machine("test", registry))
    failures = []
    with pytest.raises(MachineRunError) as error:
        run_on_machine(machine, _job(tmp_path), destination=tmp_path / "out",
                       cancelled=lambda: ("poll", 1) in provider.events,
                       sleep=lambda seconds: None, on_failure=failures.append)
    assert isinstance(error.value, MachineRunCancelled)
    assert "remote job was stopped" in str(error.value)
    assert [(f["stage"], f["failure"]) for f in failures] == [("cancel", error.value)]
    assert [event[0] for event in provider.events] == ["claim", "start", "poll", "cancel", "release"]
    assert provider.released == [False]


def test_retained_hosts_keep_the_existing_driver_and_explicit_machine_policy(machines, tmp_path):
    provider = _Retained()
    registry = machines(rented=(2, provider, RETAINED))
    policy = {"kind": "rented", "machine": "existing", "idle_timeout_s": 1}
    entry = machine_run.resolve_machine("rented", registry, policy=policy)
    with pytest.raises(MachineRunError, match="host binding"):
        entry.claim(_job(tmp_path), cancelled=lambda: False)
    owner = _owner(entry)
    machine = entry.for_host(owner, begin=lambda lease: None, done=owner.done)
    assert machine.lifecycle == "retained" and not hasattr(machine, "submit")
    with pytest.raises(MachineRunError, match="policy"):
        machine.claim(_job(tmp_path), cancelled=lambda: False)
    assert provider.events == [("binding",)]
    run_on_machine(machine, replace(_job(tmp_path), policy=policy), destination=tmp_path / "out",
                   cancelled=lambda: False, sleep=lambda seconds: None)
    assert [event[0] for event in provider.events] == [
        "binding", "claim", "start", "poll", "poll", "fetch", "release"
    ]


@pytest.mark.parametrize(("api", "fields"), [
    (1, RETAINED), (2, ""), (2, "paid: true"), (2, "lifecycle: retained"),
    (2, "lifecycle: guessed\npaid: true"), (2, "lifecycle: retained\npaid: 1"), (3, RETAINED),
])
def test_machine_declarations_do_not_default_or_upgrade_an_entry(machines, api, fields):
    provider = _Retained()
    registry = machines(rented=(api, provider, fields))
    with pytest.raises(ExtensionUnavailable):
        machine_run.resolve_machine("rented", registry)
    assert provider.events == []


@pytest.mark.parametrize("name", [
    "binding", "validate_policy", "for_host", "describe", "submit", "recover", "poll", "cancel", "fetch"
])
def test_per_call_requires_every_control_before_acquisition(machines, name):
    provider = _Call()
    setattr(provider, name, None)
    registry = machines(burst=(2, provider, PER_CALL))
    with pytest.raises(ExtensionUnavailable, match=name):
        machine_run.resolve_machine("burst", registry)
    assert provider.events == []


@pytest.mark.parametrize(("name", "replacement"), [
    ("binding", lambda *, pack_roots, holds, environ: None),
    ("validate_policy", lambda policy, additional: None),
    ("for_host", lambda adapter, *, begin: None),
    ("describe", lambda *, lease: None),
    ("claim", lambda job, **kwargs: None),
    ("start", lambda job, lease, *, cancelled: None),
    ("poll", lambda *, run: None),
    ("cancel", lambda run, token: None),
    ("fetch", lambda destination, run: None),
    ("release", lambda lease, *, warm: None),
])
def test_retained_checks_actual_call_shapes_before_acquisition(machines, name, replacement):
    provider = _Retained()
    setattr(provider, name, replacement)
    registry = machines(rented=(2, provider, RETAINED))
    with pytest.raises(ExtensionUnavailable, match=name):
        machine_run.resolve_machine("rented", registry)
    assert provider.events == []


def test_host_checks_the_binding_and_returned_driver_before_use(machines):
    provider = _Call()
    provider.binding = lambda *, pack_roots, holds, credentials, environ: object()
    broken = _Call()
    broken.submit = lambda job: pytest.fail("unexpected submit")
    provider.for_host = lambda adapter: broken
    registry = machines(burst=(2, provider, PER_CALL))
    entry = machine_run.resolve_machine("burst", registry)
    with pytest.raises(MachineRunError, match="binding.*get"):
        _owner(entry)
    with pytest.raises(MachineRunError, match="submit.*cancelled"):
        entry.for_host(object(), attempt=_attempt())
    assert provider.events == broken.events == []


@pytest.mark.parametrize("overrides", [
    {"machine": "claimed"}, {"lease": "other"}, {"keep_warm": True}, {"idle_timeout_s": 0},
    {"policy": {"idle_timeout_s": 1}}, {"preferences": {"until_release": True}},
    {"kind": "another"}, {"engine": "unsupported"},
])
def test_per_call_refuses_incompatible_policy_before_binding(machines, overrides):
    provider = _Call()
    registry = machines(burst=(2, provider, PER_CALL))
    with pytest.raises(MachineRunError):
        machine_run.resolve_machine("burst", registry, policy={"kind": "burst", **overrides})
    assert provider.events == []


def _attempt():
    return MachineAttempt("account", "project", "cloud_tools.burst@pin", "t", "a", "a" * 64, 1)


def test_durable_identity_is_scoped_but_a_new_fence_or_approval_never_mints_another_slot():
    attempt = _attempt()
    assert attempt.key == ("account", "project", "cloud_tools.burst@pin", "t", "a")
    assert attempt.idempotency_key == replace(attempt, fence=2, approval_sha256="b" * 64).idempotency_key
    for field in ("account_id", "project_id", "provider_binding", "task_id", "attempt_id"):
        assert replace(attempt, **{field: "other"}).idempotency_key != attempt.idempotency_key
        with pytest.raises(MachineRunError):
            replace(attempt, **{field: ""})
    for invalid in ({"approval_sha256": ""}, {"fence": True}, {"fence": 0}):
        with pytest.raises(MachineRunError):
            replace(attempt, **invalid)


def test_per_call_driver_uses_an_approved_attempt_and_durable_id_without_a_lease(machines, tmp_path):
    provider = _Call()
    registry = machines(burst=(2, provider, PER_CALL))
    policy = {"kind": "burst"}
    entry = machine_run.resolve_machine("burst", registry, policy=policy)
    owner = _owner(entry)
    with pytest.raises(MachineRunError, match="admitted attempt"):
        entry.for_host(owner)
    machine = entry.for_host(owner, attempt=_attempt())
    assert not any(hasattr(machine, op) for op in ("claim", "start", "release", "defer_cleanup"))
    job = replace(_job(tmp_path), policy=policy, attempt=_attempt())

    def cancelled():
        return False

    for wrong in (None, replace(job.attempt, attempt_id="stale")):
        with pytest.raises(MachineRunError, match="matching admitted attempt"):
            machine.submit(replace(job, attempt=wrong), cancelled=cancelled)
    with pytest.raises(MachineRunCancelled, match="before submission"):
        machine.submit(job, cancelled=lambda: True)
    assert provider.events == [("binding",)]
    with pytest.raises(MachineRunError, match="uncertain"):
        machine.recover(job.attempt)
    call_id = machine.submit(job, cancelled=cancelled)
    assert call_id == "call-1"
    assert machine.recover(job.attempt) == call_id
    assert machine.describe(call_id) == {"id": call_id}
    assert machine.poll(call_id) == {"state": "exited"}
    assert machine.fetch(call_id, tmp_path) == {"files": {}}
    machine.cancel(call_id)
    with pytest.raises(MachineRunError, match="not confirmed"):
        machine.cancel("unknown")
    assert [e for e in provider.events if e[0] == "submit"] == [("submit", job.attempt.key, cancelled)]


@pytest.mark.parametrize("change", [
    {"account_id": "other"}, {"project_id": "other"}, {"provider_binding": "other"},
    {"approval_sha256": "b" * 64}, {"fence": 2},
])
def test_per_call_checks_host_identity_before_transport(machines, tmp_path, change):
    provider = _Call()
    registry = machines(burst=(2, provider, PER_CALL))
    entry = machine_run.resolve_machine("burst", registry)
    machine = entry.for_host(_owner(entry), attempt=_attempt())
    altered = replace(_attempt(), **change)
    job = replace(_job(tmp_path), policy={"kind": "burst"}, attempt=altered)
    with pytest.raises(MachineRunError, match="admitted attempt"):
        machine.submit(job, cancelled=lambda: False)
    with pytest.raises(MachineRunError, match="admitted attempt"):
        machine.recover(altered)
    assert provider.events == [("binding",)]


def test_missing_durable_call_id_is_uncertain(machines, tmp_path):
    provider = _Call()
    provider.submit = lambda job, *, cancelled, before_paid_call=None: " "
    registry = machines(burst=(2, provider, PER_CALL))
    entry = machine_run.resolve_machine("burst", registry)
    machine = entry.for_host(_owner(entry), attempt=_attempt())
    job = replace(_job(tmp_path), policy={"kind": "burst"}, attempt=_attempt())
    with pytest.raises(MachineRunError, match="uncertain.*durable call ID"):
        machine.submit(job, cancelled=lambda: False)


class _CoroutineCall:
    """A callable instance whose call produces a coroutine nobody awaits."""

    async def __call__(self, *args, **kwargs): ...


class _GeneratorCall:
    def __call__(self, *args, **kwargs):
        yield None


class _AsyncGeneratorCall:
    async def __call__(self, *args, **kwargs):
        yield None


class _AsyncRelease:
    async def __call__(self, lease, warm): ...


class _SyncReleaseCall:
    """A synchronous callable instance with the release(lease, warm) shape."""

    def __init__(self, machine):
        self.machine = machine

    def __call__(self, lease, warm):
        if lease["released"]:
            return
        lease["released"] = True
        self.machine.released.append(warm)
        self.machine.events.append(("release", warm))


@pytest.mark.parametrize("control", ["claim", "poll", "fetch", "release"])
@pytest.mark.parametrize("replacement", [_CoroutineCall(), _GeneratorCall(), _AsyncGeneratorCall()])
def test_non_synchronous_callable_instances_fail_required_controls(machines, control, replacement):
    provider = _Retained()
    setattr(provider, control, replacement)
    registry = machines(rented=(2, provider, RETAINED))
    with pytest.raises(ExtensionUnavailable, match=control):
        machine_run.resolve_machine("rented", registry)
    assert provider.events == []


@pytest.mark.parametrize("replacement", [_CoroutineCall(), _GeneratorCall(), _AsyncGeneratorCall()])
def test_non_synchronous_callable_release_fails_the_api_one_protocol(machines, replacement):
    provider = RentedDirMachine()
    provider.release = replacement
    registry = machines(old=(1, provider, ""))
    with pytest.raises(ExtensionUnavailable, match="release"):
        machine_run.resolve_machine("old", registry)
    assert provider.events == []


def test_returned_driver_async_release_callable_is_rejected_before_claim(machines):
    provider = _Retained()
    registry = machines(rented=(2, provider, RETAINED))
    entry = machine_run.resolve_machine("rented", registry)

    class ReturnedDriver(_Retained):
        def __init__(self):
            super().__init__()
            self.acquired = []
            self.release = _AsyncRelease()

        def claim(self, job, *, cancelled=None):
            self.acquired.append(job)
            return super().claim(job)

    driver = ReturnedDriver()
    provider.for_host = lambda adapter, *, begin, done: driver
    with pytest.raises(MachineRunError, match="release"):
        entry.for_host(object(), begin=lambda lease: None, done=lambda lease: None)
    assert driver.acquired == []
    assert provider.events == []


def test_synchronous_callable_release_instance_runs_a_job(machines, tmp_path):
    provider = RentedDirMachine()
    provider.release = _SyncReleaseCall(provider)
    registry = machines(old=(1, provider, ""))
    machine = machine_run.resolve_machine("old", registry)
    run_on_machine(machine, _job(tmp_path), destination=tmp_path / "out",
                   cancelled=lambda: False, sleep=lambda seconds: None)
    assert provider.released == [True]


def test_binding_rejects_a_non_synchronous_callable_owner_control(machines):
    provider = _Retained()
    registry = machines(rented=(2, provider, RETAINED))
    entry = machine_run.resolve_machine("rented", registry)
    owner = _Owner()
    owner.done = _CoroutineCall()
    provider.binding = lambda *, pack_roots, holds, credentials, environ: owner
    with pytest.raises(MachineRunError, match="done"):
        _owner(entry)


class _AsyncLeaseCall:
    async def __call__(self, lease): ...


class _GeneratorLeaseCall:
    def __call__(self, lease):
        yield lease


class _AsyncGeneratorLeaseCall:
    async def __call__(self, lease):
        yield lease


class _SyncLeaseCall:
    def __init__(self):
        self.leases = []

    def __call__(self, lease):
        self.leases.append(lease)


async def _async_lease_callback(lease): ...


def _generator_lease_callback(lease):
    yield lease


async def _async_generator_lease_callback(lease):
    yield lease


_INCOMPATIBLE_LEASE_CALLBACKS = [
    lambda: None,
    lambda lease, cancel: None,
    lambda lease, *, token: None,
    lambda *, lease: None,
    _async_lease_callback,
    _generator_lease_callback,
    _async_generator_lease_callback,
    _AsyncLeaseCall(),
    _GeneratorLeaseCall(),
    _AsyncGeneratorLeaseCall(),
]


@pytest.mark.parametrize("bad_begin", _INCOMPATIBLE_LEASE_CALLBACKS)
def test_incompatible_begin_is_rejected_before_for_host(machines, bad_begin):
    provider = _Retained()
    registry = machines(rented=(2, provider, RETAINED))
    entry = machine_run.resolve_machine("rented", registry)
    calls = []
    provider.for_host = lambda adapter, *, begin, done: calls.append("for_host") or provider
    with pytest.raises(MachineRunError, match="begin"):
        entry.for_host(object(), begin=bad_begin, done=lambda lease: None)
    assert calls == []
    assert provider.events == []  # no claim, hence no lease acquisition


@pytest.mark.parametrize("bad_done", _INCOMPATIBLE_LEASE_CALLBACKS)
def test_incompatible_done_is_rejected_before_for_host(machines, bad_done):
    provider = _Retained()
    registry = machines(rented=(2, provider, RETAINED))
    entry = machine_run.resolve_machine("rented", registry)
    calls = []
    provider.for_host = lambda adapter, *, begin, done: calls.append("for_host") or provider
    with pytest.raises(MachineRunError, match="done"):
        entry.for_host(object(), begin=lambda lease: None, done=bad_done)
    assert calls == []
    assert provider.events == []  # no claim, hence no lease acquisition


def test_api_one_incompatible_begin_is_rejected_before_for_host(machines):
    provider = _Retained()
    registry = machines(old=(1, provider, ""))
    entry = machine_run.resolve_machine("old", registry)
    with pytest.raises(MachineRunError, match="begin"):
        entry.for_host(object(), begin=lambda: None, done=lambda lease: None)
    assert provider.events == []


def test_valid_one_lease_callbacks_are_preserved(machines):
    provider = _Retained()
    registry = machines(rented=(2, provider, RETAINED))
    entry = machine_run.resolve_machine("rented", registry)
    seen = []
    sync_call = _SyncLeaseCall()

    def with_default(lease, extra=None):
        seen.append(lease)

    # The host's own shapes: a one-lease lambda, a bound done(lease), and a
    # synchronous callable instance. Validation binds, never calls.
    assert entry.for_host(object(), begin=lambda lease: seen.append(lease),
                          done=sync_call).lifecycle == "retained"
    assert entry.for_host(object(), begin=sync_call,
                          done=_Owner().done).lifecycle == "retained"
    assert entry.for_host(object(), begin=with_default,
                          done=lambda value: None).lifecycle == "retained"
    assert sync_call.leases == [] and seen == []


# Plan 32 R18-5. A transport process survives its controller. Every replay
# obtains a fresh host journal handle, even when running in another thread.
class _DurableCall(_Call):
    process_id = 7913

    def submit(self, job, *, cancelled, before_paid_call=None):
        self.job = job
        return super().submit(job, cancelled=cancelled, before_paid_call=before_paid_call)

    def fetch(self, call_id, destination):
        import json

        from astrid.core.foundation.hash import sha256_file

        self.events.append(("fetch", call_id))
        media = destination / "clip.mp4"
        media.write_bytes(b"offline")
        manifest = destination / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 2, "kind": "vibecomfy.run", "created": "now", "inputs": {}, "warnings": [],
            "task_id": self.job.task_id, "attempt_id": self.job.attempt_id, "fence": self.job.attempt.fence,
            "outputs": [{"path": media.name, "content_hash": "sha256:" + sha256_file(media), "bytes": 7}],
        }))
        return {"manifest_sha256": sha256_file(manifest), "files": {p.name: str(p) for p in (media, manifest)},
                "process_id": self.process_id, "returncode": 0}


@pytest.fixture
def durable_call(machines, tmp_path, monkeypatch):
    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal
    from astrid.packs.generation.extensions.points.machine_protocol import (
        DEFAULT_MAX_LIFETIME_S, MAX_LIFETIME_S,
    )

    state = tmp_path / "host-state"
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(state))
    provider = _DurableCall()
    entry = machine_run.resolve_machine("burst", machines(burst=(2, provider, PER_CALL)))
    owner = _owner(entry)
    owner.provider_account_ref = "account"
    scratch = tmp_path / "attempt"
    scratch.mkdir()
    output = scratch / "outputs"
    output.mkdir()
    job = replace(_job(scratch), policy={"kind": "burst", "engine": "comfyui",
                  "lifecycle": "per_call", "paid": False, MAX_LIFETIME_S: DEFAULT_MAX_LIFETIME_S,
                  "machine_ref": entry.contribution.ref,
                  "pack_digest": "1" * 64}, attempt=_attempt(), input_identity={}, requirements={})

    def journal(attempt=job.attempt):
        return SQLiteMachineAttemptJournal(attempt, excluded_roots=(scratch, tmp_path / "cloud_tools"))

    def run(*, attempt=job.attempt, cancelled=lambda: False, **kwargs):
        return run_on_machine(entry.for_host(owner, attempt=attempt), replace(job, attempt=attempt),
                              destination=output, cancelled=cancelled, journal=journal(attempt), **kwargs)

    return SimpleNamespace(entry=entry, owner=owner, provider=provider, events=provider.events,
                           job=job, output=output, state=state, journal=journal, run=run)


@pytest.mark.parametrize("lost", ["before_id", "after_id", "after_rename"])
def test_restart_two_retries_one_submission_and_publication(durable_call, lost, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal

    class HostLost(BaseException):
        pass

    c = durable_call
    publications = []
    rename = Path.rename

    def publish(path, destination):
        if destination == c.output:
            publications.append(destination)
        return rename(path, destination)

    monkeypatch.setattr(Path, "rename", publish)
    hook = "commit_publication" if lost == "after_rename" else "commit_call_id"
    commit = getattr(SQLiteMachineAttemptJournal, hook)

    def interrupt(self, *args):
        if lost == "after_id":
            commit(self, *args)
        raise HostLost

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteMachineAttemptJournal, hook, interrupt)
        with pytest.raises(HostLost):
            c.run()
    assert c.journal().call_id(c.job.attempt) == (None if lost == "before_id" else "call-1")

    start = threading.Barrier(2)

    def restart():
        start.wait(timeout=10)
        try:
            return c.run()
        except MachineRunError as exc:
            # A publishing winner may still be between its intent and rename.
            assert "publication uncertain" in str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: restart(), range(2)))
    assert any(results)
    assert c.journal().call_id(c.job.attempt) == "call-1"
    assert len([e for e in c.events if e[0] == "submit"]) == 1
    assert any(e[0] == "recover" for e in c.events) == (lost == "before_id")
    assert publications == [c.output] and (c.output / "clip.mp4").read_bytes() == b"offline"
    fetches = c.events.count(("fetch", "call-1"))
    assert c.run()["files"]["clip.mp4"] == str(c.output / "clip.mp4")
    assert c.events.count(("fetch", "call-1")) == fetches and publications == [c.output]
    (c.output / "clip.mp4").write_bytes(b"altered")
    from astrid.core._shared.result_manifest import ResultManifestError

    with pytest.raises(ResultManifestError):
        c.run()
    assert publications == [c.output]


@pytest.mark.parametrize("field,value", [
    ("process_id", None), ("process_id", True), ("process_id", 0), ("process_id", -1),
    ("process_id", "7913"), ("process_id", 7.5), ("returncode", None), ("returncode", False),
    ("returncode", 0.0), ("returncode", 1), ("id", "other-call"),
])
def test_per_call_rejects_invalid_process_evidence_before_install(durable_call, monkeypatch, field, value):
    c = durable_call
    fetch = c.provider.fetch

    def invalid(call_id, destination):
        result = fetch(call_id, destination)
        result["payload"] = {"process_id": 9888, "returncode": 0}
        if value is None:
            del result[field]
        else:
            result[field] = value
        return result

    monkeypatch.setattr(c.provider, "fetch", invalid)
    with pytest.raises(MachineRunError, match="process|exit code|successful call"):
        c.run()
    assert not list(c.output.iterdir())
    assert c.journal().publication(c.job.attempt, "call-1", c.output) is None


def test_concurrent_fetch_cannot_replace_the_winning_process(durable_call, monkeypatch):
    c = durable_call
    fetch = c.provider.fetch
    winner = {}

    def late(call_id, destination):
        result = fetch(call_id, destination)
        # A retry publishes the same manifest with its own process evidence
        # while this fetch is in flight.
        monkeypatch.setattr(c.provider, "fetch", fetch)
        c.provider.process_id = 8807
        winner.update(c.run())
        return result

    monkeypatch.setattr(c.provider, "fetch", late)
    with pytest.raises(MachineRunError, match="process evidence"):
        c.run()
    assert c.run() == winner
    assert winner["process_id"] == 8807 and winner["returncode"] == 0
    assert [event[0] for event in c.events].count("submit") == 1
    assert c.events.count(("fetch", "call-1")) == 2


@pytest.mark.parametrize("committed", [True, False])
def test_legacy_publication_cannot_acquire_new_process_evidence(durable_call, committed):
    from astrid.core.foundation.hash import canonical_json_digest

    c = durable_call
    result = c.run()
    attempt = c.job.attempt
    # Recreate the prior schema and receipt after an install, either side
    # of the commit. Reopening must preserve the intent and any old receipt.
    old_receipt = canonical_json_digest([
        attempt.idempotency_key, "call-1", str(c.output), result["manifest_sha256"],
    ]) if committed else None
    with c.journal()._transaction(attempt) as db:
        db.execute("DROP TABLE publication_evidence")
        db.execute("UPDATE attempts SET receipt=?", (old_receipt,))
    with pytest.raises(MachineRunError, match="lacks reserved process evidence"):
        c.run()
    with c.journal()._transaction(attempt) as db:
        assert db.execute("SELECT receipt FROM attempts").fetchone()[0] == old_receipt
        assert db.execute("SELECT count(*) FROM publication_evidence").fetchone()[0] == 0
    assert [event[0] for event in c.events].count("submit") == 1
    assert c.events.count(("fetch", "call-1")) == 1


def test_recovery_rechecks_process_binding_even_before_first_commit(durable_call, monkeypatch):
    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal

    c = durable_call

    def interrupt(*args):
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteMachineAttemptJournal, "commit_publication", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            c.run()
    with c.journal()._transaction(c.job.attempt) as db:
        db.execute("UPDATE publication_evidence SET process_id=process_id+1")
    with pytest.raises(MachineRunError, match="process evidence conflicts"):
        c.run()
    with c.journal()._transaction(c.job.attempt) as db:
        assert db.execute("SELECT receipt FROM attempts").fetchone()[0] is None
    assert c.events.count(("fetch", "call-1")) == 1


def test_conflicting_owner_fence_and_approval_never_reach_provider(durable_call):
    c = durable_call
    journal = c.journal()
    assert journal.reserve_submit(c.job.attempt)
    for change in ({"account_id": "other"}, {"project_id": "foreign"}, {"provider_binding": "wrong"},
                   {"fence": 2}, {"approval_sha256": "b" * 64}):
        wrong = replace(c.job.attempt, **change)
        with pytest.raises(MachineRunError, match="mismatch"):
            c.run(attempt=wrong)
        with pytest.raises(MachineRunError, match="mismatch"):
            journal.commit_call_id(wrong, "stale")
    with pytest.raises(MachineRunError, match="uncertain"):
        c.run()
    assert c.events == [("binding",), ("recover", c.job.attempt.key)]
    assert journal.call_id(c.job.attempt) is None
    journal.commit_call_id(c.job.attempt, "call-1")
    with pytest.raises(MachineRunError, match="conflicting"):
        journal.commit_call_id(c.job.attempt, "different")
    with pytest.raises(MachineRunError, match="mismatch"):
        journal.reserve_publication(c.job.attempt, "different", c.output, "d" * 64)


def test_machine_journal_is_private_outside_attempt_and_pack(durable_call, monkeypatch):
    from runtime_protocol import platform

    c = durable_call
    for root in (c.job.scratch, c.entry.contribution.path.parents[2]):
        monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(root))
        with pytest.raises(MachineRunError, match="outside"):
            c.journal()
        assert not (root / "machine-attempts").exists()
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(c.state))
    journal = c.journal()
    assert journal.reserve_submit(c.job.attempt)
    directory = c.state / "machine-attempts"
    assert platform.is_owner_only(directory, directory=True)
    for file in directory.iterdir():
        assert platform.is_owner_only(file, directory=False)
        assert c.job.attempt.provider_binding.encode() not in file.read_bytes()
    database = directory / "attempts.sqlite3"
    database.rename(directory / "replaced")
    database.symlink_to(directory / "replaced")
    with pytest.raises(MachineRunError, match="private regular file"):
        c.journal()


def _fresh_checkout(monkeypatch, tmp_path) -> Path:
    """No installed, persisted or environment support root: the checked-in checkout default.

    Return the machine-attempts directory of an isolated home.
    """
    from astrid.sdk import storage_root

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASTRID_STATE_HOME", str(home / "state"))
    monkeypatch.delenv(storage_root.DATA_ROOT_ENV, raising=False)
    monkeypatch.delenv("ASTRID_PROJECTS_ROOT", raising=False)
    assert storage_root.resolve_runtime_data_root() == storage_root.CONFIG_PATH.parent.parent / ".astrid-data"
    return home / ".astrid-data" / storage_root.MACHINE_ATTEMPTS


def test_checkout_default_keeps_the_journal_in_trusted_user_state(durable_call, monkeypatch, tmp_path):
    from runtime_protocol import platform

    from astrid.core.foundation.paths import REPO_ROOT
    from astrid.sdk import storage_root

    c = durable_call
    user_state = _fresh_checkout(monkeypatch, tmp_path)
    result = c.run()
    assert result["manifest_sha256"] and result["process_id"] == c.provider.process_id
    assert c.journal()._path == user_state / "attempts.sqlite3"
    with c.journal()._transaction(c.job.attempt) as db:
        assert db.execute("SELECT call_id FROM attempts").fetchone()[0] == "call-1"
    assert platform.is_owner_only(user_state, directory=True)
    assert not user_state.resolve().is_relative_to(REPO_ROOT)
    assert not (storage_root.CONFIG_PATH.parent.parent / ".astrid-data" / "machine-attempts").exists()
    # The same journal answers the replay.
    assert c.run()["manifest_sha256"] == result["manifest_sha256"]
    assert [event[0] for event in c.events].count("submit") == 1


def test_checkout_default_never_trades_a_journal_that_holds_attempts_for_an_empty_one(monkeypatch, tmp_path):
    import shutil

    from astrid.sdk import storage_root

    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASTRID_STATE_HOME", str(home / "state"))
    monkeypatch.delenv(storage_root.DATA_ROOT_ENV, raising=False)
    config = tmp_path / "checkout" / "config" / "astrid-runtime.json"
    config.parent.mkdir(parents=True)
    config.write_text('{"version": 1, "data_root": ".astrid-data"}')
    monkeypatch.setattr(storage_root, "CONFIG_PATH", config)
    checkout_state = tmp_path / "checkout" / ".astrid-data" / "machine-attempts"
    user_state = home / ".astrid-data" / "machine-attempts"
    checkout_state.mkdir(parents=True)
    (checkout_state / "attempts.sqlite3").write_bytes(b"journal")

    with pytest.raises(ValueError, match="already exist at") as caught:
        storage_root.resolve_machine_attempt_directory()
    assert str(checkout_state) in str(caught.value) and str(user_state) in str(caught.value)
    assert not user_state.exists()
    assert [path.name for path in checkout_state.iterdir()] == ["attempts.sqlite3"]

    # An explicit support root is a deliberate choice of the operator.
    monkeypatch.setenv(storage_root.DATA_ROOT_ENV, str(checkout_state.parent))
    assert storage_root.resolve_machine_attempt_directory() == checkout_state

    # A wheel has no checkout config: its support root is the user-state root.
    monkeypatch.delenv(storage_root.DATA_ROOT_ENV, raising=False)
    shutil.rmtree(checkout_state.parent)
    monkeypatch.setattr(storage_root, "CONFIG_PATH", tmp_path / "absent" / "config" / "astrid-runtime.json")
    user_state.mkdir(parents=True)
    (user_state / "attempts.sqlite3").write_bytes(b"journal")
    assert storage_root.resolve_machine_attempt_directory() == user_state


def test_paid_call_runs_on_the_checkout_default_until_its_journal_would_move(paid_job, monkeypatch, tmp_path):
    import json
    import shutil

    from astrid.core.execution.host_errors import HostError
    from astrid.core.foundation.paths import REPO_ROOT
    from astrid.core.generation.placement import PaidCallApproval
    from astrid.sdk import storage_root

    p = paid_job
    user_state = _fresh_checkout(monkeypatch, tmp_path)
    # The host issued its approval where the journal now reads.
    user_state.parent.mkdir(parents=True)
    shutil.move(str(p.approver.directory), str(user_state))
    p.approver.directory = user_state
    assert PaidCallApproval.read(p.policy["approval_ref"]).project_id == "project"
    receipt = p.execute()
    assert receipt["id"] == "call-1" and len(p.transfers) == 1
    assert (user_state / "attempts.sqlite3").is_file()
    assert not user_state.resolve().is_relative_to(REPO_ROOT)
    assert not (storage_root.CONFIG_PATH.parent.parent / ".astrid-data" / "machine-attempts").exists()
    assert p.execute() == receipt and len(p.transfers) == 1

    # A later installed or persisted support root has no journal. It must not
    # fund the same approval a second time, and nothing is moved for it.
    installed = tmp_path / "installed"
    selection = tmp_path / "later-state" / "astrid" / "skills.json"
    selection.parent.mkdir(parents=True)
    selection.write_text(json.dumps({"setup_selection": {"support_root": str(installed)}}))
    monkeypatch.setenv("ASTRID_STATE_HOME", str(tmp_path / "later-state"))
    monkeypatch.delenv(storage_root.DATA_ROOT_ENV, raising=False)
    before = list(p.events)
    with pytest.raises(HostError, match="already exist at") as caught:
        p.execute()
    assert str(user_state) in str(caught.value) and str(installed / "machine-attempts") in str(caught.value)
    assert not installed.exists() and p.events == before and len(p.transfers) == 1


def test_machine_state_refuses_an_explicit_project_local_root(durable_call, paid_job, monkeypatch, tmp_path):
    import shutil

    from astrid.core.execution.host_errors import HostError
    from astrid.core.generation.placement import PaidCallApproval

    c, p = durable_call, paid_job
    project = tmp_path / "user-project"
    approver = project / "host-state" / "machine-attempts"
    approver.parent.mkdir(parents=True)
    shutil.move(str(p.approver.directory), str(approver))
    p.approver.directory = approver
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(approver.parent))
    monkeypatch.setenv("ASTRID_PROJECTS_ROOT", str(project))

    with pytest.raises(ValueError, match="outside the user projects root"):
        PaidCallApproval.read(p.policy["approval_ref"])
    with pytest.raises(MachineRunError, match="outside the user projects root"):
        c.journal()
    with pytest.raises(HostError, match="outside the user projects root"):
        p.execute()
    assert p.transfers == [] and not any(event[0] in {"submit", "recover"} for event in p.events)
    assert not (approver / "attempts.sqlite3").exists()


@pytest.mark.parametrize("confirmed", [True, False])
def test_per_call_cancel_wins_against_late_fetch_and_stops_once(durable_call, monkeypatch, confirmed):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    c, entered, resume = durable_call, threading.Event(), threading.Event()
    fetch, cancel = c.provider.fetch, c.provider.cancel

    def late(call_id, destination):
        result = fetch(call_id, destination)
        entered.set()
        assert resume.wait(10)
        return result

    monkeypatch.setattr(c.provider, "fetch", late)
    monkeypatch.setattr(c.provider, "cancel", lambda call_id: cancel(call_id) and confirmed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        flight = pool.submit(c.run)
        try:
            assert entered.wait(10)
            error = MachineRunCancelled if confirmed else MachineRunError
            with pytest.raises(error, match="confirmed"):
                c.run(cancelled=lambda: True)
        finally:
            resume.set()
        with pytest.raises(error, match="confirmed|uncertain"):
            flight.result(timeout=10)
    with pytest.raises(error, match="confirmed|uncertain"):
        c.run(cancelled=lambda: True)
    assert c.events.count(("cancel", "call-1")) == 1
    assert not list(c.output.iterdir()) and list(c.job.scratch.iterdir()) == [c.output]


def test_per_call_cancel_before_submit_and_no_lease(durable_call):
    c = durable_call
    with pytest.raises(MachineRunCancelled, match="before submission"):
        c.run(cancelled=lambda: True)
    assert c.events == [("binding",)] and not list(c.output.iterdir())


@pytest.mark.parametrize("defect", ["digest", "file", "path", "extra", "link", "fence",
                                        "outer_task", "outer_attempt"])
def test_per_call_refuses_partial_or_changed_outputs(durable_call, monkeypatch, defect):
    import json

    from astrid.core._shared.result_manifest import ResultManifestError
    from astrid.core.foundation.hash import sha256_file

    c = durable_call
    fetch = c.provider.fetch

    def corrupt(call_id, destination):
        result = fetch(call_id, destination)
        media, manifest = destination / "clip.mp4", destination / "manifest.json"
        if defect == "digest":
            result["manifest_sha256"] = "0" * 64
        elif defect == "file":
            media.write_bytes(b"corrupt")
        elif defect == "path":
            result["files"]["clip.mp4"] = str(c.output / "clip.mp4")
        elif defect == "extra":
            (destination / "extra").write_bytes(b"unlisted")
        elif defect == "link":
            media.rename(destination / "other")
            media.symlink_to(destination / "other")
        elif defect in ("outer_task", "outer_attempt"):
            # A valid nested receipt must not excuse a conflicting identity
            # supplied by the outer manifest layer.
            body = json.loads(manifest.read_text())
            body["managed_generation_result"] = {
                "task_id": body["task_id"], "attempt_id": body["attempt_id"], "fence": body["fence"],
            }
            if defect == "outer_task":
                body["task_id"] = "other-task"
            else:
                body["attempt_id"] = "other-attempt"
            manifest.write_text(json.dumps(body))
            result["manifest_sha256"] = sha256_file(manifest)
        else:
            manifest.write_text(manifest.read_text().replace('"fence": 1', '"fence": 3'))
            result["manifest_sha256"] = sha256_file(manifest)
        return result

    monkeypatch.setattr(c.provider, "fetch", corrupt)
    with pytest.raises((MachineRunError, ResultManifestError)):
        c.run()
    assert not list(c.output.iterdir()) and list(c.job.scratch.iterdir()) == [c.output]


@pytest.mark.parametrize("shape", ["single", "nested_absent_outer", "nested_matching_outer",
                                   "nested_conflicting_outer"])
def test_verified_files_checks_identities_on_every_supplying_layer(tmp_path, shape):
    # Direct witness check only: no submission, journal, publication or install.
    import json

    from astrid.core.execution.machine_attempts import _verified_files
    from astrid.core.foundation.hash import sha256_file

    attempt = _attempt()
    directory = (tmp_path / "result").resolve()
    directory.mkdir(parents=True)
    media = directory / "clip.mp4"
    media.write_bytes(b"offline")
    body = {
        "schema_version": 2, "kind": "vibecomfy.run", "created": "now", "inputs": {}, "warnings": [],
        "outputs": [{"path": media.name, "content_hash": "sha256:" + sha256_file(media), "bytes": 7}],
    }
    receipt = {
        "task_id": attempt.task_id, "attempt_id": attempt.attempt_id,
        "fence": attempt.fence, "idempotency_key": attempt.idempotency_key,
    }
    if shape == "single":
        body.update(receipt)
    else:
        body["managed_generation_result"] = dict(receipt)
        if shape == "nested_matching_outer":
            body.update({"task_id": attempt.task_id, "attempt_id": attempt.attempt_id,
                         "fence": attempt.fence, "idempotency_key": attempt.idempotency_key})
        elif shape == "nested_conflicting_outer":
            body.update({"task_id": "other-task", "attempt_id": "other-attempt"})
    manifest = directory / "manifest.json"
    manifest.write_text(json.dumps(body))
    if shape == "nested_conflicting_outer":
        with pytest.raises(MachineRunError, match="differs from the admitted attempt"):
            _verified_files(directory, sha256_file(manifest), attempt)
    else:
        files = _verified_files(directory, sha256_file(manifest), attempt)
        assert set(files) == {"manifest.json", "clip.mp4"}
    assert {path.name for path in directory.iterdir()} == {"manifest.json", "clip.mp4"}


def test_retained_cleanup_failure_keeps_original_error_and_reports_both(tmp_path):
    primary = RuntimeError("failed fetch")
    cleanup = ValueError("release failed")
    machine, facts = RentedDirMachine(), []

    def fail_fetch(run, destination):
        raise primary

    def fail_release(lease, warm):
        assert not warm
        raise cleanup

    machine.fetch, machine.release = fail_fetch, fail_release
    with pytest.raises(RuntimeError, match="failed fetch") as caught:
        run_on_machine(machine, _job(tmp_path), destination=tmp_path / "outputs",
                       cancelled=lambda: False, sleep=lambda _: None, on_failure=facts.append)
    assert caught.value is primary and caught.value.__cause__ is cleanup
    assert len(facts) == 1 and facts[0]["failure"] is primary and facts[0]["stage"] == "fetch"
    assert facts[0]["release_failed"] and facts[0]["release_error"] is cleanup


def _check_host_process(result, terminal, attempt_id, fence):
    from astrid.core.execution.generic_host import _completed_process_evidence

    evidence = _completed_process_evidence(
        capability_id="vibecomfy.run", attempt_id=attempt_id, fence=fence, result=result, payload={})
    assert evidence["process_id"] == terminal["machine"]["process_id"] == _DurableCall.process_id
    assert evidence["returncode"] == 0
    assert result.payload == {}


def test_host_binds_admitted_job_to_owner_and_replays_without_second_lookup(durable_call, monkeypatch):
    import json

    from vibecomfy.workflow import VibeWorkflow, WorkflowSource
    from vibecomfy.workflow_bundle import emit_bundle

    from astrid.core.execution import build_commitment, generic_host
    from astrid.core.execution.guards import ExecutionGuardPolicy
    from astrid.core.foundation.hash import sha256_file

    c = durable_call
    monkeypatch.setattr(machine_run, "resolve_machine", lambda *_: pytest.fail("unscoped machine lookup"))
    host = SimpleNamespace(pack_roots=(c.entry.contribution.path.parents[2],),
                           _run_machine_job_in_scope=generic_host.GenericPackHost._run_machine_job_in_scope)
    root = c.job.scratch
    source = root / "inputs"
    source.mkdir()
    graph = VibeWorkflow("machine-proof", WorkflowSource("machine-proof"))
    graph.add_node("SaveImage", _id="1", uid="sink", filename_prefix="proof")
    emit_bundle(graph, source / "workflow.py", {"operation": "authored"})
    (source / "source.json").write_text(json.dumps({"nodes": [], "links": []}))
    baseline = ExecutionGuardPolicy().immutable_input_baseline(source)
    proposal = {"version": 1, "namespace": "fixture.build.v1", "digest": "sha256:" + "d" * 64,
                "output_roles": ["vibecomfy_run:0"]}
    build = build_commitment.retain_context({"build_commitment": proposal}, task_id="t", attempt_id="a")
    inputs = build_commitment._prepare_build_execution(build, {
        "python": str(source / "workflow.py"), "source": str(source / "source.json"),
        "companion": str(source / "workflow.vibe.json"), "workflow_inputs": '{"seed": 42}'})
    metadata = {"model": "workflow", "mode": "t2i", "code_approvals": [], "align": "check"}
    task = {"project_id": "project", "generation_intent": {"metadata": metadata}}

    def execute():
        terminal = {"machine_input_baseline": baseline}
        result = generic_host.GenericPackHost._run_machine_job_in_scope(
            host, SimpleNamespace(id="vibecomfy.run"), task, c.job.policy, (c.owner, c.entry),
            inputs, root=root, output_root=c.output, cancelled=lambda: False, cancel_signal=None,
            task_id="t", attempt_id="a", fence=7, terminal=terminal)
        _check_host_process(result, terminal, "a", 7)
        assert "machine_finalizer" not in terminal
        return terminal["machine"]

    result = execute()
    job = c.provider.job
    assert (job.attempt.account_id, job.attempt.project_id, job.attempt.fence) == ("account", "project", 7)
    body = job.worker_document()
    assert body["idempotency_key"] == job.attempt.idempotency_key
    assert body["bindings"] == {"seed": 42} and body["align"] == "check"
    assert body["execution"]["build_execution_context"] == build.for_role("vibecomfy_run:0")
    assert body["admission"]["requirements"]["engine"] == "comfyui"
    assert body["admission"]["input_identity"]["python"] == sha256_file(source / "workflow.py")
    assert result["id"] == "call-1" and result["files"] == ["clip.mp4", "manifest.json"]
    assert execute() == result
    assert len([e for e in c.events if e[0] == "submit"]) == 1
    assert c.events.count(("fetch", "call-1")) == 1
    metadata["align"] = "trust"
    with pytest.raises(MachineRunError, match="mismatch"):
        execute()
    metadata["align"] = "check"
    (source / "workflow.py").write_text("changed")
    with pytest.raises(MachineRunError, match="admitted digest"):
        execute()
    assert len([e for e in c.events if e[0] == "submit"]) == 1


@pytest.mark.parametrize("refusal", ["paid", "account", "changed_account"])
def test_host_refuses_unsupported_authority_before_transfer(durable_call, refusal, monkeypatch):
    from astrid.core.execution import generic_host

    c = durable_call
    if refusal == "paid":
        selected = replace(c.entry, paid=True)
    else:
        selected = c.entry
        if refusal == "account":
            del c.owner.provider_account_ref
        else:
            def change(**kwargs):
                c.owner.provider_account_ref = "other"
                return c.owner

            monkeypatch.setattr(c.owner, "get", change)
    policy = dict(c.job.policy, provider_account_ref="forged", consent=["paid"], approval="invented")
    with pytest.raises(generic_host.HostError, match="approved paid|provider account"):
        generic_host.GenericPackHost._run_machine_job_in_scope(
            SimpleNamespace(), SimpleNamespace(id="vibecomfy.run"), {}, policy, (c.owner, selected), {},
            root=c.job.scratch, output_root=c.output, cancelled=lambda: False, cancel_signal=None,
            task_id="t", attempt_id="a", fence=7, terminal={})
    assert c.events == [("binding",)] and not c.state.exists()


@pytest.fixture
def paid_job(durable_call, machines, tmp_path, monkeypatch):
    from vibecomfy.workflow import VibeWorkflow, WorkflowSource
    from vibecomfy.workflow_bundle import emit_bundle

    from astrid.core.execution import build_commitment, generic_host
    from astrid.core.execution.guards import ExecutionGuardPolicy
    from astrid.core.foundation.hash import canonical_json_digest, sha256_file
    from astrid.core.generation.placement import paid_request_sha256
    from tests.core.generation.test_placement_refused import OfflineApprover

    c = durable_call
    approver = OfflineApprover(tmp_path, monkeypatch)
    selected = machine_run.resolve_machine("burst", machines(
        burst=(2, c.provider, "lifecycle: per_call\npaid: true")))
    pack = selected.contribution.path.parents[2]
    root = c.job.scratch
    source = root / "inputs"
    source.mkdir()
    graph = VibeWorkflow("paid-offline", WorkflowSource("paid-offline"))
    graph.add_node("SaveImage", _id="1", uid="sink", filename_prefix="paid")
    emit_bundle(graph, source / "workflow.py", {"operation": "authored"})
    (source / "source.json").write_text('{"nodes":[],"links":[]}')
    files = {"python": source / "workflow.py", "companion": source / "workflow.vibe.json",
             "source": source / "source.json"}
    execution = {"workflow_inputs": '{"seed": 42}'}
    proposal = {"version": 1, "namespace": "fixture.build.v1", "digest": "sha256:" + "d" * 64,
                "output_roles": ["vibecomfy_run:0"]}
    authority = {"build_commitment": proposal}
    metadata = {"model": "workflow", "mode": "t2i", "code_approvals": [], "align": "check"}
    task = {"project_id": "project", "generation_intent": {"metadata": metadata},
            "spec": {"spec": {"authority_context": authority}}}
    policy = dict(c.job.policy, machine_ref=selected.contribution.ref, paid=True)
    binding = canonical_json_digest((str(pack), selected.contribution.ref, policy["pack_digest"]))
    request = paid_request_sha256(policy=policy, metadata=metadata, execution=execution,
                                  files={k: sha256_file(path) for k, path in files.items()},
                                  build_commitment=proposal)
    policy["approval_ref"] = approver.issue(provider_binding=binding, request_sha256=request)
    transfers = []
    submit = c.provider.submit

    def transport(job, *, cancelled, before_paid_call=None):
        # The host's paid boundary is crossed inside the provider, before the request moves.
        if callable(before_paid_call):
            before_paid_call()
        transfers.append(job.worker_document())
        return submit(job, cancelled=cancelled, before_paid_call=before_paid_call)

    monkeypatch.setattr(c.provider, "submit", transport)

    def execute(task_id="t", attempt_id="a", fence=7, cancelled=lambda: False):
        build = build_commitment.retain_context(authority, task_id=task_id, attempt_id=attempt_id)
        inputs = build_commitment._prepare_build_execution(
            build, {**execution, **{k: str(path) for k, path in files.items()}})
        terminal = {"machine_input_baseline": ExecutionGuardPolicy().immutable_input_baseline(source)}
        result = generic_host.GenericPackHost._run_machine_job_in_scope(
            SimpleNamespace(pack_roots=(pack,)), SimpleNamespace(id="vibecomfy.run"), task, policy,
            (c.owner, selected), inputs, root=root, output_root=c.output, cancelled=cancelled,
            cancel_signal=None, task_id=task_id, attempt_id=attempt_id, fence=fence, terminal=terminal)
        _check_host_process(result, terminal, attempt_id, fence)
        return terminal["machine"]

    return SimpleNamespace(execute=execute, policy=policy, task=task, metadata=metadata, proposal=proposal,
                           execution=execution, files=files, owner=c.owner, events=c.events, transfers=transfers,
                           approver=approver, provider=c.provider)


def test_paid_call_replays_only_the_authorized_attempt(paid_job):
    from astrid.core.execution.host_errors import HostError

    p = paid_job
    receipt = p.execute()
    assert receipt["id"] == "call-1" and receipt["files"] == ["clip.mp4", "manifest.json"]
    assert p.execute() == receipt
    for changed in ({"task_id": "new"}, {"attempt_id": "new"}, {"fence": 8}):
        with pytest.raises(HostError, match="already bound"):
            p.execute(**changed)
    assert len(p.transfers) == 1
    assert [event[0] for event in p.events].count("submit") == 1
    assert p.events.count(("fetch", "call-1")) == 1
    admission = p.transfers[0]["admission"]
    assert admission["paid"] is True
    assert admission["approval_sha256"] == p.provider.job.attempt.approval_sha256
    assert "approval_ref" not in admission and "account_id" not in admission


def test_paid_recovery_after_install_uses_reserved_process_evidence(paid_job, monkeypatch):
    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal

    def interrupted(*args):
        raise RuntimeError("lost after installation")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteMachineAttemptJournal, "commit_publication", interrupted)
        with pytest.raises(RuntimeError, match="lost after installation"):
            paid_job.execute()
    paid_job.provider.process_id = 9999
    receipt = paid_job.execute()
    assert receipt["process_id"] == 7913
    assert paid_job.execute() == receipt
    assert len(paid_job.transfers) == 1
    operations = [event[0] for event in paid_job.events]
    assert operations.count("submit") == operations.count("poll") == operations.count("fetch") == 1


def test_paid_call_recovers_when_host_loses_the_acknowledgement(paid_job, monkeypatch):
    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal

    def interrupted(*args):
        raise RuntimeError("lost acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(SQLiteMachineAttemptJournal, "commit_call_id", interrupted)
        with pytest.raises(RuntimeError, match="lost acknowledgement"):
            paid_job.execute()
    assert paid_job.execute()["id"] == "call-1"
    assert len(paid_job.transfers) == 1
    operations = [event[0] for event in paid_job.events]
    assert operations.count("submit") == operations.count("recover") == operations.count("fetch") == 1


def _lose_submit_response(provider, monkeypatch, error):
    submit = provider.submit

    def lose_response(job, *, cancelled, before_paid_call=None):
        submit(job, cancelled=cancelled, before_paid_call=before_paid_call)
        raise error

    monkeypatch.setattr(provider, "submit", lose_response)


@pytest.mark.parametrize("lost", ["response", "commit_ack"])
def test_paid_host_reconciles_accepted_call_before_returning(paid_job, monkeypatch, lost):
    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal

    p = paid_job
    if lost == "response":
        _lose_submit_response(p.provider, monkeypatch, TimeoutError("provider response lost"))
    else:
        commit = SQLiteMachineAttemptJournal.commit_call_id

        def lose_commit_ack(journal, attempt, call_id):
            commit(journal, attempt, call_id)
            raise OSError("commit acknowledgement lost")

        monkeypatch.setattr(SQLiteMachineAttemptJournal, "commit_call_id", lose_commit_ack)

    receipt = p.execute()
    assert receipt["id"] == "call-1" and receipt["process_id"] == 7913
    assert p.execute() == receipt
    operations = [event[0] for event in p.events]
    assert len(p.transfers) == operations.count("submit") == operations.count("fetch") == 1
    assert operations.count("recover") == (1 if lost == "response" else 0)


@pytest.mark.parametrize("lost", ["response", "commit"])
def test_unresolved_paid_submission_survives_failure_settlement_and_expiry(
        paid_job, host_case, monkeypatch, lost):  # noqa: F811
    import json
    import ssl

    from astrid.core.execution import generic_host
    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal

    p = paid_job
    original = OSError("private transport detail")
    if lost == "response":
        def unavailable(attempt):
            assert attempt == p.provider.job.attempt
            p.events.append(("recover", attempt.key))
            # A TLS error normally takes precedence during host normalization.
            raise ssl.SSLCertVerificationError("lookup unavailable")

        _lose_submit_response(p.provider, monkeypatch, original)
        monkeypatch.setattr(p.provider, "recover", unavailable)
    else:
        def fail_commit(*args):
            raise original

        monkeypatch.setattr(SQLiteMachineAttemptJournal, "commit_call_id", fail_commit)

    # Keep the real host's task, failure publication and local receipt. Replace
    # its CPU child with the admitted machine fixture under the same owner.
    task = host_case.task["task"]
    task["project_id"] = p.task["project_id"]
    owner = dict(task_id=task["id"], attempt_id=task["attempt_id"], fence=task["fence"])
    monkeypatch.setattr(host_case.host, "_run_command_definition", lambda *a, **kw: p.execute(**owner))
    with pytest.raises(MachineRunError, match="submission uncertain") as caught:
        host_case.host.run_task(host_case.task, lease_token="lease-result")
    assert caught.value.__cause__ is original
    assert p.provider.calls == {p.provider.job.attempt.key: "call-1"}
    assert not host_case.runtime.settlements
    ((task_id, _, message, failure),) = host_case.runtime.failures
    receipt = json.loads((host_case.root / "result.json").read_text())
    assert task_id == task["id"] and receipt["status"] == "failed"
    assert receipt["error"]["code"] == failure["structured_error"]["code"] == "machine_submission_uncertain"
    assert failure["result"]["host_failure"]["code"] == receipt["error"]["code"]
    assert failure["retryable"] is False and "Do not resubmit" in message
    assert "private transport detail" not in str(failure) and "private transport detail" not in message

    p.approver.now += 60
    before = list(p.events)
    with pytest.raises(MachineRunError, match="submission uncertain.*expired") as replay:
        p.execute(**owner)
    assert replay.value.code == receipt["error"]["code"]
    with pytest.raises(generic_host.HostError, match="expired"):
        p.execute(**{**owner, "fence": 8})
    assert len(host_case.runtime.failures) == 1
    assert p.events == before
    assert len(p.transfers) == 1
    assert not any(event[0] in {"poll", "fetch"} for event in p.events)


def test_paid_refusal_in_submit_adapter_is_not_an_uncertain_call(paid_job, monkeypatch):
    from astrid.core.execution.host_errors import HostError

    p = paid_job
    validations = []

    def refuse_recheck(policy):
        validations.append(policy)
        if len(validations) == 2:
            raise MachineRunError("provider policy refused")

    monkeypatch.setattr(p.provider, "validate_policy", refuse_recheck)
    with pytest.raises(MachineRunError, match="provider policy refused") as caught:
        p.execute()
    assert caught.value.code is None
    p.approver.now += 60
    with pytest.raises(HostError, match="expired"):
        p.execute()
    assert not p.transfers and p.events == [("binding",)]


@pytest.mark.parametrize("change", ["account", "project", "pack", "provider", "build", "wire", "file",
                                    "code", "expiry", "expiry_at_submit", "expiry_during_reservation", "fabricated"])
def test_paid_host_rechecks_before_transport(paid_job, change, monkeypatch):
    from astrid.core.execution.host_errors import HostError

    p = paid_job
    if change == "account":
        p.owner.provider_account_ref = "another"
    elif change == "project":
        p.task["project_id"] = "another"
    elif change == "pack":
        p.policy["pack_digest"] = "a" * 64
    elif change == "provider":
        p.policy["machine_ref"] = "different.burst@2"
    elif change == "build":
        p.proposal["digest"] = "sha256:" + "e" * 64
    elif change == "wire":
        p.execution["workflow_inputs"] = '{"seed": 43}'
    elif change == "file":
        p.files["source"].write_text('{"nodes":[],"links":[],"changed":true}')
    elif change == "code":
        p.metadata["code_approvals"] = [{"placement_class": "burst", "token": "fake"}]
    elif change == "expiry":
        p.approver.now += 60
    elif change == "expiry_at_submit":
        def delayed_binding(adapter):
            p.approver.now += 60
            return p.provider
        monkeypatch.setattr(p.provider, "for_host", delayed_binding)
    elif change == "expiry_during_reservation":
        from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal

        reserve = SQLiteMachineAttemptJournal.reserve_submit

        def delayed_reservation(journal, attempt):
            winner = reserve(journal, attempt)
            p.approver.now += 60
            return winner

        monkeypatch.setattr(SQLiteMachineAttemptJournal, "reserve_submit", delayed_reservation)
    else:
        p.policy.update(approval_ref="f" * 64, consent=["paid"], max_usd_micros=1000)
    with pytest.raises(HostError, match="paid execution"):
        p.execute()
    assert p.transfers == []
    assert not any(event[0] in {"submit", "recover"} for event in p.events)


@pytest.mark.parametrize("change", ["expiry", "account", "request"])
@pytest.mark.parametrize("boundary", ["reservation", "cancellation_callback"])
def test_paid_host_rechecks_after_the_last_delay_before_transport(paid_job, monkeypatch, change, boundary):
    from astrid.core.execution.host_errors import HostError
    from astrid.core.execution.machine_attempts import (
        SQLiteMachineAttemptJournal,
        paid_submission_pending,
    )

    p = paid_job
    (account,) = p.approver.directory.glob("*.account.json")
    pack_digest = p.policy["pack_digest"]
    delays = []

    def delay():
        # Exactly one fake-clock step or account replacement at the boundary.
        delays.append(boundary)
        if change == "expiry":
            p.approver.now += 60
        elif change == "account":
            p.approver.write(account.name, {"account_id": "replaced"})
        else:
            # The host's policy mapping is the job's: the transported request would change.
            p.policy["pack_digest"] = "a" * 64

    def cancelled():
        # The final callback before transport may perform Runtime I/O.
        if boundary == "cancellation_callback" and not delays:
            delay()
        return False

    if boundary == "reservation":
        reserve = SQLiteMachineAttemptJournal.reserve_submit

        def delayed_reservation(journal, attempt):
            winner = reserve(journal, attempt)
            assert winner
            delay()
            return winner

        monkeypatch.setattr(SQLiteMachineAttemptJournal, "reserve_submit", delayed_reservation)
    with pytest.raises(HostError, match="paid execution"):
        p.execute(cancelled=cancelled)
    assert delays == [boundary]
    assert p.transfers == []
    assert not any(event[0] in {"submit", "recover"} for event in p.events)
    # A refusal before transport is not an outstanding provider call.
    assert not paid_submission_pending(p.policy["approval_ref"])

    # Restoring the clock and account cannot fund a second attempt from the same budget.
    p.approver.now = 10_000
    p.approver.write(account.name, {"account_id": p.approver.account_id})
    p.policy["pack_digest"] = pack_digest
    with pytest.raises(HostError, match="already bound"):
        p.execute(attempt_id="second", cancelled=lambda: False)
    assert p.transfers == []
    assert not any(event[0] in {"submit", "recover"} for event in p.events)


def test_unique_intent_precedes_transport_and_blocks_competing_submission(durable_call, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    c = durable_call
    started, finish = threading.Event(), threading.Event()
    submit = c.provider.submit

    def transport(job, *, cancelled, before_paid_call=None):
        started.set()
        assert finish.wait(10)
        return submit(job, cancelled=cancelled, before_paid_call=before_paid_call)

    monkeypatch.setattr(c.provider, "submit", transport)
    with ThreadPoolExecutor(max_workers=1) as pool:
        winner = pool.submit(c.run)
        try:
            assert started.wait(10)
            assert c.journal().call_id(c.job.attempt) is None
            with pytest.raises(MachineRunError, match="submission uncertain"):
                c.run()
        finally:
            finish.set()
        assert winner.result(timeout=10)["files"]["clip.mp4"] == str(c.output / "clip.mp4")
    assert len([e for e in c.events if e[0] == "submit"]) == 1


def test_machine_destination_cannot_redirect_transfer_or_receipt(durable_call, tmp_path):
    c = durable_call
    c.output.rmdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    c.output.symlink_to(outside, target_is_directory=True)
    with pytest.raises(MachineRunError, match="exact attempt output"):
        c.run()
    assert c.events == [("binding",)] and not list(outside.iterdir())


@pytest.mark.parametrize("corrupt", [False, True])
def test_admitted_retained_job_checks_the_same_manifest_before_warm_release(machines, tmp_path, corrupt):
    from astrid.core._shared.result_manifest import ResultManifestError

    provider = _Retained()
    collector = _DurableCall()

    def fetch(run, destination):
        collector.job = run["job"]
        result = collector.fetch("retained", destination)
        if corrupt:
            (destination / "clip.mp4").write_bytes(b"tampered")
        return result

    provider.fetch = fetch
    machine = _bind_retained(machine_run.resolve_machine("test", machines(
        test=(2, provider, "lifecycle: retained\npaid: false"))))
    job = replace(_job(tmp_path), attempt=_attempt())
    output = tmp_path / "outputs"

    def run():
        return run_on_machine(machine, job, destination=output, cancelled=lambda: False, sleep=lambda _: None)

    if corrupt:
        with pytest.raises(ResultManifestError):
            run()
        assert not output.exists()
    else:
        assert run()["files"]["clip.mp4"] == str(output / "clip.mp4")
        assert (output / "clip.mp4").read_bytes() == b"offline"
    assert provider.released == [not corrupt]


# Plan 32 R1.7. An admitted API 2 retained job leaves its warm lease only on
# a successful poll and a fetch carrying successful process evidence.
class _AdmittedRetained(_Retained):
    """A retained API 2 provider whose poll statuses and fetch result a test controls."""

    def __init__(self, statuses=(), *, fetch_change=None) -> None:
        super().__init__()
        self.statuses = iter(statuses) if statuses else None
        self.fetch_change = fetch_change
        self.collector = _DurableCall()

    def poll(self, run):
        status = super().poll(run)
        return next(self.statuses, status) if self.statuses is not None else status

    def fetch(self, run, destination):
        self.collector.job = run["job"]
        result = self.collector.fetch("retained", destination)
        return self.fetch_change(result) if self.fetch_change is not None else result


def _admitted_retained(machines, tmp_path, provider):
    machine = _bind_retained(machine_run.resolve_machine("test", machines(
        test=(2, provider, "lifecycle: retained\npaid: false"))))
    return machine, replace(_job(tmp_path), attempt=_attempt())


@pytest.mark.parametrize("status", [
    {"state": "exited", "exit_code": 1}, {"state": "exited", "exit_code": -9},
    {"state": "exited", "exit_code": True}, {"state": "exited", "exit_code": 0.0},
    {"state": "exited", "exit_code": "0"}, {"state": "exited", "exit_code": None},
])
def test_admitted_retained_rejects_a_failed_exit_before_a_successful_fetch(machines, tmp_path, status):
    provider = _AdmittedRetained([{"state": "running"}, status])
    machine, job = _admitted_retained(machines, tmp_path, provider)
    output = tmp_path / "outputs"
    sleeps = []
    with pytest.raises(MachineRunError, match="exited unsuccessfully"):
        run_on_machine(machine, job, destination=output, cancelled=lambda: False, sleep=sleeps.append)
    assert [event[0] for event in provider.events] == ["claim", "start", "poll", "poll", "release"]
    assert len(sleeps) == 1 and not output.exists()
    assert provider.released == [False]


@pytest.mark.parametrize("status", [
    {"state": "failed"}, {"state": "expired"}, {"state": "unknown"}, {}, {"state": None},
])
def test_admitted_retained_rejects_a_failed_terminal_state_instead_of_polling(machines, tmp_path, status):
    provider = _AdmittedRetained([status])
    machine, job = _admitted_retained(machines, tmp_path, provider)
    output = tmp_path / "outputs"
    sleeps = []
    failures = []
    with pytest.raises(MachineRunError, match="remote job is") as error:
        run_on_machine(machine, job, destination=output, cancelled=lambda: False, sleep=sleeps.append,
                       on_failure=failures.append)
    assert sleeps == [] and not output.exists()
    assert [event[0] for event in provider.events] == ["claim", "start", "poll", "release"]
    assert provider.released == [False]
    assert [(f["stage"], f["failure"]) for f in failures] == [("poll", error.value)]


@pytest.mark.parametrize(("field", "value"), [
    ("process_id", None), ("process_id", True), ("process_id", 0), ("process_id", -1),
    ("process_id", "7913"), ("process_id", 7.5), ("returncode", None), ("returncode", False),
    ("returncode", 0.0), ("returncode", 1),
])
def test_admitted_retained_requires_successful_process_evidence_before_install(machines, tmp_path, field, value):
    def change(result):
        if value is None:
            del result[field]
        else:
            result[field] = value
        return result

    provider = _AdmittedRetained(fetch_change=change)
    machine, job = _admitted_retained(machines, tmp_path, provider)
    output = tmp_path / "outputs"
    with pytest.raises(MachineRunError, match="process evidence|exit code"):
        run_on_machine(machine, job, destination=output, cancelled=lambda: False, sleep=lambda _: None)
    assert not output.exists()
    assert [event[0] for event in provider.events] == ["claim", "start", "poll", "poll", "release"]
    assert provider.collector.events == [("fetch", "retained")]
    assert provider.released == [False]


def test_admitted_retained_accepts_an_exact_zero_exit_status(machines, tmp_path):
    provider = _AdmittedRetained([{"state": "exited", "exit_code": 0}])
    machine, job = _admitted_retained(machines, tmp_path, provider)
    output = tmp_path / "outputs"
    result = run_on_machine(machine, job, destination=output, cancelled=lambda: False, sleep=lambda _: None)
    assert result["files"]["clip.mp4"] == str(output / "clip.mp4")
    assert provider.released == [True]


def test_unadmitted_jobs_keep_the_api_one_poll_statuses(tmp_path) -> None:
    class Provider(RentedDirMachine):
        def poll(self, run):
            return {"state": "pending"} if super().poll(run)["state"] == "running" else {
                "state": "exited", "exit_code": None}

    machine = Provider()
    fetched = run_on_machine(machine, _job(tmp_path), destination=tmp_path / "outputs",
                             cancelled=lambda: False, sleep=lambda _: None)
    assert fetched["files"] == {"out.txt": str(tmp_path / "outputs" / "out.txt")}
    assert [e[0] for e in machine.events] == ["claim", "start", "poll", "poll", "fetch", "release"]
    assert machine.released == [True]


# Plan 32 F3: replay the v3 example_cloud pack documented in
# docs/packs/creating-packs.md byte for byte. The core tests pin its
# references and refusal/recovery controls; the integration test drives the
# same fixture through the real facade and host.
def _documented_block(label: str) -> str:
    import re

    text = (Path(__file__).resolve().parents[3] / "docs/packs/creating-packs.md").read_text(encoding="utf-8")
    section = text[text.index(f"`{label}`:"):]
    block = re.search(r"```(?:\w+)?\n(.*?)```", section, re.S)
    assert block, f"documented example block for {label} not found"
    return block.group(1)


@pytest.fixture
def documented_pack(tmp_path, monkeypatch):
    import hashlib

    collection = tmp_path / "packs"
    pack = collection / "example_cloud"
    folder = pack / "extensions/generation.machine"
    folder.mkdir(parents=True)
    (pack / "pack.yaml").write_text(_documented_block("example_cloud/pack.yaml"), encoding="utf-8")
    for kind in ("burst", "rented"):
        (folder / f"{kind}.yaml").write_text(
            _documented_block(f"example_cloud/extensions/generation.machine/{kind}.yaml"), encoding="utf-8")
    driver = folder / "driver.py"
    driver.write_text(_documented_block("example_cloud/extensions/generation.machine/driver.py"), encoding="utf-8")
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())
    from astrid.core.extensions.scopes import contribution_roots

    registry = ExtensionRegistry(roots=contribution_roots(extra_pack_roots=(str(collection),))).load()

    def module():
        for candidate in sys.modules.values():
            if getattr(candidate, "__file__", None) == str(driver):
                return candidate
        raise AssertionError("documented driver module was not imported")

    # Frozen independently of the guide: the written YAML must hash to
    # these references, so a documented example drift fails instead of
    # silently moving the pin.
    refs = {"burst": "example_cloud.burst@1.0.0#cdc00215f835",
            "rented": "example_cloud.rented@1.0.0#e21c79e6e26b"}
    for kind, ref in refs.items():
        digest = hashlib.sha256((folder / f"{kind}.yaml").read_bytes()).hexdigest()[:12]
        assert ref == f"example_cloud.{kind}@1.0.0#{digest}", (
            f"documented {kind}.yaml drifted from its frozen consumer reference")
    return SimpleNamespace(registry=registry, pack=pack, folder=folder, driver=driver,
                           module=module, refs=refs)


def _documented_owner(entry, credential):
    return entry.binding(pack_roots=(), holds=None,
                         credentials=lambda name: "fake" if name == credential else None, environ={})


def test_documented_machine_pack_pins_distinct_references_for_consumers(documented_pack):
    registry = documented_pack.registry
    for kind, lifecycle in (("burst", "per_call"), ("rented", "retained")):
        contribution = registry.resolve(machine_run.POINT, kind)
        assert contribution.id == f"example_cloud.{kind}"
        assert contribution.pack == "example_cloud" and contribution.api == 2
        assert contribution.version == "1.0.0"
        assert dict(contribution.fields) == {"lifecycle": lifecycle, "paid": False}
        # The pinned reference other consumers (IP2) depend on. The
        # expected value is the frozen literal, never a hash re-derived
        # from the mutable guide YAML on this run.
        assert contribution.ref == documented_pack.refs[kind]
        # Mismatch control: a drifted or swapped reference must fail.
        drifted = contribution.ref[:-1] + ("0" if contribution.ref[-1] != "0" else "1")
        with pytest.raises(AssertionError):
            assert drifted == documented_pack.refs[kind]
        assert contribution.path == documented_pack.folder / f"{kind}.yaml"
        machine = registry.entry(contribution)
        assert (machine.lifecycle, machine.paid) == (lifecycle, False)
        assert not contribution.id.startswith("runpod")
    with pytest.raises(AssertionError):
        assert documented_pack.refs["burst"] == documented_pack.refs["rented"]
    assert documented_pack.refs["burst"] != documented_pack.refs["rented"]
    assert documented_pack.module().EVENTS == []


def test_documented_per_call_recovers_by_durable_id_and_refuses_lease_options(documented_pack, tmp_path):
    from astrid.core.foundation.hash import sha256_file

    registry = documented_pack.registry
    entry = machine_run.resolve_machine("burst", registry)
    module = documented_pack.module()
    assert module.EVENTS == []
    for policy in ({"kind": "burst", "machine": "claimed"},
                   {"kind": "burst", "policy": {"idle_timeout_s": 1}},
                   {"kind": "burst", "preferences": {"keep_warm": True}}):
        with pytest.raises(MachineRunError, match="lease"):
            entry.validate_policy(policy)
    assert module.EVENTS == [], "lease-option refusal must precede host binding"

    owner = _documented_owner(entry, "BURST_KEY")
    assert owner.provider_account_ref == "example-cloud-account"
    assert owner.get(kind="burst", engine="comfyui", preferences=None, job=True) is owner
    attempt = replace(_attempt(), provider_binding="example_cloud.burst@pin")
    bound = entry.for_host(owner, attempt=attempt)
    job = replace(_job(tmp_path), policy={"kind": "burst", "engine": "comfyui"},
                  attempt=attempt, input_identity={}, requirements={})
    call_id = bound.submit(job, cancelled=lambda: False)
    assert call_id.startswith("example-cloud-call-")
    envelope = [e[2] for e in module.EVENTS if e[0] == "burst" and e[1] == "envelope_sha256"]
    assert envelope and len(envelope[-1]) == 64, "worker envelope digest must be recorded"

    # A fresh host binding for the same admitted attempt recovers the same
    # durable call ID without a second submission.
    restarted = entry.for_host(_documented_owner(entry, "BURST_KEY"), attempt=attempt)
    assert restarted.recover(attempt) == call_id
    assert len([e for e in module.EVENTS if e[0] == "burst" and e[1] == "submit"]) == 1

    assert bound.describe(call_id) == {"id": call_id, "placement": "burst",
                                       "machine": "example_cloud.burst"}
    assert bound.poll(call_id)["state"] == "exited"
    fetched = bound.fetch(call_id, tmp_path / "fetched")
    manifest = tmp_path / "fetched" / "manifest.json"
    assert fetched["manifest_sha256"] == sha256_file(manifest)
    assert len(fetched["manifest_sha256"]) == 64
    assert (tmp_path / "fetched" / "result.png").read_bytes() == module.RESULT_PNG
    bound.cancel(call_id)


def test_documented_retained_accepts_lease_policy_and_runs_a_job(documented_pack, tmp_path):
    registry = documented_pack.registry
    policy = {"kind": "rented", "engine": "comfyui", "machine": "existing", "idle_timeout_s": 60}
    entry = machine_run.resolve_machine("rented", registry, policy=policy)
    module = documented_pack.module()
    owner = _documented_owner(entry, "RENTED_KEY")
    bound = entry.for_host(owner, begin=lambda lease: owner.begin(lease, lambda: False), done=owner.done)
    attempt = replace(_attempt(), provider_binding="example_cloud.rented@pin")
    job = replace(_job(tmp_path), policy=policy, attempt=attempt, input_identity={}, requirements={})
    output = tmp_path / "outputs"
    fetched = run_on_machine(bound, job, destination=output, cancelled=lambda: False, sleep=lambda _: None)
    assert fetched["files"]["result.png"] == str(output / "result.png")
    assert (output / "result.png").read_bytes() == module.RESULT_PNG
    ops = [e[1] for e in module.EVENTS if e[0] == "rented"]
    assert ops == ["binding", "claim", "begin", "start", "poll", "fetch", "release", "done"]
    assert ("rented", "release", True) in module.EVENTS
    assert bound.describe({"lease_id": "example-cloud-lease-1"}) == {
        "id": "example-cloud-lease-1", "placement": "rented",
        "machine": "example_cloud.rented"}


@pytest.mark.parametrize("lifecycle", [
    {"mode": "keep_warm"}, {"mode": "keep_warm", "idle_timeout_seconds": 60},
    {"mode": "leave_running"}, {"mode": "reuse_or_start_owned"},
])
def test_per_call_refuses_an_execution_lifecycle_lease_before_binding(machines, lifecycle):
    provider = _Call()
    entry = machine_run.resolve_machine("burst", machines(burst=(2, provider, PER_CALL)))
    for policy in ({"kind": "burst"}, {"kind": "burst", "policy": {"engine": "comfyui"}}):
        with pytest.raises(MachineRunError, match="execution_request.lifecycle"):
            entry.validate_policy(policy, lifecycle=lifecycle)
    assert provider.events == []


@pytest.mark.parametrize("lifecycle", [None, {}, {"mode": "terminate"}])
def test_per_call_accepts_a_lifecycle_that_keeps_nothing(machines, lifecycle):
    provider = _Call()
    entry = machine_run.resolve_machine("burst", machines(burst=(2, provider, PER_CALL)))
    entry.validate_policy({"kind": "burst"}, lifecycle=lifecycle)
    assert provider.events == []


def test_retained_machine_accepts_an_execution_lifecycle_lease(machines):
    shared = _Retained()
    entry = machine_run.resolve_machine("rented", machines(rented=(2, shared, RETAINED)))
    policy = {"kind": "rented", "engine": "comfyui", "idle_timeout_s": 60}
    entry.validate_policy(policy, lifecycle={"mode": "keep_warm", "idle_timeout_seconds": 600})
    assert shared.events == []


class _MachineJobReached(Exception):
    """The host admitted the policy and lifecycle up to machine acquisition."""


def _lifecycle_host(host_case, monkeypatch, machine, policy, lifecycle):
    """Admit one target policy and lifecycle through the real host boundary."""
    import json

    manifest = host_case.root.parent / "pack" / "executor.yaml"
    definition = json.loads(manifest.read_text())
    definition["metadata"]["host_placement_policy"] = True
    manifest.write_text(json.dumps(definition))
    host = host_case.host
    host.discover()
    bindings = []

    def admitted(kind, **kwargs):
        bindings.append(kind)
        return object(), machine

    def machine_job(*args, **kwargs):
        raise _MachineJobReached

    monkeypatch.setattr(host, "_host_target_bindings", admitted)
    monkeypatch.setattr(host, "_run_machine_job", machine_job)
    task = {"task": {
        "id": "task-result", "capability": "test.echo", "project_id": "demo", "run_id": "run-result",
        "attempt_id": "attempt-result", "fence": 3, "runtime_epoch": 1, "input_object_ids": [],
        "execution_binding": {
            "actual_target": {"kind": "local"}, "resolved_target": {"kind": "default"},
            "verification": {"method": "credential_claim", "verified": True,
                            "evidence_digest": "sha256:" + "a" * 64},
            "executor_incarnation": "fixture-host-birth", "binding_id": "binding-1", "session_id": "session-1",
            "task_id": "task-result", "run_id": "run-result", "attempt_id": "attempt-result",
            "fence": 3, "runtime_epoch": 1, "capability_id": "test.echo"},
        "spec": {"spec": {"inputs": {"placement_policy": json.dumps(policy)}},
                 "execution_request": {"target": {"kind": "default"}, "lifecycle": lifecycle}},
    }}
    return host, task, bindings


@pytest.mark.parametrize("lifecycle", [
    {"mode": "keep_warm", "idle_timeout_seconds": 60}, {"mode": "leave_running"},
])
def test_host_refuses_a_lease_lifecycle_for_a_per_call_machine_before_acquisition(
        machines, host_case, monkeypatch, lifecycle):  # noqa: F811
    from astrid.core.execution import generic_host

    provider = _Call()
    entry = machine_run.resolve_machine("burst", machines(burst=(2, provider, PER_CALL)))
    host, task, bindings = _lifecycle_host(
        host_case, monkeypatch, entry, {"kind": "burst", "lifecycle": "per_call", "paid": False}, lifecycle)
    with pytest.raises(generic_host.HostError, match="admitted machine refused the execution lifecycle"):
        host.run_task(task, lease_token="lease-result")
    assert bindings == ["burst"] and provider.events == []
    assert host_case.runtime.failures[0][2].startswith("admitted machine refused the execution lifecycle")


@pytest.mark.parametrize("kind,declarations,lifecycle", [
    ("rented", RETAINED, {"mode": "keep_warm", "idle_timeout_seconds": 60}),
    ("burst", PER_CALL, {"mode": "terminate"}),
])
def test_host_admits_a_retained_lease_and_a_lifecycle_that_keeps_nothing(
        machines, host_case, monkeypatch, kind, declarations, lifecycle):  # noqa: F811
    driver = _Retained() if kind == "rented" else _Call()
    entry = machine_run.resolve_machine(kind, machines(**{kind: (2, driver, declarations)}))
    policy = {"kind": kind, "lifecycle": "retained" if kind == "rented" else "per_call"}
    host, task, bindings = _lifecycle_host(host_case, monkeypatch, entry, policy, lifecycle)
    with pytest.raises(_MachineJobReached):
        host.run_task(task, lease_token="lease-result")
    assert bindings == [kind] and driver.events == []
