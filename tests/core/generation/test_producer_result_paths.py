"""Producer evidence must cross the strict harvesting boundary after staging."""
import importlib

import pytest

from astrid.core.generation import producer_result
from tests.test_producer_evidence_f06 import _evidence_reference, _managed_payload, _write_production


@pytest.mark.parametrize("workflow_name", ["submitted.json", "workflow.py"])
@pytest.mark.parametrize("run_directory", [".", ".vibecomfy-runtime/out/runs/native-1"])
def test_harvest_retained_source_from_outside_producer_root(tmp_path, monkeypatch, workflow_name, run_directory):
    submitted = tmp_path / "entry"
    submitted.mkdir()
    workflow = submitted / workflow_name
    source = workflow.with_name("source.json") if workflow.suffix == ".py" else workflow
    original = b'{ "prompt": "original source" }\r\n'
    source.write_bytes(original)
    if workflow.suffix == ".py":
        workflow.write_text("# converted workflow; original bytes live in source.json\n")
    destination = tmp_path / "producer"
    producer_root = destination / run_directory
    payload = _managed_payload(producer_root)
    payload["inputs"].pop("source")
    payload["inputs"].pop("effective_settings")
    payload["evidence"]["producer"]["runtime"] = {"approved_projection": {}}
    production = _write_production(producer_root, payload)
    retained = producer_result.source_input_ref(workflow, destination)
    source.unlink()
    # Compilation is outside this boundary; supply its exact bytes at the
    # existing approval seam without requiring VibeComfy on the CPU host.
    monkeypatch.setattr(producer_result, "_projection", lambda runtime: object())
    def stage_settings(record, root):
        return _evidence_reference(root, "effective-settings.json", "effective-settings.json", b'{"seed":7}\n')
    monkeypatch.setattr(producer_result, "stage_executed_settings", stage_settings)
    production = producer_result.complete_producer_result(
        production, destination, task_id="task-1", attempt_id="attempt-1", source=retained,
    )

    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    host_root = tmp_path / "host"
    manifest = run._materialize_managed_generation_result(
        host_root, production, task_identity="task-1", attempt_identity="attempt-1",
        workflow_path=workflow,
    )

    reference = manifest["managed_generation_result"]["inputs"]["source"]
    assert "path" not in reference
    assert reference["sha256"] == retained["sha256"]
    assert reference["bytes"] == len(original)
    assert reference["filename"] == source.name
    evidence = host_root / "outputs" / f"evidence-source-{source.name}"
    assert evidence.read_bytes() == original
    assert any(row["content_hash"] == reference["object_id"] for row in manifest["outputs"])


@pytest.mark.parametrize("run_directory", [".", ".vibecomfy-runtime/out/runs/native-1"])
def test_bind_settings_inside_native_receipt_root(tmp_path, run_directory):
    destination = tmp_path / "producer"
    producer_root = destination / run_directory
    payload = _managed_payload(producer_root)
    payload["inputs"].pop("effective_settings")
    production = _write_production(producer_root, payload)
    data = b'{"seed":7}\n'
    settings = _evidence_reference(destination, "effective-settings.json", "effective-settings.json", data)

    producer_result.bind_executed_settings(
        production, settings, task_id="task-1", attempt_id="attempt-1", staging_root=destination,
    )
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    host_root = tmp_path / "host"
    manifest = run._materialize_managed_generation_result(
        host_root, production, task_identity="task-1", attempt_identity="attempt-1",
        workflow_path=tmp_path / "absent.py",
    )
    reference = manifest["managed_generation_result"]["inputs"]["effective_settings"]
    assert "path" not in reference
    assert reference["sha256"] == settings["sha256"]
    assert (host_root / "outputs" / "evidence-effective_settings-effective-settings.json").read_bytes() == data


def test_after_outputs_replaces_the_output_before_its_digest_is_recorded(tmp_path):
    """The seam h3's composed candidate uses: after the outputs are copied, before they are sealed."""
    import hashlib
    destination = tmp_path / "producer"
    payload = _managed_payload(destination)
    payload["evidence"]["producer"]["secret"] = "SENSITIVE_SENTINEL"
    production = _write_production(destination, payload)
    settings = _evidence_reference(destination, "effective-settings.json", "effective-settings.json", b'{"seed":7}\n')
    producer_result.bind_executed_settings(
        production, settings, task_id="task-1", attempt_id="attempt-1", staging_root=destination)
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    candidate = tmp_path / "candidate.bin"
    candidate.write_bytes(b"composed candidate")
    seen = []

    def after_outputs(paths):
        seen.append([path.read_bytes() for path in paths])
        return type("HookOutput", (list,), {})([candidate, *paths[1:]])

    def opted_after_outputs(paths):
        produced = after_outputs(paths)
        produced.producer_evidence = {"view": {"request_digest": "b" * 64,
                                                "token": "public-token-field",
                                                "secret": "public-secret-field"}}
        return produced

    opted_after_outputs.producer_evidence = {"capability": "fixture.view.v1", "max_bytes": 4096}

    host_root = tmp_path / "host"
    manifest = run._materialize_managed_generation_result(
        host_root, production, task_identity="task-1", attempt_identity="attempt-1",
        workflow_path=tmp_path / "absent.py", after_outputs=opted_after_outputs)
    assert manifest["producer_hook_evidence_required"] == opted_after_outputs.producer_evidence
    first = manifest["managed_generation_result"]["outputs"][0]
    assert seen and seen[0][0] != b"composed candidate"  # the hook saw the producer's file first
    assert (host_root / first["path"]).read_bytes() == b"composed candidate"
    assert first["sha256"] == hashlib.sha256(b"composed candidate").hexdigest()
    assert first["bytes"] == len(b"composed candidate")
    producer = manifest["managed_generation_result"]["evidence"]["producer"]
    assert "secret" not in producer
    assert "SENSITIVE_SENTINEL" not in str(manifest)
    assert producer["workflow_hook_evidence_required"] == opted_after_outputs.producer_evidence
    assert producer["workflow_hook_evidence"]["capability"] == "fixture.view.v1"
    assert producer["workflow_hook_evidence"]["authority"]["primary_output_sha256"] == first["sha256"]
    assert producer["workflow_hook_evidence"]["value"] == {"view": {
        "request_digest": "b" * 64, "token": "public-token-field", "secret": "public-secret-field"}}


def test_after_outputs_refuses_an_inventory_only_result(tmp_path, steerable_motion_host):
    """No managed result to seal: a requested after_outputs hook fails closed instead of being skipped."""
    import json
    import pytest
    from astrid.core.contracts.errors import AstridValueError
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    spec = json.dumps({"entry": "h3", "job_dir": str(tmp_path), "inputs": {}, "files": {}})
    with pytest.raises(AstridValueError, match="after_outputs requires a managed generation result"):
        run._refuse_unsealed_hook(spec)
    run._refuse_unsealed_hook("{}")  # no hook requested: nothing to refuse


# --- one public constructor, normalized once, through managed copy-back -------------------

CONTRACT = {"capability": "fixture.view.v1", "max_bytes": 4096}
VIEW = {"view": {"branch": True}}


def _settled_production(tmp_path):
    destination = tmp_path / "producer"
    production = _write_production(destination, _managed_payload(destination))
    settings = _evidence_reference(destination, "effective-settings.json", "effective-settings.json", b'{"seed":7}\n')
    producer_result.bind_executed_settings(
        production, settings, task_id="task-1", attempt_id="attempt-1", staging_root=destination)
    return production


def _copy_back(tmp_path, hook, contract=CONTRACT):
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    if contract is not None:
        hook.producer_evidence = contract
    return run._materialize_managed_generation_result(
        tmp_path / "host", _settled_production(tmp_path), task_identity="task-1",
        attempt_identity="attempt-1", workflow_path=tmp_path / "absent.py", after_outputs=hook)


def _public(replacement, evidence=VIEW, **extra):
    from astrid.core.generation.workflows import HookResult
    return lambda paths: HookResult(outputs=(str(replacement), *map(str, paths[1:])), evidence=evidence, **extra)


def _v1(replacement, evidence=VIEW):
    """The legacy shape: a list subclass carrying the evidence as an attribute (H3's)."""
    def hook(paths):
        produced = type("V1Outputs", (list,), {})([replacement, *paths[1:]])
        produced.producer_evidence = evidence
        return produced
    return hook


@pytest.mark.parametrize("shape", [_public, _v1], ids=["public-hook-result", "v1-list"])
def test_both_result_shapes_seal_the_actual_replacement_and_attempt(tmp_path, shape):
    import hashlib
    from astrid.core.generation.workflows import validate_hook_evidence
    replacement = tmp_path / "scratch" / "composed.bin"
    replacement.parent.mkdir()
    replacement.write_bytes(b"composed by the hook")
    manifest = _copy_back(tmp_path, shape(replacement))
    replacement.unlink()  # the hook's scratch is gone; only managed custody remains
    first = manifest["managed_generation_result"]["outputs"][0]
    digest = hashlib.sha256(b"composed by the hook").hexdigest()
    assert (tmp_path / "host" / first["path"]).read_bytes() == b"composed by the hook"
    assert first["sha256"] == digest
    sealed = manifest["managed_generation_result"]["evidence"]["producer"]["workflow_hook_evidence"]
    assert sealed["authority"] == {"task_id": "task-1", "attempt_id": "attempt-1",
                                   "primary_output_sha256": digest}
    assert validate_hook_evidence(sealed, capability=CONTRACT["capability"], max_bytes=CONTRACT["max_bytes"],
                                  authority=sealed["authority"]) == sealed
    altered = {**sealed, "value": {"view": {"branch": False}}}
    with pytest.raises(ValueError, match="digest or byte count is invalid"):
        validate_hook_evidence(altered, capability=CONTRACT["capability"], max_bytes=CONTRACT["max_bytes"],
                               authority=sealed["authority"])


def test_public_hook_result_carries_build_commitments(tmp_path):
    replacement = tmp_path / "composed.bin"
    replacement.write_bytes(b"composed")
    commitment = {"version": 1, "namespace": "fixture.build", "computed_digest": "sha256:" + "a" * 64,
                  "task_id": "task-1", "attempt_id": "attempt-1", "output_role": "vibecomfy_run:0"}
    manifest = _copy_back(tmp_path, _public(replacement, build_commitments={"vibecomfy_run:0": commitment}))
    assert manifest["managed_generation_result"]["outputs"][0]["sha256"]
    stale = {**commitment, "attempt_id": "attempt-0"}
    from astrid.core.contracts.errors import AstridValueError
    with pytest.raises(AstridValueError):
        _copy_back(tmp_path / "stale", _public(replacement, build_commitments={"vibecomfy_run:0": stale}))


@pytest.mark.parametrize("case", ["wrong_count", "missing", "undeclared", "oversized", "not_a_result",
                                  "outputs_not_paths", "evidence_not_mapping"])
def test_invalid_hook_results_fail_closed(tmp_path, case):
    from astrid.core.contracts.errors import AstridValueError
    from astrid.core.generation.workflows import HookResult
    replacement = tmp_path / "composed.bin"
    replacement.write_bytes(b"composed")
    contract = CONTRACT
    hook = _public(replacement)
    match = None
    if case == "wrong_count":
        hook = lambda paths: HookResult(outputs=(str(replacement), str(replacement)), evidence=VIEW)  # noqa: E731
        match = "one file per output"
    elif case == "missing":
        hook, match = _public(replacement, evidence=None), "omitted producer evidence"
    elif case == "undeclared":
        contract, match = None, "without an entry opt-in"
    elif case == "oversized":
        hook, match = _public(replacement, evidence={"view": "x" * 5000}), "exceeds its"
    elif case == "not_a_result":
        hook, match = (lambda paths: {"outputs": [str(replacement)]}), "HookResult or a list"  # noqa: E731
    elif case == "outputs_not_paths":
        hook = lambda paths: HookResult(outputs=(3,), evidence=VIEW)  # noqa: E731
        match = "sequence of file paths"
    elif case == "evidence_not_mapping":
        hook, match = _public(replacement, evidence=["not", "a", "mapping"]), "evidence must be a mapping"
    with pytest.raises(AstridValueError, match=match):
        _copy_back(tmp_path, hook, contract)
