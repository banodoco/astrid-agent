"""UP-1 adapter contract only: no real target, package installation or grant I/O."""
from dataclasses import replace

import pytest

from astrid.core.generation.requirements_update_rollback import (
    ChangePlan, GrantBinding, Observation, RevisionSpec, Selection,
    TransitionRefused, Validation, apply_change, preview,
)


OLD = RevisionSpec("https://example.test/pack", "a" * 40, "b" * 64, "c" * 64, "local")
NEW = replace(OLD, commit="d" * 40)
GRANT = GrantBinding("owner", "new-pin-grant", 1)
WORKING = Selection("working", OLD, "e" * 64)
UPDATE = ChangePlan("update", "saved-entry", "owner", WORKING, NEW, "f" * 64, GRANT)


class FakePorts:
    def __init__(self, plan=UPDATE):
        self.plan = plan
        self.selected = plan.expected
        self.grant = plan.grant
        self.approvals = {}
        self.events = []
        self.target_available = True
        self.dependencies_ready = False
        self.isolated_stage_available = True
        self.protected_change = False
        self.stage_error = None
        self.validation_error = None
        self.invalid = None
        self.before_publication = lambda: None
        self.after_stage = lambda: None
        self.staged = None

    def observe(self, plan):
        return Observation(replace(self.plan, expected=self.selected), self.target_available,
                           self.dependencies_ready, self.isolated_stage_available, self.protected_change)

    def approved_plan(self, approval_ref):
        return self.approvals.get(approval_ref)

    def current_grant(self, plan):
        assert (plan.actor, plan.desired) == (self.plan.actor, self.plan.desired)
        return self.grant

    def stage(self, plan, authorize_write):
        authorize_write()
        assert self.selected == plan.expected
        self.events.append("stage")
        if self.stage_error:
            raise self.stage_error
        self.staged = Selection("candidate", plan.desired, "1" * 64)
        self.after_stage()
        return self.staged

    def validate(self, plan, candidate, authorize_write):
        authorize_write()
        assert self.selected == plan.expected
        self.events.append("validate")
        if self.validation_error:
            raise self.validation_error
        return Validation(candidate, self.invalid != "target", self.invalid != "dependencies",
                          self.invalid != "schema")

    def publish(self, plan, validation, authorize_write):
        self.before_publication()
        # Fake transaction: current authority + CAS, one selection/receipt assignment.
        authorize_write()
        assert self.selected == plan.expected
        assert validation.candidate == self.staged
        self.events.append("publish")
        self.selected = validation.candidate
        return self.selected


def _approved(plan=UPDATE):
    ports = FakePorts(plan)
    ports.approvals["explicit"] = plan
    return ports


def _refuses(plan, ports, code, ref="explicit"):
    with pytest.raises(TransitionRefused) as exc:
        apply_change(plan, ports, approval_ref=ref)
    assert exc.value.code == code


@pytest.mark.parametrize("changed", [
    {"source": "https://example.test/other"}, {"commit": "2" * 40},
    {"recipe_sha256": "3" * 64}, {"target_sha256": "4" * 64},
    {"placement_class": "runpod"},
])
def test_changed_identity_requires_new_exact_approval(changed):
    plan = replace(UPDATE, desired=replace(NEW, **changed))
    ports = FakePorts(plan)
    ports.approvals["explicit"] = UPDATE  # old approval even with same digest
    view = preview(plan, ports, approval_ref="explicit")
    assert view.authorization == "needs_approval"
    assert view.selected.spec.commit == OLD.commit
    assert view.requested == plan.desired
    _refuses(plan, ports, "needs_approval")
    assert ports.events == [] and ports.selected == WORKING


def test_changed_pin_needs_approval_then_converges_once():
    ports = FakePorts()
    view = preview(UPDATE, ports)
    assert view.authorization == "needs_approval"
    assert (view.selected.spec.commit, view.requested.commit) == (OLD.commit, NEW.commit)
    assert not view.dependencies_ready  # grant/approval cannot establish readiness
    assert ports.events == []
    _refuses(UPDATE, ports, "needs_approval")
    ports.approvals["explicit"] = UPDATE
    result = apply_change(UPDATE, ports, approval_ref="explicit")
    assert result == ports.selected == ports.staged
    assert result.spec == NEW and result.receipts_sha256 != WORKING.receipts_sha256
    assert ports.events == ["stage", "validate", "publish"]
    _refuses(UPDATE, ports, "plan_changed")  # stale old selection cannot rerun
    assert ports.events == ["stage", "validate", "publish"]


def test_stale_digest_and_stale_selection_refuse_before_write():
    ports = _approved()
    stale = replace(UPDATE, digest="2" * 64)
    _refuses(stale, ports, "plan_changed")
    ports.approvals["explicit"] = stale
    _refuses(UPDATE, ports, "needs_approval")
    ports.selected = replace(WORKING, receipts_sha256="3" * 64)
    _refuses(UPDATE, ports, "plan_changed")
    assert ports.events == []
    assert ports.selected.receipts_sha256 == "3" * 64


@pytest.mark.parametrize("failure", ["stage", "validation", "interrupt", "target", "dependencies", "schema"])
def test_failed_or_interrupted_candidate_preserves_selection_and_receipts(failure):
    ports = _approved()
    if failure == "stage":
        ports.stage_error = RuntimeError("checkout or pip failed")
    elif failure == "validation":
        ports.validation_error = RuntimeError("doctor failed")
    elif failure == "interrupt":
        ports.validation_error = KeyboardInterrupt()
    else:
        ports.invalid = failure
    if failure in ("stage", "validation", "interrupt"):
        error = KeyboardInterrupt if failure == "interrupt" else RuntimeError
        with pytest.raises(error):
            apply_change(UPDATE, ports, approval_ref="explicit")
    else:
        _refuses(UPDATE, ports, "validation_failed")
    assert ports.selected == WORKING
    assert ports.selected.receipts_sha256 == WORKING.receipts_sha256
    assert ports.events == (["stage"] if failure == "stage" else ["stage", "validate"])


@pytest.mark.parametrize("flag,value,code", [
    ("protected_change", True, "protected_change"),
    ("target_available", False, "target_unavailable"),
    ("isolated_stage_available", False, "no_safe_stage"),
])
def test_approval_is_not_target_or_protected_write_permission(flag, value, code):
    ports = _approved()
    setattr(ports, flag, value)
    view = preview(UPDATE, ports, approval_ref="explicit")
    assert view.authorization == "authorized" and view.stageability == code
    _refuses(UPDATE, ports, code)
    assert ports.events == [] and ports.selected == WORKING


def test_revocation_between_stage_and_validation_refuses_new_execution():
    ports = _approved()
    ports.after_stage = lambda: setattr(ports, "grant", None)
    _refuses(UPDATE, ports, "needs_approval")
    assert ports.events == ["stage"] and ports.selected == WORKING


def test_atomic_publication_checks_authority_and_selection_at_boundary():
    ports = _approved()
    ports.before_publication = lambda: setattr(ports, "grant", None)
    _refuses(UPDATE, ports, "needs_approval")
    assert ports.selected == WORKING and ports.events == ["stage", "validate"]
    ports = _approved()
    competing = replace(WORKING, revision="other-selection")
    ports.before_publication = lambda: setattr(ports, "selected", competing)
    _refuses(UPDATE, ports, "plan_changed")
    assert ports.selected == competing and ports.events == ["stage", "validate"]


def test_revoked_rollback_requires_new_plan_and_explicit_reapproval():
    current = Selection("updated", NEW, "1" * 64)
    old_grant = GrantBinding("owner", "old-pin-grant", 1)
    rollback = ChangePlan("rollback", UPDATE.entry, "owner", current, OLD, "2" * 64, old_grant)
    ports = _approved(rollback)  # historical approval of exactly this request
    ports.grant = None  # revoked; old receipt cannot revive it
    _refuses(rollback, ports, "needs_approval")
    assert ports.selected == current and ports.events == []
    renewed = replace(old_grant, generation=3)
    ports.grant = renewed
    _refuses(rollback, ports, "needs_approval")  # new generation does not authorize stale plan
    new_plan = replace(rollback, grant=renewed, digest="3" * 64)
    ports.plan = new_plan
    _refuses(new_plan, ports, "needs_approval")  # historical approval is not new consent
    ports.approvals["renewed"] = new_plan
    ports.invalid = "dependencies"
    _refuses(new_plan, ports, "validation_failed", ref="renewed")
    assert ports.selected == current
    ports.invalid = None
    ports.events.clear()
    result = apply_change(new_plan, ports, approval_ref="renewed")
    assert result.spec == OLD and result.revision != WORKING.revision
    assert result == ports.selected and ports.events == ["stage", "validate", "publish"]


def test_unavailable_current_grant_fails_closed():
    ports = _approved()

    def unavailable(plan):
        raise OSError("grant authority unavailable")

    ports.current_grant = unavailable
    _refuses(UPDATE, ports, "authority_unavailable")
    assert ports.selected == WORKING and ports.events == []
