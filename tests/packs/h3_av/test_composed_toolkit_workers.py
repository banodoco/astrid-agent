"""Native recipe/worker controls with the CS-9 toolkit collection installed.

These use production build and CPU worker reconstruction. They deliberately
do not inject provider host facts or hand-seed the worker's active sources.
External lowering, NKD curve execution and group-provider shipping await the
P1/CC-14/CS-4 joins documented in docs/plan67-cs9-proof.md.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from astrid.core.generation import entries
from astrid.core.pack.transaction import install_group
from tests.core.generation import test_build_commitment_worker as worker_control
from tests.core.pack.test_transaction import tree_snapshot
from tests.packs.h3_av import test_composed_toolkits as toolkits
from tests.packs.h3_av.test_provider_snapshot_integration import _image

toolkit_case = toolkits.toolkit_case
admitted_build = worker_control.admitted_build


@pytest.fixture
def toolkit_admitted_build(toolkit_case, admitted_build, tmp_path):
    """Lead #7329186693: admit the fixture through the same real host as the worker."""
    case = toolkit_case
    native_root, native_state = admitted_build
    toolkits._install(case)
    out = tmp_path / "toolkit-admission"
    out.mkdir()
    source = out / "source.mkv"
    shutil.copyfile(native_root.parent / "source.mkv", source)
    request = out / "request.json"
    request.write_text(json.dumps(native_state["request"]))
    before = tree_snapshot(case.root)
    entry = entries.find_entry("h3")
    entries.build_entry(entry, {"request": str(request), "asset_map": {"source": str(source)}}, out)
    root = out / "h3"
    from astrid.packs.h3_av.shared import stages

    loaded = stages.load_build_state(root)
    state = json.loads((root / stages.STATE_NAME).read_text())
    assert loaded["preparation"]["job_digest"] == state["preparation"]["job_digest"]
    providers = {row["id"]: row for row in
                 state["preparation"]["job"]["contribution_snapshot"]["document"]["providers"]}
    for row in toolkits._registry().contributions(toolkits.POINT):
        assert providers[row.id]["provenance"] == {
            "pack": row.pack, "version": row.version, "digest": row.digest}
    assert {row["provenance"]["pack"] for row in providers.values()
            if row["provenance"]["pack"] != "h3_av"} == {toolkits.NKD, *toolkits.TOOLKITS}
    assert tree_snapshot(case.root) == before
    return root, state


def _compile_recipe(case, document, files, out):
    from vibecomfy.cli_loader import load_workflow_any

    out.mkdir()
    request = out / "request.json"
    request.write_text(json.dumps(document))
    entry = entries.find_entry("h3")
    built = entries.build_entry(entry, {"request": str(request), "asset_map": files}, out)
    compilation = json.loads((out / "h3/plan/compile/compilation.json").read_text())
    state = json.loads((out / "h3/build-state.json").read_text())
    graph = load_workflow_any(compilation["workflow"]["workflow.py"]["path"]).compile(
        "api", run_inputs=compilation["workflow_inputs"])
    return built, compilation, state, graph


@pytest.mark.parametrize("pack_id", toolkits.TOOLKITS)
def test_native_recipe_graph_and_requirements_unchanged_across_install_and_remove(
        toolkit_case, admitted_build, tmp_path, pack_id):
    case = toolkit_case
    source, _ = admitted_build
    files = {"palette.png": str(_image(tmp_path / "palette.png")),
             "source": str(source.parent / "source.mkv")}
    recipe = json.loads((toolkits.FIXTURES / pack_id / "docs/recipes/shot.json").read_text())
    files = {row["asset"]: files[row["asset"]] for row in recipe["media"]}
    # First run without NKD or toolkits, then through the actual installed
    # recipe, then after removing the shared group. No host facts are replaced.
    install_group(source="", packs={}, packs_root=case.root, python_packages={}, remove=(toolkits.NKD,))
    base = _compile_recipe(case, recipe, files, tmp_path / "base")
    # Explicit add clears the removal tombstone, through the real transaction.
    install_group(source=case.nkd_repo.bare, revision=case.nkd_repo.commit,
                  packs={toolkits.NKD: toolkits.NKD}, packs_root=case.root, python_packages={})
    toolkits._install(case)
    registry = toolkits._registry()
    contribution = registry.resolve(toolkits.POINT, f"{pack_id}.recipe")
    installed_recipe = json.loads((case.root / pack_id / contribution.fields["templates"][0]).read_text())
    assert installed_recipe == recipe
    present = _compile_recipe(case, installed_recipe, files, tmp_path / "present")
    install_group(source="", packs={}, packs_root=case.root, python_packages={},
                  remove=(*toolkits.TOOLKITS, toolkits.NKD))
    absent = _compile_recipe(case, recipe, files, tmp_path / "absent")
    assert base[3] == present[3] == absent[3]
    assert base[1]["provider_requirements"] == present[1]["provider_requirements"] == absent[1]["provider_requirements"]
    nodes = present[1]["provider_requirements"]["nodes"]
    assert not any("NKD" in name for row in nodes for name in row["classes"])
    for _, compilation, state, _ in (base, present, absent):
        snapshot = state["preparation"]["job"]["contribution_snapshot"]
        view = state["plan"]["resolved_job_view"]
        assert view["contribution_snapshot_digest"] == snapshot["digest"]
        assert compilation["contribution_snapshot_digest"] == snapshot["digest"]
        assert view["provider_requirements"] == snapshot["document"]["node_requirements"]
        assert view["provider_model_requirements"] == snapshot["document"]["model_requirements"]
        # Assert the actual binding report, not prose absent from this base:
        # a reference conditions generated output; protected PCM is preserved.
        if pack_id == toolkits.TOOLKITS[0]:
            assert view["references"][0]["purpose"] == "conditioning"
            assert view["references"][0]["mechanism"] == "reference_slot"
            assert view["delivered_ownership"]["audio_samples"] == {
                "generated": [[0, 48000]], "protected": []}
        else:
            assert view["delivered_ownership"]["audio_samples"]["protected"] == [[0, 48000]]


def test_installed_native_recipe_consumes_a_chained_registry_preset(toolkit_case, tmp_path):
    case = toolkit_case
    toolkits._chained_source(case)
    toolkits._install(case)
    registry = toolkits._registry()
    story = registry.resolve(toolkits.POINT, f"{toolkits.TOOLKITS[0]}.recipe")
    preset = registry.resolve(f"{toolkits.TOOLKITS[0]}.preset", f"{toolkits.TOOLKITS[1]}.quiet")
    recipe = json.loads((case.root / story.pack / story.fields["templates"][0]).read_text())
    recipe["prompt"] = preset.fields["prompt"]
    before = tree_snapshot(case.root)
    _, compilation, state, graph = _compile_recipe(
        case, recipe, {"palette.png": str(_image(tmp_path / "palette.png"))}, tmp_path / "recipe")
    assert state["request"]["prompt"] == preset.fields["prompt"]
    assert preset.fields["prompt"] in state["plan"]["resolved_job_view"]["prompt"]
    assert preset.fields["prompt"] in json.dumps(graph)
    assert compilation["provider_requirements"]["models"]
    assert tree_snapshot(case.root) == before


@pytest.mark.parametrize("mutation", ["none", "seed", "attempt"])
def test_native_worker_keeps_existing_custody_assertions_with_toolkits_installed(
        toolkit_case, toolkit_admitted_build, tmp_path, monkeypatch, mutation):
    """Existing real worker assertions, including pre-sampling refusal, unchanged."""
    case = toolkit_case
    toolkits._install(case)
    for pack_id in toolkits.TOOLKITS:
        assert toolkits._registry().resolve(toolkits.POINT, f"{pack_id}.recipe").pack == pack_id
    before = tree_snapshot(case.root)
    worker_control.test_machine_job_binds_rebuilt_h3_and_returned_output_to_current_admission(
        toolkit_admitted_build, tmp_path, monkeypatch, mutation)
    assert tree_snapshot(case.root) == before
    assert toolkits._installed_identity(case.root, toolkits.NKD) == case.nkd_receipt


def test_native_worker_refuses_changed_provider_snapshot(
        toolkit_case, toolkit_admitted_build, tmp_path, monkeypatch):
    """A different genuinely admitted snapshot cannot replace the controller's."""
    from astrid.core.generation import managed_preparation
    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.packs.h3_av.shared.contributions import host_provider_inputs

    case = toolkit_case
    removed = toolkits.TOOLKITS[0]
    original_run_job = worker_control.run_job
    observed = {}

    def mismatched_worker(*args, **kwargs):
        # This test-owned interception happens after the unchanged controller
        # has sealed its commitment. The worker still calls production run_job
        # and discovers the actual current group, with no supplied host facts.
        assert {row.id for row in host_provider_inputs(comfyui_facts()).contributions} == {
            f"{toolkits.NKD}.nkd", *(f"{pack}.recipe" for pack in toolkits.TOOLKITS)}
        install_group(source="", packs={}, packs_root=case.root, python_packages={}, remove=(removed,))
        observed["providers"] = {row.id for row in host_provider_inputs(comfyui_facts()).contributions}
        observed["collection"] = tree_snapshot(case.root)

        # A live inventory change alone cannot alter an already frozen handoff.
        # Build a second real admission, then substitute that valid snapshot
        # only on the worker side of the original controller's commitment.
        admitted_root, admitted_state = toolkit_admitted_build
        different = tmp_path / "different-admission"
        entries.build_entry(entries.find_entry("h3"), {
            "request": str(admitted_root.parent / "request.json"),
            "asset_map": {"source": str(admitted_root.parent / "source.mkv")},
        }, different)
        different_state = json.loads((different / "h3/build-state.json").read_text())
        different_snapshot = different_state["preparation"]["job"]["contribution_snapshot"]
        job = json.loads(Path(args[1]).read_text())
        handoff_path = Path(job["inputs"]["asset_map"]["__astrid_h3_prepared__"])
        handoff = json.loads(handoff_path.read_text())
        assert handoff["contribution_snapshot"] == admitted_state["preparation"]["job"]["contribution_snapshot"]
        assert different_snapshot["digest"] != handoff["contribution_snapshot"]["digest"]
        assert {row["id"] for row in different_snapshot["document"]["providers"]
                if row["provenance"]["pack"] != "h3_av"} == observed["providers"]
        handoff["contribution_snapshot"] = different_snapshot
        handoff_path.write_text(json.dumps(handoff))

        def forbidden(*_args, **_kwargs):
            pytest.fail("a mismatched admitted provider snapshot reached engine preparation")

        monkeypatch.setattr(managed_preparation.ManagedEnginePreparation, "prepare", forbidden)
        return original_run_job(*args, **kwargs)

    monkeypatch.setattr(worker_control, "run_job", mismatched_worker)
    with pytest.raises(ValueError, match="^H3 worker build differs from the admitted build commitment$"):
        worker_control.test_machine_job_binds_rebuilt_h3_and_returned_output_to_current_admission(
            toolkit_admitted_build, tmp_path, monkeypatch, "none")
    assert observed["providers"] == {f"{toolkits.NKD}.nkd", f"{toolkits.TOOLKITS[1]}.recipe"}
    assert tree_snapshot(case.root) == observed["collection"]
    assert toolkits._installed_identity(case.root, toolkits.NKD) == case.nkd_receipt
