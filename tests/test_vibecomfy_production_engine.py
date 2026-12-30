from __future__ import annotations

from tests.local_engine_stub import LOCAL_ENGINE_URL, local_engine_patch
import hashlib
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from astrid.packs.vibecomfy import production_engine


def test_execution_identity_digest_is_stable_and_model_bound() -> None:
    first = production_engine.execution_identity_digest(
        "model-a", "image/a", model_digest="sha256:" + "a" * 64
    )
    second = production_engine.execution_identity_digest(
        "model-b", "image/a", model_digest="sha256:" + "a" * 64
    )
    assert first != second
    assert first == production_engine.execution_identity_digest(
        "model-a", "image/a", model_digest="sha256:" + "a" * 64
    )


def test_session_identity_ignores_workflow_identity_but_binds_model_bytes() -> None:
    first = production_engine.session_identity_digest(
        "model-a", model_digest="sha256:" + "a" * 64
    )
    same_model_other_workflow = production_engine.session_identity_digest(
        "model-a", model_digest="sha256:" + "a" * 64
    )
    changed_model = production_engine.session_identity_digest(
        "model-b", model_digest="sha256:" + "a" * 64
    )
    changed_bytes = production_engine.session_identity_digest(
        "model-a", model_digest="sha256:" + "b" * 64
    )

    assert same_model_other_workflow == first
    assert changed_model != first
    assert changed_bytes != first


def test_session_identity_binds_verified_auxiliary_runtime_and_config_identity() -> None:
    base = {
        "verified_facts_digest": "sha256:" + "1" * 64,
        "runtime_instance_id": "runtime-a",
        "source_revision": "revision-a",
        "source_content_digest": "sha256:" + "2" * 64,
        "config_digest": "sha256:" + "3" * 64,
        "server_url": "http://gpu.example.test:8188",
    }
    first = production_engine.session_identity_digest(
        "model-a", model_digest="sha256:" + "a" * 64, required_identity=base
    )
    for field, changed in (
        ("verified_facts_digest", "sha256:" + "4" * 64),
        ("config_digest", "sha256:" + "5" * 64),
        ("source_content_digest", "sha256:" + "6" * 64),
        ("runtime_instance_id", "runtime-b"),
    ):
        candidate = dict(base)
        candidate[field] = changed
        assert production_engine.session_identity_digest(
            "model-a", model_digest="sha256:" + "a" * 64, required_identity=candidate
        ) != first


def test_loaded_workflow_session_requirements_include_auxiliary_assets_and_loader_settings() -> None:
    workflow = SimpleNamespace(
        metadata={
            "model_assets": [{"name": "vae.safetensors", "sha256": "a" * 64}],
            "comfy_configuration": {"cache_none": True},
            "loader_settings": {"dtype": "bf16"},
            "requirements": {"models": ["vae.safetensors"], "runtime": {"comfy_version": "==0.26.0"}},
        }
    )
    loaded = production_engine.LoadedWorkflow(
        resolved=SimpleNamespace(workflow=workflow),
        model_id="model-a",
        template_id="workflow-a",
        workflow_identity="workflow-a",
        workflow_revision="revision-a",
        workflow_content_digest="sha256:" + "b" * 64,
    )

    identity = production_engine.loaded_workflow_session_requirements(loaded)

    assert identity["model_id"] == "model-a"
    assert identity["resident_metadata"]["model_assets"][0]["name"] == "vae.safetensors"
    assert identity["resident_metadata"]["comfy_configuration"]["cache_none"] is True
    assert identity["resident_metadata"]["loader_settings"]["dtype"] == "bf16"


def test_loaded_identity_is_bound_to_canonical_metadata_and_content() -> None:
    base = production_engine.LoadedWorkflow(
        resolved=object(),
        model_id="model-a",
        template_id="image/a",
        workflow_identity="portrait",
        workflow_revision="revision-a",
        workflow_content_digest="sha256:" + "b" * 64,
    )
    changed = production_engine.LoadedWorkflow(
        resolved=object(),
        model_id=base.model_id,
        template_id=base.template_id,
        workflow_identity=base.workflow_identity,
        workflow_revision=base.workflow_revision,
        workflow_content_digest="sha256:" + "c" * 64,
    )

    assert production_engine.loaded_workflow_execution_identity(
        base
    ) != production_engine.loaded_workflow_execution_identity(changed)


def test_load_workflow_path_unions_ready_template_and_ui_canonicalization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ready = tmp_path / "ready.json"
    ready.write_text('{"template_id":"image/a","bindings":{}}', encoding="utf-8")
    ui = tmp_path / "ui.json"
    ui.write_text('{"nodes":[],"links":[]}', encoding="utf-8")
    ready_workflow = object()
    ui_workflow = object()
    ready_bundle = SimpleNamespace(
        workflow=SimpleNamespace(
            metadata={"ready_template": "image/a", "model_id": "model-a"}
        ),
        workflow_identity="ready-identity",
        revision_id="ready-revision",
        require_canonical_authority=Mock(),
    )
    ui_bundle = SimpleNamespace(
        workflow=SimpleNamespace(metadata={}),
        workflow_identity="ui-identity",
        revision_id="ui-revision",
        require_canonical_authority=Mock(),
    )
    monkeypatch.setattr(
        production_engine,
        "_load_workflow",
        Mock(return_value=ready_workflow),
    )
    canonicalize = Mock(return_value=(ui_workflow, None, {}))
    monkeypatch.setattr(production_engine, "_canonicalize_ui_workflow", canonicalize)
    monkeypatch.setattr(
        production_engine,
        "_canonical_bundle_value",
        lambda value: ready_bundle if value is ready_workflow else ui_bundle,
    )

    loaded_ready = production_engine.load_workflow_path(ready, tmp_path / "ready-scratch")
    loaded_ui = production_engine.load_workflow_path(ui, tmp_path / "ui-scratch")

    assert (loaded_ready.model_id, loaded_ready.template_id) == ("model-a", "image/a")
    assert loaded_ready.workflow_revision == "ready-revision"
    assert (loaded_ui.model_id, loaded_ui.template_id) == ("vibecomfy", "ui-identity")
    assert loaded_ui.workflow_revision == "ui-revision"
    assert loaded_ui.workflow_conversion_object_info_sha256 is None
    canonicalize.assert_called_once_with(ui.resolve(), {"nodes": [], "links": []}, (tmp_path / "ui-scratch").resolve(),
                                         schema_url="")


def test_canonical_bundle_compiles_through_single_production_boundary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    approved = object()
    bundle = SimpleNamespace(compile=Mock(return_value=approved))
    monkeypatch.setattr(production_engine, "_canonical_bundle_value", lambda _: bundle)

    assert production_engine._canonical_bundle(object()) == (approved, bundle)
    bundle.compile.assert_called_once_with()


def test_workflow_input_binding_validates_public_input_without_mutating_bundle() -> None:
    workflow = SimpleNamespace(inputs={"source_video": SimpleNamespace()})
    bundle = SimpleNamespace(workflow=workflow, require_canonical_authority=Mock())
    monkeypatch = pytest.MonkeyPatch()
    try:
        monkeypatch.setattr(production_engine, "_canonical_bundle_value", lambda _: bundle)
        assert production_engine._validate_workflow_input_bindings(
            bundle,
            {"source_video": "morpheus-speaking.mp4"},
        ) == {"source_video": "morpheus-speaking.mp4"}
    finally:
        monkeypatch.undo()


def test_run_workflow_path_rejects_execution_identity_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    workflow = tmp_path / "workflow.json"
    workflow.write_text('{"template_id":"image/a","bindings":{}}', encoding="utf-8")
    monkeypatch.setattr(
        production_engine,
        "load_workflow_path",
        lambda *_args, **_kwargs: production_engine.LoadedWorkflow(
            resolved=SimpleNamespace(metadata={}),
            model_id="model-a",
            template_id="image/a",
            workflow_identity="portrait",
            workflow_revision="revision-a",
            workflow_content_digest="sha256:" + "b" * 64,
        ),
    )
    with pytest.raises(
        production_engine.ProductionEngineError,
        match="execution identity changed",
    ):
        production_engine.run_workflow_path(
            workflow,
            tmp_path / "out",
            task_identity="task-1",
            expected_execution_identity="wrong",
        )


def test_run_executor_verifies_checkout_readiness_pair_and_selects_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    workflow = tmp_path / "workflow.json"
    workflow.write_text('{"template_id":"image/a","bindings":{}}', encoding="utf-8")
    output_root = tmp_path / "outputs"
    engine_output = output_root / "engine-output" / "image.png"
    engine_output.parent.mkdir(parents=True)
    engine_output.write_bytes(b"image")
    readiness = tmp_path / "readiness.json"
    readiness_bytes = json.dumps({"engine_identity": {}}).encode("utf-8")
    readiness.write_bytes(readiness_bytes)
    readiness_hash = "sha256:" + hashlib.sha256(readiness_bytes).hexdigest()

    def produce_managed_result(*args, **kwargs):
        _fixture_envelope, payload = _managed_result_fixture(tmp_path)
        payload["outputs"] = [{
            "producer_output_id": "vibecomfy:image:0",
            "output_port": "image",
            "ordinal": 0,
            "path": engine_output.relative_to(output_root).as_posix(),
            "media_type": "image/png",
            "bytes": engine_output.stat().st_size,
            "sha256": hashlib.sha256(engine_output.read_bytes()).hexdigest(),
        }]
        payload["attempt_id"] = kwargs["attempt_identity"]
        envelope = output_root / "managed-generation-result.json"
        envelope.write_text(json.dumps(payload), encoding="utf-8")
        production_engine._LAST_PRODUCTION_RESULT = production_engine.ProductionRunResult(
            outputs=(engine_output,),
            managed_generation_result_path=envelope,
            managed_generation_result=payload,
        )
        return (engine_output,)

    managed_run = Mock(side_effect=produce_managed_result)
    monkeypatch.setattr(production_engine, "run_workflow_path", managed_run)

    # Stand in for owned preparation while retaining the real producer dispatch and settlement.
    import astrid.core.generation.managed_preparation as managed_preparation
    from astrid.packs.vibecomfy import local_job

    def run_owned_action(workflow_path, out, *, task_identity, attempt_identity, align,
                         expected_execution_identity=None, **kwargs):
        return run._run_and_settle(
            workflow_path, out, task_identity=task_identity, attempt_identity=attempt_identity,
            align=align, execution_identity=expected_execution_identity or "-",
            comfy_url=LOCAL_ENGINE_URL, **kwargs,
        )

    def read_preparation(*, endpoint, execution_identity=None, **_kwargs):
        if endpoint != LOCAL_ENGINE_URL:
            return None
        return {"placement": "managed", "alignment": {"mode": "check"},
                "manifest": {"models": []}, "execution_identity": execution_identity}

    monkeypatch.setattr(local_job, "run_owned_action", run_owned_action)
    monkeypatch.setattr(managed_preparation, "read_preparation", read_preparation)

    with local_engine_patch():
        run._run_and_settle(
            workflow,
            output_root,
            task_identity="task-1",
            execution_identity="execution-1",
            readiness_profile_path=str(readiness),
            readiness_profile_hash=readiness_hash,
        )

    # The verified pair no longer selects the checkout route for a local run: the engine run is local_server.
    assert managed_run.call_args.kwargs["profile_id"] == "local_server"
    assert managed_run.call_args.kwargs["hc03_profile"] is None
    assert [path for path in output_root.rglob("*")
            if path.is_file() and path.read_bytes() == b"image"] == [
        output_root / "outputs" / "image.png",
    ]
    manifest = json.loads((output_root / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["outputs"][0]["content_hash"] == "sha256:" + hashlib.sha256(b"image").hexdigest()
    with pytest.raises(ValueError, match="must be supplied together"):
        run._run_and_settle(
            workflow,
            tmp_path / "pair-failure",
            task_identity="task-1",
            readiness_profile_path=str(readiness),
            readiness_profile_hash="-",
        )


def test_run_executor_rejects_outputs_outside_private_custody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    from astrid.pack_api import AstridValueError

    envelope, payload = _managed_result_fixture(tmp_path)
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"image")
    escaped = envelope.parent / "outputs" / "escaped.png"
    escaped.symlink_to(outside)
    payload["outputs"][0].update(
        path="outputs/escaped.png", media_type="image/png", bytes=outside.stat().st_size,
        sha256=hashlib.sha256(outside.read_bytes()).hexdigest(),
    )
    envelope.write_text(json.dumps(payload), encoding="utf-8")
    production = production_engine.ProductionRunResult(
        outputs=(escaped,), managed_generation_result_path=envelope,
        managed_generation_result=payload,
    )

    # Exercise the real envelope validator, before any host-owned output is staged.
    with pytest.raises(
        AstridValueError,
        match="managed-generation result failed validation:.*escapes the assigned staging directory",
    ):
        run._materialize_managed_generation_result(
            tmp_path / "outputs",
            production,
            task_identity="task-1",
            attempt_identity="attempt-1",
            workflow_path=tmp_path / "workflow.json",
        )


def _managed_result_fixture(tmp_path: Path, *, task_id: str = "task-1") -> tuple[Path, dict]:
    producer_root = tmp_path / "producer-run"
    output = producer_root / "outputs" / "final.mp4"
    output.parent.mkdir(parents=True)
    output.write_bytes(b"managed-video")
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    payload = {
        "schema_version": 1,
        "kind": "managed-generation-result.v1",
        "inputs": {"prompt": "generalized"},
        "outputs": [{
            "producer_output_id": "vibecomfy:video:0",
            "output_port": "video",
            "ordinal": 0,
            "path": "outputs/final.mp4",
            "media_type": "video/mp4",
            "bytes": output.stat().st_size,
            "sha256": digest,
        }],
        "created": "2026-09-21T12:00:00Z",
        "warnings": [],
        "task_id": task_id,
        "attempt_id": "attempt-1",
        "producer_run_id": "producer-1",
        "outcomes": {
            "execution": {"status": "succeeded"},
            "retrieval": {"status": "succeeded"},
            "verification": {"status": "succeeded"},
            "publication": {"status": "not_started"},
        },
        "evidence": {
            "producer": {"engine": {"name": "vibecomfy"}},
            "transport": {"location": {"opaque": True}},
        },
    }
    envelope = producer_root / "managed-generation-result.json"
    envelope.write_text(json.dumps(payload), encoding="utf-8")
    return envelope, payload


def test_managed_result_is_rebased_and_keeps_producer_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    envelope, payload = _managed_result_fixture(tmp_path)
    production = production_engine.ProductionRunResult(
        outputs=(envelope.parent / "outputs" / "final.mp4",),
        managed_generation_result_path=envelope,
        managed_generation_result=payload,
    )

    manifest = run._materialize_managed_generation_result(
        tmp_path / "host-spool",
        production,
        task_identity="task-1",
        workflow_path=tmp_path / "workflow.py",
    )

    output = manifest["outputs"][0]
    assert output["name"] == "vibecomfy_run"
    assert output["ordinal"] == 0
    assert output["output_port"] == "vibecomfy_run"
    assert output["producer"]["output_port"] == "video"
    assert output["producer"]["media_type"] == "video/mp4"
    assert output["content_hash"].startswith("sha256:")
    assert manifest["managed_generation_result_path"] == (
        "managed-generation/managed-generation-result.json"
    )
    assert manifest["managed_generation_result"]["outputs"][0]["path"] == (
        "outputs/final.mp4"
    )
    assert manifest["outputs"][0]["path"] == "outputs/final.mp4"
    receipt = next(item for item in manifest["outputs"] if item["name"] == "result_manifest")
    assert receipt["path"] == "outputs/managed-generation-result.json"
    assert receipt["media_type"] == "application/json"
    assert (tmp_path / "host-spool" / "outputs" / "final.mp4").read_bytes() == b"managed-video"
    assert (tmp_path / "host-spool" / "outputs" / "managed-generation-result.json").is_file()


@pytest.mark.parametrize("already_managed", [False, True])
def test_managed_result_leaves_one_output_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, already_managed: bool,
) -> None:
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    out = tmp_path / "out"
    envelope, payload = _managed_result_fixture(out)
    source = envelope.parent / payload["outputs"][0]["path"]
    original_bytes = source.read_bytes()
    original_stat = source.stat()
    output_root = envelope.parent if already_managed else out
    production = production_engine.ProductionRunResult(
        outputs=(source,), managed_generation_result_path=envelope,
        managed_generation_result=payload,
    )

    manifest = run._materialize_managed_generation_result(
        output_root, production, task_identity="task-1", attempt_identity="attempt-1",
        workflow_path=tmp_path / "workflow.py",
    )

    destination = output_root / "outputs" / "final.mp4"
    assert hashlib.sha256(destination.read_bytes()).hexdigest() == payload["outputs"][0]["sha256"]
    assert [path for path in out.rglob("*")
            if path.is_file() and path.read_bytes() == original_bytes] == [destination]
    assert (destination.stat().st_dev, destination.stat().st_ino) == (
        original_stat.st_dev, original_stat.st_ino,
    )
    assert destination.stat().st_nlink == 1
    assert not destination.is_symlink()
    rebased = manifest["managed_generation_result"]["outputs"]
    assert rebased == [{**payload["outputs"][0], "output_port": "vibecomfy_run"}]
    published = [row for row in manifest["outputs"] if row["role"] == "result"]
    assert published == [{
        "path": "outputs/final.mp4", "name": "vibecomfy_run",
        "output_port": "vibecomfy_run", "ordinal": 0, "role": "result", "is_primary": True,
        "content_hash": f"sha256:{payload['outputs'][0]['sha256']}",
        "bytes": len(original_bytes), "media_type": "video/mp4", "type": "file",
        "producer": {
            "output_port": "video", "producer_output_id": "vibecomfy:video:0",
            "media_type": "video/mp4", "producer_run_id": "producer-1",
        },
        "provenance": {
            "managed_generation_result": "managed-generation/managed-generation-result.json",
            "evidence_namespaces": ["producer", "transport"],
        },
    }]
    stored_manifest = json.loads((output_root / "manifest.json").read_text(encoding="utf-8"))
    assert stored_manifest["outputs"] == manifest["outputs"]


@pytest.mark.parametrize(("kind", "message"), [
    ("symlink", "not a regular file"),
    ("directory", "is a directory"),
    ("outside", "must be a contained relative path"),
])
def test_managed_result_refuses_invalid_output_before_moving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, message: str,
) -> None:
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    envelope, payload = _managed_result_fixture(tmp_path)
    source = envelope.parent / payload["outputs"][0]["path"]
    if kind == "symlink":
        target = source.with_name("regular.mp4")
        source.rename(target)
        source.symlink_to(target)
    elif kind == "directory":
        source.unlink()
        source.mkdir()
    else:
        source.rename(tmp_path / "outside.mp4")
        payload["outputs"][0]["path"] = "../outside.mp4"
    envelope.write_text(json.dumps(payload), encoding="utf-8")
    production = production_engine.ProductionRunResult(
        outputs=(source,), managed_generation_result_path=envelope,
        managed_generation_result=payload,
    )

    with pytest.raises(ValueError, match=message):
        run._materialize_managed_generation_result(
            tmp_path / "out", production, task_identity="task-1", attempt_identity="attempt-1",
            workflow_path=tmp_path / "workflow.py",
        )
    assert not (tmp_path / "out" / "manifest.json").exists()


@pytest.mark.parametrize("symlink", [False, True])
def test_managed_result_refuses_destination_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, symlink: bool,
) -> None:
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    envelope, payload = _managed_result_fixture(tmp_path)
    source = envelope.parent / payload["outputs"][0]["path"]
    destination = tmp_path / "out" / "outputs" / source.name
    destination.parent.mkdir(parents=True)
    if symlink:
        destination.symlink_to(source)
    else:
        destination.write_bytes(b"existing output")
    original_stat = destination.lstat()
    production = production_engine.ProductionRunResult(
        outputs=(source,), managed_generation_result_path=envelope,
        managed_generation_result=payload,
    )

    with pytest.raises(ValueError, match="managed output destination collides"):
        run._materialize_managed_generation_result(
            tmp_path / "out", production, task_identity="task-1", attempt_identity="attempt-1",
            workflow_path=tmp_path / "workflow.py",
        )
    assert destination.lstat() == original_stat
    assert source.read_bytes() == b"managed-video"


@pytest.mark.parametrize("failure", ["collision", "move"])
def test_managed_result_preserves_both_outputs_on_second_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str,
) -> None:
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    envelope, payload = _managed_result_fixture(tmp_path)
    first = envelope.parent / payload["outputs"][0]["path"]
    second = first.with_name("preview.mp4")
    second.write_bytes(b"preview-video")
    payload["outputs"].append({
        **payload["outputs"][0], "producer_output_id": "vibecomfy:video:1", "ordinal": 1,
        "path": "outputs/preview.mp4", "bytes": second.stat().st_size,
        "sha256": hashlib.sha256(second.read_bytes()).hexdigest(),
    })
    envelope.write_text(json.dumps(payload), encoding="utf-8")
    original_envelope = envelope.read_bytes()
    sources = (first, second)
    identities = [path.stat() for path in sources]
    production = production_engine.ProductionRunResult(
        outputs=sources, managed_generation_result_path=envelope, managed_generation_result=payload,
    )
    spool = tmp_path / "host-spool"
    outputs = spool / "outputs"
    outputs.mkdir(parents=True)
    conflict = outputs / second.name
    if failure == "collision":
        conflict.write_bytes(b"existing output")

    def materialize():
        return run._materialize_managed_generation_result(
            spool, production, task_identity="task-1", attempt_identity="attempt-1",
            workflow_path=tmp_path / "workflow.py",
        )

    replace = Path.replace
    attempted = []

    def checked_replace(source, destination):
        if source in sources:
            attempted.append(source)
            if failure == "move" and source == second:
                raise OSError("second move failed")
        return replace(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", checked_replace)
        if failure == "collision":
            with pytest.raises(ValueError, match="managed output destination collides"):
                materialize()
            assert attempted == []
            assert conflict.read_bytes() == b"existing output"
            conflict.unlink()
        else:
            with pytest.raises(OSError, match="second move failed"):
                materialize()
            assert attempted == [first, second]

    assert not any(path.is_file() for path in spool.rglob("*"))
    assert envelope.read_bytes() == original_envelope
    for source, original in zip(sources, identities, strict=True):
        assert source.stat().st_ino == original.st_ino
        assert source.stat().st_nlink == 1

    # A fresh validation and transfer of the same envelope must still work.
    manifest = materialize()
    assert [row["path"] for row in manifest["outputs"] if row["role"] == "result"] == [
        "outputs/final.mp4", "outputs/preview.mp4",
    ]
    for source, original in zip(sources, identities, strict=True):
        assert not source.exists()
        destination = outputs / source.name
        assert destination.stat().st_ino == original.st_ino
        assert destination.stat().st_nlink == 1


def test_managed_result_from_previous_attempt_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    envelope, payload = _managed_result_fixture(tmp_path)
    production = production_engine.ProductionRunResult(
        outputs=(),
        managed_generation_result_path=envelope,
        managed_generation_result=payload,
    )

    with pytest.raises(ValueError, match="attempt_id"):
        run._materialize_managed_generation_result(
            tmp_path / "host-spool",
            production,
            task_identity="task-1",
            attempt_identity="attempt-2",
            workflow_path=tmp_path / "workflow.py",
        )


@pytest.mark.parametrize("mutation", [
    lambda payload: payload.update({"task_id": "stale-task"}),
    lambda payload: payload["outputs"][0].update({"sha256": "0" * 64}),
    lambda payload: payload["outcomes"]["verification"].update({"status": "failed"}),
])
def test_managed_result_invalid_or_late_completion_fails_closed(
    tmp_path: Path, mutation, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    envelope, payload = _managed_result_fixture(tmp_path)
    mutation(payload)
    envelope.write_text(json.dumps(payload), encoding="utf-8")
    production = production_engine.ProductionRunResult(
        outputs=(),
        managed_generation_result_path=envelope,
        managed_generation_result=payload,
    )

    with pytest.raises(ValueError, match="managed-generation result"):
        run._materialize_managed_generation_result(
            tmp_path / "host-spool",
            production,
            task_identity="task-1",
            workflow_path=tmp_path / "workflow.py",
        )


@pytest.mark.parametrize("extra", [
    {"source_video": "source.mp4"},
    {"readiness_profile_path": "/unused/profile.json", "readiness_profile_hash": "sha256:unused"},
])
def test_local_server_rejects_incompatible_modes_before_execution(tmp_path, monkeypatch, extra):
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    action = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    with pytest.raises(ValueError, match="readiness profile or source_video"):
        action._run_and_settle(
            tmp_path / "workflow.json", tmp_path / "attempt" / "outputs",
            task_identity="task-1", comfy_url="http://localhost:43217", **extra,
        )


def test_local_server_mode_selection_canonicalizes_url_and_requires_managed_result(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    action = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    run = Mock(return_value=production_engine.ProductionRunResult(outputs=()))
    monkeypatch.setattr(production_engine, "run_workflow_result_path", run)
    from astrid.core.generation import entries
    probed = []  # nothing listens on this port: the engine probe is a double here (real in test_local_run_site)
    # The instance run() resolves, not its class: tests that stub this cached engine's probe leave an
    # instance attribute behind on undo, which would shadow a class-level double.
    monkeypatch.setattr(entries.engine_table()["comfyui"], "probe",
                        lambda endpoint, timeout=5.0: probed.append(endpoint) or {"ready": True, "endpoint": endpoint})
    with pytest.raises(ValueError, match="managed_generation_result_path"):
        action._run_and_settle(
            tmp_path / "workflow.json", tmp_path / "attempt" / "outputs",
            task_identity="task-1", comfy_url="http://localhost:43217",
        )
    assert probed == ["http://127.0.0.1:43217"]
    assert run.call_args.kwargs["profile_id"] == "local_server"
    assert run.call_args.kwargs["comfy_url"] == "http://127.0.0.1:43217"
    assert "comfy_output_dir" not in run.call_args.kwargs


def test_unknown_workflow_input_lists_valid_names(monkeypatch):
    bundle = SimpleNamespace(workflow=SimpleNamespace(inputs={"seed": SimpleNamespace(), "prompt": SimpleNamespace()}))
    monkeypatch.setattr(production_engine, "_canonical_bundle_value", lambda _: bundle)
    with pytest.raises(production_engine.ProductionEngineError, match="valid inputs: prompt, seed"):
        production_engine._validate_workflow_input_bindings(bundle, {"typo": "value"})


def test_local_server_failure_has_runnable_discovery_hint(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    action = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    workflow = tmp_path / "workflow.json"
    workflow.write_text("{}")
    monkeypatch.setattr(
        action, "_run_and_settle",
        Mock(side_effect=production_engine.ProductionEngineError("missing nodes: MissingNode")),
    )

    assert action.main([
        "run", str(workflow), "--out", str(tmp_path / "out"),
        "--comfy-url", "http://127.0.0.1:8188",
    ]) == 1

    error = capsys.readouterr().err
    assert "missing nodes: MissingNode" in error
    # R4.1: the runnable hint on an installed Astrid is the launcher's generate scan
    assert "recovery: astrid generate scan" in error
    assert "astrid executors" not in error


def test_generated_outputs_are_named_after_the_users_save_prefix():
    # local_server_bundle turns SaveVideo's "astrid/fasth3_t2v" into
    # "astrid/fasth3_t2v_astrid_<attempt>"; ComfyUI adds "_00001_".
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    taken = {"managed-generation-result.json"}
    name = run._friendly_output_name
    assert name("fasth3_t2v_astrid_b1b970705073424b_00001_.mp4", "SaveVideo", taken) == "fasth3_t2v.mp4"
    assert name("fasth3_t2v_astrid_b1b970705073424b_00002_.mp4", "SaveVideo", taken) == "fasth3_t2v-2.mp4"
    assert name("_astrid_b1b97070_00001_.png", "SaveImage", taken) == "SaveImage.png"
    assert name("lantern scene (v2)_00003_.MP4", "SaveVideo", taken) == "lantern_scene_v2.mp4"
    assert name("managed-generation-result.json", "x", taken) == "managed-generation-result-2.json"


@pytest.mark.parametrize("with_sibling", [False, True])
def test_hook_output_keeps_verified_container(tmp_path, monkeypatch, with_sibling):
    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    envelope, payload = _managed_result_fixture(tmp_path)
    first = payload["outputs"][0]
    first["path"] = "outputs/shot.mp4"
    (envelope.parent / "outputs/final.mp4").rename(envelope.parent / first["path"])
    sibling = b"original Matroska output"
    if with_sibling:
        (envelope.parent / "outputs/shot.mkv").write_bytes(sibling)
        payload["outputs"].append({
            **first, "producer_output_id": "vibecomfy:video:1", "ordinal": 1,
            "path": "outputs/shot.mkv", "media_type": "video/x-matroska",
            "bytes": len(sibling), "sha256": hashlib.sha256(sibling).hexdigest(),
        })
    envelope.write_text(json.dumps(payload), encoding="utf-8")
    production = production_engine.ProductionRunResult(
        outputs=tuple(envelope.parent / row["path"] for row in payload["outputs"]),
        managed_generation_result_path=envelope, managed_generation_result=payload,
    )
    candidate = tmp_path / "composed.mkv"
    candidate.write_bytes(b"verified candidate")
    spool = tmp_path / "spool"
    manifest = run._materialize_managed_generation_result(
        spool, production, task_identity="task-1", workflow_path=tmp_path / "workflow.py",
        after_outputs=lambda paths: [candidate, *paths[1:]],
    )
    expected = [("outputs/shot.mkv", candidate.read_bytes())]
    if with_sibling:
        expected = [("outputs/shot-2.mkv", candidate.read_bytes()), ("outputs/shot.mkv", sibling)]
    published_outputs = [row for row in manifest["outputs"] if row["role"] == "result"]
    for row, published, (path, data) in zip(
        manifest["managed_generation_result"]["outputs"], published_outputs, expected, strict=True,
    ):
        assert row["path"] == published["path"] == path
        assert row["media_type"] == "video/x-matroska"
        assert (spool / path).read_bytes() == data
        digest = hashlib.sha256(data).hexdigest()
        assert row["sha256"] == digest
        assert published["content_hash"] == f"sha256:{digest}"
        assert row["bytes"] == len(data)


@pytest.mark.parametrize("system_type", ["video/matroska", "video/x-matroska"])
def test_hook_matroska_type_is_independent_of_system_mime_alias(tmp_path, monkeypatch, system_type):
    import mimetypes

    original_guess = mimetypes.guess_type

    def system_guess(url, *args, **kwargs):
        if str(url).endswith(".mkv"):
            return system_type, None
        return original_guess(url, *args, **kwargs)

    monkeypatch.setattr(mimetypes, "guess_type", system_guess)
    # The sibling exercises preservation of the producer's verified type while
    # the first output exercises the hook replacement and suffix change.
    test_hook_output_keeps_verified_container(tmp_path, monkeypatch, True)


@pytest.mark.parametrize(
    ("suffix", "expected"),
    [
        (".mkv", "video/x-matroska"),
        (".mp4", "video/mp4"),
        (".mov", "video/quicktime"),
        (".webm", "video/webm"),
        (".wav", "audio/wav"),
        (".png", "image/png"),
        (".jpg", "image/jpeg"),
    ],
)
def test_hook_output_media_type_uses_fixed_astrid_media_table(
    tmp_path, monkeypatch, suffix, expected,
):
    import mimetypes

    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    envelope, payload = _managed_result_fixture(tmp_path)
    first = payload["outputs"][0]
    first["path"] = "outputs/shot.avi"
    (envelope.parent / "outputs/final.mp4").rename(envelope.parent / first["path"])
    envelope.write_text(json.dumps(payload), encoding="utf-8")
    production = production_engine.ProductionRunResult(
        outputs=tuple(envelope.parent / row["path"] for row in payload["outputs"]),
        managed_generation_result_path=envelope, managed_generation_result=payload,
    )
    candidate = tmp_path / f"composed{suffix}"
    candidate.write_bytes(b"hook output")
    monkeypatch.setattr(
        mimetypes, "guess_type", lambda *_args, **_kwargs: ("application/x-conflicting-host", None),
    )

    manifest = run._materialize_managed_generation_result(
        tmp_path / "spool", production, task_identity="task-1",
        workflow_path=tmp_path / "workflow.py",
        after_outputs=lambda paths: [candidate, *paths[1:]],
    )

    row = manifest["managed_generation_result"]["outputs"][0]
    assert Path(row["path"]).suffix == suffix
    assert row["media_type"] == expected


@pytest.mark.parametrize(
    ("platform_type", "expected"),
    [
        ("application/x-platform-fallback", "application/x-platform-fallback"),
        (None, "application/octet-stream"),
    ],
)
def test_hook_output_media_type_falls_back_outside_astrid_media_table(
    tmp_path, monkeypatch, platform_type, expected,
):
    import mimetypes

    monkeypatch.setenv("ASTRID_INTERNAL_INVOCATION", "1")
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    envelope, payload = _managed_result_fixture(tmp_path)
    first = payload["outputs"][0]
    first["path"] = "outputs/shot.avi"
    (envelope.parent / "outputs/final.mp4").rename(envelope.parent / first["path"])
    envelope.write_text(json.dumps(payload), encoding="utf-8")
    production = production_engine.ProductionRunResult(
        outputs=tuple(envelope.parent / row["path"] for row in payload["outputs"]),
        managed_generation_result_path=envelope, managed_generation_result=payload,
    )
    candidate = tmp_path / "composed.unlisted"
    candidate.write_bytes(b"hook output")
    monkeypatch.setattr(mimetypes, "guess_type", lambda *_args, **_kwargs: (platform_type, None))

    manifest = run._materialize_managed_generation_result(
        tmp_path / "spool", production, task_identity="task-1",
        workflow_path=tmp_path / "workflow.py",
        after_outputs=lambda paths: [candidate, *paths[1:]],
    )

    row = manifest["managed_generation_result"]["outputs"][0]
    assert row["media_type"] == expected
