"""The ``modal`` generation machine: one approved job as one Modal function call.

The pack contributes this entry to ``generation.machine`` with
``lifecycle: per_call`` and ``paid: true``. The host owns the attempt journal
and the paid call approval (Plan 32 F3): it reserves submission intent in
SQLite before calling ``submit``, hands the driver its ``before_paid_call``
boundary for the one call this pack places, and records the returned call ID
afterwards. Every refusal up to that boundary is offline; only what follows it
can be an uncertain paid call.
This driver refuses, before any upload or spawn, whenever the job is not
covered by a current approval, the pinned price card or the pack's own
reference price for the pinned GPU is incomplete, the resulting ceiling
(``max(pinned, reference)``) exceeds the approval, or the pinned worker
deployment, its approved image or the approved model cache is absent on
Modal. The job also declares ``max_lifetime_s`` (Plan 133 M6): a job without one is refused
before any approval read or provider call, and so is a job whose declared
lifetime is shorter than the deployed function's own timeout, because that
timeout is what stops the call without the client. The deployed function
must also be bounded the way this pack requires (a deployed or an ephemeral
app alike): no warm containers, at most ``MAX_CONTAINERS_BOUND`` containers,
no retries and a short ``scaledown_window``; each breach is refused by name.

An H3 job also carries an admitted build commitment, and that commitment may
be bound only to the sealed projection digest the *deployment's own image
manifest* sealed, never to a manifest on the submitting host. The CPU
preflight reports the digest it read from its image; the driver hands it to
the build commitment across the host's paid boundary, and a deployment that
reports none is refused before any GPU call.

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
import os
import re
import time
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import Any, Mapping, NamedTuple

from astrid.core.execution.machine_run import MachineRunCancelled, MachineRunError
from astrid.core.generation.baked_object_info import deployment_seal_handoff
from astrid.packs.cloud_tools import deployment_registry, reference_pricing
from astrid.packs.cloud_tools.transfer import TransferError, safe_join
from astrid.packs.cloud_tools.transport import (
    SKILL,
    TOKEN_ID_ENV,
    TOKEN_SECRET_ENV,
    CallRequest,
    CallResult,
    CallState,
    ModalTransport,
    provider_account_ref,
)
from astrid.packs.generation.extensions.points.machine_protocol import (
    MAX_LIFETIME_S,
    declared_lifetime,
)

#: The variable an operator names the deployment profile with; the operator CLI's
#: ``--profile`` sets it. Nothing else selects a deployment: never a raw path and
#: never an ``image_id`` some caller happened to know.
DEPLOYMENT_PROFILE_ENV = deployment_registry.PROFILE_ENV
#: The deployed worker this pack submits to, read from the runtime-data-root registry
#: (Plan 146 DP-1). The profile names one approved build; its ``image_id``, price card
#: and sealed facts are unset until the release Qualifier records a deployed worker and
#: its approved prices. Until then every submission is refused with the price or
#: deployment reason, and nothing is uploaded or spawned.
#:
#: The record's own four price fields are the operator's declared card, one operand of
#: the call's bound. The other is :func:`deployment_pricing`, which is pack source
#: (Plan 146 F9): an agent that can write the runtime data root can edit this card, and
#: that edit can only ever raise the bound it is compared against.
DEPLOYMENT = deployment_registry.active()
# An imported machine is shared across registry instances. Never reinterpret
# it as a different approved profile or an edited build in a long-lived host.
_LOADED_PROFILE = os.environ.get(DEPLOYMENT_PROFILE_ENV, "").strip()
_LOADED_RECORD = json.dumps(DEPLOYMENT, sort_keys=True)

RESULT_SCHEMA = "astrid.cloud_tools.result/v1"
MANIFEST_NAME = "manifest.json"
#: How long past the pinned run limit the host keeps polling a call the provider
#: still reports as running. The provider's own deadline ends the call first.
POLL_GRACE_SECONDS = 60
POLICY_KEYS = frozenset({
    "kind", "engine", "machine_ref", "pack_digest", "lifecycle", "paid",
    "approval_ref", "consent", "gpu_types", MAX_LIFETIME_S,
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


class LifetimeTooShortError(ModalRefusal):
    """The deployed function's own timeout outlives the job's declared machine lifetime."""


class SealUnavailableError(ModalRefusal):
    """The deployment reported no sealed projection digest, so no H3 build commitment can be bound to it."""


class ResidentDeploymentError(ModalRefusal):
    """The deployed function would keep or repeat a machine: warm, unbounded, retried or slow to scale down."""


class GpuMismatchError(ModalRefusal):
    """The deployed function does not run on the one GPU the pin prices."""


class GraphRefused(ModalRefusal):
    """The job's ComfyUI graph names a node or model file the deployment does not have."""


#: The most containers the pinned worker may run at once. The pin states no
#: other bound, so one: a second container is a second machine to account for.
MAX_CONTAINERS_BOUND = 1
#: The longest ``scaledown_window``, in seconds, the pinned worker may keep:
#: an idle container outlives its call for that long, so it must be short.
SCALEDOWN_WINDOW_MAX_S = 60


class ProviderLimits(NamedTuple):
    """The deployed function's own limits, under the names Modal's builder gives them."""

    timeout_s: int  # ``timeout``
    min_containers: int
    max_containers: int  # 0 when unset
    retries: int
    scaledown_window_s: int  # 0 when unset: Modal's own default then applies, unverified
    gpus: tuple[tuple[str, int], ...] = ()  # (type, count) per GPU request, as ``Function.info`` reports them


def provider_limits(transport: ModalTransport, deployment: Any) -> ProviderLimits:
    """The deployed function's own limits, read through Modal's public API only.

    ``Function.info(refresh=True)`` carries the call deadline, its retries and
    the GPU request; ``Function.autoscaler.settings()`` carries the container
    counts and the scaledown window. Modal leaves a container setting unset
    until an operator sets it and reports that as ``None``, read as 0.
    """
    info = deployment.function.info(refresh=True)
    settings = deployment.function.autoscaler.settings()
    return ProviderLimits(
        int(info.timeout), _containers(settings.min_containers), _containers(settings.max_containers),
        int(info.max_retries or 0), _containers(settings.scaledown_window), deployed_gpus(info))


def _containers(value: Any) -> int:
    """One autoscaler setting as an integer: Modal's ``None`` means the operator set nothing."""
    return 0 if value is None else int(value)


def deployed_gpus(info: Any) -> tuple[tuple[str, int], ...]:
    """The function's GPU request as ``Function.info()`` reports it: ``(type, count)`` per request."""
    return tuple((str(kind), int(count)) for kind, count in info.gpus)


def gpu_refusal(gpus: Any, pinned: str) -> str | None:
    """Why the deployed function's GPUs are not the pinned one, else None.

    A call on any other GPU is priced by a card the pin does not carry, and a
    function without the pinned GPU cannot run the job.
    """
    shown = [(kind, count) for kind, count in gpus]
    if shown != [(pinned, 1)]:
        found = ", ".join(f"{count}x{kind}" for kind, count in shown) or "no GPU"
        return (f"the deployed worker runs on {found}, not the pinned {pinned}; redeploy it with "
                f"gpu='{pinned}', see {SKILL}")
    return None


def limits_refusal(limits: ProviderLimits, lifetime: float) -> str | None:
    """Why the deployed function's limits do not bound a machine to ``lifetime``, else None.

    Each message names the offending field as Modal's builder names it, so the
    operator knows what to change in the deployment.
    """
    if not 0 < limits.timeout_s <= lifetime:
        return (f"the deployed worker's timeout stops a call after {limits.timeout_s}s, beyond the job's "
                f"declared {MAX_LIFETIME_S} of {lifetime:g}s; declare a lifetime of at least "
                f"{limits.timeout_s}s or set timeout to at most {lifetime:g}s")
    if limits.min_containers:
        return (f"the deployed worker's min_containers keeps {limits.min_containers} container(s) warm "
                f"between calls; set min_containers to 0, see {SKILL}")
    if not 0 < limits.max_containers <= MAX_CONTAINERS_BOUND:
        return (f"the deployed worker's max_containers is {limits.max_containers or 'unset'}, so it may run "
                f"more than the {MAX_CONTAINERS_BOUND} container(s) this pack bounds a job to; set "
                f"max_containers to at most {MAX_CONTAINERS_BOUND}, see {SKILL}")
    if limits.retries:
        return (f"the deployed worker's retries rerun a failed call {limits.retries} time(s); set retries "
                f"to 0, see {SKILL}")
    if not 0 < limits.scaledown_window_s <= SCALEDOWN_WINDOW_MAX_S:
        # Unset leaves Modal's default window, which this pack cannot vouch is short.
        window = f"{limits.scaledown_window_s}s" if limits.scaledown_window_s else "unset, so Modal's default"
        return (f"the deployed worker's scaledown_window is {window}, so an idle container may outlive its "
                f"call by more than the {SCALEDOWN_WINDOW_MAX_S}s this pack allows; set scaledown_window to "
                f"at most {SCALEDOWN_WINDOW_MAX_S}, see {SKILL}")
    return None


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


def deployment_pricing(deployment: Mapping[str, Any] = DEPLOYMENT) -> dict[str, Any]:
    """The pack's own reference price for the GPU the pin names, read-only (Plan 146 F9).

    Read from pack source (:mod:`astrid.packs.cloud_tools.reference_pricing`), never from the
    runtime data root: an agent that can write the pin can edit its ``price_card``, and that card
    is the *other* operand the spend boundary compares this reference against, so an edited card
    can only ever raise the bound. A pin that declares no complete card, or names a GPU this pack
    prices no reference for, stays explicitly unknown (``None``), never zero, and the boundary
    refuses rather than pricing the call from the pinned card alone. The reference covers the
    pack's own run limit, floored at the pin's declared limit, including setup, storage and
    transfer.
    """
    try:
        conservative_ceiling(deployment)
    except UnknownPriceError:
        return reference_pricing.unpriced_summary(deployment.get("max_run_seconds"))
    return reference_pricing.reference_summary(
        deployment.get("gpu"), max_run_seconds=deployment.get("max_run_seconds"))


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
    if MAX_LIFETIME_S in policy:
        # Declared lifetimes are validated here; submit refuses a job that declares none.
        declared_lifetime(policy)
    reference = policy.get("approval_ref")
    if reference is not None and (not isinstance(reference, str) or not _SHA256.match(reference)):
        raise ValueError("approval_ref must be the host's paid call approval digest")
    if (os.environ.get(DEPLOYMENT_PROFILE_ENV, "").strip() != _LOADED_PROFILE
            or json.dumps(deployment_registry.active(), sort_keys=True) != _LOADED_RECORD):
        raise ModalRefusal("the deployment changed since this machine loaded; "
                           "start a fresh process and re-quote before approval")
    conservative_ceiling(DEPLOYMENT)
    return None


class _Owner:
    """The admitted host binding for this pack (see ``binding``).

    The provider account is the Modal token the binding's scoped credential
    source resolves. The pair is resolved once, as a pair, and the token secret
    itself never leaves this object: a source that names only one half is
    refused rather than completed from another, because half a pair from here
    and half from there silently targets an account neither source names.
    """

    def __init__(self, credentials):
        self._credentials = credentials
        self._pair: tuple[str, str] | None = None
        # Paid call approvals name the provider binding by the one digest `transport` owns.
        self.provider_account_ref = provider_account_ref(self._token(TOKEN_ID_ENV))
        self.closed = False
        self._transport = None  # the one client of the attempt using this binding

    def _token(self, name: str) -> str:
        token_id, token_secret = self._pair_values()
        return token_id if name == TOKEN_ID_ENV else token_secret

    def _pair_values(self) -> tuple[str, str]:
        """The one resolved pair, so both halves always come from the same resolution."""
        if self._pair is None:
            self._pair = self._resolve_pair()
        return self._pair

    def _resolve_pair(self) -> tuple[str, str]:
        values = {name: self._credential(name) for name in (TOKEN_ID_ENV, TOKEN_SECRET_ENV)}
        missing = [name for name in (TOKEN_ID_ENV, TOKEN_SECRET_ENV) if not values[name]]
        if missing:
            raise ValueError(
                f"missing {' and '.join(missing)} credential; a Modal token is one pair and the two "
                f"halves are never taken from different sources. set both in the shared astrid.env "
                f"or the environment first, see {SKILL}")
        return values[TOKEN_ID_ENV], values[TOKEN_SECRET_ENV]

    def _credential(self, name: str) -> str:
        value = self._credentials(name)
        return value.strip() if isinstance(value, str) else ""

    def get(self, *, kind, engine, preferences, job):
        if kind != "modal":
            raise ValueError(f"owner is bound to modal, not {kind}")
        self._token(TOKEN_SECRET_ENV)
        return self

    def transport(self) -> ModalTransport:
        """The one transport of the attempt in use; opened on first use, closed by ``release``."""
        if self._transport is None:
            token_id, token_secret = self._pair_values()
            self._transport = ModalTransport(DEPLOYMENT, token_id=token_id, token_secret=token_secret)
        return self._transport

    def release(self) -> None:
        """Close the attempt's client once its run, stop or fetch is over."""
        transport, self._transport = self._transport, None
        if transport is not None:
            transport.close()

    def close(self):
        self.closed = True


def _refusal_message(document: Any) -> str | None:
    """The message of a versioned worker refusal, or ``None`` when this is an ordinary result.

    ``modal_worker`` imports the Modal SDK, which the host may not install, so it is imported
    where a worker payload is read rather than when this pack is loaded.
    """
    from astrid.packs.cloud_tools import modal_worker

    return modal_worker.refusal_message(document)


def _publish(result: CallResult, destination: Path) -> dict[str, Any]:
    """Write the worker's result document into the host's staging directory."""
    try:
        document = json.loads(result.payload)
    except ValueError as exc:
        raise MachineRunError("worker result is not JSON") from exc
    refusal = _refusal_message(document)
    if refusal is not None:
        raise MachineRunError(refusal)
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


def ship_job(job: Any, deployment: Mapping[str, Any] | None = None) -> bytes:
    """The payload of one admitted job: its worker document with every input shipped by digest.

    The pinned deployment travels with the payload (Plan 146 DP-1), so the worker
    attests the image it really runs against before any GPU work or model load.
    """
    from astrid.packs.cloud_tools.modal_worker import ship_job as ship

    return ship(job, deployment=DEPLOYMENT if deployment is None else deployment)


def check_graph(transport: ModalTransport, deployment: Any, payload: bytes) -> str | None:
    """Run the CPU-only preflight before any GPU call; return the seal the deployment reported.

    A job that ships a ComfyUI graph has it checked against the deployment's
    sealed ``/object_info`` and Volume listing. A job that carries an admitted
    H3 build commitment is preflighted even without a graph, because its
    commitment may be bound only to the sealed projection digest the
    deployment reports from its own image manifest; a deployment that reports
    none is refused here, before the paid call.

    The check is a ``modal_worker.check_job`` call on the worker's own image,
    bounded by its own decoration: it cannot outlive ``CHECK_DEADLINE_SECONDS``,
    and at that deadline the host stops the call and its container rather than
    leave a check running unwatched.
    """
    from astrid.packs.cloud_tools import modal_worker
    from astrid.packs.cloud_tools.transport import _sdk

    try:
        graphs = modal_worker.envelope_graphs(payload)
    except modal_worker.GraphDecodeError as exc:
        raise MachineRunError(f"the job's shipped graph could not be read back: {exc}") from exc
    commitment = modal_worker.ships_build_commitment(payload)
    if not graphs and not commitment:
        return None
    sdk = _sdk()
    check = sdk.Function.from_name(deployment.app, modal_worker.CHECK_FUNCTION,
                                   environment_name=deployment.environment, client=transport._connect())
    shown = check.info(refresh=False).image_info.image_id
    if shown != DEPLOYMENT["image_id"]:
        raise MachineRunError(f"the CPU check {deployment.app}/{modal_worker.CHECK_FUNCTION} runs image "
                              f"{shown}, not the pinned {DEPLOYMENT['image_id']}")
    try:
        call = check.spawn(payload)
    except Exception as exc:  # noqa: BLE001 - an unreachable check never reaches the GPU
        raise MachineRunError(f"the CPU check of the job's graph could not start: {exc}") from exc
    try:
        report = json.loads(call.get(timeout=modal_worker.CHECK_DEADLINE_SECONDS))
    except Exception as exc:  # noqa: BLE001 - a failed, timed-out or unreachable check never reaches the GPU
        with suppress(Exception):
            call.cancel(terminate_containers=True)
        raise MachineRunError(f"the CPU check of the job's graph failed: {exc}") from exc
    refusal = _refusal_message(report)
    if refusal is not None:
        raise MachineRunError(refusal)
    if (not isinstance(report, dict) or not isinstance(report.get("problems"), list)
            or graphs and report.get("checked") is not True):
        raise MachineRunError("the CPU check returned no graph report")
    seal = modal_worker.report_seal(report)
    pinned_seal = DEPLOYMENT.get("object_info_sha256")
    if pinned_seal is not None and seal != pinned_seal:
        shown = f"sealed {seal}" if seal is not None else "reported no sealed projection digest"
        raise MachineRunError(
            f"the deployed worker {deployment.app}/{modal_worker.CHECK_FUNCTION} {shown}, not the "
            f"approved {pinned_seal}; redeploy the pinned worker, see {SKILL}")
    if commitment and seal is None:
        raise SealUnavailableError(
            f"the deployed worker {deployment.app}/{modal_worker.CHECK_FUNCTION} reported no sealed "
            f"projection digest for its image, so the job's build commitment cannot be bound to the "
            f"deployment; redeploy the pinned worker, see {SKILL}")
    refusals = report.get("refusals")
    if refusals:
        raise GraphRefused("the job's graph needs a node the deployment failed to import on the CPU: "
                           + "; ".join(f"{refusal.get('node')} -> {refusal['fixes'][0]['then_argv']}"
                                       for refusal in refusals
                                       if isinstance(refusal, dict) and refusal.get("fixes")))
    if report["problems"]:
        raise GraphRefused("the job's graph names what the deployment does not have: "
                           + "; ".join(map(str, report["problems"])))
    return seal


def wait_for_check(call: Any) -> Any:
    """Read a spawned CPU preflight within a finite client deadline.

    A crash-looping function never answers ``remote()``, so the host would wait on it forever and
    never reach its own refusal (MS3, 13 Dec 2026). The deadline is the host's, not the provider's.
    """
    from astrid.packs.cloud_tools import modal_worker

    try:
        return json.loads(call.get(timeout=modal_worker.CHECK_DEADLINE_S))
    except Exception as exc:  # noqa: BLE001 - a failed, unreachable or stalled check never reaches the GPU
        raise MachineRunError(
            f"the CPU check of the job's graph did not report within "
            f"{modal_worker.CHECK_DEADLINE_S}s: {exc}") from exc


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

    def submit(self, job, *, cancelled, before_paid_call=None):
        policy = job.policy
        job.require_attempt()
        # Before any approval read or provider call: no machine starts without its lifetime.
        lifetime = declared_lifetime(policy)
        reference = policy.get("approval_ref")
        if not isinstance(reference, str) or not reference.strip():
            raise ConsentMissingError(
                "the modal machine submits only against a host-approved paid call; "
                f"approve the request first, see {SKILL}")
        from astrid.core.generation.placement import (
            PRICE_CARD_FIELDS,
            PaidCallAboveApproval,
            PaidCallApproval,
            PaidCallUnpriced,
        )

        try:
            approval = PaidCallApproval.read(reference)
        except ValueError as exc:
            raise ApprovalStaleError(str(exc)) from exc
        # The one price path: the approval prices this call from the pin's operator-recorded
        # card beside the pack's own reference (Plan 146 F9), so the bound is
        # ``max(pinned, reference)``. A card edited under the runtime data root cannot slip
        # beneath the approved maximum, and a deployment the pack prices no reference for is
        # refused rather than trusted on the pinned card alone.
        profile = str(os.environ.get(DEPLOYMENT_PROFILE_ENV, "")).strip()
        try:
            approval.price_surface(
                profile=profile or "unpinned", gpu=str(DEPLOYMENT["gpu"]),
                source=f"the pinned deployment record ({DEPLOYMENT_PROFILE_ENV}={profile or 'unset'})",
                pinned_price_card={name: DEPLOYMENT[name] for name in PRICE_CARD_FIELDS},
                reference=deployment_pricing(DEPLOYMENT),
                max_run_seconds=float(DEPLOYMENT["max_run_seconds"]))
        except PaidCallAboveApproval as exc:
            raise CostOverageError(str(exc)) from exc
        except PaidCallUnpriced as exc:
            raise UnknownPriceError(str(exc)) from exc
        transport = self.adapter.transport()
        deployment = transport.resolve()
        # The provider stops the call at its own timeout and keeps no machine
        # beyond these limits; that is what holds when the client is gone.
        limits = provider_limits(transport, deployment)
        refusal = limits_refusal(limits, lifetime)
        if refusal is not None:
            raise (LifetimeTooShortError if limits.timeout_s > lifetime else ResidentDeploymentError)(refusal)
        refusal = gpu_refusal(limits.gpus, DEPLOYMENT["gpu"])
        if refusal is not None:
            raise GpuMismatchError(refusal)
        if cancelled():
            raise MachineRunCancelled("generation cancelled before submission")
        # Every input ships by its admitted digest; the CPU preflight then checks a graph and
        # reads the seal the deployment reports from its own image manifest. The pinned
        # deployment travels with the payload so the worker attests it before any GPU work.
        payload = ship_job(job, DEPLOYMENT)
        seal = check_graph(transport, deployment, payload)
        # Everything above this line refused offline. The deployment's seal stays in force
        # across the host's paid boundary, so an H3 build commitment proposed or checked there
        # binds what the deployment sealed, never this host's /astrid-baked. The boundary is
        # the one point where the call becomes paid, so it is crossed once, immediately before
        # the provider is entered.
        with deployment_seal_handoff(seal) if seal is not None else nullcontext():
            before_paid_call()
            try:
                request = CallRequest(job_id=f"{job.task_id}:{job.attempt_id}",
                                      target=f"{deployment.app}/{DEPLOYMENT['function']}@{deployment.environment}",
                                      payload=payload, timeout_seconds=float(DEPLOYMENT["max_run_seconds"]))
                return transport.submit(request, deployment=deployment).call_id
            except BaseException:
                self._release()
                raise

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


class ModalReaper:
    """The ``MachineReaper`` over the pinned deployment's calls.

    Modal tags no function call, so the tag is Astrid's own record: every
    spawn is recorded as a ``TaggedMachine`` (the call ID, the job ID of its
    ``CallRequest``, the declared lifetime and the spawn time). ``records``
    yields those records; a recorded call the provider reports terminal is no
    longer a machine and is not listed. Stop cancels the call and terminates
    its containers, and is confirmed by a terminal status.
    """

    def __init__(self, transport: ModalTransport, records):
        self._transport = transport
        self._records = records

    def list_tagged(self):
        return [machine for machine in self._records()
                if not self._transport.status(machine.id).is_terminal]

    def stop(self, machine):
        """Cancel the call, terminating its containers, and confirm the provider reported it.

        A cancel alone leaves the container running until its own timeout, so the
        stop is only done once the call is terminal; a call that already ended is
        reported untouched, without a second stop.
        """
        return self._transport.cancel(machine.id).is_terminal


class _Modal:
    """The ``modal`` entry. The host binds one owner, then one driver per attempt."""

    def binding(self, *, pack_roots, holds, credentials, environ):
        return _Owner(credentials)

    def quote_pin(self):
        return deployment_registry.quote_pin(expected_profile=_LOADED_PROFILE, expected_record=DEPLOYMENT)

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

    def submit(self, job, *, cancelled, before_paid_call=None):
        return self._driver().submit(job, cancelled=cancelled, before_paid_call=before_paid_call)

    def recover(self, attempt):
        return self._driver().recover(attempt)

    def poll(self, call_id):
        return self._driver().poll(call_id)

    def cancel(self, call_id):
        return self._driver().cancel(call_id)

    def fetch(self, call_id, destination):
        return self._driver().fetch(call_id, destination)

    def reaper(self, owner, records):
        """The reaper over the bound owner's Modal account (see ``ModalReaper``)."""
        return ModalReaper(owner.transport(), records)


MACHINE = _Modal()
