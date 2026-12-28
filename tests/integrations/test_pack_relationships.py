"""PK-4a: one installed host joins the App Settings operation and the CLI inspection.

The App Settings client speaks the fixed pack-management v1 operation the Runtime
door dispatches to (``astrid.core.pack.pack_management``); the CLI inspection is
``astrid packs inspect --relationships`` (``astrid.core.pack.cli_inspect``). Both
project the PK-1 relationship view over the same admitted collection, so they
must agree on every installed pack after every change.

This module drives one real journey over the stock Steerable Motion host and its
four ``default_addons`` — a direct host install with different-source extras
skipped, the approved bundle with NKD, a removable third-party provider, and an
opt-out through upgrade and restoration — and checks the two surfaces agree after
every change. PK-1's frozen caller fixture and stand-ins for the missing defaults
(``ramp`` and ``context_smashing``) prove all four companion choices. The join is
real: a mocked transport that returns a canned view fails it.
"""
from __future__ import annotations

import dataclasses
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.extensions import registry as reg
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.pack import capabilities, cli_inspect, pack_management
from astrid.core.pack import relationships
from astrid.core.pack.relationships import (
    SHARED_CALLER_FIXTURE,
    build_relationship_view,
    read_receipts,
    record_receipt,
)
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.transaction import install_group, read_group
from tests.helpers.steerable_motion import host_packages
from tests.packs.h3_av.stock_bundle import StockSource

HOST = "steerable_motion"
CHOICES = ("nkd", "ramp", "dials", "context_smashing")
PROVIDER_POINT = "steerable_motion.provider"
ATTEMPT = "a" * 32
#: The stock host declares these distributions; the group install checks them against this interpreter.
PACKAGES = host_packages()


# --- the fixture source: the stock host, its companions and one caller -----------------


def _pack_yaml(pack_id: str, *, requires: tuple[str, ...] = (HOST,),
               entrypoints: tuple[str, ...] = ()) -> str:
    lines = [
        "schema_version: 3",
        f"id: {pack_id}",
        f"name: {pack_id}",
        "version: 1.0.0",
        'pack_api: "2.3"',
        "status: experimental",
        "domain: generation",
        "visibility: visible",
        "dependencies:",
        f"  packs: [{', '.join(requires)}]",
        "documentation: {kind: none, reason: Fixture.}",
    ]
    if entrypoints:
        lines += ["agent:", f"  normal_entrypoints: [{', '.join(entrypoints)}]"]
    return "\n".join(lines) + "\n"


def _provider_contribution(summary: str) -> str:
    """A data-only provider contribution that satisfies ``steerable_motion.provider`` v1."""
    return (
        "api: 1\n"
        f"summary: {summary}\n"
        "example: Select this provider for reference.strength.\n"
        "effects: none\n"
        "sockets: []\n"
        "nodes:\n"
        "- repository: https://github.com/WASasquatch/ramp-comfyui.git\n"
        "  commit: bdb2ecc7779f5d8cd84736ec48c122331fd02189\n"
        "  classes: [RAMPStrength]\n"
        "ports: {}\n"
        "parameters_schema:\n"
        "  type: object\n"
        "  additionalProperties: false\n"
        "clocks: {}\n"
        "footprint:\n"
        "  writes: []\n"
        "  requirements: []\n"
        "  refuses: []\n"
        "dependencies: []\n"
        "capabilities: {}\n"
        "actions: []\n"
        "intent:\n"
        "  line: Apply a strength anchor.\n"
        "  choose_when: A reference strength is wanted.\n"
        "  gives_up: No new lever.\n"
        "templates:\n"
        '- "ramp:strength"\n'
        "skill_section: docs/SKILL.md#availability\n"
    )


def _write_pack(root: Path, pack_id: str, *, provider: bool = False,
                requires: tuple[str, ...] = (HOST,),
                entrypoints: tuple[str, ...] = ()) -> None:
    folder = root / pack_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "pack.yaml").write_text(
        _pack_yaml(pack_id, requires=requires, entrypoints=entrypoints), encoding="utf-8")
    (folder / "payload.txt").write_text(f"{pack_id} stand-in\n", encoding="utf-8")
    if provider:
        extension = folder / "extensions" / PROVIDER_POINT
        extension.mkdir(parents=True, exist_ok=True)
        (extension / "strength.yaml").write_text(
            _provider_contribution(f"{pack_id} strength provider (fixture)."), encoding="utf-8")


def _stage(source: StockSource) -> None:
    """The stock host, its NKD and Dials companions, two stand-ins and one caller."""
    source.stage_stock()
    _write_pack(source.work, "ramp", provider=True)          # third-party provider stand-in
    _write_pack(source.work, "context_smashing")             # missing-default stand-in
    _write_pack(source.work, "retake", entrypoints=("retake.run",))


def _manifest(source: StockSource) -> dict:
    """One release manifest: the host is the install root; its four companions are pinned."""
    return {"agent": {"sha": "fixture"}, "requested_packs": [HOST],
            "packs": source.manifest((HOST, *CHOICES))["packs"]}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    # The management operation and the CLI inspection both resolve the canonical
    # collection from ``$HOME``; pin it so the join reads one collection.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    monkeypatch.delenv("ASTRID_USER_PACKS", raising=False)
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())

    source = StockSource(tmp_path / "source")
    _stage(source)
    source.publish()
    root = Path.home() / "Astrid" / "packs"
    return SimpleNamespace(source=source, root=root, manifest=_manifest(source))


# --- the two surfaces -----------------------------------------------------------------


def _app_settings(world: SimpleNamespace, request: dict) -> dict:
    """The fixed pack-management v1 operation the Runtime door dispatches to."""
    return pack_management.handle(request, packs_root=world.root, manifest=world.manifest,
                                  python_packages=PACKAGES)


def _app_view(world: SimpleNamespace) -> dict:
    return _app_settings(world, {"version": 1, "action": "view"})["view"]


def _app_preview(world: SimpleNamespace, selected=(), declined=(), restored=()) -> dict:
    revision = read_group(world.root).revision
    request = {"version": 1, "action": "preview", "revision": revision,
               "selected": list(selected), "declined": list(declined)}
    if restored:
        request["restored"] = list(restored)
    return _app_settings(world, request)["preview"]


def _app_commit(world: SimpleNamespace, preview: dict, *, selected, declined,
                attempt: str = ATTEMPT, restored=()) -> dict:
    identities = {**preview["identities"], **{pack_id: preview["restorable_identities"][pack_id]
                                              for pack_id in restored}}
    request = {"version": 1, "action": "commit", "revision": preview["revision"],
               "selected": sorted(selected), "declined": sorted(declined),
               "identities": identities, "review": preview["review"], "attempt_id": attempt}
    if restored:
        request["restored"] = sorted(restored)
    return _app_settings(world, request)["receipt"]


def _cli_inspection(pack_id: str, capsys: pytest.CaptureFixture) -> dict:
    """``astrid packs inspect <pack_id> --relationships --json`` over the same collection."""
    assert cli_inspect._inspect_relationships(pack_id=pack_id, json_output=True) == 0
    return json.loads(capsys.readouterr().out)


def _join(world: SimpleNamespace, pack_id: str, capsys: pytest.CaptureFixture) -> tuple[dict, dict]:
    """The App Settings view and the CLI inspection must agree on one pack, exactly."""
    view = _app_view(world)
    cli = _cli_inspection(pack_id, capsys)
    assert cli["revision"] == view["revision"]
    assert cli["transaction_id"] == view["transaction_id"]
    row = next(row for row in view["packs"] if row["pack_id"] == pack_id)
    assert cli["pack"] == row
    return view, cli


def _installed(view: dict) -> set[str]:
    return {row["pack_id"] for row in view["packs"] if row["installed"]}


def _install_host(world: SimpleNamespace) -> None:
    """A direct host install with no approved pins: the host alone, no companions."""
    install_group(source=world.source.bare, revision=world.source.commit, packs={HOST: HOST},
                  packs_root=world.root, python_packages=PACKAGES, origin="user")


# --- direct host install --------------------------------------------------------------


def test_direct_host_install_skips_different_source_extras(world, tmp_path, capsys):
    """A host installed from one source skips companions pinned in another; the join still holds."""
    other = StockSource(tmp_path / "other")
    _stage(other)
    other.publish()
    foreign = other.manifest((HOST, *CHOICES))  # pins name a different repository

    result = install_group(source=world.source.bare, revision=world.source.commit,
                           packs={HOST: HOST}, approved_pins=foreign["packs"], packs_root=world.root,
                           python_packages=PACKAGES, origin="user")

    assert set(read_group(world.root).paths) == {HOST}
    assert {(child, reason) for _, child, reason in result.default_addons.skipped} == {
        (child, "different_source") for child in CHOICES}

    view, cli = _join(world, HOST, capsys)
    assert _installed(view) == {HOST}
    assert cli["pack"]["installed"] is True
    assert cli["pack"]["origin"] == "user"


# --- the approved bundle with NKD -----------------------------------------------------


def test_app_settings_selects_nkd_only_and_the_cli_inspection_agrees(world, capsys):
    """The App Settings operation offers all four choices; selecting NKD installs exactly it."""
    preview = _app_preview(world, selected=["nkd"], declined=["ramp", "dials", "context_smashing"])
    assert preview["offered"] == sorted(CHOICES)
    assert preview["add"] == ["nkd"] and preview["remove"] == [] and preview["kept"] == []
    assert set(preview["identities"]) == set(CHOICES)

    receipt = _app_commit(world, preview, selected=["nkd"],
                          declined=["ramp", "dials", "context_smashing"])
    state = read_group(world.root)
    assert set(state.paths) == {HOST, "nkd"}
    assert state.removals == ("context_smashing", "dials", "ramp")

    view, cli = _join(world, HOST, capsys)
    assert view["revision"] == receipt["revision"]
    assert _installed(view) == {HOST, "nkd"}
    assert cli["pack"]["installed"] is True
    nkd = next(row for row in view["packs"] if row["pack_id"] == "nkd")
    assert nkd["installed"] is True and nkd["recommended_by"] == [HOST]
    # A declined companion is tombstoned, never installed: it is not a discoverable row.
    assert {"ramp", "dials", "context_smashing"}.isdisjoint(
        row["pack_id"] for row in view["packs"])


# --- a removable third-party provider -------------------------------------------------


def test_a_removable_third_party_provider(world, capsys):
    """A third-party provider installs beside the host and removes cleanly; the host stays."""
    _install_host(world)
    install_group(source=world.source.bare, revision=world.source.commit, packs={"ramp": "ramp"},
                  packs_root=world.root, python_packages=PACKAGES, origin="user")
    assert {"ramp", HOST} <= set(read_group(world.root).paths)

    view, cli = _join(world, "ramp", capsys)
    assert cli["pack"]["installed"] is True
    assert cli["pack"]["requires"] == [HOST]

    install_group(source="", packs={}, packs_root=world.root, python_packages=PACKAGES, remove=("ramp",))
    assert "ramp" not in read_group(world.root).paths

    view, cli = _join(world, HOST, capsys)
    assert _installed(view) == {HOST}


# --- opt-out through upgrade and restoration ------------------------------------------


def test_opt_out_survives_upgrade_and_restores(world, capsys):
    """A declined companion stays declined across a release upgrade, then restores on request."""
    preview = _app_preview(world, selected=["nkd"], declined=["ramp", "dials", "context_smashing"])
    _app_commit(world, preview, selected=["nkd"], declined=["ramp", "dials", "context_smashing"])
    install_group(source="", packs={}, packs_root=world.root, python_packages=PACKAGES, remove=("nkd",))
    assert read_group(world.root).removals == ("context_smashing", "dials", "nkd", "ramp")

    # A newer release moves the host at a new commit; the recorded opt-out follows it.
    (world.source.work / HOST / "README.md").write_text(
        (world.source.work / HOST / "README.md").read_text(encoding="utf-8") + "\nnewer\n",
        encoding="utf-8")
    world.source.publish()
    world.manifest = _manifest(world.source)
    upgraded_preview = _app_preview(world)
    assert upgraded_preview["offered"] == [] and upgraded_preview["add"] == []
    _app_commit(world, upgraded_preview, selected=[], declined=[], attempt="b" * 32)

    state = read_group(world.root)
    assert set(state.paths) == {HOST}
    assert set(state.removals) == set(CHOICES)
    view, cli = _join(world, HOST, capsys)
    assert _installed(view) == {HOST}

    # An explicit re-add clears the tombstone and restores NKD alone.
    install_group(source=world.source.bare, revision=world.source.commit, packs={"nkd": "nkd"},
                  packs_root=world.root, python_packages=PACKAGES, origin="user")
    state = read_group(world.root)
    assert set(state.paths) == {HOST, "nkd"} and "nkd" not in state.removals
    view, cli = _join(world, "nkd", capsys)
    assert cli["pack"]["installed"] is True and cli["pack"]["origin"] == "user"


def test_a_tombstoned_companion_is_restorable_only_by_explicit_restoration(world):
    """Tombstoned approved companions leave ``offered``, cannot be re-selected, and restore only by name."""
    preview = _app_preview(world, selected=["nkd"], declined=["ramp", "dials", "context_smashing"])
    _app_commit(world, preview, selected=["nkd"], declined=["ramp", "dials", "context_smashing"])
    assert set(read_group(world.root).removals) == {"ramp", "dials", "context_smashing"}

    # The tombstoned three are excluded from the offer and listed apart from it.
    again = _app_preview(world, selected=["nkd"])
    assert again["offered"] == ["nkd"]
    assert again["restorable"] == ["context_smashing", "dials", "ramp"]
    assert set(again["restorable_identities"]) == set(again["restorable"])
    assert again["restored"] == [] and again["add"] == []
    assert {"ramp", "dials", "context_smashing"}.isdisjoint(again["identities"])

    # A non-offered id is rejected, whether it is installed, tombstoned or unknown.
    for ident in ("ramp", "retake"):
        with pytest.raises(PackInstallError, match="not offered|approved companions"):
            _app_preview(world, selected=["nkd", ident])
        with pytest.raises(PackInstallError, match="not offered|approved companions"):
            _app_preview(world, selected=["nkd"], declined=[ident])
    with pytest.raises(PackInstallError, match="not offered|approved companions"):
        _app_preview(world, selected=["nkd"], restored=["retake"])
    with pytest.raises(PackInstallError, match="not offered|approved companions"):
        _app_preview(world, selected=["nkd"], restored=["nkd"])  # offered, not tombstoned
    with pytest.raises(PackInstallError):  # complete and disjoint: one id, one decision
        _app_preview(world, selected=["nkd"], declined=["ramp"], restored=["ramp"])

    # Committing a tombstoned id as an ordinary selection is refused and changes nothing.
    before = read_group(world.root)
    forged = {"version": 1, "action": "commit", "revision": again["revision"], "selected": ["nkd", "ramp"],
              "declined": [], "identities": {**again["identities"], "ramp": again["restorable_identities"]["ramp"]},
              "review": again["review"], "attempt_id": "c" * 32}
    with pytest.raises(PackInstallError):
        _app_settings(world, forged)
    assert read_group(world.root).paths == before.paths

    # An explicit restoration installs exactly the named companion and lifts only its tombstone.
    named = _app_preview(world, selected=["nkd"], restored=["ramp"])
    assert named["offered"] == ["nkd"] and named["restored"] == ["ramp"] and named["add"] == ["ramp"]
    _app_commit(world, named, selected=["nkd"], declined=[], restored=["ramp"], attempt="d" * 32)
    state = read_group(world.root)
    assert set(state.paths) == {HOST, "nkd", "ramp"}
    assert set(state.removals) == {"dials", "context_smashing"}


# --- PK-1's caller fixture ------------------------------------------------------------


def test_pk1_caller_is_a_declared_call_not_actual_use(world, capsys):
    """The frozen caller names the versioned operation; a declaration is never a receipt."""
    install_group(source=world.source.bare, revision=world.source.commit,
                  packs={HOST: HOST, "retake": "retake"}, approved_pins=world.manifest["packs"],
                  packs_root=world.root, python_packages=PACKAGES, origin="user")

    view = build_relationship_view(registry=ExtensionRegistry().load(), packs_root=world.root,
                                   calls=[SHARED_CALLER_FIXTURE])
    rows = {row["pack_id"]: row for row in view["packs"]}
    assert SHARED_CALLER_FIXTURE.identity == (HOST, "h3", "reference.strength", 1)
    assert rows["retake"]["calls"] == [{"host": HOST, "entry": "h3",
                                        "operation": "reference.strength", "version": 1,
                                        "summary": "Reference strength"}]
    assert rows[HOST]["used_by"] == []

    # The CLI inspection renders the same admitted relationships for the caller. It
    # never supplies declared calls, so a declaration is not mistaken for a receipt.
    cli = _cli_inspection("retake", capsys)
    assert cli["pack"] == {**rows["retake"], "calls": []}
    assert cli["pack"]["calls"] == []


# --- the mocked transport -------------------------------------------------------------


def test_a_mocked_transport_alone_fails_the_join(world, capsys):
    """A canned App Settings view disagrees with the CLI inspection after a real change."""
    preview = _app_preview(world, selected=["nkd"], declined=["ramp", "dials", "context_smashing"])
    _app_commit(world, preview, selected=["nkd"], declined=["ramp", "dials", "context_smashing"])

    canned = _app_view(world)  # a transport that only replays this snapshot

    # A real change moves the collection on; the canned view no longer joins.
    install_group(source="", packs={}, packs_root=world.root, python_packages=PACKAGES, remove=("nkd",))
    cli = _cli_inspection(HOST, capsys)
    assert cli["revision"] != canned["revision"]
    assert {row["pack_id"] for row in canned["packs"] if row["installed"]} == {HOST, "nkd"}
    assert _installed(_app_view(world)) == {HOST}



# --- PK-1b: declared calls, the reverse edge and receipts --------------------------------

SECOND_HOST = "second_host"
#: The caller's frozen operation on both hosts; the summary is display intent only.
CALL_SUMMARY = "Reference strength"
#: Captured before any test patches it, so a second staging never wraps a patched projection.
_REAL_ROWS = capabilities._workflow_entries


def _declared_rows(monkeypatch: pytest.MonkeyPatch, extra=()) -> None:
    """Stage declared ``operations``/``calls`` on the real admitted entries.

    The bundled ``vibecomfy.workflows`` point schema is closed, so a fixture manifest
    cannot declare ``operations`` or ``calls`` without the registry refusing it. The
    projection is extended instead: call the original (the real admitted rows, which
    already exclude disabled, shadowed and quarantined contributions) and add the
    declared fields to the host's entry, so the derivation reads admitted rows only.
    """
    operations = [{"operation": "reference.strength", "version": 1, "summary": CALL_SUMMARY}]

    def projected(registry=None):
        rows = [dict(row) for row in _REAL_ROWS(registry)]
        for row in rows:
            if str(row.get("contribution", "")).startswith(f"{HOST}."):
                row["operations"] = operations
        rows.extend(dict(row) for row in extra)
        return rows

    monkeypatch.setattr(capabilities, "_workflow_entries", projected)


def _stand_in_row(pack_id: str, world: SimpleNamespace, entry: str, **fields) -> dict:
    """A workflow entry row owned by one installed stand-in, as the real projection shapes it."""
    return {"id": entry, "contribution": f"{pack_id}.{entry}", "pack_root": str(world.root / pack_id),
            "needs": [], "binds": {}, "defaults": {}, **fields}


def _rows(view: dict) -> dict[str, dict]:
    return {row["pack_id"]: row for row in view["packs"]}


def _declared_call(host: str, entry: str, summary: str = CALL_SUMMARY) -> dict:
    return {"host": host, "entry": entry, "operation": "reference.strength", "version": 1,
            "summary": summary}


def _install_caller_and_two_hosts(world: SimpleNamespace) -> None:
    """The host, a second host stand-in and the caller, installed in one group transaction."""
    _write_pack(world.source.work, SECOND_HOST, requires=(), entrypoints=(f"{SECOND_HOST}.remote",))
    world.source.publish()
    world.manifest = _manifest(world.source)
    install_group(source=world.source.bare, revision=world.source.commit,
                  packs={HOST: HOST, SECOND_HOST: SECOND_HOST, "retake": "retake"},
                  approved_pins=world.manifest["packs"], packs_root=world.root,
                  python_packages=PACKAGES, origin="user")
    # The host's approved companions may join the group; the three named packs must be in it.
    assert {HOST, SECOND_HOST, "retake"} <= set(read_group(world.root).paths)


def test_declared_calls_join_both_ends_and_only_a_receipt_is_use(world, capsys, monkeypatch):
    """A declared call is read from admitted rows, listed from both ends, and never use."""
    _install_caller_and_two_hosts(world)
    second_call = _declared_call(SECOND_HOST, "remote", "Second host strength")
    _declared_rows(monkeypatch, extra=[
        _stand_in_row(SECOND_HOST, world, "remote", operations=[
            {"operation": "reference.strength", "version": 1, "summary": "Second host strength"}]),
        _stand_in_row("retake", world, "run", calls=[_declared_call(HOST, "h3"), second_call]),
    ])

    rows = _rows(_app_view(world))
    assert rows["retake"]["calls"] == [_declared_call(HOST, "h3"), second_call]
    assert rows[HOST]["called_by"] == [{"pack_id": "retake", **_declared_call(HOST, "h3")}]
    assert rows[SECOND_HOST]["called_by"] == [{"pack_id": "retake", **second_call}]
    assert rows["retake"]["called_by"] == []
    # No receipt yet: a declaration alone is never use, at either end.
    assert rows[HOST]["used_by"] == [] and rows[SECOND_HOST]["used_by"] == []
    # Each entrypoint resolves to exactly one admitted entry of its own installed pack.
    assert rows[HOST]["public_entries"] == [{"id": "generate video --entry h3", "active": True,
                                            "status": "admitted"}]
    assert rows[SECOND_HOST]["public_entries"] == [{"id": f"{SECOND_HOST}.remote", "active": True,
                                                    "status": "admitted"}]
    assert rows["retake"]["public_entries"] == [{"id": "retake.run", "active": True,
                                                 "status": "admitted"}]
    for pack_id in (HOST, SECOND_HOST, "retake"):
        _join(world, pack_id, capsys)

    # One receipt for one declared call: that host alone records use.
    receipt = {"caller": "retake", **_declared_call(HOST, "h3"), "receipt": {"job": "j1"}}
    record_receipt(world.root, receipt)
    # A receipt with no declared call is kept in the store but never becomes use.
    record_receipt(world.root, {**receipt, "operation": "reference.unknown"})
    assert [item["operation"] for item in read_receipts(world.root)] == [
        "reference.strength", "reference.unknown"]

    used = [{"pack_id": "retake", "host": HOST, "entry": "h3", "operation": "reference.strength",
             "version": 1, "receipt": {"job": "j1"}}]
    rows = _rows(_app_view(world))
    assert rows[HOST]["used_by"] == used
    assert rows[SECOND_HOST]["used_by"] == [] and rows["retake"]["used_by"] == []
    assert rows["retake"]["calls"] == [_declared_call(HOST, "h3"), second_call]
    view, cli = _join(world, HOST, capsys)
    assert cli["pack"]["used_by"] == used
    assert _cli_inspection(SECOND_HOST, capsys)["pack"]["used_by"] == []
    assert _cli_inspection("retake", capsys)["pack"] == rows["retake"]

    # The durable store is read leniently: an unreadable line is skipped, never raised.
    store = world.root.parent / relationships.RECEIPTS_FILENAME
    store.write_text(store.read_text(encoding="utf-8") + "not json\n", encoding="utf-8")
    assert len(read_receipts(world.root)) == 2
    assert _rows(_app_view(world))[HOST]["used_by"] == used
    assert _cli_inspection(HOST, capsys)["revision"] == view["revision"]

    # The CLI renders the reverse edge beside "works with", and why an entry is active.
    assert cli_inspect._inspect_relationships(pack_id=HOST, json_output=False) == 0
    text = capsys.readouterr().out
    assert "called by (declared calls):" in text and "retake -> h3 reference.strength v1" in text
    assert "works with (declared calls):" in text
    assert "public entries: generate video --entry h3 (active; admitted)" in text


def test_a_contribution_under_another_packs_point_declares_a_call(world, capsys, monkeypatch):
    """An admitted provider contribution that declares ``operations`` is a declared call too."""
    _install_caller_and_two_hosts(world)
    install_group(source=world.source.bare, revision=world.source.commit, packs={"ramp": "ramp"},
                  approved_pins=world.manifest["packs"], packs_root=world.root,
                  python_packages=PACKAGES, origin="user")
    assert "ramp" in read_group(world.root).paths
    _declared_rows(monkeypatch)
    original = ExtensionRegistry.contributions

    def contributions(self, point, *, include_experimental=False):
        # The provider point's schema is closed too: declare the operation on the admitted
        # contribution the fixture installed, without a manifest the registry would refuse.
        out = original(self, point, include_experimental=include_experimental)
        return [dataclasses.replace(item, fields={**item.fields, "operations": [
                    {"operation": "reference.strength", "version": 1, "summary": "Ramp strength"}]})
                if item.id == "ramp.strength" else item for item in out]

    monkeypatch.setattr(ExtensionRegistry, "contributions", contributions)

    call = _declared_call(HOST, "h3", "Ramp strength")
    rows = _rows(_app_view(world))
    assert rows["ramp"]["calls"] == [call]
    assert rows[HOST]["called_by"] == [{"pack_id": "ramp", **call}]
    assert rows[HOST]["used_by"] == [] and rows["ramp"]["used_by"] == []
    _join(world, "ramp", capsys)
    _join(world, HOST, capsys)


def test_only_one_admitted_entry_of_the_installed_pack_is_active(world, capsys, monkeypatch):
    """Installed is not enough: the entrypoint must resolve to exactly one admitted entry."""
    _install_caller_and_two_hosts(world)

    # No row carries ``retake.run``: installed, but not admitted.
    _declared_rows(monkeypatch)
    rows = _rows(_app_view(world))
    assert rows["retake"]["installed"] is True
    assert rows["retake"]["public_entries"] == [{"id": "retake.run", "active": False,
                                                 "status": "not_admitted"}]
    assert rows["retake"]["calls"] == [] and rows[HOST]["called_by"] == []
    _join(world, "retake", capsys)

    # Two packs publish the same public id: every entrypoint that resolves to it is ambiguous.
    _declared_rows(monkeypatch, extra=[
        _stand_in_row("retake", world, "run", calls=[_declared_call(HOST, "h3")]),
        _stand_in_row(SECOND_HOST, world, "run"),
        _stand_in_row(SECOND_HOST, world, "h3"),
    ])
    rows = _rows(_app_view(world))
    assert rows["retake"]["public_entries"] == [{"id": "retake.run", "active": False,
                                                 "status": "ambiguous"}]
    assert rows[HOST]["public_entries"] == [{"id": "generate video --entry h3", "active": False,
                                             "status": "ambiguous"}]
    # The caller's row is still an admitted declaration, so its call is still derived; only
    # the shared names are ambiguous.
    assert rows["retake"]["calls"] == [_declared_call(HOST, "h3")]
    _join(world, HOST, capsys)

    # Two rows of one pack match the same entrypoint: ambiguous as well.
    _declared_rows(monkeypatch, extra=[
        _stand_in_row("retake", world, "retake.run"),
        {"id": "other", "contribution": "retake.run", "pack_root": str(world.root / "retake")},
    ])
    rows = _rows(_app_view(world))
    assert rows["retake"]["public_entries"] == [{"id": "retake.run", "active": False,
                                                 "status": "ambiguous"}]
    assert rows[HOST]["public_entries"] == [{"id": "generate video --entry h3", "active": True,
                                             "status": "admitted"}]
    _join(world, "retake", capsys)

    # A disabled contribution never reaches the rows: its entry is inactive and its calls vanish.
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset({"steerable_motion.h3"}))
    _declared_rows(monkeypatch, extra=[
        _stand_in_row("retake", world, "run", calls=[_declared_call(HOST, "h3")]),
    ])
    rows = _rows(_app_view(world))
    assert rows[HOST]["public_entries"] == [{"id": "generate video --entry h3", "active": False,
                                             "status": "not_admitted"}]
    assert rows["retake"]["public_entries"] == [{"id": "retake.run", "active": True,
                                                 "status": "admitted"}]
    assert rows["retake"]["calls"] == [] and rows[HOST]["called_by"] == []
    _join(world, HOST, capsys)


def test_a_saved_workflow_collision_and_a_rejected_entry_leave_no_phantom_active_entry(
        world, capsys, monkeypatch, tmp_path):
    """A saved workflow sharing a public id, or a manifest the registry rejects, is never active."""
    _install_caller_and_two_hosts(world)
    _declared_rows(monkeypatch, extra=[
        _stand_in_row(SECOND_HOST, world, "remote", operations=[
            {"operation": "reference.strength", "version": 1, "summary": CALL_SUMMARY}]),
        _stand_in_row("retake", world, "run", calls=[_declared_call(HOST, "h3")]),
    ])
    receipt = {"caller": "retake", **_declared_call(HOST, "h3"), "receipt": {"job": "j1"}}
    entry = {"id": "generate video --entry h3", "active": True, "status": "admitted"}
    used = [{"pack_id": "retake", "host": HOST, "entry": "h3", "operation": "reference.strength",
             "version": 1, "receipt": {"job": "j1"}}]

    rows = _rows(_app_view(world))
    assert rows[HOST]["public_entries"] == [entry] and rows[HOST]["used_by"] == []
    record_receipt(world.root, receipt)
    rows = _rows(_app_view(world))
    assert rows[HOST]["used_by"] == used
    _join(world, HOST, capsys)

    # A saved workflow entry answers to the same id: the entrypoint no longer names one entry.
    saved = tmp_path / "saved-entries"
    (saved / "h3").mkdir(parents=True)
    (saved / "h3" / "entry.json").write_text(json.dumps({
        "id": "h3", "kind": "video", "modes": [], "bundle": "workflow.py",
        "needs": [], "binds": {}, "defaults": {}}), encoding="utf-8")
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(saved))
    rows = _rows(_app_view(world))
    assert rows[HOST]["public_entries"] == [{**entry, "active": False, "status": "ambiguous"}]
    assert rows["retake"]["public_entries"] == [{"id": "retake.run", "active": True,
                                                 "status": "admitted"}]
    _join(world, HOST, capsys)
    monkeypatch.delenv("VIBECOMFY_ENTRIES_DIR")
    assert _rows(_app_view(world))[HOST]["public_entries"] == [entry]

    # A host manifest the registry rejects publishes no entry: no active entry, no declared
    # call to it, and the stored receipt is kept but is no longer use of anything.
    manifest = next((world.root / HOST / "extensions" / "vibecomfy.workflows").glob("*.y*ml"))
    manifest.write_text("ready_root: [unterminated\n", encoding="utf-8")
    rows = _rows(_app_view(world))
    assert rows[HOST]["public_entries"] == [{**entry, "active": False, "status": "not_admitted"}]
    assert rows["retake"]["calls"] == [] and rows[HOST]["called_by"] == []
    assert rows[HOST]["used_by"] == [] and rows[SECOND_HOST]["used_by"] == []
    assert read_receipts(world.root) == used
    _join(world, HOST, capsys)
