"""The selected H3 execution must agree with independently retained admission.

These controls reuse the unchanged real controller/worker test, including its
composition, materialization, cleanup and U9 assertions. Only preparation and
sampling are the existing CPU doubles; selections change after genuine build.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import shutil
import zipfile
from pathlib import Path

import pytest

from astrid.core.generation import entries, managed_preparation
from astrid.core.generation.local_job import JobInputError
from astrid.packs.vibecomfy import local_job, production_engine
from astrid.packs.vibecomfy.asset_manifest import read_archive
from tests.core.generation import test_build_commitment_worker as worker_control
from tests.helpers.admitted_build import admitted_build  # noqa: F401  (fixture)
from tests.helpers.steerable_motion import import_module

pytestmark = pytest.mark.timeout(900)


def _retained_files(bundle):
    work = bundle.parent
    return {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in [work / "build-state.json", work / "preparation.json",
                         *(work / "retained-compilation").rglob("*")]
            if path.is_file()}


def _reseal_graph(bundle):
    from vibecomfy.workflow_bundle import emit_bundle

    loaded = production_engine.load_workflow_path(bundle / "workflow.py", bundle.parent / "probe-before")
    before = production_engine.loaded_workflow_execution_identity(loaded)
    graph = production_engine._canonical_bundle_value(loaded.resolved).workflow
    assert not any(row.node_id == "masked_edit" and row.field == "inside_strength"
                   for row in graph.inputs.values())
    assert graph.nodes["masked_edit"].inputs["inside_strength"] == 1.0
    graph.nodes["masked_edit"].inputs["inside_strength"] = 0.25
    emit_bundle(graph, bundle / "workflow.py", {"operation": "authored"})
    changed = production_engine.load_workflow_path(bundle / "workflow.py", bundle.parent / "probe-after")
    assert production_engine.loaded_workflow_execution_identity(changed) != before
    assert production_engine._canonical_bundle_value(changed.resolved).workflow.nodes[
        "masked_edit"].inputs["inside_strength"] == 0.25


def _reseal_archive(archive, change, values):
    with zipfile.ZipFile(archive) as zipped:
        members = {name: zipped.read(name) for name in zipped.namelist()}
    manifest = json.loads(members["manifest.json"])
    row = next(row for row in manifest["assets"] if row["binding"] == "source_video")
    if change == "asset-bytes":
        data = members[row["member"]] + b"\x00"
        members[row["member"]] = data
        row.update(size=len(data), sha256=hashlib.sha256(data).hexdigest())
    elif change == "asset-binding":
        row["binding"] = "another_source"
    else:
        assert change in {"archive-input", "equivalent-archive-input"}
        manifest["workflow_inputs"]["seed"] = values.pop("seed") + (change == "archive-input")
    members["manifest.json"] = json.dumps(manifest).encode()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
        for name, data in members.items():
            zipped.writestr(name, data)
    read_archive(archive)  # A normal, locally self-consistent replacement.


def _observe_and_change(monkeypatch, tmp_path, change, steerable_motion_host):
    action = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    original_build = entries.build_entry
    original_requirements = entries.requirements
    original_owned = local_job.run_owned_action
    seen = {"changed": [], "prepared": [], "executed": [], "published": [], "identities": [],
            "controller_bindings": None, "execution_inputs": [], "controller_assets": None,
            "execution_assets": [], "original_archive": None, "source_copy_changed": False}

    def build(*args, **kwargs):
        built = original_build(*args, **kwargs)
        if kwargs.get("publish_source") is not None:
            seen["controller_bindings"] = json.loads(json.dumps(
                {key: value for key, value in built["bindings"].items() if key not in built["assets"]}))
            seen["controller_assets"] = {
                name: {"sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
                       "size": Path(path).stat().st_size}
                for name, path in built["assets"].items()}
        if change == "build-return-graph" and kwargs.get("execution_context") is not None:
            bundle = Path(built["bundle"])
            retained = _retained_files(bundle)
            _reseal_graph(bundle)
            seen["changed"].append(change)
            assert _retained_files(bundle) == retained
        if change == "cold-worker" and kwargs.get("execution_context") is not None:
            engine_facts = import_module(steerable_motion_host, "h3.engine_facts")

            # A fresh worker installs its own engine facts; it must not need
            # the ones this test process already holds.
            monkeypatch.setattr(engine_facts, "_FACTS", None)
        return built

    def requirements(entry, inputs):
        bundle = Path(entry.get("bundle", "."))
        if bundle.name == "execution-bundle" and bundle.parent.parent.name.startswith("astrid-job-"):
            retained = _retained_files(bundle)
            if change == "nonpublic-graph":
                _reseal_graph(bundle)
                seen["changed"].append(change)
            elif change == "source-member":
                member = bundle / "source.json"
                previous = member.read_bytes() if member.exists() else b"{}"
                member.write_bytes(previous + b"\n ")
                # Optional source bytes participate in identity even when the
                # Python graph and its normal canonical seal are unchanged.
                production_engine.load_workflow_path(bundle / "workflow.py", bundle.parent / "probe-source")
                seen["changed"].append(change)
            assert _retained_files(bundle) == retained
            prepare = managed_preparation.ManagedEnginePreparation.prepare
            settle = action._run_and_settle
            materialize = action._materialize_managed_generation_result

            def prepare_observed(self, workflow, **kwargs):
                seen["prepared"].append(json.loads(kwargs["inputs"]["workflow_inputs"]))
                if change == "preparation-asset-bytes":
                    archives = list(Path(workflow).parent.parent.glob("*.zip"))
                    assert len(archives) == 1
                    _reseal_archive(archives[0], "asset-bytes", {})
                    seen["changed"].append(change)
                elif change == "original-input-copy-changed":
                    _reseal_archive(Path(seen["original_archive"]), "asset-bytes", {})
                    seen["source_copy_changed"] = True
                return prepare(self, workflow, **kwargs)

            def settle_observed(*args, **kwargs):
                seen["executed"].append(1)
                seen["execution_inputs"].append(json.loads(kwargs["workflow_inputs"]))
                seen["execution_assets"].append({
                    row["binding"]: {"sha256": row["sha256"], "size": row["size"]}
                    for row in read_archive(kwargs["managed_assets"]).manifest["assets"]})
                assert "expected_execution_inputs" not in kwargs
                return settle(*args, **kwargs)

            def materialize_observed(*args, **kwargs):
                seen["published"].append(1)
                return materialize(*args, **kwargs)

            monkeypatch.setattr(managed_preparation.ManagedEnginePreparation, "prepare", prepare_observed)
            monkeypatch.setattr(action, "_run_and_settle", settle_observed)
            monkeypatch.setattr(action, "_materialize_managed_generation_result", materialize_observed)
        return original_requirements(entry, inputs)

    def owned(workflow, out, **kwargs):
        bundle = Path(workflow).parent
        retained = _retained_files(bundle)
        seen["identities"].append(kwargs.get("expected_execution_identity"))
        seen["original_archive"] = kwargs.get("managed_assets")
        if change == "selected-bundle":
            replacement = tmp_path / "replacement-bundle"
            shutil.copytree(bundle, replacement)
            _reseal_graph(replacement)
            workflow = replacement / "workflow.py"
            seen["changed"].append(change)
        elif change in {"late-seed", "late-prompt"}:
            values = json.loads(kwargs["workflow_inputs"])
            if change == "late-seed":
                values["seed"] += 1
            else:
                assert "prompt" in values
                values["prompt"] += " different admitted execution"
            kwargs["workflow_inputs"] = json.dumps(values)
            seen["changed"].append(change)
        elif change == "late-source":
            kwargs["source_video"] = str(tmp_path / "source.mkv")
            assert Path(kwargs["source_video"]).is_file()
            seen["changed"].append(change)
        elif change in {"asset-bytes", "asset-binding", "archive-input"}:
            archive = Path(kwargs["managed_assets"])
            values = json.loads(kwargs["workflow_inputs"])
            _reseal_archive(archive, change, values)
            kwargs["workflow_inputs"] = json.dumps(values)
            seen["changed"].append(change)
        elif change == "equivalent-archive-input":
            values = json.loads(kwargs["workflow_inputs"])
            _reseal_archive(Path(kwargs["managed_assets"]), change, values)
            kwargs["workflow_inputs"] = json.dumps(values)
        elif change == "relocated-bundle":
            relocated = tmp_path / "relocated-execution"
            shutil.copytree(bundle, relocated)
            workflow = relocated / "workflow.py"
            assert workflow.read_bytes() == (bundle / "workflow.py").read_bytes()
        elif change == "relocated-inputs":
            previous = Path(kwargs["managed_assets"])
            relocated = tmp_path / "relocated-assets.zip"
            shutil.move(previous, relocated)
            kwargs["managed_assets"] = str(relocated)
            assert not previous.exists()
        elif change == "reopened-context":
            path = tmp_path / "reopened-hook-job.json"
            path.write_text(kwargs["after_outputs_job"])
            kwargs["after_outputs_job"] = path.read_text()
        assert _retained_files(bundle) == retained
        try:
            return original_owned(workflow, out, **kwargs)
        finally:
            assert _retained_files(bundle) == retained

    monkeypatch.setattr(entries, "requirements", requirements)
    monkeypatch.setattr(entries, "build_entry", build)
    monkeypatch.setattr(local_job, "run_owned_action", owned)
    return seen


@pytest.mark.parametrize("change", [
    "nonpublic-graph", "build-return-graph", "source-member", "selected-bundle",
    "late-seed", "late-prompt", "late-source", "asset-bytes", "asset-binding", "archive-input",
])
def test_resealed_selected_execution_refuses_before_preparation_and_publication(
        admitted_build, tmp_path, monkeypatch, change, steerable_motion_host):
    seen = _observe_and_change(monkeypatch, tmp_path, change, steerable_motion_host)
    with pytest.raises(JobInputError, match="(execution|admitted|build commitment)"):
        worker_control.test_machine_job_binds_rebuilt_h3_and_returned_output_to_current_admission(
            admitted_build, tmp_path, monkeypatch, "none")
    assert seen["changed"] == [change]
    assert seen["prepared"] == []
    assert seen["executed"] == []
    assert seen["published"] == []
    assert not (tmp_path / "out" / "managed-generation-result.json").exists()


def test_owned_asset_change_during_preparation_refuses_before_execution(
        admitted_build, tmp_path, monkeypatch, steerable_motion_host):
    seen = _observe_and_change(monkeypatch, tmp_path, "preparation-asset-bytes", steerable_motion_host)
    with pytest.raises(JobInputError, match="(execution|admitted|build commitment)"):
        worker_control.test_machine_job_binds_rebuilt_h3_and_returned_output_to_current_admission(
            admitted_build, tmp_path, monkeypatch, "none")
    assert seen["changed"] == ["preparation-asset-bytes"]
    assert len(seen["prepared"]) == 1
    assert seen["executed"] == []
    assert seen["published"] == []


@pytest.mark.parametrize("change", [
    "unchanged", "relocated-bundle", "relocated-inputs", "reopened-context", "original-input-copy-changed",
    "equivalent-archive-input",
    "cold-worker",
])
def test_admitted_execution_selection_preserves_honest_native_bindings(
        admitted_build, tmp_path, monkeypatch, change, steerable_motion_host):
    seen = _observe_and_change(monkeypatch, tmp_path, change, steerable_motion_host)
    worker_control.test_machine_job_binds_rebuilt_h3_and_returned_output_to_current_admission(
        admitted_build, tmp_path, monkeypatch, "none")
    assert seen["changed"] == []
    assert len(seen["prepared"]) == 1
    assert seen["prepared"] == [seen["controller_bindings"]]
    assert seen["execution_inputs"] == [seen["controller_bindings"]]
    assert seen["execution_assets"] == [seen["controller_assets"]]
    assert seen["source_copy_changed"] == (change == "original-input-copy-changed")
    assert seen["executed"] == [1]
    assert seen["published"] == [1]
    assert len(seen["identities"]) == 1 and isinstance(seen["identities"][0], str)
    assert len(seen["identities"][0]) == 64


@pytest.mark.parametrize("boundary", ["before-compose", "before-return"])
def test_settlement_rechecks_execution_members_without_replacing_admitted_expectation(
        admitted_build, tmp_path, monkeypatch, boundary, steerable_motion_host):
    from astrid.core.execution.build_commitment import retain_context
    from astrid.core.generation.engine_facts import comfyui_facts

    root, state = admitted_build
    request = tmp_path / "request.json"
    request.write_text(json.dumps(state["request"]))
    hooks = entries.entry_hooks(entries.find_entry("h3"))
    job = tmp_path / "settlement-job"
    built = hooks["build"](
        {"request": str(request), "asset_map": {"source": str(root.parent / "source.mkv")}},
        {}, job, engine=comfyui_facts())
    context = retain_context({"build_commitment": built["transport"].build_commitment},
                             task_id="task-1", attempt_id="attempt-1").for_role("vibecomfy_run:0")
    bundle = Path(built["bundle"])
    retained = _retained_files(bundle)
    compose = import_module(steerable_motion_host, "generation.compose")
    verify = import_module(steerable_motion_host, "generation.verify")
    original_compose, original_verify = compose.compose_candidate, verify.verify_candidate
    composed, verified = [], []

    def compose_observed(**kwargs):
        composed.append(1)
        return original_compose(**kwargs)

    def verify_observed(**kwargs):
        verified.append(1)
        result = original_verify(**kwargs)
        if boundary == "before-return":
            _reseal_graph(bundle)
        return result

    monkeypatch.setattr(compose, "compose_candidate", compose_observed)
    monkeypatch.setattr(verify, "verify_candidate", verify_observed)
    if boundary == "before-compose":
        _reseal_graph(bundle)
    with pytest.raises(ValueError, match="execution bundle.*admitted compilation"):
        hooks["after_outputs"](job, {}, {}, [state["source"]], engine=comfyui_facts(),
                                execution_context=context)
    assert _retained_files(bundle) == retained
    assert composed == ([] if boundary == "before-compose" else [1])
    assert verified == ([] if boundary == "before-compose" else [1])
