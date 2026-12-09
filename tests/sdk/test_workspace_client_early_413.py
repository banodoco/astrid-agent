"""An oversize commit refused early must reach the caller as a 413, not a broken pipe."""

from __future__ import annotations

import json
import socket
import threading

import pytest

from astrid.sdk.timeline.sync import _body_too_large
from astrid.sdk.workspace_client import WorkspaceClient, WorkspaceClientError

LIMIT = 1024 * 1024
SIZE = 16 * 1024 * 1024


def test_early_413_reaches_the_caller_with_limit_and_size():
    payload = json.dumps({"code": "payload_too_large",
                          "message": f"request body exceeds {LIMIT} byte limit",
                          "details": {"limit_bytes": LIMIT, "size_bytes": SIZE}}).encode()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def refuse():
        connection, _ = listener.accept()
        with connection:
            seen = b""
            while b"\r\n\r\n" not in seen:
                chunk = connection.recv(65536)
                if not chunk:
                    return
                seen += chunk
            # Answer and close with the body unread, as the Runtime does.
            connection.sendall(b"HTTP/1.1 413 Payload Too Large\r\nContent-Type: application/json\r\n"
                               b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(payload) + payload)

    thread = threading.Thread(target=refuse, daemon=True)
    thread.start()
    client = WorkspaceClient(f"http://127.0.0.1:{listener.getsockname()[1]}", "token")
    try:
        with pytest.raises(WorkspaceClientError) as caught:
            client.commit_timeline("project", "timeline", {"commands": [{"op": "clip.delete", "pad": "x" * SIZE}]},
                                   idempotency_key="k")
    finally:
        listener.close()
        thread.join(5)
    error = caught.value
    assert (error.status, error.code) == (413, "payload_too_large")
    assert "Broken pipe" not in str(error)
    assert error.details["limit_bytes"] == LIMIT and error.details["size_bytes"] == SIZE
    assert _body_too_large(error) == LIMIT
