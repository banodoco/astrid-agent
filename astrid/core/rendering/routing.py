"""The one rule that picks a renderer when the caller names none.

FFmpeg when the FFmpeg backend's structural check accepts the timeline, or
when its only refusals are element clips, which its element pass renders with
Remotion (only those clips' frames); Remotion for the whole timeline otherwise.  Both the generic host (omitted selector at lease time) and
the render-export adapter call this module, so there is a single decision site.

The structural check lives with the FFmpeg backend in the rendering pack.  It is
imported lazily, as other core modules do for pack code, because the check is
the backend's own statement of what it can render; copying it into core would
create a second rule that drifts.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from astrid.core.rendering.contracts import FFMPEG_RENDERER_ID, REMOTION_RENDERER_ID


def remotion_routing_reasons(config: Mapping[str, Any]) -> list[str]:
    """Why ``config`` cannot be rendered by ``rendering.ffmpeg``; empty means FFmpeg.

    Only the structural check is consulted.  The probe-dependent half of the
    backend's ``support()`` (missing assets, stream layout) is a property of the
    media, not the timeline's shape; the backend reports it itself rather than
    silently re-routing a film to a far slower engine.
    """
    from astrid.packs.rendering.rendering.renderers.ffmpeg import structural_reasons

    return structural_reasons(config, allow_audio_reactive=False)


def element_pass_reasons(config: Mapping[str, Any]) -> list[str]:
    """Why FFmpeg cannot render ``config`` even with its element pass; empty means it can.

    Non-empty ``remotion_routing_reasons`` with empty element-pass reasons
    means every refusal is an element clip: the hybrid route, which still
    needs the Remotion runtime for those clips.
    """
    from astrid.packs.rendering.rendering.renderers.ffmpeg import structural_reasons

    return structural_reasons(config, allow_audio_reactive=False, allow_elements=True)


def choose_renderer(config: Mapping[str, Any], *, remotion_ok: bool) -> tuple[str, str | None]:
    """Return ``(selector, reason)``; ``reason`` is why Remotion was chosen, else None.

    When FFmpeg refuses the timeline but this host cannot run Remotion, FFmpeg
    is still returned so the backend fails with its own reasons (for element
    clips, naming each clip that needs Remotion).
    """
    if remotion_ok and remotion_routing_reasons(config):
        # Name what forces the whole timeline to Remotion, not an element clip.
        whole_timeline_reasons = element_pass_reasons(config)
        if whole_timeline_reasons:
            return REMOTION_RENDERER_ID, whole_timeline_reasons[0]
    return FFMPEG_RENDERER_ID, None
