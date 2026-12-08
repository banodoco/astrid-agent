"""Timeline status vocabulary (plan 126, TS-2).

A status says what a piece of timeline material is for export purposes. One
status record is ``{id, label, colour, renders, description}``:

- ``output`` renders; the built-ins ``reference`` (today's ``source``),
  ``previs``, ``guide`` and ``draft`` do not.
- A project adds its own statuses in the timeline's open ``meta`` namespace,
  at ``meta.astrid.statuses``.
- A pack declares its own at ``extensions.timeline.statuses`` in its
  manifest, beside the element-kind declarations the element registry reads.
- A custom id must carry the ``x-`` extension prefix (for example
  ``x-temp-vo``), following the element role pattern in
  :mod:`astrid.core.element.metadata`. An unknown id without the prefix is
  refused, so a typo can never silently become a new kind of material.

The meta and pack entry readers here are the shared shape TS-21 (use tags)
reuses for its vocabulary. Loading is pure: pack discovery runs only when a
``pack_root`` is passed, and then through the same ``discover_packs`` the
element registry uses.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from .astrid_ns import NS

__all__ = [
    "BUILTIN_STATUSES",
    "BUILTIN_STATUS_IDS",
    "DEFAULT_STATUS_ID",
    "EXTENSION_PREFIX",
    "StatusRecord",
    "StatusVocabulary",
    "StatusVocabularyError",
    "is_builtin_status_id",
    "is_extension_status_id",
    "load_status_vocabulary",
    "meta_status_entries",
    "pack_status_entries",
    "parse_status_entry",
]

EXTENSION_PREFIX = "x-"
DEFAULT_STATUS_ID = "output"


class StatusVocabularyError(ValueError):
    """Raised when a status declaration or lookup is not valid."""


@dataclass(frozen=True)
class StatusRecord:
    """One status: its id, display label and colour, rendering, description."""

    id: str
    label: str
    colour: str
    renders: bool
    description: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "colour": self.colour,
            "renders": self.renders,
            "description": self.description,
        }


BUILTIN_STATUSES: tuple[StatusRecord, ...] = (
    StatusRecord(
        id="output",
        label="Output",
        colour="#16a34a",
        renders=True,
        description="Ships in the export.",
    ),
    StatusRecord(
        id="reference",
        label="Reference",
        colour="#d97706",
        renders=False,
        description="Source material kept for reference; not in the export.",
    ),
    StatusRecord(
        id="previs",
        label="Previs",
        colour="#9333ea",
        renders=False,
        description="Previsualisation standing in for the shot; not in the export.",
    ),
    StatusRecord(
        id="guide",
        label="Guide",
        colour="#0891b2",
        renders=False,
        description="Guide material for generation; not in the export.",
    ),
    StatusRecord(
        id="draft",
        label="Draft",
        colour="#64748b",
        renders=False,
        description="Draft material, such as an unapproved take; not in the export.",
    ),
)

BUILTIN_STATUS_IDS: frozenset[str] = frozenset(record.id for record in BUILTIN_STATUSES)


def is_builtin_status_id(status_id: object) -> bool:
    return isinstance(status_id, str) and status_id in BUILTIN_STATUS_IDS


def is_extension_status_id(status_id: object) -> bool:
    """True for a custom ``x-`` id with a name after the prefix."""
    return (
        isinstance(status_id, str)
        and status_id.startswith(EXTENSION_PREFIX)
        and len(status_id) > len(EXTENSION_PREFIX)
    )


def _string_field(raw: Mapping[str, Any], name: str, source: str, *, default: str) -> str:
    value = raw.get(name, default)
    if not isinstance(value, str):
        raise StatusVocabularyError(f"{source}: {name} must be a string")
    return value or default


def parse_status_entry(raw: Any, *, source: str = "status entry") -> StatusRecord:
    """Validate one declared status record and return it as a StatusRecord.

    ``label`` defaults to the id, ``colour`` and ``description`` to empty,
    and ``renders`` to false: a custom status does not render unless its
    declaration says so.
    """
    if not isinstance(raw, Mapping):
        raise StatusVocabularyError(f"{source} must be an object with an id")
    status_id = raw.get("id")
    if not isinstance(status_id, str) or not status_id or status_id != status_id.strip():
        raise StatusVocabularyError(f"{source}: id must be a non-empty string")
    if status_id not in BUILTIN_STATUS_IDS:
        if status_id == EXTENSION_PREFIX:
            raise StatusVocabularyError(
                f"{source}: {status_id!r} is not a status id; name the extension, "
                "such as 'x-temp-vo'"
            )
        if not status_id.startswith(EXTENSION_PREFIX):
            raise StatusVocabularyError(
                f"{source}: status {status_id!r} is not a built-in status; use one of "
                f"{', '.join(sorted(BUILTIN_STATUS_IDS))} or an x- prefixed id such as "
                "'x-temp-vo'"
            )
    renders = raw.get("renders", False)
    if not isinstance(renders, bool):
        raise StatusVocabularyError(f"{source} ({status_id!r}): renders must be true or false")
    return StatusRecord(
        id=status_id,
        label=_string_field(raw, "label", source, default=status_id),
        colour=_string_field(raw, "colour", source, default=""),
        renders=renders,
        description=_string_field(raw, "description", source, default=""),
    )


def _declared_entries(value: Any, source: str) -> tuple[Any, ...]:
    """Normalise a declared entry list, or an object keyed by entry id."""
    if value is None:
        return ()
    if isinstance(value, Mapping):
        entries: list[Any] = []
        for entry_id, entry in value.items():
            if not isinstance(entry, Mapping):
                raise StatusVocabularyError(f"{source}.{entry_id} must be an object")
            entries.append({**entry, "id": entry_id})
        return tuple(entries)
    if isinstance(value, (list, tuple)):
        return tuple(value)
    raise StatusVocabularyError(
        f"{source} must be a list of status records or an object keyed by status id"
    )


def meta_status_entries(meta_or_document: Any) -> tuple[Any, ...]:
    """Raw entries declared at ``meta.astrid.statuses``.

    Accepts a whole timeline document (with a ``meta`` key) or the ``meta``
    mapping itself. No ``meta`` yields no entries, so a built-in-only
    timeline loads exactly the built-ins.
    """
    if meta_or_document is None:
        return ()
    if not isinstance(meta_or_document, Mapping):
        raise StatusVocabularyError("timeline meta must be an object")
    meta = meta_or_document.get("meta")
    if not isinstance(meta, Mapping):
        meta = meta_or_document
    astrid_meta = meta.get(NS)
    if astrid_meta is None:
        return ()
    if not isinstance(astrid_meta, Mapping):
        raise StatusVocabularyError("meta.astrid must be an object")
    return _declared_entries(astrid_meta.get("statuses"), "meta.astrid.statuses")


def _pack_source(pack: Any) -> str:
    pack_id = pack.get("id") if isinstance(pack, Mapping) else getattr(pack, "id", None)
    return f"pack {pack_id!r}" if isinstance(pack_id, str) and pack_id else "pack"


def pack_status_entries(pack: Any) -> tuple[Any, ...]:
    """Raw entries a pack declares at ``extensions.timeline.statuses``."""
    extensions = (
        pack.get("extensions") if isinstance(pack, Mapping) else getattr(pack, "extensions", None)
    )
    if not isinstance(extensions, Mapping):
        return ()
    timeline = extensions.get("timeline")
    if not isinstance(timeline, Mapping):
        return ()
    source = f"{_pack_source(pack)} extensions.timeline.statuses"
    return _declared_entries(timeline.get("statuses"), source)


def _add_record(
    by_id: dict[str, StatusRecord],
    origins: dict[str, str],
    record: StatusRecord,
    source: str,
) -> None:
    """Insert one record; identical redeclaration coalesces, conflict refuses."""
    existing = by_id.get(record.id)
    if existing is None:
        by_id[record.id] = record
        origins[record.id] = source
    elif existing != record:
        raise StatusVocabularyError(
            f"status {record.id!r} is declared twice with different records "
            f"({origins[record.id]} and {source}); declare it once"
        )


class StatusVocabulary:
    """The statuses one timeline may use: built-ins plus declared customs."""

    def __init__(self, records: Iterable[StatusRecord] = ()) -> None:
        self._by_id: dict[str, StatusRecord] = {}
        origins: dict[str, str] = {}
        for record in records:
            _add_record(self._by_id, origins, record, "the given statuses")

    def records(self) -> tuple[StatusRecord, ...]:
        return tuple(self._by_id.values())

    def ids(self) -> tuple[str, ...]:
        return tuple(self._by_id)

    def to_dicts(self) -> list[dict[str, Any]]:
        return [record.to_dict() for record in self._by_id.values()]

    def get(self, status_id: object) -> StatusRecord | None:
        return self._by_id.get(status_id) if isinstance(status_id, str) else None

    def require(self, status_id: object) -> StatusRecord:
        """The record for ``status_id``, or a refusal naming what is allowed."""
        if not isinstance(status_id, str) or not status_id:
            raise StatusVocabularyError("status id must be a non-empty string")
        record = self._by_id.get(status_id)
        if record is None:
            raise StatusVocabularyError(
                f"unknown status {status_id!r}; use one of {', '.join(self.ids())} "
                "or declare an x- prefixed status in meta.astrid.statuses or a pack"
            )
        return record

    def renders(self, status_id: object) -> bool:
        """Whether material with this status renders. Unknown ids refuse."""
        return self.require(status_id).renders

    def __contains__(self, status_id: object) -> bool:
        return self.get(status_id) is not None

    def __iter__(self) -> Iterator[str]:
        return iter(self._by_id)

    def __len__(self) -> int:
        return len(self._by_id)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, StatusVocabulary) and self.records() == other.records()

    def __repr__(self) -> str:
        return f"StatusVocabulary({self.ids()!r})"


def load_status_vocabulary(
    document_or_meta: Any = None,
    *,
    packs: Iterable[Any] = (),
    pack_root: Any = None,
) -> StatusVocabulary:
    """Built-ins, plus pack-declared entries, plus ``meta`` entries.

    ``packs`` are pack definitions (or manifest-shaped mappings) whose
    ``extensions.timeline.statuses`` declare custom statuses. When
    ``pack_root`` is given, packs are also discovered there through the
    element registry's ``discover_packs``. A custom id without the ``x-``
    prefix, a malformed entry, or the same id declared with two different
    records raises :class:`StatusVocabularyError`.
    """
    by_id: dict[str, StatusRecord] = {}
    origins: dict[str, str] = {}
    for record in BUILTIN_STATUSES:
        _add_record(by_id, origins, record, "the built-in statuses")

    pack_list: list[Any] = []
    if pack_root is not None:
        # Imported here, as in element.metadata: astrid.core.pack pulls in
        # heavier modules than this pure loader needs at import time.
        from astrid.core.pack import discover_packs

        pack_list.extend(discover_packs(pack_root))
    pack_list.extend(packs)
    for pack in pack_list:
        source = _pack_source(pack)
        for raw in pack_status_entries(pack):
            _add_record(by_id, origins, parse_status_entry(raw, source=source), source)

    meta_source = "meta.astrid.statuses"
    for raw in meta_status_entries(document_or_meta):
        _add_record(by_id, origins, parse_status_entry(raw, source=meta_source), meta_source)

    return StatusVocabulary(by_id.values())
