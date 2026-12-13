"""Plan 32 F3: a non-RunPod v3 machine provider through the real facade and host.

The provider is the documented ``example_cloud`` pack from
``docs/packs/creating-packs.md``, replayed byte for byte as the fixture.
Only the provider's own calls are in-memory (its driver records events and
returns a fixed PNG); the facade, placement admission, Runtime daemon,
generic host, machine journal and output harvest are all real.

A provider can request its own task's cancellation from inside a provider
call, so the machine's cancellation callback observes it before the lease
pump does. A stop the provider confirms settles once as the host's
cancellation; one it does not confirm is reported as a failure.

Evidence pinned here, with exact digests: the admitted request policy
(``machine_ref`` and ``pack_digest`` for the pinned contribution), the worker
envelope SHA-256 the driver records at submit, and the receipt manifest
SHA-256 the host publishes for the fetched result.
"""
from __future__ import annotations

import functools
import hashlib
import json
import re
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
from astrid.core.generation.delivery import deliver_generation
from astrid.core.pack.identity import pack_digest
from astrid.sdk import AstridClient
from astrid.sdk.generation import GenerationFacade
from astrid.sdk.remote import RemoteAstridClient
from astrid.sdk.workspace_client import WorkspaceClient

pytestmark = pytest.mark.integration

REPO = Path(__file__).resolve().parents[2]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _documented_block(label: str) -> str:
    text = (REPO / "docs/packs/creating-packs.md").read_text(encoding="utf-8")
    section = text[text.index(f"`{label}`:"):]
    block = re.search(r"```(?:\w+)?\n(.*?)```", section, re.S)
    assert block, f"documented example block for {label} not found"
    return block.group(1)


def write_documented_pack(collection: Path) -> SimpleNamespace:
    pack = collection / "example_cloud"
    folder = pack / "extensions/generation.machine"
    folder.mkdir(parents=True)
    (pack / "pack.yaml").write_text(_documented_block("example_cloud/pack.yaml"), encoding="utf-8")
    for kind in ("burst", "rented"):
        (folder / f"{kind}.yaml").write_text(
            _documented_block(f"example_cloud/extensions/generation.machine/{kind}.yaml"), encoding="utf-8")
    driver = folder / "driver.py"
    driver.write_text(_documented_block("example_cloud/extensions/generation.machine/driver.py"), encoding="utf-8")
    refs = {kind: f"example_cloud.{kind}@1.0.0#"
            + _sha256((folder / f"{kind}.yaml").read_bytes())[:12]
            for kind in ("burst", "rented")}
    return SimpleNamespace(pack=pack, folder=folder, driver=driver, refs=refs,
                           digest=pack_digest(pack))


def driver_module(driver: Path):
    for candidate in sys.modules.values():
        if getattr(candidate, "__file__", None) == str(driver):
            return candidate
    return None


def driver_events(driver: Path, kind: str) -> list:
    module = driver_module(driver)
    if module is None:
        return []
    return [event for event in module.EVENTS if event[0] == kind]


@pytest.fixture
def machine_journey(tmp_path, monkeypatch, real_runtime):
    """Real Runtime + generic host serving vibecomfy.run on the example pack."""
    from vibecomfy.workflow import VibeOutput, VibeWorkflow, WorkflowSource
    from vibecomfy.workflow_bundle import emit_bundle

    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "machine"))
    monkeypatch.setenv("ASTRID_MACHINE_POLL_SECONDS", "0.05")
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    folder = tmp_path / "entries" / "cpu-image"
    folder.mkdir(parents=True)
    workflow = VibeWorkflow("cpu-image", WorkflowSource("cpu-image"))
    workflow.add_node("SaveImage", _id="1", uid="sink", filename_prefix="cpu")
    workflow.register_input("filename_prefix", "1", "filename_prefix", "cpu", type="STRING")
    workflow.outputs = [VibeOutput("1", "SaveImage", name="image", artifact_kind="image", mime_type="image/png")]
    (folder / "source.json").write_text(json.dumps({"nodes": [
        {"id": 1, "type": "SaveImage", "inputs": [], "widgets_values": ["cpu"]}], "links": []}))
    emit_bundle(workflow, folder / "workflow.py", {"operation": "authored"})
    (folder / "entry.json").write_text(json.dumps({"id": "cpu-image", "kind": "image", "modes": ["t2i"],
        "bundle": "workflow.py", "needs": [], "binds": {}, "defaults": {}}))

    documented = write_documented_pack(tmp_path / "packs")
    daemon = real_runtime(support_root=tmp_path / "machine" / "runtime")
    owner = WorkspaceClient(daemon.endpoint, daemon.token)
    client = AstridClient(remote=RemoteAstridClient(owner))
    project = client.projects.create(name="Example cloud machines", slug="example-cloud",
                                     idempotency_key="project")
    assert project.ok, project.error
    project_id = project.data["project_id"]
    owner.select_project(project_id, idempotency_key="select")

    packs = REPO / "astrid" / "packs"
    host = GenericPackHost(pack_roots=[packs / "vibecomfy", packs / "generation", tmp_path / "packs"],
        client=RuntimeProtocolClient(daemon.endpoint, daemon.worker_token),
        attempt_base=tmp_path / "attempts",
        credential_source={"BURST_KEY": "synthetic-burst", "RENTED_KEY": "synthetic-rented"})
    host.discover()
    host.preflight()
    host.register()
    worker = threading.Thread(target=host.run, kwargs={"poll_seconds": 0.02}, daemon=True)
    worker.start()
    state = SimpleNamespace(client=client, project=project_id, tmp=tmp_path,
                            documented=documented, host=host, worker=worker, daemon=daemon)
    try:
        yield state
    finally:
        host._shutdown.set()
        worker.join(timeout=35)
        assert not worker.is_alive()
        host.shutdown()
        daemon.stop()


def _image(state, placement, *, wait=True):
    return GenerationFacade().image(entry="cpu-image", placement=placement,
        client=state.client, project=state.project,
        extra_pack_roots=(str(state.tmp / "packs"),), wait=wait)


def _task_machine(state, result):
    shown = state.client.tasks.show(result.task_id)
    assert shown.ok, shown.to_dict()
    return shown.data["result"]["machine"]


@pytest.mark.timeout(600)
def test_per_call_provider_runs_through_facade_and_host(machine_journey):
    state = machine_journey
    driver = state.documented.driver
    # Lease options are refused by the real facade admission before binding.
    for placement in ({"kind": "burst", "policy": {"idle_timeout_s": 0}},
                      {"kind": "burst", "machine": "claimed"}):
        with pytest.raises(Exception, match="per-call machines refuse lease"):
            _image(state, placement)
    assert driver_events(driver, "burst") == []

    result = _image(state, "burst")
    assert result.ok, result.to_dict()
    module = driver_module(driver)
    assert module is not None
    delivered = deliver_generation(result, client=state.client, out=state.tmp / "out",
                                   project=state.project)
    assert Path(delivered["image_paths"][0]).read_bytes() == module.RESULT_PNG

    submits = [e for e in driver_events(driver, "burst") if e[1] == "submit"]
    assert len(submits) == 1
    call_id = submits[0][2]
    # Request evidence: the admitted policy pins this contribution and pack.
    job = module._JOBS[call_id]
    assert job.policy["machine_ref"] == state.documented.refs["burst"]
    assert job.policy["pack_digest"] == state.documented.digest
    assert job.policy["lifecycle"] == "per_call" and job.policy["paid"] is False
    # Worker envelope evidence: exact SHA-256 recorded by the driver at submit.
    envelope = [e[2] for e in driver_events(driver, "burst") if e[1] == "envelope_sha256"]
    assert envelope == [job.worker_digest(job.worker_document())]
    assert re.fullmatch(r"[0-9a-f]{64}", envelope[0])
    # Receipt evidence: the host publishes the fetched manifest digest and the
    # managed result association's digest hashes to the documented PNG bytes.
    machine = _task_machine(state, result)
    assert machine["placement"] == "burst"
    assert machine["machine"] == "example_cloud.burst"
    assert machine["id"] == call_id
    assert re.fullmatch(r"[0-9a-f]{64}", machine["manifest_sha256"])
    rows = [r for r in result.to_dict()["manifest"]["outputs"] if r.get("role") == "result"]
    assert rows and rows[0].get("association_id")
    assert rows[0]["digest"] == "sha256:" + _sha256(module.RESULT_PNG)
    ops = [e[1] for e in driver_events(driver, "burst")]
    assert ops[0] == "binding"
    assert "submit" in ops and "poll" in ops and "fetch" in ops


@pytest.mark.timeout(600)
def test_retained_provider_runs_through_facade_and_host(machine_journey):
    state = machine_journey
    driver = state.documented.driver
    placement = {"kind": "rented", "machine": "existing-machine", "policy": {"idle_timeout_s": 60}}
    result = _image(state, placement)
    assert result.ok, result.to_dict()
    module = driver_module(driver)
    assert module is not None
    delivered = deliver_generation(result, client=state.client, out=state.tmp / "out",
                                   project=state.project)
    assert Path(delivered["image_paths"][0]).read_bytes() == module.RESULT_PNG

    ops = [e[1] for e in driver_events(driver, "rented")]
    assert ops == ["binding", "claim", "begin", "start", "poll", "fetch", "release", "done"]
    assert ("rented", "release", True) in driver_events(driver, "rented")
    machine = _task_machine(state, result)
    assert machine["placement"] == "rented"
    assert machine["machine"] == "example_cloud.rented"
    assert re.fullmatch(r"[0-9a-f]{64}", machine["manifest_sha256"])


@pytest.mark.timeout(900)
def test_same_host_alternates_per_call_and_retained_through_one_entry(machine_journey):
    """One host, one supported entry: burst, rented, burst again."""
    state = machine_journey
    driver = state.documented.driver
    rented = {"kind": "rented", "machine": "existing-machine", "policy": {"idle_timeout_s": 60}}

    call_ids = []
    for placement, kind in (("burst", "burst"), (rented, "rented"), ("burst", "burst")):
        result = _image(state, placement)
        assert result.ok, result.to_dict()
        module = driver_module(driver)
        assert module is not None
        delivered = deliver_generation(result, client=state.client,
                                       out=state.tmp / f"out-{kind}-{len(call_ids)}",
                                       project=state.project)
        assert Path(delivered["image_paths"][0]).read_bytes() == module.RESULT_PNG
        machine = _task_machine(state, result)
        assert machine["placement"] == kind
        assert machine["machine"] == f"example_cloud.{kind}"
        assert re.fullmatch(r"[0-9a-f]{64}", machine["manifest_sha256"])
        rows = [r for r in result.to_dict()["manifest"]["outputs"] if r.get("role") == "result"]
        assert rows and any(_sha256(module.RESULT_PNG) in str(value)
                            for row in rows for value in row.values())
        if kind == "burst":
            call_ids.append(machine["id"])

    # Each burst admission pins its own contribution and pack, unpaid; the
    # second burst is a new durable call, never a resubmit of the first.
    assert len(call_ids) == 2 and call_ids[0] != call_ids[1]
    for call_id in call_ids:
        job = module._JOBS[call_id]
        assert job.policy["machine_ref"] == state.documented.refs["burst"]
        assert job.policy["pack_digest"] == state.documented.digest
        assert job.policy["lifecycle"] == "per_call" and job.policy["paid"] is False
    submits = [e for e in driver_events(driver, "burst") if e[1] == "submit"]
    assert [e[2] for e in submits] == call_ids
    envelopes = [e[2] for e in driver_events(driver, "burst") if e[1] == "envelope_sha256"]
    assert envelopes == [module._JOBS[c].worker_digest(module._JOBS[c].worker_document())
                         for c in call_ids]
    assert all(re.fullmatch(r"[0-9a-f]{64}", value) for value in envelopes)
    ops = [e[1] for e in driver_events(driver, "rented")]
    assert ops == ["binding", "claim", "begin", "start", "poll", "fetch", "release", "done"]
    assert ("rented", "release", True) in driver_events(driver, "rented")


BURST = {"kind": "burst"}
RENTED = {"kind": "rented", "machine": "existing-machine", "policy": {"idle_timeout_s": 60}}


def _warm_driver(state, placement):
    """Run one job to completion so the host has imported the documented driver."""
    result = _image(state, placement)
    assert result.ok, result.to_dict()
    module = driver_module(state.documented.driver)
    assert module is not None
    return module


def _cancellation_request(state):
    """A hook that cancels the task under way from inside a provider call.

    It runs in the host's worker thread and returns only once the Runtime
    holds the request, so the machine's cancellation callback observes it as
    soon as the provider call returns, before the lease pump's next read.
    """
    armed = threading.Event()
    task_ids = []

    def request():
        assert armed.wait(timeout=60), "the provider ran before the task was known"
        assert state.client.tasks.cancel(task_ids[0]).ok
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if state.client.tasks.show(task_ids[0]).data["state"] in {"cancel_requested", "cancelled"}:
                return
            time.sleep(0.02)
        pytest.fail("the Runtime never acknowledged the cancellation request")

    def submitted(started):
        assert started.kernel_task_id, started.to_dict()
        task_ids.append(started.kernel_task_id)
        armed.set()

    return request, submitted


def _provider_hook(patch, module, cls_name, method, hook):
    """Wrap one documented provider method; ``hook`` receives the original and its arguments."""
    original = getattr(getattr(module, cls_name), method)

    @functools.wraps(original)
    def wrapped(self, *args, **kwargs):
        return hook(original, self, *args, **kwargs)

    patch.setattr(getattr(module, cls_name), method, wrapped)


def _settlement_recorder(state, patch, calls):
    """Record every terminal Runtime mutation the host issues."""
    for name in ("cancel", "fail", "settle"):
        def recorder(operation, _name=name):
            def call(*args, **kwargs):
                calls.append((_name, kwargs.get("stop_observed"), kwargs.get("retryable")))
                return operation(*args, **kwargs)
            return call
        patch.setattr(state.host.client, name, recorder(getattr(state.host.client, name)))


def _cancelled_image(state, placement, install):
    """Run one placement whose provider requests its own task's cancellation.

    ``install`` patches the driver and receives the cancellation request hook.
    Returns the host's terminal Runtime calls, the provider events and the
    Runtime task once the host has written the attempt's receipt.
    """
    module = driver_module(state.documented.driver)
    request, submitted = _cancellation_request(state)
    mark = len(module.EVENTS)
    calls = []
    with pytest.MonkeyPatch.context() as patch:
        _settlement_recorder(state, patch, calls)
        install(patch, module, request)
        started = _image(state, placement, wait=False)
        submitted(started)
        deadline = time.monotonic() + 120
        while not list((state.tmp / "attempts").glob(f"{started.kernel_task_id}-*/result.json")):
            assert time.monotonic() < deadline, "the cancelled attempt never wrote its receipt"
            time.sleep(0.05)
    shown = state.client.tasks.show(started.kernel_task_id)
    assert shown.ok, shown.to_dict()
    return calls, module.EVENTS[mark:], shown.data


def _cancel_around(original, self, request, *, after, **call):
    """Run one provider call with the cancellation requested before or after it."""
    if not after:
        request()
        result = original(self, **call)
    else:
        result = original(self, **call)
        request()
    return result


def _assert_observed_stop(calls, events):
    """A confirmed stop is the host's cancellation: one observed-stop report, no failure."""
    assert [name for name, _, _ in calls if name != "cancel"] == []
    assert [stop for _, stop, _ in calls if stop is True] == [True]
    assert [event for event in events if event[1] == "fetch"] == []


def _assert_unconfirmed_stop(calls):
    """An unconfirmed stop is a failure report; the host never claims it observed the stop."""
    assert [call for call in calls if call[0] == "fail"] == [("fail", None, False)]
    assert not [call for call in calls if call[0] == "settle" or call[1] is True]


@pytest.mark.timeout(600)
def test_per_call_cancellation_settles_through_the_host(machine_journey):
    """Burst: cancelled before submission, after it (confirmed) and with an unconfirmed stop."""
    state = machine_journey
    module = _warm_driver(state, BURST)
    reserved = len(module._CALLS)

    # Before submission: nothing reaches the provider and no provider call is reserved.
    def while_admitting(patch, module, request):
        def get(original, owner, **owner_kwargs):
            return _cancel_around(original, owner, request, after=True, **owner_kwargs)

        _provider_hook(patch, module, "_Owner", "get", get)

    calls, events, task = _cancelled_image(state, BURST, while_admitting)
    assert events == [] and len(module._CALLS) == reserved
    _assert_observed_stop(calls, events)
    assert task["state"] == "cancelled"

    # After submission: the provider confirms the stop before the host settles.
    def while_polling(patch, module, request):
        def poll(original, driver, call_id):
            return _cancel_around(original, driver, request, after=False, call_id=call_id)

        _provider_hook(patch, module, "_PerCallDriver", "poll", poll)

    calls, events, task = _cancelled_image(state, BURST, while_polling)
    assert [event[1] for event in events] == ["submit", "envelope_sha256", "poll", "cancel"]
    _assert_observed_stop(calls, events)
    assert task["state"] == "cancelled"

    # An unconfirmed stop is reported as a failure, never as an observed cancellation.
    def unconfirmed(patch, module, request):
        while_polling(patch, module, request)

        def refuse(original, driver, call_id):
            module.EVENTS.append(("burst", "cancel", call_id))
            return False

        _provider_hook(patch, module, "_PerCallDriver", "cancel", refuse)

    calls, events, _ = _cancelled_image(state, BURST, unconfirmed)
    assert [event[1] for event in events] == ["submit", "envelope_sha256", "poll", "cancel"]
    _assert_unconfirmed_stop(calls)


@pytest.mark.timeout(600)
def test_retained_cancellation_settles_through_the_host(machine_journey):
    """Rented: cancelled before the job starts, after it starts (confirmed) and with an unconfirmed stop."""
    state = machine_journey
    _warm_driver(state, RENTED)

    # Before the remote job starts: the claimed lease is released cold.
    def while_claimed(patch, module, request):
        def claim(original, driver, job, *, cancelled):
            return _cancel_around(original, driver, request, after=True, job=job, cancelled=cancelled)

        _provider_hook(patch, module, "_RetainedDriver", "claim", claim)

    calls, events, task = _cancelled_image(state, RENTED, while_claimed)
    assert [event[1] for event in events] == ["claim", "begin", "release", "done"]
    assert ("rented", "release", False) in events
    _assert_observed_stop(calls, events)
    assert task["state"] == "cancelled"

    # After the job starts: the provider confirms the stop.
    def while_polling(patch, module, request):
        def poll(original, driver, run):
            return _cancel_around(original, driver, request, after=False, run=run)

        _provider_hook(patch, module, "_RetainedDriver", "poll", poll)

    calls, events, task = _cancelled_image(state, RENTED, while_polling)
    assert [event[1] for event in events] == ["claim", "begin", "start", "poll", "cancel", "release", "done"]
    assert ("rented", "release", False) in events
    _assert_observed_stop(calls, events)
    assert task["state"] == "cancelled"

    # An unconfirmed stop releases the lease cold and is reported as a failure.
    def unconfirmed(patch, module, request):
        while_polling(patch, module, request)

        def refuse(original, driver, run):
            module.EVENTS.append(("rented", "cancel", run["job_id"]))
            return {"id": run["job_id"], "state": "running"}

        _provider_hook(patch, module, "_RetainedDriver", "cancel", refuse)

    calls, events, _ = _cancelled_image(state, RENTED, unconfirmed)
    assert [event[1] for event in events] == ["claim", "begin", "start", "poll", "cancel", "release", "done"]
    assert ("rented", "release", False) in events
    _assert_unconfirmed_stop(calls)
