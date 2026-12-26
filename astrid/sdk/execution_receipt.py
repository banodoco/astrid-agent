"""One shared execution receipt, content-digest and lifecycle-outcome contract.

An execution reaches its settlement through one of two transports: a rented
machine (:mod:`astrid.core.execution.machine_host`, wrapping RunPod) or a local
job (``astrid generate --placement local`` through
:mod:`astrid.packs.vibecomfy.local_job`).  Each transport keeps its own
implementation, but both must agree on *one* contract for what an execution
produced and how its custody ended, so a breaking schema change fails both
transports or neither.

This module is that contract.  It extends the immutable request identity already
owned by :mod:`astrid.sdk.execution_request` (this receipt names the admitted
request by digest; it never restates it) and adds:

* the content digest of every produced output, in one ``sha256:<hex>`` spelling;
* the lifecycle outcome of the run's custody;
* :func:`normalize_execution_receipt`, the single validator every transport
  calls before it publishes a receipt.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

from .execution_request import ExecutionRequest, normalize_execution_request


EXECUTION_RECEIPT_SCHEMA = "astrid.execution-receipt.v1"
EXECUTION_RECEIPT_SCHEMA_VERSION = 1

#: The one content-digest spelling shared by every execution receipt.
CONTENT_DIGEST_PREFIX = "sha256:"
_CONTENT_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")

#: The transports that may emit this receipt.  An unknown transport is refused
#: before a receipt can be fabricated for it.
RENTED_TRANSPORT = "machine"
LOCAL_TRANSPORT = "local"
EXECUTION_TRANSPORTS = frozenset({RENTED_TRANSPORT, LOCAL_TRANSPORT})

#: The lifecycle outcome of an execution's custody.  Exactly one is recorded per
#: receipt, so a consumer never has to reconcile two verdicts.
SETTLED = "settled"
RELEASED = "released"
RESET_FAILED = "reset_failed"
NOT_FETCHED = "not_fetched"
EXECUTION_LIFECYCLE_OUTCOMES = frozenset({SETTLED, RELEASED, RESET_FAILED, NOT_FETCHED})

#: Outcomes that prove verified outputs were published by this execution.
_PUBLISHED_OUTCOMES = frozenset({SETTLED})
#: Outcomes that prove the execution produced no published output.
_UNPUBLISHED_OUTCOMES = EXECUTION_LIFECYCLE_OUTCOMES - _PUBLISHED_OUTCOMES

_RECEIPT_FIELDS = frozenset(
    {
        "schema",
        "schema_version",
        "request_digest",
        "transport",
        "outcome",
        "task_id",
        "attempt_id",
        "outputs",
    }
)
_OUTPUT_FIELDS = frozenset({"path", "content_digest", "size_bytes"})
_REQUIRED_OUTPUT_FIELDS = frozenset({"path", "content_digest"})


class ExecutionReceiptError(ValueError):
    """An execution receipt was malformed or internally inconsistent."""


def _object(value: Any, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ExecutionReceiptError(f"{field} must be an object")
    return value


def _text(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ExecutionReceiptError(f"{field} must be a non-empty string")
    return value


def _optional_text(value: Any, field: str) -> str | None:
    if value is None:
        return None
    return _text(value, field)


def content_digest(data: bytes) -> str:
    """Return the shared content digest of *data*.

    One spelling, produced by one function, so the rented machine path and the
    local job path cannot disagree about how an output is identified.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise ExecutionReceiptError("content digest requires bytes")
    return CONTENT_DIGEST_PREFIX + hashlib.sha256(bytes(data)).hexdigest()


def content_digest_file(path: str | Path) -> str:
    """Return the content digest of one file's exact bytes."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return CONTENT_DIGEST_PREFIX + digest.hexdigest()


def execution_request_digest(
    request: ExecutionRequest | Mapping[str, Any] | None,
) -> str | None:
    """Return the admitted request identity this receipt binds to.

    ``None`` keeps the existing default/server-selected case: a receipt then
    carries only the task/attempt identity it actually observed.
    """
    normalized = normalize_execution_request(request)
    if normalized is None:
        return None
    encoded = json.dumps(
        normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return CONTENT_DIGEST_PREFIX + hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class ExecutionOutputDigest:
    """One produced output and the digest of its exact bytes.

    ``path`` is the transport's own output identity: the output-root-relative
    posix path every current transport already verifies its bytes against.
    """

    path: str
    content_digest: str
    size_bytes: int | None = None

    def to_dict(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "path": self.path,
            "content_digest": self.content_digest,
        }
        if self.size_bytes is not None:
            value["size_bytes"] = self.size_bytes
        return value


@dataclass(frozen=True)
class ExecutionReceipt:
    """The one receipt both execution transports settle against."""

    transport: str
    outcome: str
    request_digest: str | None = None
    task_id: str | None = None
    attempt_id: str | None = None
    outputs: tuple[ExecutionOutputDigest, ...] = ()
    schema: str = EXECUTION_RECEIPT_SCHEMA
    schema_version: int = EXECUTION_RECEIPT_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "schema_version": self.schema_version,
            "request_digest": self.request_digest,
            "transport": self.transport,
            "outcome": self.outcome,
            "task_id": self.task_id,
            "attempt_id": self.attempt_id,
            "outputs": [output.to_dict() for output in self.outputs],
        }


def _normalize_output(value: Any, index: int) -> ExecutionOutputDigest:
    field = f"execution_receipt.outputs[{index}]"
    raw = _object(value, field)
    unknown = set(raw) - _OUTPUT_FIELDS
    if unknown:
        raise ExecutionReceiptError(
            f"{field} contains unsupported fields: "
            + ", ".join(sorted(str(item) for item in unknown))
        )
    missing = _REQUIRED_OUTPUT_FIELDS - set(raw)
    if missing:
        raise ExecutionReceiptError(
            f"{field} is missing required fields: " + ", ".join(sorted(missing))
        )
    digest = _text(raw["content_digest"], f"{field}.content_digest")
    if _CONTENT_DIGEST.fullmatch(digest) is None:
        raise ExecutionReceiptError(
            f"{field}.content_digest must be a {CONTENT_DIGEST_PREFIX}<64 hex> digest"
        )
    size = raw.get("size_bytes")
    if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 0):
        raise ExecutionReceiptError(f"{field}.size_bytes must be a non-negative integer")
    return ExecutionOutputDigest(
        path=_text(raw["path"], f"{field}.path"),
        content_digest=digest,
        size_bytes=size,
    )


def normalize_execution_receipt(
    value: ExecutionReceipt | Mapping[str, Any],
) -> dict[str, Any]:
    """Validate one receipt and return its deterministic copy.

    This is the single validator both transports call, so a breaking schema
    change fails the rented machine path and the local job path together.
    """
    if isinstance(value, ExecutionReceipt):
        value = value.to_dict()
    raw = _object(value, "execution_receipt")
    unknown = set(raw) - _RECEIPT_FIELDS
    if unknown:
        raise ExecutionReceiptError(
            "execution_receipt contains unsupported fields: "
            + ", ".join(sorted(str(item) for item in unknown))
        )
    missing = _RECEIPT_FIELDS - set(raw)
    if missing:
        raise ExecutionReceiptError(
            "execution_receipt is missing required fields: " + ", ".join(sorted(missing))
        )
    if raw["schema"] != EXECUTION_RECEIPT_SCHEMA:
        raise ExecutionReceiptError(
            f"execution_receipt.schema must be {EXECUTION_RECEIPT_SCHEMA!r}"
        )
    if raw["schema_version"] != EXECUTION_RECEIPT_SCHEMA_VERSION:
        raise ExecutionReceiptError(
            f"execution_receipt.schema_version must be {EXECUTION_RECEIPT_SCHEMA_VERSION}"
        )
    transport = _text(raw["transport"], "execution_receipt.transport")
    if transport not in EXECUTION_TRANSPORTS:
        raise ExecutionReceiptError(
            "execution_receipt.transport is unsupported: " + transport
        )
    outcome = _text(raw["outcome"], "execution_receipt.outcome")
    if outcome not in EXECUTION_LIFECYCLE_OUTCOMES:
        raise ExecutionReceiptError(
            "execution_receipt.outcome is unsupported: " + outcome
        )
    request_digest = raw["request_digest"]
    if request_digest is not None:
        request_digest = _text(request_digest, "execution_receipt.request_digest")
        if _CONTENT_DIGEST.fullmatch(request_digest) is None:
            raise ExecutionReceiptError(
                "execution_receipt.request_digest must be a "
                f"{CONTENT_DIGEST_PREFIX}<64 hex> digest"
            )
    task_id = _optional_text(raw["task_id"], "execution_receipt.task_id")
    attempt_id = _optional_text(raw["attempt_id"], "execution_receipt.attempt_id")
    if request_digest is None and task_id is None:
        raise ExecutionReceiptError(
            "execution_receipt must identify its execution with request_digest or task_id"
        )
    outputs_raw = raw["outputs"]
    if not isinstance(outputs_raw, (list, tuple)):
        raise ExecutionReceiptError("execution_receipt.outputs must be a list")
    outputs = tuple(_normalize_output(entry, index) for index, entry in enumerate(outputs_raw))
    seen: set[str] = set()
    for output in outputs:
        if output.path in seen:
            raise ExecutionReceiptError(
                "execution_receipt.outputs repeats an output: " + output.path
            )
        seen.add(output.path)
    if outcome in _PUBLISHED_OUTCOMES and not outputs:
        raise ExecutionReceiptError(
            f"execution_receipt.outcome {outcome!r} requires at least one verified output"
        )
    if outcome in _UNPUBLISHED_OUTCOMES and outputs:
        raise ExecutionReceiptError(
            f"execution_receipt.outcome {outcome!r} cannot carry published outputs"
        )
    return ExecutionReceipt(
        transport=transport,
        outcome=outcome,
        request_digest=request_digest,
        task_id=task_id,
        attempt_id=attempt_id,
        outputs=outputs,
    ).to_dict()


def output_digests_from_files(
    files: Mapping[str, str | Path],
) -> tuple[ExecutionOutputDigest, ...]:
    """Digest the exact bytes of a verified ``{identity: local path}`` inventory."""
    result: list[ExecutionOutputDigest] = []
    for name in sorted(str(key) for key in files):
        path = Path(files[name])
        result.append(
            ExecutionOutputDigest(
                path=name,
                content_digest=content_digest_file(path),
                size_bytes=path.stat().st_size,
            )
        )
    return tuple(result)


def output_digests_from_manifest(
    manifest: Mapping[str, Any],
) -> tuple[ExecutionOutputDigest, ...]:
    """Adopt the content digests a universal result manifest declares.

    A transport whose producing run already verified these bytes against their
    declarations at its store boundary records the declarations here instead of
    reading every output a second time on the warm path. The local job is that
    transport: its run re-hashes each published output through
    :func:`astrid.core._shared.result_manifest.validate_result_manifest` when it
    settles, then moves those same bytes into the caller's output root, so the
    manifest is the run's own witness. Only the manifest is read; a declaration
    that is absent or malformed is refused, and the composed receipt still
    passes the one shared :func:`normalize_execution_receipt`.
    """
    rows = _object(manifest, "result_manifest").get("outputs")
    if not isinstance(rows, (list, tuple)) or not rows:
        raise ExecutionReceiptError("result manifest declares no outputs")
    result: list[ExecutionOutputDigest] = []
    for index, value in enumerate(rows):
        field = f"result_manifest.outputs[{index}]"
        row = _object(value, field)
        relative = _text(row.get("path"), f"{field}.path")
        if Path(relative).is_absolute() or ".." in Path(relative).parts:
            raise ExecutionReceiptError(f"{field}.path must be output-root relative")
        declared = row.get("content_hash")
        if declared is None:
            raise ExecutionReceiptError(f"{field} must declare content_hash")
        digest = _text(declared, f"{field}.content_hash")
        if not digest.startswith(CONTENT_DIGEST_PREFIX):
            digest = CONTENT_DIGEST_PREFIX + digest
        result.append(
            ExecutionOutputDigest(
                path=relative,
                content_digest=digest,
                size_bytes=row.get("bytes"),
            )
        )
    return tuple(result)


def build_execution_receipt(
    request: ExecutionRequest | Mapping[str, Any] | None = None,
    *,
    transport: str,
    outcome: str,
    files: Mapping[str, str | Path] | None = None,
    outputs: Sequence[ExecutionOutputDigest | Mapping[str, Any]] | None = None,
    task_id: str | None = None,
    attempt_id: str | None = None,
    request_digest: str | None = None,
) -> dict[str, Any]:
    """Compose one receipt from verified outputs and validate it once.

    Exactly one output description is accepted: ``files`` for a transport that
    verified a ``{identity: local path}`` inventory, or ``outputs`` for a
    transport that already holds content digests.  The composed receipt always
    passes through :func:`normalize_execution_receipt`.
    """
    if files is not None and outputs is not None:
        raise ExecutionReceiptError("execution receipt accepts files or outputs, not both")
    if files is not None:
        outputs = output_digests_from_files(files)
    if outputs is None:
        outputs = ()
    if request_digest is None:
        request_digest = execution_request_digest(request)
    return normalize_execution_receipt(
        ExecutionReceipt(
            transport=transport,
            outcome=outcome,
            request_digest=request_digest,
            task_id=task_id,
            attempt_id=attempt_id,
            outputs=tuple(outputs),
        )
    )


__all__ = [
    "CONTENT_DIGEST_PREFIX",
    "EXECUTION_LIFECYCLE_OUTCOMES",
    "EXECUTION_RECEIPT_SCHEMA",
    "EXECUTION_RECEIPT_SCHEMA_VERSION",
    "EXECUTION_TRANSPORTS",
    "ExecutionOutputDigest",
    "ExecutionReceipt",
    "ExecutionReceiptError",
    "LOCAL_TRANSPORT",
    "NOT_FETCHED",
    "RELEASED",
    "RENTED_TRANSPORT",
    "RESET_FAILED",
    "SETTLED",
    "build_execution_receipt",
    "content_digest",
    "content_digest_file",
    "execution_request_digest",
    "normalize_execution_receipt",
    "output_digests_from_files",
    "output_digests_from_manifest",
]
