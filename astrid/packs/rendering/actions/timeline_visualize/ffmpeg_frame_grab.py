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
import os
import subprocess
from collections import Counter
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
    materialized_root: Path | None = None,
    materialized_objects: Mapping[str, Any] | None = None,
    fallback_reasons: Counter[str] | None = None,
) -> FrameGrab | None:
    """Return a grab plan, recording a reason when the frame needs Remotion."""
    import shutil

    from astrid.core.timeline.duration import clip_end_frame, clip_start_frame
    from astrid.packs.rendering.rendering.renderers.ffmpeg import (
        frame_grab_asset_path,
        frame_grab_canvas,
        frame_grab_is_media_clip,
        frame_grab_theme_canvas_reasons,
        structural_reasons,
    )

    def reject(reason: str) -> None:
        if fallback_reasons is not None:
            fallback_reasons[reason] += 1

    if not isinstance(config, Mapping) or not config.get("clips"):
        reject("no_config")
        return None
    if shutil.which("ffmpeg") is None:
        reject("no_ffmpeg")
        return None
    phase = "planning_error"
    try:
        width, height, fps = frame_grab_canvas(config)
        tracks = {str(t.get("id")): t for t in config.get("tracks", []) if isinstance(t, Mapping)}
        active = []
        for clip in config["clips"]:
            if clip.get("transition"):
                reject("transition")  # a neighbour's transition may blend into this frame
                return None
            if clip_start_frame(clip, fps) <= frame < clip_end_frame(clip, fps):
                active.append(clip)
        # Audio does not paint; every other active clip is part of the picture.
        picture = [c for c in active
                   if tracks.get(str(c.get("track")), {}).get("kind") != "audio"]
        if len(picture) != 1:
            reject("not_exactly_one_picture_clip")
            return None
        if picture[0].get("clipType") != "media":
            reject("not_a_media_clip")
            return None
        clip = picture[0]
        track = tracks.get(str(clip.get("track")), {})
        if not frame_grab_is_media_clip(clip, track):
            reject("not_a_media_clip")
            return None
        start = clip_start_frame(clip, fps)
        # The slice is the timeline reduced to this clip, moved to frame zero so the
        # backend's contiguity rule judges the clip, not the frames before it.
        slice_timeline = copy.deepcopy(dict(config))
        slice_timeline["clips"] = [{**copy.deepcopy(dict(clip)), "at": 0}]
        if structural_reasons(slice_timeline):
            reject("structure")
            return None
        # Judge the theme canvas from the path alone: building a RenderRequest here
        # would validate against the task's inherited verified source and raise.
        if frame_grab_theme_canvas_reasons(theme_path, config):
            reject("theme_or_canvas")
            return None
        phase = "missing_or_invalid_asset"
        registry = json.loads(Path(assets_path).read_text(encoding="utf-8"))
        asset_key = str(clip.get("asset") or "")
        entry = registry["assets"][asset_key]
        media_id = entry.get("media_id") or entry.get("managed_media_id") or entry.get("runtime_object_id")
        if media_id:
            source = _managed_asset_path(
                entry, media_id=str(media_id), materialized_root=materialized_root,
                materialized_objects=materialized_objects,
            )
        else:
            source = frame_grab_asset_path(
                entry, asset_id=asset_key, assets_path=Path(assets_path)
            )
        source_seconds = float(clip.get("from", 0) or 0) + (frame - start) / fps
    except (ValueError, KeyError, TypeError, OSError, AttributeError):
        reject(phase)
        return None
    return FrameGrab(frame, source, source_seconds, width, height, slice_timeline["clips"][0])


def _managed_asset_path(entry: Mapping[str, Any], *, media_id: str,
                        materialized_root: Path | None,
                        materialized_objects: Mapping[str, Any] | None) -> Path:
    """Resolve only a digest-verified host materialization, never a registry locator/CAS."""
    expected = (entry.get("sha256") or entry.get("digest") or entry.get("content_sha256")
                or entry.get("content_hash") or entry.get("object_id"))
    if not isinstance(expected, str) and media_id.startswith("sha256:"):
        expected = media_id  # a content-addressed media id is its own digest
    if not isinstance(expected, str):
        raise ValueError("managed asset has no digest")
    expected = expected.removeprefix("sha256:")
    if len(expected) != 64 or any(c not in "0123456789abcdefABCDEF" for c in expected):
        raise ValueError("managed asset digest is invalid")
    if materialized_root is None or not isinstance(materialized_objects, Mapping):
        raise ValueError("managed asset is not materialized")
    value = next((materialized_objects[key] for key in (media_id, expected, f"sha256:{expected}")
                  if key in materialized_objects), None)
    if not isinstance(value, (str, Path)) or not value:
        raise ValueError("managed asset is not materialized")
    root = Path(materialized_root).resolve(strict=True)
    path = Path(value)
    probe = path
    while probe != probe.parent:
        if probe.is_symlink():
            raise ValueError("managed asset materialization is a symlink")
        probe = probe.parent
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root) or not resolved.is_file():
        raise ValueError("managed asset is outside materialized root")
    with resolved.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    if not os.path.samefile(path, resolved) or digest != expected.lower():
        raise ValueError("managed asset digest mismatch")
    return resolved


def _grab_one(grab: FrameGrab, destination: Path, resolution: Sequence[int] | None) -> bool:
    from astrid.packs.rendering.rendering.renderers.ffmpeg import frame_grab_filter_constants

    _COLOUR_FRAMES, _COLOUR_SCALE = frame_grab_filter_constants()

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
        from astrid.packs.rendering.rendering.renderers.remotion import resize_frame_outputs

        resize_frame_outputs(destination.parent, (int(resolution[0]), int(resolution[1])))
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
