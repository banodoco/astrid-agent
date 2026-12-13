"""Plan 32 F3: a non-RunPod v3 machine provider through the real facade and host.

The provider is the documented ``example_cloud`` pack from
``docs/packs/creating-packs.md``, replayed byte for byte as the fixture.
Only the provider's own calls are in-memory (its driver records events and
returns a fixed PNG); the facade, placement admission, Runtime daemon,
generic host, machine journal and output harvest are all real.

Evidence pinned here, with exact digests: the admitted request policy
(``machine_ref`` and ``pack_digest`` for the pinned contribution), the worker
envelope SHA-256 the driver records at submit, and the receipt manifest
SHA-256 the host publishes for the fetched result.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
import threading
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


def _image(state, placement):
    return GenerationFacade().image(entry="cpu-image", placement=placement,
        client=state.client, project=state.project,
        extra_pack_roots=(str(state.tmp / "packs"),), wait=True)


def _refused_image(state, placement):
    """Run a journey the provider or host refuses; return its failure text, raised or returned."""
    try:
        result = _image(state, placement)
    except Exception as error:  # noqa: BLE001 - the refusal is the subject, not an error
        return str(error)
    assert not result.ok, result.to_dict()
    return str(result.to_dict())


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
def test_retained_provider_runs_through_facade_and_host(machine_journey, monkeypatch):
    state = machine_journey
    driver = state.documented.driver
    # An explicit selector that names no existing machine is refused by the
    # provider's validator at placement admission: no binding, lease or acquisition.
    with pytest.raises(Exception, match="no existing machine 'missing-machine'"):
        _image(state, {"kind": "rented", "machine": "missing-machine", "policy": {"idle_timeout_s": 60}})
    assert driver_events(driver, "rented") == []

    placement = {"kind": "rented", "machine": "existing-machine", "policy": {"idle_timeout_s": 60}}
    result = _image(state, placement)
    assert result.ok, result.to_dict()
    module = driver_module(driver)
    assert module is not None
    delivered = deliver_generation(result, client=state.client, out=state.tmp / "out",
                                   project=state.project)
    assert Path(delivered["image_paths"][0]).read_bytes() == module.RESULT_PNG

    # The requested machine is claimed under its own new lease, never acquired.
    events = driver_events(driver, "rented")
    assert [e[1] for e in events] == ["binding", "claim", "begin", "start", "poll", "fetch", "release", "done"]
    assert ("rented", "release", True) in events
    machine = _task_machine(state, result)
    assert machine["placement"] == "rented"
    assert machine["machine"] == "example_cloud.rented"
    assert re.fullmatch(r"[0-9a-f]{64}", machine["manifest_sha256"])
    assert machine["id"] == "example-cloud-lease-1"
    assert machine["machine_id"] == "existing-machine"
    assert module._LEASES[machine["id"]]["machine"] == "existing-machine"
    assert ("rented", "claim", machine["id"]) in events
    assert ("rented", "begin", machine["id"]) in events

    # The provider's own claim refuses an unknown selector even when its
    # validator let it through: no lease and no acquisition.
    monkeypatch.setattr(module, "_validate_policy", lambda policy: None)
    assert "no existing machine 'missing-machine'" in _refused_image(
        state, {"kind": "rented", "machine": "missing-machine", "policy": {"idle_timeout_s": 60}})
    assert driver_events(driver, "rented") == events

    # The host checks the selected destination itself: a provider that leases
    # another machine has that lease released, and no job starts on it.
    monkeypatch.setattr(module, "_selected_machine", lambda policy: "existing")
    assert "differs from the selected machine 'existing-machine'" in _refused_image(state, placement)
    tail = driver_events(driver, "rented")[len(events):]
    tail_ops = [event[1] for event in tail]
    assert tail_ops[0] == "claim" and {"release", "done"} <= set(tail_ops)
    assert not {"acquire", "start", "poll", "fetch"} & set(tail_ops)
    assert ("rented", "release", False) in tail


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
    # The retained leg ran on the requested machine under its own lease. Only
    # a job without a selector acquires a machine.
    assert module._LEASES["example-cloud-lease-1"]["machine"] == "existing-machine"
    assert not [event for event in driver_events(driver, "rented") if event[1] == "acquire"]
    acquired = _image(state, {"kind": "rented", "policy": {"idle_timeout_s": 60}})
    assert acquired.ok, acquired.to_dict()
    fresh = _task_machine(state, acquired)
    assert (fresh["id"], fresh["machine_id"]) == ("example-cloud-lease-2", "example-cloud-machine-2")
    tail_ops = [event[1] for event in driver_events(driver, "rented")[len(ops):]]
    assert tail_ops == ["acquire", "claim", "begin", "start", "poll", "fetch", "release", "done"]
