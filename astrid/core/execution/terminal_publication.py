"""Custody of a terminal publication: the task receipt and its refusals.

Two concerns of one boundary live here. ``publish_before_cleanup`` keeps the
deferred machine lease until the task receipt is published. ``RefusalCustody``
classifies coded Runtime answers to a frozen terminal publication, bounds how
many refusals are tolerated, and cedes one fenced failure once the bound is
exhausted (RS1.3b). A transport fault is never a Runtime refusal.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from threading import Event, Thread
from typing import Any

from astrid.core.contracts.errors import AstridError

# The generated Runtime client raises a coded error only for an answer it
# received; its transport faults carry one of these codes, and a host-side
# failure carries none at all. Neither is a Runtime verdict.
RUNTIME_TRANSPORT_FAULT_CODES = frozenset({"transport_error", "transport_timeout"})

# A refused terminal publication is a Runtime verdict, not an outage: replaying
# it can never settle the attempt. After this many refusals the reconcile loop
# cedes one fenced failure carrying the Runtime's own reason.
TERMINAL_RECONCILE_MAX_REFUSALS = 5


def runtime_authority_refusal(error: BaseException, *, operation: str) -> str | None:
    """Only a typed refusal of this authority is a lifecycle verdict."""
    from .generic_host import HostLeaseLost

    if isinstance(error, HostLeaseLost):
        return str(error)
    operation = getattr(error, "runtime_operation", operation)
    code = getattr(error, "code", None)
    if code in {"lease_fenced", "unauthorized", "forbidden"} or (
            code == "not_found" and operation in {"task", "heartbeat", "settle", "fail"}):
        return f"Runtime refused {operation}: {code}"
    return None


def runtime_publication_refusal(error: BaseException, *, operation: str) -> str | None:
    """Name a Runtime answer that refused the operation, never a transport fault.

    A coded error is the Runtime refusing this exact request. An unanswered or
    unreadable RPC keeps the existing custody and replay behaviour instead.
    """
    code = getattr(error, "code", None)
    if not isinstance(code, str) or not code or code in RUNTIME_TRANSPORT_FAULT_CODES:
        return None
    status = getattr(error, "status", None)
    suffix = f" (HTTP {status})" if isinstance(status, int) and status > 0 else ""
    return f"Runtime refused {operation} with {code}{suffix}"


class RefusalCustody:
    """Own bounded refusal custody for one attempt's frozen terminal publication."""

    def __init__(self, terminal: dict[str, Any], record_lease_diagnostic,
                 handoff_settlement_call, fail, task_data: dict[str, Any],
                 lease_token: str, attempt_id: str, fence: int) -> None:
        self._terminal = terminal
        self._record = record_lease_diagnostic
        self._handoff = handoff_settlement_call
        self._fail = fail
        self._data = task_data
        self._lease_token = lease_token
        self._attempt_id = attempt_id
        self._fence = fence
        self.refusals = 0

    def record_authority_refusal(self, error: BaseException, *, operation: str = "task") -> bool:
        """Record a typed authority refusal as this attempt's lifecycle verdict."""
        if runtime_authority_refusal(error, operation=operation) is None:
            return False
        from .generic_host import HostLeaseLost

        reason = runtime_authority_refusal(error, operation="settle")
        self._record("publication_refused", error=error, verdict="lease_lost")
        self._terminal.update(recorded=True, status="failed", settled=False, retain_spool=True,
                              error=HostLeaseLost(reason), disposition="authority_refused")
        self._terminal.pop("publication_pending", None)
        self._terminal.pop("evidence_pending", None)
        return True

    def note_refusal(self, error: BaseException) -> bool:
        """Count one coded Runtime refusal; True once the bound is exhausted and ceded."""
        refusal = runtime_publication_refusal(error, operation="task")
        if refusal is None:
            return False
        self.refusals += 1
        if self.refusals < TERMINAL_RECONCILE_MAX_REFUSALS:
            return False
        self._cede(refusal, error, self.refusals)
        return True

    def _cede(self, code: str, error: BaseException, refusals: int) -> None:
        """Surface a bounded Runtime refusal as this attempt's terminal verdict.

        The Runtime answered and refused the frozen terminal publication, so
        replaying it can never settle this attempt. One fenced, evidence-free
        failure carries the Runtime's own reason as that verdict; the spool
        stays as its recovery evidence, and a lost ACK is recorded instead of
        re-entering the refusal it just bounded.
        """
        reason = (f"Runtime refused terminal publication after {refusals} attempts: "
                  f"{code}: {error}")
        self._record("publication_refused", error=error, verdict="publication_refused")
        self._terminal.setdefault("evidence_warnings", []).append(reason)
        self._terminal["reconciliation_warning"] = reason
        self._terminal.update(status="failed", settled=False, retain_spool=True,
                              error=AstridError(reason, code=code),
                              disposition="publication_refused")
        try:
            response = self._handoff(self._fail, str(self._data["id"]), self._lease_token, reason,
                                     retryable=False, attempt_id=self._attempt_id, fence=self._fence,
                                     structured_error={"code": "reconciliation_required"})
        except Exception as exc:  # noqa: BLE001 - the recorded reason is the verdict
            self._terminal["reporting_error"] = exc
        else:
            self._terminal["completion"] = response
        self._terminal["recorded"] = True
        print(f"generic host: ceded refused terminal publication for {self._data['id']}: {code}",
              file=sys.stderr, flush=True)


def publish_before_cleanup(
    write_result: Callable[[dict[str, Any]], None],
    terminal: dict[str, Any],
    pump_stop: Event,
    pump_thread: Thread,
    cleanup_errors: list[str],
) -> None:
    """Retry a failed receipt once in minimal form and always settle the lease."""
    # Publish terminal evidence before any release/cleanup can stall.
    try:
        try:
            write_result(terminal)
        except BaseException:  # noqa: BLE001 - attempt the minimal receipt even on cancellation
            terminal.update(minimal=True, write_attempted=False)
            write_result(terminal)
    finally:
        if terminal.get("recorded"):
            pump_stop.set()
            pump_thread.join(timeout=2)
        finalize_machine = terminal.pop("machine_finalizer", None)
        if finalize_machine is not None:
            try:
                # The provider releases instead of reusing the machine
                # when terminal publication is still unconfirmed.
                finalize_machine(bool(terminal.get("recorded")))
            except Exception as exc:  # noqa: BLE001 - provider cleanup must not mask the published result
                cleanup_errors.append(f"machine cleanup: {type(exc).__name__}")
