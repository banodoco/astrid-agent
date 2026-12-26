"""Plan 25 API2. Complete one managed service request through the C25-03 store.

A managed service request (fal image, WaveSpeed audio) is one approved remote
step. The host issues the approval into its private state; the request itself
runs in the action, which acknowledges the provider call ID durably *before*
it polls and accepts the terminal reply *once*. Nothing here submits twice,
and nothing here imports an asset the provider did not return.

The provider HTTP is unchanged: :func:`astrid.core.util.http.fal_submit` /
:func:`astrid.core.util.http.fal_poll` (and the WaveSpeed pair) do the transfer,
so the host's declared routes and credential scope still bound what may be
reached. This module only adds the durable acknowledgement between the two
halves, which is what makes a restart reattach instead of resubmitting.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Mapping

from astrid.core.execution.host_errors import HostError
from astrid.core.execution.machine_run import MachineRunError
from astrid.core.execution.remote_step import (
    RemoteStep,
    RemoteStepApproval,
    RemoteStepRefused,
    accept_reply,
    cancel_remote_step,
    submit_remote_step,
)
from astrid.core.foundation.hash import canonical_json_digest

#: One managed provider operation, as the action resolves it from the catalogue.
MANAGED_PROVIDERS = ("fal", "wavespeed")

#: The child environment variable a host uses to hand one action its bound step.
MANAGED_STEP_ENV = "ASTRID_MANAGED_STEP"


class ManagedServiceRefused(HostError):
    """The managed step differs from its host approval. Nothing was transferred."""


@dataclass(frozen=True)
class BoundStep:
    """One host-approved managed step, bound to the live journal for its own attempt."""

    step: RemoteStep
    journal: Any
    input_digests: Mapping[str, str]
    reference: str = ""

    def __post_init__(self) -> None:
        object.__setattr__(self, "input_digests", MappingProxyType(dict(self.input_digests)))
        if not self.reference:
            object.__setattr__(self, "reference", self.step.reference)


def bind_environment(environ: Mapping[str, str]) -> BoundStep | None:
    """Bind the host's managed step from the child environment, or ``None`` when unbound.

    The host writes one JSON document naming the approval record and the attempt
    it was admitted for. The action opens the host's journal for exactly that
    attempt, so a restart reattaches to the durable call ID instead of
    submitting again.
    """
    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal

    raw = environ.get(MANAGED_STEP_ENV)
    if not raw:
        return None
    try:
        config = json.loads(raw)
    except ValueError as exc:
        raise ManagedServiceRefused("managed step environment is not valid JSON") from exc
    if not isinstance(config, Mapping):
        raise ManagedServiceRefused("managed step environment must be an object")
    step = RemoteStep.bind(
        str(config.get("reference", "")),
        project_id=str(config.get("project_id", "")),
        task_id=str(config.get("task_id", "")),
        attempt_id=str(config.get("attempt_id", "")),
        fence=config.get("fence"),
    )
    journal = SQLiteMachineAttemptJournal(step.attempt, excluded_roots=())
    return BoundStep(step=step, journal=journal, input_digests=dict(config.get("input_digests") or {}))


@dataclass(frozen=True)
class ManagedProviderTransport:
    """The provider transport of one managed step. It carries no approval authority.

    ``submit_fn(outbound)`` performs exactly one provider POST and returns the
    accepted call ID. ``poll_fn(call_id)`` waits for that call and returns its
    terminal reply. ``recover_fn`` is the provider's authenticated lookup for an
    attempt whose POST acknowledgement was lost; a provider without one makes a
    lost acknowledgement explicitly uncertain instead of resubmitting.
    """

    provider: str
    operation: str
    submit_fn: Callable[[Mapping[str, Any]], str]
    poll_fn: Callable[[str], Mapping[str, Any]]
    recover_fn: Callable[[Any], str] | None = None
    cancel_fn: Callable[[str], None] | None = None

    def submit(self, outbound: Mapping[str, Any], *, cancelled) -> str:
        if cancelled():
            raise MachineRunError("managed step cancelled before the provider was entered")
        call_id = self.submit_fn(outbound)
        if not isinstance(call_id, str) or not call_id.strip():
            raise MachineRunError("provider did not acknowledge a call ID")
        return call_id

    def recover(self, attempt: Any) -> str:
        if self.recover_fn is None:
            raise LookupError("provider exposes no authenticated recovery for a lost acknowledgement")
        return self.recover_fn(attempt)

    def cancel(self, call_id: str) -> None:
        if self.cancel_fn is not None:
            self.cancel_fn(call_id)

    def poll(self, call_id: str) -> Mapping[str, Any]:
        return self.poll_fn(call_id)


def complete_step(
    step: RemoteStep,
    journal: Any,
    transport: ManagedProviderTransport,
    *,
    outbound: Mapping[str, Any],
    input_digests: Mapping[str, str],
    cancelled: Callable[[], bool] = lambda: False,
    on_claim: Callable[[str], None] | None = None,
) -> tuple[Mapping[str, Any], bool]:
    """Complete one managed step and return ``(terminal reply, first acceptance)``.

    The call ID is acknowledged durably before the first poll, so a restart
    reattaches to it instead of submitting again. Abandoning the wait
    (:func:`stop_wait`) leaves the durable record untouched; only
    :func:`confirm_cancel` reserves and confirms a stop. The terminal reply is
    accepted into the store exactly once: a replay reports ``False``, so a
    caller can tell a first completion from a resumed one.
    """
    call_id = submit_remote_step(
        step, journal, transport,
        outbound=outbound, input_digests=input_digests, cancelled=cancelled, on_claim=on_claim,
    )
    result = transport.poll(call_id)
    reply = {"id": call_id, "result": dict(result)}
    first = accept_reply(step, journal, call_id, reply)
    return reply, first


def stop_wait(call_id: str) -> None:
    """Stop waiting for a call without claiming it was cancelled at the provider.

    Stopping the wait leaves the durable record untouched: the provider call
    still exists and a later attempt reattaches to the same ID. This is
    deliberately *not* cancellation, which only :func:`confirm_cancel` may
    reserve and confirm; nothing is sent, so the admitted call ID is all it
    needs.
    """
    if not isinstance(call_id, str) or not call_id.strip():
        raise ManagedServiceRefused("a stopped wait still requires the admitted call ID")


def confirm_cancel(
    step: RemoteStep,
    journal: Any,
    transport: ManagedProviderTransport,
    call_id: str,
) -> None:
    """Reserve the stop durably, confirm it with the provider, then fence later replies."""
    cancel_remote_step(step, journal, transport, call_id)


# ---------------------------------------------------------------------------
# Host-side approval issuance
# ---------------------------------------------------------------------------


def approval_directory() -> Path:
    """The owner-private directory holding every host approval record."""
    from astrid.sdk.storage_root import resolve_machine_attempt_directory

    return resolve_machine_attempt_directory()


def _private_write(path: Path, document: Mapping[str, Any]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w") as stream:
        json.dump(dict(document), stream, sort_keys=True, separators=(",", ":"))
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def issue_for_request(
    *,
    inputs: Mapping[str, Any],
    identity: Mapping[str, Any],
    account_id: str = "managed",
    now: Callable[[], float] | None = None,
    approval_ttl_s: int = 1800,
    storage_ttl_s: int = 86_400,
) -> dict[str, str]:
    """Issue one managed step for a request and return the child environment fragment.

    Only the host calls this. It binds the selected managed backend, its exact
    declared outbound fields, its inputs and a conservative cost to the host's
    live project, task, attempt and fence. An unmanaged selection, an unsupported
    operation, an unbound reference or an unknown price refuses here, before any
    provider contact, and returns no environment.
    """
    from astrid.core.generation.backends.registry import backend_operation_policy
    from astrid.core.model_catalog.registry import ModelRegistry

    execution = inputs.get("execution")
    model, mode = inputs.get("model"), inputs.get("mode")
    if not isinstance(execution, str) or not isinstance(model, str) or not isinstance(mode, str):
        return {}
    policy = backend_operation_policy(execution)
    if policy is None:
        return {}
    entry, mode_spec = ModelRegistry.load_default().get_by_mode(model, mode)
    if execution == "cloud":
        from astrid.core.generation.backends import fal as fal_module
        endpoint, outbound = fal_module.declared_request(entry, mode, dict(inputs))
    elif execution == "wavespeed":
        from astrid.core.generation.backends import wavespeed as wavespeed_module
        endpoint, outbound = wavespeed_module.declared_request(entry, mode, dict(inputs))
    else:
        raise ManagedServiceRefused(f"managed execution {execution!r} has no declared-request builder")

    backend_spec = mode_spec.backends[execution]
    price = getattr(backend_spec, "price", None)
    count = inputs.get("count")
    units = count if isinstance(count, int) and count > 0 else 1
    if price is None or not isinstance(price.usd, (int, float)) or price.usd <= 0:
        raise ManagedServiceRefused(
            f"managed operation {model}@{mode} on {execution!r} has no known price; refusing before transfer"
        )
    operation_micros = int(round(float(price.usd) * 1_000_000)) * units
    clock = now or time.time
    issued = int(clock())
    approval = RemoteStepApproval(
        account_id=account_id,
        project_id=str(identity["project_id"]),
        task_id=str(identity["task_id"]),
        attempt_id=str(identity["attempt_id"]),
        fence=identity["fence"],
        provider=policy.provider,
        operation=f"{model}.{mode}",
        input_digests={
            "model": canonical_json_digest(model),
            "mode": canonical_json_digest(mode),
            "endpoint": canonical_json_digest(endpoint),
            "request": canonical_json_digest(outbound),
        },
        outbound=outbound,
        operation_usd_micros=operation_micros,
        storage_usd_micros=0,
        transfer_usd_micros=0,
        max_usd_micros=operation_micros + max(1000, operation_micros // 10),
        expires_at=issued + approval_ttl_s,
        storage_expires_at=issued + storage_ttl_s,
    )
    reference = issue_approval(approval)
    return {
        MANAGED_STEP_ENV: json.dumps({
            "reference": reference,
            "project_id": approval.project_id,
            "task_id": approval.task_id,
            "attempt_id": approval.attempt_id,
            "fence": approval.fence,
            "input_digests": dict(approval.input_digests),
        }, sort_keys=True, separators=(",", ":")),
    }


def issue_approval(approval: RemoteStepApproval) -> str:
    """Write one host approval into private state and return its reference digest.

    Only the host calls this. The record is written once: a second issuance for
    the same digest is the same approval, never a fresh budget.
    """
    directory = approval_directory()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    reference = approval.reference
    account = directory / f"{approval.provider}.account.json"
    if not account.exists():
        _private_write(account, {"account_id": approval.account_id})
    record = directory / f"{reference}.step.json"
    if not record.exists():
        _private_write(record, approval.document())
    elif canonical_json_digest(json.loads(record.read_text())) != reference:
        raise ManagedServiceRefused("the stored approval record does not match its reference")
    return reference


__all__ = [
    "MANAGED_PROVIDERS",
    "ManagedProviderTransport",
    "ManagedServiceRefused",
    "RemoteStepRefused",
    "approval_directory",
    "complete_step",
    "confirm_cancel",
    "issue_approval",
    "stop_wait",
]
