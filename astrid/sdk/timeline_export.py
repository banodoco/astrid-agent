"""Saved-head timeline export planning and streaming ``.astrid`` writer."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote, unquote
from zipfile import ZIP_STORED, ZipFile, ZipInfo

from astrid.core.timeline.authoring_bundle import compile_authoring_candidate
from astrid.core.timeline.banodoco_schema import BUILTIN_CLIP_TYPES
from astrid.sdk.client import SCHEMA_DIGEST
from astrid.sdk.pagination import paged_rows
from astrid.sdk.timeline_live_scenes import child_authority, live_scene_objects
from astrid.sdk.timeline_opaque import is_opaque as _opaque
from astrid.sdk.timeline_restructure import STRUCTURE_KEY
from astrid.version import ASTRID_VERSION

__all__ = ["export_plan", "export_timeline", "inventory_elements"]

_HEX = re.compile(r"^[0-9a-f]{64}$")
# Import reads manifest, timeline and transcript entries within this total; an
# archive the exporter writes beyond it could never be imported again.
MAX_METADATA_BYTES = 64 * 1024 * 1024
_OBJECT_URL = re.compile(r"^https?://(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?/(?:api/runtime/)?v1/objects/([^/?#]+)(?:[?#].*)?$")
_DEFAULT_MEDIA = set(BUILTIN_CLIP_TYPES) | {"video", "audio", "image", "shot", "solid", "group"}
_KIND_MAP = {"effects": "effect", "effect": "effect", "animations": "animation", "animation": "animation", "transitions": "transition", "transition": "transition"}


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "__dataclass_fields__"):
        from dataclasses import asdict
        return _plain(asdict(value))
    return value


def _data(result: Any, what: str) -> Mapping[str, Any]:
    if hasattr(result, "ok") and not result.ok:
        raise ValueError(f"cannot export timeline: {getattr(result, 'error', None)}")
    value = _plain(getattr(result, "data", result))
    if isinstance(value, Mapping) and isinstance(value.get("data"), Mapping):
        value = value["data"]
    if not isinstance(value, Mapping):
        raise ValueError(f"Runtime returned no {what}")
    return value


_REFERENCES_SCHEMA = "media.transcript.references/v1"
_ASSOCIATION_FIELDS = ("assetId", "documentId", "mediaId", "sourceId")


def _pointer(path: tuple[Any, ...]) -> str:
    return "".join("/" + str(part).replace("~", "~0").replace("/", "~1") for part in path)


def _refuse_ambiguous_references(value: Any, path: tuple[Any, ...] = ()) -> None:
    """Refuse a declared association or a reference lookalike that export cannot classify."""
    if not path and isinstance(value, Mapping):
        parent = value.get("parent")
        config = parent.get("config") if isinstance(parent, Mapping) else None
        bundle = config.get("bundle") if isinstance(config, Mapping) else None
        refs = bundle.get("transcriptReferences") if isinstance(bundle, Mapping) else None
        rows = refs.get("associations") if isinstance(refs, Mapping) else None
        for index, row in enumerate(rows if isinstance(rows, list) else []):
            if not isinstance(row, Mapping):
                continue
            unsupported = sorted(str(name) for name in row if name not in _ASSOCIATION_FIELDS)
            malformed = [name for name in _ASSOCIATION_FIELDS if name in row and not isinstance(row[name], str)]
            if unsupported or malformed:
                problems = ([] if "assetId" in row else ["missing assetId"])
                problems += [f"unsupported field {name!r}" for name in unsupported]
                problems += [f"{name} is not a string" for name in malformed]
                raise ValueError(
                    "export refuses the transcript association at "
                    + repr(_pointer(("parent", "config", "bundle", "transcriptReferences", "associations", index)))
                    + " (" + ", ".join(problems) + "); restore the declared row shape (string assetId and "
                    "documentId, optional mediaId and sourceId) or remove the row, then export again"
                )
    if isinstance(value, Mapping):
        parent_key = str(path[-1]) if path else ""
        for raw_key, child in value.items():
            key = str(raw_key)
            if _opaque(parent_key, key):
                continue
            if parent_key == "extensions" and (key == "transcriptReferences" or (
                    isinstance(child, Mapping) and child.get("schema") == _REFERENCES_SCHEMA)):
                raise ValueError(
                    "export refuses the transcript reference lookalike at " + repr(_pointer(path + (key,)))
                    + ": it is outside the declared transcriptReferences and outside a named extension "
                    "namespace; move it under a namespace such as 'urn:vendor:feature' or remove it, then export again"
                )
            _refuse_ambiguous_references(child, path + (key,))
    elif isinstance(value, list):
        for index, child in enumerate(value):
            _refuse_ambiguous_references(child, path + (index,))


def _strip_machine_paths(value: Any, *, key: str = "", _root: bool = True) -> Any:
    """Remove workstation-specific source/slot paths and normalize object URLs.

    Authored extension data (see ``_opaque``) is carried verbatim. An
    association or reference lookalike that export cannot classify refuses by
    its JSON pointer before anything is stripped.
    """
    if _root:
        _refuse_ambiguous_references(value)
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for raw_key, child in value.items():
            child_key = str(raw_key)
            if _opaque(key, child_key):
                out[child_key] = copy.deepcopy(child)
                continue
            if child_key.lower() == "source" and isinstance(child, str) and (
                Path(child).is_absolute() or child.startswith("file://") or re.match(r"^[A-Za-z]:[\\/]", child)
            ):
                continue
            if child_key == "media" and isinstance(child, str) and (
                Path(child).is_absolute() or child.startswith("file://") or re.match(r"^[A-Za-z]:[\\/]", child)
            ):
                continue
            out[child_key] = _strip_machine_paths(child, key=child_key, _root=False)
        return out
    if isinstance(value, list):
        return [_strip_machine_paths(item, key=key, _root=False) for item in value]
    if isinstance(value, str):
        match = _OBJECT_URL.match(value)
        if match:
            object_id = unquote(match.group(1))
            return object_id if object_id.startswith("sha256:") else "sha256:" + object_id
    return value


def _descriptor_for(ref: Mapping[str, Any], *, catalog: Mapping[tuple[str, str, str], Mapping[str, Any]]) -> dict[str, Any] | None:
    kind_raw = str(ref.get("kind") or "effect").lower()
    kind = _KIND_MAP.get(kind_raw)
    element_id = ref.get("id")
    pack_id = ref.get("packId") or ref.get("pack_id")
    revision = ref.get("revision")
    if not isinstance(element_id, str) or not element_id:
        return None
    if pack_id:
        return {"packId": str(pack_id), "kind": kind or kind_raw, "id": element_id,
                "revision": revision, "pinned": bool(revision)}
    if kind is None:
        kind = "effect"
    found = catalog.get((kind, element_id, "")) or catalog.get((kind, element_id, "*"))
    if found:
        return {"packId": str(found.get("packId") or ""), "kind": kind, "id": element_id,
                "revision": str(revision or found.get("revision") or ""), "pinned": bool(revision)}
    return {"packId": "", "kind": kind, "id": element_id,
            "revision": str(revision or ""), "pinned": bool(revision)}


def _catalog_descriptors(elements: Any = None) -> dict[tuple[str, str, str], Mapping[str, Any]]:
    if elements is None:
        from astrid.core.element.catalog import list_element_descriptors
        rows = list(list_element_descriptors())
    elif isinstance(elements, Mapping):
        rows = list(elements.values())
    else:
        rows = list(elements or [])
    result: dict[tuple[str, str, str], Mapping[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        kind = _KIND_MAP.get(str(row.get("kind") or "").lower(), str(row.get("kind") or ""))
        element_id = row.get("id")
        pack_id = row.get("packId") or row.get("pack_id") or ""
        if isinstance(element_id, str):
            result[(kind, element_id, "")] = row
            result[(kind, element_id, str(pack_id))] = row
            result[(kind, element_id, "*")] = row
    return result


def _spelled(clips: Any) -> Any:
    """Clips as Runtime's occurrence expansion reads them: ``clip_type`` is ``clipType``."""
    if not isinstance(clips, list):
        return clips
    return [{**clip, "clipType": clip["clip_type"]} if isinstance(clip, Mapping) and "clipType" not in clip and "clip_type" in clip
            else clip for clip in clips]


def _child_view(internal: Mapping[str, Any]) -> dict[str, Any]:
    """A placed child without the clip lists Runtime does not read."""
    authority = child_authority(internal)
    unread = {"clips", "local_clips"} - {authority}
    view = {key: child for key, child in internal.items() if key not in unread}
    if authority in view:
        view[authority] = _spelled(view[authority])
    config = view.get("config")
    if isinstance(config, Mapping):
        view["config"] = {key: child for key, child in config.items() if key != "clips"}
    return view


def _parent_view(parent: Mapping[str, Any]) -> dict[str, Any]:
    view = {**parent, "clips": _spelled(parent.get("clips"))} if "clips" in parent else dict(parent)
    config = view.get("config")
    if isinstance(config, Mapping) and "clips" in config:
        view["config"] = {**config, "clips": _spelled(config["clips"])}
    return view


def _reachable(bundle: Any) -> Any:
    """The part of a saved bundle a render can reach, read the way Runtime reads it.

    Stale ``base_*`` baselines and shots no placement uses are never rendered, so
    they hold no dependency. A placed child's clips come from ``clips`` (else
    ``local_clips``) alone; its ``config.clips`` is never read.
    """
    if not isinstance(bundle, Mapping):
        return bundle
    stored = bundle.get(STRUCTURE_KEY)
    if isinstance(stored, Mapping):
        return {**bundle, STRUCTURE_KEY: _reachable(stored)}
    placements = bundle.get("placements")
    placed = {str(row.get("shot_id")) for row in placements if isinstance(row, Mapping)} if isinstance(placements, list) else set()
    view = {key: child for key, child in bundle.items() if key != "shots" and not str(key).startswith("base_")}
    if isinstance(view.get("parent"), Mapping):
        view["parent"] = _parent_view(view["parent"])
    shots = bundle.get("shots")
    if isinstance(shots, Mapping):
        view["shots"] = {}
        for shot_id, shot in shots.items():
            if str(shot_id) not in placed or not isinstance(shot, Mapping):
                continue
            row = {key: child for key, child in shot.items() if not str(key).startswith("base_")}
            if isinstance(row.get("internal_timeline"), Mapping):
                row["internal_timeline"] = _child_view(row["internal_timeline"])
            view["shots"][shot_id] = row
    return view


def inventory_elements(timeline_bundle: Mapping[str, Any], *, elements: Any = None, legacy_recount: bool = False) -> list[dict[str, Any]]:
    """Inventory every effect-like clip/reference/pin in the parent and the placed child timelines.

    Only what a render can reach is a dependency (see ``_reachable``), and
    authored extension data (``extension_fields`` and named ``extensions``
    namespaces) is skipped: its ``clipType`` or ``transition`` keys are not
    dependencies. With ``legacy_recount`` the whole bundle, extension data and
    stale baselines included, is walked; import uses that only to recount
    legacy manifests that counted all of it.
    """
    catalog = _catalog_descriptors(elements)
    found: dict[tuple[str, str, str], dict[str, Any]] = {}

    def add(ref: Mapping[str, Any]) -> None:
        descriptor = _descriptor_for(ref, catalog=catalog)
        if descriptor is None:
            return
        key = (descriptor["packId"], descriptor["kind"], descriptor["id"])
        old = found.get(key)
        if old is None:
            found[key] = descriptor
        elif descriptor.get("pinned") and not old.get("pinned"):
            found[key] = descriptor
        elif descriptor.get("pinned") and old.get("pinned") and descriptor["revision"] != old["revision"]:
            pack_id, kind, element_id = key
            raise ValueError(
                f"Timeline element {element_id!r} from pack {pack_id!r} has conflicting pinned revisions "
                f"{old['revision']!r} and {descriptor['revision']!r}."
            )

    def visit_clip(clip: Mapping[str, Any]) -> None:
        has_ref = "elementRef" in clip or "element_ref" in clip
        raw_ref = clip.get("elementRef") if "elementRef" in clip else clip.get("element_ref")
        if has_ref and not isinstance(raw_ref, Mapping):
            element_name = clip.get("clipType") or "unknown element"
            raise ValueError(f"Timeline element {element_name!r} has a malformed elementRef; expected an object.")
        if isinstance(raw_ref, Mapping):
            element_name = raw_ref.get("id") or clip.get("clipType") or "unknown element"
            missing = [field for field in ("id", "kind", "revision")
                       if not isinstance(raw_ref.get(field), str) or not raw_ref.get(field)]
            if missing:
                raise ValueError(
                    f"Timeline element {element_name!r} has an incomplete elementRef; missing "
                    + ", ".join(missing)
                    + ". Update Astrid and save the timeline again."
                )
            add(raw_ref)
        clip_type = clip.get("clipType")
        if isinstance(clip_type, str) and clip_type not in _DEFAULT_MEDIA and not (
            isinstance(raw_ref, Mapping) and raw_ref.get("id") == clip_type
        ):
            # clipType is itself the element identity for legacy/unpinned clips.
            add({"kind": "effect", "id": clip_type})
        for field in ("entrance", "exit", "continuous"):
            animation = clip.get(field)
            if isinstance(animation, Mapping):
                identity = animation.get("id") or animation.get("type")
                if isinstance(identity, str):
                    add({**animation, "kind": "animation", "id": identity})
                for item in animation.values():
                    if isinstance(item, Mapping) and isinstance(item.get("id"), str):
                        add({**item, "kind": "animation"})
            elif isinstance(animation, str) and animation:
                add({"kind": "animation", "id": animation})
        animations = clip.get("animations")
        if isinstance(animations, list):
            for item in animations:
                if isinstance(item, Mapping):
                    identity = item.get("id") or item.get("type")
                    if isinstance(identity, str):
                        add({**item, "kind": "animation", "id": identity})
                elif isinstance(item, str):
                    add({"kind": "animation", "id": item})
        transition = clip.get("transition")
        if isinstance(transition, Mapping):
            identity = transition.get("id") or transition.get("type")
            if isinstance(identity, str):
                add({**transition, "kind": "transition", "id": identity})
        elif isinstance(transition, str) and transition:
            add({"kind": "transition", "id": transition})

    def walk(value: Any, parent_key: str = "") -> None:
        if isinstance(value, Mapping):
            if "clipType" in value or "elementRef" in value or "element_ref" in value:
                visit_clip(value)
            for field in ("entrance", "exit", "continuous", "animations", "transition"):
                if field in value and not any(key in value for key in ("clipType", "elementRef", "element_ref")):
                    visit_clip({field: value[field]})
            for key, child in value.items():
                # Authored extension data is never a dependency (no phantom packs),
                # except in a legacy recount that includes it (see docstring).
                if legacy_recount or not _opaque(parent_key, str(key)):
                    walk(child, str(key))
        elif isinstance(value, list):
            for child in value:
                walk(child, parent_key)

    walk(timeline_bundle if legacy_recount else _reachable(timeline_bundle))
    return sorted(found.values(), key=lambda row: (row["packId"], row["kind"], row["id"]))


def _transcript_refs(bundle: Mapping[str, Any]) -> set[str]:
    config = (bundle.get("parent") or {}).get("config") or {}
    bundle_config = config.get("bundle") if isinstance(config, Mapping) else None
    refs = bundle_config.get("transcriptReferences") if isinstance(bundle_config, Mapping) else None
    associations = refs.get("associations") if isinstance(refs, Mapping) else None
    return {str(row["documentId"]) for row in (associations or [])
            if isinstance(row, Mapping) and isinstance(row.get("documentId"), str)}


def _text_binding_media(bundle: Mapping[str, Any]) -> set[str]:
    """Return immutable UTF-8 text objects pinned by saved shot bindings."""
    result: set[str] = set()
    shots = bundle.get("shots")
    if not isinstance(shots, Mapping):
        return result
    for shot in shots.values():
        payload = shot.get("payload") if isinstance(shot, Mapping) else None
        bindings = payload.get("text_bindings") if isinstance(payload, Mapping) else None
        for binding in bindings if isinstance(bindings, list) else []:
            if not isinstance(binding, Mapping):
                continue
            media_id = binding.get("media_id") or binding.get("mediaId")
            if isinstance(media_id, str) and media_id:
                result.add(media_id if media_id.startswith("sha256:") else "sha256:" + media_id)
    return result


def _list_transcript_documents(client: Any, project_id: str) -> list[Mapping[str, Any]]:
    """Read every transcript page; a single 100-row page is not a closure."""
    rows = paged_rows(_transport(client).list_documents, project_id, limit=100, kind="media.transcript")
    if rows is None:
        raise ValueError("cannot list transcripts: Runtime returned malformed pagination")
    output = []
    for raw in rows:
        row = _plain(raw)
        if isinstance(row, Mapping):
            output.append(row)
    return output


def _resolve_project(client: Any, project: str | None) -> str:
    ref = project
    timeline_service = getattr(client, "timelines", None)
    resolver = getattr(timeline_service, "_resolve_project_ref", None)
    if callable(resolver):
        resolved = resolver(project)
        if hasattr(resolved, "ok") and not resolved.ok:
            raise ValueError(f"cannot resolve project {project!r}: {getattr(resolved, 'error', None)}")
        ref = getattr(resolved, "data", resolved)
    elif project in (None, ""):
        current = client._transport.current_project()
        current_data = _plain(getattr(current, "data", current))
        current_row = current_data.get("project") if isinstance(current_data, Mapping) else None
        ref = (current_row or {}).get("project_id") or (current_row or {}).get("id") or (current_row or {}).get("slug")
        if not isinstance(ref, str) or not ref:
            raise ValueError("no current project is selected")
    result = client.projects.show(ref)
    data = _plain(getattr(result, "data", result))
    if hasattr(result, "ok") and not result.ok:
        raise ValueError(f"cannot resolve project {project!r}: {result.error}")
    if not isinstance(data, Mapping):
        raise ValueError(f"project {project!r} is unavailable")
    project_id = data.get("project_id") or data.get("id")
    if not isinstance(project_id, str) or not project_id:
        raise ValueError(f"project {project!r} has no Runtime identity")
    return project_id


def _transport(client: Any) -> Any:
    transport = getattr(client, "_transport", None)
    if transport is not None:
        return transport
    remote = getattr(client, "_remote", None)
    transport = getattr(remote, "_transport", None)
    if transport is None:
        transport = getattr(getattr(client, "timelines", None), "_client", None)
    if transport is None:
        raise ValueError("timeline export requires an Astrid Runtime client")
    return transport


def _canonical(value: Any) -> bytes:
    """Serialize exactly as the archive writer stores a JSON entry."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _dependency_snapshot(timeline: Any, referenced: list[str], transcripts: Mapping[str, Any]) -> dict[str, Any]:
    """Digest the saved timeline, its transcript references and every selected transcript body as written."""
    return {
        "timeline": hashlib.sha256(_canonical(timeline)).hexdigest(),
        "referenced": hashlib.sha256(_canonical(referenced)).hexdigest(),
        "transcripts": {name: hashlib.sha256(_canonical(row["content"])).hexdigest()
                        for name, row in sorted(transcripts.items())},
    }


def _selection_choice(selection: Any) -> tuple[str, set[str]]:
    """Read the transcript choice: every matching document, or the referenced ones plus picks."""
    if selection is None:
        return "backup", set()
    if not isinstance(selection, Mapping):
        raise ValueError("export selection must be a mapping")
    mode = selection.get("mode", "referenced")
    if mode not in ("referenced", "backup"):
        raise ValueError(f"unknown export selection mode {mode!r}; use 'referenced' or 'backup'")
    extra = selection.get("extra") or ()
    if not isinstance(extra, (list, tuple)) or not all(isinstance(item, str) and item for item in extra):
        raise ValueError("export selection 'extra' must list transcript document ids")
    if mode == "backup" and extra:
        raise ValueError("a complete backup selects every matching transcript; remove 'extra'")
    return mode, set(extra)


def _stale_selection(reviewed: Any, current: Mapping[str, Any]) -> ValueError:
    """Name what changed since preview: the saved timeline, or transcript entries."""
    before = reviewed if isinstance(reviewed, Mapping) else {}
    changed = []
    if before.get("timeline") != current["timeline"]:
        changed.append("timeline")
    if before.get("referenced") != current["referenced"]:
        changed.append("transcript references")
    old = before.get("transcripts") if isinstance(before.get("transcripts"), Mapping) else {}
    changed += [f"transcript {name}" for name in sorted(set(old) | set(current["transcripts"]))
                if old.get(name) != current["transcripts"].get(name)]
    return ValueError("export selection is stale: " + ", ".join(changed)
                     + " changed since it was previewed; preview the export again to choose what to share")


def export_plan(client: Any, project: str | None, timeline: str, *, selection: Any = None) -> dict[str, Any]:
    """Build metadata and exact media closure for the saved current head.

    ``selection`` chooses which matching transcripts travel. ``None`` keeps every
    matching transcript. ``{"mode": "backup"}`` is the complete-backup route and
    does the same. ``{"mode": "referenced", "extra": [document ids]}`` shares the
    transcripts the timeline references plus the additional matching documents the
    user picked. The plan's ``selection`` block records that choice, the document
    ids the timeline references (plan-only; never written to the archive), the
    matching documents left out, and a snapshot of the timeline and transcript bodies. Pass
    that block back as ``selection`` to refuse a plan whose dependencies changed.
    """
    opened = _data(client.timelines.open_bundle(project, timeline), "saved timeline bundle")
    bundle = opened.get("bundle")
    export_project_id = opened.get("project_id")
    timeline_id = opened.get("timeline_id")
    if not isinstance(bundle, Mapping) or not isinstance(export_project_id, str) or not isinstance(timeline_id, str):
        raise ValueError("Runtime returned an incomplete saved timeline bundle")
    # Canonicalize Runtime object URLs before compiling the dependency closure;
    # the compiler and package format both use sha256 object identities.
    bundle = _strip_machine_paths(_plain(bundle))
    compilation = compile_authoring_candidate(bundle)
    elements = inventory_elements(bundle)
    custom = [item for item in elements if item["packId"].startswith("project_")]
    if custom:
        raise ValueError("This timeline uses custom effect " + ", ".join(item["id"] for item in custom) + " from a project pack; custom effects can't travel yet.")
    media_rows = list(compilation.publication["dependency_manifest"]["media"])
    # Runtime publication dependencies cover playable media, while immutable
    # shot text bindings are separate project-owned objects required at commit.
    known_media = {str(row.get("media_id") or row.get("content_digest") or "")
                   for row in media_rows if isinstance(row, Mapping)}
    known_media |= {item if item.startswith("sha256:") else "sha256:" + item for item in list(known_media)}
    for media_id in sorted(_text_binding_media(bundle) - known_media):
        media_rows.append({"media_id": media_id})
    # A live scene renders from two managed objects (package JSON and HTML entry)
    # whose exact bytes are also carried inline in the clip. They are not part of
    # the Runtime publication closure above, so the archive adds them here from
    # the verified inline bytes: a malformed or tampered envelope refuses the export.
    scene_objects = live_scene_objects(bundle)
    media_rows = [row for row in media_rows
                  if str(row.get("media_id") or row.get("content_digest") or "").removeprefix("sha256:") not in scene_objects]
    media: list[dict[str, Any]] = []
    transport = _transport(client)
    for row in media_rows:
        digest = str(row.get("media_id") or row.get("content_digest") or "").removeprefix("sha256:")
        if not _HEX.fullmatch(digest):
            raise ValueError(f"compiler returned invalid media identity {digest!r}")
        object_id = "sha256:" + digest
        try:
            metadata_result = transport.get_project_object_location(export_project_id, object_id)
            metadata = _data(metadata_result, f"metadata for {object_id}")
        except Exception as exc:
            raise ValueError(f"Runtime could not resolve project media metadata for {object_id}: {exc}") from exc
        returned_id = str(metadata.get("object_id") or "").removeprefix("sha256:")
        returned_digest = str(metadata.get("digest") or "").removeprefix("sha256:")
        if metadata.get("verified") is not True or returned_id != digest or returned_digest != digest:
            raise ValueError(f"Runtime returned unverified or mismatched metadata for {object_id}")
        size = metadata.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise ValueError(f"Runtime did not return valid object metadata for media {object_id}")
        media_type = metadata.get("media_type") or metadata.get("mime_type") or "application/octet-stream"
        original_name = str(metadata.get("filename") or metadata.get("original_name") or metadata.get("name") or digest)
        original_name = original_name.replace("\\", "/").rsplit("/", 1)[-1] or digest
        media.append({"sha256": digest, "size": size, "media_type": str(media_type), "original_name": str(original_name)})
    media.extend({"sha256": item.digest, "size": len(item.data), "media_type": item.media_type,
                  "original_name": item.filename} for _, item in sorted(scene_objects.items()))

    project_id = export_project_id
    rows = paged_rows(_transport(client).list_timelines, project_id, limit=50)
    if rows is None:
        raise ValueError("Runtime could not list project timelines")
    row = next((item for item in rows if isinstance(item, Mapping) and str(item.get("timeline_id") or item.get("id")) == timeline_id), {})
    name = str(row.get("name") or row.get("slug") or timeline_id)
    transcript_docs: dict[str, dict[str, Any]] = {}
    refs = _transcript_refs(bundle)
    doc_rows = _list_transcript_documents(client, project_id)
    closure = {"sha256:" + item["sha256"] for item in media}
    for doc in doc_rows if isinstance(doc_rows, list) else []:
        if not isinstance(doc, Mapping) or doc.get("kind") != "media.transcript":
            continue
        content = doc.get("content")
        if not isinstance(content, Mapping) or content.get("media_id") not in closure:
            continue
        document_id = str(doc.get("document_id") or doc.get("id") or "")
        digest = str(content.get("media_id")).removeprefix("sha256:")
        source = str(content.get("source_id") or "source")
        safe_source = quote(source, safe="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_.-") or "source"
        entry = f"transcripts/{digest}.{safe_source}.json"
        transcript_docs[entry] = {"document_id": document_id, "kind": "media.transcript", "content": _plain(content)}
    matching = {row["document_id"] for row in transcript_docs.values()}
    mode, extra = _selection_choice(selection)
    if mode == "referenced":
        wanted = refs | extra
        transcript_docs = {entry: row for entry, row in transcript_docs.items() if row["document_id"] in wanted}
    selected = {row["document_id"] for row in transcript_docs.values()}
    missing_refs = refs - selected
    if missing_refs:
        raise ValueError("timeline references transcript document(s) that could not be exported: " + ", ".join(sorted(missing_refs)))
    missing_extra = extra - selected
    if missing_extra:
        raise ValueError("selection includes transcript document(s) that could not be exported: " + ", ".join(sorted(missing_extra)))

    clean_bundle = _strip_machine_paths(bundle)
    manifest = {
        "format": "astrid.timeline/1",
        "name": name,
        "exported_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "astrid": {"version": ASTRID_VERSION, "runtime_schema_digest": SCHEMA_DIGEST},
        "theme": str(((bundle.get("parent") or {}).get("config") or {}).get("theme") or ""),
        "media": media,
        "elements": elements,
        "transcripts": sorted(transcript_docs),
    }
    metadata_bytes = sum(len(_canonical(value)) for value in (manifest, clean_bundle)) + sum(
        len(_canonical(row["content"])) for row in transcript_docs.values())
    if metadata_bytes > MAX_METADATA_BYTES:
        raise ValueError(
            f"this timeline's archive metadata is {metadata_bytes} bytes, over the {MAX_METADATA_BYTES}-byte limit "
            "import enforces (embedded live scenes are mirrored inside the timeline); export would not be reimportable")
    referenced = sorted(refs)
    snapshot = _dependency_snapshot(clean_bundle, referenced, transcript_docs)
    carried = selection.get("snapshot") if isinstance(selection, Mapping) else None
    if carried is not None and carried != snapshot:
        raise _stale_selection(carried, snapshot)
    return {"manifest": manifest, "timeline": clean_bundle, "transcripts": transcript_docs, "media": media,
            "selection": {"mode": mode, "referenced": referenced, "extra": sorted(extra), "excluded": sorted(matching - selected), "snapshot": snapshot}}


def _write_object_stream(client: Any, object_id: str, output: Any, expected_size: int, expected_digest: str) -> None:
    generated = _transport(client)._generated
    digest = hashlib.sha256()
    total = 0

    def reader(response: Any) -> bytes:
        nonlocal total
        while True:
            chunk = response.read(1024 * 1024)
            if not chunk:
                break
            output.write(chunk)
            digest.update(chunk)
            total += len(chunk)
        return b""

    try:
        generated._request("GET", "/v1/objects/" + quote(object_id, safe=""), expected=(200,), response_reader=reader)
    except Exception as exc:
        raise ValueError(f"missing or unreadable media object {object_id}: {exc}") from exc
    if total != expected_size:
        raise ValueError(f"media object {object_id} size mismatch: expected {expected_size}, received {total}")
    actual = digest.hexdigest()
    if actual != expected_digest:
        raise ValueError(f"media object {object_id} digest mismatch: expected {expected_digest}, received {actual}")


def _written(plan: Mapping[str, Any]) -> bytes:
    """Everything the writer stores from a plan, except the export timestamp."""
    manifest = {key: value for key, value in plan["manifest"].items() if key != "exported_at"}
    return _canonical([manifest, plan["timeline"], plan["transcripts"], plan["media"]])


def _reviewed_plan(client: Any, project: str, timeline: str, selection: Any) -> Mapping[str, Any]:
    """Return the reviewed plan unchanged, or refuse it without touching any file."""
    if not (isinstance(selection, Mapping) and isinstance(selection.get("manifest"), Mapping)
            and all(isinstance(selection.get(key), Mapping) for key in ("timeline", "transcripts", "selection"))):
        raise ValueError("selection must be a plan returned by export_plan")
    current = export_plan(client, project, timeline, selection=selection["selection"])
    if _written(current) != _written(selection):
        raise ValueError("export selection is stale: it no longer matches what was previewed; "
                         "preview the export again to choose what to share")
    return selection


def export_timeline(client: Any, project: str, timeline: str, out_path: str | os.PathLike[str], *,
                     selection: Any = None) -> dict[str, Any]:
    """Write stored ZIP64 entries using bounded response chunks and atomic replace.

    Without ``selection`` the plan is built and written in one step. With the
    reviewed plan from :func:`export_plan` as ``selection``, the saved head and
    transcripts are read again first: if they no longer match the review, nothing
    is written and the caller previews again; otherwise exactly the reviewed bytes
    are written and the destination is replaced only after every entry is stored.
    """
    if selection is None:
        plan = export_plan(client, project, timeline)
    else:
        plan = _reviewed_plan(client, project, timeline, selection)
    destination = Path(out_path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{destination.name}.", suffix=".tmp", dir=destination.parent)
    os.close(fd)
    total_bytes = 0
    scene_objects = live_scene_objects(plan["timeline"])
    try:
        with ZipFile(temp_name, "w", compression=ZIP_STORED, allowZip64=True) as archive:
            for name, value in (("manifest.json", plan["manifest"]), ("timeline.json", plan["timeline"])):
                archive.writestr(name, _canonical(value), compress_type=ZIP_STORED)
            for name, value in sorted(plan["transcripts"].items()):
                archive.writestr(name, _canonical(value["content"]), compress_type=ZIP_STORED)
            for item in plan["media"]:
                digest = item["sha256"]
                object_id = "sha256:" + digest
                info = ZipInfo(f"media/{digest}")
                info.compress_type = ZIP_STORED
                entry = archive.open(info, "w", force_zip64=True)
                try:
                    scene_object = scene_objects.get(digest)
                    if scene_object is not None:
                        entry.write(scene_object.data)
                    else:
                        _write_object_stream(client, object_id, entry, item["size"], digest)
                except Exception as exc:
                    raise ValueError(f"cannot export media {item.get('original_name') or object_id}: {exc}") from exc
                finally:
                    entry.close()
                total_bytes += item["size"]
        os.replace(temp_name, destination)
    except Exception:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise
    return {"path": str(destination), "name": plan["manifest"]["name"], "media_count": len(plan["media"]),
            "media_bytes": total_bytes, "archive_bytes": destination.stat().st_size}
