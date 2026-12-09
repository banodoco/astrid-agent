"""`.astrid` archives carry shot-plan media and project documents (astrid.timeline/2)."""
from __future__ import annotations

import copy
import hashlib
import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from astrid.core.timeline.authoring_bundle import open_authoring_bundle
from astrid.sdk import timeline_import
from astrid.sdk.timeline_export import export_plan, export_timeline
from astrid.sdk.timeline_format import referenced_media

NOTE_ID = "document:00000000-0000-5000-8000-000000000001"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source(*, plan_only_media: dict[str, bytes], missing_plan_ref: str):
    """A saved bundle whose clips use two media and whose shot plan names more."""
    from tests.timeline.test_authoring_bundle import AUDIO, OLD, _closure, _digest, _replace_values

    picture, voice = b"picture-bytes", b"voice-bytes"
    parent, shots, internals = _closure(shared=True)
    replacements = {OLD: "sha256:" + _sha(picture), AUDIO: "sha256:" + _sha(voice)}
    parent = _replace_values(parent, replacements)
    shots = _replace_values(shots, replacements)
    internals = _replace_values(internals, replacements)
    for occurrence in parent["payload"]["occurrences"]:
        occurrence["source_offset"] = {"start": 0, "end": 0}
    for shot in shots:
        shot["payload"]["text_bindings"] = []
    names = list(plan_only_media)
    shots[0]["payload"]["metadata"]["plan"] = {
        "version": 1,
        "intent": "plan with media that no clip uses",
        "inputs": [{"media": "sha256:" + _sha(plan_only_media[names[0]]), "use": "source", "step": "a"},
                   {"media": "sha256:" + missing_plan_ref, "use": "mask", "step": "a"}],
        "takes": [{"media": "sha256:" + _sha(plan_only_media[names[1]]), "step": "a"}],
        "steps": [{"name": "a", "note": "no media here"}],
    }
    parent["content_digest"] = _digest(parent["payload"])
    for row in shots + internals:
        row["content_digest"] = _digest(row["payload"])
    bundle = open_authoring_bundle(parent, shot_revisions=shots, internal_timeline_revisions=internals)
    bundle["project_id"] = "source-project"
    objects = {_sha(blob): (name, blob) for name, blob in
               [("picture.png", picture), ("voice.wav", voice), *plan_only_media.items()]}
    return bundle, objects


def _clients(bundle, objects, *, documents=()):
    uploads, commits, created = [], [], []

    class Generated:
        def _request(self, method, path, *, expected, response_reader):
            digest = path.rsplit("%3A", 1)[-1]
            response_reader(io.BytesIO(objects[digest][1]))

    class SourceTransport:
        _generated = Generated()

        def get_project_object_location(self, _project, object_id):
            digest = object_id.removeprefix("sha256:")
            if digest not in objects:
                raise LookupError("object not found")
            name, blob = objects[digest]
            return SimpleNamespace(ok=True, data={"object_id": object_id, "digest": object_id, "verified": True,
                                                  "size": len(blob), "media_type": "application/octet-stream",
                                                  "filename": name})

        def list_timelines(self, _project, *, cursor=None, limit=50):
            return ([{"timeline_id": "main", "name": "Plan media"}], None)

        def list_documents(self, _project, *, cursor=None, limit=50, kind=None):
            return ([row for row in documents if kind is None or row["kind"] == kind], None)

    source = SimpleNamespace(
        projects=SimpleNamespace(show=lambda _p: SimpleNamespace(ok=True, data={"project_id": "source-project"})),
        timelines=SimpleNamespace(open_bundle=lambda *_a: SimpleNamespace(ok=True, data={
            "bundle": bundle, "project_id": "source-project", "timeline_id": "main"})),
        _transport=SourceTransport(),
    )

    class Media:
        def import_stream(self, **kwargs):
            uploads.append((kwargs["expected_digest"], kwargs["stream"].read()))
            return SimpleNamespace(ok=True, data={"object_id": kwargs["expected_digest"]})

    class Documents:
        def create(self, **kwargs):
            created.append(kwargs)
            return SimpleNamespace(ok=True, data={"document_id": kwargs["document_id"]})

    class Timelines:
        def import_timeline(self, project_id, body, *, idempotency_key):
            commits.append(body)
            return SimpleNamespace(ok=True, data={"timeline_id": body["timeline_id"], "name": body["name"]})

    target = SimpleNamespace(
        projects=SimpleNamespace(show=lambda _p: SimpleNamespace(ok=True, data={"project_id": "target-project"})),
        media=Media(), documents=Documents(), timelines=Timelines(),
        _transport=SimpleNamespace(list_project_objects=lambda *_a, **_k: ([], None)),
    )
    return source, target, uploads, commits, created


def _fixture(tmp_path, **kwargs):
    plan_only = {"character.png": b"character-bytes", "take-1.mp4": b"take-bytes"}
    missing = "9" * 64
    bundle, objects = _source(plan_only_media=plan_only, missing_plan_ref=missing)
    return bundle, objects, plan_only, missing


def test_referenced_media_finds_plan_refs_and_skips_content_digests():
    a, b, c = "a" * 64, "b" * 64, "c" * 64
    found = referenced_media({
        "shots": {"s": {"payload": {"metadata": {"plan": {"inputs": [{"media": "sha256:" + a}],
                                                          "takes": [{"media": b}]}}}}},
        "parent": {"registry": {"assets": {"x": {"media_id": "sha256:" + b}}}},
        "source_mapping": {"content_digest": "sha256:" + c, "revision_id": c},
    })
    assert found == {a: True, b: True}


def test_export_embeds_plan_only_media_and_import_registers_it(tmp_path):
    bundle, objects, plan_only, missing = _fixture(tmp_path)
    source, target, uploads, commits, _created = _clients(bundle, objects)
    archive_path = tmp_path / "plan.astrid"
    receipt = export_timeline(source, "source-project", "main", archive_path)

    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["format"] == "astrid.timeline/2"
        assert {row["sha256"] for row in manifest["media"]} == set(objects)
        assert all(archive.getinfo(n).compress_type == zipfile.ZIP_STORED for n in archive.namelist())
        for digest, (_name, blob) in objects.items():
            assert archive.read("media/" + digest) == blob
    # A plan reference that is not project media is reported rather than fatal or embedded.
    assert receipt["unresolved_plan_media"] == ["sha256:" + missing]
    assert receipt["media_count"] == len(objects)

    result = timeline_import.import_timeline(target, archive_path, "target-project")
    assert {digest.removeprefix("sha256:") for digest, _ in uploads} == set(objects)
    assert result["media"]["uploaded"] == len(objects)
    plan_digests = {_sha(blob) for blob in plan_only.values()}
    assert plan_digests <= {digest.removeprefix("sha256:") for digest, _ in uploads}
    # The plan references travelled in timeline.json and now point at registered project media.
    prepared_shots = commits[0]["publication"]["shot_revisions"]
    plan_text = json.dumps(prepared_shots)
    assert all("sha256:" + digest in plan_text for digest in plan_digests)


def test_export_closure_without_plan_media_would_miss_references(tmp_path, monkeypatch):
    """Regression guard: the compiler closure alone (release 16 behaviour) omits plan-only media."""
    bundle, objects, plan_only, _missing = _fixture(tmp_path)
    source, *_ = _clients(bundle, objects)
    from astrid.sdk import timeline_export

    plan_digests = {_sha(blob) for blob in plan_only.values()}
    full = {row["sha256"] for row in export_plan(source, "source-project", "main")["media"]}
    with monkeypatch.context() as patch:
        patch.setattr(timeline_export, "referenced_media", lambda _bundle: {})
        legacy = {row["sha256"] for row in export_plan(source, "source-project", "main")["media"]}
    assert not legacy & plan_digests
    assert plan_digests <= full


def test_import_refuses_embedded_media_the_timeline_does_not_reference(tmp_path):
    bundle, objects, _plan_only, _missing = _fixture(tmp_path)
    source, target, uploads, *_ = _clients(bundle, objects)
    archive_path = tmp_path / "plan.astrid"
    export_timeline(source, "source-project", "main", archive_path)
    stray = b"stray bytes"
    forged = tmp_path / "forged.astrid"
    with zipfile.ZipFile(archive_path) as old, zipfile.ZipFile(forged, "w", zipfile.ZIP_STORED, allowZip64=True) as new:
        for name in old.namelist():
            body = old.read(name)
            if name == "manifest.json":
                manifest = json.loads(body)
                manifest["media"].append({"sha256": _sha(stray), "size": len(stray), "media_type": "text/plain"})
                body = json.dumps(manifest).encode()
            new.writestr(name, body, compress_type=zipfile.ZIP_STORED)
        new.writestr("media/" + _sha(stray), stray, compress_type=zipfile.ZIP_STORED)
    with pytest.raises(ValueError, match="unreferenced"):
        timeline_import.import_timeline(target, forged, "target-project")
    assert uploads == []


def test_format_1_archive_keeps_its_strict_closure(tmp_path):
    """An old archive imports as before, and cannot smuggle extras or documents."""
    bundle, objects, _plan_only, _missing = _fixture(tmp_path)
    source, target, uploads, *_ = _clients(bundle, objects)
    path = tmp_path / "v2.astrid"
    export_timeline(source, "source-project", "main", path)
    # Rewrite as a release-16 archive: format 1 and only the compiler closure.
    from astrid.core.timeline.authoring_bundle import compile_authoring_candidate
    closure = {row["media_id"].removeprefix("sha256:")
               for row in compile_authoring_candidate(bundle).publication["dependency_manifest"]["media"]}
    old_path = tmp_path / "v1.astrid"
    with zipfile.ZipFile(path) as new, zipfile.ZipFile(old_path, "w", zipfile.ZIP_STORED, allowZip64=True) as old:
        for name in new.namelist():
            body = new.read(name)
            if name.startswith("media/") and name.removeprefix("media/") not in closure:
                continue
            if name == "manifest.json":
                manifest = json.loads(body)
                manifest["format"] = "astrid.timeline/1"
                manifest.pop("documents", None)
                manifest["media"] = [row for row in manifest["media"] if row["sha256"] in closure]
                body = json.dumps(manifest).encode()
            old.writestr(name, body, compress_type=zipfile.ZIP_STORED)
    result = timeline_import.import_timeline(target, old_path, "target-project")
    assert {digest.removeprefix("sha256:") for digest, _ in uploads} == closure
    assert result["media"]["uploaded"] == len(closure)
    assert "documents" not in result


def test_documents_travel_only_when_asked_and_are_recreated(tmp_path):
    bundle, objects, _plan_only, _missing = _fixture(tmp_path)
    checklist = {"document_id": NOTE_ID, "kind": "h3_av.recast-checklist", "version": 3,
                 "content": "# Checklist\n- [x] café\n"}
    structured = {"document_id": "document:structured", "kind": "acme.notes", "version": 1,
                  "content": {"items": [1, 2, {"a": None}]}}
    skipped = [
        {"document_id": "preferences:project:p", "kind": "astrid.preferences", "version": 1, "content": "x"},
        {"document_id": "transcript:t", "kind": "media.transcript", "version": 1, "content": {"schema": "s"}},
        {"document_id": "document:pack", "kind": "astrid.project-pack", "version": 1, "content": {}},
    ]
    source, target, _uploads, _commits, created = _clients(bundle, objects, documents=[checklist, structured, *skipped])

    plain = tmp_path / "plain.astrid"
    assert export_timeline(source, "source-project", "main", plain)["document_count"] == 0
    with zipfile.ZipFile(plain) as archive:
        assert not [n for n in archive.namelist() if n.startswith("documents/")]
        assert json.loads(archive.read("manifest.json"))["documents"] == []

    path = tmp_path / "docs.astrid"
    receipt = export_timeline(source, "source-project", "main", path, with_documents=True)
    assert receipt["document_count"] == 2
    with zipfile.ZipFile(path) as archive:
        entries = sorted(n for n in archive.namelist() if n.startswith("documents/"))
        assert entries == sorted(json.loads(archive.read("manifest.json"))["documents"])
        assert len(entries) == 2
        row = json.loads(archive.read("documents/document%3A00000000-0000-5000-8000-000000000001.json"))
        assert row == {"content": checklist["content"], "document_id": NOTE_ID, "format": "markdown",
                       "kind": "h3_av.recast-checklist", "version": 3}
        assert archive.getinfo(entries[0]).compress_type == zipfile.ZIP_STORED

    result = timeline_import.import_timeline(target, path, "target-project")
    assert result["documents"]["failed"] == []
    assert {c["kind"]: c["content"] for c in created} == {
        "h3_av.recast-checklist": checklist["content"], "acme.notes": structured["content"]}
    assert all(c["project"] == "target-project" and c["document_id"] != NOTE_ID for c in created)
    # Repeating the import asks for the same ids, so Runtime recreates nothing new.
    again = []
    created.clear()
    timeline_import.import_timeline(target, path, "target-project")
    again = sorted(c["document_id"] for c in created)
    assert again == sorted(r["document_id"] for r in result["documents"]["created"])


def test_document_failure_after_commit_is_reported_not_raised(tmp_path):
    bundle, objects, _plan_only, _missing = _fixture(tmp_path)
    doc = {"document_id": NOTE_ID, "kind": "acme.notes", "version": 1, "content": "text"}
    source, target, *_ = _clients(bundle, objects, documents=[doc])
    path = tmp_path / "docs.astrid"
    export_timeline(source, "source-project", "main", path, with_documents=True)
    target.documents.create = lambda **_k: SimpleNamespace(ok=False, error=SimpleNamespace(message="conflict"))
    result = timeline_import.import_timeline(target, path, "target-project")
    assert result["timeline_id"]
    assert result["documents"]["created"] == []
    assert result["documents"]["failed"][0]["source_document_id"] == NOTE_ID


def test_import_rejects_documents_entry_that_mismatches_its_identity(tmp_path):
    bundle, objects, _plan_only, _missing = _fixture(tmp_path)
    doc = {"document_id": NOTE_ID, "kind": "acme.notes", "version": 1, "content": "text"}
    source, target, _u, commits, created = _clients(bundle, objects, documents=[doc])
    path = tmp_path / "docs.astrid"
    export_timeline(source, "source-project", "main", path, with_documents=True)
    forged = tmp_path / "forged.astrid"
    with zipfile.ZipFile(path) as old, zipfile.ZipFile(forged, "w", zipfile.ZIP_STORED, allowZip64=True) as new:
        for name in old.namelist():
            body = old.read(name)
            if name.startswith("documents/"):
                row = json.loads(body)
                row["kind"] = "astrid.preferences"
                body = json.dumps(row).encode()
            new.writestr(name, body, compress_type=zipfile.ZIP_STORED)
    with pytest.raises(ValueError, match="cannot be imported"):
        timeline_import.import_timeline(target, forged, "target-project")
    assert commits == [] and created == []
