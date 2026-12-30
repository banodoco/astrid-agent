"""A `.astrid` archive must materialize every embedded live scene's managed objects.

The Runtime renders a ``haus.astrid.liveScene`` clip only from two managed
project objects holding the exact package JSON and HTML bytes. Older archives
carry those bytes only inline in ``timeline.json``; newer ones also list them in
``manifest.media``. Import has to put both objects into the target project, with
the media types the Runtime checks, before the restored head is published.
"""
from __future__ import annotations

import copy
import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.packs.rendering.shared.live_scenes.package import validate_package
from astrid.sdk import timeline_import
from astrid.sdk.timeline_export import export_plan, export_timeline, inventory_elements
from astrid.sdk.timeline_live_scenes import live_scene_objects

MP3 = b"ID3-not-really-an-mp3"
MP3_HEX = hashlib.sha256(MP3).hexdigest()
HTML = "<!doctype html><html><body>immutable café scene</body></html>"


def _digest(data: str | bytes) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def _scene(*, html: str = HTML, entry: dict | None = None, duration: float = 100) -> dict:
    """The inline envelope exactly as `import_prepared_scene` writes it."""
    html_bytes = html.encode()
    entry_row = {"object_id": "sha256:" + _digest(html_bytes), "digest": "sha256:" + _digest(html_bytes),
                 "media_type": "text/html", "size": len(html_bytes), "filename": "scene.html"}
    entry_row.update(entry or {})
    body = json.dumps({"manifest": {"formatVersion": 1, "entry": "scene.html", "duration": duration, "authoredFps": 30},
                       "entry": entry_row, "assets": []}, ensure_ascii=False, separators=(",", ":"))
    revision = "sha256:" + _digest(body)
    return {"revision": revision, "source": {"objectId": revision, "revision": revision},
            "packageBody": body, "html": html}


def _bundle(scene: dict | None = None) -> dict:
    path = Path(__file__).parents[1] / "editing_scenarios" / "fixtures" / "empty.json"
    bundle = json.loads(path.read_text(encoding="utf-8"))
    bundle["project_id"] = "source-project"
    bundle["timeline_id"] = "main"
    bundle["placements"], bundle["shots"] = [], {}
    clip = {"id": "scene", "clipType": "haus.astrid.liveScene", "track": "V1", "at": 0, "from": 0, "to": 100,
            "app": {"liveScene": scene or _scene()}}
    music = {"id": "music", "clipType": "media", "track": "A1", "at": 0, "from": 0, "to": 30, "asset": "music"}
    bundle["parent"]["clips"] = [clip, music]
    bundle["parent"]["config"]["clips"] = copy.deepcopy([clip, music])
    bundle["parent"]["registry"] = {"assets": {"music": {"media_id": "sha256:" + MP3_HEX}}}
    return bundle


def _legacy_archive(path: Path, bundle: dict, *, declared=()) -> Path:
    """The tires-maple-hollow shape: manifest lists only the MP3; the scene is inline."""
    media = [{"sha256": MP3_HEX, "size": len(MP3), "media_type": "audio/mpeg", "original_name": "score.mp3"}]
    media += [{k: v for k, v in row.items() if k != "bytes"} for row in declared]
    manifest = {"format": "astrid.timeline/1", "name": "Tires", "media": media,
                "elements": inventory_elements(bundle), "transcripts": []}
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("timeline.json", json.dumps(bundle))
        archive.writestr(f"media/{MP3_HEX}", MP3)
        for row in declared:
            archive.writestr(f"media/{row['sha256']}", row["bytes"])
    return path


def _target(*, objects=()):
    events: list[tuple[str, object]] = []

    class Media:
        def import_stream(self, **kwargs):
            events.append(("upload", {**{k: v for k, v in kwargs.items() if k != "stream"},
                                      "bytes": kwargs["stream"].read()}))
            return SimpleNamespace(ok=True, data={"object_id": kwargs["expected_digest"]})

    class Timelines:
        def import_timeline(self, project_id, body, *, idempotency_key):
            events.append(("commit", body))
            return SimpleNamespace(ok=True, data={"timeline_id": body["timeline_id"], "name": body["name"]})

    client = SimpleNamespace(
        projects=SimpleNamespace(show=lambda ref: SimpleNamespace(ok=True, data={"project_id": ref})),
        timelines=Timelines(), media=Media(),
        _transport=SimpleNamespace(list_project_objects=lambda *_a, **_k: (list(objects), None)),
    )
    return client, events


def _uploads(events):
    return {kwargs["expected_digest"]: kwargs for kind, kwargs in events if kind == "upload"}


def test_legacy_inline_only_archive_materializes_both_managed_objects_before_the_head(tmp_path):
    scene = _scene()
    client, events = _target()
    receipt = timeline_import.import_timeline(client, _legacy_archive(tmp_path / "legacy.astrid", _bundle(scene)), "target")

    package_id = scene["source"]["objectId"]
    entry_id = json.loads(scene["packageBody"])["entry"]["object_id"]
    uploads = _uploads(events)
    assert set(uploads) == {"sha256:" + MP3_HEX, package_id, entry_id}
    package, entry = uploads[package_id], uploads[entry_id]
    assert (package["media_type"], package["filename"], package["bytes"]) == (
        "application/json", "scene.package.json", scene["packageBody"].encode())
    assert (entry["media_type"], entry["filename"], entry["bytes"]) == ("text/html", "scene.html", HTML.encode())
    # Both land strictly before the restored timeline head is committed.
    assert [kind for kind, _ in events] == ["upload"] * 3 + ["commit"]
    committed = events[-1][1]
    committed_scene = committed["publication"]["parent_composition"]["clips"][0]["app"]["liveScene"]
    validate_package(committed_scene)
    assert committed_scene == scene
    # The scene objects are not publication media: the Runtime's closure is the playable media only.
    assert committed["publication"]["dependency_manifest"]["media"] == [
        {"media_id": "sha256:" + MP3_HEX, "content_digest": "sha256:" + MP3_HEX}]
    assert receipt["media"]["uploaded"] == 3


def test_scene_objects_already_managed_in_the_target_are_not_uploaded_again(tmp_path):
    scene = _scene()
    entry_id = json.loads(scene["packageBody"])["entry"]["object_id"]
    managed = [{"object_id": object_id, "digest": object_id, "relation": "managed"}
               for object_id in (scene["source"]["objectId"], entry_id, "sha256:" + MP3_HEX)]
    client, events = _target(objects=managed)
    timeline_import.import_timeline(client, _legacy_archive(tmp_path / "legacy.astrid", _bundle(scene)), "target")
    assert [kind for kind, _ in events] == ["commit"]


def _tampered_html():
    scene = _scene()
    return {**scene, "html": scene["html"] + "<!-- changed -->"}


def _tampered_package():
    scene = _scene()
    return {**scene, "packageBody": scene["packageBody"].replace('"duration":100', '"duration":101')}


@pytest.mark.parametrize("scene, message", [
    (_tampered_html, "entry digest mismatch"),
    (_tampered_package, "packageBody digest mismatch"),
    (lambda: _scene(entry={"size": 3}), "entry size mismatch"),
    (lambda: _scene(entry={"media_type": "text/plain"}), "entry.media_type"),
    (lambda: _scene(entry={"object_id": "sha256:" + "0" * 64}), "entry.object_id"),
    (lambda: {**_scene(), "source": {"objectId": "sha256:" + "1" * 64, "revision": _scene()["revision"]}}, "objectId"),
    (lambda: {"html": "<canvas></canvas>"}, "missing or invalid scene package envelope"),
], ids=["html", "package", "size", "media-type", "entry-id", "source-id", "stub"])
def test_tampered_or_malformed_inline_scene_is_rejected_before_any_upload(tmp_path, scene, message):
    client, events = _target()
    archive = _legacy_archive(tmp_path / "bad.astrid", _bundle(scene()))
    with pytest.raises(ValueError, match=message):
        timeline_import.import_timeline(client, archive, "target")
    assert events == []


def test_declared_scene_objects_must_be_the_inline_ones(tmp_path):
    other = _scene(html="<html>another scene</html>")
    row = {"sha256": other["source"]["objectId"].removeprefix("sha256:"), "size": len(other["packageBody"].encode()),
           "media_type": "application/json", "original_name": "scene.package.json",
           "bytes": other["packageBody"].encode()}
    client, events = _target()
    archive = _legacy_archive(tmp_path / "swapped.astrid", _bundle(_scene()), declared=[row])
    with pytest.raises(ValueError, match="unreferenced " + row["sha256"]):
        timeline_import.import_timeline(client, archive, "target")
    assert events == []


def _source_client(bundle):
    streamed = []

    def request(_method, path, *, expected, response_reader):
        streamed.append(path)
        response_reader(io.BytesIO(MP3))

    class Transport:
        _generated = SimpleNamespace(_request=request)

        def list_timelines(self, _project, *, cursor=None, limit=50):
            return ([{"timeline_id": "main", "name": "Tires"}], None)

        def list_documents(self, _project, *, cursor=None, limit=50, kind=None):
            return ([], None)

        def get_project_object_location(self, _project, object_id):
            # Only the playable media is ever looked up in Runtime: the scene
            # objects are written from the verified inline bytes.
            assert object_id == "sha256:" + MP3_HEX
            return {"verified": True, "object_id": object_id, "digest": MP3_HEX, "size": len(MP3),
                    "media_type": "audio/mpeg", "filename": "score.mp3"}

    class Timelines:
        def open_bundle(self, _project, _timeline):
            return SimpleNamespace(ok=True, data={"bundle": copy.deepcopy(bundle), "project_id": "source-project",
                                                  "timeline_id": "main"})

    client = SimpleNamespace(
        projects=SimpleNamespace(show=lambda _ref: SimpleNamespace(ok=True, data={"project_id": "source-project"})),
        timelines=Timelines(), _transport=Transport(),
    )
    return client, streamed


def test_export_carries_both_scene_objects_and_the_new_archive_reimports(tmp_path):
    scene = _scene()
    source, streamed = _source_client(_bundle(scene))
    plan = export_plan(source, "source-project", "main")
    package_hex = scene["source"]["objectId"].removeprefix("sha256:")
    entry_hex = json.loads(scene["packageBody"])["entry"]["object_id"].removeprefix("sha256:")
    rows = {row["sha256"]: row for row in plan["media"]}
    assert set(rows) == {MP3_HEX, package_hex, entry_hex}
    assert (rows[package_hex]["media_type"], rows[package_hex]["original_name"]) == ("application/json", "scene.package.json")
    assert (rows[entry_hex]["media_type"], rows[entry_hex]["original_name"], rows[entry_hex]["size"]) == (
        "text/html", "scene.html", len(HTML.encode()))
    assert plan["manifest"]["media"] == plan["media"]

    archive_path = tmp_path / "exported.astrid"
    export_timeline(source, "source-project", "main", archive_path, selection=plan)
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.read(f"media/{package_hex}") == scene["packageBody"].encode()
        assert archive.read(f"media/{entry_hex}") == HTML.encode()
    assert len(streamed) == 1  # Runtime streams only the MP3; the scene objects are written from the inline bytes

    client, events = _target()
    timeline_import.import_timeline(client, archive_path, "target")
    uploads = _uploads(events)
    assert uploads["sha256:" + package_hex]["media_type"] == "application/json"
    assert uploads["sha256:" + entry_hex]["media_type"] == "text/html"
    assert [kind for kind, _ in events] == ["upload"] * 3 + ["commit"]


def test_export_refuses_a_tampered_inline_scene(tmp_path):
    source, _ = _source_client(_bundle(_tampered_html()))
    with pytest.raises(ValueError, match="entry digest mismatch"):
        export_plan(source, "source-project", "main")


def test_scene_objects_are_found_in_nested_shot_timelines_and_deduplicated():
    scene = _scene()
    clip = {"id": "inner", "clipType": "haus.astrid.liveScene", "app": {"liveScene": scene}}
    found = live_scene_objects({"parent": {"clips": [clip]}, "shots": {"A": {"internal_timeline": {"clips": [clip]}}}})
    assert len(found) == 2
    assert {item.media_type for item in found.values()} == {"application/json", "text/html"}
    assert live_scene_objects({"parent": {"clips": [{"id": "x", "clipType": "media"}]}}) == {}


@pytest.mark.integration
def test_legacy_archive_imports_into_a_real_runtime_with_renderable_managed_objects(tmp_path, real_runtime):
    import sqlite3

    from astrid.sdk.remote import RemoteAstridClient
    from astrid.sdk.workspace_client import WorkspaceClient

    daemon = real_runtime(tmp_path / "realm", support_root=tmp_path / "support")
    target = RemoteAstridClient(WorkspaceClient(daemon.endpoint, daemon.token))
    project = target.projects.create(slug="scene-target", name="Scene target", idempotency_key="project")
    assert project.ok
    project_id = project.data["project_id"]
    scene = _scene()
    receipt = timeline_import.import_timeline(
        target, _legacy_archive(tmp_path / "legacy.astrid", _bundle(scene)), project_id)
    assert receipt["media"]["uploaded"] == 3

    # Runtime's own render freeze must now accept the restored scene: it reads
    # both objects from the project's managed set, checks media type, size and
    # stored bytes, and compares them with the clip's inline envelope.
    daemon.stop()
    from runtime_protocol.service import RuntimeService

    service = RuntimeService(tmp_path / "realm")
    try:
        frozen = service.store._freeze_prepared_scene_objects(
            project_id, {"clips": [{"id": "scene", "clipType": "haus.astrid.liveScene", "app": {"liveScene": scene}}]}, [])
    finally:
        service.close()
    assert frozen[0]["package_object_id"] == scene["source"]["objectId"]
    assert frozen[0]["entry_object_id"] == json.loads(scene["packageBody"])["entry"]["object_id"]
