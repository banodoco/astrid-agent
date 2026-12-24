"""The host step seam that carries a pack's attention declaration — Plan 151 ``OH3-3``.

Evidence class: **before the wire freeze** — disposable CPU fixtures only. No
GPU, no model, no network, no torch, no engine: every case publishes the host
broker on a plain options mapping, lets a pack of RAMP's exact shape declare
through it, and reads the composed row back.

The broker's own proof (``tests/packs/h3_av/test_attention_broker.py``) settles
the algebra. This file proves the *wiring* on top of it:

* a pack's declaration on ``transformer_options['was_ramp']`` is consumed and
  applied — the composed logits change exactly as the broker's own order says,
  and an observer can see the applied term;
* the operation is invariant under declaration order;
* a missing broker, and a term addressed to a row outside the step's layout,
  refuse by name with the contract's one remedy;
* an absent or empty declaration leaves the step's logits byte-identical;
* a hard-zero row stays zero after composition;
* the guard ceilings are the step's constructor values, never a probe.
"""
from __future__ import annotations

from math import exp, inf, log

import pytest

from astrid.packs.h3_av.shared.attention_broker import (
    REMEDY,
    AttentionGuard,
    AttentionRefusal,
    AttentionTerm,
    PackedLayout,
    compose as broker_compose,
)
from astrid.packs.h3_av.shared.attention_step import (
    BROKER_KEY,
    DECLARATION_FIELD,
    DECLARATION_SLOT,
    DEFAULT_PEAK_VRAM_BYTES,
    DEFAULT_TOKEN_LENGTH,
    AttentionBroker,
    AttentionStep,
    default_guard,
)
from astrid.packs.h3_av.shared.conformance import CONTRACT_REMEDY, parse_refusal
from astrid.packs.h3_av.shared.errors import PreparationError

MIB = 1 << 20

# --- The RS1.5 row, one softmax row of five keys ------------------------------
# Unnormalized weights start [1, 2, 1, 4, 5]. Key 3 is hard-excluded and key 4 is
# already masked, although a declaration below names each of them.
LOGITS = (0.0, log(2), 0.0, log(4), log(5))
MASK = (0.0, 0.0, 0.0, 0.0, -inf)
EXCLUDED = (3,)
LAYOUT = PackedLayout(rows=5, blocks={'double_block/0': (0, 1), 'double_block/1': (2, 3, 4)})

#: RAMP's control id on the canonical ``attention`` resource.
CONTROL = 'ramp.share'

#: The declaration whose compiled row the broker derives by hand: pulls give
#: [2, 12, 3] and the share keeps half of key 1's 12/17.
RAMP_DECLARATION = (('share', (1, 3), 0.5),
                    ('pull', (0, 1, 3), log(2)),
                    ('pull', (1, 2, 4), log(3)))
RAMP_ROW = (22 / 85, 30 / 85, 33 / 85)


class RampLikePack:
    """A pack of RAMP's exact shape: it declares through the host's own object.

    Mirrors ``Steerable-Motion``'s ``AnchorAttention``. It finds the broker on the
    slot, builds its terms from ``broker.AttentionTerm`` — the host's class — and
    publishes them under its own key for the duration of the call, clearing them
    again on the way out. It imports nothing from the host, because it never has
    to.
    """

    def __init__(self, declaration=RAMP_DECLARATION, control=CONTROL):
        self.declaration = tuple(declaration)
        self.control = control

    def terms(self, broker):
        return tuple(broker.AttentionTerm(control=self.control, mode=mode, rows=rows, amount=amount)
                     for mode, rows, amount in self.declaration)

    def wrapper(self, executor, transformer_options):
        """Declare, run, and take the declaration back on the way out."""
        broker = transformer_options.get(BROKER_KEY)
        if broker is None or not hasattr(broker, 'AttentionTerm'):
            raise RuntimeError(f'RAMP: nothing on transformer_options[{BROKER_KEY!r}] declares a term')
        transformer_options[DECLARATION_SLOT] = {DECLARATION_FIELD: self.terms(broker)}
        try:
            return executor(transformer_options)
        finally:
            transformer_options.pop(DECLARATION_SLOT, None)


def declared_row(step, pack, logits=LOGITS, mask=MASK, excluded=EXCLUDED):
    """Run one step the way the path does: publish, declare, compose."""
    options = step.options({})
    return pack.wrapper(lambda opts: step.compose(logits, opts, mask=mask, excluded=excluded), options)


# --- A declaration on the slot is consumed and applied ------------------------

def test_a_declared_share_is_consumed_and_applied_in_the_brokers_own_order():
    step = AttentionStep(LAYOUT)
    pack = RampLikePack()
    options = step.options({})
    seen = {}

    def executor(opts):
        seen['terms'] = opts[DECLARATION_SLOT][DECLARATION_FIELD]
        seen['plan'] = step.plan(opts)
        return step.compose(LOGITS, opts, mask=MASK, excluded=EXCLUDED)

    row = pack.wrapper(executor, options)

    # The host's single object is on the slot, carrying the host's own class.
    assert options[BROKER_KEY] is step.broker
    assert options[BROKER_KEY].AttentionTerm is AttentionTerm

    # An observer sees the applied term: RAMP's control, the host's class, and
    # the rows RAMP named.
    assert [term.control for term in seen['terms']] == [CONTROL] * 3
    assert all(type(term) is AttentionTerm for term in seen['terms'])
    assert seen['plan'].shares == ((frozenset({1, 3}), 0.5),)
    assert [rows for rows, _ in seen['plan'].pulls] == [frozenset({0, 1, 3}), frozenset({1, 2, 4})]

    # The composed row is the broker's own, to the last bit, and the declaration
    # moved it: this is the algebra applied, not a copy kept beside an old write.
    assert row == broker_compose(LAYOUT, seen['terms'], logits=LOGITS, mask=MASK, excluded=EXCLUDED)
    assert row[:3] == pytest.approx(RAMP_ROW)
    assert row[3:] == (0.0, 0.0)
    assert row != step.compose(LOGITS, step.options({}), mask=MASK, excluded=EXCLUDED)

    # And the pack took its declaration back on the way out.
    assert DECLARATION_SLOT not in options


def test_the_declaration_applies_the_same_way_in_either_declaration_order():
    step = AttentionStep(LAYOUT)
    declared = declared_row(step, RampLikePack(RAMP_DECLARATION))
    reversed_ = declared_row(step, RampLikePack(tuple(reversed(RAMP_DECLARATION))))
    renamed = declared_row(step, RampLikePack(RAMP_DECLARATION, control='zz.renamed.share'))

    assert declared == reversed_ == renamed
    assert declared[:3] == pytest.approx(RAMP_ROW)


# --- Refused by name, with the contract's one remedy --------------------------

def test_a_step_without_the_host_broker_refuses_by_name_with_the_one_remedy():
    step = AttentionStep(LAYOUT)
    options = {DECLARATION_SLOT: {DECLARATION_FIELD: (AttentionTerm(CONTROL, 'share', (1,), 0.5),)}}

    with pytest.raises(PreparationError) as caught:
        step.compose(LOGITS, options, mask=MASK, excluded=EXCLUDED)

    message = str(caught.value)
    assert message.startswith(f'{BROKER_KEY}: ')
    assert message.count(REMEDY) == 1
    assert REMEDY == CONTRACT_REMEDY
    assert parse_refusal(message) == ((BROKER_KEY,), 'this step published no host attention broker, '
                                                     f'so a declared {DECLARATION_SLOT} write can be '
                                                     'neither read nor checked')


def test_a_row_outside_the_steps_layout_refuses_by_name_with_the_one_remedy():
    step = AttentionStep(LAYOUT)
    pack = RampLikePack((('share', (1, 5), 0.5),))  # 5 is not a row of a five-row layout

    with pytest.raises(PreparationError) as caught:
        declared_row(step, pack)

    message = str(caught.value)
    assert message.startswith(f'{CONTROL}: ')
    assert '5 is not a row of a 5-row layout' in message
    assert message.count(REMEDY) == 1
    assert parse_refusal(message)[0] == (CONTROL,)
    # The broker's own refusal is the cause, kept rather than swallowed.
    assert isinstance(caught.value.__cause__, PreparationError)


def test_a_second_share_on_intersecting_rows_surfaces_the_brokers_own_refusal():
    step = AttentionStep(LAYOUT)
    pack = RampLikePack((('share', (1, 3), 0.5), ('share', (3, 4), 2.0)))

    with pytest.raises(PreparationError) as caught:
        declared_row(step, pack)

    message = str(caught.value)
    writers, reason = parse_refusal(message)
    assert writers == (CONTROL, CONTROL)
    assert 'both share the attention rows' in reason
    assert message.count(REMEDY) == 1


# --- An absent or empty declaration is a no-op -------------------------------

def test_an_absent_or_empty_declaration_leaves_the_step_logits_untouched():
    step = AttentionStep(LAYOUT)
    undeclared = broker_compose(LAYOUT, (), logits=LOGITS, mask=MASK, excluded=EXCLUDED)

    # No options at all: the step publishes its own broker and declares nothing.
    assert step.compose(LOGITS, mask=MASK, excluded=EXCLUDED) == undeclared
    # A slot that carries the broker and no `was_ramp` key at all.
    assert step.compose(LOGITS, step.options({}), mask=MASK, excluded=EXCLUDED) == undeclared
    # An empty slot, and an explicitly empty declaration.
    assert step.compose(LOGITS, step.options({DECLARATION_SLOT: {}}),
                        mask=MASK, excluded=EXCLUDED) == undeclared
    assert step.compose(LOGITS, step.options({DECLARATION_SLOT: {DECLARATION_FIELD: ()}}),
                        mask=MASK, excluded=EXCLUDED) == undeclared
    # The step's own softmax of the rows it did not hold down.
    weights = [0.0 if row in EXCLUDED or MASK[row] == -inf else exp(LOGITS[row]) for row in range(5)]
    total = sum(weights)
    assert undeclared == tuple(weight / total for weight in weights)


def test_a_hard_zero_row_stays_zero_after_composition():
    step = AttentionStep(LAYOUT)
    options = step.options({DECLARATION_SLOT: {DECLARATION_FIELD: (
        AttentionTerm(CONTROL, 'share', (1, 3), 0.5),
        AttentionTerm(f'{CONTROL}.pull', 'pull', (3, 4), log(4)))}})

    row = step.compose(LOGITS, options, mask=MASK, excluded=EXCLUDED)

    assert row[3] == 0.0 and row[4] == 0.0  # nothing resurrected a held-down row
    assert sum(row) == pytest.approx(1.0)


# --- The ceilings are the step's own values ----------------------------------

def test_the_guard_ceilings_are_the_steps_own_values_not_a_probe():
    assert default_guard() == AttentionGuard(peak_vram_bytes=DEFAULT_PEAK_VRAM_BYTES,
                                             token_length=DEFAULT_TOKEN_LENGTH)

    calls: list[str] = []
    step = AttentionStep(LAYOUT, guard=AttentionGuard(peak_vram_bytes=1024 * MIB, token_length=64))
    options = {}

    with pytest.raises(AttentionRefusal) as caught:
        step.run(lambda: calls.append('stepped'), peak_vram_bytes=2048 * MIB, token_length=1,
                 transformer_options=options)

    assert calls == []  # refused before the sampling step was entered at all
    assert caught.value.fix in str(caught.value)
    assert options[BROKER_KEY] is step.broker

    assert step.run(lambda: calls.append('stepped') or 'done', peak_vram_bytes=MIB, token_length=1,
                    transformer_options=options) == 'done'
    assert calls == ['stepped']


def test_the_broker_reads_the_declaration_in_order_and_ignores_other_slots():
    broker = AttentionBroker()
    terms = tuple(AttentionTerm(f'{CONTROL}.{index}', 'pull', (index,), float(index))
                  for index in range(3))
    options = {DECLARATION_SLOT: {'declaration': terms}, 'optimized_attention_override': 'untouched'}

    assert broker.declared(options) == terms
    assert broker.declared({}) == ()
    assert broker.declared({DECLARATION_SLOT: {'declaration': ()}}) == ()
    assert broker.declared(None) == ()
