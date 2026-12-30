"""Drive one generation job on a ``generation.machine`` contribution (Plan 32 T5).

Core owns the order and the money rule; the machine owns its provider:

    claim -> start -> poll ... (progress copied into the attempt) -> fetch -> settle/release

A cancelled local run calls the machine's ``cancel`` to stop the remote job.
Every path ends with ``release``; the machine verifies whether it can settle idle.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from astrid.core.contracts.errors import AstridError

POINT = "generation.machine"
#: Built-in placements that are not machine contributions.
BUILT_IN = frozenset({"local", "attached"})
#: The id ``entries.describe_workflow`` gives a workflow-file job: not an entry. The job's
#: ``entry`` is None and the pod runs the shipped bundle (``astrid generate workflow``).
WORKFLOW_FILE_ENTRY = "workflow"
#: Inputs that name local files; they ship inside the job directory.
FILE_INPUTS = frozenset({"python", "companion", "source", "managed_assets", "source_video", "entry_inputs"})


class MachineRunError(AstridError):
    """The remote job failed; the machine decides safe retention under its lease."""


class MachineRunCancelled(MachineRunError):
    """The local run was cancelled; the remote job was stopped."""


class MachineLifetimeUndeclared(MachineRunError):
    """The job declares no positive finite ``max_lifetime_s``; no machine starts for it.

    It lives here, beside ``MachineRunError``, because the generation.machine
    protocol exists twice in a host: the copy the registry loads the host
    adapter from, and the plain module every provider driver imports. Both
    refuse an undeclared job with this one class.
    """


@dataclass(frozen=True)
class MachineAttempt:
    """Host-admitted identity for one approved call (Plan 32 R18-1).

    The binding pins the contribution, admitted source and provider configuration.
    All identities are opaque references. Credentials never enter the journal.
    The approval digest and Runtime fence guard the row, so changing either
    cannot create another submission slot for the same attempt.
    """

    account_id: str
    project_id: str
    provider_binding: str
    task_id: str
    attempt_id: str
    approval_sha256: str
    fence: int

    def __post_init__(self) -> None:
        if any(not isinstance(value, str) or not value.strip() for value in self.key):
            raise MachineRunError("machine attempt requires a complete admitted identity")
        if type(self.fence) is not int or self.fence < 1:
            raise MachineRunError("machine attempt requires a positive Runtime fence")
        if (not isinstance(self.approval_sha256, str) or len(self.approval_sha256) != 64
                or any(c not in "0123456789abcdef" for c in self.approval_sha256)):
            raise MachineRunError("machine attempt requires an approval SHA-256 digest")

    @property
    def key(self) -> tuple[str, str, str, str, str]:
        return self.account_id, self.project_id, self.provider_binding, self.task_id, self.attempt_id

    @property
    def idempotency_key(self) -> str:
        encoded = json.dumps(self.key, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()


class MachineAttemptJournal(Protocol):
    """Host-only SQLite contract. R18-5 owns storage and settlement.

    Keep the database and sidecars private to the host account under trusted
    user state, outside all project and pack roots. Every operation checks the
    admitted owner, approval and current fence. Refuse stale or conflicting
    writes. Only a durable, unique insert winner may cross a side-effect boundary.
    """

    def reserve_submit(self, attempt: MachineAttempt) -> bool:
        """Insert intent with approval and fence before transport. Only True may submit."""
        ...

    def call_id(self, attempt: MachineAttempt) -> str | None:
        """On intent alone, recover by authenticated attempt lookup or report uncertainty."""
        ...

    def commit_call_id(self, attempt: MachineAttempt, call_id: str) -> None:
        """Commit the returned or recovered ID against the same fence before acknowledgement."""
        ...

    def reserve_publication(self, attempt: MachineAttempt, call_id: str,
                            destination: Path, manifest_sha256: str) -> bool:
        """Fence once per attempt. On replay reconcile the destination receipt or stop."""
        ...

    def commit_publication(self, attempt: MachineAttempt, call_id: str, receipt_sha256: str) -> None:
        """Record the verified destination receipt against the fenced publication."""
        ...


@dataclass(frozen=True)
class MachineJob:
    """One generation job, as the machine ships it."""

    WORKER_DIGEST_ENV = "ASTRID_MACHINE_JOB_SHA256"

    entry: str | None  # None: run the shipped workflow bundle
    mode: str | None
    policy: Mapping[str, Any]
    inputs: Mapping[str, Any]
    invocation_id: str
    task_id: str
    attempt_id: str
    scratch: Path
    progress_path: Path
    align: str = "align"
    files: frozenset[str] = field(default=FILE_INPUTS)
    #: Optional ``PhaseTiming`` collector; the machine stamps its phases into it.
    timing: Any = None
    #: Consent records travel separately from workflow declarations and inputs.
    code_approvals: Sequence[Mapping[str, Any]] = ()
    #: Prepared by the host. A legacy retained job can omit the per-call identity.
    attempt: MachineAttempt | None = None
    #: Frozen request data, independent of the worker's local catalog and paths.
    requirements: Mapping[str, Any] | None = None
    #: File input name -> SHA-256 from the host's immutable input baseline.
    input_identity: Mapping[str, str] | None = None

    def require_attempt(self) -> MachineAttempt:
        if not isinstance(self.attempt, MachineAttempt) or (
            self.attempt.task_id, self.attempt.attempt_id
        ) != (self.task_id, self.attempt_id):
            raise MachineRunError("per-call job requires its matching admitted attempt")
        return self.attempt

    def worker_document(self) -> dict[str, Any]:
        """Snapshot the approved controls before staging, without shipping owner credentials.

        Transports fill in the public inputs from the approved archive and
        remap file inputs to worker paths, recording their SHA-256 by path.
        Deliver worker_digest(final_document) separately in the launch context.
        """
        from copy import deepcopy

        bindings = json.loads(self.inputs.get("workflow_inputs") or "{}")
        if not isinstance(bindings, dict):
            raise MachineRunError("job entry bindings must be an object")
        execution = {key: value for key, value in self.inputs.items()
                     if key not in self.files and key != "workflow_inputs"}
        body = {"schema": "astrid.machine-job.v1", "entry": self.entry, "mode": self.mode,
                "align": self.align, "task_identity": self.task_id, "attempt_identity": self.attempt_id,
                "inputs": {}, "bindings": bindings, "execution": execution,
                "code_approvals": list(self.code_approvals)}
        if (self.attempt is None and self.requirements is None and self.input_identity is None
                and "machine_ref" not in self.policy and "pack_digest" not in self.policy):
            body["idempotency_key"] = f"remote:{self.task_id}:{self.attempt_id}"
            return deepcopy(body)

        attempt = self.require_attempt()
        kind, engine = self.policy.get("kind"), self.policy.get("engine")
        if (any(not isinstance(value, str) or not value.strip() for value in (kind, engine))
                or kind in BUILT_IN or not isinstance(self.requirements, Mapping)
                or not isinstance(self.input_identity, Mapping)):
            raise MachineRunError("worker requires admitted placement, engine, requirements and inputs")
        if set(self.input_identity) != self.files.intersection(self.inputs):
            raise MachineRunError("worker files differ from the admitted input set")
        if any(record.get("placement_class") != kind for record in self.code_approvals):
            raise MachineRunError("code approval differs from the admitted placement")
        build = self.inputs.get("build_execution_context")
        if build is not None and (
                not isinstance(build, Mapping) or build.get("task_id") != self.task_id
                or build.get("attempt_id") != self.attempt_id):
            raise MachineRunError("worker build differs from the admitted job")
        body["idempotency_key"] = attempt.idempotency_key
        body["admission"] = {
            "placement_class": kind, "engine_ref": engine, "requirements": dict(self.requirements),
            "input_identity": dict(self.input_identity), "file_sha256": {},
            "provider_binding": attempt.provider_binding, "approval_sha256": attempt.approval_sha256,
            "fence": attempt.fence,
            **{name: self.policy[name] for name in ("machine_ref", "pack_digest", "paid", "lifecycle")
               if name in self.policy},
        }
        return deepcopy(body)

    @staticmethod
    def worker_digest(document: Mapping[str, Any]) -> str:
        """Bind the final envelope, including transport paths and projected settings."""
        encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def resolve_machine(kind: str, registry: Any | None = None, *,
                    policy: Mapping[str, Any] | None = None) -> Any:
    """Resolve the current entry and optionally check a live policy before binding."""
    from astrid.core.extensions.registry import ExtensionRegistry

    if kind in BUILT_IN:
        raise MachineRunError(f"{kind} is a built-in placement, not a machine contribution")
    registry = registry or ExtensionRegistry().load()
    contribution = registry.resolve(POINT, kind)
    machine = registry.entry(contribution)
    if policy is not None:
        machine.validate_policy(policy)
    return machine


def run_on_machine(machine: Any, job: MachineJob, *, destination: Path,
                   cancelled: Callable[[], bool], poll_seconds: float = 5.0,
                   sleep: Callable[[float], None] = time.sleep,
                   journal: MachineAttemptJournal | None = None,
                   on_claim: Callable[[Any], None] | None = None,
                   on_failure: Callable[[Mapping[str, Any]], None] | None = None) -> Mapping[str, Any]:
    """Run a retained lease or a journaled per-call job and settle once.

    ``on_claim(lease)`` records which machine runs the job as soon as it is claimed.
    ``on_failure(facts)`` runs once after release on any failure (the claim included)
    with ``failure``, ``stage``, ``lease`` and ``run`` (None if it never existed).
    It can never change or mask the job's own error.
    """
    if getattr(machine, "lifecycle", None) == "per_call":
        from .machine_attempts import run_per_call

        return run_per_call(machine, job, journal=journal, destination=destination,
                            cancelled=cancelled, poll_seconds=poll_seconds, sleep=sleep,
                            on_claim=on_claim, on_failure=on_failure)

    # Existing machine kinds keep their original claim contract. A machine
    # with a capacity wait can opt into the same host cancellation callback.
    claim_parameters = inspect.signature(machine.claim).parameters
    run = None
    try:
        lease = (machine.claim(job, cancelled=cancelled) if "cancelled" in claim_parameters
                 else machine.claim(job))
    except BaseException as exc:
        _report_failure(on_failure, exc, "claim", None, None)
        raise
    success = False
    failure = None
    stage = "start"
    try:
        if on_claim is not None:
            on_claim(lease)
        if cancelled():
            raise MachineRunCancelled("generation cancelled before the remote job started")
        start_parameters = inspect.signature(machine.start).parameters
        run = (machine.start(lease, job, cancelled=cancelled) if "cancelled" in start_parameters
               else machine.start(lease, job))
        admitted = job.attempt is not None and getattr(machine, "lifecycle", None) == "retained"
        delay = min(1.0, poll_seconds)
        while True:
            stage = "poll"
            if cancelled():
                stage = "cancel"
                machine.cancel(run)
                raise MachineRunCancelled("generation cancelled; the remote job was stopped")
            status = machine.poll(run)
            if cancelled():
                stage = "cancel"
                machine.cancel(run)
                raise MachineRunCancelled("generation cancelled; the remote job was stopped")
            state = status.get("state")
            if state == "exited":
                # An admitted job's poll may omit the exit code; whenever the
                # provider states one it must be an exact success.
                if admitted and "exit_code" in status:
                    exit_code = status["exit_code"]
                    if type(exit_code) is not int or exit_code != 0:
                        raise MachineRunError("remote job exited unsuccessfully")
                break
            if (state in {"cancelled", "missing"}
                    or admitted and state not in {"queued", "pending", "running", "starting"}):
                raise MachineRunError(f"remote job is {state}")
            sleep(delay)
            delay = min(delay * 1.5, poll_seconds)
        stage = "fetch"
        if admitted:
            from .machine_attempts import fetch_retained

            fetched = fetch_retained(machine, run, job, destination, cancelled)
        else:
            fetched = machine.fetch(run, destination)
        success = True
        return fetched
    except BaseException as exc:
        failure = exc
        raise
    finally:
        try:
            release_parameters = inspect.signature(machine.release).parameters
            if "failure" in release_parameters:
                details = {"failure": failure}
                if "stage" in release_parameters:
                    details["stage"] = stage
                machine.release(lease, success, **details)
            else:
                machine.release(lease, success)
        except BaseException as release_error:
            # A job that passed but could not be released is a release-stage failure.
            if failure is None:
                _report_failure(on_failure, release_error, "release", lease, run)
                raise
            _report_failure(on_failure, failure, stage, lease, run, release_failed=True,
                            release_error=release_error)
            failure.add_note(f"machine release also failed ({type(release_error).__name__})")
            raise failure from release_error
        if failure is not None:
            _report_failure(on_failure, failure, stage, lease, run)


def _report_failure(on_failure: Callable[[Mapping[str, Any]], None] | None, failure: BaseException, stage: str,
                    lease: Any, run: Any, *, release_failed: bool = False,
                    release_error: BaseException | None = None) -> None:
    if on_failure is None:
        return
    try:
        on_failure({"failure": failure, "stage": stage, "lease": lease, "run": run,
                    "release_failed": release_failed,
                    **({"release_error": release_error} if release_error is not None else {})})
    except Exception as exc:  # noqa: BLE001 - failure reporting must not mask the job error
        import sys
        print(f"failure receipt not written ({type(exc).__name__})", file=sys.stderr)


__all__ = ["WORKFLOW_FILE_ENTRY", "BUILT_IN", "FILE_INPUTS", "MachineJob", "MachineRunCancelled", "MachineRunError",
           "resolve_machine", "run_on_machine"]
