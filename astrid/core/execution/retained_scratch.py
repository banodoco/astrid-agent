"""Retained-scratch receipts for the generic pack host.

Extracted from ``generic_host.py`` under the host decomposition
(https://github.com/banodoco/astrid-dev/issues/2324) so the host keeps its
size ratchet while Runtime can still identify retained scratch by attempt.

Runtime identifies retained scratch by attempt from the owned root and this
count. Only this attempt's root is counted: the live evidence budget charges
every retained root of the run, so its total would report earlier attempts
again. The count is taken when the result is published, before the host's own
receipt files are written; the cleanup receipt holds the final count. A root
that cannot be measured counts zero here and the cleanup receipt records that
failure.
"""
from __future__ import annotations

from typing import Any, Mapping


def retained_bytes(host: Any, root: Any, immutable_input_baseline: Mapping[str, Any]) -> int:
    """Measure the scratch one attempt root keeps, excluding immutable inputs."""
    return int(host.execution_policy.evidence_bytes(root, immutable_inputs=immutable_input_baseline))


def published_retained_bytes(
    host: Any, root: Any, immutable_input_baseline: Mapping[str, Any], scratch_disposition: str
) -> int:
    """The retained-byte receipt's count of one attempt root, sent with its terminal result."""
    if scratch_disposition != "retention_pending":
        return 0
    try:
        return retained_bytes(host, root, immutable_input_baseline)
    except Exception:  # noqa: BLE001 - a root that cannot be measured counts zero
        return 0


def with_retained_report(
    host: Any, result: Any, root: Any, immutable_input_baseline: Mapping[str, Any]
) -> Any:
    """Name the owned root and byte count of retained scratch in a failed result."""
    if not isinstance(result, dict):
        return result
    return {
        **result,
        "execution_guards": {
            "scratch_disposition": "retention_pending",
            "cleanup_path": str(root),
            "retained_owner": "generic-pack-host",
            "retained_bytes": published_retained_bytes(
                host, root, immutable_input_baseline, "retention_pending"
            ),
        },
    }


def report_failed_retention(
    host: Any,
    result: Any,
    root: Any,
    immutable_input_baseline: Mapping[str, Any],
    keep_attempt: bool,
    command_cleanup_error: BaseException | None,
    terminal: Mapping[str, Any],
) -> Any:
    """Publish the owned root and byte count of a failing attempt's retained scratch.

    Applied only when nothing else owns the root and the attempt's scratch stays:
    requested retention, an unresolved command scope, or terminal evidence still
    awaiting Runtime. Otherwise the result is returned unchanged.
    """
    if host.attempt_root is None and retains_scratch(keep_attempt, command_cleanup_error, terminal):
        return with_retained_report(host, result, root, immutable_input_baseline)
    return result


def retains_scratch(
    keep_attempt: bool, command_cleanup_error: BaseException | None, terminal: Mapping[str, Any]
) -> bool:
    """Whether a failing attempt's root stays: requested retention, an unresolved
    command scope, or terminal evidence still awaiting Runtime."""
    return (keep_attempt or command_cleanup_error is not None
            or bool(terminal.get("retain_spool")) or bool(terminal.get("evidence_pending")))
