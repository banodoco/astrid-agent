"""Canonical on-screen layer addresses on captured timeline tiles (``c08.loras``)."""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MIN_OPACITY = 0.05
ROLE_COLOURS = {"picture": "#38bdf8", "background": "#a3a3a3", "content": "#facc15"}
DEFAULT_COLOUR = "#e5e7eb"
BACKING = "#0b1220"
DEFAULT_CANVAS = (1920, 1080)


@dataclass(frozen=True)
class SceneLabel:
    address: str
    z: int
    role: str
    opacity: float | None
    bounds: tuple[float, float, float, float] | None
    bounds_source: str
    visible: bool | str


def labels_for_scene(answer: Mapping[str, Any], addresses: Mapping[str, str]) -> list[SceneLabel]:
    """Format public rows and owner-provided addresses without evaluating visibility."""
    labels = []
    for z, layer in enumerate(reversed(answer["layers"])):
        if layer["visible"] is False:
            continue
        bounds = layer["bounds"]
        rect = bounds.get("rect") if bounds["status"] == "known" else None
        box = None if rect is None else (rect["x"], rect["y"],
                                         rect["x"] + rect["width"], rect["y"] + rect["height"])
        labels.append(SceneLabel(addresses[layer["clipId"]], z, layer["role"], layer["opacity"],
                                 box, "unknown" if box is None else "full" if layer["fullFrame"] else "declared",
                                 layer["visible"]))
    return labels


def canvas_of(config: Mapping[str, Any]) -> dict[str, int]:
    """Return the declared visual canvas, defaulting to 1920 by 1080."""
    canvas = ((config.get("theme_overrides") or {}).get("visual") or {}).get("canvas") or {}
    try:
        width, height = int(canvas.get("width") or DEFAULT_CANVAS[0]), int(canvas.get("height") or DEFAULT_CANVAS[1])
    except (TypeError, ValueError):
        width, height = DEFAULT_CANVAS
    return {"width": width, "height": height}


def labels_for(config: Mapping[str, Any], frame: int, fps: float,
               canvas: Mapping[str, int] | None = None) -> list:
    """Visible timeline clips at a frame, top first, using the canonical on-screen model."""
    from astrid.core.timeline.onscreen import element_coverage, visible_at

    types = {str(clip.get("clipType")) for clip in config.get("clips") or ()
             if isinstance(clip, Mapping) and clip.get("clipType")}
    return visible_at(config, frame, fps, dict(canvas or canvas_of(config)), element_coverage(types))


def addresses_at(config: Mapping[str, Any], frame: int, fps: float,
                 canvas: Mapping[str, int] | None = None) -> list[str]:
    """Visible addresses at or above the canonical 5 percent opacity threshold, top first."""
    return [item.address for item in labels_for(config, frame, fps, canvas) if item.opacity >= MIN_OPACITY]


def declared_by_address(config: Mapping[str, Any]) -> dict[str, frozenset[str]]:
    """What each clip declares about its box and alpha ("bounds", "opacity"), by address.

    A plain clip declares neither: its legend line names it without "unknown" notes (an
    undeclared alpha is also what leaves its visibility unknown). Animations and modifiers
    change both, so they count as declaring both."""
    from astrid.core.timeline import clip_fields
    from astrid.core.timeline.onscreen import CROP_FIELDS, LAYOUT_KEYS, _address

    declared: dict[str, frozenset[str]] = {}
    for clip in config.get("clips") or ():
        if not isinstance(clip, Mapping):
            continue
        params = clip.get("params") if isinstance(clip.get("params"), Mapping) else {}
        moving = any(clip_fields.read(clip, name) is not None for name in ("entrance", "exit")) or bool(clip.get("modifiers"))
        bounds = (moving or any(key in clip or key in params for key in LAYOUT_KEYS)
                  or any(clip_fields.read(clip, name) not in (None, 0) for name in CROP_FIELDS))
        opacity = moving or clip_fields.read(clip, "opacity") is not None
        kinds = frozenset(name for name, on in (("bounds", bounds), ("opacity", opacity)) if on)
        for address in (_address(clip), str(clip.get("id", ""))):
            declared[address] = kinds
    return declared


def draw_labels(image, layers: Sequence[Any], *, canvas: Mapping[str, int],
                tile_size: Sequence[int], max_labels: int = 12,
                declared: Mapping[str, frozenset[str]] | None = None):
    """Outline declared boxes and list full-frame/unknown-bound layers in a tile legend.

    ``declared`` (from ``declared_by_address``) quiets the "unknown" notes for clips that
    declare no box or opacity; layers it does not name keep them."""
    from PIL import ImageDraw

    from ..layers.base import draw_text, text_width

    out = image.convert("RGB").copy()
    draw = ImageDraw.Draw(out)
    sx = float(tile_size[0]) / float(canvas["width"])
    sy = float(tile_size[1]) / float(canvas["height"])
    shown = sorted((item for item in layers if item.opacity is None or item.opacity >= MIN_OPACITY),
                   key=lambda item: item.z)
    boxed_all = [item for item in shown if item.bounds_source != "full" and item.bounds is not None
                 and item.opacity is not None and getattr(item, "visible", True) is True]
    legend = [item for item in shown if item not in boxed_all]
    boxed = boxed_all[:max_labels]
    size = 11
    for item in boxed:
        colour = ROLE_COLOURS.get(item.role, DEFAULT_COLOUR)
        x0, y0, x1, y1 = item.bounds
        rect = (x0 * sx, y0 * sy, x1 * sx, y1 * sy)
        draw.rectangle(rect, outline=colour, width=2)
        tx = max(0, min(rect[0], float(tile_size[0]) - 4))
        ty = rect[1] - size - 6 if rect[1] - size - 6 >= 0 else rect[1] + 2
        _backed_text(draw, (tx, ty), item.address, size, colour, text_width, draw_text)
    def declares(item, kind: str) -> bool:
        return declared is None or item.address not in declared or kind in declared[item.address]

    lines = [(item.address + f" ({item.role})"
              + (" bounds unknown" if item.bounds is None and declares(item, "bounds") else "")
              + (" opacity unknown" if item.opacity is None and declares(item, "opacity") else "")
              + (" visibility unknown" if getattr(item, "visible", True) == "unknown" and declares(item, "opacity")
                 else ""),
              ROLE_COLOURS.get(item.role, DEFAULT_COLOUR)) for item in legend]
    hidden = len(boxed_all) - len(boxed)
    if hidden > 0:
        lines.append((f"+{hidden} more", DEFAULT_COLOUR))
    for index, (line, colour) in enumerate(lines[:max_labels]):
        _backed_text(draw, (4, 4 + index * (size + 6)), line, size, colour, text_width, draw_text)
    return out


def overlay_labels_frame(image, config: Mapping[str, Any], frame: int, fps: float, *,
                         capture=None, source_identity: str = ""):
    """Draw the visible addresses for one exact decoded frame on a display copy."""
    if capture is not None:
        layers, canvas = capture.labels(frame, source_identity=source_identity)
        return draw_labels(image, layers, canvas=canvas, tile_size=image.size, declared=declared_by_address(config))
    canvas = canvas_of(config)
    return draw_labels(image, labels_for(config, frame, fps, canvas), canvas=canvas, tile_size=image.size,
                       declared=declared_by_address(config))


def overlay_labels_at(image, config: Mapping[str, Any], seconds: float, fps: float):
    """Draw the visible addresses for a contact tile using timeline frame rounding."""
    frame = int(math.floor(float(seconds) * float(fps) + 0.5))
    return overlay_labels_frame(image, config, frame, fps)


def _backed_text(draw, xy, text: str, size: int, colour: str, text_width, draw_text) -> None:
    """Draw address text over a dark backing so it reads over any picture."""
    width = text_width(draw, text, size)
    x, y = xy
    draw.rectangle((x - 1, y - 1, x + width + 3, y + size + 3), fill=BACKING)
    draw_text(draw, (x + 1, y), text, size, colour)
