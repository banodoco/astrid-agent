"""Plan 25 C25-03. Bind one approved remote step before any transfer.

A remote step is one operation a provider performs for a local task: a managed
service request or a staged transfer to a rented worker. It is never a
selectable machine, GPU, renderer or engine. The host issues the approval into
its private state; no SDK request, provider or workflow can issue one.

The approval binds project, task, attempt and Runtime fence to one provider,
operation, input digests, exact outbound fields, known costs, a storage expiry
and a total cost ceiling. Only its digest enters the host attempt store. The
store persists intent before transport, so a restart reattaches to the provider
call or reports uncertainty. It never submits a second time.

Only the transport that declares the approved provider and operation performs the step.

No transaction spans a provider call or a publication. The local project stays
authoritative: the step returns bytes for local verification.
"""
from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, fields
from pathlib import Path
from time import time
from types import MappingProxyType
from typing import Any, Mapping, Protocol

from astrid.core.execution.host_errors import HostError
from astrid.core.execution.machine_attempts import (
    SQLiteMachineAttemptJournal,
    SubmissionUncertain,
    _commit_submission,
    _recover_submission,
)
from astrid.core.execution.machine_run import MachineAttempt, MachineRunError
from astrid.core.foundation.hash import canonical_json_digest, validate_digest

RECORD_SUFFIX = ".step.json"
COSTS = ("operation_usd_micros", "storage_usd_micros", "transfer_usd_micros")


class RemoteStepRefused(HostError):
    """The remote step differs from its host approval. Nothing was transferred."""


def _exact_json(fields: Mapping[str, Any]) -> str:
    """Exact fields only: no NaN, no non-JSON value, and 1, 1.0 and true stay distinct."""
    return json.dumps(dict(fields), sort_keys=True, separators=(",", ":"), allow_nan=False)


class RemoteTransport(Protocol):
    """The provider transport of one remote step. It carries no approval authority."""

    provider: str
    operation: str

    def submit(self, outbound: Mapping[str, Any], *, cancelled) -> str:
        """Call ``cancelled`` immediately before entering the provider and return its call ID."""
        ...

    def recover(self, attempt: MachineAttempt) -> str:
        """Return the call ID the provider already holds for this attempt, or raise."""
        ...

    def cancel(self, call_id: str) -> None:
        ...


@dataclass(frozen=True)
class RemoteStepApproval:
    """One host-approved remote step. Costs are conservative bounds in millionths of a USD."""

    account_id: str
    project_id: str
    task_id: str
    attempt_id: str
    fence: int
    provider: str
    operation: str
    input_digests: Mapping[str, str]
    outbound: Mapping[str, Any]
    operation_usd_micros: int
    storage_usd_micros: int
    transfer_usd_micros: int
    max_usd_micros: int
    expires_at: int
    storage_expires_at: int

    def __post_init__(self) -> None:
        # A frozen record must not follow a caller's later edits to a mapping.
        for name in ("input_digests", "outbound"):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))
        if any(not isinstance(value, str) or not value.strip()
               for value in (self.account_id, self.project_id, self.task_id, self.attempt_id,
                             self.provider, self.operation)):
            raise ValueError("remote step requires a complete project, attempt, provider and operation")
        if type(self.fence) is not int or self.fence < 1:
            raise ValueError("remote step requires a positive Runtime fence")
        if any(not isinstance(key, str) or not key.strip() or validate_digest(digest) != digest
               for key, digest in self.input_digests.items()):
            raise ValueError("remote step requires a digest for every named input")
        try:
            _exact_json(self.outbound)
        except (TypeError, ValueError) as exc:
            raise ValueError("remote step outbound fields must be exact JSON") from exc
        costs = [getattr(self, name) for name in COSTS]
        if (type(self.max_usd_micros) is not int or self.max_usd_micros <= 0
                or any(type(cost) is not int or cost < 0 for cost in costs)):
            raise ValueError("remote step requires a known cost for the operation, storage and transfer")
        if sum(costs) > self.max_usd_micros:
            raise ValueError("remote step exceeds the approved total cost ceiling")
        if (type(self.expires_at) is not int or type(self.storage_expires_at) is not int
                or self.storage_expires_at < self.expires_at):
            raise ValueError("remote step requires an approval expiry and a storage expiry")

    @classmethod
    def read(cls, reference: str, *, excluded_roots: tuple[Path, ...] = ()) -> RemoteStepApproval:
        """Read the host's private record and check its current account, expiry and limits."""
        from astrid.core.contracts.errors import AstridError
        from astrid.core.execution.generic_host import GenericPackHost
        from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal
        from astrid.core.foundation.paths import REPO_ROOT
        from astrid.sdk.storage_root import resolve_runtime_data_root

        def private_record(path, directory_fd):
            identity = SQLiteMachineAttemptJournal._check_file(path)
            if directory_fd is None:
                source = path.open("rb")
            else:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
                source = os.fdopen(fd, "rb")
            with source:
                info = os.fstat(source.fileno())
                if (info.st_dev, info.st_ino) != identity or info.st_size > 16384:
                    raise ValueError("invalid remote step approval record")
                return json.load(source)

        try:
            validate_digest(reference)
            directory = resolve_runtime_data_root() / "machine-attempts"
            if any(directory.resolve().is_relative_to(root.resolve()) for root in (REPO_ROOT, *excluded_roots)):
                raise ValueError("unsafe approval directory")
            with GenericPackHost._open_attempt_directory(directory, private_root=directory) as (fd, _):
                document = private_record(directory / f"{reference}{RECORD_SUFFIX}", fd)
                if canonical_json_digest(document) != reference:
                    raise ValueError("approval changed")
                approval = cls(**document)
                account = private_record(directory / f"{approval.provider}.account.json", fd)
        except (HostError, AstridError, OSError, TypeError, ValueError, sqlite3.Error) as exc:
            raise ValueError(f"remote step requires a host approval ({exc})") from exc
        if account != {"account_id": approval.account_id}:
            raise ValueError("remote step differs from the current provider account")
        approval.check_current()
        return approval

    def document(self) -> dict[str, Any]:
        return {field.name: dict(getattr(self, field.name)) if field.name in ("input_digests", "outbound")
                else getattr(self, field.name) for field in fields(self)}

    @property
    def reference(self) -> str:
        return canonical_json_digest(self.document())

    def check_current(self) -> None:
        """The clock can pass an expiry while the step waits for a slot or a provider."""
        now = time()
        if self.expires_at <= now:
            raise ValueError("remote step approval expired")
        if self.storage_expires_at <= now:
            raise ValueError("remote step storage expiry has passed")

    def check_request(self, outbound: Mapping[str, Any], input_digests: Mapping[str, str]) -> None:
        """The transported request must be exactly the approved one, with no added or changed field."""
        try:
            sent = _exact_json(outbound)
        except (TypeError, ValueError) as exc:
            raise RemoteStepRefused("remote step outbound fields must be exact JSON") from exc
        if (sent != _exact_json(self.outbound) or not isinstance(input_digests, Mapping)
                or dict(input_digests) != dict(self.input_digests)):
            raise RemoteStepRefused("remote step request differs from the approved inputs or outbound fields")


@dataclass(frozen=True)
class RemoteStep:
    """An approval bound to the host's live project, task, attempt and fence."""

    approval: RemoteStepApproval
    excluded_roots: tuple[Path, ...]

    @classmethod
    def bind(cls, reference: str, *, project_id: str, task_id: str, attempt_id: str, fence: int,
            excluded_roots: tuple[Path, ...] = ()) -> RemoteStep:
        try:
            approval = RemoteStepApproval.read(reference, excluded_roots=excluded_roots)
        except ValueError as exc:
            raise RemoteStepRefused(str(exc)) from exc
        if (approval.project_id, approval.task_id, approval.attempt_id, approval.fence) != (
                project_id, task_id, attempt_id, fence):
            raise RemoteStepRefused("remote step approval is bound to another project, task, attempt or fence")
        return cls(approval, tuple(excluded_roots))

    @property
    def reference(self) -> str:
        return self.approval.reference

    @property
    def attempt(self) -> MachineAttempt:
        a = self.approval
        return MachineAttempt(a.account_id, a.project_id, canonical_json_digest([a.provider, a.operation]),
                              a.task_id, a.attempt_id, a.reference, a.fence)

    def _current(self) -> None:
        """Reread the host-held record: it can be replaced while the step waits."""
        try:
            approval = RemoteStepApproval.read(self.reference, excluded_roots=self.excluded_roots)
        except ValueError as exc:
            raise RemoteStepRefused(str(exc)) from exc
        if approval != self.approval:
            raise RemoteStepRefused("remote step approval changed")


def _journal_for(step: RemoteStep, journal) -> SQLiteMachineAttemptJournal:
    if not isinstance(journal, SQLiteMachineAttemptJournal) or journal._attempt != step.attempt:
        raise RemoteStepRefused("remote step requires the host's journal for its own admitted attempt")
    return journal


def _approved_transport(step: RemoteStep, transport: RemoteTransport) -> RemoteTransport:
    """Only the transport that declares the approved provider and operation may perform the step."""
    approved = (step.approval.provider, step.approval.operation)
    if (getattr(transport, "provider", None), getattr(transport, "operation", None)) != approved:
        raise RemoteStepRefused(
            f"remote step requires the approved provider and operation {approved[0]}/{approved[1]}")
    return transport


def submit_remote_step(step: RemoteStep, journal, transport: RemoteTransport, *, outbound: Mapping[str, Any],
                       input_digests: Mapping[str, str], cancelled=lambda: False, on_claim=None) -> str:
    """Persist intent, submit once or reattach, and return the provider call ID.

    A request that differs from the approval is refused before any durable
    write. A lost call ID is reconciled through the provider's authenticated
    recovery or reported as uncertain. Neither path submits again.
    """
    attempt = step.attempt
    journal = _journal_for(step, journal)
    _approved_transport(step, transport)
    step.approval.check_request(outbound, input_digests)
    step._current()
    try:
        journal.bind_remote_step(attempt)
    except MachineRunError as exc:
        raise RemoteStepRefused(str(exc)) from exc

    submitting = False

    def before_transport():
        # The cancellation callback can perform Runtime I/O. After it, reread
        # the host-held approval and compare the request once more.
        nonlocal submitting
        stop = cancelled()
        if not stop and not submitting:
            step._current()
            step.approval.check_request(outbound, input_digests)
            submitting = True
        return stop

    if journal.reserve_submit(attempt):
        try:
            call_id = transport.submit(dict(outbound), cancelled=before_transport)
        except Exception as exc:
            if not submitting:
                raise  # Refused or failed before the provider saw anything.
            call_id = _recover_submission(transport, attempt, submit_error=exc)
        _commit_submission(journal, attempt, call_id)
    else:
        # Restart or replay: the durable intent alone decides what may happen.
        try:
            call_id = journal.call_id(attempt)
        except Exception as exc:
            raise SubmissionUncertain("could not read the reserved call ID") from exc
        if call_id is None:
            call_id = _recover_submission(transport, attempt)
            _commit_submission(journal, attempt, call_id)
    if on_claim is not None:
        on_claim(call_id)
    return call_id


def cancel_remote_step(step: RemoteStep, journal, transport: RemoteTransport, call_id: str) -> None:
    """Reserve the stop durably, confirm it with the provider, then fence every later reply."""
    journal = _journal_for(step, journal)
    _approved_transport(step, transport)
    journal.reserve_cancel(step.attempt, call_id)
    transport.cancel(call_id)
    journal.commit_cancel(step.attempt, call_id)


def accept_reply(step: RemoteStep, journal, call_id: str, reply: Mapping[str, Any]) -> bool:
    """Accept the one terminal reply of the admitted call. True only on first acceptance.

    The reply must name the admitted call and, wherever it carries an identity,
    the same task, attempt, fence and idempotency key. A reply from another
    call, an earlier fence or after a stop is refused.
    """
    journal = _journal_for(step, journal)
    attempt = step.attempt
    if (not isinstance(call_id, str) or not call_id.strip() or not isinstance(reply, Mapping)
            or reply.get("id") != call_id):
        raise MachineRunError("remote reply differs from the admitted call")
    layers = [reply] + [layer for layer in (reply.get("result"),) if isinstance(layer, Mapping)]
    for layer in layers:
        if ("task_id" in layer and layer["task_id"] != attempt.task_id
                or "attempt_id" in layer and layer["attempt_id"] != attempt.attempt_id):
            raise MachineRunError("remote reply differs from the admitted attempt")
        if (type(layer.get("fence", attempt.fence)) is not int
                or layer.get("fence", attempt.fence) != attempt.fence
                or layer.get("idempotency_key", attempt.idempotency_key) != attempt.idempotency_key):
            raise MachineRunError("remote reply is fenced")
    return journal.accept_reply(attempt, call_id, canonical_json_digest(reply))
