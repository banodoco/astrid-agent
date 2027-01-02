"""Who owns live-scene capture, and the refusal when nobody does.

A world (``haus.astrid.liveScene`` clip) is drawn by the capture its selected
pack declares under ``extensions.astrid.live_scene_capture``. The host never
names the pack: it asks which admitted, enabled pack declares that capture.
Removing or disabling the pack therefore withdraws both the declaration and the
registration the render path resolves through, and a film that still carries a
world is refused with restore guidance before any cache lookup or capture.

This module reads manifests only; it imports no pack code.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrid.core.pack.discovery import discover_pack_metadata
from astrid.core.pack.source_setup import load_source_state

LIVE_SCENE_CLIP_TYPE = "haus.astrid.liveScene"
_DECLARATION = "live_scene_capture"
# Where the Remotion bundle imports the world surface from: remotion/src/selected-world-surface.tsx
# names it relative to the Remotion project's parent, so the bytes a delivery
# frame draws live here, not necessarily in the executing checkout or the owner.
BUNDLE_SURFACE_SOURCE = "astrid/packs/threejs_worlds/ui/threejs-live-editor"


class WorldsUnavailable(ValueError):
    """A film carries a world but no admitted, enabled pack captures it."""


@dataclass(frozen=True)
class WorldsOwner:
    """The admitted pack that declares live-scene capture."""

    pack_id: str
    root: Path
    runner: str
    surface: str


def _declaration(pack: Any) -> Mapping[str, Any] | None:
    astrid = pack.extensions.get("astrid") if isinstance(pack.extensions, Mapping) else None
    value = astrid.get(_DECLARATION) if isinstance(astrid, Mapping) else None
    if isinstance(value, Mapping) and value.get("clip_type") == LIVE_SCENE_CLIP_TYPE:
        return value
    return None


def worlds_owner() -> WorldsOwner | None:
    """The admitted, enabled pack declaring live-scene capture; ``None`` when there is none.

    A pack is the owner only while it is discovered, not disabled in the source
    state, and still holds the surface file its declaration names.
    """
    disabled = {str(item) for item in load_source_state().get("disabled", [])}
    for discovered in discover_pack_metadata():
        declaration = _declaration(discovered.pack)
        if declaration is None or discovered.id in disabled:
            continue
        root = discovered.pack_dir.resolve()
        surface = declaration.get("surface")
        if not isinstance(surface, str) or not (root / surface).is_file():
            continue
        runner = declaration.get("runner")
        if not isinstance(runner, str) or not runner:
            continue
        return WorldsOwner(discovered.id, root, runner, surface)
    return None


def restore_guidance() -> str:
    return (
        "Worlds are drawn by the Three.js Worlds pack (threejs_worlds), which is not installed or is "
        "disabled here. Restore it (re-enable it in Settings, or `astrid packs add <source> --pack-id "
        "threejs_worlds`) and render again; the saved world stays in the timeline untouched."
    )


def missing_worlds_reason(clip: Mapping[str, Any]) -> str:
    return (
        f"clip {clip.get('id')!r} ({LIVE_SCENE_CLIP_TYPE}) has no capture owner. {restore_guidance()}"
    )


def require_worlds(clips: Sequence[Mapping[str, Any]], *, owner: WorldsOwner | None) -> WorldsOwner | None:
    """Refuse the first world clip when ``owner`` is ``None``; otherwise pass ``owner`` through."""
    if owner is None:
        for clip in clips:
            if clip.get("clipType") == LIVE_SCENE_CLIP_TYPE:
                raise WorldsUnavailable(missing_worlds_reason(clip))
    return owner
