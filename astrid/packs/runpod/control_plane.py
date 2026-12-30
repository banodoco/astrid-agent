"""Plan 54 SP-22 — the control plane for a RunPod claim or an engine start.

One module owns everything that lives as long as a claim or an engine start: the
lease, its paid and idle deadlines, the idle expiry, the installation attestation
and the per-job reset. The job path — :mod:`astrid.packs.runpod.machine` and
:mod:`astrid.core.generation.managed_preparation` — may only read these facts in
memory and send this module one acknowledged update per job, so a money fact is
decided here and never re-derived on the job path.

The verification itself stays at the seam that owns the bytes it compares:
``RemotePlacement._attested_installed``/``_canonical_installed`` for an
installation and :mod:`astrid.packs.runpod.attestation` for the warm stamp. This
module is the only caller the job path has;
``tests/packs/runpod/test_sp22_control_plane_split.py`` fails if a job-path
module imports or calls one of them itself.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from . import attestation as _attestation
from .failure_receipt import checkpoint_refusal, verification_observation
from .failure_reason import installation_reason

#: The modules that verify a money fact. A job-path module may not import or call
#: one of them: the control plane verifies, and the job reads the result.
VERIFICATION_MODULES = (
    "astrid.packs.runpod.attestation",
    "astrid.core.generation.model_verification",
    "astrid.core.generation.engine_runner",
)

#: The attestation stamp's report mark, and the job-file variable it is keyed on.
MARK = _attestation.MARK
JOB_ENV = _attestation.JOB_ENV


@dataclass(frozen=True)
class ClaimFacts:
    """What a job may read from the control plane: in memory, never re-derived."""

    operation_id: str
    pod_id: str
    owner_epoch: str
    generation: int
    invocation_id: str
    paid_expires_at: float
    idle_expires_at: float
    preparation: Mapping[str, Any] = field(default_factory=dict)
    installed: Mapping[str, Any] = field(default_factory=dict)
    job: Mapping[str, Any] | None = None

    @property
    def fence(self) -> tuple[str, str, int, str]:
        """The complete attempt fence a cancel or a settlement must carry."""
        return (self.operation_id, self.owner_epoch, self.generation, self.invocation_id)


@dataclass(frozen=True)
class Acknowledgement:
    """The control plane's acknowledgement of a job's one update."""

    operation_id: str
    job: Mapping[str, Any]
    installed: Mapping[str, Any]
    acknowledged_at: float


class ControlPlaneError(RuntimeError):
    """The control plane refused an update: custody moved under the job."""


# ---------------------------------------------------------------------------
# The lease, its deadlines and its idle expiry
# ---------------------------------------------------------------------------


def installation_claim(owner: Any, lease: Any) -> dict[str, Any]:
    """Keep the owner's exact fence and explain which checkpoint fence refused."""
    from .worker_owner import RunPodWorkerOwnerError

    try:
        return owner.preparation_claim(lease.lease)
    except RunPodWorkerOwnerError as error:
        try:
            record = owner._read() or {}
        except (RunPodWorkerOwnerError, OSError, ValueError, KeyError, TypeError):
            raise checkpoint_refusal(error, "checkpoint_custody_changed") from None
        info = record.get("lease") or {}
        if not record or not info:
            reason = "checkpoint_custody_changed"
        elif owner.clock() >= info.get("paid_expires_at", float("inf")):
            reason = "checkpoint_paid_expired"
        elif (owner.epoch != lease.lease.owner_epoch
              or info.get("owner_epoch") != lease.lease.owner_epoch):
            reason = "checkpoint_epoch_changed"
        elif (record.get("operation_id") != lease.lease.operation_id
              or info.get("generation") != lease.lease.generation
              or info.get("invocation_id") != lease.lease.invocation_id):
            reason = "checkpoint_invocation_changed"
        else:
            reason = "checkpoint_custody_changed"
        raise checkpoint_refusal(error, reason)


def claim_facts(record: Mapping[str, Any]) -> ClaimFacts:
    """The in-memory control-plane facts of one claim; no transport is touched."""
    lease = record["lease"]
    preparation = dict(lease.get("preparation") or {})
    return ClaimFacts(
        operation_id=str(record["operation_id"]),
        pod_id=str(record["pod_id"]),
        owner_epoch=str(lease["owner_epoch"]),
        generation=int(lease["generation"]),
        invocation_id=str(lease["invocation_id"]),
        paid_expires_at=float(lease["paid_expires_at"]),
        idle_expires_at=float(lease["idle_expires_at"]),
        preparation=preparation,
        installed=dict(preparation.get("installed") or {}),
        job=dict(lease["job"]) if lease.get("job") is not None else None,
    )


def deadline_for(record: Mapping[str, Any]) -> float:
    """The self-stop deadline an idle claim publishes: the earlier of its two limits."""
    lease = record["lease"]
    return (min(lease["idle_expires_at"], lease["paid_expires_at"])
            if lease["state"] == "idle" else lease["paid_expires_at"])


def idle_seconds_left(record: Mapping[str, Any], clock: float) -> float:
    """The idle expiry this claim has left, from its own record."""
    return max(0.0, float(record["lease"]["idle_expires_at"]) - clock)


def publish_deadline(record: Mapping[str, Any], path: Path) -> dict[str, Any]:
    """Publish the acknowledged self-stop deadline through the pod watchdog."""
    from .pod_watchdog import sync_deadline

    return sync_deadline(record, path, deadline_for(record))


# ---------------------------------------------------------------------------
# The installation attestation
# ---------------------------------------------------------------------------


def verify_installation(placement: Any, state: Any, expected: Mapping[str, Any], *,
                        verification_seconds: float | None = None) -> bool:
    """The one comparison of a live installation: the warm stamp, then canonical status."""
    return bool(placement._attested_installed(
        state, expected, verification_seconds=verification_seconds)
        or placement._canonical_installed(
            state, verification_seconds=verification_seconds))


def verify_canonical_installation(placement: Any, state: Any, *,
                                  seconds: float | None = None) -> bool:
    """Canonical status alone, for the failure path that has no warm stamp to trust."""
    return bool(placement._canonical_installed(state, verification_seconds=seconds))


def attestation_timing(timing: Any, decision: str, reason: str) -> None:
    """Record the control plane's own decision in the job's timing stream."""
    if timing is not None and decision in {"check", "full"} and reason in _attestation.REASONS:
        try:
            timing.pod_phase(f"attestation:{decision}:{reason}")
        except Exception:  # noqa: BLE001 - optional telemetry cannot change the job outcome
            pass


def attestation_command() -> str:
    """The pod-side control-plane entry point the cold job command runs."""
    from .remote_placement import POD_VENV

    return f"{POD_VENV}/bin/python -m astrid.packs.runpod.attestation"


def parse_decision(line: str) -> dict[str, Any] | None:
    """Decode one ``ASTRID_ATTESTATION:`` report line the pod wrote."""
    import json

    if not line.startswith(MARK) or len(line) > 512:
        return None
    try:
        observed = json.loads(line[len(MARK):])
    except ValueError:
        return None
    return observed if isinstance(observed, dict) else None


# ---------------------------------------------------------------------------
# The pod-side engine start
# ---------------------------------------------------------------------------


def warm_context(root: str | Path) -> dict[str, Any] | None:
    """The claim-scoped warm context this job was admitted with, or None."""
    return _attestation.job_context(root)


def compare_warm(root: str | Path, *, scope: Mapping[str, Any], installed: Mapping[str, Any],
                 entry_sha256: str | None = None,
                 preparation_sha256: str | None = None) -> tuple[dict[str, Any] | None, str]:
    """Compare the warm stamp against this job's requirements; a miss is never trusted."""
    return _attestation.compare(root, scope=scope, installed=installed,
                                entry_sha256=entry_sha256,
                                preparation_sha256=preparation_sha256)


def note_decision(decision: str, reason: str, *, job: str | Path | None = None) -> None:
    """Record the decision the control plane made, in the job's own evidence file."""
    target = Path(job) if job is not None else Path(os.environ[JOB_ENV])
    _attestation.event(target, decision, reason)


def record_engine_start(root: str | Path, context: Mapping[str, Any], *,
                        manifest: Mapping[str, Any], preparation_sha256: str,
                        receipt_sha256: str, engine_owner_id: Any,
                        health: Mapping[str, Any]) -> str:
    """The pod's one update per engine start: the durable warm stamp, fsynced.

    Returns the digest the stamp was written with, so the caller holds an
    acknowledgement rather than an assumption.
    """
    _attestation.retain(root, context, manifest=manifest,
                        preparation_sha256=preparation_sha256,
                        receipt_sha256=receipt_sha256,
                        engine_owner_id=engine_owner_id, health=health)
    return preparation_sha256


def install_stamp_exists(root: str | Path) -> bool:
    """True when a warm stamp is present at ``root``, including a symlink leaf."""
    stamp = _attestation._path(root, _attestation.STAMP)
    return stamp.exists() or stamp.is_symlink()


def invalidate_install(root: str | Path, reason: str) -> None:
    """Void the warm stamp under installation custody, before a native mutation."""
    _attestation.invalidate(root, reason)


# ---------------------------------------------------------------------------
# The job path's one acknowledged update
# ---------------------------------------------------------------------------


def save_job_facts(owner: Any, lease: Any, preparation: Mapping[str, Any],
                   installed: Mapping[str, Any], *, job: Mapping[str, Any] | None = None) -> None:
    """Save observed facts only while the exact invocation still owns the machine."""
    from .machine import CustodyChanged

    with owner.lock:
        observed = installation_claim(owner, lease)
        reason = None
        if observed["lease"].get("preparation") != preparation:
            reason = "checkpoint_installation_changed"
        elif job is not None and observed["lease"].get("job") != job:
            reason = "checkpoint_job_changed"
        elif owner.clock() >= observed["lease"]["paid_expires_at"]:
            reason = "checkpoint_paid_expired"
        elif observed.get("pod_id") != lease.claim.pod_id or owner.closed:
            reason = "checkpoint_custody_changed"
        if reason is not None:
            raise checkpoint_refusal(CustodyChanged("retained installation changed during verification"), reason)
        owner._save(observed, {**observed["lease"],
                              "preparation": {**preparation, **installed}})


def acknowledge_job(owner: Any, placement: Any, run: Any,
                    files: Mapping[str, str]) -> Acknowledgement:
    """The job path's one acknowledged update per job.

    Retain only the canonical receipt attested by this successful job. Managed
    alignment legitimately refreshes launch/health receipt bytes, so revalidate
    them before the reset removes the producer evidence; the next claim still
    compares the complete snapshot, including its receipt hash.
    """
    import json
    from pathlib import Path as _Path

    from astrid.core.generation.engine_contracts import EngineError

    from .machine import CustodyChanged, InstallationUnverified, MachineError
    from .remote_placement import RemotePlacementError
    from .worker_preparation import AcquisitionUnresolvedError
    from .worker_owner import RunPodWorkerOwnerError

    state = run.lease.state
    with owner.lock:
        current = installation_claim(owner, run.lease)
        preparation = current["lease"]["preparation"]
        previous = dict(preparation["installed"])
        if previous != state.installed or preparation["state"] != "prepared":
            raise checkpoint_refusal(MachineError("retained installation checkpoint changed during generation"),
                                     "checkpoint_installation_changed")
        if owner.closed or current.get("pod_id") != run.lease.claim.pod_id:
            raise checkpoint_refusal(CustodyChanged("retained installation custody changed"),
                                     "checkpoint_custody_changed")
        job = {"id": run.job_id, "state": "exited"}
        if current["lease"].get("job") != job:
            raise checkpoint_refusal(CustodyChanged("retained installation checkpoint job changed during generation"),
                                     "checkpoint_job_changed")
        # Sample monotonic time first so translating the paid wall-clock
        # expiry cannot grant observation any extra time.
        started = time.monotonic()
        remaining = current["lease"]["paid_expires_at"] - owner.clock()
        deadline = started + min(120, remaining)
        try:
            observer_key, abort_event = owner.begin_failure_observation(run.lease.lease, run.lease.claim.pod_id)
        except RunPodWorkerOwnerError as registration_error:
            # Registration uses the same exact lease fence. Explain an
            # expiry that races the entry checks through that same path.
            installation_claim(owner, run.lease)
            raise checkpoint_refusal(registration_error, "checkpoint_custody_changed")
    original_ops = run.lease.claim.ops
    try:
        bounded = getattr(original_ops, "bounded", None)
        if bounded is None:
            raise checkpoint_refusal(MachineError("checkpoint transport cannot be bounded"),
                                     "checkpoint_observer_unavailable")
        transport_deadline = getattr(original_ops, "deadline", None)
        if transport_deadline is not None:
            deadline = min(deadline, transport_deadline)
        run.lease.claim.ops = bounded(deadline, abort_event=abort_event)
        try:
            comparison_start = len(state.steps)
            verified = verify_installation(
                placement, state, previous,
                verification_seconds=max(0, deadline - time.monotonic()))
            for step in state.steps[comparison_start:]:
                if step.get("step") == "attestation":
                    attestation_timing(run.lease.timing, step["status"], step.get("reason", "unavailable"))
            # Release verifies again; keep this observation on this attempt
            # before that later read can replace install_unverified.
            run.lease.failure_verification = verification_observation(
                None if verified else installation_reason(state.install_unverified or "unclassified"))
        except (RemotePlacementError, EngineError, ValueError, TypeError, KeyError, OSError) as observation_error:
            why = getattr(observation_error, "install_unverified", None)
            if why is None:
                transport_reason = getattr(observation_error, "reason", None)
                why = ("checkpoint_observation_interrupted" if abort_event.is_set()
                       else "status_deadline_exhausted" if time.monotonic() >= deadline
                       or getattr(transport_reason, "code", None) == "deadline_exceeded"
                       else "checkpoint_observation_failed")
            checkpoint_refusal(observation_error, why)
            run.lease.failure_verification = verification_observation(getattr(observation_error, "reason"))
            raise
    finally:
        try:
            unreaped = getattr(run.lease.claim.ops, "unreaped_child", None)
            if unreaped is not None:
                owner.fence_unreaped_observer(run.lease.lease, run.lease.claim.pod_id, unreaped)
                # The owner now holds the handle; failure release must not
                # discover and transfer it a second time.
                run.lease.claim.ops = original_ops
                raise checkpoint_refusal(AcquisitionUnresolvedError("bounded pod observer remains alive"),
                                         "checkpoint_observer_unreaped")
            run.lease.claim.ops = original_ops
        finally:
            owner.end_failure_observation(observer_key)

    if not verified:
        why = state.install_unverified or "unclassified"
        raise checkpoint_refusal(MachineError("completed job has no verified canonical installation"), why)
    expected = previous
    if state.installed != previous:
        try:
            manifest = json.loads(_Path(files["manifest.json"]).read_text(encoding="utf-8"))
            payload = manifest["managed_generation_result"]
            report = payload["evidence"]["producer"]["attempt"]["record"]["managed_engine_preparation"]
            installed = report["installation"]
            if (report["schema"] != "astrid.managed-engine-preparation.v1"
                    or any(value.get("task_id") != run.task_id or value.get("attempt_id") != run.attempt_id
                           for value in (payload, report))
                    or not run.task_id or not run.attempt_id
                    or installed["root"] != previous["root"]
                    or "sha256:" + installed["recipe_sha256"] != previous["compatibility"]["recipe_digest"]):
                raise ValueError
            expected = {**previous, "receipt_sha256": "sha256:" + installed["receipt_sha256"]}
        except (KeyError, TypeError, ValueError, OSError):
            raise checkpoint_refusal(InstallationUnverified("changed installation has no matching completed-job attestation"),
                                     "checkpoint_attestation_missing") from None
        if state.installed != expected:
            raise checkpoint_refusal(InstallationUnverified("live installation differs from completed-job attestation"),
                                     "checkpoint_attestation_mismatch")
    # Recheck the same owner, generation and invocation after observation.
    if time.monotonic() >= deadline:
        run.lease.failure_verification = verification_observation(installation_reason("status_deadline_exhausted"))
        raise checkpoint_refusal(MachineError("checkpoint observation deadline expired"),
                                 "status_deadline_exhausted")
    saved = {"installed": dict(expected)}
    save_job_facts(owner, run.lease, preparation, saved, job=job)
    return Acknowledgement(operation_id=str(current["operation_id"]), job=dict(job),
                           installed=dict(expected), acknowledged_at=time.time())


# ---------------------------------------------------------------------------
# The per-job reset
# ---------------------------------------------------------------------------


def reset(machine: Any, lease: Any, *, verify_deadline: float | None = None,
          paid_expiry: float | None = None) -> dict[str, Any]:
    """The detached in-place reset of the pod's one Runtime, checkpointed like a job."""
    import shlex
    import uuid

    from .machine import RESET_SECONDS, POLL_SECONDS, MachineError, parse_reset
    from .machine import reset_command

    ops = lease.claim.ops
    owner = machine._require().lease_owner
    if (verify_deadline is not None and time.monotonic() >= verify_deadline) or (
            paid_expiry is not None and owner.clock() >= paid_expiry):
        raise MachineError("failure verification exceeded the original paid limit")
    job_id = uuid.uuid4().hex
    machine._checkpoint(lease, {"id": job_id, "state": "starting"})
    started = ops.job_start(reset_command(run_dir=lease.run_dir, job_dir=lease.job_dir), job_id=job_id)
    if started.get("id") != job_id:
        raise MachineError("reset job differs from the checkpointed job custody")
    machine._checkpoint(lease, {"id": job_id, "state": "running"})
    limit = time.monotonic() + RESET_SECONDS
    poll = min(POLL_SECONDS, float(os.environ.get("ASTRID_MACHINE_POLL_SECONDS") or 1.0))
    while True:
        if (verify_deadline is not None and time.monotonic() >= verify_deadline) or (
                paid_expiry is not None and owner.clock() >= paid_expiry):
            raise MachineError("failure reset exceeded the original paid limit")
        record = ops.job_poll(job_id)
        if record.get("id") != job_id:
            if record.get("id") is not None:
                raise MachineError("reset poll differs from the checkpointed job custody")
            # An incomplete poll cannot confirm completion. Still collect
            # fixed reset reasons from the exact folder returned at start.
            break
        if record.get("state") == "exited":
            break
        if record.get("state") in {"missing", "cancelled"}:
            raise MachineError(f"reset job is {record.get('state')}")
        if time.monotonic() > limit:
            stopped = ops.job_cancel(job_id)
            if stopped.get("id") != job_id or stopped.get("state") not in {"exited", "cancelled"}:
                raise MachineError("exact reset job stop could not be verified")
            machine._checkpoint(lease, {"id": job_id, "state": stopped["state"]})
            raise MachineError(f"reset did not finish in {RESET_SECONDS:.0f}s")
        sleep_for = poll
        if verify_deadline is not None:
            sleep_for = min(sleep_for, max(0, verify_deadline - time.monotonic()))
        if paid_expiry is not None:
            sleep_for = min(sleep_for, max(0, paid_expiry - owner.clock()))
        if sleep_for <= 0:
            raise MachineError("failure reset exceeded the original paid limit")
        time.sleep(sleep_for)
    if record.get("id") == job_id:
        machine._checkpoint(lease, {"id": job_id, "state": "exited"})
    directory = str(started.get("dir") or "")
    stdout = ""
    if directory:
        _c, stdout, _e = ops.exec(f"cat {shlex.quote(directory)}/stdout", 120)
    result = parse_reset(stdout)
    exit_code = record.get("exit_code")
    if (record.get("id") != job_id or type(exit_code) is not int
            or exit_code != 0 or result.get("reset") != "ok"):
        from .pod_reset import reset_failure_reason

        safe_code = exit_code if type(exit_code) is int and 0 <= exit_code <= 255 else "unknown"
        raise MachineError(f"pod reset failed (exit {safe_code}): {reset_failure_reason(result)}")
    if directory:
        ops.exec(f"rm -rf {shlex.quote(directory)}", 120)  # the agent keeps at most 128 job folders
    lease.state.note("reset", "done", removed=result.get("removed"))
    return result
