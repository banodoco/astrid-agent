"""PK-5 installed operation discovery and admission with a local test host."""
from __future__ import annotations

from pathlib import Path

import pytest

from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.generation import entries
from astrid.core.pack.capabilities import OK, preflight
from astrid.core.pack.transaction import install_group, read_group
from tests.core.pack.test_bundle_sources import git, pack_manifest
from tests.core.pack.test_public_capabilities import _contribution, _point, _write
from tests.sdk.test_generation_source_retention import admission  # noqa: F401

HOST = "inkhost"
PROVIDER = "wash"
ENTRY = "custody-proof"
QUERY = {"host": HOST, "entry": ENTRY, "operation": "caption.tint", "version": 1, "component": "image"}
WORKFLOW = """api: 1
summary: Tint a still
example: Tint a caption
effects: none
ready_root: ../../ready
entries:
  - id: custody-proof
    kind: image
    modes: [t2i]
    bundle: workflow.py
    inputs:
      - {name: tint, type: object}
inspect_inputs: hooks.py:inspect_inputs
build: hooks.py:build
"""
HOOKS = """def inspect_inputs(inputs, *, host):
    if 'tint' not in inputs:
        return host.input_requirements()
    return host.input_requirements(operation_selections=(inputs['tint'],))


def build(inputs, files, out):
    raise AssertionError('The CPU test supplies the canonical empty-image builder.')
"""


@pytest.fixture
def installed(tmp_path, monkeypatch):
    root, source = tmp_path / "packs", tmp_path / "source"
    host = source / HOST
    _write(host / "pack.yaml", pack_manifest(HOST) + """
agent:
  public_operations:
    - {entry: custody-proof, operation: caption.tint, version: 1, components: [image]}
""")
    _point(source, HOST, "palette", "Tint providers")
    folder = host / "extensions/vibecomfy.workflows"
    _write(folder / "tint.yaml", WORKFLOW)
    _write(folder / "hooks.py", HOOKS)
    _write(host / "ready/workflow.py", "# CPU test workflow\n")
    _write(source / PROVIDER / "pack.yaml", pack_manifest(PROVIDER, deps=[HOST]))
    _write(source / PROVIDER / "extensions/inkhost.palette/blue.yaml",
           _contribution("Blue tint.", operations=[
               {"operation": "caption.tint", "version": 1, "components": ["image"]}]))
    git(source, "init", "-q", "-b", "main")
    git(source, "add", "-A")
    git(source, "-c", "user.email=proof@example.invalid", "-c", "user.name=Proof", "commit", "-qm", "CPU host")
    install_group(source=source.as_uri(), revision=git(source, "rev-parse", "HEAD"),
                  packs={HOST: HOST, PROVIDER: PROVIDER}, packs_root=root, python_packages={},
                  core_root=Path(__file__).resolve().parents[3] / "astrid/packs")
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(root))
    return root


def _selected(root):
    group = read_group(root)
    assert set(group.paths) == {HOST, PROVIDER}
    # Reuse the production projection, without supplying entries or an index.
    answer = preflight(QUERY, registry=ExtensionRegistry().load(), group=group)
    assert answer["status"] == OK and answer["installed"], answer
    provider, = answer["choices"]
    assert provider["provider"] == "wash.blue"
    return {**QUERY, "provider": provider["provider"], "digest": provider["digest"],
            "selection_revision": answer["selection_revision"]}


@pytest.mark.timeout(600)
def test_installed_operation_discovery(installed):
    selected = _selected(installed)
    assert selected["selection_revision"]
    row = entries.find_entry(ENTRY)
    assert row["contribution"] == "inkhost.tint"
    assert Path(row["pack_root"]) == installed / HOST


def _record_admission(admission, monkeypatch, tmp_path):
    """Reuse the empty image bundle and record the real SDK's serialized admission spec."""
    import shutil
    from types import SimpleNamespace

    from astrid.core.generation import GENERATION_RESULT_KEY
    from astrid.core.generation.backends.base import GenerationResult
    from astrid.core.generation.workflows import BuildTransport
    from astrid.sdk import invocation
    from astrid.sdk.generation import GenerationFacade
    from astrid.sdk.remote import RemoteTasks
    from astrid.sdk.results import InvocationResult
    from tests.packs.vibecomfy.test_invocation_receipt_binding import _empty_image
    from tests.stage1.test_invocation_runtime_cutover import _AdmissionTransport
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import load_bundle

    original = _empty_image(tmp_path / "empty")

    def build(inputs, files, out):
        root = Path(out) / "bundle"
        shutil.copytree(Path(original["python"]).parent, root)
        workflow = load_bundle(root / "workflow.py", trust=Provenance.USER_CONFIRMED).workflow
        return {"workflow": workflow, "bindings": {}, "plan": {}, "assets": {},
                "bundle": str(root), "transport": BuildTransport()}

    original_hooks = entries.entry_hooks
    monkeypatch.setattr(entries, "entry_hooks", lambda row, *args, **kwargs: (
        {"build": build} if row.get("id") == ENTRY else original_hooks(row, *args, **kwargs)))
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
        return InvocationResult(
            "vibecomfy.run", "executor", "command", True,
            raw_result={"payload": {GENERATION_RESULT_KEY: GenerationResult(run_dir=tmp_path / "result").to_dict()}})

    client.invoke_result = invoke_result
    return transport


@pytest.mark.timeout(1000)
def test_selected_operation_is_checked_at_real_task_admission(installed, admission, monkeypatch, tmp_path):
    from astrid.core.model_catalog.registry import ModelRegistry
    from astrid.sdk.exceptions import CapabilityValidationError
    from astrid.sdk.generation import GenerationFacade

    # Reuse the canonical empty-image builder and recording RemoteTasks
    # transport. Both product SDK layers, selection, and spec serialization
    # execute. No engine starts. No injected registry, index, or entry row.
    transport = _record_admission(admission, monkeypatch, tmp_path)
    selected = _selected(installed)

    def invoke(*, dry_run=False, authority=None):
        return GenerationFacade()._generate_on_target(
            registry=ModelRegistry([]), model=ENTRY, mode="t2i", modality="image", placement="managed",
            execution=None, inputs={"tint": selected}, dry_run=dry_run, client=admission.client,
            project="demo", wait=True, idempotency_context=authority)

    with pytest.raises(CapabilityValidationError, match="only from the inspected host"):
        invoke(authority={"operation_bindings": []})
    assert transport.calls == []
    preview = invoke(dry_run=True)
    (binding,) = preview["entry"]["operation_bindings"]
    assert binding["provider"] == "wash.blue" and binding["point"] == "inkhost.palette"
    assert binding["host"] == HOST and binding["entry"] == ENTRY
    assert binding["host_entry"]["contribution"] == "inkhost.tint"
    assert binding["selection_revision"] == selected["selection_revision"]
    assert transport.calls == []
    invoke()
    assert len(transport.calls) == 1
    assert transport.calls[0]["spec"]["authority_context"]["operation_bindings"] == [binding]

    # Change only the host after input inspection and bundle build. The provider
    # and preview stay byte-identical. The submission must not reach transport.
    previous = entries.entry_hooks
    changed = []

    def interrupted(row, *args, **kwargs):
        hooks = previous(row, *args, **kwargs)
        if row.get("id") != ENTRY:
            return hooks

        def build(inputs, files, out):
            result = hooks["build"](inputs, files, out)
            path = installed / HOST / "extensions/vibecomfy.workflows/tint.yaml"
            _write(path, WORKFLOW.replace("Tint a still", "Tint a different still"))
            changed.append(True)
            return result

        return {**hooks, "build": build}

    monkeypatch.setattr(entries, "entry_hooks", interrupted)
    with pytest.raises(CapabilityValidationError, match="preview|restore|reset"):
        invoke()
    assert changed and len(transport.calls) == 1
