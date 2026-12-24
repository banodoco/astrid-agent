"""Host-identity migration for the Steerable Motion extraction (Plan 141 / EX-7).

Release 18 replaces the bundled ``h3_av`` host with the separately maintained
``steerable_motion`` pack and retargets its provider point. Legacy identities are
read only at the upgrade boundary and translated once into the Release 18
identities; the plan is previewable, idempotent and reversible.

The engine is pure over one explicit *host state* mapping so the same plan can be
previewed, applied, replayed and rolled back without touching a live collection.
The state mirrors the persisted surfaces named in the Plan 141 card:

* ``packs`` / ``points`` / ``contributions`` / ``imports`` / ``resources`` — the
  admitted manifests and the extension registry (``astrid/core/pack`` and
  ``astrid/core/extensions``).
* ``selections`` / ``opt_outs`` / ``skill_locators`` / ``links`` — the mutable
  user choices (``.group.json`` removals, ``skills.json`` ``disabled_defaults``
  and install records, skill markdown links).
* ``receipts`` — immutable historical evidence, preserved verbatim.
* ``saved_effects`` — saved element references (``clip['elementRef']``).
* ``takes`` — shot-plan records (``payload.metadata.plan``).

Identity map: ``releases/18/evidence/scoping/steerable-motion-subpacks.md#upgrades``.
"""
import copy
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from astrid.core.pack.retake_migration import (
    RETAKE,
    decline_successors,
    translate_embedded_path,
    translate_locator,
)

SCHEMA = "astrid.steerable-motion-migration/v1"

#: The retired host and its Release 18 replacement.
HOST_RETIRED = "h3_av"
HOST = "steerable_motion"

#: Prior identity -> Release 18 identity. ``dials`` keeps its id and assets; its
#: provider contribution is retargeted by the point map below.
PACK_RENAMES: Mapping[str, str] = {"h3_av": "steerable_motion", "h3_nkd_steering": "nkd"}

#: Retired provider point -> admitted Release 18 point.
POINT_RENAMES: Mapping[str, str] = {
    "h3_av.provider": "steerable_motion.provider",
    "h3_av.library": "steerable_motion.library",
    "h3_av.settings": "steerable_motion.settings",
}

#: The retired experiments pack migrates to ``context_smashing`` only for the
#: pinned Omni Reference Blend; every other saved request is preserved as-is.
EXPERIMENTS_RETIRED = "h3_experiments"
BLEND_PACK = "context_smashing"
BLEND_OPERATION = "context_smashing.omni_reference_blend"
BLEND_MARKERS = frozenset({"omni_reference_blend", BLEND_OPERATION})

#: A prior decline of the experiments pack carries over to its successor. This is
#: unconditional: the user declined the pack, not one effect record.
DECLINE_RENAMES: Mapping[str, str] = {**PACK_RENAMES, EXPERIMENTS_RETIRED: BLEND_PACK}

#: The retired host owns these prefixes in declared paths and markdown links.
_RETIRED_PATH_PREFIXES = ("astrid/packs/h3_av/", "packs/h3_av/", "h3_av/")

_MANAGED_ORIGINS = frozenset({"default", "core", "source"})


@dataclass(frozen=True)
class Action:
    """One deterministic change the migration applies."""

    kind: str
    subject: str
    detail: str = ""


@dataclass(frozen=True)
class Refusal:
    """A migration the engine will not perform without a user decision."""

    code: str
    subject: str
    remedy: str


@dataclass(frozen=True)
class StaleRef:
    """A retired identity still named by an active manifest, import, point or resource."""

    surface: str
    subject: str
    path: str


@dataclass(frozen=True)
class MigrationPlan:
    """A detached, deterministic migration product. Building a plan is read-only."""

    status: str  # "fresh" | "current" | "migrated" | "refused"
    changed: bool
    state: dict[str, Any]
    actions: tuple[Action, ...]
    refusals: tuple[Refusal, ...]
    stale: tuple[StaleRef, ...]
    rollback: dict[str, Any]


# ---------------------------------------------------------------------------
# Identity translation
# ---------------------------------------------------------------------------


def translate_pack_id(prior: str) -> str:
    """Return the Release 18 id for *prior*; ``dials`` and unknown ids are unchanged."""
    return PACK_RENAMES.get(prior, prior)


def translate_point_id(prior: str) -> str:
    """Return the admitted point id for *prior*; unrelated points are unchanged."""
    return POINT_RENAMES.get(prior, prior)


def translate_decline_id(prior: str) -> str:
    """Rewrite a recorded opt-out or removal through the decline map."""
    return translate_locator(prior) or DECLINE_RENAMES.get(prior, prior)


def translate_declines(prior: list[str]) -> list[str]:
    """Rewrite recorded declines, adding what a retired id's removal also declined.

    The first occurrence keeps its place and nothing repeats, so a second run is a no-op.
    """
    out: list[str] = []
    for item in prior:
        for successor in (translate_decline_id(item), *decline_successors(item)):
            if successor not in out:
                out.append(successor)
    return out


def translate_skill_id(prior: str) -> str:
    """Rewrite a ``<pack_id>[-<skill>]`` locator through the pack-id map.

    The nine embedded Retake locators go to the Retake pack, never to the host.
    """
    retake = translate_locator(prior)
    if retake is not None:
        return retake
    for old, new in sorted(PACK_RENAMES.items(), key=lambda item: -len(item[0])):
        if prior == old:
            return new
        if prior.startswith(old + "-"):
            return new + prior[len(old):]
    return prior


def translate_path(prior: str) -> str:
    """Rewrite a retired host path prefix; unrelated paths are unchanged."""
    retake = translate_embedded_path(prior)
    if retake is not None:
        return retake
    for prefix in _RETIRED_PATH_PREFIXES:
        if prior.startswith(prefix):
            return "steerable_motion/" + prior[len(prefix):]
    if prior == HOST_RETIRED:
        return HOST
    return prior


def _is_blend(record: Mapping[str, Any]) -> bool:
    operation = record.get("operation")
    if operation in BLEND_MARKERS:
        return True
    return record.get("effect") in BLEND_MARKERS or record.get("kind") in BLEND_MARKERS


def _managed(pack_id: str, origins: Mapping[str, str]) -> bool:
    return origins.get(pack_id, "external") in _MANAGED_ORIGINS


# ---------------------------------------------------------------------------
# State validation and stale-path scan
# ---------------------------------------------------------------------------

_LIST_FIELDS = ("imports", "resources", "links", "receipts", "saved_effects", "takes")
_MAP_FIELDS = ("packs", "points", "origins", "selections", "opt_outs", "skill_locators")


def _validate_state(state: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(state, Mapping):
        raise TypeError("host state must be a mapping")
    document: dict[str, Any] = {"schema": SCHEMA}
    for field in _MAP_FIELDS:
        value = state.get(field)
        document[field] = dict(value) if isinstance(value, Mapping) else {}
    for field in _LIST_FIELDS:
        value = state.get(field)
        document[field] = list(value) if isinstance(value, (list, tuple)) else []
    contributions = state.get("contributions")
    document["contributions"] = [dict(row) for row in contributions] if isinstance(contributions, (list, tuple)) else []
    document["quarantined"] = [dict(row) for row in state.get("quarantined", [])] if isinstance(state.get("quarantined"), (list, tuple)) else []
    selections = document["selections"]
    selections.setdefault("default_addons", [])
    selections.setdefault("removed", [])
    return document


def scan_stale_paths(state: Mapping[str, Any]) -> tuple[StaleRef, ...]:
    """Report every active manifest, import, point or resource still naming the retired host."""
    document = _validate_state(state)
    found: list[StaleRef] = []
    for pack_id in sorted(document["packs"]):
        if pack_id in PACK_RENAMES:
            found.append(StaleRef("manifest", pack_id, pack_id))
    for point_id in sorted(document["points"]):
        if point_id in POINT_RENAMES:
            found.append(StaleRef("point", point_id, point_id))
    for point_id in sorted({row.get("point") for row in document["contributions"] if isinstance(row.get("point"), str)}):
        if point_id in POINT_RENAMES:
            found.append(StaleRef("point", point_id, point_id))
    for field in ("imports", "resources", "links"):
        for entry in document[field]:
            if isinstance(entry, str) and translate_path(entry) != entry:
                found.append(StaleRef(field[:-1], entry, entry))
    return tuple(found)


# ---------------------------------------------------------------------------
# Refusal detection
# ---------------------------------------------------------------------------


def _collisions(document: Mapping[str, Any]) -> list[Refusal]:
    """Refuse a rename whose target id already names an unrelated pack."""
    packs = document["packs"]
    origins = document["origins"]
    refusals: list[Refusal] = []
    for old, new in sorted(PACK_RENAMES.items()):
        if old not in packs or new not in packs or old == new:
            continue
        if _managed(new, origins) and origins.get(new) == origins.get(old):
            continue  # the same managed pack reached under both ids
        refusals.append(Refusal(
            "collision", new,
            f"Rename {old!r} to {new!r} first, or remove the unrelated {new!r} pack.",
        ))
    return refusals


def _missing_providers(document: Mapping[str, Any]) -> list[Refusal]:
    """Refuse a contribution whose admitted point is absent from the registry."""
    points = document["points"]
    admitted = {translate_point_id(point) for point in points}
    refusals: list[Refusal] = []
    for row in document["contributions"]:
        point = row.get("point")
        if not isinstance(point, str):
            continue
        target = translate_point_id(point)
        if target not in admitted:
            refusals.append(Refusal(
                "missing_provider", row.get("id", target),
                f"Admit the {target!r} point before migrating {row.get('id', target)!r}.",
            ))
    return refusals


# ---------------------------------------------------------------------------
# Migration
# ---------------------------------------------------------------------------


def _legacy_present(document: Mapping[str, Any]) -> bool:
    if any(pack_id in PACK_RENAMES for pack_id in document["packs"]):
        return True
    if any(point_id in POINT_RENAMES for point_id in document["points"]):
        return True
    if any(translate_point_id(row.get("point")) != row.get("point")
           for row in document["contributions"] if isinstance(row.get("point"), str)):
        return True
    if any(effect.get("pack_id") == EXPERIMENTS_RETIRED and not effect.get("preserved")
           for effect in document["saved_effects"]):
        return True
    for field in ("imports", "resources", "links"):
        if any(isinstance(entry, str) and translate_path(entry) != entry for entry in document[field]):
            return True
    for harness in document["opt_outs"]:
        declined = _as_list(document["opt_outs"][harness])
        if translate_declines(declined) != declined:
            return True
    for harness in document["skill_locators"]:
        locators = document["skill_locators"][harness]
        if isinstance(locators, Mapping) and any(translate_skill_id(key) != key for key in locators):
            return True
    selections = document["selections"]
    removed = _as_list(selections.get("removed"))
    return translate_declines(removed) != removed


def _embedded_retake(document: Mapping[str, Any]) -> bool:
    """Whether the collection shows the user had Retake through an embedding host."""
    if HOST_RETIRED in document["packs"]:
        return True
    for locators in document["skill_locators"].values():
        if isinstance(locators, Mapping) and any(translate_locator(key) for key in locators):
            return True
    return any(isinstance(entry, str) and translate_embedded_path(entry)
               for field in ("imports", "resources", "links") for entry in document[field])


def _as_list(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, (list, tuple)) else []


def _migrate(document: Mapping[str, Any]) -> tuple[dict[str, Any], list[Action]]:
    migrated = copy.deepcopy(dict(document))
    actions: list[Action] = []

    # 1. Rename the host and its managed children; retarget the provider point.
    packs = migrated["packs"]
    for old, new in sorted(PACK_RENAMES.items()):
        if old in packs:
            packs[new] = packs.pop(old)
            actions.append(Action("rename_pack", old, new))
    origins = migrated["origins"]
    for old, new in sorted(PACK_RENAMES.items()):
        if old in origins:
            origins[new] = origins.pop(old)

    points = migrated["points"]
    for old, new in sorted(POINT_RENAMES.items()):
        if old in points:
            points[new] = points.pop(old)
            actions.append(Action("retarget_point", old, new))

    # 2. Retarget managed contributions; isolate stale third-party ones.
    managed_contributions: list[dict[str, Any]] = []
    for row in migrated["contributions"]:
        pack = translate_pack_id(row.get("pack", ""))
        point = row.get("point")
        if isinstance(point, str) and point in POINT_RENAMES:
            if _managed(pack, origins):
                row = {**row, "pack": pack, "point": translate_point_id(point)}
                actions.append(Action("retarget_contribution", row.get("id", ""), point))
            else:
                migrated["quarantined"].append({**row, "reason": "stale_third_party_point"})
                actions.append(Action("isolate_third_party", row.get("id", ""), point))
                continue
        elif pack != row.get("pack"):
            row = {**row, "pack": pack}
        managed_contributions.append(row)
    migrated["contributions"] = managed_contributions

    # 3. Translate mutable selections, opt-outs, skill locators and links.
    selections = migrated["selections"]
    selections["default_addons"] = [translate_pack_id(i) for i in _as_list(selections.get("default_addons"))]
    selections["removed"] = translate_declines(_as_list(selections.get("removed")))
    if selections["removed"]:
        actions.append(Action("translate_selection", "removed", ",".join(selections["removed"])))

    for harness in sorted(migrated["opt_outs"]):
        translated = translate_declines(_as_list(migrated["opt_outs"][harness]))
        if translated != _as_list(migrated["opt_outs"][harness]):
            actions.append(Action("translate_opt_out", harness, ",".join(translated)))
        migrated["opt_outs"][harness] = translated

    for harness in sorted(migrated["skill_locators"]):
        locators = migrated["skill_locators"][harness]
        if not isinstance(locators, Mapping):
            continue
        # A locator already in its Release 18 form keeps its own value over a retired one.
        current = {key: value for key, value in locators.items() if translate_skill_id(key) == key}
        translated = dict(current)
        for key, value in locators.items():
            translated.setdefault(translate_skill_id(key), value)
        migrated["skill_locators"][harness] = translated
        if any(translate_skill_id(key) != key for key in locators):
            actions.append(Action("translate_skill_locator", harness, ""))

    migrated["links"] = [translate_path(entry) if isinstance(entry, str) else entry for entry in migrated["links"]]
    migrated["imports"] = [translate_path(entry) if isinstance(entry, str) else entry for entry in migrated["imports"]]
    migrated["resources"] = [translate_path(entry) if isinstance(entry, str) else entry for entry in migrated["resources"]]

    # 3b. Retake left the host that embedded it: whoever had it keeps it as its own pack,
    # unless the user removed it. An opt-out stays an opt-out; it is translated above.
    if _embedded_retake(document) and RETAKE not in packs and RETAKE not in selections["removed"]:
        packs[RETAKE] = {"id": RETAKE}
        origins[RETAKE] = "default"
        actions.append(Action("add_pack", RETAKE, "replaces_embedded_retake"))

    # 4. Migrate only the compatible Omni Reference Blend; preserve the rest.
    effects: list[dict[str, Any]] = []
    for effect in migrated["saved_effects"]:
        if effect.get("pack_id") == EXPERIMENTS_RETIRED:
            if _is_blend(effect):
                migrated_effect = {**effect, "pack_id": BLEND_PACK, "operation": BLEND_OPERATION,
                                   "preview_required": True}
                effects.append(migrated_effect)
                actions.append(Action("migrate_effect", effect.get("id", ""), BLEND_OPERATION))
                continue
            effects.append({**effect, "preserved": True,
                            "reason": "unrelated_experiments_effect"})
            actions.append(Action("preserve_effect", effect.get("id", ""), "unrelated_experiments_effect"))
            continue
        effects.append(effect)
    migrated["saved_effects"] = effects

    # 5. Carry the legacy approved take without a clip through unchanged.
    for take in migrated["takes"]:
        if take.get("status") == "approved" and "clip" not in take:
            actions.append(Action("preserve_take", take.get("id", ""), "approved_without_clip"))

    # 6. Immutable evidence is retained verbatim.
    for receipt in migrated["receipts"]:
        actions.append(Action("preserve_receipt", receipt.get("id", ""), "immutable"))

    actions.sort(key=lambda action: (action.kind, action.subject, action.detail))
    return migrated, actions


def plan_migration(state: Mapping[str, Any]) -> MigrationPlan:
    """Build the deterministic migration for *state* without mutating anything."""
    document = _validate_state(state)
    rollback = copy.deepcopy(document)
    stale = scan_stale_paths(document)
    if not _legacy_present(document):
        status = "current" if HOST in document["packs"] else "fresh"
        return MigrationPlan(status, False, document, (), (), stale, rollback)
    refusals = (*_collisions(document), *_missing_providers(document))
    if refusals:
        return MigrationPlan("refused", False, document, (), tuple(refusals), stale, rollback)
    migrated, actions = _migrate(document)
    return MigrationPlan("migrated", True, migrated, tuple(actions), (), stale, rollback)


def rollback_migration(plan: MigrationPlan) -> dict[str, Any]:
    """Return the complete pre-migration state captured by *plan*."""
    return copy.deepcopy(plan.rollback)


__all__ = [
    "Action",
    "BLEND_OPERATION",
    "BLEND_PACK",
    "DECLINE_RENAMES",
    "HOST",
    "HOST_RETIRED",
    "MigrationPlan",
    "PACK_RENAMES",
    "POINT_RENAMES",
    "Refusal",
    "SCHEMA",
    "StaleRef",
    "plan_migration",
    "rollback_migration",
    "scan_stale_paths",
    "translate_decline_id",
    "translate_declines",
    "translate_pack_id",
    "translate_path",
    "translate_point_id",
    "translate_skill_id",
]
