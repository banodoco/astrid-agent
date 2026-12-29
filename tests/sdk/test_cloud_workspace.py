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
# Test 6b - the host-service door is validated before any export/upload, and terminate is gated
# ------------------------------------------------------------------------------------------------

def test_validate_door_url_accepts_only_the_enumerated_loopback_ports():
    for port in range(17340, 17350):
        assert cw.validate_door_url(f"http://127.0.0.1:{port}", port) == f"http://127.0.0.1:{port}"
    for url, port in (("http://127.0.0.1:17339", 17339), ("http://127.0.0.1:17350", 17350),
                      ("http://127.0.0.1:17341", True), ("http://127.0.0.1:17341", 17342),
                      ("http://0.0.0.0:17341", 17341), ("https://127.0.0.1:17341", 17341)):
        with pytest.raises(CloudWorkspaceError) as refusal:
            cw.validate_door_url(url, port)
        assert refusal.value.code == "invalid_door_url", (url, port)


def test_cloud_open_validates_the_host_service_door_before_it_exports_or_uploads(tmp_path):
    store = FakeS3Store(KEY)
    host = LocalHostService(url="http://127.0.0.1:17350")
    author, remote = _client(), _client()
    with pytest.raises(CloudWorkspaceError) as refusal:
        cw.cloud_open(store=store, key=KEY, client=author, remote_client=remote, source_project_id="prj_a0",
                      source_timeline_id="main", remote_project_id="prj_a1", fork_id="fork_a1_remote",
                      parent_revision="rev-004", actor_state={"actor_id": ACTOR}, workdir=tmp_path,
                      host_service=host, door_port=17341)
    assert refusal.value.code == "invalid_door_url"
    assert host.tunnels == [17341], "the door port must be asked for before the export"
    assert store.objects == {} and remote.projects_created == [], "a refused door must not export or upload"


def test_terminate_fork_settles_paid_jobs_and_requires_the_live_head_before_stopping_the_host(tmp_path):
    store = FakeS3Store(KEY)
    payload = _zip({"manifest.json": b"{}"})
    key = "ws/a1.astrid.enc"
    cw.backup(store=store, key=KEY, object_key=key, archive=_portable_archive(), payload=payload,
              media=[_hex(OLD), _hex(AUDIO)], media_digests={"obj_shared_plate": OLD, "obj_a0_take_sel": AUDIO},
              source_project_id="prj_a0", source_timeline_id="main", fork_id="fork_a1_remote",
              parent_revision="rev-004", snapshot_head="rev-004", live_head="rev-004")
    host = LocalHostService()
    with pytest.raises(CloudWorkspaceError) as unsettled:
        cw.terminate_fork(store=store, key=KEY, object_key=key, fork_id="fork_a1_remote", live_head="rev-004",
                          host_service=host, host_id="aws-fork-1", pending_paid_jobs=("job-paid-1",))
    assert unsettled.value.code == "unsettled_paid_job"
    with pytest.raises(CloudWorkspaceError) as stale:
        cw.terminate_fork(store=store, key=KEY, object_key=key, fork_id="fork_a1_remote", live_head="rev-006",
                          host_service=host, host_id="aws-fork-1")
    assert stale.value.code == "stale_checkpoint_head"
    assert host.terminations == [], "neither refusal may reach the host service"
    terminated = cw.terminate_fork(store=store, key=KEY, object_key=key, fork_id="fork_a1_remote", live_head="rev-004",
                                   host_service=host, host_id="aws-fork-1")
    assert host.terminations == [("aws-fork-1", terminated["authorization"])]
    assert terminated["snapshot_head"] == terminated["authorization"]["snapshot_head"] == "rev-004"
    assert terminated["terminated"]["state"] == "terminated"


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


# --------------------------------------------------------------------------------------------
# PC-3: real Runtime processes. These two cases need the checkout PC-3 names (the one carrying
# the hardened browser door and the external-key adopt); everywhere else they report a lane skip.
# --------------------------------------------------------------------------------------------

AGENT_CHECKOUT = Path(cw.__file__).resolve().parents[2]
RUNNER_DIR = Path(tempfile.mkdtemp(prefix="pc3-runner-"))
LOCAL_DOOR_PORT = 17340
REMOTE_DOOR_PORT = 17341
HOSTED_ORIGIN = "https://astrid.test"
PLATE = b"plate-bytes" * 8
VOICE = b"audio-bytes" * 5
B_ONLY = b"b-only-media" * 9
B_VOICE = b"b-only-voice" * 7
R2_ONLY = b"r2-only-media" * 7


def _runtime_candidates():
    """Every checkout that could be the PC-3 Runtime, most specific first."""
    found = []
    for candidate in (os.environ.get("ASTRID_RUNTIME_CHECKOUT"), AGENT_CHECKOUT.parent / "astrid-runtime", "/tmp/work-148a/astrid-runtime"):
        if candidate and Path(candidate).is_dir() and Path(candidate).resolve() not in found:
            found.append(Path(candidate).resolve())
    return found


def _pc3_runtime():
    """The Runtime checkout carrying PC-2's door hardening and PC-3a's external-key adopt."""
    for root in _runtime_candidates():
        door = root / "runtime_protocol" / "door.py"
        adopt = root / "astrid_runtime" / "workspace_adopt.py"
        if door.is_file() and adopt.is_file() and "ALLOWED_DOOR_PORTS" in door.read_text(encoding="utf-8") and "key_path" in adopt.read_text(encoding="utf-8"):
            return root
    unavailable("no PC-3 Runtime checkout; set ASTRID_RUNTIME_CHECKOUT to one " + repr([str(path) for path in _runtime_candidates()]))


_RUNNER = r'''
"""PC-3 runtime-side harness: realm, authenticated backup, external-key adopt and a live server."""
from __future__ import annotations

import base64
import json
import os
import sqlite3
import sys
from pathlib import Path

spec = json.loads(sys.argv[1])
sys.path.insert(0, spec["runtime"])
if spec.get("agent"):
    sys.path.insert(0, spec["agent"])
os.environ["ASTRID_RUNTIME_CHECKOUT"] = spec["runtime"]

from runtime_protocol.store import RealmStore


def cas_objects(root):
    """Every CAS object under ``root`` as ``<prefix><rest>``."""
    return sorted(path.parent.name + path.name for path in (Path(root) / "cas" / "sha256").glob("*/*"))


def realm_projects(root):
    """The project slugs stored in one realm, without opening a writing connection."""
    database = Path(root) / "realm.sqlite3"
    if not database.is_file():
        return []
    connection = sqlite3.connect("file:" + str(database) + "?mode=ro", uri=True)
    try:
        return sorted(row[0] for row in connection.execute("SELECT slug FROM projects"))
    finally:
        connection.close()


mode = spec["mode"]
if mode == "realm":
    store = RealmStore.initialize(Path(spec["root"]), realm_id=spec["realm_id"])
    store.close()
    print(json.dumps({"realm_id": spec["realm_id"], "cas_objects": cas_objects(spec["root"])}), flush=True)
elif mode == "backup":
    from runtime_protocol.backup import create_backup

    store = RealmStore(spec["root"], allow_deferred_history=False)
    try:
        created = create_backup(store, spec["destination"], key_path=spec["key_path"])
        print(json.dumps({"objects": len(created["cas_manifest"]["objects"])}), flush=True)
    finally:
        store.close()
elif mode == "adopt":
    from astrid_runtime import workspace_adopt
    from astrid_runtime.bootstrap import BootstrapConfig, SourceProfile
    from astrid_runtime.paths import RuntimePaths

    workspace_adopt.bootstrap = lambda *args, **kwargs: object()
    workspace_adopt._verify_running = lambda *args, **kwargs: {"health": True}

    class Boundary:
        """The launcher-side boundary check, answered by the realm store itself."""

        def inspect(self, *, realm_root):
            return RealmStore.inspect_realm(realm_root)

    paths = RuntimePaths.current(data_root=spec["data_root"])
    config = BootstrapConfig(source_profile=SourceProfile("astrid", spec["source"], spec["source"]))
    adopt = {"source": spec["source"], "realm_id": spec["realm_id"]}
    if spec.get("key_path"):
        adopt["key_path"] = spec["key_path"]
    result = workspace_adopt.adopt_workspace(paths, Boundary(), config, **adopt)
    root = Path(paths.realms_dir) / spec["realm_id"]
    print(json.dumps({"source_kind": result.get("source_kind"), "projects": realm_projects(root), "cas_objects": cas_objects(root)}), flush=True)
else:
    from astrid.sdk.timeline.commit import create_runtime_commit_service
    from runtime_protocol.daemon import RuntimeDaemon
    from runtime_protocol.door import DoorConfig
    from tests.helpers.trusted_seed import seed_trusted_parent
    from tests.timeline.test_authoring_bundle import AUDIO, OLD, _closure, _digest, _replace_values

    realm = Path(spec["realm"])
    support = Path(spec["support"])
    support.mkdir(parents=True, exist_ok=True)
    if not (realm / "realm.sqlite3").exists():
        RealmStore.initialize(realm, realm_id=spec["realm_id"]).close()
    door = None
    if spec.get("door_port"):
        credential = Path(spec["door_credential"])
        credential.parent.mkdir(parents=True, exist_ok=True)
        door = DoorConfig(origin=spec["door_origin"], port=int(spec["door_port"]), credential_file=credential)
    daemon = RuntimeDaemon(realm, support_root=support, door=door)
    daemon.start()
    service = daemon.service
    service.register_timeline_commit_provider(create_runtime_commit_service())

    def ingest(project_id, payload, media_type, name):
        return service.ingest(project_id, payload, media_type=media_type, original_name=name, idempotency_key="ing-" + name)["data"]["object_id"]

    def object_size(digest):
        row = service.store.conn.execute(
            "SELECT size FROM objects WHERE digest = ?", (str(digest).removeprefix("sha256:"),)).fetchone()
        return int(row["size"])

    def publication(project_id, timeline_id, picture, audio, revision_id, extra=None):
        parent, shots, internals = _closure(shared=True)
        # ``_closure`` pins one global shot/internal revision identity; the realm keys those
        # rows by primary key alone, so two films (or two edits) in one realm collide unless
        # each publication mints its own ids. Every id it can carry is made unique per
        # (project_id, timeline_id, revision_id) and every digest recomputed afterwards.
        token = "%s-%s" % (project_id, revision_id)
        replacements = {OLD: picture, AUDIO: audio, "project-1": project_id, "main": timeline_id,
                        "shot-shared": "shot-" + token, "shot-rev-1": "shot-rev-" + token,
                        "internal-1": "internal-" + token,
                        "item-1": "item-1-" + token, "item-audio": "item-audio-" + token}
        parent, shots, internals = (_replace_values(value, replacements) for value in (parent, shots, internals))
        for occurrence in parent["payload"].get("occurrences") or []:
            # the fixture pins a source trim its internal clip cannot execute; a portable
            # projection must not carry a span the shared importer would reject
            occurrence["source_offset"] = {"start": 0, "end": 0}
        if extra is not None:
            # a fork edit adds a new take; the original plate and voice stay in the closure
            shots[0]["payload"]["items"] = list(shots[0]["payload"].get("items") or []) + [
                {"item_id": "item-extra-" + token, "media_id": extra, "source_frame": None,
                 "metadata": {"role": "alternate_visual"}}]
        for row in shots:
            # the placeholder text binding predates the managed text-media contract import enforces
            pins = row["payload"].get("text_bindings") or []
            if pins:
                new_pins = []
                for index, pin in enumerate(pins):
                    kind = pin.get("kind") or "voiceover_script"
                    # a slot is legal only for a prompt binding; a voiceover script carries none
                    slot = pin.get("slot") if kind == "prompt" else None
                    text = json.dumps({"slot": slot, "text": pin.get("text", "")}).encode()
                    digest = ingest(project_id, text, "text/plain", "%s-binding-%d.txt" % (token, index))
                    new_pins.append({"kind": kind, "slot": slot,
                                     "media_id": digest, "content_hash": digest,
                                     "byte_size": object_size(digest), "mime_type": "text/plain"})
                row["payload"]["text_bindings"] = new_pins
        parent["content_digest"] = _digest(parent["payload"])
        shots[0]["content_digest"] = _digest(shots[0]["payload"])
        internals[0]["content_digest"] = _digest(internals[0]["payload"])
        return {"project_id": project_id, "timeline_id": timeline_id, "expected_head": None, "parent_revision_id": revision_id,
                "parent_composition": parent["payload"], "shot_revisions": shots, "internal_timeline_revisions": internals}

    def publish(project_id, timeline_id, revision_id, picture, audio, extra=None):
        seed_trusted_parent(service, publication(project_id, timeline_id, picture, audio, revision_id, extra=extra),
                            idempotency_key="seed-%s-%s" % (timeline_id, revision_id))

    def state(project_id, timeline_id):
        commits, _ = service._timeline_commits()
        commits.bootstrap(project_id, timeline_id, authorize=lambda: None)
        head = commits.head(project_id, timeline_id)
        rows = service.store.list_project_objects(project_id)
        return {"project_id": project_id, "timeline_id": timeline_id, "revision_id": head["revision_id"],
                "objects": sorted(row["digest"] for row in rows)}

    films = {}
    for film in spec.get("films", []):
        slug, timeline = film["slug"], film.get("timeline", "main")
        project = service.create_project({"slug": slug, "name": film["name"]}, idempotency_key="prj-" + slug)["id"]
        service.create_timeline(project, timeline, idempotency_key="tl-" + slug)
        digests = []
        for index, item in enumerate(film.get("media", [])):
            digests.append(ingest(project, base64.b64decode(item["payload"]), item["media_type"], item["name"]))
        if film.get("seed") and len(digests) >= 2:
            publish(project, timeline, "parent-%s-1" % slug, digests[0], digests[-1])
        films[slug] = {"project_id": project, "timeline_id": timeline, "objects": digests}

    print(json.dumps({"endpoint": daemon.endpoint, "realm": str(realm), "realm_id": service.realm["id"], "support": str(support),
                      "credential_file": str(daemon.credential_path), "door_endpoint": daemon.door_endpoint, "films": films}), flush=True)

    for line in sys.stdin:
        command = json.loads(line)
        op = command.pop("op")
        try:
            if op == "state":
                reply = state(command["project"], command["timeline"])
            elif op == "edit":
                picture, audio = command.get("picture"), command["audio"]
                extra = None
                if command.get("ingest"):
                    extra = ingest(command["project"], base64.b64decode(command["ingest"]), command.get("media_type", "video/mp4"),
                                   command.get("name", "take.mp4"))
                publish(command["project"], command["timeline"], command["revision_id"], picture, audio, extra)
                reply = state(command["project"], command["timeline"])
                reply["picture"] = picture
            elif op == "fence":
                reply = {"fenced": True}
            elif op == "flush":
                handle = os.open(str(realm), os.O_RDONLY)
                os.fsync(handle)
                os.close(handle)
                reply = {"flushed": True}
            elif op == "stop":
                daemon.stop()
                print(json.dumps({"stopped": True}), flush=True)
                break
            else:
                raise ValueError("unknown op " + op)
        except Exception as exc:  # noqa: BLE001 - the harness reports failures to its driver
            print(json.dumps({"error": "%s: %s" % (type(exc).__name__, exc)}), flush=True)
        else:
            print(json.dumps(reply), flush=True)
'''


def _runner_script():
    script = RUNNER_DIR / "pc3_runtime_runner.py"
    if not script.exists():
        script.write_text(_RUNNER, encoding="utf-8")
    return script


def _environment(runtime):
    environment = {**os.environ, "PYTHONPATH": str(runtime), "PYTHONDONTWRITEBYTECODE": "1", "ASTRID_RUNTIME_CHECKOUT": str(runtime)}
    environment.pop("PYTEST_CURRENT_TEST", None)
    return environment


def _run(runtime, spec, *, check=True, timeout=300):
    payload = {"runtime": str(runtime), "agent": str(AGENT_CHECKOUT), **spec}
    done = subprocess.run([sys.executable, str(_runner_script()), json.dumps(payload)], capture_output=True, text=True,
                          timeout=timeout, cwd=str(runtime), env=_environment(runtime), stdin=subprocess.DEVNULL)
    if check and done.returncode != 0:
        raise AssertionError("runtime runner %s failed (%s):%s%s" % (spec.get("mode"), done.returncode, done.stdout[-1500:], done.stderr[-3000:]))
    return done


def _reply(done):
    return json.loads(done.stdout.strip().splitlines()[-1])


def _media(payload, media_type, name):
    return {"payload": base64.b64encode(payload).decode(), "media_type": media_type, "name": name}


FILM_A = {"slug": "prj_a0", "name": "Film A", "timeline": "main", "seed": True,
          "media": [_media(PLATE, "video/mp4", "plate.mp4"), _media(VOICE, "audio/wav", "vo.wav")]}
FILM_B = {"slug": "prj_b", "name": "Film B", "timeline": "b-main", "seed": True,
          "media": [_media(B_ONLY, "video/mp4", "b-only.mp4"), _media(B_VOICE, "audio/wav", "b-only.wav")]}


class _Server:
    """One live Runtime process, driven over a JSON line protocol on its stdin and stdout."""

    def __init__(self, process, ready, runtime):
        self.process = process
        self.ready = ready
        self.runtime = runtime

    @property
    def endpoint(self):
        return self.ready["endpoint"]

    @property
    def realm(self):
        return Path(self.ready["realm"])

    @property
    def credential_file(self):
        return Path(self.ready["credential_file"])

    def command(self, **payload):
        self.process.stdin.write(json.dumps(payload) + "\n")
        self.process.stdin.flush()
        line = self.process.stdout.readline()
        if not line:
            raise AssertionError("the Runtime process ended unexpectedly: " + self.process.stderr.read()[-3000:])
        reply = json.loads(line)
        if "error" in reply:
            raise AssertionError(reply["error"])
        return reply

    def kill(self):
        self.process.kill()
        self.process.wait(timeout=60)

    def stop(self):
        if self.process.poll() is None:
            try:
                self.command(op="stop")
                self.process.wait(timeout=60)
            except Exception:  # noqa: BLE001 - a dead Runtime is stopped by signal instead
                self.process.kill()
                self.process.wait(timeout=60)


def _serve(runtime, workdir, name, *, realm_id, films=(), door_port=None, door_origin=None):
    root = workdir / name
    credential = root / "astrid-door.json"
    spec = {"mode": "serve", "realm": str(root / "realm"), "support": str(root / "support"), "realm_id": realm_id,
            "films": list(films), "door_origin": door_origin, "door_credential": str(credential), "door_port": door_port}
    process = subprocess.Popen([sys.executable, str(_runner_script()), json.dumps({"runtime": str(runtime), "agent": str(AGENT_CHECKOUT), **spec})],
                               cwd=str(runtime), env=_environment(runtime), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    line = process.stdout.readline()
    if not line:
        process.kill()
        raise AssertionError("the Runtime did not start: " + process.stderr.read()[-4000:])
    server = _Server(process, json.loads(line), runtime)
    if door_port is not None:
        _provision_door(server, credential, actor="astrid-door-" + name)
    return server


def _api(server, path, method="GET", *, token=None, payload=None):
    connection = http.client.HTTPConnection("127.0.0.1", int(server.endpoint.rsplit(":", 1)[1]), timeout=60)
    try:
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"} if body is not None else {}
        headers["Authorization"] = "Bearer " + (token or server.credential_file.read_text(encoding="utf-8").strip())
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _provision_door(server, path, *, actor):
    token = secrets.token_urlsafe(24)
    status, body = _api(server, "/v1/credentials", "POST", payload={"actor_id": actor, "credential": token, "scope": "astrid"})
    assert status in (200, 201), (status, body)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1, "scope": "astrid", "actor_id": actor, "token": token}), encoding="utf-8")
    path.chmod(0o600)


def _door(port, path, *, origin, method="GET", body=None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
    try:
        connection.putrequest(method, path, skip_host=True)
        connection.putheader("Host", "127.0.0.1:%d" % port)
        if origin is not None:
            connection.putheader("Origin", origin)
        if body is not None:
            connection.putheader("Content-Type", "application/json")
        connection.endheaders(body)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _runtime_client(server, *, name, actor="owner"):
    from astrid.sdk import AstridClient

    return AstridClient.open(endpoint=server.endpoint, credential=server.credential_file, realm_id=server.ready["realm_id"],
                             actor_id=actor, client_name=name, client_version="stage1", protocol_version="workspace.v1")


def _cas_object(realm, digest):
    bare = str(digest).removeprefix("sha256:")
    path = Path(realm) / "cas" / "sha256" / bare[:2] / bare[2:]
    return path.read_bytes() if path.is_file() else None


def _digest(payload):
    return hashlib.sha256(payload).hexdigest()


def _port_open(port):
    import socket

    with socket.socket() as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


class LocalHostService:
    """The consumer side of the host-service boundary: a loopback tunnel plus a recorded terminate()."""

    def __init__(self, *, url=None):
        self.tunnels = []
        self.terminations = []
        self._url = url

    def open_tunnel(self, port):
        self.tunnels.append(port)
        return self._url if self._url is not None else "http://127.0.0.1:%d" % port

    def terminate(self, host_id, *, authorization):
        self.terminations.append((host_id, dict(authorization)))
        return {"host_id": host_id, "state": "terminated", "snapshot_head": authorization["snapshot_head"]}


def _project_state(server, project, timeline):
    return server.command(op="state", project=project, timeline=timeline)


@pytest.mark.integration
def test_pack_directory_keeps_empty_directories_so_a_zero_object_realm_backup_restores(tmp_path):
    runtime = _pc3_runtime()
    realm, backup, key_file = tmp_path / "realm", tmp_path / "backup", tmp_path / "operator.key"
    created = _reply(_run(runtime, {"mode": "realm", "root": str(realm), "realm_id": "film"}))
    assert created["cas_objects"] == []
    made = _reply(_run(runtime, {"mode": "backup", "root": str(realm), "destination": str(backup), "key_path": str(key_file)}))
    assert made["objects"] == 0 and (backup / "cas" / "sha256").is_dir() and not any((backup / "cas").rglob("*/*"))
    payload = cw.pack_directory(backup, tmp_path / "backup.zip").read_bytes()
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert "cas/sha256/" in archive.namelist(), "pack_directory dropped the empty cas/sha256 directory of a 0-object realm"

    retained = tmp_path / "retained-operator.key"
    retained.write_bytes(key_file.read_bytes())
    key_file.unlink()
    store = FakeS3Store(KEY)
    cw.backup(store=store, key=KEY, object_key="ws/zero.enc", payload=payload, archive=_portable_archive(),
              media_digests={"obj_shared_plate": OLD, "obj_a0_take_sel": AUDIO}, source_project_id="prj_a0",
              source_timeline_id="main", fork_id="fork_ab", parent_revision="rev-004", snapshot_head="rev-004", live_head="rev-004")

    def adopt(staging, recovery_root, *, key_path=None):
        spec = {"mode": "adopt", "source": str(staging), "data_root": str(recovery_root), "realm_id": "film"}
        return _run(runtime, {**spec, **({"key_path": str(key_path)} if key_path else {})}, check=False)

    def restore(staging, recovery_root, *, key=None):
        return adopt(staging, recovery_root, key_path=retained)

    # The manifest's recorded key is gone; the retained non-colocated key is the only way in.
    restored = cw.restore_workspace_backup(store=store, key=KEY, object_key="ws/zero.enc", recovery_root=tmp_path / "recovery",
                                           restore_fn=restore, workdir=tmp_path / "staging")
    assert restored["envelope_refusals"] == [] and restored["snapshot_head"] == "rev-004"
    assert (tmp_path / "recovery" / "runtime" / "realms" / "film" / "cas" / "sha256").is_dir()

    retained.write_bytes(WRONG_KEY)
    wrong = adopt(Path(restored["staging"]), tmp_path / "wrong-recovery", key_path=retained)
    assert wrong.returncode != 0 and "does not match manifest realm" in wrong.stderr
    missing = adopt(Path(restored["staging"]), tmp_path / "missing-recovery")
    assert missing.returncode != 0 and "key" in missing.stderr.lower()
    assert not (tmp_path / "missing-recovery").exists()


# ------------------------------------------------------------------------------------------------
# Test 8 - the whole PC-3 story against two live Runtimes: open, fork, V2-4 terminate gate, pull
# home and an unannounced SIGKILL cold restore that carries the original media bytes.
# ------------------------------------------------------------------------------------------------

@pytest.mark.integration
def test_live_dual_runtime_cloud_open_fork_terminate_and_sigkill_cold_restore(tmp_path):
    runtime = _pc3_runtime()
    laptop = remote = cold = None
    try:
        laptop = _serve(runtime, tmp_path, "laptop", realm_id="film", films=[FILM_A, FILM_B],
                        door_port=LOCAL_DOOR_PORT, door_origin=HOSTED_ORIGIN)
        remote = _serve(runtime, tmp_path, "remote", realm_id="film", films=[],
                        door_port=REMOTE_DOOR_PORT, door_origin=HOSTED_ORIGIN)

        # Both doors answer their own realm at once, and neither admits a foreign page.
        assert _port_open(LOCAL_DOOR_PORT) and _port_open(REMOTE_DOOR_PORT)
        for port in (LOCAL_DOOR_PORT, REMOTE_DOOR_PORT):
            assert _door(port, "/api/runtime/v1/health", origin=HOSTED_ORIGIN)[0] == 200
            assert _door(port, "/api/runtime/v1/health", origin="https://evil.test")[0] == 403

        film_a, film_b = laptop.ready["films"]["prj_a0"], laptop.ready["films"]["prj_b"]
        a0, a0_timeline = film_a["project_id"], film_a["timeline_id"]
        b_project, b_timeline = film_b["project_id"], film_b["timeline_id"]
        plate, voice = film_a["objects"][0], film_a["objects"][-1]
        local = _runtime_client(laptop, name="laptop")
        remote_client = _runtime_client(remote, name="remote")
        a0_head = _project_state(laptop, a0, a0_timeline)["revision_id"]

        # `cloud open` exports A0 only, and pre-creates A1 on the still-clean remote realm.
        store = FakeS3Store(KEY)
        host = LocalHostService()
        opened = cw.cloud_open(store=store, key=KEY, client=local, remote_client=remote_client, source_project_id=a0,
                               source_timeline_id=a0_timeline, remote_project_id="prj_a1", fork_id="fork_a1_remote",
                               parent_revision=a0_head, actor_state={"actor_id": ACTOR}, workdir=tmp_path,
                               host_service=host, door_port=REMOTE_DOOR_PORT)
        assert opened["door_url"] == "http://127.0.0.1:17341" == cw.DOOR_PREFIX + str(REMOTE_DOOR_PORT)
        assert host.tunnels == [REMOTE_DOOR_PORT], "the door must be opened on the remote Runtime's port"
        a1, a1_timeline = opened["remote_project_id"], opened["remote_timeline_id"]
        imported = _project_state(remote, a1, a1_timeline)
        assert imported["revision_id"], "A1 must carry an imported head"
        assert {_digest(PLATE), _digest(VOICE)} <= set(imported["objects"]), "A1 must carry A0's media"
        assert not {_digest(B_ONLY), _digest(B_VOICE)} & set(imported["objects"]), "A1 must not carry B's media"
        for payload in (PLATE, VOICE):
            assert _cas_object(remote.realm, _digest(payload)) == payload
        for payload in (B_ONLY, B_VOICE):
            assert _cas_object(remote.realm, _digest(payload)) is None, "B-only media must never reach the fork"

        # Film B keeps advancing on the laptop while the fork is open on the remote.
        b_local = laptop.command(op="edit", project=b_project, timeline=b_timeline, revision_id="b-local-1",
                                 picture=film_b["objects"][0], audio=film_b["objects"][-1])
        assert b_local["revision_id"] == "b-local-1"

        # R1 then R2 on the fork; R2 ingests a brand-new take beside the original plate and voice.
        r1_head = remote.command(op="edit", project=a1, timeline=a1_timeline, revision_id="r1",
                                 picture=plate, audio=voice)["revision_id"]
        r2_head = remote.command(op="edit", project=a1, timeline=a1_timeline, revision_id="r2", picture=plate,
                                 ingest=base64.b64encode(R2_ONLY).decode(), media_type="video/mp4", name="r2.mp4",
                                 audio=voice)["revision_id"]
        assert (r1_head, r2_head) == ("r1", "r2")
        assert _cas_object(remote.realm, _digest(R2_ONLY)) == R2_ONLY

        object_key = "workspaces/148a/a1.astrid.enc"
        fenced: list[dict] = []
        checkpoint = {"store": store, "key": KEY, "client": remote_client, "fork": opened, "object_key": object_key,
                      "fence_writes": lambda: fenced.append(remote.command(op="fence")),
                      "flush": lambda: fenced.append(remote.command(op="flush")), "actor_state": {"actor_id": ACTOR},
                      "workdir": tmp_path}

        # V2-4: a valid-but-obsolete R1 checkpoint never authorizes terminating the acknowledged R2 head.
        cw.checkpoint_fork(**checkpoint, snapshot_head=r1_head, live_head=r1_head)
        assert fenced == [{"fenced": True}, {"flushed": True}]
        with pytest.raises(CloudWorkspaceError) as stale:
            cw.terminate_fork(store=store, key=KEY, object_key=object_key, fork_id="fork_a1_remote", live_head=r2_head,
                              host_service=host, host_id="aws-fork-1")
        assert stale.value.code == "stale_checkpoint_head"
        with pytest.raises(CloudWorkspaceError) as unsettled:
            cw.terminate_fork(store=store, key=KEY, object_key=object_key, fork_id="fork_a1_remote", live_head=r2_head,
                              host_service=host, host_id="aws-fork-1", pending_paid_jobs=("job-paid-1",))
        assert unsettled.value.code == "unsettled_paid_job"
        assert host.terminations == [], "neither refusal may reach the host service"

        checkpoint_r2 = cw.checkpoint_fork(**checkpoint, snapshot_head=r2_head, live_head=r2_head)
        assert checkpoint_r2["snapshot_head"] == checkpoint_r2["live_head"] == r2_head
        terminated = cw.terminate_fork(store=store, key=KEY, object_key=object_key, fork_id="fork_a1_remote",
                                       live_head=r2_head, host_service=host, host_id="aws-fork-1")
        assert terminated["snapshot_head"] == r2_head
        assert [(host_id, record["snapshot_head"]) for host_id, record in host.terminations] == [("aws-fork-1", r2_head)]

        # `cloud pull` brings R2 home as a fresh sibling, never into A0, and leaves B untouched.
        pulled = cw.cloud_pull(store=store, key=KEY, local_client=local, object_key=object_key,
                               target_project_id="prj_a2", workdir=tmp_path)
        assert pulled["local_project_id"] not in (a0, b_project) and pulled["source_project_id"] == a0
        assert pulled["snapshot_head"] == r2_head
        for refusing in ({"overwrite": True}, {"target_project_id": a0}):
            arguments = {"target_project_id": "prj_a2", "workdir": tmp_path, **refusing}
            with pytest.raises(CloudWorkspaceError) as refusal:
                cw.cloud_pull(store=store, key=KEY, local_client=local, object_key=object_key, **arguments)
            assert refusal.value.code == "fork_overwrite_refused"
        assert _project_state(laptop, a0, a0_timeline)["revision_id"] == a0_head, "A0 must not move"
        assert _project_state(laptop, b_project, b_timeline)["revision_id"] == "b-local-1", "B must not move"
        assert _cas_object(laptop.realm, _digest(R2_ONLY)) == R2_ONLY
        pulled_state = _project_state(laptop, pulled["local_project_id"], pulled["local_timeline_id"])

        # The AWS box dies unannounced; a cold restore from encrypted S3 rebuilds the same realm.
        remote.kill()
        remote = None
        cold = _serve(runtime, tmp_path, "cold", realm_id="film", films=[])
        cold_client = _runtime_client(cold, name="cold")
        restored = cw.cloud_pull(store=store, key=KEY, local_client=cold_client, object_key=object_key,
                                 target_project_id="prj_a3", workdir=tmp_path)
        assert restored["snapshot_head"] == r2_head
        cold_state = _project_state(cold, restored["local_project_id"], restored["local_timeline_id"])
        # The head id and binding identities are project-scoped by design (a sibling project is a new
        # realm identity), so the cold realm is proven by its durable content: the exact same media
        # closure as the live pull, resolved to the same bytes below.
        assert pulled_state["revision_id"].startswith("authoring-parent-revision-")
        assert cold_state["revision_id"].startswith("authoring-parent-revision-")
        assert cold_state["objects"] == pulled_state["objects"], "cold restore must rebuild the identical content"
        envelope = json.loads(store.get(object_key + cw.ENVELOPE_SUFFIX)[0])
        assert cold_state["objects"] == sorted(str(digest).removeprefix("sha256:")
                                               for digest in envelope["digest_coverage"]["media_digests"].values())
        for payload in (PLATE, VOICE, R2_ONLY):
            assert _cas_object(cold.realm, _digest(payload)) == payload, payload[:8]
    finally:
        for server in (laptop, remote, cold):
            if server is not None:
                server.stop()
