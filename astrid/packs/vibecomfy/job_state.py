"""Per-job process state for VibeComfy's local execution (Plan 55 LS-15).

An ordinary local run happens in a process of its own, so reaching the process
environment or the process stop handlers directly is invisible. A retained
session (Plan 55 LS-8) serves several jobs in one interpreter, where the same
code would let one job's environment or stop handling reach the next one. This
module makes that state belong to the job that set it:

* :func:`pin_environment` applies one job's overlay and restores every key it
  touched to its exact previous value (removing a key that was absent). The
  pinned VibeComfy reads ``os.environ`` and nothing else, so one job at a time
  holds the overlay: a concurrent job waits for the install it cannot share
  instead of observing foreign values. Re-acquiring inside the same job is a
  nested scope that keeps its own values.
* :func:`install_stop_handlers` installs this job's own stop callables through
  the platform's own installer and restores the previous handlers afterwards.
  A process signal belongs to the process's owner, so a job off the main
  thread is refused rather than silently left without one.

Neither object replaces custody: launch, supervision and fencing stay with the
host's session owner.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Mapping
from typing import Any, Callable

__all__ = ["JobStateError", "install_stop_handlers", "pin_environment"]


class JobStateError(RuntimeError):
    """A job asked for process-wide state it cannot own."""


#: One interpreter, one job's environment overlay at a time. Re-entrant so a
#: job's own nested scopes keep their values; cross-thread so a concurrent job
#: waits for the install it cannot share instead of reading it.
_ENVIRONMENT_LOCK = threading.RLock()


class _EnvironmentPin:
    """One job's process-environment overlay, held for the job and restored."""

    def __init__(self, values: Mapping[str, Any]) -> None:
        self._values = {str(key): str(value) for key, value in values.items()}
        self._previous: dict[str, str | None] = {}
        self._held = False

    def apply(self) -> None:
        _ENVIRONMENT_LOCK.acquire()
        self._held = True
        self._previous = {key: os.environ.get(key) for key in self._values}
        os.environ.update(self._values)

    def restore(self) -> None:
        if not self._held:
            return
        try:
            for key, value in self._previous.items():
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value
        finally:
            self._previous = {}
            self._held = False
            _ENVIRONMENT_LOCK.release()


class _StopHandlers:
    """This job's stop callables, installed for the job and restored after it."""

    def __init__(self, callback: Callable[[int, Any], None]) -> None:
        self._callback = callback
        self._restore: Callable[[], None] | None = None

    def install(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            raise JobStateError("a job's stop handlers belong to the main thread")
        from runtime_protocol import platform

        self._restore = platform.install_stop_handlers(self._callback)

    def restore(self) -> None:
        restore, self._restore = self._restore, None
        if restore is not None:
            restore()


def pin_environment(values: Mapping[str, Any]) -> _EnvironmentPin:
    """The overlay pin for one job's environment *values*; caller applies it."""
    return _EnvironmentPin(values)


def install_stop_handlers(callback: Callable[[int, Any], None]) -> _StopHandlers:
    """The stop-handler token for one job's *callback*; caller installs it."""
    return _StopHandlers(callback)
