"""Concrete RunPod owner joining existing staging, process and Runtime seams.

The P1 claim record remains the durable machine-custody record. This adapter
adds only the current prepared GenericPackHost handle and activation generation
to that record; it does not create another task/result ledger or supervisor.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import re
import secrets
import stat
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Protocol, cast

from runtime_protocol import platform
from runtime_protocol.dirfd import filesystem
from runtime_protocol.dirfd import filesystem as os

from astrid.core.execution.platform_helpers import owned_by_current_user
from astrid.core.execution.warm_hold import (
    DEFAULT_IDLE_SECONDS,
    WarmHolds,
    _start_timer,
    idle_seconds,
)

from .pod_watchdog import PodWatchdogError, sync_deadline
from .provider import account_gate, async_provider_call, provider_budget
from .worker_preparation import (
    AcquisitionUnresolvedError,
    _checkpoint_release_progress,
    _release_exact_target_after_quiescence,
    _validate_absence_receipt,
    _validate_completed_release,
    replace_target_record,
    target_owner,
    validate_lease_preparation,
)
from .worker_process import (
    RunPodWorkerProcessTransport,
    WorkerBinding,
    WorkerProcessError,
    WorkerProcessHandle,
    WorkerProcessOwner,
    WorkerProcessTransport,
)
from .worker_staging import (
    RunPodPreparationTransport,
    WorkerPreparationTransport,
    _canonical_digest,
    prepare_worker,
)

_logger = logging.getLogger(__name__)


class RunPodWorkerOwnerError(RuntimeError):
    """Exact RunPod preparation or host custody could not be established."""

    release_identity: tuple[str, str] | None
    _astrid_failed_identity: tuple[str, str] | None
    claim_context: dict[str, bool]
    machine_failure: Mapping[str, object]


class _ClaimFailureContext(Protocol):
    """Writable claim context on arbitrary acquisition failures."""

    claim_context: dict[str, bool]


# The expired paid/verification clock cannot be reused for exact cancellation.
# This short, separate transport budget only drains already-journaled work;
# it never grants a fresh machine or extends permission to run a job.
EXACT_CLEANUP_SECONDS = 30.0


def runpod_idle_seconds(*, requested: float | None = None,
                       environ: Mapping[str, str] | None = None,
                       service_environ: Mapping[str, str] | None = None) -> float:
    """Request, caller environment, service environment, then thirty minutes."""
    if isinstance(requested, bool):
        raise RunPodWorkerOwnerError("RunPod idle seconds must be finite and nonnegative")
    if requested is not None and (not math.isfinite(requested) or requested < 0):
        raise RunPodWorkerOwnerError("RunPod idle seconds must be finite and nonnegative")
    default = idle_seconds(DEFAULT_IDLE_SECONDS, environ=service_environ or {})
    try:
        value = idle_seconds(default, requested=requested, environ=environ)
    except ValueError as exc:
        raise RunPodWorkerOwnerError("RunPod idle seconds must be finite and nonnegative") from exc
    if not math.isfinite(value) or value < 0:
        raise RunPodWorkerOwnerError("RunPod idle seconds must be finite and nonnegative")
    return value


@dataclass(frozen=True)
class RunPodLease:
    """One invocation's use of the retained account owner."""

    operation_id: str
    owner_epoch: str
    generation: int
    invocation_id: str
    claim: Mapping[str, Any]


@dataclass(frozen=True)
class _RecordedPaidOffer:
    """The already-rented offer, whose original digest survives in custody."""

    hourly_usd: float
    offer_digest: str

    def digest(self, preferences: Any) -> str:
        return self.offer_digest


def _fit_keep_window(consent: Any, *, rate: float, now: datetime,
                     provider_bound: datetime) -> tuple[Any, dict[str, Any]]:
    """Fit a keep's "for up to" window to the limits that bind it, instead of refusing.

    The window is the requested retention, shortened by the consent's spend cap
    (at the recorded rate), by its absolute deadline (which a queued keep can
    reach after the CLI stamped it), and by the RunPod termination time that
    was fixed at claim. RunPod cannot move a live pod's termination time, so
    that bound is reported, never extended. Only an empty window refuses, and
    the refusal names the bound that left nothing to keep.
    """
    from .target_selection import PaidSelectionError, _number, _utc

    requested = _number(consent.idle_seconds, "keep seconds")
    cap_seconds = _number(consent.max_usd, "USD cap") / rate * 3600
    limits = {"requested": requested, "provider_termination": (provider_bound - now).total_seconds()}
    if cap_seconds < requested * (1 - 1e-9):
        # A hair under the cap, so float rounding never turns the cap's own
        # window into a "cap cannot cover" refusal. A cap computed as exactly
        # the requested window (as the CLI does) does not bind.
        limits["usd_cap"] = cap_seconds * (1 - 1e-9)
    if consent.deadline is not None:
        limits["consent_deadline"] = (_utc(consent.deadline) - now).total_seconds()
    bound = min(limits, key=lambda name: (limits[name], name != "requested"))
    granted = limits[bound]
    if granted <= 0:
        when = provider_bound.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        raise PaidSelectionError({
            "provider_termination": f"this machine reaches its RunPod termination time {when}, "
                                    "fixed at claim; RunPod cannot extend a live pod. Claim a new machine",
            "consent_deadline": "the keep consent expired before the host received it; run keep again",
            "usd_cap": "keep needs a USD cap greater than zero",
        }.get(bound, "keep needs a duration greater than zero"))
    window = {"requested_seconds": requested, "granted_seconds": granted, "bound": bound,
              "provider_terminate_after": provider_bound.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")}
    # Keep only retains a prepared machine: its whole window is idle retention.
    return replace(consent, idle_seconds=granted, preparation_seconds=0, execution_seconds=0), window


class RunPodLeaseOwner:
    """Small attached-engine lease owned by the existing long-lived host.

    Construct once in that host, never in a per-invocation CLI. The account
    lock stays held until close; clients receive invocation leases, not lock
    or stop authority. A replacement host reconciles and terminates saved
    custody before admitting work. No extra daemon or provider implementation
    lives here. ``quiesce`` must fence/drain the exact local invocation and
    close its bridge, returning the lease-drain receipt checked by P1.
    """

    def __init__(self, selection: Any, *, holds: WarmHolds,
                 quiesce: Callable[[Mapping[str, Any]], Any],
                 environ: Mapping[str, str] | None = None,
                 service_environ: Mapping[str, str] | None = None,
                 clock: Callable[[], float] = time.time, timer: Any = _start_timer) -> None:
        if selection.compatibility is None or not callable(quiesce):
            raise RunPodWorkerOwnerError("lease owner requires pinned compatibility and an exact host drain")
        self.selection, self.holds, self.quiesce = selection, holds, quiesce
        self.clock, self.timer = clock, timer
        self.environ, self.service_environ = environ, service_environ
        self.epoch = secrets.token_hex(16)
        self.lock = threading.RLock()
        self.deadline_timer = self.expiry_retry_timer = self.warm_lease = self.key = None
        self.closed, self.started = False, False
        self._release_inflight = False
        self._capacity_retry_operation: str | None = None
        self._acquisition_cancel = threading.Event()
        self._observer_lock = threading.Lock()
        self._failure_observers: dict[tuple[str, str, int, str], threading.Event] = {}
        self._unreaped_children: list[Any] = []
        self._paid_consent_ids: set[str] = set()
        self._machine_identity: tuple[str, str] | None = None
        selection._read()  # Refuse unsafe paths before opening custody.
        self.account = target_owner(selection.path)
        self.account.__enter__()
        try:
            from .release_control import ReleaseControlServer

            self.release_control = ReleaseControlServer(
                selection.path, self.epoch, self._release_from_local_control)
        except Exception:  # noqa: BLE001 - close account custody on partial listener startup
            self.account.__exit__(None, None, None)
            raise

    def _release_from_local_control(self, operation_id: str, pod_id: str) -> Mapping[str, Any]:
        """Release one exact identity on behalf of the short-lived local CLI."""
        result = self.release(reason="explicit", _expected_operation=operation_id,
                             expected_machine_id=pod_id)
        record = self.selection._read()
        if (not isinstance(record, dict) or record.get("operation_id") != operation_id
                or record.get("pod_id") != pod_id or record.get("state") != "cleanup_complete"):
            raise RunPodWorkerOwnerError("exact local release did not persist completed cleanup")
        _validate_completed_release(record)
        if not isinstance(result, Mapping) or result.get("state") != "cleanup_complete":
            raise RunPodWorkerOwnerError("exact local release did not return its completed receipt")
        return {
            "operation_id": operation_id,
            "pod_id": pod_id,
            "state": "cleanup_complete",
            "journal_path": str(self.selection.path),
        }

    def _read(self) -> dict[str, Any] | None:
        if self.closed:
            raise RunPodWorkerOwnerError("lease owner is closed")
        record = self.selection._read()
        if record is not None:
            validate_lease_preparation(record)
            operation = record.get("operation_id")
            lease = record.get("lease")
            if (not isinstance(operation, str) or not re.fullmatch(r"[0-9a-f]{32}", operation)
                    or record.get("request_name") != "astrid-product-" + operation
                    or record.get("provider_account_ref") != self.selection.preferences.provider_account_ref
                    or record.get("acquisition_mode") != "allocate" or record.get("release_authorized") is not True
                    or record.get("worker_activation") != "not_started"
                    or not isinstance(lease, dict) or lease.get("schema") != "astrid.runpod.lease.v1"
                    or lease.get("state") not in {"preparing", "active", "idle", "releasing"}
                    or not isinstance(lease.get("owner_epoch"), str) or not lease["owner_epoch"]
                    or type(lease.get("generation")) is not int or lease["generation"] < 1
                    or not isinstance(lease.get("invocation_id"), str) or not lease["invocation_id"]
                    or any(record.get(field) is not None for field in
                           ("managed_worker", "managed_session", "ordinary_preparation", "warm_session", "task_id", "activation_id"))):
                raise RunPodWorkerOwnerError("journal is not this account's small lease custody")
            for key in ("started_at", "idle_seconds"):
                if type(lease.get(key)) not in (int, float) or not math.isfinite(lease[key]) or lease[key] < 0:
                    raise RunPodWorkerOwnerError("lease has invalid retention bounds")
            if "keep_until_release" in lease and type(lease["keep_until_release"]) is not bool:
                raise RunPodWorkerOwnerError("lease has invalid keep selection")
            if lease["state"] in {"active", "idle"}:
                if type(lease.get("paid_expires_at")) not in (int, float) or not math.isfinite(lease["paid_expires_at"]):
                    raise RunPodWorkerOwnerError("lease has invalid paid expiry")
                if lease["state"] == "idle" and (
                    type(lease.get("idle_expires_at")) not in (int, float)
                    or not math.isfinite(lease["idle_expires_at"])
                    or lease["idle_expires_at"] > lease["paid_expires_at"]
                ):
                    raise RunPodWorkerOwnerError("lease has invalid idle expiry")
        return record

    def _provider_retry_delay(self, record: Mapping[str, Any] | None = None) -> float:
        """Use this account's shared provider cooldown for recovery timers."""
        from .target_selection import RunPodOffer

        try:
            record = record or self.selection._read()
            if not isinstance(record, Mapping):
                return 1.0
            limits = record.get("paid_limits")
            if not isinstance(limits, Mapping):
                return 1.0
            config = self.selection.config_factory(RunPodOffer(
                record["provider_account_ref"], record["gpu_type"],
                limits["hourly_usd"], "lease-recovery"))
            with provider_budget(0):
                return account_gate(config.api_key, account_ref=record["provider_account_ref"]).retry_delay()
        except Exception:  # noqa: BLE001 - configuration failure must keep the durable retry armed.
            logging.getLogger(__name__).debug("Configuration failure must keep the durable retry armed", exc_info=True)
            # Keep durable recovery armed if its journal/config is currently
            # unreadable; the account gate cannot be addressed without a key.
            return 1.0

    def _save(self, record: Mapping[str, Any], lease: Mapping[str, Any], **changes: Any) -> dict[str, Any]:
        value = {**record, "lease": dict(lease), **changes}
        replace_target_record(self.selection.path, value, operation_id=record["operation_id"])
        return value

    def _sync_deadline(self, record: Mapping[str, Any]) -> dict[str, Any]:
        lease = record["lease"]
        deadline = (min(lease["idle_expires_at"], lease["paid_expires_at"])
                    if lease["state"] == "idle" else lease["paid_expires_at"])
        try:
            return sync_deadline(record, self.selection.path, deadline)
        except PodWatchdogError:
            self.release(reason="watchdog_unavailable", _expected_operation=record["operation_id"],
                         expected_machine_id=record["pod_id"])
            raise

    def _cancel(self) -> None:
        if self.expiry_retry_timer is not None:
            self.expiry_retry_timer.cancel()
            self.expiry_retry_timer = None
        if self.deadline_timer is not None:
            self.deadline_timer.cancel()
            self.deadline_timer = None
        if self.warm_lease is not None:
            self.holds.release(self.warm_lease, holding=None, idle_seconds=0)
            self.warm_lease = None
        if self.key is not None:
            lease = self.holds.lease(self.key, stop=lambda: None, lock=self.lock)
            self.holds.release(lease, holding=None, idle_seconds=0)

    def _arm(self, record: Mapping[str, Any]) -> None:
        self._cancel()
        lease = record["lease"]
        self.key = (str(self.selection.path), record["operation_id"], self.epoch)
        generation = lease["generation"]
        operation = record["operation_id"]
        self.warm_lease = self.holds.lease(
            self.key, lock=self.lock,
            stop=lambda: self.timer(0, lambda: self._expire("idle", generation, operation)))
        if lease["state"] == "idle":
            self.holds.release(self.warm_lease, holding="RunPod " + record["pod_id"],
                               on_idle="terminate exact owned pod; verify absence",
                               idle_seconds=max(0, lease["idle_expires_at"] - self.clock()))
            self.warm_lease = None
        self.deadline_timer = self.timer(max(0, lease["paid_expires_at"] - self.clock()),
                                        lambda: self._expire("paid_deadline", generation, operation))

    def _expire(self, reason: str, generation: int, operation: str) -> None:
        deadline_timer = self.deadline_timer
        try:
            with self.lock:
                record = self._read()
                if record is None or record["operation_id"] != operation or record["state"] == "cleanup_complete":
                    return
                lease = record["lease"]
                if lease["owner_epoch"] != self.epoch or lease["generation"] != generation:
                    return
                if (self.clock() < lease["paid_expires_at"]
                        and (lease["state"] != "idle" or self.clock() < lease["idle_expires_at"])):
                    return
            self.release(reason=reason, _expected_operation=operation)
        except Exception as exc:  # noqa: BLE001 - expiry failure must keep exact custody and its retry armed.
            logging.getLogger(__name__).debug("Expiry failure must keep exact custody and its retry armed", exc_info=True)
            with self.lock:
                self.last_error_type = type(exc).__name__
                # A fired deadline timer remains stored in deadline_timer. A
                # transient journal read failure must not silently lose the
                # only expiry; retain the independent paid timer as well.
                # release() already installs its own retry on release failure.
                if not self.closed and (self.deadline_timer is None or self.deadline_timer is deadline_timer):
                    if self.expiry_retry_timer is not None:
                        self.expiry_retry_timer.cancel()
                    self.expiry_retry_timer = self.timer(self._provider_retry_delay(), lambda: self._expire(reason, generation, operation))

    def recover(self, *, expected_machine_id: str | None = None, adopt: bool = False,
                settle_job: Callable[[RunPodLease], None] | None = None) -> None:
        """Reconcile exact custody before opening admission."""
        with self.lock:
            if self._release_inflight:
                raise AcquisitionUnresolvedError("lease release is already in progress")
            if expected_machine_id is None:
                self._discard_stale_capacity_intent(self.selection._read())
            record = self._read()
            if expected_machine_id is not None and (record is None or record.get("pod_id") != expected_machine_id):
                raise RunPodWorkerOwnerError("current lease differs from the requested machine; release refused")
            if record is None or record["state"] == "cleanup_complete":
                if record is not None:
                    _validate_completed_release(record)
                self.started = True
                return
        reason = "restart"
        self_stop = record.get("self_stop", {})
        if record.get("pod_id"):
            from .target_selection import RunPodOffer
            limits = record["paid_limits"]
            try:
                config = self.selection.config_factory(RunPodOffer(
                    record["provider_account_ref"], record["gpu_type"], limits["hourly_usd"], "lease-recovery"))
                state = provider_pod_state(config.api_key, record["pod_id"])
            except Exception:
                state = "unknown"
            if state in {"gone", "stopped"}:
                reason = ("self_stop" if self_stop.get("acknowledged") is True
                          and self.clock() >= self_stop["deadline"] else "provider_terminated")
            elif adopt and state == "live" and record["state"] == "claimed":
                try:
                    if self._adopt_claim(record, settle_job):
                        return
                except Exception:
                    logging.getLogger(__name__).debug("Restart settlement requires exact release", exc_info=True)
                    if self.deadline_timer is not None and (self._read() or {}).get("state") != "claimed":
                        raise
        self.release(reason=reason, _expected_operation=record["operation_id"],
                     expected_machine_id=expected_machine_id)

    def _adopt_claim(self, record: Mapping[str, Any], settle_job: Callable[[RunPodLease], None] | None) -> bool:
        from .target_selection import _number, _require_allocation_bound, _utc

        with self.lock:
            if self._read() != record or self._release_inflight:
                raise AcquisitionUnresolvedError("custody changed during restart observation")
            lease = record["lease"]
            paid = record["paid_limits"]
            now = self.clock()
            if lease["state"] not in {"idle", "active"}:
                return False
            authorized = _utc(paid["authorized_at"]).timestamp()
            rate = _number(paid["hourly_usd"], "hourly USD rate")
            cap = _number(paid["max_usd"], "USD cap")
            # A claim made with --for and no --deadline records deadline None;
            # its paid bound is then the cap-derived expires_at alone.
            bounds = [lease["paid_expires_at"], _utc(paid["expires_at"]).timestamp(),
                      authorized + cap / rate * 3600]
            if paid.get("deadline") is not None:
                bounds.append(_utc(paid["deadline"]).timestamp())
            expiry = min(bounds)
            if not authorized <= now < expiry:
                return False
            if lease["state"] == "idle":
                if now >= lease["idle_expires_at"]:
                    return False
            elif not (settle_job and lease.get("job")
                      and (lease.get("preparation") or {}).get("state") == "prepared"):
                return False
            _require_allocation_bound(record)
            self.selection._owned(record, self.selection._recorded_offer(record))
            lease = {**lease, "owner_epoch": self.epoch, "paid_expires_at": expiry}
            if lease["state"] == "idle":
                lease["idle_expires_at"] = min(expiry, lease["idle_expires_at"])
            record = self._sync_deadline(self._save(record, lease))
            self._machine_identity = (record["operation_id"], record["pod_id"])
            self._arm(record)
        if lease["state"] == "active":
            assert settle_job is not None
            settle_job(RunPodLease(record["operation_id"], self.epoch, lease["generation"],
                                   lease["invocation_id"], record))
        self.started = True
        return True

    def recover_job(self, settle_job: Callable[[RunPodLease], None] | None = None) -> None:
        """Keep admission closed until the prior invocation is reconciled."""
        try:
            self.recover(adopt=True, settle_job=settle_job)
        except Exception:  # noqa: BLE001 - release failure must preserve the owner and its recovery timer.
            logging.getLogger(__name__).debug("Release failure must preserve the owner and its recovery timer", exc_info=True)
            # release() retains exact custody and arms a retry on failure.
            # Keep that owner alive in the host instead of cancelling its timer.
            if self.deadline_timer is None:
                raise

    def _discard_stale_capacity_intent(self, raw: Mapping[str, Any] | None) -> bool:
        if (raw is not None and raw.get("state") in {"capacity_retry_ready", "capacity_exhausted"}
                and raw.get("safe_to_retry") is True and raw.get("pod_id") is None
                and raw.get("capacity_rejection") == "ProviderCapacityUnavailable"):
            # A definite capacity rejection can leave a write-ahead intent
            # during its wait. Confirm zero exact-name/tag matches before
            # discarding it; every ambiguous create retains normal recovery.
            from runpod_lifecycle import api
            offer = self.selection._recorded_offer(raw)
            self.selection._owned(raw, offer)
            config = self.selection.config_factory(offer)
            account_gate(config.api_key, account_ref=raw["provider_account_ref"])

            async def inventory():
                return await async_provider_call(config.api_key, api.list_pods, config.api_key)

            pods = _run_sync(inventory())
            if not isinstance(pods, list) or any(not isinstance(pod, dict) for pod in pods):
                raise AcquisitionUnresolvedError("stale capacity intent inventory is unresolved")
            identities = {raw["request_name"], raw["operation_id"]}

            def matches(pod):
                tags = pod.get("tags", ())
                tags = tags.values() if isinstance(tags, dict) else tags if isinstance(tags, (list, tuple)) else (tags,)
                return pod.get("name") == raw["request_name"] or any(tag in identities for tag in tags if isinstance(tag, str))

            if any(matches(pod) for pod in pods):
                replace_target_record(self.selection.path, {
                    **raw, "state": "allocation_unknown", "safe_to_retry": False,
                    "reconciliation_required": True}, operation_id=raw["operation_id"])
                return False
            self.selection.path.unlink()
            print(f"recovered_stale_capacity_intent operation={raw['operation_id']}", file=sys.stderr, flush=True)
            return True
        return False

    def setup(self) -> Mapping[str, Any]:
        """Persist this owner's validated preferences while no lease is live.

        This is configuration only. It never observes offers or acquires a
        provider resource, and a saved cap remains a ceiling for a later,
        separately consented invocation.
        """
        from .target_selection import PaidSelectionError, save_runpod_preferences

        with self.lock:
            record = self._read()
            if record is not None and record.get("state") != "cleanup_complete":
                raise RunPodWorkerOwnerError("cannot change RunPod preferences while an owned lease is unresolved")
            preferences = self.selection.preferences
            if preferences.budget_cap_usd is None:
                raise PaidSelectionError("RunPod setup requires a positive budget_cap_usd preference")
            path = save_runpod_preferences(preferences.as_mapping())
            return {"state": "saved", "preferences": preferences.as_mapping(), "path": str(path)}

    def ls(self) -> list[Mapping[str, Any]]:
        """List this account owner's one current claim, without provider scans."""
        with self.lock:
            record = self._read()
            if record is None or record.get("state") == "cleanup_complete":
                return []
            lease = record["lease"]
            return [{
                "operation_id": record["operation_id"],
                "pod_id": record.get("pod_id"),
                "provider_account_ref": record["provider_account_ref"],
                "state": record["state"],
                "lease": {**{key: lease.get(key) for key in (
                    "state", "generation", "invocation_id", "paid_expires_at", "idle_expires_at",
                )}, "idle_timeout_s": lease.get("idle_seconds")},
            }]

    def _retry_recovery(self, operation: str) -> None:
        with self.lock:
            if self.closed:
                return
        try:
            with self.lock:
                record = self._read()
                reason = ((record or {}).get("lease") or {}).get("release_reason") or "recovery"
                if record is not None and record.get("operation_id") == operation:
                    try:
                        self._save(record, {**record["lease"], "release_mechanism": "recovery"})
                    except Exception as exc:  # noqa: BLE001 - metadata or recovery failure must retain durable retry authority.
                        logging.getLogger(__name__).debug("Metadata or recovery failure must retain durable retry authority", exc_info=True)
                        self.last_error_type = type(exc).__name__
            self.release(reason=reason, _expected_operation=operation)
        except Exception as exc:  # noqa: BLE001 - metadata or recovery failure must retain durable retry authority.
            logging.getLogger(__name__).debug("Metadata or recovery failure must retain durable retry authority", exc_info=True)
            self.last_error_type = type(exc).__name__

    def job_limits(self, invocation_id, *, consent=()):
        """Read claim authority without provider calls; rechecked on admission."""
        from .target_selection import ClaimedJob, PaidSelectionError, _utc

        with self.lock:
            record = self._read()
            lease = record.get("lease", {}) if record else {}
            now = self.clock()
            if record is not None and record["state"] not in {"claimed", "cleanup_complete"}:
                machine_id = record.get("pod_id") or record["operation_id"]
                if record["state"] == "cleanup_pending":
                    raise PaidSelectionError(
                        f"machine {machine_id} has an unresolved preparation: "
                        f"run `astrid machines release {machine_id}`, then claim again"
                    )
                raise PaidSelectionError(f"machine {machine_id} is {record['state']}: recovery is pending")
            if (self.closed or not self.started or record is None or record["state"] != "claimed"
                    or lease.get("owner_epoch") != self.epoch
                    or lease.get("state") not in {"idle", "active"}
                    or now >= lease["paid_expires_at"]
                    or (lease["state"] == "idle" and now >= lease["idle_expires_at"])):
                state = (f" (machine {record.get('pod_id')} is {record['state']})"
                         if record is not None and record["state"] == "cleanup_complete" else "")
                raise PaidSelectionError("no machine: run `astrid machines claim`" + state)
            paid = record["paid_limits"]
            expires = min(lease["paid_expires_at"], _utc(paid["expires_at"]).timestamp())
            rate = lease["hourly_usd"]
            # A keep grants a new cap from authorized_at; historic machine
            # cost remains cumulative but is not charged against that cap again.
            cost = max(0, now - _utc(paid["authorized_at"]).timestamp()) * rate / 3600
            budget = max(0, paid["max_usd"] - cost)
            expires = min(expires, now + budget / rate * 3600)
            limits = ClaimedJob(invocation_id, budget,
                                datetime.fromtimestamp(expires, timezone.utc).isoformat(),
                                lease["idle_seconds"], record["operation_id"], tuple(consent))
            limits.validate(datetime.fromtimestamp(now, timezone.utc))
            return limits

    def acquire(self, consent: Any, *, requested_idle_seconds: float | None = None,
                cancelled: Callable[[], bool] | None = None,
                defer_unsafe_release: bool = False) -> RunPodLease:
        from .worker_preparation import TargetObservationError, observation_failure_gate
        try:
            return self._acquire(consent, requested_idle_seconds=requested_idle_seconds, cancelled=cancelled)
        except TargetObservationError as exc:
            gate = observation_failure_gate(exc)
            if gate in {"GPU", "volume", "datacenter", "machine"}:
                # The failed gate may have run before on_acquired. Release only
                # the durable journal-created exact pod, outside the acquire
                # lock. An ambiguous create stays pending for reconciliation.
                captured = getattr(exc, "_astrid_failed_identity", None)
                try:
                    with self.lock:
                        record = self._read()
                        exact = (captured is not None and record is not None
                                 and (record.get("operation_id"), record.get("pod_id")) == captured)
                except Exception:  # noqa: BLE001 - custody: any failed identity read must refuse to authorize exact release
                    _logger.debug("Could not verify the failed acquisition identity", exc_info=True)
                    exact = False
                released = False
                if exact and not defer_unsafe_release:
                    try:
                        self.release(reason="custody_changed", _expected_operation=captured[0],
                                     expected_machine_id=captured[1])
                    except Exception:  # noqa: BLE001 - custody: any exact-release failure must preserve pending cleanup and retry
                        _logger.debug("Exact release failed after acquisition failure; preserving pending cleanup", exc_info=True)
                        pass  # Exact-release failure keeps durable pending custody/retry.
                    try:
                        with self.lock:
                            completed = self._read()
                            if (completed is not None and completed.get("state") == "cleanup_complete"
                                    and (completed.get("operation_id"), completed.get("pod_id")) == captured):
                                _validate_completed_release(completed)
                                released = True
                    except Exception:  # noqa: BLE001 - only a validated exact completion receipt can prove release.
                        logging.getLogger(__name__).debug("Only a validated exact completion receipt can prove release", exc_info=True)
                error = RunPodWorkerOwnerError(
                    f"RunPod acquisition failed; created pod {captured[1]} was released" if released else
                    "RunPod machine custody could not be verified; exact release or reconciliation required")
                error.release_identity = captured if exact and defer_unsafe_release else None
                # Allocation can precede selection's return and on_acquired.
                # Keep its captured identity even when cleanup or a later
                # journal read cannot prove that exact machine was released.
                error._astrid_failed_identity = captured
                context = dict(getattr(exc, "claim_context", {}))
                context["acquired"] = captured is not None or context.get("acquired", False)
                error.claim_context = context
                if captured is not None:
                    error.machine_failure = {
                        "id": captured[1], "lease": captured[0],
                        "after": "released" if released else "unknown",
                    }
                if released:
                    raise error from exc
                raise error from None
            raise

    def _acquire(self, consent: Any, *, requested_idle_seconds: float | None = None,
                 cancelled: Callable[[], bool] | None = None) -> RunPodLease:
        from .target_selection import ClaimedJob, _utc
        from .worker_preparation import TargetObservationError
        job = isinstance(consent, ClaimedJob)
        if job:
            current = self.job_limits(consent.invocation_id, consent=consent.consent)
            if current.operation_id != consent.operation_id:
                raise RunPodWorkerOwnerError("claimed machine changed before job admission")
            consent = current
        if not self.started:
            self.recover()
        with self.lock:
            if self._release_inflight or self._acquisition_cancel.is_set() or not self.started:
                raise AcquisitionUnresolvedError("lease release is already in progress")
            if not job and consent.invocation_id in self._paid_consent_ids:
                from .target_selection import PaidSelectionError
                raise PaidSelectionError("paid consent was already used; acquire requires fresh consent")
            record = self._read()
            previous = record["lease"] if record is not None else None
            if record is not None and record["state"] == "cleanup_complete":
                # The same journal is reused only after exact release is proved.
                _validate_completed_release(record)
                previous = None
            if previous is not None and (
                record["state"] != "claimed" or previous["state"] != "idle"
                or previous["owner_epoch"] != self.epoch
                or self.clock() >= previous["idle_expires_at"]
                or self.clock() >= previous["paid_expires_at"]
            ):
                raise RunPodWorkerOwnerError("active, expired or unresolved lease prevents admission")
            idle = runpod_idle_seconds(requested=requested_idle_seconds, environ=self.environ,
                                       service_environ=self.service_environ)
            if idle > consent.idle_seconds:
                raise RunPodWorkerOwnerError("selected idle exceeds disclosed paid idle")
            lease = {"schema": "astrid.runpod.lease.v1", "state": "preparing",
                     "owner_epoch": self.epoch, "generation": 1 if previous is None else previous["generation"] + 1,
                     "invocation_id": consent.invocation_id, "idle_seconds": idle,
                     "started_at": self.clock() if previous is None else previous["started_at"]}
            if previous is not None and previous.get("preparation") is not None:
                lease["preparation"] = previous["preparation"]
            if previous is not None and previous.get("last_job") is not None:
                lease["last_job"] = previous["last_job"]
            if previous is not None and previous.get("keep_until_release"):
                lease["keep_until_release"] = True
            # Only P1's already-owned account lock is bypassed here, as in R02.
            acquired = False
            try:
                claimed = dict(_run_sync(self.selection._select(
                    consent, lease=lease, lock_held=True,
                    cancelled=lambda: self._acquisition_cancel.is_set() or (cancelled is not None and cancelled()))))
                acquired = True
                paid_started = (_utc(claimed["paid_limits"]["authorized_at"]).timestamp()
                                if previous is None else previous["started_at"])
                cost = ((max(0, self.clock() - paid_started) * claimed["paid_limits"]["hourly_usd"] / 3600)
                        if previous is None else previous.get("estimated_cost_usd", 0)
                        + max(0, self.clock() - previous.get("accounted_at", previous["started_at"]))
                        * previous["hourly_usd"] / 3600)
                lease.update(state="active", paid_expires_at=min(
                                 _utc(claimed["paid_limits"]["expires_at"]).timestamp(),
                                 _utc(consent.deadline).timestamp() if job else float("inf")),
                             hourly_usd=claimed["paid_limits"]["hourly_usd"],
                             started_at=paid_started, estimated_cost_usd=cost, accounted_at=self.clock())
                claimed = self._save(claimed, lease, estimated_cost_usd=cost)
                if claimed.get("self_stop", {}).get("deadline") != lease["paid_expires_at"]:
                    claimed = self._sync_deadline(claimed)
                if not job:
                    self._paid_consent_ids.add(consent.invocation_id)
                self._machine_identity = (claimed["operation_id"], claimed["pod_id"])
            except BaseException as exc:
                cast(_ClaimFailureContext, exc).claim_context = {"acquired": acquired, "preparation_job": False}
                current = self.selection._read()
                if isinstance(exc, PodWatchdogError) and current is not None and current.get("pod_id"):
                    self.release(reason="watchdog_unavailable", _expected_operation=current["operation_id"],
                                 expected_machine_id=current["pod_id"])
                    raise
                if isinstance(exc, TargetObservationError) and current is not None:
                    operation, pod = current.get("operation_id"), current.get("pod_id")
                    exact = (isinstance(operation, str) and re.fullmatch(r"[0-9a-f]{32}", operation)
                             and isinstance(pod, str) and bool(pod)
                             and current.get("request_name") == "astrid-product-" + operation
                             and current.get("name") == current.get("request_name")
                             and current.get("provider_account_ref") == self.selection.preferences.provider_account_ref
                             and current.get("release_authorized") is True
                             and (record is None or record.get("operation_id") == operation)
                             and (self._machine_identity is None or self._machine_identity == (operation, pod)))
                    exc._astrid_failed_identity = (operation, pod) if exact else None
                if (current is not None and current.get("state") == "allocation_ready"
                        and current.get("create_attempts") == 0 and current.get("pod_id") is None):
                    # This process still owns the lock and has not written the
                    # pending-POST stamp. Cancellation here cannot have allocated.
                    self.selection.path.unlink()
                    current = None
                if current is not None and current.get("state") != "cleanup_complete" and (acquired or current.get("state") != "claimed"
                                           or current.get("lease", {}).get("state") == "preparing"):
                    self.started = False
                    self._cancel()
                    operation = current["operation_id"]
                    self._capacity_retry_operation = (operation if
                        current.get("state") in {"capacity_retry_ready", "capacity_exhausted"}
                        and current.get("safe_to_retry") is True and current.get("pod_id") is None
                        and current.get("capacity_rejection") == "ProviderCapacityUnavailable" else None)
                    self.deadline_timer = self.timer(self._provider_retry_delay(current), lambda: self._retry_recovery(operation))
                raise
            self._arm(claimed)
            return RunPodLease(claimed["operation_id"], self.epoch, lease["generation"],
                               consent.invocation_id, claimed)

    def start_fresh_claim(self) -> None:
        """Admit first manual claim only from empty or verified ended custody."""
        with self.lock:
            record = self.selection._read()
            if record is not None:
                if record.get("state") != "cleanup_complete":
                    machine = record.get("pod_id") or record.get("operation_id") or "unknown"
                    raise RunPodWorkerOwnerError(
                        f"claim refuses existing custody {machine}; release or reconcile it with `astrid machines`")
                _validate_completed_release(record)
            self.started = True

    def claim(self, consent: Any, *, requested_idle_seconds: float,
              cancelled: Callable[[], bool] | None = None) -> Mapping[str, Any]:
        """Claim through ordinary acquisition, then retain without a generation job."""
        with self.lock:
            if self.closed:
                raise RunPodWorkerOwnerError("claim requires a running host with a live RunPod owner")
            from .target_selection import PaidRunConsent, PaidSelectionError
            if (not isinstance(consent, PaidRunConsent) or consent.preparation_seconds != 0
                    or consent.execution_seconds != 0 or consent.idle_seconds != requested_idle_seconds
                    or requested_idle_seconds <= 0):
                raise PaidSelectionError("claim requires fresh paid consent for finite initial idle retention")
            if not self.started and self._capacity_retry_operation is not None:
                if self._release_inflight or self._acquisition_cancel.is_set():
                    raise AcquisitionUnresolvedError("lease release is already in progress")
                raw = self.selection._read()
                if raw is not None and raw.get("operation_id") == self._capacity_retry_operation:
                    self._discard_stale_capacity_intent(raw)
                # The recovery timer may already have cleared the verified intent.
                # Never reopen for any remaining or different custody.
                if self.selection._read() is None:
                    self._cancel()
                    self._capacity_retry_operation = None
                    self.started = True
            if not self.started:
                raise RunPodWorkerOwnerError("claim requires a running host with a live RunPod owner")
            invocation = self.acquire(consent, requested_idle_seconds=requested_idle_seconds,
                                      cancelled=cancelled)
            self.settle(invocation)
            return self._read()

    def keep(self, machine_id: str, consent: Any, until_release: bool = False) -> Mapping[str, Any]:
        """Replace the exact live lease's paid bound using fresh explicit consent."""
        from .target_selection import PaidRunConsent, PaidSelectionError, RunPodOffer, _number, _utc

        with self.lock:
            if self.closed or not self.started:
                raise RunPodWorkerOwnerError("keep requires a running host that owns this machine")
            if self._release_inflight:
                raise AcquisitionUnresolvedError("lease release is already in progress; keep refused")
            record = self._read()
            lease = dict(record["lease"]) if record is not None else {}
            now = self.clock()
            if (not isinstance(machine_id, str) or not machine_id.strip()
                    or record is None or record.get("pod_id") != machine_id
                    or self._machine_identity != (record["operation_id"], machine_id)
                    or record.get("state") != "claimed" or lease.get("state") not in {"idle", "active"}
                    or lease.get("owner_epoch") != self.epoch
                    or now >= lease["paid_expires_at"]
                    or lease["state"] == "idle" and now >= lease["idle_expires_at"]):
                raise RunPodWorkerOwnerError("keep requires the exact live machine owned by this host")
            if not isinstance(consent, PaidRunConsent) or type(until_release) is not bool:
                raise PaidSelectionError("keep requires fresh paid consent and a boolean until-release selection")
            limits = record["paid_limits"]
            rate = _number(limits.get("hourly_usd"), "recorded hourly USD rate")
            digest = limits.get("offer_digest")
            if (not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                    or lease.get("hourly_usd") != rate):
                raise PaidSelectionError("recorded RunPod offer and rate cannot be confirmed")
            # This checks the original create authority and exact placement,
            # without observing stock or constructing another provider owner.
            self.selection._owned(record, RunPodOffer(
                record["provider_account_ref"], record["gpu_type"], rate, "retained-keep",
                record.get("network_volume_datacenter_id"), record.get("accepted_gpu_type_id")))
            current = datetime.fromtimestamp(now, timezone.utc)
            if (consent.invocation_id == limits.get("invocation_id")
                    or consent.invocation_id in self._paid_consent_ids):
                raise PaidSelectionError("paid consent was already used; keep requires fresh consent")
            try:
                provider_bound = datetime.fromisoformat(record["allocation_terminate_after"].replace("Z", "+00:00"))
                if provider_bound.utcoffset() is None:
                    raise ValueError("missing timezone")
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                raise PaidSelectionError("provider termination deadline cannot be confirmed; release and claim again") from exc
            consent, window = _fit_keep_window(consent, rate=rate, now=current, provider_bound=provider_bound)
            consent.validate(_RecordedPaidOffer(rate, digest), self.selection.preferences, current)
            # A keep ADDS its window to the authorization still unspent. It
            # never replaces the current release deadline with an earlier one.
            previous_paid = record["paid_limits"]
            previous_expiry = min(lease["paid_expires_at"], _utc(previous_paid["expires_at"]).timestamp())
            carried_seconds = max(0.0, previous_expiry - now)
            carried_usd = carried_seconds * rate / 3600
            expiry_ts = min(now + carried_seconds + consent.idle_seconds, provider_bound.timestamp())
            if expiry_ts < previous_expiry - 1e-6:
                raise PaidSelectionError("keep would shorten the current release deadline; refused")
            expiry = datetime.fromtimestamp(expiry_ts, timezone.utc)
            total_cap = carried_usd + consent.max_usd
            cost = (_number(lease.get("estimated_cost_usd", 0), "estimated USD cost", zero=True)
                    + max(0, now - lease.get("accounted_at", lease["started_at"])) * rate / 3600)
            idle_seconds = max(consent.idle_seconds, _number(lease.get("idle_seconds", 0), "idle seconds", zero=True))
            lease.update(paid_expires_at=expiry.timestamp(),
                         idle_expires_at=(expiry.timestamp() if until_release else
                                          min(max(now + idle_seconds, lease.get("idle_expires_at", 0)),
                                              expiry.timestamp())),
                         idle_seconds=idle_seconds, keep_until_release=until_release,
                         estimated_cost_usd=cost, accounted_at=now)
            paid_limits = {"invocation_id": consent.invocation_id, "offer_digest": digest,
                           "hourly_usd": rate, "max_usd": total_cap,
                           "deadline": expiry.isoformat(), "expires_at": expiry.isoformat(),
                           "authorized_at": current.isoformat(), "idle_seconds": idle_seconds}
            window = {**window, "previous_expires_at": datetime.fromtimestamp(previous_expiry, timezone.utc).isoformat(),
                      "carried_usd": carried_usd, "added_usd": consent.max_usd, "total_max_usd": total_cap}
            record = self._save(record, lease, paid_limits=paid_limits, estimated_cost_usd=cost,
                                last_keep={**window, "expires_at": expiry.isoformat()})
            record = self._sync_deadline(record)
            self._paid_consent_ids.add(consent.invocation_id)
            self._arm(record)
            return record

    def settle(self, invocation: RunPodLease, *, outcome: str = "success",
               failure: Mapping[str, Any] | None = None,
               node_ids: frozenset[str] = frozenset(), node_names: frozenset[str] = frozenset()) -> None:
        """Called by the host after that exact invocation has settled."""
        with self.lock:
            record = self._read()
            if record is None:
                raise RunPodWorkerOwnerError("lease custody is missing")
            lease = dict(record["lease"])
            if (invocation.operation_id != record["operation_id"] or invocation.owner_epoch != self.epoch
                    or lease["owner_epoch"] != self.epoch or invocation.generation != lease["generation"]
                    or invocation.invocation_id != lease["invocation_id"]):
                raise RunPodWorkerOwnerError("invocation lease belongs to another holder")
            if lease["state"] in {"idle", "releasing"}:
                return  # Release owns the terminal transition; never re-arm it.
            if record["state"] != "claimed" or lease["state"] != "active":
                raise RunPodWorkerOwnerError("release already fences this invocation")
            if self.closed or self.clock() >= lease["paid_expires_at"]:
                raise RunPodWorkerOwnerError("paid lease expired before settlement")
            preparation = lease.get("preparation")
            if preparation is not None and (preparation["state"] != "prepared"
                    and not (preparation["state"] == "stale_after_failure" and outcome in {"failed", "cancelled"})):
                raise RunPodWorkerOwnerError("unresolved preparation cannot enter warm retention")
            if outcome not in {"success", "failed", "cancelled"}:
                raise RunPodWorkerOwnerError("invalid job outcome")
            from .failure_diagnostics import safe_stored_summary
            lease.update(last_job={"outcome": outcome, "generation": lease["generation"],
                                   "failure": safe_stored_summary(failure, node_ids=node_ids, node_names=node_names)
                                   if outcome != "success" else None,
                                   "structural_node_ids": sorted(node_ids) if outcome != "success" else [],
                                   "structural_names": sorted(node_names) if outcome != "success" else []},
                         state="idle", idle_expires_at=(lease["paid_expires_at"] if lease.get("keep_until_release")
                         else min(self.clock() + lease["idle_seconds"], lease["paid_expires_at"])))
            record = self._save(record, lease)
            record = self._sync_deadline(record)
            self._arm(record)

    def note_failed_job(self, invocation: RunPodLease, failure: Mapping[str, Any], *,
                        outcome: str = "failed", node_ids: frozenset[str] = frozenset(),
                        node_names: frozenset[str] = frozenset()) -> None:
        """Keep bounded last-job facts even when unsafe custody must be released."""
        from .failure_diagnostics import safe_stored_summary

        with self.lock:
            record = self._read()
            lease = dict(record["lease"]) if record is not None else {}
            if (record is None or record.get("operation_id") != invocation.operation_id
                    or lease.get("owner_epoch") != invocation.owner_epoch
                    or lease.get("generation") != invocation.generation
                    or lease.get("invocation_id") != invocation.invocation_id
                    or lease.get("state") not in {"active", "preparing"}
                    or outcome not in {"failed", "cancelled"}):
                return
            lease["last_job"] = {"outcome": outcome, "generation": lease["generation"],
                                 "failure": safe_stored_summary(failure, node_ids=node_ids, node_names=node_names),
                                 "structural_node_ids": sorted(node_ids),
                                 "structural_names": sorted(node_names)}
            self._save(record, lease)

    def preparation_claim(self, invocation: RunPodLease) -> dict[str, Any]:
        """Only the current active holder may prepare under this account lock."""
        record = self._read()
        lease = record["lease"] if record is not None else {}
        if (self._release_inflight or record is None or record["state"] != "claimed"
                or lease.get("state") != "active" or invocation.operation_id != record["operation_id"]
                or invocation.owner_epoch != self.epoch or lease.get("owner_epoch") != self.epoch
                or invocation.generation != lease.get("generation")
                or invocation.invocation_id != lease.get("invocation_id")
                or self.clock() >= lease["paid_expires_at"]):
            raise RunPodWorkerOwnerError("preparation requires the exact active invocation lease")
        return record

    def begin_failure_observation(self, invocation: RunPodLease, pod_id: str) -> tuple[tuple[str, str, int, str], threading.Event]:
        """Register an exact invocation before an out-of-lock remote probe."""
        key = (invocation.operation_id, invocation.owner_epoch, invocation.generation, pod_id)
        with self.lock:
            record = self.preparation_claim(invocation)
            if record.get("pod_id") != pod_id:
                raise RunPodWorkerOwnerError("failure observation differs from machine custody")
            event = threading.Event()
            with self._observer_lock:
                self._failure_observers[key] = event
        return key, event

    def end_failure_observation(self, key: tuple[str, str, int, str]) -> None:
        with self._observer_lock:
            self._failure_observers.pop(key, None)

    def _abort_failure_observation(self, record: Mapping[str, Any] | None) -> None:
        if record is None:
            return
        lease = record.get("lease") or {}
        key = (record.get("operation_id"), lease.get("owner_epoch"),
               lease.get("generation"), record.get("pod_id"))
        with self._observer_lock:
            event = self._failure_observers.get(key)
            if event is not None:
                event.set()

    def _check_observer_children(self, record: Mapping[str, Any] | None) -> None:
        """Never resume deletion/replacement while an old local caller lives."""
        had_local_child = bool(self._unreaped_children)
        try:
            for child in tuple(self._unreaped_children):
                if not any(pending is child for pending in self._unreaped_children):
                    continue
                if not child.is_alive():
                    child.join(timeout=0)
                    # Forget every reference before close: a later reap failure
                    # must never leave a closed handle for the next retry.
                    self._unreaped_children = [pending for pending in self._unreaped_children
                                              if pending is not child]
                    child.close()
        finally:
            if (had_local_child and not self._unreaped_children and record is not None
                    and record.get("observer_unreaped") is True):
                self._save(record, record["lease"], observer_unreaped=False)
        if self._unreaped_children:
            raise AcquisitionUnresolvedError("bounded pod observer still lives; exact custody remains pending")
        if record is not None and record.get("observer_unreaped") is True:
            if not had_local_child:
                raise AcquisitionUnresolvedError("unreaped observer has no local death proof; exact custody remains pending")

    def fence_unreaped_observer(self, invocation: RunPodLease, pod_id: str, child: Any) -> None:
        """An unkillable local HTTPS caller may still mutate this exact pod."""
        with self.lock:
            record = self._read()
            lease = record.get("lease") if record is not None else {}
            if (record is None or record.get("operation_id") != invocation.operation_id
                    or record.get("pod_id") != pod_id or lease.get("owner_epoch") != invocation.owner_epoch
                    or lease.get("generation") != invocation.generation):
                raise AcquisitionUnresolvedError("unreaped observer custody changed")
            self._unreaped_children.append(child)
            self._save(record, {**lease, "state": "releasing", "release_reason": "observer_unreaped"},
                       state="cleanup_pending", reconciliation_required=True, observer_unreaped=True)
            self._cancel()
            self.deadline_timer = self.timer(self._provider_retry_delay(record), lambda: self._retry_recovery(invocation.operation_id))

    def release(self, *, reason: str = "explicit", _expected_operation: str | None = None,
                expected_machine_id: str | None = None) -> Mapping[str, Any] | None:
        # Release must reach an acquisition that currently holds self.lock.
        # Exact-id or old-timer requests cannot cancel a different machine.
        observed = self.selection._read()
        if ((expected_machine_id is None or observed is not None and observed.get("pod_id") == expected_machine_id)
                and (_expected_operation is None or observed is not None and observed.get("operation_id") == _expected_operation)):
            self._acquisition_cancel.set()
            self._abort_failure_observation(observed)
        with self.lock:
            if expected_machine_id is not None:
                current = self._read()
                if (not isinstance(expected_machine_id, str) or not expected_machine_id.strip()
                        or current is None or current.get("pod_id") != expected_machine_id):
                    raise RunPodWorkerOwnerError("current lease differs from the requested machine; release refused")
            if _expected_operation is not None:
                current = self._read()
                if current is None or current["operation_id"] != _expected_operation:
                    return current
            current = self._read()
            self._abort_failure_observation(current)
            try:
                self._check_observer_children(current)
            except Exception as exc:  # noqa: BLE001 - any incomplete release must retain custody and recovery.
                logging.getLogger(__name__).debug("Any incomplete release must retain custody and recovery", exc_info=True)
                self.last_error_type = type(exc).__name__
                if current is not None and not self.closed:
                    if self.deadline_timer is not None:
                        self.deadline_timer.cancel()
                    self.deadline_timer = self.timer(self._provider_retry_delay(current), lambda: self._retry_recovery(current["operation_id"]))
                raise
            if self._release_inflight:
                raise AcquisitionUnresolvedError("lease release is already in progress")
            self._release_inflight = True
        try:
            with provider_budget(EXACT_CLEANUP_SECONDS, cleanup=True):
                return self._release(reason=reason)
        except Exception as exc:  # noqa: BLE001 - any incomplete release must retain custody and recovery.
            logging.getLogger(__name__).debug("Any incomplete release must retain custody and recovery", exc_info=True)
            with self.lock:
                self.last_error_type = type(exc).__name__
                if not self.closed:
                    if self.deadline_timer is not None:
                        self.deadline_timer.cancel()
                    record = self.selection._read()
                    if record is not None:
                        operation = record["operation_id"]
                        self.deadline_timer = self.timer(self._provider_retry_delay(record), lambda: self._retry_recovery(operation))
            raise
        finally:
            with self.lock:
                self._release_inflight = False
                self._acquisition_cancel.clear()

    def _release(self, *, reason: str) -> Mapping[str, Any] | None:
        from .target_selection import RunPodOffer
        from .worker_preparation import reconcile_target
        cleanup_deadline = time.monotonic() + EXACT_CLEANUP_SECONDS

        def exact_cleanup_ops(record: Mapping[str, Any]):
            from .remote_placement import connect_claimed_for_preparation

            if time.monotonic() >= cleanup_deadline:
                raise AcquisitionUnresolvedError("exact cleanup transport budget expired")
            claim = connect_claimed_for_preparation({**record, "state": "claimed"})
            bounded = getattr(claim.ops, "bounded", None)
            return bounded(cleanup_deadline) if bounded is not None else claim.ops

        with self.lock:
            self._discard_stale_capacity_intent(self.selection._read())
            record = self._read()
            if record is None:
                return None
            if record["state"] == "cleanup_complete":
                _validate_completed_release(record)
                self.started = True
                return record
            self.started = False
            self._cancel()
            limits = record["paid_limits"]
            config = self.selection.config_factory(RunPodOffer(
                record["provider_account_ref"], record["gpu_type"], limits["hourly_usd"], "lease-release"))
            account_gate(config.api_key, account_ref=record["provider_account_ref"])
            if not record.get("pod_id"):
                # Never create here, including zero exact-name matches.
                volume = {"id": record.get("network_volume_id"), "name": record.get("network_volume_name"),
                          "size": record.get("network_volume_size_gb"),
                          "dataCenterId": record.get("network_volume_datacenter_id")}
                try:
                    _run_sync(reconcile_target.__wrapped__(config, handle_path=self.selection.path,
                              attempt=record, volume=volume, ready_timeout_seconds=1))
                except Exception:  # noqa: BLE001 - unverified stop or cleanup must retain exact custody.
                    logging.getLogger(__name__).debug("Unverified stop or cleanup must retain exact custody", exc_info=True)
                    record = self._read()
                    if record is None or not record.get("pod_id"):
                        raise AcquisitionUnresolvedError("original create remains unresolved; no replacement is permitted") from None
                record = self._read()
            lease = {**record["lease"], "state": "releasing", "release_reason": reason}
            record = self._save(record, lease, state="cleanup_pending", reconciliation_required=True)
            preparation = lease.get("preparation")
            if preparation is not None:
                if preparation["state"] == "preparing":
                    preparation = {**preparation, "state": "unresolved"}
                    lease = {**lease, "preparation": preparation}
                    record = self._save(record, lease)
                job = preparation.get("job")
                if job is not None and job["state"] not in {"exited", "cancelled"} and reason in {"provider_terminated", "self_stop"}:
                    # The provider already ended the pod: there is no process left to stop.
                    preparation = {**preparation, "state": "unresolved", "job": {"id": job["id"], "state": "cancelled"}}
                    lease = {**lease, "preparation": preparation}
                    record = self._save(record, lease)
            machine_job = lease.get("job")
            if (machine_job is not None and machine_job["state"] not in {"exited", "cancelled"}
                    and reason in {"provider_terminated", "self_stop"}):
                lease = {**lease, "job": {"id": machine_job["id"], "state": "cancelled"}}
                record = self._save(record, lease)
            identity = (record["operation_id"], record["pod_id"],
                        lease["owner_epoch"], lease["generation"], lease["invocation_id"])

        # Transport may block on a slow HTTP stream. Keep only the account's
        # durable releasing fence, never the invocation lock, across the RPC.
        for kind in ("preparation", "machine"):
            with self.lock:
                record = self._read()
                if record is None or record["state"] != "cleanup_pending" or (
                        record["operation_id"], record["pod_id"],
                        record["lease"]["owner_epoch"], record["lease"]["generation"],
                        record["lease"]["invocation_id"]) != identity:
                    raise AcquisitionUnresolvedError("exact cleanup custody changed during cancellation")
                lease = record["lease"]
                preparation = lease.get("preparation")
                job = (preparation or {}).get("job") if kind == "preparation" else lease.get("job")
                if job is None or job["state"] in {"exited", "cancelled"}:
                    continue
                job_id = job["id"]
            # One monotonic deadline covers both cancels, including connect,
            # framed response parsing and child cleanup. A lost/wrong ACK
            # leaves the exact journaled job pending for a later retry.
            ops = exact_cleanup_ops(record)
            try:
                stopped = ops.job_cancel(job_id)
            except Exception:  # noqa: BLE001 - unverified stop or cleanup must retain exact custody.
                logging.getLogger(__name__).debug("Unverified stop or cleanup must retain exact custody", exc_info=True)
                child = getattr(ops, "unreaped_child", None)
                if child is not None:
                    with self.lock:
                        self._unreaped_children.append(child)
                        current = self._read()
                        if current is not None:
                            self._save(current, current["lease"], observer_unreaped=True)
                raise
            if stopped.get("id") != job_id or stopped.get("state") not in {"exited", "cancelled"}:
                raise AcquisitionUnresolvedError(f"exact {kind} job stop remains unresolved")
            with self.lock:
                record = self._read()
                if record is None or record["state"] != "cleanup_pending" or (
                        record["operation_id"], record["pod_id"],
                        record["lease"]["owner_epoch"], record["lease"]["generation"],
                        record["lease"]["invocation_id"]) != identity:
                    raise AcquisitionUnresolvedError("exact cleanup custody changed after cancellation")
                lease = record["lease"]
                preparation = lease.get("preparation")
                current_job = (preparation or {}).get("job") if kind == "preparation" else lease.get("job")
                if current_job is None or current_job["id"] != job_id or current_job["state"] not in {"starting", "running"}:
                    raise AcquisitionUnresolvedError("exact cleanup job checkpoint changed after cancellation")
                if kind == "preparation":
                    lease = {**lease, "preparation": {**preparation, "state": "unresolved",
                             "job": {"id": job_id, "state": stopped["state"]}}}
                else:
                    lease = {**lease, "job": {"id": job_id, "state": stopped["state"]}}
                record = self._save(record, lease)
        observer_key = (identity[0], identity[2], identity[3], identity[1])
        while True:
            with self._observer_lock:
                observing = observer_key in self._failure_observers
            if not observing:
                break
            if time.monotonic() >= cleanup_deadline:
                raise AcquisitionUnresolvedError("failure observer drain exceeded exact cleanup budget")
            time.sleep(min(0.02, max(0, cleanup_deadline - time.monotonic())))
        with self.lock:
            record = self._read()
            if record is None or record["state"] != "cleanup_pending" or (
                    record["operation_id"], record["pod_id"], record["lease"]["owner_epoch"],
                    record["lease"]["generation"], record["lease"]["invocation_id"]) != identity:
                raise AcquisitionUnresolvedError("exact cleanup custody changed before quiescence")
            if record.get("observer_unreaped") is True:
                raise AcquisitionUnresolvedError("unreaped observer keeps exact cleanup pending")
            if record["lease"].get("preparation") is not None or record["lease"].get("job") is not None:
                validate_lease_preparation(record, releasing=True)
        # Keep the account lock, but let a completing host invocation call
        # settle while quiescence waits for it. Durable releasing state and
        # _release_inflight fence admission and competing release dispatch.
        result = _run_sync(_release_exact_target_after_quiescence.__wrapped__(
            config, handle_path=self.selection.path, attempt=record,
            quiesce_worker=self.quiesce, resume=True))
        with self.lock:
            lease = {**dict(result["lease"]), "ended": reason, "ended_at": self.clock()}
            elapsed = max(0, self.clock() - lease.get("accounted_at", lease["started_at"]))
            result = self._save(result, lease, estimated_cost_usd=lease.get("estimated_cost_usd", 0)
                                + elapsed * lease.get("hourly_usd", limits["hourly_usd"]) / 3600)
            self._record_ended(result)
            self.started = True
            return result

    ENDED_KEEP = 20

    def ended_path(self) -> Path:
        return ended_leases_path(self.selection.path)

    def _record_ended(self, record: Mapping[str, Any]) -> None:
        """Keep the last few ended leases beside the journal, for ``astrid machines``."""
        from .machine import lease_row

        path = self.ended_path()
        try:
            rows = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else []
        except (OSError, ValueError):
            rows = []
        row = lease_row(record)
        rows = [item for item in rows if isinstance(item, dict) and item.get("lease") != row["lease"]]
        rows = (rows + [row])[-self.ENDED_KEEP:]
        partial = path.with_name(path.name + ".partial")
        partial.write_text(json.dumps(rows, sort_keys=True, indent=1), encoding="utf-8")
        partial.replace(path)

    def observe_liveness(self, *, observe: Callable[[str], str] | None = None) -> str | None:
        """Ask the provider about this account's live lease; end it if the pod is gone.

        Returns ``None`` (no live lease), ``"live"``, or ``"provider_terminated"``
        after the lease was ended with that reason (it leaves warm reuse and stops
        being charged). ``observe(pod_id)`` returns ``live`` or ``gone``.
        """
        from .target_selection import RunPodOffer
        with self.lock:
            if self.closed or self._release_inflight:
                return None
            record = self._read()
            if (record is None or record["state"] != "claimed" or not record.get("pod_id")
                    or record["lease"]["state"] not in {"active", "idle"}):
                return None
            operation, pod_id = record["operation_id"], record["pod_id"]
            if observe is None:
                limits = record["paid_limits"]
                config = self.selection.config_factory(RunPodOffer(
                    record["provider_account_ref"], record["gpu_type"], limits["hourly_usd"], "lease-liveness"))
                account_gate(config.api_key, account_ref=record["provider_account_ref"])
                observe = lambda pod: provider_pod_state(config.api_key, pod)  # noqa: E731
        if observe(pod_id) not in {"gone", "stopped"}:
            return "live"
        self_stop = record.get("self_stop", {})
        reason = ("self_stop" if self_stop.get("acknowledged") is True
                  and self.clock() >= self_stop["deadline"] else "provider_terminated")
        self.release(reason=reason, _expected_operation=operation)
        return reason

    def can_hand_off(self) -> bool:
        """Whether host shutdown may leave this claim for the next host to adopt.

        Only a verified idle claim qualifies: its pod watchdog has acknowledged a
        self-stop deadline that is no later than the provider's allocation-time
        termination bound, so the pod stays bounded while no host runs. A
        restarted host adopts it through ``recover_job``; anything else
        (preparing, active, releasing, unacknowledged watchdog) is released.
        """
        from .target_selection import _utc

        with self.lock:
            if self._release_inflight or self.closed or not self.started:
                return False
            record = self._read()
            if record is None or record.get("state") != "claimed" or not record.get("pod_id"):
                return False
            lease = record.get("lease") or {}
            self_stop = record.get("self_stop") or {}
            now = self.clock()
            try:
                bound = _utc(record["allocation_terminate_after"]).timestamp()
                deadline = float(self_stop["deadline"])
                idle_until = float(lease["idle_expires_at"])
            except Exception:  # noqa: BLE001 - unproven bounds keep the release-on-shutdown default.
                return False
            job = lease.get("job")
            preparation = lease.get("preparation")
            return (lease.get("state") == "idle"
                    and lease.get("owner_epoch") == self.epoch
                    and self_stop.get("acknowledged") is True
                    and now < idle_until and deadline <= bound
                    and record.get("observer_unreaped") is not True
                    and (preparation is None or preparation.get("state") == "prepared")
                    and (job is None or job.get("state") in {"exited", "cancelled"}))

    def close(self) -> None:
        """Host shutdown; saved custody is cleaned before the next admission."""
        self._acquisition_cancel.set()
        with self.lock:
            if self._release_inflight:
                raise RunPodWorkerOwnerError("wait for the in-progress exact release before closing its owner")
            if not self.closed:
                self._cancel()
                self.release_control.close()
                self.closed = True
                self.account.__exit__(None, None, None)


class RunPodWarmSessionOwner:
    """Retain one journal-created session using the host's existing WarmHolds.

    The F07/A10 owner supplies ``release_task(request)`` to dispatch/resume its
    Runtime release task with the stable idempotency key. That task calls the
    existing release_prepared_worker; timer threads never delete provider pods.
    A new owner must call recover before admission, including after restart.
    """

    _identity_fields = ("operation_id", "provider_account_ref", "pod_id", "gpu_type",
                        "worker_image", "network_volume_id", "volume_mount_path")

    def __init__(self, preparer: Any, *, release_task: Callable[[Mapping[str, Any]], Mapping[str, Any]],
                 holds: WarmHolds | None = None, requested_idle_seconds: float | None = None,
                 environ: Mapping[str, str] | None = None,
                 service_environ: Mapping[str, str] | None = None,
                 clock: Callable[[], float] = time.time, timer: Any = _start_timer) -> None:
        if not callable(release_task):
            raise RunPodWorkerOwnerError("a Runtime release-task dispatcher is required")
        self.preparer, self.release_task = preparer, release_task
        self.clock, self.timer = clock, timer
        self.holds = holds if holds is not None else WarmHolds(clock=clock, timer=timer)
        self.idle = runpod_idle_seconds(requested=requested_idle_seconds, environ=environ,
                                       service_environ=service_environ)
        self.lock = threading.RLock()
        self.lease = None
        self.deadline_timer = None
        record = preparer._read_claim(allowed_states=("claimed", "release_pending", "cleanup_pending", "cleanup_complete"))
        self.identity = {key: record.get(key) for key in self._identity_fields}
        self.key = (str(preparer.claim_handle_path), *self.identity.values())
        self._check_identity(record)

    def _check_identity(self, record: Mapping[str, Any]) -> None:
        operation = record.get("operation_id")
        if (any(not value for value in self.identity.values())
                or any(record.get(key) != value for key, value in self.identity.items())
                or record.get("acquisition_mode") != "allocate"
                or record.get("release_authorized") is not True
                or record.get("target_identity_verified") is not True
                or record.get("request_name") != "astrid-product-" + str(operation)
                or record.get("name") != record["request_name"]):
            raise RunPodWorkerOwnerError("warm session differs from the journal-created account/pod/GPU/image/volume")

    def _read(self) -> dict[str, Any]:
        record = self.preparer._read_claim(allowed_states=("claimed", "release_pending", "cleanup_pending", "cleanup_complete"))
        self._check_identity(record)
        return record

    def _save(self, record: Mapping[str, Any], warm: Mapping[str, Any], **changes: Any) -> None:
        value = {**record, "warm_session": dict(warm), **changes}
        replace_target_record(self.preparer.claim_handle_path, value,
                              operation_id=self.identity["operation_id"])
        if value["state"] == "claimed" and warm["state"] in {"active", "idle"}:
            deadline = (min(warm["idle_expires_at"], warm["paid_expires_at"])
                        if warm["state"] == "idle" else warm["paid_expires_at"])
            try:
                sync_deadline(value, self.preparer.claim_handle_path, deadline)
            except PodWatchdogError:
                replace_target_record(self.preparer.claim_handle_path,
                                      {**value, "warm_session": {**warm, "state": "releasing"},
                                       "state": "cleanup_pending", "reconciliation_required": True},
                                      operation_id=self.identity["operation_id"])
                raise

    @contextmanager
    def _deadline_guard(self) -> Iterator[None]:
        try:
            yield
        except PodWatchdogError:
            # The target lock has been released before exact cleanup dispatch.
            self._expire("watchdog_unavailable", self._warm(self._read())["generation"])
            raise

    def _bounds(self, record: Mapping[str, Any]) -> tuple[str, float, float]:
        from .target_selection import _number, _utc
        try:
            paid = record["paid_limits"]
            invocation = paid["invocation_id"]
            if not isinstance(invocation, str) or not invocation:
                raise ValueError()
            rate = _number(paid["hourly_usd"], "hourly USD rate")
            cap = _number(paid["max_usd"], "USD cap")
            authorized = _utc(paid["authorized_at"]).timestamp()
            expiry = min(_utc(paid["expires_at"]).timestamp(), _utc(paid["deadline"]).timestamp(),
                         authorized + cap / rate * 3600)
            idle = _number(paid["idle_seconds"], "disclosed idle", zero=True)
            if authorized > self.clock() or not math.isfinite(expiry):
                raise ValueError()
            return invocation, expiry, idle
        except Exception:  # noqa: BLE001 - any malformed paid lifetime must fail closed.
            logging.getLogger(__name__).debug("Any malformed paid lifetime must fail closed", exc_info=True)
            raise RunPodWorkerOwnerError("warm session has no verified paid lifetime") from None

    def _warm(self, record: Mapping[str, Any], reference: Any | None = None) -> dict[str, Any]:
        warm = record.get("warm_session")
        if (not isinstance(warm, dict) or warm.get("schema") != "astrid.runpod.warm-session.v1"
                or warm.get("identity") != self.identity
                or type(warm.get("generation")) is not int or warm["generation"] < 1
                or warm.get("state") not in {"active", "idle", "releasing"}
                or not isinstance(warm.get("task_id"), str) or not warm["task_id"]
                or not isinstance(warm.get("run_id"), str) or not warm["run_id"]
                or not isinstance(warm.get("invocation_id"), str) or not warm["invocation_id"]
                or not isinstance(warm.get("deployment_digest"), str) or not warm["deployment_digest"]
                or type(warm.get("idle_seconds")) not in (int, float)
                or not math.isfinite(warm["idle_seconds"]) or warm["idle_seconds"] < 0
                or type(warm.get("paid_expires_at")) not in (int, float)
                or not math.isfinite(warm["paid_expires_at"])
                or (warm["state"] == "idle" and (type(warm.get("idle_expires_at")) not in (int, float)
                    or not math.isfinite(warm["idle_expires_at"])
                    or warm["idle_expires_at"] > warm["paid_expires_at"]))
                or (reference is not None and any(warm.get(key) != value for key, value in {
                    "task_id": reference.task_id, "run_id": reference.run_id,
                    "deployment_digest": reference.digest(),
                }.items()))):
            raise RunPodWorkerOwnerError("retained warm-session custody is invalid or foreign")
        return dict(warm)

    def begin(self, reference: Any, *, requested_idle_seconds: float | None = None) -> None:
        """Lease only after R02 has recorded fresh paid consent for this run."""
        selected_idle = self.idle if requested_idle_seconds is None else runpod_idle_seconds(requested=requested_idle_seconds)
        with self._deadline_guard(), self.lock, target_owner(self.preparer.claim_handle_path):
            record = self._read()
            self.preparer._binding(reference)
            if record["state"] != "claimed" or record.get("reconciliation_required") is not False:
                raise RunPodWorkerOwnerError("cleanup prevents admission or renewal")
            invocation, expiry, disclosed_idle = self._bounds(record)
            previous = self._warm(record) if "warm_session" in record else None
            if previous is not None:
                if previous["state"] != "idle" or self.clock() >= previous["idle_expires_at"]:
                    raise RunPodWorkerOwnerError("active, expired or unresolved session cannot be renewed")
                if invocation == previous["invocation_id"]:
                    raise RunPodWorkerOwnerError("fresh per-run paid consent is required")
                expiry = min(expiry, previous["paid_expires_at"])
            if self.clock() >= expiry or selected_idle > disclosed_idle:
                raise RunPodWorkerOwnerError("paid lifetime or disclosed idle cannot cover retention")
            warm = {
                "schema": "astrid.runpod.warm-session.v1", "identity": self.identity,
                "generation": 1 if previous is None else previous["generation"] + 1,
                "state": "active", "task_id": reference.task_id, "run_id": reference.run_id,
                "deployment_digest": reference.digest(), "invocation_id": invocation,
                "paid_expires_at": expiry, "idle_seconds": selected_idle,
            }
            self._save(record, warm)
            self._arm(warm)

    async def retire(self, reference: Any, *, runtime_owner: Any,
                     qualification: Mapping[str, Any]) -> Mapping[str, Any]:
        """Retire the exact task/activation, retaining the compatible engine."""
        with self.lock:
            self._warm(self._read(), reference)
        result = await self.preparer.retire_task(reference, runtime_owner=runtime_owner, qualification=qualification)
        with self._deadline_guard(), self.lock, target_owner(self.preparer.claim_handle_path):
            record = self._read()
            warm = self._warm(record, reference)
            if record["state"] != "claimed" or warm["state"] == "releasing":
                raise RunPodWorkerOwnerError("release already fences this warm session")
            if warm["state"] == "active":
                warm.update(state="idle", idle_expires_at=min(self.clock() + warm["idle_seconds"],
                                                            warm["paid_expires_at"]))
                self._save(record, warm)
            self._arm(warm)
        return result

    def recover(self, reference: Any) -> None:
        """Restore saved deadlines without granting consent or extending idle."""
        with self._deadline_guard(), self.lock, target_owner(self.preparer.claim_handle_path):
            record = self._read()
            warm = self._warm(record, reference)
            if record["state"] == "cleanup_complete":
                _validate_absence_receipt(record)
                return
            warm["generation"] += 1  # invalidate callbacks from an older owner
            pending = record["state"] != "claimed" or warm["state"] == "releasing"
            try:
                _invocation, expiry, _idle = self._bounds(record)
                warm["paid_expires_at"] = min(warm["paid_expires_at"], expiry)
                if warm["state"] == "idle":
                    warm["idle_expires_at"] = min(warm["idle_expires_at"], warm["paid_expires_at"])
            except RunPodWorkerOwnerError:
                warm["state"] = "releasing"
                pending = True
            self._save(record, warm)
            pending = pending or self.clock() >= warm["paid_expires_at"] or (
                warm["state"] == "idle" and self.clock() >= warm["idle_expires_at"])
            if not pending:
                self._arm(warm)
        if pending:
            self._expire("recovery", warm["generation"])

    def _arm(self, warm: Mapping[str, Any]) -> None:
        if self.deadline_timer is not None:
            self.deadline_timer.cancel()
        if self.lease is not None:
            self.holds.release(self.lease, holding=None, idle_seconds=0)
        generation = warm["generation"]
        self._generation = generation
        self.lease = self.holds.lease(self.key, lock=self.lock,
                                     stop=lambda: self._expire("idle", self._generation))
        if warm["state"] == "idle":
            self.holds.release(self.lease, holding="RunPod " + self.identity["pod_id"],
                               on_idle="release exact journal-created pod; preserve volume",
                               idle_seconds=max(0, warm["idle_expires_at"] - self.clock()))
            self.lease = None
        # Independent of WarmHolds leases: active work cannot suppress this.
        self.deadline_timer = self.timer(max(0, warm["paid_expires_at"] - self.clock()),
                                        lambda: self._expire("paid_deadline", generation))

    def _expire(self, reason: str, generation: int) -> None:
        with self.lock:
            try:
                with target_owner(self.preparer.claim_handle_path):
                    record = self._read()
                    warm = self._warm(record)
                    if warm["generation"] != generation or record["state"] == "cleanup_complete":
                        return
                    if record["state"] == "claimed" and warm["state"] != "releasing":
                        due = (self.clock() >= warm["paid_expires_at"] or
                               (warm["state"] == "idle" and self.clock() >= warm["idle_expires_at"]))
                        if not due:
                            return
                    warm.update(state="releasing", release_reason=reason)
                    self._save(record, warm, state="cleanup_pending", reconciliation_required=True)
                if self.deadline_timer is not None:
                    self.deadline_timer.cancel()
                if self.lease is not None:
                    self.holds.release(self.lease, holding=None, idle_seconds=0)
                    self.lease = None
                request = {**self.identity, "task_id": warm["task_id"], "run_id": warm["run_id"],
                           "deployment_digest": warm["deployment_digest"], "reason": reason, "resume": True,
                           "idempotency_key": "runpod-release:" + self.identity["operation_id"]}
                # The Runtime release task owns its durable task/evidence. An
                # admitted task may still be pending; only the journal's exact
                # independent absence receipt permits released status.
                self.release_task(request)
                current = self._read()
                if current["state"] == "cleanup_complete":
                    _validate_absence_receipt(current)
            except Exception as exc:  # noqa: BLE001 - expiry failure must keep exact custody and its retry armed.
                logging.getLogger(__name__).debug("Expiry failure must keep exact custody and its retry armed", exc_info=True)
                # Keep only a type; provider/transport messages can hold secrets.
                self.last_error_type = type(exc).__name__
                if isinstance(exc, AcquisitionUnresolvedError):
                    # A task-retirement checkpoint may hold P1's lock at the
                    # deadline. Retry the exact expiry after it yields custody.
                    self.deadline_timer = self.timer(0.1, lambda: self._expire(reason, generation))


def _stop_original_installed_session(selection_value: Mapping[str, Any],
                                     receipt_value: Mapping[str, Any]) -> dict[str, Any]:
    """Run on the target: stop through the original supervisor's pinned socket.

    The installed attachment remains read-only. No PID is adopted or signalled
    here; only the live installation supervisor has process-tree stop authority.
    """
    from astrid.core.generation import engine_custody as custody
    from astrid.core.generation.engine_recipe import load_recipe, recipe_digest
    from astrid.core.generation.engine_runner import _sha, helper_manifest

    from .installed_session import LocalInstalledVibeComfySessionTransport
    from .worker_session import (
        ManagedSessionReceipt,
        ManagedSessionSelection,
        RunPodManagedVibeComfySessionOwner,
    )

    selection = ManagedSessionSelection(**dict(selection_value))
    receipt = ManagedSessionReceipt.from_dict(receipt_value)
    if (selection.session_ref != "comfyui" or any(
            getattr(selection, key) != getattr(receipt, key)
            for key in ("account_ref", "pod_id", "session_ref", "config_digest", "output_root"))):
        raise RunPodWorkerOwnerError("original supervisor stop selection is foreign")
    if (any(type(pid) is not int or pid <= 0 for pid in (receipt.daemon_pid, receipt.comfy_pid))
            or receipt.daemon_pid == receipt.comfy_pid
            or any(not isinstance(birth, str) or not birth for birth in (receipt.daemon_birth_id, receipt.comfy_birth_id))
            or not isinstance(receipt.launch_token_digest, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", receipt.launch_token_digest)):
        raise RunPodWorkerOwnerError("original supervisor process identities are invalid")
    root = str(Path(selection.runtime_root).parent)
    if selection.runtime_root != root + "/runtime":
        raise RunPodWorkerOwnerError("installed runtime root is not canonical")
    deadline = time.monotonic() + 30
    transport = LocalInstalledVibeComfySessionTransport()
    recipe = load_recipe(selection.session_ref, transport.platform)
    client = custody.LinuxEngineServiceClient(root=root, engine=selection.session_ref,
        platform=transport.platform, recipe_sha256=recipe_digest(recipe), helper_sha256=_sha(helper_manifest(recipe)))
    marker_path = client.control + "/session.json"

    def marker() -> Any:
        try:
            return json.loads(transport._read(root, marker_path, deadline))
        except FileNotFoundError:
            return None

    def birth(pid: int) -> str | None:
        try:
            return custody._vibe_birth(pid)
        except FileNotFoundError:
            return None

    def stopped() -> bool:
        # A reused PID cannot be killed by this owner. A different live process
        # is nevertheless ambiguous evidence, so require actual PID absence.
        return birth(receipt.daemon_pid) is None and birth(receipt.comfy_pid) is None and marker() is None

    if not stopped():
        RunPodManagedVibeComfySessionOwner(transport).resume(selection, receipt)
        observed = marker()
        if (not isinstance(observed, dict) or observed.get("identity") != client.identity
                or not isinstance(observed.get("owner_id"), str)
                or "sha256:" + hashlib.sha256(observed["owner_id"].encode()).hexdigest() != receipt.launch_token_digest):
            raise RunPodWorkerOwnerError("original installation supervisor identity changed")
        with custody._directory(client.control, create=False) as fd:
            channel = client._connect(fd, deadline, start=False)
            if channel is None:
                raise RunPodWorkerOwnerError("original installation supervisor is unavailable")
            with channel:
                # Verify after connecting; the channel pins the actual owner,
                # unlike sending a later stop through a newly resolved socket.
                if (marker() != observed or birth(receipt.daemon_pid) != receipt.daemon_birth_id
                        or birth(receipt.comfy_pid) != receipt.comfy_birth_id):
                    raise RunPodWorkerOwnerError("original supervisor changed before stop")
                custody._send(channel, {"identity": client.identity, "operation": "stop", "payload": {},
                                        "remaining_seconds": max(0.001, deadline - time.monotonic())}, deadline)
                response = custody._receive(channel, deadline + 8)
                if response != {"identity": client.identity, "result": {"stopped": True}}:
                    raise RunPodWorkerOwnerError("original supervisor did not confirm stop")
        while not stopped():
            if time.monotonic() >= deadline + 8:
                raise RunPodWorkerOwnerError("original supervisor processes remain uncertain")
            time.sleep(0.02)
    return {"state": "stopped", "session_ref": selection.session_ref,
            "config_digest": selection.config_digest, "gpu_qualified": False,
            "supervisor_stop": "original_installation_owner",
            "daemon_pid": receipt.daemon_pid, "daemon_birth_id": receipt.daemon_birth_id,
            "comfy_pid": receipt.comfy_pid, "comfy_birth_id": receipt.comfy_birth_id}


def _run_sync(coroutine: Any) -> Any:
    """Bridge existing async RunPod APIs to Runtime's synchronous preparer API."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coroutine)
    # Runtime's public preparer contract is synchronous. If an embedding
    # caller already owns an event loop, run the I/O coroutine on a short-lived
    # worker thread rather than nesting or patching that caller's loop.
    from contextvars import copy_context

    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="astrid-runpod-io") as pool:
        return pool.submit(copy_context().run, asyncio.run, coroutine).result()


def _absolute(value: str, *, label: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute() or str(path) != value or ".." in path.parts:
        raise RunPodWorkerOwnerError(f"{label} must be a canonical absolute path")
    return path


def _credential_destination(value: str) -> str:
    if not isinstance(value, str):
        raise RunPodWorkerOwnerError("deployment credential reference is invalid")
    path_value = value[5:] if value.startswith("file:") else value
    path = _absolute(path_value, label="deployment credential reference")
    if path.name != "executor.token" or path.parent == Path("/"):
        raise RunPodWorkerOwnerError(
            "RunPod credential reference must name executor.token in a fresh operation directory"
        )
    return str(path)


def _read_credential(path_value: str) -> bytes:
    path = Path(path_value).expanduser()
    if not path.is_absolute() or path.is_symlink():
        raise RunPodWorkerOwnerError("Runtime credential source path is unsafe")
    try:
        fd = filesystem.open(path, filesystem.O_RDONLY | filesystem.O_NOFOLLOW)
    except OSError as exc:
        raise RunPodWorkerOwnerError("Runtime credential source is unavailable") from exc
    try:
        before = os.fstat(fd)
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1
                or not owned_by_current_user(fd, before, mode=0o600)):
            raise RunPodWorkerOwnerError("Runtime credential source must be an owned regular 0600 file")
        with os.fdopen(os.dup(fd), "rb") as stream:
            value = stream.read(1024 * 1024 + 1)
        after = os.fstat(fd)
        current = os.stat(path, follow_symlinks=False)
        if (len(value) > 1024 * 1024 or not value or
                (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) !=
                (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) or
                (current.st_dev, current.st_ino) != (before.st_dev, before.st_ino)):
            raise RunPodWorkerOwnerError("Runtime credential source changed during private read")
        return value.strip()
    finally:
        os.close(fd)


def _claim_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise RunPodWorkerOwnerError("exact P1 claim handle is unavailable")
    return path


@dataclass
class PreparedRunPodHost:
    reference: Any
    owner: WorkerProcessOwner
    process: WorkerProcessHandle
    operation_id: str
    channel_id: str
    socket_path: str
    staging: Mapping[str, Any]
    ready_file: str
    session_selection: Any | None = None
    session_receipt: Any | None = None
    persisted: dict[str, Any] = field(default_factory=dict)
    activation_id: str | None = None
    evidence_digest: str | None = None
    credential_source_file: str | None = None
    credential_ack: Mapping[str, Any] | None = None

    @property
    def incarnation(self) -> str:
        return self.process.incarnation


class RunPodRemoteWorkerPreparer:
    """Runtime ``RemotePreparer`` for one already-claimed exact RunPod pod.

    P1 owns allocation/attachment, P2 owns selected staging evidence, and the
    injected ProcessOwner owns the host incarnation. This class sequences
    those existing owners and checkpoints the exact handle in the P1 record.
    """

    def __init__(
        self,
        pod: Any,
        *,
        provider_account_ref: str,
        runtime_session_id: str,
        claim_handle_path: str | Path,
        journal_dir: str | Path,
        staging_inputs: Mapping[str, Any],
        process_transport: WorkerProcessTransport | None = None,
        preparation_transport: WorkerPreparationTransport | None = None,
        session_owner: Any | None = None,
        session_port: int = 8188,
        process_timeout_seconds: int = 30,
        activation_timeout_seconds: int = 120,
        ready_timeout_seconds: int = 300,
    ) -> None:
        if not 0 < activation_timeout_seconds <= 900 or not 0 < ready_timeout_seconds <= 3600:
            raise ValueError("RunPod host startup timeouts must be bounded")
        self.pod = pod
        self.provider_account_ref = provider_account_ref
        self.runtime_session_id = runtime_session_id
        self.claim_handle_path = _claim_path(claim_handle_path)
        self.journal_dir = Path(journal_dir).expanduser()
        self.staging_inputs = dict(staging_inputs)
        self.preparation_transport = preparation_transport or RunPodPreparationTransport(pod)
        if type(session_port) is not int or not 1 <= session_port <= 65535:
            raise ValueError("managed VibeComfy session port must be in range")
        self.session_owner = session_owner
        self.session_port = session_port
        self.process_transport = process_transport
        self.process_timeout_seconds = process_timeout_seconds
        self.activation_timeout_seconds = activation_timeout_seconds
        self.ready_timeout_seconds = ready_timeout_seconds
        self._handle: PreparedRunPodHost | None = None
        # Construction also serves terminal retirement/release recovery. Only
        # the active-claim owner context below can authorize preparation.
        original = self._read_claim(allowed_states=(
            "claimed", "release_pending", "cleanup_pending", "cleanup_complete",
        ))
        self._endpoint_claim_identity = {key: original.get(key) for key in (
            "operation_id", "provider_account_ref", "pod_id", "network_volume_id", "network_volume_name",
            "network_volume_size_gb", "network_volume_datacenter_id", "volume_mount_path", "acquisition_mode",
            "transport", "https_token_file",
        )}

    def _binding(self, reference: Any) -> WorkerBinding:
        target = reference.effective_target
        if (not isinstance(target, Mapping) or target.get("kind") != "runpod"
                or target.get("provider_account_ref") != self.provider_account_ref
                or str(target.get("pod_id")) != str(getattr(self.pod, "id", ""))):
            raise RunPodWorkerOwnerError("Runtime placement differs from the exact acquired RunPod pod")
        return WorkerBinding(
            account_ref=self.provider_account_ref,
            pod_id=str(target["pod_id"]),
            target=dict(target),
            runtime_instance_id=reference.runtime_instance_id,
            runtime_epoch=reference.runtime_epoch,
            runtime_session_id=self.runtime_session_id,
            executor_id=reference.executor_id,
        )

    def _owner(self, reference: Any) -> WorkerProcessOwner:
        binding = self._binding(reference)
        transport = self.process_transport
        if transport is None:
            source_root = reference.source_checkout or reference.executable.path.parent
            transport = RunPodWorkerProcessTransport(
                self.pod,
                account_ref=self.provider_account_ref,
                source_root=str(source_root),
                python_executable=str(reference.executable.path),
                timeout_seconds=self.process_timeout_seconds,
            )
        return WorkerProcessOwner(transport, binding)

    def _stage(self, reference: Any) -> dict[str, Any]:
        inputs = dict(self.staging_inputs)
        fixed = {
            "claim_handle_path": self.claim_handle_path,
            "journal_dir": self.journal_dir,
            "provider_account_ref": self.provider_account_ref,
            "transport": self.preparation_transport,
        }
        if set(inputs) & set(fixed):
            raise RunPodWorkerOwnerError("staging inputs cannot replace P1 custody or transport")
        readiness = inputs.get("readiness_profile")
        if not isinstance(readiness, Mapping) or not isinstance(readiness.get("launch"), Mapping):
            raise RunPodWorkerOwnerError("selected P2 readiness profile is required")
        launch = readiness["launch"]
        if (launch.get("model_root", {}).get("path") != str(reference.model_root)
                or launch.get("output_root") != str(reference.output_root)
                or inputs.get("python_executable") != str(reference.executable.path)
                or inputs.get("capability_id") != reference.capability_identity.capability_id):
            raise RunPodWorkerOwnerError("P2 staging profile differs from the Runtime deployment reference")
        result = _run_sync(prepare_worker(**fixed, **inputs))
        if (result.get("status") != "cpu_ready" or result.get("gpu_qualified") is not False
                or result.get("worker_qualified") is not False):
            raise RunPodWorkerOwnerError("P2 did not return exact CPU-only preparation evidence")
        paths = result.get("cpu_readiness", {}).get("effective_paths", {})
        source_root = paths.get("astrid_root") if isinstance(paths, Mapping) else None
        if reference.source_checkout is None or str(reference.source_checkout) != source_root:
            raise RunPodWorkerOwnerError("Runtime source checkout is not the exact P2 staged Astrid tree")
        tree_facts = result.get("cpu_readiness", {}).get("tree_facts")
        astrid_fact = tree_facts.get("astrid_root") if isinstance(tree_facts, Mapping) else None
        if (not isinstance(astrid_fact, Mapping)
                or astrid_fact.get("tree_digest") != "sha256:" + str(reference.source_checkout_digest)):
            raise RunPodWorkerOwnerError("Runtime source checkout digest differs from exact P2 tree evidence")
        if not reference.pack_roots or any(
            not Path(root).is_relative_to(Path(source_root)) for root in reference.pack_roots
        ):
            raise RunPodWorkerOwnerError("Runtime pack roots must be inside the exact staged Astrid tree")
        expected_ready = reference.ready_file or reference.support_root / "generic-host.ready.json"
        if (not expected_ready.is_relative_to(reference.support_root)
                or expected_ready == reference.support_root):
            raise RunPodWorkerOwnerError("GenericPackHost ready file must stay inside the selected support root")
        return result

    def finalize_endpoint_readiness(
        self, reference: Any, *, engine: str, platform: str, endpoint_id: str,
        agent_port: int, token_ref: Any, read_file: Any, deadline: float,
    ) -> Any:
        """Prepare/attach once, ensure once, then freeze the existing final file.

        The trusted startup must already have supplied ordinary ready facts in
        its private engine-readiness.json. CPU staging never manufactures those
        facts or ingests the final token-reference/session extension.
        """
        from astrid.core.generation.engine_contracts import AttestationError, EndpointOwnershipError
        from astrid.core.generation.engine_endpoint import (
            _load,
            endpoint_to_dict,
            ensure_prepared_session_endpoint,
            parse_endpoint_profile_evidence,
            read_private_endpoint_file,
        )
        from astrid.core.generation.engine_recipe import load_recipe
        from astrid.core.generation.engine_runner import (
            _parse_receipt,
            plan_from_receipt,
            plan_install,
            require_current_receipt,
        )

        from .worker_preparation import create_target_record_exclusive

        recipe = load_recipe(engine, platform)  # support admission precedes effects
        if engine != "comfyui" or endpoint_id != engine or reference.session_ref != engine:
            raise AttestationError("workflow endpoint readiness binding is invalid")
        retained = getattr(self, "_endpoint_preparation", None)
        if retained is not None:
            if reference.digest() not in {retained["input_digest"], retained["reference"].digest()}:
                raise EndpointOwnershipError("original prepared endpoint owner changed")
            with self._claim_owner() as (claim, _fd):
                self._validate_endpoint_preparation(claim, retained)
            if (engine, platform, endpoint_id, agent_port, token_ref) != retained["arguments"]:
                raise EndpointOwnershipError("original prepared endpoint owner changed")
            return retained["reference"]
        if getattr(self, "_endpoint_finalization_started", False):
            raise EndpointOwnershipError("original endpoint finalization is unresolved; retain custody")
        if self.session_owner is None:
            raise RunPodWorkerOwnerError("installed session attachment is required before endpoint finalization")
        self._endpoint_finalization_started = True
        with self._claim_owner() as (claim, lock_fd):
            current = claim.get("managed_worker")
            if (any(claim.get(key) != value for key, value in self._endpoint_claim_identity.items())
                    or (current is not None and current.get("state") not in {"stopped", "released"})):
                raise EndpointOwnershipError("original prepared endpoint owner changed")
            from runpod_lifecycle.https import PORT

            from astrid.core.generation.engine_contracts import SecretRef
            storage = reference.effective_target.get("storage", {})
            if (claim.get("transport") != "https" or agent_port != PORT
                    or token_ref != SecretRef("file", claim.get("https_token_file"))
                    or storage.get("network_volume_id") != claim.get("network_volume_id")):
                raise AttestationError("workflow endpoint readiness binding is invalid")
            self._binding(reference)
            staging = self._stage(reference)
            self.session_owner.bind_preparation(
                claim_handle_path=self.claim_handle_path, reference=reference, staging=staging,
            )
            selection = self.session_owner.select(reference, staging["cpu_readiness"], port=self.session_port)
            receipt = self.session_owner.start(selection)  # 47: observe installed engine; never legacy start
            self._write_managed_session(claim, selection, receipt, owner_lock_fd=lock_fd)
            self.preparation_transport.select_endpoint_files(
                profile_path=str(reference.readiness_profile_path), runtime_root=selection.runtime_root,
                profile_hash=reference.readiness_profile_hash,
            )
        raw = read_file(str(reference.readiness_profile_path), deadline=deadline)
        if "sha256:" + hashlib.sha256(raw).hexdigest() != reference.readiness_profile_hash:
            raise AttestationError("workflow endpoint readiness binding is invalid")
        profile = _load(raw)
        if (not isinstance(profile, dict) or profile.get("schema_version") != "hc03-worker-readiness.v1"
                or profile.get("status") != "ready" or "workflow_endpoint" in profile):
            raise AttestationError("trusted startup ready profile is unavailable or already frozen")
        root = str(Path(selection.runtime_root).parent)
        installed_path = root + "/.astrid-engine/install.json"
        installed_bytes = read_file(installed_path, deadline=deadline)
        installed = _parse_receipt(_load(installed_bytes), plan_install(recipe, root=root, placement="local"))
        plan = plan_from_receipt(recipe, installed, root=root, placement="local")
        require_current_receipt(installed, plan, recipe)
        if installed.status != "installed" or installed.health is None or installed.health.status != "healthy":
            raise AttestationError("canonical installed endpoint receipt is unavailable")
        registry = selection.runtime_root + "/out/sessions/" + selection.session_ref
        files = {name: read_file(registry + "/" + name, deadline=deadline) for name in (
            "config.json", "launch.json", "pid", "comfy_pid", "comfy_process_start_identity", "url",
            "source_revision", "source_content_digest", "daemon.log",
        )}
        config, marker = _load(files["config.json"]), _load(files["launch.json"])
        session = {
            "session_dir": registry, "server_url": receipt.url,
            "pid": receipt.daemon_pid, "process_birth_id": receipt.daemon_birth_id,
            "comfy_pid": receipt.comfy_pid, "comfy_process_birth_id": receipt.comfy_birth_id,
            "launch_token": marker.get("launch_token"), "config_digest": receipt.config_digest,
            "source_revision": files["source_revision"].decode().strip(),
            "source_content_digest": files["source_content_digest"].decode().strip(),
        }
        source = next(source for source in recipe.sources if source.name == "vibecomfy")
        if (config != selection.config or config.get("output_directory") != str(reference.output_root)
                or "sha256:" + hashlib.sha256(files["config.json"]).hexdigest() != receipt.config_digest
                or files["pid"].decode().strip() != str(receipt.daemon_pid)
                or files["comfy_pid"].decode().strip() != str(receipt.comfy_pid)
                or files["url"].decode().strip() != receipt.url
                or files["comfy_process_start_identity"].decode().strip() != receipt.comfy_birth_id
                or not isinstance(session["launch_token"], str) or not session["launch_token"]
                or "sha256:" + hashlib.sha256(session["launch_token"].encode()).hexdigest() != receipt.launch_token_digest
                or marker.get("pid") != receipt.daemon_pid or marker.get("comfy_pid") != receipt.comfy_pid
                or marker.get("process_start_identity") != receipt.daemon_birth_id
                or marker.get("comfy_process_start_identity") != receipt.comfy_birth_id
                or marker.get("url") != receipt.url or session["source_revision"] != source.pin.revision
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", session["source_content_digest"])):
            raise AttestationError("installed endpoint session evidence changed")
        # Independently re-read the collection, rather than trusting a session receipt's digest alone.
        if any(read_file(registry + "/" + name, deadline=deadline) != value for name, value in files.items()):
            raise AttestationError("installed endpoint session evidence changed")
        # The engine identity is the attested install receipt, not a checkout session record.
        if not installed_path.endswith("/.astrid-engine/install.json"):
            raise AttestationError("installed endpoint receipt path is not canonical")
        identity = {"engine": engine, "receipt_sha256": hashlib.sha256(installed_bytes).hexdigest(),
                    "root": installed_path[: -len("/.astrid-engine/install.json")]}
        if profile.get("engine_identity", identity) != identity:
            raise AttestationError("startup and installed endpoint engine identity disagree")
        profile["engine_identity"] = identity
        if "endpoint_evidence" in profile:
            # Retain an existing approved snapshot/evidence binding verbatim.
            # The shared ensure below validates its actual bytes and live P1.
            evidence = parse_endpoint_profile_evidence(profile["endpoint_evidence"])
            attestation = evidence.claim_attestation
            if (evidence.engine != engine or evidence.platform != platform
                    or attestation.install_receipt_path != installed_path
                    or attestation.install_receipt_sha256 != hashlib.sha256(installed_bytes).hexdigest()
                    or attestation.health != installed.health):
                raise AttestationError("startup and original endpoint evidence disagree")
            snapshot_bytes = read_private_endpoint_file(attestation.claim_handle_path, deadline=deadline)
        else:
            with self._claim_owner() as (current, _fd):
                if any(current.get(key) != value for key, value in self._endpoint_claim_identity.items()):
                    raise EndpointOwnershipError("original prepared endpoint owner changed")
                # Approved immutable evidence, never a competing claim journal.
                snapshot_path = self.journal_dir / ("endpoint-claim-" + secrets.token_hex(16) + ".json")
                create_target_record_exclusive(snapshot_path, dict(current))
                snapshot_bytes = read_private_endpoint_file(str(snapshot_path), deadline=deadline)
            profile["endpoint_evidence"] = {
                "schema": "astrid.runpod.endpoint-evidence.v1", "engine": engine, "platform": platform,
                "claim_operation_id": claim["operation_id"],
                "claim_attestation": {
                    "kind": "runpod-engine.v1", "provider_account_ref": claim["provider_account_ref"],
                    "pod_id": claim["pod_id"], "claim_handle_path": str(snapshot_path),
                    "claim_handle_sha256": hashlib.sha256(snapshot_bytes).hexdigest(),
                    "install_receipt_path": installed_path,
                    "install_receipt_sha256": hashlib.sha256(installed_bytes).hexdigest(),
                    "health": asdict(installed.health), "object_info_sha256": installed.health.object_info_sha256,
                },
            }
        endpoint = ensure_prepared_session_endpoint(
            self, reference=reference, staging=staging, session_selection=selection,
            session_receipt=receipt, profile=profile, endpoint_id=endpoint_id, agent_port=agent_port,
            token_ref=token_ref, read_file=read_file, deadline=deadline,
        )
        profile["workflow_endpoint"] = {
            "endpoint_id": endpoint_id,
            "token_ref": {"kind": "file", "path": str(reference.readiness_profile_path.parent / "engine-bearer.token")},
        }
        _run_sync(self.preparation_transport.write_endpoint_profile(
            str(reference.readiness_profile_path), profile, deadline=deadline,
        ))
        final_bytes = read_file(str(reference.readiness_profile_path), deadline=deadline)
        expected = json.dumps(profile, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
        if final_bytes != expected:
            raise AttestationError("workflow endpoint final profile readback differs")
        final = replace(reference, readiness_profile_hash="sha256:" + hashlib.sha256(final_bytes).hexdigest())
        retained = {
            "input_digest": reference.digest(), "reference": final, "staging": staging,
            "selection": selection, "receipt": receipt, "endpoint": endpoint_to_dict(endpoint),
            "snapshot": _load(snapshot_bytes), "arguments": (engine, platform, endpoint_id, agent_port, token_ref),
        }
        with self._claim_owner() as (current, _fd):
            self._validate_endpoint_preparation(current, retained)
        self._endpoint_preparation = retained
        return final

    def _validate_endpoint_preparation(self, claim: Mapping[str, Any], retained: Mapping[str, Any]) -> None:
        from astrid.core.generation.engine_contracts import EndpointOwnershipError

        snapshot = retained["snapshot"]
        fields = ("operation_id", "provider_account_ref", "pod_id", "network_volume_id", "network_volume_name",
                  "network_volume_size_gb", "network_volume_datacenter_id", "volume_mount_path", "acquisition_mode",
                  "transport", "https_token_file")
        if (any(claim.get(key) != snapshot.get(key) for key in fields)
                or any(claim.get(key) != value for key, value in self._endpoint_claim_identity.items())):
            raise EndpointOwnershipError("original prepared endpoint owner changed")
        self.session_owner.resume(retained["selection"], retained["receipt"])

    def observe_provider_identity(self, handle: PreparedRunPodHost) -> dict[str, str]:
        """Re-query this account's full pod and volume inventory by exact IDs."""
        self._assert_handle(handle)
        with self._claim_owner():
            return self._observe_provider_identity_locked(handle)

    def _observe_provider_identity_locked(self, handle: PreparedRunPodHost) -> dict[str, str]:
        from .worker_preparation import RunPodTargetContract, observe_exact_target

        claim = self._read_claim()
        required = (
            "pod_id", "gpu_type", "worker_image", "network_volume_id",
            "network_volume_size_gb", "provider_account_ref",
        )
        if any(claim.get(key) is None for key in required):
            raise RunPodWorkerOwnerError("P1 custody lacks the exact provider observation contract")
        if claim["provider_account_ref"] != self.provider_account_ref:
            raise RunPodWorkerOwnerError("P1 provider account differs from the prepared worker")
        config = getattr(self.pod, "config", None)
        api_key = getattr(config, "api_key", None)
        if not isinstance(api_key, str) or not api_key:
            raise RunPodWorkerOwnerError("authenticated RunPod account context is unavailable")
        contract = RunPodTargetContract(
            pod_id=str(claim["pod_id"]),
            expected_pod_name=claim.get("name") or claim.get("request_name"),
            gpu_type=str(claim["gpu_type"]),
            worker_image=str(claim["worker_image"]),
            network_volume_id=str(claim["network_volume_id"]),
            network_volume_name=claim.get("network_volume_name"),
            network_volume_size_gb=int(claim["network_volume_size_gb"]),
            datacenter_id=claim.get("network_volume_datacenter_id"),
        )
        observed = _run_sync(observe_exact_target(api_key, contract))
        if observed.pod_id != str(self.pod.id):
            raise RunPodWorkerOwnerError("authenticated provider observation selected another pod")
        return {"account_ref": self.provider_account_ref, "pod_id": observed.pod_id}

    def observe_staging(self, handle: PreparedRunPodHost) -> dict[str, Any]:
        """Re-run P2's exact remote tree, release, model and workflow checks."""
        self._assert_handle(handle)
        with self._claim_owner():
            current = self._stage(handle.reference)
        if current.get("plan_digest") != handle.staging.get("plan_digest"):
            raise RunPodWorkerOwnerError("P2 selected source or release changed after preparation")
        return current

    def _read_claim(self, *, allowed_states: tuple[str, ...] = ("claimed",)) -> dict[str, Any]:
        try:
            value = json.loads(self.claim_handle_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise RunPodWorkerOwnerError("P1 claim record cannot be read safely") from exc
        if not isinstance(value, dict) or value.get("state") not in allowed_states:
            raise RunPodWorkerOwnerError("P1 claim record no longer names the exact claimed pod")
        return value

    @contextmanager
    def _claim_owner(self) -> Iterator[tuple[dict[str, Any], int]]:
        lock_path = self.claim_handle_path.with_name(f".{self.claim_handle_path.name}.owner.lock")
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            try:
                platform.lock_file(fd, blocking=False)
            except BlockingIOError as exc:
                raise RunPodWorkerOwnerError("another coordinator owns this P1 custody record") from exc
            current = self._read_claim()
            yield current, fd
        finally:
            try:
                platform.unlock_file(fd)
            finally:
                os.close(fd)

    def _write_worker_state(
        self, value: Mapping[str, Any], *, owner_lock_fd: int | None = None,
        replace_previous: bool = False,
    ) -> None:
        def replace(current: Mapping[str, Any]) -> None:
            operation_id = current.get("operation_id")
            if value.get("claim_operation_id") != operation_id:
                raise RunPodWorkerOwnerError("prepared worker changed the P1 claim operation")
            prior = current.get("managed_worker")
            if replace_previous:
                if (isinstance(prior, Mapping)
                        and prior.get("state") not in {"stopped", "released"}):
                    raise RunPodWorkerOwnerError("a different P1 worker generation is still live or unresolved")
            else:
                if (not isinstance(prior, Mapping)
                        or prior.get("process_handle") != value.get("process_handle")
                        or prior.get("activation_operation_id") != value.get("activation_operation_id")
                        or prior.get("deployment_digest") != value.get("deployment_digest")):
                    raise RunPodWorkerOwnerError("P1 worker generation changed before its checkpoint")
            updated = {**current, "managed_worker": dict(value)}
            replace_target_record(
                self.claim_handle_path, updated, operation_id=str(operation_id)
            )

        if owner_lock_fd is not None:
            replace(self._read_claim())
            return

        with self._claim_owner() as (current, _fd):
            replace(current)

    def _write_managed_session(
        self, claim: Mapping[str, Any], selection: Any, receipt: Any,
        *, owner_lock_fd: int,
    ) -> dict[str, Any]:
        if self.session_owner is None:
            raise RunPodWorkerOwnerError("managed VibeComfy session owner is unavailable")
        record = {
            "schema": "astrid.runpod.managed-session.v1",
            "claim_operation_id": claim.get("operation_id"),
            "account_ref": selection.account_ref,
            "pod_id": selection.pod_id,
            "session_ref": selection.session_ref,
            "config_digest": selection.config_digest,
            "output_root": selection.output_root,
            "selection": asdict(selection),
            "receipt": receipt.as_dict(),
            "gpu_qualified": False,
        }
        current = self._read_claim()
        if (selection.session_ref == "comfyui" and current.get("managed_session") is not None
                and current["managed_session"] != record):
            raise RunPodWorkerOwnerError("installer attachment conflicts with original session custody")
        updated = {**current, "managed_session": record}
        replace_target_record(
            self.claim_handle_path, updated, operation_id=str(claim.get("operation_id"))
        )
        return record

    def record_local_generation(self, generation: Mapping[str, Any]) -> None:
        """Persist the exact caller worker identity before Runtime relinquishes it."""
        required = ("executor_incarnation", "evidence_digest", "profile_id", "workspace_uuid")
        if (not isinstance(generation, Mapping)
                or any(not isinstance(generation.get(key), str) or not generation[key]
                       for key in required)):
            raise RunPodWorkerOwnerError("Runtime local-worker generation is incomplete")
        saved = {key: generation[key] for key in required}
        with self._claim_owner() as (claim, lock_fd):
            managed = claim.get("managed_worker")
            if (not isinstance(managed, Mapping)
                    or managed.get("schema") != "astrid.runpod.managed-worker.v1"
                    or managed.get("claim_operation_id") != claim.get("operation_id")
                    or managed.get("state") not in {"parked", "parked_process"}):
                raise RunPodWorkerOwnerError("local worker can only be relinquished for this parked generation")
            prior = managed.get("local_worker_generation")
            if prior is not None and prior != saved:
                raise RunPodWorkerOwnerError("P1 custody already records a different local worker generation")
            state = {**dict(managed), "local_worker_generation": saved}
            self._write_worker_state(state, owner_lock_fd=lock_fd)

    def persist_credential_reservation(
        self, handle: object, reservation: Mapping[str, Any],
    ) -> None:
        """Journal the exact empty remote secret before any token bytes are uploaded."""
        handle = self._assert_handle(handle)
        required = {"path", "device", "inode", "mode", "size", "sha256"}
        expected_path = _credential_destination(handle.reference.credential_ref)
        empty_digest = "sha256:" + hashlib.sha256(b"").hexdigest()
        if (not isinstance(reservation, Mapping) or set(reservation) != required
                or reservation.get("path") != expected_path
                or type(reservation.get("device")) is not int
                or type(reservation.get("inode")) is not int
                or reservation.get("mode") != 0o600
                or reservation.get("size") != 0
                or reservation.get("sha256") != empty_digest):
            raise RunPodWorkerOwnerError("remote credential reservation is not the exact empty private file")
        claim = self._read_claim()
        persisted = dict(claim.get("managed_worker") or {})
        qualification = persisted.get("activation_qualification")
        if (persisted.get("deployment_digest") != handle.reference.digest()
                or persisted.get("process_handle") != handle.process.as_dict()
                or persisted.get("state") != "credential"
                or not isinstance(qualification, Mapping)
                or qualification.get("activation_id") != handle.activation_id):
            raise RunPodWorkerOwnerError("credential reservation belongs to another activation checkpoint")
        prior = persisted.get("credential_reservation")
        if prior is not None and dict(prior) != dict(reservation):
            raise RunPodWorkerOwnerError("P1 custody already records another remote credential file")
        persisted["credential_reservation"] = dict(reservation)
        self._write_worker_state(persisted)
        handle.persisted = persisted

    def prepare(self, preparation_launch: Any) -> PreparedRunPodHost:
        with self._claim_owner() as (claim, lock_fd):
            return self._prepare_locked(preparation_launch, claim, lock_fd)

    def _prepare_locked(
        self, preparation_launch: Any, claim: Mapping[str, Any], owner_lock_fd: int
    ) -> PreparedRunPodHost:
        reference = preparation_launch.reference
        self._require_retained_admission(claim, reference)
        launch = preparation_launch.launch
        if (launch.deployment_digest != reference.digest()
                or _credential_destination(reference.credential_ref) != str(
                    Path(reference.credential_ref.removeprefix("file:")).expanduser()
                )):
            raise RunPodWorkerOwnerError("Runtime launch or credential destination is not canonical")
        if (claim.get("pod_id") != str(self.pod.id)
                or claim.get("provider_account_ref") != self.provider_account_ref):
            raise RunPodWorkerOwnerError("P1 custody does not match the selected RunPod pod")
        previous = claim.get("managed_worker")
        if isinstance(previous, Mapping) and previous.get("state") not in {"stopped", "released"}:
            raise RunPodWorkerOwnerError("P1 custody already contains a live or unresolved managed worker")

        if getattr(reference, "session_ref", None) == "comfyui" and self.session_owner is None:
            raise RunPodWorkerOwnerError("installer-owned session attachment is required")

        retained = getattr(self, "_endpoint_preparation", None)
        if retained is not None:
            if reference.digest() != retained["reference"].digest():
                raise RunPodWorkerOwnerError("endpoint final readiness reference changed before park")
            self._validate_endpoint_preparation(claim, retained)
            staging, session_selection, session_receipt = retained["staging"], retained["selection"], retained["receipt"]
        else:
            # Legacy RemotePreparer callers retain their existing session path.
            # The production workflow composition always finalizes before park.
            staging = self._stage(reference)
            session_selection = None
            session_receipt = None
            if self.session_owner is not None:
                self.session_owner.bind_preparation(
                    claim_handle_path=self.claim_handle_path, reference=reference, staging=staging,
                )
                session_selection = self.session_owner.select(
                    reference, staging["cpu_readiness"], port=self.session_port,
                )
                session_receipt = self.session_owner.start(session_selection)
                self._write_managed_session(
                    claim, session_selection, session_receipt, owner_lock_fd=owner_lock_fd,
                )
        operation_id, channel_id = secrets.token_hex(12), secrets.token_hex(12)
        socket_path = f"/tmp/.a{secrets.token_hex(8)}/s"
        if len(os.fsencode(socket_path)) >= 108:
            raise RunPodWorkerOwnerError("private activation socket path exceeds the Linux path limit")
        ready_file = str(reference.ready_file or (reference.support_root / "generic-host.ready.json"))
        argv = [
            *launch.argv,
            "--source-closure-digest", reference.source_closure_digest.removeprefix("sha256:"),
            "--activation-socket", socket_path,
            "--activation-operation-id", operation_id,
            "--activation-channel-id", channel_id,
            "--activation-timeout-seconds", str(self.activation_timeout_seconds),
        ]
        remote_vibe_root = staging["cpu_readiness"]["effective_paths"]["vibecomfy_root"]
        remote_import_roots = (str(reference.source_checkout), str(remote_vibe_root))
        env_items = dict(launch.env_items)
        selected_pythonpath = os.pathsep.join(remote_import_roots)
        if "PYTHONPATH" in env_items and env_items["PYTHONPATH"] != selected_pythonpath:
            raise RunPodWorkerOwnerError("projected PYTHONPATH differs from the exact staged source roots")
        env_items["PYTHONPATH"] = selected_pythonpath
        projected = replace(
            launch,
            argv=tuple(argv),
            cwd=reference.source_checkout,
            env_items=tuple(sorted(env_items.items())),
        )
        from runtime_protocol.remote_worker_activation import RemotePreparationLaunch

        owner = self._owner(reference)
        process = _run_sync(owner.launch_projected(RemotePreparationLaunch(reference, projected)))
        handle = PreparedRunPodHost(
            reference, owner, process, operation_id, channel_id, socket_path,
            staging, ready_file,
            session_selection=session_selection,
            session_receipt=session_receipt,
        )
        self._handle = handle
        p1_operation = str(claim["operation_id"])
        self._write_worker_state({
            "schema": "astrid.runpod.managed-worker.v1",
            "state": "parked_process",
            "claim_operation_id": p1_operation,
            "pod_id": str(self.pod.id),
            "provider_account_ref": self.provider_account_ref,
            "deployment_digest": reference.digest(),
            "process_handle": process.as_dict(),
            "activation_operation_id": operation_id,
            "activation_channel_id": channel_id,
            "activation_socket_path": socket_path,
            "ready_file": ready_file,
            "staging_plan_digest": staging["plan_digest"],
            **({"engine_endpoint": retained["endpoint"],
                "task_id": reference.task_id, "run_id": reference.run_id,
                "readiness_profile_path": str(reference.readiness_profile_path),
                "readiness_profile_hash": reference.readiness_profile_hash} if retained is not None else {}),
            "gpu_qualified": False,
        }, owner_lock_fd=owner_lock_fd, replace_previous=True)
        return handle

    def _assert_handle(self, handle: object) -> PreparedRunPodHost:
        if not isinstance(handle, PreparedRunPodHost) or handle is not self._handle:
            raise RunPodWorkerOwnerError("RunPod preparation handle is foreign to this owner")
        return handle

    def _require_retained_admission(self, claim: Mapping[str, Any], reference: Any) -> None:
        """A saved idle/expired/releasing hold cannot be bypassed by parking."""
        warm = claim.get("warm_session")
        if warm is None:
            return
        if (not isinstance(warm, Mapping) or warm.get("schema") != "astrid.runpod.warm-session.v1"
                or warm.get("state") != "active"
                or warm.get("identity") != {key: claim.get(key) for key in RunPodWarmSessionOwner._identity_fields}
                or warm.get("task_id") != reference.task_id or warm.get("run_id") != reference.run_id
                or warm.get("deployment_digest") != reference.digest()
                or type(warm.get("paid_expires_at")) not in (int, float)
                or not math.isfinite(warm["paid_expires_at"]) or time.time() >= warm["paid_expires_at"]):
            raise RunPodWorkerOwnerError("retained RunPod session requires active unexpired exact-task custody")

    def persist_parked(self, handle: object, parked: Any) -> None:
        handle = self._assert_handle(handle)
        claim = self._read_claim()
        state = dict(claim.get("managed_worker") or {})
        state.update({
            "state": "parked",
            "observation": dict(parked.observation),
            "evidence_digest": parked.evidence_digest,
            "executor_incarnation": parked.executor_incarnation,
        })
        self._write_worker_state(state)
        handle.persisted = state

    def persist_activation(
        self,
        handle: object,
        qualification: Mapping[str, Any],
        *,
        state: str,
        credential_file: str | None = None,
    ) -> None:
        handle = self._assert_handle(handle)
        claim = self._read_claim()
        self._require_retained_admission(claim, handle.reference)
        persisted = dict(claim.get("managed_worker") or {})
        if persisted.get("deployment_digest") != handle.reference.digest():
            raise RunPodWorkerOwnerError("persisted RunPod deployment identity changed")
        prior = persisted.get("activation_qualification")
        if prior is not None and prior != dict(qualification):
            raise RunPodWorkerOwnerError("RunPod custody already names a different activation generation")
        persisted.update({
            "state": state,
            "activation_qualification": dict(qualification),
        })
        if credential_file is not None:
            persisted["credential_source_file"] = credential_file
            handle.credential_source_file = credential_file
        if handle.credential_ack is not None:
            persisted["credential_ack"] = dict(handle.credential_ack)
        handle.activation_id = str(qualification["activation_id"])
        handle.evidence_digest = str(qualification["evidence_digest"])
        handle.persisted = persisted
        self._write_worker_state(persisted)

    def checkpoint(self, parked: Any, stage: str, details: Mapping[str, Any]) -> None:
        """Persist Runtime's exact activation generation in the existing P1 row."""
        handle = self._assert_handle(getattr(parked, "handle", None))
        stages = {"parked", "qualification", "credential", "acknowledged", "enabled", "ready", "committed"}
        if stage not in stages or details.get("schema_version") != 1:
            raise RunPodWorkerOwnerError("Runtime activation checkpoint has an unsupported shape")
        claim = self._read_claim()
        self._require_retained_admission(claim, handle.reference)
        persisted = dict(claim.get("managed_worker") or {})
        if (persisted.get("deployment_digest") != handle.reference.digest()
                or persisted.get("process_handle") != handle.process.as_dict()
                or persisted.get("activation_operation_id") != handle.operation_id
                or persisted.get("activation_channel_id") != handle.channel_id):
            raise RunPodWorkerOwnerError("P1 custody differs from the prepared RunPod incarnation")

        if stage == "parked":
            if (set(details) != {"schema_version"}
                    or parked.executor_incarnation != handle.incarnation
                    or not isinstance(parked.observation, Mapping)
                    or parked.evidence_digest != _canonical_digest(parked.observation)):
                raise RunPodWorkerOwnerError("parked Runtime checkpoint differs from exact process evidence")
            persisted.update({
                "observation": dict(parked.observation),
                "observation_digest": parked.evidence_digest,
                "executor_incarnation": parked.executor_incarnation,
            })
        else:
            qualification = details.get("qualification")
            if (not isinstance(qualification, Mapping)
                    or qualification.get("executor_incarnation") != handle.incarnation
                    or qualification.get("evidence_digest") != parked.evidence_digest
                    or qualification.get("observation_digest") != _canonical_digest(parked.observation)
                    or qualification.get("deployment_digest") != handle.reference.digest()):
                raise RunPodWorkerOwnerError("Runtime qualification differs from exact parked evidence")
            prior = persisted.get("activation_qualification")
            if prior is not None and prior != dict(qualification):
                raise RunPodWorkerOwnerError("P1 custody already names another activation generation")
            persisted["activation_qualification"] = dict(qualification)
            credential_file = details.get("credential_file")
            if credential_file is not None:
                if not isinstance(credential_file, str) or not Path(credential_file).is_absolute():
                    raise RunPodWorkerOwnerError("Runtime checkpoint credential locator is invalid")
                persisted["credential_source_file"] = credential_file
                handle.credential_source_file = credential_file
            acknowledgement = details.get("acknowledgement")
            if acknowledgement is not None:
                expected = {
                    "activation_id": qualification["activation_id"],
                    "executor_incarnation": handle.incarnation,
                    "evidence_digest": parked.evidence_digest,
                }
                if acknowledgement != expected:
                    raise RunPodWorkerOwnerError("Runtime checkpoint acknowledgement is foreign")
                persisted["runtime_acknowledgement"] = dict(acknowledgement)
            ready_observation = details.get("ready_observation")
            if ready_observation is not None:
                if not isinstance(ready_observation, Mapping) or ready_observation != parked.observation:
                    raise RunPodWorkerOwnerError("Runtime checkpoint readiness observation changed")
                persisted["ready_observation"] = dict(ready_observation)

        persisted["state"] = stage
        persisted["runtime_checkpoint_schema"] = 1
        self._write_worker_state(persisted)
        handle.persisted = persisted
        qualification = persisted.get("activation_qualification")
        if isinstance(qualification, Mapping):
            handle.activation_id = str(qualification["activation_id"])
            handle.evidence_digest = str(qualification["evidence_digest"])

    def acknowledge(self, handle: object, grant: Mapping[str, Any]) -> Mapping[str, Any]:
        handle = self._assert_handle(handle)
        expected_keys = {"activation_id", "credential_file", "executor_incarnation", "evidence_digest"}
        if set(grant) != expected_keys:
            raise RunPodWorkerOwnerError("Runtime activation grant has an invalid shape")
        if (grant["executor_incarnation"] != handle.incarnation
                or not isinstance(grant["activation_id"], str)
                or not isinstance(grant["evidence_digest"], str)):
            raise RunPodWorkerOwnerError("Runtime activation grant differs from the parked host")
        destination = _credential_destination(handle.reference.credential_ref)
        token = _read_credential(str(grant["credential_file"]))
        ack = _run_sync(handle.owner.deliver_credential(
            token,
            activation_id=str(grant["activation_id"]),
            incarnation=handle.incarnation,
            evidence_digest=str(grant["evidence_digest"]),
            credential_ref=destination,
            reservation_callback=lambda reservation: self.persist_credential_reservation(
                handle, reservation,
            ),
        ))
        handle.credential_source_file = str(grant["credential_file"])
        handle.credential_ack = ack
        handle.activation_id = str(grant["activation_id"])
        handle.evidence_digest = str(grant["evidence_digest"])
        self.persist_activation(
            handle,
            {**dict(handle.persisted.get("activation_qualification") or {}), **{
                "activation_id": handle.activation_id,
                "evidence_digest": handle.evidence_digest,
                "executor_incarnation": handle.incarnation,
            }},
            state="credential_delivered",
            credential_file=str(grant["credential_file"]),
        )
        result = _run_sync(handle.owner.bootstrap(
            handle.process,
            socket_path=handle.socket_path,
            operation_id=handle.operation_id,
            channel_id=handle.channel_id,
            grant={
                "activation_id": handle.activation_id,
                "credential_file": destination,
                "executor_incarnation": handle.incarnation,
                "evidence_digest": handle.evidence_digest,
            },
            file_identity=ack["file_identity"],
        ))
        expected = {
            "activation_id": handle.activation_id,
            "executor_incarnation": handle.incarnation,
            "evidence_digest": handle.evidence_digest,
        }
        if dict(result) != expected:
            raise RunPodWorkerOwnerError("remote GenericPackHost bootstrap acknowledgement differs")
        self.persist_activation(
            handle,
            dict(handle.persisted["activation_qualification"]),
            state="bootstrapped",
        )
        return expected

    def await_ready(self, handle: object) -> None:
        handle = self._assert_handle(handle)
        if not handle.activation_id or not handle.evidence_digest:
            raise RunPodWorkerOwnerError("host cannot become ready before exact activation delivery")
        deadline = time.monotonic() + self.ready_timeout_seconds
        last_error: Exception | None = None
        while time.monotonic() < deadline:
            try:
                ready = _run_sync(handle.owner.read_ready(handle.process, handle.ready_file))
            except WorkerProcessError as exc:
                last_error = exc
                break
            if ready is not None:
                activation = ready.get("activation")
                if ready.get("status") == "failed":
                    raise RunPodWorkerOwnerError("GenericPackHost reported startup failure")
                if ready.get("status") == "ready":
                    expected_process = {"pid": handle.process.pid, "birth_id": handle.process.birth_id}
                    if (ready.get("pid") != handle.process.pid
                            or ready.get("process_birth_id") != handle.process.birth_id
                            or not isinstance(activation, Mapping)
                            or activation.get("operation_id") != handle.operation_id
                            or activation.get("channel_id") != handle.channel_id
                            or activation.get("activation_id") != handle.activation_id
                            or activation.get("executor_incarnation") != handle.incarnation
                            or activation.get("evidence_digest") != handle.evidence_digest
                            or activation.get("host") != expected_process):
                        raise RunPodWorkerOwnerError("GenericPackHost readiness names a different activation")
                    persisted = dict(handle.persisted)
                    persisted["state"] = "ready_observed_by_preparer"
                    self._write_worker_state(persisted)
                    handle.persisted = persisted
                    return
            time.sleep(0.05)
        raise RunPodWorkerOwnerError("GenericPackHost did not publish matching readiness") from last_error

    def abort(self, handle: object) -> None:
        handle = self._assert_handle(handle)
        stopped = _run_sync(handle.owner.stop(handle.process))
        if (stopped.get("stopped") is not True
                or stopped.get("pid") != handle.process.pid
                or stopped.get("birth_id") != handle.process.birth_id
                or stopped.get("incarnation") != handle.incarnation):
            raise RunPodWorkerOwnerError("exact GenericPackHost stop was not confirmed")
        if handle.credential_ack is not None:
            removed = _run_sync(handle.owner.remove_credential(
                handle.process, handle.credential_ack["file_identity"]
            ))
            if removed.get("removed") is not True:
                raise RunPodWorkerOwnerError("exact remote Runtime credential cleanup was not confirmed")
        claim = self._read_claim()
        persisted = dict(claim.get("managed_worker") or {})
        persisted["state"] = "stopped"
        persisted["stop_evidence"] = dict(stopped)
        persisted.pop("credential_ack", None)
        self._write_worker_state(persisted)
        handle.persisted = persisted

    async def release(self, reference: Any, *, runtime_owner: Any,
                      resume: bool = False) -> Mapping[str, Any]:
        """Drain and release P1's exact pod under its one custody lock.

        A restart needs the saved activation/process identities, not a live
        host or successful staging. P1 owns all journal writes and provider
        deletion; the callback only checkpoints this exact teardown's progress.
        """
        states = ("claimed", "release_pending", "cleanup_pending")
        attempt = self._read_claim(allowed_states=(*states, "cleanup_complete") if resume else states)
        managed = attempt.get("managed_worker")
        if (not isinstance(managed, Mapping) or managed.get("deployment_digest") != reference.digest()
                or WorkerProcessHandle.from_dict(managed["process_handle"]).binding != self._binding(reference)):
            raise RunPodWorkerOwnerError("release reference differs from persisted machine custody")
        if attempt.get("managed_session") is not None and self.session_owner is None:
            raise RunPodWorkerOwnerError("explicit RunPod release requires the managed VibeComfy session owner")

        async def quiesce(locked_record: Mapping[str, Any]) -> Mapping[str, Any]:
            return await self._quiesce_release_locked(reference, runtime_owner, locked_record)

        return await _release_exact_target_after_quiescence(
            self.pod.config, handle_path=self.claim_handle_path, attempt=attempt,
            quiesce_worker=quiesce, resume=resume,
        )

    async def retire_task(
        self, reference: Any, *, runtime_owner: Any,
        qualification: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Drain one settled task and stop its host while retaining the pod/session."""
        with self._claim_owner() as (claim, owner_lock_fd):
            managed = claim.get("managed_worker")
            if (not isinstance(managed, Mapping)
                    or managed.get("schema") != "astrid.runpod.managed-worker.v1"
                    or managed.get("claim_operation_id") != claim.get("operation_id")
                    or managed.get("deployment_digest") != reference.digest()):
                raise RunPodWorkerOwnerError("P1 custody has no matching prepared worker to retire")
            process = WorkerProcessHandle.from_dict(managed["process_handle"])
            binding = self._binding(reference)
            activation = managed.get("activation_qualification")
            expected = {
                "task_id": reference.task_id, "run_id": reference.run_id,
                "deployment_digest": reference.digest(),
                "binding_digest": reference.deployment_binding.digest(),
                "effective_target": reference.effective_target,
                "runtime_session_id": binding.runtime_session_id,
                "runtime_epoch": binding.runtime_epoch,
                "credential_actor": binding.executor_id,
                "executor_incarnation": process.incarnation,
            }
            if (process.binding != binding or not isinstance(activation, Mapping)
                    or dict(activation) != dict(qualification)
                    or any(qualification.get(key) != value for key, value in expected.items())
                    or not isinstance(qualification.get("activation_id"), str)
                    or not qualification.get("activation_id")
                    or qualification.get("evidence_digest") != managed.get("observation_digest")
                    or managed.get("executor_incarnation") != process.incarnation):
                raise RunPodWorkerOwnerError("task retirement differs from persisted Runtime activation custody")

            identity = {
                "schema": "astrid.runpod.task-retirement.v1",
                "task_id": reference.task_id,
                "run_id": reference.run_id,
                "activation_id": qualification["activation_id"],
                "incarnation": process.incarnation,
            }
            saved = managed.get("task_retirement")
            progress = dict(identity if saved is None else saved)
            allowed = {*identity, "drain_started", "runtime_drain", "process_stop", "credential_remove"}
            if (not isinstance(progress, Mapping) or set(progress) - allowed
                    or any(progress.get(key) != value for key, value in identity.items())
                    or ("drain_started" in progress and progress["drain_started"] is not True)
                    or ("runtime_drain" in progress and progress.get("drain_started") is not True)
                    or ("process_stop" in progress and "runtime_drain" not in progress)
                    or ("credential_remove" in progress and "process_stop" not in progress)):
                raise RunPodWorkerOwnerError("task retirement progress is foreign or incomplete")
            progress = dict(progress)

            def checkpoint(**changes: Any) -> None:
                nonlocal managed
                progress.update(changes)
                state = {**dict(managed), "task_retirement": dict(progress)}
                self._write_worker_state(state, owner_lock_fd=owner_lock_fd)
                managed = state

            task_id = str(qualification["task_id"])
            activation_id = str(qualification["activation_id"])
            if not progress.get("drain_started"):
                begun = await asyncio.to_thread(
                    runtime_owner.begin_remote_drain, task_id, dict(qualification),
                )
                if begun != {"state": "pending", "activation_id": activation_id}:
                    raise RunPodWorkerOwnerError("Runtime did not begin this exact task drain")
                checkpoint(drain_started=True)
            drained = progress.get("runtime_drain")
            if drained is None:
                drained = await asyncio.to_thread(
                    runtime_owner.finish_remote_drain, task_id, dict(qualification),
                )
                if drained != {"state": "drained", "activation_id": activation_id}:
                    raise RunPodWorkerOwnerError("Runtime task remains active or its drain is uncertain")
                checkpoint(runtime_drain=dict(drained))
            elif drained != {"state": "drained", "activation_id": activation_id}:
                raise RunPodWorkerOwnerError("persisted task drain response is foreign")

            stopped = progress.get("process_stop")
            owner = self._owner(reference)
            owner._require_handle(process)
            if stopped is None:
                stopped = await owner.stop(process)
                if (not isinstance(stopped, Mapping) or stopped.get("stopped") is not True
                        or any(stopped.get(key) != getattr(process, key)
                               for key in ("pid", "birth_id", "incarnation"))):
                    raise RunPodWorkerOwnerError("exact prepared host stop was not confirmed")
                checkpoint(process_stop=dict(stopped))
            elif (not isinstance(stopped, Mapping) or stopped.get("stopped") is not True
                    or any(stopped.get(key) != getattr(process, key)
                           for key in ("pid", "birth_id", "incarnation"))):
                raise RunPodWorkerOwnerError("persisted host stop evidence is foreign")

            credential_removed = progress.get("credential_remove")
            if credential_removed is None:
                reservation = managed.get("credential_ack", {}).get("file_identity") if isinstance(
                    managed.get("credential_ack"), Mapping
                ) else managed.get("credential_reservation")
                if not isinstance(reservation, Mapping):
                    raise RunPodWorkerOwnerError("settled activation has no exact remote credential file identity")
                removed = await owner.remove_credential(process, reservation)
                if not isinstance(removed, Mapping) or removed.get("removed") is not True:
                    raise RunPodWorkerOwnerError("exact retired Runtime credential cleanup is unresolved")
                credential_removed = {"removed": True}
                checkpoint(credential_remove=credential_removed)
            elif credential_removed != {"removed": True}:
                raise RunPodWorkerOwnerError("persisted remote credential removal evidence is foreign")

            state = {
                **dict(managed), "state": "stopped", "stop_evidence": dict(stopped),
                "task_retirement": {**dict(progress), "credential_remove": dict(credential_removed)},
            }
            state.pop("credential_ack", None)
            state.pop("credential_reservation", None)
            self._write_worker_state(state, owner_lock_fd=owner_lock_fd)
            self._handle = None
            return {
                "schema": "astrid.runpod.task-quiescence.v1",
                "operation_id": claim["operation_id"],
                "pod_id": binding.pod_id,
                "provider_account_ref": binding.account_ref,
                "task_id": task_id,
                "activation_id": activation_id,
                "runtime_instance_id": binding.runtime_instance_id,
                "runtime_session_id": binding.runtime_session_id,
                "runtime_epoch": binding.runtime_epoch,
                "runtime_drain": dict(drained),
                "process_stop": dict(stopped),
                "gpu_qualified": False,
            }

    async def _quiesce_release_locked(
        self, reference: Any, runtime_owner: Any, record: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Called only inside P1's release lock; never call public preparer APIs."""
        value = record.get("managed_worker")
        if (record.get("state") != "release_pending" or not isinstance(value, Mapping)
                or value.get("schema") != "astrid.runpod.managed-worker.v1"
                or value.get("claim_operation_id") != record.get("operation_id")
                or value.get("deployment_digest") != reference.digest()
                or value.get("pod_id") != record.get("pod_id")
                or value.get("provider_account_ref") != record.get("provider_account_ref")):
            raise RunPodWorkerOwnerError("release has no exact persisted managed-worker custody")
        process = WorkerProcessHandle.from_dict(value["process_handle"])
        qualification = value.get("activation_qualification")
        binding = self._binding(reference)
        expected = {
            "task_id": reference.task_id, "run_id": reference.run_id,
            "deployment_digest": reference.digest(),
            "binding_digest": reference.deployment_binding.digest(),
            "effective_target": reference.effective_target,
            "runtime_session_id": binding.runtime_session_id,
            "runtime_epoch": binding.runtime_epoch,
            "credential_actor": binding.executor_id,
            "executor_incarnation": process.incarnation,
        }
        if (process.binding != binding or record.get("pod_id") != binding.pod_id
                or record.get("provider_account_ref") != binding.account_ref
                or not isinstance(qualification, Mapping)
                or any(qualification.get(key) != item for key, item in expected.items())
                or not isinstance(qualification.get("activation_id"), str)
                or not qualification["activation_id"]
                or qualification.get("evidence_digest") != value.get("observation_digest")
                or value.get("executor_incarnation") != process.incarnation):
            raise RunPodWorkerOwnerError("release qualification differs from persisted task/process binding")
        owner = self._owner(reference)
        owner._require_handle(process)
        retire = getattr(owner, "retire_for_release", None)
        if not callable(retire):
            raise RunPodWorkerOwnerError("target-wide release fencing is unavailable")
        identity = {
            "schema": "astrid.runpod.release-progress.v1",
            "activation_id": qualification["activation_id"],
            "incarnation": process.incarnation,
        }
        saved_progress = record.get("release_progress")
        if saved_progress is not None and not isinstance(saved_progress, Mapping):
            raise RunPodWorkerOwnerError("release progress is invalid")
        progress = dict(identity if saved_progress is None else saved_progress)
        allowed = {*identity, "drain_started", "runtime_drain", "release_fence", "process_stop",
                   "credential_remove", "session_stop"}
        if (set(progress) - allowed or any(progress.get(key) != item for key, item in identity.items())
                or ("drain_started" in progress and progress["drain_started"] is not True)
                or (set(progress) & {"runtime_drain", "release_fence", "process_stop"}
                    and progress.get("drain_started") is not True)
                or ("release_fence" in progress and "runtime_drain" not in progress)
                or ("process_stop" in progress and "release_fence" not in progress)
                or ("credential_remove" in progress and "process_stop" not in progress)
                or ("session_stop" in progress and "process_stop" not in progress)):
            raise RunPodWorkerOwnerError("release progress belongs to another or incomplete generation")

        retirement = value.get("task_retirement")
        if saved_progress is None and value.get("state") == "stopped":
            if (not isinstance(retirement, Mapping)
                    or retirement.get("activation_id") != qualification.get("activation_id")
                    or retirement.get("incarnation") != process.incarnation
                    or retirement.get("runtime_drain") != {
                        "state": "drained", "activation_id": qualification["activation_id"],
                    }
                    or not isinstance(retirement.get("process_stop"), Mapping)
                    or retirement.get("credential_remove") != {"removed": True}):
                raise RunPodWorkerOwnerError("stopped worker has no exact task-retirement drain evidence")
            progress.update({
                "drain_started": True,
                "runtime_drain": dict(retirement["runtime_drain"]),
                "process_stop": dict(retirement["process_stop"]),
                "credential_remove": dict(retirement["credential_remove"]),
            })

        def checkpoint(**changes: Any) -> None:
            progress.update(changes)
            _checkpoint_release_progress(self.claim_handle_path, record, progress)

        task_id, activation_id = reference.task_id, qualification["activation_id"]
        if not progress.get("drain_started"):
            begun = await asyncio.to_thread(runtime_owner.begin_remote_drain, task_id, dict(qualification))
            if begun != {"state": "pending", "activation_id": activation_id}:
                raise RunPodWorkerOwnerError("Runtime did not begin this exact activation drain")
            # Durable before finish: a lost finish reply can leave the token
            # revoked, after which begin is no longer a valid replay.
            checkpoint(drain_started=True)
        drained = progress.get("runtime_drain")
        if drained is None:
            drained = await asyncio.to_thread(runtime_owner.finish_remote_drain, task_id, dict(qualification))
            if drained != {"state": "drained", "activation_id": activation_id}:
                raise RunPodWorkerOwnerError("Runtime activation remains active or its drain is uncertain")
            checkpoint(runtime_drain=dict(drained))
        elif drained != {"state": "drained", "activation_id": activation_id}:
            raise RunPodWorkerOwnerError("persisted Runtime drain is foreign")

        fence_identity = {
            "retired": True, "operation_id": record["operation_id"],
            "provider": "runpod", "account_ref": binding.account_ref,
            "pod_id": binding.pod_id, "incarnation": process.incarnation,
        }
        fence = progress.get("release_fence")
        if fence is None:
            fence = await retire(process, operation_id=record["operation_id"])
        if (not isinstance(fence, Mapping) or set(fence) != {*fence_identity, "release_fence_digest"}
                or fence.get("retired") is not True
                or any(fence.get(key) != item for key, item in fence_identity.items())
                or not isinstance(fence.get("release_fence_digest"), str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", fence["release_fence_digest"])):
            raise RunPodWorkerOwnerError("physical target release fence is foreign or uncertain")
        if "release_fence" not in progress:
            checkpoint(release_fence=dict(fence))
        stopped = progress.get("process_stop")
        if stopped is None:
            stopped = await owner.stop(process)
        if (not isinstance(stopped, Mapping) or stopped.get("stopped") is not True
                or type(stopped.get("pid")) is not int
                or any(stopped.get(key) != getattr(process, key) for key in ("pid", "birth_id", "incarnation"))):
            raise RunPodWorkerOwnerError("exact release process stop was not confirmed")
        if "process_stop" not in progress:
            checkpoint(process_stop=dict(stopped))

        credential_removed = progress.get("credential_remove")
        if credential_removed is None:
            reservation = value.get("credential_ack", {}).get("file_identity") if isinstance(
                value.get("credential_ack"), Mapping
            ) else value.get("credential_reservation")
            if not isinstance(reservation, Mapping):
                raise RunPodWorkerOwnerError("release has no exact remote credential file identity")
            removed = await owner.remove_credential(process, reservation)
            if not isinstance(removed, Mapping) or removed.get("removed") is not True:
                raise RunPodWorkerOwnerError("exact release Runtime credential cleanup is unresolved")
            credential_removed = {"removed": True}
            checkpoint(credential_remove=credential_removed)
        elif credential_removed != {"removed": True}:
            raise RunPodWorkerOwnerError("persisted release credential removal evidence is foreign")

        session_stopped = progress.get("session_stop")
        session_record = record.get("managed_session")
        if session_record is not None:
            if (not isinstance(session_record, Mapping)
                    or session_record.get("schema") != "astrid.runpod.managed-session.v1"
                    or session_record.get("claim_operation_id") != record.get("operation_id")
                    or not isinstance(session_record.get("selection"), Mapping)
                    or not isinstance(session_record.get("receipt"), Mapping)
                    or self.session_owner is None):
                raise RunPodWorkerOwnerError("explicit release has no exact managed session custody")
            from .worker_session import ManagedSessionReceipt, ManagedSessionSelection

            selection = ManagedSessionSelection(**dict(session_record["selection"]))
            receipt = ManagedSessionReceipt.from_dict(session_record["receipt"])
            if (session_record.get("session_ref") != selection.session_ref
                    or session_record.get("config_digest") != selection.config_digest
                    or session_record.get("output_root") != selection.output_root
                    or selection.account_ref != binding.account_ref or receipt.account_ref != binding.account_ref
                    or selection.pod_id != binding.pod_id or receipt.pod_id != binding.pod_id):
                raise RunPodWorkerOwnerError("managed session custody changed before release")
            if session_stopped is None:
                if selection.session_ref == "comfyui":
                    program = (
                        "import json,sys; sys.path[:0]=json.loads(sys.argv[1]); "
                        "from astrid.packs.runpod.worker_owner import _stop_original_installed_session; "
                        "print(json.dumps(_stop_original_installed_session(json.loads(sys.argv[2]),json.loads(sys.argv[3]))))"
                    )
                    try:
                        session_stopped = await self.preparation_transport._run_json_program(
                            program, [json.dumps([str(reference.source_checkout), selection.vibecomfy_root]),
                                      json.dumps(asdict(selection)), json.dumps(receipt.as_dict())],
                            python=selection.python_executable, timeout_seconds=45,
                        )
                    except Exception:  # noqa: BLE001 - an unverified supervisor stop must retain custody.
                        logging.getLogger(__name__).debug("An unverified supervisor stop must retain custody", exc_info=True)
                        raise RunPodWorkerOwnerError("original installation supervisor stop is unresolved") from None
                else:
                    session_stopped = self.session_owner.stop(selection, receipt)
                checkpoint(session_stop=dict(session_stopped))
            elif (not isinstance(session_stopped, Mapping)
                    or session_stopped.get("state") != "stopped"
                    or session_stopped.get("session_ref") != selection.session_ref
                    or session_stopped.get("config_digest") != selection.config_digest
                    or session_stopped.get("gpu_qualified") is not False):
                raise RunPodWorkerOwnerError("persisted managed session stop receipt is foreign")
        return {
            "schema": "astrid.runpod.worker-quiescence.v1",
            "operation_id": record["operation_id"], "pod_id": binding.pod_id,
            "provider_account_ref": binding.account_ref,
            "task_id": task_id, "activation_id": activation_id,
            "runtime_instance_id": binding.runtime_instance_id,
            "runtime_session_id": binding.runtime_session_id, "runtime_epoch": binding.runtime_epoch,
            "drain": {"state": "complete", "task_id": task_id, "activation_id": activation_id},
            "runtime_drain": dict(drained), "release_fence": dict(fence), "process_stop": dict(stopped),
            "credential_remove": dict(credential_removed),
            **({"session_stop": dict(session_stopped)} if session_stopped is not None else {}),
        }

    def restore(self, reference: Any) -> Any:
        """Rehydrate only the exact process and deployment bound in P1 custody."""
        with self._claim_owner() as (claim, _fd):
            return self._restore_locked(reference, claim)

    def abort_parked(self, reference: Any) -> Mapping[str, Any]:
        """Stop an exact unqualified host after a coordinator restart.

        This is permitted only before a Runtime activation generation was
        checkpointed. Once credential issuance may have started, callers must
        reconcile or revoke that exact generation first.
        """
        with self._claim_owner() as (claim, owner_lock_fd):
            value = claim.get("managed_worker")
            if (not isinstance(value, Mapping)
                    or value.get("schema") != "astrid.runpod.managed-worker.v1"
                    or value.get("deployment_digest") != reference.digest()
                    or value.get("claim_operation_id") != claim.get("operation_id")
                    or value.get("state") not in {"parked_process", "parked"}
                    or value.get("activation_qualification") is not None):
                raise RunPodWorkerOwnerError("only the exact unqualified parked process can be replaced")
            process = WorkerProcessHandle.from_dict(value["process_handle"])
            if process.binding != self._binding(reference):
                raise RunPodWorkerOwnerError("parked process belongs to another Runtime or RunPod target")
            owner = self._owner(reference)
            owner._require_handle(process)
            stopped = _run_sync(owner.stop(process))
            if (not isinstance(stopped, Mapping) or stopped.get("stopped") is not True
                    or any(stopped.get(key) != getattr(process, key)
                           for key in ("pid", "birth_id", "incarnation"))):
                raise RunPodWorkerOwnerError("exact unqualified process stop is not confirmed")
            state = {**dict(value), "state": "stopped", "stop_evidence": dict(stopped)}
            self._write_worker_state(state, owner_lock_fd=owner_lock_fd)
            self._handle = None
            return dict(stopped)

    def abort_uncommitted(
        self, reference: Any, *, activation_id: str,
        runtime_revocation: Mapping[str, Any],
    ) -> Mapping[str, Any]:
        """Retire one pre-readiness generation after Runtime revoked it exactly."""
        with self._claim_owner() as (claim, owner_lock_fd):
            value = claim.get("managed_worker")
            if (not isinstance(value, Mapping)
                    or value.get("schema") != "astrid.runpod.managed-worker.v1"
                    or value.get("deployment_digest") != reference.digest()
                    or value.get("claim_operation_id") != claim.get("operation_id")):
                raise RunPodWorkerOwnerError("P1 custody has no matching uncommitted RunPod process")
            qualification = value.get("activation_qualification")
            stage = value.get("state")
            permitted = {
                "qualification", "credential", "credential_delivered", "bootstrapped",
                "acknowledged", "enabled", "ready", "ready_observed_by_preparer", "cleanup_pending",
            }
            if (stage not in permitted or not isinstance(qualification, Mapping)
                    or qualification.get("activation_id") != activation_id
                    or dict(runtime_revocation) != {"revoked": True}):
                raise RunPodWorkerOwnerError("uncommitted cleanup lacks exact Runtime revocation authority")
            process = WorkerProcessHandle.from_dict(value["process_handle"])
            if process.binding != self._binding(reference):
                raise RunPodWorkerOwnerError("uncommitted process belongs to another Runtime or RunPod target")
            prior = value.get("uncommitted_abort")
            identity = {
                "schema": "astrid.runpod.uncommitted-abort.v1",
                "activation_id": activation_id,
                "incarnation": process.incarnation,
                "runtime_revocation": {"revoked": True},
            }
            progress = dict(identity if prior is None else prior)
            allowed = {*identity, "process_stop", "credential_removed"}
            if (not isinstance(progress, Mapping) or set(progress) - allowed
                    or any(progress.get(key) != item for key, item in identity.items())):
                raise RunPodWorkerOwnerError("uncommitted cleanup progress is foreign")
            progress = dict(progress)

            def checkpoint(**changes: Any) -> None:
                nonlocal value
                progress.update(changes)
                value = {**dict(value), "state": "cleanup_pending", "uncommitted_abort": dict(progress)}
                self._write_worker_state(value, owner_lock_fd=owner_lock_fd)

            owner = self._owner(reference)
            stopped = progress.get("process_stop")
            if stopped is None:
                owner._require_handle(process)
                stopped = _run_sync(owner.stop(process))
                if (not isinstance(stopped, Mapping) or stopped.get("stopped") is not True
                        or any(stopped.get(key) != getattr(process, key)
                               for key in ("pid", "birth_id", "incarnation"))):
                    raise RunPodWorkerOwnerError("exact uncommitted GenericPackHost stop was not confirmed")
                checkpoint(process_stop=dict(stopped))
            elif (not isinstance(stopped, Mapping) or stopped.get("stopped") is not True
                    or any(stopped.get(key) != getattr(process, key)
                           for key in ("pid", "birth_id", "incarnation"))):
                raise RunPodWorkerOwnerError("persisted uncommitted process stop evidence is foreign")

            removed = progress.get("credential_removed")
            if removed is None:
                reservation = value.get("credential_ack", {}).get("file_identity") if isinstance(
                    value.get("credential_ack"), Mapping
                ) else value.get("credential_reservation")
                if isinstance(reservation, Mapping):
                    result = _run_sync(owner.remove_credential(process, reservation))
                else:
                    result = _run_sync(owner.remove_unissued_credential(reference.credential_ref))
                if not isinstance(result, Mapping) or result.get("removed") is not True:
                    raise RunPodWorkerOwnerError("exact uncommitted remote credential cleanup is unresolved")
                removed = {"removed": True}
                checkpoint(credential_removed=removed)
            elif removed != {"removed": True}:
                raise RunPodWorkerOwnerError("persisted remote credential cleanup evidence is foreign")

            final = {
                **dict(value),
                "state": "stopped",
                "stop_evidence": dict(stopped),
                "uncommitted_abort": dict(progress),
            }
            final.pop("credential_ack", None)
            final.pop("credential_reservation", None)
            self._write_worker_state(final, owner_lock_fd=owner_lock_fd)
            self._handle = None
            return {"stopped": True, "activation_id": activation_id,
                    "incarnation": process.incarnation, "credential_removed": True}

    def _restore_locked(self, reference: Any, claim: Mapping[str, Any]) -> Any:
        self._require_retained_admission(claim, reference)
        value = claim.get("managed_worker")
        if (not isinstance(value, Mapping)
                or value.get("schema") != "astrid.runpod.managed-worker.v1"
                or value.get("state") in {"stopped", "released"}
                or value.get("deployment_digest") != reference.digest()
                or value.get("pod_id") != str(self.pod.id)
                or value.get("provider_account_ref") != self.provider_account_ref
                or value.get("claim_operation_id") != claim.get("operation_id")):
            raise RunPodWorkerOwnerError("P1 record has no resumable matching prepared worker")
        owner = self._owner(reference)
        stored = WorkerProcessHandle.from_dict(value["process_handle"])
        owner._require_handle(stored)
        current = _run_sync(owner.reconcile())
        if current != stored:
            raise RunPodWorkerOwnerError("physical RunPod owner belongs to a different incarnation")
        observed = _run_sync(owner.observe(stored))
        if (observed.get("target") != self._binding(reference).target
                or observed.get("provider_identity", {}).get("account_ref") != self.provider_account_ref
                or observed.get("provider_identity", {}).get("pod_id") != str(self.pod.id)):
            raise RunPodWorkerOwnerError("rehydrated RunPod process observation is foreign")
        staging = self._stage(reference)
        if staging.get("plan_digest") != value.get("staging_plan_digest"):
            raise RunPodWorkerOwnerError("selected P2 plan differs from durable RunPod preparation custody")
        session_selection = None
        session_receipt = None
        if getattr(reference, "session_ref", None) == "comfyui" and self.session_owner is None:
            raise RunPodWorkerOwnerError("installer-owned session attachment is required")
        if self.session_owner is not None:
            saved_session = claim.get("managed_session")
            if (not isinstance(saved_session, Mapping)
                    or saved_session.get("schema") != "astrid.runpod.managed-session.v1"
                    or saved_session.get("claim_operation_id") != claim.get("operation_id")
                    or saved_session.get("account_ref") != self.provider_account_ref
                    or saved_session.get("pod_id") != str(self.pod.id)
                    or saved_session.get("gpu_qualified") is not False):
                raise RunPodWorkerOwnerError("P1 record has no exact managed VibeComfy session receipt")
            from .worker_session import ManagedSessionReceipt

            self.session_owner.bind_preparation(
                claim_handle_path=self.claim_handle_path, reference=reference, staging=staging,
            )
            session_selection = self.session_owner.select(
                reference, staging["cpu_readiness"], port=self.session_port,
            )
            session_receipt = ManagedSessionReceipt.from_dict(saved_session["receipt"])
            if (saved_session.get("session_ref") != session_selection.session_ref
                    or saved_session.get("config_digest") != session_selection.config_digest
                    or saved_session.get("output_root") != session_selection.output_root
                    or saved_session.get("selection") != asdict(session_selection)):
                raise RunPodWorkerOwnerError("persisted VibeComfy session selection changed")
            self.session_owner.resume(session_selection, session_receipt)
        handle = PreparedRunPodHost(
            reference=reference,
            owner=owner,
            process=stored,
            operation_id=str(value["activation_operation_id"]),
            channel_id=str(value["activation_channel_id"]),
            socket_path=str(value["activation_socket_path"]),
            staging=staging,
            ready_file=str(value["ready_file"]),
            session_selection=session_selection,
            session_receipt=session_receipt,
            persisted=dict(value),
            activation_id=(value.get("activation_qualification") or {}).get("activation_id"),
            evidence_digest=(value.get("activation_qualification") or {}).get("evidence_digest"),
            credential_source_file=value.get("credential_source_file"),
            credential_ack=value.get("credential_ack"),
        )
        self._handle = handle
        observation = value.get("observation")
        qualification = value.get("activation_qualification")
        if (not isinstance(observation, Mapping)
                or not isinstance(qualification, Mapping)
                or value.get("executor_incarnation") != stored.incarnation
                or value.get("observation_digest") != _canonical_digest(observation)):
            raise RunPodWorkerOwnerError("P1 record has no complete resumable activation checkpoint")
        from runtime_protocol.remote_worker_activation import RemotePreparationCheckpoint

        return RemotePreparationCheckpoint(
            handle=handle,
            target=dict(observation["target"]),
            observation=dict(observation),
            evidence_digest=str(value["observation_digest"]),
            executor_incarnation=str(value["executor_incarnation"]),
        )


class RunPodRemoteWorkerInspector:
    """Independent provider, process, staged-input and Runtime readiness witness.

    Callbacks read Runtime authority and the selected remote session config.
    Provider inventory and CPU staging are re-observed through the owners
    already used for preparation; a host ready file is only corroborating data.
    """

    def __init__(
        self,
        preparer: RunPodRemoteWorkerPreparer,
        *,
        runtime_observer: Any,
        session_config_observer: Any,
        executor_observer: Any,
    ) -> None:
        self.preparer = preparer
        self.runtime_observer = runtime_observer
        self.session_config_observer = session_config_observer
        self.executor_observer = executor_observer

    def ensure_endpoint(self, handle: object, *, engine: str, platform: str,
                        endpoint_id: str, agent_port: int, token_ref: Any,
                        read_file: Any, deadline: float):
        """Bind the one endpoint slot to this already prepared claim/activation."""
        from astrid.core.generation.engine_endpoint import ensure_prepared_endpoint

        return ensure_prepared_endpoint(
            self, handle, engine=engine, platform=platform, endpoint_id=endpoint_id,
            agent_port=agent_port, token_ref=token_ref, read_file=read_file, deadline=deadline,
        )

    def observe(self, raw_handle: object) -> Mapping[str, Any]:
        handle = self.preparer._assert_handle(raw_handle)
        reference = handle.reference
        if "engine_endpoint" in (self.preparer._read_claim().get("managed_worker") or {}):
            self.preparer.preparation_transport.select_endpoint_files(
                profile_path=str(reference.readiness_profile_path), runtime_root=handle.session_selection.runtime_root,
                profile_hash=reference.readiness_profile_hash,
            )
            raw = _run_sync(self.preparer.preparation_transport.read_endpoint_file(
                str(reference.readiness_profile_path), deadline=time.monotonic() + 20,
            ))
            if "sha256:" + hashlib.sha256(raw).hexdigest() != reference.readiness_profile_hash:
                raise RunPodWorkerOwnerError("delivered final endpoint readiness bytes changed")
        process_evidence = _run_sync(handle.owner.observe(handle.process))
        provider = self.preparer.observe_provider_identity(handle)
        if (process_evidence.get("provider_identity") != provider
                or process_evidence.get("incarnation") != handle.incarnation):
            raise RunPodWorkerOwnerError("physical process custody and live provider identity disagree")
        staging = self.preparer.observe_staging(handle)
        cpu = staging.get("cpu_readiness")
        if (not isinstance(cpu, Mapping) or cpu.get("status") != "cpu_ready"
                or cpu.get("gpu_qualified") is not False):
            raise RunPodWorkerOwnerError("current P2 evidence is not CPU-only readiness")
        paths = cpu.get("effective_paths")
        model = cpu.get("model_root")
        if not isinstance(paths, Mapping) or not isinstance(model, Mapping):
            raise RunPodWorkerOwnerError("P2 omitted current model or selected path evidence")
        runtime = self.runtime_observer()
        session = self.session_config_observer(handle)
        if not isinstance(runtime, Mapping) or not isinstance(session, Mapping):
            raise RunPodWorkerOwnerError("independent Runtime or session observation is missing")
        target = self.preparer._binding(reference).target
        expected_runtime = {
            "runtime_instance_id": reference.runtime_instance_id,
            "runtime_epoch": reference.runtime_epoch,
            "runtime_session_id": self.preparer.runtime_session_id,
        }
        if any(runtime.get(key) != value for key, value in expected_runtime.items()):
            raise RunPodWorkerOwnerError("live Runtime identity differs from the selected deployment")
        if (session.get("session_ref") != reference.session_ref
                or session.get("session_config_digest") != reference.session_config_digest):
            raise RunPodWorkerOwnerError("live session config differs from the selected deployment")
        model_root = str(paths.get("model_root", ""))
        output_root = str(paths.get("output_root", ""))
        selected_model = self.preparer.staging_inputs["readiness_profile"]["launch"]["model_root"]
        if (model_root != str(reference.model_root)
                or output_root != str(reference.output_root)
                or model.get("path") != model_root
                or model.get("inventory_digest") != selected_model.get("inventory_digest")):
            raise RunPodWorkerOwnerError("current P2 model or output root differs from Runtime selection")
        dependencies = [
            {"name": item.name, "path": str(item.path), "digest": item.digest}
            for item in reference.dependency_closure
        ]
        process = process_evidence.get("process")
        if not isinstance(process, Mapping):
            raise RunPodWorkerOwnerError("current physical process identity is missing")
        observation = {
            "target": target,
            "provider_identity": provider,
            "process": dict(process),
            **expected_runtime,
            "source_closure_digest": reference.source_closure_digest,
            "dependency_closure_digest": _canonical_digest(dependencies),
            "model_root": model_root,
            "session_ref": reference.session_ref,
            "data_root": str(reference.data_root),
            "support_root": str(reference.support_root),
            "output_root": output_root,
            "capacity": reference.capacity,
            "model_inventory_digest": str(model["inventory_digest"]),
            "session_config_digest": reference.session_config_digest,
        }
        return observation

    def observe_ready(self, raw_handle: object) -> Mapping[str, Any]:
        from astrid.core.execution.generic_host import RuntimeProtocolClient

        handle = self.preparer._assert_handle(raw_handle)
        observed = dict(self.observe(handle))
        ready = _run_sync(handle.owner.read_ready(handle.process, handle.ready_file))
        activation = ready.get("activation") if isinstance(ready, Mapping) else None
        expected_host = {
            "pid": handle.process.pid,
            "birth_id": handle.process.birth_id,
        }
        if (not isinstance(ready, Mapping) or ready.get("status") != "ready"
                or ready.get("pid") != handle.process.pid
                or ready.get("process_birth_id") != handle.process.birth_id
                or ready.get("executor_id") != handle.reference.executor_id
                or ready.get("output_root") != observed["output_root"]
                or ready.get("attempt_base") != str(Path(observed["output_root"]) / "attempts")
                or ready.get("session_ref") != observed["session_ref"]
                or ready.get("session_config_digest") != observed["session_config_digest"]
                or ready.get("data_root") != observed["data_root"]
                or ready.get("support_root") != observed["support_root"]
                or ready.get("runtime_instance_id") != observed["runtime_instance_id"]
                or ready.get("runtime_epoch") != observed["runtime_epoch"]
                or not isinstance(ready.get("identity_attestation"), Mapping)
                or ready["identity_attestation"].get("target") != observed["target"]
                or ready.get("source_closure_digest") != handle.reference.source_closure_digest.removeprefix("sha256:")
                or not isinstance(activation, Mapping)
                or activation.get("operation_id") != handle.operation_id
                or activation.get("channel_id") != handle.channel_id
                or activation.get("activation_id") != handle.activation_id
                or activation.get("executor_incarnation") != handle.incarnation
                or activation.get("evidence_digest") != handle.evidence_digest
                or activation.get("host") != expected_host):
            raise RunPodWorkerOwnerError("remote GenericPackHost readiness is foreign or stale")
        model_binding = ready.get("model_root_binding")
        if (not isinstance(model_binding, Mapping)
                or model_binding.get("path") != observed["model_root"]
                or model_binding.get("inventory_digest") != observed["model_inventory_digest"]):
            raise RunPodWorkerOwnerError("remote GenericPackHost model readiness differs from P2")
        if not handle.credential_source_file:
            raise RunPodWorkerOwnerError("enabled Runtime credential locator is missing")
        credential = _read_credential(handle.credential_source_file).decode("utf-8")
        client = RuntimeProtocolClient(handle.reference.runtime_endpoint, credential)
        client._authenticate_worker(handle.reference.executor_id)
        registration = self.executor_observer(handle.reference.executor_id)
        source_facts = _run_sync(handle.owner.inspect_source(
            handle.process,
            source_root=str(handle.reference.source_checkout),
            pack_roots=[str(item) for item in handle.reference.pack_roots],
        ))
        capability = handle.reference.capability_identity
        source_capabilities = source_facts.get("capabilities") if isinstance(source_facts, Mapping) else None
        registered_capabilities = registration.get("capabilities") if isinstance(registration, Mapping) else None
        if (not isinstance(registration, Mapping)
                or not isinstance(source_facts, Mapping)
                or not isinstance(source_capabilities, list)
                or not isinstance(registered_capabilities, list)
                or registration.get("id") != handle.reference.executor_id
                or registration.get("max_concurrency") != handle.reference.capacity
                or registration.get("runtime_epoch") != observed["runtime_epoch"]
                or registration.get("readiness") != "ready"
                or registration.get("source_digest") != source_facts.get("source_digest")
                or registration.get("dependency_digest") != source_facts.get("dependency_digest")
                or not any(item.get("capability_id") == capability.capability_id
                           and item.get("definition_digest") == capability.capability_digest
                           and item.get("status") == "ready"
                           for item in source_capabilities)
                or not any(item.get("capability_id") == capability.capability_id
                           and item.get("definition_digest") == capability.capability_digest
                           and item.get("status") == "ready"
                           for item in registered_capabilities)):
            raise RunPodWorkerOwnerError("Runtime does not independently report the exact executor as ready")
        return observed


__all__ = [
    "PreparedRunPodHost",
    "RunPodRemoteWorkerInspector",
    "RunPodRemoteWorkerPreparer",
    "RunPodWorkerOwnerError",
]


def provider_pod_state(api_key: str, pod_id: str) -> str:
    """Distinguish an absent pod from an existing stopped container.

    An unreadable answer is never absence: only a 404 or a terminal status ends a lease.
    """
    from .worker_preparation import read_exact_pod

    status, pod = read_exact_pod(api_key, pod_id)
    if status == 404:
        return "gone"
    if status == 200 and isinstance(pod, dict):
        states = {str(pod.get(key) or "").upper() for key in ("desiredStatus", "actualStatus")}
        if states & {"TERMINATED"}:
            return "gone"
        if states & {"STOPPED", "EXITED"}:
            return "stopped"
        if pod.get("id") == pod_id and str(pod.get("actualStatus") or pod.get("desiredStatus")).upper() == "RUNNING":
            return "live"
    return "unknown"


def ended_leases_path(journal: Path) -> Path:
    return Path(journal).with_name(Path(journal).name + ".ended.json")
