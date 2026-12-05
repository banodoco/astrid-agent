"""The job-file route retains the one H3 proposal before the run settles."""

import importlib
import json

import pytest

from tests.core.generation import test_h3_local_job


@pytest.mark.parametrize("prepared", [False, True], ids=["public-job", "controller-prepared-job"])
def test_legacy_job_context_is_host_admitted_and_labeled(tmp_path, monkeypatch, prepared):
    action = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    after_outputs = action._after_outputs

    def checked_hook(serialized):
        job = json.loads(serialized)
        context = job["execution_context"]
        assert context["task_id"] and context["attempt_id"]
        assert context["output_role"] == "vibecomfy_run:0"
        assert context["expected_digest"].startswith("sha256:")
        finish = after_outputs(serialized)

        def verify(outputs):
            result = finish(outputs)
            commitment = result.build_commitments[context["output_role"]]
            assert commitment["computed_digest"] == context["expected_digest"]
            assert result.producer_evidence["local_admission"] == {
                "custody": "local-process", "admitted_by": "host",
                "native_bindings": {"seed": 987} if prepared else {},
            }
            return result

        return verify

    monkeypatch.setattr(action, "_after_outputs", checked_hook)
    test_h3_local_job.test_job_runs_h3_build_and_after_outputs_once_each(tmp_path, monkeypatch, prepared)


def test_claimed_h3_job_cannot_fall_back_to_local_admission(tmp_path):
    from astrid.core.generation.local_job import JobInputError, run_job

    job = tmp_path / "job.json"
    job.write_text(json.dumps({
        "schema": "astrid.machine-job.v1", "entry": "h3", "align": "check",
        "task_identity": "controller-job", "attempt_identity": "controller-attempt",
        "inputs": {}, "execution": {"python": "unused.py"},
    }))
    with pytest.raises(JobInputError, match="requires a complete trusted build execution context"):
        run_job("h3", job, tmp_path / "out")


@pytest.mark.parametrize("prepared", [False, True], ids=["public-job", "prepared-job"])
@pytest.mark.parametrize("hooked", [False, True], ids=["static-entry", "build-hook"])
@pytest.mark.parametrize("claimed", [False, True], ids=["unclaimed", "claimed"])
def test_non_h3_job_keeps_identity_and_bindings(tmp_path, monkeypatch, prepared, hooked, claimed):
    from types import SimpleNamespace

    from astrid.core.generation import entries, local_job, preflight
    from astrid.packs.vibecomfy import local_job as pack_job
    from vibecomfy import workflow_bundle

    bundle = tmp_path / "workflow.json"
    bundle.write_text("{}")
    described = {"id": "example", "bundle": str(bundle)}
    discovery = SimpleNamespace(
        find_entry=lambda name: described,
        resolve_entry_inputs=lambda name, inputs, **kwargs: ({"mode": "t2i"}, dict(inputs)),
    )
    hooks = {"build": object(), "after_outputs": object()} if hooked else {}
    builds, native_bindings, runs = [], [], []
    workflow = SimpleNamespace(set_input=lambda name, value: native_bindings.append((name, value)))

    def build(entry, inputs, job_dir, **kwargs):
        assert entry is described
        assert inputs == {"prompt": "unchanged"}
        assert kwargs == {"check_runtime": True}
        builds.append(entry)
        return {"bundle": str(job_dir), "workflow": workflow, "bindings": {"seed": 27}}

    monkeypatch.setattr(entries, "_EntryDiscovery", lambda: discovery)
    monkeypatch.setattr(entries, "entry_hooks", lambda entry: hooks)
    monkeypatch.setattr(entries, "build_entry", build)
    monkeypatch.setattr(entries, "requirements", lambda *args: None)
    monkeypatch.setattr(entries, "target_schema", lambda *args, **kwargs: None)
    monkeypatch.setattr(entries, "_load_entry_workflow", lambda entry: workflow)
    monkeypatch.setattr(entries, "apply_workflow_inputs", lambda *args, **kwargs:
                        (None, {"unbound": [], "bindings": {"seed": 27}}, {}))
    monkeypatch.setattr(entries, "entry_job", lambda entry, inputs, job_dir, **kwargs:
                        {"inputs": inputs, "files": {}})
    monkeypatch.setattr(preflight, "require_generation_target_readiness", lambda *args: None)
    monkeypatch.setattr(workflow_bundle, "emit_bundle", lambda *args: None)
    monkeypatch.setattr(local_job, "_admit_local_build", lambda *args, **kwargs:
                        pytest.fail("another entry must not consume H3 local admission"))
    monkeypatch.setattr(pack_job, "run_owned_action", lambda *args, **kwargs:
                        runs.append(kwargs) or {"result": "unchanged"})

    payload = {"schema": "astrid.machine-job.v1", "entry": "example", "align": "check",
               "inputs": {"prompt": "unchanged"}}
    if prepared:
        payload.update(execution={"workflow": str(bundle)}, bindings={"seed": 987})
    if claimed:
        payload.update(task_identity="controller-task", attempt_identity="controller-attempt")
    job = tmp_path / "job.json"
    job.write_text(json.dumps(payload))

    assert local_job.run_job("example", job, tmp_path / "out") == {"result": "unchanged"}
    assert len(runs) == 1
    assert runs[0]["task_identity"] == ("controller-task" if claimed else "pod-job")
    assert runs[0]["attempt_identity"] == ("controller-attempt" if claimed else "-")
    assert json.loads(runs[0]["workflow_inputs"]) == {"seed": 987 if prepared else 27}
    assert len(builds) == int(hooked)
    assert native_bindings == ([("seed", 987)] if prepared and hooked else [])
    if hooked:
        assert "execution_context" not in json.loads(runs[0]["after_outputs_job"])
    else:
        assert "after_outputs_job" not in runs[0]


@pytest.mark.parametrize("hook_names", [(), ("build",), ("after_outputs",)],
                         ids=["no-hooks", "build-only", "after-outputs-only"])
def test_prepared_h3_requires_both_admission_hooks(tmp_path, monkeypatch, hook_names):
    from types import SimpleNamespace

    from astrid.core.generation import entries, local_job, preflight
    from astrid.packs.vibecomfy import local_job as pack_job

    workflow = tmp_path / "workflow.json"
    workflow.write_text("{}")
    described = {"id": "h3", "bundle": str(workflow)}
    discovery = SimpleNamespace(
        find_entry=lambda name: described,
        resolve_entry_inputs=lambda name, inputs, **kwargs: ({"mode": "v2v"}, dict(inputs)),
    )
    monkeypatch.setattr(entries, "_EntryDiscovery", lambda: discovery)
    monkeypatch.setattr(entries, "entry_hooks", lambda entry: {name: object() for name in hook_names})
    monkeypatch.setattr(preflight, "require_generation_target_readiness", lambda *args: None)
    monkeypatch.setattr(entries, "build_entry", lambda *args, **kwargs:
                        pytest.fail("incomplete hooks must fail before building"))
    monkeypatch.setattr(pack_job, "run_owned_action", lambda *args, **kwargs:
                        pytest.fail("incomplete hooks must not execute a static H3 workflow"))
    job = tmp_path / "job.json"
    job.write_text(json.dumps({
        "schema": "astrid.machine-job.v1", "entry": "h3", "align": "check",
        "inputs": {}, "execution": {"workflow": str(workflow)},
    }))

    with pytest.raises(local_job.JobInputError, match="requires build and after_outputs hooks"):
        local_job.run_job("h3", job, tmp_path / "out")


@pytest.mark.parametrize("prepared", [False, True], ids=["named-entry", "prepared-job"])
def test_h3_pack_requires_host_admission_before_discovery(tmp_path, monkeypatch, prepared):
    from astrid.core.generation import entries
    from astrid.core.generation.local_job import JobInputError
    from astrid.packs.vibecomfy import local_job

    monkeypatch.setattr(entries, "_EntryDiscovery", lambda:
                        pytest.fail("missing admission must fail before discovery or build"))
    kwargs = {"task": "controller-task", "attempt": "controller-attempt", "mode": "v2v", "align": "check"}
    with pytest.raises(JobInputError, match="requires a complete trusted build execution context"):
        if prepared:
            local_job.run_prepared_job("h3", {}, {"python": "unused.py"}, {}, tmp_path, **kwargs)
        else:
            local_job.run_named_entry({"id": "h3"}, "h3", {}, {}, tmp_path, **kwargs)
