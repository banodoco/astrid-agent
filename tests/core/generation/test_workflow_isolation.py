"""EX-9: only the admitted workflow is resolved; listing imports no hooks."""
from __future__ import annotations

import importlib.util
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace

import pytest

from astrid.core.extensions import registry as registry_module
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.extensions.scopes import Root
from astrid.core.generation import defaults, entries, workflows


def _manifest(entry_id: str, *, bundle: str = "workflow.py", hooks: bool = True,
              status: str | None = None) -> str:
    text = f"""api: 1
summary: Test {entry_id}
example: Generate with {entry_id}
effects: none
"""
    if status:
        text += f"status: {status}\n"
    text += f"""ready_root: ready
entries:
  - id: {entry_id}
    kind: video
    modes: [v2v]
    bundle: {bundle}
"""
    if hooks:
        text += "build: hooks.py:build\ninspect_inputs: hooks.py:inspect_inputs\n"
    return text


def _hooks(marker: Path, plan: str = "good-v1") -> str:
    return (
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('imported')\n"
        "from astrid.core.generation.workflows import InputRequirements\n"
        "def build(inputs, files, out):\n"
        f"    return {{'workflow': 'graph', 'bindings': {{}}, 'plan': {plan!r}}}\n"
        "def inspect_inputs(inputs):\n"
        "    return InputRequirements()\n"
    )


def _broken_hooks(marker: Path) -> str:
    return (
        "from pathlib import Path\n"
        f"Path({str(marker)!r}).write_text('imported')\n"
        "raise RuntimeError('broken boom')\n"
    )


def _pack(root: Path, key: str, manifest: str, hooks_text: str | None) -> Path:
    folder = root / "extensions" / "vibecomfy.workflows"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{key}.yaml").write_text(manifest, encoding="utf-8")
    (root / "ready").mkdir(parents=True, exist_ok=True)
    if hooks_text is not None:
        (folder / "hooks.py").write_text(hooks_text, encoding="utf-8")
    return root


@pytest.fixture
def world(monkeypatch, tmp_path):
    source = Path(__file__).resolve().parents[3] / "astrid/packs/vibecomfy/extensions/points"
    point_owner = tmp_path / "vibecomfy"
    points = point_owner / "extensions" / "points"
    points.mkdir(parents=True)
    for name in ("workflows.yaml", "workflows.schema.json"):
        copyfile(source / name, points / name)

    markers = {name: tmp_path / f"marker-{name}" for name in ("good", "broken")}
    packs = {
        "good": _pack(tmp_path / "good", "good", _manifest("good-entry"),
                      _hooks(markers["good"])),
        "broken": _pack(tmp_path / "broken", "broken", _manifest("broken-entry"),
                        _broken_hooks(markers["broken"])),
        "dupa": _pack(tmp_path / "dupa", "one", _manifest("dup", hooks=False), None),
        "dupb": _pack(tmp_path / "dupb", "two", _manifest("dup", hooks=False), None),
        "h3av": _pack(tmp_path / "h3av", "h3", _manifest("h3"), _hooks(markers["good"])),
        "idle": _pack(tmp_path / "idle", "experimental",
                      _manifest("idle-entry", hooks=False, status="experimental"), None),
    }
    _pack(packs["idle"], "active", _manifest("idle-active", hooks=False), None)

    root = Root("installed", tmp_path, True, "test pack")
    fake_packs = [
        SimpleNamespace(id=path.name, pack_dir=path, pack=SimpleNamespace(version="1.0"))
        for path in (point_owner, *packs.values())
    ]
    monkeypatch.setattr(registry_module, "disabled_ids", lambda: frozenset())
    from astrid.core.extensions import scopes

    monkeypatch.setattr(scopes, "disabled_ids", lambda: frozenset())
    registry = ExtensionRegistry(
        roots=[root], sdk_root=tmp_path / "sdk", discover=lambda **_: fake_packs).load()
    assert not registry.problems()
    # Use this fixture's admitted registry for the default discovery path too.
    # Its synthetic packs are outside the process-wide installation.
    monkeypatch.setattr(entries, "_extension_registry", lambda current: registry if current is None else current)
    monkeypatch.setattr("astrid.core.extensions.scopes.contribution_roots", lambda: [root])
    real_user_entries = entries.user_entries
    monkeypatch.setattr(entries, "user_entries", entries.contributed_entries)
    monkeypatch.setattr(entries, "action_entries", lambda: [])
    monkeypatch.setattr(entries, "ready_entries", lambda: [])
    return SimpleNamespace(
        registry=registry, markers=markers, packs=packs, tmp_path=tmp_path,
        real_user_entries=real_user_entries,
    )


def _contributed(world, entry_id):
    return next(row for row in entries.contributed_entries() if row["id"] == entry_id)


def test_listing_and_defaults_import_no_hooks_and_ignore_broken_pack(world):
    rows = workflows.workflow_entries(world.registry)
    assert {"good-entry", "broken-entry"} <= {row["id"] for row in rows}
    assert not world.markers["good"].exists()
    assert not world.markers["broken"].exists()

    assert {row["id"] for row in entries.contributed_entries()} >= {"good-entry", "broken-entry"}
    assert not world.markers["good"].exists()
    assert not world.markers["broken"].exists()

    known = defaults.known_entries(world.registry)
    assert any(row["entry"] == "good-entry" for row in known)
    assert not world.markers["good"].exists()
    assert not world.markers["broken"].exists()


def test_selecting_good_pack_works_beside_broken_pack(world, tmp_path):
    entry = _contributed(world, "good-entry")
    hooks = entries.entry_hooks(entry, registry=world.registry)
    assert set(hooks) == {"build"}
    assert world.markers["good"].exists()
    assert not world.markers["broken"].exists()
    assert hooks["build"]({}, {}, tmp_path)["plan"] == "good-v1"
    assert entries.inspect_entry_inputs(entry, {}, registry=world.registry) == workflows.InputRequirements()


def test_only_selecting_the_broken_pack_fails(world):
    entry = _contributed(world, "broken-entry")
    with pytest.raises(Exception, match="broken boom"):
        entries.entry_hooks(entry, registry=world.registry)
    assert world.markers["broken"].exists()
    assert not world.markers["good"].exists()


def test_duplicate_entry_ids_with_different_keys_are_ambiguous(world):
    rows = [row for row in workflows.workflow_entries(world.registry) if row["id"] == "dup"]
    assert {row["contribution"] for row in rows} == {"dupa.one", "dupb.two"}
    listed = [row for row in entries.contributed_entries() if row["id"] == "dup"]
    assert {row["contribution"] for row in listed} == {"dupa.one", "dupb.two"}
    with pytest.raises(ValueError, match="ambiguous"):
        entries.find_entry("dup")


def test_saved_h3_collision_is_ambiguous(world, monkeypatch, tmp_path):
    import sys
    from types import ModuleType

    saved = {"id": "h3", "kind": "video", "modes": ["t2v"], "bundle": str(tmp_path / "saved.py"),
             "needs": [], "binds": {}, "defaults": {}}
    fake_entries = ModuleType("vibecomfy.entries")
    fake_entries.discover_entries = lambda: [saved]
    fake_package = ModuleType("vibecomfy")
    fake_package.entries = fake_entries
    monkeypatch.setitem(sys.modules, "vibecomfy", fake_package)
    monkeypatch.setitem(sys.modules, "vibecomfy.entries", fake_entries)
    monkeypatch.setattr(entries, "user_entries", world.real_user_entries)
    rows = [row for row in entries.user_entries() if row["id"] == "h3"]
    assert len(rows) == 2
    with pytest.raises(ValueError, match="ambiguous"):
        entries.find_entry("h3")


def test_inactive_yaml_is_not_projected(world):
    listed = {row["id"] for row in entries.contributed_entries()}
    assert "idle-entry" not in listed
    assert "idle-active" in listed
    admitted = {row["id"] for row in workflows.workflow_entries(world.registry)}
    assert "idle-entry" not in admitted
    assert "idle-active" in admitted


def test_missing_owner_refuses_without_import(world):
    forged = {**_contributed(world, "good-entry"), "contribution": "ghost.missing"}
    with pytest.raises(ValueError, match="workflow input inspection is unavailable"):
        entries.inspect_entry_inputs(forged, {}, registry=world.registry)
    assert not entries.publishes_source(forged, registry=world.registry)
    assert entries.entry_hooks(forged, registry=world.registry) == {}
    assert not world.markers["good"].exists()


def test_stale_owner_and_stale_entry_refuse_before_import(world):
    from astrid.core.extensions.registry import ExtensionUnavailable

    retained = world.registry.resolve("vibecomfy.workflows", "good.good")
    manifest = world.packs["good"] / "extensions" / "vibecomfy.workflows" / "good.yaml"
    manifest.write_text(_manifest("good-entry").replace("Test good-entry", "Replacement summary"),
                        encoding="utf-8")
    world.registry.load(refresh=True)
    world.markers["good"].unlink(missing_ok=True)
    with pytest.raises(ExtensionUnavailable):
        workflows.hook(world.registry, retained, "build")
    assert not world.markers["good"].exists()

    stale = _contributed(world, "broken-entry")
    broken_manifest = world.packs["broken"] / "extensions" / "vibecomfy.workflows" / "broken.yaml"
    broken_manifest.write_text(_manifest("broken-entry", bundle="other.py"), encoding="utf-8")
    world.registry.load(refresh=True)
    with pytest.raises(ValueError, match="workflow input inspection is unavailable"):
        entries.inspect_entry_inputs(stale, {}, registry=world.registry)
    assert entries.entry_hooks(stale, registry=world.registry) == {}
    assert not world.markers["broken"].exists()


def test_changed_hook_file_at_the_same_path_reloads(world, tmp_path):
    entry = _contributed(world, "good-entry")
    first = entries.entry_hooks(entry, registry=world.registry)
    assert first["build"]({}, {}, tmp_path)["plan"] == "good-v1"
    hooks_path = world.packs["good"] / "extensions" / "vibecomfy.workflows" / "hooks.py"
    hooks_path.write_text(_hooks(world.markers["good"], "good-v2-longer"), encoding="utf-8")
    second = entries.entry_hooks(entry, registry=world.registry)
    assert second["build"]({}, {}, tmp_path)["plan"] == "good-v2-longer"


def test_engine_workflow_cache_drains_on_bundle_revision_change(world, monkeypatch, tmp_path):
    engine_path = (Path(__file__).resolve().parents[3]
                   / "astrid/packs/vibecomfy/extensions/generation.engine/comfyui_engine.py")
    spec = importlib.util.spec_from_file_location("ex9_comfyui_engine", engine_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    bundle = tmp_path / "bundle.py"
    bundle.write_text("one\n", encoding="utf-8")
    monkeypatch.setattr(entries, "_load_entry_workflow",
                        lambda entry: Path(entry["bundle"]).read_text(encoding="utf-8").strip())
    entry = {"bundle": str(bundle)}
    assert module._workflows(entry) == ["one"]
    assert module._workflows(entry) is module._workflows(entry)
    bundle.write_text("two-two\n", encoding="utf-8")
    assert module._workflows(entry) == ["two-two"]
