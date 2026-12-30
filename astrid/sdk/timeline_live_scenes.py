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
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from astrid.sdk.timeline.units import LIVE_SCENE

PACKAGE_MEDIA_TYPE = "application/json"
PACKAGE_FILENAME = "scene.package.json"
ENTRY_MEDIA_TYPE = "text/html"

_OBJECT_ID = re.compile(r"sha256:([0-9a-f]{64})\Z")


@dataclass(frozen=True)
class LiveSceneObject:
    """One verified managed object: exact bytes under their SHA-256 identity."""

    digest: str  # bare lowercase hex
    data: bytes
    media_type: str
    filename: str


def _fail(path: str, message: str) -> ValueError:
    return ValueError(f"invalid embedded live scene at {path}: {message}")


def scene_objects(scene: object, path: str = "app.liveScene") -> tuple[LiveSceneObject, LiveSceneObject]:
    """Validate one inline scene envelope; return its package and HTML objects.

    Applies the renderer's package validation plus the extra identity rules the
    Runtime freeze enforces, so a scene accepted here is one the Runtime will
    admit once both objects are managed in the project.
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
    html_bytes = html.encode("utf-8")
    html_digest = hashlib.sha256(html_bytes).hexdigest()
    if entry["object_id"] != "sha256:" + html_digest or entry["digest"] != entry["object_id"]:
        raise _fail(path, "entry.object_id must equal entry.digest and the SHA-256 of the HTML")
    if entry["media_type"] != ENTRY_MEDIA_TYPE:
        raise _fail(path, f"entry.media_type must be {ENTRY_MEDIA_TYPE!r}")
    if entry["size"] < 1:
        raise _fail(path, "entry.size must be positive")
    return (
        LiveSceneObject(package_match.group(1), package_body.encode("utf-8"), PACKAGE_MEDIA_TYPE, PACKAGE_FILENAME),
        LiveSceneObject(html_digest, html_bytes, ENTRY_MEDIA_TYPE, entry.get("filename") or body["manifest"]["entry"]),
    )


def live_scene_objects(timeline: object) -> dict[str, LiveSceneObject]:
    """Every managed object the live-scene clips anywhere in ``timeline`` need, keyed by bare digest.

    Raises ``ValueError`` for a live-scene clip whose inline envelope is missing,
    malformed or tampered; such a clip is never skipped. Clips repeating one
    scene share its two objects.
    """
    found: dict[str, LiveSceneObject] = {}

    def walk(value: Any, path: str) -> None:
        if isinstance(value, Mapping):
            if value.get("clipType") == LIVE_SCENE:
                app = value.get("app")
                scene = app.get("liveScene") if isinstance(app, Mapping) else None
                for item in scene_objects(scene, f"{path}.app.liveScene"):
                    found.setdefault(item.digest, item)
            for key, child in value.items():
                walk(child, f"{path}.{key}")
        elif isinstance(value, list):
            for index, child in enumerate(value):
                walk(child, f"{path}[{index}]")

    walk(timeline, "$")
    return found


__all__ = ["LiveSceneObject", "live_scene_objects", "scene_objects"]
