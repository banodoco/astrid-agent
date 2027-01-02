from __future__ import annotations

import copy
import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.sdk import timeline_import
from astrid.sdk.remote import RemoteMedia
from astrid.sdk.timeline_export import export_plan, export_timeline
from astrid.sdk.workspace_client import WorkspaceClient


def _archive(path: Path, *, payload: bytes = b"media-content", media_rows=None, transcript_names=(), elements=()):
    digest = hashlib.sha256(payload).hexdigest()
    manifest = {
        "format": "astrid.timeline/1",
        "name": "Fixture",
        "media": media_rows if media_rows is not None else [
            {"sha256": digest, "size": len(payload), "media_type": "application/octet-stream", "original_name": "clip.bin"}
        ],
        "elements": list(elements),
        "transcripts": list(transcript_names),
    }
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        archive.writestr("manifest.json", json.dumps(manifest).encode())
        archive.writestr("timeline.json", json.dumps({"project_id": "source", "parent": {}, "placements": [], "shots": {}}).encode())
        archive.writestr(f"media/{digest}", payload)
    return manifest, digest


def _client(*, objects=(), prepared=None, uploads=None, commit_result=None):
    uploads = uploads if uploads is not None else []
    prepared = prepared or {"timeline_id": "fresh", "name": "Imported", "publication": {"dependency_manifest": {"media": []}}, "text_bindings": [], "differences": {"missing_effects": [], "different_effects": []}}
    calls = []

    class Media:
        def import_stream(self, **kwargs):
            raw = bytearray()
            while True:
                chunk = kwargs["stream"].read(5)
                if not chunk:
                    break
                raw.extend(chunk)
            uploads.append((kwargs, bytes(raw)))
            return SimpleNamespace(ok=True, data={"object_id": kwargs["expected_digest"]})

    class Timelines:
        def import_timeline(self, project_id, body, *, idempotency_key):
            calls.append((project_id, body, idempotency_key))
            return SimpleNamespace(ok=True, data=commit_result or {
                "timeline_id": "fresh", "name": "Imported", "new_head": "head",
                "media": {"count": len(uploads), "bytes": sum(len(raw) for _, raw in uploads)},
            })

    client = SimpleNamespace(
        projects=SimpleNamespace(show=lambda ref: SimpleNamespace(ok=True, data={"project_id": "target"})),
        media=Media(),
        timelines=Timelines(),
        _transport=SimpleNamespace(list_project_objects=lambda *_a, **_k: (list(objects), None)),
    )
    return client, uploads, calls, prepared


def test_import_streams_verified_objects_and_augments_receipt(tmp_path, monkeypatch):
    path = tmp_path / "fixture.astrid"
    manifest, digest = _archive(path)
    uploads = []
    prepared = {"timeline_id": "fresh", "name": "Imported", "publication": {"dependency_manifest": {"media": [{"media_id": "sha256:" + digest}]}}, "text_bindings": [], "differences": {"missing_effects": [], "different_effects": []}}
    client, _uploads, commits, _ = _client(uploads=uploads)
    monkeypatch.setattr(timeline_import, "prepare_import", lambda *args, **kwargs: prepared)
    result = timeline_import.import_timeline(client, path, "target")
    assert len(uploads) == 1
    upload_kwargs, raw = uploads[0]
    assert raw == b"media-content"
    assert upload_kwargs["expected_digest"] == "sha256:" + digest
    assert upload_kwargs["filename"] == "clip.bin"
    assert result["media"]["uploaded"] == 1
    assert result["media"]["uploaded_bytes"] == len(raw)
    assert commits and commits[0][0] == "target"
    assert commits[0][1] == {**prepared, "source": {"via": "cli"}}
    assert manifest["media"][0]["sha256"] == digest


def test_import_skips_only_target_project_managed_objects(tmp_path, monkeypatch):
    path = tmp_path / "fixture.astrid"
    _manifest, digest = _archive(path)
    uploads = []
    prepared = {"timeline_id": "fresh", "name": "Imported", "publication": {"dependency_manifest": {"media": [{"media_id": "sha256:" + digest}]}}, "text_bindings": [], "differences": {"missing_effects": [], "different_effects": []}}
    client, _uploads, _commits, _ = _client(
        objects=[{"object_id": "sha256:" + digest, "digest": digest, "relation": "managed"}], uploads=uploads,
    )
    monkeypatch.setattr(timeline_import, "prepare_import", lambda *args, **kwargs: prepared)
    result = timeline_import.import_timeline(client, path, "target")
    assert uploads == []
    assert result["media"]["uploaded"] == 0
    assert result["media"]["uploaded_bytes"] == 0


def test_import_does_not_skip_nonmanaged_or_relationless_project_object(tmp_path, monkeypatch):
    path = tmp_path / "referenced-only.astrid"
    _manifest, digest = _archive(path)
    prepared = {"timeline_id": "fresh", "name": "Imported", "publication": {"dependency_manifest": {"media": [{"media_id": "sha256:" + digest}]}}, "text_bindings": [], "differences": {"missing_effects": [], "different_effects": []}}
    uploads = []
    client, _uploads, _commits, _ = _client(
        objects=[
            {"object_id": "sha256:" + digest, "digest": digest, "relation": "promoted"},
            {"object_id": "sha256:" + digest, "digest": digest},
        ],
        uploads=uploads,
    )
    monkeypatch.setattr(timeline_import, "prepare_import", lambda *args, **kwargs: prepared)
    result = timeline_import.import_timeline(client, path, "target")
    assert len(uploads) == 1
    assert result["media"]["uploaded"] == 1


def test_import_uses_project_object_reference_for_large_commit_body(tmp_path, monkeypatch):
    path = tmp_path / "large-commit.astrid"
    _manifest, digest = _archive(path)
    uploads = []
    prepared = {"timeline_id": "fresh", "name": "Imported", "publication": {"dependency_manifest": {"media": [{"media_id": "sha256:" + digest}]}}, "text_bindings": [], "differences": {"missing_effects": [], "different_effects": []}}
    client, _uploads, commits, _ = _client(uploads=uploads)
    prepared["large_metadata"] = "x" * (768 * 1024)
    monkeypatch.setattr(timeline_import, "prepare_import", lambda *args, **kwargs: prepared)
    result = timeline_import.import_timeline(client, path, "target")
    assert len(uploads) == 2
    upload_kwargs, raw = uploads[-1]
    digest = hashlib.sha256(raw).hexdigest()
    assert upload_kwargs["media_type"] == "application/json"
    assert upload_kwargs["filename"] == "prepared-timeline-import.json"
    assert upload_kwargs["expected_digest"] == "sha256:" + digest
    assert commits[0][1] == {"prepared_object_id": "sha256:" + digest, "source": {"via": "cli"}}
    assert result["media"]["uploaded"] == 1


def test_import_rejects_bad_digest_and_custom_effect_before_upload(tmp_path, monkeypatch):
    path = tmp_path / "bad.astrid"
    expected = b"expected"
    actual = b"tampered"
    digest = hashlib.sha256(expected).hexdigest()
    manifest = {"format": "astrid.timeline/1", "name": "Fixture", "media": [
        {"sha256": digest, "size": len(expected), "media_type": "application/octet-stream", "original_name": "clip.bin"}
    ], "elements": [], "transcripts": []}
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("timeline.json", json.dumps({"project_id": "source", "parent": {}, "placements": [], "shots": {}}))
        archive.writestr("media/" + digest, actual)
    uploads = []
    client, _uploads, _commits, _prepared = _client(uploads=uploads)
    with pytest.raises(ValueError, match="failed size or SHA-256"):
        timeline_import.import_timeline(client, path, "target")
    assert uploads == []

    path = tmp_path / "custom.astrid"
    _archive(path, elements=[{"packId": "project_pack", "kind": "effect", "id": "custom", "revision": "", "pinned": False}])
    with pytest.raises(Exception, match="custom effect custom"):
        timeline_import.import_timeline(client, path, "target")
    assert uploads == []


def test_import_requires_exact_prepared_media_closure_and_upload_identity(tmp_path, monkeypatch):
    path = tmp_path / "extra.astrid"
    _manifest, digest = _archive(path)
    client, uploads, _commits, _ = _client()
    prepared = {"timeline_id": "fresh", "name": "Imported", "publication": {"dependency_manifest": {"media": []}}, "text_bindings": [], "differences": {"missing_effects": [], "different_effects": []}}
    monkeypatch.setattr(timeline_import, "prepare_import", lambda *args, **kwargs: prepared)
    with pytest.raises(ValueError, match="unreferenced"):
        timeline_import.import_timeline(client, path, "target")
    assert not uploads

    prepared["publication"]["dependency_manifest"]["media"] = [{"media_id": "sha256:" + digest}]
    client.media.import_stream = lambda **kwargs: SimpleNamespace(ok=True, data={"filename": kwargs["filename"]})
    with pytest.raises(ValueError, match="no object identity"):
        timeline_import.import_timeline(client, path, "target")


def test_import_rejects_unsafe_archive_paths_and_compressed_entries(tmp_path):
    path = tmp_path / "unsafe.astrid"
    digest = hashlib.sha256(b"x").hexdigest()
    manifest = {"format": "astrid.timeline/1", "media": [], "elements": [], "transcripts": []}
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("timeline.json", "{}")
        archive.writestr("../media/" + digest, b"x")
    with pytest.raises(ValueError, match="unsafe entry name"):
        timeline_import.import_timeline(SimpleNamespace(), path, "target")
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        archive.writestr("timeline.json", "{}")
    with pytest.raises(ValueError, match="compressed; stored entries"):
        timeline_import.import_timeline(SimpleNamespace(), path, "target")


def test_workspace_client_stream_and_import_methods_keep_publish_signature():
    calls = []

    class Generated:
        def publish_parent_composition(self, *args, **kwargs):
            calls.append(("publish", args, kwargs))
            return {"ok": True}
        def ingest_project_object_stream(self, *args, **kwargs):
            calls.append(("stream", args, kwargs))
            return {"ok": True}
        def import_timeline(self, *args, **kwargs):
            calls.append(("import", args, kwargs))
            return {"ok": True}

    workspace = WorkspaceClient.__new__(WorkspaceClient)
    workspace._generated = Generated()
    workspace.publish_parent_composition("project", "timeline", {"clips": []}, idempotency_key="publish-key")
    stream = io.BytesIO(b"stream")
    workspace.ingest_project_object_stream("project", stream, size=6, media_type="application/octet-stream",
                                           filename="a.bin", expected_digest="sha256:" + "a" * 64,
                                           idempotency_key="upload-key")
    workspace.import_timeline("project", {"timeline_id": "new"}, idempotency_key="import-key")
    assert calls[0] == ("publish", ("project", "timeline", {"clips": []}), {"idempotency_key": "publish-key"})
    assert calls[1][0] == "stream" and calls[1][1] == ("project", stream)
    assert calls[1][2]["expected_digest"] == "sha256:" + "a" * 64
    assert calls[2] == ("import", ("project", {"timeline_id": "new"}), {"idempotency_key": "import-key"})


def test_sdk_export_then_import_round_trips_unknown_unpinned_effect(tmp_path):
    fixture_path = Path(__file__).parents[1] / "editing_scenarios" / "fixtures" / "empty.json"
    source = json.loads(fixture_path.read_text(encoding="utf-8"))
    source["project_id"] = "source-project"
    source["timeline_id"] = "source-timeline"
    source["placements"] = []
    source["shots"] = {}
    unknown_id = "effect-not-in-source-catalog"
    clip = {"id": "unknown-occurrence", "clipType": unknown_id, "track": "effects", "at": 0, "hold": 1}
    source["parent"]["clips"] = [clip]
    source["parent"]["config"]["clips"] = [clip]

    calls = []

    class Transport:
        def list_timelines(self, _project, *, cursor=None, limit=50):
            return ([{"timeline_id": "source-timeline", "name": "Unknown effect fixture"}], None)

        def list_documents(self, _project, *, cursor=None, limit=50, kind=None):
            return ([], None)

        def list_project_objects(self, _project, *, cursor=None, limit=100):
            return ([], None)

    class Timelines:
        def open_bundle(self, _project, _timeline):
            return SimpleNamespace(ok=True, data={
                "bundle": source, "project_id": "source-project", "timeline_id": "source-timeline",
            })

        def import_timeline(self, project_id, body, *, idempotency_key):
            calls.append((project_id, body, idempotency_key))
            return SimpleNamespace(ok=True, data={"timeline_id": body["timeline_id"], "name": body["name"]})

    class Media:
        def import_stream(self, **kwargs):
            pytest.fail(f"empty fixture unexpectedly uploaded media: {kwargs.get('filename')}")

    client = SimpleNamespace(
        projects=SimpleNamespace(show=lambda _project: SimpleNamespace(ok=True, data={"project_id": "target-project"})),
        timelines=Timelines(), media=Media(), _transport=Transport(),
    )
    archive_path = tmp_path / "unknown-effect.astrid"
    export_timeline(client, "source-project", "source-timeline", archive_path)

    with zipfile.ZipFile(archive_path) as archive:
        exported_manifest = json.loads(archive.read("manifest.json"))
    unresolved = next(row for row in exported_manifest["elements"] if row["id"] == unknown_id)
    assert unresolved == {"packId": "", "kind": "effect", "id": unknown_id, "revision": "", "pinned": False}

    receipt = timeline_import.import_timeline(client, archive_path, "target-project")
    assert len(calls) == 1
    project_id, body, _key = calls[0]
    assert project_id == "target-project"
    assert any(clip.get("clipType") == unknown_id
               for clip in body["publication"]["parent_composition"]["clips"])
    assert body["differences"]["missing_effects"] == [unresolved]
    assert body["differences"]["different_effects"] == []
    assert receipt["missing_effects"] == [unresolved]


def test_export_cli_uses_selected_project_when_option_is_omitted(tmp_path, monkeypatch):
    from astrid.packs.timeline import cli as timeline_cli

    class Client:
        def __init__(self):
            self.selected = []
            self.projects = SimpleNamespace(show=lambda ref: SimpleNamespace(ok=True, data={"project_id": ref}))
            self.timelines = SimpleNamespace(_resolve_project_ref=self.resolve)

        def resolve(self, ref):
            self.selected.append(ref)
            return SimpleNamespace(ok=True, data="selected-project")

    client = Client()
    parser = timeline_cli.build_parser(client)
    parsed = parser.parse_args(["export", "main", "--out", str(tmp_path / "empty.astrid")])
    assert parsed.project is None
    monkeypatch.setattr(timeline_import, "prepare_import", lambda *_args, **_kwargs: {})
    from astrid.sdk import timeline_export, timeline_transfer
    # The CLI previews the selection (timeline_transfer.export_plan), then
    # export_timeline re-reads it (timeline_export.export_plan) before writing:
    # both reads must resolve the selected project from an omitted option.
    stub = lambda _client, project, _timeline, *, selection=None: (  # noqa: E731
        timeline_export._resolve_project(_client, project) and {
            "manifest": {"format": "astrid.timeline/1", "name": "Fixture", "media": [], "transcripts": []},
            "timeline": {}, "transcripts": {}, "media": [],
            "selection": {"mode": "referenced", "referenced": [], "extra": [], "excluded": []},
        }
    )
    monkeypatch.setattr(timeline_export, "export_plan", stub)
    monkeypatch.setattr(timeline_transfer, "export_plan", stub)
    assert parsed.handler(parsed) == 0
    assert client.selected == [None, None]


def test_remote_media_import_file_streams_path_and_keeps_thumbnail_path(tmp_path, monkeypatch):
    path = tmp_path / "clip.mp4"
    path.write_bytes(b"video bytes")
    calls = []

    class Generated:
        def ingest_project_object_stream(self, project, stream, **kwargs):
            chunks = []
            while True:
                chunk = stream.read(4)
                if not chunk:
                    break
                chunks.append(chunk)
            calls.append((project, b"".join(chunks), kwargs))
            return {"object_id": "sha256:" + "a" * 64, "filename": "clip.mp4"}

    workspace = WorkspaceClient.__new__(WorkspaceClient)
    workspace._generated = Generated()
    workspace.actor_id = None
    workspace._last_handshake = None
    captured = []
    monkeypatch.setattr("astrid.core.execution.thumbnail_backfill.ensure_imported_source_thumbnail",
                        lambda _client, **kwargs: captured.append(kwargs) or None)
    result = RemoteMedia(workspace).import_file(project="project", path=path, idempotency_key="file-key")
    assert result.ok
    assert calls[0][0:2] == ("project", b"video bytes")
    assert calls[0][2]["size"] == path.stat().st_size
    assert captured[0]["source_path"] == path
    assert "source_bytes" not in captured[0]


@pytest.mark.integration
def test_cross_realm_timeline_export_import_reload_and_reimport(tmp_path, real_runtime, capsys):
    from astrid.packs.timeline import cli as timeline_cli
    from astrid.sdk.remote import RemoteAstridClient
    from astrid.sdk.timeline_checkout import Checkout
    from astrid.sdk.timeline_duplicate import assert_copy_equals_source, id_map
    from astrid.sdk.timeline_import_prepare import _document_id
    from astrid.sdk.workspace_client import WorkspaceClient
    from tests.timeline.test_authoring_bundle import AUDIO, OLD, _closure, _digest, _replace_values

    source_daemon = real_runtime(tmp_path / "source-realm", support_root=tmp_path / "source-support")
    target_daemon = real_runtime(tmp_path / "target-realm", support_root=tmp_path / "target-support")
    source_workspace = WorkspaceClient(source_daemon.endpoint, source_daemon.token)
    target_workspace = WorkspaceClient(target_daemon.endpoint, target_daemon.token)
    source = RemoteAstridClient(source_workspace)
    target = RemoteAstridClient(target_workspace)

    source_project = source.projects.create(slug="xfer-source", name="Transfer source", idempotency_key="source-project")
    target_project = target.projects.create(slug="xfer-target", name="Transfer target", idempotency_key="target-project")
    assert source_project.ok and target_project.ok
    source_id, target_id = source_project.data["project_id"], target_project.data["project_id"]
    source.projects.select(source_id, idempotency_key="select-source")
    target.projects.select(target_id, idempotency_key="select-target")

    picture = source.media.import_bytes(project=source_id, data=b"roundtrip-picture", filename="picture.png",
                                        media_type="image/png", idempotency_key="picture")
    audio = source.media.import_bytes(project=source_id, data=b"roundtrip-voice", filename="voice.wav",
                                      media_type="audio/wav", idempotency_key="voice")
    music = source.media.import_bytes(project=source_id, data=b"roundtrip-music", filename="music.wav",
                                      media_type="audio/wav", idempotency_key="music")
    assert picture.ok and audio.ok and music.ok
    picture_id, audio_id, music_id = (picture.data["object_id"], audio.data["object_id"], music.data["object_id"])

    source_workspace.create_timeline(source_id, "main", name="Source film", idempotency_key="source-timeline")
    source.shots.create(project=source_id, shot={"shot_id": "shot-shared", "name": "Opening"},
                        idempotency_key="source-shot")
    narration = "Narration — café"
    binding_result = source.shots.set_text_binding(project=source_id, shot_id="shot-shared",
                                                    kind="voiceover_script", text=narration,
                                                    expected_head=0, idempotency_key="source-binding")
    assert binding_result.ok
    binding_pin = binding_result.data

    parent, shots, internals = _closure(shared=True)
    for occurrence in parent["payload"]["occurrences"]:
        occurrence["source_offset"] = {"start": 0, "end": 0}
    shots[0]["payload"]["text_bindings"] = [{**binding_pin, "text": narration}]
    shots[0]["payload"]["items"].append({"item_id": "music-item", "media_id": music_id,
                                          "source_frame": None, "metadata": {"role": "music"}})
    replacements = {OLD: picture_id, AUDIO: audio_id, "project-1": source_id}
    parent = _replace_values(parent, replacements)
    shots = _replace_values(shots, replacements)
    internals = _replace_values(internals, replacements)
    internal = internals[0]["payload"]
    internal["tracks"].append({"id": "music", "kind": "audio"})
    internal["registry"]["assets"]["music"] = {"media_id": music_id, "type": "audio"}
    internal["clips"].append({"id": "music-bed", "track": "music", "clipType": "media",
                              "asset": "music", "at": 0, "hold": 2})
    internal["clips"][1]["app"] = {"astrid": {"words": [[0.1, 0.5, "café"]]}}

    transcript = {"schema": "media.transcript/v1", "media_id": audio_id, "source_id": "whisper",
                  "segments": [{"id": "line-1", "start": 0.1, "end": 0.5, "text": "café",
                                "words": [{"id": "word-1", "start": 0.1, "end": 0.5, "text": "café"}]}]}
    transcript_doc = source.documents.create(project=source_id, kind="media.transcript", content=transcript,
                                             idempotency_key="source-transcript")
    assert transcript_doc.ok
    parent["payload"]["config"]["bundle"] = {
        "chapters": [{"name": "01 Opening", "from": "occ-1"}],
        "transcriptReferences": {"schema": "media.transcript.references/v1", "associations": [
            {"assetId": "voice", "documentId": transcript_doc.data["document_id"]}
        ]},
    }
    parent["content_digest"] = _digest(parent["payload"])
    shots[0]["content_digest"] = _digest(shots[0]["payload"])
    internals[0]["content_digest"] = _digest(internals[0]["payload"])
    publication = {
        "project_id": source_id, "timeline_id": "main", "expected_head": None,
        "parent_revision_id": "source-parent", "parent_composition": parent["payload"],
        "shot_revisions": shots, "internal_timeline_revisions": internals,
    }
    from tests.helpers.trusted_seed import seed_trusted_parent

    # The retired composition-revisions save route is gone; store the source parent chain through the
    # timeline commit acceptance boundary (TEST SETUP, not Agent semantic acceptance).
    published = seed_trusted_parent(source_daemon.service, publication, idempotency_key="source-publish")
    assert published

    archive_path = tmp_path / "film.astrid"
    export_parsed = timeline_cli.build_parser(source).parse_args(["export", "main", "--out", str(archive_path), "--json"])
    assert export_parsed.project is None
    assert export_parsed.handler(export_parsed) == 0
    capsys.readouterr()
    assert archive_path.is_file()

    # The public CLI resolves the selected target project when --project is absent.
    import_parsed = timeline_cli.build_parser(target).parse_args(["import", str(archive_path), "--json"])
    assert import_parsed.project is None
    assert import_parsed.handler(import_parsed) == 0
    first_cli = json.loads(capsys.readouterr().out)
    first = first_cli["data"]
    first_id = first["timeline_id"]
    assert first_id != "main" and first["media"]["uploaded"] >= 3

    from astrid.sdk.timeline_transfer import export_plan, import_timeline
    source_plan = export_plan(source, source_id, "main")
    target_reload = Checkout.open(target_id, first_id, client=target)
    source_bundle = source_plan["timeline"]
    target_bundle = target_reload.bundle
    shot_map = id_map(dict.fromkeys(str(row["shot_id"]) for row in source_bundle["placements"]), first_id)
    assert_copy_equals_source(source_bundle, target_bundle, shot_map)
    source_chapter = source_bundle["parent"]["config"]["bundle"]["chapters"][0]
    target_chapter = target_bundle["parent"]["config"]["bundle"]["chapters"][0]
    assert target_chapter["name"] == source_chapter["name"]
    assert target_chapter["from"] == target_bundle["placements"][0]["occurrence_id"]
    target_internal = target_bundle["shots"][target_bundle["placements"][0]["shot_id"]]["internal_timeline"]
    assert any(row["track"] == "music" and row["id"] == "music-bed" for row in target_internal["clips"])
    assert any(row.get("app", {}).get("astrid", {}).get("words") == [[0.1, 0.5, "café"]]
               for row in target_internal["clips"])
    target_shot = target_bundle["placements"][0]["shot_id"]
    shot_row = target.shots.show(target_id, target_shot)
    assert shot_row.ok and shot_row.data.get("items")
    text_rows = target.shots.list_text_bindings(target_id, shot_id=target_shot, include_text=True)
    assert text_rows.ok and text_rows.data[0][0]["text"] == narration
    target_binding_media = text_rows.data[0][0]["media_id"]
    assert target.media.show(target_id, target_binding_media).ok

    transcript_id = _document_id(target_id, audio_id, "whisper")
    loaded_reference = target_bundle["parent"]["config"]["bundle"]["transcriptReferences"]["associations"][0]["documentId"]
    assert loaded_reference == transcript_id
    assert target.documents.show(transcript_id, project=target_id).ok

    second = import_timeline(target, archive_path, target_id)
    assert second["timeline_id"] != first_id
    assert second["media"]["uploaded"] == 0
    assert not second.get("transcript_conflicts")
    changed = {**transcript, "segments": [{**transcript["segments"][0], "start": 0.2, "end": 0.6, "text": "different",
                                            "words": [{"id": "word-2", "start": 0.2, "end": 0.6,
                                                       "text": "different"}]}]}
    existing_doc = target.documents.show(transcript_id, project=target_id)
    updated = target.documents.update(transcript_id, project=target_id, content=changed,
                                      expected_version=existing_doc.data["version"], idempotency_key="change-transcript")
    assert updated.ok
    third = import_timeline(target, archive_path, target_id)
    assert third["timeline_id"] not in {first_id, second["timeline_id"]}
    assert third["media"]["uploaded"] == 0
    assert third["transcript_conflicts"] and third["transcript_conflicts"][0]["document_id"] == transcript_id

    invalid = target.timelines.import_timeline(target_id, {"timeline_id": "bad-import"}, idempotency_key="bad-import")
    assert not invalid.ok and invalid.error.code in {"validation_error", "not_found"}


def test_sdk_export_then_import_preserves_track_placement_markers(tmp_path):
    fixture_path = Path(__file__).parents[1] / "editing_scenarios" / "fixtures" / "empty.json"
    source = json.loads(fixture_path.read_text(encoding="utf-8"))
    source["project_id"] = "source-project"
    source["timeline_id"] = "source-timeline"
    source["placements"] = []
    source["shots"] = {}
    unknown_id = "effect-not-in-source-catalog"
    clip = {"id": "unknown-occurrence", "clipType": unknown_id, "track": "effects", "at": 0, "hold": 1}
    source["parent"]["clips"] = [clip]
    source["parent"]["config"]["clips"] = [clip]

    source['parent']['config']['tracks'] = [{'id': 'effects', 'kind': 'visual', 'label': 'Effects', 'app': {'clipPlacementVersion': 1, 'scaleAppliesToPositionedClips': True}}]
    calls = []

    class Transport:
        def list_timelines(self, _project, *, cursor=None, limit=50):
            return ([{"timeline_id": "source-timeline", "name": "Unknown effect fixture"}], None)

        def list_documents(self, _project, *, cursor=None, limit=50, kind=None):
            return ([], None)

        def list_project_objects(self, _project, *, cursor=None, limit=100):
            return ([], None)

    class Timelines:
        def open_bundle(self, _project, _timeline):
            return SimpleNamespace(ok=True, data={
                "bundle": source, "project_id": "source-project", "timeline_id": "source-timeline",
            })

        def import_timeline(self, project_id, body, *, idempotency_key):
            calls.append((project_id, body, idempotency_key))
            return SimpleNamespace(ok=True, data={"timeline_id": body["timeline_id"], "name": body["name"]})

    class Media:
        def import_stream(self, **kwargs):
            pytest.fail(f"empty fixture unexpectedly uploaded media: {kwargs.get('filename')}")

    client = SimpleNamespace(
        projects=SimpleNamespace(show=lambda _project: SimpleNamespace(ok=True, data={"project_id": "target-project"})),
        timelines=Timelines(), media=Media(), _transport=Transport(),
    )
    archive_path = tmp_path / "unknown-effect.astrid"
    export_timeline(client, "source-project", "source-timeline", archive_path)

    with zipfile.ZipFile(archive_path) as archive:
        exported_manifest = json.loads(archive.read("manifest.json"))
    unresolved = next(row for row in exported_manifest["elements"] if row["id"] == unknown_id)
    assert unresolved == {"packId": "", "kind": "effect", "id": unknown_id, "revision": "", "pinned": False}

    receipt = timeline_import.import_timeline(client, archive_path, "target-project")
    assert len(calls) == 1
    assert calls[0][1]['publication']['parent_composition']['config']['tracks'][0]['app'] == {
        'clipPlacementVersion': 1, 'scaleAppliesToPositionedClips': True}
    project_id, body, _key = calls[0]
    assert project_id == "target-project"
    assert any(clip.get("clipType") == unknown_id
               for clip in body["publication"]["parent_composition"]["clips"])
    assert body["differences"]["missing_effects"] == [unresolved]
    assert body["differences"]["different_effects"] == []
    assert receipt["missing_effects"] == [unresolved]


# --- ARC-6 (Plan 137): reopen the selected SDK archive --------------------
# The ARC-2 synthetic fixture (fields.md P1 to P4) mapped onto the real
# writer locations, as in ARC-4's export tests, but carried through a real
# SDK export and a real SDK import instead of a mocked prepare step. Media
# and transcript bytes, entry digests, document-id remaps and the manifest
# rows below are pinned literals; the declared managed copy identifies the
# one included media object at every stage.

_ARC6_HEX = "516d04048af9b86d7cffcfc63e3004e68c8502b14efa24be37ba109afd5f6f7b"
_ARC6_M = "sha256:" + _ARC6_HEX
_ARC6_MA = "media/" + _ARC6_HEX
_ARC6_BYTES = b"ARC2 declared managed copy\n"
_ARC6_B_HEX = "5d483804b806043396a23ac8009a598e843898237a46d0e02f2865ac6f98eeca"
_ARC6_B_BYTES = b"ARC2 synthetic media B\n"
_ARC6_EXTRA_HEX = "609b6349eddb982b179d1ee5f9bb27616aea7ce68005a88e21043dcc17b833b1"
_ARC6_EXTRA_BYTES = b"ARC2 undeclared extra\n"
_ARC6_SUBSTITUTED = b"ARC2 declaXed managed copy\n"
_ARC6_SUBSTITUTED_DIGEST = "9aec2c1624387da536e93cb6e76583635ef1990472f7bc902b01868dc2508ba6"
_ARC6_SRC = "project-arc2-src"
_ARC6_DST = "project-arc2-dest"
_ARC6_REF_SRC = "transcript:82142fd2919be9ea0b11595e9eff1ed1bb11a01c0a4b6ab5e394d50c1b926d5e"
_ARC6_REF_DST = "transcript:d305e3e7daf45c9fe5f12eb0c34fa761cbfc70321df29801cabd816e56b84640"
_ARC6_DOCS = {  # source_id: (source document id, destination document id, text, pinned entry digest)
    "arc2-ref": (_ARC6_REF_SRC, _ARC6_REF_DST, "referenced transcript body ARC2-REF",
                 "1904a9cb4673596ee27612d4c947e48fddcaafe59e2a6c051208d13498fd6fad"),
    "arc2-extra": ("transcript:325105e1c344341da38625f2ea484d45530b280919a3421b8a8f860b27cfa955",
                   "transcript:42c3a08ba38d8ea4a51c90a3cb364e5fdeb6e9e828ada8b75216e8ad8f11972a",
                   "extra transcript body ARC2-EXTRA",
                   "5fb645a4126e18761879ba6bc1a3c96c2d6699ef95858f8853d11b03e4f96b72"),
    "arc2-draft": ("transcript:76c6447090aa9cecdb4393d8243e36e2400e31e4335bcc9a2251c121b575b8ae",
                   "transcript:c0f47466a95b82838cb43d3ec615214311e042f0c6f53bdbaca9de4273c4c34c",
                   "draft transcript body ARC2-DRAFT",
                   "7c7088a92bd9c3ef445de5014b910911c02ab907df805098877eac7d8d3207e8"),
    "arc2-prod": ("transcript:875672314d388e2c2ca7e6da598a92648977e8dcee6283957a86df7d4245abf1",
                  "transcript:2eff5700b5cba8303272ca0670820dfd92b9ca72df7c78fd6a7878e4c917b656",
                  "production transcript body ARC2-PROD",
                  "bc55629bcb8890f1af6850bbb62c33f1be6717823f5b3d5dd61a9bb18433662f"),
}
_ARC6_NS = "urn:arc2:examples:opaque"
_ARC6_ASSOC = {"assetId": "asset-arc2-a", "documentId": _ARC6_REF_SRC}
_ARC6_OPAQUE = {
    "source": "/shots/1",
    "media": "/assets/2",
    "destination": "/shots/0",
    "transition": "crossfade",
    "clipType": "note-only-clip",
    "transcriptReferences": {"schema": "media.transcript.references/v1", "associations": [dict(_ARC6_ASSOC)]},
}
_ARC6_MANAGED = {"digest": _ARC6_M, "entry": _ARC6_MA}
_ARC6_SOURCE_PATH = "/srv/arc2-fixtures/media-a.bin"
_ARC6_NOTES = "transition near clipTypeB refers to media-a"
_ARC6_ELEMENTS = [
    {"packId": "arc2.synthetic-pack", "kind": "transition", "id": "effect-arc2-real",
     "revision": None, "pinned": False},
]
_ARC6_ASSET = {"media_id": _ARC6_M, "managedCopy": dict(_ARC6_MANAGED)}
_ARC6_MANIFEST_KEYS = {"format", "name", "exported_at", "astrid", "theme", "media", "elements", "transcripts"}


def _arc6_entry(source_id):
    return "transcripts/" + _ARC6_HEX + "." + source_id + ".json"


def _arc6_bundle(associations=(_ARC6_ASSOC,)):
    fixture_path = Path(__file__).parents[1] / "editing_scenarios" / "fixtures" / "empty.json"
    bundle = json.loads(fixture_path.read_text(encoding="utf-8"))
    bundle["project_id"] = _ARC6_SRC
    bundle["timeline_id"] = "main"
    shot = bundle["shots"]["A"]
    shot["payload"]["notes"] = _ARC6_NOTES
    shot["payload"]["opaque"] = {"transcriptReferences": {"associations": [{"documentId": "transcript:opaque-only"}]}}
    shot["base_payload"]["notes"] = _ARC6_NOTES
    for holder in ("internal_timeline", "base_internal_timeline"):
        entry = {**_ARC6_ASSET, "source": _ARC6_SOURCE_PATH}
        shot[holder]["registry"]["assets"] = {"asset-arc2-a": entry}
        clip = shot[holder]["clips"][0]
        clip["clipType"] = "video"
        clip["asset"] = "asset-arc2-a"
        clip["transition"] = {"id": "effect-arc2-real", "packId": "arc2.synthetic-pack", "kind": "transition"}
    references = {"schema": "media.transcript.references/v1",
                  "associations": [dict(row) for row in associations]}
    bundle["parent"]["config"]["bundle"] = {"transcriptReferences": copy.deepcopy(references)}
    bundle["base_parent_payload"]["config"]["bundle"] = {"transcriptReferences": copy.deepcopy(references)}
    bundle["parent"]["registry"] = {"assets": {
        "asset-arc2-a": {**_ARC6_ASSET, "source": _ARC6_SOURCE_PATH},
        "asset-arc2-b": {},
        "asset-arc2-c": {},
    }}
    bundle["parent"]["extension_fields"] = {_ARC6_NS: copy.deepcopy(_ARC6_OPAQUE)}
    bundle["extensions"] = {_ARC6_NS: copy.deepcopy(_ARC6_OPAQUE)}
    return bundle


class _Arc6Transport:
    """Source-realm fake: four matching transcripts, one verified media object."""

    def __init__(self):
        self.streamed = []

        def request(_method, path, *, expected, response_reader):
            self.streamed.append(path)
            response_reader(io.BytesIO(_ARC6_BYTES))

        self._generated = SimpleNamespace(_request=request)

    def list_timelines(self, _project, *, cursor=None, limit=50):
        return ([{"timeline_id": "main", "name": "ARC2 film"}], None)

    def list_documents(self, _project, *, cursor=None, limit=50, kind=None):
        return ([{"document_id": document_id, "kind": "media.transcript", "content": {
            "media_id": _ARC6_M, "schema": "media.transcript/v1", "source_id": source_id, "text": text}}
            for source_id, (document_id, _dest, text, _digest) in _ARC6_DOCS.items()], None)

    def list_project_objects(self, _project, *, cursor=None, limit=100):
        return ([], None)

    def get_project_object_location(self, _project, object_id):
        assert object_id == _ARC6_M
        return {"verified": True, "object_id": _ARC6_M, "digest": _ARC6_HEX,
                "size": len(_ARC6_BYTES), "media_type": "application/octet-stream",
                "filename": "media-a.bin"}


def _arc6_source(bundle):
    transport = _Arc6Transport()

    class Timelines:
        def open_bundle(self, _project, _timeline):
            return SimpleNamespace(ok=True, data={
                "bundle": copy.deepcopy(bundle), "project_id": _ARC6_SRC, "timeline_id": "main"})

    client = SimpleNamespace(
        projects=SimpleNamespace(show=lambda _ref: SimpleNamespace(ok=True, data={"project_id": _ARC6_SRC})),
        timelines=Timelines(), _transport=transport,
    )
    return client, transport


def _arc6_export(tmp_path, bundle, selection, name="selected.astrid"):
    client, transport = _arc6_source(bundle)
    plan = export_plan(client, _ARC6_SRC, "main", selection=selection)
    path = tmp_path / name
    export_timeline(client, _ARC6_SRC, "main", path, selection=plan)
    return path, plan, transport


def _arc6_target():
    uploads = []
    commits = []

    class Media:
        def import_stream(self, **kwargs):
            raw = bytearray()
            while True:
                chunk = kwargs["stream"].read(5)
                if not chunk:
                    break
                raw.extend(chunk)
            uploads.append((kwargs, bytes(raw)))
            return SimpleNamespace(ok=True, data={"object_id": kwargs["expected_digest"]})

    class Timelines:
        def import_timeline(self, project_id, body, *, idempotency_key):
            commits.append((project_id, body, idempotency_key))
            return SimpleNamespace(ok=True, data={"timeline_id": body["timeline_id"], "name": body["name"]})

    client = SimpleNamespace(
        projects=SimpleNamespace(show=lambda ref: SimpleNamespace(ok=True, data={"project_id": ref})),
        timelines=Timelines(), media=Media(),
        _transport=SimpleNamespace(list_project_objects=lambda *_args, **_kwargs: ([], None)),
    )
    return client, uploads, commits


def _arc6_rewrite(path, out, *, manifest=None, replacements=None, additions=None):
    with zipfile.ZipFile(path) as archive:
        bodies = {entry: archive.read(entry) for entry in archive.namelist()}
    if manifest is not None:
        decoded = json.loads(bodies["manifest.json"])
        manifest(decoded)
        bodies["manifest.json"] = json.dumps(
            decoded, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if replacements:
        bodies.update(replacements)
    if additions:
        bodies.update(additions)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as archive:
        for entry, body in bodies.items():
            archive.writestr(entry, body)
    return out


def test_arc6_reopens_selected_archive_exact_bytes_remaps_and_declared_copy(tmp_path):
    bundle = _arc6_bundle()
    saved = copy.deepcopy(bundle)
    selection = {"mode": "referenced", "extra": [_ARC6_DOCS["arc2-extra"][0]]}
    path, plan, transport = _arc6_export(tmp_path, bundle, selection)

    # The reviewed selection: referenced plus the one explicit pick travel;
    # the draft and production controls are declared exclusions.
    assert plan["selection"]["referenced"] == [_ARC6_REF_SRC]
    assert plan["selection"]["extra"] == [_ARC6_DOCS["arc2-extra"][0]]
    assert plan["selection"]["excluded"] == [
        "transcript:76c6447090aa9cecdb4393d8243e36e2400e31e4335bcc9a2251c121b575b8ae",
        "transcript:875672314d388e2c2ca7e6da598a92648977e8dcee6283957a86df7d4245abf1",
    ]
    assert plan["manifest"]["media"] == [{
        "sha256": _ARC6_HEX, "size": len(_ARC6_BYTES),
        "media_type": "application/octet-stream", "original_name": "media-a.bin"}]
    assert plan["manifest"]["transcripts"] == [_arc6_entry("arc2-extra"), _arc6_entry("arc2-ref")]
    assert plan["manifest"]["elements"] == _ARC6_ELEMENTS
    # Only the declared managed copy was streamed from the source realm.
    assert transport.streamed == ["/v1/objects/sha256%3A" + _ARC6_HEX]
    assert bundle == saved

    with zipfile.ZipFile(path) as archive:
        bodies = {entry: archive.read(entry) for entry in archive.namelist()}
    assert set(bodies) == {"manifest.json", "timeline.json", _ARC6_MA,
                           _arc6_entry("arc2-ref"), _arc6_entry("arc2-extra")}
    assert bodies[_ARC6_MA] == _ARC6_BYTES
    assert hashlib.sha256(bodies[_ARC6_MA]).hexdigest() == _ARC6_HEX
    for source_id in ("arc2-ref", "arc2-extra"):
        _src_id, _dst_id, text, digest = _ARC6_DOCS[source_id]
        body = bodies[_arc6_entry(source_id)]
        assert hashlib.sha256(body).hexdigest() == digest
        assert json.loads(body) == {
            "media_id": _ARC6_M, "schema": "media.transcript/v1",
            "source_id": source_id, "text": text}
    manifest = json.loads(bodies["manifest.json"])
    assert manifest["media"] == plan["manifest"]["media"]
    assert manifest["transcripts"] == plan["manifest"]["transcripts"]
    assert manifest["elements"] == _ARC6_ELEMENTS
    assert not any(_ARC6_SOURCE_PATH.encode() in body for body in bodies.values())
    # The selection, and with it `referenced`, is plan-only: the manifest
    # carries exactly the writer's keys.
    assert set(manifest) == _ARC6_MANIFEST_KEYS
    assert plan["selection"]["mode"] == "referenced"
    assert plan["selection"]["snapshot"] == {
        "timeline": hashlib.sha256(bodies["timeline.json"]).hexdigest(),
        "referenced": hashlib.sha256(json.dumps([_ARC6_REF_SRC], separators=(",", ":")).encode()).hexdigest(),
        "transcripts": {_arc6_entry(source_id): _ARC6_DOCS[source_id][3]
                        for source_id in ("arc2-extra", "arc2-ref")},
    }

    timeline = json.loads(bodies["timeline.json"])
    # P2 declared cleanup: the locator is gone, everything else of the asset stays.
    assert timeline["parent"]["registry"]["assets"] == {
        "asset-arc2-a": _ARC6_ASSET, "asset-arc2-b": {}, "asset-arc2-c": {}}
    assert timeline["extensions"] == {_ARC6_NS: _ARC6_OPAQUE}
    assert timeline["parent"]["extension_fields"] == {_ARC6_NS: _ARC6_OPAQUE}
    assert timeline["parent"]["config"]["bundle"]["transcriptReferences"]["associations"] == [_ARC6_ASSOC]
    assert timeline["shots"]["A"]["payload"]["notes"] == _ARC6_NOTES
    assert timeline["shots"]["A"]["internal_timeline"]["registry"]["assets"] == {"asset-arc2-a": _ARC6_ASSET}

    client, uploads, commits = _arc6_target()
    receipt = timeline_import.import_timeline(client, path, _ARC6_DST)

    assert len(uploads) == 1
    upload_kwargs, raw = uploads[0]
    assert raw == _ARC6_BYTES
    assert upload_kwargs["project"] == _ARC6_DST
    assert upload_kwargs["expected_digest"] == _ARC6_M
    assert upload_kwargs["filename"] == "media-a.bin"
    assert upload_kwargs["media_type"] == "application/octet-stream"
    assert upload_kwargs["size"] == len(_ARC6_BYTES)
    assert receipt["media"] == {"count": 1, "bytes": len(_ARC6_BYTES),
                                 "uploaded": 1, "uploaded_bytes": len(_ARC6_BYTES)}
    assert receipt["missing_effects"] == _ARC6_ELEMENTS
    assert receipt["different_effects"] == []

    assert len(commits) == 1
    project_id, body, _key = commits[0]
    assert project_id == _ARC6_DST
    # Only the carried transcripts arrive, each under its destination id;
    # the declared exclusions create no destination documents.
    assert body["transcripts"] == [
        {"document_id": _ARC6_DOCS["arc2-extra"][1], "kind": "media.transcript", "content": {
            "media_id": _ARC6_M, "schema": "media.transcript/v1", "source_id": "arc2-extra",
            "text": _ARC6_DOCS["arc2-extra"][2]}},
        {"document_id": _ARC6_REF_DST, "kind": "media.transcript", "content": {
            "media_id": _ARC6_M, "schema": "media.transcript/v1", "source_id": "arc2-ref",
            "text": _ARC6_DOCS["arc2-ref"][2]}},
    ]
    assert body["differences"] == {"missing_effects": _ARC6_ELEMENTS, "different_effects": []}

    publication = body["publication"]
    parent = publication["parent_composition"]
    # P1: only the declared association remaps; assetId never changes.
    assert parent["config"]["bundle"]["transcriptReferences"] == {
        "schema": "media.transcript.references/v1",
        "associations": [{"assetId": "asset-arc2-a", "documentId": _ARC6_REF_DST}]}
    # P1/P2/P3 opaque twins and the prose control survive import verbatim.
    assert parent["extension_fields"] == {_ARC6_NS: _ARC6_OPAQUE}
    shot = publication["shot_revisions"][0]["payload"]
    assert shot["notes"] == _ARC6_NOTES
    assert shot["opaque"] == {"transcriptReferences": {"associations": [{"documentId": "transcript:opaque-only"}]}}
    # P4: the declared copy keeps its digest and entry; the publication
    # closure is exactly that one media object.
    assert parent["registry"]["assets"] == {
        "asset-arc2-a": _ARC6_ASSET, "asset-arc2-b": {}, "asset-arc2-c": {}}
    assert publication["dependency_manifest"]["media"] == [
        {"media_id": _ARC6_M, "content_digest": _ARC6_M}]
    internal = publication["internal_timeline_revisions"][0]["payload"]
    assert internal["registry"]["assets"] == {"asset-arc2-a": _ARC6_ASSET}
    assert internal["clips"][0]["asset"] == "asset-arc2-a"
    assert internal["clips"][0]["transition"] == {
        "id": "effect-arc2-real", "kind": "transition", "packId": "arc2.synthetic-pack"}


def test_arc6_zero_association_reopens_with_every_transcript_excluded(tmp_path):
    path, plan, _transport = _arc6_export(
        tmp_path, _arc6_bundle(associations=()), {"mode": "referenced"}, name="zero.astrid")
    assert plan["selection"]["referenced"] == []
    assert plan["selection"]["excluded"] == [
        "transcript:325105e1c344341da38625f2ea484d45530b280919a3421b8a8f860b27cfa955",
        "transcript:76c6447090aa9cecdb4393d8243e36e2400e31e4335bcc9a2251c121b575b8ae",
        _ARC6_REF_SRC,
        "transcript:875672314d388e2c2ca7e6da598a92648977e8dcee6283957a86df7d4245abf1",
    ]
    with zipfile.ZipFile(path) as archive:
        assert set(archive.namelist()) == {"manifest.json", "timeline.json", _ARC6_MA}
        assert json.loads(archive.read("manifest.json"))["transcripts"] == []

    client, uploads, commits = _arc6_target()
    timeline_import.import_timeline(client, path, _ARC6_DST)
    assert [raw for _kwargs, raw in uploads] == [_ARC6_BYTES]
    body = commits[0][1]
    assert body["transcripts"] == []
    parent = body["publication"]["parent_composition"]
    assert parent["config"]["bundle"]["transcriptReferences"]["associations"] == []
    # The opaque association lookalike selects nothing and is not remapped.
    assert parent["extension_fields"] == {_ARC6_NS: _ARC6_OPAQUE}
    assert parent["registry"]["assets"]["asset-arc2-a"] == _ARC6_ASSET


def test_arc6_unselected_export_is_complete_backup_and_reopens(tmp_path):
    # RULING (astrid-dev#4451): no selection is a complete backup. Every
    # matching transcript, the draft and production ones included, travels.
    bundle = _arc6_bundle()
    saved = copy.deepcopy(bundle)
    client, transport = _arc6_source(bundle)
    plan = export_plan(client, _ARC6_SRC, "main", selection=None)
    path = tmp_path / "backup.astrid"
    export_timeline(client, _ARC6_SRC, "main", path, selection=None)
    assert bundle == saved
    assert set(transport.streamed) == {"/v1/objects/sha256%3A" + _ARC6_HEX}

    every = sorted(_arc6_entry(source_id) for source_id in _ARC6_DOCS)
    assert set(plan) == {"manifest", "timeline", "transcripts", "media", "selection"}
    assert set(plan["selection"]) == {"mode", "referenced", "extra", "excluded", "snapshot"}
    assert plan["selection"]["mode"] == "backup"
    assert plan["selection"]["referenced"] == [_ARC6_REF_SRC]
    assert plan["selection"]["extra"] == []
    assert plan["selection"]["excluded"] == []
    assert plan["manifest"]["transcripts"] == every
    assert set(plan["manifest"]) == _ARC6_MANIFEST_KEYS

    with zipfile.ZipFile(path) as archive:
        bodies = {entry: archive.read(entry) for entry in archive.namelist()}
    assert set(bodies) == {"manifest.json", "timeline.json", _ARC6_MA, *every}
    assert bodies[_ARC6_MA] == _ARC6_BYTES
    assert hashlib.sha256(bodies[_ARC6_MA]).hexdigest() == _ARC6_HEX
    for source_id, (_src_id, _dst_id, text, digest) in _ARC6_DOCS.items():
        body = bodies[_arc6_entry(source_id)]
        assert hashlib.sha256(body).hexdigest() == digest
        assert json.loads(body) == {
            "media_id": _ARC6_M, "schema": "media.transcript/v1", "source_id": source_id, "text": text}
    assert plan["selection"]["snapshot"] == {
        "timeline": hashlib.sha256(bodies["timeline.json"]).hexdigest(),
        "referenced": hashlib.sha256(json.dumps([_ARC6_REF_SRC], separators=(",", ":")).encode()).hexdigest(),
        "transcripts": {_arc6_entry(source_id): _ARC6_DOCS[source_id][3] for source_id in _ARC6_DOCS},
    }
    # `referenced` and the selection are plan-only: not in the manifest and in
    # no entry name.
    manifest = json.loads(bodies["manifest.json"])
    assert set(manifest) == _ARC6_MANIFEST_KEYS
    assert manifest["transcripts"] == every
    assert manifest["media"] == plan["manifest"]["media"] == [{
        "sha256": _ARC6_HEX, "size": len(_ARC6_BYTES),
        "media_type": "application/octet-stream", "original_name": "media-a.bin"}]
    assert manifest["elements"] == _ARC6_ELEMENTS
    assert not any("referenced" in entry or "selection" in entry for entry in bodies)
    assert not any(_ARC6_SOURCE_PATH.encode() in body for body in bodies.values())
    timeline = json.loads(bodies["timeline.json"])
    assert "selection" not in timeline and "referenced" not in timeline
    assert timeline["parent"]["config"]["bundle"]["transcriptReferences"]["associations"] == [_ARC6_ASSOC]

    target, uploads, commits = _arc6_target()
    receipt = timeline_import.import_timeline(target, path, _ARC6_DST)
    assert len(uploads) == 1
    upload_kwargs, raw = uploads[0]
    assert raw == _ARC6_BYTES
    assert upload_kwargs["expected_digest"] == _ARC6_M
    assert upload_kwargs["project"] == _ARC6_DST
    assert receipt["media"] == {"count": 1, "bytes": len(_ARC6_BYTES),
                                 "uploaded": 1, "uploaded_bytes": len(_ARC6_BYTES)}
    assert len(commits) == 1
    project_id, body, _key = commits[0]
    assert project_id == _ARC6_DST
    assert "selection" not in body and "referenced" not in body
    # All four transcripts arrive, each under its fields.md destination id
    # (the importer orders them by destination id).
    assert body["transcripts"] == [
        {"document_id": _ARC6_DOCS[source_id][1], "kind": "media.transcript", "content": {
            "media_id": _ARC6_M, "schema": "media.transcript/v1", "source_id": source_id,
            "text": _ARC6_DOCS[source_id][2]}}
        for source_id in ("arc2-prod", "arc2-extra", "arc2-draft", "arc2-ref")]
    publication = body["publication"]
    parent = publication["parent_composition"]
    assert parent["config"]["bundle"]["transcriptReferences"] == {
        "schema": "media.transcript.references/v1",
        "associations": [{"assetId": "asset-arc2-a", "documentId": _ARC6_REF_DST}]}
    assert parent["extension_fields"] == {_ARC6_NS: _ARC6_OPAQUE}
    # The declared managed copy keeps its digest; the closure is that one object.
    assert parent["registry"]["assets"] == {
        "asset-arc2-a": _ARC6_ASSET, "asset-arc2-b": {}, "asset-arc2-c": {}}
    assert publication["dependency_manifest"]["media"] == [
        {"media_id": _ARC6_M, "content_digest": _ARC6_M}]
    internal = publication["internal_timeline_revisions"][0]["payload"]
    assert internal["registry"]["assets"] == {"asset-arc2-a": _ARC6_ASSET}


def test_arc6_rejects_same_size_media_substitution_before_upload(tmp_path):
    # R2: length equality never passes for digest equality.
    assert len(_ARC6_SUBSTITUTED) == len(_ARC6_BYTES)
    assert hashlib.sha256(_ARC6_SUBSTITUTED).hexdigest() == _ARC6_SUBSTITUTED_DIGEST
    selection = {"mode": "referenced", "extra": [_ARC6_DOCS["arc2-extra"][0]]}
    path, _plan, _transport = _arc6_export(tmp_path, _arc6_bundle(), selection)
    tampered = _arc6_rewrite(path, tmp_path / "substituted.astrid",
                              replacements={_ARC6_MA: _ARC6_SUBSTITUTED})

    client, uploads, commits = _arc6_target()
    with pytest.raises(ValueError, match="failed size or SHA-256 validation"):
        timeline_import.import_timeline(client, tampered, _ARC6_DST)
    assert uploads == []
    assert commits == []


def test_arc6_rejects_strict_pin_tampering_before_upload(tmp_path):
    selection = {"mode": "referenced", "extra": [_ARC6_DOCS["arc2-extra"][0]]}
    path, _plan, _transport = _arc6_export(tmp_path, _arc6_bundle(), selection)

    def pin(row_manifest):
        for row in row_manifest["elements"]:
            if row["id"] == "effect-arc2-real":
                row["pinned"] = True
                row["revision"] = "sha256:" + "0" * 64

    pinned = _arc6_rewrite(path, tmp_path / "pinned.astrid", manifest=pin)
    client, uploads, commits = _arc6_target()
    with pytest.raises(Exception, match="pins effect-arc2-real at a revision this Astrid installation cannot provide"):
        timeline_import.import_timeline(client, pinned, _ARC6_DST)
    assert uploads == []
    assert commits == []

    hidden = _arc6_rewrite(path, tmp_path / "hidden-pin.astrid",
                            manifest=lambda row_manifest: row_manifest.update(elements=[]))
    client, uploads, commits = _arc6_target()
    with pytest.raises(Exception, match="inventory does not match timeline.json; refusing a potentially hidden or stale pin"):
        timeline_import.import_timeline(client, hidden, _ARC6_DST)
    assert uploads == []
    assert commits == []


def test_arc6_rejects_undeclared_media_before_upload(tmp_path):
    assert hashlib.sha256(_ARC6_EXTRA_BYTES).hexdigest() == _ARC6_EXTRA_HEX
    assert hashlib.sha256(_ARC6_B_BYTES).hexdigest() == _ARC6_B_HEX
    selection = {"mode": "referenced", "extra": [_ARC6_DOCS["arc2-extra"][0]]}
    path, _plan, _transport = _arc6_export(tmp_path, _arc6_bundle(), selection)

    # An entry the manifest never declared refuses at archive validation.
    extra_entry = _arc6_rewrite(path, tmp_path / "extra-entry.astrid",
                                 additions={"media/" + _ARC6_EXTRA_HEX: _ARC6_EXTRA_BYTES})
    client, uploads, commits = _arc6_target()
    with pytest.raises(ValueError, match="entries do not match its manifest") as raised:
        timeline_import.import_timeline(client, extra_entry, _ARC6_DST)
    assert "media/" + _ARC6_EXTRA_HEX in str(raised.value)
    assert uploads == []
    assert commits == []

    # A declared entry outside the prepared publication closure also refuses:
    # excluded media may not ride along under a manifest row.
    def declare_b(row_manifest):
        row_manifest["media"].append({
            "sha256": _ARC6_B_HEX, "size": len(_ARC6_B_BYTES),
            "media_type": "application/octet-stream", "original_name": "media-b.bin"})

    declared = _arc6_rewrite(path, tmp_path / "declared-b.astrid", manifest=declare_b,
                              additions={"media/" + _ARC6_B_HEX: _ARC6_B_BYTES})
    client, uploads, commits = _arc6_target()
    with pytest.raises(ValueError, match="unreferenced " + _ARC6_B_HEX):
        timeline_import.import_timeline(client, declared, _ARC6_DST)
    assert uploads == []
    assert commits == []


# --- ARC-4c (Plan 137): tolerate legacy opaque-count manifests on import ---
# Before export stopped walking authored extension data, it counted the
# fixture's opaque `transition`/`clipType` twins (in `extension_fields` and
# the URI-named `extensions` namespace) as element rows. Such a manifest
# still imports, but those rows are no dependency (fields.md P3): they are
# never reported missing, never pinned, and never refuse the import.

_ARC4C_OPAQUE_ROWS = [
    {"packId": "", "kind": "effect", "id": "note-only-clip", "revision": "", "pinned": False},
    {"packId": "", "kind": "transition", "id": "crossfade", "revision": "", "pinned": False},
]
_ARC4C_LEGACY = _ARC4C_OPAQUE_ROWS + _ARC6_ELEMENTS


def _arc4c_with_elements(path, out, rows):
    return _arc6_rewrite(path, out, manifest=lambda row_manifest: row_manifest.update(
        elements=copy.deepcopy(rows)))


def _arc4c_import(path):
    client, uploads, commits = _arc6_target()
    receipt = timeline_import.import_timeline(client, path, _ARC6_DST)
    assert len(commits) == 1
    return receipt, commits[0][1], uploads


def _arc4c_comparable(body):
    # The fresh target timeline id (and the revision ids derived from it) is
    # random per import; compare everything else.
    publication = body["publication"]
    for occurrence in publication["parent_composition"].get("occurrences", []):
        occurrence.pop("shot_revision_id", None)
    comparable = {"transcripts": body["transcripts"], "differences": body["differences"],
                  "parent": publication["parent_composition"],
                  "media": publication["dependency_manifest"]["media"],
                  "internal": [row["payload"] for row in publication["internal_timeline_revisions"]]}
    return json.loads(json.dumps(comparable, sort_keys=True).replace(body["timeline_id"], "<target>"))


@pytest.mark.parametrize("selection", [
    {"mode": "referenced", "extra": [_ARC6_DOCS["arc2-extra"][0]]},
    None,
], ids=["selected", "unselected"])
def test_arc4c_legacy_opaque_count_manifest_imports_like_the_strict_one(tmp_path, selection):
    bundle = _arc6_bundle()
    client, _transport = _arc6_source(bundle)
    strict_path = tmp_path / "strict.astrid"
    plan = export_plan(client, _ARC6_SRC, "main", selection=selection) if selection else None
    export_timeline(client, _ARC6_SRC, "main", strict_path, selection=plan)
    with zipfile.ZipFile(strict_path) as archive:
        assert json.loads(archive.read("manifest.json"))["elements"] == _ARC6_ELEMENTS
    legacy_path = _arc4c_with_elements(strict_path, tmp_path / "legacy.astrid", _ARC4C_LEGACY)

    strict_receipt, strict_body, strict_uploads = _arc4c_import(strict_path)
    legacy_receipt, legacy_body, legacy_uploads = _arc4c_import(legacy_path)

    # The current (strict) archive imports exactly as before.
    assert strict_receipt["missing_effects"] == _ARC6_ELEMENTS
    assert strict_body["differences"] == {"missing_effects": _ARC6_ELEMENTS, "different_effects": []}
    # The legacy archive imports to the same commit, with no phantom effects
    # from the opaque subtrees.
    assert legacy_receipt["missing_effects"] == _ARC6_ELEMENTS
    assert legacy_receipt["different_effects"] == []
    assert _arc4c_comparable(legacy_body) == _arc4c_comparable(strict_body)
    assert [raw for _kwargs, raw in legacy_uploads] == [raw for _kwargs, raw in strict_uploads] == [_ARC6_BYTES]
    parent = legacy_body["publication"]["parent_composition"]
    assert parent["extension_fields"] == {_ARC6_NS: _ARC6_OPAQUE}


def test_arc4c_legacy_manifest_accepts_only_the_exact_legacy_count(tmp_path):
    selection = {"mode": "referenced", "extra": [_ARC6_DOCS["arc2-extra"][0]]}
    path, _plan, _transport = _arc6_export(tmp_path, _arc6_bundle(), selection)
    legacy = _arc4c_with_elements(path, tmp_path / "legacy.astrid", _ARC4C_LEGACY)
    receipt, _body, _uploads = _arc4c_import(legacy)
    assert receipt["missing_effects"] == _ARC6_ELEMENTS

    extra = {"packId": "", "kind": "effect", "id": "phantom-extra", "revision": "", "pinned": False}
    renamed = [{**row, "id": "crossfade-renamed"} if row["id"] == "crossfade" else row for row in _ARC4C_LEGACY]
    wrong = {
        "legacy-plus-one": _ARC4C_LEGACY + [extra],
        "legacy-minus-one": [row for row in _ARC4C_LEGACY if row["id"] != "crossfade"],
        "changed-id": renamed,
        "strict-plus-subset": _ARC6_ELEMENTS + [_ARC4C_OPAQUE_ROWS[0]],
    }
    for name, rows in wrong.items():
        tampered = _arc4c_with_elements(path, tmp_path / (name + ".astrid"), rows)
        client, uploads, commits = _arc6_target()
        with pytest.raises(Exception, match="inventory does not match timeline.json"):
            timeline_import.import_timeline(client, tampered, _ARC6_DST)
        assert uploads == [], name
        assert commits == [], name


def test_arc4c_opaque_pack_pin_is_no_dependency_but_a_strict_one_still_is(tmp_path):
    gone = {"packId": "gone.opaque-pack", "id": "opaque-fx", "revision": "sha256:" + "1" * 64}
    bundle = _arc6_bundle()
    for holder in (bundle["parent"]["extension_fields"], bundle["extensions"]):
        holder[_ARC6_NS]["transition"] = dict(gone)
    opaque_rows = [
        {"packId": "", "kind": "effect", "id": "note-only-clip", "revision": "", "pinned": False},
        {"packId": "gone.opaque-pack", "kind": "transition", "id": "opaque-fx",
         "revision": gone["revision"], "pinned": True},
    ]
    selection = {"mode": "referenced", "extra": [_ARC6_DOCS["arc2-extra"][0]]}
    path, plan, _transport = _arc6_export(tmp_path, bundle, selection)
    assert plan["manifest"]["elements"] == _ARC6_ELEMENTS
    legacy = _arc4c_with_elements(path, tmp_path / "legacy.astrid", opaque_rows + _ARC6_ELEMENTS)
    receipt, body, uploads = _arc4c_import(legacy)
    # A pin on a pack this installation lacks, found only in opaque data,
    # neither refuses nor shows up as a missing effect.
    assert receipt["missing_effects"] == _ARC6_ELEMENTS
    assert receipt["different_effects"] == []
    assert body["differences"] == {"missing_effects": _ARC6_ELEMENTS, "different_effects": []}
    assert [raw for _kwargs, raw in uploads] == [_ARC6_BYTES]

    # The same pin on the strict (real) transition still refuses, legacy or not.
    pinned_bundle = _arc6_bundle()
    for holder in ("internal_timeline", "base_internal_timeline"):
        pinned_bundle["shots"]["A"][holder]["clips"][0]["transition"]["revision"] = gone["revision"]
    strict_pin = {**_ARC6_ELEMENTS[0], "revision": gone["revision"], "pinned": True}
    (tmp_path / "pinned").mkdir()
    pinned_path, pinned_plan, _transport = _arc6_export(tmp_path / "pinned", pinned_bundle, selection)
    assert pinned_plan["manifest"]["elements"] == [strict_pin]
    pinned_legacy = _arc4c_with_elements(pinned_path, tmp_path / "pinned-legacy.astrid",
                                          _ARC4C_OPAQUE_ROWS + [strict_pin])
    for archive_path in (pinned_path, pinned_legacy):
        client, uploads, commits = _arc6_target()
        with pytest.raises(Exception, match="pins effect-arc2-real at a revision this Astrid installation cannot provide"):
            timeline_import.import_timeline(client, archive_path, _ARC6_DST)
        assert uploads == []
        assert commits == []
