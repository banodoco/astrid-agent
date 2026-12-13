"""Pending history-verification refusals are retried for idempotency-keyed writes.

After a Runtime restart, every authenticated write is refused with
``realm_admission_failed`` while deferred history verification runs. The
structured refusal carries ``checked``/``total``, ``estimated_wait_seconds``
and ``retry_after_seconds``. CLI writes must wait and retry instead of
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
    details = {
        "checked": checked,
        "total": total,
        "estimated_wait_seconds": 30,
        "verification": {"state": "pending", "checked": checked, "total": total},
    }
    if retry_after is not None:
        details["retry_after_seconds"] = retry_after
        details["verification"]["retry_after_seconds"] = retry_after
    return {
        "code": "realm_admission_failed",
        "message": (
            f"history verification in progress: checked {checked}/{total}, "
            "estimated wait 30 seconds, retry in a moment"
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


def _client(responses):
    """Sdk facade over a generated client driven by canned (status, body) replies."""
    calls = []

    def transport(method, path, headers, body):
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
    err = capsys.readouterr().err
    assert err.count("verifying history") == 2
    assert "verifying history 40/100, retrying in 5s" in err
    assert "verifying history 70/100, retrying in 5s" in err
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


def test_exceeding_the_bound_raises_the_original_refusal(sleeps, monkeypatch):
    monkeypatch.setattr(
        workspace_client_module, "_VERIFICATION_MAX_WAIT_SECONDS", 6.0, raising=False
    )
    client, calls = _client([(409, _pending_body())])

    with pytest.raises(WorkspaceClientError) as raised:
        client.create_project("Demo", idempotency_key="create-demo-4")

    assert raised.value.code == "realm_admission_failed"
    assert raised.value.details["checked"] == 40
    assert raised.value.details["total"] == 100
    # One 5s wait fits the 6s bound; the next would exceed it.
    assert sleeps == [5]
    assert len(calls) == 2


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
