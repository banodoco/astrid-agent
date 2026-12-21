from __future__ import annotations

import copy
import hashlib
import inspect
import io
import json
import zipfile
from types import SimpleNamespace

import pytest

from astrid.core.timeline.authoring_bundle import compile_authoring_candidate, open_authoring_bundle
from astrid.sdk import timeline_export
from astrid.sdk.timeline_export import _strip_machine_paths, _write_object_stream, export_plan, export_timeline, inventory_elements


def test_inventory_covers_effect_pins_animations_and_transitions():
    timeline = {
        "parent": {"clips": [{"clipType": "am-callout", "elementRef": {
            "packId": "astrid_motion", "kind": "effect", "id": "am-callout",
            "revision": "sha256:" + "a" * 64,
        }, "entrance": {"id": "fade-in", "revision": "sha256:" + "b" * 64},
        "exit": "fade-out", "continuous": {"id": "pulse"}, "animations": [{"id": "slide"}],
        "transition": {"packId": "astrid_motion", "kind": "transition", "id": "wipe"}}]},
        "shots": {"s": {"internal_timeline": {"tracks": [], "clips": [{"clipType": "am-title"}]}}},
    }
    catalog = [
        {"packId": "astrid_motion", "kind": kind, "id": name, "revision": "sha256:" + "c" * 64}
        for kind, name in (("effect", "am-callout"), ("effect", "am-title"),
                           ("animation", "fade-in"), ("animation", "fade-out"),
                           ("animation", "pulse"), ("animation", "slide"),
                           ("transition", "wipe"))
    ]
    rows = inventory_elements(timeline, elements=catalog)
    assert {(row["kind"], row["id"]) for row in rows} == {
        ("effect", "am-callout"), ("effect", "am-title"), ("animation", "fade-in"),
        ("animation", "fade-out"), ("animation", "pulse"), ("animation", "slide"),
        ("transition", "wipe"),
    }
    assert next(row for row in rows if row["id"] == "am-callout")["pinned"] is True


def test_inventory_rejects_conflicting_pins_without_losing_pack_identity():
    timeline = {"parent": {"clips": [
        {"clipType": "am-callout", "elementRef": {
            "packId": "astrid_motion", "kind": "effect", "id": "am-callout", "revision": "rev-a",
        }},
        {"clipType": "am-callout", "elementRef": {
            "packId": "astrid_motion", "kind": "effect", "id": "am-callout", "revision": "rev-b",
        }},
    ]}}
    with pytest.raises(ValueError, match="am-callout.*astrid_motion.*rev-a.*rev-b"):
        inventory_elements(timeline, elements=[])


@pytest.mark.parametrize("element_ref,missing", [
    ({"kind": "effect", "revision": "rev-a"}, "id"),
    ({"id": "am-shimmer", "revision": "rev-a"}, "kind"),
    ({"id": "am-shimmer", "kind": "effect"}, "revision"),
])
def test_inventory_rejects_incomplete_explicit_element_refs_by_name(element_ref, missing):
    timeline = {"parent": {"clips": [{"clipType": "am-shimmer", "elementRef": element_ref}]}}
    with pytest.raises(ValueError, match=f"am-shimmer.*{missing}"):
        inventory_elements(timeline, elements=[])


def test_machine_paths_and_loopback_urls_are_removed_or_normalized():
    value = {"parent": {"config": {"source": "/Users/alice/movie.mp4", "bundle": {
        "slots": {"music": {"media": "/Users/alice/music.wav"}}}},
        "registry": {"assets": {"a": {"media_id": "http://127.0.0.1:17340/v1/objects/sha256%3A" + "a" * 64}}}}}
    cleaned = _strip_machine_paths(value)
    assert "source" not in cleaned["parent"]["config"]
    assert "media" not in cleaned["parent"]["config"]["bundle"]["slots"]["music"]
    assert cleaned["parent"]["registry"]["assets"]["a"]["media_id"] == "sha256:" + "a" * 64


def test_transcript_document_listing_reads_every_page():
    calls = []

    class Transport:
        def list_documents(self, project_id, *, cursor=None, limit=50, kind=None):
            calls.append((project_id, cursor, limit, kind))
            page = int(cursor or 0)
            start = page * limit
            stop = min(start + limit, 205)
            rows = [{"document_id": f"doc-{index}", "kind": "media.transcript"}
                    for index in range(start, stop)]
            return rows, str(page + 1) if stop < 205 else None

    rows = timeline_export._list_transcript_documents(
        SimpleNamespace(_transport=Transport()), "project"
    )
    assert len(rows) == 205 and rows[-1]["document_id"] == "doc-204"
    assert [call[1] for call in calls] == [None, "1", "2"]
    assert all(call[0] == "project" and call[2:] == (100, "media.transcript") for call in calls)


def test_compiler_media_closure_is_the_export_closure():
    from tests.timeline.test_authoring_bundle import _closure

    parent, shots, internals = _closure(shared=True)
    bundle = open_authoring_bundle(parent, shot_revisions=shots, internal_timeline_revisions=internals)
    compiler_media = {row["media_id"] for row in compile_authoring_candidate(bundle).publication["dependency_manifest"]["media"]}
    assert compiler_media == {"sha256:" + "1" * 64, "sha256:" + "3" * 64}


@pytest.mark.integration
def test_export_plan_closure_equals_runtime_publish_manifest(tmp_path):
    from runtime_protocol import service as runtime_service
    from runtime_protocol import store as runtime_store
    from tests.timeline.test_authoring_bundle import AUDIO, OLD, _closure, _digest, _replace_values

    store_root = tmp_path / "realm"
    runtime_store.RealmStore.initialize(store_root).close()
    service = runtime_service.RuntimeService(store_root)
    try:
        project_id = service.create_project(
            {"slug": "export-fixture", "name": "Export fixture"}, idempotency_key="project"
        )["id"]
        service.create_timeline(project_id, "main", idempotency_key="timeline")
        picture = service.ingest(project_id, b"picture-bytes", media_type="image/png", idempotency_key="picture")["data"]["object_id"]
        audio = service.ingest(project_id, b"audio-bytes", media_type="audio/wav", idempotency_key="audio")["data"]["object_id"]
        parent, shots, internals = _closure(shared=True)
        service.create_project_shot(
            project_id, {"shot_id": shots[0]["shot_id"], "name": "Opening"},
            idempotency_key="shot",
        )
        binding_text = "Narration — café"
        binding = service.set_project_shot_text_binding(project_id, {
            "shot_id": shots[0]["shot_id"], "kind": "voiceover_script",
            "text": binding_text, "expected_head": 0,
        }, idempotency_key="binding")
        binding_pin = binding["data"]
        shots[0]["payload"]["text_bindings"] = [{**binding_pin, "text": binding_text}]
        replacements = {OLD: picture, AUDIO: audio, "project-1": project_id}
        parent = _replace_values(parent, replacements)
        shots = _replace_values(shots, replacements)
        internals = _replace_values(internals, replacements)
        parent["content_digest"] = _digest(parent["payload"])
        shots[0]["content_digest"] = _digest(shots[0]["payload"])
        internals[0]["content_digest"] = _digest(internals[0]["payload"])
        from tests.helpers.trusted_seed import seed_trusted_parent

        # The retired composition-revisions save route is gone; store the parent chain through the
        # timeline commit acceptance boundary (TEST SETUP, not Agent semantic acceptance).
        published = seed_trusted_parent(service, {
            "project_id": project_id, "timeline_id": "main", "expected_head": None,
            "parent_revision_id": "parent-1", "parent_composition": parent["payload"],
            "shot_revisions": shots, "internal_timeline_revisions": internals,
        }, idempotency_key="publish")
        published_manifest = published["data"]["canonical_document"]["dependency_manifest"]
        saved_parent = service.get_project_parent_composition_revision(project_id, "main", "parent-1")
        saved_shot = service.get_project_shot_revision(project_id, "shot-shared", "shot-rev-1")
        saved_internal = service.get_project_timeline_revision(project_id, "main", "internal-1")
        bundle = open_authoring_bundle(saved_parent, shot_revisions=[saved_shot], internal_timeline_revisions=[saved_internal])
        class Transport:
            def __init__(self):
                self.location_reads = []
            def get_project_object_location(self, _project, object_id):
                self.location_reads.append((_project, object_id))
                return service.object_location(_project, object_id)
            def list_timelines(self, _project, *, cursor=None, limit=50):
                return [{"timeline_id": "main", "name": "Fixture"}], None
            def list_documents(self, _project, *, cursor=None, limit=50, kind=None):
                result = service.list_documents(_project, cursor=cursor, limit=limit, kind=kind)
                return result["items"], result["next_cursor"]

        opened_calls = []

        transport = Transport()
        client = SimpleNamespace(
            projects=SimpleNamespace(show=lambda _project: SimpleNamespace(ok=True, data={"project_id": project_id})),
            _remote=SimpleNamespace(_transport=transport),
            timelines=SimpleNamespace(open_bundle=lambda project, ref: (
                opened_calls.append((project, ref)) or SimpleNamespace(ok=True, data={
                    "bundle": bundle, "project_id": project_id, "timeline_id": "main",
                })
            )),
        )
        plan = export_plan(client, project_id, "main")
        assert {"sha256:" + row["sha256"] for row in plan["media"]} == {
            row["media_id"] for row in published_manifest["media"]
        }
        assert binding_pin["media_id"] in {row["media_id"] for row in published_manifest["media"]}
        assert plan["media"] == plan["manifest"]["media"]
        assert any(row["sha256"] == binding_pin["media_id"].removeprefix("sha256:")
                   and row["size"] == len(binding_text.encode("utf-8")) for row in plan["media"])
        exported_shot = next(shot for shot in plan["timeline"]["shots"].values()
                             if shot["payload"].get("text_bindings"))
        exported_binding = exported_shot["payload"]["text_bindings"][0]
        assert exported_binding["binding_id"] == binding_pin["binding_id"]
        assert exported_binding["media_id"] == binding_pin["media_id"]
        assert exported_binding["text"] == binding_text
        assert set(transport.location_reads) == {
            (project_id, row["media_id"]) for row in published_manifest["media"]
        }
        assert all("local_path" not in json.dumps(value) for value in (plan, plan["manifest"]))
        assert opened_calls == [(project_id, "main")]
    finally:
        service.close()


def test_export_timeline_writes_stored_entries_and_transcripts_atomically(tmp_path, monkeypatch):
    content = b"media bytes"
    digest = hashlib.sha256(content).hexdigest()
    binding_bytes = "Narration — café".encode("utf-8")
    binding_digest = hashlib.sha256(binding_bytes).hexdigest()
    transcript_entry = "transcripts/" + "a" * 64 + ".whisper.json"
    plan = {
        "manifest": {"format": "astrid.timeline/1", "name": "Film", "media": [
            {"sha256": digest, "size": len(content)},
            {"sha256": binding_digest, "size": len(binding_bytes)},
        ], "transcripts": [transcript_entry]},
        "timeline": {"parent": {"clips": []}, "shots": {"s1": {"payload": {"text_bindings": [
            {"binding_id": "binding-source", "kind": "voiceover_script", "media_id": "sha256:" + binding_digest,
            "content_hash": "sha256:" + binding_digest, "byte_size": len(binding_bytes), "text": binding_bytes.decode("utf-8")}
        ]}}}},
        "transcripts": {transcript_entry: {"document_id": "transcript:source", "kind": "media.transcript", "content": {"source_id": "whisper"}}},
        "media": [{"sha256": digest, "size": len(content), "original_name": "clip.mov"},
                  {"sha256": binding_digest, "size": len(binding_bytes), "original_name": "binding.txt"}],
    }
    monkeypatch.setattr(timeline_export, "export_plan", lambda *_args: plan)

    class Generated:
        def _request(self, method, path, *, expected, response_reader):
            response_reader(io.BytesIO(binding_bytes if binding_digest in path else content))

    client = SimpleNamespace(_remote=SimpleNamespace(_transport=SimpleNamespace(_generated=Generated())))
    path = tmp_path / "film.astrid"
    receipt = export_timeline(client, "p", "t", path)
    assert receipt["media_bytes"] == len(content) + len(binding_bytes)
    with zipfile.ZipFile(path) as archive:
        assert archive.namelist() == ["manifest.json", "timeline.json", transcript_entry, "media/" + digest, "media/" + binding_digest]
        assert all(archive.getinfo(name).compress_type == zipfile.ZIP_STORED for name in archive.namelist())
        assert archive.read("media/" + digest) == content
        assert archive.read("media/" + binding_digest) == binding_bytes
        assert json.loads(archive.read(transcript_entry)) == {"source_id": "whisper"}


def test_export_timeline_missing_media_names_object_and_removes_temporary_output(tmp_path, monkeypatch):
    digest = hashlib.sha256(b"x").hexdigest()
    plan = {"manifest": {"name": "Film"}, "timeline": {}, "transcripts": {},
            "media": [{"sha256": digest, "size": 1, "original_name": "missing-source.mov"}]}
    monkeypatch.setattr(timeline_export, "export_plan", lambda *_args: plan)
    class Generated:
        def _request(self, *_args, **_kwargs):
            raise FileNotFoundError("not present")
    client = SimpleNamespace(_remote=SimpleNamespace(_transport=SimpleNamespace(_generated=Generated())))
    destination = tmp_path / "missing.astrid"
    with pytest.raises(ValueError, match="missing-source.mov"):
        export_timeline(client, "p", "t", destination)
    assert not destination.exists()
    assert list(tmp_path.glob(".missing.astrid.*.tmp")) == []


def test_export_plan_refuses_project_pack_effect_by_name(monkeypatch):
    bundle = {"parent": {"clips": [{"clipType": "project-shimmer", "elementRef": {
        "packId": "project_0123456789abcdefabcd", "kind": "effect", "id": "project-shimmer",
        "revision": "sha256:" + "a" * 64,
    }}]}}
    monkeypatch.setattr(timeline_export, "compile_authoring_candidate", lambda _bundle: SimpleNamespace(publication={"dependency_manifest": {"media": []}}))
    client = SimpleNamespace(timelines=SimpleNamespace(open_bundle=lambda *_args: SimpleNamespace(ok=True, data={
        "bundle": bundle, "project_id": "project-1", "timeline_id": "main",
    })))
    with pytest.raises(ValueError, match="project-shimmer"):
        export_plan(client, "project-1", "main")


def test_export_object_stream_is_chunked_and_checks_digest_and_size():
    content = b"abcdefghij"
    class Response:
        def __init__(self):
            self.stream = io.BytesIO(content)
            self.read_sizes = []
        def read(self, size):
            self.read_sizes.append(size)
            return self.stream.read(min(size, 3))
    response = Response()
    class Generated:
        def _request(self, method, path, *, expected, response_reader):
            assert method == "GET" and path.endswith("sha256%3A" + "0" * 64)
            response_reader(response)
    transport = SimpleNamespace(_generated=Generated())
    client = SimpleNamespace(_remote=SimpleNamespace(_transport=transport))
    output = io.BytesIO()
    _write_object_stream(client, "sha256:" + "0" * 64, output, len(content), hashlib.sha256(content).hexdigest())
    assert output.getvalue() == content
    assert response.read_sizes and set(response.read_sizes) == {1024 * 1024}


def test_zip64_writer_streams_media_above_four_gib_into_sparse_archive(tmp_path, monkeypatch):
    size = 4 * 1024**3 + 123
    path = tmp_path / "large-sparse.astrid"

    class SparseFile:
        def __init__(self, raw):
            self.raw = raw
        def tell(self):
            return self.raw.tell()
        def seek(self, offset, whence=0):
            return self.raw.seek(offset, whence)
        def write(self, data):
            if len(data) >= 1024 and not any(data):
                self.raw.seek(len(data), 1)
                return len(data)
            return self.raw.write(data)
        def flush(self):
            return self.raw.flush()

    class Hash:
        def update(self, _chunk):
            pass
        def hexdigest(self):
            return "synthetic"

    class Response:
        def __init__(self):
            self.remaining = size
        def read(self, count):
            amount = min(count, self.remaining)
            self.remaining -= amount
            return bytes(amount)

    response = Response()
    class Generated:
        def _request(self, method, _route, *, expected, response_reader):
            assert method == "GET" and expected == (200,)
            response_reader(response)

    client = SimpleNamespace(_remote=SimpleNamespace(_transport=SimpleNamespace(_generated=Generated())))
    monkeypatch.setattr(timeline_export, "hashlib", SimpleNamespace(sha256=Hash))
    with path.open("w+b") as raw:
        sparse = SparseFile(raw)
        with zipfile.ZipFile(sparse, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            info = zipfile.ZipInfo("media/" + "a" * 64)
            info.compress_type = zipfile.ZIP_STORED
            with archive.open(info, "w", force_zip64=True) as member:
                _write_object_stream(client, "sha256:" + "a" * 64, member, size, "synthetic")
        sparse.flush()
    assert path.stat().st_size > 4 * 1024**3
    assert path.stat().st_blocks * 512 < 4 * 1024**2
    with zipfile.ZipFile(path) as archive:
        info = archive.getinfo("media/" + "a" * 64)
        assert info.file_size == size
        assert info.compress_type == zipfile.ZIP_STORED


# --- ARC-1 (Plan 137): capture archive membership -------------------------
# Characterization of the rule in export_plan when no selection is carried:
# every media.transcript document whose content.media_id is in the compiler
# media closure is exported, referenced or not. transcriptReferences only
# gate the missing-reference failure. ARC-3 (below) adds the carried
# selection: referenced transcripts plus the user's picks, or a complete
# backup, bound to the preview before anything is written.

_ARC1_MEDIA = "sha256:" + "1" * 64
_ARC1_MEDIA_DIGEST = "1" * 64
_ARC1_UNRELATED = "sha256:" + "2" * 64
_ARC1_DRAFT_ENTRY = "transcripts/" + _ARC1_MEDIA_DIGEST + ".draft.json"
_ARC1_PRODUCTION_ENTRY = "transcripts/" + _ARC1_MEDIA_DIGEST + ".production.json"


def _arc1_transcript_doc(document_id, media_id, source_id, marker, *, kind="media.transcript"):
    return {
        "document_id": document_id,
        "kind": kind,
        "content": {
            "schema": "media.transcript/v1",
            "media_id": media_id,
            "source_id": source_id,
            "marker": marker,
        },
    }


def _arc1_documents():
    return [
        _arc1_transcript_doc("doc-draft", _ARC1_MEDIA, "draft", "draft-body"),
        _arc1_transcript_doc("doc-production", _ARC1_MEDIA, "production", "production-body"),
        _arc1_transcript_doc("doc-unrelated", _ARC1_UNRELATED, "production", "unrelated-body"),
        _arc1_transcript_doc("doc-other-kind", _ARC1_MEDIA, "production", "other-kind-body", kind="media.other"),
    ]


def _arc1_bundle(references=None):
    config = {}
    if references is not None:
        config = {"bundle": {"transcriptReferences": {
            "schema": "media.transcript.references/v1",
            "associations": references,
        }}}
    return {
        "parent": {"revision_id": "parent-1", "config": config, "clips": []},
        "shots": {},
    }


class _Arc1Transport:
    """Fake Runtime transport recording the exact SDK read arguments."""

    def __init__(self, documents, *, pages=None, media_bytes=b"abc"):
        self.documents = documents
        self.pages = pages
        self.name = "Fixture"
        self.list_documents_calls = []
        self.list_timelines_calls = []
        self.location_calls = []
        # Every object streams the same bytes; their size is the 3 the
        # location metadata above reports.
        self._generated = SimpleNamespace(_request=lambda *_args, expected, response_reader: response_reader(io.BytesIO(media_bytes)))

    def list_documents(self, project_id, *, cursor=None, limit=50, kind=None):
        self.list_documents_calls.append((project_id, cursor, limit, kind))
        if self.pages is not None:
            index = 0 if cursor is None else int(cursor)
            next_cursor = str(index + 1) if index + 1 < len(self.pages) else None
            return list(self.pages[index]), next_cursor
        return list(self.documents), None

    def list_timelines(self, project_id, *, cursor=None, limit=50):
        self.list_timelines_calls.append((project_id, cursor, limit))
        return [{"timeline_id": "main", "name": self.name}], None

    def get_project_object_location(self, project_id, object_id):
        self.location_calls.append((project_id, object_id))
        return {
            "verified": True,
            "object_id": object_id,
            "digest": object_id.removeprefix("sha256:"),
            "size": 3,
            "media_type": "audio/wav",
            "filename": "clip.wav",
        }


def _arc1_client(bundle, transport, opened):
    def open_bundle(project, ref):
        opened.append((project, ref, copy.deepcopy(bundle)))
        return SimpleNamespace(ok=True, data={
            "bundle": copy.deepcopy(bundle),
            "project_id": "project-1",
            "timeline_id": "main",
        })

    return SimpleNamespace(
        _transport=transport,
        timelines=SimpleNamespace(open_bundle=open_bundle),
    )


def _arc1_compile(monkeypatch):
    monkeypatch.setattr(
        timeline_export,
        "compile_authoring_candidate",
        lambda _bundle: SimpleNamespace(publication={
            "dependency_manifest": {"media": [{"media_id": _ARC1_MEDIA}]},
        }),
    )


@pytest.mark.parametrize("references", [None, []])
def test_export_plan_transcript_membership_with_zero_references(monkeypatch, references):
    _arc1_compile(monkeypatch)
    transport = _Arc1Transport(_arc1_documents())
    opened = []
    client = _arc1_client(_arc1_bundle(references), transport, opened)

    plan = export_plan(client, "slug", "main")

    # Draft and production bodies for exported media are in; the unrelated
    # media control and the other-kind control stay out.
    assert set(plan["transcripts"]) == {_ARC1_DRAFT_ENTRY, _ARC1_PRODUCTION_ENTRY}
    assert plan["manifest"]["transcripts"] == [_ARC1_DRAFT_ENTRY, _ARC1_PRODUCTION_ENTRY]
    assert plan["transcripts"][_ARC1_DRAFT_ENTRY] == {
        "document_id": "doc-draft",
        "kind": "media.transcript",
        "content": {
            "schema": "media.transcript/v1",
            "media_id": _ARC1_MEDIA,
            "source_id": "draft",
            "marker": "draft-body",
        },
    }
    assert plan["transcripts"][_ARC1_PRODUCTION_ENTRY]["content"]["marker"] == "production-body"
    assert all("unrelated-body" != row["content"].get("marker") for row in plan["transcripts"].values())
    # Exact SDK arguments: caller project/ref reach open_bundle unchanged;
    # every later read uses the project_id from the opened bundle.
    assert [(project, ref) for project, ref, _bundle in opened] == [("slug", "main")]
    assert transport.list_documents_calls == [("project-1", None, 100, "media.transcript")]
    assert transport.list_timelines_calls == [("project-1", None, 50)]
    assert transport.location_calls == [("project-1", _ARC1_MEDIA)]


def test_export_plan_transcript_membership_with_one_explicit_reference(monkeypatch):
    _arc1_compile(monkeypatch)
    transport = _Arc1Transport(_arc1_documents())
    opened = []
    references = [{"documentId": "doc-production", "mediaId": _ARC1_MEDIA, "sourceId": "production"}]
    client = _arc1_client(_arc1_bundle(references), transport, opened)

    plan = export_plan(client, "slug", "main")

    # Without a carried selection, pinning one document does not narrow
    # membership: the draft body for the same media is still exported. Only a
    # carried ARC-3 selection narrows it (next test).
    assert set(plan["transcripts"]) == {_ARC1_DRAFT_ENTRY, _ARC1_PRODUCTION_ENTRY}
    assert plan["transcripts"][_ARC1_PRODUCTION_ENTRY]["document_id"] == "doc-production"


def test_export_plan_referenced_selection_with_one_explicit_reference(monkeypatch):
    # ARC-3 counterpart of the ARC-1 row above, on the same fixture: the
    # carried selection narrows membership to the referenced document; the
    # draft body for the same media is disclosed as left out.
    _arc1_compile(monkeypatch)
    transport = _Arc1Transport(_arc1_documents())
    references = [{"documentId": "doc-production", "mediaId": _ARC1_MEDIA, "sourceId": "production"}]
    client = _arc1_client(_arc1_bundle(references), transport, [])

    plan = export_plan(client, "slug", "main", selection={"mode": "referenced"})

    assert set(plan["transcripts"]) == {_ARC1_PRODUCTION_ENTRY}
    assert plan["transcripts"][_ARC1_PRODUCTION_ENTRY]["document_id"] == "doc-production"
    assert plan["manifest"]["transcripts"] == [_ARC1_PRODUCTION_ENTRY]
    assert plan["selection"]["mode"] == "referenced"
    assert plan["selection"]["extra"] == []
    assert plan["selection"]["excluded"] == ["doc-draft"]


@pytest.mark.parametrize("missing_id", ["doc-missing", "doc-unrelated"])
def test_export_plan_missing_transcript_reference_names_document(monkeypatch, missing_id):
    _arc1_compile(monkeypatch)
    transport = _Arc1Transport(_arc1_documents())
    opened = []
    references = [{"documentId": missing_id}]
    client = _arc1_client(_arc1_bundle(references), transport, opened)

    # Absent document, and a document whose media is outside the closure,
    # both fail closed and name the referenced documentId.
    with pytest.raises(ValueError, match="could not be exported: " + missing_id):
        export_plan(client, "slug", "main")


def test_export_plan_transcript_on_second_page_is_included(monkeypatch):
    _arc1_compile(monkeypatch)
    fillers = [
        _arc1_transcript_doc(f"doc-fill-{index}", _ARC1_UNRELATED, "production", f"fill-{index}")
        for index in range(100)
    ]
    production = _arc1_transcript_doc("doc-production", _ARC1_MEDIA, "production", "production-body")
    transport = _Arc1Transport([], pages=[fillers, [production]])
    opened = []
    client = _arc1_client(_arc1_bundle(None), transport, opened)

    plan = export_plan(client, "slug", "main")

    assert set(plan["transcripts"]) == {_ARC1_PRODUCTION_ENTRY}
    assert transport.list_documents_calls == [
        ("project-1", None, 100, "media.transcript"),
        ("project-1", "1", 100, "media.transcript"),
    ]


def test_export_action_replans_transcript_change_at_fixed_head(tmp_path, monkeypatch):
    from astrid.packs.rendering.actions.timeline_export_plan.run import build_export_plan_artifacts

    _arc1_compile(monkeypatch)
    # ARC-3a: the action request carries the SDK planner's selection.
    assert list(inspect.signature(export_plan).parameters) == ["client", "project", "timeline", "selection"]
    assert list(inspect.signature(build_export_plan_artifacts).parameters) == [
        "client", "project", "timeline", "out_dir", "selection",
    ]

    transport = _Arc1Transport(_arc1_documents())
    opened = []
    client = _arc1_client(_arc1_bundle(None), transport, opened)

    first_root = tmp_path / "one"
    first = build_export_plan_artifacts(client, "slug", "main", first_root)
    assert first == {
        "project": "slug",
        "timeline": "main",
        "name": "Fixture",
        "media_count": 1,
        "media_bytes": 3,
        "transcript_count": 2,
    }
    first_plan = json.loads((first_root / "plan.json").read_text(encoding="utf-8"))
    assert set(first_plan["transcripts"]) == {_ARC1_DRAFT_ENTRY, _ARC1_PRODUCTION_ENTRY}
    assert json.loads((first_root / "result.json").read_text(encoding="utf-8")) == first
    receipt = json.loads((first_root / "manifest.json").read_text(encoding="utf-8"))
    assert receipt["kind"] == "rendering.timeline_export_plan"
    assert receipt["inputs"] == {"project": "slug", "timeline": "main"}
    assert [row["name"] for row in receipt["outputs"]] == ["plan", "result"]

    # Fixed head: the opened bundle is identical, but the production
    # transcript document changes on the server between the two requests.
    transport.documents = [
        row for row in transport.documents if row["document_id"] != "doc-production"
    ]
    second_root = tmp_path / "two"
    second = build_export_plan_artifacts(client, "slug", "main", second_root)
    assert second == {**first, "transcript_count": 1}
    second_plan = json.loads((second_root / "plan.json").read_text(encoding="utf-8"))
    assert set(second_plan["transcripts"]) == {_ARC1_DRAFT_ENTRY}
    # Same saved head, different membership: without a carried selection the
    # re-plan follows the sidecar change (see the ARC-3 rows below for the
    # reviewed selection, which refuses this instead).
    assert second_plan["timeline"] == first_plan["timeline"]
    assert [(project, ref) for project, ref, _bundle in opened] == [("slug", "main"), ("slug", "main")]
    assert opened[0][2] == opened[1][2]


# --- ARC-3 (Plan 137): bind the archive selection --------------------------
# A selection shared by default carries the referenced transcripts; the user
# adds matching documents themselves; {"mode": "backup"} keeps every matching
# transcript. The writer takes the reviewed plan and writes exactly its bytes,
# or refuses with nothing written when the saved head or a selected transcript
# moved on after the preview.

_ARC3_MEDIA = "sha256:" + hashlib.sha256(b"abc").hexdigest()
_ARC3_PRODUCTION_ENTRY = "transcripts/" + _ARC3_MEDIA.removeprefix("sha256:") + ".production.json"
_ARC3_DRAFT_ENTRY = "transcripts/" + _ARC3_MEDIA.removeprefix("sha256:") + ".draft.json"


def _arc3_compile(monkeypatch):
    monkeypatch.setattr(timeline_export, "compile_authoring_candidate", lambda _bundle: SimpleNamespace(publication={
        "dependency_manifest": {"media": [{"media_id": _ARC3_MEDIA}]},
    }))


def _arc3_documents():
    return [
        _arc1_transcript_doc("doc-draft", _ARC3_MEDIA, "draft", "draft-body"),
        _arc1_transcript_doc("doc-production", _ARC3_MEDIA, "production", "production-body"),
    ]


def _arc3_export(monkeypatch, references, choice):
    """Preview with a choice, then write the reviewed plan as the CLI would."""
    _arc3_compile(monkeypatch)
    transport = _Arc1Transport(_arc3_documents())
    client = _arc1_client(_arc1_bundle(references), transport, [])
    plan = export_plan(client, "slug", "main", selection=choice)
    return transport, client, plan


def _arc3_archive(plan, path):
    """Read back every stored entry of a written plan."""
    with zipfile.ZipFile(path) as archive:
        bodies = {name: archive.read(name) for name in archive.namelist()}
    expected = {
        "manifest.json": json.dumps(plan["manifest"], ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8"),
        "timeline.json": json.dumps(plan["timeline"], ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8"),
        **{name: json.dumps(row["content"], ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
           for name, row in plan["transcripts"].items()},
        **{"media/" + item["sha256"]: b"abc" for item in plan["media"]},
    }
    assert bodies == expected
    return bodies


def test_export_timeline_writes_the_reviewed_selection_exactly(monkeypatch, tmp_path):
    references = [{"documentId": "doc-production", "mediaId": _ARC3_MEDIA, "sourceId": "production"}]
    # Referenced by default, plus one additional matching document the user picked.
    transport, client, plan = _arc3_export(monkeypatch, references, {"extra": ["doc-draft"]})

    # (3) The disclosure lists exactly what will be written.
    assert set(plan["transcripts"]) == {_ARC3_DRAFT_ENTRY, _ARC3_PRODUCTION_ENTRY}
    assert plan["manifest"]["transcripts"] == sorted(plan["transcripts"])
    assert [item["sha256"] for item in plan["media"]] == [_ARC3_MEDIA.removeprefix("sha256:")]
    assert plan["manifest"]["media"] == plan["media"]
    assert plan["selection"] == {
        "mode": "referenced", "referenced": ["doc-production"], "extra": ["doc-draft"], "excluded": [],
        "snapshot": {
            "timeline": hashlib.sha256(json.dumps(plan["timeline"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
            "referenced": hashlib.sha256(b'["doc-production"]').hexdigest(),
            "transcripts": {name: hashlib.sha256(json.dumps(row["content"], ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
                            for name, row in plan["transcripts"].items()},
        },
    }
    assert plan["selection"]["snapshot"]["timeline"] != plan["selection"]["snapshot"]["transcripts"][_ARC3_DRAFT_ENTRY]

    # The reviewed plan reaches the writer as stored JSON, as an artifact would.
    path = tmp_path / "film.astrid"
    receipt = export_timeline(client, "slug", "main", path, selection=json.loads(json.dumps(plan)))
    bodies = _arc3_archive(plan, path)
    assert list(bodies) == ["manifest.json", "timeline.json", _ARC3_DRAFT_ENTRY, _ARC3_PRODUCTION_ENTRY, "media/" + _ARC3_MEDIA.removeprefix("sha256:")]
    assert json.loads(bodies[_ARC3_PRODUCTION_ENTRY])["marker"] == "production-body"
    assert json.loads(bodies[_ARC3_DRAFT_ENTRY])["marker"] == "draft-body"
    assert receipt == {"path": str(path), "name": "Fixture", "media_count": 1, "media_bytes": 3,
                      "archive_bytes": path.stat().st_size}
    # The preview and the writer's binding read each resolved the media
    # location once; the write itself only streams the reviewed objects.
    assert transport.location_calls == [("project-1", _ARC3_MEDIA), ("project-1", _ARC3_MEDIA)]


def test_export_timeline_refuses_a_stale_selection_without_replacing_the_destination(monkeypatch, tmp_path):
    previous = b"previous archive"
    references = [{"documentId": "doc-production"}]
    for change, moved in (("head", "timeline"), ("sidecar", "transcript " + _ARC3_PRODUCTION_ENTRY)):
        transport, client, plan = _arc3_export(monkeypatch, references, {})
        destination = tmp_path / change / "film.astrid"
        destination.parent.mkdir()
        destination.write_bytes(previous)
        if change == "head":
            # A competing save lands after the preview; it keeps the same
            # transcript reference, so only the saved timeline differs.
            saved = _arc1_bundle(references)
            saved["parent"]["revision_id"] = "parent-2"
            client.timelines.open_bundle = lambda project, ref: SimpleNamespace(ok=True, data={
                "bundle": copy.deepcopy(saved), "project_id": "project-1", "timeline_id": "main",
            })
        else:
            # The saved head holds; a selected transcript changes on its own.
            next(row for row in transport.documents if row["document_id"] == "doc-production")["content"]["marker"] = "edited-body"

        with pytest.raises(ValueError, match="stale: " + moved + " changed since it was previewed; preview the export again"):
            export_timeline(client, "slug", "main", destination, selection=plan)
        assert destination.read_bytes() == previous
        assert [entry.name for entry in destination.parent.iterdir()] == ["film.astrid"]


def test_unselected_plan_lists_referenced_documents_and_keeps_them_out_of_the_archive(monkeypatch, tmp_path):
    # One referenced transcript, one unreferenced transcript for the same
    # media, one transcript for unrelated media (plus an other-kind control).
    _arc3_compile(monkeypatch)
    documents = _arc3_documents() + [_arc1_transcript_doc("doc-unrelated", _ARC1_UNRELATED, "production", "unrelated-body")]
    transport = _Arc1Transport(documents)
    client = _arc1_client(_arc1_bundle([{"documentId": "doc-production"}]), transport, [])

    plan = export_plan(client, "slug", "main")

    # Unselected is still a complete backup; the plan also names what the
    # timeline references so the App can tell referenced from extra.
    assert set(plan["transcripts"]) == {_ARC3_DRAFT_ENTRY, _ARC3_PRODUCTION_ENTRY}
    assert plan["selection"]["mode"] == "backup"
    assert plan["selection"]["referenced"] == ["doc-production"]
    assert plan["selection"]["extra"] == []
    assert plan["selection"]["excluded"] == []
    assert "referenced" not in plan["manifest"]

    path = tmp_path / "film.astrid"
    export_timeline(client, "slug", "main", path, selection=plan)
    bodies = _arc3_archive(plan, path)
    assert "referenced" not in json.loads(bodies["manifest.json"])
    assert "selection" not in json.loads(bodies["manifest.json"])
    assert all(b'"referenced"' not in body for body in bodies.values())


def test_export_timeline_refuses_a_reference_set_changed_after_preview(monkeypatch, tmp_path):
    transport, client, plan = _arc3_export(monkeypatch, [{"documentId": "doc-production"}], {})
    assert plan["selection"]["referenced"] == ["doc-production"]
    destination = tmp_path / "out" / "film.astrid"
    destination.parent.mkdir()
    destination.write_bytes(b"previous archive")
    # A save after the preview also references the draft body.
    saved = _arc1_bundle([{"documentId": "doc-production"}, {"documentId": "doc-draft"}])
    client.timelines.open_bundle = lambda project, ref: SimpleNamespace(ok=True, data={
        "bundle": copy.deepcopy(saved), "project_id": "project-1", "timeline_id": "main",
    })

    with pytest.raises(ValueError, match="stale: timeline, transcript references, transcript " + _ARC3_DRAFT_ENTRY + " changed since"):
        export_timeline(client, "slug", "main", destination, selection=plan)
    assert destination.read_bytes() == b"previous archive"
    assert [entry.name for entry in destination.parent.iterdir()] == ["film.astrid"]


def test_export_timeline_refuses_a_timeline_renamed_after_preview(monkeypatch, tmp_path):
    transport, client, plan = _arc3_export(monkeypatch, [{"documentId": "doc-production"}], {})
    assert plan["manifest"]["name"] == "Fixture"
    destination = tmp_path / "out" / "film.astrid"
    destination.parent.mkdir()
    destination.write_bytes(b"previous archive")
    # The saved head and transcripts are unchanged, so the snapshot still
    # matches; only the manifest name the archive would carry moved on.
    transport.name = "Renamed"

    with pytest.raises(ValueError, match="stale: it no longer matches what was previewed; preview the export again"):
        export_timeline(client, "slug", "main", destination, selection=plan)
    assert destination.read_bytes() == b"previous archive"
    assert [entry.name for entry in destination.parent.iterdir()] == ["film.astrid"]


def test_export_timeline_keeps_the_reviewed_bytes_when_an_unselected_transcript_changes(monkeypatch, tmp_path):
    transport, client, plan = _arc3_export(monkeypatch, [{"documentId": "doc-production"}], {})
    assert set(plan["transcripts"]) == {_ARC3_PRODUCTION_ENTRY}
    # Excluded draft body edited, and a new matching document appears: neither
    # is part of the reviewed bytes, so they do not force a new preview.
    transport.documents[0]["content"]["marker"] = "edited-draft"
    transport.documents.append(_arc1_transcript_doc("doc-new", _ARC3_MEDIA, "new", "new-body"))
    path = tmp_path / "film.astrid"

    export_timeline(client, "slug", "main", path, selection=plan)

    assert set(_arc3_archive(plan, path)) == {"manifest.json", "timeline.json", _ARC3_PRODUCTION_ENTRY, "media/" + _ARC3_MEDIA.removeprefix("sha256:")}
    assert json.loads(_arc3_archive(plan, path)[_ARC3_PRODUCTION_ENTRY])["marker"] == "production-body"


def test_export_timeline_complete_backup_writes_every_matching_transcript(monkeypatch, tmp_path):
    transport, client, plan = _arc3_export(monkeypatch, None, {"mode": "backup"})
    transport.documents.append(_arc1_transcript_doc("doc-unrelated", _ARC1_UNRELATED, "production", "unrelated-body"))

    assert set(plan["transcripts"]) == {_ARC3_DRAFT_ENTRY, _ARC3_PRODUCTION_ENTRY}
    assert plan["selection"]["mode"] == "backup"
    assert plan["selection"]["excluded"] == []
    export_timeline(client, "slug", "main", tmp_path / "backup.astrid", selection=plan)
    bodies = _arc3_archive(plan, tmp_path / "backup.astrid")
    assert {json.loads(bodies[name])["marker"] for name in (_ARC3_DRAFT_ENTRY, _ARC3_PRODUCTION_ENTRY)} == {"draft-body", "production-body"}
    assert all(b"unrelated-body" not in body for body in bodies.values())


@pytest.mark.parametrize("extra,missing", [
    (["doc-missing"], "doc-missing"),
    (["doc-unrelated"], "doc-unrelated"),
])
def test_export_plan_refuses_selected_transcripts_that_cannot_be_exported(monkeypatch, extra, missing):
    _arc3_compile(monkeypatch)
    transport = _Arc1Transport(_arc1_documents())
    client = _arc1_client(_arc1_bundle(None), transport, [])
    # An absent document and a document outside the media closure are both
    # named and refused; a backup takes no picks.
    with pytest.raises(ValueError, match="could not be exported: " + missing):
        export_plan(client, "slug", "main", selection={"extra": extra})
    with pytest.raises(ValueError, match="complete backup selects every matching transcript"):
        export_plan(client, "slug", "main", selection={"mode": "backup", "extra": ["doc-draft"]})
    with pytest.raises(ValueError, match="unknown export selection mode"):
        export_plan(client, "slug", "main", selection={"mode": "everything"})


def test_export_timeline_refuses_a_selection_edited_after_preview(monkeypatch, tmp_path):
    transport, client, plan = _arc3_export(monkeypatch, [{"documentId": "doc-production"}], {})
    destination = tmp_path / "film.astrid"
    destination.write_bytes(b"previous archive")
    # The saved head and transcripts still match the snapshot, but the plan
    # handed to the writer no longer holds the previewed transcript body.
    plan["transcripts"][_ARC3_PRODUCTION_ENTRY]["content"]["marker"] = "smuggled-body"

    with pytest.raises(ValueError, match="stale"):
        export_timeline(client, "slug", "main", destination, selection=plan)
    assert destination.read_bytes() == b"previous archive"
    with pytest.raises(ValueError, match="plan returned by export_plan"):
        export_timeline(client, "slug", "main", destination, selection=plan["selection"])
    assert destination.read_bytes() == b"previous archive"


# --- ARC-4 (Plan 137): respect extension fields ----------------------------
# ARC-1 membership repeated with the ARC-2 cases pinned in
# plans/137-predictable-timeline-archives/evidence/fields.md (P1 to P4, R1,
# R3, the selection variants). The synthetic pointers map onto the writer's
# real locations: /assets/0 is parent.registry.assets["asset-arc2-a"],
# /shots/N are rows of the shots mapping, and the declared effect
# /shots/1/effects/0 is a transition reference on that shot's clip. The
# opaque namespace is carried both where fields.md pins it (/extensions) and
# in the authoring bundle's real opaque slot (parent.extension_fields).

_ARC4_HEX = "516d04048af9b86d7cffcfc63e3004e68c8502b14efa24be37ba109afd5f6f7b"
_ARC4_M = "sha256:" + _ARC4_HEX
_ARC4_MA = "media/" + _ARC4_HEX
_ARC4_BYTES = {
    _ARC4_HEX: b"ARC2 declared managed copy\n",
    "5d483804b806043396a23ac8009a598e843898237a46d0e02f2865ac6f98eeca": b"ARC2 synthetic media B\n",
    "47a1d615a036078aa846c8e4062ee2fadab47d433c444c236a40209367de3e16": b"ARC2 synthetic media C\n",
    "609b6349eddb982b179d1ee5f9bb27616aea7ce68005a88e21043dcc17b833b1": b"ARC2 undeclared extra\n",
}
_ARC4_REF = "transcript:82142fd2919be9ea0b11595e9eff1ed1bb11a01c0a4b6ab5e394d50c1b926d5e"
_ARC4_DOCS = {  # source_id: (document id, text, pinned entry digest)
    "arc2-ref": (_ARC4_REF, "referenced transcript body ARC2-REF",
                 "1904a9cb4673596ee27612d4c947e48fddcaafe59e2a6c051208d13498fd6fad"),
    "arc2-extra": ("transcript:325105e1c344341da38625f2ea484d45530b280919a3421b8a8f860b27cfa955",
                   "extra transcript body ARC2-EXTRA",
                   "5fb645a4126e18761879ba6bc1a3c96c2d6699ef95858f8853d11b03e4f96b72"),
    "arc2-draft": ("transcript:76c6447090aa9cecdb4393d8243e36e2400e31e4335bcc9a2251c121b575b8ae",
                   "draft transcript body ARC2-DRAFT",
                   "7c7088a92bd9c3ef445de5014b910911c02ab907df805098877eac7d8d3207e8"),
    "arc2-prod": ("transcript:875672314d388e2c2ca7e6da598a92648977e8dcee6283957a86df7d4245abf1",
                  "production transcript body ARC2-PROD",
                  "bc55629bcb8890f1af6850bbb62c33f1be6717823f5b3d5dd61a9bb18433662f"),
}
_ARC4_SOURCE = "/srv/arc2-fixtures/media-a.bin"
_ARC4_NS = "urn:arc2:examples:opaque"
_ARC4_ASSOCIATION = {"assetId": "asset-arc2-a", "documentId": _ARC4_REF}
_ARC4_OPAQUE = {
    "source": "/shots/1",
    "media": "/assets/2",
    "destination": "/shots/0",
    "transition": "crossfade",
    "clipType": "note-only-clip",
    "transcriptReferences": {"schema": "media.transcript.references/v1", "associations": [dict(_ARC4_ASSOCIATION)]},
}
_ARC4_NOTES = "transition near clipTypeB refers to media-a"
_ARC4_MANAGED = {"digest": _ARC4_M, "entry": _ARC4_MA}
_ARC4_EFFECT = {"packId": "arc2.synthetic-pack", "kind": "transition", "id": "effect-arc2-real",
                "revision": None, "pinned": False}


def _arc4_entry(source_id):
    return "transcripts/" + _ARC4_HEX + "." + source_id + ".json"


def _arc4_bundle(associations=(_ARC4_ASSOCIATION,)):
    return {
        "schema_version": 1,
        "project_id": "project-arc2-src",
        "parent": {
            "revision_id": "parent-1",
            "config": {"bundle": {"transcriptReferences": {
                "schema": "media.transcript.references/v1",
                "associations": [dict(row) for row in associations]}}},
            "clips": [],
            "registry": {"assets": {
                "asset-arc2-a": {"media_id": _ARC4_M, "source": _ARC4_SOURCE, "managedCopy": dict(_ARC4_MANAGED)},
                "asset-arc2-b": {},
                "asset-arc2-c": {},
            }},
            "extension_fields": {_ARC4_NS: copy.deepcopy(_ARC4_OPAQUE)},
        },
        "shots": {
            "shot-arc2-0": {"notes": _ARC4_NOTES, "internal_timeline": {"clips": []}},
            "shot-arc2-1": {"internal_timeline": {"clips": [{
                "clipType": "video", "asset": "asset-arc2-a",
                "transition": {"id": "effect-arc2-real", "packId": "arc2.synthetic-pack", "kind": "transition"}}]}},
        },
        "extensions": {_ARC4_NS: copy.deepcopy(_ARC4_OPAQUE)},
    }


class _Arc4Transport(_Arc1Transport):
    """The fixture workspace: four matching transcripts and four media objects."""

    def __init__(self):
        super().__init__([
            {"document_id": document_id, "kind": "media.transcript", "content": {
                "media_id": _ARC4_M, "schema": "media.transcript/v1", "source_id": source_id, "text": text}}
            for source_id, (document_id, text, _digest) in _ARC4_DOCS.items()
        ])
        self.streamed = []

        def request(_method, path, *, expected, response_reader):
            digest = path.rsplit("%3A", 1)[-1]
            self.streamed.append(digest)
            response_reader(io.BytesIO(_ARC4_BYTES[digest]))

        self._generated = SimpleNamespace(_request=request)

    def get_project_object_location(self, project_id, object_id):
        row = super().get_project_object_location(project_id, object_id)
        return {**row, "size": len(_ARC4_BYTES[object_id.removeprefix("sha256:")])}


def _arc4_client(monkeypatch, bundle):
    # The selected publication is asset-arc2-a through its declared managed copy.
    monkeypatch.setattr(timeline_export, "compile_authoring_candidate", lambda _bundle: SimpleNamespace(
        publication={"dependency_manifest": {"media": [{"media_id": _ARC4_M}]}}))
    transport = _Arc4Transport()
    return transport, _arc1_client(bundle, transport, [])


def test_arc4_default_sharing_preserves_opaque_twins_and_writes_declared_membership(monkeypatch, tmp_path):
    bundle = _arc4_bundle()
    transport, client = _arc4_client(monkeypatch, bundle)
    plan = export_plan(client, "slug", "main", selection={"mode": "referenced"})
    assert plan["selection"]["referenced"] == [_ARC4_REF]
    assert plan["selection"]["excluded"] == sorted(_ARC4_DOCS[name][0] for name in ("arc2-extra", "arc2-draft", "arc2-prod"))
    # P3: only the declared transition is a dependency; the opaque clipType
    # and transition keys and the prose notes add nothing.
    assert plan["manifest"]["elements"] == [_ARC4_EFFECT]

    path = tmp_path / "film.astrid"
    export_timeline(client, "slug", "main", path, selection=plan)
    with zipfile.ZipFile(path) as archive:
        bodies = {name: archive.read(name) for name in archive.namelist()}
    assert set(bodies) == {"manifest.json", "timeline.json", _arc4_entry("arc2-ref"), _ARC4_MA}
    assert hashlib.sha256(bodies[_arc4_entry("arc2-ref")]).hexdigest() == _ARC4_DOCS["arc2-ref"][2]
    # No undeclared media: only the managed copy was read; B, C and the
    # undeclared extra beside it were never streamed.
    assert transport.streamed == [_ARC4_HEX]
    # No copied workstation path anywhere in the archive.
    assert not any(_ARC4_SOURCE.encode() in body for body in bodies.values())

    timeline = json.loads(bodies["timeline.json"])
    # P1, P2, P3: every opaque value, in both locations, is verbatim.
    assert timeline["extensions"] == {_ARC4_NS: _ARC4_OPAQUE}
    assert timeline["parent"]["extension_fields"] == {_ARC4_NS: _ARC4_OPAQUE}
    assert timeline["parent"]["config"]["bundle"]["transcriptReferences"]["associations"] == [_ARC4_ASSOCIATION]
    assert timeline["shots"]["shot-arc2-0"]["notes"] == _ARC4_NOTES
    # P2 declared: the locator slot is cleaned up and nothing else of the asset changes.
    assert timeline["parent"]["registry"]["assets"]["asset-arc2-a"] == {"media_id": _ARC4_M, "managedCopy": _ARC4_MANAGED}
    # P4: the declared managed copy is in the archive at its declared digest,
    # and the archive media are exactly the publication media.
    managed = timeline["parent"]["registry"]["assets"]["asset-arc2-a"]["managedCopy"]
    assert bodies[managed["entry"]] == _ARC4_BYTES[_ARC4_HEX]
    assert "sha256:" + hashlib.sha256(bodies[managed["entry"]]).hexdigest() == managed["digest"]
    manifest = json.loads(bodies["manifest.json"])
    assert {"media/" + item["sha256"] for item in manifest["media"]} == {name for name in bodies if name.startswith("media/")}
    # The saved source project is unchanged by the export.
    assert bundle == _arc4_bundle()


@pytest.mark.parametrize("associations,selection,included", [
    ((_ARC4_ASSOCIATION,), {"mode": "referenced", "extra": [_ARC4_DOCS["arc2-extra"][0]]}, {"arc2-ref", "arc2-extra"}),
    ((_ARC4_ASSOCIATION,), {"mode": "backup"}, set(_ARC4_DOCS)),
    ((), {"mode": "referenced"}, set()),
])
def test_arc4_selection_variants_ignore_the_opaque_association(monkeypatch, associations, selection, included):
    _transport, client = _arc4_client(monkeypatch, _arc4_bundle(associations))
    plan = export_plan(client, "slug", "main", selection=selection)
    assert set(plan["transcripts"]) == {_arc4_entry(name) for name in included}
    assert len(plan["selection"]["excluded"]) == 4 - len(included)
    assert plan["selection"]["referenced"] == ([_ARC4_REF] if associations else [])
    # The opaque twin selects nothing and stays verbatim in every variant.
    assert plan["timeline"]["extensions"] == {_ARC4_NS: _ARC4_OPAQUE}
    for entry, row in plan["transcripts"].items():
        digest = hashlib.sha256(json.dumps(row["content"], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        assert digest == _ARC4_DOCS[entry.split(".")[-2]][2]


def test_arc4_strip_machine_paths_keeps_opaque_pointer_strings():
    bundle = _arc4_bundle()
    cleaned = _strip_machine_paths(bundle)
    assert bundle == _arc4_bundle()
    for opaque in (cleaned["extensions"][_ARC4_NS], cleaned["parent"]["extension_fields"][_ARC4_NS]):
        assert (opaque["source"], opaque["media"], opaque["destination"]) == ("/shots/1", "/assets/2", "/shots/0")
    assert "source" not in cleaned["parent"]["registry"]["assets"]["asset-arc2-a"]


def test_arc4_inventory_ignores_opaque_transition_and_clip_type():
    assert inventory_elements(_arc4_bundle(), elements=[]) == [_ARC4_EFFECT]


def _arc4_refuses(monkeypatch, tmp_path, bundle, pointer):
    _transport, client = _arc4_client(monkeypatch, bundle)
    saved = copy.deepcopy(bundle)
    destination = tmp_path / "out" / "film.astrid"
    destination.parent.mkdir()
    destination.write_bytes(b"previous archive")
    with pytest.raises(ValueError, match="at '" + pointer + "'") as raised:
        export_timeline(client, "slug", "main", destination)
    assert destination.read_bytes() == b"previous archive"
    assert [entry.name for entry in destination.parent.iterdir()] == ["film.astrid"]
    assert bundle == saved
    return str(raised.value)


def test_arc4_r1_unsupported_declared_association_refuses_by_row(monkeypatch, tmp_path):
    bundle = _arc4_bundle([{"documentId": _ARC4_REF, "source": _ARC4_SOURCE}])
    message = _arc4_refuses(monkeypatch, tmp_path, bundle, "/parent/config/bundle/transcriptReferences/associations/0")
    assert "missing assetId" in message and "'source'" in message
    assert "associations/0/source" not in message


def test_arc4_r3_bare_extension_lookalike_refuses_by_name(monkeypatch, tmp_path):
    bundle = _arc4_bundle()
    bundle["extensions"]["transcriptReferences"] = copy.deepcopy(_ARC4_OPAQUE["transcriptReferences"])
    _arc4_refuses(monkeypatch, tmp_path, bundle, "/extensions/transcriptReferences")


# A document without extension data exports exactly as before ARC-4: any
# absolute source/media is stripped and any loopback object URL is
# normalized wherever it sits, and elements under params or base_* copies
# are still dependencies. EXPECTED was produced by the pre-ARC-4 exporter.
_ARC4_PLAIN = {
    "parent": {
        "revision_id": "parent-1",
        "config": {"source": "/Users/alice/movie.mp4",
                   "notes": {"media": "C:\\clips\\a.wav", "Source": "file:///tmp/x.wav", "label": "/kept"}},
        "clips": [{"clipType": "video", "params": {
            "poster": "http://localhost:8080/v1/objects/" + "c" * 64,
            "source": "/abs/b.mp4", "inner": {"clipType": "am-glow"}}}],
        "registry": {"assets": {"a": {
            "thumbnail": "http://127.0.0.1:17340/api/runtime/v1/objects/sha256%3A" + "b" * 64}}},
    },
    "base_parent_payload": {"clips": [{"clipType": "am-base", "transition": "wipe"}]},
    "shots": {"s": {"payload": {"extras": {"media": "/var/m.wav", "label": "/kept"}}}},
}
_ARC4_PLAIN_EXPECTED = {
    "parent": {
        "revision_id": "parent-1",
        "config": {"notes": {"label": "/kept"}},
        "clips": [{"clipType": "video", "params": {"poster": "sha256:" + "c" * 64, "inner": {"clipType": "am-glow"}}}],
        "registry": {"assets": {"a": {"thumbnail": "sha256:" + "b" * 64}}},
    },
    "base_parent_payload": {"clips": [{"clipType": "am-base", "transition": "wipe"}]},
    "shots": {"s": {"payload": {"extras": {"label": "/kept"}}}},
}


def test_arc4_document_without_extension_data_exports_as_before(monkeypatch):
    _transport, client = _arc4_client(monkeypatch, _ARC4_PLAIN)
    plan = export_plan(client, "slug", "main")
    assert plan["timeline"] == _ARC4_PLAIN_EXPECTED
    assert {(row["kind"], row["id"]) for row in plan["manifest"]["elements"]} == {
        ("effect", "am-base"), ("effect", "am-glow"), ("transition", "wipe")}
