"""Read a ref-only live scene: a reference plus declared hashes and authored parameters.

An inline scene carries the package body and the entry HTML inside the clip
row. A ref-only scene carries neither; it names two content-addressed project
objects and declares the authored parameters a reader needs without fetching
them:

    {"revision": "sha256:<package>",
     "source":   {"objectId": "sha256:<package>", "revision": "sha256:<package>"},
     "package":  {"object_id": "sha256:<package>", "digest": "sha256:<package>", "size": N},
     "entry":    {"object_id": "sha256:<html>", "digest": "sha256:<html>", "size": M,
                  "media_type": "text/html", "filename": "index.html"},
     "params":   {"duration": 10, "authoredFps": 30}}

``resolve_ref_scene`` turns that into the inline package the renderer already
executes, or refuses with a ``SceneRefusal``. It never returns an empty or
substitute scene: a missing object, a corrupt object and an object that belongs
to another project are each a distinct, explicit refusal.
"""
from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Mapping
from typing import Any

from .package import _SHA256_DIGEST, is_ref_scene, validate_package

LIVE_SCENE_CLIP_TYPE = "haus.astrid.liveScene"

_REF_KEYS = frozenset({"revision", "source", "package", "entry", "params"})
_PARAM_KEYS = frozenset({"duration", "authoredFps"})
_ENTRY_KEYS = frozenset({"object_id", "digest", "size", "media_type", "filename"})
_PACKAGE_KEYS = frozenset({"object_id", "digest", "size"})


class SceneRefusal(ValueError):
    """A ref-only scene was refused. ``reason`` is one of ``malformed``, ``missing``,
    ``foreign_project``, ``corrupt`` or ``mismatch``."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _object(value: object, label: str, keys: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or not set(value) <= keys or not {"object_id", "digest", "size"} <= set(value):
        raise SceneRefusal("malformed", f"invalid ref-only scene {label} reference")
    object_id, digest, size = value["object_id"], value["digest"], value["size"]
    if (
        not isinstance(digest, str)
        or not _SHA256_DIGEST.fullmatch(digest)
        or object_id != digest
        or isinstance(size, bool)
        or not isinstance(size, int)
        or size < 0
    ):
        raise SceneRefusal("malformed", f"invalid ref-only scene {label} reference")
    return value


def validate_ref_scene(scene: object) -> None:
    """Check the shape of a ref-only scene without reading any object."""
    if not isinstance(scene, Mapping) or set(scene) != _REF_KEYS:
        raise SceneRefusal("malformed", "ref-only scene has missing or unsupported fields")
    package = _object(scene["package"], "package", _PACKAGE_KEYS)
    entry = _object(scene["entry"], "entry", _ENTRY_KEYS)
    if entry.get("media_type") != "text/html":
        raise SceneRefusal("malformed", "invalid ref-only scene entry reference")
    filename = entry.get("filename")
    if filename is not None and (not isinstance(filename, str) or not filename):
        raise SceneRefusal("malformed", "invalid ref-only scene entry reference")
    source = scene["source"]
    if (
        scene["revision"] != package["digest"]
        or not isinstance(source, Mapping)
        or set(source) != {"objectId", "revision"}
        or source["objectId"] != package["object_id"]
        or source["revision"] != package["digest"]
    ):
        raise SceneRefusal("malformed", "ref-only scene revision does not match its package reference")
    params = scene["params"]
    if not isinstance(params, Mapping) or set(params) != _PARAM_KEYS:
        raise SceneRefusal("malformed", "ref-only scene params must declare duration and authoredFps")
    for key in _PARAM_KEYS:
        value = params[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
            raise SceneRefusal("malformed", f"invalid ref-only scene {key}")


def _read_object(client: Any, project: str, ref: Mapping[str, Any], label: str, cache: dict[str, bytes]) -> bytes:
    """The verified bytes of one project object, or an explicit refusal."""
    object_id = ref["object_id"]
    if object_id in cache:
        return cache[object_id]
    media = client.media
    shown = media.show(project, object_id)
    if not shown.ok:
        # The project does not list it. Tell an object that exists elsewhere
        # in the realm from one that does not exist at all.
        try:
            media.read_bytes(object_id)
        except Exception:  # noqa: BLE001 - any failure to read means there is no such object
            raise SceneRefusal(
                "missing", f"scene {label} object {object_id} does not exist; nothing was substituted"
            ) from None
        raise SceneRefusal(
            "foreign_project",
            f"scene {label} object {object_id} belongs to another project, not {project!r}; nothing was substituted",
        )
    row = shown.data
    listed = (row.get("digest") or row.get("object_id")) if isinstance(row, Mapping) else None
    if not isinstance(listed, str) or "sha256:" + listed.removeprefix("sha256:") != ref["digest"]:
        raise SceneRefusal("corrupt", f"scene {label} object {object_id} is listed with a different digest")
    try:
        data = media.read_bytes(object_id)
    except Exception as exc:  # noqa: BLE001 - listed in the project but unreadable
        raise SceneRefusal("missing", f"scene {label} object {object_id} is listed but unreadable: {exc}") from exc
    if not isinstance(data, bytes) or len(data) != ref["size"] or _digest(data) != ref["digest"]:
        raise SceneRefusal(
            "corrupt", f"scene {label} object {object_id} does not match its declared digest and size"
        )
    cache[object_id] = data
    return data


def resolve_ref_scene(scene: object, *, project: str, client: Any, cache: dict[str, bytes] | None = None) -> dict[str, Any]:
    """The inline package for a ref-only scene, read from ``project``'s own objects.

    ``cache`` lets several clips of one timeline share the objects they both name.
    """
    validate_ref_scene(scene)
    assert isinstance(scene, Mapping)
    cache = {} if cache is None else cache
    package_bytes = _read_object(client, project, scene["package"], "package", cache)
    html_bytes = _read_object(client, project, scene["entry"], "entry", cache)
    try:
        inline = {
            "revision": scene["revision"],
            "source": dict(scene["source"]),
            "packageBody": package_bytes.decode("utf-8"),
            "html": html_bytes.decode("utf-8"),
        }
        validate_package(inline)
        body = json.loads(inline["packageBody"])
    except (UnicodeDecodeError, ValueError) as exc:
        raise SceneRefusal("corrupt", f"scene objects are not a valid prepared scene package: {exc}") from exc
    declared = scene["entry"]
    stored = body["entry"]
    if (
        stored["object_id"] != declared["object_id"]
        or {key: body["manifest"][key] for key in _PARAM_KEYS} != dict(scene["params"])
    ):
        raise SceneRefusal("mismatch", "ref-only scene declarations do not match the package it references")
    return inline


def resolve_ref_scenes(config: Mapping[str, Any], *, project: str, client: Any) -> Mapping[str, Any]:
    """``config`` with every ref-only world clip replaced by its inline package.

    A timeline with no ref-only scene is returned as the same object, so legacy
    inline scenes pass through unchanged. A refusal names the clip and its path.
    """
    clips = config.get("clips")
    if not isinstance(clips, list):
        return config
    cache: dict[str, bytes] = {}
    resolved: list[Any] | None = None
    for index, clip in enumerate(clips):
        if not isinstance(clip, Mapping) or clip.get("clipType") != LIVE_SCENE_CLIP_TYPE:
            continue
        app = clip.get("app")
        scene = app.get("liveScene") if isinstance(app, Mapping) else None
        if not is_ref_scene(scene):
            continue
        try:
            inline = resolve_ref_scene(scene, project=project, client=client, cache=cache)
        except SceneRefusal as exc:
            raise SceneRefusal(
                exc.reason, f"clip {clip.get('id')!r} at $.clips[{index}].app.liveScene: {exc}"
            ) from exc
        if resolved is None:
            resolved = list(clips)
        resolved[index] = {**clip, "app": {**app, "liveScene": inline}}
    return config if resolved is None else {**config, "clips": resolved}
