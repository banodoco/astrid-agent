"""The open vocabulary for how a shot-plan input is used.

Projects declare records in ``meta.astrid.use_tags`` and packs in
``extensions.astrid.use_tags``. An untagged input is valid.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrid.core.foundation.paths import REPO_ROOT
from astrid.core.pack import PackDefinition

from .status_vocabulary import VocabularyEntry, _CUSTOM_ID, load_timeline_vocabulary


@dataclass(frozen=True)
class UseTag(VocabularyEntry):
    asks: str | None


_BUILTINS = (
    UseTag("start", "Start", "#22c55e", "The opening image or material.", asks=None),
    UseTag("end", "End", "#ef4444", "The closing image or material.", asks=None),
    UseTag("keyframe", "Keyframe", "#f59e0b", "An image or guide at a specific time.", asks="at"),
    UseTag("character", "Character", "#a78bfa", "A reference for a particular character.", asks="for"),
    UseTag("look", "Look", "#ec4899", "A reference for the visual appearance.", asks=None),
    UseTag("motion", "Motion", "#38bdf8", "A reference or guide for movement.", asks=None),
    UseTag("source", "Source", "#64748b", "Material to use from a source range.", asks="range"),
    UseTag("mask", "Mask", "#f97316", "A mask identifying the area to edit.", asks=None),
    UseTag("voice", "Voice", "#14b8a6", "The voice or audio performance.", asks=None),
    UseTag("layout", "Layout", "#6366f1", "A guide for composition and placement.", asks=None),
)


def _use_record(row: Mapping[str, Any], path: str) -> UseTag:
    for field in ("label", "colour", "description"):
        if not isinstance(row.get(field), str):
            raise ValueError(f"{path}.{field} must be a string")
    for field in ("label", "colour"):
        if not row[field].strip():
            raise ValueError(f"{path}.{field} must be non-empty")
    if "asks" not in row or row["asks"] not in (None, "at", "range", "for"):
        raise ValueError(f"{path}.asks must be null, at, range or for")
    return UseTag(
        id=row["id"],
        label=row["label"],
        colour=row["colour"],
        asks=row["asks"],
        description=row["description"],
    )


def load_use_vocabulary(
    meta: Mapping[str, Any] | None = None,
    *,
    packs: Iterable[PackDefinition] | None = None,
    project_root: str | Path = REPO_ROOT,
) -> Mapping[str, UseTag]:
    """Return records keyed by use ID; pass the timeline's meta when present."""
    return load_timeline_vocabulary(
        "use_tags", _BUILTINS, _use_record, meta=meta, packs=packs, project_root=project_root,
    )


def check_input_use(
    entry: Mapping[str, Any],
    vocabulary: Mapping[str, UseTag],
    *,
    path: str = "input",
) -> list[str]:
    """Check a shot-plan input's use at the write boundary.

    An unknown unprefixed tag is refused. A well-formed extension ID is
    permitted even without a declaration; there is then no known field to
    ask for. Return advisory messages (not errors) for missing asked-for
    fields. The shot-plan validator owns the types and values of those fields.
    """
    if "use" not in entry:
        return []
    tag = entry["use"]
    if not isinstance(tag, str):
        raise ValueError(f"{path}.use must be a string")
    record = vocabulary.get(tag)
    if record is None:
        if not _CUSTOM_ID.fullmatch(tag):
            raise ValueError(f"{path}.use {tag!r} is unknown; use a built-in or x- extension ID")
        return []
    if record.asks is not None and record.asks not in entry:
        return [f"{path}: use {tag!r} asks for {record.asks!r}"]
    return []
