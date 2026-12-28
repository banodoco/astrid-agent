"""Newly installed animations/transitions are discoverable without a restart (#1564).

Plan 78 bounded same-process rediscovery to effect lookup paths. A transition
or animation installed after startup must likewise appear in reader membership
and in a default renderer snapshot, while an explicit registry snapshot, its
pack roots, owner and revision stay pinned (a wrong revision still refuses).
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from astrid.core.element import catalog
from astrid.core.element.registry import clear_default_registry_cache
from tests.core.test_elements_registry import finalize_v3_pack, write_pack_element


@pytest.fixture(autouse=True)
def _isolate_registry_cache(monkeypatch):
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    clear_default_registry_cache()
    yield
    clear_default_registry_cache()


def _install_startup_packs(packs: Path) -> None:
    write_pack_element(packs / "demo", "transitions", "base-fade", pack_id="demo", label="Base")
    write_pack_element(packs / "demo", "animations", "base-pop", pack_id="demo", label="BasePop")
    finalize_v3_pack(packs / "demo", [("transitions", "base-fade"), ("animations", "base-pop")])


def _install_fresh_packs(packs: Path) -> None:
    write_pack_element(packs / "fresh", "transitions", "fresh-fade", pack_id="fresh", label="Fresh")
    write_pack_element(packs / "fresh", "animations", "fresh-pop", pack_id="fresh", label="FreshPop")
    finalize_v3_pack(packs / "fresh", [("transitions", "fresh-fade"), ("animations", "fresh-pop")])


def test_catalog_membership_discovers_new_transition_while_peer_publishes(tmp_path, monkeypatch):
    packs = tmp_path / "packs"
    packs.mkdir(parents=True)
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(packs))
    clear_default_registry_cache()
    _install_startup_packs(packs)
    assert "base-fade" in catalog.list_transition_ids()
    assert "base-pop" in catalog.list_animation_ids()

    _install_fresh_packs(packs)

    from astrid.core.element import registry as registry_module

    # A peer publication holds the non-blocking refresh gate: plain loads serve
    # the stale snapshot, but membership discovery must still answer fresh.
    assert registry_module._default_registry_refresh_lock.acquire(blocking=False)
    try:
        assert "fresh-fade" in catalog.list_transition_ids()
        assert "fresh-pop" in catalog.list_animation_ids()
        from astrid.core.rendering._effect_registry import discover_plugins

        assert "fresh-fade" in discover_plugins("transitions", verify_public=False)
        assert "fresh-pop" in discover_plugins("animations", verify_public=False)
    finally:
        registry_module._default_registry_refresh_lock.release()


def test_clip_fields_discovers_new_animation_without_restart(tmp_path, monkeypatch):
    from astrid.core.timeline import clip_fields

    anim_dir = tmp_path / "animations"
    (anim_dir / "one").mkdir(parents=True)
    (anim_dir / "one" / "element.yaml").write_text(
        json.dumps({"id": "one", "metadata": {"phase": "entrance"}}), encoding="utf-8")
    monkeypatch.setattr(clip_fields, "_ANIMATIONS_DIR", anim_dir)
    cache_clear = getattr(clip_fields._animations, "cache_clear", None)
    if cache_clear is not None:
        cache_clear()
    assert clip_fields._animation_ids("entrance") == ["one"]

    (anim_dir / "two").mkdir(parents=True)
    (anim_dir / "two" / "element.yaml").write_text(
        json.dumps({"id": "two", "metadata": {"phase": "entrance"}}), encoding="utf-8")

    assert clip_fields._animation_ids("entrance") == ["one", "two"]
    stored_path, stored = clip_fields.coerce("entrance", "two 0.4s")
    assert stored["type"] == "two"


def test_public_registry_membership_rediscovers_after_package_update(tmp_path, monkeypatch):
    from astrid.core.rendering import _effect_registry as generator

    project = tmp_path / "remotion"
    package = project / "node_modules" / "@banodoco" / "timeline-composition"
    package.mkdir(parents=True)
    manifest = package / "package.json"
    manifest.write_text('{"name": "@banodoco/timeline-composition", "version": "1"}\n', encoding="utf-8")
    monkeypatch.setenv("ASTRID_REMOTION_PROJECT_DIR", str(project))
    monkeypatch.setenv("ASTRID_NODE_EXECUTABLE", "/bin/true")
    old_cache = generator._PUBLIC_REGISTRY_CACHE
    generator._PUBLIC_REGISTRY_CACHE = {}
    memberships = iter([
        {"effects": [], "animations": ["anim-one"], "transitions": ["trans-one"]},
        {"effects": [], "animations": ["anim-one", "anim-two"],
         "transitions": ["trans-one", "trans-two"]},
    ])

    class _Result:
        returncode = 0
        stderr = ""

        def __init__(self, stdout):
            self.stdout = stdout

    def fake_run(*_args, **_kwargs):
        return _Result(json.dumps(next(memberships)))

    monkeypatch.setattr(generator.subprocess, "run", fake_run)
    try:
        first = generator._public_registry_ids()
        assert first["animations"] == frozenset({"anim-one"})
        assert first["transitions"] == frozenset({"trans-one"})

        # Reinstalling/updating the package in place rewrites its manifest.
        manifest.write_text('{"name": "@banodoco/timeline-composition", "version": "2"}\n', encoding="utf-8")
        stamp = manifest.stat()
        os.utime(manifest, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 2_000_000_000))

        second = generator._public_registry_ids()
        assert second["animations"] == frozenset({"anim-one", "anim-two"})
        assert second["transitions"] == frozenset({"trans-one", "trans-two"})
    finally:
        generator._PUBLIC_REGISTRY_CACHE = old_cache


def test_explicit_snapshot_roots_owner_and_revision_are_preserved(tmp_path, monkeypatch):
    packs = tmp_path / "packs"
    packs.mkdir(parents=True)
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(packs))
    clear_default_registry_cache()
    _install_startup_packs(packs)

    from astrid.core.element.registry import load_default_registry
    from astrid.core.rendering._effect_registry import discover_plugins

    snapshot = load_default_registry()
    assert "fresh-fade" not in [item.id for item in snapshot.list(kind="transitions")]

    _install_fresh_packs(packs)

    # The explicit snapshot still answers for the old corpus only.
    assert "fresh-fade" not in discover_plugins("transitions", registry=snapshot, verify_public=False)
    assert "base-fade" in discover_plugins("transitions", registry=snapshot, verify_public=False)

    # Owner and revision pins still select exactly one definition, and a
    # wrong revision refuses instead of falling through to rediscovery.
    from astrid.core.element.catalog import _element_revision

    definition = snapshot.get("transitions", "base-fade", pack_id="demo")
    revision = _element_revision(definition)
    assert snapshot.get("transitions", "base-fade", pack_id="demo", revision=revision).id == "base-fade"
    with pytest.raises(KeyError):
        snapshot.get("transitions", "base-fade", pack_id="demo", revision="sha256:" + "0" * 64)
    with pytest.raises(KeyError):
        snapshot.get("transitions", "base-fade", pack_id="fresh", revision=revision)
