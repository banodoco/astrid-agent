"""Load timeline status records.

Projects declare records in ``meta.astrid.statuses``. Packs declare the same
records in ``extensions.astrid.statuses`` in their manifest.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from astrid.core.foundation.paths import REPO_ROOT
from astrid.core.pack import PackDefinition
from astrid.core.pack.discovery import discover_packs_ordered
from astrid.core.registry import CapabilityRegistry

# Matches the custom alternative in Runtime's TimelineStatus schema.
_CUSTOM_ID = re.compile(r"x-[a-z0-9][a-z0-9-]*")


@dataclass(frozen=True)
class VocabularyEntry:
    id: str
    label: str
    colour: str
    description: str


@dataclass(frozen=True)
class TimelineStatus(VocabularyEntry):
    renders: bool


_BUILTINS = (
    TimelineStatus("output", "Output", "#22c55e", "Material included in the export.", renders=True),
    TimelineStatus("reference", "Reference", "#64748b", "Source kept for reference.", renders=False),
    TimelineStatus("previs", "Previs", "#a78bfa", "A preview of the planned shot.", renders=False),
    TimelineStatus("guide", "Guide", "#38bdf8", "Material that guides the shot.", renders=False),
    TimelineStatus("draft", "Draft", "#f59e0b", "A working take awaiting approval.", renders=False),
)

Entry = TypeVar("Entry", bound=VocabularyEntry)


class _VocabularyRegistry(CapabilityRegistry[str, Entry]):
    def register(self, entry: Entry, path: str) -> None:
        if self._winner_for(entry.id) is not None:
            raise ValueError(f"{path}: duplicate vocabulary id {entry.id!r}")
        self._register_impl(entry.id, entry)


def load_timeline_vocabulary(
    key: str,
    builtins: Iterable[Entry],
    parse: Callable[[Mapping[str, Any], str], Entry],
    *,
    meta: Mapping[str, Any] | None,
    packs: Iterable[PackDefinition] | None,
    project_root: str | Path,
    allow_document_pack_match: bool = False,
) -> Mapping[str, Entry]:
    """Collect a single vocabulary from the project's meta and admitted packs."""
    registry = _VocabularyRegistry[Entry]()
    for entry in builtins:
        registry.register(entry, "built-ins")

    # A document may carry a portable copy of one installed status declaration.
    # Only an exact parsed-record match across those two sources may coalesce;
    # all same-source duplicates and additional pack declarations still refuse.
    unmatched_document_entries: dict[str, Entry] = {}

    def add_declarations(container: Mapping[str, Any], source: str, *, document: bool = False) -> None:
        namespace = container.get("astrid", {})
        if not isinstance(namespace, Mapping):
            raise ValueError(f"{source}.astrid must be an object")
        if key not in namespace:
            return
        rows = namespace[key]
        path = f"{source}.astrid.{key}"
        if not isinstance(rows, list):
            raise ValueError(f"{path} must be a list of records")
        for index, row in enumerate(rows):
            location = f"{path}[{index}]"
            if not isinstance(row, Mapping):
                raise ValueError(f"{location} must be a record")
            entry_id = row.get("id")
            if not isinstance(entry_id, str) or not _CUSTOM_ID.fullmatch(entry_id):
                raise ValueError(f"{location}.id {entry_id!r} must match {_CUSTOM_ID.pattern}")
            entry = parse(row, location)
            if allow_document_pack_match and not document and unmatched_document_entries.get(entry_id) == entry:
                del unmatched_document_entries[entry_id]
                continue
            registry.register(entry, location)
            if allow_document_pack_match and document:
                unmatched_document_entries[entry_id] = entry

    if meta is not None:
        if not isinstance(meta, Mapping):
            raise ValueError("meta must be an object")
        add_declarations(meta, "meta", document=True)
    if packs is None:
        packs = discover_packs_ordered(project_root=project_root)
    for pack in packs:
        add_declarations(pack.extensions, f"pack {pack.id!r} extensions")
    return registry.as_mapping()


def _status_record(row: Mapping[str, Any], path: str) -> TimelineStatus:
    for field in ("label", "colour", "description"):
        if not isinstance(row.get(field), str):
            raise ValueError(f"{path}.{field} must be a string")
    for field in ("label", "colour"):
        if not row[field].strip():
            raise ValueError(f"{path}.{field} must be non-empty")
    if not isinstance(row.get("renders"), bool):
        raise ValueError(f"{path}.renders must be true or false")
    return TimelineStatus(
        id=row["id"],
        label=row["label"],
        colour=row["colour"],
        renders=row["renders"],
        description=row["description"],
    )


def load_status_vocabulary(
    meta: Mapping[str, Any] | None = None,
    *,
    packs: Iterable[PackDefinition] | None = None,
    project_root: str | Path = REPO_ROOT,
) -> Mapping[str, TimelineStatus]:
    """Return records keyed by status ID. Pass timeline config['meta'] when present.

    By default, use the same installed-pack discovery as the element registry.
    Callers that already hold an admitted pack inventory may supply it directly.
    One complete, identical document and installed-pack record for a custom ID
    is one status. Conflicting records, repeated document rows, and multiple
    pack declarations for an ID are errors.
    """
    return load_timeline_vocabulary(
        "statuses", _BUILTINS, _status_record, meta=meta, packs=packs, project_root=project_root,
        allow_document_pack_match=True,
    )
