"""OH3-3: the explicitly requested weighted partition for mixed gains.

Plan 151 ``OH3-3`` — the mixed-gain half. Owner authorization
``astrid-dev#5678#issuecomment-8114662797``: *a separately reviewed, explicitly
requested weighted partition for mixed gains, with a refusal before execution on
a host that lacks support*; existing callers keep their behaviour.

Evidence class: **CPU only, $0** — no GPU, no model, no torch, no network. Two
layers:

* the broker's own algebra (``plan_attention``/``compose``), which the new
  ``weighted_partition`` opt-in drives;
* the host seam ``attention_step.AttentionStep``, which a real caller reaches
  through ``transformer_options['attention_broker']`` /
  ``['was_ramp']['declaration']``.

``weighted_partition=True`` is the owner's rule: each reduction is held against
the one baseline and the residual is split between the remaining recipients by
their weighted baseline — the allocation RAMP's standalone ``merge_weights``
computes. It differs from the plain ``partitioned=True`` opt-in exactly in that a
full-strength gain (``1``) is a *recipient*, so a mixed declaration composes
where the single-owner ``[0, 1)`` partition cannot be requested at all.

The owner's reported case — four equal logits, three active anchors at gains
``0.65``, ``0.30`` and ``1.0`` (the third at outside strength ``0.5``) and one
free key — is:

    current host composition (unmarked shares) -> ``[0.206553, 0.083750, 0.354848, 0.354848]``
    standalone RAMP ``merge_weights`` (oracle) -> ``[0.162500, 0.075000, 0.381250, 0.381250]``

The oracle mirror below is kept inline, exactly as the parity files keep it, so
this file depends on no sibling checkout to run.
"""
from __future__ import annotations

import importlib.util
import math
import os
import sys
from dataclasses import dataclass, field
from itertools import permutations
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared import attention_step as host
from astrid.packs.h3_av.shared.attention_broker import (
    REMEDY,
    AttentionTerm,
    PackedLayout,
    compose,
    plan_attention,
)
from astrid.packs.h3_av.shared.errors import PreparationError

# --- The caller's ABI (Steerable-Motion ``subpacks/ramp/ramp_paths.py``) -------
BROKER_KEY = 'attention_broker'
CONTEXT_KEY = 'was_ramp'
CONTROL = 'ramp.share'

#: The owner's reported case: three active anchors over the first three of four
#: uniform keys; the fourth is the free key. Anchors A (=0.65) and B (=0.30) are
#: reductions; C (=1.0) is the full-strength anchor — its ``outside_strength`` of
#: ``0.5`` is what keeps it active while its gain is exactly ``1``.
LAYOUT = PackedLayout(rows=4, blocks={'k0': (0,), 'k1': (1,), 'k2': (2,), 'free': (3,)})
LOGITS = (0.0, 0.0, 0.0, 0.0)
GAINS = (0.65, 0.30, 1.0)

#: The current host composition the owner reports, to six decimals.
CURRENT_EXPECTED = (0.206553, 0.083750, 0.354848, 0.354848)
#: The standalone allocator's allocation, to six decimals.
ORACLE_EXPECTED = (0.162500, 0.075000, 0.381250, 0.381250)
#: The same rule with the full-strength gain lifted past ``1`` (the owner's check).
GAIN_1_2_EXPECTED = (0.162500, 0.075000, 0.415909, 0.346591)


def r6(values) -> tuple:
    """``values`` rounded to six decimal places, as the report states them."""
    return tuple(round(value, 6) for value in values)


def ramp_merge_weights(natural, gains) -> list:
    """Standalone RAMP ``merge_weights`` share branch for ONE query row.

    A faithful mirror of ``subpacks/ramp/ramp_paths.py::merge_weights`` with
    ``share=True``: ``weighted = n*exp(b)`` (here ``b = log(gain)``);
    ``held = w if gain < 1 else 0``; ``free = weighted - held``;
    ``room = 1 - sum(held)``; ``spread = held + free * (room / sum(free))``;
    ``only_held`` when there is no free mass. ``natural`` is the softmax over
    the same keys the broker's ``compose`` starts from.
    """
    weighted = [n * g for n, g in zip(natural, gains)]
    held = [w if g < 1.0 else 0.0 for w, g in zip(weighted, gains)]
    free = [w - h for w, h in zip(weighted, held)]
    free_total = math.fsum(free)
    if not free_total:
        held_total = math.fsum(held)
        return [h / held_total for h in held]
    spread = max(0.0, 1.0 - math.fsum(held)) / free_total
    return [h + f * spread for h, f in zip(held, free)]


def weighted_terms(gains=GAINS) -> tuple:
    """One ``share`` per gain on disjoint rows, all opting into the weighted mode."""
    return tuple(AttentionTerm(CONTROL, 'share', (index,), gain, weighted_partition=True)
                 for index, gain in enumerate(gains))


def unmarked_terms(gains=GAINS) -> tuple:
    """The same shares with no opt-in — the caller as it stood before this change."""
    return tuple(AttentionTerm(CONTROL, 'share', (index,), gain)
                 for index, gain in enumerate(gains))


# --- 1. The reported case: the current composition, and the oracle ------------

def test_the_reported_mixed_case_is_the_current_broker_number():
    """The unmarked composition keeps the number the owner reported."""
    row = compose(LAYOUT, unmarked_terms(), logits=LOGITS)
    assert r6(row) == CURRENT_EXPECTED
    assert r6(row) != ORACLE_EXPECTED


def test_the_weighted_partition_reproduces_the_standalone_allocator():
    """The opt-in closes the gap: the row is the standalone ``merge_weights`` split."""
    row = compose(LAYOUT, weighted_terms(), logits=LOGITS)
    assert r6(row) == ORACLE_EXPECTED
    assert row == pytest.approx(ramp_merge_weights((0.25,) * 4, GAINS + (1.0,)))
    assert math.isclose(math.fsum(row), 1.0, abs_tol=1e-12)


def test_a_gain_of_one_is_a_recipient_not_a_reduction():
    """The full-strength anchor splits the residual with the free key, not the held pair."""
    row = compose(LAYOUT, weighted_terms(), logits=LOGITS)
    # rows 2 (the gain-1.0 anchor) and 3 (the free key) are equal, by construction.
    assert row[2] == pytest.approx(row[3])
    assert row[0] == pytest.approx(0.25 * 0.65)
    assert row[1] == pytest.approx(0.25 * 0.30)


def test_a_gain_above_one_stays_a_recipient():
    """Gain ``1.2`` (the owner's check): above one behaves like one — a recipient."""
    row = compose(LAYOUT, weighted_terms((0.65, 0.30, 1.2)), logits=LOGITS)
    assert r6(row) == GAIN_1_2_EXPECTED
    assert row == pytest.approx(ramp_merge_weights((0.25,) * 4, (0.65, 0.30, 1.2, 1.0)))
    assert math.isclose(math.fsum(row), 1.0, abs_tol=1e-12)


def test_the_weighted_row_is_permutation_invariant():
    """A declaration reorder cannot move the row: the split is one set, not an order."""
    for order in permutations(weighted_terms()):
        assert r6(compose(LAYOUT, order, logits=LOGITS)) == ORACLE_EXPECTED


def test_reversing_the_gains_reverses_the_recipients():
    """The owner's reversal: swap the two held gains and their retained masses swap."""
    reversed_terms = (
        AttentionTerm(CONTROL, 'share', (0,), 0.30, weighted_partition=True),
        AttentionTerm(CONTROL, 'share', (1,), 0.65, weighted_partition=True),
        AttentionTerm(CONTROL, 'share', (2,), 1.0, weighted_partition=True),
    )
    row = compose(LAYOUT, reversed_terms, logits=LOGITS)
    assert row == pytest.approx(ramp_merge_weights((0.25,) * 4, (0.30, 0.65, 1.0, 1.0)))
    assert r6(row) == (0.075000, 0.162500, 0.381250, 0.381250)


# --- 2. Masking, exclusion and the all-held edge ------------------------------

def test_a_masked_free_row_makes_the_held_pair_renormalize_only():
    row = compose(LAYOUT, weighted_terms(), logits=LOGITS, mask=(0.0, 0.0, 0.0, -math.inf))
    assert r6(row) == (0.216667, 0.100000, 0.683333, 0.0)


def test_a_hard_zero_row_stays_zero_and_is_never_a_recipient():
    row = compose(LAYOUT, weighted_terms(), logits=LOGITS, excluded=(3,))
    assert row[3] == 0.0
    assert r6(row) == (0.216667, 0.100000, 0.683333, 0.0)


def test_no_free_row_renormalizes_only_the_held_mass():
    layout = PackedLayout(rows=2, blocks={'k0': (0,), 'k1': (1,)})
    terms = (AttentionTerm(CONTROL, 'share', (0,), 0.65, weighted_partition=True),
             AttentionTerm(CONTROL, 'share', (1,), 0.30, weighted_partition=True))
    assert compose(layout, terms, logits=(0.0, 0.0)) == pytest.approx((0.65 / 0.95, 0.30 / 0.95))


# --- 3. The opt-in is one control's, and malformed requests refuse ------------

@pytest.mark.parametrize('build', [
    lambda: AttentionTerm(CONTROL, 'pull', (0,), 0.5, weighted_partition=True),
    lambda: AttentionTerm(CONTROL, 'share', (0,), 0.5, joint='g', weighted_partition=True),
    lambda: AttentionTerm(CONTROL, 'share', (0,), -0.5, weighted_partition=True),
    lambda: AttentionTerm(CONTROL, 'share', (0,), 0.5, partitioned=True, weighted_partition=True),
    lambda: AttentionTerm(CONTROL, 'share', (0,), 0.5, weighted_partition=1),
])
def test_a_malformed_weighted_opt_in_refuses_at_construction(build):
    with pytest.raises(PreparationError):
        build()


@pytest.mark.parametrize('rival', [
    lambda: AttentionTerm('other', 'share', (1,), 0.2),
    lambda: AttentionTerm('other', 'share', (1,), 0.2, weighted_partition=True),
    lambda: AttentionTerm(CONTROL, 'share', (1,), 0.2),
    lambda: AttentionTerm(CONTROL, 'share', (1,), 0.2, partitioned=True),
])
def test_a_competing_share_refuses_before_loading(rival):
    with pytest.raises(PreparationError) as caught:
        plan_attention(LAYOUT, [AttentionTerm(CONTROL, 'share', (0,), 0.65, weighted_partition=True),
                                rival()])
    assert str(caught.value).count(REMEDY) == 1


def test_one_declaration_cannot_mix_the_two_opt_ins():
    with pytest.raises(PreparationError) as caught:
        plan_attention(LAYOUT, [AttentionTerm(CONTROL, 'share', (0,), 0.65, weighted_partition=True),
                                AttentionTerm(CONTROL, 'share', (1,), 0.30, partitioned=True)])
    assert str(caught.value).count(REMEDY) == 1


def test_one_control_mixing_both_opt_ins_names_itself_once():
    """One control's two shares carry one opt-in each: the refusal names it once."""
    with pytest.raises(PreparationError) as caught:
        plan_attention(LAYOUT, [AttentionTerm(CONTROL, 'share', (0,), 0.5, partitioned=True),
                                AttentionTerm(CONTROL, 'share', (1,), 0.5, weighted_partition=True)])
    message = str(caught.value)
    assert f'{CONTROL} and {CONTROL}' not in message
    assert message.count(CONTROL) == 1
    assert message.count(REMEDY) == 1


# --- 4. The plain opt-in and the unmarked path are unchanged ------------------

def test_the_plain_partition_is_unchanged_for_fractional_gains():
    layout = PackedLayout(rows=3, blocks={'k0': (0,), 'k1': (1,), 'k2': (2,)})
    terms = (AttentionTerm(CONTROL, 'share', (0,), 0.65, partitioned=True),
             AttentionTerm(CONTROL, 'share', (1,), 0.30, partitioned=True))
    assert compose(layout, terms, logits=(0.0, 0.0, 0.0)) == pytest.approx((0.65 / 3, 0.30 / 3, 2.05 / 3))


def test_the_plain_partition_still_refuses_a_full_strength_gain():
    with pytest.raises(PreparationError):
        AttentionTerm(CONTROL, 'share', (0,), 1.0, partitioned=True)


def test_the_plan_carries_the_chosen_opt_in_and_not_the_other():
    plan = plan_attention(LAYOUT, weighted_terms())
    assert plan.weighted_partition is True
    assert plan.partitioned is False
    assert plan_attention(LAYOUT, (AttentionTerm(CONTROL, 'share', (0,), 0.5, partitioned=True),)
                          ).weighted_partition is False


# --- 5. The host seam carries the opt-in, and a legacy host refuses -----------

def compose_through_step(terms, layout=LAYOUT, logits=LOGITS):
    """Deliver a declaration on the host's own slot and compose through ``AttentionStep``."""
    step = host.AttentionStep(layout)
    options = step.options()
    options[CONTEXT_KEY] = {host.DECLARATION_FIELD: tuple(terms)}
    return step, step.compose(logits, options)


def test_the_weighted_opt_in_survives_the_host_seam():
    assert host.BROKER_KEY == BROKER_KEY
    assert host.DECLARATION_SLOT == CONTEXT_KEY
    assert host.DECLARATION_FIELD == 'declaration'
    step = host.AttentionStep(LAYOUT)
    options = step.options()
    options[CONTEXT_KEY] = {host.DECLARATION_FIELD: weighted_terms()}
    assert r6(step.compose(LOGITS, options)) == ORACLE_EXPECTED
    assert step.plan(options).weighted_partition is True


def host_supports_weighted(broker) -> bool:
    """True when the host's own term class takes the ``weighted_partition`` keyword."""
    return 'weighted_partition' in getattr(broker.AttentionTerm, '__dataclass_fields__', {})


class RampBrokerError(RuntimeError):
    """The caller's refusal when the host cannot honour what it asks for."""


#: The caller's one remedy, verbatim from ``ramp_paths.py::BROKER_REMEDY``.
BROKER_REMEDY = 'install the host H3 attention broker so Apply RAMP can declare its share'


class MixedGainCaller:
    """``AnchorAttention.declaration`` at the caller's ABI, mixed gains included.

    Fractional-only gains still mark every term ``partitioned=True`` (unchanged).
    A mixed declaration asks for the weighted mode *only* when the host's own
    term class accepts it; otherwise the caller refuses before the run — the
    owner's "refusal before execution on a host that lacks support".
    """

    def __init__(self, gains):
        self.gains = [(float(gain), tuple(sorted(rows))) for gain, rows in gains]

    def declaration(self, broker):
        gains = sorted(self.gains, key=lambda term: term[0])
        if all(0.0 <= gain < 1.0 for gain, _ in gains):
            return tuple(broker.AttentionTerm(control=CONTROL, mode='share', rows=rows,
                                              amount=gain, partitioned=True)
                         for gain, rows in gains)
        if not host_supports_weighted(broker):
            raise RampBrokerError(
                f'RAMP: the host attention broker declares no weighted partition for a '
                f'mixed-gain share of {CONTROL}; {BROKER_REMEDY}')
        return tuple(broker.AttentionTerm(control=CONTROL, mode='share', rows=rows,
                                          amount=gain, weighted_partition=True)
                     for gain, rows in gains)

    def wrapper(self, executor, transformer_options):
        broker = transformer_options.get(BROKER_KEY)
        if broker is None or not hasattr(broker, 'AttentionTerm'):
            raise RampBrokerError(
                f'RAMP: nothing on transformer_options[{BROKER_KEY!r}] declares an attention term')
        transformer_options[CONTEXT_KEY] = {'declaration': self.declaration(broker)}
        try:
            return executor(transformer_options)
        finally:
            transformer_options.pop(CONTEXT_KEY, None)


@dataclass(frozen=True)
class LegacyTerm:
    """A host term class from before the weighted opt-in — it takes no such keyword."""

    control: str
    mode: str
    rows: tuple
    amount: float = 0.0
    joint: str | None = None
    partitioned: bool = field(default=False, kw_only=True)


class LegacyBroker:
    """A legacy host: it publishes a term class that predates ``weighted_partition``."""

    AttentionTerm = LegacyTerm


def run_through_host(caller, layout=LAYOUT, logits=LOGITS):
    step = host.AttentionStep(layout)
    options = step.options()

    def executor(opts):
        return step.compose(logits, opts)

    return caller.wrapper(executor, options)


def test_the_caller_delivers_the_weighted_opt_in_through_the_seam():
    row = run_through_host(MixedGainCaller([(0.65, (0,)), (0.30, (1,)), (1.0, (2,))]))
    assert r6(row) == ORACLE_EXPECTED


def test_a_legacy_host_refuses_before_execution():
    caller = MixedGainCaller([(0.65, (0,)), (0.30, (1,)), (1.0, (2,))])
    ran = []

    def executor(opts):
        ran.append(opts)

    with pytest.raises(RampBrokerError) as caught:
        caller.wrapper(executor, {BROKER_KEY: LegacyBroker()})
    message = str(caught.value)
    assert ran == []                     # refused before the run is entered
    assert CONTROL in message            # the control that asked
    assert message.count(BROKER_REMEDY) == 1
    assert not host_supports_weighted(LegacyBroker())


def test_a_fractional_only_caller_never_needs_the_new_opt_in():
    """A legacy host still serves a caller that never asks for the weighted mode."""
    caller = MixedGainCaller([(0.65, (0,)), (0.30, (1,))])
    terms = caller.declaration(LegacyBroker())
    assert [term.partitioned for term in terms] == [True, True]
    assert all(not hasattr(term, 'weighted_partition') for term in terms)


# --- 6. The REAL RAMP caller reaches the new step -----------------------------

#: The sibling Steerable-Motion checkout, overridable for a different pairing.
SM_ROOT = Path(os.environ.get(
    'ASTRID_STEERABLE_MOTION',
    Path(__file__).resolve().parents[4] / 'Steerable-Motion'))


def load_real_ramp():
    """The real ``subpacks/ramp/ramp_paths.py``, or ``None`` when no checkout is present."""
    path = SM_ROOT / 'subpacks' / 'ramp' / 'ramp_paths.py'
    if not path.exists():
        return None
    name = '_oh3_real_ramp_paths'
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def ramp_spec(ramp, *, index, strength, outside_strength=1.0):
    """One ``AnchorAttention`` anchor spec, RAMP's own shape."""
    return dict(reference='Picture', index=index, strength=strength, late_strength=strength,
                binding=1.0, body='latent', clip_start=0.0, clip_end=1.0,
                outside_strength=outside_strength)


def test_the_real_ramp_caller_delivers_the_weighted_opt_in_through_the_seam():
    ramp = load_real_ramp()
    if ramp is None:
        pytest.skip(f'no Steerable-Motion checkout at {SM_ROOT}')
    anchors = [ramp_spec(ramp, index=1, strength=0.65),
               ramp_spec(ramp, index=2, strength=0.30),
               # the third anchor is active at gain 1 only because it is not neutral
               ramp_spec(ramp, index=3, strength=1.0, outside_strength=0.5)]
    rows = {('Picture', 1): (0,), ('Picture', 2): (1,), ('Picture', 3): (2,)}
    caller = ramp.AnchorAttention(anchors, rows=rows)

    step = host.AttentionStep(LAYOUT)
    options = step.options()
    seen = {}

    def executor(opts):
        seen['terms'] = step.declaration(opts)
        return step.compose(LOGITS, opts)

    row = caller.wrapper(executor, options)

    assert r6(row) == ORACLE_EXPECTED
    # the delivered declaration carries the opt-in, not the single-owner partition
    assert all(term.weighted_partition for term in seen['terms'])
    assert all(not term.partitioned for term in seen['terms'])


def test_the_real_ramp_caller_leaves_no_declaration_behind():
    ramp = load_real_ramp()
    if ramp is None:
        pytest.skip(f'no Steerable-Motion checkout at {SM_ROOT}')
    anchors = [ramp_spec(ramp, index=1, strength=0.65),
               ramp_spec(ramp, index=2, strength=1.0, outside_strength=0.5)]
    rows = {('Picture', 1): (0,), ('Picture', 2): (1,)}
    caller = ramp.AnchorAttention(anchors, rows=rows)
    step = host.AttentionStep(PackedLayout(rows=3, blocks={'k0': (0,), 'k1': (1,), 'k2': (2,)}))
    options = step.options()
    caller.wrapper(lambda opts: None, options)
    assert CONTEXT_KEY not in options
    assert options[host.BROKER_KEY] is step.broker
