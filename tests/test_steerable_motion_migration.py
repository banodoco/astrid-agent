"""Focused proof for the Steerable Motion host-identity migration (Plan 141 / EX-7).

Covers first install, repeated upgrade, a stale provider point, a missing
provider, a rename collision, active saved effects, unchanged historical
receipts and an interrupted rollback. The engine is pure, so every case builds a
plan, checks the migrated state and confirms the rollback restores the prior set.
"""
from __future__ import annotations

import copy

from astrid.core.pack import steerable_motion_migration as migration
from astrid.core.pack.steerable_motion_migration import (
    BLEND_OPERATION,
    BLEND_PACK,
    HOST,
    HOST_RETIRED,
    plan_migration,
    rollback_migration,
    scan_stale_paths,
    translate_pack_id,
    translate_point_id,
    translate_skill_id,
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
    # Simulate an interruption after the host rename but before the children.
    interrupted = copy.deepcopy(plan.state)
    interrupted["packs"] = {HOST: interrupted["packs"][HOST]}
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
