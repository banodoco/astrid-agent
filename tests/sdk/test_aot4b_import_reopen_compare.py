"""AOT-4b (Plan 130): reopen and compare an imported candidate.

Focused proof for the R19 card ``AOT-4b`` — *"Build a detached import and stage
the product create and archive paths on a clean copy. Map IDs without
collisions, compare user edits, extension payloads, transcripts, statuses and
compiled inputs."* — whose approved scope is
``plans/130-adopt-open-timeline-format/evidence/aot-3.md`` §1 row ``AOT-4b``:

    Detached import into a scratch/detached document on a clean copy: ID remap
    table, normalized comparison of edits, extension payloads, transcripts,
    statuses and compiled inputs; rejection rules for duplicate identity,
    incomplete manifest, unsupported required semantics.

Every assertion runs against the real Agent SDK plus an in-process Runtime
(``RealmStore`` + ``RuntimeService``, the trusted seed boundary AOT-4a used).
The surfaces are the shipped ones:

* ``astrid.sdk.timeline_export.export_plan`` / ``export_timeline`` write a real
  ``astrid.timeline/1`` archive from a real saved head — AOT-4a's export is this
  card's input, so it is exercised rather than restated;
* ``astrid.sdk.timeline_import.import_timeline`` is the product archive path:
  preflight, pack and transcript decisions, the required uploads, one guarded
  commit;
* ``astrid.sdk.timeline_import_prepare.prepare_import`` is the *detached*
  candidate — *"Build and compile a detached import candidate; performs no
  Runtime writes"* — and its key set is exactly the body the Runtime's
  ``import_timeline`` accepts (``allowed``, ``runtime_protocol/service.py``);
* ``astrid.sdk.timeline_duplicate.id_map`` / ``copy_content`` are the ID remap
  table and the copy/compile step ``prepare_import`` calls;
* ``check_import_manifest`` / ``import_differences`` / ``_transcript_documents``
  own the three refusal classes the card names.

Two of the card's words are not this pin's vocabulary, and are mapped rather
than invented:

* **statuses.** Plan 126's ``status`` records are not at the pin. The shipped
  equivalent is the track ``role`` decision — ``output`` renders, ``source`` is
  reference material the App keeps for the editor and the render payload drops —
  plus the placement projection that normalizes a ``source`` track to ``output``
  (``astrid/core/timeline/banodoco_composer._exclude_source_tracks``,
  ``shot_composition_projection._build_track_group``). Both are asserted.
* **the product create path.** AOT-3 §1 forbids ``createTimeline`` /
  ``importTimeline`` / ``createTimelineView`` on this card's route, so the
  create half of the transfer is *staged*: the request is built from the
  detached candidate and handed to a recording stand-in whose rules are the
  Runtime's own (accepted body keys, a request hash over
  ``{project_id, prepared, source}``, "same key → the same committed resource",
  "changed request under a used key → conflict", derived per-object child keys).
  The clean target Runtime is read afterwards and must still own nothing, and
  the Runtime's read-only receipt ledger must show no committed outcome for the
  staged key: no invented success.

``Prove real saves after the TE join`` is Release 20 (``TE-4``) and is not
claimed here. No product behaviour is changed by this file.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from astrid.core.timeline.banodoco_composer import _exclude_source_tracks
from astrid.sdk.timeline_duplicate import id_map
from astrid.sdk.timeline_import import _derived_key, import_timeline
from astrid.sdk.timeline_import_prepare import (
    _document_id,
    check_import_manifest,
    import_differences,
    prepare_import,
)

PICTURE_BYTES = b"picture-bytes"
AUDIO_BYTES = b"audio-bytes"
TEXT_BYTES = b"hello"

# The ARC-2 case (Plan 137 evidence/fields.md, P1 to P4): a named extension
# namespace holding pointers that are prose rather than references, and a clip
# type no installation provides.
NS = "urn:arc2:examples:opaque"
FALSE_EFFECT = "note-only-clip"
MACHINE_PATH = "/srv/arc2-fixtures/media-a.bin"
OPAQUE_TWIN = "transcript:opaque-only"
OPAQUE = {
    "source": "/shots/1",
    "media": "/assets/2",
    "destination": "/shots/0",
    "transition": "crossfade",
    "clipType": FALSE_EFFECT,
    "transcriptReferences": {
        "schema": "media.transcript.references/v1",
        "associations": [{"assetId": "direct", "documentId": OPAQUE_TWIN}],
    },
}

SOURCE_PROJECT = "aot4b-source"
TARGET_PROJECT = "aot4b-target"
SOURCE_TIMELINE = "main"
REOPENED = "reopened"

MANIFEST_KEYS = {"format", "name", "exported_at", "astrid", "theme", "media", "elements", "transcripts"}
# `runtime_protocol/service.py` import_timeline `allowed`, and the detached
# candidate's own key set: they must be the same six names.
IMPORT_BODY_KEYS = {"timeline_id", "name", "publication", "transcripts", "text_bindings", "differences"}
FALSE_EFFECT_ROW = {"packId": "", "kind": "effect", "id": FALSE_EFFECT, "revision": "", "pinned": False}


def _canonical(value: Any) -> bytes:
    """The archive writer's own serialization (``timeline_export._canonical``)."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _digest(value: Any) -> str:
    return "sha256:" + hashlib.sha256(_canonical(value)).hexdigest()


# --- the source: one real saved head on a real Runtime -----------------------


def _runtime(tmp_path, name, *, slug, timeline=False):
    """A real Runtime on its own realm, with one project (AOT-4a's test boundary)."""
    from astrid.sdk.timeline.commit import create_runtime_commit_service
    from runtime_protocol import service as runtime_service
    from runtime_protocol import store as runtime_store

    store_root = tmp_path / name
    runtime_store.RealmStore.initialize(store_root).close()
    service = runtime_service.RuntimeService(store_root)
    service.register_timeline_commit_provider(create_runtime_commit_service())
    project_id = service.create_project({"slug": slug, "name": slug},
                                        idempotency_key=f"{slug}-project")["id"]
    if timeline:
        service.create_timeline(project_id, SOURCE_TIMELINE, idempotency_key=f"{slug}-timeline")
    return service, project_id


def _source_publication(project_id, picture, audio, text_media, transcript_doc):
    """The AOT-4a/ARC-2 authored closure: two shots, opaque fields, a false effect name.

    ``tests.timeline.test_authoring_bundle._closure`` is the checked-in closure
    AOT-4a already exports; this adds only the AOT-4b ingredients (a managed
    UTF-8 text binding, the ARC-2 opaque namespace, a declared transcript
    reference, a ``role: "source"`` reference track and one unknown clip type).
    """
    from tests.timeline.test_authoring_bundle import AUDIO, OLD, _closure, _replace_values

    parent, shots, internals = _closure(shared=True)
    replacements = {OLD: picture, AUDIO: audio, "project-1": project_id}
    parent = _replace_values(parent, replacements)
    shots = _replace_values(shots, replacements)
    internals = _replace_values(internals, replacements)
    # The fixture's occurrence carries a source_offset with no matching clip
    # trim, which the compiler refuses; the transfer proof does not need it.
    for occurrence in parent["payload"]["occurrences"]:
        occurrence.pop("source_offset", None)

    shot_payload = shots[0]["payload"]
    shot_payload["text_bindings"] = [{
        "binding_id": "binding-voice", "kind": "voiceover_script", "slot": "voiceover", "head": 1,
        "media_id": text_media, "content_hash": text_media, "byte_size": len(TEXT_BYTES),
        "mime_type": "text/plain",
    }]
    # A workstation locator outside any extension namespace: export must remove
    # it, and the removal must be visible rather than silent.
    shot_payload["items"][0]["metadata"]["source"] = MACHINE_PATH

    internal = internals[0]["payload"]
    internal["tracks"].append({"id": "guides", "kind": "visual", "role": "source"})
    internal["clips"].append({"id": "guide-1", "track": "guides", "clipType": "media",
                              "asset": "old-picture", "at": 0, "hold": 1,
                              "opaque_clip": {"keep": "guide"}})
    internal["clips"].append({"id": "note-1", "track": "picture", "clipType": FALSE_EFFECT,
                              "at": 0, "hold": 1})

    parent_payload = parent["payload"]
    parent_payload["extension_fields"] = {NS: copy.deepcopy(OPAQUE)}
    parent_payload["config"]["bundle"] = {
        "transcriptReferences": {"schema": "media.transcript.references/v1",
                                 "associations": [{"assetId": "direct", "documentId": transcript_doc}]},
    }
    # ARC-2 P4: a declared managed copy keeps its digest and entry; its opaque
    # locator is the only part export removes.
    parent_payload["registry"]["assets"]["asset-arc2-a"] = {
        "media_id": picture,
        "managedCopy": {"digest": picture, "entry": "media/" + picture.removeprefix("sha256:")},
        "source": MACHINE_PATH,
    }

    parent["content_digest"] = _digest(parent_payload)
    shots[0]["content_digest"] = _digest(shot_payload)
    internals[0]["content_digest"] = _digest(internal)
    return {
        "project_id": project_id, "timeline_id": SOURCE_TIMELINE, "expected_head": None,
        "parent_revision_id": "parent-1", "parent_composition": parent_payload,
        "shot_revisions": shots, "internal_timeline_revisions": internals,
    }


def _transcript_document_id(project, media_id, source_id):
    """The Runtime's own transcript identity rule, reused rather than restated."""
    from runtime_protocol.util import canonical_json

    return "transcript:" + hashlib.sha256(canonical_json(
        ["media.transcript/v1", project, media_id, source_id]).encode("utf-8")).hexdigest()


def _export_client(service, project_id, picture, audio, text_media):
    """A client whose ``open_bundle`` reads the Runtime's live saved head."""
    from astrid.core.timeline.authoring_bundle import open_authoring_bundle

    class Transport:
        def get_project_object_location(self, project, object_id):
            return service.object_location(project, object_id)

        def list_timelines(self, project, *, cursor=None, limit=50):
            result = service.list_timelines(project, cursor=cursor, limit=limit)
            return result["items"], result["next_cursor"]

        def list_documents(self, project, *, cursor=None, limit=50, kind=None):
            result = service.list_documents(project, cursor=cursor, limit=limit, kind=kind)
            return result["items"], result["next_cursor"]

        def list_project_objects(self, project, *, cursor=None, limit=100):
            result = service.list_project_objects(project, cursor=cursor, limit=limit)
            return result["items"], result["next_cursor"]

        class _Generated:
            @staticmethod
            def _request(method, path, *, expected, response_reader):
                for object_id, body in ((picture, PICTURE_BYTES), (audio, AUDIO_BYTES),
                                        (text_media, TEXT_BYTES)):
                    if str(object_id).removeprefix("sha256:") in path:
                        response_reader(io.BytesIO(body))
                        return
                raise AssertionError(f"unexpected object stream {path}")

        _generated = _Generated()

    def open_bundle(project, ref):
        commits, _ = service._timeline_commits()
        revision = commits.head(project_id, SOURCE_TIMELINE)["revision_id"]
        return SimpleNamespace(ok=True, data={
            "bundle": open_authoring_bundle(
                service.get_project_parent_composition_revision(project_id, SOURCE_TIMELINE, revision),
                shot_revisions=[service.get_project_shot_revision(project_id, "shot-shared", "shot-rev-1")],
                internal_timeline_revisions=[
                    service.get_project_timeline_revision(project_id, SOURCE_TIMELINE, "internal-1")],
            ),
            "project_id": project_id, "timeline_id": SOURCE_TIMELINE,
        })

    return SimpleNamespace(
        projects=SimpleNamespace(show=lambda _ref: SimpleNamespace(ok=True, data={"project_id": project_id})),
        _remote=SimpleNamespace(_transport=Transport()),
        timelines=SimpleNamespace(open_bundle=open_bundle),
    )


def _read(path, *, plan=None, service=None, project_id=None, objects=None):
    """Everything the import path reads out of an archive, plus its provenance."""
    with zipfile.ZipFile(path) as archive:
        names = sorted(archive.namelist())
        bodies = {entry: archive.read(entry) for entry in names}
    manifest = json.loads(bodies["manifest.json"])
    return SimpleNamespace(
        path=Path(path), names=names, bodies=bodies, manifest=manifest,
        timeline=json.loads(bodies["timeline.json"]),
        transcripts=[{"kind": "media.transcript", "content": json.loads(bodies[entry])}
                     for entry in manifest["transcripts"]],
        plan=plan, service=service, project_id=project_id, objects=objects or {},
    )


def _source_archive(tmp_path, name="export.astrid"):
    """A real saved head, exported through the real writer and read back as import reads it."""
    from astrid.sdk.timeline_export import export_plan, export_timeline
    from tests.helpers.trusted_seed import seed_trusted_parent

    service, project_id = _runtime(tmp_path, "source-realm", slug=SOURCE_PROJECT, timeline=True)
    picture = service.ingest(project_id, PICTURE_BYTES, media_type="image/png",
                             idempotency_key="picture")["data"]["object_id"]
    audio = service.ingest(project_id, AUDIO_BYTES, media_type="audio/wav",
                           idempotency_key="audio")["data"]["object_id"]
    text_media = service.ingest(project_id, TEXT_BYTES, media_type="text/plain",
                                idempotency_key="text")["data"]["object_id"]
    transcript_doc = _transcript_document_id(project_id, audio, "voice")
    service.create_document(project_id, {
        "document_id": transcript_doc, "kind": "media.transcript",
        "content": {"schema": "media.transcript/v1", "media_id": audio, "source_id": "voice",
                    "segments": [{"id": "s1", "start": 0, "end": 1, "text": "hello"}]},
    }, idempotency_key="transcript")
    seed_trusted_parent(service,
                        _source_publication(project_id, picture, audio, text_media, transcript_doc),
                        idempotency_key="publish")

    client = _export_client(service, project_id, picture, audio, text_media)
    path = tmp_path / name
    plan = export_plan(client, project_id, SOURCE_TIMELINE)
    export_timeline(client, project_id, SOURCE_TIMELINE, path)
    return _read(path, plan=plan, service=service, project_id=project_id,
                 objects={"picture": picture, "audio": audio, "text": text_media,
                          "transcript": transcript_doc})


def _candidate(archive, target=TARGET_PROJECT, *, timeline_id=None, name=None):
    """The detached candidate: ``prepare_import`` writes nothing anywhere."""
    return prepare_import(archive.timeline, archive.manifest, archive.transcripts, target,
                          name=name, timeline_id=timeline_id)


# --- the staged product boundary --------------------------------------------


class _Staged:
    """Records the exact import request; writes nothing.

    Its rules are ``runtime_protocol/service.py`` ``import_timeline``'s: the
    accepted body keys, a request hash over ``{project_id, prepared, source}``,
    "the same key returns the same committed resource", and "a changed request
    under a used key is a conflict". ``interrupt_after`` drops the reply after
    that many uploads, which is how an interrupted initialization is staged.
    """

    def __init__(self, project_id, *, objects=(), interrupt_after=None):
        self.project_id = project_id
        self.objects = list(objects)
        self.interrupt_after = interrupt_after
        self.uploads: list[dict[str, Any]] = []
        self.commits: list[tuple[str, Mapping[str, Any], str]] = []
        self.acceptances = 0
        self.flight: tuple[str, str, Mapping[str, Any]] | None = None

    def request_hash(self, body):
        identity = {"project_id": self.project_id,
                    "prepared": {key: value for key, value in body.items() if key != "source"}}
        if "source" in body:
            identity["source"] = body["source"]
        return hashlib.sha256(_canonical(identity)).hexdigest()

    class _Media:
        def __init__(self, outer):
            self.outer = outer

        def import_stream(self, **kwargs):
            raw = bytearray()
            while True:
                chunk = kwargs["stream"].read(64)
                if not chunk:
                    break
                raw.extend(chunk)
            self.outer.uploads.append({**kwargs, "stream": None, "bytes": bytes(raw)})
            if (self.outer.interrupt_after is not None
                    and len(self.outer.uploads) > self.outer.interrupt_after):
                raise ConnectionError("the import reply was lost")
            return SimpleNamespace(ok=True, data={"object_id": kwargs["expected_digest"]})

    class _Timelines:
        def __init__(self, outer):
            self.outer = outer

        def import_timeline(self, project_id, body, *, idempotency_key):
            request_hash = self.outer.request_hash(body)
            if self.outer.flight is None:
                self.outer.flight = (idempotency_key, request_hash, body)
            else:
                key, prior_hash, _prior_body = self.outer.flight
                if key == idempotency_key and prior_hash != request_hash:
                    raise AssertionError("idempotency key was already used with different input")
            self.outer.acceptances += 1
            self.outer.commits.append((project_id, body, idempotency_key))
            return SimpleNamespace(ok=True, data={"timeline_id": body["timeline_id"], "name": body["name"]},
                                   receipt=None)

    def client(self):
        transport = SimpleNamespace(
            list_project_objects=lambda project, *, cursor=None, limit=100: (list(self.objects), None))
        return SimpleNamespace(
            projects=SimpleNamespace(show=lambda ref: SimpleNamespace(ok=True, data={"project_id": self.project_id})),
            timelines=self._Timelines(self), media=self._Media(self), _transport=transport)


def _clean_copy(tmp_path, name="target-realm"):
    """The clean copy: a real Runtime project that owns no timeline, document or object."""
    return _runtime(tmp_path, name, slug=TARGET_PROJECT)


def _empty(service, project_id):
    return (service.list_timelines(project_id), service.list_documents(project_id),
            service.list_project_objects(project_id))


# --- remap tables and the normalized comparison ------------------------------


def _remap_tables(timeline, target_id):
    """The ID remap table ``prepare_import`` promises, from the shipped helper."""
    shot_ids = list(dict.fromkeys(str(row["shot_id"]) for row in timeline["placements"]))
    occurrence_ids = [str(row["occurrence_id"]) for row in timeline["placements"]]
    return id_map(shot_ids, target_id), id_map(occurrence_ids, f"occ-{target_id}")


def _remap_back(value, mapping):
    if isinstance(value, Mapping):
        return {key: _remap_back(child, mapping) for key, child in value.items()}
    if isinstance(value, list):
        return [_remap_back(child, mapping) for child in value]
    if isinstance(value, str) and value in mapping:
        return mapping[value]
    return value


def _authored(payload):
    """A payload's authored meaning: identities the target realm re-derives are separate."""
    value = copy.deepcopy(payload)
    value.pop("internal_timeline_revision_id", None)
    for binding in value.get("text_bindings") or []:
        if isinstance(binding, dict):
            binding.pop("binding_id", None)
            binding.pop("head", None)
    for item in value.get("items") or []:
        if isinstance(item, dict):
            item.pop("item_id", None)
            metadata = item.get("metadata")
            if isinstance(metadata, dict):
                metadata.pop("source_item_id", None)
    return value


def _derived_identities(payload):
    """Every identity the compiled candidate is expected to mint fresh."""
    found = set()
    if isinstance(payload.get("internal_timeline_revision_id"), str):
        found.add(payload["internal_timeline_revision_id"])
    for row in payload.get("items") or []:
        if isinstance(row, dict) and isinstance(row.get("item_id"), str):
            found.add(row["item_id"])
    for row in payload.get("text_bindings") or []:
        if isinstance(row, dict) and isinstance(row.get("binding_id"), str):
            found.add(row["binding_id"])
    return found


def _normalized_candidate(archive, prepared):
    """The candidate's authored meaning with every remapped id back to its source id."""
    shot_map, occurrence_map = _remap_tables(archive.timeline, prepared["timeline_id"])
    back = {value: key for key, value in {**shot_map, **occurrence_map}.items()}
    back[prepared["timeline_id"]] = SOURCE_TIMELINE
    publication = prepared["publication"]
    internal = {row["revision_id"]: row["payload"] for row in publication["internal_timeline_revisions"]}
    return {
        "project_id": publication["project_id"],
        "timeline_id": publication["timeline_id"],
        "parent": _remap_back(publication["parent_composition"], back),
        "shots": [
            {"shot_id": back[row["shot_id"]], "payload": row["payload"],
             "internal": internal[row["internal_timeline_revision_id"]]}
            for row in sorted(publication["shot_revisions"], key=lambda item: item["shot_id"])
        ],
        "dependencies": _remap_back(publication["dependency_manifest"], back),
        "shot_map": shot_map,
        "occurrence_map": occurrence_map,
    }


def _normalized_source(archive):
    """The same authored meaning, read from the exported revision."""
    timeline = archive.timeline
    shots = []
    for row in sorted(timeline["placements"], key=lambda item: str(item["shot_id"])):
        shot_id = str(row["shot_id"])
        shots.append({"shot_id": shot_id, "payload": timeline["shots"][shot_id]["payload"],
                      "internal": timeline["shots"][shot_id]["internal_timeline"]})
    return {
        "project_id": timeline["project_id"],
        "timeline_id": timeline["timeline_id"],
        # The archive stores the placement list once, at timeline level; the
        # candidate's parent composition carries it inline under ``occurrences``.
        "parent": {**timeline["parent"], "occurrences": timeline["placements"]},
        "shots": shots,
        "dependencies": {
            "media": [{"media_id": "sha256:" + row["sha256"]} for row in archive.manifest["media"]],
            "shots": [{"shot_id": str(row["shot_id"])} for row in timeline["placements"]],
            "internal_timelines": [{"timeline_id": SOURCE_TIMELINE}] * len(timeline["placements"]),
        },
    }


def _statuses(internal):
    """The shipped status decision: a track's ``role``, ``output`` by default."""
    return {str(track["id"]): str(track.get("role", "output")) for track in internal["tracks"]}


def _occurrences(parent):
    """An occurrence row as authored: its shot revision is the target's own identity."""
    return sorted(({key: value for key, value in row.items() if key != "shot_revision_id"}
                   for row in parent["occurrences"]), key=lambda row: row["occurrence_id"])


def _compare_report(candidate, source):
    """The five classes the card names, compared exactly, one entry each."""
    parent, source_parent = candidate["parent"], source["parent"]
    return {
        "user_edits": (
            {"clips": parent["clips"], "direct": parent["config"]["clips"],
             "opaque_config": parent["config"].get("opaque_parent_config"),
             "occurrences": _occurrences(parent)},
            {"clips": source_parent["clips"], "direct": source_parent["config"]["clips"],
             "opaque_config": source_parent["config"].get("opaque_parent_config"),
             "occurrences": _occurrences(source_parent)},
        ),
        "extension_payloads": (parent["extension_fields"], source_parent["extension_fields"]),
        "statuses": ([_statuses(shot["internal"]) for shot in candidate["shots"]],
                     [_statuses(shot["internal"]) for shot in source["shots"]]),
        "shot_payloads": ([_authored(shot["payload"]) for shot in candidate["shots"]],
                          [_authored(shot["payload"]) for shot in source["shots"]]),
        "compiled_inputs": (
            {"media": sorted(row["media_id"] for row in candidate["dependencies"]["media"]),
             "shots": sorted(row["shot_id"] for row in candidate["dependencies"]["shots"]),
             "internals": sorted(row["timeline_id"] for row in candidate["dependencies"]["internal_timelines"])},
            {"media": sorted(row["media_id"] for row in source["dependencies"]["media"]),
             "shots": sorted(row["shot_id"] for row in source["dependencies"]["shots"]),
             "internals": sorted(row["timeline_id"] for row in source["dependencies"]["internal_timelines"])},
        ),
    }


def _report_differences(report):
    return sorted(field for field, (left, right) in report.items() if left != right)


def _written(plan):
    """``timeline_export._written``: everything the writer stores but the timestamp."""
    manifest = {key: value for key, value in plan["manifest"].items() if key != "exported_at"}
    return _canonical([manifest, plan["timeline"], plan["transcripts"], plan["media"]])


# --- 1. detached import, the ID remap table, and the archive path -----------


@pytest.mark.integration
def test_detached_import_maps_ids_without_collisions_and_reports_the_archive_path(tmp_path):
    """A clean copy gets fresh identities, an import report and no product write."""
    archive = _source_archive(tmp_path)
    service, target_service, target = archive.service, None, None
    try:
        target_service, target = _clean_copy(tmp_path)

        # The archive path's pack and dependency decisions, before any upload.
        differences = import_differences(archive.timeline, archive.manifest)
        assert differences == {"missing_effects": [FALSE_EFFECT_ROW], "different_effects": []}
        assert set(archive.manifest) == MANIFEST_KEYS

        prepared = _candidate(archive, target)
        # The detached candidate is exactly the body the product import accepts.
        assert set(prepared) == IMPORT_BODY_KEYS
        assert prepared["differences"] == differences
        assert prepared["timeline_id"] != SOURCE_TIMELINE

        # The ID remap table: fresh, injective, and disjoint from every source id.
        shot_map, occurrence_map = _remap_tables(archive.timeline, prepared["timeline_id"])
        assert set(shot_map) == {str(row["shot_id"]) for row in archive.timeline["placements"]}
        assert len(set(shot_map.values())) == len(shot_map)
        assert len(set(occurrence_map.values())) == len(occurrence_map)
        assert not set(shot_map.values()) & set(shot_map)
        assert not set(occurrence_map.values()) & set(occurrence_map)
        assert prepared["timeline_id"] not in set(shot_map) | set(occurrence_map)
        assert (sorted(row["shot_id"] for row in prepared["publication"]["shot_revisions"])
                == sorted(shot_map.values()))
        assert [row["occurrence_id"] for row in prepared["publication"]["parent_composition"]["occurrences"]] \
            == [occurrence_map[str(row["occurrence_id"])] for row in archive.timeline["placements"]]

        # Transcripts and text bindings are re-keyed to the target project.
        (document,) = prepared["transcripts"]
        assert document["document_id"] == _document_id(target, archive.objects["audio"], "voice")
        assert document["document_id"] != _transcript_document_id(archive.project_id, archive.objects["audio"],
                                                                 "voice")
        bindings = prepared["publication"]["shot_revisions"][0]["payload"]["text_bindings"]
        assert [row["media_id"] for row in bindings] == [archive.objects["text"]]
        assert bindings[0]["binding_id"] != "binding-voice"

        # The staged product archive path: the required uploads, then one commit.
        staged = _Staged(target)
        receipt = import_timeline(staged.client(), archive.path, target)
        assert sorted(row["expected_digest"] for row in staged.uploads) == \
            sorted("sha256:" + row["sha256"] for row in archive.manifest["media"])
        assert sorted(row["bytes"] for row in staged.uploads) == \
            sorted({PICTURE_BYTES, AUDIO_BYTES, TEXT_BYTES})
        assert receipt["media"] == {"count": len(archive.manifest["media"]),
                                    "bytes": sum(row["size"] for row in archive.manifest["media"]),
                                    "uploaded": len(staged.uploads),
                                    "uploaded_bytes": sum(len(row["bytes"]) for row in staged.uploads)}
        assert receipt["missing_effects"] == differences["missing_effects"]
        (project_id, body, _key), = staged.commits
        assert project_id == target
        assert body["source"] == {"via": "cli"}
        # ``import_timeline`` mints the timeline identity itself when none is
        # given, so the committed body is the candidate prepared again for that
        # identity — not some other document.
        accepted = {name: value for name, value in body.items() if name != "source"}
        assert accepted == _candidate(archive, target, timeline_id=body["timeline_id"])

        # The clean copy was never created: the target Runtime still owns nothing.
        assert _empty(target_service, target) == ({"items": [], "next_cursor": None},
                                                  {"items": [], "next_cursor": None},
                                                  {"items": [], "next_cursor": None})
    finally:
        service.close()
        if target_service is not None:
            target_service.close()


# --- 2. the normalized comparison report ------------------------------------


@pytest.mark.integration
def test_normalized_comparison_reports_edits_extensions_transcripts_statuses_and_inputs(tmp_path):
    """Every named class compares equal under the remap, and a change is caught."""
    archive = _source_archive(tmp_path)
    service = archive.service
    try:
        prepared = _candidate(archive, timeline_id=REOPENED)
        candidate = _normalized_candidate(archive, prepared)
        source = _normalized_source(archive)

        report = _compare_report(candidate, source)
        assert _report_differences(report) == [], _report_differences(report)

        # Each class is non-vacuous: it carries the authored content the card names.
        edits, _ = report["user_edits"]
        assert edits["clips"] == [{"id": "direct", "track": "picture", "asset": "direct", "at": 3, "hold": 1}]
        assert edits["opaque_config"] == {"keep": True}
        assert [row["placement"]["start_ms"] for row in edits["occurrences"]] == [0, 1000]
        assert [row["provenance"]["placement"] for row in edits["occurrences"]] == ["first", "second"]
        extensions, _ = report["extension_payloads"]
        assert extensions == {NS: OPAQUE}
        statuses, source_statuses = report["statuses"]
        assert source_statuses == statuses == [{"picture": "output", "voice": "output", "guides": "source"}] * 2
        inputs, source_inputs = report["compiled_inputs"]
        assert inputs["shots"] == source_inputs["shots"] == \
            sorted(str(row["shot_id"]) for row in archive.timeline["placements"])
        assert inputs["media"] == source_inputs["media"] == \
            sorted("sha256:" + row["sha256"] for row in archive.manifest["media"])
        assert inputs["internals"] == source_inputs["internals"] == [SOURCE_TIMELINE] * 2

        # The status is a decision, not a carried string: the shipped render rule
        # keeps the stored reference track and drops it from the render payload.
        stored = copy.deepcopy(candidate["shots"][0]["internal"])
        render = copy.deepcopy(stored)
        _exclude_source_tracks(render)
        assert _statuses(stored)["guides"] == "source"
        assert "guides" not in {track["id"] for track in render["tracks"]}
        assert "guide-1" not in {clip["id"] for clip in render["clips"]}
        assert {"picture-1", "voice-1"} <= {clip["id"] for clip in render["clips"]}

        # Identities the target realm re-derives are fresh, and covered by the
        # remap table rather than folded into the meaning comparison.
        fresh = set().union(*(_derived_identities(shot["payload"]) for shot in prepared["publication"]["shot_revisions"]))
        written = set().union(*(_derived_identities(shot["payload"]) for shot in source["shots"]))
        assert fresh and not fresh & written

        # The comparison is exact, not vacuously true: one changed authored value
        # is reported, and only the class that holds it.
        altered = copy.deepcopy(candidate)
        altered["parent"]["clips"][0]["at"] = 4
        assert _report_differences(_compare_report(altered, source)) == ["user_edits"]
        demoted = copy.deepcopy(candidate)
        guide = next(track for track in demoted["shots"][0]["internal"]["tracks"] if track["id"] == "guides")
        guide["role"] = "output"
        assert _report_differences(_compare_report(demoted, source)) == ["statuses"]

        # The same inputs prepare the same candidate, twice.
        assert _canonical(_candidate(archive, timeline_id=REOPENED)) == _canonical(prepared)
    finally:
        service.close()


# --- 3. the three refusal classes -------------------------------------------


@pytest.mark.integration
def test_import_refuses_duplicate_identities_incomplete_manifests_and_unsupported_semantics(tmp_path):
    """Duplicate identity, incomplete manifest and an unsupported requirement each refuse."""
    archive = _source_archive(tmp_path)
    service = archive.service
    try:
        manifest = copy.deepcopy(archive.manifest)

        # Duplicate identities: the same declared element, media digest,
        # transcript entry and ZIP entry, each twice.
        repeated = copy.deepcopy(manifest)
        repeated["elements"].append(dict(repeated["elements"][0]))
        with pytest.raises(Exception, match="repeats element 'note-only-clip'"):
            check_import_manifest(repeated)

        doubled_media = copy.deepcopy(manifest)
        doubled_media["media"].append(dict(doubled_media["media"][0]))
        with pytest.raises(ValueError, match="repeats media digest"):
            import_timeline(SimpleNamespace(), _rewrite(tmp_path, archive, manifest=doubled_media),
                            TARGET_PROJECT)

        doubled_transcripts = copy.deepcopy(manifest)
        doubled_transcripts["transcripts"] = doubled_transcripts["transcripts"] * 2
        with pytest.raises(ValueError, match="repeats transcript entry"):
            import_timeline(SimpleNamespace(), _rewrite(tmp_path, archive, manifest=doubled_transcripts),
                            TARGET_PROJECT)

        with pytest.raises(ValueError, match="duplicate entry names"):
            import_timeline(SimpleNamespace(), _duplicated_entry(tmp_path, archive), TARGET_PROJECT)

        with pytest.raises(Exception, match="repeats transcript document"):
            prepare_import(archive.timeline, manifest, archive.transcripts * 2, TARGET_PROJECT)

        # Incomplete manifests: a missing member, a declared object with no
        # bytes, and an entry set that does not match what the manifest declares.
        for missing in ("manifest.json", "timeline.json"):
            with pytest.raises(ValueError, match=r"(must contain|is missing) (manifest|timeline)\.json"):
                import_timeline(SimpleNamespace(), _rewrite(tmp_path, archive, drop=(missing,)), TARGET_PROJECT)

        dropped = archive.manifest["media"][0]["sha256"]
        with pytest.raises(ValueError, match=f"is missing media/{dropped}"):
            import_timeline(SimpleNamespace(), _rewrite(tmp_path, archive, drop=(f"media/{dropped}",)),
                            TARGET_PROJECT)

        with pytest.raises(ValueError, match="entries do not match its manifest"):
            import_timeline(SimpleNamespace(), _rewrite(tmp_path, archive, add={"stray.bin": b"x"}),
                            TARGET_PROJECT)

        # Unsupported required semantics: an unknown format, a project pack, a
        # pin this installation cannot provide, an unreadable transcript shape.
        unknown = copy.deepcopy(manifest)
        unknown["format"] = "astrid.timeline/2"
        with pytest.raises(ValueError, match="made with a newer Astrid"):
            check_import_manifest(unknown)

        custom = copy.deepcopy(manifest)
        custom["elements"] = [{"packId": "project_pack", "kind": "effect", "id": "custom",
                               "revision": "", "pinned": False}]
        with pytest.raises(Exception, match="custom effects can't travel yet"):
            check_import_manifest(custom)

        pinned = copy.deepcopy(manifest)
        pinned["elements"] = [{"packId": "arc2.pack", "kind": "effect", "id": FALSE_EFFECT,
                               "revision": "1", "pinned": True}]
        with pytest.raises(Exception, match="cannot provide"):
            check_import_manifest(pinned)

        broken = copy.deepcopy(archive.timeline)
        broken["parent"]["config"]["bundle"]["transcriptReferences"]["schema"] = \
            "media.transcript.references/v2"
        with pytest.raises(Exception, match="unsupported transcriptReferences schema"):
            prepare_import(broken, manifest, archive.transcripts, TARGET_PROJECT)
    finally:
        service.close()


def _rewrite(tmp_path, archive, *, manifest=None, drop=(), add=None):
    """A rewritten archive that keeps the writer's stored-entry discipline."""
    bodies = dict(archive.bodies)
    for name in drop:
        bodies.pop(name, None)
    bodies.update(add or {})
    if manifest is not None:
        bodies["manifest.json"] = _canonical(manifest)
    stamp = hashlib.sha256(_canonical({name: hashlib.sha256(body).hexdigest()
                                       for name, body in bodies.items()})).hexdigest()[:12]
    out = tmp_path / f"rewritten-{stamp}.astrid"
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as target:
        for name, body in bodies.items():
            target.writestr(name, body)
    return out


def _duplicated_entry(tmp_path, archive):
    out = tmp_path / "duplicated-entry.astrid"
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as target:
        for name, body in archive.bodies.items():
            target.writestr(name, body)
        target.writestr("timeline.json", archive.bodies["timeline.json"])
    return out


# --- 4. a second export has the same authored meaning -----------------------


@pytest.mark.integration
def test_a_second_export_carries_the_same_authored_meaning(tmp_path):
    """Two exports of one saved head agree on meaning, never on container bytes."""
    from astrid.sdk.timeline_export import export_plan, export_timeline

    first = _source_archive(tmp_path, "first.astrid")
    service, project_id = first.service, first.project_id
    try:
        client = _export_client(service, project_id, first.objects["picture"],
                                first.objects["audio"], first.objects["text"])
        second_path = tmp_path / "second.astrid"
        plan = export_plan(client, project_id, SOURCE_TIMELINE)
        export_timeline(client, project_id, SOURCE_TIMELINE, second_path)
        second = _read(second_path)

        # The writer's own projection of what it stores, minus the export timestamp.
        assert _written(first.plan) == _written(plan)
        assert _written(first.plan) == _canonical([
            {key: value for key, value in first.plan["manifest"].items() if key != "exported_at"},
            first.plan["timeline"], first.plan["transcripts"], first.plan["media"]])
        assert first.plan["manifest"]["exported_at"] and plan["manifest"]["exported_at"]
        assert {key: value for key, value in first.manifest.items() if key != "exported_at"} \
            == {key: value for key, value in second.manifest.items() if key != "exported_at"}
        assert set(first.names) == set(second.names)
        for name in first.names:
            if name == "manifest.json":
                continue
            assert first.bodies[name] == second.bodies[name], name
        assert hashlib.sha256(first.bodies["timeline.json"]).hexdigest() \
            == hashlib.sha256(second.bodies["timeline.json"]).hexdigest()

        # The same authored meaning reaches the detached import from either export.
        assert _canonical(_candidate(first, timeline_id=REOPENED)) \
            == _canonical(_candidate(second, timeline_id=REOPENED))
        assert _normalized_candidate(first, _candidate(first, timeline_id=REOPENED)) \
            == _normalized_candidate(second, _candidate(second, timeline_id=REOPENED))

        # Meaning, not bytes: rebuilding the container changes the archive's own
        # bytes and nothing the import reads.
        rebuilt = _rebuild(tmp_path, first, "rebuilt.astrid")
        assert rebuilt.read_bytes() != first.path.read_bytes()
        reread = _read(rebuilt)
        assert reread.bodies == first.bodies
        assert _normalized_candidate(reread, _candidate(reread, timeline_id=REOPENED)) \
            == _normalized_candidate(first, _candidate(first, timeline_id=REOPENED))
    finally:
        service.close()


def _rebuild(tmp_path, archive, name):
    """The same entries, written into a fresh container in a different order."""
    out = tmp_path / name
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) as target:
        for entry in reversed(archive.names):
            target.writestr(entry, archive.bodies[entry])
    return out


# --- 5. opaque pointers and the ARC-2 false effect name ---------------------


@pytest.mark.integration
def test_opaque_source_and_media_pointers_and_arc2_false_effect_names_round_trip(tmp_path):
    """Opaque pointers survive verbatim; a false effect name is declared, never required."""
    archive = _source_archive(tmp_path)
    service = archive.service
    try:
        # The opaque namespace crosses the transfer verbatim, reference lookalike
        # included: those pointers are prose, so they are not remapped. The
        # archive stores the payload twice (the reviewed head and its base), and
        # both views keep it exactly.
        assert archive.timeline["parent"]["extension_fields"] == {NS: OPAQUE}
        assert archive.timeline["base_parent_payload"]["extension_fields"] == {NS: OPAQUE}
        assert all(OPAQUE_TWIN.encode() not in archive.bodies[entry]
                   for entry in archive.manifest["transcripts"])
        prepared = _candidate(archive, timeline_id=REOPENED)
        parent = prepared["publication"]["parent_composition"]
        assert parent["extension_fields"] == {NS: OPAQUE}
        assert parent["config"]["bundle"]["transcriptReferences"]["associations"] == [
            {"assetId": "direct", "documentId": prepared["transcripts"][0]["document_id"]}]
        assert OPAQUE_TWIN not in _canonical(parent["config"]["bundle"]).decode()
        assert {"/shots/1", "/assets/2", "/shots/0"} <= set(
            _canonical(parent["extension_fields"]).decode().replace('"', " ").split())

        # The false effect name travels as a declared dependency of the copy: it
        # is named and reported, and never substituted or treated as required.
        assert archive.manifest["elements"] == [FALSE_EFFECT_ROW]
        note = next(clip for clip in prepared["publication"]["internal_timeline_revisions"][0]["payload"]["clips"]
                    if clip["id"] == "note-1")
        assert note["clipType"] == FALSE_EFFECT
        assert prepared["differences"]["missing_effects"] == archive.manifest["elements"]
        assert prepared["differences"]["different_effects"] == []

        # The declared managed copy keeps its digest and entry; its opaque locator
        # is the one part export removes, and the removal is visible.
        assert parent["registry"]["assets"]["asset-arc2-a"] == {
            "media_id": archive.objects["picture"],
            "managedCopy": {"digest": archive.objects["picture"],
                            "entry": "media/" + archive.objects["picture"].removeprefix("sha256:")}}
        assert MACHINE_PATH not in archive.bodies["timeline.json"].decode()
        assert MACHINE_PATH not in _canonical(prepared["publication"]).decode()
    finally:
        service.close()


# --- 6. interrupted initialization and a lost import reply ------------------


@pytest.mark.integration
def test_interrupted_initialization_and_a_lost_import_reply_recover_the_same_request_and_key(tmp_path):
    """The same request under the same key recovers; a changed request is new intent."""
    from astrid.sdk.timeline._commit_wording import present_failure
    from astrid.sdk.timeline_duplicate import _CopyOutcomeUnknown

    archive = _source_archive(tmp_path)
    service = archive.service
    target_service = None
    try:
        target_service, target = _clean_copy(tmp_path)
        prepared = _candidate(archive, target)

        # An initialization interrupted after its first upload leaves nothing
        # behind: no commit reached the boundary, and the clean copy is empty.
        interrupted = _Staged(target, interrupt_after=0)
        with pytest.raises(ConnectionError):
            import_timeline(interrupted.client(), archive.path, target)
        assert interrupted.commits == []
        assert len(interrupted.uploads) == 1
        assert _empty(target_service, target) == ({"items": [], "next_cursor": None},
                                                  {"items": [], "next_cursor": None},
                                                  {"items": [], "next_cursor": None})

        # The retry carries the same request: the body the boundary accepts is
        # the detached candidate, and its per-object keys are derived from the
        # operation key, so the same object keeps its identity and a different
        # one does not.
        staged = _Staged(target)
        import_timeline(staged.client(), archive.path, target)
        (project_id, body, key), = staged.commits
        assert project_id == target
        accepted = {name: value for name, value in body.items() if name != "source"}
        assert accepted == _candidate(archive, target, timeline_id=body["timeline_id"])
        digests = sorted(row["sha256"] for row in archive.manifest["media"])
        assert len({_derived_key(key, "media", digest) for digest in digests}) == len(digests)
        assert _derived_key(key, "media", digests[0]) == _derived_key(key, "media", digests[0])
        assert accepted["publication"]["expected_head"] is None
        assert accepted["publication"]["project_id"] == target
        assert accepted["publication"]["timeline_id"] == body["timeline_id"]

        # A lost reply is recovered by re-sending the saved request under its own
        # key: the boundary accepts it again and returns the same committed
        # resource, while a changed request under a used key is refused rather
        # than re-run as new intent.
        replay = _Staged(target)
        boundary = replay.client().timelines
        first = boundary.import_timeline(target, body, idempotency_key=key)
        second = boundary.import_timeline(target, body, idempotency_key=key)
        assert first.data == second.data == {"timeline_id": body["timeline_id"], "name": body["name"]}
        assert [row[2] for row in replay.commits] == [key, key]
        assert replay.commits[0][1] is replay.commits[1][1]
        assert replay.request_hash(replay.commits[0][1]) == replay.request_hash(body)
        changed = copy.deepcopy(body)
        changed["name"] = changed["name"] + " (second copy)"
        with pytest.raises(AssertionError, match="already used with different input"):
            boundary.import_timeline(target, changed, idempotency_key=key)

        # Re-running the archive path is new intent, not a retry: it mints a
        # fresh key and identity per call, so a replacement can never be confused
        # with the outstanding request — recovering the lost reply means
        # re-sending the saved request, which is what the assertions above do.
        replacement = _Staged(target)
        import_timeline(replacement.client(), archive.path, target)
        (replacement_project, replacement_body, replacement_key), = replacement.commits
        assert replacement_project == target
        assert replacement_key != key
        assert replacement_body["timeline_id"] != body["timeline_id"]

        # Nothing was invented on the clean copy: the Runtime's read-only receipt
        # ledger holds no committed outcome for the staged key, and the target
        # still owns no timeline, document or object.
        assert service.committed_receipt("timeline.import", target, key, project_id=target) is None
        assert _empty(target_service, target) == ({"items": [], "next_cursor": None},
                                                  {"items": [], "next_cursor": None},
                                                  {"items": [], "next_cursor": None})

        # The shipped wording for a lost reply: the outcome is unknown, the exact
        # request is saved and confirmed rather than re-run, and the copy path
        # says the same thing in its own words.
        presentation = present_failure({"code": "service_unavailable", "message": "no reply",
                                        "details": {"status": "unavailable"}}, unknown=True)
        assert presentation["outcome"] == "unknown"
        assert "request is saved" in presentation["detail"]
        unknown = _CopyOutcomeUnknown("main", ConnectionError("no reply"))
        assert unknown.outcome == "unknown"
        assert unknown.presentation["outcome"] == "unknown"
        assert "timeline.duplicate" in unknown.fix
        assert "not re-run blindly" in unknown.fix
    finally:
        service.close()
        if target_service is not None:
            target_service.close()
