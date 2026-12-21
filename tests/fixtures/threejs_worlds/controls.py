"""Plan 145 controls: the projects TH-2 to TH-5 compare before and after the
Three.js extraction.

TH-1 prepares one mixed project (a saved world, a title and a transparent
Python graphic) and one plain-film control, plus the preview window and the
delivery reference they are measured against.  Nothing here renders: the
camera (window), trim (clip ``from``/``to``) and frame times come from the same
pure timeline algebra the focused proof pins, so preparation runs with Plan
128, 125, 142 and 47 IP3 withheld.

The saved world reuses the focused proof's own package fixture rather than a
copy, and the 47 IP1/IP3A lifecycle case names are prepared here for TH-4a.
"""

from __future__ import annotations

import json
from pathlib import Path

from astrid.core.rendering.contracts import FrameWindow

from tests.packs.rendering.test_live_scene_boundary import _package

CANVAS = {"width": 320, "height": 180, "fps": 30}
PREVIEW_START_FRAME = 180
PREVIEW_END_FRAME = 210
TITLE_TEXT = "Lantern Valley"
OVERLAY_COLOR = "#f0d214"

# The 47 IP1/IP3A lifecycle cases TH-4a replays; TH-1 prepares the names only.
LIFECYCLE_CASES = (
    "install",
    "restart",
    "edit-title",
    "upgrade",
    "restore",
    "interrupt-update",
)


def world_package(html: str = "<html></html>") -> dict:
    """The saved world, reusing the focused proof's own package fixture."""
    return _package(html)


def python_overlay_inputs() -> dict:
    """The transparent Python graphic's inputs, from Plan 128's hello_renderer."""
    return {
        "id": "square",
        "track": "overlay",
        "clipType": "hello-square",
        "at": 6,
        "hold": 1,
        "params": {"color": OVERLAY_COLOR},
    }


def _title_clip() -> dict:
    return {
        "id": "title",
        "track": "titles",
        "clipType": "text",
        "at": 6,
        "hold": 1,
        "text": {"content": TITLE_TEXT, "fontSize": 24, "color": "#ffff00"},
        "params": {"anchor": "top"},
    }


def _pulse_clip() -> dict:
    return {
        "id": "pulse",
        "track": "audio",
        "clipType": "media",
        "at": 6.2,
        "from": 1,
        "to": 2.2,
        "speed": 2,
        "asset": "pulse",
        "volume": 0.8,
    }


def _world_clip(package: dict) -> dict:
    return {
        "id": "world",
        "track": "worlds",
        "clipType": "haus.astrid.liveScene",
        "at": 2,
        "from": 55,
        "to": 75,
        "speed": 2,
        "app": {"liveScene": package, "sentinel": "retained"},
    }


def saved_world_and_title(package: dict | None = None) -> dict:
    """The saved world and title control, plus ordinary audio.

    The Three.js renderer draws the world and the title; the audio is carried by
    the shared assembly.  This is the project the focused proof already pins.
    """
    return {
        "theme": "banodoco-default",
        "theme_overrides": {"visual": {"canvas": dict(CANVAS)}},
        "tracks": [
            {"id": "worlds", "kind": "visual", "label": "Worlds"},
            {"id": "titles", "kind": "visual", "label": "Titles"},
            {"id": "audio", "kind": "audio", "label": "Audio"},
        ],
        "clips": [
            _world_clip(package if package is not None else world_package()),
            _title_clip(),
            _pulse_clip(),
        ],
    }


def flat_2d_control() -> dict:
    """The plain-film control: a title and audio, no world and no pack."""
    return {
        "theme": "banodoco-default",
        "theme_overrides": {"visual": {"canvas": dict(CANVAS)}},
        "tracks": [
            {"id": "titles", "kind": "visual", "label": "Titles"},
            {"id": "audio", "kind": "audio", "label": "Audio"},
        ],
        "clips": [_title_clip(), _pulse_clip()],
    }


def mixed_project(package: dict | None = None) -> dict:
    """One mixed project: the saved world and title plus the Python overlay.

    The overlay sits on its own track, so the world layer materializes alone and
    the graphic is composed separately, exactly as the plan's matrix requires.
    """
    project = saved_world_and_title(package)
    project["tracks"].insert(2, {"id": "overlay", "kind": "visual", "label": "Overlay"})
    project["clips"].insert(2, python_overlay_inputs())
    return project


def preview_window() -> FrameWindow:
    """The preview camera: 30 frames at the authored 30 fps on the saved canvas."""
    return FrameWindow(
        start_frame=PREVIEW_START_FRAME,
        end_frame=PREVIEW_END_FRAME,
        fps_rational=(CANVAS["fps"], 1),
    )


def assets_registry() -> dict:
    """The audio asset the controls reference."""
    return {"assets": {"pulse": {"object_id": "pulse-object"}}}


def delivery_reference() -> dict:
    """The camera, trim and frame times the controls must reproduce."""
    path = Path(__file__).parent / "delivery_reference.json"
    return json.loads(path.read_text(encoding="utf-8"))
