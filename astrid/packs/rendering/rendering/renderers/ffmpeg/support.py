"""Fail-closed, request-sensitive support evidence for ``rendering.ffmpeg``.

This module is deliberately read-only.  It validates a decoded timeline and
asset registry, probes every referenced local source, and reports every reason
the FFmpeg renderer cannot preserve the requested semantics.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import shutil
import struct
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any

from astrid.core.media import MediaProbe, ffprobe_metadata_strict
from astrid.core.rendering.assets import AssetMaterializer
from astrid.core.rendering.contracts import (
    AUDIO_ONLY_CODECS,
    NO_PICTURE_CODEC,
    SCHEMA_VERSION,
    AudioOwnership,
    RenderRequest,
    SupportReport,
)
from astrid.core.rendering.profile import _mp4_time_base
from astrid.core.theme import ThemeValidationError, builtin_theme, load_runtime_theme
from astrid.core.timeline import audio_curves
from astrid.core.timeline.duration import (
    clip_end_frame,
    clip_source_duration,
    clip_start_frame,
    validate_clip_timing,
)
from astrid.packs.rendering.rendering.renderers.ffmpeg import audio_reactive_colour
from astrid.packs.rendering.rendering.renderers.ffmpeg.text import (
    _finite_number,
    _parse_color,
    _parse_fades,
    _parse_text_shadow,
    _resolve_font_path,
    _text_window,
    text_wants_bold,
)

BACKEND_ID = "rendering.ffmpeg"
BACKEND_VERSION = "1.2.0"
ALTERNATIVE_BACKENDS = ("rendering.remotion",)

_TRACK_KINDS = frozenset({"visual", "audio"})
_POSITION_KEYS = frozenset({"x", "y", "width", "height"})
_CROP_KEYS = frozenset({"cropTop", "cropBottom", "cropLeft", "cropRight"})
_EFFECT_KEYS = frozenset({"effects", "entrance", "exit", "continuous", "keyframes"})
_TEXT_PARAM_KEYS = frozenset(
    {"anchor", "offsetX", "offsetY", "maxWidth", "textShadow", "weight"}
)
_TIMELINE_EPSILON_SECONDS = 1e-9
_SOURCE_BOUND_TOLERANCE_SECONDS = 0.001


Probe = Callable[[str | Path], MediaProbe]
BinaryResolver = Callable[[str], str | None]


@dataclass(frozen=True)
class _ClipRange:
    """One media clip on the canonical integer frame line.

    ``start``/``end`` are timeline frames from ``astrid.core.timeline.duration``;
    ``source_from``/``source_to`` are source seconds.
    """

    clip: Mapping[str, Any]
    start: int
    end: int
    source_from: float
    source_to: float

    @property
    def duration(self) -> float:
        return self.source_to - self.source_from


def _number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a finite number")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"{label} must be a finite number")
    return result


def _gain(
    value: Any, label: str, *, default: float = 1.0, allow_boost: bool = False,
) -> float:
    resolved = default if value is None else _number(value, label)
    if resolved < 0.0 or (not allow_boost and resolved > 1.0):
        allowed = "between 0 and 1 or a finite boost above 1" if allow_boost else "between 0 and 1"
        raise ValueError(f"{label} must be {allowed}")
    return resolved


def effective_gain(track: Mapping[str, Any], clip: Mapping[str, Any]) -> float:
    """Return the exact timeline gain for one media clip.

    Track and clip gain multiply, unless either is muted. Audio media clips
    allow finite boosts above unity; keep the existing track and visual gain
    bounds and reject malformed values even on muted tracks.
    """

    muted = track.get("muted", False)
    if not isinstance(muted, bool):
        raise ValueError(f"Track {track.get('id')!r} muted must be a boolean")
    audio = track.get("kind") == "audio"
    clip_muted = clip.get("muted", False) if audio else False
    if not isinstance(clip_muted, bool):
        raise ValueError(f"Clip {clip.get('id')!r} muted must be a boolean")
    track_gain = _gain(
        track.get("volume"),
        f"Track {track.get('id')!r} volume",
    )
    clip_gain = _gain(
        clip.get("volume"),
        f"Clip {clip.get('id')!r} volume",
        allow_boost=audio,
    )
    return 0.0 if muted or clip_muted else track_gain * clip_gain


def audio_fades(clip: Mapping[str, Any]) -> list[tuple[str, float, str]]:
    """Read the authored fade lengths and curve names for the media mixer.

    Frame quantization belongs to command construction, which has the resolved
    canvas FPS. Both directions use the same canonical curve registry.
    """
    params = clip.get("params")
    if not isinstance(params, Mapping):
        return []
    fades = []
    for name in ("fadeIn", "fadeOut"):
        raw = params.get(name)
        if raw is None or raw is False:
            continue
        length = _number(raw, f"Clip {clip.get('id')!r} {name}")
        if length < 0:
            raise ValueError(f"Clip {clip.get('id')!r} {name} must not be negative")
        if not length:
            continue
        curve = params.get(f"{name}Curve")
        curve = "linear" if curve is None else curve
        if not isinstance(curve, str):
            raise ValueError(f"Clip {clip.get('id')!r} {name} curve must be a string")
        audio_curves.validate(curve)
        fades.append((name, length, curve))
    return fades


def _has_hold(clip: Mapping[str, Any]) -> bool:
    hold = clip.get("hold")
    return isinstance(hold, (int, float)) and not isinstance(hold, bool)


def _is_static_hold_clip(clip: Mapping[str, Any]) -> bool:
    """A held still: ``hold`` with no source bounds (hold + from/to is a trimmed clip)."""

    return (
        clip.get("clipType") == "media"
        and _has_hold(clip)
        and "from" not in clip
        and "to" not in clip
    )


def is_media_clip(clip: Mapping[str, Any], track: Mapping[str, Any]) -> bool:
    """``media`` clips, plus the SDK's ``audio`` clips when they sit on an audio track."""

    clip_type = clip.get("clipType")
    return clip_type == "media" or (clip_type == "audio" and track.get("kind") == "audio")


# Clip kinds that are not Remotion elements: FFmpeg draws them itself, or
# refuses them for reasons the element pass cannot remove (media spellings
# FFmpeg does not read, adjustment layers that filter what lies beneath them,
# its own audio-reactive path). Worlds use the built-in three.js element renderer.
_NON_ELEMENT_CLIP_TYPES = frozenset({
    "media", "video", "image", "audio", "hold", "text",
    "effect-layer", audio_reactive_colour.EFFECT_ID,
})


def is_element_clip(clip: Mapping[str, Any], track: Mapping[str, Any]) -> bool:
    """A rendered element on a visual track: its frames come from the element pass."""

    clip_type = clip.get("clipType")
    return (
        track.get("kind") == "visual"
        and isinstance(clip_type, str)
        and bool(clip_type)
        and clip_type not in _NON_ELEMENT_CLIP_TYPES
    )


def element_clips(timeline_data: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """Element clips in timeline order (empty for malformed timelines)."""

    raw_tracks = timeline_data.get("tracks")
    raw_clips = timeline_data.get("clips")
    if not isinstance(raw_tracks, list) or not isinstance(raw_clips, list):
        return []
    tracks = {
        track.get("id"): track for track in raw_tracks if isinstance(track, Mapping)
    }
    return [
        clip
        for clip in raw_clips
        if isinstance(clip, Mapping)
        and is_element_clip(clip, tracks.get(clip.get("track"), {}))
    ]


def _source_bounds(clip: Mapping[str, Any]) -> tuple[float, float]:
    """Validate a media clip's timing and return its source ``(from, to)`` seconds.

    Duration is the canonical one (``hold`` wins, else ``to - from``); the source
    out-point is ``from`` plus that duration, so a clip is never longer than it plays.
    """

    clip_id = clip.get("id")
    try:
        validate_clip_timing(clip)
    except ValueError as exc:
        raise ValueError(f"Clip {clip_id!r} {exc}") from exc
    if _number(clip.get("at", 0), f"Clip {clip_id!r} at") < 0:
        raise ValueError(f"Clip {clip_id!r} has a negative timeline frame bound")
    source_from = _number(clip.get("from", 0), f"Clip {clip_id!r} from")
    if _has_hold(clip):
        if clip["hold"] <= 0:
            raise ValueError(f"Clip {clip_id!r} hold must be positive")
        if source_from < 0:
            raise ValueError(f"Clip {clip_id!r} has a negative source start")
    else:
        if "to" not in clip:
            raise ValueError(f"Clip {clip_id!r} must declare a source to bound")
        source_to = _number(clip.get("to"), f"Clip {clip_id!r} to")
        if source_from < 0 or source_to <= source_from:
            raise ValueError(
                f"Clip {clip_id!r} must have positive source bounds with to > from"
            )
    return source_from, source_from + clip_source_duration(clip)


def _clip_range(clip: Mapping[str, Any], fps: float) -> _ClipRange:
    source_from, source_to = _source_bounds(clip)
    return _ClipRange(
        clip=clip,
        start=clip_start_frame(clip, fps),
        end=clip_end_frame(clip, fps),
        source_from=source_from,
        source_to=source_to,
    )


def _is_default(value: Any, default: Any) -> bool:
    return value is None or value == default


def _nonempty(value: Any) -> bool:
    return value not in (None, False, "", (), [], {})


def _validate_track_semantics(track: Mapping[str, Any]) -> list[str]:
    reasons: list[str] = []
    track_id = track.get("id")
    try:
        effective_gain(track, {})
    except ValueError as exc:
        reasons.append(str(exc))
    if not _is_default(track.get("scale"), 1) or not _is_default(
        track.get("fit"), "contain"
    ) or not _is_default(track.get("blendMode"), "normal"):
        reasons.append(
            f"Track {track_id!r} uses unsupported visual transform semantics"
        )
    opacity = track.get("opacity")
    if opacity is not None:
        try:
            if _number(opacity, f"Track {track_id!r} opacity") != 1.0:
                reasons.append(
                    f"Track {track_id!r} uses unsupported non-default opacity"
                )
        except ValueError as exc:
            reasons.append(str(exc))
    return reasons


def _validate_clip_semantics(
    clip: Mapping[str, Any],
    track: Mapping[str, Any],
) -> list[str]:
    reasons: list[str] = []
    clip_id = clip.get("id")
    is_text = clip.get("clipType") == "text"
    is_audio = track.get("kind") == "audio" and is_media_clip(clip, track)
    # FFmpeg's media filter implements contain only.
    fit = clip.get("fit", track.get("fit", "contain"))
    app = track.get("app") if isinstance(track.get("app"), Mapping) else {}
    if ("fit" not in clip and app.get("clipPlacementVersion") != 1
            and any(key in clip for key in (*_POSITION_KEYS, *_CROP_KEYS))):
        reasons.append(f"Clip {clip_id!r} property fit is unresolved on an unnormalized track")
    if not is_text and fit not in (None, "contain"):
        reasons.append(f"Clip {clip_id!r} property fit {fit!r} is unsupported by rendering.ffmpeg")
    if "muted" in clip and not is_audio:
        reasons.append(
            f"Clip {clip_id!r} uses unsupported clip-level muted; use volume: 0"
        )
    try:
        speed = _number(clip.get("speed", 1), f"Clip {clip_id!r} speed")
        if speed <= 0 or (not is_audio and speed != 1.0):
            reasons.append(
                f"Clip {clip_id!r} uses unsupported speed {speed}; "
                + ("audio speed must be positive" if is_audio else "rendering.ffmpeg requires 1.0")
            )
    except ValueError as exc:
        reasons.append(str(exc))

    positioned = sorted(key for key in _POSITION_KEYS if key in clip)
    if positioned:
        reasons.append(
            f"Clip {clip_id!r} uses unsupported transforms: {', '.join(positioned)}"
        )
    cropped = sorted(
        key
        for key in _CROP_KEYS
        if key in clip and not _is_default(clip.get(key), 0)
    )
    if cropped:
        reasons.append(
            f"Clip {clip_id!r} uses unsupported crop: {', '.join(cropped)}"
        )
    effect_keys = _EFFECT_KEYS - {"effects"} if is_text else _EFFECT_KEYS
    effects = sorted(
        key for key in effect_keys if key in clip and _nonempty(clip.get(key))
    )
    if effects:
        reasons.append(
            f"Clip {clip_id!r} uses unsupported effects: {', '.join(effects)}"
        )
    if _nonempty(clip.get("transition")):
        reasons.append(f"Clip {clip_id!r} uses an unsupported transition")
    opacity = clip.get("opacity")
    if opacity is not None:
        try:
            if _number(opacity, f"Clip {clip_id!r} opacity") != 1.0:
                reasons.append(
                    f"Clip {clip_id!r} uses unsupported non-default opacity"
                )
        except ValueError as exc:
            reasons.append(str(exc))

    params = clip.get("params")
    if params is not None and not isinstance(params, Mapping):
        reasons.append(f"Clip {clip_id!r} params must be an object")
    elif isinstance(params, Mapping):
        fade_keys = {"fadeIn", "fadeOut"}
        if is_audio:
            fade_keys.update({"fadeInCurve", "fadeOutCurve"})
            try:
                audio_fades(clip)
            except ValueError as exc:
                reasons.append(str(exc))
        else:
            fades = [
                name
                for name in ("fadeIn", "fadeOut")
                if name in params and _nonempty(params.get(name))
            ]
            if fades:
                reasons.append(
                    f"Clip {clip_id!r} uses unsupported audio fades: {', '.join(fades)}"
                )
        other_params = sorted(set(params) - fade_keys)
        if other_params and is_media_clip(clip, track):
            reasons.append(
                f"Clip {clip_id!r} uses unsupported media params: {', '.join(other_params)}"
            )
        if is_text:
            unknown_params = sorted(set(params) - _TEXT_PARAM_KEYS)
            if unknown_params:
                reasons.append(
                    f"Clip {clip_id!r} uses unsupported text params: "
                    f"{', '.join(unknown_params)}"
                )

    if is_media_clip(clip, track):
        try:
            _source_bounds(clip)
        except ValueError as exc:
            reasons.append(str(exc))
        # A held clip on an audio track plays its source from 0 for ``hold``
        # seconds, as Remotion plays it (Plan 136 SWN-10: V4's score and
        # linked tones are written so).
        if _is_static_hold_clip(clip) and track.get("kind") not in ("visual", "audio"):
            reasons.append(f"Clip {clip_id!r} uses static hold outside a visual track")
        try:
            effective_gain(track, clip)
        except ValueError as exc:
            reasons.append(str(exc))
    if is_text:
        reasons.extend(_validate_text_semantics(clip, track))
    return reasons


def _validate_text_semantics(
    clip: Mapping[str, Any],
    track: Mapping[str, Any],
) -> list[str]:
    """Text-only semantics: content, window, no source, color/shadow parity."""
    reasons: list[str] = []
    clip_id = clip.get("id")
    if track.get("kind") != "visual":
        reasons.append(f"Text clip {clip_id!r} must sit on a visual track")
    if "from" in clip:
        reasons.append(
            f"Text clip {clip_id!r} must not declare from; use at with hold or to"
        )
    if clip.get("asset") is not None:
        reasons.append(f"Text clip {clip_id!r} must not reference an asset")
    text_field = clip.get("text")
    text_field = text_field if isinstance(text_field, Mapping) else {}
    content = text_field.get("content")
    if not isinstance(content, str) or not content:
        reasons.append(f"Text clip {clip_id!r} requires non-empty text.content")
    fades: tuple[float, float] = (0.0, 0.0)
    try:
        fades = _parse_fades(clip.get("effects"))
    except ValueError as exc:
        reasons.append(str(exc))
    window: tuple[float, float] | None = None
    try:
        window = _text_window(clip)
    except ValueError as exc:
        reasons.append(str(exc))
    if window is not None:
        fade_total = fades[0] + fades[1]
        duration = window[1] - window[0]
        if fade_total > duration + _TIMELINE_EPSILON_SECONDS:
            reasons.append(
                f"Text clip {clip_id!r} fade envelope {fade_total:.6f}s exceeds "
                f"its window {duration:.6f}s"
            )
    color_text = text_field.get("color")
    if isinstance(color_text, str) and color_text.strip():
        try:
            _parse_color(color_text)
        except ValueError as exc:
            reasons.append(str(exc))
    params = clip.get("params")
    params = params if isinstance(params, Mapping) else {}
    try:
        _parse_text_shadow(params.get("textShadow"))
    except ValueError as exc:
        reasons.append(str(exc))
    return reasons


def _unapplied_timeline_reasons(timeline_data: Mapping[str, Any]) -> list[str]:
    """Timeline-level fields the Remotion renderer honours and this one never reads.

    A host may choose ``rendering.ffmpeg`` for a task that names no renderer, so
    this renderer must refuse what it would silently drop rather than render a
    different film.
    """

    reasons: list[str] = []
    app = timeline_data.get("app")
    if isinstance(app, Mapping) and app.get("astrid_render_clock") is not None:
        reasons.append(
            "rendering.ffmpeg does not render the render-only tail declared by "
            "app.astrid_render_clock; the film would end at the authored extent"
        )
    metadata = timeline_data.get("metadata")
    if isinstance(metadata, Mapping):
        windowed = sorted(key for key in metadata if str(key).startswith("source_window_"))
        if windowed:
            reasons.append(
                "rendering.ffmpeg does not apply the source window declared by "
                f"metadata.{', metadata.'.join(windowed)}"
            )
    return reasons


def structural_reasons(
    timeline_data: Mapping[str, Any],
    *,
    allow_audio_reactive: bool = True,
    allow_elements: bool = False,
    element_claim: Callable[[Mapping[str, Any]], Any] | None = None,
) -> list[str]:
    """Return semantic rejections that do not require filesystem probing.

    With ``allow_elements`` the element clips are accepted: the element pass
    renders them with Remotion into alpha intermediates on their own tracks,
    so their transforms, effects and params are Remotion's to honour.

    The timeline is judged as rendering material: a clip whose effective status
    does not render is not composed, so it is neither a reason to refuse the
    timeline (two takes of one shot overlap on their lane) nor one to route the
    film to Remotion.  A status the render predicate refuses is a reason.
    """
    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
        rendering_timeline,
    )

    try:
        timeline_data = rendering_timeline(timeline_data)
    except (TypeError, ValueError) as exc:
        return [f"render predicate refused the timeline: {exc}"]

    reasons: list[str] = _unapplied_timeline_reasons(timeline_data)
    raw_tracks = timeline_data.get("tracks")
    raw_clips = timeline_data.get("clips")
    if not isinstance(raw_tracks, list):
        reasons.append("timeline tracks must be an array")
        raw_tracks = []
    if not isinstance(raw_clips, list):
        reasons.append("timeline clips must be an array")
        raw_clips = []

    tracks: dict[str, Mapping[str, Any]] = {}
    visual_track_ids: list[str] = []
    for index, raw_track in enumerate(raw_tracks):
        if not isinstance(raw_track, Mapping):
            reasons.append(f"Track at index {index} must be an object")
            continue
        track_id = raw_track.get("id")
        if not isinstance(track_id, str) or not track_id:
            reasons.append(f"Track at index {index} must have a non-empty id")
            continue
        if track_id in tracks:
            reasons.append(f"Timeline contains duplicate track id {track_id!r}")
            continue
        tracks[track_id] = raw_track
        kind = raw_track.get("kind")
        if kind not in _TRACK_KINDS:
            reasons.append(f"Track {track_id!r} has unsupported kind {kind!r}")
        elif kind == "visual":
            visual_track_ids.append(track_id)
        reasons.extend(_validate_track_semantics(raw_track))


    clips: list[Mapping[str, Any]] = []
    seen_clip_ids: set[str] = set()
    reactive_count = 0
    for index, raw_clip in enumerate(raw_clips):
        if not isinstance(raw_clip, Mapping):
            reasons.append(f"Clip at index {index} must be an object")
            continue
        clips.append(raw_clip)
        clip_id = raw_clip.get("id")
        if not isinstance(clip_id, str) or not clip_id:
            reasons.append(f"Clip at index {index} must have a non-empty id")
        elif clip_id in seen_clip_ids:
            reasons.append(f"Timeline contains duplicate clip id {clip_id!r}")
        else:
            seen_clip_ids.add(clip_id)
        track = tracks.get(str(raw_clip.get("track")))
        if track is None:
            reasons.append(
                f"Clip {clip_id!r} references unknown track {raw_clip.get('track')!r}"
            )
            track = {}
        clip_type = raw_clip.get("clipType")
        if clip_type == audio_reactive_colour.EFFECT_ID:
            reactive_count += 1
            if not allow_audio_reactive:
                reasons.append(
                    f"rendering.ffmpeg media path does not support clip kind {clip_type!r}"
                )
        elif clip_type != "text" and not is_media_clip(raw_clip, track):
            if allow_elements and is_element_clip(raw_clip, track):
                reasons.extend(_validate_element_semantics(raw_clip))
                continue
            reasons.append(
                f"Clip {clip_id!r} has unsupported clip kind {clip_type!r}"
            )
        reasons.extend(_validate_clip_semantics(raw_clip, track))

    if reactive_count:
        if reactive_count != 1:
            reasons.append(
                "audio-reactive-colour specialization requires exactly one effect clip"
            )
        return _dedupe(reasons)

    try:
        fps = _canvas(timeline_data)[2]
    except ValueError as exc:
        reasons.append(str(exc))
        return _dedupe(reasons)
    visual_clips_by_track: dict[str, list[Mapping[str, Any]]] = {
        track_id: [] for track_id in visual_track_ids
    }
    element_ranges: list[tuple[int, int, Mapping[str, Any]]] = []
    for clip in clips:
        track = tracks.get(str(clip.get("track")), {})
        if allow_elements and is_element_clip(clip, track):
            try:
                element_ranges.append((clip_start_frame(clip, fps), clip_end_frame(clip, fps), clip))
            except ValueError:
                pass
            continue
        if not is_media_clip(clip, track):
            continue
        if track.get("kind") == "visual":
            visual_clips_by_track.setdefault(str(clip.get("track")), []).append(clip)

    for track_id, track_clips in visual_clips_by_track.items():
        ranges: list[_ClipRange] = []
        for clip in track_clips:
            try:
                ranges.append(_clip_range(clip, fps))
            except ValueError:
                continue
        # Element clips may overlap each other (one window renders them
        # together) but not a media clip on the same track.
        spans = sorted(
            [(bounds.start, bounds.end, bounds.clip, False) for bounds in ranges]
            + [(start, end, clip, True) for start, end, clip in element_ranges
               if str(clip.get("track")) == track_id],
            key=lambda item: item[0],
        )
        cursor = 0
        previous_element = False
        active_elements: list[tuple[int, Mapping[str, Any]]] = []
        for start, end, clip, is_element in spans:
            active_elements = [item for item in active_elements if item[0] > start]
            if is_element:
                if active_elements:
                    if element_claim is None:
                        from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import (
                            renderer_for,
                        )

                        element_claim = renderer_for
                    try:
                        claim = element_claim(clip)
                        for _, other in active_elements:
                            other_claim = element_claim(other)
                            if claim.id != other_claim.id:
                                reasons.append(
                                    f"Visual overlap on track {track_id!r}: clip {other.get('id')!r} "
                                    f"({other_claim.id}) and {clip.get('id')!r} ({claim.id}) use different renderers"
                                )
                    except Exception as exc:  # noqa: BLE001 - support returns refusal evidence
                        reasons.append(f"Clip {clip.get('id')!r}: {exc}")
                active_elements.append((end, clip))
            if start < cursor and not (is_element and previous_element):
                reasons.append(
                    f"Visual overlap at clip {clip.get('id')!r}: starts at frame {start}, previous visual ends at frame {cursor}"
                )
            if end >= cursor:
                previous_element = is_element
            cursor = max(cursor, end)
    if element_ranges:
        reasons.extend(_text_below_element_reasons(clips, tracks, visual_track_ids, element_ranges, fps))

    # The compositor uses picture_frames for the theme background. Native
    # titles can extend it beyond media, and an empty film has one frame.
    # Audio can outlast the picture (Plan 136 SWN-10).
    return _dedupe(reasons)


def picture_frames(timeline_data: Mapping[str, Any]) -> int:
    """Canonical visual extent shared by support and the background compositor."""
    fps = _canvas(timeline_data)[2]
    tracks = {track.get("id"): track for track in timeline_data.get("tracks", [])
              if isinstance(track, Mapping)}
    end = 1
    metadata = timeline_data.get("metadata")
    if isinstance(metadata, Mapping):
        duration = metadata.get("duration_seconds")
        if isinstance(duration, (int, float)) and not isinstance(duration, bool) and math.isfinite(duration):
            end = max(end, math.ceil(duration * fps))
    for clip in timeline_data.get("clips", []):
        if not isinstance(clip, Mapping) or tracks.get(clip.get("track"), {}).get("kind") != "visual":
            continue
        try:
            end = max(end, clip_end_frame(clip, fps))
        except ValueError:
            pass  # The semantic check reports malformed timing separately.
    return end


def pack_renderer_clip_reasons(clip: Mapping[str, Any]) -> list[str]:
    """The per-clip pack contract draws a full canvas, without compositing effects."""
    label = f"Pack-rendered clip {clip.get('id')!r}"
    reasons = []
    transforms = sorted(key for key in (_POSITION_KEYS | _CROP_KEYS |
                         {"position", "rotation", "rotate", "scale", "scaleX", "scaleY", "transform"})
                        if key in clip)
    if transforms:
        reasons.append(f"{label} uses unsupported transforms: {', '.join(transforms)}")
    opacity = clip.get("opacity")
    if opacity is not None and (isinstance(opacity, bool) or not _is_default(opacity, 1)):
        reasons.append(f"{label} uses unsupported non-default opacity")
    effects = sorted(key for key in (_EFFECT_KEYS | {"transition"})
                     if _nonempty(clip.get(key)))
    if effects:
        reasons.append(f"{label} uses unsupported effects: {', '.join(effects)}")
    return reasons


def _validate_element_semantics(clip: Mapping[str, Any]) -> list[str]:
    """What the element pass cannot preserve for one element clip."""

    clip_id = clip.get("id")
    reasons: list[str] = []
    try:
        validate_clip_timing(clip)
    except ValueError as exc:
        reasons.append(f"Clip {clip_id!r} {exc}")
    if _nonempty(clip.get("transition")):
        reasons.append(
            f"Element clip {clip_id!r} uses a transition; the element pass renders "
            "element clips apart from the clips next to them"
        )
    return reasons


def _text_below_element_reasons(
    clips: list[Mapping[str, Any]],
    tracks: Mapping[str, Mapping[str, Any]],
    visual_track_ids: list[str],
    element_ranges: list[tuple[int, int, Mapping[str, Any]]],
    fps: float,
) -> list[str]:
    """Text under an element would be drawn over it: FFmpeg puts text on top."""

    order = {track_id: index for index, track_id in enumerate(visual_track_ids)}
    reasons: list[str] = []
    for clip in clips:
        if clip.get("clipType") != "text":
            continue
        text_track = order.get(str(clip.get("track")))
        try:
            at, end = _text_window(clip)
        except ValueError:
            continue
        start_frame, end_frame = math.floor(at * fps + 0.5), math.floor(end * fps + 0.5)
        for start, stop, element in element_ranges:
            element_track = order.get(str(element.get("track")))
            if (text_track is not None and element_track is not None
                    and text_track > element_track and start < end_frame and start_frame < stop):
                reasons.append(
                    f"Text clip {clip.get('id')!r} lies under element clip {element.get('id')!r}; "
                    "rendering.ffmpeg draws text above all video"
                )
                break
    return reasons


def _dedupe(reasons: list[str]) -> list[str]:
    return list(dict.fromkeys(reason for reason in reasons if reason))


def _assets_table(assets: Mapping[str, Any]) -> Mapping[str, Any] | None:
    value = assets.get("assets")
    return value if isinstance(value, Mapping) else None


def _registry_path(request: RenderRequest) -> Path:
    if request.assets_registry_path is None:
        return Path.cwd() / "assets.json"
    return Path(request.assets_registry_path).expanduser().resolve()


def _asset_path(
    entry: Mapping[str, Any],
    *,
    asset_id: str,
    assets_path: Path,
) -> Path:
    if _nonempty(entry.get("url")):
        raise ValueError(
            f"Asset {asset_id!r} is remote; rendering.ffmpeg requires a local source file"
        )
    file_value = entry.get("file")
    if not isinstance(file_value, str) or not file_value:
        raise ValueError(f"Asset {asset_id!r} has no local source file")
    path = Path(file_value).expanduser()
    if not path.is_absolute():
        path = (assets_path.parent / path).resolve()
    else:
        path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Asset {asset_id!r} source is missing: {path}")
    return path


def _png_has_transparency(path: Path) -> bool:
    """Inspect PNG headers for alpha, including palette transparency."""
    try:
        with path.open("rb") as stream:
            if stream.read(8) != b"\x89PNG\r\n\x1a\n":
                return False
            colour_type: int | None = None
            while True:
                raw_length = stream.read(4)
                if len(raw_length) != 4:
                    return False
                length = struct.unpack(">I", raw_length)[0]
                chunk_type = stream.read(4)
                if len(chunk_type) != 4 or length > 16 * 1024 * 1024:
                    return False
                payload = stream.read(length)
                if len(payload) != length or len(stream.read(4)) != 4:
                    return False
                if chunk_type == b"IHDR":
                    if length != 13:
                        return False
                    colour_type = payload[9]
                    if colour_type in {4, 6}:
                        return True
                elif chunk_type == b"tRNS":
                    if colour_type in {0, 2}:
                        return True
                    if colour_type == 3 and any(alpha < 255 for alpha in payload):
                        return True
                elif chunk_type in {b"IDAT", b"IEND"}:
                    return False
    except OSError:
        return False


def _probe_duration(probe: MediaProbe) -> float | None:
    if probe.duration_seconds is not None:
        return float(probe.duration_seconds)
    if probe.duration_rational is not None:
        numerator, denominator = probe.duration_rational
        return numerator / denominator
    return None


def _is_still_asset(entry: Mapping[str, Any]) -> bool:
    """Return whether an asset is a source image with looped render semantics."""

    kind = str(entry.get("type", "")).lower()
    if kind in {"image", "still", "image/png", "image/jpeg", "image/webp"}:
        return True
    file_value = entry.get("file")
    return isinstance(file_value, str) and Path(file_value).suffix.lower() in {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".gif",
        ".bmp",
        ".tif",
        ".tiff",
    }


def _source_duration(entry: Mapping[str, Any], probe: MediaProbe) -> float | None:
    """Resolve a finite source bound, including compiled still-image windows.

    Still images intentionally have no intrinsic duration in ffprobe.  A
    compiler-provided positive ``duration`` is valid only for a typed image;
    all ordinary media continues to require probe-derived duration evidence.
    """

    probed = _probe_duration(probe)
    if probed is not None:
        return probed
    if not _is_still_asset(entry):
        return None
    declared = entry.get("duration")
    if isinstance(declared, bool) or not isinstance(declared, (int, float)):
        return None
    declared_float = float(declared)
    return declared_float if math.isfinite(declared_float) and declared_float > 0 else None


def _requested_ownership(
    request: RenderRequest,
    *,
    has_audio_clips: bool,
) -> tuple[AudioOwnership, list[str]]:
    natural = AudioOwnership.RENDERED if has_audio_clips else AudioOwnership.NONE
    ownership = natural
    reasons: list[str] = []
    if request.audio is AudioOwnership.PASSTHROUGH and not has_audio_clips:
        ownership = AudioOwnership.PASSTHROUGH
    elif request.audio is not None and request.audio is not natural:
        reasons.append(
            f"audio={request.audio.value!r} is incompatible with timeline audio ownership {natural.value!r}"
        )
    if request.profile is not None and request.profile.has_audio != (
        ownership is AudioOwnership.RENDERED
    ):
        reasons.append(
            "requested profile audio fields do not match rendering.ffmpeg audio ownership"
        )
    return ownership, reasons


def _whole_media_optimization(
    timeline_data: Mapping[str, Any],
    assets: Mapping[str, Any],
    probes: Mapping[str, MediaProbe],
) -> bool:
    tracks = {
        track.get("id"): track
        for track in timeline_data.get("tracks", [])
        if isinstance(track, Mapping)
    }
    visual = [
        clip
        for clip in timeline_data.get("clips", [])
        if isinstance(clip, Mapping)
        and clip.get("clipType") == "media"
        and tracks.get(clip.get("track"), {}).get("kind") == "visual"
    ]
    table = _assets_table(assets)
    if len(visual) != 1 or table is None:
        return False
    clip = visual[0]
    entry = table.get(clip.get("asset"))
    if not isinstance(entry, Mapping):
        return False
    media_probe = probes.get(str(clip.get("asset")))
    if media_probe is None or not media_probe.has_video_stream:
        return False
    try:
        width, height, fps = _canvas(timeline_data)
        bounds = _clip_range(clip, fps)
        duration = _number(entry.get("duration"), "asset duration")
        source_fps = _number(entry.get("fps"), "asset fps")
    except ValueError:
        return False
    probed_duration = _probe_duration(media_probe)
    probed_fps = media_probe.fps
    if probed_fps is None and media_probe.fps_rational is not None:
        numerator, denominator = media_probe.fps_rational
        probed_fps = numerator / denominator
    # Frame-accurate tolerance: at most ONE frame of drift is acceptable
    # (half a frame each way), so extra trailing frames at high FPS cannot
    # slip through a coarse 50 ms window.
    frame_tolerance = 0.5 / fps if fps > 0 else 0.0
    return (
        bounds.start == 0
        and bounds.source_from == 0
        and abs(bounds.duration - duration) < frame_tolerance
        and entry.get("resolution") == f"{width}x{height}"
        and abs(source_fps - fps) < 1e-6
        and probed_duration is not None
        and abs(bounds.duration - probed_duration) < frame_tolerance
        and media_probe.width == width
        and media_probe.height == height
        and probed_fps is not None
        and abs(probed_fps - fps) < 1e-6
        and (media_probe.video_codec or "") == "h264"
        and (media_probe.pixel_format or "") == "yuv420p"
        and _probe_time_base_matches(media_probe, (1, _mp4_time_base(Fraction(fps))[1]))
    )


_CUT_LIST_CLIP_KEYS = frozenset({"transition", *_POSITION_KEYS, *_CROP_KEYS, *_EFFECT_KEYS})


def _colour_state(probe: MediaProbe) -> str | None:
    """``"bt709"`` or ``"untagged"`` when a stream may be tagged BT.709 limited by copy; else ``None``."""

    streams = probe._raw.get("streams") if isinstance(probe._raw, Mapping) else None
    video = next(
        (
            s
            for s in streams or ()
            if isinstance(s, Mapping) and s.get("codec_type") == "video"
        ),
        None,
    )
    if video is None:
        return "untagged"  # no raw evidence; the stream carries no colour tags we can see
    values = [video.get(k) for k in ("color_space", "color_primaries", "color_transfer")]
    values = [None if v in (None, "", "unknown", "unspecified") else v for v in values]
    if video.get("color_range") not in (None, "", "unknown", "tv"):
        return None
    if all(v is None for v in values):
        return "untagged"
    return "bt709" if all(v == "bt709" for v in values) else None


def _whole_media_cut_list(
    timeline_data: Mapping[str, Any],
    assets: Mapping[str, Any],
    probes: Mapping[str, MediaProbe],
) -> list[Mapping[str, Any]] | None:
    """The base clips, in order, when the film is a stream-copyable cut list; else ``None``.

    Every picture clip must be a plain ``media`` clip on a visual track that plays
    its whole source (``from == 0``, canonical frame count == probed frame count),
    the clips must tile the frame line from 0 without gap or overlap, and every
    probe must agree on codec, profile, pixel format, size, fps and time base and
    match the canvas. A single clip keeps the exact-duration rule of the
    one-clip optimization; two or more use the integer frame count.
    """

    tracks = {
        track.get("id"): track
        for track in timeline_data.get("tracks", [])
        if isinstance(track, Mapping)
    }
    table = _assets_table(assets)
    visual = [
        clip
        for clip in timeline_data.get("clips", [])
        if isinstance(clip, Mapping)
        and clip.get("clipType") == "media"
        and tracks.get(clip.get("track"), {}).get("kind") == "visual"
    ]
    if not visual or table is None:
        return None
    try:
        width, height, fps = _canvas(timeline_data)
    except ValueError:
        return None
    ordered = sorted(visual, key=lambda c: clip_start_frame(c, fps))
    cursor = 0
    reference: tuple[Any, ...] | None = None
    for clip in ordered:
        if _is_static_hold_clip(clip) or any(key in clip for key in _CUT_LIST_CLIP_KEYS):
            return None
        entry = table.get(clip.get("asset"))
        probe = probes.get(str(clip.get("asset")))
        if not isinstance(entry, Mapping) or probe is None or not probe.has_video_stream:
            return None
        try:
            bounds = _clip_range(clip, fps)
        except ValueError:
            return None
        if bounds.start != cursor or bounds.source_from != 0:
            return None
        cursor = bounds.end
        if (probe.width, probe.height) != (width, height) or probe.fps_rational is None:
            return None
        if Fraction(*probe.fps_rational) != fps:
            return None
        if probe.frames != bounds.end - bounds.start:
            return None
        if (probe.video_codec or "") != "h264" or (probe.pixel_format or "") != "yuv420p":
            return None
        if not _probe_time_base_matches(probe, (1, _mp4_time_base(Fraction(fps))[1])):
            return None
        if _colour_state(probe) is None:
            return None
        signature = (probe.video_profile, probe.video_level, probe.time_base)
        if reference is None:
            reference = signature
        elif signature != reference:
            return None
    return ordered


_UNDECLARED_COLOUR_VALUES = frozenset({None, "", "unknown", "unspecified"})


def _source_in_film_colour_state(probe: MediaProbe) -> bool:
    """An opaque 8-bit 4:2:0 YUV source that declares the film's BT.709 matrix.

    A range the source does not declare needs no conversion: FFmpeg reads an
    undeclared YUV range as limited, which is the film's range.  Everything
    else keeps the RGBA spine as before, because the RGBA path does more than
    re-quantise it: an undeclared matrix is read as BT.601 and converted to
    BT.709, a full-range source is expanded, and an alpha plane, RGB, another
    depth or chroma layout needs a real conversion.
    """

    # ``format=yuva420p`` copies this one pixel format plane for plane.
    if (probe.pixel_format or "") != "yuv420p":
        return False
    video = _picture_stream(probe)
    if video is None:
        return False
    range_name = video.get("color_range")
    if range_name != "tv" and range_name not in _UNDECLARED_COLOUR_VALUES:
        return False
    return video.get("color_space") == "bt709"


def _picture_stream(probe: MediaProbe) -> Mapping[str, Any] | None:
    """The stream the probe's own video fields come from.

    The same choice ``astrid.core.media`` makes for ``pixel_format`` and the
    dimensions: the first video stream that is not an attached picture.
    """
    streams = probe._raw.get("streams") if isinstance(probe._raw, Mapping) else None
    return next(
        (
            stream
            for stream in streams or ()
            if isinstance(stream, Mapping)
            and stream.get("codec_type") == "video"
            and not (
                isinstance(stream.get("disposition"), Mapping)
                and stream["disposition"].get("attached_pic") in {1, True, "1"}
            )
        ),
        None,
    )


def _av_rescale(value: int, numerator: int, denominator: int) -> int:
    """libavutil ``av_rescale`` (nearest, halves away from zero) on positives."""
    return (value * numerator + denominator // 2) // denominator


def _scaled_size(probe: MediaProbe, width: int, height: int) -> tuple[int, int]:
    """The size ``scale=WIDTH:HEIGHT:force_original_aspect_ratio=decrease`` gives a source.

    ``ff_scale_adjust_dimensions``: the two axes are scaled to fit and each
    takes the smaller of its own and the canvas size.  The aspect ratio it
    keeps is the sample grid's, not the display aspect ratio.
    """
    scaled_w = min(_av_rescale(height, probe.width, probe.height), width)
    scaled_h = min(_av_rescale(width, probe.height, probe.width), height)
    return scaled_w, scaled_h


def _centres_on_the_chroma_grid(probe: MediaProbe, width: int, height: int) -> bool:
    """Whether ``pad`` on ``yuva420p`` keeps the whole scaled picture where it goes.

    ``pad`` rounds the input size and the x and y offset down to the chroma
    grid of its format.  On an odd scaled size or at an odd centring offset
    that drops the picture's last column or row and shifts it by a pixel,
    where the RGBA spine (no chroma grid) keeps all of it.  Such a clip keeps
    the RGBA spine.
    """
    if probe.width is None or probe.height is None:
        return False
    scaled_w, scaled_h = _scaled_size(probe, width, height)
    offsets = ((width - scaled_w) // 2, (height - scaled_h) // 2)
    return all(value % 2 == 0 for value in (scaled_w, scaled_h, *offsets))


def _is_rotated(probe: MediaProbe) -> bool:
    """A display rotation is applied before the graph, so the probe's size is not the scaled one."""
    video = _picture_stream(probe)
    for side_data in (video or {}).get("side_data_list") or []:
        if isinstance(side_data, Mapping) and "rotation" in side_data:
            try:
                return float(side_data["rotation"]) != 0.0
            except (TypeError, ValueError):
                return True
    return False


def _yuv_spine(
    timeline_data: Mapping[str, Any],
    assets: Mapping[str, Any],
    probes: Mapping[str, MediaProbe],
) -> bool:
    """Whether every picture clip's source lets the layered spine stay in YUV.

    The layered graph overlays each clip on a black base.  With this evidence
    the base and the clips are ``yuva420p`` and blend in YUV, so no limited-
    range source is converted to RGB and back before the BT.709 conversion at
    the end of the graph.  One clip without it keeps the whole spine RGBA.

    A clip also needs to land whole on the canvas's chroma grid (see
    ``_centres_on_the_chroma_grid``): an odd scaled size or offset, or a
    rotated source whose scaled size this does not predict, keeps RGBA.
    """

    table = _assets_table(assets)
    if table is None:
        return False
    tracks = {
        track.get("id"): track
        for track in timeline_data.get("tracks", [])
        if isinstance(track, Mapping)
    }
    picture_clips = [
        clip
        for clip in timeline_data.get("clips", [])
        if isinstance(clip, Mapping)
        and is_media_clip(clip, tracks.get(clip.get("track"), {}))
        and tracks.get(clip.get("track"), {}).get("kind") == "visual"
    ]
    if not picture_clips:
        return False
    try:
        width, height, _fps = _canvas(timeline_data)
    except ValueError:
        return False
    for clip in picture_clips:
        probe = probes.get(str(clip.get("asset")))
        if probe is None or not probe.has_video_stream:
            return False
        if not _source_in_film_colour_state(probe):
            return False
        if _is_rotated(probe) or not _centres_on_the_chroma_grid(probe, width, height):
            return False
    return True


def _probe_time_base_matches(
    probe: MediaProbe, expected: tuple[int, int]
) -> bool:
    """The probed stream time base must equal the canonical MP4 timescale."""
    if probe.time_base is None:
        return False
    return Fraction(*probe.time_base) == Fraction(*expected)


ACCEPTED_ALIAS_TIME_BASE = (1, 90000)


def _profile_support_reasons(
    request: RenderRequest, timeline_data: Mapping[str, Any]
) -> list[str]:
    """Fail closed when the requested profile deviates from what the FFmpeg
    backend actually produces (canvas dims/fps, codecs, pixel format, and
    canonical audio rate/layout).

    An audio-only profile is a bounce: the canvas is only the clock the mix
    runs on, nothing is encoded as picture, and the container's lossless codec
    replaces AAC.
    """
    profile = request.profile
    if profile is None:
        return []
    reasons: list[str] = []
    try:
        width, height, fps = _canvas(timeline_data)
    except ValueError:
        return reasons  # canvas failure already reported elsewhere
    from astrid.packs.rendering.shared.rendering_backend import _timeline_alpha

    alpha = _timeline_alpha(timeline_data)
    audio_only = profile.is_audio_only
    checks = (
        (("fps", profile.fps_rational, (fps, 1)),)
        if audio_only
        else (
            ("width", profile.width, width),
            ("height", profile.height, height),
            ("fps", profile.fps_rational, (fps, 1)),
            ("time_base", profile.time_base, (1, 90000) if alpha or "review" in request.metadata else _mp4_time_base(Fraction(fps))),
            ("container", profile.container, "mov" if alpha else "mp4"),
            ("video_codec", profile.video_codec, "prores" if alpha else "h264"),
            ("pixel_format", profile.pixel_format, "yuva444p12le" if alpha else "yuv420p"),
        )
    )
    for field, requested, produced in checks:
        if requested is None:
            continue
        if field == "time_base":
            # 1/90000 is the Remotion/threejs pin; the mp4 timescale is a muxer
            # detail, so accept it and report the timescale actually written.
            equal = _rational_equal(requested, produced) or _rational_equal(
                requested, ACCEPTED_ALIAS_TIME_BASE
            )
        elif field == "fps":
            equal = _rational_equal(requested, produced)
        else:
            equal = requested == produced
        if not equal:
            reasons.append(
                f"requested profile {field}={requested!r} is not produced by "
                f"rendering.ffmpeg (produces {produced!r})"
            )
    # The command does NOT pin video_profile/video_level (libx264 picks the
    # encoder default; stream-copy preserves whatever the source has). A
    # request pinning them cannot be guaranteed at support time, so fail
    # closed rather than report success and fail strict post-render
    # validation.
    for field, requested in (
        ("video_profile", profile.video_profile),
        ("video_level", profile.video_level),
    ):
        if requested is not None:
            reasons.append(
                f"requested profile {field}={requested!r} cannot be guaranteed "
                f"by rendering.ffmpeg (encoder default or stream-copy preserves "
                f"source values; omit {field} to use defaults)"
            )
    if audio_only:
        for field in ("video_codec", "pixel_format"):
            requested = getattr(profile, field)
            if requested != NO_PICTURE_CODEC:
                reasons.append(
                    f"an audio-only bounce encodes no picture, but the requested "
                    f"profile {field}={requested!r} (a bounce declares "
                    f"{NO_PICTURE_CODEC!r})"
                )
    if profile.has_audio:
        for field, requested, produced in (
            ("audio_sample_rate", profile.audio_sample_rate, 48000),
            ("audio_channel_layout", profile.audio_channel_layout, "stereo"),
            (
                "audio_codec",
                profile.audio_codec,
                AUDIO_ONLY_CODECS[profile.container] if audio_only else ("pcm_s16le" if alpha else "aac"),
            ),
        ):
            if requested is not None and requested != produced:
                reasons.append(
                    f"requested profile {field}={requested!r} is not produced by "
                    f"rendering.ffmpeg (produces {produced!r})"
                )
    elif audio_only:
        reasons.append(
            "an audio-only bounce needs audio_codec, audio_sample_rate and "
            "audio_channel_layout; omit --profile with --audio-only"
        )
    return reasons


def _fps_int(fps_rational: tuple[int, int] | None) -> int | None:
    if fps_rational is None:
        return None
    num, den = fps_rational
    return num // den if den and num % den == 0 else None


def _rational_equal(a: Any, b: Any) -> bool:
    try:
        return Fraction(*a) == Fraction(*b)
    except (TypeError, ValueError, ZeroDivisionError):
        return False


def _canvas(timeline_data: Mapping[str, Any]) -> tuple[int, int, int]:
    from astrid.core.rendering.profile import explicit_timeline_canvas
    explicit = explicit_timeline_canvas(timeline_data)
    if explicit is not None:
        values = [explicit[key] for key in ('width', 'height', 'fps')]
        if any(isinstance(v, bool) or not isinstance(v, int) or v <= 0 for v in values):
            raise ValueError('Canvas dimensions and fps must be positive integers')
        return tuple(values)
    overrides = timeline_data.get("theme_overrides")
    visual = overrides.get("visual") if isinstance(overrides, Mapping) else None
    canvas = visual.get("canvas") if isinstance(visual, Mapping) else None
    canvas = canvas if isinstance(canvas, Mapping) else {}
    values: list[int] = []
    for key, default in (("width", 1920), ("height", 1080), ("fps", 30)):
        value = canvas.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise ValueError(f"Canvas {key} must be a positive integer")
        values.append(value)
    return values[0], values[1], values[2]


def _has_canvas_override(timeline_data: Mapping[str, Any]) -> bool:
    overrides = timeline_data.get("theme_overrides")
    visual = overrides.get("visual") if isinstance(overrides, Mapping) else None
    return isinstance(visual, Mapping) and visual.get("canvas") is not None


def _theme_canvas_reasons(
    request: RenderRequest, timeline_data: Mapping[str, Any]
) -> list[str]:
    """Refuse a canvas this renderer would not draw on.

    Remotion takes the canvas from ``theme_overrides.visual.canvas`` and, when
    the timeline has none, from the resolved theme (the pinned ``theme.json``
    the request names, else the built-in default). This renderer reads only the
    timeline's override and then 1920x1080 at 30 fps, so a resolved theme with
    another canvas would be rendered on the wrong one.
    """

    remotion_config = request.backend_config.get("rendering.remotion", {})
    theme_path = remotion_config.get("theme_path") if isinstance(remotion_config, Mapping) else None
    return theme_canvas_reasons_for(theme_path, timeline_data)


def theme_canvas_reasons_for(
    theme_path: str | os.PathLike[str] | None, timeline_data: Mapping[str, Any]
) -> list[str]:
    """The canvas refusal of :func:`_theme_canvas_reasons`, from a theme path alone.

    Callers outside a render (the visualize frame grab) use this, so that they
    need not build a ``RenderRequest``, whose construction validates against the
    task's inherited verified source.
    """

    from astrid.core.rendering.profile import explicit_timeline_canvas
    if explicit_timeline_canvas(timeline_data) is not None or _has_canvas_override(timeline_data):
        return []
    try:
        theme = load_runtime_theme(theme_path) if theme_path else builtin_theme()
    except ThemeValidationError as exc:
        return [f"rendering.ffmpeg cannot resolve the theme canvas: {exc}"]
    canvas = theme["visual"]["canvas"]
    resolved = (canvas["width"], canvas["height"], canvas["fps"])
    if resolved != _canvas(timeline_data):
        width, height, fps = resolved
        return [
            f"rendering.ffmpeg draws the timeline's canvas, but the resolved theme {theme.get('id')!r} "
            f"declares {width}x{height} at {fps:g} fps"
        ]
    return []


# Embedded audio on a visual clip is only refused when it is audible.  Astrid's
# own Remotion-family renders always mux a silent AAC track
# (--enforce-audio-track), which FFmpeg would discard without losing anything.
SILENCE_PEAK_DB = -70.0
SilenceProbe = Callable[[Path], bool]
_SILENCE_CACHE: dict[str, bool] = {}
_MAX_VOLUME = re.compile(r"max_volume:\s*(-?inf|-?[0-9.]+)\s*dB")


def _asset_digest(entry: Mapping[str, Any], path: Path) -> str:
    for field in ("digest", "content_sha256", "sha256", "hash"):
        value = entry.get(field)
        if isinstance(value, str) and value:
            return value.removeprefix("sha256:")
    sha = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            sha.update(chunk)
    return sha.hexdigest()


def probe_audio_silent(path: Path, ffmpeg: str = "ffmpeg") -> bool:
    """True when the first audio stream's peak is at or below SILENCE_PEAK_DB.

    Raises when the stream cannot be measured, so callers fail closed.
    """

    result = subprocess.run(
        [ffmpeg, "-hide_banner", "-nostdin", "-v", "info", "-i", str(path),
         "-map", "0:a:0", "-af", "volumedetect", "-vn", "-f", "null", "-"],
        capture_output=True, text=True, timeout=300, check=True,
    )
    match = _MAX_VOLUME.search(result.stderr)
    if match is None:
        raise RuntimeError("volumedetect reported no max_volume")
    return float(match.group(1)) <= SILENCE_PEAK_DB


def _embedded_audio_is_silent(
    entry: Mapping[str, Any],
    path: Path,
    silence_probe: SilenceProbe,
) -> bool:
    """Cached by asset digest; any failure means "not known silent"."""
    try:
        digest = _asset_digest(entry, path)
        if digest not in _SILENCE_CACHE:
            _SILENCE_CACHE[digest] = bool(silence_probe(path))
        return _SILENCE_CACHE[digest]
    except Exception:  # noqa: BLE001 - fail closed
        return False


def _default_element_claim(clip: Mapping[str, Any]) -> Any:
    """The claim of ``clip`` when the caller supplies no resolver (host default)."""

    from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import renderer_for

    return renderer_for(clip)


def _registry_reasons(
    request: RenderRequest, assets: Mapping[str, Any]
) -> tuple[list[str], Mapping[str, Any], Path]:
    """The assets table and registry path, with any refusal of the registry itself."""
    reasons: list[str] = []
    table = _assets_table(assets)
    if table is None:
        reasons.append("assets registry must contain an assets object")
        table = {}
    assets_path = _registry_path(request)
    if request.materialized_root is not None and assets_path.is_file():
        try:
            # The host has already staged and verified these objects. This
            # defense-in-depth check proves the derived registry still points
            # only inside that attempt-local root and that its digests match.
            with AssetMaterializer(
                assets_path,
                materialized_objects=request.materialized_objects,
                materialized_root=request.materialized_root,
                allow_derived_files=True,
            ):
                pass
        except Exception as exc:  # noqa: BLE001 - folded into support evidence
            reasons.append(f"attempt-local managed assets are not renderable: {exc}")
    return reasons, table, assets_path


def _probed_clip_reasons(
    media_clips: Sequence[Mapping[str, Any]],
    tracks: Mapping[str, Mapping[str, Any]],
    table: Mapping[str, Any],
    assets_path: Path,
    *,
    probe_media: Probe,
    binary_available: Mapping[str, bool],
    probe_silence: SilenceProbe,
    audio_only: bool = False,
) -> tuple[list[str], dict[str, MediaProbe]]:
    """Probe every media clip's source and refuse what this renderer cannot read.

    A picture render needs each visual source's video stream and its bounds. An
    audio-only bounce renders no picture and skips those two checks; it still
    refuses audible embedded audio on a visual clip, which the mix would discard.
    """
    reasons: list[str] = []
    probes: dict[str, MediaProbe] = {}
    for clip in media_clips:
        clip_id = clip.get("id")
        asset_id = clip.get("asset")
        if not isinstance(asset_id, str) or not asset_id:
            reasons.append(f"Clip {clip_id!r} has no asset")
            continue
        entry = table.get(asset_id)
        if not isinstance(entry, Mapping):
            reasons.append(f"Clip {clip_id!r} references missing asset {asset_id!r}")
            continue
        try:
            path = _asset_path(entry, asset_id=asset_id, assets_path=assets_path)
        except (ValueError, FileNotFoundError) as exc:
            reasons.append(str(exc))
            continue
        if asset_id not in probes and binary_available["ffprobe"]:
            try:
                probed = probe_media(path)
                if not isinstance(probed, MediaProbe):
                    raise TypeError("probe did not return MediaProbe")
                probes[asset_id] = probed
            except Exception as exc:
                reasons.append(f"Asset {asset_id!r} cannot be probed: {exc}")

        media_probe = probes.get(asset_id)
        if media_probe is None:
            continue
        track = tracks.get(clip.get("track"), {})
        kind = track.get("kind")
        picture_clip = kind == "visual" and not audio_only
        if picture_clip and not media_probe.has_video_stream:
            reasons.append(
                f"Visual clip {clip_id!r} source {asset_id!r} has no video stream"
            )
        if kind == "audio" and not media_probe.has_audio_stream:
            reasons.append(
                f"Audio clip {clip_id!r} source {asset_id!r} has no audio stream"
            )
        if kind == "visual" and media_probe.has_audio_stream:
            try:
                gain = effective_gain(track, clip)
            except ValueError:
                gain = 0.0
            if gain != 0.0 and not _embedded_audio_is_silent(entry, path, probe_silence):
                reasons.append(
                    f"Visual clip {clip_id!r} requests embedded audio that rendering.ffmpeg would discard"
                )
        if _is_static_hold_clip(clip) or (kind == "visual" and audio_only):
            continue
        try:
            _, source_to = _source_bounds(clip)
        except ValueError:
            continue
        source_duration = _source_duration(entry, media_probe)
        if source_duration is None:
            reasons.append(
                f"Asset {asset_id!r} has no probed duration for source-bound validation"
            )
        elif source_to > source_duration + _SOURCE_BOUND_TOLERANCE_SECONDS:
            reasons.append(
                f"Clip {clip_id!r} source bound {source_to:.6f} exceeds "
                f"asset {asset_id!r} duration {source_duration:.6f}"
            )
    return reasons, probes


def _audio_bounce_support(
    request: RenderRequest,
    timeline_data: Mapping[str, Any],
    assets: Mapping[str, Any],
    *,
    reasons: list[str],
    probe_media: Probe,
    binary_available: Mapping[str, bool],
    probe_silence: SilenceProbe,
) -> SupportReport:
    """Support evidence for a picture-less bounce of the mix.

    Nothing of the picture is produced, so text, element and visual clips are
    not judged as picture. The audio clips the mix reads are validated and
    probed exactly as a picture render probes them.
    """
    reasons = list(reasons)
    reasons.extend(_unapplied_timeline_reasons(timeline_data))
    raw_tracks = timeline_data.get("tracks")
    raw_clips = timeline_data.get("clips")
    if not isinstance(raw_tracks, list):
        reasons.append("timeline tracks must be an array")
    if not isinstance(raw_clips, list):
        reasons.append("timeline clips must be an array")
    tracks = {
        track.get("id"): track
        for track in (raw_tracks if isinstance(raw_tracks, list) else [])
        if isinstance(track, Mapping)
    }
    media_clips = [
        clip
        for clip in (raw_clips if isinstance(raw_clips, list) else [])
        if isinstance(clip, Mapping) and is_media_clip(clip, tracks.get(clip.get("track"), {}))
    ]
    audio_clips = [
        clip
        for clip in media_clips
        if tracks.get(clip.get("track"), {}).get("kind") == "audio"
    ]
    if not audio_clips:
        reasons.append(
            "an audio-only bounce needs an audio clip on an audio track; "
            "the timeline has none"
        )
    for track in tracks.values():
        if track.get("kind") == "audio":
            reasons.extend(_validate_track_semantics(track))
    for clip in audio_clips:
        reasons.extend(_validate_clip_semantics(clip, tracks.get(clip.get("track"), {})))

    registry_reasons, table, assets_path = _registry_reasons(request, assets)
    reasons.extend(registry_reasons)
    clip_reasons, _probes = _probed_clip_reasons(
        media_clips, tracks, table, assets_path,
        probe_media=probe_media, binary_available=binary_available,
        probe_silence=probe_silence, audio_only=True,
    )
    reasons.extend(clip_reasons)

    ownership, ownership_reasons = _requested_ownership(
        request, has_audio_clips=bool(audio_clips)
    )
    reasons.extend(ownership_reasons)
    reasons.extend(_profile_support_reasons(request, timeline_data))
    reasons = _dedupe(reasons)
    return SupportReport(
        schema_version=SCHEMA_VERSION,
        supported=not reasons,
        reasons=reasons,
        features={
            # A bounce has no picture to copy, overlay or pass through Remotion.
            "audio_only": True,
            "media_only": False,
            "full_timeline": request.window is None,
            "windows": request.window is not None,
            "sequential_audio": True,
            "audio_reactive_colour": False,
            "text_overlay": False,
            "fade_envelope": False,
            "whole_media": False,
            "whole_media_optimization": False,
            "stream_copy": False,
            "concat_copy": False,
            "static_image_overlay": False,
            "element_pass": False,
            "audio_ownership": ownership.value,
        },
        alternatives=[],
        backend=BACKEND_ID,
        backend_version=BACKEND_VERSION,
    )


def support(
    request: RenderRequest,
    timeline_data: Mapping[str, Any],
    assets: Mapping[str, Any],
    *,
    probe: Probe | None = None,
    which: BinaryResolver | None = None,
    element_runtime_problem: Callable[[], str | None] | None = None,
    element_claim: Callable[[Mapping[str, Any]], Any] | None = None,
    element_resolution_problem: Callable[[Mapping[str, Any]], str | None] | None = None,
    python_runtime_problem: Callable[[], str | None] | None = None,
    silence_probe: SilenceProbe | None = None,
) -> SupportReport:
    """Return strict support evidence for one already-decoded request.

    Element clips are accepted when the runtime their bound runner requires is
    usable: ``element_runtime_problem`` reports on the Remotion capture runtime
    and ``python_runtime_problem`` on admitted pack renderer code, each
    returning ``None`` when usable.  ``element_claim`` resolves a clip's
    renderer claim (its runner states the requirement, so no adapter name is
    compared); ``element_resolution_problem`` says why a clip's pinned element
    reference does not resolve, which is reported instead of letting the clip
    pass for a Remotion element.
    """

    reasons: list[str] = []
    probe_media = probe or ffprobe_metadata_strict
    resolve_binary = which or shutil.which
    probe_silence = silence_probe or (
        lambda p: probe_audio_silent(p, resolve_binary("ffmpeg") or "ffmpeg")
    )
    binary_available: dict[str, bool] = {}
    for binary in ("ffmpeg", "ffprobe"):
        available = resolve_binary(binary) is not None
        binary_available[binary] = available
        if not available:
            reasons.append(f"required binary is unavailable: {binary}")

    reasons.extend(_window_reasons(request, timeline_data))
    config = request.backend_config.get(BACKEND_ID, {})
    if config:
        reasons.append(
            "rendering.ffmpeg does not accept backend-specific configuration"
        )
    if request.assets_registry_path is None:
        reasons.append("rendering.ffmpeg requires an assets registry")
    try:
        _canvas(timeline_data)
    except ValueError as exc:
        reasons.append(str(exc))
    else:
        reasons.extend(_theme_canvas_reasons(request, timeline_data))
    if request.profile is not None and request.profile.is_audio_only:
        return _audio_bounce_support(
            request,
            timeline_data,
            assets,
            reasons=reasons,
            probe_media=probe_media,
            binary_available=binary_available,
            probe_silence=probe_silence,
        )
    reasons.extend(structural_reasons(timeline_data, allow_elements=True, element_claim=element_claim))
    elements = element_clips(timeline_data)
    if elements:
        from astrid.packs.rendering.rendering.renderers.threejs import element as threejs
        worlds = [clip for clip in elements if clip.get("clipType") == threejs.CLIP_TYPE]
        if worlds:
            reasons.extend(threejs.support_reasons(timeline_data))
        unresolved = {}
        for clip in elements:
            why = element_resolution_problem(clip) if element_resolution_problem is not None else None
            if why:
                unresolved[id(clip)] = why
                reasons.append(f"Clip {clip.get('id')!r}: {why}")
        from astrid.packs.rendering.rendering.renderers import clip_runner

        resolved = [clip for clip in elements if id(clip) not in unresolved]
        python_clips = []
        remotion_clips = []
        for clip in resolved:
            try:
                claim = element_claim(clip) if element_claim is not None else _default_element_claim(clip)
                # The bound runner, not the adapter's spelling, states the runtime.
                runner = clip_runner.bind(claim)
            except Exception as exc:  # noqa: BLE001 - report invalid renderer claims
                reasons.append(f"Clip {clip.get('id')!r}: {exc}")
                continue
            if clip_runner.CAPTURE_RUNTIME in runner.requirements:
                remotion_clips.append(clip)
            else:
                reasons.extend(pack_renderer_clip_reasons(clip))
                python_clips.append(clip)
        problem = (
            None if not remotion_clips
            else "rendering.ffmpeg was given no Remotion runtime for its element pass"
            if element_runtime_problem is None
            else element_runtime_problem()
        )
        if problem:
            reasons.extend(
                f"Clip {clip.get('id')!r} has unsupported clip kind {clip.get('clipType')!r} "
                f"without the Remotion element pass: {problem}"
                for clip in remotion_clips
            )
        python_problem = (
            None if not python_clips
            else "rendering.ffmpeg was given no Python runtime for its element pass"
            if python_runtime_problem is None
            else python_runtime_problem()
        )
        if python_problem:
            reasons.extend(
                f"Clip {clip.get('id')!r} has unsupported clip kind {clip.get('clipType')!r} "
                f"without the Python element adapter: {python_problem}"
                for clip in python_clips
            )

    registry_reasons, table, assets_path = _registry_reasons(request, assets)
    reasons.extend(registry_reasons)
    tracks = {
        track.get("id"): track
        for track in timeline_data.get("tracks", [])
        if isinstance(track, Mapping)
    }
    media_clips = [
        clip
        for clip in timeline_data.get("clips", [])
        if isinstance(clip, Mapping) and is_media_clip(clip, tracks.get(clip.get("track"), {}))
    ]
    audio_clips = [
        clip
        for clip in media_clips
        if tracks.get(clip.get("track"), {}).get("kind") == "audio"
    ]
    text_clips = [
        clip
        for clip in timeline_data.get("clips", [])
        if isinstance(clip, Mapping) and clip.get("clipType") == "text"
    ]
    static_overlay_clips = [
        clip for clip in media_clips if _is_static_hold_clip(clip)
    ]
    if text_clips:
        for bold in sorted({text_wants_bold(clip) for clip in text_clips}):
            if _resolve_font_path(bold=bold) is None:
                reasons.append(
                    "no TTF font found for text rendering (searched "
                    "Supplemental Arial, /Library/Fonts Arial, DejaVu)"
                )
    from astrid.packs.rendering.shared.rendering_backend import _timeline_alpha

    alpha = _timeline_alpha(timeline_data)
    review = request.metadata.get("review") is not None
    # Review/alpha retain the capture route's always-muxed audio, including
    # silence. An explicit rendered-audio request can ask for the same thing;
    # ordinary visual-only requests keep their existing NONE contract.
    mux_audio = bool(audio_clips) or alpha or review or request.audio is AudioOwnership.RENDERED
    ownership, ownership_reasons = _requested_ownership(
        request,
        has_audio_clips=mux_audio,
    )
    reasons.extend(ownership_reasons)

    clip_reasons, probes = _probed_clip_reasons(
        media_clips,
        tracks,
        table,
        assets_path,
        probe_media=probe_media,
        binary_available=binary_available,
        probe_silence=probe_silence,
    )
    reasons.extend(clip_reasons)

    reactive = any(
        isinstance(clip, Mapping)
        and clip.get("clipType") == audio_reactive_colour.EFFECT_ID
        for clip in timeline_data.get("clips", [])
    )
    specialization = False
    if reactive:
        try:
            spec = audio_reactive_colour.match_and_validate(
                dict(timeline_data),
                dict(assets),
                assets_path,
            )
        except Exception as exc:
            reasons.append(f"audio-reactive-colour specialization is unsupported: {exc}")
        else:
            specialization = spec is not None
    if specialization and (alpha or review):
        reasons.append("audio-reactive-colour specialization does not support review or alpha output")

    has_text_overlay = bool(text_clips)
    fade_envelope = False
    for clip in text_clips:
        try:
            fade_in, fade_out = _parse_fades(clip.get("effects"))
        except ValueError:
            continue
        if fade_in > 0 or fade_out > 0:
            fade_envelope = True
            break
    # A copied picture cannot be padded with black to the end of the sound.
    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
        picture_and_render_end_frames,
    )

    try:
        picture_end, render_end = picture_and_render_end_frames(timeline_data)
        padded = render_end > picture_end
    except (ValueError, TypeError, KeyError):
        padded = True
    # Stream copy describes the whole source and cannot cut on an arbitrary
    # frame, so a windowed render is never reported as copyable.
    whole_media = (
        request.window is None
        and not reactive
        and not alpha
        and not review
        and not elements
        and not has_text_overlay
        and not padded
        and _whole_media_optimization(timeline_data, assets, probes)
    )
    cut_list = (
        _whole_media_cut_list(timeline_data, assets, probes)
        if request.window is None and not reactive and not alpha and not review and not elements and not has_text_overlay
        and not static_overlay_clips
        and not padded
        else None
    )
    concat_copy = cut_list is not None and len(cut_list) > 1
    yuv_spine = _yuv_spine(timeline_data, assets, probes)
    features: dict[str, bool | str] = {
        "media_only": not specialization and not has_text_overlay and not elements,
        "full_timeline": request.window is None,
        "windows": request.window is not None,
        "sequential_audio": True,
        "audio_reactive_colour": specialization,
        "text_overlay": has_text_overlay,
        "fade_envelope": fade_envelope,
        "whole_media": whole_media,
        "whole_media_optimization": whole_media,
        "stream_copy": whole_media,
        "concat_copy": concat_copy,
        "static_image_overlay": bool(static_overlay_clips),
        "element_pass": bool(elements),
        "yuv_spine": yuv_spine,
        "alpha": alpha,
        "review_overlay": review,
        "audio_ownership": ownership.value,
    }
    if specialization:
        features["specialization"] = audio_reactive_colour.ADAPTER_ID

    reasons.extend(_profile_support_reasons(request, timeline_data))

    reasons = _dedupe(reasons)
    return SupportReport(
        schema_version=SCHEMA_VERSION,
        supported=not reasons,
        reasons=reasons,
        features=features,
        alternatives=list(ALTERNATIVE_BACKENDS) if reasons else [],
        backend=BACKEND_ID,
        backend_version=BACKEND_VERSION,
    )


def _window_reasons(request: RenderRequest, timeline_data: Mapping[str, Any]) -> list[str]:
    """Refuse a frame window this renderer would not honour exactly.

    A window is served by re-encoding the composed picture and the mixed audio
    cut to ``[start_frame, end_frame)`` and restarting both clocks at zero (no
    Chromium/Remotion pass is involved), so the window must name the canvas rate
    the renderer draws at and must stay inside the timeline's own render clock.
    """
    window = request.window
    if window is None:
        return []
    try:
        fps = _canvas(timeline_data)[2]
    except ValueError:
        return []
    if not _rational_equal(window.fps_rational, (fps, 1)):
        return [
            f"frame window runs at {window.fps_rational[0]}/{window.fps_rational[1]} fps "
            f"but the timeline renders at {fps} fps"
        ]
    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
        picture_and_render_end_frames,
    )

    try:
        _picture_end, render_end = picture_and_render_end_frames(timeline_data)
    except (ValueError, TypeError, KeyError):
        return []
    if window.end_frame > render_end:
        return [
            f"frame window ends at frame {window.end_frame}, beyond the timeline's "
            f"{render_end}-frame render clock"
        ]
    return []


__all__ = [
    "ALTERNATIVE_BACKENDS",
    "BACKEND_ID",
    "BACKEND_VERSION",
    "effective_gain",
    "element_clips",
    "is_element_clip",
    "structural_reasons",
    "support",
]
