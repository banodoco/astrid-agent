"""Plan 25 RT1. Prepare and stage one approved render for an optional destination.

A managed render names an optional *destination* — where the render runs —
independently of the renderer *selector*: the renderer owns how frames are
produced, and the destination only says where they run. Omitting the
destination keeps today's local behaviour; ``local`` and ``rented`` are the
supported choices, and anything else is refused with the supported list.

This module resolves that destination, captures the approved worker image and
the closed asset list from the frozen snapshot, and stages one attempt-local
render plan. The transport itself stays host-owned: nothing here contacts a
provider, opens a project database, or reads a caller path. The staged plan is
a pure attempt-artifact writer, exactly like
``materialize_managed_render_snapshot``.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from astrid.pack_api import write_json_atomic

RENDER_CAPABILITY = "rendering.render"
DEFAULT_RENDER_DESTINATION = "local"
RENDER_DESTINATIONS = ("local", "rented")

# The rented render worker runs the same approved, digest-pinned base image the
# retained RunPod worker was validated on (Plan 34 live validation,
# banodoco/astrid-dev#260). The host owns the deployment; the plan only records
# which approved image the rented destination binds to.
APPROVED_RENTED_RENDER_IMAGE = (
    "runpod/base@sha256:820c605eaaa276de20a0d77993fb0846d54e180efff5de67d46341ed399b5a7f"
)

# What each destination can run. The local destination keeps the full renderer
# toolchain, including the alpha ProRes 4444/PCM mux. The approved rented image
# publishes opaque MP4, so an alpha-stamped layer stays local. A request that
# needs a feature outside its destination's set is refused before any transfer.
_LOCAL_RENDER_FEATURES = frozenset({"render", "encode", "audio", "remotion", "alpha"})
_RENTED_RENDER_FEATURES = frozenset({"render", "encode", "audio", "remotion"})
_DESTINATION_FEATURES = {
    "local": _LOCAL_RENDER_FEATURES,
    "rented": _RENTED_RENDER_FEATURES,
}


class RenderDestinationRefused(ValueError):
    """An actionable, JSON-safe refusal for one render destination."""

    def __init__(self, message: str, *, path: str, reason: str, recovery: str) -> None:
        super().__init__(message)
        self.details = {"path": path, "reason": reason, "recovery": recovery}


def resolve_render_destination(value: Any) -> str:
    """Normalize the optional destination; omission keeps the local default."""
    if value in (None, ""):
        return DEFAULT_RENDER_DESTINATION
    if not isinstance(value, str):
        raise RenderDestinationRefused(
            "render destination must be a string",
            path="$.destination",
            reason="destination is not a string",
            recovery="Pass destination=local or destination=rented, or omit it.",
        )
    normalized = value.strip().lower()
    if normalized not in RENDER_DESTINATIONS:
        raise RenderDestinationRefused(
            f"unsupported render destination {value!r}; supported destinations: "
            + ", ".join(RENDER_DESTINATIONS),
            path="$.destination",
            reason="destination is not a supported render destination",
            recovery="Choose one of: " + ", ".join(RENDER_DESTINATIONS) + ".",
        )
    return normalized


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _required_features(config: Mapping[str, Any]) -> tuple[str, ...]:
    """The render features one frozen config needs, independent of destination."""
    features = {"render", "encode"}
    clips = config.get("clips")
    if any(
        isinstance(clip, Mapping) and clip.get("clipType") == "audio"
        for clip in (clips if isinstance(clips, (list, tuple)) else ())
    ):
        features.add("audio")
    metadata = config.get("metadata")
    layer = metadata.get("astrid_layer") if isinstance(metadata, Mapping) else None
    if isinstance(layer, Mapping) and layer.get("alpha") is True:
        features.add("alpha")
    from astrid.core.rendering.routing import remotion_routing_reasons

    if remotion_routing_reasons(config):
        features.add("remotion")
    return tuple(sorted(features))


def _asset_rows(snapshot: Any) -> tuple[dict[str, str], ...]:
    """The digest-pinned, closed asset list the frozen snapshot admits.

    Every registry entry must carry an admitted media identity and content
    digest, and every clip must reference a listed asset. The list is closed:
    nothing outside it may leave the device.
    """
    registry = snapshot.registry if isinstance(snapshot.registry, Mapping) else {}
    assets = registry.get("assets")
    registered = assets if isinstance(assets, Mapping) else {}
    config = snapshot.config if isinstance(snapshot.config, Mapping) else {}
    clips = config.get("clips")
    missing = sorted(
        {
            str(clip.get("asset"))
            for clip in (clips if isinstance(clips, (list, tuple)) else ())
            if isinstance(clip, Mapping)
            and isinstance(clip.get("asset"), str)
            and clip.get("asset") not in registered
        }
    )
    if missing:
        raise RenderDestinationRefused(
            f"canonical timeline {snapshot.timeline_slug!r} is not renderable: "
            "clips reference missing registry asset id(s): " + ", ".join(missing),
            path="$.timeline.registry.assets",
            reason="a clip references an asset the frozen registry does not admit",
            recovery="Add the missing asset to the frozen timeline registry, then retry.",
        )
    rows: list[dict[str, str]] = []
    for key in sorted(registered, key=str):
        entry = registered[key]
        media_id = entry.get("object_id") or entry.get("media_id") if isinstance(entry, Mapping) else None
        digest = entry.get("content_sha256") if isinstance(entry, Mapping) else None
        if (
            not isinstance(media_id, str)
            or not media_id.strip()
            or not isinstance(digest, str)
            or not digest.strip()
        ):
            raise RenderDestinationRefused(
                f"canonical timeline {snapshot.timeline_slug!r} is not renderable: "
                f"registry asset {key!r} has no admitted media identity and content digest",
                path=f"$.timeline.registry.assets.{key}",
                reason="a registry asset is not digest-pinned",
                recovery="Re-admit the asset through the runtime media surface, then retry.",
            )
        rows.append({"key": str(key), "media_id": media_id, "content_sha256": digest})
    return tuple(rows)


def _pins(snapshot: Any) -> dict[str, Any]:
    """The immutable identity one staged render binds to, as exact JSON."""
    authority = snapshot.authority()
    return {
        "project_id": authority["project_id"],
        "timeline_id": authority["timeline_id"],
        "config_version": authority["config_version"],
        "parent_revision_id": authority.get("parent_revision_id") or authority["head_event_id"],
        "parent_content_digest": authority.get("parent_content_digest")
        or ("sha256:" + str(authority["head_hash"]).removeprefix("sha256:")),
        "config_hash": authority["config_hash"],
        "registry_hash": authority["registry_hash"],
    }


@dataclass(frozen=True, slots=True)
class RemoteRenderPlan:
    """One approved render: destination, approved image and closed asset list."""

    destination: str
    renderer: str | None
    image: str | None
    features: tuple[str, ...]
    assets: tuple[dict[str, str], ...]
    pins: Mapping[str, Any]
    plan_digest: str

    def envelope(self) -> dict[str, Any]:
        """The JSON-safe plan the host stages and transports."""
        return {
            "capability_id": RENDER_CAPABILITY,
            "destination": self.destination,
            "renderer": self.renderer,
            "image": self.image,
            "features": list(self.features),
            "assets": [dict(row) for row in self.assets],
            "pins": dict(self.pins),
            "plan_digest": self.plan_digest,
        }


def prepare_remote_render(
    snapshot: Any, *, destination: Any = None, selector: Any = None
) -> RemoteRenderPlan:
    """Capture one approved render from a frozen snapshot.

    ``destination`` is the caller's optional placement; ``selector`` is the
    caller's optional renderer. They are independent: the destination never
    chooses the renderer, and an unsupported combination is refused here,
    before any transfer or spend.
    """
    resolved = resolve_render_destination(destination)
    supported = _DESTINATION_FEATURES[resolved]
    config = snapshot.config if isinstance(snapshot.config, Mapping) else {}
    required = _required_features(config)
    unsupported = [feature for feature in required if feature not in supported]
    if unsupported:
        raise RenderDestinationRefused(
            f"destination {resolved!r} cannot render this timeline; unsupported feature(s): "
            + ", ".join(unsupported),
            path="$.destination",
            reason="the destination does not support a required render feature",
            recovery=(
                "Render locally, or choose a destination that supports: "
                + ", ".join(sorted(supported))
                + "."
            ),
        )
    renderer = selector.strip() if isinstance(selector, str) and selector.strip() else None
    image = APPROVED_RENTED_RENDER_IMAGE if resolved == "rented" else None
    assets = _asset_rows(snapshot)
    pins = _pins(snapshot)
    body = {
        "capability_id": RENDER_CAPABILITY,
        "destination": resolved,
        "renderer": renderer,
        "image": image,
        "features": list(required),
        "assets": [dict(row) for row in assets],
        "pins": pins,
    }
    return RemoteRenderPlan(
        destination=resolved,
        renderer=renderer,
        image=image,
        features=required,
        assets=assets,
        pins=pins,
        plan_digest=_digest(body),
    )


def preview_remote_render(
    snapshot: Any, *, destination: Any = None, selector: Any = None
) -> dict[str, Any]:
    """The JSON-safe preview of one managed render's destination plan."""
    return prepare_remote_render(snapshot, destination=destination, selector=selector).envelope()


def verify_remote_render_pins(plan: RemoteRenderPlan, snapshot: Any) -> None:
    """Refuse a plan whose frozen pins no longer match the snapshot."""
    current = _pins(snapshot)
    if dict(current) != dict(plan.pins):
        changed = sorted(key for key in current if current.get(key) != plan.pins.get(key))
        raise RenderDestinationRefused(
            "frozen render pins changed since the plan was prepared: " + ", ".join(changed),
            path="$.timeline_authority",
            reason="the frozen snapshot pins were altered",
            recovery="Re-resolve the timeline snapshot and prepare the render plan again.",
        )


def stage_remote_render(
    attempt_root: Path, plan: RemoteRenderPlan, *, snapshot: Any = None
) -> Path:
    """Write one attempt-local render plan beneath the assigned attempt.

    A pure attempt-artifact writer: it never derives a path from a project slug
    or a project root, opens no project database and reads no caller path. The
    host owns the transport that consumes this plan.
    """
    if snapshot is not None:
        verify_remote_render_pins(plan, snapshot)
    destination = (
        Path(attempt_root).resolve() / "managed-render" / plan.plan_digest.removeprefix("sha256:")
    )
    destination.mkdir(parents=True, exist_ok=True)
    path = destination / "render-plan.json"
    write_json_atomic(path, plan.envelope())
    return path


__all__ = [
    "APPROVED_RENTED_RENDER_IMAGE",
    "DEFAULT_RENDER_DESTINATION",
    "RENDER_CAPABILITY",
    "RENDER_DESTINATIONS",
    "RemoteRenderPlan",
    "RenderDestinationRefused",
    "prepare_remote_render",
    "preview_remote_render",
    "resolve_render_destination",
    "stage_remote_render",
    "verify_remote_render_pins",
]
