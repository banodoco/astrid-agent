"""FFmpeg implementation of Astrid's rendering protocol v1."""

from __future__ import annotations

from .command import build_render_command

BACKEND_ID = "rendering.ffmpeg"
BACKEND_VERSION = "1.0.0"


def support(*args, **kwargs):
    """Lazily enter the executable backend from the package surface."""

    from .run import support as implementation

    return implementation(*args, **kwargs)


def structural_reasons(*args, **kwargs):
    """Return the FFmpeg backend's timeline-only structural rejections."""
    from .support import structural_reasons as implementation

    return implementation(*args, **kwargs)


def element_clips(timeline_data):
    """Return the timeline's element clips, which need the Remotion element pass."""
    from .support import element_clips as implementation

    return implementation(timeline_data)


def frame_grab_canvas(config):
    """Return the canvas used by the FFmpeg still-frame path."""
    from .support import _canvas

    return _canvas(config)


def frame_grab_is_media_clip(clip, track):
    """Return whether the FFmpeg still-frame path can handle this clip."""
    from .support import is_media_clip

    return is_media_clip(clip, track)


def frame_grab_asset_path(entry, *, asset_id, assets_path):
    """Resolve a local asset through the FFmpeg backend's established rules."""
    from .support import _asset_path

    return _asset_path(entry, asset_id=asset_id, assets_path=assets_path)


def frame_grab_theme_canvas_reasons(theme_path, config):
    """Return theme and canvas rejections for an FFmpeg still-frame grab."""
    from .support import theme_canvas_reasons_for

    return theme_canvas_reasons_for(theme_path, config)


def frame_grab_filter_constants():
    """Return the colour constants for a standalone still-frame grab."""
    from .command import _COLOUR_FRAMES, _COLOUR_SCALE

    return _COLOUR_FRAMES, _COLOUR_SCALE


__all__ = [
    "BACKEND_ID",
    "BACKEND_VERSION",
    "build_render_command",
    "support",
    "structural_reasons",
    "element_clips",
    "frame_grab_canvas",
    "frame_grab_is_media_clip",
    "frame_grab_asset_path",
    "frame_grab_theme_canvas_reasons",
    "frame_grab_filter_constants",
]
