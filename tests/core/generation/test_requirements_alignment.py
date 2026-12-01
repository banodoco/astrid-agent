"""Executable WS-16 draft contract, with fake F4 and WS-3 only."""
from dataclasses import replace
from typing import Any

import pytest

from astrid.core.generation.requirements_alignment import (
    Binding,
    DesiredRow,
    DraftRefusal,
    Plan,
    Preview,
    cli_align,
    engine_align,
    fetch_models,
)


class Shared:
    """Fake authority. Tokens stand for producer digests, not a hash algorithm."""

    def __init__(self) -> None:
        self.binding = Binding(
            ("attached", "/fixture/root", "/fixture/python", "env-a"),
            (DesiredRow("source-a@pin", "models/a", "verify", "missing"),),
        )
        self.digest = "a" * 64
        self.writes: list[DesiredRow] = []
        self.calls: list[tuple[Plan, str, object]] = []
        self.reads = 0
        self.failure: Exception | None = None

    def plan(self, requested: Binding) -> Plan:
        self.reads += 1
        return Plan(self.binding, self.digest,
                    "ready" if self.writes else "missing", bool(self.writes))

    def apply(
        self, plan: Plan, *, approved_digest: str, consent: object
    ) -> dict[str, Any]:
        self.calls.append((plan, approved_digest, consent))
        if self.failure is not None:
            raise self.failure
        assert plan == self.plan(plan.binding)
        assert approved_digest == self.digest
        if not self.writes:
            self.writes.extend(plan.binding.rows)
            self.binding = replace(self.binding, rows=tuple(
                replace(row, verification_status="verified") for row in self.binding.rows
            ))
            self.digest = "b" * 64
        return {"written": len(self.writes), "status": "ready"}


@pytest.fixture
def shared() -> Shared:
    return Shared()


def test_cli_engine_fetch_preview_parity_and_no_write_check(shared: Shared) -> None:
    requested = shared.binding
    expected = Preview("a" * 64, "missing", False)
    assert cli_align(shared, requested) == expected
    assert engine_align(shared, requested, "check") == expected
    assert fetch_models(shared, requested) == expected
    assert cli_align(shared, requested, approved_digest=shared.digest) == expected
    assert shared.reads == 4
    assert not shared.calls and not shared.writes


def test_trust_never_claims_verified_or_applies(shared: Shared) -> None:
    requested = shared.binding
    assert engine_align(shared, requested, "trust", approved_digest=shared.digest) == Preview(
        shared.digest, "unverified", False
    )
    # Even verified observations cannot turn trust into a verified result.
    shared.writes.extend(requested.rows)
    before = list(shared.writes)
    assert engine_align(shared, requested, "trust") == Preview(
        shared.digest, "unverified", False
    )
    assert shared.writes == before and not shared.calls


@pytest.mark.parametrize("route", ["cli", "engine", "fetch"])
def test_apply_routes_forward_same_plan_and_exact_consent(shared: Shared, route: str) -> None:
    requested = shared.binding
    plan = shared.plan(requested)
    consent = object()
    if route == "cli":
        result = cli_align(shared, requested, apply=True, approved_digest=plan.digest, consent=consent)
    elif route == "engine":
        result = engine_align(shared, requested, "align", approved_digest=plan.digest, consent=consent)
    else:
        result = fetch_models(shared, requested, approved_digest=plan.digest, consent=consent)
    assert result == {"written": 1, "status": "ready"}
    assert shared.calls == [(plan, plan.digest, consent)]
    assert shared.calls[0][2] is consent
    assert shared.writes == list(requested.rows)


@pytest.mark.parametrize("change", ["target", "source", "destination", "policy", "verification"])
@pytest.mark.parametrize("route", ["cli", "engine", "fetch"])
def test_changed_binding_refuses_before_apply(shared: Shared, change: str, route: str) -> None:
    requested = shared.binding
    digest = shared.digest
    if change == "target":
        shared.binding = replace(requested, target=(*requested.target[:-1], "env-b"))
    else:
        field = {"source": "source_identity", "destination": "destination",
                 "policy": "policy", "verification": "verification_status"}[change]
        shared.binding = replace(requested, rows=(replace(requested.rows[0], **{field: "changed"}),))
    # Refuse even if a buggy stand-in producer repeats the old digest.
    with pytest.raises(DraftRefusal, match="target or desired actions changed"):
        if route == "cli":
            cli_align(shared, requested, apply=True, approved_digest=digest)
        elif route == "engine":
            engine_align(shared, requested, "align", approved_digest=digest)
        else:
            fetch_models(shared, requested, approved_digest=digest)
    assert not shared.calls and not shared.writes


def test_stale_digest_and_missing_approval_refuse_without_writes(shared: Shared) -> None:
    requested = shared.binding
    old_digest = shared.digest
    shared.digest = "c" * 64
    with pytest.raises(DraftRefusal, match="digest changed"):
        cli_align(shared, requested, apply=True, approved_digest=old_digest)
    with pytest.raises(DraftRefusal, match="digest changed"):
        engine_align(shared, requested, "align", approved_digest=old_digest)
    with pytest.raises(DraftRefusal, match="digest changed"):
        fetch_models(shared, requested, approved_digest=old_digest)
    with pytest.raises(DraftRefusal, match="Explicit approval"):
        cli_align(shared, requested, apply=True, consent=("user_env",))
    with pytest.raises(DraftRefusal, match="Explicit approval"):
        engine_align(shared, requested, "align")
    assert not shared.calls and not shared.writes


def test_shared_journal_prevents_double_write_across_routes(shared: Shared) -> None:
    requested = shared.binding
    digest = shared.digest
    cli_align(shared, requested, apply=True, approved_digest=digest)
    with pytest.raises(DraftRefusal):
        engine_align(shared, requested, "align", approved_digest=digest)
    # Fresh verified rows and digest: the shared fake journal owns the no-op.
    current = shared.binding
    fresh = shared.digest
    assert engine_align(shared, current, "check") == Preview(fresh, "ready", True)
    engine_align(shared, current, "align", approved_digest=fresh)
    fetch_models(shared, current, approved_digest=fresh)
    assert len(shared.calls) == 3
    assert shared.writes == list(requested.rows)


def test_shared_apply_error_is_not_rewritten_or_retried(shared: Shared) -> None:
    failure = RuntimeError("original refusal")
    shared.failure = failure
    with pytest.raises(RuntimeError) as caught:
        cli_align(shared, shared.binding, apply=True, approved_digest=shared.digest)
    assert caught.value is failure
    assert len(shared.calls) == 1
    assert not shared.writes
