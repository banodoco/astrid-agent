"""Pure FFmpeg command builders for the media-spine and text-overlay renderer.

The builders read the immutable request inputs and return argv.  They do not
create directories, write files, or launch subprocesses, which keeps command
construction independently testable from execution and publication.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from astrid.pack_api import load_registry
from astrid.core.rendering.contracts import RenderRequest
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
    # Set (by the caller, who owns the file) to stream-copy a conformant cut
    # list through this ffconcat list instead of running the filter graph.
    concat_list_path: Path | None = None
    theme_path: Path | None = None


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
) -> RenderCommandInputs:
    """Resolve the request's existing input files without mutating anything."""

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
    )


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


def _audio_filter(
    clip: Mapping[str, Any], track: Mapping[str, Any], inp: int, fps: int, rate: int,
    label: str,
) -> str:
    """One clip on the picture clock, with the envelope on its source clock."""
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import (
        audio_fades,
        effective_gain,
    )

    def frame_sample(frame: int) -> int:
        return math.floor(frame * rate / fps + 0.5)

    at = clip_start_frame(clip, fps)
    end_frame = clip_end_frame(clip, fps)
    duration = (end_frame - at) / fps
    speed = float(clip.get("speed", 1))
    # Composition computeMediaTrim rounds the authored source endpoints to
    # frames independently of the timeline position and duration.
    source_from = float(clip.get("from", 0))
    source_to = source_from + clip_source_duration(clip)
    start_sample = frame_sample(math.floor(source_from * fps + 0.5))
    stop_sample = frame_sample(math.floor(source_to * fps + 0.5))
    steps = [
        f"[{inp}:a:0]aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts=stereo",
        f"atrim=start_sample={start_sample}:end_sample={stop_sample}",
        "asetpts=N/SR/TB",
    ]

    # Composition bakes the continuous envelope into the source *before*
    # playback rate is applied. Mirror its rounded fade lengths and multiply
    # simultaneous ramps; n is the sample index after the source trim.
    clock = f"(n/{rate}/{speed:.17g})"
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
    steps.extend([
        "asetpts=N/SR/TB",
        f"atrim=end_sample={frame_sample(end_frame) - frame_sample(at)}",
        f"volume={effective_gain(track, clip):.6f}",
        f"adelay={frame_sample(at)}S:all=1",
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
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import picture_frames
    from astrid.packs.rendering.rendering.renderers.ffmpeg.text import _parse_color
    from astrid.packs.rendering.shared.rendering_backend import _resolved_theme_for_render

    visual_end = picture_frames(timeline_data)
    theme = _resolved_theme_for_render(inputs.timeline_path, inputs.theme_path, timeline_config=timeline_data)
    visual_theme = theme["visual"]
    red, green, blue, _alpha = _parse_color(
        visual_theme.get("background") or visual_theme.get("color", {}).get("bg", "#000000")
    )
    background = f"0x{red:02x}{green:02x}{blue:02x}"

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
    # composed over the theme background on the layered path, which keeps the alpha.
    from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import INTERMEDIATE_PREFIX
    if any(str(clip.get("asset", "")).startswith(INTERMEDIATE_PREFIX) for clip in all_visual):
        legacy = False
    if cursor != visual_end:
        legacy = False
    if not legacy:
        copy_video_input = None
    layered_spine = copy_video_input is None and not legacy
    if copy_video_input is None and not legacy:
        duration = visual_end / fps
        filters.append(f"color=c={background}:s={width}x{height}:r={fps}:d={duration:.9f},format=rgba,trim=end_frame={visual_end}[layer0]")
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
            filters.append(f"[{spine}]{_RGB_TO_TV_709},format=yuv420p,{_COLOUR_FRAMES}[vout]")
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
        for k, overlay in enumerate(inputs.text_overlays):
            # ffmpeg's fade filter treats duration=0 as nb_frames (default
            # 25), so each side is emitted only when its duration is
            # positive; a no-envelope overlay composites instantly.
            steps = [f"[{len(asset_keys) + k}:v]format=rgba"]
            if overlay.fade_in > 0:
                steps.append(
                    f"fade=t=in:st={overlay.at:.6f}:d={overlay.fade_in:.6f}:alpha=1"
                )
            if overlay.fade_out > 0:
                steps.append(
                    f"fade=t=out:st={overlay.end - overlay.fade_out:.6f}:"
                    f"d={overlay.fade_out:.6f}:alpha=1"
                )
            filters.append(",".join(steps) + f"[ov{k}]")
            last = k == len(inputs.text_overlays) - 1
            spine_out = ("vlayered" if layered_spine else "vout") if last else f"vout{k + 1}"
            filters.append(
                f"[{spine}][ov{k}]overlay=0:0:"
                f"enable='between(t,{overlay.at:.6f},{overlay.end:.6f})':"
                f"format=auto[{spine_out}]"
            )
            spine = spine_out
        if layered_spine and inputs.text_overlays:
            filters.append(f"[{spine}]fps={fps},trim=end_frame={visual_end},{_RGB_TO_TV_709},format=yuv420p,{_COLOUR_FRAMES}[vout]")

    if audio_clips:
        # A silent first input fixes the mix's duration to the picture and
        # covers leading, inter-clip and trailing gaps without serializing
        # overlapping clips. amix is a float sum: no normalization or limiter.
        rate = inputs.audio_sample_rate
        samples = math.floor(visual_end * rate / fps + 0.5)
        filters.append(f"anullsrc=r={rate}:cl=stereo,atrim=end_sample={samples}[asilence]")
        audio_labels = ["[asilence]"]
        for index, clip in enumerate(audio_clips):
            label = f"a{index}"
            filters.append(_audio_filter(
                clip, tracks[str(clip["track"])], asset_index[str(clip["asset"])],
                fps, rate, label,
            ))
            audio_labels.append(f"[{label}]")
        filters.append(
            "".join(audio_labels)
            + f"amix=inputs={len(audio_labels)}:duration=first:dropout_transition=0:normalize=0[aout]"
        )
    return filters, copy_video_input


def _has_audio_clips(timeline_data: Mapping[str, Any]) -> bool:
    return bool(_media_clip_groups(timeline_data)[2])


def _asset_input_argv(inputs: RenderCommandInputs) -> list[str]:
    timeline_data = inputs.timeline_data
    registry = inputs.registry
    asset_keys = _ordered_asset_keys(timeline_data)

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
    """Name the path ``build_render_command_from_inputs`` takes: concat_copy, stream_copy or filter_graph."""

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
    filters, copy_video_input = build_filter_graph(inputs)
    has_audio = _has_audio_clips(inputs.timeline_data)
    input_argv = _asset_input_argv(inputs)
    generated_picture = not input_argv
    if generated_picture:
        # An empty film's theme canvas is its sole video source. Give that
        # finite graph to the lavfi demuxer, just as file-backed films have
        # explicit video inputs (also preserving render-path provenance).
        input_argv = ["-f", "lavfi", "-i", ";".join(filters).replace("[vout]", "[out0]")]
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
        *(["-map", "[aout]"] if has_audio else []),
        "-c:v",
        "copy" if copy_video_input is not None else "libx264",
        *(
            ["-preset", "veryfast", "-crf", "20"]
            if copy_video_input is None
            else []
        ),
        *(["-pix_fmt", "yuv420p", *_COLOUR_TAGS] if copy_video_input is None else []),
        *(["-bsf:v", _TAG_BT709_BSF] if inputs.concat_list_path is not None else []),
        *(
            ["-c:a", "aac", "-b:a", "192k"]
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
    inputs = resolve_render_command_inputs(request, workspace)
    try:
        from astrid.core.rendering.contracts import RenderRequest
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
        )
        concat_copy = (
            report.supported
            and bool(report.features.get("concat_copy"))
            and not text_overlays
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
    "render_path",
    "resolve_render_command_inputs",
    "timeline_canvas",
    "validate_ffmpeg_media_timeline",
]
