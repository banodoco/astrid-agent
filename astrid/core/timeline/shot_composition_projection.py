"""Project one prepared shot-composition graph into renderer input.

The editor/Travel lane stores a shot as an immutable revision and places it in
the parent with an occurrence.  Renderers and inspection tools still consume
the ordinary Astrid timeline shape, so this module is the one deliberately
boring bridge between those two representations:

* the graph is validated before it is read;
* internal media, effects, text, and audio clips are copied losslessly;
* occurrence placement is applied in memory, with the same trim/speed rules
  as the timeline duration helpers;
* occurrence identity is retained in ``app.astrid_shot_composition`` rather
  than being inferred from overlapping time ranges; and
* empty children remain visible as metadata and as a bounded blank window.

It never reads or writes legacy ``pinnedShotGroups`` or ``clipType: shot``
data.  Legacy interpretation belongs exclusively to the explicit migration
module.
"""

from __future__ import annotations

import copy
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .asset_dimensions import canonicalize_asset_dimensions
from .duration import clip_timeline_duration
from .shot_composition import _validate_child_timeline, _validate_status_row, validate_shot_composition
from .validators.meta import validate_meta, validate_timeline_meta_locations

_LOGGER = logging.getLogger(__name__)


class ShotCompositionProjectionError(ValueError):
    """The canonical graph cannot be represented by a flat timeline."""

    code = "unsupported_shot_composition"


@dataclass(frozen=True)
class ShotCompositionProjection:
    """Detached renderer-facing projection and its occurrence proof."""

    config: Mapping[str, Any]
    registry: Mapping[str, Any]
    occurrences: tuple[Mapping[str, Any], ...]
    outputs: tuple[Mapping[str, Any], ...]
    graph: Mapping[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {
            "config": copy.deepcopy(dict(self.config)),
            "registry": copy.deepcopy(dict(self.registry)),
            "occurrences": copy.deepcopy(list(self.occurrences)),
            "outputs": copy.deepcopy(list(self.outputs)),
            "graph": copy.deepcopy(dict(self.graph)),
        }


def _mapping(value: Any, path: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ShotCompositionProjectionError(f"{path} must be an object")
    return value


def _validate_meta_on_rows(rows: Any, *, path: str) -> None:
    """Validate meta only on this named row collection; never descend opaquely."""
    if not isinstance(rows, list):
        return
    for index, row in enumerate(rows):
        if isinstance(row, Mapping) and "meta" in row:
            validate_meta(row["meta"], path=f"{path}[{index}].meta")


def _validate_registry_asset_meta(registry: Any, *, path: str) -> None:
    if not isinstance(registry, Mapping):
        return
    assets = registry.get("assets")
    if not isinstance(assets, Mapping):
        return
    for asset_id, entry in assets.items():
        if isinstance(entry, Mapping) and "meta" in entry:
            validate_meta(entry["meta"], path=f"{path}.assets[{asset_id!r}].meta")


def _effective_parent_registry(payload: Mapping[str, Any], config: Mapping[str, Any]) -> Mapping[str, Any]:
    """Use the same single parent registry namespace as authoring validation."""
    from .parent_registry import ParentRegistryError, effective_parent_registry

    try:
        return effective_parent_registry(payload)
    except ParentRegistryError as exc:
        raise ShotCompositionProjectionError(f"parent_revision.payload.{exc}") from exc


def _number(value: Any, path: str, *, default: float | None = None) -> float:
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ShotCompositionProjectionError(f"{path} must be a number")
    result = float(value)
    if not math.isfinite(result):
        raise ShotCompositionProjectionError(f"{path} must be finite")
    return result


def _seconds(value: Any, path: str, *, default: float = 0.0) -> float:
    """Read canonical milliseconds or renderer seconds deterministically."""
    if value is None:
        return default
    raw = _number(value, path)
    return raw / 1000.0 if path.endswith("_ms") else raw


def _clip_type(raw: Mapping[str, Any]) -> str:
    value = raw.get("clipType", raw.get("clip_type", raw.get("type", "media")))
    if not isinstance(value, str) or not value:
        raise ShotCompositionProjectionError("internal timeline clip type must be a non-empty string")
    if value == "shot":
        raise ShotCompositionProjectionError(f"deeper shot nesting is unsupported: clip {raw.get('id', '?')!r} property clipType")
    return value


def _timeline_clip(raw: Mapping[str, Any], *, path: str) -> dict[str, Any]:
    """Convert canonical snake-case fields while preserving ordinary fields."""
    result = copy.deepcopy(dict(raw))
    aliases = {
        "clip_type": "clipType",
        "asset_id": "asset",
        "from_ms": "from",
        "to_ms": "to",
    }
    for source, target in aliases.items():
        if source in result and target not in result:
            value = result.pop(source)
            result[target] = value / 1000.0 if source.endswith("_ms") else value
    if "at_ms" in result and "at" not in result:
        result["at"] = _seconds(result.pop("at_ms"), f"{path}.at_ms")
    if "duration_ms" in result and "hold" not in result and "to" not in result:
        result["hold"] = _seconds(result.pop("duration_ms"), f"{path}.duration_ms")
    result["clipType"] = _clip_type(result)
    if "id" not in result or not isinstance(result.get("id"), str) or not result["id"]:
        raise ShotCompositionProjectionError(f"{path}.id must be a non-empty string")
    if "at" not in result:
        result["at"] = 0.0
    if "track" not in result or not isinstance(result.get("track"), str) or not result["track"]:
        raise ShotCompositionProjectionError(f"{path}.track must be a non-empty string")
    # Canonical clip_type is a source spelling, not an extra renderer field.
    result.pop("clip_type", None)
    return result


def _duration(clip: Mapping[str, Any], *, path: str) -> float:
    try:
        return clip_timeline_duration(clip)
    except (TypeError, ValueError) as exc:
        raise ShotCompositionProjectionError(f"{path} has invalid timing: {exc}") from exc


def _kind_definitions(
    timeline: Mapping[str, Any],
    parent_tracks: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    """Lay child and parent lane definitions out the way the Runtime merges them.

    ``runtime_protocol.visual_seam`` flattens the child's tracks over the
    parent's (``{**child, **parent}``), so a parent definition wins a lane-id
    collision and its declared kind classifies the colliding clip; otherwise
    the child's declaration is carried (audio compile contract, media-specific
    occurrence timing). The Runtime is authoritative for this collision.
    """
    return [*parent_tracks, *timeline.get("tracks", [])]


def _audio_clip(
    clip: Mapping[str, Any],
    *,
    track_definitions: Sequence[Mapping[str, Any]],
    revision: Mapping[str, Any],
) -> bool:
    """Use declared track kind first, then explicit clip or asset media kind."""
    track_id = clip.get("track")
    track = next(
        (row for row in track_definitions if isinstance(row, Mapping) and row.get("id") == track_id),
        {},
    )
    track_kind = track.get("kind") if isinstance(track, Mapping) else None
    if track_kind in {"audio", "visual"}:
        return track_kind == "audio"
    clip_type = clip.get("clipType", clip.get("clip_type", clip.get("type")))
    if isinstance(clip_type, str) and clip_type.lower() == "audio":
        return True

    asset_id = clip.get("asset", clip.get("asset_id"))
    assets: list[tuple[Any, Mapping[str, Any]]] = []
    revision_assets = revision.get("assets")
    if isinstance(revision_assets, list):
        assets.extend(
            (row.get("asset_id"), row)
            for row in revision_assets
            if isinstance(row, Mapping)
        )
    internal = revision.get("internal_timeline_revision")
    internal = internal if isinstance(internal, Mapping) else {}
    timeline = internal.get("timeline")
    timeline = timeline if isinstance(timeline, Mapping) else {}
    local_registry = timeline.get("registry")
    local_registry = local_registry if isinstance(local_registry, Mapping) else {}
    local_assets = local_registry.get("assets")
    if isinstance(local_assets, Mapping) and isinstance(asset_id, str):
        entry = local_assets.get(asset_id)
        if isinstance(entry, Mapping):
            assets.append((asset_id, entry))
    for candidate_id, asset in assets:
        if candidate_id != asset_id:
            continue
        source = asset.get("source") if isinstance(asset.get("source"), Mapping) else {}
        for value in (asset.get("media_type"), asset.get("type"), asset.get("role"), source.get("media_type"), source.get("type")):
            if isinstance(value, str) and (value.strip().lower() == "audio" or value.strip().lower().startswith("audio/")):
                return True
    return False


def _source_offset_seconds(occurrence: Mapping[str, Any], *, path: str) -> float:
    value = occurrence.get("source_offset", occurrence.get("source_offset_ms", 0))
    if isinstance(value, Mapping):
        value = value.get("start", value.get("start_ms", 0))
    return _number(value, f"{path}.source_offset") / 1000.0


def _placement_speed(value: Any, *, path: str) -> float:
    """Read a numeric or rational placement playback rate."""
    if isinstance(value, Mapping):
        numerator = _number(value.get("numerator"), f"{path}.numerator")
        denominator = _number(value.get("denominator"), f"{path}.denominator")
        if denominator == 0:
            raise ShotCompositionProjectionError(f"{path}.denominator must not be zero")
        value = numerator / denominator
    result = _number(value, path, default=1.0)
    if result <= 0:
        raise ShotCompositionProjectionError(f"{path} must be positive")
    return result


def _apply_placement_transform(occurrence: Mapping[str, Any], *, path: str) -> None:
    """Refuse placement compositing that cannot be applied to the whole group."""
    transform = occurrence.get("transform")
    has_visual_geometry = isinstance(transform, Mapping) and any(
        key in transform
        for key in ("x", "y", "width", "height")
    ) or (
        isinstance(transform, Mapping)
        and any(str(key).startswith("crop") for key in transform)
    )
    has_non_default_opacity = occurrence.get("opacity") not in (None, 1) or (
        isinstance(transform, Mapping) and transform.get("opacity") not in (None, 1)
    )
    has_non_default_scale = isinstance(transform, Mapping) and transform.get("scale", 1) not in (None, 1)
    if has_visual_geometry or has_non_default_opacity or has_non_default_scale:
        key = ('opacity' if occurrence.get('opacity') not in (None, 1) else
               next(key for key, value in transform.items()
                    if (key in ('x', 'y', 'width', 'height') or str(key).startswith('crop')
                        or key in ('opacity', 'scale') and value not in (None, 1))))
        property_path = key if key == 'opacity' and occurrence.get('opacity') not in (None, 1) else 'transform.' + key
        raise ShotCompositionProjectionError(
            "Shot opacity and transforms are not supported yet. "
            "Remove them from the shot placement to render this timeline. "
            f"Occurrence {occurrence.get('occurrence_id', '?')!r} property {property_path}"
        )


def _base_parts(
    graph: Mapping[str, Any],
    *,
    base_config: Mapping[str, Any] | None,
    base_registry: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    parent = graph.get("parent_composition")
    if isinstance(parent, Mapping):
        config_value = parent.get("config", parent.get("timeline"))
        registry_value = parent.get("registry")
    else:
        config_value = None
        registry_value = None
    if config_value is None:
        config_value = base_config
    if config_value is None:
        config_value = graph.get("config", graph.get("timeline", {}))
    if registry_value is None:
        registry_value = base_registry
    if registry_value is None:
        registry_value = graph.get("registry", {"assets": {}})
    config = copy.deepcopy(dict(_mapping(config_value, "base_config")))
    registry = copy.deepcopy(dict(_mapping(registry_value, "base_registry")))
    validate_timeline_meta_locations(config, path="base_config")
    _validate_registry_asset_meta(registry, path="base_registry")
    if not isinstance(config.get("clips", []), list):
        raise ShotCompositionProjectionError("base_config.clips must be a list")
    if not isinstance(config.get("tracks", []), list):
        raise ShotCompositionProjectionError("base_config.tracks must be a list")
    return config, registry


def _add_assets(registry: dict[str, Any], revision: Mapping[str, Any]) -> None:
    assets = registry.setdefault("assets", {})
    if not isinstance(assets, dict):
        raise ShotCompositionProjectionError("registry.assets must be an object")
    for raw in revision.get("assets", []):
        asset = _mapping(raw, "shot_revision.assets[]")
        asset_id = asset.get("asset_id")
        if not isinstance(asset_id, str) or not asset_id:
            raise ShotCompositionProjectionError("shot_revision.assets[].asset_id must be a non-empty string")
        if asset_id in assets:
            continue
        digest = asset.get("digest")
        object_id = asset.get("object_id")
        entry = copy.deepcopy(dict(asset.get("source", {}))) if isinstance(asset.get("source"), Mapping) else {}
        try:
            entry = canonicalize_asset_dimensions(asset_id, entry)
        except ValueError as exc:
            raise ShotCompositionProjectionError(str(exc)) from exc
        if isinstance(object_id, str):
            entry.setdefault("media_id", object_id)
        if isinstance(digest, str):
            entry.setdefault("content_sha256", digest.removeprefix("sha256:"))
        media_type = asset.get("media_type")
        if media_type is not None and (not isinstance(media_type, str) or not media_type.strip()):
            raise ShotCompositionProjectionError(
                f"shot_revision.assets[{asset_id!r}].media_type must be a non-empty string"
            )
        normalized_media_type = media_type.strip().lower() if isinstance(media_type, str) else ""
        media_kind = next((kind for kind in ("image", "video", "audio")
                           if normalized_media_type == kind or normalized_media_type.startswith(f"{kind}/")), "unknown")
        # Runtime managed-media metadata is authoritative. Alias fields in the
        # payload or nested source are opaque and never default to video/image.
        entry["type"] = media_kind
        assets[asset_id] = entry


def _scoped_audio_track_ids(
    timelines: Sequence[tuple[str, Mapping[str, Any]]],
) -> frozenset[str]:
    """Child audio track ids declared by more than one occurrence.

    Each of those occurrences gets its own projected instance keyed by
    occurrence plus child track id (``<occurrence>~<id>``), carrying its own
    track definition, so no first-seen mute, level or status is applied to
    another use and occurrence order carries no sound meaning (Plan 136
    SWN-5, audio.md V1-V3; mirrors the App's ``occurrenceScopedAudioTrackIds``).
    """
    declared_by: dict[str, set[str]] = {}
    for occurrence_id, timeline in timelines:
        tracks = timeline.get("tracks") if isinstance(timeline, Mapping) else None
        for track in tracks if isinstance(tracks, list) else []:
            if not isinstance(track, Mapping) or track.get("kind") != "audio":
                continue
            track_id = track.get("id")
            if isinstance(track_id, str) and track_id:
                declared_by.setdefault(track_id, set()).add(occurrence_id)
    return frozenset(track_id for track_id, owners in declared_by.items() if len(owners) > 1)


def _build_track_group(
    config: dict[str, Any], timeline: Mapping[str, Any], occurrence: Mapping[str, Any],
    fallback_tracks: list[dict[str, Any]],
    *, parent_tracks: Sequence[Mapping[str, Any]] | None = None,
    scoped_audio_ids: frozenset[str] | set[str] = frozenset(),
) -> dict[str, str]:
    """Group visual tracks; share audio ids only with compatible audio tracks."""
    tracks = config.setdefault("tracks", [])
    parent_by_id = {row.get("id"): row for row in (tracks if parent_tracks is None else parent_tracks)
                    if isinstance(row, Mapping)}
    by_id = {row.get("id"): row for row in tracks if isinstance(row, Mapping)}
    shot_tracks = timeline.get("tracks", [])
    group: list[dict[str, Any]] = []
    track_ids: dict[str, str] = {}

    def add_visual(track_id: str, track: Mapping[str, Any]) -> None:
        projected_id = f"{occurrence['occurrence_id']}~{track_id}"
        track_ids[track_id] = projected_id
        projected = copy.deepcopy(dict(track))
        projected["id"] = projected_id
        if "status" in occurrence:
            projected.setdefault("status", occurrence["status"])
        app = projected.get("app")
        if not isinstance(app, dict):
            app = {}
            projected["app"] = app
        app["group"] = {"id": occurrence["occurrence_id"], "sourceTrack": track_id}
        group.append(projected)

    occurrence_status = occurrence.get("status")
    if not isinstance(occurrence_status, str) or not occurrence_status:
        occurrence_status = None

    def stamp_status(row: dict[str, Any]) -> None:
        # Effective status resolves clip > track > occurrence (126 RS1.3):
        # a child track carrying its own status keeps it; otherwise the
        # occurrence status travels on this audio instance row.
        if "status" not in row and occurrence_status is not None:
            row["status"] = occurrence_status

    for index, raw in enumerate(shot_tracks):
        track = _mapping(raw, "internal_timeline_revision.timeline.tracks[]")
        track_id = track.get("id")
        if not isinstance(track_id, str) or not track_id:
            raise ShotCompositionProjectionError("internal track id must be a non-empty string")
        if track.get("kind") != "audio":
            add_visual(track_id, track)
        elif track_id in scoped_audio_ids or (
                track_id in by_id and by_id[track_id].get("kind") != "audio"):
            # Several occurrences declare this child audio id, or a parent
            # row of another kind holds it: this occurrence gets its own
            # instance, never a shared or parent lane (audio.md V1-V3, V8c).
            projected_id = f"{occurrence['occurrence_id']}~{track_id}"
            track_ids[track_id] = projected_id
            projected = copy.deepcopy(dict(track))
            projected["id"] = projected_id
            stamp_status(projected)
            tracks.append(projected)
            by_id[projected_id] = projected
        elif track_id not in by_id:
            preceding = next((str(item.get("id")) for item in reversed(shot_tracks[:index])
                              if isinstance(item, Mapping) and item.get("id") in by_id), None)
            following = next((str(item.get("id")) for item in shot_tracks[index + 1:]
                              if isinstance(item, Mapping) and item.get("id") in by_id), None)
            if following is None:
                insert_at = len(tracks)
            elif preceding is not None:
                insert_at = next(i + 1 for i, item in enumerate(tracks) if str(item.get("id")) == preceding)
            else:
                insert_at = next((i for i, item in enumerate(tracks) if str(item.get("id")) == following), len(tracks))
            merged = copy.deepcopy(dict(track))
            stamp_status(merged)
            tracks.insert(insert_at, merged)
            by_id[track_id] = merged
        else:
            # Declared by this occurrence only, beside an existing audio row
            # of the same id (a parent lane): merge onto that bare lane, and
            # the existing definition wins, exactly as the App's
            # ``groupedTracksFor``/``projectClip`` do. Ids declared by more
            # than one occurrence were scoped above (audio.md V1-V3, V8c).
            continue

    declared_ids = {track.get("id") for track in shot_tracks}
    for raw in timeline.get("clips", []):
        clip = _mapping(raw, "internal_timeline_revision.timeline.clips[]")
        track_id = clip.get("track")
        # Match the App's fallback for legacy clips without track definitions;
        # inherited audio remains shared, and visual clips stay in their shot.
        if (isinstance(track_id, str) and track_id and track_id not in declared_ids
                and track_id not in track_ids and parent_by_id.get(track_id, {}).get("kind") != "audio"):
            add_visual(track_id, {"id": track_id, "kind": "visual", "label": track_id})

    row = occurrence.get("track")
    insert_at = next((i for i, track in enumerate(tracks) if track.get("id") == row), -1)
    if insert_at == -1:
        _LOGGER.warning(
            'shot-layering: track "%s" not found — placing occurrence "%s" at top of stack',
            row, occurrence["occurrence_id"], extra={"code": "timeline-patch/target-not-found"},
        )
        # Prepend one block after all occurrences so later fallbacks stay later.
        fallback_tracks.extend(group)
    else:
        tracks[insert_at:insert_at] = group
    return track_ids


def _occurrence_window(occurrence: Mapping[str, Any], *, path: str) -> tuple[float, float, float]:
    placement = occurrence.get("placement")
    if "at_ms" in occurrence:
        start_raw = occurrence["at_ms"]
        start_path = f"{path}.at_ms"
    elif isinstance(placement, Mapping) and "start_ms" in placement:
        start_raw = placement["start_ms"]
        start_path = f"{path}.placement.start_ms"
    else:
        start_raw = occurrence.get("at")
        start_path = f"{path}.at"
    duration_raw = occurrence.get("duration_ms", occurrence.get("duration"))
    start = _seconds(start_raw, start_path)
    duration = _seconds(duration_raw, f"{path}.duration_ms" if "duration_ms" in occurrence else f"{path}.duration", default=0.0)
    if duration < 0:
        raise ShotCompositionProjectionError(f"{path}.duration must not be negative")
    return start, start + duration, duration


def _project_clip(
    raw: Mapping[str, Any],
    *,
    occurrence: Mapping[str, Any],
    revision: Mapping[str, Any],
    occurrence_start: float,
    occurrence_end: float,
    occurrence_speed: float,
    track_definitions: Sequence[Mapping[str, Any]],
    path: str,
) -> dict[str, Any] | None:
    clip = _timeline_clip(raw, path=path)
    relative_at = _number(clip.get("at", 0), f"{path}.at", default=0.0)
    _placement_speed(occurrence_speed, path=f"{path}.occurrence_speed")
    is_audio = _audio_clip(clip, track_definitions=track_definitions, revision=revision)
    if is_audio:
        from .effective_status import effective_status

        # A merged audio lane is shared across occurrences. Resolve against
        # the authored child track (first), not that projected lane, so a
        # different shot or loose parent clip cannot change its status.
        source_track = next(
            (row for row in track_definitions
             if isinstance(row, Mapping) and row.get("id") == clip["track"]),
            None,
        )
        clip["status"] = effective_status(clip, source_track, occurrence)
    authored_child_speed = clip.get("speed")
    child_speed = _number(authored_child_speed, f"{path}.speed", default=1.0)
    effective_speed = child_speed if authored_child_speed is not None else (1.0 if is_audio else occurrence_speed)
    if effective_speed <= 0:
        raise ShotCompositionProjectionError(f"{path}.speed must be positive")
    source_duration = _duration({**clip, "speed": effective_speed}, path=path)
    absolute_at = occurrence_start + relative_at
    absolute_end = absolute_at + source_duration
    if absolute_at >= occurrence_end or absolute_end <= occurrence_start:
        return None
    clipped_end = min(absolute_end, occurrence_end)
    visible_duration = max(0.0, clipped_end - absolute_at)
    if visible_duration <= 0:
        return None
    source_from = _number(clip.get("from", 0), f"{path}.from", default=0.0)
    if "hold" in clip:
        clip["hold"] = visible_duration * effective_speed
    elif "to" in clip:
        clip["to"] = source_from + visible_duration * effective_speed
    clip["at"] = absolute_at
    # Linked audio takes the occurrence source offset on the source clock, as
    # picture does (Plan 136 SWN-5, audio.md rule 1 and V5; audio compile
    # contract decision 3). Occurrence speed stays metadata for audio.
    source_offset = _source_offset_seconds(occurrence, path=path)
    if "from" in clip or "to" in clip or source_offset:
        clip["from"] = source_from + source_offset
    if "to" in clip:
        clip["to"] += source_offset
    if authored_child_speed is not None:
        clip["speed"] = effective_speed
    elif not is_audio and effective_speed != 1:
        clip["speed"] = effective_speed
    else:
        clip.pop("speed", None)
    original_id = str(clip["id"])
    occurrence_id = occurrence["occurrence_id"]
    clip["id"] = f"{occurrence_id}:{original_id}"
    clip["shot_id"] = revision["shot_id"]
    clip["shot_occurrence_id"] = occurrence_id
    name = occurrence.get("name")
    if isinstance(name, str) and name:
        clip["shot_name"] = name
    # ``app`` is an existing schema escape hatch for immutable provenance and
    # keeps output identity/source-offset/gain/mute available to every
    # downstream consumer without widening ordinary clip authoring fields.
    app = clip.setdefault("app", {})
    if not isinstance(app, dict):
        app = {}
        clip["app"] = app
    muted = bool(
        occurrence.get("muted", occurrence.get("mute", False))
        or clip.get("muted", clip.get("mute", False))
    )
    app["astrid_shot_composition"] = {
        "project_id": occurrence.get("project_id"),
        "timeline_id": occurrence.get("timeline_id"),
        "shot_id": revision["shot_id"],
        "shot_revision_id": revision["revision_id"],
        "internal_timeline_revision_id": _mapping(revision["internal_timeline_revision"], f"{path}.revision").get("revision_id"),
        "occurrence_id": occurrence_id,
        "output_identity": occurrence.get("output_identity"),
        "stable_deep_link": occurrence.get("stable_deep_link"),
        "source_offset": copy.deepcopy(occurrence.get("source_offset", 0)),
        "speed": occurrence_speed,
        "gain": occurrence.get("gain", 1),
        "muted": muted,
        "source_clip_id": original_id,
    }
    gain = occurrence.get("gain", 1)
    # Child gain is spelled ``volume`` only (Plan 136 RS1.6); a child clip
    # ``gain`` is not read, so a clip without ``volume`` reads unity. Only the
    # occurrence carries ``gain``. Track volume stays on the per-occurrence
    # track row and the renderers multiply track by clip gain, so it is not
    # folded in here.
    child_volume = clip.get("volume")
    if muted:
        clip["volume"] = 0
    elif isinstance(gain, (int, float)) and not isinstance(gain, bool) and (
        (isinstance(child_volume, (int, float)) and not isinstance(child_volume, bool))
        or float(gain) != 1.0
    ):
        # Only write volume when the clip already has one or the gain
        # changes it; an absent volume means unity, and inventing 1.0
        # would unmute footage.
        base = (
            child_volume
            if isinstance(child_volume, (int, float)) and not isinstance(child_volume, bool)
            else 1
        )
        clip["volume"] = float(base) * float(gain)
    return clip


def _merge_placed_status_declarations(
    config: dict[str, Any],
    parent_rows: Sequence[Mapping[str, Any]],
    children: Sequence[Mapping[str, Any]],
) -> None:
    """Carry document-owned status definitions into the detached flattened config."""
    from .status_vocabulary import load_status_vocabulary

    def records(timeline: Mapping[str, Any]) -> dict[str, Mapping[str, Any]]:
        meta = timeline.get("meta")
        if meta is None:
            return {}
        load_status_vocabulary(meta, packs=())
        return {row["id"]: row for row in meta.get("astrid", {}).get("statuses", [])}

    parent = records(config)
    merged = dict(parent)
    local_registries = [(child, records(child)) for child in children]
    fields = ("label", "colour", "renders", "description")
    for _, local in local_registries:
        for status, row in local.items():
            previous = merged.get(status)
            if previous is not None and any(previous[field] != row[field] for field in fields):
                raise ShotCompositionProjectionError(f"conflicting timeline status declaration: {status}")
            merged.setdefault(status, row)

    # A newly imported child-only definition must not grant output permission
    # to an undeclared status on the parent or an unrelated child.
    imported = {status for status, row in merged.items() if status not in parent and row["renders"]}

    def check_owner(rows, local):
        for row in rows:
            status = row.get("status") if isinstance(row, Mapping) else None
            if isinstance(status, str) and status in imported and status not in local:
                raise ShotCompositionProjectionError(f"conflicting timeline status ownership: {status}")

    check_owner(parent_rows, parent)
    for child, local in local_registries:
        check_owner([*child.get("tracks", []), *child.get("clips", [])], local)

    if len(merged) != len(parent):
        config.setdefault("meta", {}).setdefault("astrid", {})["statuses"] = copy.deepcopy(list(merged.values()))


def project_shot_composition(
    graph: Mapping[str, Any],
    *,
    base_config: Mapping[str, Any] | None = None,
    base_registry: Mapping[str, Any] | None = None,
) -> ShotCompositionProjection:
    """Project a prepared canonical graph into ordinary timeline input."""
    prepared = validate_shot_composition(graph)
    config, registry = _base_parts(prepared, base_config=base_config, base_registry=base_registry)
    revisions = {
        (row["shot_id"], row["revision_id"]): row
        for row in prepared["shot_revisions"]
    }
    config_clips = [copy.deepcopy(dict(item)) for item in config.get("clips", [])]
    parent_tracks = copy.deepcopy(config.get("tracks", []))
    parent_rows = [*config_clips, *parent_tracks, *prepared["occurrences"]]
    placed_timelines: list[Mapping[str, Any]] = []
    occurrences: list[dict[str, Any]] = []
    outputs: list[dict[str, Any]] = []
    fallback_tracks: list[dict[str, Any]] = []
    scoped_audio_ids = _scoped_audio_track_ids([
        (str(row.get("occurrence_id")), revision["internal_timeline_revision"].get("timeline") or {})
        for row in prepared["occurrences"]
        if isinstance(row, Mapping)
        and (revision := revisions.get((row.get("shot_id"), row.get("revision_id")))) is not None
        and isinstance(revision.get("internal_timeline_revision"), Mapping)
    ])
    for index, raw_occurrence in enumerate(prepared["occurrences"]):
        occurrence = dict(_mapping(raw_occurrence, f"occurrences[{index}]"))
        key = (occurrence["shot_id"], occurrence["revision_id"])
        revision = revisions.get(key)
        if revision is None:
            raise ShotCompositionProjectionError(
                f"occurrences[{index}] references missing dependency {key[0]!r}/{key[1]!r}"
            )
        internal = _mapping(revision["internal_timeline_revision"], f"shot_revisions[{index}].internal_timeline_revision")
        timeline = _mapping(internal.get("timeline"), f"shot_revisions[{index}].internal_timeline_revision.timeline")
        placed_timelines.append(timeline)
        if timeline.get("compositing") not in (None, "source_over", "normal"):
            raise ShotCompositionProjectionError("unsupported compositing mode in internal timeline")
        _apply_placement_transform(occurrence, path=f"occurrences[{index}]")
        track_ids = _build_track_group(
            config, timeline, occurrence, fallback_tracks,
            parent_tracks=parent_tracks, scoped_audio_ids=scoped_audio_ids,
        )
        start, end, duration = _occurrence_window(occurrence, path=f"occurrences[{index}]")
        occurrence["project_id"] = prepared["project"]["project_id"]
        occurrence["timeline_id"] = prepared["primary_timeline"]["document_id"]
        occurrence["duration_seconds"] = duration
        occurrence["blank"] = not bool(timeline.get("clips"))
        occurrences.append(copy.deepcopy(occurrence))
        outputs.append({
            "occurrence_id": occurrence["occurrence_id"],
            "output_identity": occurrence["output_identity"],
            "stable_deep_link": occurrence["stable_deep_link"],
            "shot_id": occurrence["shot_id"],
            "revision_id": occurrence["revision_id"],
            "internal_timeline_revision_id": internal.get("revision_id"),
            "at_ms": occurrence.get("at_ms", round(start * 1000)),
            "duration_ms": occurrence.get("duration_ms", round(duration * 1000)),
            "blank": occurrence["blank"],
        })
        speed = _placement_speed(
            occurrence.get("speed", 1), path=f"occurrences[{index}].speed"
        )
        for clip_index, raw_clip in enumerate(timeline.get("clips", [])):
            clip = _mapping(raw_clip, f"shot_revisions[{index}].timeline.clips[{clip_index}]")
            projected = _project_clip(
                clip,
                occurrence=occurrence,
                revision=revision,
                occurrence_start=start,
                occurrence_end=end,
                occurrence_speed=speed,
                track_definitions=_kind_definitions(timeline, parent_tracks),
                path=f"shot_revisions[{index}].timeline.clips[{clip_index}]",
            )
            if projected is not None:
                projected["track"] = track_ids.get(projected["track"], projected["track"])
                config_clips.append(projected)
        _add_assets(registry, revision)

    _merge_placed_status_declarations(config, parent_rows, placed_timelines)
    config["tracks"] = [*fallback_tracks, *config.get("tracks", [])]
    config["clips"] = config_clips
    app = config.setdefault("app", {})
    if not isinstance(app, dict):
        app = {}
        config["app"] = app
    app["astrid_shot_composition"] = {
        "schema_version": 1,
        "project_id": prepared["project"]["project_id"],
        "timeline_id": prepared["primary_timeline"]["document_id"],
        "occurrences": copy.deepcopy(occurrences),
        "outputs": copy.deepcopy(outputs),
    }
    return ShotCompositionProjection(
        config=config,
        registry=registry,
        occurrences=tuple(occurrences),
        outputs=tuple(outputs),
        graph=copy.deepcopy(prepared),
    )


def project_runtime_parent_composition(
    parent_revision: Mapping[str, Any],
    *,
    shot_revisions: Sequence[Mapping[str, Any]],
    internal_timeline_revisions: Sequence[Mapping[str, Any]],
) -> ShotCompositionProjection:
    """Project one exact Runtime parent-revision closure for rendering.

    Runtime parent occurrences pin immutable shot revisions, and those shot
    revisions in turn pin immutable internal-timeline revisions.  This path
    deliberately consumes those records directly instead of consulting the
    mutable timeline documents used by the legacy ``clipType: shot`` adapter.

    Internal clip and asset identifiers are local to their child timeline.
    Namespace both by occurrence while flattening so independently-authored
    children may reuse the same local identifiers without colliding.
    """

    parent = _mapping(parent_revision, "parent_revision")
    project_id = parent.get("project_id")
    timeline_id = parent.get("timeline_id")
    parent_revision_id = parent.get("revision_id")
    if not isinstance(project_id, str) or not project_id:
        raise ShotCompositionProjectionError("parent_revision.project_id must be a non-empty string")
    if not isinstance(timeline_id, str) or not timeline_id:
        raise ShotCompositionProjectionError("parent_revision.timeline_id must be a non-empty string")
    if not isinstance(parent_revision_id, str) or not parent_revision_id:
        raise ShotCompositionProjectionError("parent_revision.revision_id must be a non-empty string")
    payload = _mapping(parent.get("payload"), "parent_revision.payload")
    if "meta" in payload:
        validate_meta(payload["meta"], path="parent_revision.payload.meta")
    config_value = _mapping(payload.get("config"), "parent_revision.payload.config")
    validate_timeline_meta_locations(config_value, path="parent_revision.payload.config")
    registry_value = _effective_parent_registry(payload, config_value)
    _validate_registry_asset_meta(registry_value, path="parent_revision.payload.registry")
    payload_clips = payload.get("clips", [])
    config_clips = config_value.get("clips", [])
    for location, clips in (("clips", payload_clips), ("config.clips", config_clips)):
        if not isinstance(clips, list):
            raise ShotCompositionProjectionError(f"parent_revision.payload.{location} must be a list")
    if payload_clips and config_clips and payload_clips != config_clips:
        raise ShotCompositionProjectionError(
            "parent_revision.payload.clips and payload.config.clips disagree"
        )
    ordinary_clips = payload_clips or config_clips
    _validate_meta_on_rows(payload_clips, path="parent_revision.payload.clips")
    _validate_meta_on_rows(config_clips, path="parent_revision.payload.config.clips")
    raw_occurrences = payload.get("occurrences")
    if not isinstance(raw_occurrences, list):
        raise ShotCompositionProjectionError("parent_revision.payload.occurrences must be a list")
    _validate_meta_on_rows(raw_occurrences, path="parent_revision.payload.occurrences")

    config = copy.deepcopy(dict(config_value))
    registry = copy.deepcopy(dict(registry_value))
    config["clips"] = [
        copy.deepcopy(dict(_mapping(clip, f"parent_revision.payload.clips[{index}]")))
        for index, clip in enumerate(ordinary_clips)
    ]
    if not isinstance(config.get("tracks", []), list):
        raise ShotCompositionProjectionError("parent_revision.payload.config.tracks must be a list")
    assets = registry.setdefault("assets", {})
    if not isinstance(assets, dict):
        raise ShotCompositionProjectionError("parent_revision.payload.registry.assets must be an object")

    shots: dict[tuple[str, str], Mapping[str, Any]] = {}
    for index, raw in enumerate(shot_revisions):
        shot = _mapping(raw, f"shot_revisions[{index}]")
        if "meta" in shot:
            validate_meta(shot["meta"], path=f"shot_revisions[{index}].meta")
        shot_payload = shot.get("payload")
        if isinstance(shot_payload, Mapping) and "meta" in shot_payload:
            validate_meta(shot_payload["meta"], path=f"shot_revisions[{index}].payload.meta")
        key = (shot.get("shot_id"), shot.get("revision_id"))
        if not all(isinstance(value, str) and value for value in key):
            raise ShotCompositionProjectionError(
                f"shot_revisions[{index}] must carry shot_id and revision_id"
            )
        if key in shots:
            raise ShotCompositionProjectionError(f"duplicate shot revision {key[0]!r}/{key[1]!r}")
        shots[key] = shot

    internals: dict[str, Mapping[str, Any]] = {}
    for index, raw in enumerate(internal_timeline_revisions):
        internal = _mapping(raw, f"internal_timeline_revisions[{index}]")
        revision_id = internal.get("revision_id")
        if not isinstance(revision_id, str) or not revision_id:
            raise ShotCompositionProjectionError(
                f"internal_timeline_revisions[{index}].revision_id must be a non-empty string"
            )
        if revision_id in internals:
            raise ShotCompositionProjectionError(f"duplicate internal timeline revision {revision_id!r}")
        internals[revision_id] = internal

    occurrences: list[dict[str, Any]] = []
    outputs: list[dict[str, Any]] = []
    fallback_tracks: list[dict[str, Any]] = []
    seen_occurrences: set[str] = set()
    parent_tracks = copy.deepcopy(config.get("tracks", []))
    parent_rows = [*config["clips"], *parent_tracks, *raw_occurrences]
    placed_timelines: list[Mapping[str, Any]] = []

    def declared_timeline(raw_occurrence: Any) -> tuple[str, Mapping[str, Any]] | None:
        # Best-effort pre-pass for occurrence-scoped audio ids; the main loop
        # below raises on anything malformed.
        if not isinstance(raw_occurrence, Mapping):
            return None
        occurrence_id = raw_occurrence.get("occurrence_id")
        key = (raw_occurrence.get("shot_id"),
               raw_occurrence.get("shot_revision_id", raw_occurrence.get("revision_id")))
        shot = shots.get(key) if all(isinstance(part, str) for part in key) else None
        if not isinstance(occurrence_id, str) or not isinstance(shot, Mapping):
            return None
        internal_id = shot.get("internal_timeline_revision_id")
        if not isinstance(internal_id, str) or not internal_id:
            payload = shot.get("payload")
            internal_id = payload.get("internal_timeline_revision_id") if isinstance(payload, Mapping) else None
        internal = internals.get(internal_id) if isinstance(internal_id, str) else None
        timeline = internal.get("payload") if isinstance(internal, Mapping) else None
        return (occurrence_id, timeline) if isinstance(timeline, Mapping) else None

    scoped_audio_ids = _scoped_audio_track_ids([
        pair for pair in map(declared_timeline, raw_occurrences) if pair is not None
    ])
    for index, raw in enumerate(raw_occurrences):
        occurrence = copy.deepcopy(dict(_mapping(raw, f"occurrences[{index}]")))
        _validate_status_row(occurrence, path=f"parent_revision.payload.occurrences[{index}]")
        occurrence_id = occurrence.get("occurrence_id")
        shot_id = occurrence.get("shot_id")
        shot_revision_id = occurrence.get("shot_revision_id", occurrence.get("revision_id"))
        if not isinstance(occurrence_id, str) or not occurrence_id:
            raise ShotCompositionProjectionError(
                f"occurrences[{index}].occurrence_id must be a non-empty string"
            )
        if occurrence_id in seen_occurrences:
            raise ShotCompositionProjectionError(f"duplicate occurrence {occurrence_id!r}")
        seen_occurrences.add(occurrence_id)
        if not isinstance(shot_id, str) or not isinstance(shot_revision_id, str):
            raise ShotCompositionProjectionError(
                f"occurrences[{index}] must pin shot_id and shot_revision_id"
            )
        shot = shots.get((shot_id, shot_revision_id))
        if shot is None:
            raise ShotCompositionProjectionError(
                f"occurrences[{index}] references missing dependency {shot_id!r}/{shot_revision_id!r}"
            )
        internal_revision_id = shot.get("internal_timeline_revision_id")
        if not isinstance(internal_revision_id, str) or not internal_revision_id:
            shot_payload = _mapping(shot.get("payload"), f"shot_revisions[{index}].payload")
            internal_revision_id = shot_payload.get("internal_timeline_revision_id")
        internal = internals.get(internal_revision_id) if isinstance(internal_revision_id, str) else None
        if internal is None:
            raise ShotCompositionProjectionError(
                f"shot revision {shot_revision_id!r} is missing its pinned internal timeline"
            )
        timeline = _mapping(
            internal.get("payload"),
            f"internal_timeline_revisions[{internal_revision_id!r}].payload",
        )
        placed_timelines.append(timeline)
        _validate_child_timeline(
            timeline,
            path=f"internal_timeline_revisions[{internal_revision_id!r}].payload",
        )
        _validate_registry_asset_meta(
            timeline.get("registry"),
            path=f"internal_timeline_revisions[{internal_revision_id!r}].payload.registry",
        )
        if timeline.get("compositing") not in (None, "source_over", "normal"):
            raise ShotCompositionProjectionError("unsupported compositing mode in internal timeline")
        _apply_placement_transform(occurrence, path=f"occurrences[{index}]")
        track_ids = _build_track_group(
            config, timeline, occurrence, fallback_tracks,
            parent_tracks=parent_tracks, scoped_audio_ids=scoped_audio_ids,
        )

        occurrence["revision_id"] = shot_revision_id
        occurrence["project_id"] = project_id
        occurrence["timeline_id"] = timeline_id
        occurrence.setdefault("ordinal", index)
        occurrence.setdefault(
            "output_identity", f"{parent_revision_id}:{occurrence_id}"
        )
        occurrence.setdefault(
            "stable_deep_link",
            f"astrid://projects/{project_id}/timelines/{timeline_id}/occurrences/{occurrence_id}",
        )
        start, end, duration = _occurrence_window(occurrence, path=f"occurrences[{index}]")
        occurrence["at"] = start
        occurrence["hold"] = duration
        occurrence["duration_seconds"] = duration
        occurrence["blank"] = not bool(timeline.get("clips"))
        occurrences.append(copy.deepcopy(occurrence))
        outputs.append({
            "occurrence_id": occurrence_id,
            "output_identity": occurrence["output_identity"],
            "stable_deep_link": occurrence["stable_deep_link"],
            "shot_id": shot_id,
            "revision_id": shot_revision_id,
            "internal_timeline_revision_id": internal_revision_id,
            "at_ms": occurrence.get("at_ms", round(start * 1000)),
            "duration_ms": occurrence.get("duration_ms", round(duration * 1000)),
            "blank": occurrence["blank"],
        })

        local_registry = timeline.get("registry", {})
        local_assets = local_registry.get("assets", {}) if isinstance(local_registry, Mapping) else {}
        if not isinstance(local_assets, Mapping):
            raise ShotCompositionProjectionError(
                f"internal_timeline_revisions[{internal_revision_id!r}].payload.registry.assets must be an object"
            )
        asset_ids: dict[str, str] = {}
        for asset_id, entry in local_assets.items():
            if not isinstance(asset_id, str) or not isinstance(entry, Mapping):
                raise ShotCompositionProjectionError("internal registry assets must be named objects")
            projected_id = f"{occurrence_id}:{asset_id}"
            try:
                assets[projected_id] = canonicalize_asset_dimensions(projected_id, entry)
            except ValueError as exc:
                raise ShotCompositionProjectionError(str(exc)) from exc
            asset_ids[asset_id] = projected_id

        speed = _placement_speed(occurrence.get("speed", 1), path=f"occurrences[{index}].speed")
        revision = {
            "shot_id": shot_id,
            "revision_id": shot_revision_id,
            "internal_timeline_revision": {
                "revision_id": internal_revision_id,
                "timeline": timeline,
            },
        }
        for clip_index, raw_clip in enumerate(timeline.get("clips", [])):
            clip = _mapping(
                raw_clip,
                f"internal_timeline_revisions[{internal_revision_id!r}].payload.clips[{clip_index}]",
            )
            projected = _project_clip(
                clip,
                occurrence=occurrence,
                revision=revision,
                occurrence_start=start,
                occurrence_end=end,
                occurrence_speed=speed,
                track_definitions=_kind_definitions(timeline, parent_tracks),
                path=f"internal_timeline_revisions[{internal_revision_id!r}].payload.clips[{clip_index}]",
            )
            if projected is None:
                continue
            for selector in ("asset", "asset_id"):
                selected = projected.get(selector)
                if isinstance(selected, str) and selected in asset_ids:
                    projected[selector] = asset_ids[selected]
            projected["track"] = track_ids.get(projected["track"], projected["track"])
            config["clips"].append(projected)

    _merge_placed_status_declarations(config, parent_rows, placed_timelines)
    config["tracks"] = [*fallback_tracks, *config.get("tracks", [])]
    app = config.setdefault("app", {})
    if not isinstance(app, dict):
        app = {}
        config["app"] = app
    app["astrid_shot_composition"] = {
        "schema_version": 1,
        "project_id": project_id,
        "timeline_id": timeline_id,
        "parent_revision_id": parent_revision_id,
        "occurrences": copy.deepcopy(occurrences),
        "outputs": copy.deepcopy(outputs),
    }
    # Readers select media only through ``clip.asset``. Translate the other
    # authoring spellings here, once, so render, visualize and capture
    # admission all read the same clips. A selector that cannot be resolved
    # is left as written for the readers' strict check to report.
    from .reader_projection import translate_media_selectors

    config, registry = translate_media_selectors(config, registry, strict=False)
    closure = {
        "parent_revision": copy.deepcopy(dict(parent)),
        "shot_revisions": [copy.deepcopy(dict(row)) for row in shot_revisions],
        "internal_timeline_revisions": [
            copy.deepcopy(dict(row)) for row in internal_timeline_revisions
        ],
    }
    return ShotCompositionProjection(
        config=config,
        registry=registry,
        occurrences=tuple(occurrences),
        outputs=tuple(outputs),
        graph=closure,
    )


project_canonical_shot_composition = project_shot_composition


__all__ = [
    "ShotCompositionProjection",
    "ShotCompositionProjectionError",
    "project_runtime_parent_composition",
    "project_shot_composition",
]
