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
from astrid.core.rendering.contracts import AUDIO_ONLY_CODECS, FrameWindow, RenderRequest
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
    # The lossless container of a picture-less bounce of the mix (``wav`` or
    # ``flac``); ``None`` is a picture render.
    audio_container: str | None = None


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


def picture_and_render_end_frames(timeline_data: Mapping[str, Any]) -> tuple[int, int]:
    """Return ``(picture_end, render_end)`` in timeline frames.

    The render lasts until the end of the last media clip on any track,
    audio included, as Remotion's does (Plan 136 SWN-10): a sound that runs
    past the picture plays over black from ``picture_end`` to ``render_end``.
    """

    _width, _height, fps = timeline_canvas(timeline_data)
    visual, overlays, audio = _media_clip_groups(timeline_data)
    picture_end = max((clip_end_frame(clip, fps) for clip in [*visual, *overlays]), default=0)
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
    audio_container = (
        normalized.profile.container
        if normalized.profile is not None and normalized.profile.is_audio_only
        else None
    )
    if audio_container is None:
        # A bounce is judged by support alone: it needs no visual media clip.
        validate_ffmpeg_media_timeline(timeline_data)
    return RenderCommandInputs(
        timeline_path=timeline_path,
        assets_path=assets_path,
        output_path=(root / "outputs" / normalized.output_name).resolve(),
        timeline_data=timeline_data,
        registry=dict(registry),
        window=normalized.window,
        audio_container=audio_container,
    )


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
    if not video_clips and not overlay_clips:
        raise ValueError("ffmpeg engine needs at least one visual media clip")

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
    # composed over black on the layered path, which keeps the alpha.
    from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import INTERMEDIATE_PREFIX
    if any(str(clip.get("asset", "")).startswith(INTERMEDIATE_PREFIX) for clip in all_visual):
        legacy = False
    if not legacy:
        copy_video_input = None
    if inputs.window is not None:
        # A window re-times the composed picture: stream copy cannot cut on an
        # arbitrary frame, so the graph always re-encodes it.
        copy_video_input = None
    # The render runs to the end of the last clip on any track, audio
    # included; the picture is padded with black after its own end.
    picture_end = max(clip_end_frame(c, fps) for c in all_visual)
    render_end = max([picture_end, *(clip_end_frame(c, fps) for c in audio_clips)])
    pad_frames = render_end - picture_end
    if pad_frames:
        if concat_copy:
            raise ValueError("a stream-copied cut list cannot be padded to the end of its audio")
        copy_video_input = None
    layered_spine = copy_video_input is None and not legacy
    if copy_video_input is None and not legacy:
        duration = render_end / fps
        filters.append(f"color=c=black:s={width}x{height}:r={fps}:d={duration:.6f},format=rgba[layer0]")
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
            filters.append(f"[{spine}]{_RGB_TO_TV_709},format=yuv420p,{_COLOUR_FRAMES}[vout]")
        if pad_frames and not layered_spine:
            # The layered spine's black base already runs to ``render_end``.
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
    if audio_clips:
        filters.extend(
            _mix_graph(
                inputs, fps=fps, tracks=tracks, asset_index=asset_index, render_end=render_end
            )
        )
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

    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import effective_gain

    rate = inputs.audio_sample_rate
    filters = [
        f"anullsrc=r={rate}:cl=stereo,"
        f"atrim=end_sample={round(render_end * rate / fps)}[abed]"
    ]
    audio_labels = ["[abed]"]
    for audio_index, clip in enumerate(_media_clip_groups(inputs.timeline_data)[2]):
        at = clip_start_frame(clip, fps)
        inp = asset_index[str(clip["asset"])]
        end_frame = clip_end_frame(clip, fps)
        start = float(clip.get("from", 0))
        end = start + (end_frame - at) / fps
        track = tracks[str(clip["track"])]
        volume = effective_gain(track, clip)
        label = f"a{audio_index}"
        filters.append(
            f"[{inp}:a]atrim=start={start:.6f}:end={end:.6f},"
            "asetpts=PTS-STARTPTS,"
            f"aformat=sample_rates={rate}:channel_layouts=stereo,"
            f"volume={volume:.6f},"
            f"adelay=delays={round(at * rate / fps)}S:all=1[{label}]"
        )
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
        argv.extend(
            ["-loop", "1", "-t", f"{overlay.end:.6f}", "-i", str(overlay.path)]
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
    has_audio = _has_audio_clips(inputs.timeline_data)
    return [
        "ffmpeg",
        "-hide_banner",
        "-y",
        *_asset_input_argv(inputs),
        *(["-filter_complex", ";".join(filters)] if filters else []),
        "-map",
        (
            f"{copy_video_input}:v:0"
            if copy_video_input is not None
            else "[vout]"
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
    "picture_and_render_end_frames",
    "render_path",
    "resolve_render_command_inputs",
    "timeline_canvas",
    "validate_ffmpeg_media_timeline",
]
