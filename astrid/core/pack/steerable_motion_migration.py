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

Production wiring: ``install_group`` plans this migration whenever it reconciles
release defaults. :func:`plan_upgrade` projects the persisted surfaces (the
group's removals, ``skills.json``, skill markdown links, saved ``elementRef``
pins and immutable receipts) onto the engine, :func:`begin` journals their prior
bytes ahead of the first rewrite, and :func:`recover` restores the complete
prior set from that journal after an interruption.
"""
import base64
import copy
import hashlib
import json
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
    return DECLINE_RENAMES.get(prior, prior)


def translate_skill_id(prior: str) -> str:
    """Rewrite a ``<pack_id>[-<skill>]`` locator through the pack-id map."""
    for old, new in sorted(PACK_RENAMES.items(), key=lambda item: -len(item[0])):
        if prior == old:
            return new
        if prior.startswith(old + "-"):
            return new + prior[len(old):]
    return prior


def translate_path(prior: str) -> str:
    """Rewrite a retired host path prefix; unrelated paths are unchanged."""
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


def _locator_collisions(document: Mapping[str, Any]) -> list[Refusal]:
    """Refuse a skill-locator rename that would merge two distinct installed locators."""
    refusals: list[Refusal] = []
    for harness in sorted(document["skill_locators"]):
        locators = document["skill_locators"][harness]
        if not isinstance(locators, Mapping):
            continue
        targets: dict[str, str] = {}
        for key in locators:
            target = translate_skill_id(key)
            if target in targets and targets[target] != key:
                refusals.append(Refusal(
                    "locator_collision", f"{harness}:{target}",
                    f"Uninstall the skill {targets[target]!r} or {key!r} for {harness}, then retry; "
                    f"both would become {target!r}.",
                ))
            targets.setdefault(target, key)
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
    if any(effect.get("pack_id") == EXPERIMENTS_RETIRED and _is_blend(effect)
           for effect in document["saved_effects"]):
        return True
    for field in ("imports", "resources", "links"):
        if any(isinstance(entry, str) and translate_path(entry) != entry for entry in document[field]):
            return True
    for harness in document["opt_outs"]:
        if any(pack_id in DECLINE_RENAMES for pack_id in _as_list(document["opt_outs"][harness])):
            return True
    for harness in document["skill_locators"]:
        locators = document["skill_locators"][harness]
        if isinstance(locators, Mapping) and any(translate_skill_id(key) != key for key in locators):
            return True
    selections = document["selections"]
    return any(pack_id in DECLINE_RENAMES for pack_id in _as_list(selections.get("removed")))


def _as_list(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, (list, tuple)) else []


def _unique(items: Iterable[str]) -> list[str]:
    """Drop repeats and keep first-seen order: two ids can translate to one."""
    return list(dict.fromkeys(items))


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
    selections["default_addons"] = _unique(translate_pack_id(i) for i in _as_list(selections.get("default_addons")))
    selections["removed"] = _unique(translate_decline_id(i) for i in _as_list(selections.get("removed")))
    if selections["removed"]:
        actions.append(Action("translate_selection", "removed", ",".join(selections["removed"])))

    for harness in sorted(migrated["opt_outs"]):
        translated = _unique(translate_decline_id(i) for i in _as_list(migrated["opt_outs"][harness]))
        if translated != _as_list(migrated["opt_outs"][harness]):
            actions.append(Action("translate_opt_out", harness, ",".join(translated)))
        migrated["opt_outs"][harness] = translated

    for harness in sorted(migrated["skill_locators"]):
        locators = migrated["skill_locators"][harness]
        if not isinstance(locators, Mapping):
            continue
        migrated["skill_locators"][harness] = {translate_skill_id(key): value for key, value in locators.items()}
        if any(translate_skill_id(key) != key for key in locators):
            actions.append(Action("translate_skill_locator", harness, ""))

    migrated["links"] = [translate_path(entry) if isinstance(entry, str) else entry for entry in migrated["links"]]
    migrated["imports"] = [translate_path(entry) if isinstance(entry, str) else entry for entry in migrated["imports"]]
    migrated["resources"] = [translate_path(entry) if isinstance(entry, str) else entry for entry in migrated["resources"]]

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
    refusals = (*_collisions(document), *_missing_providers(document), *_locator_collisions(document))
    if refusals:
        return MigrationPlan("refused", False, document, (), tuple(refusals), stale, rollback)
    migrated, actions = _migrate(document)
    return MigrationPlan("migrated", True, migrated, tuple(actions), (), stale, rollback)


def rollback_migration(plan: MigrationPlan) -> dict[str, Any]:
    """Return the complete pre-migration state captured by *plan*."""
    return copy.deepcopy(plan.rollback)


# ---------------------------------------------------------------------------
# On-disk upgrade
# ---------------------------------------------------------------------------
#
# The engine above is pure. This layer is the product caller: it reads the
# persisted surfaces, asks the engine for the plan, and publishes the result
# with a write-ahead journal so an interrupted upgrade restores the complete
# prior set from disk. Only translated fields change; every other key, file and
# byte -- receipts, third-party records, unrelated clips -- is left as it was.

JOURNAL_NAME = ".steerable-motion-migration.json"
_JOURNAL_SCHEMA = "astrid.steerable-motion-migration-journal/v1"
_LINK = re.compile(r"(\]\()([^)\s]+)")


class MigrationError(RuntimeError):
    """An upgrade or recovery that cannot proceed; the message names the recovery."""


@dataclass(frozen=True)
class Surfaces:
    """The persisted files one upgrade may read and, where translated, rewrite."""

    journal: Path
    skills: Path | None = None  # skills.json: disabled_defaults, installs, skills
    documents: tuple[Path, ...] = ()  # markdown carrying skill links
    timelines: tuple[Path, ...] = ()  # timeline JSON whose clips carry elementRef
    receipts: tuple[Path, ...] = ()  # immutable JSON evidence: verified, never written


@dataclass(frozen=True)
class DiskPlan:
    """The engine plan plus the exact file rewrites that realise it."""

    plan: MigrationPlan
    removed: tuple[str, ...]  # translated selection removals, sorted
    writes: tuple[tuple[Path, bytes, bytes], ...]  # path, bytes before, bytes after
    receipts: tuple[tuple[Path, str], ...]  # path, sha256 that must not change
    journal: Path

    @property
    def refused(self) -> bool:
        return self.plan.status == "refused"

    def guidance(self) -> str:
        """The refusals as one recoverable message; empty when nothing was refused."""
        return " ".join(f"{r.code}: {r.subject}: {r.remedy}" for r in self.plan.refusals)


def discover(journal: Path) -> Surfaces:
    """The surfaces every installation owns: the skills state when it exists."""
    skills: Path | None = None
    try:
        from astrid.skills.state import state_path

        candidate = state_path()
        skills = candidate if candidate.is_file() else None
    except ImportError:  # no skills layer in this installation
        pass
    return Surfaces(journal=journal, skills=skills)


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fsync_directory(path: Path) -> None:
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix="." + path.name + ".", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            shutil.copymode(path, name)
        os.replace(name, path)
        _fsync_directory(path.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def _parse(raw: bytes, path: Path) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise MigrationError(f"{path} is not readable JSON; repair or restore it, then retry.") from exc


def _dump(value: Any, raw: bytes) -> bytes:
    """Serialise *value* in the style *raw* was written in, so only data changes."""
    text = raw.decode("utf-8")
    body = text.strip()
    indent: int | None = None
    if "\n" in body:
        second = body.split("\n", 2)[1]
        indent = (len(second) - len(second.lstrip(" "))) or None
    separators = (",", ":") if indent is None and '": ' not in text and '":' in text else None
    out = json.dumps(value, indent=indent, ensure_ascii=text.isascii(), separators=separators)
    return (out + ("\n" if text.endswith("\n") else "")).encode("utf-8")


def _rekey(mapping: Any) -> Any:
    if not isinstance(mapping, dict):
        return mapping
    return {translate_skill_id(key) if isinstance(key, str) else key: value for key, value in mapping.items()}


def _declines(items: Any) -> Any:
    if not isinstance(items, list):
        return items
    translated = [translate_decline_id(item) if isinstance(item, str) else item for item in items]
    seen: list[Any] = []
    for item in translated:
        if item not in seen:
            seen.append(item)
    return seen


def _skills_transform(doc: Any) -> Any:
    if not isinstance(doc, dict):
        return doc
    out = dict(doc)
    if isinstance(out.get("disabled_defaults"), dict):
        out["disabled_defaults"] = {h: _declines(v) for h, v in out["disabled_defaults"].items()}
    if isinstance(out.get("installs"), dict):
        out["installs"] = {h: _rekey(v) for h, v in out["installs"].items()}
    if isinstance(out.get("skills"), dict):
        out["skills"] = {
            h: ({**v, "skills": _rekey(v["skills"])} if isinstance(v, dict) and "skills" in v else v)
            for h, v in out["skills"].items()
        }
    return out


def _clip_record(clip: Any, index: int, path: Path) -> dict[str, Any] | None:
    """The saved-effect view of a clip pinned to the retired experiments pack."""
    ref = clip.get("elementRef") if isinstance(clip, Mapping) else None
    if not isinstance(ref, Mapping) or ref.get("packId") != EXPERIMENTS_RETIRED:
        return None
    clip_id = clip.get("id")
    return {"id": clip_id if isinstance(clip_id, str) else f"{path.name}:{index}",
            "pack_id": EXPERIMENTS_RETIRED, "effect": ref.get("id"),
            "operation": clip.get("operation")}


def _timeline_transform(doc: Any, path: Path) -> Any:
    clips = doc.get("clips") if isinstance(doc, dict) else None
    if not isinstance(clips, list):
        return doc
    out = []
    for index, clip in enumerate(clips):
        record = _clip_record(clip, index, path)
        if record is not None and _is_blend(record):
            clip = {**clip, "elementRef": {**clip["elementRef"], "packId": BLEND_PACK}}
        out.append(clip)
    return {**doc, "clips": out}


def _text(raw: bytes, path: Path) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise MigrationError(f"{path} is not UTF-8 text; repair or restore it, then retry.") from exc


def _document_transform(raw: bytes, path: Path) -> bytes:
    text = _text(raw, path)
    return _LINK.sub(lambda m: m.group(1) + translate_path(m.group(2)), text).encode("utf-8")


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _host_state(raw: Mapping[Path, bytes], surfaces: Surfaces, removed: Iterable[str],
                receipts: Mapping[Path, bytes]) -> dict[str, Any]:
    """Project the persisted surfaces onto the engine's host-state mapping."""
    state = _validate_state({})
    state["selections"]["removed"] = sorted(set(removed))
    if surfaces.skills is not None:
        doc = _parse(raw[surfaces.skills], surfaces.skills)
        if isinstance(doc, dict):
            for harness, items in _mapping(doc.get("disabled_defaults")).items():
                state["opt_outs"][harness] = [i for i in items if isinstance(i, str)] if isinstance(items, list) else []
            keys: dict[str, dict[str, None]] = {}
            for field in ("installs", "skills"):
                for harness, value in _mapping(doc.get(field)).items():
                    names = value.get("skills") if field == "skills" and isinstance(value, dict) else value
                    if isinstance(names, dict):
                        keys.setdefault(harness, {}).update(dict.fromkeys(names))
            state["skill_locators"] = keys
    for path in surfaces.documents:
        state["links"].extend(m.group(2) for m in _LINK.finditer(_text(raw[path], path)))
    for path in surfaces.timelines:
        doc = _parse(raw[path], path)
        for index, clip in enumerate(doc.get("clips", []) if isinstance(doc, dict) else []):
            record = _clip_record(clip, index, path)
            if record is not None:
                state["saved_effects"].append(record)
    for path, data in receipts.items():
        record = _parse(data, path)
        state["receipts"].append(record if isinstance(record, dict) else {"id": path.name})
    return state


def _read_all(surfaces: Surfaces) -> tuple[dict[Path, bytes], dict[Path, bytes]]:
    raw: dict[Path, bytes] = {}
    for path in (*([surfaces.skills] if surfaces.skills else []), *surfaces.documents, *surfaces.timelines):
        try:
            raw[path] = path.read_bytes()
        except OSError as exc:
            raise MigrationError(f"{path} cannot be read; restore it or remove it from the upgrade.") from exc
    receipts: dict[Path, bytes] = {}
    for path in surfaces.receipts:
        try:
            receipts[path] = path.read_bytes()
        except OSError as exc:
            raise MigrationError(f"Receipt {path} cannot be read; restore it, then retry.") from exc
    return raw, receipts


def _rewrite_json(raw: bytes, path: Path, transform: Callable[[Any], Any]) -> bytes:
    """Re-serialise only when the translation changed the data."""
    value = _parse(raw, path)
    translated = transform(value)
    return raw if translated == value else _dump(translated, raw)


def plan_upgrade(surfaces: Surfaces, *, removed: Iterable[str] = ()) -> DiskPlan:
    """Plan the upgrade of every persisted surface. Read-only; a refusal writes nothing."""
    removed = tuple(removed)
    try:
        raw, receipts = _read_all(surfaces)
        plan = plan_migration(_host_state(raw, surfaces, removed, receipts))
    except MigrationError as exc:
        plan = MigrationPlan("refused", False, {}, (), (Refusal("unreadable", "surfaces", str(exc)),), (), {})
        return DiskPlan(plan, tuple(sorted(set(removed))), (), (), surfaces.journal)
    new_removed = tuple(sorted(plan.state["selections"]["removed"])) if plan.status == "migrated" else tuple(sorted(set(removed)))
    fingerprints = tuple((path, _sha256(data)) for path, data in sorted(receipts.items()))
    if plan.status != "migrated":
        return DiskPlan(plan, new_removed, (), fingerprints, surfaces.journal)
    after: dict[Path, bytes] = {}
    if surfaces.skills is not None:
        after[surfaces.skills] = _rewrite_json(raw[surfaces.skills], surfaces.skills, _skills_transform)
    for path in surfaces.documents:
        after[path] = _document_transform(raw[path], path)
    for path in surfaces.timelines:
        after[path] = _rewrite_json(raw[path], path, lambda doc, path=path: _timeline_transform(doc, path))
    writes = tuple((path, raw[path], data) for path, data in sorted(after.items()) if data != raw[path])
    # The translation must leave nothing for a second pass: idempotence is checked
    # on the bytes about to be written, before any of them are.
    settled = _host_state({**raw, **after}, surfaces, new_removed, receipts)
    again = plan_migration(settled)
    if again.changed or again.status == "refused":
        raise MigrationError("The upgrade would leave retired identities behind; nothing was written. "
                             "Report this state, then retry after restoring the surfaces.")
    return DiskPlan(plan, new_removed, writes, fingerprints, surfaces.journal)


class Applied:
    """An upgrade whose journal is durable: write it, then commit or restore it."""

    def __init__(self, disk: DiskPlan):
        self._disk = disk

    def write(self, boundary: Callable[[str], None] | None = None) -> None:
        mark = boundary or (lambda phase: None)
        mark("migrating")
        for path, _before, after in self._disk.writes:
            _write_atomic(path, after)
            mark("migrated:" + path.name)
        for path, digest in self._disk.receipts:
            if _sha256(path.read_bytes()) != digest:
                raise MigrationError(f"Receipt {path} changed during the upgrade; restore the rewritten surfaces with recovery.")

    def commit(self) -> None:
        self._disk.journal.unlink(missing_ok=True)
        _fsync_directory(self._disk.journal.parent)

    def restore(self) -> None:
        _restore(self._disk.journal)


def begin(disk: DiskPlan, *, transaction: str | None = None) -> Applied:
    """Make the prior set durable in the journal, ahead of the first rewrite."""
    if disk.refused:
        raise MigrationError(disk.guidance())
    if disk.journal.exists():
        raise MigrationError(f"An earlier upgrade left {disk.journal}; run recovery before upgrading again.")
    for path, before, _after in disk.writes:
        if path.read_bytes() != before:
            raise MigrationError(f"{path} changed after planning; retry the upgrade.")
    for path, digest in disk.receipts:
        if _sha256(path.read_bytes()) != digest:
            raise MigrationError(f"Receipt {path} changed after planning; restore it, then retry.")
    if disk.writes:
        document = {
            "schema": _JOURNAL_SCHEMA, "transaction": transaction,
            "files": [{"path": str(path), "before": base64.b64encode(before).decode("ascii")}
                      for path, before, _after in disk.writes],
        }
        _write_atomic(disk.journal, json.dumps(document, indent=2, sort_keys=True).encode("utf-8") + b"\n")
    return Applied(disk)


def _restore(journal: Path) -> None:
    try:
        document = json.loads(journal.read_text(encoding="utf-8"))
        files = [(Path(row["path"]), base64.b64decode(row["before"])) for row in document["files"]]
        if document["schema"] != _JOURNAL_SCHEMA:
            raise ValueError("unknown journal schema")
    except FileNotFoundError:
        return
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise MigrationError(f"{journal} cannot be read, so the prior set cannot be restored; "
                             "restore the surfaces it names from a backup and delete it.") from exc
    for path, before in files:
        try:
            current = path.read_bytes()
        except OSError:
            current = None
        if current != before:
            _write_atomic(path, before)
    journal.unlink(missing_ok=True)
    _fsync_directory(journal.parent)


def recover(journal: Path, *, committed: Callable[[str], bool] | None = None) -> str:
    """Settle an interrupted upgrade from its journal.

    Returns ``"none"`` when no upgrade was in flight, ``"committed"`` when its
    publication is already durable (the rewritten files are the new truth) and
    ``"restored"`` after every rewritten file returned to its prior bytes.
    """
    try:
        document = json.loads(journal.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return "none"
    except (OSError, ValueError):
        document = None
    transaction = document.get("transaction") if isinstance(document, dict) else None
    if isinstance(transaction, str) and committed is not None and committed(transaction):
        journal.unlink(missing_ok=True)
        _fsync_directory(journal.parent)
        return "committed"
    _restore(journal)
    return "restored"


def upgrade(surfaces: Surfaces, *, removed: Iterable[str] = (),
            boundary: Callable[[str], None] | None = None) -> DiskPlan:
    """Recover, plan and publish one upgrade; a refusal changes nothing.

    An exception from ``boundary`` models an interruption: the journal stays so
    the next call (or :func:`recover`) restores the whole prior set. Repeating a
    settled upgrade writes nothing.
    """
    recover(surfaces.journal)
    disk = plan_upgrade(surfaces, removed=removed)
    if disk.refused or not disk.writes:
        return disk
    applied = begin(disk)
    applied.write(boundary)
    applied.commit()
    return disk


__all__ = [
    "Action",
    "Applied",
    "BLEND_OPERATION",
    "BLEND_PACK",
    "DECLINE_RENAMES",
    "DiskPlan",
    "HOST",
    "HOST_RETIRED",
    "JOURNAL_NAME",
    "MigrationError",
    "MigrationPlan",
    "PACK_RENAMES",
    "POINT_RENAMES",
    "Refusal",
    "SCHEMA",
    "StaleRef",
    "Surfaces",
    "begin",
    "discover",
    "plan_migration",
    "plan_upgrade",
    "recover",
    "rollback_migration",
    "scan_stale_paths",
    "translate_decline_id",
    "translate_pack_id",
    "translate_path",
    "translate_point_id",
    "translate_skill_id",
    "upgrade",
]
