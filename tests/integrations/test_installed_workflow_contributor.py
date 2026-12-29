"""EX-11: a second generator, authored from the installed guide, runs beside H3.

The installed ``vibecomfy.workflows`` guide is the only instruction an author
gets. This proves the documented path end to end with a real, import-checked
pack: one template-only entry with no hooks and one dynamic entry whose adapter
returns exactly ``workflow``, ``bindings`` and ``plan``. The same recipe runs
standalone and installed, discovery imports no hook, the public finish helper
runs once and returns bounded evidence, a dependency rewritten at the same path
is picked up, removing the pack leaves the original generator unchanged, and no
H3 source is imported for the independent run.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.extensions import registry as registry_module
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.extensions.scopes import Root
from astrid.core.generation import entries, workflows

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "workflow_contributor"
IR_FIXTURE = ROOT / "tests" / "fixtures" / "vibecomfy_ir" / "flat.json"
POINTS = ROOT / "astrid" / "packs" / "vibecomfy" / "extensions" / "points"
ENGINE = ROOT / "astrid" / "packs" / "vibecomfy" / "extensions" / "generation.engine" / "comfyui_engine.py"
HOOKS = FIXTURE / "extensions" / "vibecomfy.workflows" / "hooks.py"

DYNAMIC = "second"
TEMPLATE_ONLY = "second-fixed"
CAPABILITY = "second.resolved-view.v1"
MAX_BYTES = 4096


def _engine_module():
    spec = importlib.util.spec_from_file_location("ex11_comfyui_engine", ENGINE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _recipe_module():
    path = FIXTURE / "extensions" / "vibecomfy.workflows" / "recipe.py"
    spec = importlib.util.spec_from_file_location("ex11_standalone_recipe", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _tree_digest(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


class _World(SimpleNamespace):
    def entry(self, entry_id: str) -> dict:
        return next(row for row in entries.contributed_entries() if row["id"] == entry_id)


class _FakeLocal:
    """A CPU stand-in for the machine: it records what reached the executor."""

    def __init__(self, out: Path) -> None:
        self.out = out
        self.prompts: list[object] = []

    def ensure_running(self) -> str:
        return "http://127.0.0.1:0"

    def submit(self, url: str, workflow: object) -> list[str]:
        self.prompts.append(workflow)
        raw = self.out / "raw.bin"
        raw.write_bytes(b"the executor's raw output")
        return [str(raw)]


@pytest.fixture
def world(monkeypatch, tmp_path):
    points = tmp_path / "vibecomfy" / "extensions" / "points"
    points.mkdir(parents=True)
    for name in ("workflows.yaml", "workflows.schema.json"):
        shutil.copy2(POINTS / name, points / name)
    pack = tmp_path / "workflow_contributor"
    shutil.copytree(FIXTURE, pack)

    root = Root("installed", tmp_path, True, "test pack")
    fake_packs = [
        SimpleNamespace(id=path.name, pack_dir=path, pack=SimpleNamespace(version="1.0"))
        for path in (tmp_path / "vibecomfy", pack)
    ]
    monkeypatch.setattr(registry_module, "disabled_ids", lambda: frozenset())
    monkeypatch.setattr("astrid.core.extensions.scopes.contribution_roots", lambda: [root])
    monkeypatch.setattr(entries, "user_entries", entries.contributed_entries)
    monkeypatch.setattr(entries, "action_entries", lambda: [])
    monkeypatch.setattr(entries, "ready_entries", lambda: [])
    registry = ExtensionRegistry(roots=[root], sdk_root=tmp_path / "sdk",
                                 discover=lambda **_: fake_packs).load()
    assert not registry.problems()
    return _World(registry=registry, pack=pack, tmp_path=tmp_path)


def _job(world, tmp_path, *, branch: bool, hooks=None) -> dict:
    job_dir = tmp_path / "job"
    job_dir.mkdir(exist_ok=True)
    resolved = hooks or entries.entry_hooks(world.entry(DYNAMIC), registry=world.registry)
    return {"hooks": resolved, "inputs": {"prompt": "a kite", "branch": branch}, "files": {},
            "job_dir": job_dir, "manifest": {}, "mode": "trust"}


def test_listing_is_static_and_imports_no_hook(world):
    # Hook modules already imported by earlier tests are expected; listing adds none.
    imported = {name for name in sys.modules if name.startswith("_astrid_ext_")}
    listed = {row["id"] for row in entries.contributed_entries()}
    assert {DYNAMIC, TEMPLATE_ONLY} <= listed
    admitted = {row["id"] for row in workflows.workflow_entries(world.registry)}
    assert {DYNAMIC, TEMPLATE_ONLY} <= admitted
    # Listing projects lazy placeholders; the hook file is never imported.
    assert {name for name in sys.modules if name.startswith("_astrid_ext_")} == imported


def test_template_only_entry_declares_no_hooks(world):
    fixed = world.entry(TEMPLATE_ONLY)
    assert not fixed.get("hooks_declared")
    assert entries.entry_hooks(fixed, registry=world.registry) == {}
    dynamic = world.entry(DYNAMIC)
    assert set(entries.entry_hooks(dynamic, registry=world.registry)) == {"build", "after_outputs"}
    assert entries.publishes_source(dynamic, registry=world.registry)
    assert not entries.publishes_source(fixed, registry=world.registry)


def test_build_adapter_returns_the_three_documented_fields(world, tmp_path):
    built = entries.build_entry(world.entry(DYNAMIC), {"prompt": "a kite"}, tmp_path,
                                registry=world.registry)
    assert built["workflow"] == {"nodes": ["LoadVideo", "Sample", "SaveVideo"], "prompt": "a kite"}
    assert built["bindings"] == {"prompt": "a kite", "seed": 7}
    assert built["plan"]["mode"] == "v2v"


def test_same_recipe_standalone_and_installed_agree(world, tmp_path):
    standalone = _recipe_module().build_graph({"prompt": "a kite", "branch": True}, {}, tmp_path)
    installed = entries.build_entry(world.entry(DYNAMIC), {"prompt": "a kite", "branch": True},
                                    tmp_path, registry=world.registry)
    assert installed["workflow"] == standalone["workflow"]
    assert installed["bindings"] == standalone["bindings"]
    assert installed["plan"] == standalone["plan"]


def test_branch_specific_dependencies_and_bindings(world, tmp_path):
    off = entries.build_entry(world.entry(DYNAMIC), {"prompt": "a kite"}, tmp_path,
                              registry=world.registry)
    on = entries.build_entry(world.entry(DYNAMIC), {"prompt": "a kite", "branch": True}, tmp_path,
                             registry=world.registry)
    assert off["plan"]["dependencies"] == [] and "strength" not in off["bindings"]
    assert on["plan"]["dependencies"] == [_recipe_module().BRANCH_DEPENDENCY]
    assert on["bindings"]["strength"] == 0.5
    assert on["workflow"]["nodes"] == [*off["workflow"]["nodes"], "Blend"]


def test_dry_run_prints_the_plan_without_a_machine(world, tmp_path):
    engine = _engine_module().ComfyUIEngine()
    dry = engine.dry_run(_job(world, tmp_path, branch=True))
    assert dry["plan"]["nodes"] == ["LoadVideo", "Sample", "SaveVideo", "Blend"]
    assert dry["bindings"] == {"prompt": "a kite", "seed": 7, "strength": 0.5}


def test_execution_finishes_once_and_replaces_the_output(world, tmp_path):
    engine = _engine_module().ComfyUIEngine()
    calls: list[int] = []
    resolved = entries.entry_hooks(world.entry(DYNAMIC), registry=world.registry)
    real = resolved["after_outputs"]

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)

    local = _FakeLocal(tmp_path / "machine")
    local.out.mkdir()
    job = _job(world, tmp_path, branch=True, hooks={**resolved, "after_outputs": counting})
    result = engine.run(job, local)

    assert calls == [1]  # exactly one finish per successful attempt
    assert local.prompts == [{"nodes": ["LoadVideo", "Sample", "SaveVideo", "Blend"], "prompt": "a kite"}]
    replacement = Path(result.outputs[0])
    assert replacement.read_bytes() == b"composed by the second generator"
    assert result.evidence == {"view": {"branch": True, "outputs": 1}}


def test_finish_injects_the_public_hook_result_constructor(tmp_path):
    """An external hook can return the host's result without importing Astrid."""
    evidence = {"view": {"outputs": 1}}
    commitments = {"vibecomfy_run:0": {"task_id": "task-1", "attempt_id": "attempt-1"}}

    def after_outputs(job_dir, inputs, files, outputs, *, engine):
        return engine.hook_result(outputs=tuple(outputs), evidence=evidence, build_commitments=commitments)

    job = {"job_dir": tmp_path, "hooks": {"after_outputs": after_outputs}}
    output = str(tmp_path / "candidate.bin")
    result = _engine_module().ComfyUIEngine().finish(job, [output])
    assert isinstance(result, workflows.HookResult)
    assert workflows.settle_hook_result(result) == workflows.HookResult(
        outputs=(output,), evidence=evidence, build_commitments=commitments)


def test_finish_evidence_is_bounded_and_binds_the_attempt(world, tmp_path):
    engine = _engine_module().ComfyUIEngine()
    result = engine.finish(_job(world, tmp_path, branch=False), [str(tmp_path / "raw.bin")])
    authority = {"task_id": "task-1", "attempt_id": "attempt-1", "primary_output_sha256": "a" * 64}
    sealed = workflows.seal_hook_evidence(result.evidence, capability=CAPABILITY,
                                          max_bytes=MAX_BYTES, authority=authority)
    assert workflows.validate_hook_evidence(sealed, capability=CAPABILITY, max_bytes=MAX_BYTES,
                                            authority=authority) == sealed
    # A different attempt (or capability, or a tampered value) fails closed.
    with pytest.raises(ValueError, match="authority differs"):
        workflows.validate_hook_evidence(sealed, capability=CAPABILITY, max_bytes=MAX_BYTES,
                                         authority={**authority, "attempt_id": "attempt-2"})
    with pytest.raises(ValueError, match="capability differs"):
        workflows.validate_hook_evidence(sealed, capability="other.v1", max_bytes=MAX_BYTES,
                                         authority=authority)
    altered = {**sealed, "value": {"view": {"branch": True, "outputs": 99}}}
    with pytest.raises(ValueError, match="digest or byte count is invalid"):
        workflows.validate_hook_evidence(altered, capability=CAPABILITY, max_bytes=MAX_BYTES,
                                         authority=authority)
    # The evidence limit is enforced when the host seals the value.
    with pytest.raises(ValueError, match="exceeds its"):
        workflows.seal_hook_evidence({"view": "x" * 5000}, capability=CAPABILITY,
                                     max_bytes=MAX_BYTES, authority=authority)


def test_same_path_manifest_update_is_data_only(world):
    manifest = world.pack / "extensions" / "vibecomfy.workflows" / "fixed.yaml"
    # Already imported hook modules are expected; a data-only update adds none.
    imported = {name for name in sys.modules if name.startswith("_astrid_ext_")}
    manifest.write_text(manifest.read_text(encoding="utf-8").replace(
        "bundle: second.json", "bundle: renamed.json"), encoding="utf-8")
    row = world.entry(TEMPLATE_ONLY)
    assert Path(row["bundle"]).name == "renamed.json"
    assert not row.get("hooks_declared")
    assert {name for name in sys.modules if name.startswith("_astrid_ext_")} == imported


def test_same_path_hook_update_uses_the_new_revision(world, tmp_path):
    before = entries.build_entry(world.entry(DYNAMIC), {"prompt": "a kite"}, tmp_path,
                                 registry=world.registry)
    assert before["plan"].get("revision") is None
    hooks_path = world.pack / "extensions" / "vibecomfy.workflows" / "hooks.py"
    hooks_path.write_text(
        hooks_path.read_text(encoding="utf-8").replace(
            '"plan": built["plan"]', '"plan": {**built["plan"], "revision": "v2"}'),
        encoding="utf-8",
    )
    after = entries.build_entry(world.entry(DYNAMIC), {"prompt": "a kite"}, tmp_path,
                                registry=world.registry)
    assert after["plan"]["revision"] == "v2"


def test_removal_leaves_the_original_generator_unchanged(world, monkeypatch):
    assert {row["id"] for row in entries.contributed_entries()} >= {DYNAMIC, TEMPLATE_ONLY}
    shutil.rmtree(world.pack)
    assert not {row["id"] for row in entries.contributed_entries()} & {DYNAMIC, TEMPLATE_ONLY}
    # The point declaration that owns the family is untouched: only the pack is gone.
    world.registry.load(refresh=True)
    assert workflows.contributions(world.registry) == []


def test_missing_owner_refuses_without_import(world):
    forged = {**world.entry(DYNAMIC), "contribution": "ghost.missing"}
    assert entries.entry_hooks(forged, registry=world.registry) == {}
    assert not entries.publishes_source(forged, registry=world.registry)
    with pytest.raises(ValueError, match="workflow input inspection is unavailable"):
        entries.inspect_entry_inputs(forged, {}, registry=world.registry)


def test_installed_host_digest_is_stable(world, tmp_path):
    before = _tree_digest(world.pack)
    entries.build_entry(world.entry(DYNAMIC), {"prompt": "a kite", "branch": True}, tmp_path,
                        registry=world.registry)
    assert _tree_digest(world.pack) == before


def test_no_h3_source_present_for_the_independent_run(world, tmp_path):
    """A cold worker imports the contribution and builds it with no H3 source on the path."""
    program = (
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        f"path = Path({str(HOOKS)!r})\n"
        "spec = importlib.util.spec_from_file_location('ex11_cold_hooks', path)\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        f"built = module.build({{'prompt': 'a kite', 'branch': True}}, {{}}, Path({str(tmp_path)!r}))\n"
        "assert set(built) == {'workflow', 'bindings', 'plan'}, sorted(built)\n"
        "leaked = [name for name in sys.modules if name.partition('.')[0] in {'h3_av', 'steerable_motion', 'generation', 'h3', 'providers'}]\n"
        "assert not leaked, leaked\n"
        "print('cold-ok')\n"
    )
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        [p for p in (str(ROOT), os.environ.get("PYTHONPATH", "")) if p])}
    result = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True,
                            env=env, cwd=tmp_path, timeout=120)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]
    assert "cold-ok" in result.stdout


def test_paired_fixture_parity_with_the_ir_bridge():
    """The second generator's ready graph is the IR bridge test's pinned fixture."""
    assert (FIXTURE / "ready" / "second.json").read_bytes() == IR_FIXTURE.read_bytes()
    assert json.loads(IR_FIXTURE.read_text())["nodes"][0]["type"] == "CheckpointLoaderSimple"


def test_independent_producer_runs_through_managed_copy_back(world, tmp_path):
    """The EX-11 hook's public HookResult is what the managed consumer settles, with no list shim."""
    from astrid.core.generation import producer_result
    from astrid.core.generation.workflows import HookResult, validate_hook_evidence
    from tests.test_producer_evidence_f06 import _evidence_reference, _managed_payload, _write_production

    engine = _engine_module().ComfyUIEngine()
    job = _job(world, tmp_path, branch=True)
    assert isinstance(engine.finish(job, [str(tmp_path / "raw.bin")]), HookResult)

    destination = tmp_path / "producer"
    production = _write_production(destination, _managed_payload(destination))
    settings = _evidence_reference(destination, "effective-settings.json", "effective-settings.json", b'{"seed":7}\n')
    producer_result.bind_executed_settings(
        production, settings, task_id="task-1", attempt_id="attempt-1", staging_root=destination)

    def after_outputs(paths):
        return engine.finish(job, [str(path) for path in paths])

    after_outputs.producer_evidence = {"capability": CAPABILITY, "max_bytes": MAX_BYTES}
    run = importlib.import_module("astrid.packs.vibecomfy.actions.run.run")
    manifest = run._materialize_managed_generation_result(
        tmp_path / "host", production, task_identity="task-1", attempt_identity="attempt-1",
        workflow_path=tmp_path / "absent.py", after_outputs=after_outputs)
    (tmp_path / "job" / "composed.bin").unlink()  # the hook's scratch is cleaned up

    first = manifest["managed_generation_result"]["outputs"][0]
    composed = b"composed by the second generator"
    assert (tmp_path / "host" / first["path"]).read_bytes() == composed
    assert first["sha256"] == hashlib.sha256(composed).hexdigest()
    sealed = manifest["managed_generation_result"]["evidence"]["producer"]["workflow_hook_evidence"]
    assert sealed["authority"] == {"task_id": "task-1", "attempt_id": "attempt-1",
                                   "primary_output_sha256": first["sha256"]}
    assert sealed["value"] == {"view": {"branch": True, "outputs": 1}}
    assert validate_hook_evidence(sealed, capability=CAPABILITY, max_bytes=MAX_BYTES,
                                  authority=sealed["authority"]) == sealed
