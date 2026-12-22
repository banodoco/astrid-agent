"""What a timeline reader (render, visualize) sees, and the check that it can open it.

Authoring accepts four clip media spellings (``asset``, ``asset_id``,
``media_id``, ``object_id``).  Readers accept one: ``clip.asset``, a key of the
asset registry.  ``translate_media_selectors`` is the single bridge between the
two; the shared parent-composition projection applies it, so render, visualize
and Runtime capture admission all receive the same ``asset``-only clips.

``check_reader_projection`` runs the readers' own strict schema checks on such
a projection.  The commit path uses it so that a commit is accepted only when
every reader can open the result.
"""

from __future__ import annotations

import copy
import hashlib
from collections.abc import Mapping
from typing import Any

READER_PROJECTION_APP_KEY = "astrid_authoring_render_projection"
_HEX = frozenset("0123456789abcdef")


class MediaSelectorError(ValueError):
    """A clip media selector that no reader can resolve to one registry asset."""

    def __init__(self, message: str, *, path: str, reason: str, recovery: str) -> None:
        super().__init__(message)
        self.path = path
        self.reason = reason
        self.recovery = recovery


class ReaderProjectionError(ValueError):
    """The projection of a timeline is refused by the readers' strict checks."""

    code = "unreadable_timeline"

    def __init__(self, message: str, *, part: str, reason: str) -> None:
        super().__init__(message)
        self.part = part
        self.reason = reason


def media_identity(value: Any) -> str | None:
    """Return a canonical Runtime media identity, or ``None`` when absent."""
    if not isinstance(value, str) or not value.strip():
        return None
    stripped = value.removeprefix("sha256:")
    if len(stripped) == 64 and all(character in _HEX for character in stripped):
        return "sha256:" + stripped
    return value


def _entry_identity(entry: Any) -> str | None:
    if not isinstance(entry, Mapping):
        return None
    return media_identity(entry.get("object_id") or entry.get("media_id"))


RETIRED_LOCATOR_FIELDS = (
    "url", "uri", "sourceUrl", "remoteUrl", "file", "path",
    "source_path", "locator", "realm",
)


def _collect_slot_asset_keys(value: Any, add: Any) -> None:
    """Collect ``__astridAssets`` slot values from pinned element slots."""
    if isinstance(value, Mapping):
        staged = value.get("__astridAssets")
        if isinstance(staged, Mapping):
            for staged_value in staged.values():
                add(staged_value)
        for nested in value.values():
            _collect_slot_asset_keys(nested, add)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_slot_asset_keys(item, add)


def clip_asset_keys(clip: Mapping[str, Any]) -> tuple[str, ...]:
    """Registry keys one clip selects, across every authored spelling.

    ``clip.asset`` is the reader spelling, but clips also reach registry
    assets through ``source`` (string or object), an ``assets`` list,
    ``params.mediaBindings`` element slots, ``params.cardAssets`` overrides
    and ``__astridAssets`` element slots (including pinned transition and
    animation slots), which host staging fills with element asset paths.
    """
    values: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value and value not in values:
            values.append(value)

    def add_mapping(mapping: Mapping[str, Any]) -> None:
        for key in ("asset", "asset_id", "assetKey", "key", "id"):
            add(mapping.get(key))

    if not isinstance(clip, Mapping):
        return ()
    add(clip.get("asset"))
    add(clip.get("asset_id"))
    source = clip.get("source")
    if isinstance(source, str):
        add(source)
    elif isinstance(source, Mapping):
        add_mapping(source)
    assets = clip.get("assets")
    if isinstance(assets, (list, tuple)):
        for item in assets:
            if isinstance(item, Mapping):
                add_mapping(item)
            else:
                add(item)
    params = clip.get("params") if isinstance(clip.get("params"), Mapping) else {}
    for field in ("mediaBindings", "__astridAssets", "cardAssets"):
        bindings = params.get(field)
        if isinstance(bindings, Mapping):
            for value in bindings.values():
                add(value)
    bindings = clip.get("mediaBindings")
    if isinstance(bindings, Mapping):
        for value in bindings.values():
            add(value)
    for slot_key in ("entrance", "exit", "continuous", "animations", "transition"):
        _collect_slot_asset_keys(clip.get(slot_key), add)
    return tuple(values)


def used_asset_keys(config: Mapping[str, Any]) -> set[str]:
    """Every registry key any clip in ``config`` selects, nested clips included."""
    used: set[str] = set()

    def visit(clip: Any) -> None:
        if not isinstance(clip, Mapping):
            return
        used.update(clip_asset_keys(clip))
        for key in ("children", "clips", "elements"):
            nested = clip.get(key)
            if isinstance(nested, (list, tuple)):
                for child in nested:
                    visit(child)

    clips = config.get("clips") if isinstance(config, Mapping) else None
    if isinstance(clips, (list, tuple)):
        for clip in clips:
            visit(clip)
    return used


def _registry_asset_structurally_invalid(entry: Any) -> bool:
    """Whether managed admission must refuse this entry before any lookup.

    This is the shape-only half of managed-media validation (retired locator
    fields, a missing media identity, or a malformed explicit digest). It
    deliberately excludes Runtime admission, which only the SDK-side check
    can see; capture pruning is shared with Runtime's projector, so both
    sides must decide from the documents alone.
    """
    if not isinstance(entry, Mapping):
        return False
    if any(field in entry for field in RETIRED_LOCATOR_FIELDS):
        return True
    media_id = entry.get("object_id") or entry.get("media_id")
    if not isinstance(media_id, str) or not media_id.strip():
        return True
    digest_value = entry.get("content_sha256") or entry.get("sha256") or entry.get("hash")
    if digest_value in (None, ""):
        return False
    digest = str(digest_value).removeprefix("sha256:")
    return not (len(digest) == 64 and all(character in _HEX for character in digest))


def prune_unused_invalid_assets(
    config: Mapping[str, Any], registry: Mapping[str, Any],
) -> dict[str, Any]:
    """Copy ``registry`` without assets no clip uses that admission refuses.

    One stale entry must not fail a whole capture when nothing plays it, but
    an invalid entry a clip does use still refuses at validation, naming the
    clip. The SDK capture and Runtime's capture projector apply this one
    prune, so a certified capture registry still equals Runtime's
    authoritative projection.
    """
    result = copy.deepcopy(dict(registry))
    assets = result.get("assets")
    if not isinstance(assets, dict):
        return result
    used = used_asset_keys(config)
    for key in list(assets):
        if str(key) not in used and _registry_asset_structurally_invalid(assets[key]):
            del assets[key]
    return result


def translate_media_selectors(
    config: Mapping[str, Any], registry: Mapping[str, Any], *, strict: bool = True,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return copies in which every clip selects its media through ``clip.asset``.

    ``media_id``/``object_id`` resolve to a registry asset with the same
    identity (preferring an alias in the clip's own occurrence namespace), or
    to a new ``authoring-media-*`` registry entry.  ``asset_id`` is the
    authoring spelling of a registry key and becomes ``asset``.

    A selector that cannot be resolved (an empty identity, or an ``asset`` that
    names different media) raises ``MediaSelectorError`` when ``strict``; when
    not strict the clip is left as written, so the readers' strict check
    reports it instead of a guess being made here.
    """
    normalized_config = copy.deepcopy(dict(config))
    normalized_registry = copy.deepcopy(dict(registry))
    raw_assets = normalized_registry.get("assets")
    if raw_assets is None:
        raw_assets = normalized_registry["assets"] = {}
    raw_clips = normalized_config.get("clips")
    if not isinstance(raw_assets, dict) or not isinstance(raw_clips, list):
        return normalized_config, normalized_registry

    assets_by_media: dict[str, list[str]] = {}
    for asset_key, raw_entry in raw_assets.items():
        identity = _entry_identity(raw_entry)
        if identity is not None:
            assets_by_media.setdefault(identity, []).append(str(asset_key))

    def refuse(message: str, *, path: str, reason: str, recovery: str) -> None:
        if strict:
            raise MediaSelectorError(message, path=path, reason=reason, recovery=recovery)

    for index, raw_clip in enumerate(raw_clips):
        if not isinstance(raw_clip, dict):
            continue
        alias = raw_clip.get("asset_id")
        if "asset_id" in raw_clip and isinstance(alias, str) and alias in raw_assets:
            selected = raw_clip.get("asset")
            if selected is None or selected == alias:
                raw_clip["asset"] = alias
                del raw_clip["asset_id"]
            else:
                refuse(
                    f"canonical timeline clip {index} has conflicting asset and asset_id",
                    path=f"$.clips[{index}]",
                    reason="asset and asset_id name different registry assets",
                    recovery="Keep one registry asset for the clip.",
                )
                continue
        direct_field = next((field for field in ("media_id", "object_id") if field in raw_clip), None)
        if direct_field is None:
            continue
        direct_value = raw_clip.get(direct_field)
        identity = media_identity(direct_value)
        if identity is None:
            refuse(
                f"canonical timeline clip {index} has an invalid {direct_field}",
                path=f"$.clips[{index}].{direct_field}",
                reason="direct media selector must be a non-empty Runtime media identity",
                recovery="Use the exact media id returned by the project Runtime.",
            )
            continue
        selected_asset = raw_clip.get("asset")
        if isinstance(selected_asset, str):
            if _entry_identity(raw_assets.get(selected_asset)) != identity:
                refuse(
                    f"canonical timeline clip {index} has conflicting asset and {direct_field}",
                    path=f"$.clips[{index}]",
                    reason="asset alias and direct media selector resolve to different identities",
                    recovery="Keep one exact Runtime media selection for the clip.",
                )
                continue
        else:
            matches = sorted(assets_by_media.get(identity, ()))
            if matches:
                # Parent and occurrence-local registries may both alias the same
                # digest. Prefer the alias in this clip's occurrence so its
                # type/origin provenance is kept.
                clip_id = raw_clip.get("id")
                namespace = (str(clip_id).rsplit(":", 1)[0] + ":"
                             if isinstance(clip_id, str) and ":" in clip_id else None)
                local = [key for key in matches if namespace is not None and key.startswith(namespace)]
                selected_asset = local[0] if local else matches[0]
            else:
                seed = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
                selected_asset = f"authoring-media-{seed}"
                suffix = 1
                while selected_asset in raw_assets:
                    suffix += 1
                    selected_asset = f"authoring-media-{seed}-{suffix}"
                entry: dict[str, Any] = {"media_id": str(direct_value)}
                if identity.startswith("sha256:"):
                    entry["content_sha256"] = identity.removeprefix("sha256:")
                raw_assets[selected_asset] = entry
                assets_by_media.setdefault(identity, []).append(selected_asset)
        raw_clip["asset"] = selected_asset
        raw_clip.pop("media_id", None)
        raw_clip.pop("object_id", None)
        app = raw_clip.get("app")
        if not isinstance(app, dict):
            app = raw_clip["app"] = {}
        annotation = app.get(READER_PROJECTION_APP_KEY)
        if not isinstance(annotation, dict):
            annotation = app[READER_PROJECTION_APP_KEY] = {}
        annotation["media_selector"] = {
            "field": direct_field, "media_id": str(direct_value), "asset": selected_asset,
        }
    return normalized_config, normalized_registry


def _normalize_legacy_transitions(config: dict[str, Any]) -> None:
    from .legacy_elements import normalize_legacy_transition_id

    clips = config.get("clips")
    if isinstance(clips, list):
        for clip in clips:
            if not isinstance(clip, dict):
                continue
            transition = clip.get("transition")
            if isinstance(transition, str):
                clip["transition"] = normalize_legacy_transition_id(transition)
            elif isinstance(transition, dict):
                # The validator selects id over type, so normalize that same field.
                field = "id" if "id" in transition else "type"
                value = transition.get(field)
                if isinstance(value, str):
                    transition[field] = normalize_legacy_transition_id(value)


def normalize_legacy_reader_fields(
    config: dict[str, Any], registry: dict[str, Any], *, preserve_transition_ids: bool = False,
) -> None:
    """Adapt detached reader copies and leave authored fields for exact comparison."""
    if not preserve_transition_ids:
        _normalize_legacy_transitions(config)

    tracks = config.get("tracks")
    if isinstance(tracks, list):
        for track in tracks:
            track_id = track.get("id") if isinstance(track, dict) else None
            if isinstance(track_id, str) and track_id:
                track.setdefault("label", track_id)

    if "meta" in registry:
        from .validators.meta import validate_meta

        validate_meta(registry["meta"], path="registry.meta")
        del registry["meta"]


def reader_view(config: Mapping[str, Any], registry: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return what render reads from a projection, without importing the renderer.

    Media selectors, legacy transition spelling, editor registry metadata,
    and ``rect`` placement are translated for the strict reader check.
    """
    from .banodoco_schema import EDITOR_ASSET_METADATA_KEYS

    view_config, view_registry = translate_media_selectors(config, registry, strict=False)
    _normalize_legacy_transitions(view_config)
    assets = view_registry.get("assets")
    if isinstance(assets, dict):
        for entry in assets.values():
            if isinstance(entry, dict):
                for key in EDITOR_ASSET_METADATA_KEYS & set(entry):
                    del entry[key]
                entry.pop("media_type", None)
                if entry.get("origin") == "managed-local":
                    entry["origin"] = "opaque-foreign"
    for clip in view_config.get("clips") or []:
        rect = clip.get("rect") if isinstance(clip, dict) else None
        if (isinstance(rect, Mapping) and set(rect) <= {"x", "y", "width", "height"}
                and all(clip.get(key, rect[key]) == rect[key] for key in rect)):
            del clip["rect"]
            clip.update(copy.deepcopy(dict(rect)))
    return view_config, view_registry


def check_reader_projection(config: Mapping[str, Any], registry: Mapping[str, Any]) -> None:
    """Raise ``ReaderProjectionError`` unless render and visualize can open this projection.

    These are the readers' own strict checks: the shared timeline schema,
    the asset registry schema, and that every ``clip.asset`` is registered.
    """
    from . import validate_registry, validate_timeline

    try:
        validate_timeline(copy.deepcopy(dict(config)))
    except Exception as exc:  # noqa: BLE001 - every schema failure is one refusal
        reason = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        raise ReaderProjectionError(
            f"render and visualize cannot open the result: {reason}",
            part="timeline", reason=reason,
        ) from exc
    try:
        validate_registry(copy.deepcopy(dict(registry)))
    except Exception as exc:  # noqa: BLE001
        reason = str(exc).strip().splitlines()[0] if str(exc).strip() else type(exc).__name__
        raise ReaderProjectionError(
            f"render and visualize cannot open the result's asset registry: {reason}",
            part="registry", reason=reason,
        ) from exc
    assets = registry.get("assets") if isinstance(registry, Mapping) else None
    registered = assets if isinstance(assets, Mapping) else {}
    for index, clip in enumerate(config.get("clips") or []):
        if isinstance(clip, Mapping) and isinstance(clip.get("asset"), str) and clip["asset"] not in registered:
            reason = f"clips[{index}] (clip {clip.get('id', '?')!r}) uses asset {clip['asset']!r}, which is not in the registry"
            raise ReaderProjectionError(
                f"render and visualize cannot open the result: {reason}",
                part="registry", reason=reason,
            )


__all__ = [
    "MediaSelectorError",
    "READER_PROJECTION_APP_KEY",
    "RETIRED_LOCATOR_FIELDS",
    "ReaderProjectionError",
    "check_reader_projection",
    "clip_asset_keys",
    "media_identity",
    "prune_unused_invalid_assets",
    "reader_view",
    "translate_media_selectors",
    "used_asset_keys",
]
