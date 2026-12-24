"""CPU reconstruction of an admitted H3 machine job, through real hook sealing.

Only engine preparation and sampling are replaced. Build, the serialized job
path, composition, verification and output materialization use production code.
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.build_commitment import retain_context, verify_output_commitments
from astrid.core.generation import entries, managed_preparation
from astrid.core.generation.local_job import JobInputError, run_job
from tests.helpers.admitted_build import admitted_build  # noqa: F401  (fixture)
from tests.test_producer_evidence_f06 import _managed_payload, _write_production


@pytest.mark.timeout(900)
@pytest.mark.parametrize("mutation", ["none", "seed", "attempt"])
def test_machine_job_binds_rebuilt_h3_and_returned_output_to_current_admission(
        admitted_build, tmp_path, monkeypatch, mutation):
    root, state = admitted_build
    action = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    request = tmp_path / "request.json"
    request.write_text(json.dumps(state["request"]))

    def publish_source(path, expected):
        data = path.read_bytes()
        assert hashlib.sha256(data).hexdigest() == expected
        return path, {"digest": "sha256:" + expected, "sha256": expected,
                      "bytes": len(data), "filename": path.name}

    entry = entries.find_entry("h3")
    controller = entries.build_entry(
        entry, {"request": str(request), "asset_map": {"source": str(root.parent / "source.mkv")}},
        tmp_path / "controller", publish_source=publish_source,
    )
    transport = controller["transport"]
    assert transport.remote is not None
    retained = retain_context({"build_commitment": transport.build_commitment},
                              task_id="task-1", attempt_id="attempt-1")
    context = retained.for_role("vibecomfy_run:0")
    bindings = {key: value for key, value in controller["bindings"].items()
                if key not in controller["assets"]}
    if mutation == "seed":
        bindings["seed"] += 1
    elif mutation == "attempt":
        context["attempt_id"] = "previous-attempt"
    job = tmp_path / "job.json"
    job.write_text(json.dumps({
        "schema": "astrid.machine-job.v1", "entry": "h3", "mode": "v2v", "align": "check",
        "task_identity": "task-1", "attempt_identity": "attempt-1", "inputs": transport.remote.inputs,
        "bindings": bindings,
        "execution": {"python": str(Path(controller["bundle"]) / "workflow.py"),
                      "source_video": transport.remote.inputs["asset_map"]["source"],
                      "build_execution_context": context},
    }, default=str))
    monkeypatch.setattr("astrid.core.generation.preflight.require_generation_target_readiness", lambda *a: None)
    monkeypatch.setattr(entries, "target_schema", lambda *a, **kw: None)
    prepared = []

    class Preparation:
        root, recipe = str(tmp_path / "engine"), SimpleNamespace(engine="comfyui")

        def __init__(self, **kwargs):
            assert kwargs["task"] == "task-1" and kwargs["attempt"] == "attempt-1"

        def prepare(self, workflow, **kwargs):
            prepared.append("prepare")
            return {"endpoint": "http://127.0.0.1:8188"}

        def close(self, *, execution_root, worker_drained):
            assert worker_drained
            prepared.append("close")

    monkeypatch.setattr(managed_preparation, "ManagedEnginePreparation", Preparation)
    monkeypatch.setattr(managed_preparation, "preparation_scope", lambda report: contextlib.nullcontext())
    sampled = []
    hook_jobs = []
    worker_states = []

    def settle(workflow, out, **kwargs):
        sampled.append(1)
        hook_jobs.append(json.loads(kwargs["after_outputs_job"]))
        worker_states.append(json.loads(
            (Path(hook_jobs[-1]["job_dir"]) / "h3" / "build-state.json").read_text()))
        producer = tmp_path / "producer"
        producer.mkdir()
        payload = _managed_payload(producer)
        media = Path(state["source"]).read_bytes()
        (producer / payload["outputs"][0]["path"]).write_bytes(media)
        payload["outputs"][0].update(bytes=len(media), sha256=hashlib.sha256(media).hexdigest())
        return action._materialize_managed_generation_result(
            out, _write_production(producer, payload), task_identity="task-1", attempt_identity="attempt-1",
            workflow_path=workflow, after_outputs=action._after_outputs(kwargs["after_outputs_job"]),
        )

    monkeypatch.setattr(action, "_run_and_settle", settle)
    if mutation != "none":
        with pytest.raises(JobInputError, match="build (commitment|execution context)"):
            run_job("h3", job, tmp_path / "out")
        assert sampled == [] and prepared == []
        return
    manifest = run_job("h3", job, tmp_path / "out")
    assert sampled == [1] and prepared == ["prepare", "close"]
    assert hook_jobs[0]["execution_context"] == context
    creative = [row for row in manifest["outputs"] if row["role"] == "result"]
    assert len(creative) == 1
    returned = creative[0]["provenance"]["build_commitment"]
    verify_output_commitments(retained, [{"output_role": "vibecomfy_run:0", "build_commitment": returned}])
    assert returned["computed_digest"] == transport.build_commitment["digest"]
    assert (tmp_path / "out" / creative[0]["path"]).is_file()

    # The same materialized output must retain both its admitted build identity
    # and U9's settled view. Validate the actual serialized evidence envelope,
    # including the task, attempt and post-composition output bytes.
    from astrid.core.generation.workflows import validate_hook_evidence

    envelope = json.loads((tmp_path / "out" / manifest["managed_generation_result_path"]).read_text())
    contract = entry["producer_evidence"]
    evidence = validate_hook_evidence(
        envelope["evidence"]["producer"]["workflow_hook_evidence"],
        capability=contract["capability"], max_bytes=contract["max_bytes"],
        authority={"task_id": "task-1", "attempt_id": "attempt-1",
                   "primary_output_sha256": creative[0]["content_hash"].removeprefix("sha256:")},
    )
    assert not Path(hook_jobs[0]["job_dir"]).exists()
    worker_state = worker_states[0]
    expected_view = worker_state["plan"]["resolved_job_view"]
    assert evidence["value"]["authority"] == {key: expected_view[key] for key in (
        "request_digest", "job_digest", "compilation_digest", "contribution_snapshot_digest")}
    assert evidence["value"]["view"]["request_digest"] == state["request_digest"]
    assert evidence["value"]["view"]["job_digest"] == state["preparation"]["job_digest"]
    assert evidence["value"]["view"]["compilation_digest"] == worker_state["plan"]["compilation_digest"]
