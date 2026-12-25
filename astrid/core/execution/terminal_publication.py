"""Publish the task receipt before releasing a deferred machine lease."""

from __future__ import annotations

from collections.abc import Callable
from threading import Event, Thread
from typing import Any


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
