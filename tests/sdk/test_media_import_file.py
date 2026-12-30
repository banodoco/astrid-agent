"""Plan 80 IP-1/IP-3: one placeable media import, and the not-placeable fallback.

The card asks for a single call that sends a file the Runtime can decode through
the Runtime's ``media-imports`` route and returns the ``generation_id`` and
``variant_id`` a caller places by, while any other file keeps today's objects
import and says it is not placeable.

IP-3 makes that call try the Runtime's ``media-imports/clones`` route first, so
these cases all stand in a client with no clone call: the import streams, and the
default idempotency key comes from the file's identity and path.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from PIL import Image

from astrid.sdk.remote import RemoteMedia
from astrid.sdk.workspace_client import WorkspaceClientError


class _Client:
    """Records which route each import took and returns a fixed Runtime answer."""

    def __init__(self, *, media_response=None, object_response=None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.media_response = media_response
        self.object_response = object_response

    def import_project_media(self, project_id, data, **kwargs):
        assert callable(data.read)
        self.calls.append(("media-imports", dict(kwargs)))
        return self.media_response

    def ingest_project_object_stream(self, project, stream, **kwargs):
        self.calls.append(("objects", dict(kwargs)))
        return self.object_response


def _png(path: Path) -> tuple[Path, str]:
    Image.new("RGB", (3, 2), (1, 2, 3)).save(path)
    digest = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
    return path, digest


def _placeable(path: Path, digest: str) -> dict:
    return {
        "data": {
            "status": "completed",
            "asset_id": digest,
            "object_id": digest,
            "generation_id": "gen-1",
            "variant_id": "var-1",
            "filename": path.name,
        },
        "receipt": None,
    }


def test_decodable_image_is_placeable_via_media_imports(tmp_path: Path) -> None:
    path, digest = _png(tmp_path / "clip.png")
    client = _Client(media_response=_placeable(path, digest))
    result = RemoteMedia(client).import_media_file(project="demo", path=path)
    assert result.ok, result.error
    assert result.data["placeable"] is True
    assert result.data["variant_id"] == "var-1"
    assert result.data["generation_id"] == "gen-1"
    assert result.data["object_id"] == digest
    assert result.data["digest"] == digest
    assert result.data["transfer"] == "streamed"
    route, kwargs = client.calls[0]
    assert route == "media-imports"
    assert (kwargs["width"], kwargs["height"]) == (3, 2)
    assert kwargs["expected_digest"] == digest
    assert kwargs["idempotency_key"].startswith("clone-")


def test_default_key_is_derived_from_the_files_identity_and_path(tmp_path: Path) -> None:
    path, digest = _png(tmp_path / "clip.png")
    first = _Client(media_response=_placeable(path, digest))
    second = _Client(media_response=_placeable(path, digest))
    RemoteMedia(first).import_media_file(project="demo", path=path)
    RemoteMedia(second).import_media_file(project="demo", path=path)
    key = first.calls[0][1]["idempotency_key"]
    assert second.calls[0][1]["idempotency_key"] == key
    # The key is built without reading the file, so it cannot be the content
    # digest the clone route exists to compute for itself.
    assert digest.removeprefix("sha256:") not in key
    # The same bytes at another path are another file: they must not replay.
    moved = tmp_path / "elsewhere" / "clip.png"
    moved.parent.mkdir()
    moved.write_bytes(path.read_bytes())
    third = _Client(media_response=_placeable(moved, digest))
    RemoteMedia(third).import_media_file(project="demo", path=moved)
    assert third.calls[0][1]["idempotency_key"] != key


def test_non_media_falls_back_to_objects_import_and_is_not_placeable(tmp_path: Path) -> None:
    path = tmp_path / "notes.txt"
    path.write_text("hello")
    client = _Client(object_response={
        "data": {"object_id": "sha256:" + "a" * 64, "filename": "notes.txt"},
        "receipt": None,
    })
    result = RemoteMedia(client).import_media_file(project="demo", path=path)
    assert result.ok, result.error
    assert result.data["placeable"] is False
    assert result.data["reason"]
    assert client.calls[0][0] == "objects"


def test_missing_source_is_a_typed_failure(tmp_path: Path) -> None:
    client = _Client()
    result = RemoteMedia(client).import_media_file(project="demo", path=tmp_path / "absent.png")
    assert not result.ok
    assert result.error.code == "not_found"
    assert client.calls == []


class _CloneClient:
    """A clone-capable Runtime: it refuses a source that is not absolute.

    ``runtime_protocol.service.import_media_clone`` checks ``os.path.isabs``
    before it opens anything and raises ``validation_error`` (422) — a code
    that is not a typed clone refusal, so nothing streams for it.
    """

    def __init__(self, *, digest: str) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.digest = digest

    def clone_project_media(self, project_id, path, identity, media_type, **kwargs):
        self.calls.append(("media-imports/clones", {"project": project_id, "path": path, **kwargs}))
        if not os.path.isabs(path):
            raise WorkspaceClientError(422, "validation_error", "clone source must be an absolute path")
        return _placeable(Path(path), self.digest)

    def import_project_media(self, project_id, data, **kwargs):
        self.calls.append(("media-imports", {"project": project_id, **kwargs}))
        return _placeable(Path(kwargs["filename"]), self.digest)


def test_a_relative_path_clones_the_absolute_file_the_caller_named(tmp_path: Path, monkeypatch) -> None:
    path, digest = _png(tmp_path / "clip.png")
    client = _CloneClient(digest=digest)
    monkeypatch.chdir(tmp_path)

    result = RemoteMedia(client).import_media_file(project="demo", path=Path("./clip.png"))

    assert result.ok, result.error
    assert [route for route, _ in client.calls] == ["media-imports/clones"]
    sent = client.calls[0][1]["path"]
    assert os.path.isabs(sent)
    assert os.path.samefile(sent, path)
    assert result.data["transfer"] == "cloned"
    assert result.data["variant_id"] == "var-1"
