"""WS-16 shared plan and apply seam for the CLI align and fetch-models commands.

F4 owns normalized selected-target/desired-action data. WS-9/WS-3 own
the exact producer digest, approval, lock, verification and action journal.
Do not use these provisional types as a new persisted plan schema.
"""
import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any, Literal, Protocol, overload


@dataclass(frozen=True)
class DesiredRow:
    source_identity: str
    destination: str
    policy: str
    verification_status: str


@dataclass(frozen=True)
class Binding:
    # Opaque canonical identity from F4 (including root/interpreter/environment).
    target: tuple[str, ...]
    rows: tuple[DesiredRow, ...]


@dataclass(frozen=True)
class Plan:
    binding: Binding
    digest: str
    status: str
    verified: bool
    # The command's own read-only report; the seam never rewrites it.
    report: Any = None


@dataclass(frozen=True)
class Preview:
    digest: str
    status: str
    verified: bool
    report: Any = None


class DraftRefusal(ValueError):
    """Provisional refusal; live callers retain their existing error envelopes."""


class SharedPlanApply(Protocol):
    def plan(self, requested: Binding | None) -> Plan:
        """Read only: observe current selected binding and producer plan."""

    def apply(
        self, plan: Plan, *, approved_digest: str, consent: object
    ) -> dict[str, Any]:
        """WS-3: revalidate under target lock, execute/verify once, journal."""


def binding_digest(binding: Binding) -> str:
    """A stable digest of a projected binding for commands without a producer digest."""
    return hashlib.sha256(json.dumps(asdict(binding), sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


class CommandPlanApply:
    """Production binding of one command's existing plan and apply to this seam.

    ``fetch-models`` and ``align`` keep their own flags, consent rules, reports
    and typed refusals. The seam owns the one read-then-apply order and the
    binding and digest checks, so both commands call the same ``plan`` and
    ``apply`` that the requirements apply path uses.
    """

    def __init__(self, *, binding, digest, plan, apply, status, verified):
        self._binding = binding
        self._digest = digest
        self._plan = plan
        self._apply = apply
        self._status = status
        self._verified = verified

    def plan(self, requested: Binding | None) -> Plan:
        report = self._plan()
        binding = self._binding(report)
        return Plan(binding, self._digest(binding, report),
                    self._status(report), self._verified(report), report)

    def apply(self, plan: Plan, *, approved_digest: str, consent: object) -> dict[str, Any]:
        return self._apply(plan.report, approved_digest=approved_digest, consent=consent)


def _dispatch(
    shared: SharedPlanApply,
    requested: Binding | None,
    mode: Literal["check", "trust", "align"],
    *,
    approved_digest: str | None,
    consent: object,
) -> Preview | dict[str, Any]:
    if mode not in ("check", "trust", "align"):
        raise ValueError(f"Unknown alignment mode: {mode!r}")
    if mode == "align" and not approved_digest:
        raise DraftRefusal("Explicit approval of the exact plan is required")
    current = shared.plan(requested)
    if requested is not None and current.binding != requested:
        raise DraftRefusal("Selected target or desired actions changed")
    if mode == "trust":
        return Preview(current.digest, "unverified", False, current.report)
    if mode == "check":
        return Preview(current.digest, current.status, current.verified, current.report)
    if approved_digest != current.digest:
        raise DraftRefusal("Approved plan digest changed; review the new plan")
    # No per-model loop, digest rewrite, implicit approval or retry here.
    # A second validation under the actual lock remains WS-3's responsibility.
    return shared.apply(current, approved_digest=approved_digest, consent=consent)


@overload
def cli_align(
    shared: SharedPlanApply, requested: Binding | None = None, *, apply: Literal[False] = False,
    approved_digest: str | None = None, consent: object = (),
) -> Preview: ...


@overload
def cli_align(
    shared: SharedPlanApply, requested: Binding | None = None, *, apply: Literal[True],
    approved_digest: str | None = None, consent: object = (),
) -> dict[str, Any]: ...


def cli_align(
    shared: SharedPlanApply, requested: Binding | None = None, *, apply: bool = False,
    approved_digest: str | None = None, consent: object = (),
) -> Preview | dict[str, Any]:
    return _dispatch(shared, requested, "align" if apply else "check",
                     approved_digest=approved_digest, consent=consent)


def engine_align(
    shared: SharedPlanApply, requested: Binding, mode: Literal["check", "trust", "align"],
    *, approved_digest: str | None = None, consent: object = (),
) -> Preview | dict[str, Any]:
    return _dispatch(shared, requested, mode,
                     approved_digest=approved_digest, consent=consent)


@overload
def fetch_models(
    shared: SharedPlanApply, requested: Binding | None = None, *, approved_digest: str,
    consent: object = (),
) -> dict[str, Any]: ...


@overload
def fetch_models(
    shared: SharedPlanApply, requested: Binding | None = None, *, approved_digest: None = None,
    consent: object = (),
) -> Preview: ...


def fetch_models(
    shared: SharedPlanApply, requested: Binding | None = None, *, approved_digest: str | None = None,
    consent: object = (),
) -> Preview | dict[str, Any]:
    return _dispatch(shared, requested, "align" if approved_digest is not None else "check",
                     approved_digest=approved_digest, consent=consent)
