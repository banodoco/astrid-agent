"""WS-16 draft seam only; not wired into the live CLI or engine.

F4 owns normalized selected-target/desired-action data. WS-9/WS-3 own
the exact producer digest, approval, lock, verification and action journal.
Do not use these provisional types as a new persisted plan schema.
"""
from dataclasses import dataclass
from typing import Any, Literal, Protocol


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


@dataclass(frozen=True)
class Preview:
    digest: str
    status: str
    verified: bool


class DraftRefusal(ValueError):
    """Provisional refusal; live callers retain their existing error envelopes."""


class SharedPlanApply(Protocol):
    def plan(self, requested: Binding) -> Plan:
        """Read only: observe current selected binding and producer plan."""

    def apply(
        self, plan: Plan, *, approved_digest: str, consent: object
    ) -> dict[str, Any]:
        """WS-3: revalidate under target lock, execute/verify once, journal."""


def _dispatch(
    shared: SharedPlanApply,
    requested: Binding,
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
    if current.binding != requested:
        raise DraftRefusal("Selected target or desired actions changed")
    if mode == "trust":
        return Preview(current.digest, "unverified", False)
    if mode == "check":
        return Preview(current.digest, current.status, current.verified)
    if approved_digest != current.digest:
        raise DraftRefusal("Approved plan digest changed; review the new plan")
    # No per-model loop, digest rewrite, implicit approval or retry here.
    # A second validation under the actual lock remains WS-3's responsibility.
    return shared.apply(current, approved_digest=approved_digest, consent=consent)


def cli_align(
    shared: SharedPlanApply, requested: Binding, *, apply: bool = False,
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


def fetch_models(
    shared: SharedPlanApply, requested: Binding, *, approved_digest: str | None = None,
    consent: object = (),
) -> Preview | dict[str, Any]:
    return _dispatch(shared, requested, "align" if approved_digest is not None else "check",
                     approved_digest=approved_digest, consent=consent)
