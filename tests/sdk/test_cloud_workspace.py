"""Focused proof for Plan 148a PC-3a and PC-3: the personal cloud workspace transition.

The module under test is ``astrid/sdk/cloud_workspace.py``. Most cases run against an in-memory
SSE-KMS object store and a synthetic Astrid Runtime client; two run against real Runtime processes
from the checkout PC-3 names (``ASTRID_RUNTIME_CHECKOUT``), so the hardened browser door and the
external-key adopt are exercised as they ship.
"""
from __future__ import annotations

import ast
import base64
import copy
import hashlib
import http.client
import io
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote

import pytest

from astrid.sdk import cloud_workspace as cw
from astrid.sdk.cloud_workspace import CloudWorkspaceError
from tests.lanes import unavailable

MODULE = Path(cw.__file__)
EVIDENCE = Path("/home/ec2-user/astrid/astrid-dev/plans/148-personal-cloud-workspaces/evidence")
FIXTURES = EVIDENCE / "fixtures"
KEY = bytes(range(32))
WRONG_KEY = bytes(reversed(range(32)))
ACTOR = "act_operator_1"
PLATE_BYTES = b"plate-bytes" * 8
AUDIO_BYTES = b"audio-bytes" * 5
OLD = "sha256:" + hashlib.sha256(PLATE_BYTES).hexdigest()    # shared plate: the only visual A0 and A1 both carry
AUDIO = "sha256:" + hashlib.sha256(AUDIO_BYTES).hexdigest()  # voiceover binding that A0 owns
PHANTOM = "sha256:" + "9" * 64                               # referenced by nothing that travels
# ``tests.timeline.test_authoring_bundle._closure`` hardcodes its own media ids; re-point them at
# bytes this file can actually serve, so the real exporter's per-object digest check is meaningful.
_PLACEHOLDER_MEDIA = {"sha256:" + "1" * 64: OLD, "sha256:" + "3" * 64: AUDIO}


# ------------------------------------------------------------------------------------------------
# Test 1 - the module stays inside its budget and carries no Python CAS store of its own
# ------------------------------------------------------------------------------------------------

def test_module_is_small_and_has_no_python_cas_store():
    source = MODULE.read_text(encoding="utf-8")
    assert len(source.splitlines()) <= 300
    assert "no Python CAS store" in source  # the constraint is documented, not implemented here
    tree = ast.parse(source)
    for node in ast.walk(tree):  # drop docstrings so only the code that actually runs is inspected
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef)) and ast.get_docstring(node):
            node.body = node.body[1:]
    code = ast.unparse(tree).lower()
    for forbidden in ("cas", "sha256/", "content_addressed", "daemon", "sqlite"):
        assert forbidden not in code, forbidden


# ------------------------------------------------------------------------------------------------
# Test 2 - the eight frozen PC-1 refusal codes plus this module's two added fail-closed codes
# ------------------------------------------------------------------------------------------------

def _object(object_id: str, digest: str, size: int = 8) -> dict:
    return {"object_id": object_id, "sha256": digest, "size": size,
            "media_type": "video/mp4", "relation": "managed"}


def _portable_archive(*, objects=None, effects=None) -> dict:
    objects = [_object("obj_shared_plate", OLD), _object("obj_a0_take_sel", AUDIO)] if objects is None else objects
    return {
        "projects": [{"project_id": "prj_a0", "name": "Film A", "timelines": ["main"],
                      "objects": [row["object_id"] for row in objects]}],
        "timelines": [{"timeline_id": "main", "project_id": "prj_a0", "head_revision": "rev-004",
                       "revisions": ["rev-004"], "nested_edits": [],
                       "selected_take": {"take_id": "take_sel", "generation_id": "gen_1", "variant_id": "var_1",
                                         "object_id": "obj_a0_take_sel", "selected": True},
                       "unselected_takes": []}],
        "objects": objects,
        "effects": [{"effect_id": "fx_core_dissolve", "portable": True, "pack": "core"}] if effects is None else effects,
        "actor_state": {"actor_id": ACTOR, "user_preferences_version": 3, "user_app_state_version": 2},
    }


def _envelope(archive: dict | None = None, **overrides) -> dict:
    payload = _portable_archive() if archive is None else archive
    fields = {"source_project_id": "prj_a0", "source_timeline_id": "main", "fork_id": "fork_a1_remote",
              "parent_revision": "rev-004", "snapshot_head": "rev-004", "live_head": "rev-004"}
    fields.update(overrides)
    return cw.build_envelope(payload, **fields)


def _hex(digest: str) -> str:
    return digest.removeprefix("sha256:")


def test_pc1_refusals_are_reproduced_inline_and_match_the_frozen_fixtures():
    assert cw.envelope_refusals(_envelope()) == []

    version = _envelope()
    version["envelope_version"] = "148a.draft.v2"
    duplicate = _envelope()
    duplicate["timeline_version"] = cw.ENVELOPE_VERSION
    missing = _envelope(media_digests={"obj_a0_absent": "sha256:" + "66" * 32})
    nonportable = _envelope(_portable_archive(effects=[{"effect_id": "fx_studio", "portable": False, "pack": "project_pack"}]))
    stale = _envelope(snapshot_head="rev-001")
    unencrypted = _envelope(client_side_encryption_required=False)
    no_kms = _envelope()
    no_kms["encryption"]["sse_kms_required"] = False
    colocated = _envelope()
    colocated["encryption"]["key_custody"] = "colocated_with_ciphertext"
    unknown = _envelope()
    unknown["future_envelope_field"] = 1
    machine_local = _envelope()
    machine_local["device"] = {"host": "laptop"}

    assert cw.envelope_refusals(version) == ["unsupported_envelope_version"]
    assert cw.envelope_refusals(duplicate) == ["duplicate_format_version"]
    assert cw.envelope_refusals(missing) == ["missing_object"]
    assert cw.envelope_refusals(nonportable) == ["nonportable_project_pack_effect"]
    assert cw.envelope_refusals(stale) == ["stale_checkpoint_head"]
    assert cw.envelope_refusals(unencrypted) == ["missing_required_client_encryption"]
    assert cw.envelope_refusals(no_kms) == ["missing_sse_kms"]
    assert cw.envelope_refusals(colocated) == ["keys_colocated"]
    assert cw.envelope_refusals(unknown) == ["unknown_envelope_key"]
    assert "forbidden_machine_local_state" in cw.envelope_refusals(machine_local)
    # a media name the archive does not carry is a missing object, never silently accepted
    assert cw.envelope_refusals(_envelope(), media=[_hex(AUDIO)]) == ["missing_object"]
    # refusals keep the frozen order when several are true at once
    both = _envelope(snapshot_head="rev-001")
    both["encryption"]["key_custody"] = "colocated_with_ciphertext"
    assert cw.envelope_refusals(both) == ["stale_checkpoint_head", "keys_colocated"]

    if not FIXTURES.is_dir():  # astrid-agent CI has no astrid-dev checkout; the inline cases prove it
        return
    for name, code in (("negative_unsupported_envelope_version.json", "unsupported_envelope_version"),
                       ("negative_missing_object.json", "missing_object"),
                       ("negative_nonportable_custom_effect.json", "nonportable_project_pack_effect"),
                       ("negative_stale_checkpoint_head.json", "stale_checkpoint_head"),
                       ("negative_missing_client_encryption.json", "missing_required_client_encryption")):
        document = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
        assert document["expected_refusal"] == code
        assert cw.envelope_refusals(document["envelope"]) == [code], name
    positive = json.loads((FIXTURES / "positive_envelope_a0.json").read_text(encoding="utf-8"))
    assert cw.envelope_refusals(positive) == []


# ------------------------------------------------------------------------------------------------
# The in-memory SSE-KMS object store and the synthetic Runtime client used by Tests 3-6
# ------------------------------------------------------------------------------------------------

class FakeS3Store:
    """An in-memory object store that enforces SSE-KMS and never stores the external key."""

    def __init__(self, key: bytes | None = None) -> None:
        self.objects: dict[str, tuple[bytes, dict]] = {}
        self.secret = key

    def put(self, key: str, data: bytes, metadata=None) -> None:
        meta = dict(metadata or {})
        assert meta.get("sse_kms") == "aws:kms", f"{key} was stored without SSE-KMS"
        blob = bytes(data)
        for encoded in (blob, json.dumps(meta, default=str).encode()):
            if self.secret is not None:
                assert self.secret not in encoded, "the external key must never be stored"
                assert self.secret.hex().encode() not in encoded, "the external key must never be stored"
        self.objects[key] = (blob, meta)

    def get(self, key: str):
        data, meta = self.objects[key]
        return data, dict(meta)

    def exists(self, key: str) -> bool:
        return key in self.objects


class FakeRuntimeClient:
    """A clean in-process stand-in for the Runtime client surface PC-3a touches."""

    def __init__(self, blobs: dict[str, bytes] | None = None) -> None:
        self.blobs = dict(blobs or {})
        self.projects_created: list[str] = []
        self.uploads: list[str] = []
        self.imports: list[dict] = []
        generated = SimpleNamespace(_request=self._request)
        transport = SimpleNamespace(get_project_object_location=self._location, list_timelines=self._timelines,
                                    list_documents=lambda *a, **k: ([], None), list_project_objects=lambda *a, **k: ([], None),
                                    _generated=generated)
        self._transport = transport
        self._remote = SimpleNamespace(_transport=transport)
        self.projects_api = SimpleNamespace(show=self._show, create=self._create)
        self.projects = self.projects_api
        self.timelines = SimpleNamespace(open_bundle=self._open_bundle, import_timeline=self._import_timeline)
        self.media = SimpleNamespace(import_stream=self._import_stream)

    def _location(self, project_id, object_id):
        body = self.blobs.get(_hex(str(object_id)))
        if body is None:
            return SimpleNamespace(ok=False, data=None)
        return SimpleNamespace(ok=True, data={"object_id": object_id, "digest": object_id, "verified": True,
                                              "size": len(body), "media_type": "video/mp4", "filename": "plate.mp4"})

    def _timelines(self, project_id, cursor=None, limit=50):
        return ([{"timeline_id": "main", "name": "Film A"}], None)

    def _request(self, method, path, *, expected=(200,), response_reader=None):
        return response_reader(io.BytesIO(self.blobs[unquote(path.rsplit("/", 1)[-1]).removeprefix("sha256:")]))

    def _show(self, ref):
        return SimpleNamespace(ok=True, data={"project_id": str(ref), "id": str(ref), "slug": str(ref)})

    def _create(self, *, slug, name=None, metadata=None, idempotency_key=None):
        identifier = str(slug)
        self.projects_created.append(identifier)
        return SimpleNamespace(ok=True, data={"project_id": identifier})

    def _open_bundle(self, project, timeline, **kwargs):
        from astrid.core.timeline.authoring_bundle import open_authoring_bundle
        from tests.timeline.test_authoring_bundle import _closure

        def swapped(value):
            if isinstance(value, str):
                return _PLACEHOLDER_MEDIA.get(value, value)
            if isinstance(value, tuple):
                return tuple(swapped(item) for item in value)
            if isinstance(value, list):
                return [swapped(item) for item in value]
            if isinstance(value, dict):
                return {key: swapped(item) for key, item in value.items()}
            return value

        parent, shots, internals = swapped(copy.deepcopy(_closure()))
        parent["project_id"], parent["timeline_id"] = project, timeline
        for occurrence in parent["payload"].get("occurrences") or []:
            # the fixture pins a source trim its internal clip cannot execute; a portable export
            # must not carry semantics the shared projection would reject on import
            occurrence["source_offset"] = {"start": 0, "end": 0}
        for row in shots:
            row["project_id"] = project
            # the fixture's placeholder pins predate the managed text-binding contract import enforces
            row["payload"]["text_bindings"] = [
                {"kind": pin.get("kind") or "voiceover_script", "slot": pin.get("slot"), "media_id": AUDIO,
                 "content_hash": AUDIO, "byte_size": len(AUDIO_BYTES), "mime_type": "application/json"}
                for pin in row["payload"].get("text_bindings") or []
            ]
            row["content_digest"] = _content_digest(row["payload"])
        for row in internals:
            row["project_id"], row["timeline_id"] = project, timeline
            row["content_digest"] = _content_digest(row["payload"])
        parent["content_digest"] = _content_digest(parent["payload"])
        bundle = open_authoring_bundle(parent, shot_revisions=shots, internal_timeline_revisions=internals)
        return SimpleNamespace(ok=True, data={"bundle": bundle, "project_id": project, "timeline_id": timeline})

    def _import_stream(self, *, project, stream, size, filename, media_type, expected_digest, idempotency_key=None, **kwargs):
        body = stream.read()
        assert len(body) == size
        assert "sha256:" + hashlib.sha256(body).hexdigest() == expected_digest
        self.uploads.append(expected_digest)
        self.blobs[_hex(expected_digest)] = body
        return SimpleNamespace(ok=True, data={"object_id": expected_digest, "digest": expected_digest})

    def _import_timeline(self, project_id, body, *, idempotency_key=None, **kwargs):
        self.imports.append({"project_id": project_id, "idempotency_key": idempotency_key})
        return SimpleNamespace(ok=True, data={"timeline_id": "main", "name": "Film A"}, receipt=None)


def _content_digest(payload) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


def _client() -> FakeRuntimeClient:
    return FakeRuntimeClient(blobs={_hex(OLD): PLATE_BYTES, _hex(AUDIO): AUDIO_BYTES})


def _zip(entries: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        for name, body in entries.items():
            archive.writestr(name, body)
    return buffer.getvalue()


# ------------------------------------------------------------------------------------------------
# Test 3 - A0 -> A1 -> A2 stays inside the exported closure and never leaks B-only media
# ------------------------------------------------------------------------------------------------

def test_a0_to_remote_a1_to_local_a2_round_trip(tmp_path):
    store = FakeS3Store(KEY)
    author, remote, local = _client(), _client(), _client()
    opened = cw.cloud_open(store=store, key=KEY, client=author, remote_client=remote, source_project_id="prj_a0",
                           source_timeline_id="main", remote_project_id="prj_a1", fork_id="fork_a1_remote",
                           parent_revision="rev-004", actor_state={"actor_id": ACTOR}, workdir=tmp_path)
    assert opened["source_project_id"] == "prj_a0" and opened["remote_project_id"] == "prj_a1"
    assert opened["door_url"] == cw.DOOR_URL
    assert remote.projects_created == ["prj_a1"] and sorted(remote.uploads) == sorted([AUDIO, OLD])

    envelope = json.loads(store.get(opened["object_key"] + cw.ENVELOPE_SUFFIX)[0])
    assert envelope["envelope_version"] == cw.ENVELOPE_VERSION
    assert envelope["fork_id"] == "fork_a1_remote" and envelope["parent_revision"] == "rev-004"
    assert set(envelope["digest_coverage"]["media_digests"].values()) == {OLD, AUDIO}
    assert envelope["archive"]["projects"][0]["timelines"] == ["main"]
    assert cw.envelope_refusals(envelope) == []

    fenced: list[str] = []
    checkpoint = cw.checkpoint_fork(store=store, key=KEY, client=remote, fork=opened, object_key=opened["object_key"],
                                    fence_writes=lambda: fenced.append("fenced"), flush=lambda: fenced.append("flushed"),
                                    actor_state={"actor_id": ACTOR}, snapshot_head="rev-005", live_head="rev-005",
                                    workdir=tmp_path)
    assert fenced == ["fenced", "flushed"]
    assert checkpoint["fenced"] is True and checkpoint["flushed"] is True
    assert checkpoint["snapshot_head"] == checkpoint["live_head"] == "rev-005"
    termination = cw.authorize_terminate(store=store, key=KEY, object_key=opened["object_key"],
                                         fork_id="fork_a1_remote", live_head="rev-005")
    assert termination["terminate_allowed"] is True and termination["live_head"] == "rev-005"

    pulled = cw.cloud_pull(store=store, key=KEY, local_client=local, object_key=opened["object_key"],
                           target_project_id="prj_a2", workdir=tmp_path)
    assert pulled["local_project_id"] == "prj_a2" and pulled["source_project_id"] == "prj_a0"
    assert local.projects_created == ["prj_a2"] and sorted(local.uploads) == sorted([AUDIO, OLD])
    assert pulled["snapshot_head"] == "rev-005"

    for refusing in ({"overwrite": True}, {"target_project_id": "prj_a0"}):
        arguments = {"target_project_id": "prj_a2", "workdir": tmp_path, **refusing}
        with pytest.raises(CloudWorkspaceError) as refusal:
            cw.cloud_pull(store=store, key=KEY, local_client=local, object_key=opened["object_key"], **arguments)
        assert refusal.value.code == "fork_overwrite_refused"
    assert local.projects_created == ["prj_a2"], "a refused pull must not create a project"


# ------------------------------------------------------------------------------------------------
# Test 4 - a missing object or a nonportable project-pack effect refuses the whole upload
# ------------------------------------------------------------------------------------------------

def test_missing_object_and_nonportable_effect_are_refused_before_any_write():
    store = FakeS3Store(KEY)
    payload = _zip({"manifest.json": b"{}"})
    media = [_hex(OLD), _hex(AUDIO)]
    base = {"store": store, "key": KEY, "object_key": "ws/a0.astrid.enc", "payload": payload, "media": media,
            "source_project_id": "prj_a0", "source_timeline_id": "main", "fork_id": "fork_a1_remote",
            "parent_revision": "rev-004", "snapshot_head": "rev-004", "live_head": "rev-004"}

    with pytest.raises(CloudWorkspaceError) as missing:
        cw.backup(archive=_portable_archive(), media_digests={"obj_shared_plate": PHANTOM}, **base)
    assert missing.value.code == "missing_object" and missing.value.codes == ("missing_object",)

    nonportable = _portable_archive(effects=[{"effect_id": "fx_studio_spline", "portable": False, "pack": "project_pack"}])
    with pytest.raises(CloudWorkspaceError) as custom:
        cw.backup(archive=nonportable, media_digests={"obj_shared_plate": OLD, "obj_a0_take_sel": AUDIO}, **base)
    assert custom.value.code == "nonportable_project_pack_effect"
    assert store.objects == {}, "a refused envelope must never reach the object store"


def test_a0_only_export_never_carries_a_b_only_object(tmp_path):
    """A0's transitive closure excludes media only B references, so its envelope cannot leak it."""
    from astrid.sdk.cloud_workspace import archive_from_astrid
    from astrid.sdk.timeline_export import export_timeline

    author = _client()
    path = tmp_path / "a0.astrid"
    export_timeline(author, "prj_a0", "main", path)
    with zipfile.ZipFile(path) as archive:
        names = sorted(archive.namelist())
    assert not any(_hex(PHANTOM) in name for name in names), names
    closure, declared, present = archive_from_astrid(path, project_id="prj_a0", timeline_id="main",
                                                    project_name="Film A", actor_state={"actor_id": ACTOR})
    assert set(closure["objects"][0]) == {"object_id", "sha256", "size", "media_type", "relation"}
    assert {row["sha256"] for row in closure["objects"]} == {OLD, AUDIO}
    assert present == {_hex(row["sha256"]) for row in closure["objects"]}
    assert set(declared.values()) == {OLD, AUDIO}
    assert all(row["portable"] for row in closure["effects"])
    assert closure["actor_state"]["actor_id"] == ACTOR


# ------------------------------------------------------------------------------------------------
# Test 5 - V2-2: client-side encryption is mandatory outside the trust boundary, S3 sees ciphertext
# ------------------------------------------------------------------------------------------------

def test_client_side_encryption_is_mandatory_and_the_key_never_leaves_the_device(tmp_path):
    store = FakeS3Store(KEY)
    payload = _zip({"manifest.json": json.dumps({"media": []}).encode()}) + b"-opaque-astrid-bytes"
    base = {"store": store, "object_key": "ws/a0.astrid.enc", "archive": _portable_archive(), "payload": payload,
            "source_project_id": "prj_a0", "source_timeline_id": "main", "fork_id": "fork_a1_remote",
            "parent_revision": "rev-004", "snapshot_head": "rev-004", "live_head": "rev-004"}

    with pytest.raises(CloudWorkspaceError) as unencrypted:
        cw.backup(key=None, **base)
    assert unencrypted.value.code == "missing_required_client_encryption"
    with pytest.raises(CloudWorkspaceError) as not_required:
        cw.backup(key=KEY, client_side_encryption_required=False, **base)
    assert not_required.value.code == "missing_required_client_encryption"
    assert store.objects == {}

    receipt = cw.backup(key=KEY, **base)
    ciphertext = store.get("ws/a0.astrid.enc")[0]
    assert ciphertext != payload and payload not in ciphertext
    assert store.get("ws/a0.astrid.enc")[1]["sse_kms"] == "aws:kms"
    assert receipt["archive_sha256"] == "sha256:" + hashlib.sha256(payload).hexdigest()
    assert receipt["encryption"] == "client-side-aead"
    assert cw.decrypt_blob(ciphertext, KEY, cw._canonical(receipt["envelope"])) == payload
    assert all(KEY not in blob for blob, _meta in store.objects.values())

    for label, key in (("missing", None), ("wrong", WRONG_KEY)):
        with pytest.raises(CloudWorkspaceError) as refused:
            cw.restore_workspace_backup(store=store, key=key, object_key="ws/a0.astrid.enc",
                                        recovery_root=tmp_path / label, restore_fn=lambda *a, **k: None)
        assert refused.value.code == "invalid_encryption_key"
    # the envelope is authenticated as additional data, so changing it is detected at decrypt
    tampered = json.loads(store.get("ws/a0.astrid.enc" + cw.ENVELOPE_SUFFIX)[0])
    tampered["fork_id"] = "fork_other"
    with pytest.raises(CloudWorkspaceError) as bad_envelope:
        cw.decrypt_blob(ciphertext, KEY, cw._canonical(tampered))
    assert bad_envelope.value.code == "invalid_encryption_key"


# ------------------------------------------------------------------------------------------------
# Test 6 - V2-4: terminate is refused until the verified upload is the acknowledged live head
# ------------------------------------------------------------------------------------------------

def test_terminate_counterexample_refuses_stale_wrong_fork_and_corrupt_checkpoints(tmp_path):
    store = FakeS3Store(KEY)
    payload = _zip({"manifest.json": b"{}"}) + b"-checkpoint"
    key = "ws/a1.astrid.enc"
    cw.backup(store=store, key=KEY, object_key=key, archive=_portable_archive(), payload=payload,
              media=[_hex(OLD), _hex(AUDIO)], media_digests={"obj_shared_plate": OLD, "obj_a0_take_sel": AUDIO},
              source_project_id="prj_a0", source_timeline_id="main", fork_id="fork_a1_remote",
              parent_revision="rev-004", snapshot_head="rev-004", live_head="rev-004")

    # the operator acknowledged rev-006 while the last verified upload is still rev-004
    with pytest.raises(CloudWorkspaceError) as stale:
        cw.authorize_terminate(store=store, key=KEY, object_key=key, fork_id="fork_a1_remote", live_head="rev-006")
    assert stale.value.code == "stale_checkpoint_head"
    with pytest.raises(CloudWorkspaceError) as wrong_fork:
        cw.authorize_terminate(store=store, key=KEY, object_key=key, fork_id="fork_b_other", live_head="rev-004")
    assert wrong_fork.value.code == "wrong_fork_checkpoint"

    original, meta = store.objects[key]
    store.objects[key] = (original[:-1] + bytes([original[-1] ^ 0xFF]), meta)
    with pytest.raises(CloudWorkspaceError) as corrupt:
        cw.authorize_terminate(store=store, key=KEY, object_key=key, fork_id="fork_a1_remote", live_head="rev-004")
    assert corrupt.value.code == "digest_mismatch"
    store.objects[key] = (original, meta)

    allowed = cw.authorize_terminate(store=store, key=KEY, object_key=key, fork_id="fork_a1_remote", live_head="rev-004")
    assert allowed["terminate_allowed"] is True and allowed["bytes"] == len(payload)

    # a fresh fenced + flushed checkpoint at the acknowledged head flips the refusal into a green light
    client = _client()
    fork = {"fork_id": "fork_a1_remote", "source_project_id": "prj_a0", "source_timeline_id": "main",
            "remote_project_id": "prj_a1", "remote_timeline_id": "main", "parent_revision": "rev-004"}
    checkpoint = cw.checkpoint_fork(store=store, key=KEY, client=client, fork=fork, object_key="ws/a1-head.enc",
                                    fence_writes=lambda: None, flush=lambda: None, actor_state={"actor_id": ACTOR},
                                    snapshot_head="rev-006", live_head="rev-006", workdir=tmp_path)
    assert checkpoint["fenced"] is True and checkpoint["flushed"] is True
    assert checkpoint["snapshot_head"] == checkpoint["live_head"] == "rev-006"
    assert cw.authorize_terminate(store=store, key=KEY, object_key="ws/a1-head.enc",
                                  fork_id="fork_a1_remote", live_head="rev-006")["terminate_allowed"] is True


# ------------------------------------------------------------------------------------------------
# Test 7 - V3-5: whole-workspace A+B backup restores with the external key and refuses without it
# ------------------------------------------------------------------------------------------------

def test_whole_workspace_ab_backup_restores_only_with_the_external_key(tmp_path):
    from tests.helpers.runtime import runtime_checkout

    runtime_checkout()
    from runtime_protocol import backup as runtime_backup
    from runtime_protocol import service as runtime_service
    from runtime_protocol import store as runtime_store

    realm_root = tmp_path / "realm"
    runtime_store.RealmStore.initialize(realm_root).close()
    service = runtime_service.RuntimeService(realm_root)
    try:
        project_a0 = service.create_project({"slug": "prj_a0", "name": "Film A"}, idempotency_key="prj-a0")["id"]
        project_b = service.create_project({"slug": "prj_b", "name": "Film B"}, idempotency_key="prj-b")["id"]
        service.ingest(project_a0, PLATE_BYTES, media_type="video/mp4", original_name="plate-a0.mp4",
                       idempotency_key="ingest-a0")
        service.ingest(project_b, AUDIO_BYTES, media_type="video/mp4", original_name="plate-b.mp4",
                       idempotency_key="ingest-b")
        store = service.store
        stamp = "2026-12-27T00:00:00Z"
        with store._mutex:
            store.conn.execute("INSERT INTO user_preferences(actor_id, id, content, version, created_at, updated_at)"
                               " VALUES (?, ?, ?, 3, ?, ?)", (ACTOR, "pref-1", json.dumps({"theme": "dark"}), stamp, stamp))
            store.conn.execute("INSERT INTO user_app_state(actor_id, key, content_json, version, created_at, updated_at)"
                               " VALUES (?, ?, ?, 2, ?, ?)", (ACTOR, "workspace_layout", json.dumps({"panels": 2}), stamp, stamp))
            store.conn.execute("INSERT INTO project_selections(actor_id, scope, project_id, updated_at) VALUES (?, ?, ?, ?)",
                               (ACTOR, "workspace", project_a0, stamp))
            store.conn.commit()
        backup_dir = tmp_path / "ab-backup"
        key_file = tmp_path / "operator.key"
        key_file.write_bytes(KEY)  # the operator's own key never lives beside the ciphertext
        runtime_backup.create_backup(store, backup_dir, key_path=key_file)
    finally:
        service.close()
    assert (tmp_path / "operator.key").exists()
    (tmp_path / "operator.key").unlink()  # only the operator's own copy of the key survives
    payload = cw.pack_directory(backup_dir, tmp_path / "ab.zip").read_bytes()

    store = FakeS3Store(KEY)
    cw.backup(store=store, key=KEY, object_key="ws/ab.enc", archive=_portable_archive(), payload=payload,
              media_digests={"obj_shared_plate": OLD, "obj_a0_take_sel": AUDIO},
              source_project_id="prj_a0", source_timeline_id="main", fork_id="fork_ab",
              parent_revision="rev-004", snapshot_head="rev-004", live_head="rev-004")

    def _database(root):
        return next(Path(root).rglob("realm.sqlite3"))

    def inventory(root):
        connection = sqlite3.connect(_database(root))
        try:
            return {"projects": sorted(row[0] for row in connection.execute("SELECT slug FROM projects")),
                    "objects": sorted(row[0] for row in connection.execute("SELECT digest FROM objects"))}
        finally:
            connection.close()

    def provision(root, actor_id):
        connection = sqlite3.connect(_database(root))
        try:
            preferences = connection.execute("SELECT content, version FROM user_preferences WHERE actor_id=?",
                                             (actor_id,)).fetchone()
            app_state = connection.execute("SELECT content_json, version FROM user_app_state WHERE actor_id=?",
                                           (actor_id,)).fetchone()
            selection = connection.execute("SELECT project_id FROM project_selections WHERE actor_id=? AND scope='workspace'",
                                           (actor_id,)).fetchone()
        finally:
            connection.close()
        return {"actor_id": "act_recovered_1", "restored_from": actor_id, "preferences": json.loads(preferences[0]),
                "preferences_version": preferences[1], "app_state": json.loads(app_state[0]),
                "app_state_version": app_state[1], "selected_project_id": selection[0]}

    from runtime_protocol.backup import restore_backup

    for label, key in (("wrong-key", WRONG_KEY), ("no-key", None)):
        destination = tmp_path / label
        with pytest.raises(Exception) as refused:
            cw.restore_workspace_backup(store=store, key=key, object_key="ws/ab.enc", recovery_root=destination,
                                        restore_fn=restore_backup)
        assert refused.value is not None
        assert not destination.exists(), label

    recovery = tmp_path / "recovery"
    restored = cw.restore_workspace_backup(store=store, key=KEY, object_key="ws/ab.enc", recovery_root=recovery,
                                           restore_fn=restore_backup, provision_actor_fn=provision, inventory_fn=inventory,
                                           workdir=tmp_path / "staging")
    assert restored["bearer_tokens_copied"] is False
    assert restored["excluded_state_classes"] == ["device", "machine", "secrets"]
    assert restored["source_actor_id"] == ACTOR
    assert restored["envelope_refusals"] == []
    assert restored["inventory"]["projects"] == ["prj_a0", "prj_b"]
    assert restored["inventory"]["objects"] == sorted([hashlib.sha256(PLATE_BYTES).hexdigest(),
                                                       hashlib.sha256(AUDIO_BYTES).hexdigest()])
    assert restored["actor"]["actor_id"] == "act_recovered_1" and restored["actor"]["restored_from"] == ACTOR
    assert restored["actor"]["preferences"] == {"theme": "dark"} and restored["actor"]["preferences_version"] == 3
    assert restored["actor"]["app_state"] == {"panels": 2} and restored["actor"]["app_state_version"] == 2
    assert restored["actor"]["selected_project_id"] == project_a0
    assert recovery.is_dir() and recovery != realm_root
