"""Retake ownership switch (Plan 143 / RT-3a): identities, checklists and takes.

Retake moves out of the host that embedded it into the independently installed
``retake`` pack. The identities it used (nine skill locators, the document paths
those skills linked, the ``h3_av.recast-checklist`` document kind) are read only at
the upgrade boundary. Nothing here imports a pack: a legacy checklist is read
through the project's document list whether or not the old pack is installed.

Every function is pure over plain mappings or the public ``documents`` family, so
the same decision can be previewed, applied twice and replayed after a crash.
"""
from __future__ import annotations

import json
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

#: The independently installed workflow pack.
RETAKE = "retake"

#: The eight workstreams beside the parent skill.
WORKSTREAMS = ("setup", "story", "previs", "shots", "materials", "voice", "takes", "finish")


def _locators(owner: str) -> dict[str, str]:
    table = {f"{owner}-retake": RETAKE}
    table.update({f"{owner}-retake-{name}": f"{RETAKE}-{name}" for name in WORKSTREAMS})
    return table


#: The nine ``h3_av-retake*`` skill locators (the bundled Release 17 host) and their
#: ``retake*`` successors.
LEGACY_LOCATORS: Mapping[str, str] = _locators("h3_av")
#: The same nine under the interim ``steerable_motion`` snapshot that also embedded them.
INTERIM_LOCATORS: Mapping[str, str] = _locators("steerable_motion")
#: Every locator that migrates, whichever embedded era it was recorded in.
LOCATOR_RENAMES: Mapping[str, str] = {**LEGACY_LOCATORS, **INTERIM_LOCATORS}

#: Embedded documents sat under ``docs/retake/``; the Retake pack roots them at ``docs/``.
_EMBEDDED_PREFIXES = (
    "astrid/packs/h3_av/docs/retake/", "packs/h3_av/docs/retake/", "h3_av/docs/retake/",
    "steerable_motion/docs/retake/",
)

#: Checklists are written under the Retake pack's own kind; the two kinds an embedded
#: Retake wrote are read, never rewritten.
CHECKLIST_KIND = "retake.checklist"
LEGACY_CHECKLIST_KINDS = ("h3_av.recast-checklist", "steerable_motion.recast-checklist")

#: A recorded removal of the retired host also declines the workflow it embedded.
RETIRED_HOST = "h3_av"
_DECLINE_SUCCESSORS: Mapping[str, tuple[str, ...]] = {RETIRED_HOST: (RETAKE,)}


# ---------------------------------------------------------------------------
# Identities
# ---------------------------------------------------------------------------


def translate_locator(prior: str) -> str | None:
    """The ``retake*`` locator for one of the nine embedded locators, else ``None``."""
    return LOCATOR_RENAMES.get(prior)


def translate_embedded_path(prior: str) -> str | None:
    """The Retake pack path for a document the embedded skills linked, else ``None``."""
    for prefix in _EMBEDDED_PREFIXES:
        if prior.startswith(prefix):
            return f"{RETAKE}/docs/{prior[len(prefix):]}"
    return None


def decline_successors(prior: str) -> tuple[str, ...]:
    """Ids a recorded removal of *prior* also applies to (not including *prior*'s own successor)."""
    return _DECLINE_SUCCESSORS.get(prior, ())


# ---------------------------------------------------------------------------
# Checklist documents
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChecklistResolution:
    """The one checklist a project resolves to, or why it does not resolve to one."""

    status: str  # "reuse" | "create" | "created" | "ambiguous" | "unknown"
    document_id: str | None
    kind: str | None
    candidates: tuple[str, ...] = ()
    message: str = ""

    @property
    def usable(self) -> bool:
        return self.status in {"reuse", "created"}


def _row_id(row: Mapping[str, Any]) -> str | None:
    value = row.get("document_id") or row.get("id")
    return value if isinstance(value, str) and value else None


def checklist_rows(rows: Iterable[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The project's checklist documents of either generation, once each, in listed order."""
    kinds = {CHECKLIST_KIND, *LEGACY_CHECKLIST_KINDS}
    seen: set[str] = set()
    found: list[Mapping[str, Any]] = []
    for row in rows:
        identity = _row_id(row)
        if isinstance(row, Mapping) and row.get("kind") in kinds and identity and identity not in seen:
            seen.add(identity)
            found.append(row)
    return found


def resolve_checklist(rows: Iterable[Mapping[str, Any]], *, title: str | None = None,
                      document_id: str | None = None) -> ChecklistResolution:
    """Choose the existing checklist to reopen, or say that a new one may be written.

    One checklist is reused whatever its kind. Several are never guessed between: an
    exact ``document_id`` or one exact ``title`` picks one, otherwise the caller gets
    every candidate and must choose. A new checklist is only offered when none exists.
    """
    found = checklist_rows(rows)
    by_id = {_row_id(row): row for row in found}
    if document_id is not None:
        row = by_id.get(document_id)
        if row is None:
            return ChecklistResolution(
                "unknown", None, None, tuple(by_id),
                f"No checklist document {document_id!r} in this project; choose one of the candidates.")
        return ChecklistResolution("reuse", document_id, row.get("kind"))
    if not found:
        return ChecklistResolution("create", None, CHECKLIST_KIND)
    if len(found) == 1:
        only = found[0]
        return ChecklistResolution("reuse", _row_id(only), only.get("kind"))
    named = [row for row in found if title is not None and row.get("title") == title]
    if len(named) == 1:
        return ChecklistResolution("reuse", _row_id(named[0]), named[0].get("kind"))
    return ChecklistResolution(
        "ambiguous", None, None, tuple(identity for identity in by_id if identity),
        "More than one checklist matches; reopen one by its document id. None was created or changed.")


def checklist_document_id(project: str, name: str = "default") -> str:
    """The one document id a new checklist gets, so a repeated create cannot add a second."""
    return "document:" + str(uuid.uuid5(uuid.NAMESPACE_URL, json.dumps([project, CHECKLIST_KIND, name])))


def ensure_checklist(documents: Any, project: str, *, title: str, content: Any,
                     document_id: str | None = None) -> ChecklistResolution:
    """Reopen the project's checklist, or create it once under the Retake kind.

    ``documents`` is the public documents family (``list`` and ``create``). Legacy
    checklists keep their ids, kinds and history: they are listed and returned, and
    this function never creates a copy, an update or a second document beside one.
    """
    rows: list[Mapping[str, Any]] = []
    for kind in (CHECKLIST_KIND, *LEGACY_CHECKLIST_KINDS):
        listed = documents.list(project, kind=kind)
        if not listed.ok:
            return ChecklistResolution("unknown", None, None, (), f"Could not list {kind} documents.")
        rows.extend(listed.data)
    decision = resolve_checklist(rows, title=title, document_id=document_id)
    if decision.status != "create":
        return decision
    identity = checklist_document_id(project, title)
    # The UUID already identifies project, kind and title. Runtime keys only
    # accept bounded URL-safe text, so never interpolate the free-form title.
    key = "retake-checklist-" + identity.removeprefix("document:")
    created = documents.create(kind=CHECKLIST_KIND, content=content, project=project, document_id=identity,
                               idempotency_key=key)
    if not created.ok:
        return ChecklistResolution("unknown", None, None, (), "The checklist could not be created.")
    return ChecklistResolution("created", identity, CHECKLIST_KIND)


# ---------------------------------------------------------------------------
# Approved takes without a clip
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TakeOutcome:
    """What the take reconciliation did for one stored take."""

    take: str
    status: str  # "kept" | "resolved" | "ambiguous" | "unplaced"
    clip: str | None = None
    candidates: tuple[str, ...] = ()


def _clip_ids(clips: Sequence[Mapping[str, Any]], media: Any) -> tuple[str, ...]:
    return tuple(sorted({str(clip["id"]) for clip in clips
                         if isinstance(clip, Mapping) and clip.get("id") and clip.get("media") == media}))


def reconcile_takes(takes: Sequence[Mapping[str, Any]], clips: Sequence[Mapping[str, Any]]
                    ) -> tuple[list[dict[str, Any]], tuple[TakeOutcome, ...]]:
    """Give an approved take a clip only when exactly one placed clip carries its media.

    A take that already has a clip, or is not approved, is kept as it is. A take with no
    clip and several placed clips of its media is ambiguous, and one whose media is not
    placed at all is unplaced; both are returned unchanged for an explicit choice
    (``resolve_take``). The approval is never granted here and nothing is generated, so
    running it again over its own result changes nothing.
    """
    out: list[dict[str, Any]] = []
    outcomes: list[TakeOutcome] = []
    for take in takes:
        record = dict(take)
        name = str(record.get("id", ""))
        if record.get("status") != "approved" or record.get("clip"):
            outcomes.append(TakeOutcome(name, "kept"))
        else:
            candidates = _clip_ids(clips, record.get("media"))
            if len(candidates) == 1:
                record["clip"] = candidates[0]
                outcomes.append(TakeOutcome(name, "resolved", candidates[0], candidates))
            else:
                outcomes.append(TakeOutcome(name, "ambiguous" if candidates else "unplaced", None, candidates))
        out.append(record)
    return out, tuple(outcomes)


def resolve_take(take: Mapping[str, Any], clip: str, clips: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Apply the creator's explicit choice among the clips that carry the take's media."""
    candidates = _clip_ids(clips, take.get("media"))
    if clip not in candidates:
        raise ValueError(f"clip {clip!r} does not carry this take's media; choose one of {list(candidates)}")
    if take.get("clip") not in (None, clip):
        raise ValueError("the take already names a different clip; nothing was changed")
    return {**take, "clip": clip}


__all__ = [
    "CHECKLIST_KIND",
    "ChecklistResolution",
    "INTERIM_LOCATORS",
    "LEGACY_CHECKLIST_KINDS",
    "LEGACY_LOCATORS",
    "LOCATOR_RENAMES",
    "RETAKE",
    "TakeOutcome",
    "checklist_document_id",
    "checklist_rows",
    "decline_successors",
    "ensure_checklist",
    "reconcile_takes",
    "resolve_checklist",
    "resolve_take",
    "translate_embedded_path",
    "translate_locator",
]
