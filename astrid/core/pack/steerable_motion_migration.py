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

Production callers: ``astrid.core.pack.transaction.install_group`` carries recorded
removals through :func:`migrate_selections` (refusing a collision) inside the
publication, whose generation exchange makes it atomic and restorable. The skills
layer calls :func:`upgrade_installation` before each mutating operation to
translate opt-outs, skill locators and view links on disk behind a write-ahead
journal that :func:`restore_installation` reads back after a crash.

Identity map: ``releases/18/evidence/scoping/steerable-motion-subpacks.md#upgrades``.
"""
import base64
import copy
import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Mapping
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
    # A relative link into a retired pack directory keeps its own prefix:
    # ``../h3_av/x`` and ``../packs/h3_av/x`` name the pack's new directory.
    parts = prior.split("/")
    lead = 0
    while lead < len(parts) and parts[lead] in {".", ".."}:
        lead += 1
    for index in range(lead, len(parts)):
        if parts[index] in PACK_RENAMES and index > 0 and (
                parts[index - 1] == "packs" or index == lead):
            parts[index] = PACK_RENAMES[parts[index]]
            return "/".join(parts)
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
        if any(pack_id in DECLINE_RENAMES for pack_id in _as_list(document["opt_outs"][harness])):
            return True
    for harness in document["skill_locators"]:
        locators = document["skill_locators"][harness]
        if isinstance(locators, Mapping) and _translated_locators(locators).keys() != locators.keys():
            return True
    selections = document["selections"]
    return any(pack_id in DECLINE_RENAMES for pack_id in _as_list(selections.get("removed")))


def _as_list(value: Any) -> list[str]:
    return [item for item in value if isinstance(item, str)] if isinstance(value, (list, tuple)) else []


def _translated_declines(value: Any) -> list[str]:
    """Translate recorded declines once; a successor already recorded is not repeated."""
    return list(dict.fromkeys(translate_decline_id(item) for item in _as_list(value)))


def _translated_locators(locators: Mapping[str, Any]) -> dict[str, Any]:
    """Re-key skill locators; an existing successor record is never overwritten."""
    result: dict[str, Any] = {}
    for key, value in locators.items():
        target = translate_skill_id(key)
        result[key if target != key and target in locators else target] = value
    return result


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
    selections["removed"] = _translated_declines(selections.get("removed"))
    if selections["removed"]:
        actions.append(Action("translate_selection", "removed", ",".join(selections["removed"])))

    for harness in sorted(migrated["opt_outs"]):
        translated = _translated_declines(migrated["opt_outs"][harness])
        if translated != _as_list(migrated["opt_outs"][harness]):
            actions.append(Action("translate_opt_out", harness, ",".join(translated)))
        migrated["opt_outs"][harness] = translated

    for harness in sorted(migrated["skill_locators"]):
        locators = migrated["skill_locators"][harness]
        if not isinstance(locators, Mapping):
            continue
        migrated["skill_locators"][harness] = _translated_locators(locators)
        if migrated["skill_locators"][harness].keys() != locators.keys():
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
                            "reason": "unrelated_experiments_effect",
                            "recovery": "Kept unchanged. Restore the prior set from the migration "
                                        "record, or reset this effect, before using it."})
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



# ---------------------------------------------------------------------------
# Live state: the engine applied to the files a user's installation keeps
# ---------------------------------------------------------------------------

JOURNAL_SCHEMA = "astrid.steerable-motion-migration-journal/v1"
_MARKDOWN_SUFFIX = ".md"


class MigrationError(RuntimeError):
    """A live migration was refused or interrupted; the message says how to recover."""


@dataclass(frozen=True)
class Installation:
    """The on-disk surfaces one upgrade reads and rewrites.

    ``skills_state`` is the skills install record (``disabled_defaults`` opt-outs,
    ``installs`` and ``skills`` locators). ``view_roots`` hold composed skill
    markdown; only regular files inside them are rewritten, never a symlinked
    pack source. ``saved_effects`` are JSON documents of saved effect requests
    (a list, or an object with an ``effects`` list). ``receipts`` and
    ``third_party`` are immutable evidence and other owners' files: they are read,
    digested before and after, and never written. ``journal`` holds the write-ahead
    record the whole prior set is restored from.
    """

    journal: Path
    skills_state: Path | None = None
    view_roots: tuple[Path, ...] = ()
    saved_effects: tuple[Path, ...] = ()
    receipts: tuple[Path, ...] = ()
    third_party: tuple[Path, ...] = ()


def _sha256(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _read_bytes(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".steerable-motion-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists():
            os.chmod(name, path.stat().st_mode & 0o7777)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _files_under(paths: tuple[Path, ...]) -> list[Path]:
    found: list[Path] = []
    for path in paths:
        if path.is_dir() and not path.is_symlink():
            found.extend(item for item in sorted(path.rglob("*")) if item.is_file())
        elif path.is_file():
            found.append(path)
    return found


def _evidence(paths: tuple[Path, ...]) -> dict[str, str | None]:
    return {str(item): _sha256(_read_bytes(item)) for item in _files_under(paths)}


def _view_files(roots: tuple[Path, ...]) -> list[Path]:
    """Regular markdown files physically inside each view root; symlinks are never followed."""
    found: list[Path] = []
    for root in roots:
        if not root.is_dir() or root.is_symlink():
            continue
        for directory, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(name for name in dirnames if not Path(directory, name).is_symlink())
            found.extend(Path(directory, name) for name in sorted(filenames)
                         if name.endswith(_MARKDOWN_SUFFIX) and not Path(directory, name).is_symlink())
    return found


def _local_target(raw: str) -> str | None:
    from astrid.skills.links import split_target

    path, _ = split_target(raw)
    return path


def _translate_link(path: str) -> str:
    """Like :func:`translate_path`, but a link keeps the directory it is written against."""
    for prefix in _RETIRED_PATH_PREFIXES:
        if path.startswith(prefix):
            return prefix[: -len(HOST_RETIRED + "/")] + translate_path(path)
    return translate_path(path)


def _rewrite_target(raw: str) -> str | None:
    path = _local_target(raw)
    if path is None:
        return None
    moved = _translate_link(path)
    if moved == path or path not in raw:
        return None
    return raw.replace(path, moved, 1)


def _decode(data: bytes | None) -> Any:
    if data is None:
        return None
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def _encode_state(document: Mapping[str, Any]) -> bytes:
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _effect_list(document: Any) -> list[Any] | None:
    if isinstance(document, list):
        return document
    if isinstance(document, Mapping) and isinstance(document.get("effects"), list):
        return document["effects"]
    return None


def _journal_document(path: Path) -> dict[str, Any] | None:
    data = _read_bytes(path)
    if data is None:
        return None
    record = _decode(data)
    if (not isinstance(record, dict) or record.get("schema") != JOURNAL_SCHEMA
            or record.get("phase") not in {"applying", "applied"}
            or not isinstance(record.get("files"), dict)
            or any(not isinstance(entry, dict)
                   or not {"prior", "prior_sha256", "after_sha256"} <= entry.keys()
                   for entry in record["files"].values())):
        raise MigrationError(
            f"The migration record {path} is unreadable. Keep it, copy the affected files "
            "from a backup, then remove the record to try again.")
    return record


def _write_journal(path: Path, phase: str, files: Mapping[str, Any]) -> None:
    _write_atomic(path, (json.dumps({"schema": JOURNAL_SCHEMA, "phase": phase, "files": files},
                                    sort_keys=True, indent=1) + "\n").encode("utf-8"))


def restore_installation(install: Installation) -> tuple[Path, ...]:
    """Put every file back to its pre-migration bytes from the record on disk.

    Reads only the journal, so it works after a crash and in a new process. It
    is all or nothing: a file edited since the migration blocks the restore
    before anything is written. Returns the files that were rewritten.
    """
    record = _journal_document(install.journal)
    if record is None:
        return ()
    plan: list[tuple[Path, bytes | None]] = []
    edited: list[str] = []
    for name, entry in sorted(record["files"].items()):
        path = Path(name)
        current = _sha256(_read_bytes(path))
        if current == entry["prior_sha256"]:
            continue
        if current != entry["after_sha256"]:
            edited.append(name)
            continue
        prior = None if entry["prior"] is None else base64.b64decode(entry["prior"])
        plan.append((path, prior))
    if edited:
        raise MigrationError(
            "Not restored: " + ", ".join(edited) + " changed after the migration. "
            "Review or move those files, then restore again.")
    for path, prior in plan:
        if prior is None:
            path.unlink(missing_ok=True)
        else:
            _write_atomic(path, prior)
    install.journal.unlink(missing_ok=True)
    return tuple(path for path, _ in plan)


def _collect(install: Installation) -> dict[str, Any]:
    """Read every surface into one engine state, keeping what is needed to write it back."""
    skills_doc = _decode(_read_bytes(install.skills_state)) if install.skills_state else None
    if not isinstance(skills_doc, dict):
        skills_doc = None
    opt_outs: dict[str, Any] = {}
    locators: dict[str, Any] = {}
    if skills_doc is not None:
        for harness, value in (skills_doc.get("disabled_defaults") or {}).items():
            opt_outs[harness] = value
        for harness, value in (skills_doc.get("installs") or {}).items():
            if isinstance(value, Mapping):
                locators[harness] = dict(value)
        for harness, value in (skills_doc.get("skills") or {}).items():
            if isinstance(value, Mapping) and isinstance(value.get("skills"), Mapping):
                locators[harness + ".inventory"] = dict(value["skills"])
    texts: dict[Path, str] = {}
    links: list[str] = []
    from astrid.skills.links import iter_link_targets

    for path in _view_files(install.view_roots):
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        texts[path] = text
        for _, raw in iter_link_targets(text):
            target = _local_target(raw)
            if target is not None and target not in links:
                links.append(target)
    effects: list[Any] = []
    effect_documents: dict[Path, tuple[Any, int]] = {}
    for path in install.saved_effects:
        document = _decode(_read_bytes(path))
        listing = _effect_list(document)
        if listing is None:
            continue
        effect_documents[path] = (document, len(effects))
        effects.extend(item for item in listing if isinstance(item, dict))
        # Non-object entries stay where they are; only objects reach the engine.
    receipts = [{"id": item.name} for item in _files_under(install.receipts)]
    return {"skills_doc": skills_doc, "opt_outs": opt_outs, "locators": locators, "texts": texts,
            "links": links, "effects": effects, "effect_documents": effect_documents,
            "receipts": receipts}


def _replace_effects(document: Any, original: list[Any], migrated: list[Any]) -> Any:
    """Put the engine's effect objects back in their original positions."""
    result = copy.deepcopy(document)
    target = _effect_list(result)
    queue = iter(migrated)
    for index, item in enumerate(original):
        if isinstance(item, dict):
            target[index] = next(queue)
    return result


def _changes(install: Installation, loaded: Mapping[str, Any], plan: MigrationPlan) -> dict[Path, bytes]:
    """The complete set of new file contents the plan implies; unchanged files are absent."""
    writes: dict[Path, bytes] = {}
    skills_doc = loaded["skills_doc"]
    if skills_doc is not None:
        document = copy.deepcopy(skills_doc)
        for harness, migrated in plan.state["opt_outs"].items():
            original = (skills_doc.get("disabled_defaults") or {}).get(harness)
            # A malformed list is the user's; only a clean list of ids is rewritten.
            if isinstance(original, list) and all(isinstance(item, str) for item in original):
                document["disabled_defaults"][harness] = migrated
        for harness, migrated in plan.state["skill_locators"].items():
            if harness.endswith(".inventory"):
                document["skills"][harness[: -len(".inventory")]]["skills"] = migrated
            elif harness in document.get("installs", {}):
                document["installs"][harness] = migrated
        if document != skills_doc:
            writes[install.skills_state] = _encode_state(document)
    links_changed = any(translate_path(item) != item for item in loaded["links"])
    if links_changed:
        from astrid.skills.links import rewrite_links

        for path, text in loaded["texts"].items():
            rewritten = rewrite_links(text, _rewrite_target)
            if rewritten != text:
                writes[path] = rewritten.encode("utf-8")
    migrated_effects = plan.state["saved_effects"]
    for path, (document, offset) in loaded["effect_documents"].items():
        original = _effect_list(document)
        objects = sum(1 for item in original if isinstance(item, dict))
        replaced = _replace_effects(document, original, migrated_effects[offset:offset + objects])
        if replaced != document:
            writes[path] = (json.dumps(replaced, indent=2, sort_keys=True) + "\n").encode("utf-8")
    return writes


def upgrade_installation(install: Installation, *,
                         boundary: Callable[[str], None] | None = None) -> MigrationPlan:
    """Migrate the installation's mutable references once, journaled and restorable.

    A prior interrupted attempt is rolled back from its record first. A refused
    plan writes nothing; its ``refusals`` carry the remedy. Otherwise the whole
    prior set is journaled and fsynced before the first write, each file is
    replaced atomically, and a failure restores the prior set before it
    is reported. A crash leaves the journal for the next call, or for
    :func:`restore_installation`, to resolve. Immutable receipts and third-party
    files are digested before and after; a difference restores everything.
    """
    mark = boundary or (lambda phase: None)
    record = _journal_document(install.journal)
    if record is not None and record["phase"] == "applying":
        restore_installation(install)
        record = None
    loaded = _collect(install)
    state = {"opt_outs": loaded["opt_outs"], "skill_locators": loaded["locators"],
             "links": loaded["links"], "saved_effects": loaded["effects"],
             "receipts": loaded["receipts"]}
    plan = plan_migration(state)
    if not plan.changed:
        return plan
    writes = _changes(install, loaded, plan)
    if not writes:
        return plan
    guarded = (*install.receipts, *install.third_party)
    before = _evidence(guarded)
    files: dict[str, Any] = {}
    kept = record["files"] if record is not None else {}
    for path, data in sorted(writes.items(), key=lambda item: str(item[0])):
        current = _read_bytes(path)
        # A later upgrade keeps the earliest recorded bytes, so one restore unwinds all.
        entry = kept.get(str(path)) or {
            "prior": None if current is None else base64.b64encode(current).decode("ascii"),
            "prior_sha256": _sha256(current)}
        files[str(path)] = {**entry, "after_sha256": _sha256(data)}
    for name, entry in kept.items():
        files.setdefault(name, entry)
    _write_journal(install.journal, "applying", files)
    try:
        mark("journaled")
        for index, (path, data) in enumerate(sorted(writes.items(), key=lambda item: str(item[0]))):
            mark(f"write:{index}")
            _write_atomic(path, data)
        mark("written")
        if _evidence(guarded) != before:
            raise MigrationError("Immutable receipts or third-party files changed during the upgrade.")
        _write_journal(install.journal, "applied", files)
    except Exception as exc:
        restore_installation(install)
        raise MigrationError(
            "The upgrade stopped and every file was restored to its prior bytes. "
            f"Fix the cause and retry. Cause: {exc}") from exc
    return plan


def migrate_selections(*, installed: Mapping[str, str], removed: Any) -> set[str]:
    """Carry recorded removals across the rename, or refuse with the remedy.

    ``installed`` maps each installed pack id to its origin. A rename whose
    target id is already taken by an unrelated pack refuses the whole step, so a
    choice is never silently moved onto another pack.
    """
    state = {"packs": {pack_id: {"id": pack_id} for pack_id in installed}, "origins": dict(installed),
             "selections": {"default_addons": [], "removed": sorted(_as_list(list(removed)))}}
    plan = plan_migration(state)
    if plan.refusals:
        raise MigrationError("; ".join(f"{item.code} {item.subject}: {item.remedy}" for item in plan.refusals))
    return set(plan.state["selections"]["removed"])


__all__ = [
    "Action",
    "Installation",
    "MigrationError",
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
    "migrate_selections",
    "plan_migration",
    "restore_installation",
    "upgrade_installation",
    "scan_stale_paths",
    "translate_decline_id",
    "translate_pack_id",
    "translate_path",
    "translate_point_id",
    "translate_skill_id",
]
