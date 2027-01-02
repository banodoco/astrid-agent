"""Ad hoc generation scripts: one immutable snapshot, one bound request, one publication intent.

A script is read exactly once into :class:`ScriptSnapshot`. Everything that follows
(code consent, the paid approval's request digest, the publication intent and the
bytes the isolated runner executes) derives from that snapshot, so the file on disk
can change or vanish after admission without changing what is approved or run.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import stat
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from astrid.core.foundation.hash import canonical_json_digest
from astrid.core.generation.backends.vertex import (
    VERTEX_GENERATE_CONTENT_OPERATION,
    resolve_vertex_location,
    resolve_vertex_project,
    vertex_destination_for_location,
    vertex_script_price_ceiling_usd_micros,
)
from astrid.core.generation.placement import script_code_consent_token, script_request_sha256

SCRIPT_PROVENANCE_SOURCE = "ad_hoc_script"
SCRIPT_CAPABILITY_ID = "generation.generate_script"
SCRIPT_OUTPUT_PORT = "generated_images"
MAX_SCRIPT_BYTES = 262_144
SUPPORTED_SCRIPT_PROVIDERS = ("vertex",)

_STDIN_LABEL = "<stdin>"


@dataclass(frozen=True)
class ScriptSnapshot:
    """The exact bytes of one script, named by their digest."""

    source_label: str
    source_bytes: bytes = field(repr=False)
    script_sha256: str
    code_consent_token: str
    size_bytes: int


def _read_stdin(stdin: Any, max_bytes: int) -> bytes:
    stream = stdin if stdin is not None else sys.stdin
    stream = getattr(stream, "buffer", stream)
    limit = max_bytes + 1
    data = stream.read(limit)
    if isinstance(data, str):
        data = data.encode("utf-8")
    elif isinstance(data, (bytearray, memoryview)):
        data = bytes(data)
    if not isinstance(data, bytes):
        raise ValueError("script stdin must be a text or binary stream")
    return data


def _read_regular_file(path: Path, max_bytes: int) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError as exc:
        raise ValueError(f"cannot read script {path}: {exc.strerror or exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"script {path} is not a regular file")
        if info.st_size > max_bytes:
            raise ValueError(f"script {path} is {info.st_size} bytes; the limit is {max_bytes}")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read(max_bytes + 1)
    except OSError as exc:
        raise ValueError(f"cannot read script {path}: {exc.strerror or exc}") from exc
    finally:
        os.close(fd)


def snapshot_script(source: str | Path, *, stdin: Any = None, max_bytes: int = MAX_SCRIPT_BYTES) -> ScriptSnapshot:
    """Read ``source`` (a path, or ``-`` for stdin) once and validate it as a generation script."""
    if str(source) == "-":
        label, data = _STDIN_LABEL, _read_stdin(stdin, max_bytes)
    else:
        path = Path(source).expanduser()
        label, data = str(path), _read_regular_file(path, max_bytes)
    if not data:
        raise ValueError("script is empty")
    if len(data) > max_bytes:
        raise ValueError(f"script exceeds {max_bytes} bytes")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("script must be valid UTF-8") from exc
    try:
        tree = ast.parse(text, filename=label)
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise ValueError(f"script is not valid Python: {exc}") from exc
    if not any(isinstance(node, ast.FunctionDef) and node.name == "generate" for node in tree.body):
        raise ValueError("script must define a top-level generate(job, post, out) function")
    digest = hashlib.sha256(data).hexdigest()
    return ScriptSnapshot(
        source_label=label, source_bytes=data, script_sha256=digest,
        code_consent_token=script_code_consent_token(digest), size_bytes=len(data),
    )


def script_provider_binding(provider: str, destination: str) -> str:
    """The digest an approval binds to the provider and the host it may reach."""
    return canonical_json_digest({
        "kind": "generate_script_provider", "provider": provider, "destination": destination})


@dataclass(frozen=True)
class ScriptGenerationSpec:
    """One fully bound script generation request."""

    script_snapshot: ScriptSnapshot
    provider: str
    model: str
    prompt: str
    params: Mapping[str, Any]
    max_calls: int
    placement: str
    destination: str
    location: str
    vertex_project: str
    estimated_cost_usd_micros: int
    approval_ref: str | None
    consent: tuple[str, ...]
    operation: str = VERTEX_GENERATE_CONTENT_OPERATION
    modality: str = "image"
    request_sha256: str = ""
    provider_binding: str = ""


def _non_empty(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def build_script_generation_spec(
    *,
    script: str | Path | ScriptSnapshot,
    provider: str = "vertex",
    model: str,
    prompt: str = "",
    params: Mapping[str, Any] | None = None,
    max_calls: int = 1,
    placement: str = "machine",
    location: str | None = None,
    vertex_project: str | None = None,
    approval_ref: str | None = None,
    consent: Iterable[str] = (),
    modality: str = "image",
    stdin: Any = None,
) -> ScriptGenerationSpec:
    """Validate a script request and bind it to its snapshot, provider destination and digest."""
    if provider not in SUPPORTED_SCRIPT_PROVIDERS:
        raise ValueError(
            f"unsupported script provider {provider!r}; supported: {', '.join(SUPPORTED_SCRIPT_PROVIDERS)}")
    _non_empty(model, "model")
    _non_empty(placement, "placement")
    if not isinstance(prompt, str):
        raise ValueError("prompt must be a string")
    if type(max_calls) is not int or max_calls < 1:
        raise ValueError("max_calls must be a positive integer")
    if params is None:
        params = {}
    if not isinstance(params, Mapping):
        raise ValueError("params must be a JSON object")
    try:
        bound_params = json.loads(json.dumps(dict(params), allow_nan=False))
    except (TypeError, ValueError, RecursionError) as exc:
        raise ValueError(f"params must be JSON-serializable: {exc}") from exc
    if vertex_project is not None:
        _non_empty(vertex_project, "vertex_project")
    if approval_ref is not None:
        _non_empty(approval_ref, "approval_ref")
    tokens = (consent,) if isinstance(consent, str) else tuple(consent)
    if not all(isinstance(token, str) for token in tokens):
        raise ValueError("consent must be a list of strings")
    resolved_project = resolve_vertex_project(explicit=vertex_project)
    resolved_location = resolve_vertex_location(explicit=location)
    destination = vertex_destination_for_location(resolved_location)
    operation = VERTEX_GENERATE_CONTENT_OPERATION
    # Unpriced models and any max_calls other than 1 fail closed before a snapshot is even read.
    estimated_cost = vertex_script_price_ceiling_usd_micros(
        model=model, operation=operation, max_calls=max_calls)
    snapshot = script if isinstance(script, ScriptSnapshot) else snapshot_script(script, stdin=stdin)
    return ScriptGenerationSpec(
        script_snapshot=snapshot, provider=provider, model=model, prompt=prompt, params=bound_params,
        max_calls=max_calls, placement=placement, destination=destination, location=resolved_location,
        vertex_project=resolved_project, estimated_cost_usd_micros=estimated_cost,
        approval_ref=approval_ref, consent=tokens, operation=operation, modality=modality,
        request_sha256=script_request_sha256(
            script_sha256=snapshot.script_sha256, provider=provider, model=model, destination=destination,
            vertex_project=resolved_project, location=resolved_location, operation=operation,
            estimated_cost_usd_micros=estimated_cost, max_calls=max_calls, prompt=prompt,
            params=bound_params, placement=placement, modality=modality),
        provider_binding=script_provider_binding(provider, destination),
    )


def build_script_generation_intent(spec: ScriptGenerationSpec) -> dict[str, Any]:
    """The publication intent for one script run: a single required ``main-0`` output.

    The script digest rides in intent metadata provenance only; managed-output
    provenance stays the host's.
    """
    return {
        "version": 1,
        "modality": spec.modality,
        "partial_success_policy": "reject",
        "groups": [{"group_key": "main", "selectors": [
            {"selector": "main-0", "ordinal": 0, "variant_key": "original", "required": True}]}],
        "metadata": {
            "model": spec.model,
            "provider": spec.provider,
            "prompt": spec.prompt,
            "params": dict(spec.params),
            "max_calls": spec.max_calls,
            "destination": spec.destination,
            "vertex_project": spec.vertex_project,
            "location": spec.location,
            "operation": spec.operation,
            "estimated_cost_usd_micros": spec.estimated_cost_usd_micros,
            "provenance": {
                "source": SCRIPT_PROVENANCE_SOURCE,
                "script_sha256": spec.script_snapshot.script_sha256,
            },
        },
    }

