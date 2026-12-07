"""Timeline row statuses and their guarded occurrence edits."""
from __future__ import annotations

from astrid.core.timeline.astrid_ns import STATUS_KEY

from ._common import TimelineEditError


def validate_status(bundle, status):
    from astrid.core.timeline.status_vocabulary import load_status_vocabulary

    meta = bundle.get("parent", {}).get("config", {}).get("meta")
    try:
        statuses = load_status_vocabulary(meta)
    except ValueError as exc:
        raise TimelineEditError(str(exc)) from exc
    if not isinstance(status, str) or status not in statuses:
        raise TimelineEditError(f"unknown status {status!r}; allowed: {', '.join(sorted(statuses))}")


def write_status(row, status):
    if status is None:
        row.pop(STATUS_KEY, None)
    else:
        row[STATUS_KEY] = status


def occurrence_status_commands(before, after):
    """Translate only status leaves on existing, identically ordered occurrences.

    All other placement edits continue through the caller's existing guards.
    """
    from ._command_state import CommandError
    from .emitter import _diff, _same

    original, requested = before.get("placements"), after.get("placements")
    if _same(original, requested) or not isinstance(original, list) or not isinstance(requested, list):
        return []
    changes = []
    try:
        _diff(original, requested, "parent", ("occurrences",), changes)
    except CommandError:
        return []  # Invalid collection identities are handled by the normal placement guard.
    if not changes or not all(
        change["op"] in ("set", "remove") and len(change["path"]) == 3
        and change["path"][1].startswith("occurrence_id:") and change["path"][-1] == STATUS_KEY
        for change in changes
    ):
        return []
    for change in changes:
        if change["op"] == "set":
            validate_status(after, change["value"])
    return [{"schema_version": 1, "op": "doc.patch", "version": "1", "select": None,
             "args": {"changes": changes}}]
