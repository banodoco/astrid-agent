"""The world capture FFmpeg's cached element windows use once the selected pack declares it.

The declaration and its admission live in ``astrid.core.rendering.worlds``; this
module only draws a window and never decides whether a world may be drawn.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.core.rendering.registry import ClipRendererClaim
from astrid.core.rendering.worlds import LIVE_SCENE_CLIP_TYPE
from astrid.packs.rendering.shared.live_scenes.package import validate_package

CLIP_TYPE = LIVE_SCENE_CLIP_TYPE
CLAIM = ClipRendererClaim("threejs", "threejs")


def source_digest(clip: Mapping[str, Any]) -> str:
    """Verify the complete package before even looking up a cached window."""
    app = clip.get("app")
    package = app.get("liveScene") if isinstance(app, Mapping) else None
    validate_package(package)
    assert isinstance(package, Mapping)  # validate_package rejects every other shape.
    return str(package["revision"])


def renderer_digest() -> str:
    """Bind capture, composition and imported world runtime source to the cache."""
    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements
    from astrid.packs.rendering.rendering.renderers.threejs import run

    identity = [
        run.BACKEND_VERSION,
        run.THREE_VERSION,
        elements.renderer_digest(run.resolve_remotion_project_dir(), run.THREE_COMPOSITION_ID),
        elements.element_source_digest(Path(run.__file__).parent),
    ]
    return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()


def support_reasons(timeline: Mapping[str, Any]) -> list[str]:
    """Ask the same three.js implementation that captures these world frames."""
    from astrid.packs.rendering.rendering.renderers.threejs import run

    clips = [clip for clip in timeline.get("clips", [])
             if isinstance(clip, Mapping) and clip.get("clipType") == CLIP_TYPE]
    if not clips:
        return []
    world_timeline = {**timeline, "clips": clips}
    return run._support_reasons(world_timeline)


def render_window(
    request: RenderRequest,
    sub_timeline: Mapping[str, Any],
    *,
    workspace: Path,
    config: Mapping[str, Any],
) -> Path:
    """Capture the already localized, alpha-stamped window with ThreeTimelineComposition."""
    from astrid.packs.rendering.rendering.renderers.threejs import run

    workspace.mkdir(parents=True, exist_ok=True)
    timeline_path = workspace / "timeline.json"
    timeline_path.write_text(json.dumps(sub_timeline, sort_keys=True), encoding="utf-8")
    # Project selection remains server-owned, exactly as for rendering.threejs.
    # The internal seam carries only the host's admitted theme and disk limit;
    # the public backend-config refusal remains in force.
    theme = config.get("theme_path")
    settings = run._ThreeSettings(
        project_dir=run.resolve_remotion_project_dir(),
        theme_path=Path(str(theme)) if theme is not None else None,
        min_free_gb=run._parse_min_free_gb(config.get("min_free_gb")),
    )
    sub_request = RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(timeline_path),
        output_name="element-window.mov",
        # Validated world packages are self-contained (assets=[]). The outer
        # FFmpeg pass owns the film's media and audio; this silent capture has
        # no reason to materialize their registry a second time.
    )
    result = run._protocol_render(sub_request, workspace=workspace, _settings=settings)
    return (workspace / result.video.path).resolve()
