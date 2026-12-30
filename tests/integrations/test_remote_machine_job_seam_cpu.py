"""Join the controller's shipped machine job to the real pod-side local runner."""
from __future__ import annotations

import contextlib
import hashlib
import json
import shlex
import threading
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.machine_run import MachineAttempt, MachineJob
from astrid.core.generation import entries
from astrid.core.generation.backends.vibecomfy import VibeComfyBackend
from astrid.core.generation.job_inputs import write_archive
from astrid.core.generation.local_job import JobInputError, run_job
from astrid.core.model_catalog.registry import ModelRegistry
from astrid.packs.runpod import machine
from astrid.sdk.generation import _prepare_catalog_target_workflow
from tests.helpers.generation_defaults import default_entries
from tests.integrations.test_runpod_slot_path_cpu import SlotPod, _slot_classes
from tests.core.generation.test_engine_custody import session  # noqa: F401
from tests.integrations._pinned_source import pinned_comfy_source, pinned_managed_install  # noqa: F401

pytestmark = pytest.mark.integration


class FileTransport:
    """A pod filesystem under tmp_path; uploads retain their exact controller bytes."""
    def __init__(self):
        self.uploads = {}

    def _exec_ok(self, state, command, label):
        argv = shlex.split(command)
        assert argv[:2] == ['mkdir', '-p']
        for name in argv[2:]:
            Path(name).mkdir(parents=True, exist_ok=True)

    def _put_checked(self, state, source, destination):
        data = Path(source).read_bytes()
        target = Path(destination)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self.uploads[destination] = data


class LeaseOwner:
    def __init__(self):
        self.lock = threading.RLock()
        self.record = {'lease': {}}

    def preparation_claim(self, lease):
        return self.record

    def _save(self, record, lease):
        self.record['lease'] = lease


@contextlib.contextmanager
def _owned_cpu_engine(provider, installed, monkeypatch, *, extra_files=()):
    """Use the same pinned native install and owned HTTP peer as the matrix."""
    from tests.integrations._pinned_source import owned_cpu_peer, read_peer_events

    with owned_cpu_peer(provider, installed, monkeypatch, record_producer_digests=True,
                        extra_files=extra_files) as records:
        try:
            yield records
        finally:
            read_peer_events(provider, records)


def _declared_loader_files(entry):
    """The loader names this entry's workflow picks, as the matrix's trust cell declares them.

    The pinned CPU install's recipe carries one model, so the stand-in pod is told the loader
    names this job's workflow uses; the job's own align is 'trust' (unverified declarations).
    """
    from vibecomfy.model_assets import _referenced_model_values

    return [f"{reference['subdir']}/{reference['value']}"
            for reference in _referenced_model_values(entries._load_entry_workflow(entry))]


def _export_progress(command, monkeypatch):
    """Apply the controller launch's own ASTRID_PROGRESS_PATH export, as the pod shell would."""
    line = next(line for line in command.splitlines() if "ASTRID_PROGRESS_PATH=" in line)
    export, assignment = shlex.split(line)
    key, path = assignment.split("=", 1)
    assert export == "export"
    monkeypatch.setenv(key, path)
    return Path(path)


def _observe_engine(name, monkeypatch):
    """Count the selected engine's execute calls with the job identity the runner attached."""
    engine = entries.engine_table()[name]
    seen = []
    real = engine.execute
    monkeypatch.setattr(engine, "execute", lambda job: seen.append(
        (job["engine"], job["entry"], job["task_identity"], job["attempt_identity"])) or real(job))
    return seen


@pytest.mark.parametrize("admitted", [False, True], ids=["legacy", "admitted"])
def test_controller_shipped_default_job_runs_on_the_real_local_path(
        tmp_path, monkeypatch, pinned_managed_install, admitted):  # noqa: F811
    """Real shared preparation -> machine.start's uploads -> unmodified run_job.

    Claim/source-bootstrap/Runtime journeys have their own provider tests. This
    seam doubles transport and lease persistence, and the engine's HTTP peer. A
    document that names no engine ('legacy') is refused before any execution.
    """
    from vibecomfy.workflow_bundle import emit_bundle

    slot, mode = ('image', 't2i'), 't2i'
    identifier = default_entries()[slot][0]
    registry = ModelRegistry.load_default()
    candidate = registry.get(identifier)
    values = {'prompt': 'A red cube on a white tabletop.'}
    workflow, plan, _, assets = _prepare_catalog_target_workflow(
        registry=registry, candidate=candidate, mode=mode, modality='image', inputs=values,
        target_client=None, backend=VibeComfyBackend(), defer_target=True)
    assert not assets
    folder = tmp_path / 'controller'
    folder.mkdir()
    emit_bundle(workflow, folder / 'workflow.py', {'operation': 'authored'})
    described = entries.find_entry(candidate.modes[mode].backends['local'].template)
    public, public_values = entries.resolve_entry_inputs(identifier, values, mode=mode)
    assert 'seed' in {port['name'] for port in public['inputs']}
    public_values['seed'] = plan['bindings']['seed']
    archive = write_archive(folder / 'entry-inputs.zip', public_values, public['inputs'])
    transport, owner = FileTransport(), LeaseOwner()
    started = []
    def job_start(command, *, job_id):
        started.append(command)
        return {'id': job_id, 'dir': str(tmp_path / 'pod-agent' / job_id)}
    adapter = SimpleNamespace(placement=transport, lease_owner=owner)
    state = SimpleNamespace(note=lambda *args, **kwargs: None)
    # cause 9e5a1963a; ruling: machines 11:35 Sat
    lease = machine.MachineLease(SimpleNamespace(claim=owner.record),
        SimpleNamespace(ops=SimpleNamespace(job_start=job_start)), state, {}, False)
    monkeypatch.setattr(machine, 'RUNS_ROOT', str(tmp_path / 'pod' / 'runs'))
    job = MachineJob(entry=identifier, mode=mode, policy={},
        inputs={'python': str(folder / 'workflow.py'), 'companion': str(folder / 'workflow.vibe.json'),
                'source': str(entries.bundle_path(described)), 'workflow_inputs': json.dumps(plan['bindings']),
                'entry_inputs': str(archive)},
        invocation_id='task:attempt', task_id='task', attempt_id='attempt',
        scratch=folder, progress_path=folder / 'progress.json', align='trust')
    if admitted:
        job = replace(job, policy={"kind": "runpod", "engine": "comfyui"},
                      requirements=entries.requirements(described, public_values),
                      input_identity={key: hashlib.sha256(Path(path).read_bytes()).hexdigest()
                                      for key, path in job.inputs.items() if key in job.files},
                      attempt=MachineAttempt("account", "project", "runpod-binding", "task", "attempt",
                                             "a" * 64, 3))
    remote = machine.RunPodMachine(adapter).start(lease, job)
    job_path = Path(remote.remote_root) / 'job.json'
    # Read the uploaded bytes without reconstructing or rewriting their file paths.
    assert job_path.read_bytes() == transport.uploads[str(job_path)]
    shipped = json.loads(job_path.read_bytes())
    assert shipped['inputs']['seed'] == shipped['bindings']['seed'] == plan['bindings']['seed']
    assert shipped['align'] == 'trust' and shipped['mode'] == mode
    assert set(shipped['execution']) >= {'python', 'companion', 'source'}
    assert 'workflow_inputs' not in shipped['execution']
    assert '--job ' + str(job_path) in started[0]
    assert owner.record['lease']['job']['state'] == 'running'

    # Use the independent controller command, never a digest recomputed from job.json.
    export, assignment = shlex.split(started[0].splitlines()[0])
    key, digest = assignment.split("=", 1)
    assert export == "export" and key == MachineJob.WORKER_DIGEST_ENV
    monkeypatch.setenv(key, digest)
    if admitted:
        admission = shipped["admission"]
        assert admission["placement_class"] == "runpod"
        assert admission["engine_ref"] == "comfyui"
        assert admission["input_identity"] == job.input_identity
        assert admission["requirements"] == job.requirements
        assert admission["fence"] == job.attempt.fence
        assert shipped["idempotency_key"] == job.attempt.idempotency_key
        member = Path(shipped["execution"]["python"])
        member.write_bytes(b"changed")
        with pytest.raises(JobInputError, match="input differs"):
            run_job(identifier, job_path, Path(remote.remote_root) / 'out', mode=mode)
        member.write_bytes(transport.uploads[str(member)])
    else:
        assert "admission" not in shipped and shipped["idempotency_key"] == "remote:task:attempt"
    job_path.write_text(json.dumps({**shipped, "attempt_identity": "another"}))
    with pytest.raises(JobInputError, match="admitted request"):
        run_job(identifier, job_path, Path(remote.remote_root) / 'out', mode=mode)
    job_path.write_bytes(transport.uploads[str(job_path)])
    out = Path(remote.remote_root) / 'out'
    # The selected engine is observed for both parameters; [legacy] must show it is never reached.
    executed = _observe_engine("comfyui", monkeypatch)
    if not admitted:
        # A controller-bound worker job must name its engine: this authentic shipped document is
        # refused before any execution, never defaulted to ComfyUI (local_job._selected_engine).
        # The refusal and this return end the case for [legacy]: the producer/download digests,
        # execution, progress, output and seed assertions below run only for [admitted], not both.
        with pytest.raises(JobInputError, match="no admitted generation.engine"):
            run_job(identifier, job_path, out, mode=mode)
        assert executed == [], "the refused document reached an engine execute"
        assert not any(out.iterdir()), "the refused document produced output"
        return

    provider = SlotPod(tmp_path / 'claim.json', tmp_path / 'attempts', _slot_classes(slot))
    progress = _export_progress(started[0], monkeypatch)
    # The fetch runs in this process (run_job -> engine.execute -> local_server
    # retrieval), so this client-side patch fires; only the peer is a subprocess,
    # which is why its digests arrive through the records file instead.
    from astrid.core.generation.backends.comfy_target import ComfyTargetClient
    original_download = ComfyTargetClient.download_output
    fetched = []

    def observe_download(self, descriptor, destination, **kwargs):
        result = original_download(self, descriptor, destination, **kwargs)
        fetched.append((descriptor['filename'], hashlib.sha256(Path(result).read_bytes()).hexdigest()))
        return result

    monkeypatch.setattr(ComfyTargetClient, 'download_output', observe_download)
    with _owned_cpu_engine(provider, pinned_managed_install, monkeypatch,
                           extra_files=_declared_loader_files(described)) as records:
        manifest = run_job(identifier, job_path, Path(remote.remote_root) / 'out', mode=mode)
        producer_path = records / 'producer-digests'
        assert producer_path.is_file(), 'peer recorded no producer digests'
        producer = [json.loads(line) for line in producer_path.read_text().splitlines()]
    assert fetched, ('client-side download_output never fired in this process; '
                     'first-fetch comparison would be vacuous')
    assert producer, 'peer recorded no producer digests'
    producer_by_name = {row['name']: row['sha256'] for row in producer}
    assert fetched[0][0] in producer_by_name, 'first fetched output was not produced by the peer'
    assert fetched[0][1] == producer_by_name[fetched[0][0]]
    # Plan 12 E1: the shipped job ran through ComfyUI's own execute, once, under its attached identity.
    assert executed == [("comfyui", identifier, "task", "attempt")]
    assert json.loads(progress.read_text())["phase"]
    result_file = Path(remote.remote_root) / 'out' / manifest['managed_generation_result_path']
    assert len(hashlib.sha256(result_file.read_bytes()).hexdigest()) == 64
    assert (Path(remote.remote_root) / 'out' / manifest['managed_generation_result_path']).is_file()
    assert provider.comfy.prompts and not provider.comfy.rejections
    assert provider.comfy.views, 'the real runner never retrieved an engine output'
    seeds = [node['inputs']['noise_seed'] for node in provider.comfy.prompts[-1]['prompt'].values()
             if node['class_type'] == 'RandomNoise']
    assert seeds == [shipped['bindings']['seed']]


def test_job_naming_two_disagreeing_engines_is_refused_before_execution(tmp_path, monkeypatch):
    """A document whose own engine fields disagree is refused by name, before any execution.

    The transport exports the digest of the document it ships (runpod ``machine.py``), so a
    document naming two engines reaches the runner intact rather than being refused as tampered.
    """
    document = {
        "schema": "astrid.machine-job.v1", "entry": "workflow", "mode": None, "align": "trust",
        "task_identity": "task", "attempt_identity": "attempt", "code_approvals": [],
        "inputs": {"python": str(tmp_path / 'workflow.py')}, "bindings": {},
        "execution": {"python": str(tmp_path / 'workflow.py')},
        "admission": {"placement_class": "runpod", "engine_ref": "comfyui", "file_sha256": {}},
        "engine": "wan2gp",
    }
    job_path = tmp_path / 'job.json'
    job_path.write_text(json.dumps(document))
    monkeypatch.setenv(MachineJob.WORKER_DIGEST_ENV, MachineJob.worker_digest(document))
    with pytest.raises(JobInputError, match="job engine choices disagree: comfyui, wan2gp"):
        run_job("workflow", job_path, tmp_path / 'out')


def _engineless_job(tmp_path):
    """A standalone v1 workflow job naming no engine in any of the runner's three sources.

    A shipped ``execution`` keeps the entry description (the third source) out of the runner's
    choice, and the document carries neither ``admission.engine_ref`` nor ``engine``.
    """
    workflow = tmp_path / 'workflow.py'
    workflow.write_text("# engine-less workflow: no engine is named anywhere\n")
    document = {
        "schema": "astrid.machine-job.v1", "entry": "workflow", "mode": None, "align": "trust",
        "task_identity": "task", "attempt_identity": "attempt", "code_approvals": [],
        "inputs": {"python": str(workflow)}, "bindings": {},
        "execution": {"python": str(workflow)},
    }
    assert "admission" not in document and "engine" not in document
    job_path = tmp_path / 'job.json'
    job_path.write_text(json.dumps(document))
    return document, job_path


def _observe_every_engine(monkeypatch):
    """Count every contributed engine's execute calls; each still runs its own real execute.

    ComfyUI's real execute then dispatches to its run; that run alone is stood in, so no engine
    install is needed and a job that wrongly reaches an engine completes instead of failing there.
    """
    monkeypatch.setattr("astrid.packs.vibecomfy.local_job.run_dispatched_job",
                        lambda job: {"outputs": []})
    seen = []
    for name, engine in entries.engine_table().items():
        real = engine.execute
        monkeypatch.setattr(engine, "execute", lambda job, name=name, real=real: seen.append(
            (name, job["engine"], job["entry"])) or real(job))
    return seen


def test_engineless_standalone_job_defaults_to_comfyui_and_executes_once(tmp_path, monkeypatch):
    """An engine-less standalone v1 local job (``trusted=False``) still runs, on ComfyUI.

    Nothing binds this document to a worker, so the explicit ``comfyui`` compatibility default
    stands (``astrid/sdk/generation.py:2460``): ComfyUI's own execute runs exactly once, under
    the default's name, and no other engine executes.
    """
    _, job_path = _engineless_job(tmp_path)
    monkeypatch.delenv(MachineJob.WORKER_DIGEST_ENV, raising=False)
    executed = _observe_every_engine(monkeypatch)
    assert run_job("workflow", job_path, tmp_path / 'out') == {"outputs": []}
    assert executed == [("comfyui", "comfyui", "workflow")], "the default must reach ComfyUI once"


def test_engineless_controller_bound_job_is_refused_before_any_execution(tmp_path, monkeypatch):
    """The same engine-less document, bound by the controller, fails closed (``trusted=True``).

    The transport exports the digest of the document it ships (runpod ``machine.py``); a bound
    worker job that names no engine is refused before any engine executes or writes output. Only
    the binding differs from the standalone case above.
    """
    document, job_path = _engineless_job(tmp_path)
    monkeypatch.setenv(MachineJob.WORKER_DIGEST_ENV, MachineJob.worker_digest(document))
    executed = _observe_every_engine(monkeypatch)
    out = tmp_path / 'out'
    out.mkdir()
    with pytest.raises(JobInputError, match="no admitted generation.engine"):
        run_job("workflow", job_path, out)
    assert executed == [], "the refused worker job reached an engine execute"
    assert not any(out.iterdir()), "the refused worker job produced output"


STUB_PACKS = Path(__file__).resolve().parents[1] / "fixtures" / "engines"


def test_controller_shipped_stub_engine_job_runs_on_the_real_local_path(tmp_path, monkeypatch):
    """Plan 12 E1: a second engine with no ComfyUI imports takes the same shipped path unedited.

    machine.start's real uploads and launch command -> unmodified run_job -> the stub's execute.
    """
    import sys

    from astrid.core.pack.discovery import ASTRID_PACKS_PATH_ENV

    monkeypatch.setenv(ASTRID_PACKS_PATH_ENV, str(STUB_PACKS))
    entries.engine_table.cache_clear()
    try:
        stub = entries.engine_table()["stub"]
        calls = sys.modules[type(stub).__module__].CALLS
        calls.clear()
        comfy = _observe_engine("comfyui", monkeypatch)
        folder = tmp_path / 'controller'
        folder.mkdir()
        (folder / 'workflow.py').write_text("# stub engine job; no ComfyUI graph\n")
        transport, owner = FileTransport(), LeaseOwner()
        started = []

        def job_start(command, *, job_id):
            started.append(command)
            return {'id': job_id, 'dir': str(tmp_path / 'pod-agent' / job_id)}
        adapter = SimpleNamespace(placement=transport, lease_owner=owner)
        state = SimpleNamespace(note=lambda *args, **kwargs: None)
        lease = machine.MachineLease(SimpleNamespace(claim=owner.record),
            SimpleNamespace(ops=SimpleNamespace(job_start=job_start)), state, {}, False)
        monkeypatch.setattr(machine, 'RUNS_ROOT', str(tmp_path / 'pod' / 'runs'))
        inputs = {'python': str(folder / 'workflow.py'), 'workflow_inputs': json.dumps({'prompt': 'p'})}
        job = MachineJob(entry=None, mode=None, policy={"kind": "runpod", "engine": "stub"}, inputs=inputs,
            invocation_id='task:attempt', task_id='task', attempt_id='attempt',
            scratch=folder, progress_path=folder / 'progress.json', align='trust',
            requirements=stub.requirements(None, None),
            input_identity={'python': hashlib.sha256((folder / 'workflow.py').read_bytes()).hexdigest()},
            attempt=MachineAttempt("account", "project", "runpod-binding", "task", "attempt", "a" * 64, 3))
        remote = machine.RunPodMachine(adapter).start(lease, job)
        job_path = Path(remote.remote_root) / 'job.json'
        assert job_path.read_bytes() == transport.uploads[str(job_path)]
        shipped = json.loads(job_path.read_bytes())
        assert shipped["admission"]["engine_ref"] == "stub"
        export, assignment = shlex.split(started[0].splitlines()[0])
        key, digest = assignment.split("=", 1)
        assert export == "export" and key == MachineJob.WORKER_DIGEST_ENV
        monkeypatch.setenv(key, digest)
        progress = _export_progress(started[0], monkeypatch)

        out = Path(remote.remote_root) / 'out'
        result = run_job("workflow", job_path, out)
        assert calls == [{"entry": "workflow", "task": "task", "attempt": "attempt"}]
        assert comfy == []  # the common runner never chose ComfyUI for the stub's job
        assert json.loads(progress.read_text())["phase"] == "prepare"
        assert result["sha256"] == hashlib.sha256((out / "stub.json").read_bytes()).hexdigest()

        # The admitted engine binds the worker: a job naming another engine is refused before execution.
        job_path.write_text(json.dumps({**shipped, "engine": "comfyui"}))
        with pytest.raises(JobInputError, match="admitted request"):
            run_job("workflow", job_path, out)
        assert len(calls) == 1
    finally:
        entries.engine_table.cache_clear()
