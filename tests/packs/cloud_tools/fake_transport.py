"""Offline in-memory provider double for the cloud_tools lifecycle (Plan 133, M1).

Deterministic and credential-free: no network, no SDK. Each submitted
call follows a scripted sequence of states; every ``status`` poll takes
one step along the script until the terminal state, which then absorbs
all further polls, cancels and driver actions. Test drivers ``expire``
and ``fail`` force a terminal outcome from any non-terminal state.

Scripts are consumed in submission order; submissions beyond the given
scripts use ``default_script``. A script may repeat a non-terminal
state to model several polls spent there. ``timeout_seconds`` on a
request is recorded data only: deadline expiry is modelled by an
``EXPIRED`` script step or the ``expire`` driver, never by a clock.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field

from astrid.packs.cloud_tools.transport import (
    CallHandle,
    CallNotReadyError,
    CallNotSucceededError,
    CallRequest,
    CallResult,
    CallState,
    CallStatus,
    UnknownCallError,
)

DEFAULT_SCRIPT: tuple[CallState, ...] = (
    CallState.QUEUED,
    CallState.RUNNING,
    CallState.SUCCEEDED,
)

_RANK = {
    CallState.ACCEPTED: 0,
    CallState.QUEUED: 1,
    CallState.RUNNING: 2,
    CallState.SUCCEEDED: 3,
    CallState.FAILED: 3,
    CallState.CANCELLED: 3,
    CallState.EXPIRED: 3,
}


def _validate_script(script: Sequence[CallState]) -> tuple[CallState, ...]:
    states = tuple(script)
    if not states:
        raise ValueError("script must not be empty")
    if not states[-1].is_terminal:
        raise ValueError(f"script must end in a terminal state, got {states[-1].value}")
    if any(state.is_terminal for state in states[:-1]):
        raise ValueError("only the last script state may be terminal")
    ranks = [_RANK[state] for state in states]
    if any(later < earlier for earlier, later in zip(ranks, ranks[1:])):
        raise ValueError(f"script states must not go backwards, got {[s.value for s in states]}")
    return states


@dataclass
class _Record:
    call_id: str
    request: CallRequest
    script: tuple[CallState, ...]
    state: CallState = CallState.ACCEPTED
    error: str | None = None
    step: int = 0
    polls: int = 0


@dataclass
class FakeTransport:
    scripts: Iterable[Sequence[CallState]] = ()
    default_script: Sequence[CallState] = DEFAULT_SCRIPT
    error: str = "fake failure"
    result_payload: bytes | None = None
    submissions: list[CallRequest] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._scripts = iter([_validate_script(script) for script in self.scripts])
        self._default_script = _validate_script(self.default_script)
        self._records: dict[str, _Record] = {}
        self._counter = 0

    # -- transport interface ---------------------------------------------

    def submit(self, request: CallRequest) -> CallHandle:
        self._counter += 1
        call_id = f"fake-call-{self._counter:04d}"
        script = next(self._scripts, self._default_script)
        self._records[call_id] = _Record(call_id=call_id, request=request, script=script)
        self.submissions.append(request)
        return CallHandle(call_id=call_id, state=CallState.ACCEPTED, job_id=request.job_id)

    def status(self, call_id: str) -> CallStatus:
        record = self._record(call_id)
        record.polls += 1
        if record.state.is_terminal:
            return self._snapshot(record)
        if record.step < len(record.script):
            record.state = record.script[record.step]
            record.step += 1
            if record.state is CallState.FAILED and record.error is None:
                record.error = self.error
        return self._snapshot(record)

    def cancel(self, call_id: str) -> CallStatus:
        record = self._record(call_id)
        if not record.state.is_terminal:
            record.state = CallState.CANCELLED
        return self._snapshot(record)

    def fetch(self, call_id: str) -> CallResult:
        record = self._record(call_id)
        if record.state is CallState.SUCCEEDED:
            payload = (
                self.result_payload
                if self.result_payload is not None
                else b"fake-result:" + call_id.encode() + b":" + record.request.payload
            )
            return CallResult.of(call_id, payload)
        if not record.state.is_terminal:
            raise CallNotReadyError(call_id, record.state)
        raise CallNotSucceededError(call_id, record.state, record.error)

    # -- test drivers and observations ------------------------------------

    def expire(self, call_id: str) -> CallStatus:
        record = self._record(call_id)
        if not record.state.is_terminal:
            record.state = CallState.EXPIRED
        return self._snapshot(record)

    def fail(self, call_id: str, error: str = "fake failure") -> CallStatus:
        record = self._record(call_id)
        if not record.state.is_terminal:
            record.state = CallState.FAILED
            record.error = error
        return self._snapshot(record)

    def poll_count(self, call_id: str) -> int:
        return self._record(call_id).polls

    # -- internals ---------------------------------------------------------

    def _record(self, call_id: str) -> _Record:
        try:
            return self._records[call_id]
        except KeyError:
            raise UnknownCallError(call_id) from None

    @staticmethod
    def _snapshot(record: _Record) -> CallStatus:
        return CallStatus(
            call_id=record.call_id,
            state=record.state,
            error=record.error if record.state is CallState.FAILED else None,
        )
