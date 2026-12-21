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

Evidence pinned here, with exact digests: the frozen consumer references
(``machine_ref`` and ``pack_digest`` for the pinned contribution), the worker
envelope SHA-256 the driver records at submit, and the receipt manifest
SHA-256 the host publishes for the fetched result. Each journey cross-checks
the admitted Runtime task, attempt and placement policy against the worker
envelope and the fetched receipt, hashes the raw fetched manifest bytes
against the published digest per call or lease, and requires the exact
result association and digest, with a mismatch control per comparison.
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

# Frozen consumer references for the documented example pack, independent
# of the mutable guide YAML: a drift in docs/packs/creating-packs.md must
# fail here instead of moving the expected pin on the same run.
FROZEN_REFS = {"burst": "example_cloud.burst@1.0.0#cdc00215f835",
               "rented": "example_cloud.rented@1.0.0#e21c79e6e26b"}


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
    # Frozen independently of the guide: the written YAML must hash to
    # these references, so a documented example drift fails instead of
    # silently moving the pin the journeys compare against.
    refs = {kind: f"example_cloud.{kind}@1.0.0#"
            + _sha256((folder / f"{kind}.yaml").read_bytes())[:12]
            for kind in ("burst", "rented")}
    assert refs == FROZEN_REFS, "documented guide YAML drifted from the frozen consumer references"
    return SimpleNamespace(pack=pack, folder=folder, driver=driver, refs=dict(FROZEN_REFS),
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
def machine_journey(tmp_path, monkeypatch, real_runtime, request):
    """Real Runtime + generic host serving vibecomfy.run on the example pack.

    Indirect ``"default"`` runs the host on its private default attempt
    base instead of the F3 ``attempt_base``.
    """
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
    attempt_base = None if getattr(request, "param", None) == "default" else tmp_path / "attempts"

    def new_host():
        return GenericPackHost(pack_roots=[packs / "vibecomfy", packs / "generation", tmp_path / "packs"],
            client=RuntimeProtocolClient(daemon.endpoint, daemon.worker_token),
            attempt_base=attempt_base,
            credential_source={"BURST_KEY": "synthetic-burst", "RENTED_KEY": "synthetic-rented"})

    host = new_host()
    host.discover()
    host.preflight()
    host.register()
    worker = threading.Thread(target=host.run, kwargs={"poll_seconds": 0.02}, daemon=True)
    worker.start()
    state = SimpleNamespace(client=client, project=project_id, tmp=tmp_path,
                            documented=documented, host=host, worker=worker, daemon=daemon,
                            new_host=new_host)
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


def _require_equal(label, expected, actual):
    if actual != expected:
        raise AssertionError(f"{label} mismatch: expected {expected!r}, got {actual!r}")


def _assert_mismatch(label, expected, actual):
    with pytest.raises(AssertionError, match="mismatch"):
        _require_equal(label, expected, actual)


def _runtime_task(state, result):
    """The admitted Runtime task record and its decoded placement policy."""
    shown_result = state.client.tasks.show(result.task_id)
    assert shown_result.ok, shown_result.to_dict()
    shown = shown_result.data
    raw_policy = shown["spec"]["spec"]["inputs"]["placement_policy"]
    policy = json.loads(raw_policy) if isinstance(raw_policy, str) else raw_policy
    return shown, policy


def _managed_result_rows(state, result):
    listed = state.client.tasks.list_managed_outputs(result.task_id)
    assert listed.ok, listed.to_dict()
    data = listed.data
    rows = data[0] if isinstance(data, list) and data and isinstance(data[0], list) else data
    if isinstance(rows, dict):
        rows = rows.get("items", [])
    return [row for row in rows if isinstance(row, dict) and row.get("role") == "result"]


def _check_machine_evidence(state, result, *, kind, job, receipt_key, module,
                            recorded_envelope_sha256=None):
    """Cross-check Runtime admission, worker envelope, fetched receipt and result.

    Every comparison is exact: the envelope document the provider saved
    must agree with the Runtime task, attempt and placement policy; the
    fetched receipt manifest must agree with that envelope; the published
    machine digest must hash the raw fetched manifest bytes for this call
    or lease; and the single result row must name the exact Runtime
    managed-output association and PNG digest.
    """
    from copy import deepcopy

    shown, policy = _runtime_task(state, result)
    _require_equal("runtime task_id", result.task_id, shown["task_id"])
    _require_equal("runtime task_id", shown["task_id"], job.task_id)
    _require_equal("runtime attempt_id", shown["attempt_id"], job.attempt_id)
    attempt = job.attempt
    assert attempt is not None, "admitted machine job must carry its attempt"
    _require_equal("admitted attempt task_id", shown["task_id"], attempt.task_id)
    _require_equal("admitted attempt attempt_id", shown["attempt_id"], attempt.attempt_id)
    _require_equal("admitted attempt project_id", shown["project_id"], attempt.project_id)

    envelope = job.worker_document()
    admission = envelope["admission"]
    _require_equal("envelope task_identity", shown["task_id"], envelope["task_identity"])
    _require_equal("envelope attempt_identity", shown["attempt_id"], envelope["attempt_identity"])
    _require_equal("envelope idempotency_key", attempt.idempotency_key, envelope["idempotency_key"])
    _require_equal("envelope placement_class", policy["kind"], admission["placement_class"])
    _require_equal("envelope engine_ref", policy["engine"], admission["engine_ref"])
    _require_equal("envelope machine_ref", FROZEN_REFS[kind], admission["machine_ref"])
    _require_equal("runtime policy machine_ref", FROZEN_REFS[kind], policy["machine_ref"])
    _require_equal("envelope pack_digest", state.documented.digest, admission["pack_digest"])
    _require_equal("runtime policy pack_digest", state.documented.digest, policy["pack_digest"])
    _require_equal("envelope lifecycle", policy["lifecycle"], admission["lifecycle"])
    _require_equal("envelope paid", policy["paid"], admission["paid"])
    _require_equal("runtime policy lifecycle", admission["lifecycle"], policy["lifecycle"])
    _require_equal("envelope provider_binding", attempt.provider_binding, admission["provider_binding"])
    _require_equal("envelope approval_sha256", attempt.approval_sha256, admission["approval_sha256"])
    _require_equal("envelope fence", attempt.fence, admission["fence"])
    _require_equal("job policy machine_ref", FROZEN_REFS[kind], job.policy["machine_ref"])
    _require_equal("job policy pack_digest", state.documented.digest, job.policy["pack_digest"])

    envelope_digest = job.worker_digest(envelope)
    if recorded_envelope_sha256 is not None:
        _require_equal("recorded envelope sha256", envelope_digest, recorded_envelope_sha256)

    receipt = module._RECEIPTS[receipt_key]
    _require_equal("receipt envelope sha256", envelope_digest, receipt["envelope_sha256"])
    _require_equal("receipt task_id", envelope["task_identity"], receipt["task_id"])
    _require_equal("receipt attempt_id", envelope["attempt_identity"], receipt["attempt_id"])
    _require_equal("receipt fence", admission["fence"], receipt["fence"])
    _require_equal("receipt idempotency_key", envelope["idempotency_key"], receipt["idempotency_key"])
    png_digest = "sha256:" + _sha256(module.RESULT_PNG)
    _require_equal("receipt output count", 1, len(receipt["outputs"]))
    receipt_output = receipt["outputs"][0]
    _require_equal("receipt output content_hash", png_digest, receipt_output["content_hash"])
    _require_equal("receipt output path", "result.png", receipt_output["path"])
    _require_equal("receipt output role", "result", receipt_output["role"])
    _require_equal("receipt output bytes", len(module.RESULT_PNG), receipt_output["bytes"])

    machine = shown["result"]["machine"]
    _require_equal("published machine id", receipt_key, machine["id"])
    _require_equal("published manifest_sha256", _sha256(receipt["manifest_bytes"]),
                   machine["manifest_sha256"])

    rows = [row for row in result.to_dict()["manifest"]["outputs"] if row.get("role") == "result"]
    _require_equal("result row count", 1, len(rows))
    row = rows[0]
    _require_equal("result digest", png_digest, row["digest"])
    _require_equal("result object_id", row["digest"], row["object_id"])
    _require_equal("result task_id", shown["task_id"], row["task_id"])
    _require_equal("result attempt_id", shown["attempt_id"], row["attempt_id"])
    _require_equal("result project_id", shown["project_id"], row["project_id"])
    _require_equal("result run_id", shown["run_id"], row["run_id"])
    _require_equal("result filename", "result.png", row["filename"])
    assert row.get("association_id"), "result row must name its managed-output association"

    managed_rows = _managed_result_rows(state, result)
    _require_equal("managed result row count", 1, len(managed_rows))
    managed = managed_rows[0]
    _require_equal("result association_id", managed["association_id"], row["association_id"])
    _require_equal("managed association task_id", row["task_id"], managed["task_id"])
    _require_equal("managed association attempt_id", row["attempt_id"], managed["attempt_id"])
    _require_equal("managed association digest", row["digest"], managed["digest"])
    _require_equal("managed association object_id", row["object_id"], managed["object_id"])

    return SimpleNamespace(shown=shown, policy=policy, envelope=deepcopy(envelope),
                           admission=admission, receipt=receipt, machine=machine,
                           row=row, managed=managed, png_digest=png_digest,
                           runtime_task_id=shown["task_id"],
                           runtime_attempt_id=shown["attempt_id"])


def _machine_mismatch_controls(evidence, *, module):
    """Each comparison above must fail on a mutated copy of its evidence."""
    envelope = evidence.envelope
    _assert_mismatch("envelope task_identity", evidence.runtime_task_id, "stale-task")
    _assert_mismatch("envelope attempt_identity", evidence.runtime_attempt_id, "stale-attempt")
    _assert_mismatch("envelope machine_ref", envelope["admission"]["machine_ref"],
                     FROZEN_REFS["rented"] if envelope["admission"]["machine_ref"] == FROZEN_REFS["burst"]
                     else FROZEN_REFS["burst"])
    _assert_mismatch("envelope pack_digest", envelope["admission"]["pack_digest"], "0" * 64)
    _assert_mismatch("receipt fence", envelope["admission"]["fence"], evidence.receipt["fence"] + 1)
    _assert_mismatch("receipt idempotency_key", envelope["idempotency_key"], "stale-key")
    _assert_mismatch("receipt output content_hash", evidence.png_digest,
                     "sha256:" + _sha256(b"not the png"))
    _assert_mismatch("published manifest_sha256", _sha256(evidence.receipt["manifest_bytes"]),
                     "0" * 64)
    _assert_mismatch("result digest", evidence.png_digest, "sha256:" + _sha256(b"not the png"))
    _assert_mismatch("result association_id", evidence.managed["association_id"], "managed-output-stale")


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
    evidence = _check_machine_evidence(state, result, kind="burst", job=job,
                                       receipt_key=call_id, module=module,
                                       recorded_envelope_sha256=envelope[0])
    _machine_mismatch_controls(evidence, module=module)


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
    # The published digest must hash the raw fetched manifest for this
    # lease, and the envelope and receipt must agree with the admitted
    # Runtime task, attempt and policy (see _check_machine_evidence).
    lease_job = module._RENTED_JOBS[machine["id"]]
    evidence = _check_machine_evidence(state, result, kind="rented", job=lease_job,
                                       receipt_key=machine["id"], module=module)
    _machine_mismatch_controls(evidence, module=module)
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
        # Exact evidence on every leg: published digest hashes the raw
        # fetched manifest for this call or lease, the envelope and
        # receipt agree with the admitted Runtime task, attempt and
        # policy, and the single result row names the exact association
        # and PNG digest (never a substring match).
        if kind == "burst":
            recorded = [e[2] for e in driver_events(driver, "burst") if e[1] == "envelope_sha256"][-1]
            evidence = _check_machine_evidence(state, result, kind=kind,
                                               job=module._JOBS[machine["id"]],
                                               receipt_key=machine["id"], module=module,
                                               recorded_envelope_sha256=recorded)
        else:
            evidence = _check_machine_evidence(state, result, kind=kind,
                                               job=module._RENTED_JOBS[machine["id"]],
                                               receipt_key=machine["id"], module=module)
        _machine_mismatch_controls(evidence, module=module)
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


class _HostLost(Exception):
    """The original host stops here; it never acknowledges its own step."""


def _journal_rows(state):
    """The host journal's reserved publication and process evidence, read only."""
    import sqlite3
    from contextlib import closing

    path = state.tmp / "machine" / "machine-attempts" / "attempts.sqlite3"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        return [dict(row) for row in db.execute(
            "SELECT * FROM attempts LEFT JOIN publication_evidence USING (identity)")]


@pytest.mark.timeout(900)
@pytest.mark.parametrize("machine_journey", ["attempt_base", "default"], indirect=True)
@pytest.mark.parametrize("lost", ["before_id", "after_id", "after_install"])
def test_fresh_hosts_recover_the_original_per_call_attempt(machine_journey, lost):
    """R1.2: two fresh hosts retry one crashed attempt in their own spools.

    The original host stops after submission (before or after the durable
    call ID) or after installing its output and before acknowledging the
    publication. Two new GenericPackHost instances then race the same
    Runtime claim through the ordinary allocation path. The provider sees
    one submission, the Runtime one settlement with the reserved process
    evidence, and the journal at most one installed publication.
    """
    from concurrent.futures import ThreadPoolExecutor

    from astrid.core.execution import machine_attempts
    from astrid.core.foundation.hash import canonical_json_digest

    state = machine_journey
    module = _warm_driver(state, BURST)
    journal = machine_attempts.SQLiteMachineAttemptJournal
    hook = "commit_publication" if lost == "after_install" else "commit_call_id"
    commit, reserve, install = getattr(journal, hook), journal.reserve_publication, machine_attempts._install
    crashed, release, armed = threading.Event(), threading.Event(), threading.Lock()
    claims, reserved, installs, fetched, settlements = [], [], [], [], []

    def interrupt(self, *args):
        if not armed.acquire(blocking=False):
            return commit(self, *args)
        if lost == "after_id":
            commit(self, *args)
        crashed.set()
        release.wait(timeout=600)
        raise _HostLost("the original host is gone")

    def reserve_publication(self, *args, **kwargs):
        won = reserve(self, *args, **kwargs)
        reserved.append(won)
        return won

    def record_install(staging, destination):
        installs.append(destination)
        return install(staging, destination)

    def fetch(original, driver, call_id, destination):
        result = original(driver, call_id, destination)
        fetched.append(1001 + len(fetched))  # each fetch is a distinct remote process
        return {**result, "process_id": fetched[-1]}

    def capture(execute):
        def run(claim, **kwargs):
            claims.append(claim)
            return execute(claim, **kwargs)
        return run

    def recorded(name, operation):
        def call(*args, **kwargs):
            try:
                result = operation(*args, **kwargs)
            except Exception:
                settlements.append((name, False))
                raise
            settlements.append((name, True))
            return result
        return call

    mark = len(module.EVENTS)
    hosts = []
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(journal, hook, interrupt)
        patch.setattr(journal, "reserve_publication", reserve_publication)
        patch.setattr(machine_attempts, "_install", record_install)
        _provider_hook(patch, module, "_PerCallDriver", "fetch", fetch)
        patch.setattr(state.host, "_execute_claimed_task", capture(state.host._execute_claimed_task))
        try:
            started = _image(state, BURST, wait=False)
            assert crashed.wait(timeout=120), "the original host never reached the interruption"
            assert len(claims) == 1
            original_roots = {path.resolve() for path in installs}
            for _ in range(2):
                host = state.new_host()
                hosts.append(host)
                host.discover()
                host.preflight()
                # A restarted host resumes the durable claim, with its epoch.
                host.client._attempt_runtime_epochs.update(state.host.client._attempt_runtime_epochs)
                for name in ("settle", "fail", "cancel"):
                    patch.setattr(host.client, name, recorded(name, getattr(host.client, name)))
            barrier = threading.Barrier(2)

            def retry(host):
                barrier.wait(timeout=30)
                try:
                    return host._execute_claimed_task(claims[0])
                except Exception as error:  # noqa: BLE001 - a refused loser is evidence, not a failure
                    return error

            with ThreadPoolExecutor(max_workers=2) as pool:
                outcomes = list(pool.map(retry, hosts))
            shown = state.client.tasks.show(started.kernel_task_id)
            assert shown.ok, shown.to_dict()
            task = shown.data
        finally:
            release.set()
            if not claims or state.client.tasks.show(started.kernel_task_id).data["state"] not in {
                    "succeeded", "completed", "failed", "cancelled"}:
                # A refused retry keeps replaying until the Runtime settles; end it.
                state.client.tasks.cancel(started.kernel_task_id)
            for host in hosts:
                host.shutdown()

    assert task["state"] in {"succeeded", "completed"}, (task["state"], outcomes, settlements)
    assert [name for name, accepted in settlements if accepted] == ["settle"], (settlements, outcomes)
    events = module.EVENTS[mark:]
    assert [event[1] for event in events if event[1] == "submit"] == ["submit"]
    assert any(event[1] == "recover" for event in events) == (lost == "before_id")

    rows = [row for row in _journal_rows(state) if row["call_id"] == task["result"]["machine"]["id"]]
    assert len(rows) == 1 and rows[0]["receipt"] is not None
    row = rows[0]
    # The Runtime publishes the reserved process evidence, never a later fetch.
    assert task["result"]["machine"]["process_id"] == row["process_id"]
    if lost == "after_install":
        assert fetched == [1001] and row["process_id"] == 1001 and len(original_roots) == 1
    else:
        assert row["process_id"] in fetched and original_roots == set()
    # One reservation; one install at the reserved destination. Other
    # installs are verified copies into a retry's own spool.
    assert reserved.count(True) == 1
    assert [path for path in installs if canonical_json_digest(str(path)) == row["destination"]] == [
        next(path for path in installs if canonical_json_digest(str(path)) == row["destination"])]
    result = SimpleNamespace(task_id=started.kernel_task_id)
    managed = _managed_result_rows(state, result)
    assert len(managed) == 1 and managed[0]["digest"] == "sha256:" + _sha256(module.RESULT_PNG)


def _replaced_owner(task, field):
    """The same Runtime task read under a replacement attempt, fence or epoch, still running."""
    import dataclasses
    from collections.abc import Mapping

    def changed(value):
        return f"replacement-{value}" if field == "attempt_id" else int(value) + 1

    if isinstance(task, Mapping):
        if isinstance(task.get("task"), Mapping):
            return {**task, "task": _replaced_owner(task["task"], field)}
        assert task.get("state", task.get("status")) == "running", task
        key = "lease_fence" if field == "fence" and "fence" not in task else field
        return {**task, key: changed(task[key])}
    assert getattr(task, "state", getattr(task, "status", None)) == "running", task
    # The Runtime task read carries the lease fence as lease_fence.
    key = "lease_fence" if field == "fence" and not hasattr(task, "fence") else field
    return dataclasses.replace(task, **{key: changed(getattr(task, key))})


def _stale_owner_image(state, placement, field, *, install):
    """Run one placement whose Runtime owner is replaced while the task still reads running.

    ``install(patch, module, replace)`` patches the driver; calling ``replace()``
    from a provider call makes every later task read by the host's execution
    thread show the replacement owner. The lease pump's own reads still show
    the original owner, so only the machine callback can observe the change
    before the heartbeat's next poll. Returns the host's terminal Runtime
    calls, the provider events, the attempt spool and the live Runtime task.
    """
    module = driver_module(state.documented.driver)
    mark = len(module.EVENTS)
    calls, replaced = [], threading.Event()
    read = state.host.client.task

    def task(task_id, *args, **kwargs):
        current = read(task_id, *args, **kwargs)
        if replaced.is_set() and not threading.current_thread().name.startswith("astrid-heartbeat"):
            return _replaced_owner(current, field)
        return current

    with pytest.MonkeyPatch.context() as patch:
        _settlement_recorder(state, patch, calls)
        patch.setattr(state.host.client, "task", task)
        install(patch, module, replaced.set)
        started = _image(state, placement, wait=False)
        assert started.kernel_task_id, started.to_dict()
        deadline, receipt, spool = time.monotonic() + 120, None, None
        while receipt is None:
            # A stale attempt keeps its spool and receipt; a published one is settled.
            for path in (state.tmp / "attempts").glob(f"{started.kernel_task_id}-*/result.json"):
                try:
                    receipt, spool = json.loads(path.read_text()), path.parent
                except (OSError, ValueError):
                    continue
            if receipt is None and state.client.tasks.show(started.kernel_task_id).data["state"] in {
                    "succeeded", "completed", "failed", "cancelled"}:
                break
            assert receipt is not None or time.monotonic() < deadline, "the stale attempt never wrote its receipt"
            time.sleep(0.05)
    shown = state.client.tasks.show(started.kernel_task_id)
    assert shown.ok, shown.to_dict()
    live = shown.data
    # The stale host published nothing; the task's real owner is untouched.
    # Then release the test's task so the serving host stays idle.
    if live["state"] not in {"succeeded", "completed", "failed", "cancelled"}:
        assert state.client.tasks.cancel(started.kernel_task_id).ok
    return calls, module.EVENTS[mark:], spool, live, receipt or {}


@pytest.mark.timeout(600)
@pytest.mark.parametrize("field", ["attempt_id", "fence", "runtime_epoch"])
@pytest.mark.parametrize("window", ["per_call_submission", "per_call_installation", "retained_installation"])
def test_replaced_runtime_owner_fences_the_machine_attempt_before_the_heartbeat(machine_journey, window, field):
    """R1.4: a replacement attempt, fence or epoch with status still running stops stale machine work.

    The machine's synchronous cancellation callback reads the Runtime owner
    before submission and before installation. On a replaced owner the stale
    attempt neither submits nor installs, never stops the remote job on the
    replacement's behalf and sends Runtime no cancel, failure or settlement.
    """
    state = machine_journey
    placement = RENTED if window == "retained_installation" else BURST
    _warm_driver(state, placement)
    cls, method = {"per_call_submission": ("_Owner", "get"),
                   "per_call_installation": ("_PerCallDriver", "fetch"),
                   "retained_installation": ("_RetainedDriver", "fetch")}[window]

    def install(patch, module, replace):
        def hook(original, owner, *args, **kwargs):
            result = original(owner, *args, **kwargs)
            replace()
            return result

        _provider_hook(patch, module, cls, method, hook)

    calls, events, spool, live, receipt = _stale_owner_image(state, placement, field, install=install)
    assert calls == []
    assert live["state"] == "running"
    ops = [event[1] for event in events]
    assert "cancel" not in ops
    assert spool is not None and not (spool / "outputs" / "result.png").exists()
    assert receipt.get("status") != "succeeded", receipt
    if window == "per_call_submission":
        assert "submit" not in ops, ops
    elif window == "per_call_installation":
        assert ops == ["submit", "envelope_sha256", "poll", "fetch"]
    else:
        assert ops[:5] == ["claim", "begin", "start", "poll", "fetch"], ops
        assert ("rented", "release", False) in events, events
