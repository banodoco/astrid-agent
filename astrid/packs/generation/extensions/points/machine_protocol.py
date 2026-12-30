"""The generation.machine entry and host boundary (Plan 32 R18-1).

API 1 admits the original six driver calls. It declares no paid or lease
capabilities. Its existing host path additionally needs a cancellable driver,
for_host(adapter, *, begin, done) and describe(lease).

API 2 declares lifecycle (retained or per_call) and paid in the manifest.
The admitted entry supplies validate_policy(policy), binding(*, pack_roots,
holds, credentials, environ) and for_host. Validation and construction are
local, with no transfer, credential lookup, acquisition or spend. The host
checks source provenance before activation and scopes the owner to the pinned
contribution. A cost declaration never grants consent. The host checks approval,
retains owners and publishes. Owners implement get(*, kind, engine, preferences,
job) and close(). Retained owners also observe(), begin(lease, cancel) and done(lease).

Retained drivers claim(job, *, cancelled), describe(lease), start(lease, job,
*, cancelled), poll(run), cancel(run), fetch(run, destination) and finally
release(lease, warm). The owner enforces paid limits and verified reuse.
API 2 cancel(run) confirms a verified stop with True or a receipt mapping
whose id matches the run's nonempty job_id string and whose state is
cancelled or exited. Otherwise cancellation fails and release runs cold.
API 1 keeps its convention of raising on failure.

For one per-call job the host supplies its trusted attempt to the adapter,
which calls the provider's for_host(adapter). Only the host's durable intent
winner may submit(job, *, cancelled, before_paid_call). ``cancelled`` is a
read-only stop flag, never a place for host side effects. ``before_paid_call``
is the host's one paid boundary and must run immediately before the provider is
entered, so a refusal before it stays a refusal. Return one durable call ID. On
uncertain transport recover(attempt) by authenticated lookup of the same scoped
attempt, never by resubmission. Use describe, poll, cancel and fetch with that
call ID. Confirm cancellation explicitly. Fetch into staging for host
verification. A paid policy carries its one bound on the call's lifetime as
``max_lifetime_s``. There are no lease operations or warm finalizers for this
lifecycle.

Both drivers may expose failure_recorder(job, machine_of, timing) for a
post-settlement callback. Local and attached placements remain built in.
No machine runs forever, on any provider (Plan 133 M6). A job declares
``max_lifetime_s`` in its machine policy. A provider that implements this
declares the key in its policy and refuses a job without a positive finite
value before any provider call (``declared_lifetime``). The provider stops the
machine itself at or before that lifetime, without the client, and tags every
machine it starts with its job and lifetime (``machine_tag``). Each provider
implements ``MachineReaper`` over its own resources: it lists its live tagged
machines and stops one. The host is to call ``reap`` at Runtime start and every
ten minutes while a machine job exists; ``reap`` stops the tagged machines no
live job owns or that outlived their lifetime plus a grace period, never an
untagged or foreign machine, and leaves a receipt per stop.

A complete v3 example pack (``example_cloud`` with one per-call and one
retained contribution) is documented in ``docs/packs/creating-packs.md``
under "Generation machines". Its driver is the contract in miniature:
``binding`` returns the admitted owner (``get`` reads only the scoped
``<KIND>_KEY`` credential), per-call ``validate_policy`` refuses machine,
lease, keep-warm and idle options at the policy top level and inside any
``policy`` or ``preferences`` sub-mapping, and refuses the lease of a
separate ``execution_request.lifecycle`` (``validate_policy(policy,
lifecycle=...)``), retained policies accept those
lease options, per-call ``submit`` reads ``cancelled`` and crosses the host's
``before_paid_call`` immediately before its provider call, and per-call
``recover`` returns the durable call ID recorded for the admitted attempt
without resubmitting. Each driver's ``describe``
supplies the machine record's real ``id``, ``placement`` (its kind) and
``machine`` (its ``<pack>.<kind>`` contribution ID), for the call ID on
per-call and for the lease ID on retained. The example is replayed as a
fixture by ``tests/core/extensions/test_generation_machine_point.py`` (which
pins the ``example_cloud.burst`` and ``example_cloud.rented`` references for
its consumers) and driven through the real facade and host by
``tests/integrations/test_machine_provider_contract_cpu.py``.
"""

from __future__ import annotations

import inspect
import math
import re
from collections.abc import Iterable
from copy import deepcopy
from functools import partial
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol, runtime_checkable

from astrid.core.execution.machine_run import (
    MachineAttempt,
    MachineJob,
    MachineLifetimeUndeclared,
    MachineRunCancelled,
    MachineRunError,
)
from astrid.core.extensions.model import Contribution

_LEASE_OPTIONS = frozenset({
    "machine", "machine_id", "lease", "lease_id", "keep", "keep_warm", "warm",
    "idle_timeout_s", "idle_timeout_seconds", "requested_idle_timeout_s",
    "idle_seconds", "requested_idle_seconds", "until_release", "fresh_claim",
})
_COMMON = frozenset({"describe", "poll", "cancel", "fetch", "failure_recorder", "entry_refusal"})
_RETAINED = frozenset({"claim", "start", "release", "defer_cleanup", "release_after_storage_refusal"})
_LEASE_MODES = frozenset({"keep_warm", "leave_running", "reuse_or_start_owned"})

#: The one declaration that bounds a paid call's lifetime, in seconds, carried in
#: the job's machine policy. Additive: a provider that implements it declares the key.
MAX_LIFETIME_S = "max_lifetime_s"
#: What a paid call gets when neither the request nor the machine declares one.
DEFAULT_MAX_LIFETIME_S = 600.0


def lease_requested(lifecycle: Any) -> bool:
    """Whether a normalized execution lifecycle asks to keep a machine warm.

    ``terminate`` and an absent lifecycle keep nothing. ``keep_warm``,
    ``leave_running``, ``reuse_or_start_owned`` and any idle timeout need a
    lease, which only a retained machine or a local engine can honor.
    """
    if not isinstance(lifecycle, Mapping):
        return False
    mode = lifecycle.get("mode")
    return (isinstance(mode, str) and mode in _LEASE_MODES) or lifecycle.get("idle_timeout_seconds") is not None


def _is_not_synchronous(method: Any) -> bool:
    """Whether calling ``method`` would produce a coroutine or generator.

    ``inspect`` flags routines directly, but a callable instance hides its
    implementation behind its bound ``__call__`` and a ``partial`` hides it
    behind ``.func``, so follow both to the underlying implementation.
    """
    current = method
    for _ in range(8):
        if (inspect.iscoroutinefunction(current) or inspect.isgeneratorfunction(current)
                or inspect.isasyncgenfunction(current)):
            return True
        if isinstance(current, partial):
            current = current.func
            continue
        if inspect.isroutine(current) or inspect.isclass(current):
            return False
        call = getattr(current, "__call__", None)
        if call is None or call is current or inspect.ismethodwrapper(call):
            return False
        current = call
    return False


def _require(obj: Any, name: str, *args: str, keywords: tuple[str, ...] = (),
             forwarding: bool = False) -> None:
    """Check the actual synchronous call shape, including explicit control parameters.

    With ``forwarding``, a *args/**kwargs wrapper that binds the expected
    call is also accepted for the positional arguments, as long as every
    explicit positional parameter keeps its expected name and position.
    Reversed explicit parameters still fail this check. Every control
    keyword must bind directly to its named parameter, never only to
    **kwargs through a variadic or positional-only namesake.
    """
    method = getattr(obj, name, None)
    if not callable(method) or _is_not_synchronous(method):
        raise TypeError(f"requires a synchronous callable {name}()")
    expected = f"{name}() must accept ({', '.join((*args, *keywords))})"
    signature = None
    try:
        signature = inspect.signature(method)
        signature.bind(**{key: key for key in (*args, *keywords)})
        bound = signature.bind(*args, **{key: key for key in keywords})
        # Binding alone accepts reversed arguments or **kwargs swallowing cancellation.
        if any(bound.arguments.get(key) != key for key in (*args, *keywords)):
            raise TypeError
        return
    except (TypeError, ValueError):
        if not forwarding:
            raise TypeError(expected) from None
    try:
        if signature is None:
            signature = inspect.signature(method)
        bound = signature.bind(*args, **{key: key for key in keywords})
    except (TypeError, ValueError):
        raise TypeError(expected) from None
    # A keyword swallowed by **kwargs (a *cancelled or positional-only
    # namesake) never reaches its named parameter, so it stays unbound here.
    if any(bound.arguments.get(key) != key for key in keywords):
        raise TypeError(expected) from None
    explicit = [parameter.name for parameter in signature.parameters.values()
                if parameter.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                      inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    for index, key in enumerate(args):
        if index < len(explicit) and explicit[index] != key:
            raise TypeError(expected) from None


def _check_host_callback(name: str, callback: Any) -> None:
    """Check the one-lease call the host callbacks actually receive.

    Drivers invoke ``begin(lease)`` and ``done(lease)`` positionally, after
    a lease is acquired, so a synchronous callback that binds one positional
    argument must be proven here, before any acquisition.
    """
    if _is_not_synchronous(callback):
        raise MachineRunError(
            f"machine host requires a synchronous one-lease {name} callback: {name}(lease)")
    try:
        inspect.signature(callback).bind(object())
    except (TypeError, ValueError):
        raise MachineRunError(
            f"machine host requires a synchronous one-lease {name} callback: {name}(lease)") from None


def _check_driver(obj: Any, lifecycle: str | None, *, live: bool = False) -> None:
    per_call = lifecycle == "per_call"
    handle = "call_id" if per_call else "run"
    # API 1 (no declared lifecycle) keeps its original driver shapes, including
    # a *args/**kwargs forwarding wrapper for the six driver operations.
    # API 2 drivers, and the API 1 host controls (describe and an explicit
    # cancelled on claim/start), keep the strict explicit check.
    legacy = lifecycle is None
    for method in ("poll", "cancel"):
        _require(obj, method, handle, forwarding=legacy)
    _require(obj, "fetch", handle, "destination", forwarding=legacy)
    if lifecycle is not None or live:
        _require(obj, "describe", "call_id" if per_call else "lease")
    if per_call:
        # Every API 2 per-call driver declares the host's one paid boundary,
        # so it can never treat a cancellation read as its entry into transport.
        _require(obj, "submit", "job", keywords=("cancelled", "before_paid_call"))
        _require(obj, "recover", "attempt")
        return
    for name, args in (("claim", ("job",)), ("start", ("lease", "job"))):
        if not legacy:
            _require(obj, name, *args, keywords=("cancelled",))
            continue
        method = getattr(obj, name, None)
        parameters: Mapping[str, Any] = {}
        if callable(method):
            try:
                parameters = inspect.signature(method).parameters
            except (TypeError, ValueError):
                parameters = {}
        if "cancelled" not in parameters:
            if live:
                raise TypeError(
                    f"{name}() must accept ({', '.join((*args, 'cancelled'))})")
            _require(obj, name, *args, forwarding=True)
            continue
        _require(obj, name, *args, keywords=("cancelled",), forwarding=True)
    _require(obj, "release", "lease", "warm", forwarding=legacy)
    parameters = inspect.signature(obj.release).parameters
    if "failure" in parameters:
        details = ("failure", "stage") if "stage" in parameters else ("failure",)
        _require(obj, "release", "lease", "warm", keywords=details, forwarding=legacy)


@dataclass(frozen=True)
class Machine:
    """Point-local view of an entry. Never annotate a shared provider singleton."""

    contribution: Contribution | None
    _entry: Any = field(repr=False)
    lifecycle: str | None = None
    paid: bool | None = None
    _bound: Any = field(default=None, repr=False)
    _attempt: MachineAttempt | None = field(default=None, repr=False)

    @classmethod
    def _adapt(cls, obj: Any, contribution: Contribution | None) -> Machine:
        if contribution is not None:
            # Machine fields are scalars. Keep the cached declarations independent of callers.
            contribution = replace(contribution, fields=MappingProxyType(dict(contribution.fields)))
        # Direct, manifest-free protocol probes check only the legacy driver.
        if contribution is None or contribution.api == 1:
            if contribution is not None and contribution.fields:
                raise ValueError("API 1 cannot declare API 2 machine capabilities")
            _check_driver(obj, None)
            return cls(contribution, obj)

        lifecycle = contribution.fields.get("lifecycle")
        paid = contribution.fields.get("paid")
        if contribution.api != 2 or lifecycle not in ("retained", "per_call") or type(paid) is not bool:
            raise ValueError("API 2 requires lifecycle and a boolean paid declaration")
        _require(obj, "binding", keywords=("pack_roots", "holds", "credentials", "environ"))
        _require(obj, "validate_policy", "policy")
        hooks = ("begin", "done") if lifecycle == "retained" else ()
        _require(obj, "for_host", "adapter", keywords=hooks)
        _check_driver(obj, lifecycle)
        adapter = _PerCall if lifecycle == "per_call" else _Retained
        return adapter(contribution, obj, lifecycle, paid)

    def __getattr__(self, name: str) -> Any:
        # A v1 object may happen to have v2-looking methods, or vice versa.
        # Only expose operations belonging to the selected contract.
        if name not in _COMMON and (self.lifecycle == "per_call" or name not in _RETAINED):
            raise AttributeError(name)
        if self._bound is not None:
            return getattr(self._bound, name)
        # Only the legacy driver and local shipping preflight use the raw entry.
        # For per-call drivers, for_host also requires the admitted attempt.
        if self.lifecycle is not None and name != "entry_refusal":
            raise MachineRunError(f"{self.lifecycle} {name} requires host binding")
        return getattr(self._entry, name)

    def quote_review(self) -> dict[str, Any] | None:
        """An optional per-call local pin review, with no host or transport binding.

        A provider may supply facts, never an executable command. Only the
        contributing pack's read-only status check can be offered.
        """
        if self.lifecycle != "per_call" or not self.paid or self.contribution is None:
            return None
        read_pin = getattr(self._entry, "quote_pin", None)
        if read_pin is None:
            return None
        pin = read_pin()
        if (not isinstance(pin, dict) or not isinstance(pin.get("profile"), str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", pin["profile"])
                or not isinstance(pin.get("quote_pin"), str)
                or not re.fullmatch(r"[a-f0-9]{64}", pin["quote_pin"])):
            raise ValueError("the deployment has no valid quote pin")
        # The status check selects the profile from the environment and only compares
        # ``--profile``, so a shell without that export refuses the check. The export
        # the command depends on therefore travels with the command.
        raw_export = pin.get("env")
        export = ({name: value for name, value in raw_export.items()
                   if isinstance(name, str) and name and isinstance(value, str) and value}
                  if isinstance(raw_export, Mapping) else {})
        step = "Review the local deployment pin and both prices offline; no provider is opened."
        if export:
            step += (" Run it with "
                     + " ".join(f"{name}={value}" for name, value in sorted(export.items()))
                     + " exported: the status check selects the profile from that environment and only "
                       "compares --profile, so the flag alone is refused.")
        return {"id": f"review-{self.contribution.key}-price", "who": "human", "scope": "read_only",
                "instruction": {"step": step,
                                "then_argv": ["astrid", self.contribution.pack, "status",
                                              "--profile", pin["profile"], "--quote-pin",
                                              pin["quote_pin"], "--json"]},
                "details": {"pin": deepcopy(pin), "export": export, "action": (
                    "Review the local deployment pin and both prices. Give the operator the "
                    "provider_binding, request_sha256 and project_id for a separate PaidCallApproval.")}}

    def validate_policy(self, policy: Mapping[str, Any], *,
                        lifecycle: Mapping[str, Any] | None = None) -> None:
        """Check the destination and its requested lifecycle before any owner or provider is acquired."""
        if self.lifecycle is None or self.contribution is None:
            raise MachineRunError("API 1 has no declared machine policy")
        if not isinstance(policy, Mapping) or policy.get("kind") != self.contribution.key:
            raise MachineRunError("machine policy differs from the selected contribution")
        if self.lifecycle == "per_call":
            for options in (policy, policy.get("policy", {}), policy.get("preferences", {})):
                if isinstance(options, Mapping) and _LEASE_OPTIONS.intersection(options):
                    raise MachineRunError("per-call machines refuse lease, keep-warm and idle options")
            if lease_requested(lifecycle):
                raise MachineRunError(
                    "per-call machines refuse the lease, keep-warm and idle options of execution_request.lifecycle")
            if self.paid:
                # The host bounds every paid call by one declared lifetime, and
                # that declaration is part of what it approved. Refuse a
                # malformed one here rather than at the transport boundary. An
                # omitted bound is not filled in here: the SDK writes the
                # default into every per-call policy, and a provider that
                # implements the lifetime refuses at submit a job that declares none.
                if policy.get(MAX_LIFETIME_S) is not None:
                    declared_lifetime(policy)
        # A validator can refuse, but cannot rewrite host approvals or select a fallback.
        if self._entry.validate_policy(deepcopy(dict(policy))) is not None:
            raise MachineRunError("validate_policy must raise on refusal and return None on success")

    def binding(self, *, pack_roots: Any, holds: Any, credentials: Any, environ: Any) -> Any:
        """Construct only this admitted entry's host owner, never one selected by folder name."""
        if self.lifecycle is None:
            raise MachineRunError("API 1 has no declared provider binding")
        owner = self._entry.binding(
            pack_roots=pack_roots, holds=holds, credentials=credentials, environ=environ
        )
        try:
            _require(owner, "get", keywords=("kind", "engine", "preferences", "job"))
            _require(owner, "close")
            if self.lifecycle == "retained":
                _require(owner, "observe")
                _require(owner, "begin", "lease", "cancel")
                _require(owner, "done", "lease")
        except TypeError as exc:
            raise MachineRunError(f"invalid provider binding: {exc}") from None
        return owner

    def for_host(self, adapter: Any, *, begin: Any = None, done: Any = None,
                 attempt: MachineAttempt | None = None) -> Machine:
        """Check both the unconfigured and returned driver before acquisition."""
        hooks = {}
        if self.lifecycle != "per_call":
            if not callable(begin) or not callable(done):
                raise MachineRunError("machine host requires begin and done callbacks")
            _check_host_callback("begin", begin)
            _check_host_callback("done", done)
            hooks = {"begin": begin, "done": done}
        elif begin is not None or done is not None:
            raise MachineRunError("per-call machines do not accept lease callbacks")
        elif not isinstance(attempt, MachineAttempt):
            raise MachineRunError("per-call host requires its admitted attempt")
        try:
            if self.lifecycle is None:
                _require(self._entry, "for_host", "adapter", keywords=("begin", "done"))
                _check_driver(self._entry, None, live=True)
            driver = self._entry.for_host(adapter, **hooks)
            _check_driver(driver, self.lifecycle, live=True)
        except TypeError as exc:
            raise MachineRunError(f"invalid machine host controls: {exc}") from None
        return replace(self, _bound=driver, _attempt=attempt)


class _Retained(Machine):
    def _check_job(self, operation: str, job: MachineJob, cancelled: Callable[[], bool] | None) -> None:
        if self._bound is None or not callable(cancelled):
            raise MachineRunError(f"retained {operation} requires host binding and cancellation")
        self.validate_policy(job.policy)
        if cancelled():
            raise MachineRunCancelled(f"generation cancelled before {operation}")

    def claim(self, job: MachineJob, *, cancelled: Callable[[], bool]) -> Any:
        self._check_job("claim", job, cancelled)
        return self._bound.claim(job, cancelled=cancelled)

    def start(self, lease: Any, job: MachineJob, *, cancelled: Callable[[], bool] | None = None) -> Any:
        self._check_job("start", job, cancelled)
        return self._bound.start(lease, job, cancelled=cancelled)

    def cancel(self, run: Any) -> bool | Mapping[str, Any]:
        if self._bound is None:
            raise MachineRunError("retained cancel requires host binding")
        if isinstance(run, Mapping) and "job_id" in run:
            job_id = run["job_id"]
        else:
            job_id = getattr(run, "job_id", None)
        reply = self._bound.cancel(run)
        if reply is True:
            return True
        if (isinstance(reply, Mapping) and isinstance(job_id, str) and job_id.strip()
                and reply.get("id") == job_id and reply.get("state") in ("cancelled", "exited")):
            return reply
        raise MachineRunError("retained cancellation was not confirmed")


class _PerCall(Machine):
    """Recovery and submission share identity. Only the host journal authorizes a submit."""

    def submit(self, job: MachineJob, *, cancelled: Callable[[], bool],
               before_paid_call: Callable[[], None] | None = None) -> str:
        if self._bound is None or not callable(cancelled):
            raise MachineRunError("per-call submission requires host binding and cancellation")
        if job.require_attempt() != self._attempt:
            raise MachineRunError("submission differs from the admitted attempt")
        self.validate_policy(job.policy)
        if self.paid and not callable(before_paid_call):
            raise MachineRunError("paid per-call submission requires the host's before_paid_call boundary")
        # ``cancelled`` is only read here: the driver crosses the paid boundary
        # itself, right before it enters the provider, so a refusal that never
        # reached transport can never be reported as an uncertain call.
        if cancelled():
            raise MachineRunCancelled("generation cancelled before submission")
        call_id = self._bound.submit(job, cancelled=cancelled, before_paid_call=before_paid_call)
        if not isinstance(call_id, str) or not call_id.strip():
            raise MachineRunError("submission uncertain: missing durable call ID")
        return call_id

    def recover(self, attempt: MachineAttempt) -> str:
        if self._bound is None or attempt != self._attempt:
            raise MachineRunError("recovery requires the host's admitted attempt")
        call_id = self._bound.recover(attempt)
        if not isinstance(call_id, str) or not call_id.strip():
            raise MachineRunError("submission uncertain: no authenticated call ID for the attempt")
        return call_id

    def cancel(self, call_id: str) -> None:
        if self._bound is None or self._bound.cancel(call_id) is not True:
            raise MachineRunError("per-call cancellation was not confirmed")


# --- Machine lifetime and the reaper (Plan 133 M6) ---------------------------#

#: Seconds a tagged machine may outlive its declared lifetime before ``reap`` stops it.
DEFAULT_REAP_GRACE_S = 60.0
#: Every machine a job starts carries ``v1:<max_lifetime_s>:<job_id>`` — the exact format
#: ``runpod_lifecycle.machine_tag`` writes and parses, so a reaper reads back what we wrote.
_TAG_PREFIX = "v1:"


def declared_lifetime(policy: Mapping[str, Any]) -> float:
    """Return the job's declared machine lifetime in seconds, or refuse before any provider call.

    ``max_lifetime_s`` travels inside the job policy, so it is covered by the
    worker digest and by the request the host approves. A malformed declaration
    is a refusal, never a silent fallback to the default.
    """
    seconds = policy.get(MAX_LIFETIME_S) if isinstance(policy, Mapping) else None
    if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not math.isfinite(seconds) or seconds <= 0):
        raise MachineLifetimeUndeclared(
            f"the job declares no positive finite {MAX_LIFETIME_S}; no machine starts without a lifetime")
    return float(seconds)


def machine_tag(job_id: str, max_lifetime_s: float) -> str:
    """The tag every machine a job starts carries: its job identity and declared lifetime."""
    lifetime = declared_lifetime({MAX_LIFETIME_S: max_lifetime_s})
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("machine tag needs the job identity")
    return f"{_TAG_PREFIX}{int(lifetime)}:{job_id}"


def parse_machine_tag(tag: object) -> tuple[str, float] | None:
    """Return ``(job_id, max_lifetime_s)`` from a tag ``machine_tag`` wrote, else ``None``.

    ``None`` covers every other value: an untagged resource and a tag of another
    scheme or version (foreign) are alike never Astrid's to stop.
    """
    if not isinstance(tag, str) or not tag.startswith(_TAG_PREFIX):
        return None
    lifetime, sep, job_id = tag[len(_TAG_PREFIX):].partition(":")
    if not sep or not lifetime.isdigit() or lifetime[0] == "0" or not job_id.strip():
        return None
    try:
        seconds = declared_lifetime({MAX_LIFETIME_S: float(lifetime)})
    except (MachineLifetimeUndeclared, ValueError):
        return None
    return job_id, seconds


@dataclass(frozen=True)
class TaggedMachine:
    """One live machine a job started: the provider's ID, its job, lifetime and start time."""

    id: str
    job_id: str
    max_lifetime_s: float
    #: Epoch seconds on the clock ``reap`` is given.
    started_at: float


@dataclass(frozen=True)
class ReapReceipt:
    """What one stop did."""

    machine: TaggedMachine
    reason: str  # "unowned" or "overdue"
    #: The provider confirmed the machine is stopped.
    stopped: bool


@runtime_checkable
class MachineReaper(Protocol):
    """The one reaper surface each provider implements over its own resources."""

    def list_tagged(self) -> Iterable[TaggedMachine]:
        """The provider's live machines carrying an Astrid ``machine_tag``, and no others."""
        ...

    def stop(self, machine: TaggedMachine) -> bool:
        """Stop one tagged machine; True only once the provider confirms it stopped."""
        ...


def reap(reaper: MachineReaper, *, live: Iterable[str], now: float,
         grace_s: float = DEFAULT_REAP_GRACE_S) -> list[ReapReceipt]:
    """Stop the tagged machines no live job owns or that are past their lifetime plus ``grace_s``.

    ``live`` holds the identities of the jobs alive now. ``now`` is the epoch
    seconds of the same clock as ``TaggedMachine.started_at``. Only what
    ``list_tagged`` returns is ever stopped, so an untagged or foreign machine
    is never touched. Each stop leaves one receipt, including a failed one.
    """
    if not math.isfinite(grace_s) or grace_s < 0:
        raise ValueError("reap grace must be a finite, non-negative number of seconds")
    owned = set(live)
    receipts = []
    for machine in reaper.list_tagged():
        unowned = machine.job_id not in owned
        overdue = now >= machine.started_at + machine.max_lifetime_s + grace_s
        if not unowned and not overdue:
            continue
        receipts.append(ReapReceipt(machine, "unowned" if unowned else "overdue", reaper.stop(machine)))
    return receipts
