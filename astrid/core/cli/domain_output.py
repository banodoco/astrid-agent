"""Shared product CLI output layer.

One exact JSON envelope renderer for the stable SDK envelope plus concise
human output, stable exit codes, and no domain semantics. Every product
family handler (plan steps 25-29) renders through this module so JSON
output, human output, and process exit codes stay aligned with the frozen
SDK envelope (``docs/contracts/platform-contract.md``) and the explicit
product registry (``astrid/core/cli/domain_product.py``).

Stable exit codes (documented in product help, :func:`print_result`):

- ``EXIT_OK`` (0) — the command succeeded (envelope ``ok`` true).
- ``EXIT_FAILURE`` (1) — the command failed with a typed SDK error
  (envelope ``ok`` false; human mode prints the error to stderr).
- ``EXIT_USAGE`` (2) — command-line usage/parse errors (argparse's
  conventional exit code; argparse raises ``SystemExit(2)``).

The JSON renderer is the **only** JSON emitter for product envelopes: it
prints exactly the five envelope keys (``ok``/``data``/``error``/
``receipt``/``idempotency_key``) in canonical form, so a product command
under ``--json`` always emits one exact envelope object.
"""

from __future__ import annotations

import builtins
import json
import sys
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, TextIO

from astrid.core.receipts.canonical import canonical_json
from astrid.sdk.contracts import DomainResult, ErrorObject

__all__ = [
    "EXIT_FAILURE",
    "EXIT_OK",
    "EXIT_USAGE",
    "DomainResult",
    "ErrorObject",
    "envelope_dict",
    "exit_code",
    "print_result",
    "render_envelope_json",
    "render_human",
]

EXIT_OK = 0
"""Command succeeded (envelope ``ok`` true)."""

EXIT_FAILURE = 1
"""Command failed with a typed SDK error (envelope ``ok`` false)."""

EXIT_USAGE = 2
"""Command-line usage/parse error (argparse's conventional exit code)."""

class _OutputScope:
    """A shared, revocable reference, including in copied contexts."""

    def __init__(self, stream: TextIO | None):
        self.stream = stream

    @property
    def pending(self):
        return getattr(self.stream, "pending", None)


_output_stream: ContextVar[_OutputScope | None] = ContextVar(
    "astrid_product_output_stream", default=None
)


@contextmanager
def output_stream_scope(stream: TextIO | None):
    """Route product success and JSON output to *stream* for this dispatch."""
    scope = _OutputScope(stream)
    token = _output_stream.set(scope)
    try:
        yield
    finally:
        scope.stream = None
        _output_stream.reset(token)


def cli_print(
    *values: object,
    sep: str | None = " ",
    end: str | None = "\n",
    file: TextIO | None = None,
    flush: bool = False,
) -> None:
    """``print`` for product handlers, honoring a dispatch-scoped stdout sink."""
    stream = file
    if stream is None:
        scope = _output_stream.get()
        stream = scope.stream if scope is not None else None
    builtins.print(*values, sep=sep, end=end, file=stream, flush=flush)


def envelope_dict(result: object) -> dict[str, Any]:
    """Normalize *result* to the exact five-key SDK envelope mapping.

    Accepts a :class:`DomainResult` or a plain mapping with exactly the
    five frozen envelope keys; anything else (or a mapping with extra or
    missing keys) raises ``ValueError`` so a wire-shape drift can never be
    rendered silently.
    """
    if isinstance(result, DomainResult):
        return result.as_dict()
    if isinstance(result, Mapping):
        # Validate the shape through the contract types: exactly five
        # keys, a frozen error object on failures, a read-only receipt.
        return DomainResult.from_dict(dict(result)).as_dict()
    raise ValueError(
        "product output accepts only DomainResult or a plain envelope "
        f"mapping, got {type(result).__name__}"
    )


def render_envelope_json(result: object) -> str:
    """Render *result* as the exact canonical JSON SDK envelope.

    This is the one JSON renderer for product envelopes: the output is
    always a single JSON object with exactly the five frozen keys, in
    canonical (semantic) form, so ``--json`` consumers can parse it
    deterministically.
    """
    return canonical_json(envelope_dict(result))


_TERMINAL_STATES = frozenset({"completed", "succeeded", "failed", "cancelled", "canceled", "expired"})
_LOG_TAIL_KEYS = ("log_tail", "log", "tail", "last_log_lines")
_LOG_TAIL_LINE_LIMIT = 200


def _parse_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _duration_text(seconds: int) -> str:
    hours, remainder = divmod(max(0, seconds), 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def _log_tail_lines(source: Mapping[str, Any]) -> list[str]:
    for key in _LOG_TAIL_KEYS:
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            whole = value
        elif isinstance(value, (list, tuple)):
            parts = [str(item) for item in value if str(item).strip()]
            if not parts:
                continue
            whole = "\n".join(parts)
        else:
            continue
        # Redact the whole log before splitting: per-line redaction can
        # never see a multi-line PEM block, so its body lines would leak.
        from astrid.core._shared.log_redaction import redact_log

        lines = [line for line in redact_log(whole).splitlines() if line.strip()]
        if lines:
            return [
                line[:_LOG_TAIL_LINE_LIMIT] + "…" if len(line) > _LOG_TAIL_LINE_LIMIT else line
                for line in lines[-5:]
            ]
    return []


def _identity_summary(data: object) -> str:
    """Render useful record summaries without exposing the SDK envelope."""
    if data is None:
        return "ok"
    if isinstance(data, list):
        # Cursor-paged list results use ``[rows, cursor]``. Keep every row
        # visible; callers already bound human task/run lists at the parser.
        rows = data[0] if len(data) == 2 and isinstance(data[0], list) else data
        if not rows:
            return "0 results"
        if all(isinstance(row, Mapping) for row in rows):
            lines = [f"{len(rows)} result(s)"]
            fields = ("id", "task_id", "run_id", "capability", "capability_id", "status", "state", "created_at", "started_at", "title", "name")
            for row in rows:
                label = next((str(row[key]) for key in ("task_id", "run_id", "id", "timeline_id") if row.get(key)), "")
                details = [f"{key}={row[key]}" for key in fields if key in row and row[key] not in (None, "") and key not in {"id", "task_id", "run_id"}]
                lines.append("  " + "  ".join(part for part in (label, *details) if part))
            return "\n".join(lines)
        return f"{len(rows)} result(s)"
    if isinstance(data, dict):
        identity = None
        for key in (
            "slug",
            "media_id",
            "timeline_id",
            "task_id",
            "run_id",
            "reference_id",
            "shot_id",
            "id",
        ):
            value = data.get(key)
            if isinstance(value, str) and value:
                identity = f"{key}: {value}"
                break
        # Selection/current project responses wrap the identity under
        # ``project`` while retaining additional preference metadata.
        nested_project = data.get("project")
        if isinstance(nested_project, Mapping):
            identity = _identity_summary(nested_project)
        lines = []
        preferred = ("status", "state", "capability", "capability_id", "created_at", "started_at", "completed_at", "duration_seconds", "project_id", "timeline_id", "revision_id", "run_id", "task_id", "local_path", "handle", "mime_type", "size_bytes", "availability")
        for key in preferred:
            value = data.get(key)
            if value is not None and not isinstance(value, (dict, list)):
                lines.append(f"{key.replace('_', ' ')}: {value}")
        progress = data.get("progress")
        if not isinstance(progress, Mapping):
            result_map = data.get("result")
            progress = result_map.get("progress") if isinstance(result_map, Mapping) else None
        progress_map = progress if isinstance(progress, Mapping) else {}
        # Phase, elapsed and log-tail lines are task observations; this
        # renderer is shared by every domain, so other records (projects,
        # media, timelines) must not grow a meaningless elapsed line.
        is_task_record = bool(data.get("task_id") or data.get("capability_id"))
        state = str(data.get("state") or data.get("status") or "").lower()
        phase = data.get("phase") or progress_map.get("phase")
        phase_shown = is_task_record and isinstance(phase, str) and bool(phase) and phase != state
        if phase_shown:
            from astrid.core._shared.log_redaction import redact_log

            redacted_phase = redact_log(phase).rstrip("\n")
            lines.append(f"phase: {redacted_phase}")
        if is_task_record and state and state not in _TERMINAL_STATES:
            started = _parse_timestamp(data.get("started_at")) or _parse_timestamp(data.get("created_at"))
            if started is not None:
                elapsed = int((datetime.now(timezone.utc) - started).total_seconds())
                lines.append(f"elapsed: {_duration_text(elapsed)}")
        tail = (_log_tail_lines(progress_map) or _log_tail_lines(data)) if is_task_record else []
        if tail:
            lines.append("log tail:")
            lines.extend("  " + line for line in tail)
        for key in ("progress", "summary", "counts"):
            value = data.get(key)
            if isinstance(value, Mapping):
                lines.extend(
                    f"{key} {name}: {item}"
                    for name, item in value.items()
                    if not isinstance(item, (dict, list))
                    and not (key == "progress" and (name in _LOG_TAIL_KEYS or (name == "phase" and phase_shown)))
                )
        preview = data.get("preview")
        if isinstance(preview, Mapping) and isinstance(preview.get("text"), str):
            text = preview["text"].strip()
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
            if parsed is not None:
                text = json.dumps(parsed, ensure_ascii=False, indent=2)
            if text:
                lines.append("report:")
                lines.extend("  " + line for line in text[:1800].splitlines()[:18])
                if len(text) > 1800 or len(text.splitlines()) > 18:
                    lines.append("  … (preview truncated)")
        for key in ("events", "evidence", "children", "outputs"):
            value = data.get(key)
            if isinstance(value, list) and value:
                lines.append(f"{key}: {len(value)}")
                for row in value[:8]:
                    if isinstance(row, Mapping):
                        summary = ", ".join(f"{name}={row[name]}" for name in ("event_type", "kind", "status", "state", "task_id", "handle", "output_port") if row.get(name) is not None)
                        if summary:
                            lines.append(f"  {summary}")
                if len(value) > 8:
                    lines.append(f"  … {len(value) - 8} more")
        return "\n".join(([identity] if identity else []) + lines) if identity or lines else "ok"
    return str(data)


def render_human(result: object, *, human_renderer: Callable[[object], str] | None = None) -> str:
    """Render *result* as a concise human-readable summary.

    Success lines name the object identity and summarize useful rows/details;
    failure lines render the frozen error object as ``error <code>:
    <message>``. Human output never leaks receipt internals beyond the
    receipt id, and never prints raw data blobs.
    """
    if human_renderer is not None:
        return human_renderer(result)
    envelope = envelope_dict(result)
    if envelope["ok"]:
        line = _identity_summary(envelope["data"])
        receipt = envelope.get("receipt")
        if isinstance(receipt, Mapping) and receipt.get("receipt_id"):
            line = f"{line} (receipt {receipt['receipt_id']})"
        return line
    error = envelope.get("error")
    if isinstance(error, Mapping):
        return f"error {error.get('code', 'unknown')}: {error.get('message', '')}"
    return "error"


def exit_code(result: object) -> int:
    """Return the stable product exit code for *result*."""
    return EXIT_OK if envelope_dict(result)["ok"] else EXIT_FAILURE


def print_result(
    result: object,
    *,
    as_json: bool = False,
    stream: TextIO | None = None,
    human_renderer: Callable[[object], str] | None = None,
) -> int:
    """Print *result* and return its stable exit code.

    In JSON mode the exact envelope is printed to stdout regardless of
    outcome (scripts parse the envelope; the exit code carries the
    failure). In human mode success prints to stdout and failures print
    the ``error <code>: <message>`` line to stderr, matching the
    conventional operator experience. An optional success-only human renderer
    receives the complete result envelope; JSON output and typed failure
    rendering remain unchanged.
    """
    scope = _output_stream.get()
    scoped_stream = scope.stream if scope is not None else None
    out = (
        stream
        if stream is not None
        else (scoped_stream if scoped_stream is not None else sys.stdout)
    )
    # An explicitly supplied stream retains the historical all-output behavior
    # used by embedders and tests. A dispatch-scoped output sink owns stdout;
    # human failures continue to use stderr.
    err = sys.stderr if stream is None else stream
    if as_json:
        print(render_envelope_json(result), file=out)
        return exit_code(result)
    envelope = envelope_dict(result)
    if envelope["ok"]:
        print(render_human(result, human_renderer=human_renderer), file=out)
        return EXIT_OK
    print(render_human(result), file=err)
    return EXIT_FAILURE
