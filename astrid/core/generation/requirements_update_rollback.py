"""Plan 90 UP-1 draft: switch a saved working revision only after exact admission.

This is an isolated consumer of the future WS-3/P35 seams, not a second plan
producer, consent checker, installer, grant store or entry writer. No caller
may derive authority from a saved revision, its receipts or the word rollback.
The ports must be wired to the reviewed production contracts before use.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Callable, Literal, Protocol


def _hex(value: str, length: int) -> None:
    if not isinstance(value, str) or not re.fullmatch(rf"[0-9a-f]{{{length}}}", value):
        raise ValueError(f"expected full lowercase {length}-hex identity")


@dataclass(frozen=True)
class RevisionSpec:
    # Canonical source and effective recipe from WS-3/P56, not authored refs.
    source: str
    commit: str
    recipe_sha256: str
    # WS-3's exact resolved target identity (root, interpreter, placement, etc.).
    target_sha256: str
    placement_class: Literal["local", "attached", "runpod"]

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or not self.source.strip():
            raise ValueError("canonical source required")
        _hex(self.commit, 40)
        _hex(self.recipe_sha256, 64)
        _hex(self.target_sha256, 64)
        if self.placement_class not in ("local", "attached", "runpod"):
            raise ValueError("resolved placement class required")


@dataclass(frozen=True)
class Selection:
    revision: str
    spec: RevisionSpec
    receipts_sha256: str  # fingerprint of revision-local receipts, not authority

    def __post_init__(self) -> None:
        if not self.revision:
            raise ValueError("selected revision required")
        _hex(self.receipts_sha256, 64)


@dataclass(frozen=True)
class GrantBinding:
    actor: str
    grant_id: str
    generation: int

    def __post_init__(self) -> None:
        if not self.actor or not self.grant_id or type(self.generation) is not int or self.generation < 1:
            raise ValueError("exact actor, grant and generation required")


@dataclass(frozen=True)
class ChangePlan:
    operation: Literal["update", "rollback"]
    entry: str
    actor: str
    expected: Selection
    desired: RevisionSpec
    digest: str  # exact WS-3 public-plan digest; never recomputed by UP-1
    grant: GrantBinding | None

    def __post_init__(self) -> None:
        if self.operation not in ("update", "rollback") or not self.entry or not self.actor:
            raise ValueError("exact operation, entry and actor required")
        _hex(self.digest, 64)
        if self.grant is not None and self.grant.actor != self.actor:
            raise ValueError("grant actor differs from plan actor")


@dataclass(frozen=True)
class Observation:
    plan: ChangePlan
    target_available: bool
    dependencies_ready: bool
    isolated_stage_available: bool
    protected_change: bool


@dataclass(frozen=True)
class Assessment:
    authorization: str
    stageability: str
    dependencies_ready: bool
    selected: Selection
    requested: RevisionSpec


@dataclass(frozen=True)
class Validation:
    candidate: Selection
    target_matches: bool
    dependencies_ready: bool
    schema_compatible: bool


class TransitionRefused(ValueError):
    """A typed refusal before publication; no selected revision was switched."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class PublicationUncertain(RuntimeError):
    """A publication result must be reconciled, not reported as a rollback."""


class TransitionPorts(Protocol):
    """Trust boundary; only authoritative WS-3 and P35 implementations may wire it.

    observe must reconstruct the exact immutable input and still-selected
    revision (not rehash progress or stage state). approved_plan must verify
    actual applicable P56 code consent/WS-3 admission, not merely parse an
    approval reference. current_grant must read current actor-scoped authority
    for the exact desired identity, not replay an approve/restore receipt.

    Stage/validate must operate on a disjoint candidate, never mutate the old
    working environment or its receipts, and call authorize_write immediately
    before each new write or code execution. Use WS-3's controlled installer
    (no install.py), protected-target policy and verified progress. If isolation
    is impossible, observe must refuse it rather than promise recovery.

    Publish must compare-and-swap expected selection and all candidate receipts
    as one commit, rechecking authorize_write inside the publication boundary.
    If that boundary cannot be provided, refuse. Ambiguous publication must be
    reconciled by WS-3; the caller must not infer that the old selection won.
    """

    def observe(self, plan: ChangePlan) -> Observation: ...
    def approved_plan(self, approval_ref: str) -> ChangePlan | None: ...
    def current_grant(self, plan: ChangePlan) -> GrantBinding | None: ...
    def stage(self, plan: ChangePlan, authorize_write: Callable[[], None]) -> Selection: ...
    def validate(self, plan: ChangePlan, candidate: Selection,
                 authorize_write: Callable[[], None]) -> Validation: ...
    def publish(self, plan: ChangePlan, validation: Validation,
                authorize_write: Callable[[], None]) -> Selection: ...


def preview(plan: ChangePlan, ports: TransitionPorts, *, approval_ref: str | None = None) -> Assessment:
    """Read only. A changed pin gets new admission; readiness is not consent."""
    observed = ports.observe(plan)
    if observed.plan != plan:
        raise TransitionRefused("plan_changed")
    authorization = "needs_approval"
    if approval_ref and plan.grant is not None:
        try:
            if ports.current_grant(plan) == plan.grant and ports.approved_plan(approval_ref) == plan:
                authorization = "authorized"
        except Exception as exc:
            raise TransitionRefused("authority_unavailable") from exc
    if observed.protected_change is not False:
        stageability = "protected_change"
    elif observed.target_available is not True:
        stageability = "target_unavailable"
    elif observed.isolated_stage_available is not True:
        stageability = "no_safe_stage"
    else:
        stageability = "stageable"
    return Assessment(authorization, stageability, observed.dependencies_ready is True,
                      plan.expected, plan.desired)


def apply_change(plan: ChangePlan, ports: TransitionPorts, *, approval_ref: str) -> Selection:
    """Stage, validate live candidate, then publish; rollback uses the same gate.

    A retained revision is only a source for staging, never an authorization.
    This bounded draft covers the reusable-grant path. Reviewed/baked and
    standalone entry consent admission remains with WS-3/TR-1, not this module.
    Stage failures and interruptions propagate; WS-3 owns staged recovery.
    """
    def authorize_write() -> None:
        decision = preview(plan, ports, approval_ref=approval_ref)
        if decision.stageability != "stageable":
            raise TransitionRefused(decision.stageability)
        if decision.authorization != "authorized":
            raise TransitionRefused(decision.authorization)

    authorize_write()
    candidate = ports.stage(plan, authorize_write)
    if candidate.spec != plan.desired or candidate.revision == plan.expected.revision:
        raise TransitionRefused("staged_identity_mismatch")
    authorize_write()
    validation = ports.validate(plan, candidate, authorize_write)
    if (validation.candidate != candidate or validation.target_matches is not True
            or validation.dependencies_ready is not True or validation.schema_compatible is not True):
        raise TransitionRefused("validation_failed")
    authorize_write()
    selected = ports.publish(plan, validation, authorize_write)
    if selected != candidate:
        raise PublicationUncertain("published selection does not match validated candidate")
    return selected
