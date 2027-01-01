"""Plan 145 controls: the projects TH-2 to TH-5 compare before and after the
Three.js extraction.

TH-1 prepares one mixed project (a saved world, a title, the admitted Python
graphic and ordinary audio) and one plain-film control, plus the preview
window, the delivery reference and the adapter trace they are measured
against.  Preparation itself renders nothing: the camera (window), trim (clip
``from``/``to``) and frame times come from the same pure timeline algebra the
focused proof pins, so preparation runs with Plan 128, 125, 142 and 47 IP3
withheld.  ``preview_harness.adapter_trace`` executes delivery for real.

The saved world reuses the focused proof's own package fixture rather than a
copy, and the 47 IP1/IP3A lifecycle case names are prepared here for TH-4a.

The Python graphic is not an invented clip type: it names the element the
admitted ``hello_renderer`` pack contributes (``id``/``kind``/``packId``/
``revision``), exactly the identity the App half pins in
``compositions/fixtures/deliveryReference.ts`` and the installed pack admits.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from astrid.core.rendering.contracts import FrameWindow

from tests.packs.rendering.test_live_scene_boundary import _package

CANVAS = {"width": 320, "height": 180, "fps": 30}
# The delivery canvas is what the film renders at; the EA-2f preview proxy
# decodes at half of it on each axis, so a preview frame can never be the
# delivered frame.
DELIVERY_CANVAS = dict(CANVAS)
PREVIEW_CANVAS = {"width": CANVAS["width"] // 2, "height": CANVAS["height"] // 2}
PREVIEW_START_FRAME = 180
PREVIEW_END_FRAME = 210
TITLE_TEXT = "Lantern Valley"
OVERLAY_COLOR = "#f0d214"

LIVE_SCENE_CLIP_TYPE = "haus.astrid.liveScene"
WORLD_CLIP_ID = "world"
TITLE_CLIP_ID = "title"
AUDIO_CLIP_ID = "pulse"
GRAPHIC_CLIP_ID = "square"
GRAPHIC_PACK_ID = "hello_renderer"
GRAPHIC_ELEMENT_ID = "hello-square"
GRAPHIC_ELEMENT_KIND = "effect"

# TH-1's saved world package: the revision is the digest of the package body
# and the source is the package object, so the world a control clips is this
# package and not a copy of it.  The App half pins the same revision and
# source object id in ``compositions/fixtures/deliveryReference.ts``.
WORLD_SOURCE_OBJECT_ID = "package-object"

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


def graphic_element(descriptor: Mapping[str, Any] | None = None) -> dict:
    """The admitted ``hello_renderer`` element this graphic is.

    With a descriptor (the real ``list_element_descriptors`` row the installed
    pack contributes) the revision is that element's own; without one the
    pinned pack/kind/id are enough to recognise the contract the App half pins.
    """
    element = {"id": GRAPHIC_ELEMENT_ID, "kind": GRAPHIC_ELEMENT_KIND, "packId": GRAPHIC_PACK_ID}
    if descriptor is None:
        return element
    if (descriptor.get("id"), descriptor.get("kind"), descriptor.get("packId")) != (
            GRAPHIC_ELEMENT_ID, GRAPHIC_ELEMENT_KIND, GRAPHIC_PACK_ID):
        raise ValueError(f"graphic descriptor is not {GRAPHIC_PACK_ID}/{GRAPHIC_ELEMENT_ID}: {descriptor!r}")
    return {**element, "revision": descriptor["revision"]}


def python_overlay_inputs(descriptor: Mapping[str, Any] | None = None) -> dict:
    """The transparent Python graphic's inputs, from Plan 128's hello_renderer.

    ``elementRef`` is the admitted element, never a catalog clip type the host
    does not have: the clip is the pack's ``hello-square`` effect, drawn with
    the edited colour, one second long, inside the localized shot.
    """
    return {
        "id": GRAPHIC_CLIP_ID,
        "track": "overlay",
        "clipType": GRAPHIC_ELEMENT_ID,
        "at": 6,
        "hold": 1,
        "params": {"color": OVERLAY_COLOR},
        "elementRef": graphic_element(descriptor),
    }


def _title_clip() -> dict:
    return {
        "id": TITLE_CLIP_ID,
        "track": "titles",
        "clipType": "text",
        "at": 6,
        "hold": 1,
        "text": {"content": TITLE_TEXT, "fontSize": 24, "color": "#ffff00"},
        "params": {"anchor": "top"},
    }


def _pulse_clip() -> dict:
    return {
        "id": AUDIO_CLIP_ID,
        "track": "audio",
        "clipType": "media",
        "at": 6.2,
        "from": 1,
        "to": 2.2,
        "speed": 2,
        "asset": "pulse",
        "volume": 0.8,
    }


def world_clip(package: dict | None = None) -> dict:
    """The saved world clip: the live scene, never plain media."""
    return {
        "id": WORLD_CLIP_ID,
        "track": "worlds",
        "clipType": LIVE_SCENE_CLIP_TYPE,
        "at": 2,
        "from": 55,
        "to": 75,
        "speed": 2,
        "app": {"liveScene": package if package is not None else world_package(),
                "sentinel": "retained"},
    }


_world_clip = world_clip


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


def mixed_project(package: dict | None = None, descriptor: Mapping[str, Any] | None = None) -> dict:
    """One mixed project: the saved world and title plus the admitted graphic.

    The overlay sits on its own track, so the world layer materializes alone and
    the graphic is composed separately, exactly as the plan's matrix requires.
    This is the project TH-1's report and adapter trace both measure: a world
    without the graphic is the *control*, not the mixed project.
    """
    project = saved_world_and_title(package)
    project["tracks"].insert(2, {"id": "overlay", "kind": "visual", "label": "Overlay"})
    project["clips"].insert(2, python_overlay_inputs(descriptor))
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
    return {"assets": {AUDIO_CLIP_ID: {"object_id": "pulse-object"}}}


def world_package_identity() -> dict:
    """TH-1's saved world package identity, recomputed from its own bytes."""
    package = world_package()
    return {"revision": package["revision"], "source_object_id": package["source"]["objectId"]}


def delivery_reference() -> dict:
    """The camera, trim and frame times the controls must reproduce."""
    path = Path(__file__).parent / "delivery_reference.json"
    return json.loads(path.read_text(encoding="utf-8"))
