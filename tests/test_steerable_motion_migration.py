"""Focused proof for the Steerable Motion host-identity migration (Plan 141 / EX-7).

Covers first install, repeated upgrade, a stale provider point, a missing
provider, a rename collision, active saved effects, unchanged historical
receipts and an interrupted rollback. The engine cases build a plan and check
the migrated state; the on-disk cases upgrade a donor project and a real group
transaction, interrupt publication and reopen from the journal.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from astrid.core.pack import steerable_motion_migration as migration
from astrid.core.pack.steerable_motion_migration import (
    BLEND_OPERATION,
    BLEND_PACK,
    HOST,
    HOST_RETIRED,
    JOURNAL_NAME,
    MigrationError,
    Surfaces,
    plan_migration,
    plan_upgrade,
    recover,
    rollback_migration,
    scan_stale_paths,
    translate_pack_id,
    translate_point_id,
    translate_skill_id,
    upgrade,
)


def _state(**overrides):
    state = {
        "packs": {},
        "points": {},
        "origins": {},
        "contributions": [],
        "imports": [],
        "resources": [],
        "selections": {"default_addons": [], "removed": []},
        "opt_outs": {},
        "skill_locators": {},
        "links": [],
        "receipts": [],
        "saved_effects": [],
        "takes": [],
    }
    state.update(overrides)
    return state


def _legacy_host_state():
    """The pre-migration collection: the bundled host, NKD child and dials."""
    return _state(
        packs={HOST_RETIRED: {"id": HOST_RETIRED}, "h3_nkd_steering": {"id": "h3_nkd_steering"},
               "dials": {"id": "dials"}},
        origins={HOST_RETIRED: "core", "h3_nkd_steering": "default", "dials": "default"},
        points={"h3_av.provider": {"owner": HOST_RETIRED}, "h3_av.library": {"owner": HOST_RETIRED}},
        contributions=[
            {"id": "nkd.nkd", "pack": "h3_nkd_steering", "point": "h3_av.provider"},
            {"id": "dials.rack", "pack": "dials", "point": "h3_av.provider"},
            {"id": "dial_library.sample", "pack": "dials", "point": "h3_av.library"},
        ],
        imports=["astrid/packs/h3_av/shared/generation.py"],
        resources=["h3_av/workflows/lanpaint_h3_av_generalized/source.json"],
        selections={"default_addons": ["h3_nkd_steering"], "removed": ["h3_nkd_steering"]},
        opt_outs={"claude": ["h3_nkd_steering", "h3_experiments"]},
        skill_locators={"claude": {"h3_nkd_steering": {"role": "main"}, "h3_av": {"role": "main"}}},
        links=["packs/h3_av/docs/SKILL.md"],
        receipts=[{"id": "release-17", "schema": "astrid-installed-defaults/v1", "status": "applied"}],
        saved_effects=[
            {"id": "blend-a", "pack_id": "h3_experiments", "operation": BLEND_OPERATION},
            {"id": "mask-profile", "pack_id": "h3_experiments", "operation": "h3_experiments.mask_profile"},
        ],
        takes=[{"id": "shot-1", "status": "approved", "media": "sha256:" + "a" * 64}],
    )


# ---------------------------------------------------------------------------
# First install and repeated upgrade
# ---------------------------------------------------------------------------


def test_first_install_is_a_noop():
    plan = plan_migration(_state())
    assert plan.status == "fresh"
    assert plan.changed is False
    assert plan.actions == ()
    assert plan.refusals == ()
    assert HOST not in plan.state["packs"]


def test_repeated_upgrade_is_idempotent():
    migrated = plan_migration(_legacy_host_state()).state
    again = plan_migration(migrated)
    assert again.status == "current"
    assert again.changed is False
    assert again.state == migrated
    assert HOST in again.state["packs"]
    assert HOST_RETIRED not in again.state["packs"]


# ---------------------------------------------------------------------------
# Stale point, missing provider, collision
# ---------------------------------------------------------------------------


def test_stale_point_is_retargeted_once_and_the_retired_point_rejected():
    plan = plan_migration(_legacy_host_state())
    assert plan.status == "migrated"
    assert "steerable_motion.provider" in plan.state["points"]
    assert "h3_av.provider" not in plan.state["points"]
    assert "steerable_motion.library" in plan.state["points"]
    assert "h3_av.library" not in plan.state["points"]
    assert {row["point"] for row in plan.state["contributions"]} == {
        "steerable_motion.provider", "steerable_motion.library"}
    # The stale point is gone from the migrated state, so a second pass is a no-op.
    assert scan_stale_paths(plan.state) == ()


def test_stale_paths_are_scanned_across_manifests_imports_points_and_resources():
    stale = scan_stale_paths(_legacy_host_state())
    surfaces = {ref.surface for ref in stale}
    assert {"manifest", "point", "import", "resource", "link"} <= surfaces
    subjects = {ref.subject for ref in stale}
    assert HOST_RETIRED in subjects
    assert "h3_av.provider" in subjects
    assert "astrid/packs/h3_av/shared/generation.py" in subjects


def test_missing_provider_is_refused_with_a_remedy():
    state = _state(
        points={},  # no admitted point at all
        contributions=[{"id": "nkd.nkd", "pack": "h3_nkd_steering", "point": "h3_av.provider"}],
    )
    plan = plan_migration(state)
    assert plan.status == "refused"
    assert plan.changed is False
    assert plan.state == plan.rollback
    (refusal,) = plan.refusals
    assert refusal.code == "missing_provider"
    assert "steerable_motion.provider" in refusal.remedy


def test_collision_with_an_unrelated_pack_is_refused():
    state = _state(
        packs={"h3_nkd_steering": {"id": "h3_nkd_steering"}, "nkd": {"id": "nkd"}},
        origins={"h3_nkd_steering": "default", "nkd": "user"},
    )
    plan = plan_migration(state)
    assert plan.status == "refused"
    (refusal,) = plan.refusals
    assert refusal.code == "collision"
    assert refusal.subject == "nkd"
    assert plan.state == plan.rollback


# ---------------------------------------------------------------------------
# Active saved effects
# ---------------------------------------------------------------------------


def test_only_the_compatible_blend_migrates_and_the_rest_are_preserved():
    plan = plan_migration(_legacy_host_state())
    effects = {row["id"]: row for row in plan.state["saved_effects"]}
    blend = effects["blend-a"]
    assert blend["pack_id"] == BLEND_PACK
    assert blend["operation"] == BLEND_OPERATION
    assert blend["preview_required"] is True
    unrelated = effects["mask-profile"]
    assert unrelated["pack_id"] == "h3_experiments"
    assert unrelated["preserved"] is True
    assert unrelated["reason"] == "unrelated_experiments_effect"


def test_never_translates_an_unrelated_effect_into_a_blend():
    state = _state(
        saved_effects=[{"id": "regional-guider", "pack_id": "h3_experiments",
                        "operation": "h3_experiments.regional_guider"}],
    )
    plan = plan_migration(state)
    (effect,) = plan.state["saved_effects"]
    assert effect["pack_id"] == "h3_experiments"
    assert effect.get("operation") != BLEND_OPERATION


# ---------------------------------------------------------------------------
# Declines, links and skill locators
# ---------------------------------------------------------------------------


def test_nkd_and_experiments_declines_are_preserved():
    plan = plan_migration(_legacy_host_state())
    assert plan.state["opt_outs"]["claude"] == ["nkd", "context_smashing"]
    assert plan.state["selections"]["removed"] == ["nkd"]
    assert plan.state["selections"]["default_addons"] == ["nkd"]


def test_old_skill_locators_and_links_are_migrated_once():
    plan = plan_migration(_legacy_host_state())
    assert set(plan.state["skill_locators"]["claude"]) == {"nkd", "steerable_motion"}
    assert plan.state["links"] == ["steerable_motion/docs/SKILL.md"]
    assert plan.state["imports"] == ["steerable_motion/shared/generation.py"]
    assert translate_skill_id("h3_nkd_steering-nkd") == "nkd-nkd"
    assert translate_pack_id("dials") == "dials"


def test_third_party_contribution_to_the_retired_point_is_isolated():
    state = _state(
        points={"h3_av.provider": {"owner": HOST_RETIRED}},
        origins={"vendor": "external"},
        contributions=[{"id": "vendor.effect", "pack": "vendor", "point": "h3_av.provider"}],
    )
    plan = plan_migration(state)
    assert plan.state["contributions"] == []
    (quarantined,) = plan.state["quarantined"]
    assert quarantined["id"] == "vendor.effect"
    assert quarantined["reason"] == "stale_third_party_point"


def test_unrelated_third_party_contribution_is_preserved():
    """Only a contribution to the retired point is isolated; an unrelated one survives."""
    state = _state(
        points={"h3_av.provider": {"owner": HOST_RETIRED}, "vendor.point": {"owner": "vendor"}},
        origins={"vendor": "external"},
        contributions=[
            {"id": "vendor.stale", "pack": "vendor", "point": "h3_av.provider"},
            {"id": "vendor.keep", "pack": "vendor", "point": "vendor.point"},
        ],
    )
    plan = plan_migration(state)
    assert plan.status == "migrated"
    assert plan.state["contributions"] == [
        {"id": "vendor.keep", "pack": "vendor", "point": "vendor.point"}]
    assert [row["id"] for row in plan.state["quarantined"]] == ["vendor.stale"]


def test_unrelated_packs_and_points_are_left_alone():
    """The map moves only the identities it names; everything else keeps its id and origin."""
    state = _legacy_host_state()
    state["packs"]["ramp"] = {"id": "ramp"}
    state["origins"]["ramp"] = "default"
    state["points"]["ramp.strength"] = {"owner": "ramp"}
    state["contributions"].append({"id": "ramp.strength", "pack": "ramp", "point": "ramp.strength"})
    plan = plan_migration(state)
    assert plan.state["packs"]["ramp"] == {"id": "ramp"}
    assert plan.state["origins"]["ramp"] == "default"
    assert plan.state["points"]["ramp.strength"] == {"owner": "ramp"}
    assert {"id": "ramp.strength", "pack": "ramp", "point": "ramp.strength"} in plan.state["contributions"]


# ---------------------------------------------------------------------------
# Immutable evidence, the approved take and rollback
# ---------------------------------------------------------------------------


def test_historical_receipts_are_unchanged():
    state = _legacy_host_state()
    plan = plan_migration(state)
    assert plan.state["receipts"] == state["receipts"]
    assert any(action.kind == "preserve_receipt" for action in plan.actions)


def test_legacy_approved_take_without_a_clip_is_carried_unchanged():
    state = _legacy_host_state()
    plan = plan_migration(state)
    assert plan.state["takes"] == state["takes"]
    assert "clip" not in plan.state["takes"][0]
    assert any(action.kind == "preserve_take" for action in plan.actions)


def test_legacy_take_with_a_clip_is_carried_through_without_conversion():
    """Shot conversion stays with the SDK owner: a take that already carries a clip is untouched."""
    state = _legacy_host_state()
    state["takes"] = [*state["takes"], {"id": "shot-2", "status": "approved", "clip": {"id": "clip-1"}}]
    plan = plan_migration(state)
    assert plan.state["takes"] == state["takes"]
    assert plan.state["takes"][1]["clip"] == {"id": "clip-1"}
    assert [action.subject for action in plan.actions if action.kind == "preserve_take"] == ["shot-1"]


def test_interrupted_rollback_restores_the_complete_prior_set():
    state = _legacy_host_state()
    plan = plan_migration(state)
    assert plan.status == "migrated"
    # Rollback reads the captured pre-migration set, never a mutated copy of the plan.
    plan.state["packs"].clear()
    plan.state["opt_outs"]["claude"].append("tampered")
    restored = rollback_migration(plan)
    assert restored == plan.rollback
    assert restored["packs"] == state["packs"]
    assert restored["points"] == state["points"]
    assert restored["opt_outs"] == state["opt_outs"]
    assert restored["saved_effects"] == state["saved_effects"]


def test_translate_point_id_leaves_unrelated_points_alone():
    assert translate_point_id("h3_av.provider") == "steerable_motion.provider"
    assert translate_point_id("other.provider") == "other.provider"
    assert migration.translate_path("h3_av/docs/SKILL.md") == "steerable_motion/docs/SKILL.md"


# ---------------------------------------------------------------------------
# On-disk donor project: the upgrade as a product transition
# ---------------------------------------------------------------------------

SKILLS = {
    "disabled_defaults": {"claude": ["h3_nkd_steering", "h3_experiments", "vendor_addon"], "codex": [],
                          "hermes": []},
    "installs": {"claude": {"h3_av": {"target": "/skills/h3_av", "mechanism": "symlink"},
                            "h3_nkd_steering-nkd": {"target": "/skills/nkd"},
                            "vendor_skill": {"target": "/skills/vendor", "note": "third party"}},
                 "codex": {}, "hermes": {}},
    "setup_selection": {"workspace_id": "w-1"},
    "skills": {"claude": {"synced_at": None, "skills": {"h3_av": {"role": "main"}, "vendor_skill": {}}},
               "codex": {"synced_at": None, "skills": {}}, "hermes": {"synced_at": None, "skills": {}}},
    "version": 1,
}
DOC = "See [skill](packs/h3_av/docs/SKILL.md), [web](https://example.com/h3_av/x) and [own](docs/own.md).\n"
TIMELINE = {
    "version": 3,
    "vendor": {"keep": ["me", {"nested": True}]},
    "clips": [
        {"id": "blend", "elementRef": {"packId": "h3_experiments", "kind": "effect",
                                       "id": "omni_reference_blend", "revision": "r1"}},
        {"id": "mask", "elementRef": {"packId": "h3_experiments", "kind": "effect",
                                      "id": "mask_profile", "revision": "r2"}},
        {"id": "other", "elementRef": {"packId": "vendor", "kind": "effect", "id": "wipe", "revision": "r3"}},
        {"id": "bare", "clipType": "text"},
    ],
}
RECEIPT = {"id": "release-17", "schema": "astrid-installed-defaults/v1", "status": "applied"}


@pytest.fixture
def donor(tmp_path: Path):
    """A saved project on disk, as a Release 17 install left it."""
    root = tmp_path / "project"
    (root / "docs").mkdir(parents=True)
    files = {
        "skills": root / "skills.json",
        "doc": root / "docs" / "SKILL.md",
        "timeline": root / "timeline.json",
        "receipt": root / "receipt.json",
        "vendor": root / "vendor.json",
    }
    files["skills"].write_text(json.dumps(SKILLS, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    files["doc"].write_text(DOC, encoding="utf-8")
    files["timeline"].write_text(json.dumps(TIMELINE, indent=2) + "\n", encoding="utf-8")
    files["receipt"].write_text(json.dumps(RECEIPT, indent=2) + "\n", encoding="utf-8")
    files["vendor"].write_text('{"third":  "party",\n "bytes":[1,2]}', encoding="utf-8")
    surfaces = Surfaces(
        journal=root / JOURNAL_NAME, skills=files["skills"], documents=(files["doc"],),
        timelines=(files["timeline"],), receipts=(files["receipt"],))
    return root, files, surfaces


def _bytes(files):
    return {name: path.read_bytes() for name, path in files.items()}


def test_upgrading_an_on_disk_donor_translates_the_references_twice_over_safely(donor):
    root, files, surfaces = donor
    before = _bytes(files)
    first = upgrade(surfaces)
    assert first.plan.status == "migrated"
    skills = json.loads(files["skills"].read_text())
    assert skills["disabled_defaults"]["claude"] == ["nkd", "context_smashing", "vendor_addon"]
    assert set(skills["installs"]["claude"]) == {"steerable_motion", "nkd-nkd", "vendor_skill"}
    assert set(skills["skills"]["claude"]["skills"]) == {"steerable_motion", "vendor_skill"}
    # Install records keep their target paths and every third-party field.
    assert skills["installs"]["claude"]["vendor_skill"] == {"target": "/skills/vendor", "note": "third party"}
    assert skills["setup_selection"] == {"workspace_id": "w-1"}
    assert files["doc"].read_text() == DOC.replace("packs/h3_av/docs", "steerable_motion/docs")
    clips = {clip["id"]: clip for clip in json.loads(files["timeline"].read_text())["clips"]}
    assert clips["blend"]["elementRef"] == {"packId": "context_smashing", "kind": "effect",
                                            "id": "omni_reference_blend", "revision": "r1"}
    # The ambiguous experiments effect is not guessed into a blend, and nothing else moves.
    assert clips["mask"] == TIMELINE["clips"][1]
    assert clips["other"] == TIMELINE["clips"][2] and clips["bare"] == TIMELINE["clips"][3]
    assert json.loads(files["timeline"].read_text())["vendor"] == TIMELINE["vendor"]
    # Immutable evidence and unrelated third-party files are byte-identical.
    after = _bytes(files)
    assert after["receipt"] == before["receipt"] and after["vendor"] == before["vendor"]
    assert not surfaces.journal.exists()

    # A second upgrade is a verified no-op: no plan writes, no byte changes, no journal.
    settled = _bytes(files)
    second = upgrade(surfaces)
    assert second.plan.changed is False and second.writes == ()
    assert _bytes(files) == settled
    assert not surfaces.journal.exists()


def test_a_refused_donor_changes_nothing_and_names_the_recovery(donor):
    root, files, surfaces = donor
    clash = json.loads(files["skills"].read_text())
    clash["installs"]["claude"]["steerable_motion"] = {"target": "/skills/other"}
    files["skills"].write_text(json.dumps(clash, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    before = _bytes(files)
    disk = upgrade(surfaces)
    assert disk.refused and disk.writes == ()
    (refusal,) = disk.plan.refusals
    assert refusal.code == "locator_collision" and "Uninstall" in refusal.remedy
    assert "locator_collision" in disk.guidance() and "steerable_motion" in disk.guidance()
    assert _bytes(files) == before and not surfaces.journal.exists()

    files["skills"].write_text("{not json", encoding="utf-8")
    before = _bytes(files)
    broken = upgrade(surfaces)
    assert broken.refused
    (unreadable,) = broken.plan.refusals
    assert unreadable.code == "unreadable" and "repair or restore" in unreadable.remedy
    assert _bytes(files) == before


def test_an_interrupted_publication_restores_the_whole_prior_set_from_disk(donor):
    root, files, surfaces = donor
    before = _bytes(files)

    def interrupt(phase: str) -> None:
        if phase == "migrated:skills.json":
            raise KeyboardInterrupt(phase)  # the process dies after the first rewrite

    with pytest.raises(KeyboardInterrupt):
        upgrade(surfaces, boundary=interrupt)
    # Partway: one surface moved, the journal is durable, nothing has cleaned up.
    assert surfaces.journal.exists()
    assert _bytes(files)["skills"] != before["skills"]
    assert _bytes(files)["timeline"] == before["timeline"]

    # Reopen from disk alone: a fresh process knows only the journal path.
    assert recover(Path(surfaces.journal)) == "restored"
    assert _bytes(files) == before
    assert not surfaces.journal.exists()
    assert recover(surfaces.journal) == "none"

    # The same interruption again, but the next upgrade recovers by itself and completes.
    with pytest.raises(KeyboardInterrupt):
        upgrade(surfaces, boundary=interrupt)
    assert upgrade(surfaces).plan.status == "migrated"
    assert not surfaces.journal.exists()
    assert "steerable_motion" in json.loads(files["skills"].read_text())["installs"]["claude"]
    after = _bytes(files)
    assert after["receipt"] == before["receipt"] and after["vendor"] == before["vendor"]


def test_a_surface_that_changes_after_planning_is_never_overwritten(donor):
    root, files, surfaces = donor
    from astrid.core.pack.steerable_motion_migration import begin

    disk = plan_upgrade(surfaces)
    files["doc"].write_text(DOC + "edited meanwhile\n", encoding="utf-8")
    with pytest.raises(MigrationError, match="changed after planning"):
        begin(disk)
    assert not surfaces.journal.exists()


def test_a_receipt_changed_during_publication_is_restored_and_refused(donor):
    root, files, surfaces = donor
    before = _bytes(files)

    def tamper(phase: str) -> None:
        if phase == "migrated:timeline.json":
            files["receipt"].write_text("{}", encoding="utf-8")

    with pytest.raises(MigrationError, match="Receipt"):
        upgrade(surfaces, boundary=tamper)
    assert recover(surfaces.journal) == "restored"
    restored = _bytes(files)
    assert {k: v for k, v in restored.items() if k != "receipt"} == {
        k: v for k, v in before.items() if k != "receipt"}


# ---------------------------------------------------------------------------
# The real transition: install_group reconciling release defaults
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


@pytest.fixture
def release(tmp_path: Path):
    from astrid.pack_api import VERSION

    work = tmp_path / "source"
    pack = work / "packs" / "shared"
    pack.mkdir(parents=True)
    (pack / "pack.yaml").write_text(
        f"schema_version: 3\nid: shared\nname: Shared\nversion: 1.0.0\n"
        f'pack_api: "{VERSION[0]}.{VERSION[1]}"\n'
        "documentation: {kind: none, reason: Fixture.}\n", encoding="utf-8")
    (pack / "payload.txt").write_text("v1\n", encoding="utf-8")
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.name", "Migration Test")
    _git(work, "config", "user.email", "migration@example.invalid")
    _git(work, "add", "-A")
    _git(work, "commit", "-m", "fixture")
    commit = _git(work, "rev-parse", "HEAD")
    from astrid.core.pack.identity import pack_digest

    return {"source": work, "commit": commit, "digest": pack_digest(pack), "root": tmp_path / "Astrid" / "packs"}


def _reconcile(release, **extra):
    from astrid.core.pack.transaction import install_group

    return install_group(
        source=release["source"], revision=release["commit"], packs={"shared": "packs/shared"},
        packs_root=release["root"], python_packages={}, origin="default", intent="defaults",
        reconcile_defaults=True, expected_digests={"shared": release["digest"]}, **extra)


def _seed_decline(release):
    """A Release 17 collection whose recorded decline still names the retired NKD id."""
    from astrid.core.pack.transaction import install_group

    install_group(
        source=release["source"], revision=release["commit"], packs={"shared": "packs/shared"},
        packs_root=release["root"], python_packages={}, origin="default",
        expected_digests={"shared": release["digest"]}, remove=("h3_nkd_steering",))


def test_default_reconcile_publishes_the_upgrade_with_the_group(release, donor):
    from astrid.core.pack.transaction import read_group

    root, files, surfaces = donor
    _seed_decline(release)
    assert read_group(release["root"]).removals == ("h3_nkd_steering",)
    before = _bytes(files)
    result = _reconcile(release, migration=surfaces)
    assert result.revision == read_group(release["root"]).revision
    assert read_group(release["root"]).removals == ("nkd",)
    assert json.loads(files["skills"].read_text())["disabled_defaults"]["claude"][0] == "nkd"
    assert "packs/h3_av" not in files["doc"].read_text()
    assert json.loads(files["timeline"].read_text())["clips"][0]["elementRef"]["packId"] == "context_smashing"
    assert files["receipt"].read_bytes() == before["receipt"]
    assert files["vendor"].read_bytes() == before["vendor"]
    assert not (release["root"].parent / JOURNAL_NAME).exists()
    # Reconciling again is settled: the surfaces keep their bytes.
    settled = _bytes(files)
    _reconcile(release, migration=surfaces)
    assert _bytes(files) == settled
    assert read_group(release["root"]).removals == ("nkd",)


def test_a_group_that_fails_to_publish_restores_every_surface(release, donor):
    from astrid.core.pack.transaction import read_group

    root, files, surfaces = donor
    _seed_decline(release)
    before = _bytes(files)
    revision = read_group(release["root"]).revision

    def fail(phase: str) -> None:
        if phase == "migrated:timeline.json":
            raise RuntimeError("publication interrupted")

    with pytest.raises(RuntimeError, match="interrupted"):
        _reconcile(release, migration=surfaces, boundary=fail)
    assert _bytes(files) == before
    assert not (release["root"].parent / JOURNAL_NAME).exists()
    assert read_group(release["root"]).revision == revision
    assert read_group(release["root"]).removals == ("h3_nkd_steering",)


def test_a_killed_publication_is_recovered_when_the_collection_reopens(release, donor, monkeypatch):
    from astrid.core.pack.transaction import read_group
    from astrid.core.pack import steerable_motion_migration as upgrade_state

    root, files, surfaces = donor
    _seed_decline(release)
    before = _bytes(files)

    def fail(phase: str) -> None:
        if phase == "migrated:timeline.json":
            raise RuntimeError("killed")

    # A killed process cannot run its cleanup: leave the journal exactly as written.
    monkeypatch.setattr(upgrade_state.Applied, "restore", lambda self: None)
    with pytest.raises(RuntimeError, match="killed"):
        _reconcile(release, migration=surfaces, boundary=fail)
    monkeypatch.undo()
    journal = release["root"].parent / JOURNAL_NAME
    assert journal.exists() and _bytes(files)["skills"] != before["skills"]

    # Reopening the collection restores the entire prior set before doing anything else.
    from astrid.core.pack.transaction import install_group

    install_group(source=release["source"], revision=release["commit"], packs={},
                  packs_root=release["root"], python_packages={}, intent="update")
    assert _bytes(files) == before and not journal.exists()
    assert read_group(release["root"]).removals == ("h3_nkd_steering",)
    # Retrying the transition now completes it.
    _reconcile(release, migration=surfaces)
    assert read_group(release["root"]).removals == ("nkd",)
    assert json.loads(files["skills"].read_text())["disabled_defaults"]["claude"][0] == "nkd"


def test_a_refused_upgrade_blocks_the_group_before_anything_is_written(release, donor):
    from astrid.core.pack.install import PackInstallError
    from astrid.core.pack.transaction import read_group

    root, files, surfaces = donor
    _seed_decline(release)
    clash = json.loads(files["skills"].read_text())
    clash["installs"]["claude"]["steerable_motion"] = {}
    files["skills"].write_text(json.dumps(clash, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    before = _bytes(files)
    revision = read_group(release["root"]).revision
    with pytest.raises(PackInstallError) as caught:
        _reconcile(release, migration=surfaces)
    assert caught.value.code == "migration_refused" and "Uninstall" in str(caught.value)
    assert _bytes(files) == before and read_group(release["root"]).revision == revision
