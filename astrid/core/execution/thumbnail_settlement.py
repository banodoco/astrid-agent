"""Derive the Runtime-owned thumbnails one attempt appends to its generation outputs.

The host appends these auxiliaries after ``_typed_outputs`` so the creative output ordinals,
selectors and primary flags stay untouched; Runtime validates each source digest and attaches the
thumbnail to its generation during settlement.  Keeping the derivation beside the execution host
rather than inside it holds the host's size budget flat while the thumbnail policy evolves.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Mapping, Sequence

from astrid.core.execution.host_naming import _settlement_media_type
from astrid.core.execution.thumbnails import (
    THUMBNAIL_RECIPE_VERSION,
    ThumbnailError,
    extract_thumbnail,
    is_visual_media_type,
)


def _next_thumbnail_ordinal(outputs: Sequence[Mapping[str, Any]]) -> int:
    """Continue the manifest's ordinal sequence so thumbnails never reuse one.

    Runtime identifies every managed output association by
    (output_port, group_key, variant_key, ordinal).  A thumbnail has no generation selector, so its
    association identity is its ordinal and Runtime defaults variant_key to that ordinal.  When a
    workflow emits several visual results, every thumbnail must therefore carry its own ordinal or
    they collapse onto the single "thumbnail"/default/0/0 association and Runtime rejects the
    settlement.
    """
    return max(
        (
            output["ordinal"]
            for output in outputs
            if isinstance(output.get("ordinal"), int)
            and not isinstance(output.get("ordinal"), bool)
        ),
        default=-1,
    ) + 1


def generation_thumbnail_outputs(
    outputs: Sequence[Mapping[str, Any]],
    *,
    attempt_root: Path,
    task_data: Mapping[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Derive Runtime-owned thumbnails for visual generation outputs.

    Thumbnails are host-side auxiliary outputs.  They are deliberately appended after
    ``_typed_outputs`` so the creative output ordinals, selectors, and primary flags remain
    untouched.  Runtime validates the source digest and attaches the thumbnail to the corresponding
    generation during settlement.
    """
    from astrid.core.execution.generic_host import (
        _collected_log_roots,
        _storage_tree_bytes,
        _task_storage_limits,
    )

    expected_effect = task_data.get("expected_effect")
    if not isinstance(expected_effect, Mapping) or expected_effect.get("effect_type") not in {
        "generation.publish_v1",
        "generation.create_with_variant",
        "generation.variant.append",
    }:
        return [], []

    output_root = (attempt_root / "outputs").resolve()
    output_root.mkdir(parents=True, exist_ok=True)
    occupied_filenames = {
        Path(str(output.get("filename") or "")).name
        for output in outputs
        if output.get("filename")
    }
    thumbnails: list[dict[str, Any]] = []
    diagnostics: list[dict[str, str]] = []
    thumbnails_by_digest: dict[str, dict[str, Any]] = {}
    creative_digests = {
        output.get("digest")
        for output in outputs
        if output.get("role", "result") == "result"
        and isinstance(output.get("digest"), str)
    }
    storage_estimate = _task_storage_limits(task_data)
    thumbnail_index = 0
    next_ordinal = _next_thumbnail_ordinal(outputs)
    for output in outputs:
        if output.get("role", "result") != "result":
            continue
        media_type = _settlement_media_type(output)
        if not is_visual_media_type(media_type):
            continue
        source_object_id = output.get("digest")
        source_path = output.get("path")
        if (
            not isinstance(source_object_id, str)
            or not source_object_id.startswith("sha256:")
            or len(source_object_id) != 71
            or not isinstance(source_path, str)
        ):
            continue

        while True:
            filename = f"thumbnail-{thumbnail_index:04d}.jpg"
            thumbnail_index += 1
            if filename not in occupied_filenames and not (output_root / filename).exists():
                occupied_filenames.add(filename)
                break
        destination = output_root / filename
        try:
            result = extract_thumbnail(
                Path(source_path),
                destination,
                media_type,
            )
        except (ThumbnailError, OSError, ValueError, SyntaxError) as exc:
            # A thumbnail is an enhancement.  A decoder or ffmpeg failure
            # must never discard the successfully harvested creative file.
            destination.unlink(missing_ok=True)
            if len(diagnostics) < 16:
                diagnostics.append(
                    {
                        "code": "thumbnail_extraction_failed",
                        "message": str(exc)[:240],
                        "source_object_id": source_object_id,
                        "media_type": media_type[:120],
                        "action": "inspect the source media and thumbnail decoder",
                    }
                )
            continue

        thumbnail_digest = "sha256:" + hashlib.sha256(destination.read_bytes()).hexdigest()
        # Runtime rejects two managed outputs with the same digest within
        # one settlement.  A thumbnail equal to its creative source adds
        # no information, so omit this optional auxiliary entirely.
        if thumbnail_digest in creative_digests:
            destination.unlink(missing_ok=True)
            continue
        existing = thumbnails_by_digest.get(thumbnail_digest)
        if existing is not None:
            source_object_ids = existing["provenance"]["thumbnail"]["source_object_ids"]
            if source_object_id not in source_object_ids:
                source_object_ids.append(source_object_id)
            destination.unlink(missing_ok=True)
            continue

        # Thumbnail extraction is optional.  Do not turn a successful
        # creative publication into an output-budget failure just because
        # its enhancement would exceed the already-admitted envelope.
        if storage_estimate is not None:
            output_bytes = _storage_tree_bytes(
                output_root, excluded_roots=_collected_log_roots(output_root, attempt_root)
            )
            if output_bytes > int(storage_estimate["output_bytes"]):
                destination.unlink(missing_ok=True)
                continue

        ordinal = next_ordinal
        next_ordinal += 1
        descriptor = {
            "name": "thumbnail",
            "output_port": "thumbnail",
            "ordinal": ordinal,
            "path": str(result.path),
            "filename": result.path.name,
            "artifact_type": "image/jpeg",
            "media_type": "image/jpeg",
            "size": result.path.stat().st_size,
            "digest": thumbnail_digest,
            "role": "thumbnail",
            "durability": "durable",
            "provenance": {
                "thumbnail": {
                    "source_object_ids": [source_object_id],
                    "recipe_version": THUMBNAIL_RECIPE_VERSION,
                }
            },
        }
        thumbnails.append(descriptor)
        thumbnails_by_digest[thumbnail_digest] = descriptor
    return thumbnails, diagnostics
