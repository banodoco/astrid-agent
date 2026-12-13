"""The ``modal`` generation machine: one approved job as one Modal function call.

The pack contributes this entry to ``generation.machine`` with
``lifecycle: per_call`` and ``paid: true``. The host owns the attempt journal
and the paid call approval (Plan 32 F3): it reserves submission intent in
SQLite before calling ``submit`` and records the returned call ID afterwards.
This driver refuses, before any upload or spawn, whenever the job is not
covered by a current approval, the pinned price card is incomplete, the
resulting ceiling exceeds the approval, or the pinned worker deployment,
its approved image or the approved model cache is absent on Modal.

The deployment record below is the operator-deployed, pinned worker
(Plan 133 decision D1). Nothing here deploys, builds an image or substitutes
another provider; the setup instructions live in ``docs/SKILL.md``.

Recovery (Plan 133, M4) has no lease to release. The call ID the host
journals is the only way back to a call: a restarted host reattaches to
it and fetches without submitting again. Modal has no lookup of a call
by attempt, so an attempt whose call ID was never journaled is reported
as uncertain. Only a result that passes every check is written, and a
cancellation stops only the attempt's own call. The host's own poll
deadline ends a run whose call the provider still reports as running
past the pinned run limit.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import time
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping

from astrid.core.execution.machine_run import MachineRunCancelled, MachineRunError
from astrid.packs.cloud_tools.transfer import TransferError, safe_join
from astrid.packs.cloud_tools.transport import (
    SKILL,
    CallRequest,
    CallResult,
    CallState,
    ModalTransport,
)

#: The deployed worker this pack submits to. ``image_id`` and the price card
#: are unset until the release Qualifier records a deployed worker and its
#: approved prices; until then every submission is refused with the price or
#: deployment reason, and nothing is uploaded or spawned.
DEPLOYMENT = MappingProxyType({
    "app": "astrid-cloud-tools",
    "environment": "main",
    "function": "run_job",
    "image_id": None,
    "cache_volume": "astrid-model-cache",
    "max_run_seconds": 900,
    "usd_micros_per_second": None,
    "setup_usd_micros": None,
    "storage_usd_micros": None,
    "transfer_usd_micros": None,
})

RESULT_SCHEMA = "astrid.cloud_tools.result/v1"
MANIFEST_NAME = "manifest.json"
#: How long past the pinned run limit the host keeps polling a call the provider
#: still reports as running. The provider's own deadline ends the call first.
POLL_GRACE_SECONDS = 60
POLICY_KEYS = frozenset({
    "kind", "engine", "machine_ref", "pack_digest", "lifecycle", "paid",
    "approval_ref", "consent", "gpu_types",
})
_SHA256 = re.compile(r"^[0-9a-f]{64}$")


class ModalRefusal(ValueError):
    """The machine refused before any provider call."""


class UnknownPriceError(ModalRefusal):
    """The pinned price card cannot produce a conservative cost ceiling."""


class ConsentMissingError(ModalRefusal):
    """No host-issued paid call approval covers this job."""


class ApprovalStaleError(ModalRefusal):
    """The approval changed, expired or belongs to another account."""


class CostOverageError(ModalRefusal):
    """The conservative cost ceiling exceeds the approved maximum."""


def conservative_ceiling(deployment: Mapping[str, Any]) -> int:
    """The most one call can cost, in millionths of a USD, including setup,
    storage and transfer. An incomplete or negative price card refuses."""
    prices = (deployment["usd_micros_per_second"], deployment["setup_usd_micros"],
              deployment["storage_usd_micros"], deployment["transfer_usd_micros"])
    if any(isinstance(value, bool) or not isinstance(value, int) or value < 0 for value in prices):
        raise UnknownPriceError(
            "the modal deployment pin has no complete price card (per-second, setup, "
            f"storage and transfer); record the approved prices first, see {SKILL}")
    seconds = math.ceil(deployment["usd_micros_per_second"] * deployment["max_run_seconds"])
    return seconds + sum(prices[1:])


def validate_policy(policy: Mapping[str, Any]) -> None:
    """Check the policy shape and the price card offline: no binding, approval read or transport."""
    if not isinstance(policy, Mapping) or policy.get("kind") != "modal":
        raise ValueError("the modal machine takes only its own policy")
    if policy.get("engine") not in (None, "comfyui"):
        raise ValueError(f"the modal machine does not support engine {policy.get('engine')!r}")
    unknown = sorted(set(policy) - POLICY_KEYS)
    if unknown:
        raise ValueError(f"the modal machine does not take policy options {', '.join(map(repr, unknown))}")
    if policy.get("lifecycle", "per_call") != "per_call" or policy.get("paid", True) is not True:
        raise ValueError("the modal machine is a paid per-call machine")
    reference = policy.get("approval_ref")
    if reference is not None and (not isinstance(reference, str) or not _SHA256.match(reference)):
        raise ValueError("approval_ref must be the host's paid call approval digest")
    conservative_ceiling(DEPLOYMENT)
    return None


class _Owner:
    """The admitted host binding for this pack (see ``binding``).

    The provider account is the Modal token the binding's scoped credential
    source resolves. The token secret itself never leaves this object.
    """

    def __init__(self, credentials):
        self._credentials = credentials
        # Paid call approvals name the provider binding by a 64-hex digest.
        self.provider_account_ref = hashlib.sha256(
            b"modal\x00" + self._token("MODAL_TOKEN_ID").encode("utf-8")).hexdigest()
        self.closed = False
        self._transport = None  # the one client of the attempt using this binding

    def _token(self, name: str) -> str:
        value = self._credentials(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(
                f"missing {name} credential; set it in the shared astrid.env or the "
                f"environment first, see {SKILL}")
        return value.strip()

    def get(self, *, kind, engine, preferences, job):
        if kind != "modal":
            raise ValueError(f"owner is bound to modal, not {kind}")
        self._token("MODAL_TOKEN_SECRET")
        return self

    def transport(self) -> ModalTransport:
        """The one transport of the attempt in use; opened on first use, closed by ``release``."""
        if self._transport is None:
            self._transport = ModalTransport(DEPLOYMENT, token_id=self._token("MODAL_TOKEN_ID"),
                                            token_secret=self._token("MODAL_TOKEN_SECRET"))
        return self._transport

    def release(self) -> None:
        """Close the attempt's client once its run, stop or fetch is over."""
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.close()

    def close(self):
        self.closed = True


def _publish(result: CallResult, destination: Path) -> dict[str, Any]:
    """Write the worker's result document into the host's staging directory."""
    try:
        document = json.loads(result.payload)
    except ValueError as exc:
        raise MachineRunError("worker result is not JSON") from exc
    if (not isinstance(document, dict) or document.get("schema") != RESULT_SCHEMA
            or not isinstance(document.get("manifest"), dict) or not isinstance(document.get("outputs"), list)):
        raise MachineRunError("worker result differs from the agreed result document")
    manifest = document["manifest"]
    entries = manifest.get("outputs")
    if not isinstance(entries, list) or any(not isinstance(item, dict) for item in entries):
        raise MachineRunError("worker result manifest does not declare its outputs")
    try:
        # Resolving under the staging directory rejects escapes and unsafe paths.
        targets = {item.get("path"): safe_join(destination, item.get("path")) for item in entries}
    except TransferError as exc:
        raise MachineRunError("worker result declares an unsafe output path") from exc
    if len(targets) != len(entries):
        raise MachineRunError("worker result manifest repeats an output")
    if MANIFEST_NAME in targets:
        raise MachineRunError("worker result may not deliver the result manifest")
    declared = {item.get("path"): item for item in entries}
    delivered = {}
    for item in document["outputs"]:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, str) or path not in targets:
            raise MachineRunError("worker result carries an undeclared output")
        if path in delivered:
            raise MachineRunError("worker result repeats an output")
        try:
            data = base64.b64decode(item.get("content_b64") or "", validate=True)
        except (TypeError, ValueError) as exc:
            raise MachineRunError(f"worker output {path!r} is not base64 text") from exc
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        if declared[path].get("content_hash") != digest or declared[path].get("bytes") != len(data):
            raise MachineRunError(f"worker output {path!r} differs from its manifest entry")
        delivered[path] = data
    if set(targets) != set(delivered):
        raise MachineRunError("worker result omits a declared output")
    # Nothing is written until the whole document checked out.
    for path, data in delivered.items():
        targets[path].parent.mkdir(parents=True, exist_ok=True)
        targets[path].write_bytes(data)
    manifest_bytes = json.dumps(manifest, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    (destination / MANIFEST_NAME).write_bytes(manifest_bytes)
    return {"id": result.call_id,
            "manifest_sha256": hashlib.sha256(manifest_bytes).hexdigest(),
            "files": {MANIFEST_NAME: str(destination / MANIFEST_NAME),
                      **{path: str(target) for path, target in targets.items()}},
            "process_id": document.get("process_id"), "returncode": document.get("returncode")}


class _Driver:
    """One admitted per-call attempt over the pinned Modal deployment.

    The attempt's client is reused across its polls and released once the
    run, stop or fetch is over. A call the provider still reports as
    running past the pinned run limit ends the run: the host's poll loop
    has its own deadline.
    """

    def __init__(self, adapter: _Owner):
        self.adapter = adapter
        self._polling_since = None

    def _release(self):
        """End this use of the attempt's client: close it and restart the poll deadline."""
        self._polling_since = None
        self.adapter.release()

    def describe(self, call_id):
        return {"id": call_id, "placement": "modal", "machine": "cloud_tools.modal"}

    def submit(self, job, *, cancelled):
        policy = job.policy
        job.require_attempt()
        reference = policy.get("approval_ref")
        if not isinstance(reference, str) or not reference.strip():
            raise ConsentMissingError(
                "the modal machine submits only against a host-approved paid call; "
                f"approve the request first, see {SKILL}")
        from astrid.core.generation.placement import PaidCallApproval

        try:
            approval = PaidCallApproval.read(reference)
        except ValueError as exc:
            raise ApprovalStaleError(str(exc)) from exc
        ceiling = conservative_ceiling(DEPLOYMENT)
        if ceiling > approval.max_usd_micros:
            raise CostOverageError(
                f"the modal call can cost up to {ceiling} USD micros including setup, storage "
                f"and transfer, above the approved {approval.max_usd_micros}")
        transport = self.adapter.transport()
        deployment = transport.resolve()
        if cancelled():
            raise MachineRunCancelled("generation cancelled before submission")
        document = json.dumps(job.worker_document(), sort_keys=True).encode("utf-8")
        request = CallRequest(job_id=f"{job.task_id}:{job.attempt_id}",
                              target=f"{deployment.app}/{DEPLOYMENT['function']}@{deployment.environment}",
                              payload=document, timeout_seconds=float(DEPLOYMENT["max_run_seconds"]))
        return transport.submit(request, deployment=deployment).call_id

    def recover(self, attempt):
        # Modal addresses calls by call ID only; the pinned SDK has no lookup
        # by attempt. An attempt without a recorded call ID stays uncertain
        # and is never submitted a second time.
        return None

    def poll(self, call_id):
        try:
            now = time.monotonic()
            if self._polling_since is None:
                self._polling_since = now
            limit = DEPLOYMENT["max_run_seconds"] + POLL_GRACE_SECONDS
            if now - self._polling_since > limit:
                raise MachineRunError(
                    f"remote call is still running {now - self._polling_since:.0f}s after the host first "
                    f"polled it, past the poll deadline of {limit:.0f}s")
            status = self.adapter.transport().status(call_id)
        except BaseException:
            self._release()
            raise
        if status.state is CallState.SUCCEEDED:
            return {"id": call_id, "state": "exited", "exit_code": 0}
        if status.state is CallState.ACCEPTED:
            return {"id": call_id, "state": "queued"}
        if status.state is CallState.RUNNING:
            return {"id": call_id, "state": "running"}
        self._release()
        raise MachineRunError(f"remote call is {status.state.value}: {status.error or 'no result'}")

    def cancel(self, call_id):
        try:
            return self.adapter.transport().cancel(call_id).state is CallState.CANCELLED
        finally:
            self._release()

    def fetch(self, call_id, destination):
        try:
            return _publish(self.adapter.transport().fetch(call_id), Path(destination))
        finally:
            self._release()


class _Modal:
    """The ``modal`` entry. The host binds one owner, then one driver per attempt."""

    def binding(self, *, pack_roots, holds, credentials, environ):
        return _Owner(credentials)

    def validate_policy(self, policy):
        return validate_policy(policy)

    def for_host(self, adapter):
        return _Driver(adapter)

    def _driver(self):
        # Shipping preflight drives the raw entry without a host binding; it
        # has no credentials, so no provider call can succeed from here.
        return _Driver(_Owner(lambda name: None))

    def describe(self, call_id):
        return self._driver().describe(call_id)

    def submit(self, job, *, cancelled):
        return self._driver().submit(job, cancelled=cancelled)

    def recover(self, attempt):
        return self._driver().recover(attempt)

    def poll(self, call_id):
        return self._driver().poll(call_id)

    def cancel(self, call_id):
        return self._driver().cancel(call_id)

    def fetch(self, call_id, destination):
        return self._driver().fetch(call_id, destination)


MACHINE = _Modal()
