"""A baked launch env prepares the sealed image instead of installing a managed engine."""
from __future__ import annotations

import hashlib
import json
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation import (
    baked_preparation,
    engine_preparation,
    managed_preparation,
    preflight,
    target_inventory,
)
from astrid.core.generation.engine_contracts import IntegrityError
from astrid.core.generation.managed_preparation import digest
from astrid.packs.vibecomfy import local_job, production_engine
from astrid.packs.vibecomfy.actions.run import run as action

END_POINT = "http://127.0.0.1:41888"


def _comfy_root(tmp_path):
    root = tmp_path / "runtime" / "ComfyUI"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _models_root(tmp_path):
    root = tmp_path / "models"
    root.mkdir(exist_ok=True)
    return root


def _manifest(tmp_path):
    return baked_preparation.write_baked_manifest(
        tmp_path / "baked.json", comfy_root=_comfy_root(tmp_path), models_root=_models_root(tmp_path),
        port=41888, argv=[sys.executable, "-c", "import time; time.sleep(120)"],
        required_nodes=["Present"])


def _forge(tmp_path, mutate, *, reseal=True):
    """A manifest tampered outside its seal; re-sealed only for the rules a seal cannot express."""
    body = json.loads(_manifest(tmp_path).read_text(encoding="utf-8"))
    mutate(body)
    if reseal:
        body["bundle_sha256"] = digest({key: value for key, value in body.items()
                                        if key != "bundle_sha256"})
    forged = tmp_path / "forged.json"
    forged.write_text(json.dumps(body), encoding="utf-8")
    return forged


def _workflow(tmp_path):
    workflow = tmp_path / "workflow.py"
    workflow.write_text("pass", encoding="utf-8")
    workflow.with_suffix(".vibe.json").write_text("{}", encoding="utf-8")
    workflow.with_name("source.json").write_text("{}", encoding="utf-8")
    return workflow


def _stub_loading(monkeypatch):
    """The staged-workflow seams the pod path uses, so only preparation is under test."""
    monkeypatch.setattr(production_engine, "load_workflow_path",
                        lambda *args: SimpleNamespace(resolved=object()))
    monkeypatch.setattr(production_engine, "_canonical_bundle_value",
                        lambda value: SimpleNamespace(workflow=object()))
    monkeypatch.setattr(production_engine, "loaded_workflow_execution_identity", lambda value: "identity")


def _recording_scope(seen):
    @contextmanager
    def scope(report):
        seen["scope"] = report
        yield

    return scope


def test_baked_launch_prepares_the_image_without_bypassing_alignment(tmp_path, monkeypatch):
    workflow = _workflow(tmp_path)
    manifest = _manifest(tmp_path)
    monkeypatch.setenv(engine_preparation.PREPARATION_ENV, engine_preparation.BAKED)
    monkeypatch.setenv(engine_preparation.BAKED_MANIFEST_ENV, str(manifest))
    report = {"schema": managed_preparation.SCHEMA, "endpoint": END_POINT}
    seen = {}

    class Preparation:
        root = str(_comfy_root(tmp_path))
        recipe = SimpleNamespace(engine="comfyui", start=SimpleNamespace(port=41888))
        report = None

        def __init__(self, **kwargs):
            seen["init"] = kwargs

        def prepare(self, workflow_path, *, execution_identity, inputs, canonical_workflow, input_digests):
            seen["prepared"] = (workflow_path, execution_identity, dict(input_digests))
            self.report = report
            return report

        def close(self, **kwargs):
            seen["closed"] = kwargs

    monkeypatch.setattr(baked_preparation, "BakedEnginePreparation", Preparation)
    monkeypatch.setattr(managed_preparation, "preparation_scope", _recording_scope(seen))
    _stub_loading(monkeypatch)

    def execute(*args, **kwargs):
        seen["execution"] = (kwargs["align"], kwargs["comfy_url"], target_inventory.POD_ALIGN.get())
        out = Path(args[1])
        payload = b"baked-output"
        (out / "artifacts").mkdir(parents=True, exist_ok=True)
        (out / "artifacts" / "clip.mp4").write_bytes(payload)
        return {
            "schema_version": 2, "kind": "vibecomfy.run", "inputs": {"workflow": str(args[0])},
            # A real run's manifest declares every output's digest and size; the local
            # receipt records those declarations without re-reading the bytes (RS1.12).
            "outputs": [{"path": "artifacts/clip.mp4", "name": "vibecomfy_run", "ordinal": 0,
                         "role": "result", "is_primary": True,
                         "content_hash": "sha256:" + hashlib.sha256(payload).hexdigest(),
                         "bytes": len(payload)}],
            "created": "2026-01-01T00:00:00+00:00", "warnings": [],
        }

    monkeypatch.setattr(action, "_run_and_settle", execute)
    result = local_job.run_owned_action(workflow, tmp_path / "out", task_identity="task",
                                       attempt_identity="attempt", align="check")
    receipt = result.pop("execution_receipt")
    assert result["outputs"][0]["path"] == "artifacts/clip.mp4"
    assert receipt["transport"] == "local" and receipt["outcome"] == "settled"
    assert receipt["outputs"] == [{
        "path": "artifacts/clip.mp4",
        "content_digest": "sha256:" + hashlib.sha256(b"baked-output").hexdigest(),
        "size_bytes": len(b"baked-output"),
    }]
    assert seen["init"]["mode"] == "check"
    assert seen["prepared"][0].name == "workflow.py" and seen["prepared"][1] == "identity"
    assert set(seen["prepared"][2]) == {"python", "companion", "source"}
    # The attempt runs against the prepared endpoint under the admitted align mode: no trust bypass.
    assert seen["execution"] == ("check", END_POINT, "check")
    assert seen["scope"] is report
    assert seen["closed"]["worker_drained"] is True
    assert not list(tmp_path.glob("astrid-pod-preparation-*"))


def test_unknown_preparation_kind_refuses_the_run(tmp_path, monkeypatch):
    workflow = _workflow(tmp_path)
    monkeypatch.setenv(engine_preparation.PREPARATION_ENV, "modal")
    _stub_loading(monkeypatch)
    monkeypatch.setattr(action, "_run_and_settle",
                        lambda *args, **kwargs: pytest.fail("an unknown kind must never reach execution"))
    with pytest.raises(ValueError, match="unknown engine preparation kind"):
        local_job.run_owned_action(workflow, tmp_path / "out", task_identity="task",
                                   attempt_identity="attempt", align="check")
    assert not list(tmp_path.glob("astrid-pod-preparation-*"))


def test_baked_kind_without_a_manifest_refuses_the_run(tmp_path, monkeypatch):
    workflow = _workflow(tmp_path)
    monkeypatch.setenv(engine_preparation.PREPARATION_ENV, engine_preparation.BAKED)
    monkeypatch.delenv(engine_preparation.BAKED_MANIFEST_ENV, raising=False)
    _stub_loading(monkeypatch)
    with pytest.raises(ValueError, match="manifest path"):
        local_job.run_owned_action(workflow, tmp_path / "out", task_identity="task",
                                   attempt_identity="attempt", align="check")


@pytest.mark.parametrize("mutate,reseal", [
    pytest.param(lambda body: body["start"].update(host="0.0.0.0"), True, id="non-loopback-host"),
    pytest.param(lambda body: body["start"].update(port=80), True, id="privileged-port"),
    pytest.param(lambda body: body.update(comfy_root="/"), True, id="root-install"),
    pytest.param(lambda body: body["start"].update(argv=[sys.executable, "--listen", "0.0.0.0"]),
                 True, id="caller-supplied-listener"),
    pytest.param(lambda body: body["health"].update(required_nodes=["Injected"]), False,
                 id="unsealed-node-edit"),
    pytest.param(lambda body: body.update(models_root="/etc"), False, id="unsealed-models-root"),
])
def test_a_forged_manifest_never_reaches_execution(tmp_path, monkeypatch, mutate, reseal):
    workflow = _workflow(tmp_path)
    monkeypatch.setenv(engine_preparation.PREPARATION_ENV, engine_preparation.BAKED)
    monkeypatch.setenv(engine_preparation.BAKED_MANIFEST_ENV,
                       str(_forge(tmp_path, mutate, reseal=reseal)))
    _stub_loading(monkeypatch)
    monkeypatch.setattr(action, "_run_and_settle",
                        lambda *args, **kwargs: pytest.fail("a forged manifest must never reach execution"))
    with pytest.raises(IntegrityError):
        local_job.run_owned_action(workflow, tmp_path / "out", task_identity="task",
                                   attempt_identity="attempt", align="check")
    assert not list(tmp_path.glob("astrid-pod-preparation-*"))


def test_baked_readiness_verifies_the_manifest_not_a_managed_install(tmp_path, monkeypatch):
    manifest = _manifest(tmp_path)
    assert local_job._require_baked_engine(str(manifest)) is None
    with pytest.raises(local_job.JobFileError, match=engine_preparation.BAKED_MANIFEST_ENV):
        local_job._require_baked_engine(None)
    with pytest.raises(IntegrityError):
        local_job._require_baked_engine(str(_forge(tmp_path, lambda body: body.update(engine="other"))))
    seen = []
    monkeypatch.setenv(engine_preparation.PREPARATION_ENV, engine_preparation.BAKED)
    monkeypatch.setenv(engine_preparation.BAKED_MANIFEST_ENV, str(manifest))
    monkeypatch.setattr(local_job, "_require_baked_engine", seen.append)

    def refuse(*args, **kwargs):
        raise AssertionError("a sealed image must not demand a managed install")

    monkeypatch.setattr(preflight, "require_generation_target_readiness", refuse)
    with pytest.raises(Exception) as failure:
        local_job.run_named_entry({"id": "image", "bundle": str(tmp_path / "absent")}, "image", {}, {},
                                  tmp_path / "out", task="task", attempt="attempt", mode="image",
                                  align="check", resolved=({"mode": "image"}, {}))
    assert seen == [str(manifest)]
    assert not isinstance(failure.value, AssertionError)
