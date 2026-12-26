"""Export one plain still frame of a managed media item into a NEW media item.

``astrid media frame <media> --project P --at T`` reads one project media
item on its own clock (no timeline placement needed), extracts the picture
at ``T`` seconds, imports the result through the same ``import_file`` path
as ``astrid media import``, and records provenance as a ``derived_from``
relation from the new media to the source. The source is never modified.

A still image's frame is the image itself (re-encoded losslessly as PNG).
A video frame is extracted with ffmpeg at native resolution. ``dry_run``
validates the time without importing anything.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import shutil
import subprocess
import tempfile
from fractions import Fraction
from pathlib import Path
from typing import Any

from astrid.core.media import MediaProbeError, ffprobe_metadata_strict
from astrid.core.media_crop import _kind_for, _open_still
from astrid.sdk.contracts import DomainResult, ErrorObject
from astrid.sdk.exceptions import ServiceError

_MAX_RELATION_PAGES = 100


def parse_at(text: str) -> float:
    """Parse ``T`` seconds into the source; must be finite and at least 0."""
    try:
        at = float(str(text).strip())
    except ValueError as exc:
        raise ValueError("at must be a number of seconds") from exc
    if not math.isfinite(at) or at < 0:
        raise ValueError("at must be 0 or more seconds")
    return at


def _failure(code: str, message: str, key: str = "", **details: Any) -> DomainResult[Any]:
    return DomainResult.failure(ErrorObject(code, message, dict(details)), idempotency_key=key)


def _default_key(project: str, metadata: dict[str, Any]) -> str:
    raw = json.dumps({"project": project, "metadata": metadata}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def extract_video_frame(src: Path, dst: Path, *, at: float) -> None:
    """Write the frame at ``at`` seconds of ``src`` to ``dst`` as a PNG."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is required to extract a frame and was not found")
    args = [
        "ffmpeg", "-nostdin", "-v", "error", "-y",
        "-ss", f"{at:.3f}", "-i", str(src),
        "-frames:v", "1", str(dst),
    ]
    proc = subprocess.run(args, capture_output=True, text=True, timeout=3600)
    if proc.returncode != 0 or not dst.is_file() or dst.stat().st_size == 0:
        detail = (proc.stderr or "").strip()[-400:]
        raise RuntimeError(f"ffmpeg failed to extract a frame: {detail}")


def _still_png(data: bytes) -> tuple[bytes, tuple[int, int]]:
    image, icc = _open_still(data)
    out = io.BytesIO()
    image.save(out, format="PNG", icc_profile=icc)
    return out.getvalue(), image.size


def _identical_relation_exists(client: Any, project: str, from_object_id: str, to_object_id: str,
                               metadata: dict[str, Any]) -> bool:
    cursor: str | None = None
    for _ in range(_MAX_RELATION_PAGES):
        page = client.media.list_relations(project, cursor=cursor, limit=200)
        if not page.ok or not isinstance(page.data, dict):
            return False
        for row in page.data.get("items") or []:
            existing = row.get("metadata") or {}
            if (row.get("from_object_id") == from_object_id and row.get("to_object_id") == to_object_id
                    and row.get("kind") == "derived_from"
                    and existing.get("operation") == "frame"
                    and existing.get("at") == metadata["at"]
                    and existing.get("source_digest") == metadata["source_digest"]):
                return True
        cursor = page.data.get("next_cursor")
        if not cursor:
            return False
    return False


def _import_with_provenance(
    client: Any, *, project: str, source_object_id: str, source_digest: str, at: float,
    payload: bytes, stem: str, idempotency_key: str | None, extra: dict[str, Any],
) -> DomainResult[Any]:
    metadata = {"operation": "frame", "source_object_id": source_object_id,
                "source_digest": source_digest, "at": at, **extra}
    key = idempotency_key or _default_key(project, metadata)
    with tempfile.TemporaryDirectory(prefix="astrid-frame-") as tmp:
        out_path = Path(tmp) / f"{stem}-frame.png"
        out_path.write_bytes(payload)
        imported = client.media.import_file(project=project, path=out_path, realm="managed_local",
                                            idempotency_key=key)
        if not imported.ok:
            return imported
    media = dict(imported.data) if isinstance(imported.data, dict) else {"result": imported.data}
    new_object_id = media.get("object_id")
    if not isinstance(new_object_id, str):
        return _failure("protocol_error", "imported frame has no object_id", key, media=media)
    related = client.media.relate(project, from_object_id=new_object_id, to_object_id=source_object_id,
                                  kind="derived_from", metadata=metadata, idempotency_key=key)
    result: dict[str, Any] = {"at": at, "source": {"object_id": source_object_id, "digest": source_digest},
                              "media": media, "provenance": metadata}
    if related.ok:
        result["provenance_recorded"] = "new"
        return DomainResult.success(result, idempotency_key="")
    if _identical_relation_exists(client, project, new_object_id, source_object_id, metadata):
        result["provenance_recorded"] = "existing"
        return DomainResult.success(result, idempotency_key="")
    error = related.error
    reason = error.message if error is not None else "no error detail"
    return _failure(error.code if error is not None else "protocol_error",
                    f"frame was imported as {new_object_id} but its provenance could not be recorded. "
                    f"Re-run with --idempotency-key {key} to record it. Reason: {reason}",
                    key, imported_object_id=new_object_id, idempotency_key=key)


def frame_media(
    client: Any,
    *,
    project: str,
    ref: str,
    at: float,
    dry_run: bool = False,
    idempotency_key: str | None = None,
) -> DomainResult[Any]:
    """Export the frame at ``at`` seconds of one project media item as a new still."""
    if project is None:
        return _failure("validation_error", "media frame requires a project", idempotency_key or "", field="project")
    if not math.isfinite(at) or at < 0:
        return _failure("validation_error", "at must be 0 or more seconds", idempotency_key or "", field="at")
    shown = client.media.show(project, ref)
    if not shown.ok or not isinstance(shown.data, dict):
        return shown
    source = shown.data
    source_object_id = source.get("object_id")
    source_digest = source.get("digest")
    filename = str(source.get("filename") or source.get("stored_filename") or ref)
    if not isinstance(source_object_id, str) or not isinstance(source_digest, str):
        return _failure("protocol_error", "media row lacks object_id or digest", idempotency_key or "")
    kind = _kind_for(str(source.get("media_type") or ""), filename)
    if kind is None:
        return _failure("unsupported_operation", "frame supports still images and video only",
                        idempotency_key or "", media_type=source.get("media_type"))
    try:
        data = client.media.read_bytes(source_object_id)
    except (ServiceError, OSError) as exc:
        return _failure("unavailable", f"media bytes are unavailable: {exc}", idempotency_key or "")
    try:
        if kind == "image":
            payload, (width, height) = _still_png(data)
            result: dict[str, Any] = {
                "dry_run": dry_run, "kind": kind, "at": at,
                "source": {"object_id": source_object_id, "digest": source_digest},
                "output": {"width": width, "height": height},
            }
            if dry_run:
                return DomainResult.success(result, idempotency_key="")
            imported = _import_with_provenance(
                client, project=project, source_object_id=source_object_id,
                source_digest=source_digest, at=at, payload=payload,
                stem=Path(filename).stem, idempotency_key=idempotency_key, extra={},
            )
            if not imported.ok:
                return imported
            result.update(imported.data if isinstance(imported.data, dict) else {})
            return DomainResult.success(result, idempotency_key="")
        suffix = Path(filename).suffix.lower() or ".mp4"
        with tempfile.TemporaryDirectory(prefix="astrid-frame-") as tmp:
            workdir = Path(tmp)
            src = workdir / f"source{suffix}"
            src.write_bytes(data)
            probe = ffprobe_metadata_strict(src)
            if probe.duration_seconds is not None and at >= probe.duration_seconds:
                raise ValueError(f"at {at} is past the video duration {probe.duration_seconds:.3f} s")
            extra: dict[str, Any] = {}
            bounds: dict[str, Any] = {"at": at}
            if probe.width is not None and probe.height is not None:
                bounds.update({"width": probe.width, "height": probe.height})
            if probe.fps_rational is not None:
                fps = Fraction(*probe.fps_rational)
                bounds.update({"frame": round(at * fps), "fps": [fps.numerator, fps.denominator]})
            if probe.duration_seconds is not None:
                bounds["duration"] = probe.duration_seconds
            result = {
                "dry_run": dry_run, "kind": kind, "at": at,
                "source": {"object_id": source_object_id, "digest": source_digest},
                "bounds": bounds,
            }
            if probe.width is not None and probe.height is not None:
                result["output"] = {"width": probe.width, "height": probe.height}
            if dry_run:
                return DomainResult.success(result, idempotency_key="")
            out = workdir / f"{Path(filename).stem}-frame.png"
            extract_video_frame(src, out, at=at)
            if "frame" in bounds:
                extra["frame"] = bounds["frame"]
            imported = _import_with_provenance(
                client, project=project, source_object_id=source_object_id,
                source_digest=source_digest, at=at, payload=out.read_bytes(),
                stem=Path(filename).stem, idempotency_key=idempotency_key, extra=extra,
            )
            if not imported.ok:
                return imported
            result.update(imported.data if isinstance(imported.data, dict) else {})
            result["bounds"] = bounds
            return DomainResult.success(result, idempotency_key="")
    except (ValueError, MediaProbeError) as exc:
        return _failure("validation_error", str(exc), idempotency_key or "")
    except RuntimeError as exc:
        return _failure("unavailable", str(exc), idempotency_key or "")


__all__ = ["extract_video_frame", "frame_media", "parse_at"]
