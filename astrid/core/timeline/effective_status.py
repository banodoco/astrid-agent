"""Resolve the timeline status of a clip in its placement context."""

from collections.abc import Mapping
from typing import Any

from .astrid_ns import STATUS_KEY


def effective_status(
    clip: Mapping[str, Any],
    track: Mapping[str, Any] | None = None,
    occurrence: Mapping[str, Any] | None = None,
) -> str:
    """Return the first explicit status on these validated timeline rows.

    Pass the clip's track and the particular shot occurrence being evaluated.
    A parent-timeline clip has no occurrence. Inheritance is read-only so the
    same source clip can resolve differently at each placement.
    """
    for row in (clip, track, occurrence):
        if row is not None and STATUS_KEY in row:
            return row[STATUS_KEY]
    return "output"
