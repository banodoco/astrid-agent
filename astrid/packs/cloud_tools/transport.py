"""Pack-local per-call transport interface (Plan 133, M1).

A provider transports one approved job as one remote call. Unlike the
retained-machine (lease) shape, there is nothing to claim or release:
``submit`` returns the provider's call ID immediately, and that ID is
the durable identity a caller keeps to reattach after a restart.

Lifecycle::

    accepted -> queued -> running -> succeeded | failed | cancelled | expired

``accepted`` means the provider took the submission and returned an
ID. ``expired`` means the provider deadline passed before completion;
no result will arrive, and it is distinct from ``cancelled`` (the
caller asked and the provider confirmed) and from ``failed`` (the
function ran and reported an error). Terminal states are absorbing:
once reached, a call never changes state again. Cancelling a call
that is already terminal is a no-op that returns its current status,
so cancellation racing completion is safe to issue.

``fetch`` returns a result only for a ``succeeded`` call. Status,
cancel and fetch on an unknown call ID raise ``UnknownCallError``;
a transport must never fabricate a state for an ID it does not hold.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable


class CallState(StrEnum):
    ACCEPTED = "accepted"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_STATES


TERMINAL_STATES = frozenset(
    {CallState.SUCCEEDED, CallState.FAILED, CallState.CANCELLED, CallState.EXPIRED}
)
NON_TERMINAL_STATES = frozenset(
    {CallState.ACCEPTED, CallState.QUEUED, CallState.RUNNING}
)


@dataclass(frozen=True)
class CallRequest:
    """One approved job handed to the provider.

    ``payload`` is opaque to the transport. ``timeout_seconds`` is
    the provider-side deadline after which an unfinished call expires.
    """

    job_id: str
    target: str
    payload: bytes = b""
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class CallHandle:
    """Return value of ``submit``: the durable remote identity."""

    call_id: str
    state: CallState
    job_id: str


@dataclass(frozen=True)
class CallStatus:
    call_id: str
    state: CallState
    error: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.state.is_terminal


@dataclass(frozen=True)
class CallResult:
    call_id: str
    payload: bytes
    sha256: str

    @classmethod
    def of(cls, call_id: str, payload: bytes) -> "CallResult":
        return cls(call_id=call_id, payload=payload, sha256=hashlib.sha256(payload).hexdigest())


class TransportError(RuntimeError):
    """Base class for transport refusals."""


class UnknownCallError(TransportError, LookupError):
    """The transport holds no call with this ID."""

    def __init__(self, call_id: str):
        super().__init__(f"unknown call id: {call_id}")
        self.call_id = call_id


class CallNotReadyError(TransportError):
    """Fetch was asked for a result before the call reached a terminal state."""

    def __init__(self, call_id: str, state: CallState):
        super().__init__(f"call {call_id} has no result while {state.value}")
        self.call_id = call_id
        self.state = state


class CallNotSucceededError(TransportError):
    """Fetch was asked for a result from a call that ended without one."""

    def __init__(self, call_id: str, state: CallState, error: str | None = None):
        super().__init__(f"call {call_id} ended {state.value} without a result")
        self.call_id = call_id
        self.state = state
        self.error = error


@runtime_checkable
class CallTransport(Protocol):
    """The per-call surface a provider adapter implements."""

    def submit(self, request: CallRequest) -> CallHandle: ...

    def status(self, call_id: str) -> CallStatus: ...

    def cancel(self, call_id: str) -> CallStatus: ...

    def fetch(self, call_id: str) -> CallResult: ...


def wait_for_terminal(
    transport: CallTransport, call_id: str, *, max_polls: int = 100
) -> CallStatus:
    """Poll ``status`` until the call is terminal; raise ``TimeoutError`` otherwise."""
    for _ in range(max_polls):
        status = transport.status(call_id)
        if status.is_terminal:
            return status
    raise TimeoutError(f"call {call_id} not terminal after {max_polls} polls")
