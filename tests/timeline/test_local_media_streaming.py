"""LM-2: actual files through the scoped authoring paths and sized transport."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import random
import stat
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from astrid.sdk import authoring_media
from astrid.sdk.timeline._common import TimelineEditError
from astrid.sdk.timeline.commit_session import Timeline
from astrid.sdk.workspace_client import (
    WORKSPACE_REQUEST_TIMEOUT_SECONDS,
    WorkspaceClient,
    WorkspaceClientError,
)
from astrid_runtime_client import generated
from tests.sdk.test_timeline_checkout import bundle as session_bundle
from tests.timeline.test_authoring_media import bundle, edit, picture
from tests.timeline.test_media_add_audio import _Session, _add

CHUNK = 1024 * 1024
CHANGED = "local media changed during import; retry after the file is saved"
DIGEST_ERROR = "content hash does not match expected digest"


def fingerprint(path):
    with path.open("rb") as stream:
        digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
    return digest, path.stat().st_size, path.stat().st_mtime_ns


def large_image(tmp_path):
    path = tmp_path / "large.png"
    Image.frombytes("RGB", (1024, 1024), random.Random(7).randbytes(3 * 1024 ** 2)).save(path)
    assert path.stat().st_size > 2 * CHUNK
    return path


def voice_file(tmp_path):
    path = tmp_path / "voice.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(b"\0\0" * 8000)
    return path


class StreamingCatalog:
    """Consumes a real file in chunks, retaining receipts rather than payloads."""

    def __init__(self):
        self.calls = []
        self.streams = []
        self.generations = []
        self.variants = {}
        self.verified = {}

    def list_generations(self, _project, **_kwargs):
        return self.generations, None

    def list_variants(self, generation_id, **_kwargs):
        return self.variants[generation_id], None

    def import_project_media(self, project, stream, **kwargs):
        assert callable(stream.read)
        assert not isinstance(stream, (bytes, bytearray, memoryview))
        assert stream.tell() == 0
        assert stat.S_ISREG(os.fstat(stream.fileno()).st_mode)
        digest = hashlib.sha256()
        size = 0
        chunks = 0
        while chunk := stream.read(64 * 1024):
            assert len(chunk) <= 64 * 1024
            digest.update(chunk)
            size += len(chunk)
            chunks += 1
        assert size == kwargs["size"]
        assert "sha256:" + digest.hexdigest() == kwargs["expected_digest"]
        self.calls.append((project, dict(kwargs), chunks))
        self.streams.append(stream)
        gid = f"generation-{len(self.calls)}"
        vid = f"variant-{len(self.calls)}"
        self.generations.append({
            "generation_id": gid,
            "metadata": {
                "provenance": {"origin": "imported", "source": "external_upload"},
                "params": {
                    "mime_type": kwargs["media_type"],
                    **{k: kwargs.get(k) for k in ("filename", "width", "height", "duration_seconds")},
                },
            },
        })
        self.variants[gid] = [{"variant_id": vid, "object_id": kwargs["expected_digest"],
                               "variant_type": "original"}]
        self.verified[vid] = dict(kwargs)
        return {"data": {"status": "completed", "asset_id": kwargs["expected_digest"],
                         "generation_id": gid, "variant_id": vid}, "receipt": {}}

    def get_project_media_selection(self, _project, selectors):
        return {**selectors, "object_id": self.verified[selectors["variant_id"]]["expected_digest"],
                "catalog_digest": "sha256:" + "c" * 64}

    def get_project_verified_media(self, _project, selection):
        data = self.verified[selection["variant_id"]]
        return {"selection": selection, **{key: data[key] for key in
                ("media_type", "size", "width", "height", "duration_seconds") if key in data}}


def attach(session, transport):
    session.client = SimpleNamespace(_remote=SimpleNamespace(_transport=transport))
    return session


def capture_only(monkeypatch):
    monkeypatch.setattr("astrid.sdk.timeline.commands.execute",
                        lambda _bundle, commands, **_kwargs: SimpleNamespace(commands=commands))


def forbid_whole_reads(monkeypatch, *paths):
    original = Path.read_bytes

    def read_bytes(path):
        if path in paths:
            pytest.fail("local media was read into a whole-file bytes buffer")
        return original(path)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)


def test_direct_add_streams_real_media_and_preserves_source(tmp_path, monkeypatch):
    path = large_image(tmp_path)
    before = fingerprint(path)
    forbid_whole_reads(monkeypatch, path)
    catalog = StreamingCatalog()
    session = attach(_Session(), catalog)
    capture_only(monkeypatch)

    assert _add(session, path)["status"] == "accepted"
    assert session.last_commands[-1]["op"] == "clip.add-media"
    assert session.imports_at_commit[0]["object_id"] == before[0]
    assert len(catalog.calls) == 1
    assert catalog.calls[0][1]["expected_digest"] == before[0]
    assert catalog.calls[0][2] > 2
    assert catalog.streams[0].closed
    assert fingerprint(path) == before


def test_function_local_add_and_replacement_stream_and_cached_check(tmp_path, monkeypatch):
    source = large_image(tmp_path)
    replacement = picture(tmp_path, "replacement.png", "blue")
    before = {path: fingerprint(path) for path in (source, replacement)}
    forbid_whole_reads(monkeypatch, source, replacement)
    catalog = StreamingCatalog()
    session = attach(SimpleNamespace(project_id="p"), catalog)
    timeline = Timeline(session, session_bundle(), {"revision_id": "rev-0"}, evaluating=True)
    # Keep the native capture/transport path real; only stand in for command
    # execution. This fixture's authoritative collection is parent.clips.
    # _parent_clips() is a filtered read view, not an insertion target.
    def append(commands, *, label, verified_media, capture):
        assert label == "Add media" and capture
        placement = commands[-1]
        assert placement["op"] == "clip.add-media"
        assert verified_media[-1]["selection"] == placement["args"]["media"]
        timeline.bundle["parent"]["clips"].append(copy.deepcopy(placement["args"]["row"]))
        timeline._command_bundle = copy.deepcopy(timeline.bundle)

    monkeypatch.setattr(timeline, "_append", append)
    added = timeline.add(source, at=0, id="streamed")
    assert timeline._parent_clips()[-1]["id"] == "streamed"
    assert added.data is timeline.bundle["parent"]["clips"][-1]
    assert catalog.calls[0][1]["expected_digest"] == before[source][0]

    key = timeline._register_asset("A", replacement, replace=True)
    assert timeline._registry("A")[key]["media_id"] == before[replacement][0]
    # Reruns must verify the same cached replacement without importing again.
    assert timeline._register_asset("A", replacement, replace=True) == key
    assert len(catalog.calls) == 2
    assert catalog.calls[1][1]["expected_digest"] == before[replacement][0]
    assert all(stream.closed for stream in catalog.streams)
    assert {path: fingerprint(path) for path in before} == before
    Image.new("RGB", (16, 12), "green").save(replacement)
    changed = fingerprint(replacement)
    with pytest.raises(TimelineEditError) as exc:
        timeline._register_asset("A", replacement, replace=True)
    assert str(exc.value) == CHANGED
    assert len(catalog.calls) == 2
    assert fingerprint(replacement) == changed != before[replacement]


def test_changed_file_between_hash_and_send_refuses_without_placement(tmp_path, monkeypatch):
    path = picture(tmp_path)
    before = fingerprint(path)
    catalog = StreamingCatalog()
    session = attach(_Session(), catalog)
    capture_only(monkeypatch)
    original_metadata = authoring_media._metadata
    rewrite = []

    def change_after_metadata(source):
        metadata = original_metadata(source)
        Image.new("RGB", (16, 12), "blue").save(source)
        rewrite.append(fingerprint(source))
        return metadata

    monkeypatch.setattr(authoring_media, "_metadata", change_after_metadata)
    original_state = session._state()
    with pytest.raises(TimelineEditError) as exc:
        _add(session, path)
    assert str(exc.value) == CHANGED
    assert session.last_commands is None
    assert session._state() == original_state
    assert catalog.calls == []
    assert len(rewrite) == 1
    assert fingerprint(path) == rewrite[0] != before


def batch_plan(tmp_path):
    image = large_image(tmp_path)
    voice = voice_file(tmp_path)
    work = bundle()
    shot = edit(work, image.name)
    shot["internal_timeline"]["clips"][1]["asset"] = "./voice.wav"
    return image, voice, work


def test_detached_batch_checks_and_stages_all_before_first_publication(tmp_path, monkeypatch):
    image, voice, work = batch_plan(tmp_path)
    sources = (image, voice)
    before = {path: fingerprint(path) for path in sources}
    forbid_whole_reads(monkeypatch, *sources)
    plan = authoring_media.plan_authoring_media(work, base_directory=tmp_path)
    assert len(plan["imports"]) == 2
    assert [row["digest"] for row in plan["imports"]] == [before[image][0], before[voice][0]]
    staged_paths = []
    hash_file = authoring_media._hash_local_file

    def track_stage(path, *, copy_to=None):
        result = hash_file(path, copy_to=copy_to)
        if copy_to is not None:
            staged_paths.append(path)
        return result

    monkeypatch.setattr(authoring_media, "_hash_local_file", track_stage)

    class BatchCatalog(StreamingCatalog):
        def import_project_media(self, project, stream, **kwargs):
            assert staged_paths == list(sources)
            return super().import_project_media(project, stream, **kwargs)

    catalog = BatchCatalog()
    result = authoring_media.import_authoring_media(plan, catalog)
    assert [row["asset_id"] for row in result["imports"]] == [before[p][0] for p in sources]
    assert len(catalog.calls) == 2
    assert all(stream.closed for stream in catalog.streams)
    assert {path: fingerprint(path) for path in sources} == before


def test_second_file_changes_at_batch_stage_no_catalog_publication(tmp_path, monkeypatch):
    image, voice, work = batch_plan(tmp_path)
    original_image = fingerprint(image)
    original_voice = fingerprint(voice)
    plan = authoring_media.plan_authoring_media(work, base_directory=tmp_path)
    hash_file = authoring_media._hash_local_file
    stages = []
    rewrite = []

    def change_second(path, *, copy_to=None):
        if copy_to is not None:
            stages.append(copy_to)
            if path == voice:
                # This is the only intentional source modification.
                with voice.open("ab") as stream:
                    stream.write(b"\x01\x02")
                rewrite.append(fingerprint(voice))
        return hash_file(path, copy_to=copy_to)

    monkeypatch.setattr(authoring_media, "_hash_local_file", change_second)
    catalog = StreamingCatalog()
    with pytest.raises(ValueError) as exc:
        authoring_media.import_authoring_media(plan, catalog)
    assert str(exc.value) == f"Local media changed after check; check again: {voice}"
    assert catalog.calls == []
    assert catalog.generations == []
    assert len(stages) == 2 and all(stage.closed for stage in stages)
    assert fingerprint(image) == original_image
    assert fingerprint(voice) == rewrite[0] != original_voice


@pytest.mark.parametrize(("status", "code", "message"), [
    (400, "protocol_error", "request body exceeds 1024 byte limit"),
    (409, "conflict", DIGEST_ERROR),
])
def test_runtime_refusal_messages_reach_add_unchanged(tmp_path, monkeypatch, status, code, message):
    path = large_image(tmp_path)
    before = fingerprint(path)
    client = WorkspaceClient("http://127.0.0.1:8123", "test-token")
    observed = []

    def refuse(method, url, headers, body):
        if url.endswith("/media-imports/clones"):
            # Plan 80 IP-3: a timeline add asks the clone route first.  This
            # Runtime's per-object limit is 1024 bytes, far under this >2 MiB
            # file, so the clone is refused with a typed code and the add falls
            # back to the sized stream below, whose refusal this test pins.
            return 400, {}, json.dumps(
                {"code": "too-large", "message": "source is over the per-object limit"}).encode()
        assert method == "POST" and url.endswith("/media-imports")
        assert int(headers["Content-Length"]) == before[1]
        assert headers["X-Expected-Digest"] == before[0]
        assert callable(body.read)
        observed.append(body)
        return status, {}, json.dumps({"code": code, "message": message}).encode()

    client._generated._transport = refuse
    session = attach(_Session(), client)
    capture_only(monkeypatch)
    with pytest.raises(WorkspaceClientError) as exc:
        _add(session, path)
    assert (exc.value.status, exc.value.code, str(exc.value)) == (status, code, message)
    assert len(observed) == 1 and observed[0].closed
    assert session.last_commands is None
    assert fingerprint(path) == before


def test_workspace_sized_stream_keeps_long_timeout_for_delayed_ack(tmp_path, monkeypatch):
    path = large_image(tmp_path)
    before = fingerprint(path)
    observed = []

    class Response(io.BytesIO):
        status = 201
        headers = {}

    def delayed_open(request, *, timeout):
        assert request.full_url.endswith("/media-imports")
        assert int(request.get_header("Content-length")) == before[1]
        assert callable(request.data.read)
        digest = hashlib.sha256()
        size = 0
        while chunk := request.data.read(64 * 1024):
            digest.update(chunk)
            size += len(chunk)
        assert size == before[1] and "sha256:" + digest.hexdigest() == before[0]
        # A 45-second ACK would fail under the generated client's former 30-second
        # timeout. Simulate that deadline, and exercise an actual delayed response.
        if timeout < 45:
            raise TimeoutError("simulated slow acknowledgement")
        start = time.monotonic()
        time.sleep(2.2)
        observed.append((timeout, time.monotonic() - start))
        return Response(json.dumps({"data": {"status": "completed"}, "receipt": {}}).encode())

    monkeypatch.setattr(generated, "_urlopen_loopback", delayed_open)
    client = WorkspaceClient("http://127.0.0.1:8123", "test-token")
    with path.open("rb") as stream:
        result = client.import_project_media("p", stream, size=before[1], media_type="image/png",
                                             expected_digest=before[0], filename=path.name,
                                             idempotency_key="slow-ack")
        assert not stream.closed
    assert result["data"]["status"] == "completed"
    assert len(observed) == 1
    assert observed[0][0] == WORKSPACE_REQUEST_TIMEOUT_SECONDS == 300.0
    assert observed[0][1] > 2.0
    assert fingerprint(path) == before


def test_documentation_names_runtime_limit_and_exact_refusal():
    root = Path(__file__).resolve().parents[2]
    doc = (root / "astrid/packs/rendering/docs/references/document-checkout.md").read_text()
    assert "64 MiB Runtime limit" not in doc
    assert "Runtime owns the per-file limit" in doc
    assert "5 GiB / 5368709120 bytes" in doc
    assert "RUNTIME_MAX_OBJECT_BYTES" in doc
    assert "request body exceeds <limit> byte limit" in doc
