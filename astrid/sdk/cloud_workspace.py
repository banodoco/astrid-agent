"""Client-side encrypted personal cloud workspace transport (Plan 148a, PC-3).

The envelope is the frozen ``148a.draft.v1`` shape of PC-1; there is no Python CAS store, no cross-host
lease, heartbeat, fencing or sync daemon, and the external key never travels beside the ciphertext.
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import tempfile
import zipfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Callable, Protocol, runtime_checkable

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from astrid.sdk.timeline_export import export_timeline
from astrid.sdk.timeline_import import import_timeline

ENVELOPE_VERSION = "148a.draft.v1"
ARCHIVE_VERSION = "astrid.archive.transport.v1"
TIMELINE_VERSION = "open-timeline.v1"
DOOR_PREFIX = "http://127.0.0.1:"
DOOR_PORTS = range(17340, 17350)  # the loopback range the hosted page looks on
DOOR_URL = DOOR_PREFIX + "17341"
ENVELOPE_SUFFIX = ".envelope.json"
KEY_BYTES = 32
_NONCE_BYTES = 12
_ROOT_KEYS = frozenset("envelope_version archive_version timeline_version source_project_id source_timeline_id fork_id parent_revision digest_coverage encryption archive".split())
_COVERAGE_KEYS = frozenset("archive_sha256 timeline_sha256 media_digests snapshot_head live_head".split())
_ENCRYPTION_KEYS = frozenset("trust_boundary sse_kms_required client_side_encryption_required key_custody".split())
_ARCHIVE_KEYS = frozenset("projects timelines objects effects actor_state".split())
_FORBIDDEN_KEYS = ("device", "machine", "secrets")
# PC-1 ``generate_pc1_fixtures.py:REFUSAL_ORDER``, then this module's two added fail-closed codes.
_REFUSAL_ORDER = ("unsupported_envelope_version", "duplicate_format_version", "missing_object", "nonportable_project_pack_effect",
                  "stale_checkpoint_head", "missing_required_client_encryption", "missing_sse_kms", "keys_colocated",
                  "unknown_envelope_key", "forbidden_machine_local_state")

class CloudWorkspaceError(ValueError):
    """A refused cloud-workspace operation carrying its stable refusal code."""

    def __init__(self, message: str, *, code: str, codes: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.code = code
        self.codes: tuple[str, ...] = tuple(codes) or (code,)

@runtime_checkable
class ObjectStore(Protocol):
    """The minimal S3-shaped surface: no CAS layout, no lease and no fence."""

    def put(self, key: str, data: bytes, metadata: Mapping[str, Any]) -> None: ...
    def get(self, key: str) -> tuple[bytes, Mapping[str, Any]]: ...
    def exists(self, key: str) -> bool: ...

@runtime_checkable
class HostService(Protocol):
    """Astrid's consumer side of the host-service boundary (its provider is Otto's, banodoco/otto#646)."""

    def open_tunnel(self, port: int) -> str: ...
    def terminate(self, host_id: str, *, authorization: Mapping[str, Any]) -> Mapping[str, Any]: ...

def require_sse_kms(metadata: Mapping[str, Any]) -> None:
    """Each stored object must declare SSE-KMS (``aws:kms`` or another truthy value)."""
    if not metadata.get("sse_kms"):
        raise CloudWorkspaceError("object store requires SSE-KMS metadata", code="missing_sse_kms")

def validate_door_url(url: Any, port: Any) -> str:
    """The loopback door URL a host service must return for ``port``; anything else fails closed."""
    if not (isinstance(port, int) and not isinstance(port, bool) and port in DOOR_PORTS) or url != DOOR_PREFIX + str(port):
        raise CloudWorkspaceError("host service must return the loopback door URL on 17340-17349", code="invalid_door_url")
    return str(url)

def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(bytes(data)).hexdigest()

def digest_of(obj: Any) -> str:
    return "sha256:" + sha256_hex(_canonical(obj))

def _key_material(key: bytes | None) -> bytes:
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
        raise CloudWorkspaceError("client-side encryption needs an external 32-byte key", code="invalid_encryption_key")
    return bytes(key)

def encrypt_blob(plaintext: bytes, key: bytes, aad: bytes = b"") -> bytes:
    """AES-256-GCM under a fresh nonce; the key never travels with the ciphertext."""
    nonce = os.urandom(_NONCE_BYTES)
    return nonce + AESGCM(_key_material(key)).encrypt(nonce, bytes(plaintext), bytes(aad))

def decrypt_blob(ciphertext: bytes, key: bytes, aad: bytes = b"") -> bytes:
    data = bytes(ciphertext)
    if len(data) <= _NONCE_BYTES:
        raise CloudWorkspaceError("ciphertext is too short to authenticate", code="invalid_encryption_key")
    try:
        return AESGCM(_key_material(key)).decrypt(data[:_NONCE_BYTES], data[_NONCE_BYTES:], bytes(aad))
    except Exception as exc:
        raise CloudWorkspaceError("payload failed authenticated decryption", code="invalid_encryption_key") from exc

def envelope_refusals(envelope: Mapping[str, Any], *, media: Sequence[str] | None = None) -> list[str]:
    """Ordered refusal codes for one envelope; an empty list means accepted; ``media`` names the hex digests present."""
    root = dict(envelope) if isinstance(envelope, Mapping) else {}
    encryption = root.get("encryption") if isinstance(root.get("encryption"), Mapping) else {}
    coverage = root.get("digest_coverage") if isinstance(root.get("digest_coverage"), Mapping) else {}
    archive = root.get("archive") if isinstance(root.get("archive"), Mapping) else {}
    closure = {row.get("object_id"): row.get("sha256") for row in archive.get("objects") or [] if isinstance(row, Mapping)}
    digests = (coverage.get("media_digests") or {}).items()
    outside = encryption.get("trust_boundary") == "cloud_operators_outside"
    levels = ((root, _ROOT_KEYS), (encryption, _ENCRYPTION_KEYS), (coverage, _COVERAGE_KEYS), (archive, _ARCHIVE_KEYS))
    checks = (
        (any(set(level) - allowed for level, allowed in levels), "unknown_envelope_key"),
        (any(name in root or name in archive for name in _FORBIDDEN_KEYS), "forbidden_machine_local_state"),
        (root.get("envelope_version") != ENVELOPE_VERSION, "unsupported_envelope_version"),
        (len({root.get("envelope_version"), root.get("archive_version"), root.get("timeline_version")}) != 3, "duplicate_format_version"),
        (any(str(d).removeprefix("sha256:") not in media for _o, d in digests) if media is not None else any(closure.get(o) != d for o, d in digests), "missing_object"),
        (any(not isinstance(e, Mapping) or e.get("portable") is not True for e in archive.get("effects") or []), "nonportable_project_pack_effect"),
        (outside and encryption.get("client_side_encryption_required") is not True, "missing_required_client_encryption"),
        (encryption.get("sse_kms_required") is not True, "missing_sse_kms"),
        (encryption.get("key_custody") != "external_non_colocated", "keys_colocated"),
        (coverage.get("snapshot_head") != coverage.get("live_head"), "stale_checkpoint_head"),
    )
    return [code for code in _REFUSAL_ORDER if code in {code for flagged, code in checks if flagged}]

def build_envelope(archive: Mapping[str, Any], *, source_project_id: str, source_timeline_id: str, fork_id: str, parent_revision: str, snapshot_head: str, live_head: str, trust_boundary: str = "cloud_operators_outside", client_side_encryption_required: bool = True, archive_sha256: str | None = None, timeline_sha256: str | None = None, media_digests: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Build one ``148a.draft.v1`` envelope exactly as PC-1 renders it."""
    closure = dict(archive)
    coverage = {"archive_sha256": archive_sha256 or digest_of(closure), "snapshot_head": snapshot_head, "live_head": live_head,
                "timeline_sha256": timeline_sha256 or digest_of((closure.get("timelines") or [{}])[0]), "media_digests": dict(media_digests) if media_digests is not None else {r["object_id"]: r["sha256"] for r in closure.get("objects") or []}}
    encryption = {"trust_boundary": trust_boundary, "sse_kms_required": True, "key_custody": "external_non_colocated", "client_side_encryption_required": bool(client_side_encryption_required)}
    return {"envelope_version": ENVELOPE_VERSION, "archive_version": ARCHIVE_VERSION, "timeline_version": TIMELINE_VERSION, "parent_revision": parent_revision,
            "source_project_id": source_project_id, "source_timeline_id": source_timeline_id, "fork_id": fork_id, "digest_coverage": coverage, "encryption": encryption, "archive": closure}

def archive_from_astrid(path: str | Path, *, project_id: str, timeline_id: str, project_name: str, actor_state: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, str], set[str]]:
    """Describe one ``.astrid`` archive as an envelope closure, media digests and presence."""
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        sizes = {i.filename.split("/", 1)[1]: i.file_size for i in archive.infolist() if i.filename.startswith("media/")}
    declared = {}
    for row in [r for r in manifest.get("media") or [] if isinstance(r, Mapping)]:
        digest = str(row.get("sha256") or "")
        declared["obj_" + digest.removeprefix("sha256:")] = digest if digest.startswith("sha256:") else "sha256:" + digest
    objects = [{"object_id": "obj_" + d, "sha256": "sha256:" + d, "size": int(sizes[d]), "media_type": "application/octet-stream", "relation": "managed"} for d in sorted(sizes)] \
        or [{"object_id": "obj_none", "sha256": "sha256:" + "0" * 64, "size": 0, "media_type": "application/octet-stream", "relation": "managed"}]
    effects = [{"effect_id": str(e.get("id") or "unknown"), "pack": "project_pack" if str(e.get("packId") or "").startswith("project_") else "core",
                "portable": not str(e.get("packId") or "").startswith("project_")} for e in manifest.get("elements") or [] if isinstance(e, Mapping)]
    closure = {"projects": [{"project_id": project_id, "name": project_name, "timelines": [timeline_id], "objects": [r["object_id"] for r in objects]}],
               "timelines": [{"timeline_id": timeline_id, "project_id": project_id, "head_revision": "rev-001", "revisions": ["rev-001"], "nested_edits": [], "selected_take": {"take_id": "take_1", "generation_id": "gen_1", "variant_id": "var_1", "object_id": objects[0]["object_id"], "selected": True}, "unselected_takes": []}], "objects": objects, "effects": effects, "actor_state": dict(actor_state)}
    return closure, declared, set(sizes)

def pack_directory(source: str | Path, destination: str | Path) -> Path:
    """Store a verified Runtime backup directory as one ZIP_STORED transport blob, empty directories included."""
    root = Path(source)
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
        for path in sorted(root.rglob("*")):
            relative = path.relative_to(root).as_posix()
            if path.is_dir():
                archive.writestr(zipfile.ZipInfo(relative + "/"), b"")
            elif path.is_file():
                archive.write(path, relative)
    return Path(destination)

def _upload(store: ObjectStore, object_key: str, payload: bytes, envelope: Mapping[str, Any], key: bytes | None) -> str:
    """Encrypt, upload, then read the bytes back and verify them against the envelope digest."""
    envelope_bytes = _canonical(envelope)
    ciphertext = encrypt_blob(payload, key, envelope_bytes)
    store.put(object_key, ciphertext, {"sse_kms": "aws:kms", "envelope_version": ENVELOPE_VERSION, "content_sha256": sha256_hex(ciphertext)})
    store.put(object_key + ENVELOPE_SUFFIX, envelope_bytes, {"sse_kms": "aws:kms"})
    stored, metadata = store.get(object_key)
    if stored != ciphertext or metadata.get("content_sha256") != sha256_hex(stored) or decrypt_blob(stored, key, envelope_bytes) != payload or "sha256:" + sha256_hex(payload) != envelope["digest_coverage"]["archive_sha256"]:
        raise CloudWorkspaceError("stored bytes do not match the envelope digest", code="digest_mismatch")
    require_sse_kms(metadata)
    return sha256_hex(stored)

def _download(store: ObjectStore, object_key: str, key: bytes | None) -> tuple[bytes, dict[str, Any]]:
    """Read one checkpoint back, rejecting any digest, envelope or key fault."""
    data, metadata = store.get(object_key)
    if metadata.get("content_sha256") != sha256_hex(data):
        raise CloudWorkspaceError("stored checkpoint bytes do not match their digest", code="digest_mismatch")
    envelope = json.loads(store.get(object_key + ENVELOPE_SUFFIX)[0])
    payload = decrypt_blob(data, key, _canonical(envelope))
    if "sha256:" + sha256_hex(payload) != envelope["digest_coverage"]["archive_sha256"]:
        raise CloudWorkspaceError("decrypted payload digest mismatch", code="digest_mismatch")
    return payload, envelope

def _create_project(client: Any, project_id: str, name: str, idempotency_key: str) -> str:
    """Pre-create one explicit project; the caller's idempotency key makes it repeat-safe."""
    create = getattr(getattr(client, "projects", None), "create", None)
    if not callable(create):
        raise CloudWorkspaceError("client cannot create projects", code="unsupported_client")
    result = create(slug=project_id, name=name, idempotency_key=idempotency_key)
    if getattr(result, "ok", True) is False:
        raise CloudWorkspaceError("project creation was refused", code="project_create_failed")
    found = getattr(result, "data", result) or {}
    return str(found.get("project_id") or found.get("id") or project_id)

def backup(*, store: ObjectStore, key: bytes | None, object_key: str, archive: Mapping[str, Any], source_project_id: str, source_timeline_id: str, fork_id: str, parent_revision: str, snapshot_head: str, live_head: str, payload: bytes | None = None, payload_path: str | Path | None = None, client: Any | None = None, workdir: str | Path | None = None, media: Sequence[str] | None = None, media_digests: Mapping[str, str] | None = None, trust_boundary: str = "cloud_operators_outside", client_side_encryption_required: bool = True, selection: Any = None) -> dict[str, Any]:
    """Encrypt and upload one verified ``.astrid`` archive or whole-workspace backup."""
    if trust_boundary == "cloud_operators_outside" and (key is None or client_side_encryption_required is not True):
        raise CloudWorkspaceError("cloud operators outside the trust boundary require client-side encryption; SSE-KMS alone is refused", code="missing_required_client_encryption")
    if payload is None and payload_path is None:
        if client is None:
            raise CloudWorkspaceError("backup needs a payload, a path or a client", code="unsupported_client")
        payload_path = Path(workdir or tempfile.mkdtemp()) / "workspace.astrid"
        export_timeline(client, source_project_id, source_timeline_id, payload_path, selection=selection)
    payload = payload if payload is not None else Path(payload_path).read_bytes()
    envelope = build_envelope(archive, source_project_id=source_project_id, source_timeline_id=source_timeline_id, fork_id=fork_id, parent_revision=parent_revision, snapshot_head=snapshot_head, live_head=live_head, trust_boundary=trust_boundary, client_side_encryption_required=client_side_encryption_required, archive_sha256="sha256:" + sha256_hex(payload), media_digests=media_digests)
    refusals = envelope_refusals(envelope, media=media)
    if refusals:
        raise CloudWorkspaceError("envelope refused: " + ", ".join(refusals), code=refusals[0], codes=refusals)
    return {"object_key": object_key, "archive_sha256": envelope["digest_coverage"]["archive_sha256"], "envelope": envelope, "sse_kms": "aws:kms",
            "ciphertext_sha256": _upload(store, object_key, payload, envelope, key), "encryption": "client-side-aead"}

def restore_workspace_backup(*, store: ObjectStore, key: bytes | None, object_key: str, recovery_root: str | Path, restore_fn: Callable[..., Any], provision_actor_fn: Callable[..., Any] | None = None, inventory_fn: Callable[..., Any] | None = None, workdir: str | Path | None = None) -> dict[str, Any]:
    """Restore a verified whole-workspace ``A+B`` backup into a separate recovery root."""
    payload, envelope = _download(store, object_key, key)
    refusals = envelope_refusals(envelope)
    if refusals:
        raise CloudWorkspaceError("envelope refused: " + ", ".join(refusals), code=refusals[0], codes=refusals)
    staging = Path(workdir or tempfile.mkdtemp()) / "backup"
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        archive.extractall(staging)
    restore_fn(staging, recovery_root, key=key)
    source_actor = str((envelope["archive"].get("actor_state") or {}).get("actor_id") or "")
    return {"recovery_root": str(recovery_root), "source_actor_id": source_actor, "bearer_tokens_copied": False, "envelope_refusals": [], "staging": str(staging),
            "archive_sha256": envelope["digest_coverage"]["archive_sha256"], "snapshot_head": envelope["digest_coverage"]["snapshot_head"],
            "actor": dict(provision_actor_fn(recovery_root, source_actor)) if provision_actor_fn else {}, "excluded_state_classes": ["device", "machine", "secrets"], "inventory": dict(inventory_fn(recovery_root)) if inventory_fn else {}}

def cloud_open(*, store: ObjectStore, key: bytes | None, client: Any, remote_client: Any, source_project_id: str, source_timeline_id: str, remote_project_id: str, fork_id: str, parent_revision: str, actor_state: Mapping[str, Any], object_key: str = "workspaces/148a/a0.astrid.enc", archive_path: str | Path | None = None, selection: Any = None, workdir: str | Path | None = None, project_name: str = "Film A", trust_boundary: str = "cloud_operators_outside", client_side_encryption_required: bool = True, host_service: HostService | None = None, door_port: int = 17341) -> dict[str, Any]:
    """Export film ``A0`` only, publish it encrypted, then fork it into remote project ``A1``."""
    door_url = validate_door_url(host_service.open_tunnel(door_port) if host_service is not None else DOOR_PREFIX + str(door_port), door_port)
    path = Path(archive_path) if archive_path is not None else Path(workdir or tempfile.mkdtemp()) / "a0.astrid"
    if archive_path is None:
        export_timeline(client, source_project_id, source_timeline_id, path, selection=selection)
    closure, media_digests, present = archive_from_astrid(path, project_id=source_project_id, timeline_id=source_timeline_id, project_name=project_name, actor_state=actor_state)
    receipt = backup(store=store, key=key, object_key=object_key, archive=closure, source_project_id=source_project_id, source_timeline_id=source_timeline_id, fork_id=fork_id, parent_revision=parent_revision, snapshot_head=parent_revision, live_head=parent_revision, payload_path=path, media=present, media_digests=media_digests, trust_boundary=trust_boundary, client_side_encryption_required=client_side_encryption_required)
    remote_id = _create_project(remote_client, remote_project_id, project_name, f"open-{fork_id}")
    imported = dict(import_timeline(remote_client, path, remote_id) or {})
    return {"fork_id": fork_id, "source_project_id": source_project_id, "remote_project_id": remote_id, "object_key": object_key, "door_url": door_url,
            "source_timeline_id": source_timeline_id, "parent_revision": parent_revision, "archive_sha256": receipt["archive_sha256"],
            "remote_timeline_id": str(imported.get("timeline_id") or source_timeline_id)}

def checkpoint_fork(*, store: ObjectStore, key: bytes | None, client: Any, fork: Mapping[str, Any], object_key: str, fence_writes: Callable[[], Any], flush: Callable[[], Any], actor_state: Mapping[str, Any], snapshot_head: str, live_head: str, archive_path: str | Path | None = None, workdir: str | Path | None = None, project_name: str = "Film A", trust_boundary: str = "cloud_operators_outside", client_side_encryption_required: bool = True) -> dict[str, Any]:
    """Fence writes, flush, then durably upload the remote fork's verified checkpoint."""
    fence_writes()
    flush()
    path = Path(archive_path) if archive_path is not None else Path(workdir or tempfile.mkdtemp()) / "a1.astrid"
    if archive_path is None:
        export_timeline(client, str(fork.get("remote_project_id") or ""), str(fork.get("remote_timeline_id") or ""), path)
    closure, media_digests, present = archive_from_astrid(path, project_id=str(fork.get("remote_project_id") or ""), timeline_id=str(fork.get("remote_timeline_id") or ""), project_name=project_name, actor_state=actor_state)
    receipt = backup(store=store, key=key, object_key=object_key, archive=closure, source_project_id=str(fork.get("source_project_id") or ""), source_timeline_id=str(fork.get("source_timeline_id") or ""), fork_id=str(fork.get("fork_id") or ""), parent_revision=str(fork.get("parent_revision") or ""), snapshot_head=snapshot_head, live_head=live_head, payload_path=path, media=present, media_digests=media_digests, trust_boundary=trust_boundary, client_side_encryption_required=client_side_encryption_required)
    return {"object_key": object_key, "snapshot_head": snapshot_head, "live_head": live_head, "fenced": True, "flushed": True,
            "fork_id": receipt["envelope"]["fork_id"], "archive_sha256": receipt["archive_sha256"], "ciphertext_sha256": receipt["ciphertext_sha256"]}

def authorize_terminate(*, store: ObjectStore, key: bytes | None, object_key: str, fork_id: str, live_head: str) -> dict[str, Any]:
    """Allow terminate only when the verified upload matches the latest acknowledged head."""
    envelope = json.loads(store.get(object_key + ENVELOPE_SUFFIX)[0])
    refusals = envelope_refusals(envelope)
    if refusals:
        raise CloudWorkspaceError("checkpoint refused: " + ", ".join(refusals), code=refusals[0], codes=refusals)
    if envelope.get("fork_id") != fork_id:
        raise CloudWorkspaceError("checkpoint belongs to a different fork", code="wrong_fork_checkpoint")
    payload, envelope = _download(store, object_key, key)
    coverage = envelope["digest_coverage"]
    if coverage.get("snapshot_head") != live_head or coverage.get("live_head") != live_head:
        raise CloudWorkspaceError("the last verified upload is not the acknowledged live head", code="stale_checkpoint_head")
    return {"terminate_allowed": True, "fork_id": fork_id, "object_key": object_key, "bytes": len(payload),
            "snapshot_head": coverage["snapshot_head"], "live_head": coverage["live_head"], "archive_sha256": coverage["archive_sha256"]}

def terminate_fork(*, store: ObjectStore, key: bytes | None, object_key: str, fork_id: str, live_head: str, host_service: HostService, host_id: str, pending_paid_jobs: Sequence[str] = ()) -> dict[str, Any]:
    """Terminate a fork's host only once settlement is known and the verified checkpoint is the live head."""
    if pending_paid_jobs:
        raise CloudWorkspaceError("a paid job's settlement is unknown; reconcile it before terminating", code="unsettled_paid_job")
    authorization = authorize_terminate(store=store, key=key, object_key=object_key, fork_id=fork_id, live_head=live_head)
    terminated = host_service.terminate(host_id, authorization=authorization)
    return {"fork_id": fork_id, "host_id": host_id, "object_key": object_key, "snapshot_head": authorization["snapshot_head"],
            "live_head": authorization["live_head"], "archive_sha256": authorization["archive_sha256"], "authorization": dict(authorization), "terminated": dict(terminated or {})}

def cloud_pull(*, store: ObjectStore, key: bytes | None, local_client: Any, object_key: str, target_project_id: str, name: str = "Film A (pull)", overwrite: bool = False, archive_path: str | Path | None = None, workdir: str | Path | None = None) -> dict[str, Any]:
    """Pull a verified remote checkpoint into a fresh local sibling, never into ``A0``."""
    payload, envelope = _download(store, object_key, key)
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        present = {entry.split("/", 1)[1] for entry in archive.namelist() if entry.startswith("media/")}
    refusals = envelope_refusals(envelope, media=present)
    if refusals:
        raise CloudWorkspaceError("envelope refused: " + ", ".join(refusals), code=refusals[0], codes=refusals)
    source_project_id = str(envelope.get("source_project_id") or "")
    if overwrite or target_project_id == source_project_id:
        raise CloudWorkspaceError("refusing to overwrite the fork origin; pull beside it instead", code="fork_overwrite_refused")
    path = Path(archive_path) if archive_path is not None else Path(workdir or tempfile.mkdtemp()) / "pull.astrid"
    path.write_bytes(payload)
    local_id = _create_project(local_client, target_project_id, name, f"pull-{envelope.get('fork_id')}")
    imported = dict(import_timeline(local_client, path, local_id) or {})
    return {"local_project_id": local_id, "source_project_id": source_project_id, "archive_sha256": envelope["digest_coverage"]["archive_sha256"],
            "parent_revision": str(envelope.get("parent_revision") or ""), "source_timeline_id": str(envelope.get("source_timeline_id") or ""), "fork_id": str(envelope.get("fork_id") or ""),
            "local_timeline_id": str(imported.get("timeline_id") or envelope.get("source_timeline_id") or ""), "snapshot_head": envelope["digest_coverage"]["snapshot_head"]}
