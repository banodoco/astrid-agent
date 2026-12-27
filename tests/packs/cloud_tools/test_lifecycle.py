"""Call lifecycle through the offline provider double (Plan 133, M1).

Covers accepted, queued, running, failed, cancelled, expired and
successful calls with no network and no credentials.
"""

from __future__ import annotations

import hashlib
import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from fake_transport import FakeTransport  # noqa: E402

from astrid.packs.cloud_tools.transport import (  # noqa: E402
    CallNotReadyError,
    CallNotSucceededError,
    CallRequest,
    CallState,
    CallTransport,
    UnknownCallError,
    wait_for_terminal,
)

QUEUED = CallState.QUEUED
RUNNING = CallState.RUNNING
SUCCEEDED = CallState.SUCCEEDED
FAILED = CallState.FAILED
CANCELLED = CallState.CANCELLED
EXPIRED = CallState.EXPIRED


def _request(job_id: str = "job-1", payload: bytes = b"payload") -> CallRequest:
    return CallRequest(job_id=job_id, target="app::function", payload=payload)


def test_fake_transport_satisfies_call_transport() -> None:
    assert isinstance(FakeTransport(), CallTransport)


def test_submit_returns_accepted_handle_with_unique_ids() -> None:
    transport = FakeTransport()
    first = transport.submit(_request("job-1"))
    second = transport.submit(_request("job-2"))

    assert first.state is CallState.ACCEPTED
    assert first.job_id == "job-1"
    assert second.job_id == "job-2"
    assert first.call_id != second.call_id
    assert [request.job_id for request in transport.submissions] == ["job-1", "job-2"]


def test_accepted_queued_running_succeeded_then_fetch() -> None:
    transport = FakeTransport()
    handle = transport.submit(_request(payload=b"input-bytes"))

    states = [handle.state]
    states.append(transport.status(handle.call_id).state)
    states.append(transport.status(handle.call_id).state)
    final = transport.status(handle.call_id)
    states.append(final.state)

    assert states == [CallState.ACCEPTED, QUEUED, RUNNING, SUCCEEDED]
    assert final.is_terminal

    result = transport.fetch(handle.call_id)
    assert result.payload == b"fake-result:" + handle.call_id.encode() + b":input-bytes"
    assert result.sha256 == hashlib.sha256(result.payload).hexdigest()


def test_wait_for_terminal_drives_success() -> None:
    transport = FakeTransport()
    handle = transport.submit(_request())

    status = wait_for_terminal(transport, handle.call_id, max_polls=10)

    assert status.state is SUCCEEDED
    assert transport.poll_count(handle.call_id) == 3


def test_wait_for_terminal_times_out_before_completion() -> None:
    transport = FakeTransport()
    handle = transport.submit(_request())

    with pytest.raises(TimeoutError):
        wait_for_terminal(transport, handle.call_id, max_polls=2)

    # The call is still live afterwards and can be driven to completion.
    assert wait_for_terminal(transport, handle.call_id, max_polls=10).state is SUCCEEDED


def test_fetch_before_terminal_raises_not_ready() -> None:
    transport = FakeTransport()
    handle = transport.submit(_request())

    with pytest.raises(CallNotReadyError) as accepted:
        transport.fetch(handle.call_id)
    assert accepted.value.state is CallState.ACCEPTED

    transport.status(handle.call_id)
    transport.status(handle.call_id)
    with pytest.raises(CallNotReadyError) as running:
        transport.fetch(handle.call_id)
    assert running.value.state is RUNNING


def test_failed_call_surfaces_error_and_refuses_fetch() -> None:
    transport = FakeTransport(scripts=[[QUEUED, RUNNING, FAILED]])
    handle = transport.submit(_request())

    status = wait_for_terminal(transport, handle.call_id, max_polls=10)

    assert status.state is FAILED
    assert status.error == "fake failure"
    with pytest.raises(CallNotSucceededError) as refused:
        transport.fetch(handle.call_id)
    assert refused.value.state is FAILED
    assert refused.value.error == "fake failure"


def test_fail_driver_from_queued() -> None:
    transport = FakeTransport()
    handle = transport.submit(_request())
    transport.status(handle.call_id)  # queued

    status = transport.fail(handle.call_id, error="boom")

    assert status.state is FAILED
    assert status.error == "boom"


def test_cancel_while_running_is_terminal_and_idempotent() -> None:
    transport = FakeTransport()
    handle = transport.submit(_request())
    transport.status(handle.call_id)
    transport.status(handle.call_id)  # running

    cancelled = transport.cancel(handle.call_id)

    assert cancelled.state is CANCELLED
    # Terminal states absorb further polls and repeat cancels.
    assert transport.status(handle.call_id).state is CANCELLED
    assert transport.cancel(handle.call_id).state is CANCELLED
    with pytest.raises(CallNotSucceededError) as refused:
        transport.fetch(handle.call_id)
    assert refused.value.state is CANCELLED


def test_cancel_from_accepted() -> None:
    transport = FakeTransport()
    handle = transport.submit(_request())

    assert transport.cancel(handle.call_id).state is CANCELLED


def test_cancel_after_success_is_a_no_op() -> None:
    transport = FakeTransport()
    handle = transport.submit(_request())
    wait_for_terminal(transport, handle.call_id, max_polls=10)

    assert transport.cancel(handle.call_id).state is SUCCEEDED
    assert transport.fetch(handle.call_id).call_id == handle.call_id


def test_expire_while_running_is_terminal() -> None:
    transport = FakeTransport()
    handle = transport.submit(_request())
    transport.status(handle.call_id)
    transport.status(handle.call_id)  # running

    expired = transport.expire(handle.call_id)

    assert expired.state is EXPIRED
    assert transport.status(handle.call_id).state is EXPIRED
    assert transport.cancel(handle.call_id).state is EXPIRED
    with pytest.raises(CallNotSucceededError) as refused:
        transport.fetch(handle.call_id)
    assert refused.value.state is EXPIRED


def test_expired_via_script_from_queued() -> None:
    transport = FakeTransport(scripts=[[QUEUED, EXPIRED]])
    handle = transport.submit(_request())

    status = wait_for_terminal(transport, handle.call_id, max_polls=10)

    assert status.state is EXPIRED


def test_drivers_do_not_override_terminal_success() -> None:
    transport = FakeTransport()
    handle = transport.submit(_request())
    wait_for_terminal(transport, handle.call_id, max_polls=10)

    assert transport.expire(handle.call_id).state is SUCCEEDED
    assert transport.fail(handle.call_id).state is SUCCEEDED


@pytest.mark.parametrize("method", ["status", "cancel", "fetch", "expire", "fail"])
def test_unknown_call_id_raises(method: str) -> None:
    transport = FakeTransport()

    with pytest.raises(UnknownCallError):
        getattr(transport, method)("fake-call-9999")


def test_terminal_states_absorb_polls() -> None:
    transport = FakeTransport(scripts=[[QUEUED, FAILED]])
    handle = transport.submit(_request())
    wait_for_terminal(transport, handle.call_id, max_polls=10)

    for _ in range(3):
        assert transport.status(handle.call_id).state is FAILED


@pytest.mark.parametrize(
    "script",
    [
        [],
        [QUEUED, RUNNING],
        [SUCCEEDED, QUEUED],
        [RUNNING, QUEUED, SUCCEEDED],
    ],
    ids=["empty", "non-terminal-end", "terminal-not-last", "backwards"],
)
def test_invalid_scripts_rejected(script: list[CallState]) -> None:
    with pytest.raises(ValueError):
        FakeTransport(scripts=[script])


def test_custom_result_payload_is_fetched_verbatim() -> None:
    transport = FakeTransport(result_payload=b"generated-clip")
    handle = transport.submit(_request(payload=b"ignored"))
    wait_for_terminal(transport, handle.call_id, max_polls=10)

    result = transport.fetch(handle.call_id)

    assert result.payload == b"generated-clip"
    assert result.sha256 == hashlib.sha256(b"generated-clip").hexdigest()


def test_script_may_stay_in_same_non_terminal_state_across_polls() -> None:
    transport = FakeTransport(scripts=[[QUEUED, QUEUED, RUNNING, RUNNING, SUCCEEDED]])
    handle = transport.submit(_request())

    states = [transport.status(handle.call_id).state for _ in range(5)]

    assert states == [QUEUED, QUEUED, RUNNING, RUNNING, SUCCEEDED]


@pytest.mark.parametrize(
    "polls_to_state",
    [(0, CallState.ACCEPTED), (1, QUEUED), (2, RUNNING)],
    ids=["accepted", "queued", "running"],
)
@pytest.mark.parametrize(
    "driver,expected",
    [("cancel", CANCELLED), ("expire", EXPIRED), ("fail", FAILED)],
)
def test_drivers_force_terminal_from_any_non_terminal_state(
    driver: str, expected: CallState, polls_to_state: tuple[int, CallState]
) -> None:
    polls, reached = polls_to_state
    transport = FakeTransport()
    handle = transport.submit(_request())
    observed = handle.state
    for _ in range(polls):
        observed = transport.status(handle.call_id).state
    assert observed is reached

    outcome = getattr(transport, driver)(handle.call_id)

    assert outcome.state is expected
    assert outcome.is_terminal
    assert transport.status(handle.call_id).state is expected


def test_interleaved_calls_progress_independently() -> None:
    transport = FakeTransport(scripts=[[QUEUED, RUNNING, SUCCEEDED], [QUEUED, FAILED]])
    ok = transport.submit(_request("job-ok"))
    bad = transport.submit(_request("job-bad"))

    assert transport.status(ok.call_id).state is QUEUED
    assert transport.status(bad.call_id).state is QUEUED
    assert transport.status(bad.call_id).state is FAILED
    assert transport.status(ok.call_id).state is RUNNING
    assert wait_for_terminal(transport, ok.call_id, max_polls=10).state is SUCCEEDED
    assert transport.status(bad.call_id).state is FAILED


def test_wait_for_terminal_unknown_call_raises() -> None:
    with pytest.raises(UnknownCallError):
        wait_for_terminal(FakeTransport(), "fake-call-9999", max_polls=3)


def test_lifecycle_runs_offline_without_network_or_credentials(monkeypatch) -> None:
    def refuse(*args, **kwargs):
        raise AssertionError("network access attempted")

    monkeypatch.setattr(socket, "socket", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.delenv("MODAL_TOKEN", raising=False)

    transport = FakeTransport(scripts=[[QUEUED, RUNNING, SUCCEEDED], [QUEUED, FAILED]])
    ok = transport.submit(_request("job-ok"))
    bad = transport.submit(_request("job-bad"))

    assert wait_for_terminal(transport, ok.call_id, max_polls=10).state is SUCCEEDED
    assert transport.fetch(ok.call_id).payload.endswith(b":payload")
    assert wait_for_terminal(transport, bad.call_id, max_polls=10).state is FAILED
