"""Focused proof for the Steerable Motion host-identity migration (Plan 141 / EX-7).

Covers first install, repeated upgrade, a stale provider point, a missing
provider, a rename collision, active saved effects, unchanged historical
receipts and an interrupted rollback. The engine is pure, so every case builds a
plan, checks the migrated state and confirms the rollback restores the prior set.
"""
from __future__ import annotations

import copy
import json
import os

import pytest

from astrid.core.pack import steerable_motion_migration as migration
from astrid.core.pack.steerable_motion_migration import (
    BLEND_OPERATION,
    BLEND_PACK,
    HOST,
    HOST_RETIRED,
    plan_migration,
    scan_stale_paths,
    translate_pack_id,
    translate_point_id,
    translate_skill_id,
)
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.steerable_motion_migration import (
    Installation,
    MigrationError,
    migrate_selections,
    restore_installation,
    upgrade_installation,
)
from astrid.core.pack.transaction import install_group, read_group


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


def test_translate_point_id_leaves_unrelated_points_alone():
    assert translate_point_id("h3_av.provider") == "steerable_motion.provider"
    assert translate_point_id("other.provider") == "other.provider"
    assert migration.translate_path("h3_av/docs/SKILL.md") == "steerable_motion/docs/SKILL.md"


# ---------------------------------------------------------------------------
# An on-disk donor project: the real files, upgraded, interrupted and restored
# ---------------------------------------------------------------------------

_SKILL_VIEW = """# Steerable Motion

[host skill](packs/h3_av/docs/SKILL.md) and [child](../h3_nkd_steering/README.md#use)
[external](https://example.com/h3_av/docs) and [anchor](#top)
[dials](packs/dials/README.md)

```
[inside a fence](packs/h3_av/docs/SKILL.md)
```
"""


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _tree(root):
    return {item.relative_to(root).as_posix(): (os.readlink(item) if item.is_symlink() else item.read_bytes())
            for item in sorted(root.rglob("*")) if item.is_symlink() or item.is_file()}


@pytest.fixture
def donor(tmp_path):
    """A donor project: skills record, composed views, saved effects, receipts and a vendor's files."""
    home = tmp_path / "state"
    vendor = tmp_path / "vendor" / "packs"
    _write(vendor / "README.md", "[retired](h3_av/docs/SKILL.md) vendor documentation\n")
    skills = {
        "version": 1,
        "disabled_defaults": {"claude": ["h3_nkd_steering", "h3_experiments", "user_pack"],
                              "codex": ["steerable_motion", "h3_av"], "hermes": []},
        "installs": {"claude": {"h3_av": {"target": "/skills/astrid-h3_av"},
                                "h3_av-extra": {"target": "/skills/astrid-h3_av-extra"},
                                "dials": {"target": "/skills/astrid-dials"}},
                     "codex": {}, "hermes": {}},
        "skills": {"claude": {"synced_at": None, "skills": {"h3_av": {"role": "main", "selected": True}}},
                   "codex": {"synced_at": None, "skills": {}}, "hermes": {"synced_at": None, "skills": {}}},
    }
    state = _write(home / "skills.json", json.dumps(skills, indent=2, sort_keys=True) + "\n")
    view = home / "skills" / "claude"
    _write(view / "SKILL.md", _SKILL_VIEW)
    (view / "packs").symlink_to(vendor, target_is_directory=True)
    effects = _write(home / "effects.json", json.dumps([
        {"id": "blend-a", "pack_id": "h3_experiments", "operation": BLEND_OPERATION},
        {"id": "mask", "pack_id": "h3_experiments", "operation": "h3_experiments.mask_profile"},
        {"id": "other", "pack_id": "ramp", "operation": "ramp.strength"},
    ], indent=2) + "\n")
    receipts = home / "receipts"
    _write(receipts / "release-17.json", '{"id": "release-17", "status": "applied"}\n')
    third_party = home / "vendor-notes"
    _write(third_party / "h3_av.txt", "owned by someone else; names h3_av\n")
    install = Installation(
        journal=home / ".steerable-motion-migration.json", skills_state=state, view_roots=(view,),
        saved_effects=(effects,), receipts=(receipts,), third_party=(third_party, vendor))
    return install, tmp_path


def _everything(root):
    return _tree(root)


def test_a_donor_project_upgrades_once_and_translates_every_reference(donor):
    install, root = donor
    receipts_before = _tree(install.receipts[0])
    third_party_before = [_tree(path) for path in install.third_party]

    plan = upgrade_installation(install)

    assert plan.status == "migrated"
    skills = json.loads(install.skills_state.read_text(encoding="utf-8"))
    assert skills["disabled_defaults"]["claude"] == ["nkd", "context_smashing", "user_pack"]
    assert skills["disabled_defaults"]["codex"] == ["steerable_motion"]
    assert set(skills["installs"]["claude"]) == {"steerable_motion", "steerable_motion-extra", "dials"}
    assert skills["installs"]["claude"]["steerable_motion"] == {"target": "/skills/astrid-h3_av"}
    assert set(skills["skills"]["claude"]["skills"]) == {"steerable_motion"}
    view = (install.view_roots[0] / "SKILL.md").read_text(encoding="utf-8")
    assert "(packs/steerable_motion/docs/SKILL.md)" in view
    assert "(../nkd/README.md#use)" in view
    assert "https://example.com/h3_av/docs" in view and "(packs/dials/README.md)" in view
    assert "[inside a fence](packs/h3_av/docs/SKILL.md)" in view
    effects = json.loads(install.saved_effects[0].read_text(encoding="utf-8"))
    assert effects[0] == {"id": "blend-a", "pack_id": BLEND_PACK, "operation": BLEND_OPERATION,
                          "preview_required": True}
    assert effects[1]["pack_id"] == "h3_experiments" and effects[1]["preserved"] is True
    assert "Restore" in effects[1]["recovery"]
    assert effects[2] == {"id": "other", "pack_id": "ramp", "operation": "ramp.strength"}
    # Immutable evidence and the vendor's files, including the one a view links
    # through, keep their bytes.
    assert _tree(install.receipts[0]) == receipts_before
    assert [_tree(path) for path in install.third_party] == third_party_before


def test_a_second_upgrade_changes_nothing_on_disk(donor):
    install, root = donor
    upgrade_installation(install)
    after_first = _everything(root)

    plan = upgrade_installation(install)

    assert plan.status == "current" or plan.status == "fresh"
    assert not plan.changed
    assert _everything(root) == after_first


def test_a_saved_choice_follows_the_rename_without_overwriting_its_successor(donor):
    install, _ = donor
    document = json.loads(install.skills_state.read_text(encoding="utf-8"))
    document["installs"]["claude"]["steerable_motion"] = {"target": "/skills/existing-successor"}
    install.skills_state.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    upgrade_installation(install)

    skills = json.loads(install.skills_state.read_text(encoding="utf-8"))
    assert skills["installs"]["claude"]["steerable_motion"] == {"target": "/skills/existing-successor"}
    assert skills["installs"]["claude"]["h3_av"] == {"target": "/skills/astrid-h3_av"}


class _Crash(BaseException):
    """A process death: nothing in the upgrade may catch it."""


def _crash_at(name):
    def boundary(phase):
        if phase == name:
            raise _Crash(phase)
    return boundary


@pytest.mark.parametrize("phase", ["journaled", "write:0", "write:2", "written"])
def test_an_interrupted_publication_is_restored_from_disk_in_a_new_process(donor, phase):
    install, root = donor
    before = _everything(root)

    with pytest.raises(_Crash):
        upgrade_installation(install, boundary=_crash_at(phase))
    assert json.loads(install.journal.read_text(encoding="utf-8"))["phase"] == "applying"

    # Reopen with nothing but the journal's location: no plan object, no copy.
    restored = restore_installation(Installation(journal=install.journal))

    assert bool(restored) == (phase in {"write:2", "written"})
    assert _everything(root) == before


def test_an_interrupted_publication_is_rolled_back_and_finished_by_the_next_upgrade(donor):
    install, root = donor
    with pytest.raises(_Crash):
        upgrade_installation(install, boundary=_crash_at("write:1"))

    plan = upgrade_installation(install)

    assert plan.status == "migrated"
    assert json.loads(install.journal.read_text(encoding="utf-8"))["phase"] == "applied"
    assert "nkd" in json.loads(install.skills_state.read_text(encoding="utf-8"))["disabled_defaults"]["claude"]


def test_a_failed_write_restores_the_whole_prior_set_before_it_reports(donor):
    install, root = donor
    before = _everything(root)

    def fail(phase):
        if phase == "write:2":
            raise OSError("disk full")

    with pytest.raises(MigrationError, match="restored to its prior bytes|restored to their prior bytes|every file was restored"):
        upgrade_installation(install, boundary=fail)

    assert _everything(root) == before


def test_a_changed_receipt_or_vendor_file_aborts_and_restores(donor):
    install, root = donor
    before = {path: data for path, data in _everything(root).items() if not path.startswith("state/receipts/")}

    def tamper(phase):
        if phase == "written":
            (install.receipts[0] / "release-17.json").write_text("{}", encoding="utf-8")

    with pytest.raises(MigrationError, match="Immutable receipts"):
        upgrade_installation(install, boundary=tamper)

    assert {path: data for path, data in _everything(root).items() if not path.startswith("state/receipts/")} == before


def test_restore_returns_the_applied_upgrade_to_its_prior_bytes(donor):
    install, root = donor
    before = _everything(root)
    upgrade_installation(install)
    assert _everything(root) != before

    restored = restore_installation(install)

    assert restored
    assert _everything(root) == before
    assert restore_installation(install) == ()


def test_restore_refuses_a_file_edited_since_the_upgrade_and_writes_nothing(donor):
    install, root = donor
    upgrade_installation(install)
    edited = install.view_roots[0] / "SKILL.md"
    edited.write_text(edited.read_text(encoding="utf-8") + "my note\n", encoding="utf-8")
    after = _everything(root)

    with pytest.raises(MigrationError, match="changed after the migration"):
        restore_installation(install)

    assert _everything(root) == after


def test_a_later_upgrade_still_restores_to_the_earliest_prior_bytes(donor):
    install, root = donor
    before = _everything(root)
    upgrade_installation(install)
    document = json.loads(install.skills_state.read_text(encoding="utf-8"))
    document["disabled_defaults"]["hermes"] = ["h3_av"]
    install.skills_state.write_text(json.dumps(document, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    upgrade_installation(install)
    assert json.loads(install.skills_state.read_text(encoding="utf-8"))["disabled_defaults"]["hermes"] == ["steerable_motion"]

    restore_installation(install)

    assert _everything(root) == before


def test_the_skills_layer_upgrades_its_record_before_any_mutating_operation(donor, monkeypatch):
    from astrid import skills
    from astrid.skills import state

    install, _ = donor

    @skills._locked_operation
    def operation(*, state_path=None, dry_run=False):
        return state.load(state_path)

    preview = operation(state_path=install.skills_state, dry_run=True)
    assert preview["disabled_defaults"]["claude"][0] == "h3_nkd_steering"

    loaded = operation(state_path=install.skills_state)
    assert loaded["disabled_defaults"]["claude"][0] == "nkd"
    assert install.journal.is_file()


# ---------------------------------------------------------------------------
# Collection state: the group transaction translates and refuses, atomically
# ---------------------------------------------------------------------------


def _folder_pack(source, pack_id):
    folder = source / pack_id
    folder.mkdir(parents=True)
    (folder / "pack.yaml").write_text(
        f"schema_version: 3\nid: {pack_id}\nname: {pack_id}\nversion: 1.0.0\n"
        'pack_api: "2.0"\ndocumentation: {kind: none, reason: Fixture.}\n', encoding="utf-8")


def _defaults(root):
    return install_group(source="", packs={}, packs_root=root, python_packages={}, origin="default",
                         intent="defaults", reconcile_defaults=True)


def test_a_recorded_removal_follows_the_rename_in_the_collection(tmp_path):
    root = tmp_path / "Astrid" / "packs"
    install_group(source="", packs={}, packs_root=root, python_packages={}, remove=("h3_nkd_steering", "h3_experiments"))
    assert read_group(root).removals == ("h3_experiments", "h3_nkd_steering")

    _defaults(root)

    assert read_group(root).removals == ("context_smashing", "nkd")
    _defaults(root)
    assert read_group(root).removals == ("context_smashing", "nkd")


def test_a_rename_onto_an_unrelated_pack_is_refused_with_its_remedy_and_changes_nothing(tmp_path):
    source = tmp_path / "source"
    root = tmp_path / "Astrid" / "packs"
    for pack_id in ("h3_nkd_steering", "nkd"):
        _folder_pack(source, pack_id)
        install_group(source=source, packs={pack_id: pack_id}, packs_root=root, python_packages={})
    before = read_group(root)

    with pytest.raises(PackInstallError, match="collision nkd: Rename 'h3_nkd_steering' to 'nkd' first") as refused:
        _defaults(root)

    assert refused.value.code == "migration_refused"
    assert read_group(root) == before


def test_migrate_selections_refuses_a_collision_and_passes_unrelated_choices():
    with pytest.raises(MigrationError, match="remove the unrelated 'nkd' pack"):
        migrate_selections(installed={"h3_nkd_steering": "user", "nkd": "user"}, removed=["dials"])
    assert migrate_selections(installed={}, removed=["dials", "h3_av"]) == {"dials", "steerable_motion"}
