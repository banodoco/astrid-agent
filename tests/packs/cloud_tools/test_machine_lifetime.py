"""Plan 133, M6: no machine runs forever, on every provider.

A job declares ``max_lifetime_s``; without it no machine starts. The
provider stops the machine by itself at that deadline, whether or not the
client survives, and one reaper interface stops the tagged machines no live
job owns or that outlived their lifetime. Every provider here is an offline
double: no credential, network, pod or spend is real.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from astrid.core.execution.host_errors import HostError  # noqa: E402
from astrid.core.execution.machine_run import MachineJob  # noqa: E402
from astrid.packs.cloud_tools.transport import CallState, CallStatus  # noqa: E402
from astrid.packs.generation.extensions.points.machine_protocol import (  # noqa: E402
    MAX_LIFETIME_S,
    MachineLifetimeUndeclared,
    ReapReceipt,
    TaggedMachine,
    machine_tag,
    parse_machine_tag,
    reap,
)
from astrid.packs.runpod import remote_placement as rp  # noqa: E402
from tests.packs.cloud_tools.test_submit import (  # noqa: E402
    PAID_BOUNDARY,
    PRICED,
    Stub,
    load_machine,
    pin,  # noqa: F401 - fixture
    run,
    setup,  # noqa: F401 - fixture
    stub,  # noqa: F401 - fixture
)
from tests.packs.runpod.test_remote_placement import (  # noqa: E402
    FakePod,
    FakeProvider,
    _provider,
    sources,  # noqa: F401 - fixture
)

LIFETIME = PRICED["max_run_seconds"]  # 100s: the pinned worker's own provider-side timeout


def driver_protocol():
    """The ``machine_protocol`` copy the registered driver was loaded with.

    A driver module is executed against its own vendored copy of the protocol, so the
    classes it refuses with are not the ones a plain import of the same file returns.
    """
    return sys.modules[type(load_machine()).__module__]


class DeadlineStub(Stub):
    """The provider's own clock: a call fails at its function timeout, with or without a client."""

    def __init__(self):
        super().__init__()
        self.now = 1_000.0
        self.spawned_at = None

    def _FunctionMap(self, request):
        self.spawned_at = self.now
        return super()._FunctionMap(request)

    def _FunctionGetOutputs(self, request):
        if self.spawned_at is not None and self.now >= self.spawned_at + self.timeout_secs:
            self.state = "failed"
        return super()._FunctionGetOutputs(request)


# --- The declaration is required before any provider call ---------------------#

@pytest.mark.parametrize("value", [None, 0, -5, True, "100", float("inf")], ids=str)
def test_job_without_a_declared_lifetime_is_refused_before_any_provider_call(setup, stub, value): # noqa: F811 - fixture imported above
    s = setup
    policy = {k: v for k, v in s.job.policy.items() if k != MAX_LIFETIME_S} if value is None else {
        **s.job.policy, MAX_LIFETIME_S: value}
    with pytest.raises(driver_protocol().MachineLifetimeUndeclared):
        s.host.submit(replace(s.job, policy=policy), cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert stub.calls == []  # no approval lookup, no deployment lookup, no spawn


def test_policy_admits_only_a_positive_finite_lifetime(pin): # noqa: F811 - fixture imported above
    selected = load_machine()
    undeclared = driver_protocol().MachineLifetimeUndeclared
    assert selected.validate_policy({"kind": "modal", "engine": "comfyui", MAX_LIFETIME_S: 1}) is None
    for value in (0, -1, True, None, "10"):
        with pytest.raises(undeclared):
            selected.validate_policy({"kind": "modal", "engine": "comfyui", MAX_LIFETIME_S: value})


def test_deployed_timeout_beyond_the_declared_lifetime_refuses_before_spawn(setup, stub): # noqa: F811 - fixture imported above
    s = setup
    module = sys.modules[type(s.selected._entry).__module__]
    stub.timeout_secs = LIFETIME + 1
    with pytest.raises(module.LifetimeTooShortError, match="timeout"):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert stub.spawns == 0 and "FunctionPutInputs" not in stub.calls
    stub.timeout_secs = LIFETIME  # equal is within the declaration
    assert s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY) == "fc-1"
    assert stub.spawns == 1


@pytest.mark.parametrize("field, value, error, named", [
    ("min_containers", 1, "ResidentDeploymentError", "min_containers"),
    ("max_containers", 2, "ResidentDeploymentError", "max_containers"),
    ("max_containers", 0, "ResidentDeploymentError", "max_containers is unset"),  # 0: not set
    ("retries", 1, "ResidentDeploymentError", "retries"),
    ("scaledown_window", 61, "ResidentDeploymentError", "scaledown_window"),
    ("scaledown_window", 0, "ResidentDeploymentError", "scaledown_window is unset"),  # Modal's default
])
def test_deployed_function_without_the_bounded_limits_is_refused_by_field_before_spawn(  # noqa: F811 - fixtures imported above
        setup, stub, field, value, error, named):  # noqa: F811
    s = setup
    module = sys.modules[type(s.selected._entry).__module__]
    compliant = getattr(stub, field)
    setattr(stub, field, value)
    with pytest.raises(getattr(module, error), match=named):
        s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY)
    assert stub.spawns == 0 and "FunctionPutInputs" not in stub.calls
    setattr(stub, field, compliant)
    assert s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY) == "fc-1"


def test_a_deployed_app_at_the_bounds_is_admitted_without_an_app_lookup(setup, stub): # noqa: F811 - fixture imported above
    """A deployed app with ``min_containers`` 0 keeps nothing running between calls (Release 18
    Lead, 13 Dec 2026): only its function's own limits are read, here at the pack's bounds, and
    the app's lifecycle state is never looked up."""
    s = setup
    module = sys.modules[type(s.selected._entry).__module__]
    assert (stub.max_containers, stub.scaledown_window) == (module.MAX_CONTAINERS_BOUND, module.SCALEDOWN_WINDOW_MAX_S)
    assert s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY) == "fc-1"
    assert [name for name in stub.calls if "App" in name] == []


# --- Modal: the provider's deadline stops the call without the client --------#

@pytest.fixture
def deadline(monkeypatch):
    """Make the ``stub`` stand-in a provider that keeps its own clock."""
    import tests.packs.cloud_tools.test_submit as submit

    monkeypatch.setattr(submit, "Stub", DeadlineStub)


def test_modal_call_stops_at_the_provider_deadline_after_the_client_is_killed(deadline, stub, setup): # noqa: F811 - fixture imported above
    s = setup
    provider = stub
    assert s.host.submit(s.job, cancelled=lambda: False, before_paid_call=PAID_BOUNDARY) == "fc-1"
    assert provider.state == "running"
    spawned_at, calls_at_spawn = provider.now, list(provider.calls)

    # The client is killed: nothing of Astrid's remains to poll, cancel or recover it.
    del s
    provider.now = spawned_at + LIFETIME

    # A fresh client only observes: the provider ended the call on its own.
    observer = load_machine().binding(
        pack_roots=(), holds={}, environ={},
        credentials=lambda name: {"MODAL_TOKEN_ID": "id", "MODAL_TOKEN_SECRET": "secret"}.get(name)).transport()
    status = observer.status("fc-1")
    assert status.state is CallState.FAILED and status.is_terminal
    assert provider.calls[len(calls_at_spawn):] == ["FunctionGetOutputs"]  # no cancel, no client action


# --- One reaper interface ------------------------------------------------------#

class Account:
    """A provider account: machines by ID with a state, and a log of the cancels it received.

    ``cancel`` is the transport's own stop: it terminates the call's container, and a call
    the provider already ended is reported as it is, without a second stop.
    """

    def __init__(self, machines):
        self.machines = machines
        self.cancels = []  # (call ID, terminate_containers)

    def status(self, machine_id):
        return CallStatus(machine_id, self.machines[machine_id])

    def cancel(self, call_id):
        status = self.status(call_id)
        if status.is_terminal:
            return status
        self.cancels.append((call_id, True))
        self.machines[call_id] = CallState.CANCELLED
        return self.status(call_id)


def test_reap_stops_unowned_and_overdue_tagged_machines_only():
    module = sys.modules[type(load_machine()._entry).__module__]
    account = Account({
        "fc-owned": CallState.RUNNING, "fc-unowned": CallState.RUNNING, "fc-overdue": CallState.RUNNING,
        "fc-ended": CallState.SUCCEEDED,
    })
    now = 5_000.0
    records = [
        TaggedMachine("fc-owned", "t:1", LIFETIME, now - 10),
        TaggedMachine("fc-unowned", "t:2", LIFETIME, now - 10),
        TaggedMachine("fc-overdue", "t:3", LIFETIME, now - LIFETIME - 1),
        TaggedMachine("fc-ended", "t:4", LIFETIME, now - LIFETIME - 1),
    ]
    reaper = module.ModalReaper(account, lambda: records)
    assert sorted(m.id for m in reaper.list_tagged()) == ["fc-overdue", "fc-owned", "fc-unowned"]

    # A machine owned by a live job, within its lifetime, is left alone.
    assert reap(reaper, live=["t:1", "t:3", "t:2"], now=now - LIFETIME + 5, grace_s=0) == []
    # Past its declared lifetime it is overdue even while its job is live.
    assert reap(reaper, live=["t:1", "t:3", "t:2"], now=now, grace_s=0) == [
        ReapReceipt(records[2], "overdue", True)]
    # Within its lifetime, a machine no live job owns is still stopped.
    assert reap(reaper, live=["t:1", "t:3"], now=now, grace_s=60) == [
        ReapReceipt(records[1], "unowned", True)]
    # Nothing else was stopped, a stopped machine is no longer listed, and every stop
    # also terminated its container: a cancelled call alone leaves it running.
    assert sorted(account.cancels) == [("fc-overdue", True), ("fc-unowned", True)]
    assert [m.id for m in reaper.list_tagged()] == ["fc-owned"]
    assert reaper.stop(records[0]) is True and account.cancels[-1] == ("fc-owned", True)
    assert reaper.stop(records[3]) is True  # an ended call is confirmed ended, untouched
    assert account.cancels == [("fc-overdue", True), ("fc-unowned", True), ("fc-owned", True)]


def test_tag_round_trips_and_refuses_every_other_value():
    tag = machine_tag("task:attempt", 900)
    assert parse_machine_tag(tag) == ("task:attempt", 900.0)
    for foreign in (None, 7, "", "astrid.generation.machine/v2:job:10", "astrid.generation.machine/v1:job:0",
                    "astrid.generation.machine/v1::10", "astrid.generation.machine/v1:job:x", "other:job:10"):
        assert parse_machine_tag(foreign) is None
    with pytest.raises(MachineLifetimeUndeclared):
        machine_tag("task", 0)
    with pytest.raises(ValueError):
        machine_tag(" ", 10)


# --- RunPod: the pod stops itself ---------------------------------------------#

class TimerPod(FakePod):
    """A pod that runs the self-termination timer it is armed with, on its own clock."""

    def __init__(self, files, marker, *, runpodctl=True):
        super().__init__(files, marker)
        self.now = 1_000.0
        self.runpodctl = runpodctl
        self.remove_at = None

    @property
    def removed(self):
        return self.remove_at is not None and self.now >= self.remove_at

    def exec(self, command, timeout=600):
        if "runpodctl remove pod" in command:
            if not self.runpodctl:
                return 97, "", "runpodctl: command not found"
            self.exec_log.append(command)
            self.remove_at = self.now + float(command.split("sleep ", 1)[1].split(";", 1)[0])
            return 0, "", ""
        return super().exec(command, timeout)


def test_runpod_pod_stops_itself_after_the_declared_lifetime_without_the_client(tmp_path, sources): # noqa: F811 - fixture imported above
    pod = TimerPod({}, _provider(sources).marker)
    wrapper = rp.RemotePlacement(FakeProvider("unused"), limits=rp.Limits(poll_seconds=0), source_root=sources,
                                 sleep=lambda seconds: None)
    wrapper.prepare_claimed(
        rp.Claim("pod-1", pod, {}), out=tmp_path / "prepare", deadline_seconds=120,
        installation=None, checkpoint=None, reuse_snapshot=None)
    armed = next(command for command in pod.exec_log if "runpodctl remove pod" in command)
    assert "sleep 120;" in armed and '"$RUNPOD_POD_ID"' in armed
    assert not pod.removed and pod.now < pod.remove_at

    # The client is killed: no host, no API call, no further exec reaches the pod.
    del wrapper
    activity = (len(pod.exec_log), len(pod.job_log), list(pod.cancelled))
    pod.now += 119
    assert not pod.removed
    pod.now += 1
    assert pod.removed
    assert (len(pod.exec_log), len(pod.job_log), pod.cancelled) == activity


def test_runpod_rearmed_pod_stops_at_the_same_deadline_as_its_watchdog(tmp_path, sources, monkeypatch): # noqa: F811 - fixture imported above
    """A second preparation of the same pod re-arms the saved deadline, never an earlier one."""
    monkeypatch.setattr(rp.time, "time", lambda: 1_900.0)
    pod = TimerPod({}, _provider(sources).marker)
    wrapper = rp.RemotePlacement(FakeProvider("unused"), limits=rp.Limits(poll_seconds=0), source_root=sources,
                                 sleep=lambda seconds: None)
    saved = {"deadline": 2_000.0, "generation": 3}
    wrapper.prepare_claimed(
        rp.Claim("pod-1", pod, {}, handle={"self_stop": saved}), out=tmp_path / "prepare", deadline_seconds=120,
        installation=None, checkpoint=None, reuse_snapshot=None)
    # 100s remain of the saved deadline: the pod is removed then, not 120s from now.
    armed = [command for command in pod.exec_log if "runpodctl remove pod" in command]
    assert len(armed) == 1 and "sleep 100;" in armed[0]


def test_runpod_pod_that_cannot_arm_its_own_termination_is_refused(tmp_path, sources): # noqa: F811 - fixture imported above
    pod = TimerPod({}, "marker", runpodctl=False)
    wrapper = rp.RemotePlacement(FakeProvider("unused"), limits=rp.Limits(poll_seconds=0), source_root=sources,
                                 sleep=lambda seconds: None)
    with pytest.raises(rp.RemotePlacementError, match="self-termination arming failed"):
        wrapper.prepare_claimed(rp.Claim("pod-1", pod, {}), out=tmp_path / "prepare", deadline_seconds=120)
    assert pod.remove_at is None and not any("pod_bootstrap.sh" in command for command in pod.job_log)


@pytest.mark.parametrize("seconds", [0, -1, float("inf"), float("nan"), True])
def test_self_termination_needs_a_positive_lifetime(seconds):
    with pytest.raises(ValueError):
        rp.self_termination_command(seconds)


def pod_tool(bin_dir: Path, name: str, body: str) -> None:
    """One host tool the pod-side command calls, standing in for the Linux pod's own."""
    path = bin_dir / name
    path.write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
    path.chmod(0o755)


def test_self_termination_command_really_removes_the_pod_after_the_delay(tmp_path):
    """The production command under a real shell: detached, and it removes exactly its own pod."""
    log = tmp_path / "removed"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pod_tool(bin_dir, "runpodctl", f'printf "%s %s" "$2" "$3" > "{log}"\n')
    # ``setsid`` is util-linux and the pod is Linux, so a host without it runs the command with
    # the session detacher it does have instead of skipping the only proof the timer really fires.
    if shutil.which("setsid") is None:
        pod_tool(bin_dir, "setsid", 'exec "$@"\n')
    command = rp.self_termination_command(1)
    environment = {"PATH": f"{bin_dir}:/usr/bin:/bin", "RUNPOD_POD_ID": "pod-xyz", "HOME": str(tmp_path)}
    assert command.startswith("command -v runpodctl >/dev/null || exit 97; ")
    result = subprocess.run(["bash", "-c", command], env=environment, capture_output=True, text=True, timeout=10)
    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")  # arming returns at once
    assert not log.exists()
    until = time.monotonic() + 10
    while not log.exists() and time.monotonic() < until:
        time.sleep(0.05)
    assert log.read_text() == "pod pod-xyz"
    # Without runpodctl the arming fails loudly instead of leaving the pod unprotected.
    result = subprocess.run(["bash", "-c", rp.self_termination_command(1)],
                            env={**environment, "PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=10)
    assert result.returncode == 97


# --- RunPod: the reaper over the account's pods -------------------------------#

def test_runpod_reaper_stops_tagged_pods_no_live_job_owns_or_past_their_lifetime():
    now = 5_000.0
    pods = [
        {"id": "untagged", "desiredStatus": "RUNNING", "uptimeSeconds": 9_999},
        {"id": "foreign", "desiredStatus": "RUNNING", "tags": ["other-tool:job:10"], "uptimeSeconds": 9_999},
        {"id": "other-astrid", "desiredStatus": "RUNNING", "tags": {"owner": "astrid.generation.machine/v2:x:10"}},
        {"id": "exited", "desiredStatus": "EXITED", "tags": [machine_tag("t:old", 10)], "uptimeSeconds": 9_999},
        {"id": "owned-sdk", "desiredStatus": "PROVISIONING", "tags": [machine_tag("t:1", LIFETIME)],
         "uptimeSeconds": 10},
         {"id": "unowned-rest", "desiredStatus": "RUNNING", "tags": {"astrid": machine_tag("t:2", LIFETIME)},
         "createdAt": "1970-01-01T01:22:55Z"},  # 25s before now
         {"id": "overdue", "desiredStatus": "STARTING", "tags": [machine_tag("t:3", LIFETIME)],
         "runtime": {"uptimeInSeconds": int(LIFETIME) + 90}},
    ]
    stopped = []

    def terminate_pod(api_key, pod_id):
        stopped.append((api_key, pod_id))
        pods.remove(next(pod for pod in pods if pod["id"] == pod_id))

    reaper = rp.RunPodReaper("key", list_pods=lambda api_key: list(pods), terminate_pod=terminate_pod,
                             clock=lambda: now)
    assert sorted((m.id, m.job_id) for m in reaper.list_tagged()) == [
        ("overdue", "t:3"), ("owned-sdk", "t:1"), ("unowned-rest", "t:2")]

    receipts = reap(reaper, live=["t:1", "t:2", "t:3"], now=now, grace_s=60)
    assert [r.machine.id for r in receipts] == ["overdue"] and receipts[0].reason == "overdue"
    assert reap(reaper, live=["t:1", "t:2", "t:3"], now=now, grace_s=0) == []  # the rest are within their lifetime
    assert reap(reaper, live=["t:1", "t:3"], now=now, grace_s=60)[0].machine.id == "unowned-rest"
    assert reap(reaper, live=["t:1"], now=now, grace_s=60) == []  # still owned and within its lifetime
    assert stopped == [("key", "overdue"), ("key", "unowned-rest")]
    assert sorted(pod["id"] for pod in pods) == ["exited", "foreign", "other-astrid", "owned-sdk", "untagged"]


def test_runpod_reaper_refuses_a_tagged_pod_whose_age_is_unknown():
    pods = [{"id": "no-age", "desiredStatus": "RUNNING", "tags": [machine_tag("t:1", 10)]}]
    reaper = rp.RunPodReaper("key", list_pods=lambda api_key: list(pods), terminate_pod=lambda *_: None)
    with pytest.raises(rp.RemotePlacementError, match="neither uptime nor creation time"):
        reaper.list_tagged()


def test_declared_lifetime_is_part_of_the_admitted_request(setup): # noqa: F811 - fixture imported above
    # The declaration travels in the job's policy, so the admitted request digest covers it.
    assert setup.job.policy[MAX_LIFETIME_S] == LIFETIME
    assert MachineJob.worker_digest({"policy": setup.job.policy}) != MachineJob.worker_digest(
        {"policy": {k: v for k, v in setup.job.policy.items() if k != MAX_LIFETIME_S}})
    # Changing the declaration after admission is not the approved request.
    setup.job = replace(setup.job, policy={**setup.job.policy, MAX_LIFETIME_S: 101})
    with pytest.raises(HostError, match="approved account"):
        run(setup)
