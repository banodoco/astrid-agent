"""Typed generation destination — where a result lands, said in the request.

Plan 37 (G2, G3). One optional ``destination`` block on the generate request
carries lineage (``variant_of``), promotion (``primary``) and timeline placement
in a single call. This module owns that value, its JSON schema, and their
resolution against the Runtime: :func:`resolve_variant` for the lineage (G2) and
the read-only :func:`preflight_timeline` for the timeline part (G3).

The SDK/CLI wiring lands later (G4); the older top-level ``variant_of`` /
``primary`` prompt controls stay in :mod:`astrid.sdk.invocation` until G4
deletes them, so nothing here is imported by the live path yet.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Mapping

import jsonschema

from astrid.sdk.exceptions import CapabilityPreconditionError, CapabilityValidationError

__all__ = [
    "SCHEMA_VERSION",
    "SCHEMA",
    "Destination",
    "TimelinePreflight",
    "parse",
    "resolve_variant",
    "preflight_timeline",
    "INVALID_DESTINATION",
    "PROMOTE_NEEDS_VARIANT_OF",
    "UNKNOWN_GENERATION",
    "UNKNOWN_VARIANT",
    "OTHER_PROJECT",
    "UNKNOWN_TIMELINE",
    "UNKNOWN_TRACK",
    "TRACK_KIND_MISMATCH",
    "INACTIVE_TRACK",
    "TIME_OUT_OF_RANGE",
    "SINGLE_OUTPUT_REQUIRED",
]

SCHEMA_VERSION = 1

# Stable refusal codes. G6 sets the final wording of the messages; callers may
# already branch on these values.
INVALID_DESTINATION = "invalid_destination"
PROMOTE_NEEDS_VARIANT_OF = "promote_needs_variant_of"
UNKNOWN_GENERATION = "unknown_generation"
UNKNOWN_VARIANT = "unknown_variant"
OTHER_PROJECT = "other_project"

# Timeline refusals (G3). Same stable codes and the same exception family as the
# lineage refusals above; G6 sets their final wording.
UNKNOWN_TIMELINE = "unknown_timeline"
UNKNOWN_TRACK = "unknown_track"
TRACK_KIND_MISMATCH = "track_kind_mismatch"
INACTIVE_TRACK = "inactive_track"
TIME_OUT_OF_RANGE = "time_out_of_range"
SINGLE_OUTPUT_REQUIRED = "single_output_required"

_OBJECT_ID = re.compile(r"sha256:[0-9a-f]{64}")

SCHEMA: dict[str, Any] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "astrid://generation/destination",
    "title": "generation destination",
    "version": SCHEMA_VERSION,
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "variant_of": {
            "oneOf": [
                {"type": "string", "minLength": 1},
                {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["generation_id", "variant_id"],
                    "properties": {
                        "generation_id": {"type": "string", "minLength": 1},
                        "variant_id": {"type": "string", "minLength": 1},
                    },
                },
            ]
        },
        "primary": {"enum": ["preserve", "promote"]},
        "timeline": {
            "type": "object",
            "additionalProperties": False,
            "required": ["timeline", "track", "at"],
            "properties": {
                "timeline": {"type": "string", "minLength": 1},
                "track": {"type": "string", "minLength": 1},
                "at": {"oneOf": [{"type": "number"}, {"const": "end"}]},
                "for": {"type": "number", "exclusiveMinimum": 0},
            },
        },
    },
}


@dataclass(frozen=True)
class Destination:
    """One typed destination: lineage, promotion and optional placement.

    Every field is optional. ``variant_of`` is either a bare generation id
    (``str``, resolved to that generation's primary variant) or an explicit
    ``{"generation_id", "variant_id"}`` mapping.
    """

    variant_of: str | Mapping[str, str] | None = None
    primary: str = "preserve"
    timeline: Mapping[str, Any] | None = None


def parse(value: Any) -> Destination:
    """Validate an arbitrary ``destination`` value against :data:`SCHEMA`."""
    if not isinstance(value, Mapping):
        raise CapabilityValidationError(
            "destination must be an object", details={"code": INVALID_DESTINATION}
        )
    try:
        jsonschema.validate(instance=dict(value), schema=SCHEMA)
    except jsonschema.ValidationError as error:
        raise CapabilityValidationError(
            f"invalid destination: {error.message}",
            details={"code": INVALID_DESTINATION},
        ) from error
    variant_of = value.get("variant_of")
    primary = value.get("primary", "preserve")
    if primary == "promote" and variant_of is None:
        raise CapabilityValidationError(
            "primary='promote' requires variant_of",
            details={"code": PROMOTE_NEEDS_VARIANT_OF},
        )
    timeline = value.get("timeline")
    return Destination(
        variant_of=variant_of,
        primary=primary,
        timeline=dict(timeline) if timeline is not None else None,
    )


def _domain_result_data(result: Any, *, operation: str) -> Any:
    """Unwrap a Runtime DomainResult at the destination boundary.

    Mirrors the admission-boundary unwrap in ``astrid.sdk.invocation``; G4
    collapses the two once the top-level controls are gone.
    """
    if isinstance(result, Mapping):
        ok = result.get("ok")
        data = result.get("data")
        error = result.get("error")
    else:
        ok = getattr(result, "ok", None)
        data = getattr(result, "data", None)
        error = getattr(result, "error", None)
    if ok is not True:
        message = getattr(error, "message", None)
        if message is None and isinstance(error, Mapping):
            message = error.get("message")
        raise CapabilityPreconditionError(
            f"{operation} failed: {message or 'Runtime returned no data'}"
        )
    return data


def _requested_variant(variant_of: Any) -> tuple[str, str | None]:
    """Return ``(generation_id, variant_id)``; ``variant_id`` is ``None`` for a
    bare generation id, which resolves to that generation's primary variant."""
    if isinstance(variant_of, str):
        if not variant_of.strip():
            raise CapabilityValidationError(
                "variant_of must name a generation", details={"code": INVALID_DESTINATION}
            )
        return variant_of, None
    if not isinstance(variant_of, Mapping):
        raise CapabilityValidationError(
            "variant_of must be a generation id or {generation_id, variant_id}",
            details={"code": INVALID_DESTINATION},
        )
    generation_id = variant_of.get("generation_id")
    variant_id = variant_of.get("variant_id")
    if not isinstance(generation_id, str) or not generation_id.strip():
        raise CapabilityValidationError(
            "variant_of.generation_id must be a non-empty string",
            details={"code": INVALID_DESTINATION},
        )
    if not isinstance(variant_id, str) or not variant_id.strip():
        raise CapabilityValidationError(
            "variant_of.variant_id must be a non-empty string",
            details={"code": INVALID_DESTINATION},
        )
    return generation_id, variant_id


def resolve_variant(
    client: Any | None, project: str | None, destination: Destination | None
) -> dict[str, Any] | None:
    """Resolve and authorize a ``destination``'s lineage against the Runtime.

    Returns the publication context the settlement effect consumes, or ``None``
    when the destination names no lineage (nothing to publish).
    """
    if destination is None:
        return None
    if destination.primary not in {"preserve", "promote"}:
        raise CapabilityValidationError(
            "primary must be 'preserve' or 'promote'", details={"code": INVALID_DESTINATION}
        )
    variant_of = destination.variant_of
    if variant_of is None:
        if destination.primary == "preserve":
            return None
        raise CapabilityValidationError(
            "primary='promote' requires variant_of",
            details={"code": PROMOTE_NEEDS_VARIANT_OF},
        )
    if client is None:
        raise CapabilityPreconditionError(
            "variant generation requests require a connected Runtime client"
        )
    generation_id, requested_variant_id = _requested_variant(variant_of)
    generations = getattr(client, "generations", None)
    show = getattr(generations, "show", None)
    variants = getattr(generations, "variants", None)
    if not callable(show) or not callable(variants):
        raise CapabilityPreconditionError(
            "connected Runtime client does not expose generation variant reads"
        )
    try:
        generation = _domain_result_data(
            show(project, generation_id), operation="generation lookup"
        )
    except CapabilityPreconditionError as error:
        raise CapabilityPreconditionError(
            f"generation {generation_id!r} was not found",
            details={"code": UNKNOWN_GENERATION},
        ) from error
    if not isinstance(generation, Mapping):
        raise CapabilityPreconditionError("generation lookup returned an invalid resource")
    owner = generation.get("project_id")
    if not isinstance(owner, str) or not owner:
        raise CapabilityPreconditionError("generation lookup returned no project owner")
    owner_matches = owner == project
    if not owner_matches:
        projects = getattr(client, "projects", None)
        project_show = getattr(projects, "show", None)
        if callable(project_show):
            project_row = _domain_result_data(project_show(project), operation="project lookup")
            if isinstance(project_row, Mapping):
                owner_matches = owner in {
                    project_row.get("project_id"),
                    project_row.get("id"),
                    project_row.get("slug"),
                }
    if not owner_matches:
        raise CapabilityPreconditionError(
            "variant generation source belongs to a different project",
            details={"code": OTHER_PROJECT},
        )
    version = generation.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise CapabilityPreconditionError("generation lookup returned no valid current version")
    try:
        page = _domain_result_data(
            variants(project, generation_id), operation="generation variant lookup"
        )
    except CapabilityPreconditionError as error:
        raise CapabilityPreconditionError(
            f"generation variant lookup for {generation_id!r} failed",
            details={"code": UNKNOWN_VARIANT},
        ) from error
    rows = page[0] if isinstance(page, (list, tuple)) and len(page) == 2 else page
    if not isinstance(rows, (list, tuple)):
        raise CapabilityPreconditionError("generation variant lookup returned an invalid page")
    if requested_variant_id is None:
        source = next(
            (
                row
                for row in rows
                if isinstance(row, Mapping)
                and (row.get("is_primary") is True or row.get("ordinal") == 0)
            ),
            None,
        )
    else:
        source = next(
            (
                row
                for row in rows
                if isinstance(row, Mapping) and row.get("variant_id") == requested_variant_id
            ),
            None,
        )
    if source is None:
        raise CapabilityPreconditionError(
            f"generation variant {requested_variant_id or 'primary'!r} was not found",
            details={"code": UNKNOWN_VARIANT},
        )
    if source.get("generation_id") not in (None, generation_id):
        raise CapabilityPreconditionError("generation variant belongs to a different generation")
    source_object_id = source.get("object_id")
    if not isinstance(source_object_id, str) or not _OBJECT_ID.fullmatch(source_object_id):
        raise CapabilityPreconditionError(
            "variant_of must reference a generation variant with a managed object"
        )
    return {
        "generation_id": generation_id,
        "expected_version": version,
        "source_variant_id": source["variant_id"],
        "source_object_id": source_object_id,
        "primary_policy": destination.primary,
    }


@dataclass(frozen=True)
class TimelinePreflight:
    """What :func:`preflight_timeline` resolved, before anything was admitted.

    ``at`` is the start in timeline seconds, with ``"end"`` already resolved to
    the named track's end. ``length`` is the hold in seconds, or ``None`` for
    video and audio, whose hold is the settled output's own duration.
    """

    at: float
    length: float | None


def _clip_end_seconds(clip: Any) -> float | None:
    """A clip's end in timeline seconds, or ``None`` when its timing is unusable."""
    from astrid.core.timeline.duration import clip_timeline_duration

    if not isinstance(clip, Mapping):
        return None
    try:
        return float(clip.get("at", 0)) + clip_timeline_duration(clip)
    except (TypeError, ValueError):
        return None


def _extent_seconds(clips: Any, track: str | None = None) -> float:
    """The latest end among ``clips`` (all tracks, or just ``track``), floored at 0."""
    ends = []
    for clip in clips if isinstance(clips, (list, tuple)) else ():
        if track is not None and (not isinstance(clip, Mapping) or clip.get("track") != track):
            continue
        end = _clip_end_seconds(clip)
        if end is not None:
            ends.append(end)
    return max(ends, default=0.0)


def preflight_timeline(
    client: Any | None,
    project: str | None,
    destination: Destination | None,
    *,
    modality: str,
    output_count: int,
) -> TimelinePreflight | None:
    """Check a ``destination``'s timeline part against the current head, read-only.

    Plan 37 (G3). Opens the named timeline once, projects its current bundle
    through the same :class:`~astrid.sdk.timeline._command_state.State` view
    ``media_add.add_media`` uses, and refuses with a stable code before any task
    exists: nothing is admitted, no outbox row is written and nothing is
    committed. Returns ``None`` when the destination names no timeline, and
    otherwise the resolved start and the hold's default length.
    """
    if destination is None or destination.timeline is None:
        return None
    if output_count != 1:
        raise CapabilityPreconditionError(
            f"a timeline destination places exactly one output; this request has {output_count}",
            details={"code": SINGLE_OUTPUT_REQUIRED},
        )
    if client is None:
        raise CapabilityPreconditionError(
            "timeline destinations require a connected Runtime client"
        )
    timeline = destination.timeline["timeline"]
    track = destination.timeline["track"]
    at = destination.timeline["at"]
    hold = destination.timeline.get("for")

    from astrid.sdk.timeline._command_state import State
    from astrid.sdk.timeline._common import TimelineEditError
    from astrid.sdk.timeline._recording import active
    from astrid.sdk.timeline.native_auto_placement import COMPLETION_SECONDS
    from astrid.sdk.timeline.sync import TimelineSession

    try:
        session = TimelineSession.open(project, timeline, client=client)
    except TimelineEditError as error:
        raise CapabilityPreconditionError(
            f"timeline {timeline!r} was not found in project {project!r}",
            details={"code": UNKNOWN_TIMELINE},
        ) from error
    with session.outbox.locked():
        state = session._state()
    view = State(session._bundle(state))

    lane = view.entity("parent/track:" + track, optional=True)
    if lane is None:
        known = ", ".join(row["id"] for row in view.collection("parent", "track")
                          if isinstance(row, Mapping) and isinstance(row.get("id"), str))
        raise CapabilityPreconditionError(
            f"track {track!r} does not exist on timeline {timeline!r}; "
            f"its tracks are {known or 'none'}",
            details={"code": UNKNOWN_TRACK},
        )
    kind = str(modality).split("/", 1)[0]
    expected = "audio" if kind == "audio" else "visual"
    if lane.get("kind") != expected or lane.get("role", "output") != "output":
        raise CapabilityPreconditionError(
            f"track {track!r} is not an {expected} output track on timeline {timeline!r}",
            details={"code": TRACK_KIND_MISMATCH},
        )
    if not active(lane):
        raise CapabilityPreconditionError(
            f"track {track!r} on timeline {timeline!r} is not active",
            details={"code": INACTIVE_TRACK},
        )

    clips = view.collection("parent", "clip")
    end = _extent_seconds(clips)
    if at == "end":
        resolved = _extent_seconds(clips, track)
    elif isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        resolved = None
    else:
        resolved = float(at)
    if resolved is None or resolved < 0 or resolved > end:
        raise CapabilityPreconditionError(
            f"start {at!r} is outside timeline {timeline!r}, which ends at {end:g} s; "
            f"use 0 to {end:g} s, or 'end' for the end of track {track!r}",
            details={"code": TIME_OUT_OF_RANGE},
        )
    if hold is not None:
        length: float | None = float(hold)
    elif kind == "image":
        length = float(COMPLETION_SECONDS)
    else:
        length = None
    return TimelinePreflight(at=resolved, length=length)
