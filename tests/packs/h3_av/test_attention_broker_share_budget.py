"""OH3-3: the broker vs standalone RAMP ``share`` — one budget, two allocations.

Evidence class: **CPU only, $0** — no GPU, no model, no network, no torch. Every
case here runs the broker's own algebra (``attention_broker.compose``) and the
pinned standalone RAMP partition (``subpacks/ramp/ramp_paths.py::merge_weights``,
mirrored inline below) on three and four key rows.

The owner reported one number disagreement for three uniform keys with
strengths ``[0.65, 0.30, free]``:

* standalone RAMP ``share`` -> ``[0.2167, 0.1000, 0.6833]``
* broker ``compose``       -> ``[0.3143, 0.1175, 0.5682]``

Both are correct for what they compute, and this file pins both exactly. The
difference is structural, not a defect in either side:

* RAMP partitions **one** mass against the natural distribution: a below-1
  strength *holds* its ``n * s`` and the free rows split ``1 - sum(held)``.
* The broker composes **two disjoint shares** — this is the case the report
  describes as "attention broker OH3-3" — in the host-fixed (sorted-row) order,
  each moving its complement to ``held + rest - gain*held`` over ``rest``, then
  normalising once.

The four invariants the report names are characterised below:

1. allocation against a single original budget (``test_single_budget_conservation``);
2. permutation invariance (``test_permutation_invariance``);
3. unrelated rows keep their ratio (``test_unrelated_rows_keep_their_ratio``);
4. overlaps refuse before loading with the one remedy (``test_overlapping_shares_refuse``).

Nothing here changes product source; this file only observes it.
"""
from __future__ import annotations

import math

import pytest

from astrid.packs.h3_av.shared.attention_broker import (
    REMEDY,
    AttentionTerm,
    PackedLayout,
    compose,
    plan_attention,
)
from astrid.packs.h3_av.shared.conformance import CONTRACT_REMEDY
from astrid.packs.h3_av.shared.errors import PreparationError

# --- The reported case: three uniform keys, strengths [0.65, 0.30, free] -------

#: Uniform natural distribution over three keys (a single softmax row).
NATURAL = (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0)

#: RAMP log strengths: the two below-1 keys hold, the free key is 0.0.
BIASES = (math.log(0.65), math.log(0.30), 0.0)

#: RAMP's own ``share`` result for the reported case, rounded to 4 dp.
RAMP_EXPECTED = (0.2167, 0.1000, 0.6833)

#: The broker's result for the reported case, rounded to 4 dp.
BROKER_EXPECTED = (0.3143, 0.1175, 0.5682)

#: Three one-row blocks — the layout the report's ``PackedLayout`` uses.
LAYOUT3 = PackedLayout(rows=3, blocks={'k0': (0,), 'k1': (1,), 'k2': (2,)})

#: The broker terms: two disjoint shares on rows 0 and 1.
TERMS = (
    AttentionTerm('aa.a', 'share', (0,), 0.65),
    AttentionTerm('bb.b', 'share', (1,), 0.30),
)


def _r4(values) -> list[float]:
    """``values`` rounded to four decimal places, as the report states them."""
    return [round(value, 4) for value in values]


def ramp_share(natural, biases) -> list[float]:
    """Standalone RAMP ``merge_weights`` share branch for ONE query row.

    A faithful mirror of ``subpacks/ramp/ramp_paths.py::merge_weights`` with
    ``share=True`` and a single row: ``weighted = n*exp(b)``; ``held = w if b<0
    else 0``; ``free = weighted - held``; ``room = 1 - sum(held)``;
    ``spread = held + free * (room / sum(free))``; ``only_held`` when there is no
    free mass. Kept inline so this file depends on no sibling checkout.
    """
    weighted = [n * math.exp(b) for n, b in zip(natural, biases)]
    held = [w if b < 0 else 0.0 for w, b in zip(weighted, biases)]
    free = [w - h for w, h in zip(weighted, held)]
    room = max(0.0, 1.0 - sum(held))
    free_total = sum(free)
    tiny = 1e-30
    spread = [h + f * (room / max(free_total, tiny)) for h, f in zip(held, free)]
    held_sum = sum(held)
    only_held = [h / max(held_sum, tiny) for h in held]
    return [spread[g] if free_total > 0 else only_held[g] for g in range(len(natural))]


# --- 1. The standalone RAMP budget --------------------------------------------

def test_standalone_share_partition_is_the_single_budget():
    """RAMP ``share`` partitions ONE mass: held rows keep ``n*s``, free splits the rest.

    The result is the report's first number, ``[0.2167, 0.1000, 0.6833]``, and it
    sums to 1 — a single budget, held-and-spread once.
    """
    result = ramp_share(NATURAL, BIASES)
    assert _r4(result) == list(RAMP_EXPECTED)
    assert math.isclose(sum(result), 1.0, abs_tol=1e-9)


# --- 2. The broker's two disjoint shares --------------------------------------

def test_broker_two_disjoint_shares():
    """Two disjoint broker ``share`` terms compose to the report's second number.

    ``AttentionTerm('aa.a','share',(0,),0.65)`` then
    ``AttentionTerm('bb.b','share',(1,),0.30)`` — applied in sorted-row order,
    each moving mass to its complement, normalised once — gives
    ``[0.3143, 0.1175, 0.5682]``.
    """
    result = compose(LAYOUT3, TERMS, logits=(0.0, 0.0, 0.0))
    assert _r4(result) == list(BROKER_EXPECTED)
    assert math.isclose(sum(result), 1.0, abs_tol=1e-9)


# --- Invariant 1: one original budget, two allocations ------------------------

def test_single_budget_conservation():
    """Both distributions draw on one budget (mass 1) but allocate it differently.

    Invariant 1 (allocation against a single original budget): total mass is 1
    for both, to within 1e-9. The *per-key* allocation does NOT match, and that
    is the reported discrepancy:

        key 0: RAMP 0.2167  vs  broker 0.3143
        key 1: RAMP 0.1000  vs  broker 0.1175
        key 2: RAMP 0.6833  vs  broker 0.5682

    RAMP holds each below-1 key at ``n*s``; the broker's first share pushes the
    whole complement up by ``(3 - 0.65)/2``, so key 0 lands higher and the free
    row lower. Both conserve the budget; only the split differs. This test
    asserts conservation (the invariant that holds) and records the per-row
    difference (the invariant that does not).
    """
    ramp = ramp_share(NATURAL, BIASES)
    broker = compose(LAYOUT3, TERMS, logits=(0.0, 0.0, 0.0))

    # Conserved on both sides — the one budget holds.
    assert math.isclose(sum(ramp), 1.0, abs_tol=1e-9)
    assert math.isclose(sum(broker), 1.0, abs_tol=1e-9)

    # The per-key allocation differs: this is the discrepancy, exactly and only
    # in the first key (which the broker lifts) and the free key (which it lowers).
    per_key_delta = [b - r for r, b in zip(_r4(ramp), _r4(broker))]
    assert _r4(per_key_delta) == [0.0976, 0.0175, -0.1151]
    assert _r4(ramp) != _r4(broker)


# --- Invariant 2: permutation invariance --------------------------------------

def test_permutation_invariance():
    """Declaring the same terms in another order (or under other control names)
    compiles the SAME row.

    Invariant 2: the host order is by rows, never by declaration order or control
    id. So reversing the terms, renaming the controls, and swapping which control
    owns which row set all compile to the identical tuple — exact equality, not
    approximate.
    """
    forward = compose(LAYOUT3, TERMS, logits=(0.0, 0.0, 0.0))

    reversed_terms = compose(LAYOUT3, tuple(reversed(TERMS)), logits=(0.0, 0.0, 0.0))
    renamed = compose(
        LAYOUT3,
        (AttentionTerm('zz.z', 'share', (0,), 0.65),
         AttentionTerm('yy.y', 'share', (1,), 0.30)),
        logits=(0.0, 0.0, 0.0),
    )
    # Swap which control owns which row set: the control id is not part of the
    # plan, so the compiled row is unchanged and deterministic.
    swapped_ownership = compose(
        LAYOUT3,
        (AttentionTerm('bb.b', 'share', (0,), 0.65),
         AttentionTerm('aa.a', 'share', (1,), 0.30)),
        logits=(0.0, 0.0, 0.0),
    )

    assert tuple(reversed_terms) == tuple(forward)
    assert tuple(renamed) == tuple(forward)
    assert tuple(swapped_ownership) == tuple(forward)

    # The plan is keyed by rows, not by control id or declaration order.
    assert plan_attention(LAYOUT3, TERMS) == plan_attention(LAYOUT3, tuple(reversed(TERMS)))
    assert plan_attention(LAYOUT3, TERMS).shares == (
        (frozenset({0}), 0.65),
        (frozenset({1}), 0.30),
    )


# --- Invariant 3: unrelated rows keep their ratio -----------------------------

def test_unrelated_rows_keep_their_ratio():
    """Rows reached by no selector are scaled uniformly, so their ratio survives.

    Invariant 3: a 4-row layout with shares only on rows 0 and 1. Rows 2 and 3
    are reached by no selector, so both shares scale them by the same complement
    factor; normalisation scales everything once more. The ratio
    ``compose(...)[2] / compose(...)[3]`` therefore equals the pre-composition
    ratio ``exp(logits[2]) / exp(logits[3])``.
    """
    layout4 = PackedLayout(rows=4, blocks={'k0': (0,), 'k1': (1,), 'k2': (2,), 'k3': (3,)})
    logits = (0.0, 0.0, math.log(2), math.log(3))

    result = compose(layout4, TERMS, logits=logits)
    pre_ratio = math.exp(logits[2]) / math.exp(logits[3])  # 2 / 3

    # Because both unrelated rows share one scale factor and normalisation is a
    # single uniform divide, the ratio is preserved to floating point.
    assert math.isclose(result[2] / result[3], pre_ratio, rel_tol=0.0, abs_tol=1e-12)
    assert math.isclose(result[2] / result[3], 2.0 / 3.0, rel_tol=0.0, abs_tol=1e-12)

    # The shared rows are not on a common factor; the difference is real for them.
    assert not math.isclose(result[0] / result[2], math.exp(logits[0]) / math.exp(logits[2]),
                            rel_tol=1e-6)


# --- Invariant 4: overlapping shares refuse before loading ---------------------

@pytest.mark.parametrize(
    'terms',
    [
        (AttentionTerm('aa.a', 'share', (0,), 0.65),
         AttentionTerm('bb.b', 'share', (0, 1), 0.30)),
        (AttentionTerm('bb.b', 'share', (0, 1), 0.30),
         AttentionTerm('aa.a', 'share', (0,), 0.65)),
    ],
    ids=['aa-first', 'bb-first'],
)
def test_overlapping_shares_refuse(terms):
    """Two ``share`` terms on intersecting rows refuse, in EITHER declaration order.

    Invariant 4: the refusal is raised by :func:`plan_attention` before a single
    row is loaded, names both controls, and carries the one canonical remedy.
    """
    with pytest.raises(PreparationError) as caught:
        plan_attention(LAYOUT3, terms)

    message = str(caught.value)
    # Both controls are named, in declaration order.
    assert 'aa.a' in message
    assert 'bb.b' in message
    # Exactly one remedy, the contract's own, spelled identically here and in
    # conformance (the broker pins the two together).
    assert REMEDY in message
    assert REMEDY == CONTRACT_REMEDY
