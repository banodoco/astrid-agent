"""PK-1: one read-only relationship view over admitted packs and extension points.

Every synthetic test builds its packs under ``tmp_path`` and injects a fake ``discover``; the real
home, the real packs and the real project config are never read (``disabled_ids`` is patched to an
empty set). One test then projects the real ``generation.engine`` example.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.extensions import registry as reg
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.extensions.scopes import Root
from astrid.core.pack.relationships import (
    SHARED_CALLER_FIXTURE,
    build_relationship_view,
    public_call,
)
from astrid.core.pack.transaction import GroupSnapshot

POINT = """description: {description}
version: 1
min_supported: 1
side: client
cardinality: many
effects_allowed: [none, read]
protocol: data
"""

CONTRIBUTION = "api: 1\nsummary: {summary}\nexample: run it\neffects: none\n"

CALL = {"caller": "caller", "host": "host_one", "entry": "widget",
        "operation": "reference.strength", "version": 1, "summary": "Reference strength"}


@dataclass(frozen=True)
class _Record:
    """Shaped like astrid.core.pack.discovery.DiscoveredPack: id, pack_dir, pack.version."""

    id: str
    pack_dir: Path
    version: str = "1.0.0"

    @property
    def pack(self) -> SimpleNamespace:
        return SimpleNamespace(version=self.version)


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _point(root: Path, pack_id: str, name: str, description: str) -> None:
    _write(root / pack_id / "extensions" / "points" / f"{name}.yaml", POINT.format(description=description))


def _contribution(root: Path, pack_id: str, point: str, key: str, summary: str) -> None:
    _write(root / pack_id / "extensions" / point / f"{key}.yaml", CONTRIBUTION.format(summary=summary))


def _entry(pack_id: str, *, requires=(), recommends=(), entries=()) -> dict:
    return {"pack_id": pack_id, "dependencies": {"packs": list(requires)},
            "default_addons": list(recommends), "normal_entrypoints": list(entries)}


@pytest.fixture(autouse=True)
def _no_real_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())


@pytest.fixture
def world(tmp_path: Path) -> SimpleNamespace:
    """Two declared hosts, one toolkit on both, one caller, one required dependency, one rogue."""
    packs = tmp_path / "packs"
    _point(packs, "host_one", "widget", "Host one widget surface.")
    _point(packs, "host_two", "gadget", "Host two gadget surface.")
    _contribution(packs, "toolkit", "host_one.widget", "one_palette", "Toolkit palette for host one.")
    _contribution(packs, "toolkit", "host_two.gadget", "two_palette", "Toolkit palette for host two.")
    _contribution(packs, "reuser", "host_one.widget", "palette", "Reused key for host one.")
    _contribution(packs, "reuser", "host_two.gadget", "palette", "Reused key for host two.")
    _contribution(packs, "rogue", "host_one.widget", "sneak", "Undeclared owner.")
    _contribution(packs, "caller", "host_two.gadget", "gadget_extra", "Declared caller contribution.")
    records = [_Record(pack_id, packs / pack_id)
               for pack_id in ("host_one", "host_two", "toolkit", "reuser", "rogue", "caller")]
    registry = ExtensionRegistry(
        roots=[Root("installed", packs, True, "test pack")],
        sdk_root=tmp_path / "no-sdk" / "extensions",
        discover=lambda **_: list(records),
    ).load()
    index = {"packs": [
        _entry("host_one", recommends=("toolkit",), entries=("host_one.widget",)),
        _entry("host_two", entries=("host_two.gadget",)),
        _entry("toolkit", requires=("host_one", "host_two")),
        _entry("reuser", requires=("host_one", "host_two")),
        _entry("rogue"),
        _entry("caller", requires=("host_two", "required_dep"), entries=("caller.run",)),
        _entry("required_dep"),
    ]}
    return SimpleNamespace(registry=registry, index=index, packs=packs)


def _view(world: SimpleNamespace, **kwargs) -> dict:
    return build_relationship_view(registry=world.registry, index=world.index, **kwargs)


def _packs(view: dict) -> dict[str, dict]:
    return {row["pack_id"]: row for row in view["packs"]}


def test_view_follows_each_relationship_in_both_directions(world):
    packs = _packs(_view(world))

    assert [(edge["point"], edge["owner"]) for edge in packs["toolkit"]["extends"]] == [
        ("host_one.widget", "host_one"), ("host_two.gadget", "host_two")]
    assert [edge["pack_id"] for edge in packs["host_one"]["extended_by"]] == ["reuser", "rogue", "toolkit"]
    assert [edge["pack_id"] for edge in packs["host_two"]["extended_by"]] == ["caller", "toolkit"]

    assert packs["host_one"]["recommends"] == ["toolkit"]
    assert packs["toolkit"]["recommended_by"] == ["host_one"]
    assert packs["caller"]["requires"] == ["host_two", "required_dep"]
    assert packs["required_dep"]["required_by"] == ["caller"]
    assert packs["required_dep"]["recommends"] == [] and packs["required_dep"]["recommended_by"] == []


def test_one_installed_id_covers_two_hosts(world):
    view = _view(world)
    assert [row["pack_id"] for row in view["packs"]].count("toolkit") == 1
    toolkit = _packs(view)["toolkit"]
    assert {edge["owner"] for edge in toolkit["extends"]} == {"host_one", "host_two"}
    assert toolkit["installed"] is False  # no admitted group was read here


def test_declared_dependencies_and_calls_never_become_actual_use(world):
    packs = _packs(_view(world, calls=[CALL]))
    assert packs["caller"]["calls"] == [{"host": "host_one", "entry": "widget",
                                         "operation": "reference.strength", "version": 1,
                                         "summary": "Reference strength"}]
    assert packs["host_one"]["used_by"] == []
    assert packs["required_dep"]["used_by"] == []

    receipt = {**CALL, "receipt": {"request_digest": "q9", "applied": True}}
    packs = _packs(_view(world, calls=[CALL], receipts=[receipt]))
    assert [row["pack_id"] for row in packs["host_one"]["used_by"]] == ["caller"]
    assert packs["host_one"]["used_by"][0]["receipt"] == {"request_digest": "q9", "applied": True}

    with pytest.raises(ValueError, match="receipt"):
        _view(world, receipts=[CALL])


def test_undeclared_point_owner_is_rejected(world):
    problems = [row for row in _view(world)["problems"] if row["kind"] == "undeclared_owner"]
    assert [row["id"] for row in problems] == ["rogue.sneak"]
    assert problems[0]["path"] == str(world.packs / "rogue/extensions/host_one.widget/sneak.yaml")
    assert "host_one" in problems[0]["fix"]
    assert "dependencies.packs" in problems[0]["fix"]


def test_no_active_entry_from_unadmitted_metadata(world):
    packs = _packs(_view(world))
    # The admitted-entry projection reports why an entry is not active (8d697c40a).
    assert packs["caller"]["installed"] is False
    assert packs["caller"]["public_entries"] == [
        {"id": "caller.run", "active": False, "status": "not_installed"}]
    assert packs["caller"]["origin"] is None

    group = GroupSnapshot(
        "a" * 32, 3, {"caller": world.packs / "caller"}, (),
        {"caller": {"packId": "caller", "committedRevision": 3, "transactionId": "a" * 32}},
        False,
        {"caller": {"origin": "user", "source": "file:///fixture/caller",
                    "commit": "1" * 40, "digest": "2" * 64}},
    )
    packs = _packs(build_relationship_view(group=group, registry=world.registry, index=world.index))
    assert packs["caller"]["installed"] is True
    # Installed is necessary, not sufficient: the entrypoint must resolve to exactly one
    # admitted public workflow entry of that pack. This caller's contributions sit under
    # host_two.gadget and publish no workflow entry, so its index metadata alone never
    # makes an entry active ("no active entry from unadmitted metadata").
    assert packs["caller"]["public_entries"] == [
        {"id": "caller.run", "active": False, "status": "not_admitted"}]
    assert packs["caller"]["origin"] == "user"
    assert packs["caller"]["digest"] == "2" * 64
    assert packs["host_two"]["installed"] is False
    assert packs["toolkit"]["installed"] is False


def test_repeated_key_across_points_is_diagnosed_before_activation(world):
    problems = [row for row in _view(world)["problems"] if row["kind"] == "repeated_key"]
    assert len(problems) == 1
    problem = problems[0]
    first = str(world.packs / "reuser/extensions/host_one.widget/palette.yaml")
    second = str(world.packs / "reuser/extensions/host_two.gadget/palette.yaml")
    assert problem["id"] == "reuser.palette"
    assert problem["path"] == second
    assert first in problem["error"] and second in problem["error"]
    assert "host_one.widget" in problem["error"] and "host_two.gadget" in problem["error"]
    assert problem["fix"].endswith("host_one_palette")
    # The hidden contribution is still reported by the registry itself.
    assert [row["id"] for row in _view(world)["problems"] if row["kind"] == "shadowed"] == ["reuser.palette"]


def test_shared_caller_fixture_identity_is_the_versioned_operation_not_the_display_intent():
    relabelled = public_call({"caller": "retake", "host": "steerable_motion", "entry": "h3",
                              "operation": "reference.strength", "version": 1,
                              "summary": "How strong the reference is"})
    next_version = public_call({"caller": "retake", "host": "steerable_motion", "entry": "h3",
                                "operation": "reference.strength", "version": 2,
                                "summary": "Reference strength"})

    assert SHARED_CALLER_FIXTURE.identity == relabelled.identity == (
        "steerable_motion", "h3", "reference.strength", 1)
    assert SHARED_CALLER_FIXTURE.summary == "Reference strength"
    assert next_version.identity != SHARED_CALLER_FIXTURE.identity

    with pytest.raises(ValueError, match="operation"):
        public_call({"caller": "retake", "host": "steerable_motion", "entry": "h3",
                     "operation": "Reference strength", "version": 1})
    with pytest.raises(ValueError, match="version"):
        public_call({"caller": "retake", "host": "steerable_motion", "entry": "h3",
                     "operation": "reference.strength", "version": 0})


def test_real_generation_engine_example_projects_without_loading_entries():
    # ``astrid.core.pack`` keeps no import edge into ``astrid.core.extensions``, so the
    # caller loads the registry and hands it in.
    view = build_relationship_view(registry=ExtensionRegistry().load())
    packs = _packs(view)

    assert packs["vibecomfy"]["extends"] == [{
        "pack_id": "vibecomfy", "point": "generation.engine", "owner": "generation",
        "contribution": "vibecomfy.comfyui", "key": "comfyui", "state": "active"}]
    # cloud_tools registers a real generation.machine contribution
    # (astrid/packs/cloud_tools/extensions/generation.machine/modal.yaml, e4577a5bd).
    assert [edge["pack_id"] for edge in packs["generation"]["extended_by"]] == [
        "cloud_tools", "generation", "runpod", "vibecomfy", "wan2gp"]
    assert not [row for row in view["problems"] if row["kind"] == "undeclared_owner"]
    assert view["revision"] == 0 and view["transaction_id"] is None
