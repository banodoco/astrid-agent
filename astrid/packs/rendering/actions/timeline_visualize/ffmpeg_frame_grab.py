"""Remotion-free composed frames for spans the FFmpeg backend already renders.

A frame whose slice is one opaque media clip on the canvas needs no browser:
``ffmpeg -ss <source time> -i <source> -frames:v 1`` with the backend's own
scale/pad/colour chain gives the pixels the full FFmpeg render would hold.
Anything that needs compositing (text, overlays, effects, several layers)
returns no plan and stays on Remotion.
"""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FFMPEG_RENDERER_IDENTITY = "astrid.ffmpeg.frame-grab.v1"
_MAX_PARALLEL = 8


@dataclass(frozen=True)
class FrameGrab:
    """One planned grab: the source file, its canonical source time and the canvas."""

    frame: int
    source: Path
    source_seconds: float
    width: int
    height: int
    slice: Mapping[str, Any]

    def cache_key(self, resolution: Sequence[int] | None) -> str:
        stat = self.source.stat()
        payload = {
            "renderer": FFMPEG_RENDERER_IDENTITY,
            "slice": self.slice,
            "frame": self.frame,
            "source": [str(self.source), stat.st_size, stat.st_mtime_ns],
            "source_seconds": round(self.source_seconds, 9),
            "canvas": [self.width, self.height],
            "resolution": list(resolution) if resolution is not None else None,
        }
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        return hashlib.sha256(text.encode("utf-8")).hexdigest()


def plan_frame_grab(
    config: Mapping[str, Any] | None,
    frame: int,
    *,
    assets_path: Path,
    theme_path: Path | None = None,
) -> FrameGrab | None:
    """Return a grab plan when the frame's slice passes the FFmpeg backend, else ``None``."""
    import shutil

    from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
    from astrid.core.timeline.duration import clip_end_frame, clip_start_frame
    from astrid.packs.rendering.rendering.renderers.ffmpeg.support import (
        _asset_path,
        _canvas,
        _theme_canvas_reasons,
        is_media_clip,
        structural_reasons,
    )

    if not isinstance(config, Mapping) or not config.get("clips") or shutil.which("ffmpeg") is None:
        return None
    try:
        width, height, fps = _canvas(config)
        tracks = {str(t.get("id")): t for t in config.get("tracks", []) if isinstance(t, Mapping)}
        active = []
        for clip in config["clips"]:
            if clip.get("transition"):
                return None  # a neighbour's transition may blend into this frame
            if clip_start_frame(clip, fps) <= frame < clip_end_frame(clip, fps):
                active.append(clip)
        # Audio does not paint; every other active clip is part of the picture.
        picture = [c for c in active
                   if tracks.get(str(c.get("track")), {}).get("kind") != "audio"]
        if len(picture) != 1 or picture[0].get("clipType") != "media":
            return None
        clip = picture[0]
        track = tracks.get(str(clip.get("track")), {})
        if not is_media_clip(clip, track):
            return None
        start = clip_start_frame(clip, fps)
        # The slice is the timeline reduced to this clip, moved to frame zero so the
        # backend's contiguity rule judges the clip, not the frames before it.
        slice_timeline = copy.deepcopy(dict(config))
        slice_timeline["clips"] = [{**copy.deepcopy(dict(clip)), "at": 0}]
        if structural_reasons(slice_timeline):
            return None
        request = RenderRequest(
            schema_version=SCHEMA_VERSION, timeline_path="timeline.json", output_name="frame.mp4",
            backend_config={"rendering.remotion": {"theme_path": str(theme_path)}} if theme_path else {},
        )
        if _theme_canvas_reasons(request, config):
            return None
        registry = json.loads(Path(assets_path).read_text(encoding="utf-8"))
        asset_key = str(clip.get("asset") or "")
        entry = registry["assets"][asset_key]
        source = _asset_path(entry, asset_id=asset_key, assets_path=Path(assets_path))
        source_seconds = float(clip.get("from", 0) or 0) + (frame - start) / fps
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        return None
    return FrameGrab(frame, source, source_seconds, width, height, slice_timeline["clips"][0])


def _grab_one(grab: FrameGrab, destination: Path, resolution: Sequence[int] | None) -> bool:
    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
        _COLOUR_FRAMES,
        _COLOUR_SCALE,
    )

    w, h = grab.width, grab.height
    chain = (f"scale={w}:{h}:force_original_aspect_ratio=decrease:{_COLOUR_SCALE},"
             f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p,{_COLOUR_FRAMES}")
    result = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{grab.source_seconds:.6f}",
         "-i", str(grab.source), "-frames:v", "1", "-vf", chain, str(destination)],
        capture_output=True, text=True,
    )
    if result.returncode or not destination.is_file() or destination.stat().st_size == 0:
        destination.unlink(missing_ok=True)
        return False  # e.g. a seek past the source's end: the caller falls back to Remotion
    if resolution is not None:
        from astrid.packs.rendering.rendering.renderers.remotion.run import _resize_frame_outputs

        _resize_frame_outputs(destination.parent, (int(resolution[0]), int(resolution[1])))
    return True


def grab_frames(
    grabs: Sequence[FrameGrab], output_dir: Path, resolution: Sequence[int] | None,
) -> dict[int, Path]:
    """Run one ffmpeg per frame in parallel; return the frames that succeeded."""
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    # One directory per frame keeps the resize pass from touching its neighbours.
    destinations = {}
    for grab in grabs:
        folder = output_dir / f"grab-{grab.frame:09d}"
        folder.mkdir(exist_ok=True)
        destinations[grab.frame] = folder / f"frame-{grab.frame:09d}.png"
    import os

    workers = max(1, min(len(grabs), os.cpu_count() or 4, _MAX_PARALLEL))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        outcomes = list(pool.map(lambda g: _grab_one(g, destinations[g.frame], resolution), grabs))
    return {g.frame: destinations[g.frame] for g, ok in zip(grabs, outcomes) if ok}
