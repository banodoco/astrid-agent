"""Executable WS-16 draft contract, with fake F4 and WS-3 only."""
import json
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


def test_fetch_models_command_reads_and_applies_through_the_shared_seam(monkeypatch, capsys):
    """The fetch-models command calls the seam's plan and apply, not a second path."""
    from types import SimpleNamespace

    from astrid.core.generation import asset_gaps

    plan = {'entry': 'z-image', 'mode': 't2i', 'target': 'http://127.0.0.1:8188',
            'files': [{'file': 'a.bin', 'folder': '/tmp/models', 'url': 'https://huggingface.co/x/a.bin',
                       'bytes': 3, 'sha256': 'b' * 64}],
            'present': [], 'manual': [], 'total_bytes': 3, 'margin_bytes': 1, 'free_bytes': 9,
            'peak_bytes': 6, 'partial_bytes': [], 'space_ok': True, 'plan_sha256': 'c' * 64}
    applied, reads = [], []
    monkeypatch.setattr(asset_gaps, 'plan_attached_model_download',
                        lambda *args, **kwargs: reads.append('plan') or plan)
    monkeypatch.setattr(asset_gaps, 'apply_attached_model_download',
                        lambda *args, plan_sha256, **kwargs: applied.append(plan_sha256) or {
                            'downloaded': [{'file': 'a.bin', 'folder': '/tmp/models'}], 'next_step': 'done'})
    args = SimpleNamespace(entry='z-image', mode='t2i', comfy_url='http://127.0.0.1:8188',
                           apply='c' * 64, json=True)

    assert asset_gaps.main(args) == 0
    assert applied == ['c' * 64]
    assert len(reads) == 2  # the binding read, then the seam's own plan read
    assert json.loads(capsys.readouterr().out)['next_step'] == 'done'


def test_fetch_models_command_keeps_its_refusal_for_a_stale_digest(monkeypatch, capsys):
    from types import SimpleNamespace

    from astrid.core.generation import asset_gaps

    plan = {'entry': 'z-image', 'mode': 't2i', 'target': 'http://127.0.0.1:8188', 'files': [],
            'plan_sha256': 'c' * 64}
    monkeypatch.setattr(asset_gaps, 'plan_attached_model_download', lambda *args, **kwargs: plan)
    monkeypatch.setattr(asset_gaps, 'apply_attached_model_download',
                        lambda *args, **kwargs: pytest.fail('stale plan applied'))
    args = SimpleNamespace(entry='z-image', mode='t2i', comfy_url='http://127.0.0.1:8188',
                           apply='d' * 64, json=True)

    assert asset_gaps.main(args) == 1
    assert json.loads(capsys.readouterr().err)['error']['code'] == 'plan_changed'


def test_align_command_reads_and_applies_through_the_shared_seam(monkeypatch, capsys):
    """The align command calls the same seam for its read-only report and its apply."""
    from types import SimpleNamespace

    from astrid.core.generation import asset_alignment as alignment

    report = {'target': {'root': '/tmp/engine', 'models_lock_sha256': 'e' * 64},
              'entries': [{'id': 'fake', 'modes': [{
                  'mode': 't2i',
                  'models': [{'destination': 'diffusion_models/a.safetensors', 'status': 'missing',
                               'source_url': 'https://huggingface.co/x/a.safetensors'}],
                  'node_packs': [], 'unlocked': [], 'missing_nodes': [], 'missing_model_choices': []}]}],
              'status': 'not_ready', 'applied': False}
    calls = []

    def fake_align(**kwargs):
        calls.append(kwargs['apply'])
        return {**report, 'applied': kwargs['apply'], 'status': 'ready' if kwargs['apply'] else 'not_ready'}

    monkeypatch.setattr(alignment, 'align', fake_align)
    args = SimpleNamespace(entry='fake', all=False, apply=True, consent=['user_env'], json=True)

    assert alignment.main(args) == 0
    assert calls == [False, False, True]  # the binding read, the seam's plan, its apply
    assert json.loads(capsys.readouterr().out)['applied'] is True
