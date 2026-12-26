"""The one rule that picks a renderer when the caller names none.

FFmpeg assembles every supported clip, including windows drawn by built-in or
pack renderers. Remotion is the fallback only when it can draw the whole film.
Both the generic host and the export task use this decision and its runtime
requirements, so a Python-only film never needs the browser capture runtime.

The structural check lives with the FFmpeg backend in the rendering pack.  It is
imported lazily, as other core modules do for pack code, because the check is
the backend's own statement of what it can render; copying it into core would
create a second rule that drifts.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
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
    means FFmpeg can assemble the film using the selected clip renderers.
    """
    from astrid.packs.rendering.rendering.renderers.ffmpeg import structural_reasons

    return structural_reasons(config, allow_audio_reactive=False, allow_elements=True)


def choose_renderer(config: Mapping[str, Any], *, remotion_ok: bool) -> tuple[str, str | None]:
    """Return ``(selector, reason)``; ``reason`` is why Remotion was chosen, else None.

    When FFmpeg refuses the timeline but this host cannot run Remotion, FFmpeg
    is still returned so the backend fails with its own reasons (for element
    clips, naming each clip that needs Remotion).
    """
    from astrid.packs.rendering.rendering.renderers import clip_runner
    from astrid.packs.rendering.rendering.renderers.remotion import run as remotion

    reasons = element_pass_reasons(config)
    with _element_lookup(config) as lookup:
        claims = _clip_claims(config, lookup)
        # Each bound runner states its own refusals, once per family and
        # without launching anything.
        runner_reasons: list[str] = []
        seen_families: set[str] = set()
        for _clip, claim in claims:
            runner = clip_runner.bind(claim)
            if runner.id not in seen_families:
                seen_families.add(runner.id)
                runner_reasons.extend(runner.support_reasons(config))
        if runner_reasons:
            raise _unsupported(config, runner_reasons)
        if not reasons:
            return FFMPEG_RENDERER_ID, None
        for clip, claim in claims:
            if clip_runner.WHOLE_FILM not in clip_runner.bind(claim).capabilities:
                raise _unsupported(config, [*reasons,
                    f"Clip {clip.get('id')!r} uses {claim.id!r}, which whole-film Remotion cannot draw"])
        try:
            remotion._timeline_element_selection(config, registry=lookup._registry)
        except (ValueError, KeyError) as exc:
            raise _unsupported(config, [*reasons, str(exc)]) from exc
    if remotion_ok:
        return REMOTION_RENDERER_ID, reasons[0]
    return FFMPEG_RENDERER_ID, None


def _unsupported(config: Mapping[str, Any], reasons: list[str]) -> ValueError:
    clips = ", ".join(
        f"{clip.get('id')!r} ({clip.get('clipType')!r})"
        for clip in config.get("clips", []) if isinstance(clip, Mapping)
    )
    return ValueError(
        f"No renderer can draw this film's clips {clips or '(empty)'}: "
        + "; ".join(reasons)
        + ". Recovery: remove or replace the named unsupported clip/property, "
          "or install its declared renderer and retry."
    )


@contextmanager
def _element_lookup(config: Mapping[str, Any]):
    """Use the same verified pinned project elements as the element pass."""
    from astrid.core.rendering.project_elements import selections, stage_project_elements
    from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import _ElementLookup
    from astrid.packs.rendering.rendering.renderers.remotion import run as remotion

    if selections(config):
        with TemporaryDirectory(prefix="astrid-render-selection-") as temporary:
            registry, _ = stage_project_elements(
                config, Path(temporary), registry=remotion._load_render_element_registry(),
            )
            yield _ElementLookup(None, registry=registry)
    else:
        yield _ElementLookup(None)


def _clip_claims(config: Mapping[str, Any], lookup: Any) -> list[tuple[Any, Any]]:
    from astrid.core.rendering.registry import RendererRegistryError
    from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import renderer_for
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import element_clips
    from astrid.packs.rendering.rendering.renderers.threejs.element import CLIP_TYPE

    claims = []
    for clip in element_clips(config):
        try:
            if clip.get("clipType") != CLIP_TYPE:
                # renderer_for retains a legacy unresolved-type fallback; routing
                # must verify the definition before claiming it can draw the film.
                lookup.find(clip)
            claims.append((clip, renderer_for(clip, lookup=lookup)))
        except (ValueError, KeyError, RendererRegistryError) as exc:
            raise _unsupported(config, [f"Clip {clip.get('id')!r}: {exc}"]) from exc
    return claims


def remotion_requirements(config: Mapping[str, Any], selector: str) -> list[str]:
    """Why the selected renderers need the server-owned browser capture runtime."""
    if selector in {REMOTION_RENDERER_ID, "rendering.threejs"}:
        return element_pass_reasons(config) or [f"{selector} needs the Remotion capture runtime"]
    if selector != FFMPEG_RENDERER_ID:
        return []
    from astrid.packs.rendering.rendering.renderers import clip_runner

    with _element_lookup(config) as lookup:
        return [
            f"Clip {clip.get('id')!r} ({clip.get('clipType')!r}) uses {claim.id!r} and needs the Remotion capture runtime"
            for clip, claim in _clip_claims(config, lookup)
            if clip_runner.CAPTURE_RUNTIME in clip_runner.bind(claim).requirements
        ]
