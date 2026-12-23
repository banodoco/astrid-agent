"""Shared helpers for the generation and machines CLIs."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any


def _gpu_placement(placement, gpu_types, parser):
    """Choose GPUs for a claim quote."""
    from astrid.core.generation.placement import (
        Placement,
        is_runpod_placement,
        request_from_selector,
    )

    if not gpu_types:
        return placement
    if not is_runpod_placement(placement):
        parser.error("--gpu requires --placement runpod")
    if any(not gpu.strip() for gpu in gpu_types):
        parser.error("--gpu values must be nonempty GPU type names")
    request = request_from_selector(placement)
    kind = request.kind if isinstance(request, Placement) else request["kind"]
    return {"kind": kind, "policy": {"gpu_types": list(gpu_types)}}


def placement_request(selector, approval_ref=None, max_lifetime_s=None):
    """The one placement request ``astrid generate`` submits, with its approval and lifetime.

    A plain selector travels exactly as the caller spelled it, so the public SDK
    resolves ``auto``, ``managed``, a ComfyUI URL or a machine kind itself.
    ``_admit_generation_placement`` admits the mapping only when an approval or a
    declared lifetime rides along: the approval rides beside an explicit machine
    kind, never inside a saved default, and the declared lifetime extends the
    placement policy. Both are checked here, before any Runtime connection is
    opened, so a mistyped approval or bound is a usage error instead of a refused
    paid call.
    """
    if approval_ref is None and max_lifetime_s is None:
        # Nothing rides beside the selector, so forward the caller's own word:
        # the public SDK reads the same spelling the command line documents.
        return selector
    from astrid.core.foundation.hash import validate_digest
    from astrid.core.generation.placement import Placement, request_from_selector

    request = request_from_selector(selector)
    request = request.as_mapping() if isinstance(request, Placement) else dict(request or {})
    if approval_ref is not None:
        if not request.get("kind"):
            raise ValueError("--approval-ref requires an explicit --placement machine kind, not auto")
        validate_digest(approval_ref)
        request["approval_ref"] = approval_ref
    if max_lifetime_s is not None:
        if (isinstance(max_lifetime_s, bool) or not isinstance(max_lifetime_s, (int, float))
                or not math.isfinite(max_lifetime_s) or max_lifetime_s <= 0):
            raise ValueError("--max-lifetime must be a finite positive number of seconds")
        request["policy"] = {**(request.get("policy") or {}), "max_lifetime_s": float(max_lifetime_s)}
    return request or None


def _when(value: Any) -> str:
    if not isinstance(value, (int, float)):
        return "-"
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M")
