"""Dependency-group installation with one durable directory publication.

The collection directory is the commit record, not a list of pack presence.
A private complete copy is validated/built before directory publication. POSIX
uses atomic exchange; Windows journals a locked, recoverable sequence of renames.
The exchanged directory is retained for artifact custody; this module never
retires another attempt's publication or deletes an admitted generation.
"""
from __future__ import annotations

import functools
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable, Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from astrid import pack_api, sdk
from astrid.core.pack import _filelock
from astrid.core.pack.canonical import validate_canonical_pack
from astrid.core.pack.definitions import definitions_record, pack_definitions
from astrid.core.pack.identity import _validate_pin, pack_digest, read_pin
from astrid.core.pack.install import (
    _ID,
    _SHA,
    BundleLayout,
    LockedPythonEnvironment,
    PackInstallError,
    _copy_folder,
    _directory,
    _fetch_tree,
    _git_source,
    _publish,
    _relative,
    _sync_tree,
    _tree,
    install_pack,
    projected_digest,
    resolve_bundle,
)
from astrid.installer._pack_cleanup import remove_pack_tree
from astrid.pack_build import build_pack_assets
from astrid.pack_imports import ImportContract, check_pack_imports
from astrid.pack_validation import PackFacts, PinFacts, validate_pack

if TYPE_CHECKING:
    from astrid.core.pack.defaults import DefaultAddonSelection

_STATE = ".group.json"
_ATTEMPTS_SIDECAR = ".group-attempts.json"
_BUNDLED_CORE_ROOT = Path(__file__).resolve().parents[2] / "packs"
Refresh = Callable[..., Mapping[str, Any]]
_HELD: ContextVar[dict[str, bool]] = ContextVar("pack_group_locks", default={})


@dataclass(frozen=True)
class GroupSnapshot:
    transaction_id: str | None
    revision: int
    paths: Mapping[str, Path]
    removals: tuple[str, ...]
    admissions: Mapping[str, Any]
    refresh_pending: bool
    pins: Mapping[str, Mapping[str, Any]]


@dataclass(frozen=True)
class GroupResult:
    transaction_id: str
    revision: int
    changed_ids: tuple[str, ...]
    paths: Mapping[str, Path]
    refresh_pending: bool
    # The generation this call retired (now restorable by rollback). ``None``
    # when the call published nothing (``changed_ids == ()``, an equal-byte
    # update): nothing was retired, and the live rollback source is not this
    # call's to dispose of (LB-TXN r1 finding 3).
    retired_root: Path | None
    default_addons: DefaultAddonSelection | None = None
    # True when an identical, already committed companion attempt answered this
    # call and nothing was staged, built or published.
    replayed: bool = False


class GroupCommitError(RuntimeError):
    """Publication occurred but its durability could not yet be confirmed.

    Recovery must sync the current collection before notifying. Never roll
    back individual packs or claim that the old group is still installed.
    """
    def __init__(self, transaction_id: str, revision: int, late_write_root: Path | None = None,
                 retained_root: Path | None = None):
        message = "Group publication needs recovery; sync the collection and retry refresh."
        if late_write_root is not None:
            # LB-TXN r2 R2-1: a reversed exchange failed; the generation that
            # held a concurrent write is the retired one, not the live one.
            message += (f" A write made to the collection during this transaction may exist only in {late_write_root};"
                        " copy it back before discarding that generation.")
        if retained_root is not None:
            message += (f" A retained generation from this transaction is kept at {retained_root};"
                        " recover any write it holds before discarding it.")
        super().__init__(message)
        self.transaction_id = transaction_id
        self.revision = revision
        self.late_write_root = late_write_root
        self.retained_root = retained_root


def _json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")

def _sync_directory(path: Path) -> None:
    if os.name == "nt" or not hasattr(os, "O_DIRECTORY"):
        # The Windows directory-fsync skip is accepted: Windows cannot open a
        # directory for fsync, and NTFS journals the metadata (including the
        # rename) itself. Nothing is opened here, so no link is followed.
        return
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | _filelock.nofollow_flag(path))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _root(value: str | Path) -> Path:
    root = Path(value).expanduser()
    if not root.is_absolute() or root == root.parent:
        raise PackInstallError("unsafe_path", "Supply an absolute collection directory below its parent.")
    _directory(root.parent, create=True)
    if root.exists() or root.is_symlink():
        _directory(root)
    return root


def _exchange_journal(root: Path) -> Path:
    # Outside the collection: the commit record/outbox travels with its tree,
    # but this write-ahead record must survive even when current is absent.
    return root.parent / ("." + root.name + ".transaction.json")


def _exchange_backup(root: Path) -> Path:
    return root.parent / ("." + root.name + ".exchange-backup")


def _write_exchange(root: Path, record: Mapping[str, Any], phase: str) -> None:
    journal = _exchange_journal(root)
    fd, name = tempfile.mkstemp(prefix=".group-exchange-", dir=root.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_json({**record, "phase": phase}) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, journal)
        _sync_directory(root.parent)
    finally:
        Path(name).unlink(missing_ok=True)


def _exchange_identity(path: Path) -> list[int]:
    info = _directory(path).stat()
    return [info.st_dev, info.st_ino]


def _recover_exchange(root: Path) -> None:
    """Resolve an interrupted Windows exchange under exclusive collection custody.

    Each phase is flushed after the rename. A process can die between the two,
    so directory identities, rather than the last phase alone, decide whether
    publication happened. Before publication we restore old; afterward we finish
    forward. Never delete either admitted generation during recovery.
    """
    journal = _exchange_journal(root)
    if not journal.exists() and not journal.is_symlink():
        return
    if not stat.S_ISREG(journal.lstat().st_mode):
        raise PackInstallError("unsafe_path", "Collection exchange journal must be a regular file.")
    try:
        record = json.loads(journal.read_text(encoding="utf-8"))
        if (not isinstance(record, dict)
                or set(record) not in ({"version", "candidate", "old", "new", "phase"},
                                       {"version", "candidate", "old", "new", "phase", "purpose"})
                or record.get("purpose", "publish") not in {"publish", "restore"}
                or type(record["version"]) is not int or record["version"] != 1
                or not isinstance(record["candidate"], str)
                or len(record["candidate"]) != 32
                or any(c not in "0123456789abcdef" for c in record["candidate"])
                or record["phase"] not in {"prepared", "old_moved", "published", "retired"}
                or any(not isinstance(record[key], list) or len(record[key]) != 2
                       or any(type(i) is not int for i in record[key]) for key in ("old", "new"))
                or record["old"] == record["new"]):
            raise ValueError("malformed exchange record")
    except (ValueError, TypeError) as exc:
        raise PackInstallError("invalid_state", "Collection exchange journal is invalid; restore it before retrying.") from exc
    if "purpose" not in record:
        # An older journal cannot distinguish publication from swap-back.
        # Neither generation can be exposed safely until custody is resolved.
        raise PackInstallError("invalid_state", "Legacy collection exchange needs manual recovery before retrying.")
    retired = _directory(root.parent / ".astrid-retired")
    candidate = retired / record["candidate"]
    backup = _exchange_backup(root)
    locations = {}
    for name, path in (("current", root), ("candidate", candidate), ("backup", backup)):
        locations[name] = _exchange_identity(path) if path.exists() or path.is_symlink() else None
    old, new = record["old"], record["new"]
    if record.get("purpose") == "restore":
        # A refused publication is being swapped back. Its candidate is an
        # admitted generation and must be restored, never discarded. Finish
        # the exchange by identity, including after another recovery crash.
        if locations == {"current": old, "candidate": new, "backup": None}:
            os.replace(root, backup)
            _sync_directory(root.parent)
            locations = {"current": None, "candidate": new, "backup": old}
        if locations == {"current": None, "candidate": new, "backup": old}:
            os.replace(candidate, root)
            _sync_directory(retired)
            _sync_directory(root.parent)
            locations = {"current": new, "candidate": None, "backup": old}
    if locations == {"current": None, "candidate": new, "backup": old}:
        os.replace(backup, root)
        _sync_directory(root.parent)
        locations = {"current": old, "candidate": new, "backup": None}
    if locations == {"current": old, "candidate": new, "backup": None}:
        # The new generation was never published. It belongs to this failed
        # attempt; the old generation is already completely restored.
        remove_pack_tree(candidate)
    elif locations == {"current": new, "candidate": None, "backup": old}:
        # Remove the temporary backup name by transferring the old generation
        # to existing retirement custody (rollback/artifact leases still own it).
        os.replace(backup, candidate)
    elif locations not in ({"current": new, "candidate": old, "backup": None},
                           {"current": old, "candidate": None, "backup": None}):
        raise PackInstallError("invalid_state", "Collection exchange paths changed; restore them before retrying.")
    _sync_directory(retired)
    _sync_directory(root.parent)
    (retired / ("." + record["candidate"] + ".transaction.lock")).unlink(missing_ok=True)
    journal.unlink()
    _sync_directory(root.parent)


def _publish_collection(candidate: Path, root: Path, *, restore: bool = False) -> None:
    if sys.platform != "win32":
        _publish(candidate, root)
        return
    key = str((root.parent / ("." + root.name + ".transaction.lock")).absolute())
    if _HELD.get().get(key) is not True:
        raise PackInstallError("transaction_busy", "Collection exchange requires exclusive custody; retry.")
    backup = _exchange_backup(root)
    if backup.exists() or backup.is_symlink():
        raise PackInstallError("invalid_state", "Unexpected collection backup; restore exchange custody before retrying.")
    record = {"version": 1, "candidate": candidate.name,
              "old": _exchange_identity(root), "new": _exchange_identity(candidate),
              "purpose": "restore" if restore else "publish"}
    _write_exchange(root, record, "prepared")
    os.replace(root, backup)
    _sync_directory(root.parent)
    _write_exchange(root, record, "old_moved")
    os.replace(candidate, root)
    _sync_directory(candidate.parent)
    _sync_directory(root.parent)
    _write_exchange(root, record, "published")
    os.replace(backup, candidate)
    _sync_directory(candidate.parent)
    _sync_directory(root.parent)
    _write_exchange(root, record, "retired")
    _exchange_journal(root).unlink()
    _sync_directory(root.parent)


def _require_recovered(root: Path) -> None:
    if _exchange_journal(root).exists() or _exchange_journal(root).is_symlink():
        raise PackInstallError("transaction_busy", "Collection exchange needs recovery; retry the transaction or host start.")


_SHIPPED_PACKS_ROOT = Path(__file__).resolve().parents[2] / "packs"


@dataclass
class _GroupCustody:
    """The descriptor and context owned by one actual lock acquisition."""

    fd: int
    path: Path
    key: str
    exclusive: bool
    token: Any
    attached: bool = True

    def consent(self, callback, preview, *, roots: tuple[Path, ...]) -> bool:
        if not self.exclusive or not self.attached or _HELD.get().get(self.key) is not True:
            raise PackInstallError("transaction_busy", "Consent requires this transaction's own exclusive custody.")
        if set(_HELD.get()) != {self.key}:
            raise PackInstallError("transaction_busy", "Release caller-owned collection custody before requesting consent.")
        snapshots = tuple(_consent_tree_snapshot(root) for root in roots)
        identity = os.fstat(self.fd)
        # Remove only our context entry and unlock only our descriptor. A
        # caller-owned outer acquisition is rejected before reaching here.
        _HELD.reset(self.token)
        self.attached = False
        _filelock.unlock_fd(self.fd)
        try:
            accepted = callback(preview)
        finally:
            # A callback must not leave its own custody context open. In that
            # case do not release it or deadlock trying to acquire against it.
            if self.key in _HELD.get():
                raise PackInstallError("transaction_busy", "Release callback-owned collection custody before returning consent.")
            self._verify_descriptor(identity)
            _filelock.lock_fd(self.fd)
            self.token = _HELD.set({**_HELD.get(), self.key: True})
            self.attached = True
            self._verify_descriptor(identity)
        if accepted is True:
            try:
                current = tuple(_consent_tree_snapshot(root) for root in roots)
            except (OSError, PackInstallError) as exc:
                raise PackInstallError("collection_changed", "Collection or staged bytes changed during consent; retry.") from exc
            if current != snapshots:
                raise PackInstallError("collection_changed", "Collection or staged bytes changed during consent; retry.")
        return accepted is True

    def _verify_descriptor(self, identity) -> None:
        try:
            _directory(self.path.parent)
            current = self.path.lstat()
            held = os.fstat(self.fd)
        except OSError as exc:
            raise PackInstallError("unsafe_path", "Collection custody changed during consent; retry.") from exc
        expected = (identity.st_dev, identity.st_ino)
        if (not stat.S_ISREG(current.st_mode) or current.st_nlink != 1
                or (current.st_dev, current.st_ino) != expected
                or (held.st_dev, held.st_ino) != expected or held.st_nlink != 1):
            raise PackInstallError("unsafe_path", "Collection custody changed during consent; retry.")


def _consent_tree_snapshot(root: Path) -> tuple[Any, ...]:
    """Include the commit record, target packs, personal bytes and empty dirs."""
    files = _tree(root)
    root_info = root.lstat()
    entries = []
    for path in sorted(root.rglob("*")):
        info = path.lstat()
        if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
            raise PackInstallError("unsafe_path", "Consent snapshots cannot contain links or special files.")
        entries.append((path.relative_to(root).as_posix(), info.st_mode,
                        hashlib.sha256(path.read_bytes()).hexdigest() if stat.S_ISREG(info.st_mode) else None))
    # Audit through the same safe-tree gate before and after reading all bytes.
    if files != _tree(root):
        raise PackInstallError("collection_changed", "Collection changed while preparing consent; retry.")
    return (root_info.st_dev, root_info.st_ino, root_info.st_mode, tuple(entries))


@contextmanager
def group_read_lock(root: str | Path, *, exclusive: bool = False):
    """Hold collection custody across a read or publication.

    The lock lives outside the exchanged directory. Read-only discovery never
    creates it. Transaction writers create it before creating a collection.
    All group mutations use this stable lock, including refresh acknowledgments.
    """
    if not _filelock.locking_supported():
        raise PackInstallError("atomic_swap_unsupported", "Group custody requires a supported filesystem.")
    path = Path(root)
    lock = path.parent / ("." + path.name + ".transaction.lock")
    if not exclusive and lock.parent.resolve() == _SHIPPED_PACKS_ROOT:
        # The shipped core packs are never a transaction collection; a read of
        # them takes (and even probes) no collection lock (PK-4R).
        yield
        return
    key = str(lock.absolute())
    held = _HELD.get()
    if key in held:
        if exclusive:
            raise PackInstallError("transaction_busy", "Release collection custody before starting another mutation.")
        _require_recovered(path)
        yield
        return
    flags = _filelock.nofollow_flag(lock) | (os.O_RDWR | os.O_CREAT if exclusive else (os.O_RDONLY if _filelock._fcntl is not None else os.O_RDWR))
    try:
        fd = os.open(lock, flags, 0o600)
    except FileNotFoundError:
        if exclusive:
            raise
        _require_recovered(path)
        yield
        return
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise PackInstallError("unsafe_path", "Group lock must be a regular file with one link.")
        _filelock.lock_fd(fd, exclusive=exclusive)
        if not exclusive and _exchange_journal(path).exists():
            # Initial host discovery reads before it probes the refresh outbox.
            # Recover here too, before any inventory is exposed. Drop the shared
            # lock before requesting exclusive custody; another writer may win
            # the race and recover first, in which case recovery is a no-op.
            _filelock.unlock_fd(fd)
            _filelock.lock_fd(fd, exclusive=True)
            exclusive = True
        token = _HELD.set({**held, key: exclusive})
        custody = _GroupCustody(fd, lock, key, exclusive, token)
        try:
            if exclusive:
                try:
                    _recover_exchange(path)
                except OSError as exc:
                    raise PackInstallError("transaction_busy", "Collection exchange recovery is pending; retry the transaction or host start.") from exc
            else:
                _require_recovered(path)
            yield custody
        finally:
            if custody.attached:
                _HELD.reset(custody.token)
    finally:
        os.close(fd)


@contextmanager
def collection_write_custody(root: str | Path):
    """Exclusive collection custody for a direct (non-transaction) writer.

    Group transactions copy the whole collection, build, then exchange it, so a
    writer that edits collection bytes (for example the personal pack) must
    serialize with them on the same stable lock. The collection parent is
    created safely first (no symlinked or special components). Re-entry by a
    holder of exclusive custody is allowed; hold this only around local file
    writes, never across network, consent or build work.
    """
    root = _root(root)
    key = str((root.parent / ("." + root.name + ".transaction.lock")).absolute())
    if _HELD.get().get(key) is True:
        _require_recovered(root)
        yield root
        return
    with group_read_lock(root, exclusive=True):
        yield root


def _state(root: Path) -> dict[str, Any]:
    path = root / _STATE
    if not path.exists() and not path.is_symlink():
        return {"version": 1, "revision": 0, "transaction_id": None,
                "removals": [], "admissions": {}, "refresh": None}
    if not stat.S_ISREG(path.lstat().st_mode):
        raise PackInstallError("unsafe_path", "Group state must be a regular file.")
    def unique(pairs):
        result = {}
        for key, item in pairs:
            if key in result:
                raise PackInstallError("invalid_state", "Group state contains duplicate fields; restore the committed record.")
            result[key] = item
        return result

    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=unique)
    except (OSError, ValueError) as exc:
        raise PackInstallError("invalid_state", "Group state cannot be read; restore a complete committed collection.") from exc
    fields = {"version", "revision", "transaction_id", "removals", "admissions", "refresh"}
    if (not isinstance(value, dict) or not fields <= set(value) or set(value) - fields - {"pins", "attempts"}
            or type(value["version"]) is not int or value["version"] != 1
            or type(value["revision"]) is not int or value["revision"] < 1
            or not isinstance(value["transaction_id"], str)
            or not isinstance(value["removals"], list)
            or any(not isinstance(i, str) or not _ID.fullmatch(i) for i in value["removals"])
            or value["removals"] != sorted(set(value["removals"]))
            or not isinstance(value["admissions"], dict)):
        raise PackInstallError("invalid_state", "Group state is malformed; restore a complete committed collection.")
    refresh = value["refresh"]
    if refresh is not None and (
            not isinstance(refresh, dict) or set(refresh) != {"transaction_id", "revision", "changed_ids"}
            or refresh["transaction_id"] != value["transaction_id"] or refresh["revision"] != value["revision"]
            or not isinstance(refresh["changed_ids"], list)
            or any(not isinstance(i, str) or not _ID.fullmatch(i) for i in refresh["changed_ids"])
            or refresh["changed_ids"] != sorted(set(refresh["changed_ids"]))):
        raise PackInstallError("invalid_state", "Pending refresh does not identify the committed group.")
    if len(value["transaction_id"]) != 32 or any(c not in "0123456789abcdef" for c in value["transaction_id"]):
        raise PackInstallError("invalid_state", "Group transaction id must identify a private retained generation.")
    bindings = value.get("pins", {})
    try:
        if not isinstance(bindings, dict):
            raise ValueError("PIN bindings must be an object")
        for pack_id, pin in bindings.items():
            if not _ID.fullmatch(pack_id):
                raise ValueError("Invalid admitted PIN id")
            _validate_pin(pin)
    except (ValueError, TypeError) as exc:
        raise PackInstallError("invalid_state", "Canonical admitted PIN bindings are malformed.") from exc
    if not _valid_attempts(value.get("attempts", {})):
        raise PackInstallError("invalid_state", "Committed companion attempts are malformed.")
    return value


def _attempts(root: Path, state: Mapping[str, Any]) -> dict[str, Any]:
    """The committed companion attempts of one live or retained generation.

    They are carried in the group state or, for a generation restored in an
    older state format whose reader rejects any additive field, in a sidecar
    bound to that generation's transaction id. A sidecar naming another
    transaction is stale evidence and is ignored.
    """
    if "attempts" in state:
        return dict(state["attempts"])
    path = root / _ATTEMPTS_SIDECAR
    if not path.exists() and not path.is_symlink():
        return {}
    if not stat.S_ISREG(path.lstat().st_mode):
        raise PackInstallError("unsafe_path", "Group attempts record must be a regular file.")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PackInstallError("invalid_state", "Group attempts record cannot be read; restore a complete committed collection.") from exc
    if not isinstance(value, dict) or set(value) != {"transaction_id", "attempts"} or not isinstance(value["transaction_id"], str):
        raise PackInstallError("invalid_state", "Group attempts record is malformed.")
    if value["transaction_id"] != state["transaction_id"]:
        return {}
    if not _valid_attempts(value["attempts"]):
        raise PackInstallError("invalid_state", "Committed companion attempts are malformed.")
    return dict(value["attempts"])


def _write_attempts_sidecar(root: Path, transaction_id: str, attempts: Mapping[str, Any]) -> None:
    fd, name = tempfile.mkstemp(prefix=".group-attempts-", dir=root)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_json({"transaction_id": transaction_id, "attempts": dict(attempts)}) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, root / _ATTEMPTS_SIDECAR)
        _sync_directory(root)
    finally:
        Path(name).unlink(missing_ok=True)


def _write_state(root: Path, state: Mapping[str, Any]) -> None:
    fd, name = tempfile.mkstemp(prefix=".group-state-", dir=root)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(_json(state) + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, root / _STATE)
        _sync_directory(root)
    finally:
        Path(name).unlink(missing_ok=True)


def _paths(root: Path) -> dict[str, Path]:
    if not root.exists():
        return {}
    return {p.name: p for p in sorted(root.iterdir())
            if _ID.fullmatch(p.name) and p.is_dir() and not p.is_symlink()
            and (p / "pack.yaml").is_file()}


def read_group(packs_root: str | Path) -> GroupSnapshot:
    """Read one coherent inventory; hold group_read_lock for subsequent file IO."""
    root = Path(packs_root)
    with group_read_lock(root):
        state = _state(root)
        return GroupSnapshot(state["transaction_id"], state["revision"], _paths(root),
                             tuple(state["removals"]), state["admissions"], state["refresh"] is not None, state.get("pins", {}))


def read_retired_group(*, packs_root: str | Path, transaction_id: str) -> GroupSnapshot:
    """Read the old generation retained by this committing attempt.

    Artifact custodians bind old B/M admissions to these stable physical paths.
    This module does not delete them: disposal and lease draining have a separate
    owner. A failed unpublished attempt has no admitted retirement record.
    """
    if (not isinstance(transaction_id, str) or len(transaction_id) != 32
            or any(c not in "0123456789abcdef" for c in transaction_id)):
        raise PackInstallError("invalid_request", "Use the full committing transaction id to locate its retired group.")
    root = Path(packs_root)
    with group_read_lock(root):
        retained = _directory(root.parent / ".astrid-retired" / transaction_id)
        state = _state(retained)
        if state["revision"] == 0 or state["transaction_id"] == transaction_id or not (root / _STATE).exists():
            raise PackInstallError("uncommitted_generation", "This attempt has no retired committed generation.")
        return GroupSnapshot(state["transaction_id"], state["revision"], _paths(retained),
                             tuple(state["removals"]), state["admissions"], state["refresh"] is not None, state.get("pins", {}))


def _facts(path: Path, *, destination: Path | None = None) -> tuple[dict[str, Any], PackFacts]:
    try:
        manifest = validate_canonical_pack(path, expected_pack_id=path.name).definition.to_dict()
    except (OSError, ValueError) as exc:
        raise PackInstallError("invalid_manifest", f"Selected pack {path.name} needs a valid canonical v3 pack.yaml; correct it and retry.") from exc
    try:
        pin = read_pin(path / "PIN") if (path / "PIN").exists() else {}
    except (OSError, ValueError) as exc:
        raise PackInstallError("pin_mismatch", f"Selected pack {path.name} has an invalid PIN; restore its provenance before retrying.") from exc
    return manifest, {
        "id": path.name, "canonical_root": str(destination or path), "schema_version": 3,
        "pack_api": manifest.get("pack_api"), "dependencies": manifest.get("dependencies", {}),
        "origin": pin.get("origin", "folder"), "source": pin.get("source", path.as_uri()),
        "commit": pin.get("commit"), "installed_digest": pin.get("digest"),
        "observed_digest": pack_digest(path),
    }


def _compose_resulting_facts(facts: Mapping[str, Mapping[str, Any]], paths: Mapping[str, Path], *,
                             selected_roots: tuple[Path, ...] = (), core_root: Path | None = None,
                             candidate_root: Path | None = None, candidate_ids: frozenset[str] = frozenset(),
                             python_packages: Mapping[str, str] | None = None,
                             release_pins: Mapping[str, PinFacts] | None = None
                             ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    """Complete dependency facts for every resulting pack under transaction custody.

    ``facts`` already contains every candidate in the resulting collection. We
    read only missing dependency IDs from explicitly configured external roots
    and the bundled core root, recursively following those selected manifests.
    """
    core_root = (core_root or _BUNDLED_CORE_ROOT).expanduser().resolve()
    roots = list(dict.fromkeys((*[Path(root).expanduser().resolve() for root in selected_roots], core_root)))
    result = {key: dict(value) for key, value in facts.items()}
    def valid_id(value: object) -> bool:
        return isinstance(value, str) and bool(_ID.fullmatch(value))

    def selected_identity(path: Path) -> tuple[int, int, int, int]:
        root_info = path.parent.stat(follow_symlinks=False)
        pack_info = path.stat(follow_symlinks=False)
        return root_info.st_dev, root_info.st_ino, pack_info.st_dev, pack_info.st_ino

    for key, item in result.items():
        if not valid_id(key) or not isinstance(item, Mapping) or item.get("id", key) != key:
            raise PackInstallError("invalid_manifest", "Selected dependency facts must use canonical pack IDs.")
        declared = item.get("dependencies", {})
        if not isinstance(declared, Mapping):
            raise PackInstallError("invalid_manifest", f"Pack {key} has malformed dependency facts.")
        deps = declared.get("packs", ())
        if not isinstance(deps, (list, tuple)) or any(not valid_id(dep) for dep in deps):
            raise PackInstallError("invalid_manifest", f"Pack {key} has a noncanonical dependency ID.")
    # Derive the selected collection portion from the held candidate paths so
    # a caller cannot accidentally omit a retained pack from policy validation.
    for pack_id, path in paths.items():
        if pack_id != "personal" and pack_id not in result:
            _manifest, result[pack_id] = _facts(path)
            declared = result[pack_id].get("dependencies", {})
            deps = declared.get("packs", ()) if isinstance(declared, Mapping) else ()
            if not isinstance(declared, Mapping) or not isinstance(deps, (list, tuple)) or any(not valid_id(dep) for dep in deps):
                raise PackInstallError("invalid_manifest", f"Pack {pack_id} has a noncanonical dependency ID.")
    pending: list[str] = []
    for item in result.values():
        dependencies = item.get("dependencies", {})
        declared = dependencies.get("packs", ()) if isinstance(dependencies, Mapping) else ()
        if isinstance(declared, (list, tuple)):
            pending.extend(dep for dep in declared if isinstance(dep, str) and dep)
    external_facts: dict[str, tuple[Path, dict[str, Any], dict[str, Any]]] = {}
    # Scan each explicitly selected root as a complete inventory. This makes
    # collisions independent of lookup order and binds all selected facts to
    # their physical roots before dependency resolution.
    root_ids: dict[str, Path] = {}
    for selected_root in roots:
        if not selected_root.is_dir():
            continue
        for candidate in sorted(selected_root.iterdir()):
            if (not valid_id(candidate.name) or candidate.is_symlink() or not candidate.is_dir()
                    or (candidate / "pack.yaml").is_symlink() or not (candidate / "pack.yaml").is_file()):
                continue
            if not candidate.resolve().is_relative_to(selected_root):
                raise PackInstallError("unsafe_path", f"Selected candidate {candidate.name} escapes its configured root.")
            selected_fact = result.get(candidate.name)
            if (selected_fact is not None and selected_fact.get("canonical_root")
                    and Path(str(selected_fact["canonical_root"])).resolve() != candidate.resolve()):
                raise PackInstallError("duplicate_id", f"Selected inventories contain duplicate pack ID {candidate.name}.")
            previous = root_ids.get(candidate.name)
            if previous is not None and previous.resolve() != candidate.resolve():
                raise PackInstallError("duplicate_id", f"Selected roots contain duplicate pack ID {candidate.name}.")
            root_ids[candidate.name] = candidate
            selected_fact = result.get(candidate.name)
            if selected_fact is not None and selected_fact.get("canonical_root") == str(candidate.resolve()):
                current_manifest, current_fact = _facts(candidate)
                if candidate.resolve().is_relative_to(core_root):
                    current_fact["origin"] = "core"
                if (current_fact != {key: selected_fact.get(key) for key in current_fact}
                        or selected_fact.get("_selection_identity") != selected_identity(candidate)):
                    raise PackInstallError("selected_snapshot_changed", f"Selected dependency {candidate.name} changed during this transaction; retry.")
                if not candidate.resolve().is_relative_to(core_root):
                    external_facts[candidate.name] = (candidate, current_manifest, current_fact)

    for pack_id, item in result.items():
        if pack_id in paths:
            continue
        if pack_id in candidate_ids:
            expected_path = (candidate_root / pack_id).resolve() if candidate_root is not None else None
            if not isinstance(item.get("canonical_root"), str) or Path(item["canonical_root"]).resolve() != expected_path:
                raise PackInstallError("invalid_manifest", f"Staged facts for {pack_id} do not match the transaction candidate root.")
            continue
        candidate = root_ids.get(pack_id)
        canonical_root = item.get("canonical_root")
        if (candidate is None or not isinstance(canonical_root, str)
                or Path(canonical_root).resolve() != candidate.resolve()):
            raise PackInstallError("missing_dep", f"Selected facts for {pack_id} have no admitted root in this composition.")

    visited: set[str] = set(result)
    while pending:
        pack_id = pending.pop()
        if pack_id in visited:
            continue
        visited.add(pack_id)
        path = root_ids.get(pack_id)
        if path is None:
            continue
        _manifest, item = _facts(path)
        resolved = path.resolve()
        if resolved.is_relative_to(core_root):
            item["origin"] = "core"
        item["_selection_identity"] = selected_identity(path)
        dependencies = item.get("dependencies", {})
        declared = dependencies.get("packs", ()) if isinstance(dependencies, Mapping) else ()
        if not isinstance(dependencies, Mapping) or not isinstance(declared, (list, tuple)) or any(not valid_id(dep) for dep in declared):
            raise PackInstallError("invalid_manifest", f"Pack {pack_id} has a noncanonical dependency ID.")
        result[pack_id] = item
        if not resolved.is_relative_to(core_root):
            external_facts[pack_id] = (path, _manifest, item)
        dependencies = item.get("dependencies", {})
        declared = dependencies.get("packs", ()) if isinstance(dependencies, Mapping) else ()
        if isinstance(declared, (list, tuple)):
            pending.extend(dep for dep in declared if isinstance(dep, str) and dep and dep not in visited)

    # Core public API names are a separate import-policy fact. Their presence
    # does not depend on the selected manifest's origin label.
    admitted_core_ids = set()
    for path in core_root.iterdir():
        if (not valid_id(path.name) or not path.is_dir() or path.is_symlink()
                or (path / "api.py").is_symlink() or not (path / "api.py").is_file()
                or (path / "pack.yaml").is_symlink() or not (path / "pack.yaml").is_file()):
            continue
        try:
            validate_canonical_pack(path, expected_pack_id=path.name)
        except (OSError, ValueError):
            continue
        admitted_core_ids.add(path.name)
    core_apis = {path.name: f"astrid.packs.{path.name}.api" for path in core_root.iterdir()
                 if path.name in admitted_core_ids and path.is_dir() and not path.is_symlink()
                 and (path / "api.py").is_file()}

    # Admit each selected external dependency through the same compatibility
    # policy as host inventory, with the caller's frozen Python and pin facts.
    if external_facts:
        package_snapshot = dict(python_packages or {})
        pin_snapshot = dict(release_pins or {})
        contract = ImportContract(facade_exports=frozenset(pack_api.__all__),
                                  facade_version=pack_api.VERSION, sdk_names=frozenset(sdk.__all__),
                                  core_pack_apis=core_apis)
        for pack_id, (path, manifest, item) in external_facts.items():
            if item.get("installed_digest") and item.get("installed_digest") != item.get("observed_digest"):
                raise PackInstallError("pin_mismatch", f"Selected dependency {pack_id} no longer matches its installed PIN.")
            checked = validate_pack(mode="inventory", manifest=manifest, candidate=item, selected=result,
                                    core_api=pack_api.VERSION, release_pins=pin_snapshot,
                                    python_packages=package_snapshot,
                                    import_violations=check_pack_imports(path, contract=contract, manifest=manifest))
            if not checked["ok"]:
                raise PackInstallError(checked["code"], checked["reason"], compatibility=checked)
    return result, core_apis


def _verify_external_root_digests(facts: Mapping[str, Mapping[str, Any]],
                                  paths: Mapping[str, Path]) -> None:
    """Verify external roots still match the facts admitted for publication."""
    for pack_id, item in facts.items():
        if (pack_id in paths or item.get("origin") == "core"
                or "_selection_identity" not in item):
            continue
        canonical_root = item.get("canonical_root")
        expected_digest = item.get("observed_digest")
        if not isinstance(canonical_root, str) or not isinstance(expected_digest, str):
            raise PackInstallError("selected_snapshot_changed",
                                   f"Selected dependency {pack_id} has no admitted external-root digest.")
        try:
            current_digest = pack_digest(Path(canonical_root))
        except (OSError, ValueError) as exc:
            raise PackInstallError("selected_snapshot_changed",
                                   f"Selected dependency {pack_id} changed during this transaction; retry.") from exc
        if current_digest != expected_digest:
            raise PackInstallError("selected_snapshot_changed",
                                   f"Selected dependency {pack_id} changed during this transaction; retry.")


def _verify_extension_admission(sources: Mapping[Path, str]) -> None:
    """Keep parsed metadata bound to the source bytes checked before consent."""
    for path, digest in sources.items():
        if pack_digest(path) != digest:
            raise PackInstallError("pin_mismatch",
                                   f"Extension admission source {path.name} changed; retry the transaction.")


def _extension_admission_inventory(facts: Mapping[str, Mapping[str, Any]],
                                   paths: Mapping[str, Path], *, core_root: Path
                                   ) -> tuple[dict[str, tuple[Path, dict[str, Any]]], dict[str, Path], dict[Path, str]]:
    """Read explicit roots and seal even packs that have no sidecars yet."""
    roots = {pack_id: Path(item["canonical_root"]) for pack_id, item in facts.items()
             if pack_id in paths or Path(item["canonical_root"]).resolve().parent != core_root}
    roots.update(paths)
    packs = {}
    # Personal bytes are carried unchanged, but their metadata is quarantined
    # at use rather than becoming a gate on unrelated collection transactions.
    sources = {path: pack_digest(path) for path in paths.values()}
    for pack_id, path in sorted(roots.items()):
        if pack_id == "personal":
            continue
        manifest, item = _facts(path)
        packs[pack_id] = (path, manifest)
        sources[path] = item["observed_digest"]
    # Point ownership is not public-Python-API ownership: generation has
    # points but no api.py. Only points enter from canonical bundled roots;
    # the registry distinguishes core exemptions from ordinary bundled owners.
    core_points = {}
    for pack_id, path in _paths(core_root).items():
        if pack_id != "personal" and (path / "extensions" / "points").is_dir():
            _manifest, item = _facts(path)
            core_points[pack_id] = path
            sources[path] = item["observed_digest"]
    return packs, core_points, sources


def _extension_problem_signature(problem: Any, roots: Mapping[str, Path]
                                 ) -> tuple[str, str | None, str, str, str]:
    """Give a metadata result a stable pack-relative identity and diagnostic."""
    labels = {str(path): pack_id for pack_id, path in roots.items()}
    # SDK sidecars use the same fixed-depth points/contributions layout.
    labels.setdefault(str(problem.path.parent.parent.parent), problem.id.split(".", 1)[0])

    def relative(text: str) -> str:
        for path in sorted(labels, key=len, reverse=True):
            text = text.replace(path, labels[path])
        return text

    error = relative(problem.error)
    if error.startswith("unknown point "):
        # Adding an unrelated point changes the suggestion list, not this result.
        error = error.partition("; known points:")[0]
    path = Path(relative(str(problem.path))).as_posix()
    return problem.id, problem.point, path, error, relative(problem.fix)


def _validate_staged_extensions(facts: Mapping[str, Mapping[str, Any]],
                                paths: Mapping[str, Path], *, core_root: Path,
                                before_paths: Mapping[str, Path], changed_ids: frozenset[str]
                                ) -> dict[Path, str]:
    """Refuse new/worsened results, retaining unchanged legacy quarantines."""
    from astrid.pack_validation import parse_staged_candidate

    packs, core_points, sources = _extension_admission_inventory(facts, paths, core_root=core_root)
    roots = {**core_points, **{pack_id: value[0] for pack_id, value in packs.items()}}
    problems = [_extension_problem_signature(problem, roots)
                for problem in parse_staged_candidate(packs, core_points=core_points)]
    if problems:
        # Use the held pre-transaction collection and the same admitted external
        # roots, never discovery. Candidate-only packs must not enter this view.
        external = {pack_id: item for pack_id, item in facts.items() if pack_id not in paths}
        previous, previous_core, previous_sources = _extension_admission_inventory(
            external, before_paths, core_root=core_root)
        previous_roots = {**previous_core, **{pack_id: value[0] for pack_id, value in previous.items()}}
        previous_problems = {_extension_problem_signature(problem, previous_roots)
                             for problem in parse_staged_candidate(previous, core_points=previous_core)}
        unchanged = {pack_id for pack_id in (paths.keys() & before_paths.keys()) - changed_ids
                     if sources[paths[pack_id]] == previous_sources[before_paths[pack_id]]}
        problems = [problem for problem in problems
                    if problem[2].split("/", 1)[0] not in unchanged or problem not in previous_problems]
        # The prior result is part of admission evidence too: do not exempt a
        # problem using old bytes that change while consent/build is in flight.
        _verify_extension_admission(sources)
        sources.update(previous_sources)
    if problems:
        detail = "\n".join(f"{identity} ({path}): {error}; {fix}"
                           for identity, _point, path, error, fix in problems)
        raise PackInstallError("invalid_extension", detail)
    _verify_extension_admission(sources)
    return sources


def _retained_collection_bytes(root: Path, changed: frozenset[str]) -> dict[str, tuple[str, str]]:
    """Digest every live collection entry a transaction carries over unchanged.

    That is everything except the ids the transaction itself installs, removes
    or restores, the commit record and the single-pack lock: retained packs,
    the personal pack and any other user bytes in the collection.
    """
    result: dict[str, tuple[str, str]] = {}
    if not root.is_dir():
        return result
    for top in sorted(root.iterdir()):
        if top.name in changed or top.name in {_STATE, _ATTEMPTS_SIDECAR, ".install.lock"}:
            continue
        nested = sorted(top.rglob("*")) if top.is_dir() and not top.is_symlink() else []
        for path in (top, *nested):
            key = path.relative_to(root).as_posix()
            if path.is_symlink():
                result[key] = ("link", os.readlink(path))
            elif path.is_dir():
                result[key] = ("dir", "")
            elif path.is_file():
                result[key] = ("file", hashlib.sha256(path.read_bytes()).hexdigest())
            else:
                result[key] = ("special", "")
    return result


def _verify_retained_collection(live: Path, changed: frozenset[str],
                                copied: Mapping[str, tuple[str, str]]) -> None:
    """Refuse when live bytes the candidate copied changed after the copy (LB-TXN r1 #1)."""
    try:
        current = _retained_collection_bytes(live, changed)
    except OSError as exc:
        raise PackInstallError("collection_changed",
                               "The pack collection changed during this transaction; nothing was committed. Retry.") from exc
    if current != copied:
        changed_paths = sorted(set(current) ^ set(copied) | {k for k in set(current) & set(copied) if current[k] != copied[k]})
        raise PackInstallError(
            "collection_changed",
            "The pack collection changed during this transaction (" + ", ".join(changed_paths[:5])
            + ("" if len(changed_paths) <= 5 else ", ...") + "); nothing was committed. Retry.")


def _verify_absent_paths(root: Path, pack_ids: frozenset[str]) -> None:
    """An absence receipt binds the named entry, not the presence of its PIN."""
    for pack_id in sorted(pack_ids):
        try:
            (root / pack_id).lstat()
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise PackInstallError("rollback_conflict", f"Cannot prove that removed pack {pack_id} is still absent.") from exc
        raise PackInstallError("rollback_conflict", f"Removed pack {pack_id} has a newly present path; its user bytes were preserved.")


def _publish_and_verify_external_roots(candidate: Path, root: Path, facts: Mapping[str, Mapping[str, Any]],
                                       paths: Mapping[str, Path], retired: Path, transaction_id: str,
                                       revision: int,
                                       carried_ids: frozenset[str] | None = None,
                                       carried: Mapping[str, tuple[str, str]] | None = None,
                                       preserve: list[Path] | None = None,
                                       expected_absent: frozenset[str] = frozenset()) -> None:
    """Publish, then restore the prior generation if an external root raced the exchange.

    With ``carried`` (the retained bytes the candidate copied), the generation
    that was live until now (``candidate`` names it after the exchange) is
    re-checked: a write that landed in it between the last pre-swap check and
    the exchange would otherwise be retired with it. Any refusal exchanges the
    prior generation back. The generation discarded by that swap-back is
    checked too (LB-TXN r2 R2-1): if any of its bytes differ from what this
    transaction published, a write landed in it after the exchange, so it is
    kept at ``<retired>/refused-<tx>`` and named in the error, not deleted.
    If it cannot be moved it stays at ``candidate`` and is appended to
    ``preserve`` so the caller's cleanup leaves it in place.
    """
    # Recovery of a removed default may only replace an absent named path.
    # Capture ALL published bytes (no pack id excluded): if swap-back is
    # needed, the discarded-generation check must see a late user write
    # anywhere in it, including inside a pack this transaction installed,
    # removed or restored -- a retained-only comparison cannot see those.
    published_bytes = _retained_collection_bytes(candidate, frozenset())
    _verify_absent_paths(root, expected_absent)
    _publish_collection(candidate, root)
    try:
        # The exchanged directory is the exact generation that was live until
        # publication. This closes a write racing the last pre-exchange check.
        _verify_absent_paths(candidate, expected_absent)
        _verify_external_root_digests(facts, paths)
        if carried is not None:
            _verify_retained_collection(candidate, carried_ids or frozenset(), carried)
    except PackInstallError as refused:
        try:
            # candidate now names the prior complete generation. Exchanging it
            # back restores collection bytes and admission records atomically.
            _publish_collection(candidate, root, restore=True)
        except (OSError, PackInstallError) as exc:
            # The new generation stays live; the prior one (holding any write
            # that triggered this swap-back) is still at candidate.
            raise GroupCommitError(transaction_id, revision, late_write_root=candidate) from exc
        kept = _keep_discarded_generation_if_written(
            candidate, retired, transaction_id, frozenset(), published_bytes)
        if kept == candidate and preserve is not None:
            preserve.append(candidate)
        try:
            _sync_directory(retired)
            _sync_directory(root.parent)
        except OSError as exc:
            raise GroupCommitError(transaction_id, revision, retained_root=kept) from exc
        if kept is not None:
            raise PackInstallError(
                refused.code,
                f"{refused} The generation this transaction briefly published also changed after publication;"
                f" it was kept at {kept} (not deleted) so that write can be recovered.") from refused
        raise


def _keep_discarded_generation_if_written(candidate: Path, retired: Path, transaction_id: str,
                                          carried_ids: frozenset[str] | None,
                                          carried: Mapping[str, tuple[str, str]] | None) -> Path | None:
    """Move the swapped-out new generation aside when it no longer matches what was published.

    The caller passes the full published snapshot (no pack id excluded), so
    a write anywhere in the discarded generation -- including inside a pack
    the transaction itself installed, removed or restored -- keeps it. An
    unreadable generation is kept, never deleted unchecked.
    """
    if carried is None:
        return None
    try:
        if _retained_collection_bytes(candidate, carried_ids or frozenset()) == carried:
            return None
    except OSError:
        pass
    kept = retired / ("refused-" + transaction_id)
    try:
        os.rename(candidate, kept)
    except OSError:
        return candidate  # Could not move it; it stays (and is named) at candidate.
    return kept


def _artifact_metadata(request: Mapping[str, Any], artifact: Mapping[str, Any],
                       committed_revision: int) -> dict[str, bytes]:
    """Encode the frozen browser records owned by this group publication."""
    manifest = _json(artifact)
    record = {"version": 1, "packId": request["pack_id"], "sourceDigest": request["source_digest"],
              "digest": artifact["digest"], "artifactManifestDigest": hashlib.sha256(manifest).hexdigest(),
              "committedRevision": committed_revision, "transactionId": request["transaction_id"]}
    return {f'{request["source_digest"]}.artifact-manifest.json': manifest,
            "admission.json": _json(record)}


def _verify_artifacts(request: Mapping[str, Any], result: Mapping[str, Any], *,
                      committed_revision: int | None = None) -> dict[str, Any] | None:
    try:
        return _verify_artifact_bytes(request, result, committed_revision=committed_revision)
    except PackInstallError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise PackInstallError("incomplete_artifacts", "Artifact file or manifest is missing/invalid; rebuild the private stage.") from exc


def _verify_artifact_bytes(request: Mapping[str, Any], result: Mapping[str, Any], *,
                           committed_revision: int | None = None) -> dict[str, Any] | None:
    """Independently verify the frozen builder output before admission."""
    def refuse(code: str = "incomplete_artifacts") -> None:
        raise PackInstallError(code, "Build output failed admission; rebuild with the release-pinned toolchain.")

    if (not isinstance(result, Mapping) or type(result.get("version")) is not int or result.get("version") != 1
            or result.get("pack_id") != request["pack_id"] or type(result.get("ok")) is not bool):
        refuse()
    if not result["ok"]:
        code = result.get("code")
        allowed = {"invalid_request", "tool_mismatch", "compile_failed", "unsafe_import", "unsafe_output",
                   "hash_mismatch", "incomplete_artifacts", "io_failed"}
        refuse(code if code in allowed else "incomplete_artifacts")
    if set(result) != {"version", "ok", "pack_id", "source_digest", "artifact_manifest"}:
        refuse()
    if result.get("source_digest") != request["source_digest"]:
        refuse("hash_mismatch")
    artifact = result.get("artifact_manifest")
    if request["entry"] is None and request["extension_manifest"] is None:
        if artifact is not None:
            refuse()
        build_root = Path(request["stage_root"]) / ".build"
        # Only the transaction's own definitions record may sit in a pack that
        # declares no browser build.
        if (build_root.exists() or build_root.is_symlink()) and any(
                relative != "definitions.json" for relative, _ in _tree(build_root)):
            refuse()
        return None
    if not isinstance(artifact, dict) or set(artifact) != {
            "version", "packId", "sourceDigest", "digest", "graphIndexDigest", "toolchainDigest",
            "entry", "extensionManifest", "sharedModules", "files"}:
        refuse()
    if (type(artifact["version"]) is not int or artifact["version"] != 1 or artifact["packId"] != request["pack_id"]
            or artifact["sourceDigest"] != request["source_digest"] or artifact["entry"] != "index.js"
            or artifact["toolchainDigest"] != request["toolchain"].get("lock_sha256")
            or artifact["sharedModules"] != request["toolchain"].get("shared_modules")
            or artifact["extensionManifest"] != request["extension_manifest"]):
        refuse("hash_mismatch")
    files = artifact["files"]
    if not isinstance(files, list) or not files:
        refuse()
    root = Path(request["stage_root"])
    source_digest = request["source_digest"]
    seen: set[str] = set()
    graph = []
    entry_bytes = None
    mimes = {".js": "text/javascript", ".css": "text/css", ".png": "image/png", ".jpg": "image/jpeg",
             ".jpeg": "image/jpeg", ".svg": "image/svg+xml", ".webp": "image/webp", ".gif": "image/gif",
             ".woff": "font/woff", ".woff2": "font/woff2"}
    names = []
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "disk", "sha256", "size", "mime"}:
            refuse()
        name = item["path"]
        if not isinstance(name, str):
            refuse("unsafe_output")
        _relative(name)
        if any(c in name for c in "?#") or name.casefold() in seen:
            refuse("unsafe_output")
        seen.add(name.casefold())
        names.append(name)
        disk = f".build/{source_digest}.js" if name == "index.js" else f".build/{source_digest}/{name}"
        expected_mime = mimes.get(Path(name).suffix.lower())
        if item["disk"] != disk or expected_mime is None or item["mime"] != expected_mime:
            refuse("unsafe_output")
        path = root / disk
        # Audit every component: resolve() alone could hide an internal symlink.
        _directory(path.parent)
        if not stat.S_ISREG(path.lstat().st_mode):
            refuse("unsafe_output")
        data = path.read_bytes()
        if (type(item["size"]) is not int or item["size"] != len(data)
                or item["sha256"] != hashlib.sha256(data).hexdigest()):
            refuse("hash_mismatch")
        if name == "index.js":
            entry_bytes = data
            if item["sha256"] != artifact["digest"]:
                refuse("hash_mismatch")
        else:
            graph.append({"logical_path": name, "sha256": item["sha256"], "size": len(data), "mime": item["mime"]})
    if names != sorted(names) or entry_bytes is None:
        refuse()
    graph_digest = hashlib.sha256(_json(sorted(graph, key=lambda item: item["logical_path"]))).hexdigest()
    if (graph_digest != artifact["graphIndexDigest"]
            or not entry_bytes.startswith(f"/* astrid-graph-index-sha256:{graph_digest} */\n".encode())):
        refuse("hash_mismatch")
    # Builder output must be exactly the enumerated source-addressed set. Only
    # the transaction may add metadata, checked byte-for-byte once staged.
    physical = {relative for relative, _ in _tree(root / ".build")}
    expected = {item["disk"][len(".build/"):] for item in files}
    if committed_revision is not None:
        if "definitions.json" in physical:
            expected.add("definitions.json")  # bound separately by admissions[pack_id].definitionsDigest
        for name, encoded in _artifact_metadata(request, artifact, committed_revision).items():
            if (root / ".build" / name).read_bytes() != encoded:
                raise PackInstallError("hash_mismatch", f"Staged browser metadata .build/{name} changed; retry the group build.")
            expected.add(name)
    if physical != expected:
        refuse("incomplete_artifacts")
    return {"packId": request["pack_id"], "sourceDigest": source_digest, "digest": artifact["digest"],
            "artifactManifestDigest": hashlib.sha256(_json(artifact)).hexdigest(), "artifact_manifest": artifact}


def _retained_build_records(root: Path, admissions: Mapping[str, Any], group_revision: int):
    """Recheck retained bytes against their original committed admission facts.

    This is a verification projection, never a new builder call or tool policy.
    Retained source edits remain allowed by inventory validation; their browser
    artifacts must still match the previously admitted source/build identity.
    """
    records = []
    for pack_id, admission in sorted(admissions.items()):
        try:
            if not isinstance(admission, dict):
                raise ValueError("retained admission is not an object")
            if not _ID.fullmatch(pack_id) or not (root / pack_id / "pack.yaml").is_file():
                raise ValueError("invalid retained pack identity")
            _tree(root / pack_id / ".build")
            recorded = admission.get("definitionsDigest")
            if recorded is not None:
                definitions_path = root / pack_id / ".build" / "definitions.json"
                if (not definitions_path.is_file() or definitions_path.is_symlink()
                        or hashlib.sha256(definitions_path.read_bytes()).hexdigest() != recorded):
                    raise ValueError("retained definitions record differs from its admission")
            if "artifact_manifest" not in admission:
                # A pack with no browser build is admitted only through its definitions record.
                if recorded is None:
                    raise ValueError("retained admission has neither a browser artifact nor a definitions record")
                continue
            admission = {key: value for key, value in admission.items() if key != "definitionsDigest"}
            artifact = admission["artifact_manifest"]
            # The existing durable group summary binds the original admission
            # epoch; the per-pack record cannot choose a different history.
            revision, tx = admission["committedRevision"], admission["transactionId"]
            source_digest = admission["sourceDigest"]
            if (type(revision) is not int or not 1 <= revision <= group_revision
                    or not isinstance(tx, str) or len(tx) != 32 or any(c not in "0123456789abcdef" for c in tx)
                    or not isinstance(source_digest, str) or len(source_digest) != 64
                    or any(c not in "0123456789abcdef" for c in source_digest)):
                raise ValueError("invalid retained admission identity")
            # .build is intentionally excluded from pack_digest, so bind the
            # held browser admission back to the source tree it originally
            # named before trusting its artifact bytes.
            if pack_digest(root / pack_id) != source_digest:
                raise ValueError("retained source digest differs from its admission")
            request = {"version": 1, "pack_id": pack_id, "transaction_id": tx,
                       "stage_root": str(root / pack_id), "source_digest": source_digest,
                       "entry": artifact["entry"], "extension_manifest": artifact["extensionManifest"],
                       "toolchain": {"lock_sha256": artifact["toolchainDigest"],
                                     "shared_modules": artifact["sharedModules"]}}
            result = {"version": 1, "ok": True, "pack_id": pack_id,
                      "source_digest": source_digest, "artifact_manifest": artifact}
            verified = _verify_artifacts(request, result, committed_revision=revision)
            if {**verified, "committedRevision": revision, "transactionId": tx} != admission:
                raise ValueError("retained admission summary differs from verified files")
            records.append((request, result, revision))
        except (OSError, ValueError, TypeError, KeyError, PackInstallError) as exc:
            raise PackInstallError("incomplete_artifacts", f"Retained browser admission for {pack_id} is invalid; explicitly rebuild that pack before updating the group.") from exc
    return records


def _verify_admitted_pins(root: Path, bindings: Mapping[str, Mapping[str, Any]],
                          admissions: Mapping[str, Any]) -> None:
    """Verify per-pack PINs against the independently committed collection."""
    for pack_id, expected in bindings.items():
        try:
            if pack_id not in admissions:
                raise ValueError("PIN binding has no canonical admission")
            if read_pin(root / pack_id / "PIN") != expected:
                raise ValueError("PIN differs from its admission")
        except (OSError, ValueError) as exc:
            raise PackInstallError("pin_mismatch", f"Pack {pack_id} PIN differs from its canonical admission.") from exc


def _refresh(root: Path, pending: Mapping[str, Any] | None, refresh: Refresh | None) -> bool:
    """Notify the host about one committed outbox entry; never under custody.

    The caller must NOT hold this collection's exclusive custody: the host's
    acknowledgment path reads the committed group (often from another thread
    or process), and a shared reader must be able to take the lock. The
    acknowledgment is recorded under a short exclusive section and only when
    the committed outbox still names this transaction and revision; a newer
    commit supersedes it and stays pending.
    """
    if pending is None:
        return False
    if refresh is None:
        return True
    try:
        ack = refresh(transaction_id=pending["transaction_id"], committed_revision=pending["revision"],
                      changed_ids=tuple(pending["changed_ids"]))
    except Exception:  # noqa: BLE001 - arbitrary host notification failure is retryable after commit
        # Notification/acknowledgment failure cannot turn a committed install
        # into a rollback. The committed outbox remains retryable and idempotent.
        return True
    if (not isinstance(ack, Mapping) or type(ack.get("version")) is not int or ack.get("version") != 1 or ack.get("accepted") is not True
            or type(ack.get("revision")) is not int or ack["revision"] != pending["revision"]
            or not isinstance(ack.get("reason"), str)):
        return True
    with group_read_lock(root, exclusive=True):
        current = _state(root)
        if current["refresh"] is None:
            return False
        if current["refresh"] != dict(pending):
            # A later commit carried these ids forward; its own outbox is pending.
            return True
        current["refresh"] = None
        _write_state(root, current)
        return False


def refresh_pending(*, packs_root: str | Path) -> bool:
    """True when a committed outbox entry still awaits a host acknowledgment."""
    root = Path(packs_root).expanduser()
    if not (root.parent / ("." + root.name + ".transaction.lock")).exists() and not (root / _STATE).exists():
        return False
    with group_read_lock(root, exclusive=_exchange_journal(root).exists()):
        return _state(root)["refresh"] is not None


def retry_refresh(*, packs_root: str | Path, refresh: Refresh) -> bool:
    """Recover durability then retry the latest committed notification.

    Return True when notification is still pending. Superseding revisions
    describe the entire current inventory; a delayed ack cannot clear a newer one.
    """
    root = _root(packs_root)
    with group_read_lock(root, exclusive=True):
        state = _state(root)
        if state["revision"]:
            _sync_tree(root)
            retired = root.parent / ".astrid-retired"
            if retired.exists():
                _sync_directory(retired)
            _sync_directory(root.parent)
        pending = dict(state["refresh"]) if state["refresh"] is not None else None
    # Custody is released: the host may read the committed group while it acknowledges.
    return _refresh(root, pending, refresh)


def _running_interpreter_environment(packages: Mapping[str, str]) -> LockedPythonEnvironment:
    """Declare the caller's interpreter snapshot as a locked metadata index.

    Callers of the group transaction pass the selected interpreter's package
    snapshot (name -> version). The single-pack installer admits requirements
    only from a LockedPythonEnvironment (park g2: names/versions alone carry no
    provenance), so each snapshot entry is bound to the running interpreter's
    installed METADATA file; the installer then re-reads that file in an
    isolated interpreter. An entry with no matching installed distribution is
    simply absent and the requirement fails closed.
    """
    from importlib import metadata as importlib_metadata

    inventory: dict[str, tuple[str, Path]] = {}
    for name, version in packages.items():
        try:
            dist = importlib_metadata.distribution(name)
        except importlib_metadata.PackageNotFoundError:
            continue
        info = getattr(dist, "_path", None)
        if dist.version != version or info is None or not (Path(info) / "METADATA").is_file():
            continue
        inventory[str(name)] = (str(version), (Path(info) / "METADATA").resolve())
    return LockedPythonEnvironment(interpreter=Path(sys.executable).resolve(), inventory=inventory)


_TRANSACTION_IDENTITY_FIELDS = frozenset({"transactionId", "committedRevision"})


def _same_tree_bytes(left: Path, right: Path) -> bool:
    """Byte equality of two pack trees (paths, file bytes, symlink targets).

    The build admission record ``.build/admission.json`` names the transaction
    that admitted it; it is compared with ``transactionId`` and
    ``committedRevision`` ignored, so identical sources and build outputs are
    equal across transactions (LB-TXN r1 finding 2). Every other byte,
    including the artifact manifest, is compared exactly.
    """
    if not left.is_dir() or not right.is_dir():
        return False

    def entries(root: Path) -> dict[str, tuple[str, bytes | str | None]]:
        result: dict[str, tuple[str, bytes | str | None]] = {}
        for path in root.rglob("*"):
            key = path.relative_to(root).as_posix()
            if path.is_symlink():
                result[key] = ("link", os.readlink(path))
            elif path.is_dir():
                result[key] = ("dir", None)
            else:
                data = path.read_bytes()
                if key == ".build/admission.json":
                    try:
                        record = json.loads(data)
                    except ValueError:
                        record = None
                    if isinstance(record, dict):
                        result[key] = ("admission", _json({name: value for name, value in record.items()
                                                           if name not in _TRANSACTION_IDENTITY_FIELDS}))
                        continue
                result[key] = ("file", data)
        return result

    return entries(left) == entries(right)


_ATTEMPT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{7,63}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_TRANSACTION_ID = re.compile(r"[0-9a-f]{32}\Z")
_ATTEMPT_LIMIT = 256
_CHOICE_REQUIRED = frozenset({"attempt_id", "revision", "confirmed", "declined"})
_ATTEMPT_RESULT = {"changed_ids": 1, "pack_ids": 1, "confirmed": 1, "declined": 1, "skipped": 3, "soft_cycles": 2}


def _valid_attempts(attempts: Any) -> bool:
    """Shape of the committed attempt records carried in the group state."""
    if not isinstance(attempts, dict) or len(attempts) > _ATTEMPT_LIMIT:
        return False
    for attempt_id, record in attempts.items():
        if (not isinstance(attempt_id, str) or not _ATTEMPT_ID.fullmatch(attempt_id)
                or not isinstance(record, dict)
                or set(record) != {"request_digest", "transaction_id", "revision", "result"}
                or not isinstance(record["request_digest"], str) or not _DIGEST.fullmatch(record["request_digest"])
                or not isinstance(record["transaction_id"], str) or not _TRANSACTION_ID.fullmatch(record["transaction_id"])
                or type(record["revision"]) is not int or record["revision"] < 1
                or not isinstance(record["result"], dict) or set(record["result"]) != set(_ATTEMPT_RESULT)):
            return False
        for name, width in _ATTEMPT_RESULT.items():
            rows = record["result"][name]
            if not isinstance(rows, list):
                return False
            for row in rows:
                items = row if width > 1 else [row]
                if (width > 1 and (not isinstance(row, list) or len(row) != width)) or any(
                        not isinstance(item, str) for item in items):
                    return False
    return True


class _AttemptReplay(Exception):
    """An identical attempt already committed. Raised under custody, answered after release."""

    def __init__(self, record: Mapping[str, Any], pending: Mapping[str, Any] | None, paths: Mapping[str, Path]):
        super().__init__("companion attempt already committed")
        self.record = record
        self.pending = pending
        self.paths = paths


def _companion_choice(value: Any) -> dict[str, Any]:
    """Freeze one confirmation: the attempt, the preview it was taken from and every decision."""
    if (not isinstance(value, Mapping) or set(value) - _CHOICE_REQUIRED - {"group_revision", "review", "restored"}
            or _CHOICE_REQUIRED - set(value)):
        raise PackInstallError(
            "invalid_request", "A companion selection names attempt_id, revision, confirmed and declined (and optionally group_revision and restored).")
    attempt, revision, group_revision = value["attempt_id"], value["revision"], value.get("group_revision")
    if (not isinstance(attempt, str) or not _ATTEMPT_ID.fullmatch(attempt)
            or not isinstance(revision, str) or not _SHA.fullmatch(revision)
            or (group_revision is not None and (type(group_revision) is not int or group_revision < 0))):
        raise PackInstallError("invalid_request", "A companion selection needs a valid attempt ID, source revision and group revision.")
    sides: dict[str, dict[str, str]] = {}
    for name in ("confirmed", "declined", *(("restored",) if "restored" in value else ())):
        side = value[name]
        if (not isinstance(side, Mapping) or any(
                not isinstance(pack_id, str) or not _ID.fullmatch(pack_id) or pack_id in {"personal", "core", "astrid"}
                or not isinstance(digest, str) or not _DIGEST.fullmatch(digest) for pack_id, digest in side.items())):
            raise PackInstallError("invalid_request", f"Companion {name} choices map canonical pack IDs to staged digests.")
        sides[name] = {pack_id: side[pack_id] for pack_id in sorted(side)}
    if len({*sides["confirmed"], *sides["declined"], *sides.get("restored", {})}) != sum(map(len, sides.values())):
        raise PackInstallError("invalid_request", "A companion decision must be complete and disjoint: confirmed, declined and restored.")
    choice = {"attempt_id": attempt, "revision": revision, "group_revision": group_revision, **sides}
    if "review" in value:
        if not isinstance(value["review"], str) or not _DIGEST.fullmatch(value["review"]):
            raise PackInstallError("invalid_request", "Invalid management review identity.")
        choice["review"] = value["review"]
    return choice


def _review_digest(source_identity: str, choice: Mapping[str, Any]) -> str:
    return hashlib.sha256(_json({"management_source": source_identity,
                                 "decision": {k: v for k, v in choice.items() if k != "attempt_id"}})).hexdigest()


def reviewed_attempt(root: Path, source_identity: str, companions: Mapping[str, Any]) -> dict[str, Any] | None:
    """Reconcile a lost management reply without resolving a newer release.

    A read miss grants no authority. The writer still checks attempts again
    under exclusive custody and derives source_identity from its own inputs.
    """
    choice = _companion_choice(companions)
    with group_read_lock(root):
        record = _attempts(root, _state(root)).get(choice["attempt_id"])
        if record is None:
            return None
        if record["request_digest"] != _review_digest(source_identity, choice):
            raise PackInstallError("attempt_conflict", "This attempt already committed a different selection.")
        return {"transaction_id": record["transaction_id"], "revision": record["revision"],
                "changed_ids": record["result"]["changed_ids"], "replayed": True}


def _affected_dependents(facts: Mapping[str, PackFacts], changed: set[str]) -> list[str]:
    """Include transitive reverse dependencies, even when they are retained."""
    impacted = set(changed)
    while True:
        more = {name for name, item in facts.items() if name not in impacted
                and impacted.intersection(item.get("dependencies", {}).get("packs", ()))}
        if not more:
            return sorted(impacted - changed)
        impacted.update(more)


def _restorable_companions(selection: Any, *, tombstones: set[str], installed: Mapping[str, Any],
                           pins: Mapping[str, Mapping[str, Any]], source: Any, source_text: str | None,
                           commit: str | None) -> dict[str, str]:
    """Tombstoned approved companions of a selected host that one decision may restore.

    A tombstone keeps a declined or removed companion out of the offer, so it
    cannot be re-selected by the ordinary decision. It is restorable, and only
    by an explicit named restoration, when its pin is exact, from the staged
    source and commit, and it is not installed. Returns child -> host.
    """
    from astrid.core.pack.defaults import _exact_pin

    found: dict[str, str] = {}
    for host, child, reason in selection.skipped:
        pin = pins.get(child)
        if (reason == "removed" and child in tombstones and child not in installed and _exact_pin(pin)
                and source_text and pin["repo"].strip() in {str(source), source_text} and pin["commit"] == commit):
            found.setdefault(child, host)
    return found


def _bind_companions(choice: Mapping[str, Any], *, offered: frozenset[str], restorable: frozenset[str],
                     pins: Mapping[str, Mapping[str, Any]], commit: str | None, group_revision: int) -> None:
    """Refuse a confirmation not taken from exactly this staged offer.

    The decision is complete and disjoint over the offer: every offered
    companion is confirmed or declined, and an id outside the offer is refused.
    A tombstoned companion is accepted only as an explicit restoration of a
    restorable one, never as a confirmation.
    """
    if choice["revision"] != commit or (
            choice["group_revision"] is not None and choice["group_revision"] != group_revision):
        raise PackInstallError("stale_preview", "The companion preview was taken at another source or collection revision; review it again.")
    restored = choice.get("restored", {})
    decided = {**choice["confirmed"], **choice["declined"]}
    unoffered = (set(decided) - offered) | (set(restored) - restorable)
    if unoffered:
        raise PackInstallError(
            "invalid_request", "These ids are not offered companions of the selected release: " + ", ".join(sorted(unoffered)) + ".")
    if offered != set(decided) or any(
            pins[pack_id]["digest"] != digest for pack_id, digest in {**decided, **restored}.items()):
        raise PackInstallError(
            "stale_preview", "The offered companions or their staged identities changed; every one must be confirmed or declined again.")


def _plan_group_companions(*, hosts, paths, core_root, selected, selected_roots,
                           approved_pins, source, source_text, commit, origin,
                           removed, include_bundled, stage_source, bundle=None, declined=frozenset()):
    """Prepare a bounded approved-pin snapshot for the pure soft selector.

    Only the explicitly approved same-source ID list is staged, never a
    directory search for installable packs. The caller holds group custody.
    An approved companion of a bundle is staged from its own source subpath.
    """
    from astrid.core.pack.defaults import _exact_pin, select_default_addons

    requested = tuple(hosts)
    hosts = dict(hosts)
    installed_origins = {}
    seals = {}
    for pack_id, path in paths.items():
        pin = read_pin(path / "PIN") if (path / "PIN").is_file() else {}
        installed_origin = pin.get("origin", "folder")
        # A soft selection must not replace a default from another source.
        installed_origins[pack_id] = (
            "other_source" if installed_origin == "default"
            and pin.get("source", "").split("#", 1)[0] != source_text
            else installed_origin
        )
        if (include_bundled and pack_id not in hosts and pack_id not in removed
                and pack_id != "personal" and installed_origin != "default"):
            manifest, item = _facts(path)
            if manifest.get("default_addons"):
                hosts[pack_id] = manifest
                seals[path] = item["observed_digest"]

    for pack_id, path in _paths(core_root).items():
        if pack_id == "personal" or pack_id in removed:
            continue
        installed_origins.setdefault(pack_id, "core")
        if not include_bundled or pack_id in hosts:
            continue
        try:
            manifest = validate_canonical_pack(path, expected_pack_id=pack_id).definition.to_dict()
        except (OSError, ValueError):
            continue  # Not an admitted canonical bundled host.
        if manifest.get("default_addons"):
            hosts[pack_id] = manifest
            seals[path] = pack_digest(path)

    # Explicitly selected external host facts are checked again by the
    # existing composition/admission path, including the root identity.
    for pack_id, item in selected.items():
        if pack_id in paths or pack_id in hosts or pack_id in removed:
            continue
        raw = item.get("canonical_root")
        if not isinstance(raw, str):
            continue
        path = Path(raw)
        if path.name != pack_id or path.parent not in (*selected_roots, core_root):
            continue
        manifest, actual = _facts(path)
        if actual["observed_digest"] != item.get("observed_digest"):
            raise PackInstallError("selected_snapshot_changed", f"Selected host {pack_id} changed; retry.")
        installed_origins.setdefault(pack_id, "external")
        if manifest.get("default_addons"):
            hosts[pack_id] = manifest
            seals[path] = actual["observed_digest"]

    pins = {}
    for pack_id, pin in approved_pins.items():
        if source_text and _exact_pin(pin) and pin["repo"].strip() in {str(source), source_text}:
            pins[pack_id] = {**pin, "repo": source_text}
        else:
            pins[pack_id] = pin
    staged = {}
    if source_text and commit and any(manifest.get("default_addons") for manifest in hosts.values()):
        for pack_id, pin in sorted(pins.items()):
            if (pack_id in hosts or pack_id in removed or not _exact_pin(pin)
                    or pin["repo"] != source_text or pin["commit"] != commit
                    or (pack_id in installed_origins and not (
                        origin == "default" and installed_origins[pack_id] == "default"))):
                continue
            manifest, facts, _ = stage_source(pack_id, bundle.subpath(pack_id) if bundle is not None else pack_id)
            staged[pack_id] = (manifest, {
                "repo": source_text, "commit": facts["commit"],
                "digest_rule": "pack-tree-v1", "digest": facts["observed_digest"],
            })
    selection = select_default_addons(
        requested=requested, hosts=hosts, approved_pins=pins, staged=staged,
        source=source_text, revision=commit, origin=origin,
        installed_origins=installed_origins, removed=frozenset(removed), disabled=frozenset(declined),
    )
    if declined:
        # An explicit decline is not a policy "disabled" companion.
        selection = replace(selection, skipped=tuple(sorted(
            (host, child, "declined" if child in declined and reason == "disabled" else reason)
            for host, child, reason in selection.skipped)))
    return selection, seals


def _install_group(*, source: str | Path, packs: Mapping[str, str], packs_root: str | Path,
                  python_packages: Mapping[str, str], revision: str | None = None,
                  origin: Literal["user", "default", "folder"] | None = None,
                  expected_digests: Mapping[str, str] | None = None,
                  approved_pins: Mapping[str, Mapping[str, Any]] | None = None,
                  plan_companion_builds: Callable[[Mapping[str, Path]], tuple[Mapping[str, Any], Mapping[str, Any] | None]] | None = None,
                  selected: Mapping[str, PackFacts] | None = None,
                  selected_roots: tuple[str | Path, ...] = (),
                  core_root: str | Path | None = None,
                  release_pins: Mapping[str, PinFacts] | None = None,
                  import_contract: ImportContract | None = None,
                  builds: Mapping[str, Mapping[str, Any]] | None = None,
                  toolchain: Mapping[str, Any] | None = None, remove: tuple[str, ...] = (),
                  intent: Literal["explicit", "defaults", "update", "rollback"] = "explicit",
                  reconcile_defaults: bool = False,
                  bundle: BundleLayout | None = None,
                  companions: Mapping[str, Any] | None = None,
                  refresh: Refresh | None = None,
                  consent: Callable[[Mapping[str, Any]], bool] | None = None,
                  on_prepared: Callable[[Mapping[str, Any]], None] | None = None,
                  boundary: Callable[[str], None] | None = None) -> GroupResult:
    """Validate -> build -> publish a same-source, same-commit dependency group.

    Explicitly named ids are roots; only approved exact soft companions may
    join an explicit/default install. Defaults, updates, and rollbacks
    honor durable removal tombstones; defaults also cannot take over
    user/folder packs. Only an explicit install clears a removal. Dependencies
    are facts from this candidate collection plus explicitly selected host/core facts;
    installation never fetches an undeclared dependency or pack update.
    ``boundary`` is a trusted host observability hook, never pack code.
    ``bundle`` is one resolved one-level source layout: every root must name
    the subpath that layout resolved for its approved ID, and the host is
    staged without the source collection that carries its children.
    All mutation callers must use this orchestration rather than composing
    multiple calls to the single-pack primitive against a live collection.
    ``companions`` is one confirmation of the offered soft companions:
    ``attempt_id``, the source ``revision`` and optional ``group_revision`` of
    the preview, and ``confirmed``/``declined`` maps of every offered ID to its
    staged digest. The attempt ID, request digest and result commit with the
    group state in the one publication: an identical retry replays that
    result, changed input for the ID is refused, and a cancelled or crashed
    attempt records nothing. Declines persist as removal tombstones only in
    that publication.
    """
    root = _root(packs_root)
    packs = dict(packs)
    remove = tuple(remove)
    if (intent not in {"explicit", "defaults", "update", "rollback"}
            or (intent == "defaults" and origin != "default")
            or any(not isinstance(i, str) or not _ID.fullmatch(i) for i in (*packs, *remove))
            or set(packs) & set(remove) or set(remove) & {"personal", "core", "astrid"}):
        raise PackInstallError("invalid_request", "Use disjoint valid install/removal ids and an explicit default origin.")
    for subpath in packs.values():
        _relative(subpath, root_ok=True)
    if bundle is not None:
        if not isinstance(bundle, BundleLayout):
            raise PackInstallError("invalid_request", "A bundle install needs one resolved bundle layout.")
        for pack_id, subpath in packs.items():
            if pack_id not in bundle.pack_ids():
                raise PackInstallError("invalid_request", f"Bundle {bundle.source} has no approved pack {pack_id}.")
            if subpath != bundle.subpath(pack_id):
                raise PackInstallError(
                    "path_mismatch",
                    f"Pack {pack_id} must be staged from {bundle.subpath(pack_id)!r}, the bundle subpath of its approved ID.")
    origin = origin or ("folder" if revision is None else "user")
    # Freeze caller-owned inputs before any external operation.
    builds = json.loads(_json(dict(builds or {})))
    toolchain = json.loads(_json(dict(toolchain or {})))
    expected_digests = dict(expected_digests or {})
    if approved_pins is not None:
        if (not isinstance(approved_pins, Mapping)
                or any(not isinstance(i, str) or not _ID.fullmatch(i)
                       or i in {"personal", "core", "astrid"} or not isinstance(pin, Mapping)
                       for i, pin in approved_pins.items())):
            raise PackInstallError("invalid_pin", "Approved companion pins must use canonical pack IDs and pin records.")
        approved_pins = {i: dict(pin) for i, pin in approved_pins.items()}
    # A default group needs a full commit SHA (ca370d21), even when empty; only a
    # release-manifest reconciliation to an empty default list has no commit (68ccd90e).
    if origin == "default" and (packs or not reconcile_defaults) and (
            not isinstance(revision, str) or not _SHA.fullmatch(revision)
            or any(i not in expected_digests for i in packs)):
        raise PackInstallError("invalid_pin", "Default groups require a full commit SHA and each expected digest.")
    release_pins = {i: dict(v) for i, v in (release_pins or {}).items()}
    host_selected = {i: dict(v) for i, v in (selected or {}).items()}
    packages = dict(python_packages)
    choice = request_digest = None
    if companions is not None:
        if approved_pins is None or intent not in {"explicit", "defaults"}:
            raise PackInstallError("invalid_request", "A companion selection needs approved pins and an install or defaults intent.")
        choice = _companion_choice(companions)
    # Freeze the exact input before companion selection mutates packs, pins and removals.
    source_inputs = {
        "intent": intent, "origin": origin, "source": str(source), "revision": revision,
        "packs": packs, "remove": sorted(remove), "reconcile_defaults": reconcile_defaults,
        "expected_digests": expected_digests, "approved_pins": approved_pins,
        "release_pins": release_pins, "builds": builds, "toolchain": toolchain,
    }
    source_identity = None
    if consent is not None and approved_pins is not None:
        source_identity = hashlib.sha256(_json(source_inputs)).hexdigest()
    if choice is not None:
        if "review" in choice:
            if source_identity is None:
                raise PackInstallError("invalid_request", "A reviewed decision requires staged consent.")
            request_digest = _review_digest(source_identity, choice)
        else:
            # Preserve the exact digest format used by existing installer and CLI attempts.
            request_digest = hashlib.sha256(_json({
                **source_inputs, "companions": {k: v for k, v in choice.items() if k != "attempt_id"},
            })).hexdigest()
    tx = uuid4().hex
    mark = boundary or (lambda phase: None)
    with group_read_lock(root, exclusive=True) as custody:
        root.mkdir(exist_ok=True)
        old = _state(root)
        attempts = _attempts(root, old)
        recorded = attempts.get(choice["attempt_id"]) if choice is not None else None
        if recorded is not None:
            if recorded["request_digest"] != request_digest:
                raise PackInstallError(
                    "attempt_conflict", "This attempt ID already committed a different companion selection; use a new attempt.")
            raise _AttemptReplay(recorded, dict(old["refresh"]) if old["refresh"] is not None else None, _paths(root))
        committed_revision = old["revision"] + 1
        tombstones = set(old["removals"]) | (set(remove) if not reconcile_defaults else set())
        if origin == "default" and reconcile_defaults:
            # A release's default list moves choices across the Steerable Motion
            # host rename once: a recorded removal of a retired default follows
            # its successor, so a declined pack is not reinstalled under its new id.
            # Only a retired id follows: a pack this release still offers keeps the
            # removal recorded against it, or the bundled h3_av host declaring
            # h3_nkd_steering would reinstate the companion the user removed.
            from astrid.core.pack.steerable_motion_migration import translate_decline_id

            offered = set(packs) | set(approved_pins or {}) | set(_paths(Path(core_root or _BUNDLED_CORE_ROOT)))
            tombstones = {i if i in offered else translate_decline_id(i) for i in tombstones}
        if intent in {"defaults", "update", "rollback"}:
            packs = {i: p for i, p in packs.items() if i not in tombstones}
        if intent == "explicit":
            tombstones.difference_update(packs)
        retired = _directory(root.parent / ".astrid-retired", create=True)
        candidate = retired / tx
        preserve: list[Path] = []  # LB-TXN r2 R2-1: a discarded generation that must stay
        # Custody is acquired before any source fetch, copy, or build side effect.
        candidate.mkdir(mode=0o700)
        candidate_identity = (candidate.stat().st_dev, candidate.stat().st_ino)
        published = False
        work = Path(tempfile.mkdtemp(prefix=".group-work-", dir=root.parent))
        try:
            mark("preparing")
            _tree(root)
            # A collection copy preserves user edits, PINs and generated outputs.
            # No hardlinks: a staged build must never mutate the live collection.
            shutil.copytree(root, candidate, dirs_exist_ok=True)
            candidate.chmod(0o700)
            (candidate / ".install.lock").unlink(missing_ok=True)
            # The primitive only writes unpublished candidates; a live group
            # commit record forbids standalone mutations that bypass admissions.
            (candidate / _STATE).unlink(missing_ok=True)
            (candidate / _ATTEMPTS_SIDECAR).unlink(missing_ok=True)
            commit = revision
            provenance: dict[str, dict[str, Any]] = {}
            source_text = None
            staged_sources = {}
            companion_selection = None
            companion_host_seals = {}
            offered: frozenset[str] = frozenset()

            def source_omissions(pack_id):
                return bundle.omissions(pack_id) if bundle is not None else ()

            def stage_source(pack_id, subpath):
                nonlocal commit
                if pack_id in staged_sources:
                    return staged_sources[pack_id]
                index = len(staged_sources)
                prepared = work / str(index)
                prepared.mkdir()
                payload = prepared / pack_id
                payload.mkdir()
                # A bundle host is staged without its source collection; an
                # ordinary install passes no omission at all.
                omissions = source_omissions(pack_id)
                options = {"omit": omissions} if omissions else {}
                if revision is None:
                    folder = _directory(Path(source) / subpath)
                    if candidate.is_relative_to(folder) or root.is_relative_to(folder):
                        raise PackInstallError("unsafe_path", "Source folder cannot contain the collection or staging directory.")
                    _copy_folder(folder, payload, **options)
                else:
                    tree_info: dict[str, str] = {}
                    observed = _fetch_tree(prepared, source_text, commit, subpath, payload, tree_info, **options)
                    provenance[pack_id] = {"repository": source_text, "revision": observed,
                                           "tree": tree_info.get("tree"), "subpath": subpath}
                    if index and observed != commit:
                        raise PackInstallError("pin_mismatch", "Dependency group must use one source commit.")
                    commit = observed
                manifest, item = _facts(payload, destination=candidate / pack_id)
                # install_pack independently verifies these proposed immutable facts.
                item.update(origin=origin, commit=commit, installed_digest=item["observed_digest"] if revision else None)
                staged_sources[pack_id] = (manifest, item, payload)
                return staged_sources[pack_id]

            if approved_pins is not None and intent in {"explicit", "defaults"}:
                source_text = _git_source(str(source)) if revision is not None and (packs or approved_pins) else None
                hosts = {}
                for pack_id, subpath in sorted(packs.items()):
                    manifest, item, _ = stage_source(pack_id, subpath)
                    if pack_id in expected_digests and item["observed_digest"] != expected_digests[pack_id]:
                        raise PackInstallError("pin_mismatch", "Observed pack digest does not match the expected digest.")
                    hosts[pack_id] = manifest
                def plan_companions(declined=frozenset()):
                    return _plan_group_companions(
                        hosts=hosts, paths=_paths(candidate),
                        core_root=Path(core_root or _BUNDLED_CORE_ROOT).expanduser().resolve(),
                        selected=host_selected,
                        selected_roots=tuple(Path(p).expanduser().resolve() for p in selected_roots),
                        approved_pins=approved_pins, source=source, source_text=source_text,
                        commit=commit, origin=origin, removed=tombstones | set(remove),
                        include_bundled=intent == "defaults", stage_source=stage_source, bundle=bundle,
                        declined=declined)

                companion_selection, companion_host_seals = plan_companions()
                offered = frozenset(companion_selection.pack_ids) - frozenset(packs)
                restorable = _restorable_companions(
                    companion_selection, tombstones=tombstones, installed=_paths(candidate), pins=approved_pins,
                    source=source, source_text=source_text, commit=commit)
                restored = frozenset()
                if choice is not None:
                    # Revalidate the whole confirmation against what was just
                    # staged, still under custody and before any consent or build.
                    _bind_companions(choice, offered=offered, restorable=frozenset(restorable),
                                     pins=approved_pins, commit=commit, group_revision=old["revision"])
                    declined = frozenset(choice["declined"])
                    restored = frozenset(choice.get("restored", {}))
                    if restored:
                        # An explicit restoration lifts the tombstone, so the host's
                        # approved companion is offered by the same selection below.
                        tombstones -= restored
                    if declined or restored:
                        companion_selection, companion_host_seals = plan_companions(declined)
                    if set(companion_selection.pack_ids) - set(packs) != set(choice["confirmed"]) | restored:
                        raise PackInstallError(
                            "stale_preview", "A confirmed companion is reachable only through a declined one; review the selection again.")
                    tombstones |= declined
                    installed_ids = _paths(candidate)
                    remove = tuple(sorted(set(remove) | {i for i in declined if i in installed_ids}))
                extra_ids = set(companion_selection.pack_ids) - set(packs)
                for pack_id in sorted(extra_ids):
                    pin = approved_pins[pack_id]
                    if (expected_digests.get(pack_id, pin["digest"]) != pin["digest"]
                            or (pack_id in release_pins and (
                                release_pins[pack_id].get("commit") != pin["commit"]
                                or release_pins[pack_id].get("digest") != pin["digest"]))):
                        raise PackInstallError("pin_mismatch", f"Conflicting approved pins for companion {pack_id}.")
                    # A bundle companion is staged and installed from its approved
                    # subpath, never its bare ID; an ordinary companion keeps its ID.
                    packs[pack_id] = bundle.subpath(pack_id) if bundle is not None else pack_id
                    expected_digests[pack_id] = pin["digest"]
                    release_pins[pack_id] = {"commit": pin["commit"], "digest": pin["digest"]}
                if extra_ids and plan_companion_builds is not None:
                    planned_builds, planned_toolchain = plan_companion_builds(
                        {pack_id: staged_sources[pack_id][2] for pack_id in sorted(extra_ids)})
                    planned_builds = json.loads(_json(dict(planned_builds)))
                    planned_toolchain = json.loads(_json(dict(planned_toolchain or {})))
                    if (set(planned_builds) - extra_ids
                            or any(i in builds and builds[i] != spec for i, spec in planned_builds.items())
                            or (toolchain and planned_toolchain and toolchain != planned_toolchain)):
                        raise PackInstallError("invalid_request", "Companion build planning cannot replace frozen build inputs.")
                    builds.update(planned_builds)
                    toolchain = toolchain or planned_toolchain
            if reconcile_defaults:
                if origin != "default":
                    raise PackInstallError("invalid_request", "Only release defaults may reconcile the default list.")
                desired_ids = set(packs)
                for existing_id, existing_path in _paths(candidate).items():
                    if existing_id in desired_ids:
                        continue
                    pin_path = existing_path / "PIN"
                    if pin_path.is_file() and read_pin(pin_path).get("origin") == "default":
                        remove = tuple(sorted(set(remove) | {existing_id}))
            for pack_id in remove:
                target = candidate / pack_id
                if target.exists():
                    pin = read_pin(target / "PIN") if (target / "PIN").exists() else {}
                    if pin.get("origin") == "personal":
                        raise PackInstallError("reserved_id", "Personal packs cannot be removed.")
                    remove_pack_tree(target)
            # Everything the candidate carries over unchanged, as copied. Live
            # writes after this point (fetch, consent, build) must not be lost.
            carried_ids = frozenset(packs) | frozenset(remove)
            carried = _retained_collection_bytes(candidate, carried_ids)
            admissions = {i: a for i, a in old["admissions"].items() if i not in remove and i not in packs}
            pin_bindings = {i: p for i, p in old.get("pins", {}).items() if i not in remove and i not in packs}
            build_records = _retained_build_records(candidate, admissions, old["revision"])
            facts: dict[str, dict[str, Any]] = dict(host_selected)
            for pack_id, path in _paths(candidate).items():
                if pack_id not in packs:
                    manifest, item = _facts(path)
                    facts[pack_id] = item
            if companion_selection is None:
                source_text = _git_source(str(source)) if revision is not None and packs else None
            if intent == "update":
                for pack_id, subpath in packs.items():
                    installed_pin_path = root / pack_id / "PIN"
                    if not installed_pin_path.is_file():
                        continue
                    installed_pin = read_pin(installed_pin_path)
                    installed_source = installed_pin.get("source", "")
                    requested_source = source_text
                    if revision is None:
                        # Folder PINs identify the selected directory, including its subpath.
                        requested_source = _directory(Path(source) / subpath).as_uri()
                    else:
                        installed_source = installed_source.split("#", 1)[0]
                    if (installed_pin.get("origin") != origin
                            or installed_source != requested_source):
                        raise PackInstallError("pin_mismatch", f"Pack {pack_id} has a conflicting source PIN; update from its installed source.")
            for pack_id, subpath in sorted(packs.items()):
                _manifest, item, _payload = stage_source(pack_id, subpath)
                facts[pack_id] = item
            # Candidate manifests are now verified/staged, and all retained
            # candidates are present. Compose the single policy snapshot while
            # exclusive collection custody is still held.
            selected_roots = tuple(Path(value).expanduser().resolve() for value in selected_roots
                                    if Path(value).expanduser().resolve() != root.resolve())
            core_root = Path(core_root or _BUNDLED_CORE_ROOT).expanduser().resolve()
            facts, core_apis = _compose_resulting_facts(facts, _paths(candidate), selected_roots=selected_roots,
                                                       core_root=core_root, candidate_root=candidate,
                                                       candidate_ids=frozenset(packs), python_packages=packages,
                                                       release_pins=release_pins)
            contract = ImportContract(
                facade_exports=(import_contract.facade_exports if import_contract else frozenset(pack_api.__all__)),
                facade_version=(import_contract.facade_version if import_contract else pack_api.VERSION),
                sdk_names=(import_contract.sdk_names if import_contract else frozenset(sdk.__all__)),
                core_pack_apis=core_apis)
            for pack_id, subpath in sorted(packs.items()):
                private_options: dict[str, Any] = {}
                if sys.platform == "win32":
                    def discard_private_previous(_stage: Path, target: Path = candidate / pack_id) -> None:
                        # Let the primitive inspect the copied PIN/ownership and
                        # validate its replacement first. Only then discard the
                        # copied destination: this entire candidate is private,
                        # so no per-pack exchange (or journal) is needed here.
                        if target.exists():
                            remove_pack_tree(target)
                    private_options["before_swap"] = discard_private_previous
                install_pack(source=source, pack_id=pack_id, revision=commit, subpath=subpath, origin=origin,
                             omit=source_omissions(pack_id),
                             expected_digest=expected_digests.get(pack_id), packs_root=candidate,
                             selected=facts, release_pins=release_pins, import_contract=contract,
                             python_environment=_running_interpreter_environment(packages), **private_options)
            # Validate the resulting closure, including retained dependants after
            # removals. Inventory mode allows intentional edits to installed packs.
            for pack_id, path in _paths(candidate).items():
                if pack_id == "personal":
                    continue
                manifest, item = _facts(path)
                checked = validate_pack(mode="inventory", manifest=manifest, candidate=item, selected=facts,
                                        core_api=pack_api.VERSION, release_pins=release_pins, python_packages=packages,
                                        import_violations=check_pack_imports(path, contract=contract, manifest=manifest))
                if not checked["ok"]:
                    raise PackInstallError(checked["code"], checked["reason"], compatibility=checked)
            extension_sources = _validate_staged_extensions(
                facts, _paths(candidate), core_root=core_root,
                before_paths=_paths(root), changed_ids=carried_ids)
            # Report staged extension/baseline failures before a retained PIN
            # mismatch, but still verify every canonical binding before consent
            # or builds. Publication independently rechecks the same bindings.
            _verify_admitted_pins(candidate, pin_bindings, admissions)
            _verify_extension_admission(companion_host_seals)
            mark("validated")
            identities = {i: (pack_digest(candidate / i), read_pin(candidate / i / "PIN")) for i in packs}
            # Consent covers the exact staged source and declarations before
            # any builder can run. Build outputs are validated separately and
            # remain bound to these source identities through publication.
            if consent is not None:
                changes = {
                    "intent": intent,
                    "source": source_text,
                    "revision": commit,
                    "packs": {
                        pack_id: {
                            "before": read_pin(root / pack_id / "PIN") if (root / pack_id / "PIN").is_file() else None,
                            "after": dict(identities[pack_id][1]),
                            "before_digest": pack_digest(root / pack_id) if (root / pack_id).is_dir() else None,
                            "after_digest": identities[pack_id][0],
                            "staged_root": str(candidate / pack_id),
                        }
                        for pack_id in sorted(packs)
                    },
                    "removals": sorted(tombstones),
                    # Every pack this staged change deletes: explicit removals and
                    # omitted defaults found by reconciliation (LB-TXN r1 finding 4).
                    "removed": sorted(remove),
                }
                if companion_selection is not None:
                    changes["source_identity"] = source_identity
                    changed = set(remove) | {i for i, row in changes["packs"].items()
                                             if row["before_digest"] != row["after_digest"]
                                             or row["before"] != row["after"]}
                    changes["dependents"] = _affected_dependents(facts, changed)
                    changes["default_addons"] = {
                        "pack_ids": list(companion_selection.pack_ids),
                        "skipped": list(companion_selection.skipped),
                        "soft_cycles": list(companion_selection.soft_cycles),
                        # What a confirmation must decide, at which identities and revisions.
                        "offered": {pack_id: {"commit": approved_pins[pack_id]["commit"],
                                              "digest": approved_pins[pack_id]["digest"]}
                                    for pack_id in sorted(offered)},
                        # Tombstoned approved companions that only an explicit restoration installs.
                        "restorable": {pack_id: {"commit": approved_pins[pack_id]["commit"],
                                                 "digest": approved_pins[pack_id]["digest"], "host": restorable[pack_id]}
                                       for pack_id in sorted(restorable)},
                        "group_revision": old["revision"],
                    }
                    if choice is not None:
                        changes["default_addons"].update(
                            attempt_id=choice["attempt_id"], confirmed=sorted(choice["confirmed"]),
                            restored=sorted(restored), declined=sorted(choice["declined"]))
                    for pack_id, change in changes["packs"].items():
                        change["permissions"] = validate_canonical_pack(
                            candidate / pack_id, expected_pack_id=pack_id).definition.to_dict()["permissions"]
                if not custody.consent(consent, changes, roots=(root, candidate)):
                    raise PackInstallError("user_cancelled", "The pack update was not committed because consent was not given.")
                if revision is None:
                    for pack_id, subpath in packs.items():
                        if projected_digest(_directory(Path(source) / subpath),
                                            omit=source_omissions(pack_id)) != identities[pack_id][0]:
                            raise PackInstallError("pin_mismatch", "Local source changed after consent; retry the group transaction.")
            for pack_id in sorted(packs):
                # install_pack may retain an identical source/PIN. Every named
                # build still needs fresh outputs and this transaction's epoch;
                # never feed old metadata or another toolchain's files to it.
                generated = candidate / pack_id / ".build"
                if generated.exists() or generated.is_symlink():
                    _tree(generated)
                    remove_pack_tree(generated)
                spec = builds.get(pack_id, {})
                if not isinstance(spec, dict) or set(spec) - {"entry", "extension_manifest"}:
                    raise PackInstallError("invalid_request", "Use the frozen entry/extension_manifest build inputs.")
                request = {"version": 1, "transaction_id": tx, "pack_id": pack_id,
                           "stage_root": str(candidate / pack_id), "source_digest": identities[pack_id][0],
                           "entry": spec.get("entry"), "extension_manifest": spec.get("extension_manifest"),
                           "toolchain": toolchain}
                # Even an ordinary Python pack traverses the real M4 seam.
                result = build_pack_assets(request)
                admission = _verify_artifacts(request, result)
                build_records.append((request, result, committed_revision))
                if admission is not None:
                    # Both records remain private and are synced/published with
                    # their verified output files in the one directory exchange.
                    for name, encoded in _artifact_metadata(request, admission["artifact_manifest"],
                                                            committed_revision).items():
                        with (candidate / pack_id / ".build" / name).open("xb") as stream:
                            stream.write(encoded)
                    admissions[pack_id] = {**admission, "committedRevision": committed_revision, "transactionId": tx}
                # Capability definitions are recorded for every installed pack,
                # browser or not, in this same transaction as admission.json. The
                # group state binds the file by digest (definitionsDigest).
                definitions_bytes = _json(definitions_record(
                    pack_definitions(candidate, root, pack_id),
                    provenance.get(pack_id) or {
                        "subpath": packs[pack_id], "local_path": str((Path(source) / packs[pack_id]).resolve())}))
                build_dir = candidate / pack_id / ".build"
                build_dir.mkdir(exist_ok=True)
                with (build_dir / "definitions.json").open("xb") as stream:
                    stream.write(definitions_bytes)
                admissions[pack_id] = {
                    **(admissions.get(pack_id) or {"packId": pack_id, "sourceDigest": identities[pack_id][0],
                                                   "committedRevision": committed_revision, "transactionId": tx}),
                    "definitionsDigest": hashlib.sha256(definitions_bytes).hexdigest()}
                # Preserve the frozen definitions/browser records. This
                # additive collection binding records the complete admitted
                # PIN independently of its mutable per-pack file.
                pin_bindings[pack_id] = dict(identities[pack_id][1])
                mark("built:" + pack_id)
            mark("built")
            _tree(candidate)
            for pack_id, (digest, pin) in identities.items():
                if pack_digest(candidate / pack_id) != digest or read_pin(candidate / pack_id / "PIN") != pin:
                    raise PackInstallError("pin_mismatch", "Build changed staged source/PIN; the installed group is unchanged.")
            # Recheck every output after the whole build phase: a later build
            # cannot alter an earlier pack's admitted bytes unnoticed.
            for request, result, admitted_revision in build_records:
                _verify_artifacts(request, result, committed_revision=admitted_revision)
            if (intent == "update" and packs and not remove and old["refresh"] is None
                    and old["transaction_id"]
                    and all(_same_tree_bytes(candidate / pack_id, root / pack_id) for pack_id in packs)):
                # Equal-byte update (same source, PIN and build outputs): publish
                # nothing. The live generation, its revision and receipts stay;
                # the unpublished candidate is discarded by the finally below.
                mark("unchanged")
                return GroupResult(old["transaction_id"], old["revision"], (), _paths(root), False, None)
            # A newer inventory revision subsumes an unacknowledged one. Carry
            # its changed ids forward so a delta consumer cannot miss a commit.
            pending_ids = old["refresh"]["changed_ids"] if old["refresh"] else ()
            changed_ids = tuple(sorted(set(packs) | set(remove) | set(pending_ids)))
            state = {"version": 1, "revision": committed_revision, "transaction_id": tx,
                     "removals": sorted(tombstones), "admissions": admissions, "pins": pin_bindings,
                     "refresh": {"transaction_id": tx, "revision": committed_revision,
                                 "changed_ids": list(changed_ids)}}
            if choice is not None:
                attempts[choice["attempt_id"]] = {
                    "request_digest": request_digest, "transaction_id": tx, "revision": committed_revision,
                    "result": {"changed_ids": list(changed_ids), "pack_ids": list(companion_selection.pack_ids),
                               "confirmed": sorted(choice["confirmed"]), "declined": sorted(choice["declined"]),
                               "skipped": [list(row) for row in companion_selection.skipped],
                               "soft_cycles": [list(row) for row in companion_selection.soft_cycles]}}
                while len(attempts) > _ATTEMPT_LIMIT:
                    del attempts[min(attempts, key=lambda name: attempts[name]["revision"])]
            if attempts:
                state["attempts"] = attempts
            _write_state(candidate, state)
            _sync_tree(candidate)
            _sync_directory(retired)
            if on_prepared is not None:
                # Trusted installer write-ahead receipt, before the exchange.
                # The callback cannot select an epoch or bypass the source,
                # retained-state and artifact rechecks that follow it.
                on_prepared({"transaction_id": tx, "revision": committed_revision,
                             "previous_transaction_id": old["transaction_id"],
                             "previous_revision": old["revision"],
                             "pack_ids": sorted(set(packs) | set(remove)),
                             "pins": {i: read_pin(candidate / i / "PIN") if i in packs else None
                                      for i in sorted(set(packs) | set(remove))}})
            mark("prepared")
            mark("before_swap")
            # Host quiescence/observability hooks cannot invalidate the sealed
            # candidate. Refuse a changed source, admission, or commit record.
            for pack_id, (digest, pin) in identities.items():
                if pack_digest(candidate / pack_id) != digest or read_pin(candidate / pack_id / "PIN") != pin:
                    raise PackInstallError("pin_mismatch", "Staged source/PIN changed after preparation; retry the group build.")
            if consent is not None and revision is None:
                for pack_id, subpath in packs.items():
                    source_pack = _directory(Path(source) / subpath)
                    if projected_digest(source_pack, omit=source_omissions(pack_id)) != identities[pack_id][0]:
                        raise PackInstallError("pin_mismatch", "Local source changed after consent; retry the group transaction.")
            for request, result, admitted_revision in build_records:
                _verify_artifacts(request, result, committed_revision=admitted_revision)
            _verify_admitted_pins(candidate, pin_bindings, admissions)
            if _state(candidate) != state:
                raise PackInstallError("invalid_state", "Prepared group record changed before publication; retry the transaction.")
            verified_facts, verified_apis = _compose_resulting_facts(
                facts, _paths(candidate), selected_roots=selected_roots, core_root=core_root,
                candidate_root=candidate, candidate_ids=frozenset(packs),
                python_packages=packages, release_pins=release_pins)
            if verified_facts != facts or verified_apis != core_apis:
                raise PackInstallError("selected_snapshot_changed", "A selected dependency changed during this transaction; retry.")
            _verify_extension_admission(extension_sources)
            _verify_extension_admission(companion_host_seals)
            _verify_retained_collection(root, carried_ids, carried)
            _publish_and_verify_external_roots(
                candidate, root, facts, _paths(candidate), retired, tx, state["revision"],
                carried_ids=carried_ids, carried=carried, preserve=preserve)
            published = True  # Sole terminal-transition owner for this attempt.
            mark("swapped")
            try:
                _sync_directory(retired)
                _sync_directory(root.parent)
            except OSError as exc:
                raise GroupCommitError(tx, state["revision"]) from exc
            mark("durable")
            committed_paths = _paths(root)
        finally:
            # On success candidate now owns the complete previous generation.
            # Only an unpublished candidate belongs to this failed attempt.
            if not published:
                # A Python signal can arrive after the kernel exchange returns
                # but before the assignment above. Custody follows the held
                # directory identity, so cleanup still preserves the old epoch.
                try:
                    current = root.stat()
                    published = (current.st_dev, current.st_ino) == candidate_identity
                except OSError:
                    pass
            if not published and candidate not in preserve and not _exchange_journal(root).exists():
                remove_pack_tree(candidate, ignore_errors=True)
            remove_pack_tree(work, ignore_errors=True)
            try:
                (retired / ("." + tx + ".transaction.lock")).unlink(missing_ok=True)
            except OSError:
                pass  # Housekeeping cannot mask a publication/durability result.
    # Exclusive custody is released before the host is notified (see _refresh).
    mark("before_refresh")
    pending = _refresh(root, state["refresh"], refresh)
    mark("refreshed")
    return GroupResult(tx, state["revision"], changed_ids, committed_paths, pending, candidate, companion_selection)


@functools.wraps(_install_group)
def install_group(**options: Any) -> GroupResult:
    try:
        return _install_group(**options)
    except _AttemptReplay as replay:
        # Custody is released: answer the identical retry from the committed
        # record and retry any still-pending host notification.
        from astrid.core.pack.defaults import DefaultAddonSelection

        record = replay.record
        result = record["result"]
        pending = _refresh(_root(options["packs_root"]), replay.pending, options.get("refresh"))
        return GroupResult(
            record["transaction_id"], record["revision"], tuple(result["changed_ids"]), replay.paths, pending, None,
            DefaultAddonSelection(tuple(result["pack_ids"]), tuple(tuple(row) for row in result["skipped"]),
                                  tuple(tuple(row) for row in result["soft_cycles"])),
            replayed=True)


install_group.__name__ = install_group.__qualname__ = "install_group"


def preview_companions(**options: Any) -> dict[str, Any]:
    """Read the companion offer of one install without committing or holding custody.

    Runs the real staging and validation of ``install_group`` with a consent that
    records the staged change and declines it, so nothing is published, built or
    recorded. The returned ``default_addons`` names the offered companions, their
    staged identities and the group revision a confirmation must carry back.
    """
    if any(options.get(name) is not None for name in ("consent", "companions", "on_prepared")):
        raise PackInstallError("invalid_request", "A companion preview takes no consent, selection or receipt callback.")
    seen: dict[str, Any] = {}

    def capture(changes: Mapping[str, Any]) -> bool:
        seen.update(json.loads(_json(changes)))
        return False

    try:
        install_group(consent=capture, **options)
    except PackInstallError as exc:
        if exc.code != "user_cancelled" or not seen:
            raise
    for change in seen.get("packs", {}).values():
        change.pop("staged_root", None)
    return seen


def install_bundle(*, source: str | Path, packs_root: str | Path, revision: str | None = None,
                   pack_ids: Iterable[str] = (), **group_options: Any) -> GroupResult:
    """Install one reviewed bundle: its host, plus only the approved children named.

    The one-level source layout is resolved from the bundle itself, so an
    approved ID is never assumed to be a source path. A direct checkout without
    approved pins offers the host alone; naming a child installs it beside the
    host. Everything else is the ordinary group transaction.
    """
    layout = resolve_bundle(source, revision=revision)
    return install_group(source=layout.source, revision=layout.revision, packs=layout.roots(pack_ids),
                         bundle=layout, packs_root=packs_root, **group_options)


def rollback_group(*, packs_root: str | Path, pack_ids: tuple[str, ...] | list[str] | None = None,
                   transaction_id: str | None = None,
                   expected_pins: Mapping[str, Mapping[str, Any] | None] | None = None,
                   selected: Mapping[str, PackFacts] | None = None,
                   selected_roots: tuple[str | Path, ...] = (),
                   core_root: str | Path | None = None,
                   release_pins: Mapping[str, PinFacts] | None = None,
                   python_packages: Mapping[str, str] | None = None,
                   refresh: Refresh | None = None,
                   consent: Callable[[Mapping[str, Any]], bool] | None = None,
                   on_prepared: Callable[[Mapping[str, Any]], None] | None = None,
                   expected_previous: tuple[str | None, int] | None = None,
                   boundary: Callable[[str], None] | None = None) -> GroupResult:
    """Restore selected packs from the generation retired by the active commit.

    The rollback itself is a complete atomic collection publication. Current
    tombstones win over the retired generation, and packs outside ``pack_ids``
    are copied from the live collection unchanged. Restored pack directories
    are copied as complete installed state, including build-hook admission and
    artifact-manifest files under ``.build``.

    ``expected_previous`` binds installer recovery to its write-ahead receipt.
    Returning to an initial (revision-zero) collection additionally requires
    the exact active transaction, explicit ids and all expected current PINs.
    Ordinary rollback still refuses an uncommitted previous generation.
    """
    root = _root(packs_root)
    if expected_previous is not None and (
            not isinstance(expected_previous, tuple) or len(expected_previous) != 2
            or type(expected_previous[1]) is not int or expected_previous[1] < 0
            or (expected_previous[0] is None) != (expected_previous[1] == 0)
            or (expected_previous[0] is not None and
                (not isinstance(expected_previous[0], str) or not re.fullmatch(r"[0-9a-f]{32}", expected_previous[0])))):
        raise PackInstallError("invalid_request", "Expected previous generation must name a complete recorded identity.")
    expected_pins = {key: dict(value) if value is not None else None for key, value in (expected_pins or {}).items()}
    host_selected = {key: dict(value) for key, value in (selected or {}).items()}
    pins = {key: dict(value) for key, value in (release_pins or {}).items()}
    packages = dict(python_packages or {})
    mark = boundary or (lambda phase: None)
    with group_read_lock(root, exclusive=True) as custody:
        state = _state(root)
        active_tx = state["transaction_id"]
        if not active_tx or (transaction_id is not None and transaction_id != active_tx):
            raise PackInstallError("rollback_conflict", "Rollback must name the currently active committed generation.")
        prior = _directory(root.parent / ".astrid-retired" / active_tx)
        prior_state = _state(prior)
        previous = (prior_state["transaction_id"], prior_state["revision"])
        if expected_previous is not None and previous != expected_previous:
            raise PackInstallError("rollback_conflict", "The retained generation differs from the installer's prepared receipt.")
        initial = (expected_previous == (None, 0) and transaction_id == active_tx
                   and pack_ids is not None and set(expected_pins) == set(pack_ids))
        if (prior_state["revision"] < 1 and not initial) or prior_state["transaction_id"] == active_tx:
            raise PackInstallError("uncommitted_generation", "The active generation has no prior committed generation to restore.")
        current_paths = _paths(root)
        prior_paths = _paths(prior)
        if pack_ids is None:
            default_ids = set()
            for pack_id, path in {**prior_paths, **current_paths}.items():
                try:
                    if read_pin(path / "PIN").get("origin") == "default":
                        default_ids.add(pack_id)
                except (OSError, ValueError):
                    continue
            ids = tuple(sorted(default_ids))
        else:
            ids = tuple(sorted(set(pack_ids)))
        if not ids or any(not isinstance(i, str) or not _ID.fullmatch(i) or i == "personal" for i in ids):
            raise PackInstallError("invalid_request", "Select one or more valid pack IDs to roll back.")
        expected_absent = frozenset(i for i in ids if i in expected_pins and expected_pins[i] is None)
        _verify_absent_paths(root, expected_absent)
        # Verify the retired generation's held admission files and every
        # artifact byte before copying any restored pack or constructing a
        # new admission epoch. Historical source pins are preserved, subject
        # to any currently applicable authoritative release pin below.
        prior_build_records = _retained_build_records(prior, prior_state["admissions"], prior_state["revision"])
        _verify_admitted_pins(prior, prior_state.get("pins", {}), prior_state["admissions"])
        prior_facts = {}
        for pack_id, path in prior_paths.items():
            if pack_id == "personal":
                continue
            prior_manifest, prior_item = _facts(path)
            prior_facts[pack_id] = (prior_manifest, prior_item, read_pin(path / "PIN") if (path / "PIN").is_file() else {})
        tombstones = set(state["removals"])
        before = {}
        for pack_id in ids:
            current_pin = read_pin(current_paths[pack_id] / "PIN") if pack_id in current_paths and (current_paths[pack_id] / "PIN").is_file() else None
            prior_pin = read_pin(prior_paths[pack_id] / "PIN") if pack_id in prior_paths and (prior_paths[pack_id] / "PIN").is_file() else None
            if pack_id in expected_pins and current_pin != expected_pins[pack_id]:
                raise PackInstallError("rollback_conflict", f"Pack {pack_id} no longer has the expected committed PIN.")
            if current_pin and current_pin.get("origin") == "personal":
                raise PackInstallError("reserved_id", "Personal packs cannot be replaced by a rollback.")
            if current_pin and prior_pin and (current_pin.get("source") != prior_pin.get("source")
                                               or current_pin.get("origin") != prior_pin.get("origin")):
                raise PackInstallError("rollback_conflict", f"Pack {pack_id} has conflicting source pins; refusing rollback.")
            if pack_id in prior_facts and pack_id in pins:
                historical_pin = prior_facts[pack_id][2]
                applicable = pins[pack_id]
                if (historical_pin.get("commit") != applicable.get("commit")
                        or historical_pin.get("digest") != applicable.get("digest")):
                    raise PackInstallError("pin_mismatch", f"Historical pack {pack_id} does not match the applicable release pin; refusing rollback.")
            before[pack_id] = {"current": current_pin, "restore": prior_pin,
                               "current_digest": pack_digest(current_paths[pack_id]) if pack_id in current_paths else None,
                               "restore_digest": pack_digest(prior_paths[pack_id]) if pack_id in prior_paths else None}
        preview = {"intent": "rollback", "packs": before, "removals": sorted(tombstones)}

        retired = _directory(root.parent / ".astrid-retired", create=True)
        tx = uuid4().hex
        candidate = retired / tx
        preserve: list[Path] = []  # LB-TXN r2 R2-1: a discarded generation that must stay
        candidate.mkdir(mode=0o700)
        identity = (candidate.stat().st_dev, candidate.stat().st_ino)
        published = False
        try:
            mark("preparing")
            _tree(root)
            shutil.copytree(root, candidate, dirs_exist_ok=True)
            candidate.chmod(0o700)
            (candidate / ".install.lock").unlink(missing_ok=True)
            (candidate / _STATE).unlink(missing_ok=True)
            (candidate / _ATTEMPTS_SIDECAR).unlink(missing_ok=True)
            carried_ids = frozenset(ids)
            carried = _retained_collection_bytes(candidate, carried_ids)
            admissions = dict(state["admissions"])
            pin_bindings = dict(state.get("pins", {}))
            for pack_id in ids:
                target = candidate / pack_id
                if target.exists():
                    remove_pack_tree(target)
                admissions.pop(pack_id, None)
                pin_bindings.pop(pack_id, None)
                if pack_id not in tombstones and pack_id in prior_paths:
                    # Preserve the complete installed tree. In particular,
                    # M1-16 build-hook admission/artifact records belong to the
                    # generation and must follow it through rollback.
                    shutil.copytree(prior_paths[pack_id], target)
                    prior_manifest, prior_item, prior_pin_fact = prior_facts[pack_id]
                    if (pack_digest(target) != prior_item["observed_digest"]
                            or (read_pin(target / "PIN") if (target / "PIN").is_file() else {}) != prior_pin_fact
                            or validate_canonical_pack(target, expected_pack_id=pack_id).definition.to_dict() != prior_manifest):
                        raise PackInstallError("pin_mismatch", f"Historical source/PIN facts for {pack_id} changed during rollback.")
                    if pack_id in prior_state["admissions"]:
                        prior_admission = prior_state["admissions"][pack_id]
                        artifact = prior_admission.get("artifact_manifest")
                        if isinstance(artifact, dict):
                            next(record for record in prior_build_records if record[0]["pack_id"] == pack_id)
                            # Keep the exact canonical manifest bytes that were
                            # verified in the retired generation. Only the
                            # transaction/revision record receives a new epoch.
                            rollback_request = {"pack_id": pack_id, "source_digest": prior_admission["sourceDigest"],
                                                "transaction_id": tx}
                            committed_revision = state["revision"] + 1
                            manifest_bytes = _json(artifact)
                            manifest_path = target / ".build" / f'{rollback_request["source_digest"]}.artifact-manifest.json'
                            if manifest_path.read_bytes() != manifest_bytes:
                                raise PackInstallError("incomplete_artifacts", f"Retained artifact manifest for {pack_id} changed during rollback.")
                            metadata = _artifact_metadata(rollback_request, artifact, committed_revision)
                            (target / ".build" / "admission.json").write_bytes(metadata["admission.json"])
                            admissions[pack_id] = {"packId": pack_id, "sourceDigest": rollback_request["source_digest"],
                                "digest": artifact["digest"],
                                "artifactManifestDigest": hashlib.sha256(manifest_bytes).hexdigest(),
                                "artifact_manifest": artifact, "committedRevision": committed_revision, "transactionId": tx,
                                **({"definitionsDigest": prior_admission["definitionsDigest"]}
                                   if "definitionsDigest" in prior_admission else {})}
                        else:
                            admissions[pack_id] = prior_admission
                    if pack_id in prior_state.get("pins", {}):
                        pin_bindings[pack_id] = dict(prior_state["pins"][pack_id])
            facts = dict(host_selected)
            for pack_id, path in _paths(candidate).items():
                if pack_id == "personal":
                    continue
                manifest, item = _facts(path)
                facts[pack_id] = item
            selected_roots = tuple(Path(value).expanduser().resolve() for value in selected_roots
                                    if Path(value).expanduser().resolve() != root.resolve())
            core_root = Path(core_root or _BUNDLED_CORE_ROOT).expanduser().resolve()
            facts, core_apis = _compose_resulting_facts(facts, _paths(candidate), selected_roots=selected_roots,
                                                       core_root=core_root, python_packages=packages,
                                                       release_pins=pins)
            contract = ImportContract(
                facade_exports=frozenset(pack_api.__all__), sdk_names=frozenset(sdk.__all__),
                core_pack_apis=core_apis)
            for pack_id, path in _paths(candidate).items():
                if pack_id == "personal":
                    continue
                manifest, item = _facts(path)
                checked = validate_pack(mode="inventory", manifest=manifest, candidate=item, selected=facts,
                                        core_api=pack_api.VERSION, release_pins=pins, python_packages=packages,
                                        import_violations=check_pack_imports(path, contract=contract, manifest=manifest))
                if not checked["ok"]:
                    raise PackInstallError(checked["code"], checked["reason"], compatibility=checked)
            extension_sources = _validate_staged_extensions(
                facts, _paths(candidate), core_root=core_root,
                before_paths=current_paths, changed_ids=carried_ids)
            if consent is not None and not custody.consent(consent, preview, roots=(root, prior, candidate)):
                raise PackInstallError("user_cancelled", "The pack rollback was not committed because consent was not given.")
            # Capture and verify the complete candidate source/PIN snapshot,
            # then verify every retained admission against exact bytes before
            # writing state or exposing the directory.
            candidate_facts = {}
            for pack_id, path in _paths(candidate).items():
                if pack_id == "personal":
                    continue
                candidate_facts[pack_id] = (pack_digest(path), read_pin(path / "PIN") if (path / "PIN").is_file() else {})
            _retained_build_records(candidate, admissions, state["revision"] + 1)
            _verify_admitted_pins(candidate, pin_bindings, admissions)
            mark("prepared")
            changed_ids = tuple(sorted(set(ids) | (set(state["refresh"]["changed_ids"]) if state["refresh"] else set())))
            new_state = {"version": 1, "revision": state["revision"] + 1, "transaction_id": tx,
                         "removals": sorted(tombstones), "admissions": admissions,
                         "refresh": {"transaction_id": tx, "revision": state["revision"] + 1,
                                     "changed_ids": list(changed_ids)}}
            # An installer may restore the previous executable as well as its
            # collection. Preserve that generation's pre-binding wire format
            # when no bindings remain; its reader rejects additive fields.
            # A partial rollback must never drop bindings of untouched packs.
            if pin_bindings or "pins" in prior_state:
                new_state["pins"] = pin_bindings
            # Replay evidence must survive the rollback, but a predecessor's
            # reader rejects any state field beyond its own. Only a prior
            # generation that already carried attempts takes them in state;
            # otherwise they stay beside it, bound to the new transaction.
            carried_attempts = _attempts(root, state)
            if carried_attempts and "attempts" in prior_state:
                new_state["attempts"] = carried_attempts
            _write_state(candidate, new_state)
            if carried_attempts and "attempts" not in new_state:
                _write_attempts_sidecar(candidate, tx, carried_attempts)
            _sync_tree(candidate)
            _sync_directory(retired)
            if on_prepared is not None:
                on_prepared({"transaction_id": tx, "revision": new_state["revision"],
                             "previous_transaction_id": active_tx,
                             "previous_revision": state["revision"], "pack_ids": list(ids),
                             "pins": {i: read_pin(candidate / i / "PIN")
                                      if (candidate / i / "PIN").is_file() else None for i in ids}})
            mark("before_swap")
            for pack_id, (digest, pin) in candidate_facts.items():
                path = candidate / pack_id
                if pack_digest(path) != digest or (read_pin(path / "PIN") if (path / "PIN").is_file() else {}) != pin:
                    raise PackInstallError("pin_mismatch", "Rollback source/PIN changed after preparation; retry the rollback.")
            for pack_id in ids:
                if pack_id in prior_facts and pack_id not in tombstones and pack_id in prior_paths:
                    _manifest, item, pin = prior_facts[pack_id]
                    path = candidate / pack_id
                    if pack_digest(path) != item["observed_digest"] or (read_pin(path / "PIN") if (path / "PIN").is_file() else {}) != pin:
                        raise PackInstallError("pin_mismatch", f"Historical source/PIN facts for {pack_id} changed before rollback publication.")
            _retained_build_records(candidate, admissions, new_state["revision"])
            _verify_admitted_pins(candidate, pin_bindings, admissions)
            if _state(candidate) != new_state or (
                    _attempts(candidate, new_state) if carried_attempts else {}) != carried_attempts:
                raise PackInstallError("invalid_state", "Prepared rollback record changed before publication; retry the transaction.")
            verified_facts, verified_apis = _compose_resulting_facts(
                facts, _paths(candidate), selected_roots=selected_roots, core_root=core_root,
                python_packages=packages, release_pins=pins)
            if verified_facts != facts or verified_apis != core_apis:
                raise PackInstallError("selected_snapshot_changed", "A selected dependency changed during rollback; retry.")
            _verify_extension_admission(extension_sources)
            _verify_retained_collection(root, carried_ids, carried)
            _publish_and_verify_external_roots(
                candidate, root, facts, _paths(candidate), retired, tx, new_state["revision"],
                carried_ids=carried_ids, carried=carried, preserve=preserve,
                expected_absent=expected_absent)
            published = True
            _sync_directory(retired)
            _sync_directory(root.parent)
            committed_paths = _paths(root)
        finally:
            if not published:
                try:
                    current = root.stat()
                    published = (current.st_dev, current.st_ino) == identity
                except OSError:
                    pass
            if not published and candidate not in preserve and not _exchange_journal(root).exists():
                remove_pack_tree(candidate, ignore_errors=True)
            try:
                (retired / ("." + tx + ".transaction.lock")).unlink(missing_ok=True)
            except OSError:
                pass
    # Exclusive custody is released before the host is notified (see _refresh).
    pending = _refresh(root, new_state["refresh"], refresh)
    return GroupResult(tx, new_state["revision"], changed_ids, committed_paths, pending, candidate)


__all__ = ["install_group", "install_bundle", "rollback_group", "read_group", "read_retired_group", "retry_refresh",
           "preview_companions",
           "refresh_pending", "group_read_lock",
           "collection_write_custody",
           "GroupResult", "GroupSnapshot", "GroupCommitError"]
