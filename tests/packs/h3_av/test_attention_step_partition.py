"""OH3-3: the RAMP caller's partitioned declaration composed through the HOST seam.

Evidence class: **before the wire freeze** — disposable CPU fixtures only. No GPU,
no model, no network, no ``torch``: the packed layout is a plain row count and the
composition runs the broker's own algebra on tiny rows.

``test_partitioned_ramp_parity.py`` proves the partition at the algebra's API
(``compose``/``plan_attention``). ``test_ramp_paths.py`` in ``Steerable-Motion``
proves the real caller against the real broker on the caller's own branch. This
file closes the third seam the owner asked for: a RAMP-shaped caller declaration
carried **through the host seam** (``attention_step.AttentionStep``), the module
the H3 pack execution path actually publishes and reads on a step's
``transformer_options``.

The caller is reproduced at its real ABI (``Steerable-Motion``
``subpacks/ramp/ramp_paths.py``, ``AnchorAttention``): it reads the host broker
off ``transformer_options['attention_broker']``, leaves ``{'declaration': terms}``
on ``transformer_options['was_ramp']``, runs the executor while that declaration
is live, and takes it back on exit. The host seam publishes the broker, and the
executor the caller is handed is the step's own ``compose`` — so the row the
caller returns is the host's single admission of what it declared.

Covered, per the owner ruling (`astrid-dev#5678/8107817148`): distinct strengths,
reversed order, masking, all-held, a gain of ``1`` beside a fractional gain, a
competing control's refusal, the unmarked path old consumers still take, and the
installed ABI at the receiving head.
"""
from __future__ import annotations

from itertools import permutations
from math import inf, log

import pytest

from astrid.packs.h3_av.shared import attention_step as host
from astrid.packs.h3_av.shared.attention_broker import REMEDY, AttentionTerm, PackedLayout
from astrid.packs.h3_av.shared.errors import PreparationError

# --- The real caller's ABI (Steerable-Motion `subpacks/ramp/ramp_paths.py`) ---
# The caller reads the host broker off this key, leaves its declaration under this
# key/field, and names the contribution this control owns.
BROKER_KEY = "attention_broker"
CONTEXT_KEY = "was_ramp"
CONTROL = "ramp"


class RampBrokerError(RuntimeError):
    """RAMP's own refusal when nothing on the slot declares a term."""


class RampCaller:
    """``AnchorAttention``'s declaration + wrapper, at the caller's real ABI.

    ``gains`` is one ``(gain, rows)`` per distinct strength — exactly the
    ``by_gain`` map ``AnchorAttention.declaration`` builds. Each declared ``share``
    opts into the host's single-owner partition **while every gain is in ``[0, 1)``**.
    A mixed declaration — a full-strength ``1`` beside a fractional gain — asks for
    the host's explicit **weighted** partition instead: each reduction is held
    against the one baseline and the residual is split between the remaining
    recipients by their weighted baseline.
    """

    def __init__(self, gains):
        self.gains = [(float(gain), tuple(sorted(rows))) for gain, rows in gains]

    def declaration(self, broker):
        gains = sorted(self.gains, key=lambda term: term[0])
        if all(0.0 <= gain < 1.0 for gain, _ in gains):
            return tuple(
                broker.AttentionTerm(control=CONTROL, mode="share", rows=rows,
                                     amount=gain, partitioned=True)
                for gain, rows in gains
            )
        return tuple(
            broker.AttentionTerm(control=CONTROL, mode="share", rows=rows,
                                 amount=gain, weighted_partition=True)
            for gain, rows in gains
        )

    def wrapper(self, executor, transformer_options):
        broker = transformer_options.get(BROKER_KEY)
        if broker is None or not hasattr(broker, "AttentionTerm"):
            raise RampBrokerError(
                f"RAMP: nothing on transformer_options[{BROKER_KEY!r}] declares "
                "an attention term")
        transformer_options[CONTEXT_KEY] = {"declaration": self.declaration(broker)}
        try:
            return executor(transformer_options)
        finally:
            transformer_options.pop(CONTEXT_KEY, None)


def run_through_host(layout, caller, logits, *, mask=(), excluded=()):
    """Drive a caller declaration through ``AttentionStep`` — the host's own seam.

    Publish the broker on the step's options, hand the caller the step's compose
    as its executor, and return the composed row. Every row the caller names is
    resolved against ``layout`` by the step, not by the caller.
    """
    step = host.AttentionStep(layout)
    options = step.options()

    def executor(opts):
        return step.compose(logits, opts, mask=mask, excluded=excluded)

    return caller.wrapper(executor, options)


# --- The reported case: three uniform keys, strengths [0.65, 0.30, free] ------
RAMP_LAYOUT = PackedLayout(rows=3, blocks={"k0": (0,), "k1": (1,), "k2": (2,)})
RAMP_LOGITS = (0.0, 0.0, 0.0)


def r4(values) -> tuple:
    return tuple(round(value, 4) for value in values)


# --- 1. Distinct strengths reproduce the standalone RAMP allocation -----------

def test_distinct_strengths_compose_to_the_standalone_ramp_allocation():
    row = run_through_host(RAMP_LAYOUT, RampCaller([(0.65, (0,)), (0.30, (1,))]),
                           RAMP_LOGITS)
    # Held rows keep n_i * s_i; the free row takes 1 - sum(held) = 1 - 0.95/3.
    assert row == pytest.approx((0.65 / 3, 0.30 / 3, 2.05 / 3))
    assert r4(row) == (0.2167, 0.1000, 0.6833)
    assert sum(row) == pytest.approx(1.0)


def test_a_declaration_reorder_cannot_move_the_partitioned_row():
    caller_terms = [(0.65, (0,)), (0.30, (1,))]
    for order in permutations(caller_terms):
        row = run_through_host(RAMP_LAYOUT, RampCaller(order), RAMP_LOGITS)
        assert r4(row) == (0.2167, 0.1000, 0.6833)


# --- 2. Masking and exclusion are applied before the partition ----------------

def test_masking_the_free_row_renormalizes_only_the_held_mass():
    # Row 2 masked away: no free mass remains, so the held rows renormalize.
    row = run_through_host(RAMP_LAYOUT, RampCaller([(0.65, (0,)), (0.30, (1,))]),
                           RAMP_LOGITS, mask=(0.0, 0.0, -inf))
    assert row == pytest.approx((0.65 / 0.95, 0.30 / 0.95, 0.0))


def test_a_hard_exclusion_holds_a_pull_and_the_partition():
    layout = PackedLayout(rows=5, blocks={"a": (0, 1), "b": (2, 3, 4)})
    # Pull doubles key 0; key 3 masked, key 4 hard-excluded; partition holds
    # rows {0,1} and {2,3}. Both the pull and the two held groups survive.
    step = host.AttentionStep(layout)
    options = step.options()
    options[CONTEXT_KEY] = {"declaration": (
        AttentionTerm(CONTROL, "share", (0, 1), 0.65, partitioned=True),
        AttentionTerm(CONTROL, "share", (2, 3), 0.30, partitioned=True),
        AttentionTerm("push", "pull", (0,), log(2)),
    )}
    row = step.compose((0.0,) * 5, options, mask=(0.0, 0.0, 0.0, -inf, 0.0), excluded=(4,))
    # Logits [0,0,0,0,0], pull on row 0, row 3 masked, row 4 hard-excluded:
    # weights before partition = [2, 1, 1, 0, 0]. Held mass over the four held
    # rows (0,1 by 0.65; 2,3 by 0.30) = 2*0.65 + 1*0.65 + 1*0.30 + 0 = 2.25, and
    # no free row is live, so the held mass renormalizes: 1.30 : 0.65 : 0.30.
    assert row == pytest.approx((1.30 / 2.25, 0.65 / 2.25, 0.30 / 2.25, 0.0, 0.0))


# --- 3. All-held: no free row, so only the held mass renormalizes -------------

def test_all_held_rows_renormalize_only_the_held_mass():
    layout = PackedLayout(rows=2, blocks={"k0": (0,), "k1": (1,)})
    row = run_through_host(layout, RampCaller([(0.65, (0,)), (0.30, (1,))]), (0.0, 0.0))
    assert row == pytest.approx((0.65 / 0.95, 0.30 / 0.95))


# --- 4. A gain of 1 beside a fractional gain: the weighted partition ----------

def test_a_gain_of_one_beside_a_fractional_gain_asks_for_the_weighted_partition():
    layout = PackedLayout(rows=3, blocks={"k0": (0,), "k1": (1,), "k2": (2,)})
    caller = RampCaller([(1.0, (0,)), (0.5, (1,))])
    terms = caller.declaration(host.AttentionBroker())
    assert [term.partitioned for term in terms] == [False, False]         # not the single-owner one
    assert [term.weighted_partition for term in terms] == [True, True]    # the weighted one
    assert [term.amount for term in terms] == [0.5, 1.0]
    # Held rows keep n*s off the one baseline (row 1 holds 1/3 * 0.5); the gain-1
    # row (row 0) and the free row (row 2) split the residual 1 - 1/6 by their
    # weighted baseline (both 1/3): 1/3 * (5/6)/(2/3) = 5/12.
    row = run_through_host(layout, caller, (0.0, 0.0, 0.0))
    assert row == pytest.approx((5 / 12, 1 / 6, 5 / 12))


def test_a_partitioned_term_at_gain_one_is_refused_at_construction():
    with pytest.raises(PreparationError):
        AttentionTerm(CONTROL, "share", (0,), 1.0, partitioned=True)


# --- 5. A competing control refuses through the seam, before any row loads ----

@pytest.mark.parametrize("rival", [
    AttentionTerm("other", "share", (1,), 0.2),
    AttentionTerm("other", "share", (1,), 0.2, partitioned=True),
    AttentionTerm(CONTROL, "share", (1,), 0.2),
])
def test_a_competing_control_refuses_through_the_seam(rival):
    layout = PackedLayout(rows=2, blocks={"k0": (0,), "k1": (1,)})
    step = host.AttentionStep(layout)
    options = step.options()
    options[CONTEXT_KEY] = {"declaration": (
        AttentionTerm(CONTROL, "share", (0,), 0.65, partitioned=True), rival)}
    with pytest.raises(PreparationError) as caught:
        step.compose((0.0, 0.0), options)
    assert str(caught.value).endswith(REMEDY)
    assert str(caught.value).count(REMEDY) == 1


# --- 6. The unmarked path old consumers still take is unchanged ---------------

def test_unmarked_terms_through_the_seam_give_the_old_broker_number():
    """A caller that never opts in keeps the two-independent-shares result."""
    step = host.AttentionStep(RAMP_LAYOUT)
    options = step.options()
    options[CONTEXT_KEY] = {"declaration": (
        AttentionTerm(CONTROL, "share", (0,), 0.65),
        AttentionTerm(CONTROL, "share", (1,), 0.30),
    )}
    row = step.compose(RAMP_LOGITS, options)
    assert r4(row) == (0.3143, 0.1175, 0.5682)
    assert r4(row) != (0.2167, 0.1000, 0.6833)


def test_the_seam_itself_defaults_to_the_unmarked_result():
    """No declaration at all composes to the plain softmax: nothing to move."""
    step = host.AttentionStep(RAMP_LAYOUT)
    options = step.options()
    assert step.compose(RAMP_LOGITS, options) == pytest.approx((1 / 3, 1 / 3, 1 / 3))


# --- 7. The installed ABI at the receiving head -------------------------------

def test_the_seam_reads_exactly_the_slot_the_caller_writes():
    assert host.BROKER_KEY == BROKER_KEY
    assert host.DECLARATION_SLOT == CONTEXT_KEY
    assert host.DECLARATION_FIELD == "declaration"
    assert host.AttentionBroker().AttentionTerm is AttentionTerm


def test_the_caller_leaves_no_declaration_behind_after_the_run():
    step = host.AttentionStep(RAMP_LAYOUT)
    options = step.options()
    caller = RampCaller([(0.65, (0,)), (0.30, (1,))])
    caller.wrapper(lambda opts: step.compose(RAMP_LOGITS, opts), options)
    assert CONTEXT_KEY not in options
    assert options[host.BROKER_KEY] is step.broker
