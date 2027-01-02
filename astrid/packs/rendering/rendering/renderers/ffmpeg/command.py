"""Pure FFmpeg command builders for the media-spine and text-overlay renderer.

The builders read the immutable request inputs and return argv. Review text
and concat lists live in the caller's invocation scratch directory; the
builders never launch a renderer or publish an artifact.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from astrid.pack_api import load_registry
from astrid.core.rendering.contracts import AUDIO_ONLY_CODECS, AudioOwnership, FrameWindow, RenderProfile, RenderRequest
from astrid.core.timeline.duration import (
    clip_end_frame,
    clip_source_duration,
    clip_start_frame,
    clip_timeline_duration,
)


@dataclass(frozen=True)
class TextOverlaySpec:
    """One caller-rasterized text PNG composited over the video spine.

    ``path`` is the PNG file; ``at``/``end`` are absolute timeline seconds
    bounding the overlay window; ``fade_in``/``fade_out`` are seconds.
    Callers pass overlays already ordered (track array order, then ``at``,
    then clip index); later entries composite on top.
    """

    path: str
    at: float
    end: float
    fade_in: float
    fade_out: float


@dataclass(frozen=True)
class RenderCommandInputs:
    """Resolved, validated inputs used to construct one FFmpeg argv."""

    timeline_path: Path
    assets_path: Path
    output_path: Path
    timeline_data: dict[str, Any]
    registry: dict[str, Any]
    audio_sample_rate: int = 48000
    # Probe-derived evidence from strict support: stream-copy is only
    # permitted when the probe confirms the entire source (never trust
    # registry metadata alone).
    stream_copy_allowed: bool = False
    text_overlays: tuple[TextOverlaySpec, ...] = ()
    # The half-open frame window this render is restricted to. ``None`` renders
    # the whole timeline; a window re-encodes the composed picture and audio cut
    # to ``[start_frame, end_frame)`` and restarts both clocks at zero, so the
    # renderer needs no Chromium/Remotion pass to preview a range.
    window: FrameWindow | None = None
    # Set (by the caller, who owns the file) to stream-copy a conformant cut
    # list through this ffconcat list instead of running the filter graph.
    concat_list_path: Path | None = None
    theme_path: Path | None = None
    output_profile: RenderProfile | None = None
    mux_audio: bool = False
    review_filters: tuple[str, ...] = ()
    # The lossless container of a picture-less bounce of the mix (``wav`` or
    # ``flac``); ``None`` is a picture render.
    audio_container: str | None = None
    # The original clip behind each clip the host cut out of a longer one, by the
    # cut clip's id (``RenderService._window_origins``), retained by the caller
    # that sliced the timeline. It is the only authority for a fade's phase and
    # a cut's source offset; ``app`` data on a clip is never read for either.
    slice_origins: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)


def timeline_canvas(timeline_data: Mapping[str, Any]) -> tuple[int, int, int]:
    from astrid.core.rendering.profile import explicit_timeline_canvas
    explicit = explicit_timeline_canvas(timeline_data)
    if explicit is not None:
        return int(explicit['width']), int(explicit['height']), int(explicit['fps'])
    canvas = (
        timeline_data.get("theme_overrides", {})
        .get("visual", {})
        .get("canvas", {})
    )
    return (
        int(canvas.get("width", 1920)),
        int(canvas.get("height", 1080)),
        int(canvas.get("fps", 30)),
    )


def _media_clip_groups(
    timeline_data: Mapping[str, Any],
) -> tuple[list[Mapping[str, Any]], list[Mapping[str, Any]], list[Mapping[str, Any]]]:
    # Local import: support imports this package's specializations at load time.
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import (
        _is_static_hold_clip,
        is_media_clip,
    )

    tracks = {track.get("id"): track for track in timeline_data.get("tracks", [])}
    media = [
        clip for clip in timeline_data.get("clips", [])
        if is_media_clip(clip, tracks.get(clip.get("track"), {}))
    ]

    def of_kind(kind: str) -> list[Mapping[str, Any]]:
        return [c for c in media if tracks.get(c.get("track"), {}).get("kind") == kind]

    by_start = lambda clip: float(clip.get("at", 0) or 0)  # noqa: E731
    visual = of_kind("visual")
    base = sorted([c for c in visual if not _is_static_hold_clip(c)], key=by_start)
    overlays = sorted([c for c in visual if _is_static_hold_clip(c)], key=by_start)
    return base, overlays, sorted(of_kind("audio"), key=by_start)


def element_pass_picture(visual_clips: Sequence[Mapping[str, Any]]) -> bool:
    """True when the picture is nothing but windows the element pass drew.

    Such a window is the film's whole picture, and its alpha plane is blended
    on black: the documented FFmpeg/Remotion delta
    (``tests/packs/test_renderer_parity.py``). A window assembled by the
    built-in world renderer keeps the resolved theme background instead,
    exactly as media and native titles do, so it matches the whole-film
    ``rendering.threejs`` render.
    """

    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements as element_pass
    from astrid.packs.rendering.rendering.renderers.threejs.element import CLAIM

    return bool(visual_clips) and all(
        str(clip.get("asset", "")).startswith(element_pass.INTERMEDIATE_PREFIX)
        and clip.get("windowRenderer") != CLAIM.id
        for clip in visual_clips
    )


def picture_and_render_end_frames(timeline_data: Mapping[str, Any]) -> tuple[int, int]:
    """Return ``(picture_end, render_end)`` in timeline frames.

    Titles, elements and the empty theme background share the compositor's
    picture clock. Audio may extend the render past that clock (Plan 136 SWN-10).
    """
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import picture_frames

    _width, _height, fps = timeline_canvas(timeline_data)
    _, _, audio = _media_clip_groups(timeline_data)
    picture_end = picture_frames(timeline_data)
    audio_end = max((clip_end_frame(clip, fps) for clip in audio), default=0)
    return picture_end, max(picture_end, audio_end)


def _ordered_asset_keys(
    timeline_data: Mapping[str, Any], *, audio_only: bool = False
) -> list[str]:
    base, overlays, audio = _media_clip_groups(timeline_data)
    keys: list[str] = []
    for clip in ([*audio] if audio_only else [*base, *overlays, *audio]):
        key = str(clip.get("asset") or "")
        if key and key not in keys:
            keys.append(key)
    return keys


def validate_ffmpeg_media_timeline(timeline_data: Mapping[str, Any]) -> None:
    """Reject every media-timeline semantic the pure builder would discard."""

    # Local import avoids a module cycle: support owns semantic validation and
    # imports this module only for command construction helpers.
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import structural_reasons

    reasons = structural_reasons(
        timeline_data,
        allow_audio_reactive=False,
    )
    if reasons:
        raise ValueError(reasons[0])


def _input_path(raw_path: str, workspace: Path) -> Path:
    candidate = Path(raw_path).expanduser()
    return (
        candidate if candidate.is_absolute() else workspace / candidate
    ).resolve()


def _coerce_request(request: RenderRequest | Mapping[str, Any]) -> RenderRequest:
    if isinstance(request, RenderRequest):
        return request
    return RenderRequest.from_dict(request)


def resolve_render_command_inputs(
    request: RenderRequest | Mapping[str, Any],
    workspace: Path,
    *,
    slice_origins: Mapping[str, Mapping[str, Any]] | None = None,
) -> RenderCommandInputs:
    """Resolve the request's existing input files without mutating anything.

    ``slice_origins`` is the host's record of the clips it cut the request's
    timeline from (see ``RenderCommandInputs.slice_origins``); ``None`` means
    the timeline was not sliced.
    """

    normalized = _coerce_request(request)
    root = Path(workspace).resolve()
    timeline_path = _input_path(normalized.timeline_path, root)
    if normalized.assets_registry_path is None:
        raise ValueError("rendering.ffmpeg requires an assets registry")
    assets_path = _input_path(normalized.assets_registry_path, root)
    if not timeline_path.exists():
        raise FileNotFoundError(f"Timeline missing: {timeline_path}")
    if not assets_path.exists():
        raise FileNotFoundError(f"Asset registry missing: {assets_path}")
    timeline_data = json.loads(timeline_path.read_text(encoding="utf-8"))
    if not isinstance(timeline_data, dict):
        raise ValueError("timeline must contain a JSON object")
    registry = load_registry(assets_path)
    audio_container = (
        normalized.profile.container
        if normalized.profile is not None and normalized.profile.is_audio_only
        else None
    )
    if audio_container is None:
        # A bounce is judged by support alone: it needs no visual media clip.
        validate_ffmpeg_media_timeline(timeline_data)
    settings = normalized.backend_config.get("rendering.ffmpeg", {}).get("remotion", {})
    theme = settings.get("theme_path") or normalized.backend_config.get("rendering.remotion", {}).get("theme_path")
    return RenderCommandInputs(
        timeline_path=timeline_path,
        assets_path=assets_path,
        output_path=(root / "outputs" / normalized.output_name).resolve(),
        timeline_data=timeline_data,
        registry=dict(registry),
        theme_path=Path(str(theme)) if theme is not None else None,
        output_profile=normalized.profile,
        mux_audio=(normalized.audio is AudioOwnership.RENDERED
                   or (normalized.profile is not None and normalized.profile.has_audio)
                   or "review" in normalized.metadata
                   or _alpha_timeline(timeline_data)),
        window=normalized.window,
        audio_container=audio_container,
        slice_origins=dict(slice_origins or {}),
    )


def _alpha_timeline(timeline_data: Mapping[str, Any]) -> bool:
    from astrid.packs.rendering.shared.rendering_backend import _timeline_alpha

    return _timeline_alpha(timeline_data)


def _review_intervals(review: Mapping[str, Any], fps: int, frames: int) -> list[tuple[int, int, str, str | None]]:
    """The existing ReviewOverlay's half-open shot/phrase selection on frames.

    Consume the pinned projection. Never reconstruct speech from a live shot
    plan or infer timing from the caption text.
    """
    def number(value: Any) -> float | None:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            a, b = number(value[0]), number(value[1])
            return a / b if a is not None and b not in (None, 0) else None
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value) if math.isfinite(value) else None

    def edge(time: float) -> int:
        frame = max(0, min(frames, math.ceil(time * fps)))
        # Match the browser's frame/fps comparisons at floating boundaries.
        while frame > 0 and (frame - 1) / fps >= time:
            frame -= 1
        while frame < frames and frame / fps < time:
            frame += 1
        return frame

    shots = []
    for shot in review.get("shots", []):
        if not isinstance(shot, Mapping):
            raise ValueError("review shots must contain objects")
        start, hold = number(shot.get("at")), number(shot.get("hold"))
        if start is not None and hold is not None and isinstance(shot.get("name"), str):
            shots.append((edge(start), edge(start + hold), shot["name"]))
    phrases = []
    for index, phrase in enumerate((review.get("speech") or {}).get("phrases", [])):
        if not isinstance(phrase, Mapping):
            raise ValueError("review speech phrases must contain objects")
        interval = phrase.get("render_interval") or {}
        if not isinstance(interval, Mapping):
            raise ValueError("review render_interval must be an object")
        start, end = number(interval.get("start")), number(interval.get("end"))
        text = phrase.get("text")
        if (phrase.get("status") == "projected" and isinstance(text, str) and text.strip()
                and start is not None and end is not None and end > start):
            phrases.append((edge(start), edge(end), start, index, text.strip()))
    boundaries = sorted({0, frames, *(v for s in shots for v in s[:2]),
                         *(v for p in phrases for v in p[:2])})
    result = []
    for start, end in zip(boundaries, boundaries[1:]):
        names = " / ".join(name for a, b, name in shots if a <= start < b) or "No shot"
        active = sorted((p for p in phrases if p[0] <= start < p[1]), key=lambda p: (-p[2], p[3]))
        result.append((start, end, names, active[0][4] if active else None))
    return result


def _review_filters(request: RenderRequest, inputs: RenderCommandInputs, scratch: Path) -> tuple[str, ...]:
    """Draw the review UI with FFmpeg, using files for untrusted label text."""
    if "review" not in request.metadata:
        return ()
    from PIL import ImageFont

    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import picture_frames
    from astrid.packs.rendering.rendering.renderers.ffmpeg.text import (
        _resolve_font_path,
        _wrap_lines,
    )

    review = json.loads(request.metadata["review"])
    width, height, fps = timeline_canvas(inputs.timeline_data)
    output = inputs.output_profile
    out_width, out_height = (output.width, output.height) if output else (width, height)
    scale = out_width / width
    label_size = max(14, width / 80)
    caption_size = width / 48
    caption_font_path = _resolve_font_path(True)
    if caption_font_path is None:
        raise ValueError("review captions require an Arial or DejaVu Sans bold font")
    caption_font = ImageFont.truetype(str(caption_font_path), max(1, round(caption_size)))
    filters = []

    def textfile(content: str, *, expand: bool = False, **options: Any) -> str:
        path = scratch / f"review-{len(filters)}.txt"
        path.write_text(content, encoding="utf-8")
        # Escape filtergraph syntax independently from text expansion. Shot
        # names and captions never become executable filter expressions.
        escaped = str(path).replace("\\", "\\\\").replace("'", "'\\''").replace(":", "\\:")
        values = {"textfile": f"'{escaped}'", "expansion": "normal" if expand else "none",
                  "fontcolor": "white", **options}
        return "drawtext=" + ":".join(f"{key}={value}" for key, value in values.items())

    if out_height <= 360:
        size = max(14 / scale, width / 80)
        filters.append(textfile("Low Res Render", font="monospace", fontsize=size,
            x=width * .016 + size * .7, y=height * .016 + size * .45,
            box=1, boxcolor="black@0.78", boxborderw=round(size * .5)))
    # textfile expansion sees the colons directly, without filtergraph
    # quoting. Milliseconds are floored, exactly as in ReviewOverlay.tsx.
    clock = (f"%{{eif:floor(n/{fps}/3600):d:2}}:"
             f"%{{eif:mod(floor(n/{fps}/60),60):d:2}}:"
             f"%{{eif:mod(floor(n/{fps}),60):d:2}}."
             f"%{{eif:mod(floor(n/{fps}*1000),1000):d:3}}")
    for start, end, label, caption in _review_intervals(review, fps, picture_frames(inputs.timeline_data)):
        enable = f"'gte(n,{start})*lt(n,{end})'"
        literal = label.replace("\\", "\\\\").replace("%", "\\%")
        filters.append(textfile(literal + "  ·  " + clock, expand=True,
            font="monospace", fontsize=label_size,
            x=f"w-tw-{width * .016 + label_size * .7}", y=width * .016 + label_size * .45,
            box=1, boxcolor="black@0.78", boxborderw=round(label_size * .5),
            enable=enable))
        if caption is not None:
            # CSS pre-wrap, 90% of the padded caption region, with one
            # centered line at a time (drawtext otherwise left-aligns wraps).
            lines = [line for paragraph in caption.split("\n")
                     for line in _wrap_lines(caption_font, paragraph, width * .86 * .9)]
            line_height = caption_size * 1.25
            for index, line in enumerate(lines):
                filters.append(textfile(line, fontfile=f"'{caption_font_path}'", fontsize=caption_size,
                    x="(w-tw)/2", y=f"h-{height * .035 + (len(lines) - index) * line_height}+({line_height}-th)/2",
                    shadowcolor="black@0.9", shadowx=0, shadowy=2, enable=enable))
    return tuple(filters)


def _tempo_filters(speed: float) -> list[str]:
    """Factor a positive rate into pitch-preserving atempo stages in [0.5, 2]."""
    filters = []
    while speed > 2.0:
        filters.append("atempo=2")
        speed /= 2.0
    while speed < 0.5:
        filters.append("atempo=0.5")
        speed *= 2.0
    if speed != 1.0:
        filters.append(f"atempo={speed:.17g}")
    return filters


def _curve_expression(name: str, progress: str) -> str:
    """Translate the shared audio curve registry into a per-sample expression."""
    from astrid.core.timeline.audio_curves import audio_curve_registry

    spec = audio_curve_registry()[name]
    u = f"clip({progress},0,1)"
    kind = spec["kind"]
    if kind == "linear":
        return u
    if kind == "equal-power":
        return f"sin({u}*PI/2)"
    if kind == "exponential":
        exponent = float(spec["exponent"])
        return f"((exp({u}*({exponent:.17g}))-1)/(exp({exponent:.17g})-1))"
    if kind == "s-curve":
        return f"({u}*{u}*(3-2*{u}))"
    raise ValueError(f"Unsupported audio curve kind {kind!r}")


def _slice_phase(clip: Mapping[str, Any], original: Mapping[str, Any] | None, fps: int) -> tuple[float, float] | None:
    """Where a host-sliced clip sits in the clip it was cut from.

    ``original`` is the clip the host retained when it cut ``clip`` out of a
    longer one, so a fade keeps its phase across the cut. Returns ``(seconds
    already played, original duration in seconds)`` on the timeline clock, or
    ``None`` for a clip that was not sliced (or that its original cannot
    describe), which never moves a fade.
    """

    if original is None:
        return None

    def number(value: Any) -> float | None:
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        return float(value) if ok else None

    origin_from = number(original.get("from", 0))
    sliced_from, speed = number(clip.get("from", 0)), number(clip.get("speed", 1))
    if origin_from is None or sliced_from is None or speed is None or speed <= 0 or origin_from > sliced_from:
        return None
    try:
        total = (clip_end_frame(original, fps) - clip_start_frame(original, fps)) / fps
    except ValueError:
        return None
    return (sliced_from - origin_from) / speed, total


def _audio_filter(
    clip: Mapping[str, Any], track: Mapping[str, Any], inp: int, fps: int, rate: int,
    label: str, original: Mapping[str, Any] | None = None,
) -> str:
    """One clip on the picture clock, with the envelope on its source clock."""
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import (
        audio_fades,
        effective_gain,
    )

    def frame_sample(frame: float) -> int:
        """The sample one frame index maps to.

        A host-sliced clip advances by whole timeline frames at its own speed, so its
        source index can land between source frames; the index is a number, not a count.
        """
        return math.floor(frame * rate / fps + 0.5)

    at = clip_start_frame(clip, fps)
    end_frame = clip_end_frame(clip, fps)
    duration = (end_frame - at) / fps
    speed = float(clip.get("speed", 1))
    # Composition computeMediaTrim rounds the authored source endpoints to
    # frames independently of the timeline position and duration.
    source_from = float(clip.get("from", 0))
    source_span = clip_source_duration(clip)
    # A clip cut out of a longer one resumes the original fade phase: the
    # envelope's clock starts where the cut did, and fade-out counts down to the
    # original clip's end rather than the slice's.
    phase = _slice_phase(clip, original, fps)
    lead = 0  # source samples read before the cut, to be dropped after the tempo stage
    if phase is None or original is None:
        start_sample = frame_sample(math.floor(source_from * fps + 0.5))
        stop_sample = frame_sample(math.floor((source_from + source_span) * fps + 0.5))
    else:
        # The original's own endpoint rounding fixes where its source starts; the
        # cut advances from that by whole timeline frames at the clip's speed,
        # which can land between source frames. Round only at the sample, so a
        # span shorter than a source frame keeps its samples.
        origin_from = float(original.get("from", 0))
        first_frame = math.floor(origin_from * fps + 0.5) + (source_from - origin_from) * fps
        start_sample = frame_sample(first_frame)
        stop_sample = max(start_sample + 1, frame_sample(first_frame + source_span * fps))
        if speed != 1:
            # A tempo stage needs context around a short span or it emits nothing.
            # Take it from the original clip's own source, never from outside it.
            origin_first = frame_sample(math.floor(origin_from * fps + 0.5))
            origin_stop = frame_sample(math.floor((origin_from + clip_source_duration(original)) * fps + 0.5))
            lead = min(rate // 10, start_sample - origin_first)
            start_sample -= lead
            stop_sample += max(0, min(rate // 10, origin_stop - stop_sample))
    steps = [
        f"[{inp}:a:0]aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts=stereo",
        f"atrim=start_sample={start_sample}:end_sample={stop_sample}",
        "asetpts=N/SR/TB",
    ]

    # Composition bakes the continuous envelope into the source *before*
    # playback rate is applied. Mirror its rounded fade lengths and multiply
    # simultaneous ramps; n is the sample index after the source trim.
    clock = f"(n/{rate}/{speed:.17g})"
    if phase is not None:
        played, duration = phase
        clock = f"({played - lead / rate / speed:.17g}+{clock})"
    envelopes = []
    for name, length, curve in audio_fades(clip):
        length = math.floor(length * fps + 0.5) / fps
        if length == 0:
            continue
        progress = (
            f"{clock}/{length:.17g}" if name == "fadeIn"
            else f"({duration:.17g}-{clock})/{length:.17g}"
        )
        envelopes.append(_curve_expression(curve, progress))
    if envelopes:
        envelope = "*".join(f"({item})" for item in envelopes)
        steps.append(f"aeval=exprs='val(0)*{envelope}|val(1)*{envelope}':c=stereo")

    steps.extend(_tempo_filters(speed))
    if lead:
        steps.append(f"atrim=start_sample={round(lead / speed)}")
    steps.extend([
        "asetpts=N/SR/TB",
        f"atrim=end_sample={frame_sample(end_frame) - frame_sample(at)}",
        f"volume={effective_gain(track, clip):.6f}",
        f"adelay=delays={frame_sample(at)}S:all=1",
    ])
    return ",".join(steps) + f"[{label}]"


def build_filter_graph(
    inputs: RenderCommandInputs,
) -> tuple[list[str], int | None]:
    """Return the filter graph and optional stream-copy input index."""

    timeline_data = inputs.timeline_data
    registry = inputs.registry
    width, height, fps = timeline_canvas(timeline_data)
    tracks = {
        track.get("id"): track for track in timeline_data.get("tracks", [])
    }
    video_clips, overlay_clips, audio_clips = _media_clip_groups(timeline_data)
    from astrid.packs.rendering.rendering.renderers.ffmpeg.text import _parse_color
    from astrid.packs.rendering.shared.rendering_backend import _resolved_theme_for_render

    visual_end, render_end = picture_and_render_end_frames(timeline_data)
    theme = _resolved_theme_for_render(inputs.timeline_path, inputs.theme_path, timeline_config=timeline_data)
    visual_theme = theme["visual"]
    red, green, blue, _alpha = _parse_color(
        visual_theme.get("background") or visual_theme.get("color", {}).get("bg", "#000000")
    )
    background = f"0x{red:02x}{green:02x}{blue:02x}"
    alpha = _alpha_timeline(timeline_data)
    if alpha:
        background = "black@0"
    elif element_pass_picture([*video_clips, *overlay_clips]):
        # An element window keeps its alpha plane, so the layered canvas below
        # it is what its transparent regions show. The element pass's own
        # windows are the film's only picture, blended on black; media,
        # native titles and assembled world windows keep the theme background.
        background = "0x000000"
    pixel_format = "yuva444p10le" if alpha else "yuv420p"

    concat_copy = inputs.concat_list_path is not None
    asset_keys: list[str] = []
    for clip in [*video_clips, *overlay_clips, *audio_clips]:
        asset_key = str(clip.get("asset") or "")
        if not asset_key:
            raise ValueError(f"Clip {clip.get('id')!r} has no asset")
        if asset_key not in registry["assets"]:
            raise ValueError(
                f"Clip {clip.get('id')!r} references unknown asset "
                f"{asset_key!r}"
            )
        if asset_key not in asset_keys:
            asset_keys.append(asset_key)

    asset_index = {
        asset_key: index for index, asset_key in enumerate(asset_keys)
    }
    if concat_copy:
        # Input 0 is the ffconcat list (all the picture); audio sources follow it.
        asset_index = {
            key: index + 1
            for index, key in enumerate(
                _ordered_asset_keys(timeline_data, audio_only=True)
            )
        }
    filters: list[str] = []
    video_labels: list[str] = []
    copy_video_input: int | None = 0 if concat_copy else None
    if concat_copy:
        pass
    elif len(video_clips) == 1 and not overlay_clips:
        clip = video_clips[0]
        asset_key = str(clip["asset"])
        entry = registry["assets"][asset_key]
        source_duration = entry.get("duration")
        source_resolution = entry.get("resolution")
        source_fps = entry.get("fps")
        start = float(clip.get("from", 0) or 0)
        end = start + clip_source_duration(clip)
        at = float(clip.get("at", 0) or 0)
        full_duration = (
            isinstance(source_duration, (int, float))
            and abs((end - start) - float(source_duration)) < 0.05
        )
        same_resolution = source_resolution == f"{width}x{height}"
        same_fps = (
            isinstance(source_fps, (int, float))
            and not isinstance(source_fps, bool)
            and math.isfinite(float(source_fps))
            and abs(float(source_fps) - fps) < 1e-6
        )
        no_visual_adjustments = not any(
            key in clip
            for key in (
                "x",
                "y",
                "width",
                "height",
                "cropTop",
                "cropBottom",
                "cropLeft",
                "cropRight",
                "effects",
                "transition",
            )
        )
        if (
            inputs.stream_copy_allowed
            and not inputs.text_overlays
            and at == 0
            and start == 0
            and full_duration
            and same_resolution
            and same_fps
            and no_visual_adjustments
        ):
            copy_video_input = asset_index[asset_key]
    # Preserve the established single-spine graph (including its stream-copy
    # fast path) when it already represents the authored timeline exactly.
    all_visual = [*video_clips, *overlay_clips]
    visual_tracks = [t.get("id") for t in timeline_data.get("tracks", []) if t.get("kind") == "visual"]
    ordered = sorted(video_clips, key=lambda c: clip_start_frame(c, fps))
    cursor = 0
    contiguous = True
    for clip in ordered:
        if clip_start_frame(clip, fps) != cursor:
            contiguous = False
        cursor = clip_end_frame(clip, fps)
    legacy = (len({c.get("track") for c in video_clips}) == 1 and contiguous
              and (not overlay_clips or (len(overlay_clips) == 1
                   and clip_start_frame(overlay_clips[0], fps) == 0
                   and clip_end_frame(overlay_clips[0], fps) == cursor
                   and visual_tracks and overlay_clips[0].get("track") == visual_tracks[0]
                   and registry["assets"][str(overlay_clips[0]["asset"])].get("resolution") == f"{width}x{height}")))
    # An element window is ProRes 4444 with alpha. The single-spine path below drops alpha
    # (whatever RGB sits under a transparent pixel would show), so a timeline with one is
    # composed on the layered path, which keeps the alpha.
    from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import INTERMEDIATE_PREFIX
    if alpha or inputs.review_filters or any(str(clip.get("asset", "")).startswith(INTERMEDIATE_PREFIX) for clip in all_visual):
        legacy = False
    if cursor != visual_end:
        legacy = False
    if not legacy:
        copy_video_input = None
    if inputs.window is not None:
        # A window re-times the composed picture: stream copy cannot cut on an
        # arbitrary frame, so the graph always re-encodes it.
        copy_video_input = None
    pad_frames = render_end - visual_end
    if pad_frames:
        if concat_copy:
            raise ValueError("a stream-copied cut list cannot be padded to the end of its audio")
        copy_video_input = None
    layered_spine = copy_video_input is None and not legacy
    if copy_video_input is None and not legacy:
        duration = render_end / fps
        filters.append(f"color=c={background}:s={width}x{height}:r={fps}:d={duration:.9f},format=rgba,trim=end_frame={render_end}[layer0]")
        spine = "layer0"
        layer = 0
        # The first authored track is topmost, matching Remotion.
        for track_id in reversed(visual_tracks):
            for clip in sorted((c for c in all_visual if c.get("track") == track_id), key=lambda c: clip_start_frame(c, fps)):
                inp = asset_index[str(clip["asset"])]
                start = float(clip.get("from", 0) or 0)
                frames = clip_end_frame(clip, fps) - clip_start_frame(clip, fps)
                start_frame = clip_start_frame(clip, fps)
                # Frame boundaries are rationals (7/24 s): rounding them to six decimals
                # can land a clip's first frame just before its own window, and its last
                # frame just after the next clip's, which paints black. The clip is placed
                # by the exact frame position, and its window is bounded half a frame
                # early on both sides, so every frame time falls well inside one window.
                at = (start_frame - 0.5) / fps
                end = (clip_end_frame(clip, fps) - 0.5) / fps
                filters.append(
                    f"[{inp}:v]trim=start={start:.6f}:duration={clip_source_duration(clip):.6f},"
                    f"setpts=PTS-STARTPTS,format=rgba,scale={width}:{height}:force_original_aspect_ratio=decrease,"
                    f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black@0,"
                    f"fps={fps},tpad=stop_mode=clone:stop_duration=1,trim=end_frame={frames},"
                    f"setpts=PTS-STARTPTS+{start_frame}/{fps}/TB[clip{layer}]"
                )
                filters.append(f"[{spine}][clip{layer}]overlay=0:0:eof_action=pass:enable='gte(t,{max(at, 0.0):.6f})*lt(t,{end:.6f})':format=auto[layer{layer + 1}]")
                layer += 1
                spine = f"layer{layer}"
        if not inputs.text_overlays:
            filters.append(f"[{spine}]{_RGB_TO_TV_709},format={pixel_format},{_COLOUR_FRAMES}[vout]")
    elif copy_video_input is None:
        for index, clip in enumerate(video_clips):
            inp = asset_index[str(clip["asset"])]
            start = float(clip.get("from", 0) or 0)
            end = start + clip_source_duration(clip)
            frames = clip_end_frame(clip, fps) - clip_start_frame(clip, fps)
            label = f"v{index}"
            filters.append(
                f"[{inp}:v]trim=start={start:.6f}:end={end:.6f},"
                "setpts=PTS-STARTPTS,"
                f"scale={width}:{height}:force_original_aspect_ratio=decrease:{_COLOUR_SCALE},"
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,"
                # Exactly the clip's canonical frame count: pad a short source's
                # tail, then cut, so concat never drifts from the integer frame line.
                f"fps={fps},tpad=stop_mode=clone:stop_duration=1,"
                f"trim=end_frame={frames},setpts=PTS-STARTPTS,"
                f"format=yuv420p,{_COLOUR_FRAMES}[{label}]"
            )
            video_labels.append(f"[{label}]")
        concat_label = "vbase" if overlay_clips else "vout"
        filters.append("".join(video_labels) + f"concat=n={len(video_labels)}:v=1:a=0[{concat_label}]")
        spine = concat_label
        if overlay_clips:
            overlay = overlay_clips[0]
            overlay_input = asset_index[str(overlay["asset"])]
            overlay_duration = clip_timeline_duration(overlay)
            filters.append(
                f"[{overlay_input}:v]loop=loop=-1:size=1:start=0,"
                f"trim=duration={overlay_duration:.6f},setpts=PTS-STARTPTS,"
                f"fps={fps},scale={width}:{height}:flags=lanczos,"
                "format=rgba[voverlay]"
            )
            filters.append("[vbase][voverlay]overlay=0:0:format=auto[vout]")
            spine = "vout"
    if copy_video_input is None:
        for k, text_overlay in enumerate(inputs.text_overlays):
            # ffmpeg's fade filter treats duration=0 as nb_frames (default
            # 25), so each side is emitted only when its duration is
            # positive; a no-envelope overlay composites instantly.
            steps = [f"[{len(asset_keys) + k}:v]format=rgba"]
            if text_overlay.fade_in > 0:
                steps.append(
                    f"fade=t=in:st={text_overlay.at:.6f}:d={text_overlay.fade_in:.6f}:alpha=1"
                )
            if text_overlay.fade_out > 0:
                steps.append(
                    f"fade=t=out:st={text_overlay.end - text_overlay.fade_out:.6f}:"
                    f"d={text_overlay.fade_out:.6f}:alpha=1"
                )
            filters.append(",".join(steps) + f"[ov{k}]")
            last = k == len(inputs.text_overlays) - 1
            spine_out = ("vlayered" if layered_spine else "vout") if last else f"vout{k + 1}"
            filters.append(
                f"[{spine}][ov{k}]overlay=0:0:"
                f"enable='between(t,{text_overlay.at:.6f},{text_overlay.end:.6f})':"
                f"format=auto[{spine_out}]"
            )
            spine = spine_out
        if layered_spine and inputs.text_overlays:
            filters.append(f"[{spine}]fps={fps},trim=end_frame={visual_end},{_RGB_TO_TV_709},format={pixel_format},{_COLOUR_FRAMES}[vout]")
        if pad_frames and (not layered_spine or inputs.text_overlays):
            # Layered titles trim the picture to visual_end above. Restore the
            # audio tail just as for a single spine. A title-free layered
            # background already runs to render_end.
            if not filters[-1].endswith("[vout]"):
                raise ValueError("the picture graph does not end in [vout]")
            filters[-1] = filters[-1][: -len("[vout]")] + "[vpicture]"
            filters.append(f"[vpicture]tpad=stop_mode=add:stop={pad_frames}:color=black[vout]")
    if inputs.window is not None:
        _retag_graph_output(filters, "vout", "vfull")
        window = inputs.window
        filters.append(
            f"[vfull]trim=start_frame={window.start_frame}:end_frame={window.end_frame},"
            "setpts=PTS-STARTPTS[vout]"
        )

    if inputs.review_filters:
        filters = [item.replace("[vout]", "[vreview]") for item in filters]
        steps = list(inputs.review_filters)
        if inputs.output_profile is not None:
            steps.append(f"scale={inputs.output_profile.width}:{inputs.output_profile.height}:flags=lanczos")
        steps.extend([f"format={pixel_format}", _COLOUR_FRAMES])
        filters.append("[vreview]" + ",".join(steps) + "[vout]")

    if audio_clips or inputs.mux_audio:
        filters.extend(_mix_graph(
            inputs, fps=fps, tracks=tracks, asset_index=asset_index, render_end=render_end,
        ))
    return filters, copy_video_input


def _mix_graph(
    inputs: RenderCommandInputs,
    *,
    fps: int,
    tracks: Mapping[str, Mapping[str, Any]],
    asset_index: Mapping[str, int],
    render_end: int,
) -> list[str]:
    """The timeline's mix, written alike by a picture render and an audio-only bounce.

    Audio clips are mixed at their timeline positions, not joined end to
    end (Plan 136 SWN-9): a silent bed as long as the render, then each
    clip delayed to its start sample and summed with it (amix without
    normalization, so every clip keeps its own gain). Clips may overlap,
    and the mix lasts until the picture or the last clip ends, whichever
    is later (SWN-10). A window then cuts it to ``[start_frame, end_frame)``.
    """

    rate = inputs.audio_sample_rate
    filters = [
        f"anullsrc=r={rate}:cl=stereo,"
        f"atrim=end_sample={round(render_end * rate / fps)}[abed]"
    ]
    audio_labels = ["[abed]"]
    for audio_index, clip in enumerate(_media_clip_groups(inputs.timeline_data)[2]):
        label = f"a{audio_index}"
        filters.append(_audio_filter(
            clip, tracks[str(clip["track"])], asset_index[str(clip["asset"])], fps, rate, label,
            inputs.slice_origins.get(str(clip.get("id"))),
        ))
        audio_labels.append(f"[{label}]")
    filters.append(
        "".join(audio_labels)
        + f"amix=inputs={len(audio_labels)}:duration=longest:normalize=0[aout]"
    )
    if inputs.window is not None:
        window = inputs.window
        _retag_graph_output(filters, "aout", "afull")
        filters.append(
            f"[afull]atrim=start_sample={round(window.start_frame * rate / fps)}:"
            f"end_sample={round(window.end_frame * rate / fps)},"
            "asetpts=PTS-STARTPTS[aout]"
        )
    return filters


def build_audio_only_graph(inputs: RenderCommandInputs) -> list[str]:
    """The mix alone for a picture-less bounce, cut to the window when there is one."""

    timeline_data = inputs.timeline_data
    asset_keys = _ordered_asset_keys(timeline_data, audio_only=True)
    if not asset_keys:
        raise ValueError("an audio-only bounce needs an audio clip on an audio track")
    tracks = {track.get("id"): track for track in timeline_data.get("tracks", [])}
    fps = timeline_canvas(timeline_data)[2]
    # The bed runs to the end of the render, picture included, as the film's does.
    _picture_end, render_end = picture_and_render_end_frames(timeline_data)
    asset_index = {key: index for index, key in enumerate(asset_keys)}
    return _mix_graph(
        inputs, fps=fps, tracks=tracks, asset_index=asset_index, render_end=render_end
    )


def build_audio_only_command(inputs: RenderCommandInputs) -> list[str]:
    """FFmpeg argv that writes the mix alone as one lossless audio stream."""

    return [
        "ffmpeg",
        "-hide_banner",
        "-y",
        *_asset_input_argv(inputs),
        "-filter_complex",
        ";".join(build_audio_only_graph(inputs)),
        "-map",
        "[aout]",
        "-vn",
        "-c:a",
        AUDIO_ONLY_CODECS[inputs.audio_container or ""],
        str(inputs.output_path),
    ]


def _retag_graph_output(filters: list[str], label: str, renamed: str) -> None:
    """Rename the label the graph currently ends on so a window tail can consume it."""
    suffix = f"[{label}]"
    if not filters or not filters[-1].endswith(suffix):
        raise ValueError(f"the filter graph does not end in {suffix}")
    filters[-1] = filters[-1][: -len(suffix)] + f"[{renamed}]"


def _has_audio_clips(timeline_data: Mapping[str, Any]) -> bool:
    return bool(_media_clip_groups(timeline_data)[2])


def _asset_input_argv(inputs: RenderCommandInputs) -> list[str]:
    timeline_data = inputs.timeline_data
    registry = inputs.registry
    # A bounce opens only the audio sources, in the mix's own input order.
    asset_keys = _ordered_asset_keys(
        timeline_data, audio_only=inputs.audio_container is not None
    )

    argv: list[str] = []
    if inputs.concat_list_path is not None:
        asset_keys = _ordered_asset_keys(timeline_data, audio_only=True)
        argv.extend(["-f", "concat", "-safe", "0", "-i", str(inputs.concat_list_path)])
    for asset_key in asset_keys:
        entry = registry["assets"][asset_key]
        file_value = entry.get("file")
        if not isinstance(file_value, str) or not file_value:
            raise ValueError(
                "ffmpeg engine requires local file assets; "
                f"{asset_key!r} has no file"
            )
        asset_path = Path(file_value)
        if not asset_path.is_absolute():
            asset_path = (inputs.assets_path.parent / asset_path).resolve()
        kind = str(entry.get("type", "")).lower()
        is_still = kind in {"image", "still", "image/png", "image/jpeg", "image/webp"}
        if not is_still:
            is_still = asset_path.suffix.lower() in {
                ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"
            }
        if not is_still and asset_path.suffix.lower() in {".webm", ".mkv"}:
            # The native VP9 decoder drops the alpha plane (the same reason
            # the ffmpeg-compositor finalizer forces libvpx-vp9), so a probed
            # VP9 input is decoded with libvpx or its transparency is lost
            # before the layered graph's format=rgba can composite it.
            from astrid.core.media import ffprobe_metadata

            if ffprobe_metadata(asset_path).video_codec == "vp9":
                argv.extend(["-c:v", "libvpx-vp9"])
        if is_still:
            # Image files are one-frame sources.  Loop only typed stills and
            # bound the input to the latest authored clip end; media clips
            # retain ordinary finite source semantics.
            image_clips = [
                clip
                for group in _media_clip_groups(timeline_data)
                for clip in group
                if clip.get("asset") == asset_key
            ]
            end = max(clip_timeline_duration(clip) for clip in image_clips)
            argv.extend(["-loop", "1", "-t", f"{end:.6f}", "-i", str(asset_path)])
        else:
            argv.extend(["-i", str(asset_path)])
    for overlay in inputs.text_overlays:
        _width, _height, fps = timeline_canvas(timeline_data)
        argv.extend(
            ["-loop", "1", "-framerate", str(fps), "-t", f"{overlay.end:.6f}", "-i", str(overlay.path)]
        )
    return argv


# The film is BT.709, limited range, and says so. ffmpeg tags a bare scale with the matrix of the data (BT.601 for an
# untagged source) and leaves the primaries and transfer unspecified; a player that finds the description incomplete
# decodes an HD film as BT.709 whatever the matrix says (Chrome does), so every saturated colour in it shifts. The
# scale converts to the BT.709 matrix and the encoder tags the whole description.
_COLOUR_SCALE = "out_color_matrix=bt709:out_range=tv"
# FFmpeg 7+ takes the colour description of the encoded stream from the frames, not from the -color_* output
# options (only the matrix survives the scale above), so the frames carry the whole description too.
_COLOUR_FRAMES = "setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv"
# The layered spine is RGBA: convert it to BT.709 limited range explicitly, as the single-spine
# path's scale does, or the encoder's own conversion uses BT.601 under BT.709 tags.
_RGB_TO_TV_709 = f"scale={_COLOUR_SCALE}"
_COLOUR_TAGS = ("-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709", "-color_range", "tv")


# Stream copy cannot convert, only describe: rewrite the SPS VUI so an untagged cut list says BT.709 limited.
_TAG_BT709_BSF = (
    "h264_metadata=colour_primaries=1:transfer_characteristics=1:"
    "matrix_coefficients=1:video_full_range_flag=0"
)


def render_path(inputs: RenderCommandInputs) -> str:
    """Name the path ``build_render_command_from_inputs`` takes: audio_only, concat_copy, stream_copy or filter_graph."""

    if inputs.audio_container is not None:
        return "audio_only"
    if inputs.concat_list_path is not None:
        return "concat_copy"
    _filters, copy_video_input = build_filter_graph(inputs)
    return "stream_copy" if copy_video_input is not None else "filter_graph"


def concat_list_text(timeline_data: Mapping[str, Any], registry: Mapping[str, Any], assets_path: Path) -> str:
    """ffconcat list of the base clips' sources in timeline order."""

    from astrid.packs.rendering.rendering.finalizers.ffmpeg.run import _concat_file_line

    base, _overlays, _audio = _media_clip_groups(timeline_data)
    _w, _h, fps = timeline_canvas(timeline_data)
    lines = ["ffconcat version 1.0"]
    for clip in sorted(base, key=lambda c: clip_start_frame(c, fps)):
        file_value = str(registry["assets"][str(clip["asset"])]["file"])
        path = Path(file_value)
        if not path.is_absolute():
            path = assets_path.parent / path
        lines.append(_concat_file_line(path))
    return "\n".join(lines) + "\n"


def build_render_command_from_inputs(inputs: RenderCommandInputs) -> list[str]:
    """Return FFmpeg argv for already-resolved, strictly supported inputs."""
    if inputs.audio_container is not None:
        return build_audio_only_command(inputs)
    filters, copy_video_input = build_filter_graph(inputs)
    has_audio = _has_audio_clips(inputs.timeline_data) or inputs.mux_audio
    alpha = _alpha_timeline(inputs.timeline_data)
    input_argv = _asset_input_argv(inputs)
    generated_picture = not input_argv
    if generated_picture:
        # An empty film's theme canvas is its sole video source. Give that
        # finite graph to the lavfi demuxer, just as file-backed films have
        # explicit video inputs (also preserving render-path provenance).
        input_argv = ["-f", "lavfi", "-i", ";".join(filters).replace("[vout]", "[out0]").replace("[aout]", "[out1]")]
    return [
        "ffmpeg",
        "-hide_banner",
        "-y",
        *input_argv,
        *(["-filter_complex", ";".join(filters)] if filters and not generated_picture else []),
        "-map",
        "0:v:0" if generated_picture else (
            f"{copy_video_input}:v:0" if copy_video_input is not None else "[vout]"
        ),
        *(["-map", "0:a:0" if generated_picture else "[aout]"] if has_audio else []),
        "-c:v",
        "copy" if copy_video_input is not None else "prores_ks" if alpha else "libx264",
        *(
            (["-profile:v", "4", "-alpha_bits", "16"] if alpha else ["-preset", "veryfast", "-crf", "20"])
            if copy_video_input is None
            else []
        ),
        *(["-pix_fmt", "yuva444p10le" if alpha else "yuv420p", *_COLOUR_TAGS] if copy_video_input is None else []),
        *(["-video_track_timescale", "90000"] if alpha or inputs.review_filters else []),
        *(["-bsf:v", _TAG_BT709_BSF] if inputs.concat_list_path is not None else []),
        *(
            (["-c:a", "pcm_s16le"] if alpha else ["-c:a", "aac", "-b:a", "192k"])
            if has_audio
            else ["-an"]
        ),
        "-movflags",
        "+faststart",
        str(inputs.output_path),
    ]


def build_render_command(
    request: RenderRequest | Mapping[str, Any],
    workspace: Path,
    *,
    text_overlays: tuple[TextOverlaySpec, ...] = (),
    scratch_dir: Path | None = None,
    support_report=None,
    slice_origins: Mapping[str, Mapping[str, Any]] | None = None,
) -> list[str]:
    """Build FFmpeg argv for ``workspace/outputs/<request.output_name>``.

    Stream-copy is permitted only when strict support's probe evidence says
    the whole source is compatible (never trust registry metadata alone).
    Text overlays are caller-provided rasterized PNG specs; nothing is
    rasterized or fade-parsed here. When strict support reports a
    stream-copyable cut list (``concat_copy``) and ``scratch_dir`` is given,
    the ffconcat list is written there (the one file this builder creates)
    and the picture is copied, not re-encoded.
    """
    inputs = resolve_render_command_inputs(request, workspace, slice_origins=slice_origins)
    normalized_request = request if isinstance(request, RenderRequest) else RenderRequest.from_dict(request)
    if "review" in normalized_request.metadata:
        if scratch_dir is None:
            raise ValueError("review rendering requires an invocation scratch directory")
        inputs = replace(inputs, review_filters=_review_filters(normalized_request, inputs, scratch_dir))
    try:
        from astrid.packs.rendering.rendering.renderers.ffmpeg.support import support

        normalized_request = (
            request
            if isinstance(request, RenderRequest)
            else RenderRequest.from_dict(request)
        )
        report = support_report or support(
            normalized_request, inputs.timeline_data, inputs.registry,
        )
        stream_copy_allowed = (
            report.supported and bool(report.features.get("stream_copy"))
            and not inputs.review_filters and not _alpha_timeline(inputs.timeline_data)
        )
        concat_copy = (
            report.supported
            and bool(report.features.get("concat_copy"))
            and not text_overlays
            and not inputs.review_filters
            and not _alpha_timeline(inputs.timeline_data)
            and scratch_dir is not None
        )
    except Exception:
        stream_copy_allowed = False
        concat_copy = False
    inputs = replace(
        inputs,
        stream_copy_allowed=stream_copy_allowed,
        text_overlays=text_overlays,
    )
    if concat_copy:
        list_path = Path(scratch_dir) / "cut-list.ffconcat"
        list_path.write_text(
            concat_list_text(inputs.timeline_data, inputs.registry, inputs.assets_path),
            encoding="utf-8",
        )
        inputs = replace(inputs, concat_list_path=list_path)
    return build_render_command_from_inputs(inputs)


__all__ = [
    "RenderCommandInputs",
    "TextOverlaySpec",
    "build_filter_graph",
    "build_render_command",
    "build_render_command_from_inputs",
    "concat_list_text",
    "element_pass_picture",
    "picture_and_render_end_frames",
    "render_path",
    "resolve_render_command_inputs",
    "timeline_canvas",
    "validate_ffmpeg_media_timeline",
]
