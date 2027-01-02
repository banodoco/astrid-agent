"""Plan 32 R18-5. Host custody of one admitted generation attempt.

Only digests, the opaque provider call ID, process evidence and settlement state enter SQLite.
The database and authority are selected by the host, never by a worker job.
No transaction spans a provider call, a download or a filesystem publication.
"""
from __future__ import annotations

import json
import os
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Mapping

from runtime_protocol import platform

from astrid.core._shared.result_manifest import RESULT_MANIFEST_NAME, validate_result_manifest
from astrid.core.execution.machine_run import MachineAttempt, MachineJob, MachineRunCancelled, MachineRunError
from astrid.core.foundation.hash import canonical_json_digest, sha256_file, validate_digest

from .host_errors import HostError

_NO_CALL = object()


def journal_directory() -> Path:
    """The owner-private directory holding every host's machine attempt journal."""
    from astrid.sdk.storage_root import resolve_runtime_data_root

    return resolve_runtime_data_root() / "machine-attempts"


def admit_job(job: MachineJob, *, account_id: str, project_id: str, binding: tuple,
              fence: int, baseline: Mapping[str, tuple[int, str]], requirements: Mapping | None) -> MachineJob:
    """Bind the host's immutable input witness and the registered provider to the job."""
    identity = {}
    for name in job.files.intersection(job.inputs):
        path = Path(job.inputs[name])
        witness = baseline.get(str(path.resolve()))
        if path.is_symlink() or witness is None or sha256_file(path) != witness[1]:
            raise MachineRunError("machine input differs from its admitted digest")
        identity[name] = witness[1]

    if "python" in identity:
        # The existing SDK freezes the canonical graph itself. Use those
        # exact bytes, never a new lookup by model name in a mutable catalog.
        from astrid.core.generation import entries
        from astrid.packs.vibecomfy.shared.bundle_inputs import staged_workflow_path

        members = {k: job.inputs.get(k) for k in ("python", "companion", "source")}
        with staged_workflow_path(workflow=None, **members) as (path, _):
            staged = {"python": path, "companion": path.with_suffix(".vibe.json"),
                      "source": path.with_name("source.json")}
            if any(sha256_file(member) != identity[name] for name, member in staged.items()):
                raise MachineRunError("machine workflow changed during staging")
            graph = entries._load_entry_workflow({"bundle": str(path)})
            observed = entries.requirements({"workflow": graph})
        if requirements is not None and requirements != observed:
            raise MachineRunError("machine requirements differ from the admitted workflow")
        requirements = observed
    if not isinstance(requirements, Mapping):
        raise MachineRunError("machine job lacks admitted workflow requirements")

    # Exclude scratch paths (which can change across restarts). Include the
    # actual build context, bindings, alignment and code approvals. This digest
    # identifies an admitted request. It cannot grant spending authority.
    approval = MachineJob.worker_digest({
        "entry": job.entry, "mode": job.mode, "align": job.align, "policy": job.policy,
        "requirements": requirements, "files": identity, "code_approvals": job.code_approvals,
        "execution": {k: v for k, v in job.inputs.items() if k not in job.files},
    })
    attempt = MachineAttempt(account_id, project_id, canonical_json_digest(binding),
                             job.task_id, job.attempt_id, approval, fence)
    admitted = replace(job, attempt=attempt, requirements=requirements, input_identity=identity)
    admitted.worker_document()  # Check the wire controls before acquisition or transport.
    return admitted


@dataclass(frozen=True)
class _ProcessEvidence:
    process_id: int
    returncode: int

    def __post_init__(self):
        if (type(self.process_id) is not int or not 0 < self.process_id < 2**63
                or type(self.returncode) is not int or self.returncode != 0):
            raise MachineRunError("machine publication requires successful process evidence")

    def receipt(self, attempt, call_id, destination_sha256, manifest_sha256):
        return canonical_json_digest([
            attempt.idempotency_key, attempt.approval_sha256, attempt.fence,
            call_id, destination_sha256, manifest_sha256, self.process_id, self.returncode,
        ])


class SQLiteMachineAttemptJournal:
    """A host-issued handle scoped to one owner, request and Runtime fence."""

    def __init__(self, attempt: MachineAttempt, *, excluded_roots: tuple[Path, ...]):
        from astrid.core.execution.generic_host import GenericPackHost
        from astrid.sdk.storage_root import resolve_machine_attempt_directory

        self._attempt = attempt
        try:
            # One shared location for this journal and the approval reader: a
            # checkout's own default cannot hold it, and a location that
            # already holds attempts is never traded for an empty one.
            directory = resolve_machine_attempt_directory()
        except ValueError as exc:
            raise MachineRunError(str(exc)) from exc
        if any(directory.resolve().is_relative_to(root.resolve()) for root in excluded_roots):
            raise MachineRunError("machine journal must be outside project, pack and attempt roots")
        self._directory_identity = GenericPackHost._ensure_private_attempt_directory(directory)
        self._path = directory / "attempts.sqlite3"
        try:
            fd = os.open(self._path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            pass
        else:
            try:
                platform.owner_only(fd)
            finally:
                os.close(fd)
        self._file_identity = self._check_file(self._path)
        with self._transaction(attempt) as db:
            # Even a new handle must not silently change the owner of the
            # same Runtime task and attempt to get another submission slot.
            db.execute("""CREATE TABLE IF NOT EXISTS attempts (
                identity TEXT PRIMARY KEY, runtime_attempt TEXT UNIQUE NOT NULL,
                approval TEXT NOT NULL, fence INTEGER NOT NULL, call_id TEXT,
                cancellation TEXT, destination TEXT, manifest TEXT, receipt TEXT
            )""")
            # R18-6.1. Leave existing attempts intact. An old reservation has
            # no process witness and cannot acquire one from a later fetch.
            db.execute("""CREATE TABLE IF NOT EXISTS publication_evidence (
                identity TEXT PRIMARY KEY, process_id INTEGER NOT NULL,
                returncode INTEGER NOT NULL, binding TEXT NOT NULL
            )""")
            # Plan 133 M8. The provider, lifetime and earliest start of each machine
            # the host may start, so the host's reaper knows a call's job and
            # deadline. Only the provider kind and the opaque call ID enter here.
            db.execute("""CREATE TABLE IF NOT EXISTS machine_calls (
                identity TEXT PRIMARY KEY, kind TEXT NOT NULL, max_lifetime_s REAL NOT NULL,
                reserved_at REAL NOT NULL, call_id TEXT UNIQUE
            )""")

    @staticmethod
    def _check_file(path):
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not platform.is_owner_only(path if os.name == "nt" else info, directory=False)):
            raise MachineRunError("machine journal must be a private regular file")
        return info.st_dev, info.st_ino

    @contextmanager
    def _transaction(self, attempt):
        if attempt != self._attempt:
            raise MachineRunError("machine journal owner, approval or fence mismatch")
        directory = self._path.parent
        info = directory.lstat()
        if ((info.st_dev, info.st_ino) != self._directory_identity
                or directory.resolve() != directory or not platform.is_owner_only(directory, directory=True)
                or self._check_file(self._path) != self._file_identity):
            raise MachineRunError("machine journal identity changed")
        for suffix in ("-journal", "-wal", "-shm"):
            try:
                self._check_file(Path(str(self._path) + suffix))
            except FileNotFoundError:
                pass
        with closing(sqlite3.connect(self._path.as_uri() + "?mode=rw", uri=True)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _row(db, attempt, call_id=_NO_CALL):
        row = db.execute("SELECT * FROM attempts WHERE identity=?", (attempt.idempotency_key,)).fetchone()
        if (row is None or row["approval"] != attempt.approval_sha256 or row["fence"] != attempt.fence
                or call_id is not _NO_CALL and (not call_id or row["call_id"] != call_id)):
            raise MachineRunError("machine attempt owner, approval, fence or call ID mismatch")
        return row

    @classmethod
    def _insert_submit(cls, db, attempt: MachineAttempt) -> bool:
        result = db.execute(
            """INSERT INTO attempts(identity,runtime_attempt,approval,fence) VALUES(?,?,?,?)
               ON CONFLICT DO NOTHING""",
            (attempt.idempotency_key, canonical_json_digest([attempt.task_id, attempt.attempt_id]),
             attempt.approval_sha256, attempt.fence))
        if result.rowcount:
            return True
        cls._row(db, attempt)
        return False

    def reserve_submit(self, attempt: MachineAttempt) -> bool:
        with self._transaction(attempt) as db:
            return self._insert_submit(db, attempt)

    @staticmethod
    def _bind_paid_call(db, attempt: MachineAttempt, approval_ref: str) -> None:
        """Bind one host-issued paid approval to one attempt, request and fence for good."""
        db.execute("""CREATE TABLE IF NOT EXISTS paid_calls (
            reference TEXT PRIMARY KEY, identity TEXT UNIQUE NOT NULL,
            approval TEXT NOT NULL, fence INTEGER NOT NULL
        )""")
        binding = (attempt.idempotency_key, attempt.approval_sha256, attempt.fence)
        db.execute("INSERT INTO paid_calls VALUES(?,?,?,?) ON CONFLICT DO NOTHING", (approval_ref, *binding))
        row = db.execute("SELECT identity,approval,fence FROM paid_calls WHERE reference=?",
                         (approval_ref,)).fetchone()
        if row is None or tuple(row) != binding:
            raise HostError("paid approval is already bound to another attempt, request or fence")

    def reserve_paid_script_call(self, attempt: MachineAttempt, *, approval_ref: str) -> bool:
        """Bind the approval and take the one submit slot in a single transaction.

        True only for the unique winner; a replay of the same attempt gets False
        and any other attempt on the same approval is refused.
        """
        with self._transaction(attempt) as db:
            self._bind_paid_call(db, attempt, approval_ref)
            return self._insert_submit(db, attempt)

    def mark_paid_script_transport(self, attempt: MachineAttempt) -> None:
        """Record, durably, that the paid boundary is about to be crossed."""
        _mark_paid_transport(self, attempt)

    def commit_paid_script_call(self, attempt: MachineAttempt, call_id: str) -> None:
        """Record the durable provider call ID of a completed paid script call."""
        _commit_submission(self, attempt, call_id)

    def call_id(self, attempt: MachineAttempt) -> str | None:
        with self._transaction(attempt) as db:
            return self._row(db, attempt)["call_id"]

    def commit_call_id(self, attempt: MachineAttempt, call_id: str) -> None:
        if not isinstance(call_id, str) or not call_id.strip():
            raise MachineRunError("submission uncertain: missing durable call ID")
        with self._transaction(attempt) as db:
            row = self._row(db, attempt)
            if row["call_id"] is None:
                db.execute("UPDATE attempts SET call_id=? WHERE identity=?", (call_id, attempt.idempotency_key))
                db.execute("UPDATE machine_calls SET call_id=? WHERE identity=? AND call_id IS NULL",
                           (call_id, attempt.idempotency_key))
            elif row["call_id"] != call_id:
                raise MachineRunError("submission uncertain: conflicting durable call ID")

    def reserve_machine(self, job: MachineJob, now: float) -> None:
        """Record the declared lifetime of the machine this reserved attempt may start.

        Called once the submit slot is won and before any provider call, so the
        host's reaper can account for the call from the moment it may exist.
        A policy that declares no lifetime records nothing: the reaper then
        never lists that provider's calls, so it never stops one.
        """
        from astrid.packs.generation.extensions.points.machine_protocol import (
            MachineLifetimeUndeclared, declared_lifetime,
        )

        try:
            lifetime = declared_lifetime(job.policy)
        except MachineLifetimeUndeclared:
            return
        with self._transaction(self._attempt) as db:
            db.execute("INSERT INTO machine_calls(identity,kind,max_lifetime_s,reserved_at) VALUES(?,?,?,?) "
                       "ON CONFLICT DO NOTHING",
                       (self._attempt.idempotency_key, job.policy.get("kind"), lifetime, now))
    def bind_remote_step(self, attempt: MachineAttempt) -> None:
        """Bind one host-issued remote step approval to one attempt, request and fence.

        Plan 25 C25-03. A second approval, a changed record or a later fence
        cannot fund the same attempt, even across task retries and restarts.
        """
        reference = attempt.approval_sha256
        with self._transaction(attempt) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS remote_steps (
                reference TEXT PRIMARY KEY, identity TEXT UNIQUE NOT NULL,
                approval TEXT NOT NULL, fence INTEGER NOT NULL
            )""")
            binding = (attempt.idempotency_key, attempt.approval_sha256, attempt.fence)
            db.execute("INSERT INTO remote_steps VALUES(?,?,?,?) ON CONFLICT DO NOTHING",
                       (reference, *binding))
            row = db.execute("SELECT identity,approval,fence FROM remote_steps WHERE reference=?",
                             (reference,)).fetchone()
            if row is None or tuple(row) != binding:
                raise MachineRunError("remote step approval is already bound to another attempt, request or fence")

    def reserve_cancel(self, attempt: MachineAttempt, call_id: str) -> None:
        with self._transaction(attempt) as db:
            row = self._row(db, attempt, call_id)
            if row["manifest"] is not None:
                raise MachineRunError("machine publication already reserved")
            self._check_cancel(row)
            db.execute("UPDATE attempts SET cancellation='pending' WHERE identity=?", (attempt.idempotency_key,))

    def commit_cancel(self, attempt: MachineAttempt, call_id: str) -> None:
        with self._transaction(attempt) as db:
            if self._row(db, attempt, call_id)["cancellation"] != "pending":
                raise MachineRunError("machine cancellation was not reserved")
            db.execute("UPDATE attempts SET cancellation='confirmed' WHERE identity=?", (attempt.idempotency_key,))

    def accept_reply(self, attempt: MachineAttempt, call_id: str, reply_sha256: str) -> bool:
        """Accept the one terminal reply of the admitted call. True only on first acceptance.

        A reply after a stop was requested or confirmed, or a different reply
        for the same call, is fenced. Only digests enter the store.
        """
        with self._transaction(attempt) as db:
            row = self._row(db, attempt, call_id)
            self._check_cancel(row)
            db.execute("""CREATE TABLE IF NOT EXISTS remote_replies (
                identity TEXT PRIMARY KEY, call_id TEXT NOT NULL, reply TEXT NOT NULL
            )""")
            stored = db.execute("SELECT call_id,reply FROM remote_replies WHERE identity=?",
                                (attempt.idempotency_key,)).fetchone()
            if stored is not None:
                if (stored["call_id"], stored["reply"]) != (call_id, validate_digest(reply_sha256)):
                    raise MachineRunError("remote reply differs from the accepted reply")
                return False
            db.execute("INSERT INTO remote_replies VALUES(?,?,?)",
                       (attempt.idempotency_key, call_id, validate_digest(reply_sha256)))
            return True

    @staticmethod
    def _check_cancel(row):
        if row["cancellation"] == "confirmed":
            raise MachineRunCancelled("remote cancellation already confirmed")
        if row["cancellation"] == "pending":
            raise MachineRunError("remote cancellation uncertain: stop already requested")

    @classmethod
    def _publication(cls, db, attempt, call_id, destination, *, spool=False):
        """Return the fenced publication row, and with ``spool`` its reserved destination.

        A fresh host retries the same attempt in a new sibling spool. The
        journal stores only the reserved destination's digest, so it
        authenticates the one sibling whose output path has that digest.
        A missing or ambiguous, linked or shared spool stays uncertain.
        """
        row = cls._row(db, attempt, call_id)
        cls._check_cancel(row)
        reserved = destination
        if row["destination"] is not None and row["destination"] != canonical_json_digest(str(destination)):
            try:
                matches = [root for root in destination.parent.parent.iterdir()
                           if root != destination.parent
                           and canonical_json_digest(str(root / "outputs")) == row["destination"]]
            except OSError as exc:
                raise MachineRunError("machine publication uncertain: destination changed and the "
                                      "original attempt spool cannot be listed") from exc
            if not matches:
                raise MachineRunError("machine publication uncertain: destination changed and the "
                                      "original attempt spool is missing")
            reserved = matches[0] / "outputs"
            try:
                spool_info, output_info = matches[0].lstat(), reserved.lstat()
            except OSError as exc:
                raise MachineRunError("machine publication uncertain: the original attempt spool "
                                      "has no installed output") from exc
            if (len(matches) != 1 or not stat.S_ISDIR(spool_info.st_mode) or not stat.S_ISDIR(output_info.st_mode)
                    or reserved.resolve() != reserved
                    or not platform.is_owner_only(matches[0], directory=True)):
                raise MachineRunError("machine publication uncertain: original attempt spool custody conflicts")
        return (row, reserved) if spool else row

    def publication(self, attempt: MachineAttempt, call_id: str, destination: Path) -> str | None:
        with self._transaction(attempt) as db:
            return self._publication(db, attempt, call_id, destination)["manifest"]

    def reserve_publication(self, attempt: MachineAttempt, call_id: str,
                            destination: Path, manifest_sha256: str, *,
                            evidence: _ProcessEvidence | None = None) -> bool:
        with self._transaction(attempt) as db:
            row = self._publication(db, attempt, call_id, destination)
            if evidence is None:
                raise MachineRunError("machine publication lacks process evidence")
            if row["manifest"] is not None:
                if row["manifest"] != manifest_sha256:
                    raise MachineRunError("machine publication manifest changed")
                reserved, _ = self._evidence(db, attempt, row)
                if reserved != evidence:
                    raise MachineRunError("machine publication process evidence changed")
                return False
            destination_sha256 = canonical_json_digest(str(destination))
            db.execute("INSERT INTO publication_evidence VALUES(?,?,?,?)",
                       (attempt.idempotency_key, evidence.process_id, evidence.returncode,
                        evidence.receipt(attempt, call_id, destination_sha256, manifest_sha256)))
            db.execute("UPDATE attempts SET destination=?,manifest=? WHERE identity=?",
                       (destination_sha256, validate_digest(manifest_sha256), attempt.idempotency_key))
            return True

    @staticmethod
    def _evidence(db, attempt, publication) -> tuple[_ProcessEvidence, str]:
        row = db.execute("SELECT * FROM publication_evidence WHERE identity=?",
                         (attempt.idempotency_key,)).fetchone()
        if row is None:
            raise MachineRunError("machine publication lacks reserved process evidence")
        evidence = _ProcessEvidence(row["process_id"], row["returncode"])
        digest = evidence.receipt(
            attempt, publication["call_id"], publication["destination"], publication["manifest"])
        if row["binding"] != digest:
            raise MachineRunError("machine publication process evidence conflicts with reservation")
        return evidence, digest

    def process_evidence(self, attempt, call_id, destination, manifest_sha256):
        with self._transaction(attempt) as db:
            row = self._publication(db, attempt, call_id, destination)
            if row["manifest"] != manifest_sha256:
                raise MachineRunError("machine publication manifest changed")
            return self._evidence(db, attempt, row)

    def commit_publication(self, attempt: MachineAttempt, call_id: str, receipt_sha256: str) -> None:
        with self._transaction(attempt) as db:
            row = self._row(db, attempt, call_id)
            _, expected = self._evidence(db, attempt, row)
            if row["manifest"] is None or expected != receipt_sha256 or row["receipt"] not in (None, receipt_sha256):
                raise MachineRunError("machine publication receipt conflicts with reservation")
            if row["receipt"] is None:
                db.execute("UPDATE attempts SET receipt=? WHERE identity=?",
                           (validate_digest(receipt_sha256), attempt.idempotency_key))


def _check_destination(job: MachineJob, destination: Path) -> None:
    if (destination != job.scratch / "outputs" or destination.resolve() != destination
            or destination.is_symlink() or destination.exists() and not destination.is_dir()):
        raise MachineRunError("machine publication requires the exact attempt output directory")


def _verified_files(directory: Path, manifest_sha256: str, attempt: MachineAttempt) -> dict[str, str]:
    """The ordinary generation manifest doubles as an atomic destination receipt."""
    manifest = directory / RESULT_MANIFEST_NAME
    if (directory.resolve() != directory or not manifest.is_file() or manifest.is_symlink()
            or sha256_file(manifest) != manifest_sha256):
        raise MachineRunError("machine publication uncertain: missing or mismatched result manifest")
    body = json.loads(manifest.read_bytes())
    if not isinstance(body, dict):
        raise MachineRunError("machine result manifest must be an object")
    verified = validate_result_manifest(body, staging_root=directory)
    receipt = body.get("managed_generation_result", body)
    if not isinstance(receipt, Mapping):
        raise MachineRunError("machine manifest differs from the admitted attempt")
    # The receipt (nested when present, otherwise the manifest itself) is
    # the witness and must supply the admitted identities. Any other layer
    # that supplies a task or attempt identity must agree with them too;
    # the universal validator does not resolve nested identities.
    if receipt.get("task_id") != attempt.task_id or receipt.get("attempt_id") != attempt.attempt_id:
        raise MachineRunError("machine manifest differs from the admitted attempt")
    layers = (body,) if receipt is body else (body, receipt)
    for source in layers:
        if (("task_id" in source and source["task_id"] != attempt.task_id)
                or ("attempt_id" in source and source["attempt_id"] != attempt.attempt_id)):
            raise MachineRunError("machine manifest differs from the admitted attempt")
        fence = source.get("fence", attempt.fence)
        if (type(fence) is not int or fence != attempt.fence
                or source.get("idempotency_key", attempt.idempotency_key) != attempt.idempotency_key):
            raise MachineRunError("machine result is fenced")
    files = {RESULT_MANIFEST_NAME: str(manifest)}
    for output in verified.outputs:
        if output.path in files:
            raise MachineRunError("machine manifest repeats an output")
        files[output.path] = str(directory / output.path)
    # No links or extra unverified bytes may ride along with the atomic rename.
    for path in directory.rglob("*"):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or path.relative_to(directory).as_posix() not in files):
            raise MachineRunError("machine result contains an unsafe or unlisted file")
    return files


def _fetch_verified(machine, handle, staging, attempt):
    fetched = machine.fetch(handle, staging)
    if fetched.get("returncode") != 0:
        raise MachineRunError("machine result has a nonzero exit code")
    if fetched.get("files") != _verified_files(staging, fetched.get("manifest_sha256"), attempt):
        raise MachineRunError("machine files differ from the verified result manifest")
    return fetched


def _install(staging, destination):
    if destination.exists():
        destination.rmdir()  # Never replace existing output or merge partial trees.
    staging.rename(destination)


def fetch_retained(machine, run, job, destination, cancelled):
    """The API 2 retained path has the same output checks and no submit journal."""
    _check_destination(job, destination)
    with TemporaryDirectory(dir=destination.parent) as temp:
        staging = Path(temp)
        fetched = _fetch_verified(machine, run, staging, job.require_attempt())
        # Only this fetch's verified successful process evidence installs output or releases warm.
        _ProcessEvidence(fetched.get("process_id"), fetched.get("returncode"))
        if cancelled():
            raise MachineRunCancelled("generation cancelled after the remote job exited")
        _check_destination(job, destination)
        _install(staging, destination)
        return {**fetched, "files": {name: str(destination / name) for name in fetched["files"]}}


def _reconcile(journal, attempt, call_id, destination, manifest_sha256):
    with journal._transaction(attempt) as db:
        _, reserved = journal._publication(db, attempt, call_id, destination, spool=True)
    files = _verified_files(reserved, manifest_sha256, attempt)
    evidence, receipt = journal.process_evidence(attempt, call_id, destination, manifest_sha256)
    journal.commit_publication(attempt, call_id, receipt)
    if reserved != destination:
        # A retry in a new spool never refetches or moves the reserved
        # publication. It copies the verified bytes and checks the copy
        # against the same manifest before the host harvests its own spool.
        import shutil

        with TemporaryDirectory(dir=destination.parent) as temp:
            staging = Path(temp)
            for name in files:
                (staging / name).parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(reserved / name, staging / name)
            copied = _verified_files(staging, manifest_sha256, attempt)
            if (destination.is_symlink() or destination.exists()
                    and (not destination.is_dir() or any(destination.iterdir()))):
                raise MachineRunError("machine publication requires the exact attempt output directory")
            _install(staging, destination)
        files = {name: str(destination / name) for name in copied}
    return {"files": files, "manifest_sha256": manifest_sha256,
            "process_id": evidence.process_id, "returncode": evidence.returncode}


class SubmissionUncertain(MachineRunError):
    """The provider may have accepted the call. A new task could duplicate it."""

    def __init__(self, reason):
        fix = "Reconcile the original attempt with the provider. Do not resubmit."
        super().__init__(f"machine submission uncertain: {reason}. {fix}",
                         code="machine_submission_uncertain", fix=fix)


def _mark_paid_transport(journal, attempt):
    """Distinguish a possible paid call from a reservation refused before transport.

    Idempotent per attempt: the paid boundary may be crossed once, and a second
    crossing records the same possible call instead of failing the submission.
    """
    with journal._transaction(attempt) as db:
        if journal._row(db, attempt)["call_id"] is not None:
            raise SubmissionUncertain("a competing lookup already recorded a provider call")
        db.execute("CREATE TABLE IF NOT EXISTS paid_transport (identity TEXT PRIMARY KEY)")
        db.execute("INSERT INTO paid_transport VALUES(?) ON CONFLICT DO NOTHING", (attempt.idempotency_key,))


def paid_submission_pending(reference, *, attempt=None):
    """Diagnostic only, after refusal. Never reserve, recover or authorize a call."""
    from astrid.core.foundation.paths import REPO_ROOT

    from .generic_host import GenericPackHost

    try:
        validate_digest(reference)
        directory = journal_directory()
        if directory.resolve().is_relative_to(REPO_ROOT):
            return False
        path = directory / "attempts.sqlite3"
        with GenericPackHost._open_attempt_directory(directory, private_root=directory):
            identity = SQLiteMachineAttemptJournal._check_file(path)
            for suffix in ("-journal", "-wal", "-shm"):
                try:
                    SQLiteMachineAttemptJournal._check_file(Path(str(path) + suffix))
                except FileNotFoundError:
                    pass
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
                if SQLiteMachineAttemptJournal._check_file(path) != identity:
                    return False
                row = db.execute("""
                    SELECT identity, approval, fence FROM paid_calls
                    JOIN attempts USING (identity, approval, fence)
                    JOIN paid_transport USING (identity)
                    WHERE reference=? AND call_id IS NULL
                """, (reference,)).fetchone()
    except (HostError, MachineRunError, OSError, TypeError, ValueError, sqlite3.Error):
        # A missing or unreadable witness cannot override the original refusal.
        return False
    return row is not None and (attempt is None or row == (
        attempt.idempotency_key, attempt.approval_sha256, attempt.fence))


def _recover_submission(machine, attempt, *, submit_error=None):
    try:
        return machine.recover(attempt)
    except Exception as exc:
        if submit_error is None:
            raise SubmissionUncertain("no authenticated recovery") from exc
        error = SubmissionUncertain("lost acknowledgement and no authenticated recovery")
        error.add_note(f"Provider lookup failed ({type(exc).__name__})")
        raise error from submit_error


def _commit_submission(journal, attempt, call_id):
    try:
        journal.commit_call_id(attempt, call_id)
    except Exception as exc:
        # A failed acknowledgement can follow a successful SQLite commit.
        # Continue only with the same ID under the original owner and fence.
        error = SubmissionUncertain("lost acknowledgement while recording the provider call ID")
        try:
            if journal.call_id(attempt) == call_id:
                return
        except (OSError, RuntimeError, sqlite3.Error) as lookup:
            error.add_note(f"Journal readback failed ({type(lookup).__name__})")
        raise error from exc


def run_per_call(machine, job, *, journal, destination, cancelled, poll_seconds, sleep, on_claim, on_failure):
    """Submit once or reattach, then arbitrate cancellation versus verified publication."""
    from astrid.core.execution.machine_run import _report_failure

    stage, call_id = "submit", None
    try:
        attempt = job.require_attempt()
        if (not isinstance(journal, SQLiteMachineAttemptJournal)
                or getattr(machine, "_attempt", None) != attempt):
            raise MachineRunError("per-call execution requires the host's journal and admitted attempt")
        _check_destination(job, destination)
        machine.validate_policy(job.policy)
        if journal.reserve_submit(attempt):
            journal.reserve_machine(job, time.time())
            if destination.exists() and any(destination.iterdir()):
                raise MachineRunError("machine destination is not empty")
            reached_transport = False

            def check_paid_request():
                # The last host check before transport. The adapter's cancellation
                # read and its own policy revalidation run before this, so the
                # host-held approval and account (with expiry and bounds) and the
                # admitted binding and request are reread here, once, immediately
                # before the provider is entered.
                from astrid.core.generation.placement import PaidCallApproval

                try:
                    approval = PaidCallApproval.read(getattr(journal, "_approval_ref", None))
                except ValueError as exc:
                    raise HostError(str(exc)) from exc
                request = MachineJob.worker_digest({
                    "entry": job.entry, "mode": job.mode, "align": job.align, "policy": job.policy,
                    "requirements": job.requirements, "files": job.input_identity,
                    "code_approvals": job.code_approvals,
                    "execution": {k: v for k, v in job.inputs.items() if k not in job.files},
                })
                if ((approval.account_id, approval.project_id, approval.provider_binding) != attempt.key[:3]
                        or job.require_attempt() != attempt or request != attempt.approval_sha256):
                    raise HostError("paid execution differs from the approved account, project, provider or request")

            def before_paid_call():
                # The provider is entered only after this returns, so everything
                # before it stays a refusal and only what follows can be uncertain.
                nonlocal reached_transport
                if machine.paid:
                    check_paid_request()
                    _mark_paid_transport(journal, attempt)
                reached_transport = True

            try:
                call_id = machine.submit(job, cancelled=cancelled, before_paid_call=before_paid_call)
            except Exception as exc:
                if not reached_transport:
                    raise
                call_id = _recover_submission(machine, attempt, submit_error=exc)
            _commit_submission(journal, attempt, call_id)
        else:
            stage = "recover"
            try:
                call_id = journal.call_id(attempt)
            except Exception as exc:
                raise SubmissionUncertain("could not read the reserved call ID") from exc
            if call_id is None:
                call_id = _recover_submission(machine, attempt)
                _commit_submission(journal, attempt, call_id)

        def check_cancel():
            nonlocal stage
            if cancelled():
                stage = "cancel"
                journal.reserve_cancel(attempt, call_id)
                machine.cancel(call_id)
                journal.commit_cancel(attempt, call_id)
                raise MachineRunCancelled("generation cancelled; remote cancellation confirmed")

        manifest = journal.publication(attempt, call_id, destination)
        if manifest is None:
            check_cancel()
        if on_claim is not None:
            on_claim(call_id)
        if manifest is not None:
            stage = "reconcile"
            return _reconcile(journal, attempt, call_id, destination, manifest)

        delay = min(1.0, poll_seconds)
        stage = "poll"
        while True:
            check_cancel()
            status = machine.poll(call_id)
            check_cancel()
            if status.get("id", call_id) != call_id:
                raise MachineRunError("remote status differs from the admitted call")
            state = status.get("state")
            manifest = journal.publication(attempt, call_id, destination)
            if manifest is not None:
                return _reconcile(journal, attempt, call_id, destination, manifest)
            if state == "exited":
                exit_code = status.get("exit_code", 0)
                if type(exit_code) is not int or exit_code != 0:
                    raise MachineRunError("remote call exited unsuccessfully")
                break
            if state not in {"queued", "pending", "running", "starting"}:
                raise MachineRunError(f"remote call is {state}")
            sleep(delay)
            delay = min(delay * 1.5, poll_seconds)

        stage = "fetch"
        with TemporaryDirectory(dir=destination.parent) as temp:
            staging = Path(temp)
            fetched = _fetch_verified(machine, call_id, staging, attempt)
            if fetched.get("id", call_id) != call_id:
                raise MachineRunError("machine result differs from the successful call")
            evidence = _ProcessEvidence(fetched.get("process_id"), fetched.get("returncode"))
            manifest = fetched["manifest_sha256"]
            stage = "publish"
            _check_destination(job, destination)
            check_cancel()
            if journal.reserve_publication(attempt, call_id, destination, manifest, evidence=evidence):
                _install(staging, destination)
            return _reconcile(journal, attempt, call_id, destination, manifest)
    except BaseException as exc:
        _report_failure(on_failure, exc, stage, None, call_id)
        raise
