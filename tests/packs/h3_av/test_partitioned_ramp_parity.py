"""OH3-3: the partitioned broker row equals the standalone RAMP ``share`` split.

Evidence class: **CPU only, $0** — no GPU, no model, no network, no torch. Every
case runs the broker's own algebra (``plan_attention``/``compose``) and mirrors
the standalone RAMP ``share`` partition (``subpacks/ramp/ramp_paths.py``,
``merge_weights``) inline, kept so this file depends on no sibling checkout.

The owner reported one number disagreement for three uniform keys with
strengths ``[0.65, 0.30, free]``:

    standalone RAMP ``share``                 -> ``[0.2167, 0.1000, 0.6833]``
    broker ``compose`` (two unmarked shares)  -> ``[0.3143, 0.1175, 0.5682]``

``AttentionTerm(..., partitioned=True)`` is the opt-in that closes the gap: one
control marks its disjoint shares so every retained mass is taken against the
single natural baseline and the freed mass reaches only the unheld row. This
file pins, against the broker API alone:

* the partitioned composition reproduces the standalone RAMP allocation for the
  reported case, to the four decimals the report states;
* the same terms left unmarked still give the reported broker number, so the
  flag — not the composition order — is what moves the row;
* a declaration reorder cannot move the partitioned row;
* a competing ``share`` (another control, or an overlap) refuses through
  ``plan_attention`` before any logit is read, in the one-remedy spelling.

The host seam that would admit such a declaration lives in a separate change
(``attention_host``); this file stays on the broker API so it needs no host
module to run.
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
from astrid.packs.h3_av.shared.errors import PreparationError

# --- The reported case: three uniform keys, strengths [0.65, 0.30, free] ------
NATURAL = (1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0)
BIASES = (math.log(0.65), math.log(0.30), 0.0)

#: Three one-row blocks — the layout the report's ``PackedLayout`` uses.
LAYOUT = PackedLayout(rows=3, blocks={'k0': (0,), 'k1': (1,), 'k2': (2,)})
LOGITS = (0.0, 0.0, 0.0)

#: RAMP's own ``share`` result for the reported case, rounded to 4 dp.
RAMP_EXPECTED = (0.2167, 0.1000, 0.6833)
#: The broker's two-unmarked-shares result for the reported case, rounded to 4 dp.
BROKER_EXPECTED = (0.3143, 0.1175, 0.5682)
#: The partition's exact rationals: held rows keep ``n * s``, the free row takes
#: ``1 - sum(held) = 1 - 0.95/3 = 2.05/3``.
RAMP_EXACT = (0.65 / 3, 0.30 / 3, 2.05 / 3)


def _r4(values) -> tuple:
    """``values`` rounded to four decimal places, as the report states them."""
    return tuple(round(value, 4) for value in values)


def ramp_share(natural, biases) -> list:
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


def partitioned_terms() -> tuple:
    """One ``share`` per gain on disjoint rows, all marked ``partitioned=True``."""
    return (
        AttentionTerm('ramp.share', 'share', (0,), 0.65, partitioned=True),
        AttentionTerm('ramp.share', 'share', (1,), 0.30, partitioned=True),
    )


def unmarked_terms() -> tuple:
    """The same two shares with the opt-in dropped — the caller as it stands today."""
    return (
        AttentionTerm('ramp.share', 'share', (0,), 0.65),
        AttentionTerm('ramp.share', 'share', (1,), 0.30),
    )


# --- 1. The partition reproduces the standalone RAMP allocation ---------------

def test_partitioned_composition_reproduces_the_standalone_ramp_allocation():
    row = compose(LAYOUT, partitioned_terms(), logits=LOGITS)
    assert row == pytest.approx(RAMP_EXACT)
    assert _r4(row) == RAMP_EXPECTED
    assert row == pytest.approx(ramp_share(NATURAL, BIASES))
    assert math.isclose(sum(row), 1.0, abs_tol=1e-9)


def test_unmarked_shares_still_give_the_reported_broker_number():
    """The opt-in is load-bearing: unmarked, the same terms give the other number."""
    row = compose(LAYOUT, unmarked_terms(), logits=LOGITS)
    assert _r4(row) == BROKER_EXPECTED
    assert _r4(row) != RAMP_EXPECTED


def test_a_declaration_reorder_cannot_move_the_partitioned_row():
    terms = partitioned_terms()
    for order in (terms, terms[::-1]):
        row = compose(LAYOUT, order, logits=LOGITS)
        assert _r4(row) == RAMP_EXPECTED


def test_the_partition_is_reached_through_the_plan_not_the_declaration_order():
    plan = plan_attention(LAYOUT, partitioned_terms())
    assert plan.partitioned is True
    assert plan.shares == ((frozenset({0}), 0.65), (frozenset({1}), 0.30))


# --- 2. A competing share refuses through the plan, before any logit is read ---

@pytest.mark.parametrize('competitor', [
    AttentionTerm('other.share', 'share', (2,), 0.2),                     # another control
    AttentionTerm('other.share', 'share', (0,), 0.2),                     # another control, overlap
    AttentionTerm('ramp.share', 'share', (0,), 0.2),                      # same control, overlap
    AttentionTerm('ramp.share', 'share', (0,), 0.2, partitioned=True),    # a split partition
])
def test_a_competing_share_refuses_before_any_logit_is_read(competitor):
    with pytest.raises(PreparationError) as caught:
        # No logits are supplied: the refusal must come from the plan, not the load.
        compose(LAYOUT, partitioned_terms() + (competitor,), logits=())
    message = str(caught.value)
    assert 'competing redistribution' in message or 'both share the attention rows' in message
    assert 'logits' not in message
    assert message.endswith(REMEDY) and message.count(REMEDY) == 1


def test_the_same_competing_share_is_admitted_once_the_partition_is_dropped():
    """The partition, not the overlap alone, is what refuses a rival redistribution."""
    terms = unmarked_terms() + (AttentionTerm('other.share', 'share', (2,), 0.2),)
    plan = plan_attention(LAYOUT, terms)
    assert plan.partitioned is False and len(plan.shares) == 3
