"""RS1.5 receiver: the enrolled operation home and its independent witness.

Contract sections 11.2-11.8 (astrid-dev ``65b5deba``). One issuer-controlled
home holds the operation index, each immutable admission envelope with its
authenticated issuance receipt, and the append-only LF-framed journal. A
separate witness root holds the two HMAC keys and an authenticated current
state witness: every operation's header hash, committed sequence, event hash,
phase and publication reference, plus the exact index hash.

Every transition uses W-prepare (record the pending transition in the
witness), commit (write the home records) and W-finalize. There is no
cross-file transaction: a pending transition freezes ordinary use; only an
explicit recovery call may finalize one whose home bytes exactly match.

Qualified Linux boundary (hosted CI): absolute roots with no symlink
components, every directory and file owner-only (Runtime's native platform
check: owner uid and exact 0700/0600), files opened without following
symlinks, file and directory fsync, one native file lock per home. A valid
older copy of the home is a rollback, refused against the witness. Not
claimed: isolation from arbitrary code running as the same OS user (needs the
dedicated service principal and protected launch, outside this repository),
whole-host or witness-root rollback, or grant linearization. On macOS and
Windows the same records and checks run as a beta (see
``requirements_admission.boundary_status``); there Runtime's owner-only check
is the native one (a protected DACL on Windows) and is not claimed as proof.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import os
import stat
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from runtime_protocol import platform as native

from .requirements_admission import AuthenticatedContext, IssuerIdentity
from .requirements_record import (
    LIMITS,
    LOOKUP_DOMAIN,
    Progress,
    RecordRefused,
    canonical,
    check_hex32,
    check_sha,
    derive_progress,
    domain_sha256,
    frame_event,
    header_sha256,
    lookup_key,
    new_event,
    parse_journal,
    strict_loads,
    validate_envelope,
)

HOME_SCHEMA = "astrid.requirements-home.draft1"
WITNESS_SCHEMA = "astrid.requirements-witness.draft1"
RECEIPT_SCHEMA = "astrid.requirements-receipt.draft1"
INDEX_SCHEMA = "astrid.requirements-index.draft1"
REQUEST_DOMAIN = "astrid.requirements-request.draft1"
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_BINARY = getattr(os, "O_BINARY", 0)
_SMALL = 65_536
_WITNESS_LIMIT = LIMITS["journal_bytes"]


def _refuse(code: str) -> RecordRefused:
    return RecordRefused(code)


def _check_entry(path: Path, *, directory: bool, code: str = "untrusted_home") -> os.stat_result:
    try:
        info = os.lstat(path)
    except OSError:
        raise _refuse(code) from None
    kind = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if stat.S_ISLNK(info.st_mode) or not kind:
        raise _refuse(code)
    if not native.is_owner_only(os.fspath(path), directory=directory):
        raise _refuse(code)
    return info


def _check_root(path: Path) -> Path:
    path = Path(path)
    if not path.is_absolute() or os.path.realpath(path) != os.path.normpath(os.fspath(path)):
        raise _refuse("untrusted_home")
    _check_entry(path, directory=True)
    return path


def _read(path: Path, *, limit: int, missing: str) -> bytes:
    if os.path.islink(path):
        raise _refuse("untrusted_home")
    try:
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW | _BINARY)
    except FileNotFoundError:
        raise _refuse(missing) from None
    except OSError:
        raise _refuse("untrusted_home") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not native.is_owner_only(fd, directory=False):
            raise _refuse("untrusted_home")
        if info.st_size > limit:
            raise _refuse("record_limit_exceeded")
        chunks, total = [], 0
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > limit:
                raise _refuse("record_limit_exceeded")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _fsync_dir(directory: Path) -> None:
    native.fsync_directory(os.fspath(directory))


def _write_new(path: Path, data: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _BINARY, 0o600)
    try:
        native.owner_only(fd, directory=False)
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{os.urandom(8).hex()}.tmp")
    try:
        _write_new(temporary, data)
        os.replace(temporary, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
    _fsync_dir(path.parent)


def _append(path: Path, data: bytes) -> None:
    if os.path.islink(path):
        raise _refuse("untrusted_home")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | _NOFOLLOW | _BINARY)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)


def _mkdir_private(path: Path) -> None:
    os.mkdir(path, 0o700)
    native.owner_only(os.fspath(path), directory=True)
    _fsync_dir(path.parent)


def _mac(key: bytes, domain: str, payload: Any) -> str:
    return hmac.new(key, domain.encode("ascii") + b"\0" + canonical(payload), hashlib.sha256).hexdigest()


class _FileLock:
    """Runtime's native exclusive file lock; never held across a restart."""

    def __init__(self, path: Path):
        self._path = path
        self._context = None

    def __enter__(self):
        context = native.file_lock(os.fspath(self._path))
        context.__enter__()
        self._context = context
        return self

    def __exit__(self, *exc):
        context, self._context = self._context, None
        return context.__exit__(*exc)


def request_sha256(header: dict) -> str:
    """The complete stable initial request: everything but the allocated ID."""
    return domain_sha256(REQUEST_DOMAIN, {k: v for k, v in header.items() if k != "operation_id"})


def resource_keys(header: dict) -> list[str]:
    target = header["selected_target_binding"]["target"]
    entry = header["expected_entry_binding"]
    return [domain_sha256(LOOKUP_DOMAIN, {"installation": [target["placement_class"], target["root"]]}),
            domain_sha256(LOOKUP_DOMAIN, {"entry": [entry["entries_root"], entry["entry_id"]]})]


@dataclass
class LoadedOperation:
    envelope: dict
    header: dict
    header_sha256: str
    events: list[dict]
    progress: Progress

    @property
    def operation_id(self) -> str:
        return self.header["operation_id"]


class OperationHome:
    """An enrolled home bound to trusted configuration and a verified context."""

    def __init__(self, home_root: Path, witness_root: Path, *, home_id: str, home_epoch: int,
                 context: AuthenticatedContext, issuer: IssuerIdentity, witness_key: bytes,
                 receipt_key: bytes):
        self.home_root, self.witness_root = home_root, witness_root
        self.home_id, self.home_epoch = home_id, home_epoch
        self.context, self.issuer = context, issuer
        self._witness_key, self._receipt_key = witness_key, receipt_key
        self._lock = _FileLock(home_root / "lock")
        self._local = threading.RLock()
        self._depth = 0

    # -- enrollment and opening -------------------------------------------------
    @staticmethod
    def _roots(home_root, witness_root) -> tuple[Path, Path]:
        home, witness = Path(home_root), Path(witness_root)
        if not home.is_absolute() or not witness.is_absolute():
            raise _refuse("untrusted_home")
        for one, other in ((home, witness), (witness, home)):
            if one == other or other in one.parents:
                raise _refuse("untrusted_home")
        return home, witness

    @classmethod
    def enroll(cls, home_root, witness_root, *, issuer: IssuerIdentity, home_epoch: int = 1) -> str:
        """Explicit owner provisioning of a fresh, empty home. Never automatic."""
        home, witness = cls._roots(home_root, witness_root)
        if home.exists() or home.is_symlink() or witness.exists() or witness.is_symlink():
            raise _refuse("home_already_provisioned")
        for parent in (home.parent, witness.parent):
            if not parent.is_dir() or os.path.realpath(parent) != os.path.normpath(os.fspath(parent)):
                raise _refuse("untrusted_home")
        _mkdir_private(witness)
        witness_key, receipt_key = os.urandom(32), os.urandom(32)
        _write_new(witness / "witness.key", witness_key)
        _write_new(witness / "receipt.key", receipt_key)
        _fsync_dir(witness)
        _mkdir_private(home)
        _mkdir_private(home / "operations")
        home_id = os.urandom(16).hex()
        enrollment = {"schema": HOME_SCHEMA, "home_id": home_id, "home_epoch": home_epoch,
                      "issuer": issuer.as_dict(),
                      "witness_key_id": hashlib.sha256(witness_key).hexdigest(),
                      "receipt_key_id": hashlib.sha256(receipt_key).hexdigest()}
        _write_new(home / "home.json", canonical({"payload": enrollment,
                                                   "mac": _mac(witness_key, HOME_SCHEMA, enrollment)}))
        index = {"schema": INDEX_SCHEMA, "home_id": home_id, "home_epoch": home_epoch,
                 "requests": {}, "lookups": {}, "digests": {}, "resources": {}}
        _write_new(home / "index.json", canonical(index))
        _fsync_dir(home)
        state = {"schema": WITNESS_SCHEMA, "home_id": home_id, "home_epoch": home_epoch,
                 "enrollment_sha256": hashlib.sha256(canonical(enrollment)).hexdigest(),
                 "commit_sequence": 0, "index_sha256": hashlib.sha256(canonical(index)).hexdigest(),
                 "operations": {}, "pending": None}
        # The witness is written last: incomplete provisioning never opens.
        _write_new(witness / "witness.json", canonical({"payload": state,
                                                         "mac": _mac(witness_key, WITNESS_SCHEMA, state)}))
        _fsync_dir(witness)
        return home_id

    @classmethod
    def open(cls, home_root, witness_root, *, home_id: str, home_epoch: int,
             context: AuthenticatedContext, issuer: IssuerIdentity) -> OperationHome:
        """Verify an enrolled home from trusted configuration; never create one."""
        home, witness = cls._roots(home_root, witness_root)
        check_hex32(home_id)
        _check_root(home)
        _check_root(witness)
        keys = []
        for name in ("witness.key", "receipt.key"):
            payload = _read(witness / name, limit=64, missing="lost_custody_not_new_home")
            if len(payload) != 32:
                raise _refuse("lost_custody_not_new_home")
            keys.append(payload)
        result = cls(home, witness, home_id=home_id, home_epoch=home_epoch, context=context,
                     issuer=issuer, witness_key=keys[0], receipt_key=keys[1])
        enrollment = result._enrollment()
        if enrollment["issuer"] != issuer.as_dict():
            raise _refuse("untrusted_issuer")
        result._witness()  # authenticated currentness must be available now
        return result

    def _enrollment(self) -> dict:
        record = strict_loads(_read(self.home_root / "home.json", limit=_SMALL, missing="untrusted_home"),
                              limit=_SMALL)
        if type(record) is not dict or set(record) != {"payload", "mac"} or type(record["payload"]) is not dict:
            raise _refuse("untrusted_home")
        payload = record["payload"]
        if (payload.get("witness_key_id") != hashlib.sha256(self._witness_key).hexdigest()
                or payload.get("receipt_key_id") != hashlib.sha256(self._receipt_key).hexdigest()):
            raise _refuse("lost_custody_not_new_home")
        if not hmac.compare_digest(str(record["mac"]), _mac(self._witness_key, HOME_SCHEMA, payload)):
            raise _refuse("untrusted_home")
        if (payload.get("schema") != HOME_SCHEMA or payload.get("home_id") != self.home_id
                or payload.get("home_epoch") != self.home_epoch):
            raise _refuse("untrusted_home")
        return payload

    def _witness(self) -> dict:
        raw = _read(self.witness_root / "witness.json", limit=_WITNESS_LIMIT, missing="currentness_unproved")
        record = strict_loads(raw, limit=_WITNESS_LIMIT)
        if type(record) is not dict or set(record) != {"payload", "mac"} or type(record["payload"]) is not dict:
            raise _refuse("currentness_unproved")
        state = record["payload"]
        if not hmac.compare_digest(str(record["mac"]), _mac(self._witness_key, WITNESS_SCHEMA, state)):
            raise _refuse("currentness_unproved")
        enrollment = self._enrollment()
        if (state.get("schema") != WITNESS_SCHEMA or state.get("home_id") != self.home_id
                or state.get("home_epoch") != self.home_epoch
                or state.get("enrollment_sha256") != hashlib.sha256(canonical(enrollment)).hexdigest()):
            raise _refuse("untrusted_home")
        return state

    def _write_witness(self, state: dict) -> None:
        _atomic_write(self.witness_root / "witness.json",
                      canonical({"payload": state, "mac": _mac(self._witness_key, WITNESS_SCHEMA, state)}))

    def _index(self, state: dict) -> dict:
        raw = _read(self.home_root / "index.json", limit=LIMITS["journal_bytes"], missing="lost_index")
        if hashlib.sha256(raw).hexdigest() != state["index_sha256"]:
            try:
                index = strict_loads(raw, limit=LIMITS["journal_bytes"])
                listed = {op for ops in index["lookups"].values() for op in ops}
            except (RecordRefused, KeyError, TypeError, AttributeError):
                raise _refuse("current_witness_mismatch") from None
            raise _refuse("rollback_not_absence" if set(state["operations"]) - listed
                          else "current_witness_mismatch")
        index = strict_loads(raw, limit=LIMITS["journal_bytes"])
        if (type(index) is not dict or index.get("schema") != INDEX_SCHEMA
                or index.get("home_id") != self.home_id or canonical(index) != raw):
            raise _refuse("current_witness_mismatch")
        return index

    @contextlib.contextmanager
    def serialized(self) -> Iterator[None]:
        """Reentrant within this process; one writer per home across processes."""
        with self._local:
            if self._depth == 0:
                self._lock.__enter__()
            self._depth += 1
            try:
                yield
            finally:
                self._depth -= 1
                if self._depth == 0:
                    self._lock.__exit__(None, None, None)

    # -- lookup -----------------------------------------------------------------
    def lookup(self, intent: str, *, lookup_binding: dict, request_id: str | None = None,
               request_hash: str | None = None) -> tuple[str, str | None]:
        """Trusted lookup disposition for initial/resume/inspect (section 11.5)."""
        if intent not in ("initial", "resume", "inspect"):
            raise _refuse("unsupported_intent")
        state = self._witness()
        index = self._index(state)
        if lookup_binding.get("home_id") != self.home_id or lookup_binding.get("home_epoch") != self.home_epoch:
            raise _refuse("loss_reset_forbidden")
        if (lookup_binding.get("realm_id"), lookup_binding.get("actor_id")) != (
                self.context.realm_id, self.context.actor_id):
            raise _refuse("event_context_mismatch")
        key = lookup_key(lookup_binding)
        operations = list(index["lookups"].get(key, []))
        if state["pending"] is not None and (intent == "initial" or state["pending"].get("operation_id") in operations):
            raise _refuse("reserved_incomplete_admission" if state["pending"]["transition"] == "issue"
                          else "custody_transition_pending")
        if intent == "initial":
            prior = index["requests"].get(request_id)
            if prior is not None:
                if prior["request_sha256"] != request_hash:
                    raise _refuse("request_conflict")
                return "replay", prior["operation_id"]
            if operations:
                phases = {state["operations"].get(op, {}).get("committed_phase") for op in operations}
                raise _refuse("completed_operation_not_new" if phases == {"terminal"} else "fresh_reset_forbidden")
            return "never_issued", None
        if not operations:
            raise _refuse("missing_resume_never_fresh")
        if len(operations) != 1 or len(set(operations)) != 1:
            raise _refuse("ambiguous_operation")
        operation = operations[0]
        if operation not in state["operations"]:
            raise _refuse("index_header_mismatch")
        loaded = self.load(operation)
        if loaded.header["lookup_binding"] != lookup_binding:
            raise _refuse("index_header_mismatch")
        return "resume", operation

    def operations_for_digest(self, digest: str) -> list[str]:
        """Candidates for D0; each is still fully verified by ``load``."""
        check_sha(digest)
        state = self._witness()
        index = self._index(state)
        operations = list(index["digests"].get(digest, []))
        if any(operation not in state["operations"] for operation in operations):
            raise _refuse("index_header_mismatch")
        return operations

    # -- issuance ---------------------------------------------------------------
    def issue(self, header: dict) -> dict:
        """Durably admit one operation before any effect; refuse every conflict."""
        with self.serialized():
            state = self._witness()
            index = self._index(state)
            if state["pending"] is not None:
                raise _refuse("reserved_incomplete_admission")
            for name, value in (("issuer_id", self.issuer.issuer_id),
                                ("issuer_policy_version", self.issuer.issuer_policy_version),
                                ("producer_adapter_identity", self.issuer.producer_adapter_identity)):
                if header.get(name) != value:
                    raise _refuse("untrusted_issuer")
            if header.get("home_id") != self.home_id or header.get("home_epoch") != self.home_epoch:
                raise _refuse("untrusted_home")
            if header.get("realm_id") != self.context.realm_id:
                raise _refuse("foreign_realm")
            if header.get("actor_id") != self.context.actor_id:
                raise _refuse("foreign_actor")
            operation = check_hex32(header["operation_id"])
            if (operation in state["operations"] or os.path.lexists(self.home_root / "operations" / operation)
                    or any(row["operation_id"] == operation for row in index["requests"].values())):
                raise _refuse("operation_id_collision")
            disposition, _ = self.lookup("initial", lookup_binding=header["lookup_binding"],
                                         request_id=header["request_id"],
                                         request_hash=request_sha256(header))
            if disposition != "never_issued":
                raise _refuse("request_conflict")
            claimed = {key: op for key, op in index["resources"].items()
                       if state["operations"].get(op, {}).get("committed_phase") != "terminal"}
            keys = resource_keys(header)
            if any(key in claimed for key in keys):
                raise _refuse("operation_already_claimed")
            digest = header_sha256(header)
            admitted = new_event(header, digest, sequence=0, previous=None, kind="admitted",
                                 evidence=[{"kind": "admission", "header_sha256": digest}])
            body = {"schema": RECEIPT_SCHEMA, "home_id": self.home_id, "home_epoch": self.home_epoch,
                    "realm_id": self.context.realm_id, "actor_id": self.context.actor_id,
                    **self.issuer.as_dict(), "request_id": header["request_id"],
                    "operation_id": operation, "header_sha256": digest,
                    "lookup_binding_sha256": lookup_key(header["lookup_binding"]),
                    "admission_event_sha256": admitted["event_sha256"],
                    "receipt_key_id": hashlib.sha256(self._receipt_key).hexdigest()}
            receipt = {"body": body, "mac": _mac(self._receipt_key, RECEIPT_SCHEMA, body)}
            envelope = validate_envelope({"header": header, "header_sha256": digest,
                                          "custody_receipt_ref": hashlib.sha256(canonical(receipt)).hexdigest()})
            new_index = {**index,
                         "requests": {**index["requests"], header["request_id"]: {
                             "operation_id": operation, "request_sha256": request_sha256(header)}},
                         "lookups": {**index["lookups"], lookup_key(header["lookup_binding"]): [operation]},
                         "digests": {**index["digests"], header["original_digest"]: [
                             *index["digests"].get(header["original_digest"], []), operation]},
                         "resources": {**index["resources"], **{key: operation for key in keys}}}
            index_bytes = canonical(new_index)
            successor = {"header_sha256": digest, "committed_sequence": 0,
                         "committed_event_sha256": admitted["event_sha256"],
                         "committed_phase": "admitted", "publication_ref": None}
            index_hash = hashlib.sha256(index_bytes).hexdigest()
            self._write_witness({**state, "pending": {"transition": "issue", "operation_id": operation,
                                                      "successor": successor, "index_sha256": index_hash}})
            directory = self.home_root / "operations" / operation
            _mkdir_private(directory)
            _write_new(directory / "admission.json", canonical(envelope))
            _write_new(directory / "receipt.json", canonical(receipt))
            _write_new(directory / "journal.jsonl", frame_event(admitted))
            _fsync_dir(directory)
            _atomic_write(self.home_root / "index.json", index_bytes)
            self._write_witness({**state, "commit_sequence": state["commit_sequence"] + 1,
                                 "index_sha256": index_hash, "pending": None,
                                 "operations": {**state["operations"], operation: successor}})
            return envelope

    # -- loading ----------------------------------------------------------------
    def load(self, operation: str) -> LoadedOperation:
        """Verify one operation against its receipt and the current witness."""
        check_hex32(operation)
        state = self._witness()
        if state["pending"] is not None and state["pending"].get("operation_id") == operation:
            raise _refuse("reserved_incomplete_admission" if state["pending"]["transition"] == "issue"
                          else "custody_transition_pending")
        committed = state["operations"].get(operation)
        directory = self.home_root / "operations" / operation
        if committed is None:
            # Records the witness never committed are not this home's operation,
            # even when they are byte-identical copies from another home.
            try:
                body = strict_loads(_read(directory / "receipt.json", limit=_SMALL,
                                          missing="missing_resume_never_fresh"), limit=_SMALL)["body"]
            except (RecordRefused, KeyError, TypeError) as exc:
                if getattr(exc, "code", None) == "missing_resume_never_fresh":
                    raise
                raise _refuse("not_typed_issuance_authority") from None
            raise _refuse("foreign_home" if isinstance(body, dict) and body.get("home_id") != self.home_id
                          else "not_typed_issuance_authority")
        _check_entry(directory, directory=True, code="admission_lost")
        envelope = validate_envelope(strict_loads(
            _read(directory / "admission.json", limit=LIMITS["admission_bytes"], missing="admission_lost"),
            limit=LIMITS["admission_bytes"]))
        header = envelope["header"]
        if envelope["header_sha256"] != committed["header_sha256"]:
            raise _refuse("immutable_issuance_mismatch")
        receipt_raw = _read(directory / "receipt.json", limit=_SMALL, missing="admission_lost")
        receipt = strict_loads(receipt_raw, limit=_SMALL)
        if (type(receipt) is not dict or set(receipt) != {"body", "mac"} or type(receipt["body"]) is not dict
                or hashlib.sha256(canonical(receipt)).hexdigest() != envelope["custody_receipt_ref"]):
            raise _refuse("not_typed_issuance_authority")
        body = receipt["body"]
        if body.get("home_id") != self.home_id:
            raise _refuse("foreign_home")
        if not hmac.compare_digest(str(receipt["mac"]), _mac(self._receipt_key, RECEIPT_SCHEMA, body)):
            raise _refuse("not_typed_issuance_authority")
        if (body.get("operation_id") != operation or body.get("header_sha256") != envelope["header_sha256"]
                or header["operation_id"] != operation or header["home_id"] != self.home_id
                or header["home_epoch"] != self.home_epoch
                or body.get("lookup_binding_sha256") != lookup_key(header["lookup_binding"])):
            raise _refuse("immutable_issuance_mismatch")
        if header["realm_id"] != self.context.realm_id:
            raise _refuse("foreign_realm")
        if header["actor_id"] != self.context.actor_id:
            raise _refuse("foreign_actor")
        events = parse_journal(_read(directory / "journal.jsonl", limit=LIMITS["journal_bytes"],
                                     missing="admission_lost"))
        if not events or events[0]["event_sha256"] != body.get("admission_event_sha256"):
            raise _refuse("immutable_issuance_mismatch")
        last = len(events) - 1
        if last > committed["committed_sequence"]:
            raise _refuse("uncommitted_or_forged_tail")
        if last < committed["committed_sequence"]:
            raise _refuse("history_rollback")
        if events[-1]["event_sha256"] != committed["committed_event_sha256"]:
            raise _refuse("current_witness_mismatch")
        progress = derive_progress(header, events)
        if progress.phase != committed["committed_phase"]:
            raise _refuse("current_witness_mismatch")
        return LoadedOperation(envelope, header, envelope["header_sha256"], events, progress)

    # -- append -----------------------------------------------------------------
    def append(self, operation: str, kind: str, **fields: Any) -> dict:
        """Compare-and-advance one legal event under the home serializer."""
        with self.serialized():
            loaded = self.load(operation)
            state = self._witness()
            index = self._index(state)
            event = new_event(loaded.header, loaded.header_sha256,
                              sequence=loaded.progress.committed_sequence + 1,
                              previous=loaded.progress.committed_event_sha256, kind=kind, **fields)
            progress = derive_progress(loaded.header, [*loaded.events, event])
            framed = frame_event(event)
            journal = self.home_root / "operations" / operation / "journal.jsonl"
            if os.path.getsize(journal) + len(framed) > LIMITS["journal_bytes"]:
                raise _refuse("record_limit_exceeded")
            successor = {"header_sha256": loaded.header_sha256,
                         "committed_sequence": event["sequence"],
                         "committed_event_sha256": event["event_sha256"],
                         "committed_phase": progress.phase,
                         "publication_ref": (progress.publication or {}).get("ref")}
            self._write_witness({**state, "pending": {
                "transition": "append", "operation_id": operation,
                "predecessor": state["operations"][operation], "successor": successor,
                "index_sha256": state["index_sha256"]}})
            _append(journal, framed)
            self._write_witness({**state, "commit_sequence": state["commit_sequence"] + 1, "pending": None,
                                 "operations": {**state["operations"], operation: successor}})
            del index
            return event

    def finalize_pending(self, *, recovery_authorized: bool) -> str:
        """Explicit recovery bookkeeping: finalize only an exactly committed transition."""
        if recovery_authorized is not True:
            raise _refuse("custody_transition_pending")
        with self.serialized():
            state = self._witness()
            pending = state["pending"]
            if pending is None:
                return "nothing_pending"
            operation = pending["operation_id"]
            successor = pending["successor"]
            directory = self.home_root / "operations" / operation
            raw = _read(self.home_root / "index.json", limit=LIMITS["journal_bytes"], missing="lost_index")
            try:
                events = parse_journal(_read(directory / "journal.jsonl", limit=LIMITS["journal_bytes"],
                                             missing="reserved_incomplete_admission"))
            except RecordRefused:
                raise _refuse("reserved_incomplete_admission") from None
            if (hashlib.sha256(raw).hexdigest() != pending["index_sha256"] or not events
                    or len(events) - 1 != successor["committed_sequence"]
                    or events[-1]["event_sha256"] != successor["committed_event_sha256"]):
                # The candidate is absent or different: keep the claim frozen.
                raise _refuse("reserved_incomplete_admission" if pending["transition"] == "issue"
                              else "custody_transition_pending")
            self._write_witness({**state, "commit_sequence": state["commit_sequence"] + 1,
                                 "index_sha256": pending["index_sha256"], "pending": None,
                                 "operations": {**state["operations"], operation: successor}})
            self.load(operation)
            return "finalized"

    def custody_view(self, operation: str | None) -> dict:
        """A fresh authenticated view of one operation; no record bytes copied."""
        state = self._witness()
        row = state["operations"].get(operation) if operation else None
        return {"schema": "astrid.requirements-custody.draft1", "home_id": self.home_id,
                "home_epoch": self.home_epoch, "realm_id": self.context.realm_id,
                "actor_id": self.context.actor_id,
                "issuance_state": ("never_issued" if row is None else
                                   "terminal" if row["committed_phase"] == "terminal" else "active"),
                "operation_id": operation if row else None,
                "header_sha256": row["header_sha256"] if row else None,
                "committed_sequence": row["committed_sequence"] if row else None,
                "committed_event_sha256": row["committed_event_sha256"] if row else None,
                "committed_phase": row["committed_phase"] if row else None,
                "publication_ref": row["publication_ref"] if row else None,
                "retained_witness_ref": hashlib.sha256(canonical(state)).hexdigest()}
