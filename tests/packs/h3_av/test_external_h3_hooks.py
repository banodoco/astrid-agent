"""R1.13: listing imports no hook, even with unrelated extension modules already loaded.

``test_listing_is_static_and_imports_no_hook`` in
``tests/integrations/test_installed_workflow_contributor.py`` must forbid only the imports
listing itself causes, not every ``_astrid_ext_`` module an earlier extension test already
loaded. An earlier extension test (``tests/test_external_h3_hooks.py``) leaves ``_astrid_ext_``
modules in ``sys.modules``; this proves the contract on the selected fixture, so the
contributor module's assertion holds whether it runs before or after the other extension tests.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

from astrid.core.extensions import registry as registry_module
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.extensions.scopes import Root
from astrid.core.generation import entries, workflows

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "tests" / "fixtures" / "workflow_contributor"
POINTS = ROOT / "astrid" / "packs" / "vibecomfy" / "extensions" / "points"

DYNAMIC = "second"
TEMPLATE_ONLY = "second-fixed"


def _loaded_hooks() -> set[str]:
    return {name for name in sys.modules if name.startswith("_astrid_ext_")}


def _installed(monkeypatch, tmp_path):
    """The selected fixture installed exactly as the contributor module installs it."""
    points = tmp_path / "vibecomfy" / "extensions" / "points"
    points.mkdir(parents=True)
    for name in ("workflows.yaml", "workflows.schema.json"):
        shutil.copy2(POINTS / name, points / name)
    pack = tmp_path / "workflow_contributor"
    shutil.copytree(FIXTURE, pack)

    root = Root("installed", tmp_path, True, "test pack")
    fake_packs = [SimpleNamespace(id=path.name, pack_dir=path, pack=SimpleNamespace(version="1.0"))
                  for path in (tmp_path / "vibecomfy", pack)]
    monkeypatch.setattr(registry_module, "disabled_ids", lambda: frozenset())
    monkeypatch.setattr("astrid.core.extensions.scopes.contribution_roots", lambda: [root])
    monkeypatch.setattr(entries, "user_entries", entries.contributed_entries)
    monkeypatch.setattr(entries, "action_entries", lambda: [])
    monkeypatch.setattr(entries, "ready_entries", lambda: [])
    registry = ExtensionRegistry(roots=[root], sdk_root=tmp_path / "sdk",
                                 discover=lambda **_: fake_packs).load()
    assert not registry.problems()
    return registry


def test_listing_adds_no_hook_when_unrelated_modules_are_loaded(monkeypatch, tmp_path):
    registry = _installed(monkeypatch, tmp_path)

    # Listing projects lazy placeholders; it imports no hook of its own.
    imported = _loaded_hooks()
    rows = entries.contributed_entries()
    assert {DYNAMIC, TEMPLATE_ONLY} <= {row["id"] for row in rows}
    assert _loaded_hooks() == imported

    # An earlier extension test leaves ``_astrid_ext_`` modules loaded; resolving the
    # fixture's own hooks does the same, so the assertion above is not vacuous.
    dynamic = next(row for row in rows if row["id"] == DYNAMIC)
    assert set(entries.entry_hooks(dynamic, registry=registry)) == {"build", "after_outputs"}
    loaded = _loaded_hooks()
    assert loaded > imported, "resolving the fixture's hooks should import an _astrid_ext_ module"

    # Listing again, with that module already loaded, still adds none.
    admitted = {row["id"] for row in workflows.workflow_entries(registry)}
    assert {DYNAMIC, TEMPLATE_ONLY} <= admitted
    assert _loaded_hooks() == loaded
