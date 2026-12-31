"""CC-24 (Agent half): the live-scene save incident as one synthetic regression scene.

One 8-clip scene whose first parent clip carries a **943 KB inline
``app.liveScene`` world**, shaped exactly as the failure recorded in
``releases/19/evidence/2026-12-31-live-scene-save-failure.md``: the whole clip
row is about 949 KB, so a delete's ``list.remove`` ``before`` carries those
bytes a second time and the commit body passes the Runtime's 1 MiB ceiling.

Synthetic content only. Every identifier is derived from :data:`SEED` and the
world HTML is generated here from a fixed template; nothing is fetched and no
project name, media, timeline body or realm data from a real install is stored
(the repository is public, so only shapes and counts are recorded). The scene
is a canonical Runtime document, so it opens under CC-13's harness contract
(``bundle_from_document`` and the real commit provider) unchanged.
"""
from __future__ import annotations

import hashlib
import json

from astrid.sdk.timeline.commit import _manifest

SEED = 6324
CLIP_COUNT = 8
# The incident's inline world is 943 KB; the row it sits in measured ~949 KB and
# the delete carried the row twice (~1.90 MB). SI kilobytes keep those numbers.
INLINE_WORLD_BYTES = 943_000
WORLD_ENTRY = "index.html"
LIVE_SCENE_CLIP_TYPE = "haus.astrid.liveScene"

# The DetachedRealm harness scope (its synthetic placeholders), so the scene
# opens through the real provider unchanged.
PROJECT_ID = "project-1"
TIMELINE_ID = "film"
PARENT_REVISION_ID = "synthetic-parent-revision-0001"
SHOT_ID = "synthetic-shot-0001"
SHOT_REVISION_ID = "synthetic-shot-revision-0001"
INTERNAL_REVISION_ID = "synthetic-internal-revision-0001"
INTERNAL_TIMELINE_ID = "synthetic-internal-timeline-0001"
OCCURRENCE_ID = "synthetic-occurrence-0001"

# Identifiers the public incident record names for the real copy. The fixture
# must never carry them.
REAL_INSTALL_MARKERS = ("a261e17e", "91505df5", "realm.sqlite3")

_WORLD_PADDING = "<!-- synthetic world geometry -->\n"

# Frozen measurements of the generated scene, so an accidental change to the
SCENE_SHA256 = "a02041b59fb723e8c4358b207edec36d3930326c5610e9ee11436579d057c4a5"
INLINE_WORLD_SHA256 = "8bf3c704f08c1b40c6410365dadad9d08ff2e97dc11ce89927a8df86cdec888c"


def canonical(value):
    """The canonical JSON encoding the Runtime and the Agent both compare by."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def encode(value) -> bytes:
    return (canonical(value) + "\n").encode("utf-8")


def digest(value) -> str:
    return "sha256:" + hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _media_id(key: str) -> str:
    return _sha256(canonical([SEED, "media", key]).encode("utf-8"))


def _object_id(key: str) -> str:
    token = hashlib.sha256(canonical([SEED, "object", key]).encode("utf-8")).hexdigest()
    return "synthetic-object-" + token[:32]


def inline_world_html() -> str:
    """The world's HTML entry, exactly :data:`INLINE_WORLD_BYTES` UTF-8 bytes."""
    head = (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<title>synthetic world</title>\n</head>\n<body>\n<script type="module">\n'
        '// A synthetic live scene, generated from the fixture seed. It carries no\n'
        '// project name, media, timeline body or realm data from any install.\n'
        '</script>\n'
    )
    tail = "\n</body>\n</html>\n"
    padding = INLINE_WORLD_BYTES - len(head.encode("utf-8")) - len(tail.encode("utf-8"))
    if padding < 0:
        raise ValueError("inline world template is larger than the fixture size")
    body = _WORLD_PADDING * (padding // len(_WORLD_PADDING))
    body += _WORLD_PADDING[: padding % len(_WORLD_PADDING)]
    return head + body + tail


def live_scene_package() -> dict:
    """The validated ``app.liveScene`` package the incident's clip carried inline."""
    html = inline_world_html()
    html_bytes = html.encode("utf-8")
    entry = {"object_id": _object_id("world-entry"), "digest": _sha256(html_bytes),
             "media_type": "text/html", "size": len(html_bytes), "filename": WORLD_ENTRY}
    package_body = canonical({"manifest": {"formatVersion": 1, "entry": WORLD_ENTRY,
                                           "duration": 90, "authoredFps": 30},
                              "entry": entry, "assets": []})
    revision = _sha256(package_body.encode("utf-8"))
    return {"revision": revision,
            "source": {"objectId": _object_id("world-package"), "revision": revision},
            "packageBody": package_body, "html": html}


def _image(revision, payload, **identity):
    return {"revision_id": revision, "payload": payload,
            "content_digest": digest(payload), **identity}


def scene_document() -> dict:
    """One synthetic 8-clip scene: the canonical Runtime document CC-13's harness opens."""
    assets = {}
    clips = []
    for index in range(CLIP_COUNT):
        key = f"clip-{index:03d}"
        assets[key] = {"media_id": _media_id(key), "type": "image"}
        clips.append({"id": key, "track": "picture", "asset": key, "clipType": "media",
                      "at": index * 2, "hold": 2})
    world = clips[0]
    world["clipType"] = LIVE_SCENE_CLIP_TYPE
    world["app"] = {"liveScene": live_scene_package()}

    config = {"tracks": [{"id": "picture", "kind": "visual"}], "clips": clips,
              "output": {"fps": {"numerator": 30000, "denominator": 1001}}}
    child_clips = [{"id": f"child-{index:03d}", "track": "picture", "asset": f"child-{index:03d}",
                    "clipType": "media", "at": index, "hold": 1} for index in range(2)]
    child_assets = {row["asset"]: {"media_id": _media_id(row["asset"]), "type": "image"}
                    for row in child_clips}
    internal = {"tracks": [{"id": "picture", "kind": "visual"}], "clips": child_clips,
                "registry": {"assets": child_assets}}
    shot = {"name": "Synthetic shot", "internal_timeline_revision_id": INTERNAL_REVISION_ID,
            "items": [], "text_bindings": [], "metadata": {}}
    occurrence = {"occurrence_id": OCCURRENCE_ID, "shot_id": SHOT_ID,
                  "shot_revision_id": SHOT_REVISION_ID,
                  "placement": {"start_ms": 0, "track": "picture"}, "duration_ms": 30000,
                  "source_offset": {"start": 0, "end": 30000},
                  "speed": {"numerator": 1, "denominator": 1}, "track": "picture"}

    parent = _image(PARENT_REVISION_ID, {"name": "Synthetic live scene incident",
                                         "config": config, "clips": clips,
                                         "registry": {"assets": assets},
                                         "occurrences": [occurrence]})
    shots = [_image(SHOT_REVISION_ID, shot, shot_id=SHOT_ID,
                    internal_timeline_revision_id=INTERNAL_REVISION_ID)]
    internals = [_image(INTERNAL_REVISION_ID, internal, timeline_id=INTERNAL_TIMELINE_ID)]
    media = [{"media_id": value, "content_digest": value} for value in sorted(
        {row["media_id"] for row in [*assets.values(), *child_assets.values()]})]
    return {"schema_version": 1, "project_id": PROJECT_ID, "timeline_id": TIMELINE_ID,
            "parent_revision": parent, "shot_revisions": shots,
            "internal_timeline_revisions": internals,
            "dependency_manifest": _manifest(shots, internals, media, [])}


def scene_bytes() -> bytes:
    """The scene's canonical bytes; identical on every machine and run."""
    return encode(scene_document())
