"""EX-3: a machine job is routed through the admitted pack's own transport.

The host must resolve its steps from the exact admitted contribution (owner,
point contribution, entry, pack root and current bundle), never from the entry
name and never through a private import of the built-in H3 pack. A contribution
that ships a ``transport`` factory beside its hooks owns its host steps; one
that does not admits no transport, so the built-in H3 steps stay the built-in
pack's alone.
"""
from __future__ import annotations

import sys
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace

import pytest

from astrid.core.extensions import registry as registry_module
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.extensions.scopes import Root
from astrid.core.generation import entries
from astrid.packs.vibecomfy import local_job

_CONTROLLER = """api: 1
summary: Test workflow controller
example: Generate with example
effects: none
ready_root: ../../ready
entries:
  - id: example
    kind: video
    modes: [v2v]
    bundle: workflow.py
    inputs:
      - {name: source_files, type: file_map}
build: hooks.py:build
"""

_BUILD = """def build(inputs, files, out):
    return {'workflow': 'graph'}
"""

_CONTRIBUTED_TRANSPORT = """

def transport():
    return _ContributedTransport()


class _ContributedTransport:
    def validate_prepared_source(self, inputs, files):
        return None
"""


def _registry(monkeypatch, tmp_path, *, contributed_transport: str):
    source = Path(__file__).resolve().parents[1] / "astrid/packs/vibecomfy/extensions/points"
    point_owner = tmp_path / "vibecomfy"
    points = point_owner / "extensions" / "points"
    points.mkdir(parents=True)
    for name in ("workflows.yaml", "workflows.schema.json"):
        copyfile(source / name, points / name)

    fake = tmp_path / "example"
    folder = fake / "extensions" / "vibecomfy.workflows"
    folder.mkdir(parents=True)
    (fake / "ready").mkdir()
    (folder / "controller.yaml").write_text(_CONTROLLER, encoding="utf-8")
    (folder / "hooks.py").write_text(_BUILD + contributed_transport, encoding="utf-8")

    root = Root("installed", tmp_path, True, "test pack")
    fake_packs = [
        SimpleNamespace(id=path.name, pack_dir=path, pack=SimpleNamespace(version="1.0"))
        for path in (point_owner, fake)
    ]
    monkeypatch.setattr(registry_module, "disabled_ids", lambda: frozenset())
    registry = ExtensionRegistry(roots=[root], sdk_root=tmp_path / "sdk", discover=lambda **_: fake_packs).load()
    assert not registry.problems()
    monkeypatch.setattr("astrid.core.extensions.scopes.contribution_roots", lambda: [root])
    monkeypatch.setattr(entries, "user_entries", entries.contributed_entries)
    monkeypatch.setattr(entries, "action_entries", lambda: [])
    return registry


def test_admitted_transport_comes_from_the_contributed_hooks(monkeypatch, tmp_path):
    registry = _registry(monkeypatch, tmp_path, contributed_transport=_CONTRIBUTED_TRANSPORT)
    described = entries.find_entry("example")

    transport = local_job._admitted_transport(described, registry)

    assert type(transport).__name__ == "_ContributedTransport"


def test_a_contribution_without_transport_admits_none_and_loads_no_builtin_h3(monkeypatch, tmp_path):
    registry = _registry(monkeypatch, tmp_path, contributed_transport="")
    described = entries.find_entry("example")
    before = set(sys.modules)

    assert local_job._admitted_transport(described, registry) is None
    # Transport is admitted per contribution, so resolving an unrelated pack
    # never drags an H3 generator pack's modules (``generation``, ``h3``,
    # ``providers``: top-level names of the generator's own root) into the process.
    newly_loaded = {name for name in set(sys.modules) - before
                    if name.partition(".")[0] in {"generation", "h3", "providers"}}
    assert not newly_loaded


def test_an_unadmitted_entry_resolves_no_transport(monkeypatch, tmp_path):
    registry = _registry(monkeypatch, tmp_path, contributed_transport=_CONTRIBUTED_TRANSPORT)
    # A row whose contribution is not the admitted one must not resolve steps.
    stray = {"id": "example", "contribution": "not.admitted", "pack_root": str(tmp_path / "other"),
             "bundle": str(tmp_path / "other" / "workflow.py")}

    assert local_job._admitted_transport(stray, registry) is None
