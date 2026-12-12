"""Plan 32 T4i: ``generate <entry> --placement local --job`` runs a named entry through the facade's contract.

(a) entry binds and defaults, (b) a contribution's build and after_outputs once each (its proof,
``test_job_runs_h3_build_and_after_outputs_once_each``, needs T6b-3's hooks and lands with that merge), (c) readiness
and target_schema on the machine that runs the job.
"""
from __future__ import annotations

import json

import pytest

from astrid.core.generation import cli, entries

RUN = "astrid.packs.vibecomfy.actions.run.run._run_and_settle"


def _job(tmp_path, entry, inputs, *, align="trust"):
    path = tmp_path / "job.json"
    path.write_text(json.dumps({"schema": "astrid.machine-job.v1", "entry": entry, "mode": None, "align": align,
                                "task_identity": "task-t4i", "attempt_identity": "attempt-t4i", "inputs": inputs}))
    return path


def _run_cli(tmp_path, entry, inputs, **kwargs):
    return cli._main([entry, "--placement", "local", "--job", str(_job(tmp_path, entry, inputs, **kwargs)),
                      "--out", str(tmp_path / "out"), "--json"])


@pytest.fixture
def user_entry(tmp_path, monkeypatch):
    """A user entry whose public name ``label`` is bound to the workflow input ``prefix``, with a default."""
    from vibecomfy.workflow_bundle import emit_bundle
    from vibecomfy.workflow import VibeOutput, VibeWorkflow, WorkflowSource
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(tmp_path / "entries"))
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    folder = tmp_path / "entries" / "bound-image"
    folder.mkdir(parents=True)
    workflow = VibeWorkflow("bound-image", WorkflowSource("bound-image"))
    workflow.add_node("SaveImage", _id="1", uid="sink", filename_prefix="x")
    workflow.register_input("prefix", "1", "filename_prefix", "x", type="STRING")
    workflow.outputs = [VibeOutput("1", "SaveImage", name="image", artifact_kind="image", mime_type="image/png")]
    (folder / "source.json").write_text(json.dumps({"nodes": [
        {"id": 1, "type": "SaveImage", "inputs": [], "widgets_values": ["x"]}], "links": []}))
    emit_bundle(workflow, folder / "workflow.py", {"operation": "authored"})
    (folder / "entry.json").write_text(json.dumps({
        "id": "bound-image", "kind": "image", "modes": ["t2i"], "bundle": "workflow.py", "needs": [],
        "binds": {"label": "prefix"}, "defaults": {"label": "from-default"}}))
    return "bound-image"


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    """Stand in for the owned engine preparation a local job runs first (47e77a513); record its custody."""
    import contextlib
    from types import SimpleNamespace
    from astrid.core.generation import managed_preparation
    events = []

    class Preparation:
        root, recipe = str(tmp_path / "engine"), SimpleNamespace(engine="comfyui")

        def __init__(self, **kwargs):
            pass

        def prepare(self, workflow, **kwargs):
            events.append("prepare")
            return {"endpoint": "http://127.0.0.1:8188"}

        def close(self, *, execution_root, worker_drained):
            assert worker_drained
            events.append("close")

    monkeypatch.setattr(managed_preparation, "ManagedEnginePreparation", Preparation)
    monkeypatch.setattr(managed_preparation, "preparation_scope", lambda report: contextlib.nullcontext())
    return events


@pytest.fixture
def ready(monkeypatch):
    seen = []
    monkeypatch.setattr("astrid.core.generation.preflight.require_generation_target_readiness",
                        lambda entry, mode, client: seen.append((entry.id, mode, client)))
    return seen


def test_job_applies_entry_binds_and_defaults_like_the_facade(user_entry, ready, prepared, tmp_path, monkeypatch):
    runs = []
    monkeypatch.setattr(RUN, lambda workflow, out, **kwargs: runs.append(kwargs) or {"outputs": []})
    assert _run_cli(tmp_path, user_entry, {"label": "supplied"}) == 0
    assert json.loads(runs[0]["workflow_inputs"]) == {"prefix": "supplied"}  # bind: label -> prefix
    assert _run_cli(tmp_path, user_entry, {}) == 0
    assert json.loads(runs[1]["workflow_inputs"]) == {"prefix": "from-default"}  # the entry's default
    assert prepared == ["prepare", "close"] * 2  # each job prepares and releases the engine once


def test_job_runs_readiness_and_target_schema_on_the_machine(user_entry, ready, prepared, tmp_path, monkeypatch):
    runs, schema = [], []
    monkeypatch.setattr(RUN, lambda workflow, out, **kwargs: runs.append(kwargs) or {"outputs": []})
    real = entries.target_schema
    monkeypatch.setattr(entries, "target_schema", lambda *a, **k: schema.append((a[0]["id"], k.get("align"))) or real(*a, **k))
    assert _run_cli(tmp_path, user_entry, {}) == 0
    assert ready == [(user_entry, "t2i", None)] and schema == [(user_entry, "trust")]

    # A not-ready machine refuses before anything runs.
    from astrid.core.contracts.errors import AstridError

    def refuse(entry, mode, client):
        raise AstridError("engine not ready", code="COMFY_TARGET_NOT_READY", field="target")

    monkeypatch.setattr("astrid.core.generation.preflight.require_generation_target_readiness", refuse)
    # e724eb501: the job command re-raises a typed AstridError for the structured JSON renderer.
    with pytest.raises(AstridError, match="engine not ready") as caught:
        _run_cli(tmp_path, user_entry, {})
    assert caught.value.code == "COMFY_TARGET_NOT_READY"
    assert len(runs) == 1

    # An entry that needs review is refused by target_schema, before the run.
    monkeypatch.setattr("astrid.core.generation.preflight.require_generation_target_readiness", lambda *a: None)
    monkeypatch.setattr(entries, "target_schema", lambda *a, **k: (_ for _ in ()).throw(ValueError("entry requires review: x")))
    with pytest.raises(ValueError, match="requires review"):
        _run_cli(tmp_path, user_entry, {})
    assert len(runs) == 1


def _admitted(tmp_path, *, kind="runpod"):
    from astrid.core.execution.machine_run import MachineAttempt, MachineJob
    from astrid.core.generation.node_approvals import approval_record

    approval = approval_record({"repo": "https://example.test/pack.git", "commit": "a" * 40},
                               placement_class="runpod")
    attempt = MachineAttempt("account", "project", "owner-binding", "task", "attempt", "b" * 64, 7)
    build = {"task_id": "task", "attempt_id": "attempt", "expected_digest": "sha256:" + "d" * 64,
             "version": 1, "namespace": "fixture.build.v1", "output_role": "vibecomfy_run:0"}
    return MachineJob(
        entry="example", mode="t2i", policy={
            "kind": kind, "engine": "comfyui", "machine_ref": f"other-pack.{kind}@1#123456abcdef",
            "pack_digest": "c" * 64, "lifecycle": "retained", "paid": True,
            "preferences": {"token": "never-ship"}},
        inputs={"build_execution_context": build, "workflow_inputs": '{"seed": 42}',
                "entry_inputs": str(tmp_path / "archive")}, invocation_id="invocation", task_id="task",
        attempt_id="attempt", scratch=tmp_path, progress_path=tmp_path / "progress.json",
        align="check", code_approvals=[approval] if kind == "runpod" else [], attempt=attempt,
        requirements={"engine": "comfyui", "models": ["fixture"]}, input_identity={"entry_inputs": "e" * 64})


def _serialize(job):
    body = job.worker_document()
    body["inputs"] = {"prompt": "hello"}
    return body


@pytest.mark.parametrize("kind", ["runpod", "studio"])
def test_worker_uses_the_admitted_placement_and_execution(tmp_path, monkeypatch, kind):
    from astrid.core.generation import local_job

    job = _admitted(tmp_path, kind=kind)
    body = _serialize(job)
    path = tmp_path / "job.json"
    path.write_text(json.dumps(body))
    assert "never-ship" not in path.read_text()
    monkeypatch.setenv(job.WORKER_DIGEST_ENV, job.worker_digest(body))
    loaded = local_job.read_job(path)
    assert loaded["admission"] == {
        "placement_class": kind, "engine_ref": job.policy["engine"], "requirements": job.requirements,
        "input_identity": job.input_identity, "provider_binding": job.attempt.provider_binding,
        "machine_ref": job.policy["machine_ref"], "pack_digest": job.policy["pack_digest"],
        "paid": True, "lifecycle": "retained", "file_sha256": {},
        "fence": 7, "approval_sha256": job.attempt.approval_sha256}
    assert loaded["idempotency_key"] == job.attempt.idempotency_key
    calls = []
    monkeypatch.setattr("astrid.packs.vibecomfy.local_job.run_prepared_job",
                        lambda *args, **kwargs: calls.append((args, kwargs)) or {})
    local_job.run_job(job.entry, path, tmp_path / "out")
    [(args, kwargs)] = calls
    assert args[:4] == ("example", {"prompt": "hello"},
                        {"build_execution_context": job.inputs["build_execution_context"]}, {"seed": 42})
    assert kwargs["placement_class"] == kind and kwargs["code_approvals"] == job.code_approvals
    assert (kwargs["task"], kwargs["attempt"], kwargs["mode"], kwargs["align"]) == (
        "task", "attempt", "t2i", "check")


@pytest.mark.parametrize("field", [
    "task_identity", "attempt_identity", "idempotency_key", "entry", "mode", "align",
    "admission.placement_class", "admission.engine_ref", "admission.requirements",
    "admission.input_identity", "admission.approval_sha256", "admission.fence",
    "admission.provider_binding", "admission.machine_ref", "admission.pack_digest",
    "execution.build_execution_context", "inputs.prompt", "bindings.seed", "code_approvals", "admission",
])
def test_worker_refuses_drift_even_with_a_valid_replacement_approval(tmp_path, monkeypatch, field):
    from astrid.core.generation import local_job
    from astrid.core.generation.node_approvals import approval_record

    job = _admitted(tmp_path)
    body = _serialize(job)
    monkeypatch.setenv(job.WORKER_DIGEST_ENV, job.worker_digest(body))
    if field == "admission":
        del body[field]  # Removing the entire extension cannot downgrade this launch to v1.
    elif field == "code_approvals":
        body[field] = [approval_record({"repo": "https://example.test/pack.git", "commit": "f" * 40},
                                       placement_class="runpod")]
    else:
        section, _, key = field.rpartition(".")
        target = body[section] if section else body
        target[key] = {"align": "trust", "fence": 8, "seed": 43}.get(key, "changed")
    path = tmp_path / "job.json"
    path.write_text(json.dumps(body))
    with pytest.raises(local_job.JobInputError, match="admitted request"):
        local_job.run_job(job.entry, path, tmp_path / "out")


def test_worker_requires_independent_authority_and_rechecks_before_execution(tmp_path, monkeypatch):
    from astrid.core.generation import local_job

    job = _admitted(tmp_path)
    body = _serialize(job)
    path = tmp_path / "job.json"
    path.write_text(json.dumps(body))
    monkeypatch.delenv(job.WORKER_DIGEST_ENV, raising=False)
    with pytest.raises(local_job.JobInputError, match="trusted context"):
        local_job.read_job(path)
    monkeypatch.setenv(job.WORKER_DIGEST_ENV, job.worker_digest(body))
    loaded = local_job.read_job(path)
    loaded["code_approvals"].clear()
    with pytest.raises(local_job.JobInputError, match="admitted request"):
        local_job._run_job(job.entry, loaded, tmp_path / "out")


def test_controller_requires_a_matching_attempt_build_and_placement(tmp_path):
    from dataclasses import replace

    from astrid.core.execution.machine_run import MachineRunError

    job = _admitted(tmp_path)
    for invalid in [replace(job, attempt=None), replace(job, task_id="changed"),
                    replace(job, policy={**job.policy, "kind": "studio"}),
                    replace(job, input_identity={}),
                    replace(job, inputs={**job.inputs, "build_execution_context": {"task_id": "different"}})]:
        with pytest.raises(MachineRunError):
            _serialize(invalid)


def test_runpod_refuses_input_drift_before_transport(tmp_path):
    from types import SimpleNamespace

    from astrid.packs.runpod.machine import MachineError, RunPodMachine

    job = _admitted(tmp_path)
    (tmp_path / "archive").write_bytes(b"replacement")
    with pytest.raises(MachineError, match="differs from its admitted digest"):
        RunPodMachine()._start(SimpleNamespace(), job, cancelled=None, check_cancelled=lambda: None)
