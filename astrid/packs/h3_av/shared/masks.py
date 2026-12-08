"""Half-open interval arithmetic for H3 delivery permission schedules.

The H3 graph may need a larger latent context than the user asked to change.
Delivery permissions stay separate from that implementation detail; nothing
here guesses a track, region or duration.
"""

from __future__ import annotations

from typing import Iterable


class MaskScheduleError(ValueError):
    """A request cannot be represented as a safe permission schedule."""


def _interval(value: Iterable[float], *, path: str) -> tuple[float, float]:
    values = tuple(float(item) for item in value)
    if len(values) != 2 or values[0] < 0 or values[1] <= values[0]:
        raise MaskScheduleError(f"{path} must be a positive half-open interval")
    return values


def merge_intervals(intervals: Iterable[Iterable[float]]) -> list[list[float]]:
    """Merge touching/overlapping intervals without changing their meaning."""

    ordered = sorted((_interval(item, path="interval") for item in intervals), key=lambda item: item[0])
    merged: list[list[float]] = []
    for start, end in ordered:
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return merged


def interval_difference(interval: Iterable[float], covered: Iterable[Iterable[float]]) -> list[list[float]]:
    """Return portions of *interval* not covered by *covered* intervals."""

    start, end = _interval(interval, path="interval")
    cursor = start
    result: list[list[float]] = []
    for other_start, other_end in merge_intervals(covered):
        if other_end <= cursor:
            continue
        if other_start >= end:
            break
        if other_start > cursor:
            result.append([cursor, min(other_start, end)])
        cursor = max(cursor, other_end)
        if cursor >= end:
            break
    if cursor < end:
        result.append([cursor, end])
    return result


__all__ = [
    "MaskScheduleError",
    "interval_difference",
    "merge_intervals",
]
