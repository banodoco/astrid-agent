"""The managed objects behind embedded ``haus.astrid.liveScene`` clips.

A live-scene clip carries its immutable package JSON (``packageBody``) and its
HTML entry (``html``) inline, but the Runtime renders only from two *managed
project objects* holding those exact bytes. Archives therefore have to carry
(or reconstruct) both objects, and import has to put them into the target
project before the restored head is published. This module is the one place
that derives those objects from a timeline bundle, under the same contract the
Runtime enforces when it freezes a render (``_freeze_prepared_scene_objects``).
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from astrid.sdk.timeline.units import LIVE_SCENE
from astrid.sdk.timeline_restructure import STRUCTURE_KEY

PACKAGE_MEDIA_TYPE = "application/json"
PACKAGE_FILENAME = "scene.package.json"
ENTRY_MEDIA_TYPE = "text/html"
# Runtime's ``_managed_render_object_bytes`` refuses any scene object above this size.
MAX_OBJECT_BYTES = 64 * 1024 * 1024

_OBJECT_ID = re.compile(r"sha256:([0-9a-f]{64})\Z")


@dataclass(frozen=True)
class LiveSceneObject:
    """One verified managed object: exact bytes under their SHA-256 identity."""

    digest: str  # bare lowercase hex
    data: bytes
    media_type: str
    filename: str
    role: str  # "package" or "entry"


def _fail(path: str, message: str) -> ValueError:
    return ValueError(f"invalid embedded live scene at {path}: {message}")


def scene_objects(scene: object, path: str = "app.liveScene") -> tuple[LiveSceneObject, LiveSceneObject]:
    """Validate one inline scene envelope; return its package and HTML objects.

    Applies the renderer's package validation plus the extra identity rules the
    Runtime freeze enforces (``_freeze_prepared_scene_objects``), on the package
    bytes exactly as stored and without rewriting them, so a scene accepted here
    is one the Runtime will admit once both objects are managed in the project.
    """
    from astrid.packs.rendering.shared.live_scenes.package import validate_package

    try:
        validate_package(scene)
    except ValueError as exc:
        raise _fail(path, str(exc)) from exc
    assert isinstance(scene, Mapping)  # validate_package rejects every other shape
    revision, source = scene["revision"], scene["source"]
    package_match = _OBJECT_ID.fullmatch(revision)
    if package_match is None or source.get("objectId") != revision:
        raise _fail(path, "source.objectId must be the package's sha256 revision")
    package_body, html = scene["packageBody"], scene["html"]
    body = json.loads(package_body)
    entry = body["entry"]
    package_bytes = package_body.encode("utf-8")
    html_bytes = html.encode("utf-8")
    html_digest = hashlib.sha256(html_bytes).hexdigest()
    if entry["object_id"] != "sha256:" + html_digest or entry["digest"] != entry["object_id"]:
        raise _fail(path, "entry.object_id must equal entry.digest and the SHA-256 of the HTML")
    if entry["media_type"] != ENTRY_MEDIA_TYPE:
        raise _fail(path, f"entry.media_type must be {ENTRY_MEDIA_TYPE!r}")
    if entry["size"] < 1:
        raise _fail(path, "entry.size must be positive")
    for label, data in (("packageBody", package_bytes), ("html", html_bytes)):
        if len(data) > MAX_OBJECT_BYTES:
            raise _fail(path, f"{label} exceeds the {MAX_OBJECT_BYTES}-byte managed object limit")
    return (
        LiveSceneObject(package_match.group(1), package_bytes, PACKAGE_MEDIA_TYPE, PACKAGE_FILENAME, "package"),
        LiveSceneObject(html_digest, html_bytes, ENTRY_MEDIA_TYPE,
                        entry.get("filename") or body["manifest"]["entry"], "entry"),
    )


def _agreed(clips: object, configured: object, path: str) -> list[Any]:
    """The canonical clip list of a parent composition, as the Runtime's ``agreed_clips`` reads it."""
    clips = clips if isinstance(clips, list) else []
    configured = configured if isinstance(configured, list) else []
    if clips and configured and clips != configured:
        raise ValueError(f"{path}: clips and config.clips disagree")
    return clips or configured


def _parent_clips(composition: object, path: str) -> list[Any]:
    """The parent reads ``clips`` and ``config.clips``, which must agree when both are present."""
    if not isinstance(composition, Mapping):
        return []
    config = composition.get("config")
    return _agreed(composition.get("clips"), config.get("clips") if isinstance(config, Mapping) else None, path)


def child_authority(body: Mapping[str, Any]) -> str:
    """The key holding a child's clips: ``clips``, or ``local_clips`` only when ``clips`` is absent.

    Runtime reads ``body.get("clips", body.get("local_clips", []))`` and never
    a child's ``config.clips``.
    """
    return "clips" if "clips" in body else "local_clips"


def _child_clips(body: object) -> list[Any]:
    if not isinstance(body, Mapping):
        return []
    clips = body.get(child_authority(body))
    return clips if isinstance(clips, list) else []


def live_scene_clip_type(clip: Mapping[str, Any]) -> object:
    """Runtime's occurrence expansion: ``clipType``, else its ``clip_type`` spelling."""
    return clip["clipType"] if "clipType" in clip else clip.get("clip_type")


def _collect(sources: Iterable[tuple[str, list[Any]]]) -> dict[str, LiveSceneObject]:
    found: dict[str, LiveSceneObject] = {}
    for path, clips in sources:
        for index, clip in enumerate(clips):
            if not isinstance(clip, Mapping) or live_scene_clip_type(clip) != LIVE_SCENE:
                continue
            app = clip.get("app")
            scene = app.get("liveScene") if isinstance(app, Mapping) else None
            for item in scene_objects(scene, f"{path}[{index}].app.liveScene"):
                previous = found.setdefault(item.digest, item)
                if previous != item:
                    differing = [name for name in ("role", "media_type", "filename")
                                 if getattr(previous, name) != getattr(item, name)]
                    raise _fail(f"{path}[{index}].app.liveScene",
                                f"object sha256:{item.digest} is claimed with contradictory "
                                + "/".join(differing or ["bytes"]))
    return found


def live_scene_objects(timeline: object) -> dict[str, LiveSceneObject]:
    """Every managed object the *reachable* live-scene clips of ``timeline`` need, keyed by bare digest.

    Reachable means the authored parent clips (``clips``/``config.clips``) and
    the clips (``clips``, else ``local_clips``) of the internal timelines of the
    shots the parent actually places, with Runtime's ``clip_type`` spelling.
    Opaque extension data, stale ``base_*`` baselines and unplaced shots are never searched, so an object
    shaped like a scene there neither authorizes an upload nor refuses an import.

    Raises ``ValueError`` for a live-scene clip whose inline envelope is missing,
    malformed or tampered, or when one digest is claimed in two roles; such a
    clip is never skipped. Clips repeating one scene share its two objects.
    """
    root = timeline.get(STRUCTURE_KEY) or timeline if isinstance(timeline, Mapping) else None
    if not isinstance(root, Mapping):
        return {}
    raw_shots, raw_placements = root.get("shots"), root.get("placements")
    shots: Mapping[Any, Any] = raw_shots if isinstance(raw_shots, Mapping) else {}
    placements: list[Any] = raw_placements if isinstance(raw_placements, list) else []
    sources: list[tuple[str, list[Any]]] = [("parent.clips", _parent_clips(root.get("parent"), "parent"))]
    for shot_id in dict.fromkeys(str(row.get("shot_id")) for row in placements if isinstance(row, Mapping)):
        shot = shots.get(shot_id)
        internal = shot.get("internal_timeline") if isinstance(shot, Mapping) else None
        if isinstance(internal, Mapping):
            sources.append((f"shots[{shot_id}].internal_timeline.{child_authority(internal)}", _child_clips(internal)))
    return _collect(sources)


def publication_scene_objects(publication: object) -> dict[str, LiveSceneObject]:
    """The same set, read back from a compiled publication (parent composition and its child revisions)."""
    if not isinstance(publication, Mapping):
        return {}
    sources = [("publication.parent_composition.clips", _parent_clips(publication.get("parent_composition"), "publication.parent_composition"))]
    for revision in publication.get("internal_timeline_revisions") or []:
        if isinstance(revision, Mapping):
            label = f"publication.internal_timeline_revisions[{revision.get('revision_id')}].payload"
            payload = revision.get("payload")
            sources.append((f"{label}.{child_authority(payload) if isinstance(payload, Mapping) else 'clips'}", _child_clips(payload)))
    return _collect(sources)


__all__ = ["LiveSceneObject", "child_authority", "live_scene_clip_type", "live_scene_objects", "publication_scene_objects", "scene_objects"]
