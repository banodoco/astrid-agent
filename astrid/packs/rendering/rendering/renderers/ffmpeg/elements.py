"""Element pass: Remotion renders only a timeline's element clips for FFmpeg.

An element clip (a pack's React/Remotion component, e.g. ``chapter-card``)
cannot be drawn by FFmpeg, but the rest of the timeline can.  For each visual
track, every contiguous run of element clips (a *window*) becomes one
sub-timeline holding only those clips, shifted to start at zero, stamped as
a transparent layer.  The Remotion backend renders it to ProRes 4444 with
alpha, and the window's clips are replaced on the same track by one media
clip pointing at that intermediate, so the layered FFmpeg compositor keeps
the authored z-order.

Intermediates are cached by everything that changes their pixels: the
sub-timeline itself (element ids, ``elementRef``, params, timing inside the
window, window length, canvas, fps, theme overrides), the element sources,
the assets the element clips reference, the theme file and the Remotion
project.  A re-render that changed only media clips does not start Remotion.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from filelock import FileLock

from astrid.core.rendering.contracts import SCHEMA_VERSION, RenderRequest
from astrid.core.rendering.registry import (
    ClipRendererClaim,
    ClipRendererRegistry,
    RendererRegistryError,
)
from astrid.core.rendering.worlds import (
    LIVE_SCENE_CLIP_TYPE,
    WorldsOwner,
    WorldsUnavailable,
    missing_worlds_reason,
    require_worlds,
    worlds_owner,
)
from astrid.core.timeline.duration import clip_end_frame, clip_start_frame
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import _canvas, is_element_clip

ELEMENT_PASS_VERSION = "2"
REMOTION_ADAPTER = "remotion"
PYTHON_ADAPTER = "python"
INTERMEDIATE_PREFIX = "astrid-element-window-"
_REMOTION_CONFIG_KEYS = ("project_dir", "composition_id", "theme_path", "min_free_gb")
# Pack files whose change can change an element's pixels.  The element's own
# directory is hashed whole; the rest of its pack contributes source code only
# (shared modules imported by the component).
_PACK_SOURCE_SUFFIXES = frozenset({".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".css"})
_SKIPPED_DIRS = frozenset({"node_modules", "__pycache__", ".git"})
# Limits cover complete derived video payloads, not caller-owned render scratch.
# An oversized window still renders, but is not retained in the shared cache.
WINDOW_CACHE_MAX_BYTES = 2 * 1024**3
WINDOW_CACHE_MAX_ENTRIES = 128
_WINDOW_CACHE_FORMAT = "astrid.element-window-cache.v1"
_CACHE_KEY = re.compile(r"[0-9a-f]{64}")
_CACHE_WRITING = re.compile(r"\.writing-[0-9a-f]{32}")


@dataclass(frozen=True)
class ElementWindow:
    """Contiguous element clips on one visual track, in timeline frames ``[start, end)``."""

    track: str
    start: int
    end: int
    clips: tuple[Mapping[str, Any], ...]
    adapter: str = REMOTION_ADAPTER


def element_windows(
    timeline_data: Mapping[str, Any],
    adapter_of: Callable[[Mapping[str, Any]], str] | None = None,
) -> list[ElementWindow]:
    """Group element clips per visual track and adapter into touching or overlapping runs.

    Windows are returned in track order, then time.  Element clips separated
    by a gap (or by a media clip) get separate windows; adjacent ones share
    one render.  ``adapter_of`` names the renderer of a clip's element
    (default: every clip is a Remotion element); clips of different adapters
    never share a window.
    """

    fps = _canvas(timeline_data)[2]
    tracks = [track for track in timeline_data.get("tracks", []) if isinstance(track, Mapping)]
    windows: list[ElementWindow] = []
    for track in tracks:
        spans = sorted(
            (
                (clip_start_frame(clip, fps), clip_end_frame(clip, fps), index, clip)
                for index, clip in enumerate(timeline_data.get("clips", []))
                if isinstance(clip, Mapping)
                and clip.get("track") == track.get("id")
                and is_element_clip(clip, track)
            ),
            key=lambda item: (item[0], item[2]),
        )
        by_adapter: dict[str, list[Any]] = {}
        active: list[tuple[int, str, Mapping[str, Any]]] = []
        for span in spans:
            adapter = adapter_of(span[3]) if adapter_of else REMOTION_ADAPTER
            active = [item for item in active if item[0] > span[0]]
            for _, other_adapter, other_clip in active:
                if other_adapter != adapter:
                    raise ValueError(
                        f"Visual overlap on track {track.get('id')!r}: clip {other_clip.get('id')!r} "
                        f"({other_adapter}) and {span[3].get('id')!r} ({adapter}) use different renderers; "
                        "move one clip to another track"
                    )
            active.append((span[1], adapter, span[3]))
            by_adapter.setdefault(adapter, []).append(span)
        track_windows: list[ElementWindow] = []
        for adapter, adapter_spans in by_adapter.items():
            current: list[Any] = []
            for span in adapter_spans:
                if current and span[0] > max(item[1] for item in current):
                    track_windows.append(_window(str(track.get("id")), current, adapter))
                    current = []
                current.append(span)
            if current:
                track_windows.append(_window(str(track.get("id")), current, adapter))
        windows.extend(sorted(track_windows, key=lambda window: (window.start, window.end)))
    return windows


def _window(track: str, spans: list[Any], adapter: str = REMOTION_ADAPTER) -> ElementWindow:
    ordered = sorted(spans, key=lambda item: item[2])
    return ElementWindow(
        track=track,
        start=min(item[0] for item in spans),
        end=max(item[1] for item in spans),
        clips=tuple(item[3] for item in ordered),
        adapter=adapter,
    )


def window_timeline(timeline_data: Mapping[str, Any], window: ElementWindow) -> dict[str, Any]:
    """The transparent sub-timeline Remotion renders for one window."""

    fps = _canvas(timeline_data)[2]
    shift = window.start / fps
    sub = {
        key: copy.deepcopy(value)
        for key, value in timeline_data.items()
        if key not in {"tracks", "clips"}
    }
    sub["tracks"] = [
        copy.deepcopy(track)
        for track in timeline_data.get("tracks", [])
        if isinstance(track, Mapping) and track.get("id") == window.track
    ]
    clips = []
    for clip in window.clips:
        shifted = copy.deepcopy(dict(clip))
        shifted["at"] = round(float(clip.get("at", 0) or 0) - shift, 9)
        clips.append(shifted)
    sub["clips"] = clips
    metadata = dict(sub.get("metadata") or {}) if isinstance(sub.get("metadata"), Mapping) else {}
    # The render service's layer stamp: Remotion leaves the background out
    # and encodes ProRes 4444 with an alpha plane.
    metadata["astrid_layer"] = {"z": 1, "alpha": True}
    sub["metadata"] = metadata
    return sub


def window_cache_key(
    sub_timeline: Mapping[str, Any],
    *,
    asset_digests: Mapping[str, str],
    element_digests: Mapping[str, str],
    theme_digest: str | None,
    renderer_digest: str,
    quality: str = "full",
) -> str:
    """Content key for one intermediate; preview cannot alias full quality."""

    identity = {
        "version": ELEMENT_PASS_VERSION,
        "timeline": sub_timeline,
        "assets": dict(sorted(asset_digests.items())),
        "elements": dict(sorted(element_digests.items())),
        "theme": theme_digest,
        "renderer": renderer_digest,
    }
    if quality not in ("full", "preview"):
        raise ValueError("Unknown element window quality")
    if quality != "full":
        identity["quality"] = quality
    payload = json.dumps(identity, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def cache_root() -> Path:
    """Derived windows share the installation's existing Runtime data root."""

    from astrid.sdk.storage_root import resolve_runtime_data_root

    return resolve_runtime_data_root() / "cache" / "element-windows"


class _WindowCache:
    """Atomic, bounded derived entries; consumers own independent workspace bytes.

    The cache lock covers lookup/copy/publication/eviction, never rendering.
    Fixed lock stripes serialize producers of the same key without an unbounded
    collection of lock files. A process exit releases both kinds of OS lock.
    No registry ever points into this cache: eviction cannot remove a live
    consumer's last good copy, including between resolution and FFmpeg startup.
    External hardlink references are exempt from the caps until released.
    """

    def __init__(self) -> None:
        self.root = cache_root()
        for path in (self.root, *self.root.parents, self.root / ".locks"):
            if path.is_symlink():
                raise ValueError(f"element window cache contains a symlink: {path}")
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / ".locks").mkdir(exist_ok=True)

    def lock(self, key: str | None = None) -> FileLock:
        # A fixed 64-file producer-lock pool, plus one metadata lock. Never
        # remove lock files: waiters must continue to lock the same inode.
        name = "cache" if key is None else str(int(key[:2], 16) % 64)
        path = self.root / ".locks" / f"{name}.lock"
        if path.is_symlink():
            raise ValueError(f"element window cache lock is a symlink: {path}")
        return FileLock(path)

    @staticmethod
    def _remove_entry(path: Path) -> bool:
        """Remove only this cache's two regular files, never follow links."""
        if path.is_symlink() or not path.is_dir():
            return False
        children = list(path.iterdir())
        if any(child.name not in {"window.mov", "entry.json"}
               or not stat.S_ISREG(child.lstat().st_mode) for child in children):
            return False
        # An external hardlink is an outstanding reference. Private consumer
        # copies do not need this exemption, but never reclaim a linked entry.
        if any(child.stat().st_nlink > 1 for child in children):
            return False
        for child in children:
            child.unlink()
        path.rmdir()
        return True

    def _recover_writes(self) -> None:
        # Called only under the metadata lock. A living writer holds that
        # lock for its entire staging/publication, so these are abandoned.
        for path in self.root.iterdir():
            if _CACHE_WRITING.fullmatch(path.name):
                self._remove_entry(path)

    def _entry(self, key: str) -> tuple[Path, dict[str, Any]] | None:
        path = self.root / key
        video, manifest = path / "window.mov", path / "entry.json"
        try:
            if (path.is_symlink() or not path.is_dir()
                    or not stat.S_ISREG(video.lstat().st_mode)
                    or not stat.S_ISREG(manifest.lstat().st_mode)):
                return None
            data = json.loads(manifest.read_text(encoding="utf-8"))
            if (not isinstance(data, dict) or data.get("format") != _WINDOW_CACHE_FORMAT
                    or data.get("key") != key
                    or type(data.get("bytes")) is not int or data["bytes"] <= 0
                    or data["bytes"] != video.stat().st_size
                    or not isinstance(data.get("sha256"), str)
                    or not _CACHE_KEY.fullmatch(data["sha256"])):
                return None
        except (OSError, ValueError, UnicodeError):
            return None
        return video, data

    def _prune(self) -> None:
        """Bound retained owned entry files (logical bytes, including manifests).

        The publication preflight checks video size alone; this is the actual
        retention limit. Under the metadata lock, reap incomplete final-key
        directories using the same ownership/refusal rules as staging cleanup.
        Referenced entries still count but cannot be evicted until released.
        Unfamiliar or symlinked directories, refused staging debris, directory
        overhead and the fixed lock pool are outside this bound: it is not a
        cap on the entire cache root's filesystem usage.
        """
        entries = []
        for path in self.root.iterdir():
            if not _CACHE_KEY.fullmatch(path.name):
                continue
            try:
                directory = path.lstat()
                if not stat.S_ISDIR(directory.st_mode):
                    continue
                children = [(child.name, child.lstat()) for child in path.iterdir()]
                if any(name not in {"window.mov", "entry.json"}
                       or not stat.S_ISREG(info.st_mode) for name, info in children):
                    continue
                if self._entry(path.name) is None and self._remove_entry(path):
                    continue
                size = sum(info.st_size for _, info in children)
                entries.append((directory.st_mtime_ns, path.name, size))
            except FileNotFoundError:
                # A derived file may have been removed outside the cache.
                continue
        total, count = sum(row[2] for row in entries), len(entries)
        for _, key, size in sorted(entries):
            if total <= WINDOW_CACHE_MAX_BYTES and count <= WINDOW_CACHE_MAX_ENTRIES:
                break
            if self._remove_entry(self.root / key):
                total -= size
                count -= 1

    def read(self, key: str, destination: Path) -> bool:
        """Verify and copy while eviction is excluded; return only complete bytes."""
        with self.lock():
            self._recover_writes()
            entry = self._entry(key)
            if entry is None:
                self._prune()
                return False
            video, metadata = entry
            destination.parent.mkdir(parents=True, exist_ok=True)
            temporary = destination.with_name(f".{uuid.uuid4().hex}.tmp.mov")
            try:
                try:
                    shutil.copyfile(video, temporary)
                except FileNotFoundError:
                    # Bytes removed outside the cache between stat and read.
                    return False
                if (temporary.stat().st_size != metadata["bytes"]
                        or _file_digest(temporary) != metadata["sha256"]):
                    return False
                os.replace(temporary, destination)
                try:
                    os.utime(video.parent, None)  # Durable LRU across restarts.
                except FileNotFoundError:
                    pass  # The verified private copy survives missing cache bytes.
                self._prune()
                return True
            finally:
                temporary.unlink(missing_ok=True)

    def publish(self, key: str, produced: Path) -> None:
        """Publish an immutable pair by directory rename; keep the producer's copy."""
        size = produced.stat().st_size
        if size <= 0:
            raise ValueError("element window renderer produced an empty file")
        with self.lock():
            self._recover_writes()
            self._prune()
            if size > WINDOW_CACHE_MAX_BYTES or WINDOW_CACHE_MAX_ENTRIES <= 0:
                return
            final = self.root / key
            if final.exists() or final.is_symlink():
                # Missing/partial/corrupt bytes regenerate. An unfamiliar or
                # referenced entry stays untouched; the private render works.
                if not self._remove_entry(final):
                    return
            staging = self.root / f".writing-{uuid.uuid4().hex}"
            staging.mkdir()
            try:
                video = staging / "window.mov"
                shutil.copyfile(produced, video)
                metadata = {"format": _WINDOW_CACHE_FORMAT, "key": key,
                            "bytes": video.stat().st_size, "sha256": _file_digest(video)}
                (staging / "entry.json").write_text(json.dumps(metadata), encoding="utf-8")
                os.replace(staging, final)
            finally:
                if staging.exists():
                    self._remove_entry(staging)
            self._prune()


def _file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _tree_digest(root: Path, *, suffixes: frozenset[str] | None = None) -> str:
    digest = hashlib.sha256()
    for directory, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(name for name in dirnames if name not in _SKIPPED_DIRS)
        for name in sorted(filenames):
            path = Path(directory) / name
            if suffixes is not None and path.suffix.lower() not in suffixes:
                continue
            digest.update(str(path.relative_to(root)).encode("utf-8") + b"\0")
            digest.update(_file_digest(path).encode("ascii"))
    return digest.hexdigest()


def element_source_digest(element_root: Path) -> str:
    """Digest of an element's directory plus its pack's shared source code."""

    element_root = Path(element_root).resolve()
    pack_root = next(
        (parent for parent in (element_root, *element_root.parents) if (parent / "pack.yaml").is_file()),
        None,
    )
    parts = [_tree_digest(element_root)]
    if pack_root is not None:
        parts.append(_tree_digest(pack_root, suffixes=_PACK_SOURCE_SUFFIXES))
    return hashlib.sha256("\0".join(parts).encode("ascii")).hexdigest()


def referenced_asset_digests(
    clips: Sequence[Mapping[str, Any]],
    assets: Mapping[str, Any],
    *,
    assets_path: Path,
) -> dict[str, str]:
    """Digests of registry assets an element clip names (``asset`` or a param value)."""

    from astrid.core.rendering.assets import managed_asset_digest

    table = assets.get("assets") if isinstance(assets.get("assets"), Mapping) else {}
    names: set[str] = set()

    def collect(value: Any) -> None:
        if isinstance(value, str) and value in table:
            names.add(value)
        elif isinstance(value, Mapping):
            for item in value.values():
                collect(item)
        elif isinstance(value, list):
            for item in value:
                collect(item)

    for clip in clips:
        collect(clip.get("asset"))
        collect(clip.get("params"))
    digests: dict[str, str] = {}
    for name in sorted(names):
        entry = table[name]
        managed = managed_asset_digest(entry) if isinstance(entry, Mapping) else None
        if managed:
            digests[name] = str(managed)
            continue
        file_value = entry.get("file") if isinstance(entry, Mapping) else None
        path = Path(str(file_value)).expanduser() if file_value else None
        if path is not None and not path.is_absolute():
            path = assets_path.parent / path
        digests[name] = (
            _file_digest(path) if path is not None and path.is_file()
            else json.dumps(entry, sort_keys=True, default=str)
        )
    return digests


def renderer_digest(project_dir: Path, composition_id: str) -> str:
    """Remotion project inputs that shape every element frame."""

    from astrid.packs.rendering.rendering.renderers.remotion.run import BACKEND_VERSION

    project_dir = Path(project_dir)
    parts = [ELEMENT_PASS_VERSION, BACKEND_VERSION, composition_id]
    lock = project_dir / "package-lock.json"
    parts.append(_file_digest(lock) if lock.is_file() else "no-lock")
    source = project_dir / "src"
    if source.is_dir():
        # Generated registries follow the element inventory; elements are
        # keyed by their own sources instead.
        digest = hashlib.sha256()
        for path in sorted(source.rglob("*")):
            if path.is_file() and ".generated." not in path.name and path.suffix in _PACK_SOURCE_SUFFIXES:
                digest.update(str(path.relative_to(source)).encode() + b"\0" + _file_digest(path).encode())
        parts.append(digest.hexdigest())
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def remotion_config(ffmpeg_config: Mapping[str, Any]) -> dict[str, Any]:
    """The Remotion settings the element pass runs with (host-supplied)."""

    raw = ffmpeg_config.get("remotion")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise TypeError("rendering.ffmpeg remotion configuration must be an object")
    unknown = sorted(set(raw) - set(_REMOTION_CONFIG_KEYS))
    if unknown:
        raise ValueError(f"rendering.ffmpeg remotion configuration has unknown keys: {', '.join(unknown)}")
    return {key: raw[key] for key in _REMOTION_CONFIG_KEYS if raw.get(key) is not None}


class _ElementLookup:
    """Resolve element clips to their definitions through the render registry (loaded once)."""

    def __init__(self, theme_path: Path | None, *, registry: Any | None = None) -> None:
        self._theme_path = theme_path
        self._effects: Mapping[str, Any] | None = None
        self._aliases: Mapping[str, str] = {}
        # A registry with the timeline's pinned project element snapshots staged in.
        self._registry: Any = registry
        self.renderers = ClipRendererRegistry()
        self._worlds: tuple[WorldsOwner | None] | None = None

    def world_owner(self, clip: Mapping[str, Any]) -> WorldsOwner:
        """The admitted, enabled pack that captures worlds; resolved once per lookup.

        A plain 2D film never reads pack inventory. A missing owner refuses with
        restore guidance.
        """
        if self._worlds is None:
            self._worlds = (worlds_owner(),)
        owner = require_worlds([clip], owner=self._worlds[0])
        assert owner is not None
        return owner

    def world_claim(self, clip: Mapping[str, Any]) -> ClipRendererClaim:
        """The live-scene capture claim, bound only while its declaring pack is admitted and enabled."""
        owner = self.world_owner(clip)
        try:
            return self.renderers.resolve(owner.runner)
        except RendererRegistryError:
            claim = ClipRendererClaim(owner.runner, owner.runner)
            self.renderers.claim(claim)
            return claim

    def find(self, clip: Mapping[str, Any]) -> tuple[Any, str]:
        """``(element definition, label)``; raises ``ValueError`` for an unregistered element."""

        from astrid.packs.rendering.rendering.renderers.remotion import run as remotion_backend

        if self._effects is None:
            self._effects, self._aliases = remotion_backend._effect_registry_for_assets(self._theme_path)
        clip_type = str(clip.get("clipType"))
        ref = clip.get("elementRef")
        if isinstance(ref, Mapping) and ref.get("packId"):
            if self._registry is None:
                self._registry = remotion_backend._load_render_element_registry()
            element = self._registry.get(str(ref.get("kind")), str(ref.get("id")),
                                         pack_id=str(ref.get("packId")), revision=ref.get("revision"))
            return element, json.dumps(dict(ref), sort_keys=True, default=str)
        element_id = clip_type if clip_type in self._effects else self._aliases.get(clip_type)
        if element_id is None:
            raise ValueError(f"Clip {clip.get('id')!r} uses unregistered element {clip_type!r}")
        return self._effects[element_id], clip_type


def renderer_for(clip: Mapping[str, Any], *, theme_path: Path | None = None,
                 lookup: _ElementLookup | None = None) -> ClipRendererClaim:
    """One renderer claim for an element clip, including its qualified owner."""
    lookup = lookup or _ElementLookup(theme_path)
    if clip.get("clipType") == LIVE_SCENE_CLIP_TYPE:
        return lookup.world_claim(clip)
    try:
        element, _label = lookup.find(clip)
    except Exception:  # noqa: BLE001
        # The existing Remotion support path diagnoses unresolved legacy types
        # and clip_resolution_problem diagnoses unresolved pinned references.
        return lookup.renderers.resolve(REMOTION_ADAPTER)
    return lookup.renderers.renderer_for(clip, element)


def clip_adapter(clip: Mapping[str, Any], *, theme_path: Path | None = None,
                 lookup: _ElementLookup | None = None) -> str:
    """Resolve the runtime id, refusing a clip whose definition cannot be read."""
    lookup = lookup or _ElementLookup(theme_path)
    problem = clip_resolution_problem(clip, lookup=lookup)
    if problem:
        raise ValueError(problem)
    return renderer_for(clip, lookup=lookup).id


def clip_resolution_problem(clip: Mapping[str, Any], *, lookup: _ElementLookup) -> str | None:
    """Why an element clip cannot be resolved; a native world clip needs its capture owner, not a definition."""
    if clip.get("clipType") == LIVE_SCENE_CLIP_TYPE:
        try:
            lookup.world_claim(clip)
        except WorldsUnavailable:
            return missing_worlds_reason(clip)
        return None
    ref = clip.get("elementRef")
    try:
        lookup.find(clip)
    except Exception as exc:  # noqa: BLE001 - report the actual registry failure
        if isinstance(ref, Mapping) and ref.get("packId"):
            return (f"element {ref.get('id')!r} of pack {ref.get('packId')!r} at revision "
                    f"{ref.get('revision')!r} is not in the render registry ({type(exc).__name__}: {exc}); "
                    f"the registry holds {_registry_candidates(lookup, str(ref.get('id')))}")
        return (f"element {clip.get('clipType')!r} could not be resolved in the render registry "
                f"({type(exc).__name__}: {exc})")
    return None


def _registry_candidates(lookup: _ElementLookup, element_id: str) -> str:
    """The registry's entries for one element id: the pack and revision each would answer to."""

    registry = lookup._registry
    if registry is None:
        return "no registry"
    try:
        from astrid.core.element.catalog import _element_revision

        rows = [
            f"{item.metadata.get('pack_id') or item.source} @ "
            f"{item.metadata.get('render_revision') or _element_revision(item)} ({item.root})"
            for item in registry.list(include_shadowed=True) if item.id == element_id
        ]
    except Exception as exc:  # noqa: BLE001
        return f"an unreadable listing ({type(exc).__name__}: {exc})"
    return "; ".join(rows) if rows else f"no element named {element_id!r}"


def _element_digests(
    clips: Sequence[Mapping[str, Any]],
    *,
    theme_path: Path | None,
    registry: Any | None = None,
) -> dict[str, str]:
    """Source digest of each element the clips use.

    ``registry`` is the render registry with the timeline's pinned project
    element snapshots staged into it; without it only installed packs resolve.
    """
    lookup = _ElementLookup(theme_path, registry=registry)
    digests: dict[str, str] = {}
    for clip in clips:
        if clip.get("clipType") == LIVE_SCENE_CLIP_TYPE:
            # The owner check precedes the verified package: a missing world is
            # refused before any digest, cache lookup or capture.
            lookup.world_claim(clip)
            from astrid.packs.rendering.rendering.renderers.threejs import element as threejs

            digests[f"{LIVE_SCENE_CLIP_TYPE}:{clip.get('id')}"] = threejs.source_digest(clip)
            continue
        element, label = lookup.find(clip)
        if label not in digests:
            from astrid.packs.rendering.rendering.renderers import clip_runner

            # The bound runner states whether the element runs admitted pack code.
            runner = clip_runner.bind(lookup.renderers.renderer_for(clip, element))
            if clip_runner.CAPTURE_RUNTIME in runner.requirements:
                digests[label] = element_source_digest(Path(element.root))
            else:
                from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

                digests[label] = python_adapter.python_source_digest(element)
    return digests


def _render_with_remotion(
    request: RenderRequest,
    sub_timeline: Mapping[str, Any],
    *,
    workspace: Path,
    config: Mapping[str, Any],
) -> Path:
    """Render one window with the existing Remotion backend; return its ProRes 4444 file."""

    from astrid.packs.rendering.rendering.renderers.remotion import run as remotion_backend

    workspace.mkdir(parents=True, exist_ok=True)
    timeline_path = workspace / "timeline.json"
    timeline_path.write_text(json.dumps(sub_timeline, sort_keys=True), encoding="utf-8")
    sub_request = RenderRequest(
        schema_version=SCHEMA_VERSION,
        timeline_path=str(timeline_path),
        output_name="element-window.mov",
        assets_registry_path=request.assets_registry_path,
        backend_config={remotion_backend.BACKEND_ID: dict(config)},
        materialized_root=request.materialized_root,
        materialized_objects=dict(request.materialized_objects),
    )
    result = remotion_backend._protocol_render(sub_request, workspace=workspace)
    return (workspace / result.video.path).resolve()


def _render_with_python(request: RenderRequest, sub_timeline: Mapping[str, Any], **kwargs: Any) -> Path:
    """Render one window of Python-adapter element clips; return its ProRes 4444 file."""

    from astrid.packs.rendering.rendering.renderers.ffmpeg import python_adapter

    return python_adapter.render_window(request, sub_timeline, **kwargs)


RenderWindow = Callable[..., Path]


def window_identity(
    sub_timeline: Mapping[str, Any],
    *,
    asset_digests: Mapping[str, str],
    element_digests: Mapping[str, str],
    theme_digest: str | None,
    renderer_digest: str,
    adapter: str = REMOTION_ADAPTER,
    prepared: Any | None = None,
    quality: str = "full",
) -> str:
    """The content key of one window intermediate, including its render quality.

    ``renderer_digest`` is the adapter's own identity; an admitted capture
    (``prepared``) folds that capture's exact sources, versions and environment
    in, so a reuse always looked at the bytes that will render.  ``quality`` is
    explicit: a preview window never aliases a full-quality one.
    """

    if prepared is not None:
        renderer_digest = hashlib.sha256(json.dumps(
            [adapter, renderer_digest, prepared.identity], sort_keys=True,
        ).encode()).hexdigest()
    return window_cache_key(
        sub_timeline,
        asset_digests=asset_digests,
        element_digests=element_digests,
        theme_digest=theme_digest,
        renderer_digest=renderer_digest,
        quality=quality,
    )


def cached_window(
    cache: _WindowCache,
    key: str,
    *,
    window_dir: Path,
    produce: Callable[[Path], Path],
    verify: Callable[[], None] | None = None,
) -> tuple[Path, bool]:
    """Return ``(intermediate, hit)`` for one window, publishing a miss atomically.

    The consumer always receives its own verified private copy beneath
    ``window_dir``.  ``verify`` re-checks the admitted renderer bytes after
    waiting behind another producer of the same key; the lock never covers the
    render itself, so a slow window cannot block an unrelated one.
    """

    consumer = window_dir / "element-window.mov"
    with cache.lock(key):
        if verify is not None:
            verify()
        if cache.read(key, consumer):
            return consumer, True
        produced = Path(produce(window_dir))
        cache.publish(key, produced)
        return produced, False


def resolve_element_clips(
    request: RenderRequest,
    *,
    workspace: Path,
    timeline_data: Mapping[str, Any],
    assets: Mapping[str, Any],
    config: Mapping[str, Any],
    render_window: RenderWindow | None = None,
    quality: str = "full",
) -> tuple[RenderRequest, list[dict[str, Any]]]:
    """Run the element pass and return the media-only request FFmpeg composes.

    Every window goes through the internal runner its resolved claim binds: the
    runner answers capability and requirement queries without launching, and its
    prepared window supplies the cache identity, verification, rendering and
    cleanup.  ``render_window`` overrides the bound runner's own window renderer.

    The returned request names a resolved timeline and registry written in
    ``workspace``.  It carries no materialization handoff: the original
    registry was verified by support, and the added intermediates are this
    backend's own outputs.  ``quality`` names the copy this pass serves and is
    part of every window identity, so a preview window is never reused as a
    full-quality one.
    """

    from astrid.packs.rendering.rendering.renderers import clip_runner

    if any(str(clip.get("id", "")).startswith(INTERMEDIATE_PREFIX)
           for clip in timeline_data.get("clips", []) if isinstance(clip, Mapping)):
        raise ValueError(f"clip ids starting {INTERMEDIATE_PREFIX!r} are reserved for element intermediates")
    width, height, fps = _canvas(timeline_data)
    assets_path = Path(str(request.assets_registry_path))
    theme_value = config.get("theme_path")
    theme_path = Path(str(theme_value)) if theme_value else None
    theme_digest = _file_digest(theme_path) if theme_path is not None and theme_path.is_file() else None
    project_dir = Path(str(config.get("project_dir") or os.environ.get("ASTRID_REMOTION_PROJECT_DIR") or ""))
    composition_id = str(config.get("composition_id") or "TimelineComposition")
    # Project-pack elements are pinned snapshots carried by the timeline; stage
    # them first, exactly as the Remotion window render stages them, so the
    # adapter grouping and the digests resolve them.
    registry = None
    from astrid.core.rendering.project_elements import selections, stage_project_elements
    if selections(timeline_data):
        from astrid.packs.rendering.rendering.renderers.remotion import run as remotion_backend

        staging = workspace / "element-pass" / "project-elements"
        staging.parent.mkdir(parents=True, exist_ok=True)
        registry, _ = stage_project_elements(
            timeline_data, staging, registry=remotion_backend._load_render_element_registry(),
        )
    lookup = _ElementLookup(theme_path, registry=registry)
    windows = element_windows(timeline_data, lambda clip: clip_adapter(clip, lookup=lookup))
    # One digest per runner family per run: a family's own sources are read only
    # when a window of that family exists.
    digests: dict[str, str] = {}

    cache = _WindowCache()
    pass_dir = workspace / "element-pass"
    pass_dir.mkdir(parents=True, exist_ok=True)
    resolved_assets = copy.deepcopy(dict(assets))
    table = resolved_assets.setdefault("assets", {})
    # The resolved registry is written elsewhere; keep relative files anchored.
    for entry in table.values():
        file_value = entry.get("file") if isinstance(entry, dict) else None
        if isinstance(file_value, str) and file_value and not Path(file_value).expanduser().is_absolute():
            entry["file"] = str((assets_path.parent / file_value).resolve())
    replacements: dict[int, dict[str, Any]] = {}
    replaced: set[int] = set()
    records: list[dict[str, Any]] = []
    for index, window in enumerate(windows):
        sub = window_timeline(timeline_data, window)
        claim = lookup.renderers.resolve(window.adapter)
        runner = clip_runner.bind(claim)
        # The caller already owns this workspace through final assembly, and the
        # shared derived cache — not this pass — owns reuse.  One private
        # consumer directory per call preserves an earlier successful window
        # while a later request in the same workspace is being rendered.
        window_dir = Path(tempfile.mkdtemp(prefix=f"window-{index}-", dir=pass_dir))
        bound = clip_runner.ClipWindow(
            request=request,
            sub_timeline=sub,
            workspace=window_dir,
            config=config,
            claim=claim,
            window=window,
            lookup=lookup,
            assets=resolved_assets,
            assets_dir=assets_path.parent,
            project_dir=project_dir,
            composition_id=composition_id,
            digests=digests,
            render_window=render_window,
        )
        with runner.prepare(bound) as prepared:
            key = window_cache_key(
                sub,
                asset_digests=referenced_asset_digests(window.clips, assets, assets_path=assets_path),
                element_digests=_element_digests(window.clips, theme_path=theme_path, registry=registry),
                theme_digest=theme_digest,
                renderer_digest=prepared.cache_identity,
                quality=quality,
            )

            def produce(directory: Path) -> Path:
                return prepared.render(directory)

            consumer, hit = cached_window(
                cache, key, window_dir=window_dir, produce=produce, verify=prepared.verify,
            )
        name = f"{INTERMEDIATE_PREFIX}{index}"
        if name in table:
            raise ValueError(f"asset id {name!r} is reserved for element intermediates")
        seconds = (window.end - window.start) / fps
        table[name] = {
            "file": str(consumer),
            "type": "video/quicktime",
            "duration": seconds,
            "fps": fps,
            "resolution": f"{width}x{height}",
        }
        replacements[id(window.clips[0])] = {
            "id": name,
            "track": window.track,
            "clipType": "media",
            "asset": name,
            "at": window.start / fps,
            "from": 0,
            "to": seconds,
            "volume": 0,
            # The runner that drew this window: the compositor needs it to
            # choose the canvas the window's alpha is blended onto.
            "windowRenderer": window.adapter,
        }
        replaced.update(id(clip) for clip in window.clips)
        records.append({
            "track": window.track,
            "start_frame": window.start,
            "end_frame": window.end,
            "clip_ids": [str(clip.get("id")) for clip in window.clips],
            "cache_key": key,
            "cache_hit": hit,
        })

    resolved = dict(timeline_data)
    clips: list[Any] = []
    for clip in timeline_data.get("clips", []):
        if id(clip) in replacements:
            clips.append(replacements[id(clip)])
        if id(clip) not in replaced:
            clips.append(clip)
    resolved["clips"] = clips
    timeline_path = pass_dir / "timeline.json"
    resolved_assets_path = pass_dir / "assets.json"
    timeline_path.write_text(json.dumps(resolved, sort_keys=True), encoding="utf-8")
    resolved_assets_path.write_text(json.dumps(resolved_assets, sort_keys=True), encoding="utf-8")
    return (
        replace(
            request,
            timeline_path=str(timeline_path),
            assets_registry_path=str(resolved_assets_path),
            materialized_root=None,
            materialized_objects={},
        ),
        records,
    )


__all__ = [
    "ElementWindow",
    "cache_root",
    "cached_window",
    "PYTHON_ADAPTER",
    "REMOTION_ADAPTER",
    "clip_adapter",
    "clip_resolution_problem",
    "element_source_digest",
    "element_windows",
    "referenced_asset_digests",
    "remotion_config",
    "renderer_digest",
    "resolve_element_clips",
    "renderer_for",
    "window_cache_key",
    "window_identity",
    "window_timeline",
]
