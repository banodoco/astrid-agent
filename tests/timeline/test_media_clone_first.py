"""Plan 80 IP-3: the Agent asks the Runtime to clone the file it observed first.

The card asks ``media import`` (files and folders) and timeline add by path to
call the Runtime's clone route first, sending the file identity read with
``os.stat`` and a default key derived from that identity and the path.
``media import`` must not read the whole file before the clone; timeline add
keeps its digest, which its cache and idempotency keys need, and sends it as
``expected_digest``.  Each falls back to streaming only on a typed refusal, and
a lost acknowledgement reads the import's state (``GET media-imports/{key}``)
or retries the clone — never streams under the same key.  Each result says
``cloned`` or ``streamed``.

Every test drives the real Agent code (:class:`RemoteMedia` and
``media_add._selection``) against a fake Runtime transport, so the routing, the
identity, the digest and the fallback policy are proved without a real stack and
without a byte of the owner's media.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from astrid.sdk import authoring_media
from astrid.sdk.remote import RemoteMedia, _clone_import_key, _file_identity
from astrid.sdk.timeline import _media_inputs, media_add
from astrid.sdk.timeline.commit_session import Timeline
from astrid.sdk.workspace_client import WorkspaceClient, WorkspaceClientError
from tests.sdk.test_timeline_checkout import bundle as session_bundle

REFUSALS = ("clone-unsupported", "source-unreadable", "source-changed", "too-large")


def _png(path: Path, size: tuple[int, int] = (8, 6)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (10, 20, 30)).save(path)
    return path


def _digest(path: Path) -> str:
    return "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()


RECEIPT = {
    "receipt_id": "receipt-1", "command_kind": "media.import", "idempotency_key": "ip3-key",
    "request_hash": "sha256:" + "a" * 64, "project_id": "demo", "project_seq": [1, 1],
    "event_ids": ["event-1"], "result": {}, "created_at": "2026-12-23T00:00:00.000Z",
}


def _completed(asset: str, filename: str, *, transfer: str, receipt: dict | None = None) -> dict:
    return {
        "data": {
            "status": "completed",
            "asset_id": asset,
            "object_id": asset,
            "generation_id": "gen-1",
            "variant_id": "var-1",
            "filename": filename,
            "transfer": transfer,
        },
        "receipt": receipt,
    }


class _CloneRuntime:
    """A fake Runtime that records the route each import took."""

    def __init__(self, *, refuse: str | None = None, lose_ack: bool = False,
                 state: dict | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.refuse = refuse
        self.lose_ack = lose_ack
        self.state = state

    def clone_project_media(self, project_id, path, identity, media_type, **kwargs):
        self.calls.append(("media-imports/clones", {
            "project": project_id, "path": path, "identity": dict(identity),
            "media_type": media_type, **kwargs,
        }))
        if self.refuse is not None:
            raise WorkspaceClientError(409, self.refuse, f"the Runtime refused the clone: {self.refuse}")
        if self.lose_ack:
            raise WorkspaceClientError(0, "transport_timeout", "runtime request timed out")
        return _completed(_digest(Path(path)), Path(path).name, transfer="cloned")

    def get_project_media_import(self, project_id, import_operation_id):
        self.calls.append(("media-imports/state", {
            "project": project_id, "key": import_operation_id,
        }))
        assert self.state is not None, "the state read belongs to the lost-acknowledgement path"
        return self.state

    def import_project_media(self, project_id, data, **kwargs):
        assert callable(data.read)
        self.calls.append(("media-imports", {"project": project_id, **kwargs}))
        return _completed(kwargs["expected_digest"], kwargs["filename"], transfer="streamed")


def test_media_import_clones_by_identity_and_never_reads_the_whole_file(tmp_path, monkeypatch):
    path = _png(tmp_path / "clip.png")
    runtime = _CloneRuntime()
    monkeypatch.setattr(authoring_media, "_hash_local_file",
                        lambda *_args, **_kwargs: pytest.fail("media import hashed the file before the clone"))

    result = RemoteMedia(runtime).import_media_file(project="demo", path=path)

    assert result.ok, result.error
    assert [route for route, _ in runtime.calls] == ["media-imports/clones"]
    _, sent = runtime.calls[0]
    assert sent["path"] == str(path)
    assert sent["identity"] == _file_identity(path)
    assert sent["media_type"] == "image/png"
    assert sent["filename"] == "clip.png"
    assert (sent["width"], sent["height"]) == (8, 6)
    assert sent["expected_digest"] is None
    assert sent["idempotency_key"] == _clone_import_key(path, _file_identity(path))
    assert result.data["transfer"] == "cloned"
    assert result.data["placeable"] is True
    assert (result.data["generation_id"], result.data["variant_id"]) == ("gen-1", "var-1")
    assert result.data["digest"] == _digest(path)


def test_the_default_clone_key_follows_the_file_not_just_its_bytes(tmp_path):
    first = _png(tmp_path / "a" / "clip.png")
    second = _png(tmp_path / "b" / "clip.png")
    assert _digest(first) == _digest(second)
    assert _clone_import_key(first, _file_identity(first)) == \
        _clone_import_key(first, _file_identity(first))
    assert _clone_import_key(first, _file_identity(first)) != \
        _clone_import_key(second, _file_identity(second))


@pytest.mark.parametrize("code", REFUSALS)
def test_a_typed_refusal_streams_once_and_says_streamed(tmp_path, code):
    path = _png(tmp_path / "clip.png")
    runtime = _CloneRuntime(refuse=code)

    result = RemoteMedia(runtime).import_media_file(project="demo", path=path)

    assert result.ok, result.error
    assert [route for route, _ in runtime.calls] == ["media-imports/clones", "media-imports"]
    assert result.data["transfer"] == "streamed"
    streamed = runtime.calls[1][1]
    # The refusal recorded nothing, so the stream keeps the same key and sends
    # the bytes the Agent now has to hash for itself.
    assert streamed["idempotency_key"] == runtime.calls[0][1]["idempotency_key"]
    assert streamed["expected_digest"] == _digest(path)
    assert result.data["variant_id"] == "var-1"


def test_a_lost_acknowledgement_reads_the_import_state_and_does_not_stream(tmp_path):
    path = _png(tmp_path / "clip.png")
    state = {
        "provider": "runtime", "status": "completed", "asset_id": _digest(path),
        "generation_id": "gen-1", "variant_id": "var-1", "entry": {},
    }
    runtime = _CloneRuntime(lose_ack=True, state=state)

    result = RemoteMedia(runtime).import_media_file(project="demo", path=path)

    assert result.ok, result.error
    assert [route for route, _ in runtime.calls] == ["media-imports/clones", "media-imports/state"]
    assert runtime.calls[1][1] == {"project": "demo", "key": runtime.calls[0][1]["idempotency_key"]}
    assert result.data["transfer"] == "cloned"
    assert (result.data["generation_id"], result.data["variant_id"]) == ("gen-1", "var-1")


def test_a_lost_acknowledgement_retries_the_clone_when_no_import_settled(tmp_path):
    path = _png(tmp_path / "clip.png")

    class _Unsettled(_CloneRuntime):
        def __init__(self) -> None:
            super().__init__(lose_ack=True)
            self.timeouts = 1

        def clone_project_media(self, project_id, path, identity, media_type, **kwargs):
            if self.timeouts:
                self.timeouts -= 1
                return super().clone_project_media(project_id, path, identity, media_type, **kwargs)
            self.calls.append(("media-imports/clones", {
                "project": project_id, "path": path, "identity": dict(identity),
                "media_type": media_type, **kwargs,
            }))
            return _completed(_digest(Path(path)), Path(path).name, transfer="cloned")

        def get_project_media_import(self, project_id, import_operation_id):
            self.calls.append(("media-imports/state", {"project": project_id, "key": import_operation_id}))
            raise WorkspaceClientError(404, "not_found", "media import operation not found")

    runtime = _Unsettled()

    result = RemoteMedia(runtime).import_media_file(project="demo", path=path)

    assert result.ok, result.error
    assert [route for route, _ in runtime.calls] == [
        "media-imports/clones", "media-imports/state", "media-imports/clones",
    ]
    assert result.data["transfer"] == "cloned"


class _TimelineCatalog:
    """The timeline's transport: the clone route plus the selection reads."""

    def __init__(self, *, refuse: str | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.refuse = refuse
        self.asset = ""

    def clone_project_media(self, project_id, path, identity, media_type, **kwargs):
        self.calls.append(("media-imports/clones", {
            "project": project_id, "path": path, "identity": dict(identity),
            "media_type": media_type, **kwargs,
        }))
        if self.refuse is not None:
            raise WorkspaceClientError(409, self.refuse, f"the Runtime refused the clone: {self.refuse}")
        return self._imported(_digest(Path(path)), transfer="cloned")

    def import_project_media(self, project, stream, **kwargs):
        assert callable(stream.read)
        self.calls.append(("media-imports", {"project": project, **kwargs}))
        return self._imported(kwargs["expected_digest"], transfer="streamed")

    def _imported(self, asset, *, transfer):
        self.asset = asset
        return {"data": {"status": "completed", "asset_id": asset, "generation_id": "gen-1",
                         "variant_id": "var-1", "transfer": transfer}, "receipt": {}}

    def get_project_media_selection(self, _project, selectors):
        return {"asset": selectors["asset"], "generation_id": selectors["generation_id"],
                "variant_id": selectors["variant_id"], "object_id": self.asset,
                "catalog_digest": "sha256:" + "c" * 64}

    def get_project_verified_media(self, _project, selection):
        return {"selection": dict(selection), "media_type": "image/png", "size": 1,
                "width": 8, "height": 6}


def _session(transport):
    return SimpleNamespace(project_id="demo",
                           client=SimpleNamespace(_remote=SimpleNamespace(_transport=transport)))


def test_timeline_add_sends_its_digest_to_the_clone(tmp_path):
    path = _png(tmp_path / "picture.png")
    catalog = _TimelineCatalog()

    pin, verified = media_add._selection(_session(catalog), {}, str(path))

    assert [route for route, _ in catalog.calls] == ["media-imports/clones"]
    sent = catalog.calls[0][1]
    assert sent["path"] == str(path)
    assert sent["identity"] == _file_identity(path)
    assert sent["expected_digest"] == _digest(path)
    assert (sent["width"], sent["height"]) == (8, 6)
    assert pin["variant_id"] == "var-1"
    assert verified["transfer"] == "cloned"


def test_timeline_add_streams_once_on_a_typed_refusal(tmp_path):
    path = _png(tmp_path / "picture.png")
    catalog = _TimelineCatalog(refuse="source-changed")

    pin, verified = media_add._selection(_session(catalog), {}, str(path))

    assert [route for route, _ in catalog.calls] == ["media-imports/clones", "media-imports"]
    assert catalog.calls[1][1]["expected_digest"] == _digest(path)
    assert pin["variant_id"] == "var-1"
    assert verified["transfer"] == "streamed"


class _AbsoluteOnlyCatalog(_TimelineCatalog):
    """The real Runtime refuses a clone source that is not an absolute path."""

    def clone_project_media(self, project_id, path, identity, media_type, **kwargs):
        if not os.path.isabs(path):
            raise WorkspaceClientError(422, "validation_error", "clone source must be an absolute path")
        return super().clone_project_media(project_id, path, identity, media_type, **kwargs)


def test_timeline_add_clones_a_relative_source_by_its_absolute_path(tmp_path, monkeypatch):
    path = _png(tmp_path / "picture.png")
    catalog = _AbsoluteOnlyCatalog()
    monkeypatch.chdir(tmp_path)

    pin, verified = media_add._selection(_session(catalog), {}, path.name)

    assert [route for route, _ in catalog.calls] == ["media-imports/clones"]
    sent = catalog.calls[0][1]["path"]
    assert os.path.isabs(sent)
    assert os.path.samefile(sent, path)
    assert pin["variant_id"] == "var-1"
    assert verified["transfer"] == "cloned"


def test_the_agent_client_posts_the_clone_route_with_the_stat_identity(tmp_path):
    path = _png(tmp_path / "clip.png")
    identity = _file_identity(path)
    seen: list[tuple[str, str, dict, dict]] = []

    def transport(method, url, headers, body):
        seen.append((method, url, headers, json.loads(body)))
        return 201, {}, json.dumps(
            _completed(_digest(path), "clip.png", transfer="cloned", receipt=RECEIPT)).encode()

    client = WorkspaceClient("http://127.0.0.1:8123", "test-token")
    client._generated._transport = transport

    result = RemoteMedia(client).import_media_file(project="demo", path=path, idempotency_key="ip3-key")

    assert result.ok, result.error
    assert result.data["transfer"] == "cloned"
    method, url, headers, payload = seen[0]
    assert method == "POST"
    assert url.endswith("/v1/projects/demo/media-imports/clones")
    assert headers["Idempotency-Key"] == "ip3-key"
    assert payload == {"path": str(path), "identity": identity, "media_type": "image/png",
                       "original_name": "clip.png", "width": 8, "height": 6}
    assert result.receipt is not None and result.receipt.receipt_id == "receipt-1"


class _AddCatalog(_TimelineCatalog):
    """The timeline transport: the clone route plus the catalog reads of one add."""

    def list_generations(self, _project, **_kwargs):
        return [], None

    def list_variants(self, _generation_id, **_kwargs):
        return [], None


def test_one_file_added_twice_in_one_commit_is_one_row_the_guard_accepts(tmp_path, monkeypatch):
    """Adding one file twice registers the row the first add registered.

    The clone route reports ``transfer`` for the import it performed.  The cache
    hit that adds the same file again rebuilds the row without it, so the two
    rows claimed the same selection pin while disagreeing about it, and
    ``_media_inputs._verified`` refuses a pin whose rows disagree.
    """
    source = _png(tmp_path / "picture.png")
    catalog = _AddCatalog()
    session = SimpleNamespace(project_id="demo",
                              client=SimpleNamespace(_remote=SimpleNamespace(_transport=catalog)))
    timeline = Timeline(session, session_bundle(), {"revision_id": "rev-0"}, evaluating=True)
    registered = []

    def append(commands, *, label, verified_media, capture, **kwargs):
        # Stand in for command execution only, as the other local-media fixtures
        # do; the capture check below still reads the bundle it writes.
        registered.append((label, copy.deepcopy(verified_media)))
        timeline.bundle["parent"]["clips"].append(copy.deepcopy(commands[-1]["args"]["row"]))
        timeline._command_bundle = copy.deepcopy(timeline.bundle)

    monkeypatch.setattr(timeline, "_append", append)

    timeline.add(source, at=0, id="first")
    timeline.add(source, at=1, id="second")

    label, rows = registered[-1]
    assert label == "Add media"
    pin = rows[-1]["selection"]
    value, kind = _media_inputs._verified(SimpleNamespace(verified_media=rows), pin)
    assert kind == "image"
    assert [row for row in rows if row["selection"] == pin] == [value]
