"""Controller build proposals reach the existing immutable task-spec wire seam.

The terminal result and Runtime transport are in-memory fixtures. Canonical
bundle preflight, both SDK layers and RemoteTasks serialization remain real.
"""
from __future__ import annotations

import copy
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation import entries
from astrid.core.generation.workflows import BuildTransport
from astrid.core.model_catalog.registry import ModelRegistry
from astrid.sdk import invocation
from astrid.sdk.exceptions import CapabilityValidationError
from astrid.sdk.generation import GenerationFacade
from astrid.sdk.remote import RemoteTasks
from tests.packs.vibecomfy.test_invocation_receipt_binding import _empty_image
from tests.sdk import test_generation_source_retention
from tests.sdk.test_generation_target import terminal_result
from tests.stage1.test_invocation_runtime_cutover import _AdmissionTransport

admission = test_generation_source_retention.admission


def _proposal():
    return {"version": 1, "namespace": "fixture.build", "digest": "sha256:" + "a" * 64,
            "output_roles": ["vibecomfy_run:0"]}


def _controller(admission, monkeypatch, tmp_path, *, proposal):
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import load_bundle

    original = _empty_image(tmp_path / "source")

    def build(inputs, files, out):
        root = Path(out) / "bundle"
        shutil.copytree(Path(original["python"]).parent, root)
        workflow = load_bundle(root / "workflow.py", trust=Provenance.USER_CONFIRMED).workflow
        return {"workflow": workflow, "bindings": {}, "plan": {}, "assets": {},
                "bundle": str(root), "transport": BuildTransport(build_commitment=proposal)}

    entry = {"id": "custody-proof", "engine": "comfyui", "kind": "image", "modes": ["t2i"],
             "bundle": original["python"], "inputs": [], "needs": [], "binds": {}, "defaults": {},
             "hooks_declared": True, "hooks": {"build": build}}
    original_hooks = entries.entry_hooks
    monkeypatch.setattr(entries, "entry_hooks", lambda row, *a, **kw: (
        entry["hooks"] if row.get("id") == entry["id"] else original_hooks(row, *a, **kw)))
    monkeypatch.setattr(GenerationFacade, "workflow", admission.workflow_method)

    class Transport(_AdmissionTransport):
        def list_capabilities(self, *, cursor=None, limit=50):
            return [[{"capability_id": "vibecomfy.run", "definition_digest": self.digest,
                      "status": "ready"}], None]

        def get_object(self, digest):
            return admission.stored[digest]

        def get_project(self, project):
            return {"project_id": project}

    transport = Transport()
    client = admission.client
    client.tasks = RemoteTasks(transport)
    client.get_object = transport.get_object
    capability = SimpleNamespace(
        id="vibecomfy.run", capability_type="executor",
        inputs=[SimpleNamespace(name=name, type="file") for name in ("python", "companion", "source")],
        outputs=[{"name": "generated_images", "type": "file", "artifact_type": "image"}],
    )

    def invoke_result(capability_id, *, kind, inputs, client, **kwargs):
        assert capability_id == "vibecomfy.run" and kind == "executor" and kwargs["wait"] is True
        requested = dict(inputs)
        intent = invocation._validate_generation_intent(requested.pop("generation_intent"), modality="image")
        result = invocation._kernel_invoke(
            capability, kind=kind, project=kwargs["project"], inputs=requested, outputs={},
            out=kwargs.get("out"), execution_request=kwargs.get("execution_request"),
            idempotency_context=kwargs.get("idempotency_context"),
            idempotency_key=kwargs.get("idempotency_key"), generation_intent=intent, _client=client,
        )
        assert result[5] is True, result[4]
        return terminal_result(tmp_path / "result")

    client.invoke_result = invoke_result

    def generate(authority):
        return GenerationFacade()._generate_on_target(
            registry=ModelRegistry([]), model=None, mode="t2i", modality="image", placement="managed",
            execution=None, inputs={}, dry_run=False, workflow_entry=entry, client=client,
            project="demo", wait=True, idempotency_context=authority,
        )

    return generate, transport


@pytest.mark.parametrize("opted", [False, True])
def test_controller_freezes_optional_build_proposal_in_actual_admission_spec(admission, monkeypatch, tmp_path, opted):
    proposal = _proposal() if opted else None
    generate, transport = _controller(admission, monkeypatch, tmp_path, proposal=proposal)
    caller = {"caller": {"value": "retained"}}
    expected = copy.deepcopy(caller)
    if opted:
        expected["build_commitment"] = copy.deepcopy(proposal)
    generate(caller)
    assert len(transport.calls) == 1
    spec = transport.calls[0]["spec"]
    assert spec["authority_context"] == expected
    assert "build_commitment" not in spec["inputs"]
    assert "build_execution_context" not in spec["inputs"]
    assert set(spec["invocation_preflight"]["members"]) >= {"python", "companion", "source"}
    for member in spec["invocation_preflight"]["members"].values():
        assert member["digest"] in admission.stored
    caller["caller"]["value"] = "changed after admission"
    if opted:
        proposal["digest"] = "sha256:" + "b" * 64
        proposal["output_roles"].append("substituted:1")
    assert spec["authority_context"] == expected


def test_controller_refuses_caller_supplied_reserved_build_authority(admission, monkeypatch, tmp_path):
    generate, transport = _controller(admission, monkeypatch, tmp_path, proposal=_proposal())
    with pytest.raises(CapabilityValidationError, match="build commitment"):
        generate({"build_commitment": _proposal()})
    assert transport.calls == []
