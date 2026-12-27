"""Pending history-verification refusals are retried for idempotency-keyed writes.

After a Runtime restart, every authenticated write is refused with
``realm_admission_failed`` while deferred history verification runs. The
structured refusal carries ``history_rows_checked``/``history_rows_total``
(flat and under ``verification``), ``estimated_wait_seconds`` and
``retry_after_seconds``. CLI writes must wait and retry instead of
failing outright, but only for this refusal kind and only when the request
carries an idempotency key that makes resending safe.
"""

from __future__ import annotations

import io
import json
import time

import pytest

from astrid.sdk import workspace_client as workspace_client_module
from astrid.sdk.workspace_client import WorkspaceClient, WorkspaceClientError
from astrid_runtime_client import WorkspaceClient as GeneratedWorkspaceClient


def _pending_body(*, checked=40, total=100, retry_after=5):
    # The Runtime's real pending shape (history_verification.assert_writable):
    # counts and retry_after_seconds ride flat and under verification.state.
    verification = {
        "state": "pending",
        "message": "verification in progress, retry in a moment",
        "history_rows_checked": checked,
        "history_rows_total": total,
        "phase": "history",
        "estimated_wait_seconds": 30,
    }
    details = {
        "verification": verification,
        "history_rows_checked": checked,
        "history_rows_total": total,
        "estimated_wait_seconds": 30,
    }
    if retry_after is not None:
        details["retry_after_seconds"] = retry_after
        verification["retry_after_seconds"] = retry_after
    return {
        "code": "realm_admission_failed",
        "message": (
            "verification in progress, retry in a moment "
            f"({checked}/{total} history rows checked); estimated wait 30 seconds"
        ),
        "request_id": "request-pending",
        "details": details,
    }


def _success_body():
    return {
        "data": {
            "project_id": "project-1",
            "realm_id": "realm-1",
            "slug": "demo",
            "name": "Demo",
            "metadata": {},
            "version": 1,
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        },
        "receipt": {"receipt_id": "receipt-1"},
    }


def _client(responses, *, clock=None, request_seconds=0.0):
    """Sdk facade over a generated client driven by canned (status, body) replies."""
    calls = []

    def transport(method, path, headers, body):
        if clock is not None:
            clock[0] += request_seconds
        if hasattr(body, "read"):
            sent = body.read()
        else:
            sent = body
        calls.append((method, path, sent, dict(headers)))
        status, payload = responses[min(len(calls) - 1, len(responses) - 1)]
        return status, {"content-type": "application/json"}, json.dumps(payload).encode()

    client = object.__new__(WorkspaceClient)
    client._generated = GeneratedWorkspaceClient("http://runtime", transport=transport)
    client.actor_id = None
    client._last_handshake = None
    return client, calls


@pytest.fixture
def sleeps(monkeypatch):
    recorded = []
    monkeypatch.setattr(time, "sleep", recorded.append)
    return recorded


def test_pending_verification_refusal_is_retried_until_success(sleeps, capsys):
    client, calls = _client([
        (409, _pending_body()),
        (409, _pending_body(checked=70)),
        (201, _success_body()),
    ])

    result = client.create_project("Demo", idempotency_key="create-demo-1")

    assert result["data"]["project_id"] == "project-1"
    assert len(calls) == 3
    assert sleeps == [5, 5]
    # One progress line per wait; stderr text itself is only smoke-checked.
    assert capsys.readouterr().err.count("verifying history") == 2
    # Resends reuse the same idempotency key.
    assert [call[3].get("Idempotency-Key") for call in calls] == ["create-demo-1"] * 3


def test_pending_refusal_without_retry_after_uses_default_wait(sleeps):
    client, calls = _client([
        (409, _pending_body(retry_after=None)),
        (201, _success_body()),
    ])

    client.create_project("Demo", idempotency_key="create-demo-2")

    assert len(calls) == 2
    assert sleeps == [workspace_client_module._VERIFICATION_DEFAULT_RETRY_SECONDS]


@pytest.mark.parametrize("body", [
    # A different refusal code.
    {"code": "conflict", "message": "version conflict", "details": {"field": "version"}},
    # Same code, but verification failed rather than pending: never retry.
    {
        "code": "realm_admission_failed",
        "message": "history verification failed",
        "details": {"verification": {"state": "failed"}, "issues": ["history"]},
    },
])
def test_other_refusals_are_not_retried(sleeps, body):
    client, calls = _client([(409, body)])

    with pytest.raises(WorkspaceClientError) as raised:
        client.create_project("Demo", idempotency_key="create-demo-3")

    assert raised.value.code == body["code"]
    assert len(calls) == 1
    assert sleeps == []


def test_pending_refusal_without_idempotency_key_is_not_retried(sleeps):
    client, calls = _client([(409, _pending_body())])

    with pytest.raises(WorkspaceClientError) as raised:
        client.create_backup("/tmp/backup")

    assert raised.value.code == "realm_admission_failed"
    assert len(calls) == 1
    assert sleeps == []


def _fake_clock(monkeypatch, sleeps):
    """Monotonic clock starting at 0 that advances only through fake sleeps."""
    clock = [0.0]

    def fake_sleep(seconds):
        clock[0] += seconds
        sleeps.append(seconds)

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", fake_sleep)
    return clock


def test_exceeding_the_bound_raises_the_original_refusal(sleeps, monkeypatch):
    monkeypatch.setattr(
        workspace_client_module, "_VERIFICATION_MAX_WAIT_SECONDS", 6.0, raising=False
    )
    _fake_clock(monkeypatch, sleeps)
    client, calls = _client([(409, _pending_body())])

    with pytest.raises(WorkspaceClientError) as raised:
        client.create_project("Demo", idempotency_key="create-demo-4")

    assert raised.value.code == "realm_admission_failed"
    assert raised.value.details["history_rows_checked"] == 40
    assert raised.value.details["history_rows_total"] == 100
    # The give-up is marked structurally, with the seconds actually waited.
    assert raised.value.details["verification_wait_exhausted"] is True
    assert raised.value.details["verification_wait_seconds"] == pytest.approx(5.0)
    # One 5s wait fits the 6s bound; the next would exceed it.
    assert sleeps == [5]
    assert len(calls) == 2


def test_deadline_counts_request_time_not_only_sleep(sleeps, monkeypatch):
    monkeypatch.setattr(
        workspace_client_module, "_VERIFICATION_MAX_WAIT_SECONDS", 6.0, raising=False
    )
    clock = _fake_clock(monkeypatch, sleeps)
    # Each request itself takes 4s, so the first 5s wait would pass the bound.
    client, calls = _client(
        [(409, _pending_body())], clock=clock, request_seconds=4.0
    )

    with pytest.raises(WorkspaceClientError) as raised:
        client.create_project("Demo", idempotency_key="create-demo-5")

    assert raised.value.code == "realm_admission_failed"
    assert raised.value.details["verification_wait_exhausted"] is True
    assert raised.value.details["verification_wait_seconds"] == pytest.approx(4.0)
    assert sleeps == []
    assert len(calls) == 1


def test_admission_refusal_without_pending_state_is_not_retried(sleeps):
    # Structured counts and an "N/M" in the message, but no
    # verification.state == "pending": never retry on message text.
    body = {
        "code": "realm_admission_failed",
        "message": (
            "verification in progress, retry in a moment "
            "(40/100 history rows checked)"
        ),
        "details": {
            "history_rows_checked": 40,
            "history_rows_total": 100,
            "retry_after_seconds": 5,
        },
    }
    client, calls = _client([(409, body), (201, _success_body())])

    with pytest.raises(WorkspaceClientError) as raised:
        client.create_project("Demo", idempotency_key="create-demo-6")

    assert raised.value.code == "realm_admission_failed"
    assert len(calls) == 1
    assert sleeps == []


class _UnseekableStream:
    def __init__(self, data):
        self._buffer = io.BytesIO(data)

    def read(self, size=-1):
        return self._buffer.read(size)


def test_unseekable_stream_body_is_not_retried(sleeps):
    client, calls = _client([
        (409, _pending_body()),
        (201, _success_body()),
    ])

    with pytest.raises(WorkspaceClientError) as raised:
        client.import_project_media(
            "project-1", _UnseekableStream(b"media-bytes"), media_type="video/mp4",
            idempotency_key="import-unseekable-1", size=len(b"media-bytes"),
        )

    assert raised.value.code == "realm_admission_failed"
    assert len(calls) == 1
    assert sleeps == []


def test_stream_body_is_rewound_before_resend(sleeps):
    client, calls = _client([
        (409, _pending_body()),
        (201, _success_body()),
    ])
    stream = io.BytesIO(b"media-bytes")

    client.import_project_media(
        "project-1", stream, media_type="video/mp4",
        idempotency_key="import-1", size=len(b"media-bytes"),
    )

    assert [call[2] for call in calls] == [b"media-bytes", b"media-bytes"]
    assert sleeps == [5]
