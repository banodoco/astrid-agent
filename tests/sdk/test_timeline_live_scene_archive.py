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
from urllib.parse import unquote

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


def _bundle(scene: dict | None = None, *, music_bytes: bytes = MP3) -> dict:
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
    bundle["parent"]["registry"] = {"assets": {"music": {"media_id": "sha256:" + _digest(music_bytes)}}}
    return bundle


def _legacy_archive(path: Path, bundle: dict, *, declared=(), music_bytes: bytes = MP3) -> Path:
    """The tires-maple-hollow shape: manifest lists only the MP3; the scene is inline."""
    music_hex = _digest(music_bytes)
    media = [{"sha256": music_hex, "size": len(music_bytes), "media_type": "audio/mpeg", "original_name": "score.mp3"}]
    media += [{k: v for k, v in row.items() if k != "bytes"} for row in declared]
    manifest = {"format": "astrid.timeline/1", "name": "Tires", "media": media,
                "elements": inventory_elements(bundle), "transcripts": []}
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("timeline.json", json.dumps(bundle))
        archive.writestr(f"media/{music_hex}", music_bytes)
        for row in declared:
            archive.writestr(f"media/{row['sha256']}", row["bytes"])
    return path


class _Store:
    """The target project's objects, with Runtime's storage rules.

    Object metadata is global per digest and first write wins (``INSERT OR
    IGNORE``); a project holds an object under one or more relations, and only
    ``managed`` is renderable. ``preseed`` maps digest -> (media_type, bytes,
    relation) for objects the project already holds; ``elsewhere`` maps digest ->
    (media_type, bytes) for objects only another project holds.
    """

    def __init__(self, preseed=None, elsewhere=None, *, damaged=(), corrupt_readback=(), refuse_managed=False):
        self.meta: dict[str, tuple[str, bytes]] = {}
        self.relations: dict[str, set[str]] = {}
        for digest, (media_type, data) in (elsewhere or {}).items():
            self.meta[digest] = (media_type, data)
        for digest, (media_type, data, relation) in (preseed or {}).items():
            self.meta[digest] = (media_type, data)
            self.relations.setdefault(digest, set()).add(relation)
        self.damaged, self.corrupt_readback, self.refuse_managed = set(damaged), set(corrupt_readback), refuse_managed


def _target(*, store: _Store | None = None):
    store = store or _Store()
    events: list[tuple[str, object]] = []

    class Media:
        def import_stream(self, **kwargs):
            data = kwargs["stream"].read()
            events.append(("upload", {**{k: v for k, v in kwargs.items() if k != "stream"}, "bytes": data}))
            digest = kwargs["expected_digest"].removeprefix("sha256:")
            store.meta.setdefault(digest, (kwargs["media_type"], data))
            if not store.refuse_managed:
                store.relations.setdefault(digest, set()).add("managed")
            return SimpleNamespace(ok=True, data={"object_id": kwargs["expected_digest"], "relation": "managed"})

    class Timelines:
        def import_timeline(self, project_id, body, *, idempotency_key):
            events.append(("commit", body))
            return SimpleNamespace(ok=True, data={"timeline_id": body["timeline_id"], "name": body["name"]})

    def list_project_objects(*_a, **_k):
        rows = [{"object_id": "sha256:" + digest, "digest": "sha256:" + digest, "relation": relation,
                 "media_type": store.meta[digest][0], "size": len(store.meta[digest][1])}
                for digest, relations in store.relations.items() for relation in sorted(relations)]
        return rows, None

    def location(_project, object_id):
        digest = object_id.removeprefix("sha256:")
        if "managed" not in store.relations.get(digest, ()):
            raise LookupError("object is not owned by project")
        if digest in store.damaged:
            raise ValueError("canonical CAS object is not a regular accessible file")
        media_type, data = store.meta[digest]
        return {"object_id": object_id, "digest": object_id, "size": len(data), "media_type": media_type,
                "filename": None, "verified": True, "storage": "runtime_cas"}

    def request(_method, path, *, expected, response_reader):
        digest = unquote(path.rsplit("/", 1)[-1]).removeprefix("sha256:")
        data = store.meta[digest][1]
        response_reader(io.BytesIO(b"x" * len(data) if digest in store.corrupt_readback else data))

    client = SimpleNamespace(
        projects=SimpleNamespace(show=lambda ref: SimpleNamespace(ok=True, data={"project_id": ref})),
        timelines=Timelines(), media=Media(),
        _transport=SimpleNamespace(list_project_objects=list_project_objects, get_project_object_location=location,
                                   _generated=SimpleNamespace(_request=request)),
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
    # Publication media and scene objects are reported separately: the music is the
    # playable closure, the two scene objects are what the live-scene clip renders from.
    assert receipt["media"] == {"count": 1, "bytes": len(MP3), "uploaded": 1, "uploaded_bytes": len(MP3)}
    package_bytes, html_bytes = scene["packageBody"].encode(), HTML.encode()
    assert receipt["scene_objects"] == {"count": 2, "bytes": len(package_bytes) + len(html_bytes),
                                        "uploaded": 2, "uploaded_bytes": len(package_bytes) + len(html_bytes)}


def _managed(scene, *, media_type_of=None):
    """The target already holds this scene's objects (and the music) as managed objects."""
    objects = {item.digest: (item.media_type, item.data, "managed") for item in live_scene_objects(_bundle(scene)).values()}
    objects[MP3_HEX] = ("audio/mpeg", MP3, "managed")
    return objects


def test_scene_objects_already_managed_in_the_target_are_verified_not_uploaded_again(tmp_path):
    scene = _scene()
    client, events = _target(store=_Store(_managed(scene)))
    receipt = timeline_import.import_timeline(client, _legacy_archive(tmp_path / "legacy.astrid", _bundle(scene)), "target")
    assert [kind for kind, _ in events] == ["commit"]
    assert receipt["scene_objects"]["uploaded"] == receipt["media"]["uploaded"] == 0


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


def _clip(scene, clip_id="inner"):
    return {"id": clip_id, "clipType": "haus.astrid.liveScene", "app": {"liveScene": scene}}


def _placed(bundle_shots, *, placed=("A",)):
    return {"parent": {"clips": []}, "placements": [{"shot_id": shot, "occurrence_id": "occ-" + shot} for shot in placed],
            "shots": bundle_shots}


def test_scene_objects_are_found_in_placed_shot_timelines_and_deduplicated():
    scene = _scene()
    found = live_scene_objects({**_placed({"A": {"internal_timeline": {"clips": [_clip(scene)]}}}),
                                "parent": {"clips": [_clip(scene, "outer")]}})
    assert len(found) == 2
    assert {item.media_type for item in found.values()} == {"application/json", "text/html"}
    assert live_scene_objects({"parent": {"clips": [{"id": "x", "clipType": "media"}]}}) == {}


def test_only_reachable_authored_clips_contribute_scene_objects():
    real, twin = _scene(), _scene(html="<html>a twin nobody places</html>")
    tampered = _tampered_html()
    bundle = {
        "parent": {"clips": [_clip(real, "real")],
                   "extension_fields": {"urn:vendor:feature": _clip(tampered)},
                   "extensions": {"urn:vendor:other": [_clip(tampered)]}},
        "base_parent_payload": {"clips": [_clip(tampered)]},
        "placements": [{"shot_id": "A", "occurrence_id": "occ-A"}],
        "shots": {"A": {"internal_timeline": {"clips": []}, "base_internal_timeline": {"clips": [_clip(tampered)]},
                        "payload": {"items": [_clip(tampered)]}, "base_payload": {"clips": [_clip(tampered)]}},
                  "unused": {"internal_timeline": {"clips": [_clip(twin)]}}},
    }
    assert {item.digest for item in live_scene_objects(bundle).values()} == {item.digest for item in live_scene_objects(
        {"parent": {"clips": [_clip(real)]}}).values()}
    # an unplaced shot's scene is never read, so a tampered one there cannot refuse the import either
    bundle["shots"]["unused"]["internal_timeline"]["clips"] = [_clip(tampered)]
    assert len(live_scene_objects(bundle)) == 2
    # ...but the same clip in a placed shot is a real dependency and is verified
    bundle["shots"]["A"]["internal_timeline"]["clips"] = [_clip(tampered)]
    with pytest.raises(ValueError, match="entry digest mismatch"):
        live_scene_objects(bundle)


def test_parent_clips_and_config_clips_must_agree_as_runtime_requires():
    scene = _scene()
    with pytest.raises(ValueError, match="disagree"):
        live_scene_objects({"parent": {"clips": [_clip(scene)], "config": {"clips": [_clip(scene, "other")]}}})


def test_archive_import_ignores_unreachable_scene_twins_and_stale_baselines(tmp_path):
    scene, tampered = _scene(), _tampered_html()
    bundle = _bundle(scene)
    bundle["parent"]["extension_fields"] = {"urn:vendor:feature": _clip(tampered)}
    bundle["base_parent_payload"]["clips"] = [_clip(tampered)]
    client, events = _target()
    timeline_import.import_timeline(client, _legacy_archive(tmp_path / "twins.astrid", bundle), "target")
    assert set(_uploads(events)) == {"sha256:" + MP3_HEX, scene["source"]["objectId"],
                                     json.loads(scene["packageBody"])["entry"]["object_id"]}
    committed = events[-1][1]["publication"]["parent_composition"]
    assert committed["extension_fields"] == {"urn:vendor:feature": _clip(tampered)}  # opaque data travels untouched


def test_contradictory_object_roles_are_refused_before_any_upload(tmp_path):
    scene = _scene()
    # the second scene's HTML entry is the first scene's package JSON: one digest, two roles
    reused_as_html = _scene(html=scene["packageBody"])
    bundle = _bundle(scene)
    bundle["parent"]["clips"].append(_clip(reused_as_html, "second"))
    bundle["parent"]["config"]["clips"] = copy.deepcopy(bundle["parent"]["clips"])
    client, events = _target()
    with pytest.raises(ValueError, match="contradictory role/media_type"):
        timeline_import.import_timeline(client, _legacy_archive(tmp_path / "roles.astrid", bundle), "target")
    assert events == []


def test_one_digest_with_two_entry_filenames_is_contradictory():
    other = _scene(entry={"filename": "other.html"})
    with pytest.raises(ValueError, match="contradictory filename"):
        live_scene_objects({"parent": {"clips": [_clip(_scene(), "a"), _clip(other, "b")]}})


def _spelled(*replacements, html=HTML):
    """A scene whose package JSON is written with exact raw spellings (and re-addressed)."""
    body = _scene(html=html)["packageBody"]
    for old, new in replacements:
        assert old in body
        body = body.replace(old, new)
    revision = "sha256:" + _digest(body)
    return {"revision": revision, "source": {"objectId": revision, "revision": revision}, "packageBody": body, "html": html}


_HTML_SIZE = f'"size":{len(HTML.encode())}'


@pytest.mark.parametrize("scene, message", [
    (lambda: _spelled(('"formatVersion":1', '"formatVersion":1.0')), "unsupported scene format"),
    (lambda: _spelled(('"formatVersion":1', '"formatVersion":1e0')), "unsupported scene format"),
    (lambda: _spelled(('"formatVersion":1', '"formatVersion":true')), "unsupported scene format"),
    (lambda: _spelled((_HTML_SIZE, _HTML_SIZE + ".0")), "invalid entry project object metadata"),
    (lambda: _spelled((_HTML_SIZE, f'"size":{len(HTML.encode())}e0')), "invalid entry project object metadata"),
    (lambda: _spelled((_HTML_SIZE, '"size":true')), "invalid entry project object metadata"),
    (lambda: _spelled(('"entry":"scene.html"', '"entry":"../scene.html"')), "invalid HTML entry"),
    (lambda: _spelled(('"entry":"scene.html"', '"entry":"scene.txt"')), "invalid HTML entry"),
    (lambda: _spelled(('"entry":"scene.html"', '"entry":"a b.html"')), "invalid HTML entry"),
    (lambda: _spelled(('"entry":"scene.html"', '"entry":""')), "invalid HTML entry"),
    (lambda: _spelled(('"assets":[]', '"assets":[{"object_id":"x"}]')), "assets must be an empty array"),
    (lambda: _spelled(('"duration":100', '"duration":NaN')), "not valid JSON"),
    (lambda: {**_scene(), "html": "\ud800 lone surrogate"}, "invalid UTF-8"),
    (lambda: (lambda s: {**s, "packageBody": s["packageBody"] + "\ud800"})(_scene()), "invalid UTF-8"),
], ids=["format-1.0", "format-1e0", "format-true", "size-float", "size-exponent", "size-true", "entry-dotdot",
        "entry-not-html", "entry-space", "entry-empty", "assets", "nan", "html-surrogate", "package-surrogate"])
def test_raw_package_spellings_runtime_refuses_are_refused_before_any_upload(tmp_path, scene, message):
    client, events = _target()
    with pytest.raises(ValueError, match=message):
        timeline_import.import_timeline(client, _legacy_archive(tmp_path / "raw.astrid", _bundle(scene())), "target")
    assert events == []


def test_the_exact_bytes_of_an_accepted_package_are_never_rewritten(tmp_path):
    scene = _spelled(("{", "{ "))  # whitespace Runtime would read back unchanged
    client, events = _target()
    timeline_import.import_timeline(client, _legacy_archive(tmp_path / "exact.astrid", _bundle(scene)), "target")
    assert _uploads(events)[scene["source"]["objectId"]]["bytes"] == scene["packageBody"].encode()


def test_an_object_over_runtimes_per_object_limit_is_refused(monkeypatch, tmp_path):
    from astrid.sdk import timeline_live_scenes

    monkeypatch.setattr(timeline_live_scenes, "MAX_OBJECT_BYTES", len(HTML.encode()) - 1)
    client, events = _target()
    with pytest.raises(ValueError, match="exceeds the .*managed object limit"):
        timeline_import.import_timeline(client, _legacy_archive(tmp_path / "big.astrid", _bundle(_scene())), "target")
    assert events == []


def test_export_refuses_an_archive_import_could_never_read_back(monkeypatch):
    from astrid.sdk import timeline_export

    source, _ = _source_client(_bundle(_scene()))
    monkeypatch.setattr(timeline_export, "MAX_METADATA_BYTES", 1000)
    with pytest.raises(ValueError, match="not be reimportable"):
        export_plan(source, "source-project", "main")


# --- the managed-object contract: nothing is published unless Runtime can render from it ---------------

def _scene_digests(scene):
    return [item.digest for item in live_scene_objects(_bundle(scene)).values()]


def _publish_failed(events):
    return all(kind != "commit" for kind, _ in events)


def test_wrong_mime_preseed_is_refused_before_anything_is_uploaded_or_published(tmp_path):
    scene = _scene()
    html_digest = json.loads(scene["packageBody"])["entry"]["object_id"].removeprefix("sha256:")
    client, events = _target(store=_Store({html_digest: ("application/octet-stream", HTML.encode(), "managed")}))
    with pytest.raises(ValueError, match="media type 'application/octet-stream', not 'text/html'"):
        timeline_import.import_timeline(client, _legacy_archive(tmp_path / "a.astrid", _bundle(scene)), "target")
    assert events == []


def test_cross_project_deduplication_with_the_wrong_mime_is_refused_before_publication(tmp_path):
    scene = _scene()
    html_digest = json.loads(scene["packageBody"])["entry"]["object_id"].removeprefix("sha256:")
    # another project ingested these bytes as octet-stream: metadata is global per digest, first write wins
    client, events = _target(store=_Store(elsewhere={html_digest: ("application/octet-stream", HTML.encode())}))
    with pytest.raises(ValueError, match="media type 'application/octet-stream', not 'text/html'"):
        timeline_import.import_timeline(client, _legacy_archive(tmp_path / "b.astrid", _bundle(scene)), "target")
    assert _publish_failed(events)


@pytest.mark.parametrize("kind", ["location", "readback"])
def test_a_damaged_cas_object_is_refused_before_publication(tmp_path, kind):
    scene = _scene()
    objects = _managed(scene)
    entry = json.loads(scene["packageBody"])["entry"]["object_id"].removeprefix("sha256:")
    client, events = _target(store=_Store(objects, damaged={entry} if kind == "location" else (),
                                          corrupt_readback={entry} if kind == "readback" else ()))
    with pytest.raises(ValueError, match="verified managed project object|digest mismatch"):
        timeline_import.import_timeline(client, _legacy_archive(tmp_path / "c.astrid", _bundle(scene)), "target")
    assert events == []


def test_a_nonmanaged_reference_is_not_a_scene_object(tmp_path):
    scene = _scene()
    objects = {digest: (media_type, data, "output") for digest, (media_type, data, _) in _managed(scene).items()}
    # present only as a promoted output: the import adds its own managed copy ...
    client, events = _target(store=_Store(objects))
    timeline_import.import_timeline(client, _legacy_archive(tmp_path / "d.astrid", _bundle(scene)), "target")
    assert [kind for kind, _ in events].count("upload") == 3
    # ... and when the Runtime does not make that copy managed the import stops
    client, events = _target(store=_Store(objects, refuse_managed=True))
    with pytest.raises(ValueError, match="not a managed object of the target project"):
        timeline_import.import_timeline(client, _legacy_archive(tmp_path / "e.astrid", _bundle(scene)), "target")
    assert _publish_failed(events)


def test_first_and_repeat_import_receipts_are_coherent(tmp_path):
    scene = _scene()
    archive = _legacy_archive(tmp_path / "f.astrid", _bundle(scene))
    store = _Store()
    first_client, first_events = _target(store=store)
    first = timeline_import.import_timeline(first_client, archive, "target")
    repeat_client, repeat_events = _target(store=store)
    repeat = timeline_import.import_timeline(repeat_client, archive, "target")
    assert [kind for kind, _ in repeat_events] == ["commit"]
    assert first["media"]["count"] == repeat["media"]["count"] == 1
    assert first["media"]["bytes"] == repeat["media"]["bytes"] == len(MP3)
    assert first["scene_objects"]["count"] == repeat["scene_objects"]["count"] == 2
    assert first["scene_objects"]["bytes"] == repeat["scene_objects"]["bytes"]
    assert (first["scene_objects"]["uploaded"], repeat["scene_objects"]["uploaded"], repeat["media"]["uploaded"]) == (2, 0, 0)
    assert first["media"]["uploaded_bytes"] <= first["media"]["bytes"]


# --- preparation never rewrites an embedded scene --------------------------------------------------------

def _placed_scene_bundle(scene, *, shot_id="A", alias=False):
    """The empty fixture's one placed shot, carrying the scene in its internal timeline.

    ``alias`` writes the child the way Runtime's open child schema also allows:
    ``local_clips`` for ``clips`` and ``clip_type`` for ``clipType``.
    """
    path = Path(__file__).parents[1] / "editing_scenarios" / "fixtures" / "empty.json"
    text = path.read_text(encoding="utf-8")
    if shot_id != "A":
        text = text.replace('"A"', json.dumps(shot_id))
    bundle = json.loads(text)
    bundle["project_id"] = "source-project"
    internal = bundle["shots"][shot_id]["internal_timeline"]
    internal["clips"] = [{"id": "scene", "clipType": "haus.astrid.liveScene", "track": "plate", "at": 0, "from": 0, "to": 2,
                          "app": {"liveScene": scene}}]
    internal["registry"] = {"assets": {}}
    bundle["parent"]["registry"] = {"assets": {}}
    if alias:
        (clip,) = internal.pop("clips")
        internal["local_clips"] = [{("clip_type" if key == "clipType" else key): value for key, value in clip.items()}]
    bundle["shots"][shot_id]["base_internal_timeline"] = copy.deepcopy(internal)
    # A saved occurrence names its lane, speed and source offset, which Runtime reads back when it admits the head.
    rows = [bundle["placements"][0], *bundle["base_placements"].values(), *bundle["source_mapping"]["placements"].values()]
    for row in rows:
        row.update(track="V1", speed=1, source_offset=0)
    return bundle


def _placed_archive(path: Path, bundle: dict) -> Path:
    manifest = {"format": "astrid.timeline/1", "name": "Placed", "media": [], "transcripts": [],
                "elements": inventory_elements(bundle)}
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("timeline.json", json.dumps(bundle))
    return path


def _prepare(bundle):
    from astrid.sdk.timeline_import_prepare import prepare_import

    manifest = {"format": "astrid.timeline/1", "name": "Placed", "media": [], "transcripts": [],
                "elements": inventory_elements(bundle)}
    return prepare_import(bundle, manifest, [], "target-project")


def test_a_placed_childs_scene_survives_preparation_byte_for_byte():
    from astrid.sdk.timeline_live_scenes import publication_scene_objects

    scene = _scene()
    bundle = _placed_scene_bundle(scene)
    assert len(live_scene_objects(bundle)) == 2
    prepared = _prepare(bundle)
    assert publication_scene_objects(prepared["publication"]) == live_scene_objects(bundle)
    (revision,) = prepared["publication"]["internal_timeline_revisions"]
    assert revision["payload"]["clips"][0]["app"]["liveScene"] == scene


def test_ids_that_collide_with_scene_strings_are_not_remapped_inside_the_scene():
    scene = _scene()
    # the shot's id is the scene's revision string, and its occurrence id is the scene's HTML
    bundle = _placed_scene_bundle(scene, shot_id=scene["revision"])
    bundle["placements"][0]["occurrence_id"] = HTML
    bundle["base_placements"] = {HTML: bundle["placements"][0]}
    bundle["source_mapping"]["placements"] = {HTML: bundle["placements"][0]}
    prepared = _prepare(bundle)
    (revision,) = prepared["publication"]["internal_timeline_revisions"]
    assert revision["payload"]["clips"][0]["app"]["liveScene"] == scene
    assert {row["shot_id"] for row in prepared["publication"]["shot_revisions"]}.isdisjoint({scene["revision"]})


@pytest.mark.parametrize("alias", [False, True], ids=["clipType", "clip_type"])
def test_a_scene_in_a_shot_named_by_its_revision_is_sealed_under_either_clip_type_spelling(alias):
    scene = _scene()
    # the shot's id is the scene's revision string, and the child spells its clip type either way
    bundle = _placed_scene_bundle(scene, shot_id=scene["revision"], alias=alias)
    bundle["placements"][0]["occurrence_id"] = HTML
    bundle["base_placements"] = {HTML: bundle["placements"][0]}
    bundle["source_mapping"]["placements"] = {HTML: bundle["placements"][0]}
    internal = bundle["shots"][scene["revision"]]["internal_timeline"]
    assert ("local_clips" in internal) is alias
    assert len(live_scene_objects(bundle)) == 2
    prepared = _prepare(bundle)
    (revision,) = prepared["publication"]["internal_timeline_revisions"]
    (clip,) = revision["payload"].get("clips") or revision["payload"]["local_clips"]
    assert clip["app"]["liveScene"] == scene
    assert {row["shot_id"] for row in prepared["publication"]["shot_revisions"]}.isdisjoint({scene["revision"]})


def test_preparation_that_alters_a_scene_is_refused(monkeypatch):
    from astrid.sdk import timeline_import_prepare

    scene = _scene()
    bundle = _placed_scene_bundle(scene)
    real = timeline_import_prepare.compile_authoring_candidate
    other = _scene(html="<html>a different, individually valid scene</html>")

    def corrupting(candidate):
        compiled = real(candidate)
        for revision in compiled.publication["internal_timeline_revisions"]:
            revision["payload"]["clips"][0]["app"]["liveScene"] = other
        return compiled

    monkeypatch.setattr(timeline_import_prepare, "compile_authoring_candidate", corrupting)
    with pytest.raises(Exception, match="changed the embedded live scenes"):
        _prepare(bundle)


def test_a_placed_childs_alias_spelled_scene_is_found_and_survives_preparation():
    from astrid.sdk.timeline_live_scenes import publication_scene_objects

    scene = _scene()
    bundle = _placed_scene_bundle(scene, alias=True)
    assert "clips" not in bundle["shots"]["A"]["internal_timeline"]
    assert len(live_scene_objects(bundle)) == 2
    prepared = _prepare(bundle)
    assert publication_scene_objects(prepared["publication"]) == live_scene_objects(bundle)


def test_a_child_reads_clips_before_local_clips_and_never_config_clips():
    real, other = _scene(), _scene(html="<html>read by nobody</html>")
    bundle = _placed_scene_bundle(real)
    internal = bundle["shots"]["A"]["internal_timeline"]
    # Runtime reads ``clips`` once the key exists, so the alias list and config twin are not read
    internal["local_clips"] = [_clip(other)]
    internal["config"] = {"clips": [_clip(other)]}
    assert {item.digest for item in live_scene_objects(bundle).values()} == {
        item.digest for item in live_scene_objects(_bundle(real)).values()}
    # the parent's own config.clips is read as before, and must agree with its clips
    bundle["parent"]["config"] = {"clips": [_clip(other)]}
    assert len(live_scene_objects(bundle)) == 4


def test_a_literal_shot_id_inside_opaque_extension_data_is_not_remapped():
    scene = _scene()
    bundle = _placed_scene_bundle(scene)
    opaque = {"shot": "A", "placed": ["A", "occ-A"], "nested": {"A": "A"}}
    bundle["parent"]["extension_fields"] = {"urn:vendor:feature": copy.deepcopy(opaque)}
    bundle["parent"]["extensions"] = {"urn:vendor:other": copy.deepcopy(opaque), "plain": {"shot": "A"}}
    bundle["shots"]["A"]["internal_timeline"]["extension_fields"] = {"urn:vendor:feature": copy.deepcopy(opaque)}
    parent = _prepare(bundle)["publication"]["parent_composition"]
    assert parent["extension_fields"] == {"urn:vendor:feature": opaque}
    assert parent["extensions"]["urn:vendor:other"] == opaque
    # a string outside declared opaque data is still a reference, and still follows its shot
    assert parent["extensions"]["plain"]["shot"] != "A"


def test_a_literal_shot_id_inside_a_placed_childs_opaque_data_is_not_remapped():
    bundle = _placed_scene_bundle(_scene())
    opaque = {"shot": "A", "placed": ["A"]}
    bundle["shots"]["A"]["internal_timeline"]["extension_fields"] = {"urn:vendor:feature": copy.deepcopy(opaque)}
    bundle["shots"]["A"]["base_internal_timeline"] = copy.deepcopy(bundle["shots"]["A"]["internal_timeline"])
    (revision,) = _prepare(bundle)["publication"]["internal_timeline_revisions"]
    assert revision["payload"]["extension_fields"] == {"urn:vendor:feature": opaque}


def _unused_twins(scene, tampered):
    """Scene-shaped data in every place Runtime never reads: the archive's only scene is a twin."""
    bundle = _placed_scene_bundle(_scene(html="<html>placed, scene-free stand-in</html>"))
    shots = bundle["shots"]
    shots["A"]["internal_timeline"]["clips"] = []
    shots["A"]["internal_timeline"]["config"] = {"clips": [_clip(tampered)]}  # a child's config.clips twin
    shots["A"]["base_internal_timeline"] = {"clips": [_clip(tampered)]}  # a stale baseline
    shots["unplaced"] = {"internal_timeline": {"clips": [_clip(scene)]}}  # a shot no placement uses
    bundle["base_parent_payload"] = {"clips": [_clip(scene)]}
    bundle["parent"]["clips"] = []
    return bundle


def test_an_archive_whose_only_scene_twins_are_unused_authorizes_no_upload_and_no_dependency(tmp_path):
    scene, tampered = _scene(), _tampered_html()
    bundle = _unused_twins(scene, tampered)
    assert live_scene_objects(bundle) == {}
    # not even the unused scene's element identity is a dependency of the archive
    assert inventory_elements(bundle) == []
    client, events = _target()
    receipt = timeline_import.import_timeline(client, _placed_archive(tmp_path / "unused.astrid", bundle), "target")
    assert _uploads(events) == {} and receipt["scene_objects"]["count"] == 0
    assert events[-1][0] == "commit"


def test_a_used_scene_is_the_one_dependency_an_archive_names():
    bundle = _placed_scene_bundle(_scene(), alias=True)
    assert [row["id"] for row in inventory_elements(bundle)] == ["haus.astrid.liveScene"]


# --- against a real, isolated Runtime ---------------------------------------------------------------------

def _connect(daemon):
    """A client that has verified health and handshake, so bound enumerations carry ``expected_authority``."""
    from astrid.sdk.client import _REQUIRED_SCOPES
    from astrid.sdk.remote import RemoteAstridClient
    from astrid.sdk.workspace_client import WorkspaceClient

    workspace = WorkspaceClient(daemon.endpoint, daemon.token)
    workspace.health()
    workspace.handshake("scene-archive-test", "1", sorted(_REQUIRED_SCOPES))
    assert workspace.expected_authority() is not None
    return RemoteAstridClient(workspace)


def _project(client, slug):
    created = client.projects.create(slug=slug, name=slug, idempotency_key="project-" + slug)
    assert created.ok
    return created.data["project_id"]


def _timelines(client, project_id):
    from astrid.sdk.pagination import paged_rows

    return paged_rows(client._transport.list_timelines, project_id, limit=50)


def _ingest(client, project_id, data, media_type, filename, key):
    result = client.media.import_stream(
        project=project_id, stream=io.BytesIO(data), size=len(data), filename=filename, media_type=media_type,
        expected_digest="sha256:" + _digest(data), idempotency_key=key)
    assert result.ok, result


def _admit_canonical_render(realm: Path, project_id: str, timeline_id: str):
    """Admit ``rendering.render`` through ``create_task`` against the restored head, as the App's timeline_ref does."""
    from runtime_protocol.service import RuntimeService

    service = RuntimeService(realm)
    try:
        capability = "sha256:" + _digest("rendering.render")
        service.register_capability({"capability_id": "rendering.render", "definition_digest": capability})
        service.register_executor({"executor_id": "worker", "capabilities": ["rendering.render"]})
        version = service.get_project_timeline(project_id, timeline_id)["version"]
        head = service.store.conn.execute(
            "SELECT revision_id FROM parent_composition_heads WHERE project_id=? AND timeline_id=?",
            (project_id, timeline_id)).fetchone()["revision_id"]
        occurrences = service.get_project_parent_composition_revision(project_id, timeline_id, head)["payload"]["occurrences"]
        return service.create_task({
            "project": project_id, "capability_id": "rendering.render", "capability_digest": capability,
            "input_object_ids": [], "idempotency_key": "render-" + timeline_id,
            "spec": {"family": "render", "params": {
                "timeline_ref": timeline_id, "expected_version": version, "canonical_project_id": project_id,
                "canonical_parent_document_id": timeline_id, "canonical_head_revision_id": head,
                "canonical_occurrence_ids": [item.get("occurrence_id") for item in occurrences],
                "selector": "rendering.remotion"}},
        })
    finally:
        service.close()


@pytest.fixture
def realm(tmp_path, real_runtime):
    daemon = real_runtime(tmp_path / "realm", support_root=tmp_path / "support")
    return SimpleNamespace(daemon=daemon, root=tmp_path / "realm", client=_connect(daemon))


def _scene_ids(scene):
    return sorted("sha256:" + item.digest for item in live_scene_objects(_bundle(scene)).values())


V39 = Path("/tmp/tires-maple-hollow-v39.astrid")


def _imports_twice_and_admits_a_canonical_render(realm, archive_path: Path, project_name: str) -> None:
    """One scene-bearing archive through two imports, both managed objects and a canonical render admission."""
    with zipfile.ZipFile(archive_path) as archive:
        timeline = json.loads(archive.read("timeline.json"))
        music = [row["sha256"] for row in json.loads(archive.read("manifest.json"))["media"]]
    scene_ids = sorted("sha256:" + digest for digest in live_scene_objects(timeline))
    assert len(scene_ids) == 2 and len(music) == 1

    project_id = _project(realm.client, project_name)
    first = timeline_import.import_timeline(realm.client, archive_path, project_id)
    assert first["media"]["count"] == 1 and first["media"]["uploaded"] == 1
    assert first["scene_objects"]["count"] == first["scene_objects"]["uploaded"] == 2
    types = {}
    for object_id in scene_ids + ["sha256:" + music[0]]:
        location = realm.client._transport.get_project_object_location(project_id, object_id)
        assert location["verified"] is True and location["size"] > 0
        types[object_id] = location["media_type"]
    assert sorted(types[object_id] for object_id in scene_ids) == ["application/json", "text/html"]
    # the same archive again: every object is reused and verified, nothing is uploaded
    again = timeline_import.import_timeline(realm.client, archive_path, project_id)
    assert again["media"]["uploaded"] == again["scene_objects"]["uploaded"] == 0
    assert again["scene_objects"]["count"] == 2 and again["media"]["count"] == 1
    realm.daemon.stop()

    spec = _admit_canonical_render(realm.root, project_id, first["timeline_id"])["task"]["spec"]
    assert set(scene_ids) | {"sha256:" + music[0]} <= set(spec["input_object_ids"])
    (frozen,) = spec["spec"]["inputs"]["timeline_authority"]["scene_objects"]
    assert {frozen["package_object_id"], frozen["entry_object_id"]} == set(scene_ids)


def _tires_shaped_archive(path: Path) -> Path:
    """An archive of the v39 shape and size, built from fixed bytes: a ~1 MB scene, a ~1.7 MB score, stale twins."""
    html = "<!doctype html><html><body>" + "".join(
        f"<p id='row{n}'>deterministic scene row {n} \u2014 caf\u00e9</p>\n" for n in range(20000)) + "</body></html>"
    assert len(html.encode()) > 900_000
    score = b"ID3" + b"".join(hashlib.sha256(str(n).encode()).digest() for n in range(55_000))
    assert len(score) > 1_700_000
    bundle = _bundle(_scene(html=html, duration=67), music_bytes=score)
    # v39 also carries its parent twice more, as stale baselines
    bundle["base_parent_payload"]["clips"] = copy.deepcopy(bundle["parent"]["clips"])
    bundle["base_parent"]["clips"] = copy.deepcopy(bundle["parent"]["clips"])
    return _legacy_archive(path, bundle, music_bytes=score)


@pytest.mark.integration
def test_a_large_tires_shaped_archive_imports_twice_and_admits_a_canonical_render(tmp_path, realm):
    archive = _tires_shaped_archive(tmp_path / "tires-shaped.astrid")
    assert archive.stat().st_size > 5_000_000
    _imports_twice_and_admits_a_canonical_render(realm, archive, "tires-shaped")


@pytest.mark.integration
@pytest.mark.workstation
def test_the_actual_v39_archive_imports_and_admits_a_canonical_render(realm):
    assert V39.exists(), "the workstation lane needs the tires-maple-hollow v39 archive at " + str(V39)
    _imports_twice_and_admits_a_canonical_render(realm, V39, "v39")


@pytest.mark.integration
def test_a_faithful_legacy_archive_admits_a_canonical_render_from_its_restored_head(tmp_path, realm):
    project_id = _project(realm.client, "faithful")
    scene = _scene()
    receipt = timeline_import.import_timeline(realm.client, _legacy_archive(tmp_path / "legacy.astrid", _bundle(scene)), project_id)
    assert receipt["scene_objects"]["uploaded"] == 2 and receipt["media"]["uploaded"] == 1
    realm.daemon.stop()
    spec = _admit_canonical_render(realm.root, project_id, receipt["timeline_id"])["task"]["spec"]
    assert set(_scene_ids(scene)) <= set(spec["input_object_ids"])
    assert "sha256:" + MP3_HEX in spec["input_object_ids"]


@pytest.mark.integration
def test_wrong_mime_preseed_and_cross_project_deduplication_never_publish(tmp_path, realm):
    scene = _scene()
    package, entry = live_scene_objects(_bundle(scene)).values()
    html = next(item for item in (package, entry) if item.role == "entry")
    archive = _legacy_archive(tmp_path / "legacy.astrid", _bundle(scene))

    # the project already holds the HTML, ingested as octet-stream
    preseeded = _project(realm.client, "preseeded")
    _ingest(realm.client, preseeded, html.data, "application/octet-stream", "scene.html", "preseed")
    with pytest.raises(ValueError, match="media type 'application/octet-stream', not 'text/html'"):
        timeline_import.import_timeline(realm.client, archive, preseeded)
    assert _timelines(realm.client, preseeded) == []

    # another project ingested it first: the global object metadata keeps that type for a new project too
    other = _project(realm.client, "other")
    with pytest.raises(ValueError, match="media type 'application/octet-stream', not 'text/html'"):
        timeline_import.import_timeline(realm.client, archive, other)
    assert _timelines(realm.client, other) == []

    # with the type correct the same archive imports and renders
    clean_scene = _scene(html="<!doctype html><html><body>a scene nobody mistyped</body></html>")
    clean = _project(realm.client, "clean")
    receipt = timeline_import.import_timeline(
        realm.client, _legacy_archive(tmp_path / "clean.astrid", _bundle(clean_scene)), clean)
    assert len(_timelines(realm.client, clean)) == 1 and receipt["scene_objects"]["uploaded"] == 2


@pytest.mark.integration
def test_a_damaged_cas_scene_object_is_refused_on_repeat_import(tmp_path, realm):
    scene = _scene(html="<!doctype html><html><body>about to be damaged</body></html>")
    archive = _legacy_archive(tmp_path / "legacy.astrid", _bundle(scene))
    project_id = _project(realm.client, "damaged")
    timeline_import.import_timeline(realm.client, archive, project_id)
    entry = next(item for item in live_scene_objects(_bundle(scene)).values() if item.role == "entry")
    location = realm.client._transport.get_project_object_location(project_id, "sha256:" + entry.digest)
    path = Path(location["local_path"])
    path.chmod(0o644)
    path.write_bytes(b"x" * len(entry.data))
    with pytest.raises(ValueError, match="verified managed project object"):
        timeline_import.import_timeline(realm.client, archive, project_id)
    assert len(_timelines(realm.client, project_id)) == 1


@pytest.mark.integration
@pytest.mark.parametrize("spelling, accepted", [
    (("", ""), True),
    (('"formatVersion":1', '"formatVersion":1.0'), False),
    (('"formatVersion":1', '"formatVersion":1e0'), False),
    (('"formatVersion":1', '"formatVersion":true'), False),
    ((_HTML_SIZE, _HTML_SIZE + ".0"), False),
    ((_HTML_SIZE, f'"size":{len(HTML.encode())}e0'), False),
    (('"entry":"scene.html"', '"entry":"../scene.html"'), False),
    (('"entry":"scene.html"', '"entry":"scene.txt"'), False),
    (('"assets":[]', '"assets":[{"object_id":"x"}]'), False),
    (('"filename":"scene.html"', '"filename":"src/index.html"'), True),
    ((',"filename":"scene.html"', ""), True),
    (('"filename":"scene.html"', '"filename":null'), True),
], ids=["plain", "format-1.0", "format-1e0", "format-true", "size-float", "size-exponent", "entry-dotdot",
        "entry-not-html", "assets", "filename-differs", "filename-absent", "filename-null"])
def test_agent_and_runtime_agree_on_which_package_spellings_render(tmp_path, spelling, accepted):
    """The same bytes through Agent's gate and Runtime's own render freeze must give the same verdict."""
    from runtime_protocol.errors import ConflictError, ValidationError
    from runtime_protocol.service import RuntimeService
    from runtime_protocol.store import RealmStore

    old, new = spelling
    scene = _spelled((old, new)) if old else _scene()
    package_id = scene["source"]["objectId"]

    try:
        objects = live_scene_objects(_bundle(scene))
        agent = True
    except ValueError:
        objects, agent = {}, False

    root = tmp_path / "realm"
    RealmStore.initialize(root).close()
    service = RuntimeService(root)
    try:
        project = service.create_project({"slug": "parity", "name": "Parity"}, idempotency_key="project")["id"]
        service.ingest(project, scene["packageBody"].encode(), media_type="application/json",
                       original_name="scene.package.json", idempotency_key="package")
        try:
            body = json.loads(scene["packageBody"])
            html_bytes = scene["html"].encode()
            service.ingest(project, html_bytes, media_type="text/html", original_name="scene.html", idempotency_key="entry")
            if body["entry"]["object_id"] != "sha256:" + _digest(html_bytes):
                raise ValidationError("fixture entry identity")
            service.store._freeze_prepared_scene_objects(
                project, {"clips": [{"id": "s", "clipType": "haus.astrid.liveScene", "app": {"liveScene": scene}}]}, [])
            runtime = True
        except (ValidationError, ConflictError, ValueError, KeyError):
            runtime = False
    finally:
        service.close()
    assert agent is runtime is accepted, (agent, runtime)
    if accepted:
        assert {"sha256:" + digest for digest in objects} >= {package_id}


def _held_digests(realm, project_id) -> set[str]:
    return {row["digest"].removeprefix("sha256:") for row in realm.daemon.service.list_project_objects(project_id)["items"]}


@pytest.mark.integration
def test_the_worker_hosted_export_plan_exports_a_genuinely_inline_only_head(tmp_path, realm):
    """Runtime's own import command saves a head whose scene objects were never stored; the hosted action exports it."""
    from tests.helpers.hosted_actions import hosted_actions

    from astrid.sdk.timeline_import_prepare import prepare_import

    scene = _scene(html="<!doctype html><html><body>exported inline scene</body></html>")
    bundle = _bundle(scene)
    by_role = {item.role: item.digest for item in live_scene_objects(bundle).values()}
    package_digest, entry_digest = by_role["package"], by_role["entry"]

    # Establish the head: only the playable music is stored; the prepared head is saved by Runtime's import command.
    source = _project(realm.client, "source")
    _ingest(realm.client, source, MP3, "audio/mpeg", "score.mp3", "source-music")
    manifest = {"format": "astrid.timeline/1", "name": "Inline only", "media": [], "transcripts": [],
                "elements": inventory_elements(bundle)}
    prepared = prepare_import(bundle, manifest, [], source)
    committed = realm.client.timelines.import_timeline(source, {**prepared, "source": {"via": "cli"}}, idempotency_key="inline-head")
    assert committed.ok, committed.error
    timeline_id = prepared["timeline_id"]

    # Neither standalone scene object exists in Runtime, so only the inline bytes can supply them.
    held = _held_digests(realm, source)
    assert MP3_HEX in held and not {package_digest, entry_digest} & held
    for digest in (package_digest, entry_digest):
        with pytest.raises(Exception):
            realm.client._transport.get_project_object_location(source, "sha256:" + digest)

    with hosted_actions(realm.daemon, tmp_path / "host", "rendering.timeline_export_plan",
                        client_name="inline-only-export-test") as hosted:
        # The host leases this task with the worker credential, never the owner's.
        assert realm.daemon.worker_token != realm.daemon.token
        exported = hosted.invoke("rendering.timeline_export_plan", {"project": source, "timeline": timeline_id})
        plan = json.loads(hosted.client.media.read_bytes(exported.output("plan")["digest"]))
        summary = json.loads(hosted.client.media.read_bytes(exported.output("result")["digest"]))
    assert summary["media_count"] == 3  # the music and both scene objects, though only the music is stored
    assert {row["sha256"] for row in plan["media"]} == {MP3_HEX, package_digest, entry_digest}
    assert not {package_digest, entry_digest} & _held_digests(realm, source)  # exporting stores nothing

    archive_path = tmp_path / "exported.astrid"
    export_timeline(realm.client, source, timeline_id, archive_path, selection=plan)
    with zipfile.ZipFile(archive_path) as archive:
        assert archive.read(f"media/{entry_digest}") == scene["html"].encode()
        assert archive.read(f"media/{package_digest}") == scene["packageBody"].encode()

    target = _project(realm.client, "target")
    first = timeline_import.import_timeline(realm.client, archive_path, target)
    assert first["media"]["uploaded"] == 1 and first["scene_objects"]["uploaded"] == 2
    repeat = timeline_import.import_timeline(realm.client, archive_path, target)
    assert repeat["media"]["uploaded"] == repeat["scene_objects"]["uploaded"] == 0
    assert repeat["media"]["count"] == first["media"]["count"] == 1
    assert repeat["scene_objects"]["count"] == first["scene_objects"]["count"] == 2
    realm.daemon.stop()
    spec = _admit_canonical_render(realm.root, target, first["timeline_id"])["task"]["spec"]
    assert set(_scene_ids(scene)) <= set(spec["input_object_ids"])


@pytest.mark.integration
@pytest.mark.parametrize("alias", [False, True], ids=["canonical", "alias"])
def test_a_placed_childs_scene_imports_and_admits_a_canonical_render(tmp_path, realm, alias):
    """``local_clips`` and ``clip_type`` spell a placed child Runtime reads; its scene must travel and render."""
    scene = _scene(html="<!doctype html><html><body>an aliased child scene</body></html>")
    project_id = _project(realm.client, "aliased")
    archive = _placed_archive(tmp_path / "aliased.astrid", _placed_scene_bundle(scene, alias=alias))
    receipt = timeline_import.import_timeline(realm.client, archive, project_id)
    assert receipt["scene_objects"]["count"] == receipt["scene_objects"]["uploaded"] == 2
    again = timeline_import.import_timeline(realm.client, archive, project_id)
    assert again["scene_objects"]["uploaded"] == 0 and again["scene_objects"]["count"] == 2
    realm.daemon.stop()
    spec = _admit_canonical_render(realm.root, project_id, receipt["timeline_id"])["task"]["spec"]
    assert set(_scene_ids(scene)) <= set(spec["input_object_ids"])
    (frozen,) = spec["spec"]["inputs"]["timeline_authority"]["scene_objects"]
    assert {frozen["package_object_id"], frozen["entry_object_id"]} == set(_scene_ids(scene))
