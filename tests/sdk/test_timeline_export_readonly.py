"""AOT-4a (Plan 130): the read-only portable export does not write the source.

Focused proof for the R19 read-only export card. The characterization tests in
``tests/sdk/test_timeline_export.py`` pin the plan shape and the ZIP membership
with fakes; this file runs the exporter against a real ``RealmStore`` and adds
the invariants the AOT-4a card names:

* the source project's published head and its timeline commit history are
  byte identical before and after an export — the exporter only reads;
* the archive carries exactly the compiler's media closure, and each stored
  entry's bytes hash to the manifest digest; and
* a concurrent save cannot change what the archive carries: after a preview the
  writer either exports the reviewed bytes or refuses with nothing written, and
  a media object the Runtime cannot resolve is a named, visible refusal.

No product behaviour is changed here.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.timeline.authoring_bundle import open_authoring_bundle
from astrid.sdk.timeline_export import export_plan, export_timeline

PICTURE_BYTES = b"picture-bytes"
AUDIO_BYTES = b"audio-bytes"


def _publication(project_id, picture, audio, *, revision_id):
    """The retired publisher's body for one saved parent, with the fixture's media swapped in."""
    from tests.timeline.test_authoring_bundle import AUDIO, OLD, _closure, _digest, _replace_values

    parent, shots, internals = _closure(shared=True)
    replacements = {OLD: picture, AUDIO: audio, "project-1": project_id}
    parent = _replace_values(parent, replacements)
    shots = _replace_values(shots, replacements)
    internals = _replace_values(internals, replacements)
    parent["content_digest"] = _digest(parent["payload"])
    shots[0]["content_digest"] = _digest(shots[0]["payload"])
    internals[0]["content_digest"] = _digest(internals[0]["payload"])
    return {
        "project_id": project_id, "timeline_id": "main", "expected_head": None,
        "parent_revision_id": revision_id, "parent_composition": parent["payload"],
        "shot_revisions": shots, "internal_timeline_revisions": internals,
    }


def _fixture(tmp_path, *, ingest_media=True):
    """Seed a real Runtime with one saved parent and return its (service, project_id).

    ``publish_parent_composition`` is retired, so the saved parent closure is
    accepted at Runtime's test acceptance boundary (the trusted setup helper
    Runtime's own tests use); no Agent command compiled these revisions. With
    ``ingest_media=False`` the publication references the fixture's raw object
    ids and nothing is ingested, so the Runtime cannot resolve that media.
    """
    from astrid.sdk.timeline.commit import create_runtime_commit_service
    from runtime_protocol import service as runtime_service
    from runtime_protocol import store as runtime_store
    from tests.helpers.trusted_seed import seed_trusted_parent
    from tests.timeline.test_authoring_bundle import AUDIO, OLD

    store_root = tmp_path / "realm"
    runtime_store.RealmStore.initialize(store_root).close()
    service = runtime_service.RuntimeService(store_root)
    service.register_timeline_commit_provider(create_runtime_commit_service())
    project_id = service.create_project(
        {"slug": "aot4a-readonly", "name": "AOT-4a fixture"}, idempotency_key="project"
    )["id"]
    service.create_timeline(project_id, "main", idempotency_key="timeline")
    if ingest_media:
        picture = service.ingest(
            project_id, PICTURE_BYTES, media_type="image/png", idempotency_key="picture"
        )["data"]["object_id"]
        audio = service.ingest(
            project_id, AUDIO_BYTES, media_type="audio/wav", idempotency_key="audio"
        )["data"]["object_id"]
    else:
        picture, audio = OLD, AUDIO
    seed_trusted_parent(service, _publication(project_id, picture, audio, revision_id="parent-1"),
                        idempotency_key="publish")
    return service, project_id, picture, audio


def _live_head(service, project_id, timeline="main"):
    """The revision the Runtime would serve for the saved timeline right now."""
    commits, _ = service._timeline_commits()
    return commits.head(project_id, timeline)["revision_id"]


def _client(service, project_id, picture, audio):
    """A client whose ``open_bundle`` reads the Runtime's live saved head and warmed shots."""
    class Transport:
        def get_project_object_location(self, project, object_id):
            return service.object_location(project, object_id)

        def list_timelines(self, project, *, cursor=None, limit=50):
            return [{"timeline_id": "main", "name": "Fixture"}], None

        def list_documents(self, project, *, cursor=None, limit=50, kind=None):
            result = service.list_documents(project, cursor=cursor, limit=limit, kind=kind)
            return result["items"], result["next_cursor"]

        class _Generated:
            @staticmethod
            def _request(method, path, *, expected, response_reader):
                # Stream the ingested object bytes through the shared boundary.
                body = PICTURE_BYTES if str(picture).removeprefix("sha256:") in path else AUDIO_BYTES
                response_reader(io.BytesIO(body))

        _generated = _Generated()

    def open_bundle(project, ref):
        revision = _live_head(service, project_id)
        return SimpleNamespace(ok=True, data={
            "bundle": open_authoring_bundle(
                service.get_project_parent_composition_revision(project_id, "main", revision),
                shot_revisions=[service.get_project_shot_revision(project_id, "shot-shared", "shot-rev-1")],
                internal_timeline_revisions=[service.get_project_timeline_revision(project_id, "main", "internal-1")],
            ),
            "project_id": project_id, "timeline_id": "main",
        })

    return SimpleNamespace(
        projects=SimpleNamespace(show=lambda _p: SimpleNamespace(ok=True, data={"project_id": project_id})),
        _remote=SimpleNamespace(_transport=Transport()),
        timelines=SimpleNamespace(open_bundle=open_bundle),
    )


@pytest.mark.integration
def test_export_timeline_reads_without_writing_the_source(tmp_path):
    service, project_id, picture, audio = _fixture(tmp_path)
    try:
        client = _client(service, project_id, picture, audio)
        published_manifest = service.get_project_parent_composition_revision(
            project_id, "main", "parent-1"
        )["dependency_manifest"]

        head_before = service.get_project_parent_composition_revision(project_id, "main", "parent-1")
        history_before = service.list_timeline_commits(project_id, "main", authorize=lambda: None)

        plan = export_plan(client, project_id, "main")
        assert {row["sha256"] for row in plan["media"]} == {
            row["media_id"].removeprefix("sha256:") for row in published_manifest["media"]
        }
        assert all("local_path" not in json.dumps(value) for value in (plan, plan["manifest"]))

        destination = tmp_path / "aot4a.astrid"
        receipt = export_timeline(client, project_id, "main", destination)
        assert receipt["media_count"] == len(plan["media"])
        assert destination.exists()

        # Read-only invariant: the source head and timeline record are unchanged.
        assert service.get_project_parent_composition_revision(project_id, "main", "parent-1") == head_before
        assert service.list_timeline_commits(project_id, "main", authorize=lambda: None) == history_before

        # Archive compatibility: every entry is stored and hashes to its digest.
        with zipfile.ZipFile(destination) as archive:
            names = archive.namelist()
            assert "manifest.json" in names and "timeline.json" in names
            for row in plan["media"]:
                entry = "media/" + row["sha256"]
                assert entry in names
                assert archive.getinfo(entry).compress_type == zipfile.ZIP_STORED
                assert hashlib.sha256(archive.read(entry)).hexdigest() == row["sha256"]
    finally:
        service.close()


@pytest.mark.integration
def test_export_timeline_rejects_a_concurrent_save_and_keeps_the_previous_export(tmp_path):
    """A save that lands after the preview cannot change what the archive carries.

    The reviewed plan binds the selected publication: once the saved head moves,
    the writer refuses with nothing written, so the destination still holds the
    previous export byte for byte.
    """
    from tests.helpers.trusted_seed import seed_trusted_parent

    service, project_id, picture, audio = _fixture(tmp_path)
    try:
        client = _client(service, project_id, picture, audio)
        plan = export_plan(client, project_id, "main")
        destination = tmp_path / "film.astrid"
        destination.write_bytes(b"previous archive")

        # A competing save lands after the preview: a new accepted head on the
        # same timeline, chained onto the one the preview read.
        publication = _publication(project_id, picture, audio, revision_id="parent-2")
        publication["expected_head"] = "parent-1"
        assert _live_head(service, project_id) == "parent-1"
        seed_trusted_parent(service, publication, idempotency_key="concurrent-save")
        assert _live_head(service, project_id) == "parent-2"

        with pytest.raises(ValueError, match="stale: timeline changed since it was previewed; preview the export again"):
            export_timeline(client, project_id, "main", destination, selection=plan)
        assert destination.read_bytes() == b"previous archive"
        assert list(destination.parent.glob(".film.astrid.*.tmp")) == []
    finally:
        service.close()


@pytest.mark.integration
def test_missing_media_is_a_visible_refusal_not_a_silent_drop(tmp_path):
    """A referenced media object whose bytes are gone is refused, never dropped.

    The Runtime refuses the timeline whose media bytes are missing (at the saved
    head, before the exporter walks the closure) and the writer creates no
    destination, so a caller cannot end up with an archive that silently omits
    the media it declared.
    """
    service, project_id, picture, _audio = _fixture(tmp_path)
    try:
        client = _client(service, project_id, picture, _audio)
        Path(service.object_location(project_id, picture)["local_path"]).unlink()
        destination = tmp_path / "film.astrid"

        with pytest.raises(Exception, match="object not found"):
            export_timeline(client, project_id, "main", destination)
        assert not destination.exists()
    finally:
        service.close()


def test_export_plan_does_not_alias_the_source_bundle(monkeypatch):
    """The exporter copies the authored bundle; mutating the plan cannot reach it."""
    from astrid.sdk import timeline_export

    bundle = {"parent": {"revision_id": "parent-1", "clips": []}, "shots": {}}
    monkeypatch.setattr(timeline_export, "compile_authoring_candidate", lambda _b: SimpleNamespace(
        publication={"dependency_manifest": {"media": []}}
    ))
    class _Transport:
        def list_timelines(self, project, *, cursor=None, limit=50):
            return [], None

        def list_documents(self, project, *, cursor=None, limit=50, kind=None):
            return [], None

    client = SimpleNamespace(
        timelines=SimpleNamespace(open_bundle=lambda *_a: SimpleNamespace(ok=True, data={
            "bundle": bundle, "project_id": "p", "timeline_id": "t",
        })),
        _remote=SimpleNamespace(_transport=_Transport()),
    )
    plan = export_plan(client, "p", "t")
    plan["timeline"]["parent"]["clips"].append({"clipType": "mutated"})
    assert bundle["parent"]["clips"] == []
