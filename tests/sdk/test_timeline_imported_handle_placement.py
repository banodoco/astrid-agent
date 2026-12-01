"""LM-3: CLI object import is not itself a catalog import."""
from __future__ import annotations

import argparse
import copy
import hashlib
import json
from types import SimpleNamespace

import pytest
from PIL import Image

from astrid.core.cli.domain_media import _cmd_import
from astrid.sdk.media_handles import MediaHandleError
from astrid.sdk.remote import RemoteMedia
from astrid.sdk.timeline._common import TimelineEditError
from tests.sdk import test_timeline_sync as sync_test
from tests.v10.test_domain_cli_media_references import _receipt

connected = sync_test.connected


class ObjectCatalog:
    """Fake only the Runtime transport, retaining real CLI and native capture."""

    def __init__(self, root):
        self.root = root
        self.objects = {}
        self.variants = []
        self.imports = []
        self.location_reads = []
        self.verified = []

    def ingest_project_object_stream(self, project, source, *, size, media_type,
                                     idempotency_key, filename, **kwargs):
        payload = source.read()
        assert len(payload) == size
        digest = "sha256:" + hashlib.sha256(payload).hexdigest()
        raw = digest[7:]
        path = self.root / "cas" / "sha256" / raw[:2] / raw[2:]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
        row = dict(object_id=digest, digest=digest, filename=filename,
                   media_type=media_type, size=size)
        self.objects[(project, digest)] = (row, path)
        return {"data": row, "receipt": _receipt("object.ingest", idempotency_key).as_dict()}

    def list_project_objects(self, project, **kwargs):
        return [row for (owner, _), (row, _) in self.objects.items() if owner == project], None

    def list_generations(self, project, **kwargs):
        assert project == "p"
        return [{"generation_id": row["generation_id"]} for row in self.variants], None

    def list_variants(self, generation, **kwargs):
        return [row for row in self.variants if row["generation_id"] == generation], None

    def get_project_object_location(self, project, digest):
        self.location_reads.append((project, digest))
        row, path = self.objects[(project, digest)]
        return {**row, "local_path": str(path), "storage": "runtime_cas", "verified": True}

    def add_variant(self, digest):
        n = len(self.variants)
        row = dict(generation_id=f"g{n}", variant_id=f"v{n}", object_id=digest)
        self.variants.append(row)
        return row

    def import_project_media(self, project, stream, *, size, filename, media_type,
                             expected_digest, idempotency_key, **metadata):
        assert project == "p"
        assert not isinstance(stream, (bytes, bytearray))
        digest = hashlib.sha256()
        length = 0
        while chunk := stream.read(1024):
            digest.update(chunk)
            length += len(chunk)
        assert "sha256:" + digest.hexdigest() == expected_digest
        assert length == size
        self.imports.append(dict(size=size, filename=filename, media_type=media_type,
                                 expected_digest=expected_digest, key=idempotency_key, **metadata))
        return self.add_variant(expected_digest)

    def get_project_media_selection(self, project, selectors):
        assert project == "p"
        variant = next(row for row in self.variants if row["variant_id"] == selectors["variant_id"])
        return {**selectors, "object_id": variant["object_id"], "catalog_digest": "sha256:" + "a" * 64}

    def get_project_verified_media(self, project, selection):
        row, _ = self.objects[(project, selection["object_id"])]
        result = {"selection": copy.deepcopy(selection), "media_type": row["media_type"],
                  "size": row["size"], "width": 4, "height": 3}
        self.verified.append(result)
        return result


@pytest.fixture
def catalog(connected, tmp_path, monkeypatch):
    client, generated, _ = connected
    catalog = ObjectCatalog(tmp_path)
    transport = client._remote._transport
    for name in ("ingest_project_object_stream", "list_project_objects", "list_generations",
                 "list_variants", "get_project_object_location", "import_project_media",
                 "get_project_media_selection", "get_project_verified_media"):
        monkeypatch.setattr(transport, name, getattr(catalog, name))
    client.media = RemoteMedia(transport)
    monkeypatch.setattr("astrid.core.execution.thumbnail_backfill.ensure_imported_source_thumbnail",
                        lambda *args, **kwargs: None)
    execute, replay = sync_test.execute, sync_test.replay
    monkeypatch.setattr(sync_test, "execute", lambda bundle, commands, **kwargs: execute(
        bundle, commands, verified_media=catalog.verified[-1:], **kwargs))
    monkeypatch.setattr(sync_test, "replay", lambda plan, bundle, **kwargs: replay(
        plan, bundle, verified_media=catalog.verified[-1:], **kwargs))
    return catalog, client, generated


def import_handle(catalog, tmp_path, capsys, project="p"):
    _, client, _ = catalog
    source = tmp_path / "My picture.png"
    Image.new("RGB", (4, 3), "red").save(source)
    digest = "sha256:" + hashlib.sha256(source.read_bytes()).hexdigest()
    size = source.stat().st_size
    assert _cmd_import(argparse.Namespace(client=client, path=str(source), project=project,
                       realm="managed_local", idempotency_key="cli-import", json=True)) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope == {
        "ok": True, "data": {"object_id": digest, "digest": digest, "filename": source.name,
                             "media_type": "image/png", "size": size},
        "error": None, "receipt": _receipt("object.ingest", "cli-import").as_dict(),
        "idempotency_key": "cli-import",
    }
    source.unlink()
    return digest, size


def place(connected, digest, key="place"):
    return sync_test.open_session(connected).add_media(
        digest, on=2, duration=1, track="picture", clip_id=key, idempotency_key=key)


def test_imported_handle_without_catalog_is_placed(connected, catalog, tmp_path, capsys):
    fake, _, generated = catalog
    digest, size = import_handle(catalog, tmp_path, capsys)
    assert fake.variants == [] and fake.imports == []
    result = place(connected, digest)
    assert result["data"]["status"] == "accepted"
    assert len(fake.variants) == len(fake.imports) == 1
    recorded = fake.imports[0]
    assert {k: recorded[k] for k in ("filename", "media_type", "expected_digest", "size")} == {
        "filename": "My picture.png", "media_type": "image/png", "expected_digest": digest, "size": size}
    assert recorded["key"]
    assert fake.location_reads == [("p", digest)]
    clips = generated.bundles[generated.head["revision_id"]]["parent"]["clips"]
    assert any(clip["id"] == "place" and clip["asset"] == fake.variants[0]["variant_id"] for clip in clips)
    assert place(connected, digest)["receipt"] == result["receipt"]
    assert len(fake.imports) == 1
    assert place(connected, digest, "again")["data"]["status"] == "accepted"
    assert len(fake.imports) == 1


def test_one_existing_match_is_reused(connected, catalog, tmp_path, capsys):
    fake, _, _ = catalog
    digest, _ = import_handle(catalog, tmp_path, capsys)
    chosen = fake.add_variant(digest)
    assert place(connected, digest)["data"]["status"] == "accepted"
    assert fake.imports == fake.location_reads == []
    assert fake.verified[-1]["selection"]["variant_id"] == chosen["variant_id"]


def test_multiple_catalog_matches_refuse_without_writes(connected, catalog, tmp_path, capsys):
    fake, _, generated = catalog
    digest, _ = import_handle(catalog, tmp_path, capsys)
    fake.add_variant(digest)
    fake.add_variant(digest)
    with pytest.raises(TimelineEditError, match="one exact catalog variant"):
        place(connected, digest)
    assert fake.imports == fake.location_reads == generated.calls == []


@pytest.mark.parametrize("foreign", [True, False])
def test_non_owned_handle_refuses_before_writes(connected, catalog, tmp_path, capsys, foreign):
    fake, _, generated = catalog
    digest = import_handle(catalog, tmp_path, capsys, project="other")[0] if foreign else "sha256:" + "f" * 64
    with pytest.raises(MediaHandleError, match="project"):
        place(connected, digest)
    assert fake.imports == fake.location_reads == generated.calls == []
