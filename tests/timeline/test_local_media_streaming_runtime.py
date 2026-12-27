"""Real pinned Runtime HTTP refusals through the Agent's sized-stream adapter."""
from __future__ import annotations

import hashlib

import pytest
from PIL import Image

from astrid.sdk.workspace_client import WorkspaceClient, WorkspaceClientError

pytestmark = pytest.mark.integration


def test_configured_limit_rejects_before_body_and_digest_error_reaches_agent(
    tmp_path, monkeypatch, real_runtime,
):
    limit = 1024
    monkeypatch.setenv("RUNTIME_MAX_OBJECT_BYTES", str(limit))
    daemon = real_runtime()
    from runtime_protocol.server import RuntimeHandler

    assert daemon.service.max_object_bytes == limit
    client = WorkspaceClient(daemon.endpoint, daemon.token)
    project = client.create_project("Local streaming proof", idempotency_key="project")["data"]["project_id"]
    oversized = tmp_path / "oversized.bmp"
    Image.new("RGB", (32, 32), "red").save(oversized)
    valid = tmp_path / "small.png"
    Image.new("RGB", (4, 4), "blue").save(valid)
    assert oversized.stat().st_size > limit > valid.stat().st_size
    reads = {}
    original_chunks = RuntimeHandler._binary_chunks

    def observe_chunks(handler):
        key = handler.headers["Idempotency-Key"]
        original = handler.rfile
        reads[key] = []

        class Probe:
            def read(self, count):
                reads[key].append(("read", count))
                return original.read(count)

            def readline(self, count):
                reads[key].append(("readline", count))
                return original.readline(count)

        handler.rfile = Probe()
        try:
            yield from original_chunks(handler)
        finally:
            handler.rfile = original

    monkeypatch.setattr(RuntimeHandler, "_binary_chunks", observe_chunks)
    before = {}
    for path in (oversized, valid):
        with path.open("rb") as stream:
            before[path] = (path.stat().st_mtime_ns, hashlib.file_digest(stream, "sha256").hexdigest())

    with oversized.open("rb") as stream, pytest.raises(WorkspaceClientError) as size_error:
        client.import_project_media(
            project, stream, size=oversized.stat().st_size, media_type="image/bmp",
            filename=oversized.name, expected_digest="sha256:" + before[oversized][1],
            idempotency_key="oversize",
        )
    assert size_error.value.status == 413
    assert size_error.value.code == "payload_too_large"
    assert str(size_error.value) == f"request body exceeds {limit} byte limit"
    assert size_error.value.details == {"limit_bytes": limit, "size_bytes": oversized.stat().st_size}
    assert reads["oversize"] == []

    with valid.open("rb") as stream, pytest.raises(WorkspaceClientError) as digest_error:
        client.import_project_media(
            project, stream, size=valid.stat().st_size, media_type="image/png",
            filename=valid.name, expected_digest="sha256:" + "0" * 64, idempotency_key="mismatch",
        )
    assert digest_error.value.status == 409
    assert digest_error.value.code == "conflict"
    assert str(digest_error.value) == "content hash does not match expected digest"
    assert reads["mismatch"] == [("read", valid.stat().st_size)]
    assert not client.list_generations(project)[0]
    assert not list((daemon.service.store.staging_root / "uploads").glob("*.upload"))
    for path, (mtime, digest) in before.items():
        assert path.stat().st_mtime_ns == mtime
        with path.open("rb") as stream:
            assert hashlib.file_digest(stream, "sha256").hexdigest() == digest
