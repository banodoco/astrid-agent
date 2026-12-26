"""Read a timeline vocabulary from project metadata and admitted pack declarations."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar

from astrid.core.pack import PackDefinition
from astrid.core.pack.discovery import discover_packs_ordered
from astrid.core.registry import CapabilityRegistry

_CUSTOM_ID = re.compile(r"x-[a-z0-9][a-z0-9-]*")


@dataclass(frozen=True)
class VocabularyEntry:
    id: str
    label: str
    colour: str
    description: str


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
) -> Mapping[str, Entry]:
    """Collect a single vocabulary from the project's meta and admitted packs."""
    registry = _VocabularyRegistry[Entry]()
    for entry in builtins:
        registry.register(entry, "built-ins")

    def add_declarations(container: Mapping[str, Any], source: str) -> None:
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
            registry.register(parse(row, location), location)

    if meta is not None:
        if not isinstance(meta, Mapping):
            raise ValueError("meta must be an object")
        add_declarations(meta, "meta")
    if packs is None:
        packs = discover_packs_ordered(project_root=project_root)
    for pack in packs:
        add_declarations(pack.extensions, f"pack {pack.id!r} extensions")
    return registry.as_mapping()
