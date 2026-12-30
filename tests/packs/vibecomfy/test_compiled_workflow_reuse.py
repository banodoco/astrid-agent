"""Compiled workflow reused: one workflow and one schema, converted once.

Three stages compile a local-server job today: VibeComfy's canonical UI
conversion in ``production_engine``, and the live preflight and approval in
``local_server_engine``; the pinned Runtime then re-verifies the record it was
handed before queueing. These tests name each stage by its caller, show the
projection it produces, and prove that a second job on the same workflow and
schema reuses the conversion instead of compiling that graph again — while a
changed workflow or a changed schema converts (and so compiles) again.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import traceback
from pathlib import Path

import pytest

from tests.packs.vibecomfy.test_local_server_run import comfy  # noqa: F401  (the repo's stand-in ComfyUI, CPU only)

pytestmark = pytest.mark.integration


def _projection_digest(api) -> str:
    return hashlib.sha256(
        json.dumps(api, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()


def _differences(left, right) -> dict[tuple[str, str], tuple[object, object]]:
    """Every (node, input) whose value differs between two projections."""
    assert sorted(left) == sorted(right), "the two projections must be the same graph"
    found: dict[tuple[str, str], tuple[object, object]] = {}
    for node_id in sorted(left):
        assert left[node_id]["class_type"] == right[node_id]["class_type"]
        fields = set(left[node_id]["inputs"]) | set(right[node_id]["inputs"])
        for field in sorted(fields):
            before = left[node_id]["inputs"].get(field)
            after = right[node_id]["inputs"].get(field)
            if before != after:
                found[(node_id, field)] = (before, after)
    return found


def _stage() -> str:
    """Which of today's compiling stages asked for one VibeComfy graph compile."""
    frames = {(Path(frame.filename).name, frame.name) for frame in traceback.extract_stack()}
    files = {name for name, _ in frames}
    if {"import_service.py", "convert.py"} & files:
        return "conversion"
    if {"session.py", "execution.py"} & files:
        return "runtime verification"
    if ("local_server_engine.py", "_approve_live") in frames:
        return "approval"
    if ("local_server_engine.py", "_live_preflight") in frames:
        return "preflight"
    raise AssertionError(f"unclassified VibeComfy graph compile from {sorted(files)}")


class Compiles:
    """Record every VibeComfy graph compilation, with the stage that asked for it."""

    def __init__(self, monkeypatch):
        import vibecomfy.workflow as workflow_module

        self.calls: list[Compile] = []
        original = workflow_module.VibeWorkflow.compile

        def record(workflow, backend="api", *, variant=None, run_inputs=None):
            projection = original(workflow, backend, variant=variant, run_inputs=run_inputs)
            self.calls.append(Compile(workflow.id, backend, dict(run_inputs or {}), projection, _stage()))
            return projection

        monkeypatch.setattr(workflow_module.VibeWorkflow, "compile", record)

    def since(self, index: int) -> list[Compile]:
        return self.calls[index:]

    def counts(self, calls: list[Compile] | None = None) -> dict[str, int]:
        counted: dict[str, int] = {}
        for call in self.calls if calls is None else calls:
            counted[call.stage] = counted.get(call.stage, 0) + 1
        return counted

    def stage(self, name: str, calls: list[Compile] | None = None) -> list[Compile]:
        return [call for call in (self.calls if calls is None else calls) if call.stage == name]


class Compile:
    def __init__(self, workflow_id, backend, run_inputs, projection, stage):
        self.workflow_id = workflow_id
        self.backend = backend
        self.run_inputs = run_inputs
        self.projection = projection
        self.stage = stage


def _run_job(comfy, tmp_path, number):
    """Run one real job against the stand-in ComfyUI and return its manifest and output root."""
    action = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    out = tmp_path / f"attempt-{number}" / "outputs"
    manifest = action._run_and_settle(
        comfy.workflow, out, task_identity=f"task-{number}", attempt_identity=f"attempt-{number}",
        comfy_url=comfy.url, comfy_output_dir=str(comfy.output),
    )
    result = next(row for row in manifest["outputs"] if row["role"] == "result")
    assert (out / result["path"]).is_file()
    assert (out / manifest["managed_generation_result_path"]).is_file()
    return manifest, out


def test_the_three_stages_compile_one_workflow_and_one_schema(comfy, tmp_path, monkeypatch):
    compiles = Compiles(monkeypatch)

    manifest, _out = _run_job(comfy, tmp_path, 0)

    # The plan's measured baseline, now named by stage: nine graph compilations
    # per job. The conversion compiles the admitted workflow five times, the
    # preflight and the approval compile it once each, and the Runtime verifies
    # the record it was handed twice before queueing.
    assert compiles.counts() == {
        "conversion": 5, "preflight": 1, "approval": 1, "runtime verification": 2,
    }
    # Same workflow: every stage compiles the one admitted graph.
    assert len({call.workflow_id for call in compiles.calls}) == 1
    assert {call.backend for call in compiles.calls} == {"api"}
    # The conversion is job-independent: the original projection, no run inputs,
    # compiled five times to the same graph.
    conversion = compiles.stage("conversion")
    assert {tuple(sorted(call.run_inputs)) for call in conversion} == {()}
    assert len({_projection_digest(call.projection) for call in conversion}) == 1
    # Same schema: the job's own evidence names the one object_info the
    # conversion, the preflight and the approval were all read against.
    evidence = manifest["managed_generation_result"]["evidence"]["producer"]["runtime"]
    assert evidence["schema_provenance"]["workflow_conversion_object_info_sha256"] == (
        "sha256:" + hashlib.sha256(
            json.dumps(comfy.schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        ).hexdigest()
    )
    # The approval is the workflow after the job's own output prefix: the same
    # graph, differing only by the attempt-scoped filename_prefix the job
    # applies before approval.
    approval = compiles.stage("approval")
    preflight = compiles.stage("preflight")
    assert len(approval) == 1 and len(preflight) == 1
    assert approval[0].run_inputs == preflight[0].run_inputs
    assert _differences(preflight[0].projection, approval[0].projection) == {
        ("2", "filename_prefix"): ("astrid", "astrid_astrid_attempt-0"),
    }
    # The Runtime's pre-queue verification re-derives exactly the projection the
    # approval handed over: same workflow, same schema, same bindings.
    verified = compiles.stage("runtime verification")
    assert {tuple(sorted(call.run_inputs)) for call in verified} == {tuple(sorted(approval[0].run_inputs))}
    assert {_projection_digest(call.projection) for call in verified} == {
        _projection_digest(approval[0].projection)
    }


def test_a_second_job_reuses_the_converted_projection(comfy, tmp_path, monkeypatch):
    compiles = Compiles(monkeypatch)

    first, first_out = _run_job(comfy, tmp_path, 0)
    after_first = len(compiles.calls)
    after_first_calls = len(comfy.calls)
    assert compiles.counts()["conversion"] == 5

    second, second_out = _run_job(comfy, tmp_path, 1)
    second_job = compiles.since(after_first)

    # The second job converts nothing: it reuses the projection the first job
    # compiled for this workflow and this schema.
    assert compiles.counts(second_job) == {
        "preflight": 1, "approval": 1, "runtime verification": 2,
    }
    assert len(second_job) == 4  # nine per job becomes four for the same workflow and schema
    # Reuse is free: the schema is still read once per job (it names the identity
    # the projection is reused under; SP-9 owns reducing those reads), and the
    # second job makes no read the first job did not make.
    first_reads = sorted(
        path for method, path, _ in comfy.calls[:after_first_calls]
        if method == "GET" and str(path).startswith("/object_info")
    )
    second_reads = sorted(
        path for method, path, _ in comfy.calls[after_first_calls:]
        if method == "GET" and str(path).startswith("/object_info")
    )
    assert first_reads and first_reads == second_reads
    # Counts alone do not prove a job ran: both jobs produced their own output
    # and their own managed result.
    assert first["managed_generation_result"]["task_id"] == "task-0"
    assert second["managed_generation_result"]["task_id"] == "task-1"
    assert first_out.joinpath(next(row["path"] for row in first["outputs"] if row["role"] == "result")).is_file()
    assert second_out.joinpath(next(row["path"] for row in second["outputs"] if row["role"] == "result")).is_file()
    assert len([call for call in comfy.calls if call[0] == "POST" and call[1] == "/prompt"]) == 2


def test_a_changed_workflow_or_a_changed_schema_converts_again(comfy, tmp_path, monkeypatch):
    compiles = Compiles(monkeypatch)

    _run_job(comfy, tmp_path, 0)
    assert compiles.counts()["conversion"] == 5

    # A changed workflow is a different identity: it converts (and compiles) again.
    worked = json.loads(comfy.workflow.read_text(encoding="utf-8"))
    worked["nodes"][1]["widgets_values"] = ["changed"]
    comfy.workflow.write_text(json.dumps(worked), encoding="utf-8")
    start = len(compiles.calls)
    _run_job(comfy, tmp_path, 1)
    assert compiles.counts(compiles.since(start))["conversion"] == 5

    # A changed schema is a different identity too.
    comfy.schema["AstridFixture"] = {
        "input": {"required": {}}, "output": ["IMAGE"], "output_name": ["IMAGE"], "output_node": False,
    }
    start = len(compiles.calls)
    _run_job(comfy, tmp_path, 2)
    assert compiles.counts(compiles.since(start))["conversion"] == 5
