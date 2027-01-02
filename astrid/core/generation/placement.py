"""The one placement value a generation carries: where it runs, and how long that stays warm.

``Placement`` is frozen and validated. It is resolved once, request -> user
default -> built-in, by :func:`resolve_placement`, and then travels down as task
data; nothing below re-infers it. The user default is the ``placement`` key of the
user's generation settings document in the Runtime (``settings``); ``path`` names an old
VibeComfy TOML whose ``[placement]`` is imported into that document once. A machine kind is ``local``, ``attached`` or the key of a
``generation.machine`` contribution, validated against the registry rather than a
closed enum. Only retained providers can accept a machine selector or a warm hold.
"""
from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, fields
from pathlib import Path
from time import time
from typing import Any

from astrid.core.contracts.errors import AstridError
from astrid.core.execution.warm_hold import DEFAULT_IDLE_SECONDS
from astrid.core.foundation.hash import canonical_json_digest, validate_digest

BUILTIN_KINDS = ("local", "attached")
MACHINE_POINT = "generation.machine"
# Compatibility hint for offline listing only. Never used to admit a request.
_PROVIDER_FALLBACK = ("runpod",)

LiveLeases = Callable[[str], list[Mapping[str, Any]]]


def _refuse(message: str, *, field_name: str = "placement", options: Any = (), fix: str | None = None) -> AstridError:
    return AstridError(message, code="placement_invalid", field=field_name, valid_options=options, fix=fix)


def _unknown_keys(raw: Mapping[str, Any], allowed: set[str], what: str) -> None:
    extra = sorted(set(raw) - allowed)
    if extra:
        raise _refuse(f"unknown {what} key(s): {', '.join(map(str, extra))}; allowed: {', '.join(sorted(allowed))}",
                      options=sorted(allowed))


@dataclass(frozen=True, init=False)
class PlacementPolicy:
    idle_timeout_s: float = float(DEFAULT_IDLE_SECONDS)
    gpu_types: tuple[str, ...] = ()
    #: The bound one paid call may run for. None leaves the machine's declaration.
    max_lifetime_s: float | None = None
    requested_idle_timeout_s: float | None = field(default=None, init=False, compare=False, repr=False)
    requested_max_lifetime_s: float | None = field(default=None, init=False, compare=False, repr=False)

    def __init__(self, idle_timeout_s: float | None = None, gpu_types: tuple[str, ...] = (),
                 max_lifetime_s: float | None = None) -> None:
        object.__setattr__(self, "idle_timeout_s", float(DEFAULT_IDLE_SECONDS) if idle_timeout_s is None else idle_timeout_s)
        object.__setattr__(self, "gpu_types", gpu_types)
        object.__setattr__(self, "max_lifetime_s", max_lifetime_s)
        object.__setattr__(self, "requested_idle_timeout_s", idle_timeout_s)
        object.__setattr__(self, "requested_max_lifetime_s", max_lifetime_s)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "PlacementPolicy":
        raw = {} if raw is None else raw
        if not isinstance(raw, Mapping):
            raise _refuse("placement policy must be a table", field_name="policy")
        _unknown_keys(raw, {item.name for item in fields(cls) if item.init}, "placement policy")
        idle = raw.get("idle_timeout_s", cls.idle_timeout_s)
        if isinstance(idle, bool) or not isinstance(idle, (int, float)) or not math.isfinite(idle) or idle < 0:
            raise _refuse("idle_timeout_s must be a finite non-negative number", field_name="policy.idle_timeout_s")
        lifetime = raw.get("max_lifetime_s")
        if lifetime is not None and (isinstance(lifetime, bool) or not isinstance(lifetime, (int, float))
                                     or not math.isfinite(lifetime) or lifetime <= 0):
            raise _refuse("max_lifetime_s must be a finite positive number of seconds",
                          field_name="policy.max_lifetime_s")
        gpus = raw.get("gpu_types", ())
        if isinstance(gpus, str) or not all(isinstance(item, str) and item for item in gpus):
            raise _refuse("gpu_types must be a list of GPU type names", field_name="policy.gpu_types")
        return cls(float(idle) if "idle_timeout_s" in raw else None, tuple(gpus),
                   float(lifetime) if lifetime is not None else None)

    def as_mapping(self) -> dict[str, Any]:
        # Keep omission through resolution and serialization: a remote job
        # inherits its claim's hold unless a request or setting supplied one.
        return {"gpu_types": list(self.gpu_types), **(
            {"idle_timeout_s": self.idle_timeout_s} if self.requested_idle_timeout_s is not None else {}), **(
            {"max_lifetime_s": self.max_lifetime_s} if self.requested_max_lifetime_s is not None else {})}


@dataclass(frozen=True)
class Placement:
    kind: str = "local"
    device: int | None = None
    endpoint: str | None = None
    engine: str | None = None
    machine: str | None = None
    policy: PlacementPolicy = field(default_factory=PlacementPolicy)

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "Placement":
        if not isinstance(raw, Mapping):
            raise _refuse("placement must be a table")
        _unknown_keys(raw, {item.name for item in fields(cls)}, "placement")
        values = {key: value for key, value in raw.items() if key != "policy"}
        kind = values.get("kind", "local")
        if not isinstance(kind, str) or not kind:
            raise _refuse("placement kind must be a nonempty string", field_name="kind")
        device = values.get("device")
        if device is not None and (isinstance(device, bool) or not isinstance(device, int) or device < 0):
            raise _refuse("device must be a non-negative local GPU index", field_name="device")
        for name in ("endpoint", "engine", "machine"):
            value = values.get(name)
            if value is not None and (not isinstance(value, str) or not value):
                raise _refuse(f"{name} must be a nonempty string", field_name=name)
        return cls(policy=PlacementPolicy.from_mapping(raw.get("policy")), **values)

    def as_mapping(self) -> dict[str, Any]:
        out = {key: getattr(self, key) for key in ("kind", "device", "endpoint", "engine", "machine")
               if getattr(self, key) is not None}
        return {**out, "policy": self.policy.as_mapping()}


def is_runpod_placement(value: Any) -> bool:
    """Whether a placement selector or resolved placement names RunPod."""
    if isinstance(value, str):
        return value == "runpod"
    if isinstance(value, (Mapping, Placement)):
        return value.get("kind") == "runpod" if isinstance(value, Mapping) else value.kind == "runpod"
    return False


def _merge(base: Mapping[str, Any], over: Mapping[str, Any]) -> dict[str, Any]:
    merged = {**base, **{key: value for key, value in over.items() if key != "policy"}}
    if "policy" in base or "policy" in over:
        merged["policy"] = {**(base.get("policy") or {}), **(over.get("policy") or {})}
    if over.get("kind") not in (None, base.get("kind")):
        # A different kind is a different place: the default's address does not carry over.
        for key in ("device", "endpoint", "engine", "machine"):
            if key not in over:
                merged.pop(key, None)
    return merged


def resolve_placement(request: Mapping[str, Any] | Placement | None = None, *,
                      path: str | Path | None = None, builtin: Placement | None = None,
                      client: Any = None, repo: str | Path | None = None) -> Placement:
    """request -> user default -> built-in; the only place a placement is chosen.

    An unrequested placement with no default kind follows a bound ComfyUI
    attachment (env, repo or global config) when one exists; otherwise it is local.
    An explicit request or default is never overridden by discovery.
    """
    from astrid.core.generation import settings

    default = settings.placement_default(client, legacy_path=path)
    if not isinstance(default, Mapping):
        raise _refuse("the [placement] default must be a table", field_name="placement")
    over = request.as_mapping() if isinstance(request, Placement) else dict(request or {})
    # A transient ComfyUI address may override an attached default's address,
    # but never an explicitly chosen managed or other machine kind.
    if not over and default.get("kind") in (None, "attached"):
        import os

        from .targets import normalize_target

        override = os.environ.get("VIBECOMFY_COMFYUI_URL")
        if override is not None:
            over = {"kind": "attached", "endpoint": normalize_target({"endpoint": override}).endpoint}
    merged = _merge((builtin or Placement()).as_mapping(), _merge(default, over))
    if not over and "kind" not in default and merged.get("kind") == "local":
        attached = _discovered_attachment(repo)
        if attached is not None:
            merged = _merge(merged, attached.as_mapping())
    return Placement.from_mapping(merged)


def request_from_selector(selector: Any) -> Mapping[str, Any] | Placement | None:
    """The CLI/SDK spelling of a placement request: ``auto``, ``managed``, a URL or a machine kind."""
    if selector is None or selector == "auto":
        return None
    if isinstance(selector, (Mapping, Placement)):
        return selector
    if not isinstance(selector, str):
        raise _refuse("placement must be auto, managed, a ComfyUI URL, a machine kind or a table")
    if selector in ("managed", "local"):
        return {"kind": "local"}
    if "://" in selector:
        return {"kind": "attached", "endpoint": selector}
    return {"kind": selector}


def attached_comfy_url(selector: Any, *, client: Any = None) -> str:
    """The loopback ComfyUI a selector places work on, for reading a saved workflow against its schema.

    ``''`` when the selector resolves to no attached endpoint (managed, a machine kind, a
    non-loopback address or a refused placement): the run reports those itself.
    """
    from astrid.core.generation import targets
    try:
        placement = resolve_placement(request_from_selector(selector), client=client)
        if placement.kind != "attached" or not placement.endpoint:
            return ""
        return targets.normalize_target({"endpoint": placement.endpoint}).endpoint
    except (AstridError, targets.TargetConfigError, ValueError):
        return ""


def comfy_selector(placement: Placement) -> str:
    """What ``select_generation_target`` is asked for, from the resolved placement.

    Pure: an attached placement is its endpoint and a local one is the managed
    engine. Nothing here reads config, so an explicit local placement cannot reach
    an attached ComfyUI.
    """
    if placement.kind == "attached":
        return str(placement.endpoint)
    if placement.kind == "local":
        return "managed"
    raise _refuse(f"a {placement.kind} placement has no ComfyUI target", field_name="kind")


def _discovered_attachment(repo: str | Path | None = None) -> Placement | None:
    """The one read of ComfyUI config that picks a placement; None means local.

    A bound human endpoint (env, repo or global config) is attached as-is: the
    attached probe reports it unreachable rather than switching. An unbound
    discovery address is attached only when it answers, so an unconfigured user
    with a running ComfyUI keeps the attached route, and an absent one stays local.
    """
    from astrid.core.contracts.errors import AstridError
    from astrid.core.generation import targets
    from astrid.core.generation.backends.comfy_target import ComfyTarget, ComfyTargetClient

    try:
        selection = targets.resolve_target("auto", repo=repo)
    except targets.TargetConfigError as exc:
        raise AstridError(
            str(exc), code="COMFY_TARGET_INVALID", field="target",
            fix="Repair the saved ComfyUI config or explicitly select a loopback URL or managed target",
        ) from exc
    record = selection.record
    if record is None or record.owner == "astrid":
        return None
    if record.endpoint is None:
        if selection.bound:
            raise AstridError(
                "Selected human ComfyUI target has no endpoint; launch it with explicit consent first",
                code="COMFY_TARGET_UNAVAILABLE", field="target",
                fix="Launch the selected ComfyUI and explicitly select its loopback URL",
            )
        return None
    if not selection.bound:
        try:
            facts = ComfyTargetClient(ComfyTarget(record.endpoint, "attached")).request_json(
                "/system_stats", timeout=1.0)
        except (OSError, ValueError, TimeoutError):
            return None
        if not isinstance(facts, dict) or not isinstance(facts.get("system"), dict):
            return None
    return Placement(kind="attached", endpoint=record.endpoint)


def registered_machine_kinds() -> tuple[str, ...]:
    """Keys of the registered ``generation.machine`` contributions."""
    try:
        from astrid.core.extensions.registry import ExtensionRegistry

        names = [item.key for item in ExtensionRegistry().load().contributions(MACHINE_POINT)]
    except Exception:  # noqa: BLE001 - listing can still offer the historical offline hint
        import logging
        logging.getLogger(__name__).debug(
            "machine contribution registry could not be read; using built-in provider kinds", exc_info=True,
        )
        return _PROVIDER_FALLBACK
    return tuple(sorted(set(names)))


@dataclass(frozen=True)
class PlacementAdmission:
    """One local decision shared by preview and submission. No provider owner or credentials."""

    placement: Placement
    contribution: Any = None
    registry: Any = None
    digest: str | None = None
    approval_ref: str | None = None

    @property
    def runpod(self) -> bool:
        return self.contribution is not None and self.contribution.id == "runpod.runpod"

    @property
    def provider_binding(self) -> str:
        from astrid.core.foundation.hash import canonical_json_digest

        return canonical_json_digest((str(self.contribution.path.parents[2]), self.contribution.ref, self.digest))

    @property
    def identity(self) -> dict[str, Any]:
        c = self.contribution
        if c is None or self.runpod:
            return {}
        return {"machine_ref": c.ref, "pack_digest": self.digest,
                "lifecycle": c.fields["lifecycle"], "paid": c.fields["paid"]}

    def check_source(self) -> None:
        from astrid.core.pack.identity import pack_digest

        c = self.contribution
        root = c.path.parents[2]
        if pack_digest(root) != self.digest:
            raise _refuse(f"{c.id} source changed after placement admission")

    def check_policy(self, policy: Mapping[str, Any]) -> None:
        """Authorize no transport. Only the admitted machine's local validator may run."""
        self.check_source()
        machine = self.registry.entry(self.contribution, source_digest=self.digest)
        machine.validate_policy(policy)


#: The four prices one call's card declares, in the host's own vocabulary. A pinned
#: card is the operator-recorded, agent-writable side of F9 (Plan 146); the machine's
#: ``deployment_pricing()`` summary is the reference it is compared against.
PRICE_CARD_FIELDS = ("usd_micros_per_second", "setup_usd_micros", "storage_usd_micros",
                     "transfer_usd_micros")


class PaidCallUnpriced(ValueError):
    """A pinned price card and a ``deployment_pricing()`` reference cannot bound one call.

    Raised by :func:`compare_pricing` and by :meth:`PaidCallApproval.price_surface`: either the
    reference the machine reported carries no price for this profile/GPU, or the pinned card is
    not a complete, non-negative card. A caller with a refusal vocabulary of its own names it
    there; nothing here silently drops an operand and prices the call from the other alone.
    """


class PaidCallAboveApproval(ValueError):
    """One call's conservative ceiling is above the approval's approved maximum."""


def price_card_ceiling(price_card: Mapping[str, Any], max_run_seconds: float) -> int:
    """One call's conservative cost ceiling in USD micros, from one pinned price card.

    The card is the operator-recorded, agent-writable side of F9 (Plan 146). It is
    required to be complete and non-negative, or the call is refused (fail closed)
    rather than silently priced at zero; nothing here trusts the card as pricing.
    """
    if not isinstance(price_card, Mapping) or set(price_card) != set(PRICE_CARD_FIELDS):
        raise ValueError("a price card declares exactly " + ", ".join(PRICE_CARD_FIELDS))
    values: list[int] = []
    for name in PRICE_CARD_FIELDS:
        value = price_card[name]
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError(f"a price card's {name} must be a non-negative integer")
        values.append(value)
    per_second, setup, storage, transfer = values
    return math.ceil(per_second * max_run_seconds) + setup + storage + transfer


@dataclass(frozen=True)
class PricedCall:
    """The pinned price beside the ``deployment_pricing()`` reference (Plan 146 F9).

    ``pinned_usd_micros`` is the ceiling the operator's card implies; ``reference_usd_micros``
    is the machine's own authoritative summary. Because the registry is agent-writable, the
    budget is evaluated on ``max(pinned, reference)``: an understated pin cannot lower it below
    the reference, and a reference with no entry for the requested profile/GPU refuses rather
    than defaulting to the pinned number alone.
    """

    profile: str
    gpu: str
    source: str
    pinned_usd_micros: int
    reference_usd_micros: int
    max_run_seconds: float

    @property
    def effective_usd_micros(self) -> int:
        return max(self.pinned_usd_micros, self.reference_usd_micros)

    @property
    def diverges(self) -> bool:
        return self.pinned_usd_micros != self.reference_usd_micros

    def as_dict(self) -> dict[str, Any]:
        return {"profile": self.profile, "gpu": self.gpu, "source": self.source,
                "pinned_usd_micros": self.pinned_usd_micros,
                "reference_usd_micros": self.reference_usd_micros,
                "effective_usd_micros": self.effective_usd_micros,
                "max_run_seconds": self.max_run_seconds, "diverges": self.diverges}


def compare_pricing(*, profile: str, gpu: str, source: str,
                    pinned_price_card: Mapping[str, Any],
                    reference: Mapping[str, Any] | None, max_run_seconds: float) -> PricedCall:
    """Render one call's pinned price beside the machine reference, refusing on a gap.

    ``reference`` is the mapping a machine's ``deployment_pricing()`` returns. A missing or
    unpriced reference for the requested profile/GPU is a refusal, never a zero: the pinned
    card alone is what an agent can write, so it can never be the only price consulted.
    """
    ceiling = reference.get("conservative_ceiling_usd_micros") if isinstance(reference, Mapping) else None
    if (not isinstance(reference, Mapping) or reference.get("priced") is not True
            or isinstance(ceiling, bool) or not isinstance(ceiling, int) or ceiling < 0):
        raise PaidCallUnpriced(
            f"deployment_pricing() has no reference price for profile {profile!r} on {gpu!r}; "
            "refusing rather than trusting the pinned card alone")
    try:
        pinned = price_card_ceiling(pinned_price_card, max_run_seconds)
    except ValueError as exc:
        raise PaidCallUnpriced(f"the pinned price card cannot bound this call: {exc}") from exc
    return PricedCall(profile=profile, gpu=gpu, source=source, pinned_usd_micros=pinned,
                      reference_usd_micros=ceiling, max_run_seconds=max_run_seconds)


@dataclass(frozen=True)
class PaidCallApproval:
    """One host-approved call. Prices are conservative upper bounds in millionths of a USD.

    Only the digest of this record travels with the request. The SDK and host
    independently read it from the host's private state. No provider, workflow
    or generation option can issue an approval. Runtime assigns the attempt
    after admission, so the host binds it durably before transport.
    """

    account_id: str
    project_id: str
    provider_binding: str
    request_sha256: str
    expires_at: int
    max_usd_micros: int
    compute_usd_micros: int
    setup_usd_micros: int
    storage_usd_micros: int
    transfer_usd_micros: int

    @classmethod
    def read(cls, reference: str, *, excluded_roots=()) -> PaidCallApproval:
        """Check consent and the host's independently maintained current account."""
        import json
        import os

        from astrid.core.execution.generic_host import GenericPackHost
        from astrid.core.execution.host_errors import HostError
        from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal
        from astrid.core.foundation.hash import canonical_json_digest, validate_digest
        from astrid.core.foundation.paths import REPO_ROOT
        from astrid.sdk.storage_root import resolve_machine_attempt_directory

        def private_record(path, directory_fd):
            identity = SQLiteMachineAttemptJournal._check_file(path)
            if directory_fd is None:
                source = path.open("rb")
            else:
                fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
                source = os.fdopen(fd, "rb")
            with source:
                info = os.fstat(source.fileno())
                if (info.st_dev, info.st_ino) != identity or info.st_size > 4096:
                    raise ValueError("invalid approval record")
                return json.load(source)

        try:
            validate_digest(reference)
        except (TypeError, ValueError) as exc:
            raise ValueError("machine requires approved paid execution from the host") from exc
        # The journal uses the same location. A refused or moved location is a
        # host configuration refusal: report it, never as a missing record.
        directory = resolve_machine_attempt_directory()
        try:
            if any(directory.resolve().is_relative_to(root.resolve()) for root in (REPO_ROOT, *excluded_roots)):
                raise ValueError("unsafe approval directory")
            with GenericPackHost._open_attempt_directory(directory, private_root=directory) as (fd, _):
                document = private_record(directory / f"{reference}.approval.json", fd)
                if canonical_json_digest(document) != reference:
                    raise ValueError("approval changed")
                approval = cls(**document)
                validate_digest(approval.provider_binding)
                validate_digest(approval.request_sha256)
                account = private_record(directory / f"{approval.provider_binding}.account.json", fd)
        except (HostError, AstridError, OSError, TypeError, ValueError) as exc:
            raise ValueError("machine requires approved paid execution from the host") from exc
        approval.check_bounds()
        if account != {"account_id": approval.account_id}:
            raise ValueError("paid execution differs from the current provider account")
        return approval

    def check_bounds(self) -> None:
        if any(not isinstance(value, str) or not value.strip() for value in (self.project_id, self.account_id)):
            raise ValueError("paid execution requires a project and provider account")
        if type(self.expires_at) is not int or self.expires_at <= time():
            raise ValueError("paid execution approval expired")
        costs = (self.compute_usd_micros, self.setup_usd_micros, self.storage_usd_micros, self.transfer_usd_micros)
        if (type(self.max_usd_micros) is not int or self.max_usd_micros <= 0
                or any(type(cost) is not int or cost < 0 for cost in costs)):
            raise ValueError("paid execution requires a known total cost bound")
        if sum(costs) > self.max_usd_micros:
            raise ValueError("paid execution exceeds the approved cost ceiling")

    def price_surface(self, *, profile: str, gpu: str, source: str,
                      pinned_price_card: Mapping[str, Any], reference: Mapping[str, Any] | None,
                      max_run_seconds: float) -> dict[str, Any]:
        """Render the pinned card beside the ``deployment_pricing()`` reference, then enforce the cap.

        The effective bound is ``max(pinned, reference)``, so a pinned card an agent
        understated cannot slip beneath an approved maximum; a reference that carries no price
        for this profile/GPU refuses (fail closed) instead of trusting the pinned card alone.
        Raises :class:`PaidCallAboveApproval` above the approved maximum and
        :class:`PaidCallUnpriced` when the two operands cannot bound the call at all.
        """
        priced = compare_pricing(profile=profile, gpu=gpu, source=source,
                                 pinned_price_card=pinned_price_card, reference=reference,
                                 max_run_seconds=max_run_seconds)
        if priced.effective_usd_micros > self.max_usd_micros:
            raise PaidCallAboveApproval(
                f"the call can cost up to {priced.effective_usd_micros} USD micros (max of pinned "
                f"{priced.pinned_usd_micros} and reference {priced.reference_usd_micros}), above the "
                f"approved {self.max_usd_micros}")
        return priced.as_dict()


def paid_request_sha256(*, policy, metadata, files, execution, build_commitment) -> str:
    """Bind the frozen build and every input before Runtime assigns task and attempt IDs."""
    from astrid.core.execution.machine_run import MachineJob

    if (policy.get("paid") is not True or policy.get("lifecycle") != "per_call"
            or not {"python", "companion", "source"} <= files.keys()):
        raise ValueError("paid execution requires one per-call machine and a frozen workflow")
    return MachineJob.worker_digest({
        "policy": {k: v for k, v in policy.items() if k != "approval_ref"},
        "metadata": metadata, "files": files, "execution": execution, "build_commitment": build_commitment,
    })


_SCRIPT_MODALITIES = frozenset({"image", "video", "audio"})


def script_code_consent_token(script_sha256: str) -> str:
    """The consent token that names exactly this script's bytes: ``code=<12-hex>``."""
    return f"code={validate_digest(script_sha256)[:12]}"


def require_script_code_consent(consent: Iterable[str], script_sha256: str) -> str:
    """Require the person's consent to run this exact script, apart from any paid approval.

    A bare ``code`` or a token for other bytes grants nothing.
    """
    required = script_code_consent_token(script_sha256)
    given = (consent,) if isinstance(consent, str) else tuple(consent)
    if required not in given:
        raise ValueError(f"running this script requires explicit code consent: {required}")
    return required


def script_request_sha256(*, script_sha256: str, provider: str, model: str, destination: str,
                          vertex_project: str, location: str = "global",
                          operation: str = "v1beta1:generateContent",
                          estimated_cost_usd_micros: int, max_calls: int = 1, prompt: str = "",
                          params: Mapping[str, Any] | None = None, placement: str = "machine",
                          modality: str = "image") -> str:
    """Bind a paid script run to its exact bytes, provider, model, destination, project, price and request.

    One approval funds exactly one call, so ``max_calls`` must be 1 and the estimated cost
    is a mandatory positive integer the approval's ceiling must cover.
    """
    validate_digest(script_sha256)
    for name, value in (("provider", provider), ("model", model), ("destination", destination),
                        ("vertex_project", vertex_project), ("location", location),
                        ("operation", operation), ("placement", placement)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"paid script request requires a {name}")
    if type(max_calls) is not int or max_calls != 1:
        raise ValueError("paid script request funds exactly one call (max_calls=1)")
    if type(estimated_cost_usd_micros) is not int or estimated_cost_usd_micros <= 0:
        raise ValueError("paid script request requires a positive integer estimated cost in USD micros")
    if modality not in _SCRIPT_MODALITIES:
        raise ValueError(f"paid script modality must be one of {', '.join(sorted(_SCRIPT_MODALITIES))}")
    return canonical_json_digest({
        "kind": "generate_script", "version": 2, "script_sha256": script_sha256,
        "provider": provider, "model": model, "destination": destination,
        "vertex_project": vertex_project, "location": location, "operation": operation,
        "estimated_cost_usd_micros": estimated_cost_usd_micros, "max_calls": max_calls,
        "modality": modality, "placement": placement, "prompt": prompt, "params": dict(params or {}),
    })


def _machine_admission(placement: Placement, *, repo: str | Path | None,
                       extra_pack_roots: tuple[str, ...]) -> PlacementAdmission:
    from dataclasses import replace
    from types import MappingProxyType

    from astrid.core.extensions.registry import ExtensionRegistry, Shadowed
    from astrid.core.extensions.scopes import contribution_roots, disabled_ids
    from astrid.core.pack.identity import _EXCLUDED_DIRS, pack_digest
    from astrid.core.pack.loader import load_pack_manifest

    kind = placement.kind
    try:
        roots = contribution_roots(cwd=repo, extra_pack_roots=extra_pack_roots)
        registry = ExtensionRegistry(roots=roots).load()
        rows = registry.contributions(MACHINE_POINT)
        matches = [row for row in rows if row.key == kind]
        if not matches:
            known = (*BUILTIN_KINDS, *sorted({row.key for row in rows}))
            raise _refuse(f"unknown placement kind {kind!r}; known kinds: {', '.join(known)}",
                          field_name="kind", options=known, fix=f"use one of: {', '.join(known)}")
        c = registry.resolve(MACHINE_POINT, kind)
        if (len(matches) != 1 or matches[0] != c or c.id in disabled_ids(cwd=repo)
                or any(isinstance(problem, Shadowed) and problem.point == MACHINE_POINT
                       and problem.winner == c.id for problem in registry.problems())):
            raise _refuse(f"ambiguous or disabled machine contribution for {kind!r}")
        root = c.path.parents[2]
        if not any(root.resolve() in (r.path.resolve(), r.path.resolve() / c.pack) for r in roots):
            raise _refuse(f"{c.id} is outside the admitted pack roots")
        pack = load_pack_manifest(root / "pack.yaml", expected_pack_id=c.pack)
        if pack.status != "active" or pack.root != root.resolve() or c.entry is None:
            raise _refuse(f"{c.id} requires an active machine pack")
        runpod = c.id == "runpod.runpod"
        if kind == "runpod" and (not runpod or root.resolve() != Path(__file__).resolve().parents[2] / "packs/runpod"
                                 or c.entry.target != "astrid.packs.runpod.machine" or c.entry.attr != "MACHINE"):
            raise _refuse("RunPod requires its admitted built-in machine contribution")
        if c.api == 1:
            if not runpod or c.fields:
                raise _refuse(f"{c.id} has no declared generation policy")
        elif (c.api != 2 or c.fields.get("lifecycle") not in ("retained", "per_call")
              or type(c.fields.get("paid")) is not bool
              or runpod and c.fields != {"lifecycle": "retained", "paid": True}):
            raise _refuse(f"{c.id} requires valid machine capabilities")
        if not runpod:
            # An arbitrary dotted import can escape the pack before provenance can be checked.
            if c.entry.kind != "file" or _EXCLUDED_DIRS.intersection(
                    Path(c.entry.target).resolve().relative_to(root.resolve()).parts):
                raise _refuse(f"{c.id} requires a source-pinned machine entry inside its pack")
        digest = pack_digest(root)
        if (root / "PIN").exists() or (root.parent / ".group.json").exists():
            from .engine_facts import current_extension_facts

            facts = current_extension_facts(registry).get(c.id, {})
            if facts.get("group_identity", {}).get("sourceDigest") != digest:
                raise _refuse(f"{c.id} has no matching installed pack admission")
        return PlacementAdmission(placement, replace(c, fields=MappingProxyType(dict(c.fields))), registry, digest)
    except AstridError:
        raise
    except Exception as exc:  # noqa: BLE001 - all discovery failures refuse, never select another machine
        raise _refuse(f"cannot admit machine {kind!r}: {exc}", field_name="kind") from exc


def _runpod_leases(kind: str) -> list[Mapping[str, Any]]:
    """Read only the admitted RunPod journal. No generic provider owns these leases."""
    if kind != "runpod":
        return []
    from astrid.packs.runpod.machine import journal_leases

    return [{"machine": row["id"], **row} for row in journal_leases()]


def admit_placement(placement: Placement, *, repo: str | Path | None = None,
                    extra_pack_roots: tuple[str, ...] = (),
                    machine_kinds: tuple[str, ...] | None = None,
                    live_leases: LiveLeases | None = None) -> PlacementAdmission:
    """Validate metadata once. Listing hints never confer admission."""
    # A placement is read by what it declares: a caller that hands over only the
    # fields it knows (a mapping-backed or duck-typed placement) has no endpoint
    # for a local one, exactly as an omitted field means absent on ``Placement``.
    if placement.kind == "attached":
        if not getattr(placement, "endpoint", None):
            raise _refuse("an attached placement needs an endpoint", field_name="endpoint")
        return PlacementAdmission(placement)
    if placement.kind == "local":
        if getattr(placement, "endpoint", None) or getattr(placement, "machine", None):
            raise _refuse("a local placement takes a device, not an endpoint or machine", field_name="endpoint")
        return PlacementAdmission(placement)
    if getattr(placement, "device", None) is not None or getattr(placement, "endpoint", None):
        raise _refuse(f"a {placement.kind} placement takes a machine and policy, not a device or endpoint")
    if machine_kinds is None:
        admission = _machine_admission(placement, repo=repo, extra_pack_roots=extra_pack_roots)
        if admission.identity.get("lifecycle") == "per_call" and (
                placement.machine is not None or placement.policy.requested_idle_timeout_s is not None):
            raise _refuse("per-call machines refuse lease, keep-warm and idle options")
    else:
        # Explicit inventories are a pure validation seam, never the SDK admission path.
        known = (*BUILTIN_KINDS, *machine_kinds)
        if placement.kind not in known:
            raise _refuse(f"unknown placement kind {placement.kind!r}; known kinds: {', '.join(known)}",
                          field_name="kind", options=known)
        admission = PlacementAdmission(placement)
    if placement.machine and (live_leases or admission.runpod or machine_kinds is not None):
        leases = (live_leases or _runpod_leases)(placement.kind)
        live = [str(item.get("machine")) for item in leases if item.get("live", True)]
        if placement.machine not in live:
            ended = next((item.get("ended") for item in leases
                          if str(item.get("machine")) == placement.machine and item.get("ended")), None)
            raise _refuse(f"no live {placement.kind} lease for machine {placement.machine!r}"
                          f"{f' (ended: {ended})' if ended else ''}; "
                          f"live leases: {', '.join(live) or 'none'}", field_name="machine", options=live,
                          fix="omit machine to acquire a new one, or name a live lease")
    elif placement.machine:
        # No host journal lists another provider's retained machines. Only the
        # admitted entry's own validator can refuse an unknown selector, here
        # and again before its claim.
        try:
            admission.check_policy({"kind": placement.kind, **admission.identity, "machine": placement.machine})
        except AstridError:
            raise
        except Exception as exc:  # noqa: BLE001 - a provider refusal refuses the placement
            raise _refuse(f"{placement.kind} refused machine {placement.machine!r}: {exc}",
                          field_name="machine") from exc
    return admission


def validate_placement(placement: Placement, *, machine_kinds: tuple[str, ...] | None = None,
                       live_leases: LiveLeases | None = None) -> Placement:
    """Return the same placement on successful validation."""
    return admit_placement(placement, machine_kinds=machine_kinds, live_leases=live_leases).placement


__all__ = ["BUILTIN_KINDS", "Placement", "PlacementPolicy", "PlacementAdmission", "admit_placement", "comfy_selector", "is_runpod_placement", "registered_machine_kinds", "request_from_selector", "resolve_placement",
           "validate_placement"]
