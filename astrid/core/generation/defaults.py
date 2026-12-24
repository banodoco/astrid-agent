"""Default generation entries as data: packs offer them, the user pins them.

Resolution is request -> user pin -> highest-priority pack default -> none, the same order as the
Placement. Packs declare defaults on their contributions: ``entries[].default_for`` on the
``vibecomfy.workflows`` point, or a row of the ``generation.defaults`` point (the built-in table for
catalog and audio entries). A pin is ``{pack, entry}`` under ``defaults["<kind>.<mode>"]`` in the
user's generation settings document (:mod:`astrid.core.generation.settings`). A pin that names no
real entry, or an entry without that kind and mode, is refused at ``settings.refuse``.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from astrid.core.generation import settings

DEFAULTS_POINT = "generation.defaults"
_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Candidate:
    pack: str
    entry: str
    kind: str
    mode: str
    priority: int


@dataclass(frozen=True)
class Resolved:
    kind: str
    mode: str
    pack: str | None
    entry: str | None
    source: str  # "user pin", "pack default" or "none"
    priority: int | None
    origin: str
    others: tuple[Candidate, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"slot": f"{self.kind}.{self.mode}", "kind": self.kind, "mode": self.mode,
                "pack": self.pack, "entry": self.entry, "source": self.source,
                "priority": self.priority, "origin": self.origin,
                "others": [{"pack": c.pack, "entry": c.entry, "priority": c.priority} for c in self.others]}


def pack_candidates(registry: Any = None) -> list[Candidate]:
    """Every default a contribution declares, from both points."""
    from astrid.core.generation import workflows

    if registry is None:
        from astrid.core.extensions.registry import ExtensionRegistry

        registry = ExtensionRegistry().load()
    rows = [Candidate(**row) for row in workflows.default_declarations(registry)]
    for contribution in registry.contributions(DEFAULTS_POINT):
        for raw in contribution.fields.get("defaults", []):
            rows.append(Candidate(contribution.pack, raw["entry"], raw["kind"], raw["mode"], raw["priority"]))
    return rows


def known_entries(registry: Any = None, *, discovery: Any = None,
                  candidates: Iterable[Candidate] | None = None) -> list[dict[str, Any]]:
    """Real entries as ``{pack, entry, kind, modes}``; a pin must name one of these."""
    rows: list[dict[str, Any]] = []
    for candidate in (pack_candidates(registry) if candidates is None else candidates):
        rows.append({"pack": candidate.pack, "entry": candidate.entry, "kind": candidate.kind,
                     "modes": {candidate.mode}})
    try:
        from astrid.core.model_catalog.registry import ModelRegistry

        model_registry = discovery.registry if discovery is not None else ModelRegistry.load_default()
        for model in model_registry.list_all(include_closed=True):
            rows.append({"pack": "generation", "entry": model.id, "kind": model.modality,
                         "modes": set(model.modes)})
    except Exception:  # noqa: BLE001 - best-effort fallback; diagnostic at debug, never a user-facing traceback
        # Keep discovery best-effort as before, while leaving a diagnostic trail
        # when a catalog is unavailable or malformed.
        _logger.debug("Could not discover model catalog entries for generation defaults", exc_info=True)
    try:
        from astrid.core.generation import entries as workflow_entries

        workflow_rows = ([*discovery.users(), *discovery.ready_candidates()] if discovery is not None
                         else [*workflow_entries.user_entries(), *workflow_entries.ready_entries()])
        for row in workflow_rows:
            rows.append({"pack": "vibecomfy", "entry": row["id"], "kind": row["kind"], "modes": set(row["modes"])})
        for row in (discovery.actions() if discovery is not None else workflow_entries.action_entries()):
            rows.append({"pack": "generation", "entry": row["id"], "kind": row["kind"], "modes": set(row["modes"])})
    except Exception:  # noqa: BLE001 - best-effort fallback; diagnostic at debug, never a user-facing traceback
        _logger.debug("Could not discover workflow and action entries for generation defaults", exc_info=True)
    try:
        from astrid.core.extensions.registry import ExtensionRegistry
        from astrid.core.generation import workflows

        for row in workflows.workflow_entries(registry or ExtensionRegistry().load()):
            pack = row["contribution"].split(".", 1)[0]
            rows.append({"pack": pack, "entry": row["id"], "kind": row["kind"], "modes": set(row["modes"])})
    except Exception:  # noqa: BLE001 - best-effort fallback; diagnostic at debug, never a user-facing traceback
        _logger.debug("Could not discover contributed workflow entries for generation defaults", exc_info=True)
    try:
        from astrid.core.extensions.registry import ExtensionRegistry
        from astrid.core.generation import entries as workflow_entries

        # A grouped author entry is a tool a pin can name, owned by the pack that declares it.
        for row in workflow_entries.grouped_entries(registry=registry or ExtensionRegistry().load()):
            rows.append({"pack": row["pack"], "entry": row["id"], "kind": row["kind"], "modes": set(row["modes"])})
    except Exception:  # noqa: BLE001 - best-effort fallback; diagnostic at debug, never a user-facing traceback
        _logger.debug("Could not discover grouped entries for generation defaults", exc_info=True)
    return rows


def slots(candidates: Iterable[Candidate], pins: Mapping[str, Any]) -> list[tuple[str, str]]:
    found = {(c.kind, c.mode) for c in candidates}
    for slot in pins:
        kind, mode = slot.split(".", 1)
        found.add((kind, mode))
    return sorted(found)


def check_pin(slot: str, pin: Any, entries: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """Refuse a malformed pin, an entry that does not exist, or one lacking that kind and mode."""
    pin = settings.validate_pin(slot, pin)
    kind, mode = slot.split(".", 1)
    matches = [row for row in entries if row["entry"] == pin["entry"] and row["pack"] == pin["pack"]]
    if not matches:
        options = sorted({f"{row['pack']}/{row['entry']}" for row in entries if row["kind"] == kind and mode in row["modes"]})
        raise settings.refuse(f"defaults.{slot}: no entry {pin['entry']!r} in pack {pin['pack']!r}",
                              key=f"defaults.{slot}", options=options,
                              fix="astrid generate defaults lists the entries that can fill each slot")
    if not any(row["kind"] == kind and mode in row["modes"] for row in matches):
        raise settings.refuse(f"defaults.{slot}: entry {pin['entry']!r} does not support {kind}/{mode}",
                              key=f"defaults.{slot}")
    return pin


def resolve(kind: str, mode: str, *, pins: Mapping[str, Any], candidates: Iterable[Candidate],
            entries: Iterable[Mapping[str, Any]] | None = None, origin: str = "") -> Resolved:
    slot = f"{kind}.{mode}"
    offered = sorted((c for c in candidates if (c.kind, c.mode) == (kind, mode)),
                     key=lambda c: (-c.priority, c.pack, c.entry))
    pin = pins.get(slot)
    if pin is not None:
        pin = check_pin(slot, pin, list(entries) if entries is not None else known_entries())
        return Resolved(kind, mode, pin["pack"], pin["entry"], "user pin", None, origin, tuple(offered))
    if offered:
        top = offered[0]
        return Resolved(kind, mode, top.pack, top.entry, "pack default", top.priority,
                        f"{top.pack}, priority {top.priority}", tuple(offered[1:]))
    return Resolved(kind, mode, None, None, "none", None, "no pack offers a default", ())


def ordered_ids(kind: str, mode: str, snapshot: settings.Snapshot | None = None, registry: Any = None,
                client: Any = None) -> tuple[str, ...]:
    """The preference order of entry ids for a slot: the pin, then pack defaults by priority."""
    snapshot = snapshot or settings.read(client)
    pins = snapshot.content.get("defaults", {})
    candidates = pack_candidates(registry)
    resolved = resolve(kind, mode, pins=pins, candidates=candidates)
    pin = resolved.entry if resolved.source == "user pin" else None
    return _order(kind, mode, pin, candidates)


def _order(kind: str, mode: str, pin: str | None, candidates: Iterable[Candidate]) -> tuple[str, ...]:
    ids = [pin] if pin is not None else []
    ids += [c.entry for c in sorted((c for c in candidates if (c.kind, c.mode) == (kind, mode)),
                                    key=lambda c: (-c.priority, c.pack, c.entry)) if c.entry not in ids]
    return tuple(ids)


def pinned_entry(kind: str, mode: str, snapshot: settings.Snapshot) -> str | None:
    pin = snapshot.content.get("defaults", {}).get(f"{kind}.{mode}")
    if pin is None:
        return None
    return check_pin(f"{kind}.{mode}", pin, known_entries())["entry"]


_DEFAULT_ORDERED_IDS = ordered_ids
_DEFAULT_PINNED_ENTRY = pinned_entry


# An entry id together with the pack that owns it. ``None`` for the pack means an owner the
# caller could not qualify (a replaced ``ordered_ids``), which matches any pack.
Owner = tuple[str | None, str]


def _owners(kind: str, mode: str, pin: Owner | None, candidates: Iterable[Candidate]) -> tuple[Owner, ...]:
    """The preference order of qualified owners for a slot: the pin, then pack defaults by priority."""
    owners = [pin] if pin is not None else []
    owners += [owner for owner in dict.fromkeys(
        (c.pack, c.entry) for c in sorted((c for c in candidates if (c.kind, c.mode) == (kind, mode)),
                                          key=lambda c: (-c.priority, c.pack, c.entry))) if owner not in owners]
    return tuple(owners)


def dispatch_ids(kind: str, mode: str, snapshot: settings.Snapshot, *, discovery: Any,
                 automatic: bool) -> tuple[Owner | None, tuple[Owner, ...]]:
    """Validate the slot pin and rank its defaults, each as ``(pack, entry)``, using this command's declarations.

    The owner a pin names travels with its id, so two packs that offer one short id are never
    confused between here and the submission that follows.
    """
    if ordered_ids is not _DEFAULT_ORDERED_IDS or pinned_entry is not _DEFAULT_PINNED_ENTRY:
        pin = pinned_entry(kind, mode, snapshot) if automatic else None
        return (None, pin) if pin is not None else None, tuple((None, i) for i in ordered_ids(kind, mode, snapshot))

    slot = f"{kind}.{mode}"
    pin = snapshot.content.get("defaults", {}).get(slot)
    if pin is None:
        return None, _owners(kind, mode, None, pack_candidates())

    from astrid.core.extensions.registry import ExtensionRegistry

    registry = ExtensionRegistry().load()
    candidates = pack_candidates(registry)
    checked = check_pin(slot, pin, known_entries(registry, discovery=discovery, candidates=candidates))
    owner = (checked["pack"], checked["entry"])
    return (owner if automatic else None), _owners(kind, mode, owner, candidates)


def _placement_name(placement: Mapping[str, Any], client: Any = None) -> tuple[str, str | None]:
    """The placement a run would use, as ``(name for messages, attached endpoint or None)``."""
    resolved = placement.get("resolved") or {}
    endpoint = resolved.get("endpoint")
    if endpoint:
        return endpoint, endpoint
    kind = settings.placement_default(client).get("kind")
    return (kind if kind and kind != "local" else "managed"), None


def _readiness(resolved: Resolved, listed: list[dict[str, Any]],
               placement: Mapping[str, Any] | None = None, client: Any = None) -> dict[str, Any]:
    """The ready and reason of the ``generate list`` row for the resolved entry on the resolved placement.

    Readiness is the row's own; this only picks which row. A ComfyUI row counts only for the placement
    that will run (its endpoint when attached); a managed or RunPod placement has no scanned row.
    """
    if resolved.entry is None:
        return {"ready": False, "reason": "no entry is resolved for this slot"}
    matches = [row for row in listed
               if (row["id"], row["kind"], row["mode"]) == (resolved.entry, resolved.kind, resolved.mode)
               and row.get("pack") in (None, resolved.pack)]
    if not matches:
        return {"ready": False, "reason": "generate list has no row for this entry in this slot"}
    # A row for a scanned ComfyUI names its URL; the one a row gets when nothing was scanned names none.
    comfy = [row for row in matches if row.get("target_kind") == "attached" and "://" in str(row["target"])]
    if comfy and placement is not None:
        name, endpoint = _placement_name(placement, client)
        chosen = next((row for row in comfy if endpoint is not None
                       and str(row["target"]).rstrip("/") == endpoint.rstrip("/")), None)
        if chosen is None:
            return {"ready": False, "reason": f"not established for the selected placement ({name})"}
        return {"ready": chosen["ready"], "reason": chosen["reason"]}
    chosen = next((row for row in matches if row["ready"]), matches[0])
    return {"ready": chosen["ready"], "reason": chosen["reason"]}


def listing(client: Any = None, registry: Any = None) -> dict[str, Any]:
    """Every slot with its resolved entry, where it came from, the others, its readiness, and how to edit it."""
    from astrid.core.generation import listing as generation_listing

    snapshot = settings.read_snapshot(client)
    candidates = pack_candidates(registry)
    entries = known_entries(registry)
    pins = snapshot.content.get("defaults", {})
    listed = generation_listing.generation_rows()
    try:
        placement = generation_listing.placement_block(generation_listing.target_selection(client))
    except (OSError, ValueError) as exc:  # a broken saved target must not hide the slots
        placement = {"resolved": None, "source": "error", "reason": str(exc)}
    rows = []
    for kind, mode in slots(candidates, pins):
        resolved = resolve(kind, mode, pins=pins, candidates=candidates, entries=entries,
                           origin=snapshot.label)
        row = resolved.as_dict()
        if resolved.source == "user pin":
            row["origin"] = snapshot.label
        row.update(_readiness(resolved, listed, None if placement.get("resolved") is None else placement, client))
        rows.append(row)
    return {"settings": {"source": snapshot.source, "version": snapshot.version, "label": snapshot.label},
            "edit": "astrid generate settings checkout --file <path>", "slots": rows, "placement": placement}


def set_default(kind: str, mode: str, entry: str, *, pack: str | None = None, client: Any = None,
                registry: Any = None) -> settings.Snapshot:
    """Pin ``entry`` for the slot; refuses an entry that does not exist or lacks that kind and mode."""
    return set_default_reporting(kind, mode, entry, pack=pack, client=client, registry=registry)[0]


def restore_command(kind: str, mode: str, previous: Mapping[str, Any] | None, entries: Iterable[Mapping[str, Any]]) -> str:
    """The one command that puts the slot's pin back as it was before a ``set``."""
    if not previous:
        return f"astrid generate defaults unset {kind} {mode}"
    packs = {row["pack"] for row in entries if row["entry"] == previous["entry"]
             and row["kind"] == kind and mode in row["modes"]}
    named = f" --pack {previous['pack']}" if len(packs) > 1 else ""
    return f"astrid generate defaults set {kind} {mode} {previous['entry']}{named}"


def set_default_reporting(kind: str, mode: str, entry: str, *, pack: str | None = None, client: Any = None,
                          registry: Any = None) -> tuple[settings.Snapshot, dict[str, Any] | None]:
    """``set_default``, also returning the user pin it replaced (``None`` when there was none)."""
    entries = known_entries(registry)
    packs = sorted({row["pack"] for row in entries if row["entry"] == entry
                    and row["kind"] == kind and mode in row["modes"]})
    if pack is None:
        if len(packs) != 1:
            raise settings.refuse(
                f"defaults.{kind}.{mode}: " + (f"{entry!r} is offered by several packs; name one" if packs
                                               else f"no entry {entry!r} supports {kind}/{mode}"),
                key=f"defaults.{kind}.{mode}", options=packs)
        pack = packs[0]
    pin = check_pin(f"{kind}.{mode}", {"pack": pack, "entry": entry}, entries)
    previous: dict[str, Any] | None = None

    def write(document: dict[str, Any]) -> None:
        nonlocal previous
        old = document["defaults"].get(f"{kind}.{mode}")
        previous = dict(old) if isinstance(old, Mapping) else None
        document["defaults"][f"{kind}.{mode}"] = pin

    return settings.update(write, client), previous


def unset_default(kind: str, mode: str, *, client: Any = None) -> settings.Snapshot:
    return settings.update(lambda document: document["defaults"].pop(f"{kind}.{mode}", None), client)


def check_pins(document: Mapping[str, Any], registry: Any = None) -> None:
    """Refuse every pin of a whole document that names no real entry for its slot."""
    pins = document.get("defaults", {})
    if pins:
        entries = known_entries(registry)
        for slot, pin in pins.items():
            check_pin(slot, pin, entries)
