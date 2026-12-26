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
    "placement_key",
    "land",
    "INVALID_DESTINATION",
    "PROMOTE_NEEDS_VARIANT_OF",
    "UNKNOWN_GENERATION",
    "UNKNOWN_VARIANT",
    "OTHER_PROJECT",
    "DESTINATION_UNSUPPORTED_FOR_MODE",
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

# A route that cannot apply a destination at all. The exact-text speech route
# (``generate.audio(mode='tts')``) has no generation lineage to append to and
# no timeline placement, so a destination there is refused by name instead of
# being resolved and dropped.
DESTINATION_UNSUPPORTED_FOR_MODE = "destination_unsupported_for_mode"

# Timeline refusals (G3). Same stable codes and the same exception family as the
# lineage refusals above; G6 sets their final wording.
UNKNOWN_TIMELINE = "unknown_timeline"
UNKNOWN_TRACK = "unknown_track"
TRACK_KIND_MISMATCH = "track_kind_mismatch"
INACTIVE_TRACK = "inactive_track"
TIME_OUT_OF_RANGE = "time_out_of_range"
SINGLE_OUTPUT_REQUIRED = "single_output_required"

# Timeline-step outcomes in the ``destination`` result block (G4). ``placed``
# means the clip is on the committed head; ``failed`` keeps the generation and
# names the exact retry; ``not_requested`` means the request named no timeline.
TIMELINE_PLACED = "placed"
TIMELINE_FAILED = "failed"
TIMELINE_NOT_REQUESTED = "not_requested"

# The timeline step cannot be taken: the settled task carries no published
# variant, or the settled output does not say how long it runs.
GENERATION_RESULT_MISSING = "generation_result_missing"
UNKNOWN_OUTPUT_DURATION = "unknown_output_duration"
TIMELINE_EDIT_FAILED = "timeline_edit_failed"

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
            "destination must be a JSON object with any of 'variant_of', 'primary' or "
            "'timeline'",
            details={"code": INVALID_DESTINATION},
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
            "primary='promote' needs a generation to promote; add 'variant_of' naming it",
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
            f"{operation} failed: {message or 'no data returned'}"
        )
    return data


def _requested_variant(variant_of: Any) -> tuple[str, str | None]:
    """Return ``(generation_id, variant_id)``; ``variant_id`` is ``None`` for a
    bare generation id, which resolves to that generation's primary variant."""
    if isinstance(variant_of, str):
        if not variant_of.strip():
            raise CapabilityValidationError(
                "variant_of must name a generation; pass a generation id or "
                "{generation_id, variant_id}",
                details={"code": INVALID_DESTINATION},
            )
        return variant_of, None
    if not isinstance(variant_of, Mapping):
        raise CapabilityValidationError(
            f"variant_of must be a generation id or {{generation_id, variant_id}}, "
            f"not {variant_of!r}",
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


def _variant_is_primary(row: Mapping[str, Any]) -> bool:
    """Whether one variant resource is its generation's primary result.

    The Runtime records the flag in the variant's ``metadata``; a resource that
    carries it (or the ordinal) at the top level is honoured too.
    """
    metadata = row.get("metadata")
    if isinstance(metadata, Mapping) and metadata.get("is_primary") is True:
        return True
    return row.get("is_primary") is True or row.get("ordinal") == 0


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
            "primary='promote' needs a generation to promote; add 'variant_of' naming it",
            details={"code": PROMOTE_NEEDS_VARIANT_OF},
        )
    if client is None:
        raise CapabilityPreconditionError(
            "variant generation needs a running Astrid; start it and retry"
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
            f"generation {generation_id!r} was not found; run "
            f"'astrid generate list --project {project}' to see this project's generations",
            details={"code": UNKNOWN_GENERATION},
        ) from error
    if not isinstance(generation, Mapping):
        raise CapabilityPreconditionError(
            f"generation {generation_id!r} could not be read; run "
            f"'astrid generate list --project {project}' to see this project's generations")
    owner = generation.get("project_id")
    if not isinstance(owner, str) or not owner:
        raise CapabilityPreconditionError(
            f"generation {generation_id!r} could not be read; run "
            f"'astrid generate list --project {project}' to see this project's generations")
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
            f"generation {generation_id!r} belongs to a different project; pass the project "
            f"that owns it, not {project!r}",
            details={"code": OTHER_PROJECT},
        )
    version = generation.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise CapabilityPreconditionError(
            f"generation {generation_id!r} could not be read; run "
            f"'astrid generate inspect {generation_id}' and retry")
    try:
        page = _domain_result_data(
            variants(project, generation_id), operation="generation variant lookup"
        )
    except CapabilityPreconditionError as error:
        raise CapabilityPreconditionError(
            f"could not read the variants of generation {generation_id!r}; run "
            f"'astrid generate inspect {generation_id}' and retry",
            details={"code": UNKNOWN_VARIANT},
        ) from error
    rows = page[0] if isinstance(page, (list, tuple)) and len(page) == 2 else page
    if not isinstance(rows, (list, tuple)):
        raise CapabilityPreconditionError(
            f"could not read the variants of generation {generation_id!r}; run "
            f"'astrid generate inspect {generation_id}' and retry")
    if requested_variant_id is None:
        source = next(
            (row for row in rows if isinstance(row, Mapping) and _variant_is_primary(row)),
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
            f"generation {generation_id!r} has no variant "
            f"{requested_variant_id or 'primary'!r}; run "
            f"'astrid generate inspect {generation_id}' to list its variants",
            details={"code": UNKNOWN_VARIANT},
        )
    if source.get("generation_id") not in (None, generation_id):
        raise CapabilityPreconditionError(
            f"variant {requested_variant_id!r} belongs to generation "
            f"{source.get('generation_id')!r}, not {generation_id!r}")
    source_object_id = source.get("object_id")
    if not isinstance(source_object_id, str) or not _OBJECT_ID.fullmatch(source_object_id):
        raise CapabilityPreconditionError(
            f"variant {requested_variant_id or 'primary'!r} of generation {generation_id!r} "
            f"has no saved media to place; choose a variant that has one")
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
            f"a timeline destination places exactly one output; this request asks for "
            f"{output_count}; ask for one output",
            details={"code": SINGLE_OUTPUT_REQUIRED},
        )
    if client is None:
        raise CapabilityPreconditionError(
            "placing on a timeline needs a running Astrid; start it and retry"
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
            f"timeline {timeline!r} was not found in project {project!r}; run "
            f"'astrid timeline list' to see its timelines",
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
            f"track {track!r} on timeline {timeline!r} does not carry {expected} output; "
            f"pick a track that takes {expected} output",
            details={"code": TRACK_KIND_MISMATCH},
        )
    if not active(lane):
        raise CapabilityPreconditionError(
            f"track {track!r} on timeline {timeline!r} is not active; use an active track",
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


def placement_key(task_id: str) -> str:
    """The one idempotency key the timeline step of *task_id* is placed under."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise CapabilityValidationError(
            "a timeline placement needs the settled task id; pass the TASK_ID that generate "
            "reported",
            details={"code": INVALID_DESTINATION},
        )
    # The Runtime's idempotency-key grammar admits only ``[A-Za-z0-9._~-]``, so
    # the task identity is joined with ``-`` rather than a colon.
    return "generate-destination-" + task_id


def _error_code(error: BaseException) -> str:
    """The stable refusal code a typed destination failure carries."""
    from astrid.sdk.timeline._common import TimelineEditError

    details = getattr(error, "details", None)
    code = details.get("code") if isinstance(details, Mapping) else None
    if isinstance(code, str) and code:
        return code
    return TIMELINE_EDIT_FAILED


def _task_resource(client: Any, task_id: str) -> Mapping[str, Any]:
    """Read one admitted task, result included, through the Runtime client."""
    tasks = getattr(client, "tasks", None)
    show = getattr(tasks, "show", None)
    if not callable(show):
        raise CapabilityPreconditionError(
            "placing on a timeline needs a running Astrid; start it and retry")
    task = _domain_result_data(show(task_id), operation="task readback")
    if isinstance(task, Mapping) and isinstance(task.get("task"), Mapping):
        # Some transports wrap the task resource; unwrap it once, keeping the
        # run that owns it, which is where the project of the placement lives.
        run = task.get("run")
        task = dict(task["task"])
        if not isinstance(task.get("project_id"), str) and isinstance(run, Mapping):
            task["project_id"] = run.get("project_id")
    if not isinstance(task, Mapping):
        raise CapabilityPreconditionError(
            f"task {task_id!r} could not be read; check the id and retry")
    return task


def _task_value(task: Mapping[str, Any], name: str) -> Any:
    """One task field, for either a mapping or a typed task resource."""
    if isinstance(task, Mapping):
        return task.get(name)
    return getattr(task, name, None)


def _settled_variant(task: Mapping[str, Any]) -> dict[str, Any] | None:
    """The published variant of a settled generation task, or ``None``.

    ``generation.variant.append`` reports one appended variant; the first
    ``generation.publish_v1`` selector reports the new generation's primary
    variant (Runtime ``store.py``: the settlement result carries exactly one of
    the two).
    """
    result = _task_value(task, "result")
    result = result if isinstance(result, Mapping) else {}
    appended = result.get("generation_variant")
    if isinstance(appended, Mapping) and isinstance(appended.get("variant_id"), str):
        metadata = appended.get("metadata")
        policy = metadata.get("primary_policy") if isinstance(metadata, Mapping) else None
        primary = policy if policy in {"preserve", "promote"} else "promote"
        return {
            "generation_id": appended.get("generation_id"),
            "variant_id": appended["variant_id"],
            "primary": primary,
        }
    published = result.get("generation_publish_v1")
    publications = published.get("publications") if isinstance(published, Mapping) else None
    for publication in publications if isinstance(publications, list) else ():
        variants = publication.get("variants") if isinstance(publication, Mapping) else None
        first = variants[0] if isinstance(variants, list) and variants else None
        if isinstance(first, Mapping) and isinstance(first.get("variant_id"), str):
            # A new generation's first variant is its primary one.
            return {
                "generation_id": first.get("generation_id"),
                "variant_id": first["variant_id"],
                "primary": "promote",
            }
    return None


def _settled_modality(task: Mapping[str, Any], variant: Mapping[str, Any]) -> str | None:
    """The generated modality, from the admitted intent or the settled output."""
    intent = _task_value(task, "generation_intent")
    intent = intent if isinstance(intent, Mapping) else {}
    modality = intent.get("modality")
    if isinstance(modality, str) and modality in {"image", "video", "audio"}:
        return modality
    spec = _task_value(task, "spec")
    spec = spec.get("spec") if isinstance(spec, Mapping) else None
    intent = spec.get("generation_intent") if isinstance(spec, Mapping) else None
    modality = intent.get("modality") if isinstance(intent, Mapping) else None
    if isinstance(modality, str) and modality in {"image", "video", "audio"}:
        return modality
    generation_type = variant.get("generation_type")
    if isinstance(generation_type, str):
        for known in ("image", "video", "audio"):
            if generation_type.endswith(known):
                return known
    return None


def _pinned_selection(client: Any, project: str, variant: Mapping[str, Any],
                      object_id: str | None) -> dict[str, Any]:
    """The Runtime's own immutable selection for one settled variant.

    ``media_add`` accepts only a complete pinned selection, and that pin is what
    proves the new clip references the appended variant's exact bytes.
    """
    from astrid.sdk.timeline_media_replacement import _plain

    transport = getattr(getattr(client, "_remote", None), "_transport", None)
    if not callable(getattr(transport, "get_project_media_selection", None)):
        raise CapabilityPreconditionError(
            "placing on a timeline needs a running Astrid; start it and retry")
    selected = _plain(transport.get_project_media_selection(project, {
        "asset": variant["variant_id"],
        "generation_id": variant["generation_id"],
        "variant_id": variant["variant_id"],
    }))
    if not isinstance(selected, Mapping) or not isinstance(selected.get("object_id"), str):
        raise CapabilityValidationError(
            "the saved variant has no project media to place; run the generation again",
            details={"code": GENERATION_RESULT_MISSING},
        )
    if object_id is not None and selected["object_id"] != object_id:
        raise CapabilityValidationError(
            "the saved variant changed while it was being placed; run the generation again",
            details={"code": TIMELINE_EDIT_FAILED},
        )
    return dict(selected)


def _settled_duration(task: Mapping[str, Any], object_id: str | None) -> float | None:
    """How long the settled output runs, when the settlement says so."""
    result = _task_value(task, "result")
    result = result if isinstance(result, Mapping) else {}
    rows = result.get("outputs")
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, Mapping):
            continue
        if object_id is not None and row.get("digest") not in (object_id, None):
            continue
        duration = row.get("duration_seconds")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and duration > 0:
            return float(duration)
    return None


def _placed_clip_id(data: Any, variant_id: str) -> str | None:
    """The id one accepted timeline commit gave the placement of *variant_id*."""
    document = data.get("canonical_document") if isinstance(data, Mapping) else None
    parent = document.get("parent_revision") if isinstance(document, Mapping) else None
    payload = parent.get("payload") if isinstance(parent, Mapping) else None
    clips = payload.get("clips") if isinstance(payload, Mapping) else None
    if not isinstance(clips, list):
        config = payload.get("config") if isinstance(payload, Mapping) else None
        clips = config.get("clips") if isinstance(config, Mapping) else None
    for clip in clips if isinstance(clips, list) else ():
        if (isinstance(clip, Mapping) and clip.get("asset") == variant_id
                and isinstance(clip.get("id"), str)):
            return clip["id"]
    return None


def _retry_command(task_id: str, timeline: str, track: str, at: Any) -> str:
    """The exact command that retries only the timeline step of *task_id*."""
    return (
        f"astrid generate land {task_id} --timeline {timeline} --track {track} --at {at}"
    )


def _timeline_block() -> dict[str, Any]:
    return {
        "status": TIMELINE_NOT_REQUESTED,
        "clip_id": None,
        "revision_id": None,
        "reason": None,
        "retry": None,
    }


def land(
    client: Any,
    task_id: str,
    destination: Destination | Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Apply a settled ``generate`` call's timeline part, once, and report it.

    Plan 37 (G4). The generation itself is never rolled back here: the append
    or publication already committed atomically with the output in the Runtime
    settlement transaction. This function reads the settled task's published
    variant, places it on the named track and time through the timeline pack's
    existing media add, and returns the ``destination`` result block —
    ``{variant: {generation_id, variant_id, primary}, timeline: {status,
    clip_id, revision_id, reason, retry}}``.

    The placement is idempotent per task: it always uses
    :func:`placement_key`, so a second ``land`` of the same task replays the
    first accepted commit instead of adding a second clip, and an unknown
    outcome keeps the session's flight for the next call to resend.

    A refused or conflicting timeline commit leaves ``status`` ``failed``,
    carries the timeline error code as ``reason`` and the exact retry command,
    and still reports the variant the generation kept.
    """
    parsed = destination if isinstance(destination, Destination) else parse(destination)
    task = _task_resource(client, task_id)
    variant = _settled_variant(task)
    block = {"variant": variant, "timeline": _timeline_block()}
    if parsed.timeline is None:
        return block
    timeline = str(parsed.timeline["timeline"])
    track = str(parsed.timeline["track"])
    at = parsed.timeline["at"]
    block["timeline"].update(status=TIMELINE_FAILED, retry=_retry_command(task_id, timeline, track, at))
    project = _task_value(task, "project_id")
    if variant is None or not isinstance(variant.get("variant_id"), str):
        block["timeline"]["reason"] = GENERATION_RESULT_MISSING
        return block
    if not isinstance(project, str) or not project:
        block["timeline"]["reason"] = INVALID_DESTINATION
        return block
    settled = _task_value(task, "result")
    settled = settled if isinstance(settled, Mapping) else {}
    raw_variant = settled.get("generation_variant")
    object_id = raw_variant.get("object_id") if isinstance(raw_variant, Mapping) else None
    modality = _settled_modality(task, variant)
    try:
        if modality is None:
            raise CapabilityValidationError(
                "the settled task did not record what it generated; run the generation again",
                details={"code": GENERATION_RESULT_MISSING},
            )
        resolved = preflight_timeline(client, project, parsed, modality=modality, output_count=1)
    except (CapabilityValidationError, CapabilityPreconditionError) as error:
        block["timeline"]["reason"] = _error_code(error)
        return block
    length = resolved.length
    if length is None:
        length = _settled_duration(task, object_id)
    if length is None:
        block["timeline"]["reason"] = UNKNOWN_OUTPUT_DURATION
        return block

    from astrid.sdk.timeline._common import TimelineEditError
    from astrid.sdk.timeline.sync import TimelineSession

    try:
        session = TimelineSession.open(project, timeline, client=client)
        placed = session.add_media(
            source=_pinned_selection(client, project, variant, object_id),
            on=resolved.at,
            duration=length,
            track=track,
            idempotency_key=placement_key(task_id),
            create_track=False,
        )
    except (CapabilityValidationError, CapabilityPreconditionError, TimelineEditError, ValueError) as error:
        block["timeline"]["reason"] = _error_code(error)
        return block
    data = placed.get("data") if isinstance(placed, Mapping) else None
    status = data.get("status") if isinstance(data, Mapping) else None
    if status not in {"accepted", "merged", "rebased"}:
        block["timeline"]["reason"] = (
            (data.get("reason") or data.get("status")) if isinstance(data, Mapping) else TIMELINE_EDIT_FAILED
        )
        return block
    block["timeline"].update(
        status=TIMELINE_PLACED,
        clip_id=_placed_clip_id(data, variant["variant_id"]),
        revision_id=data.get("accepted_revision_id"),
        reason=None,
        retry=None,
    )
    return block
