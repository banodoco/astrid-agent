"""TARA-H3's bounded time bias and YCNodes' Prompt Relay, as attention terms.

Plan 151 ``OH3-4`` CPU half — ruling ``R19-OPENH3-PACK-ISOLATION``.

Evidence class: **before the wire freeze** — disposable CPU fixtures only. No
engine, no model, no GPU, no torch, no network: two outside packs of TARA-H3's and
YCNodes' shape declare through the host's own term class on a packed layout, and
the landed OH3-3 seam composes what they declare.

The seam (``shared/attention_broker`` + ``shared/attention_step``) already admits
an arbitrary pack's attention declaration *as a term*. This file proves the two
outside packs ride it that way and never as a block replacement:

* TARA-H3's bounded time bias is one ``pull`` on the canonical ``attention``
  resource — the pack owns the curve and the bound it clamps to, the host owns the
  algebra — so the composed row is the hand-derived softmax of the biased logits;
* YCNodes' Prompt Relay composes the same way: the row is reached through
  ``plan_attention`` and ``compose``, and a journal of the blocks the relay was
  handed shows not one ``blocks.N.attn.forward`` rebinding;
* v1 carries bias-only TARA: TARA's *redistribution* beside RAMP's ``share`` on
  intersecting softmax rows is refused by the broker, naming both writers and one
  remedy;
* the compiled row cannot move under a renamed or reordered declaring pack — the
  host-fixed order, read back through the step seam.
"""
from __future__ import annotations

from math import log

import pytest

from astrid.core.pack.provider_admission import ATTENTION, ATTENTION_MODES
from astrid.packs.h3_av.shared.attention_broker import (
    REMEDY,
    AttentionTerm,
    PackedLayout,
    compose,
    plan_attention,
)
from astrid.packs.h3_av.shared.attention_step import (
    BROKER_KEY,
    DECLARATION_FIELD,
    DECLARATION_SLOT,
    AttentionBroker,
    AttentionStep,
)
from astrid.packs.h3_av.shared.conformance import CONTRACT_REMEDY, remedy_for
from astrid.packs.h3_av.shared.errors import PreparationError

# --- The packed layout: two time blocks over one flat softmax row --------------
# Flat logits make every declared bias visible in the composed row: the later
# time block is TARA-H3's, the first is what YCNodes' relay reaches.
FLAT = (0.0, 0.0, 0.0, 0.0)
PACKED = PackedLayout(rows=4, blocks={'time_block/0': (0, 1), 'time_block/1': (2, 3)})

#: TARA-H3's own bound on the bias its curve may earn. The pack owns this number
#: and the host never derives one: a ``pull`` amount is supplied, never probed.
TARA_BIAS_BOUND = log(2)

#: YCNodes' relayed emphasis on the rows its prompt reaches.
RELAY_EMPHASIS = log(3)


def stock_forward(*_args, **_kwargs):
    """The host's own attention forward. A block replacement would run this."""
    raise AssertionError('the relay reaches the rows as a term, never through the stock forward')


def replacement_forward(*_args, **_kwargs):
    """A forward a pack would *install* on a block: the retired YCNodes shape."""
    return None


class StockBlocks:
    """The host blocks a raw node is handed, with every replacement write journaled.

    ``blocks[N].attn.forward`` is the host's own callable, by identity. A block
    replacement — a pack reaching the rows by rebinding that attribute rather than
    by declaring a term — is recorded here, so a case can prove the relay left
    every stock forward exactly where the host put it.
    """

    def __init__(self, count: int) -> None:
        self.forwards = [stock_forward for _ in range(count)]
        self.writes: list[tuple[int, str, object]] = []

    def replace(self, index: int, forward) -> None:
        """A block-replacement write: rebind ``blocks[index].attn.forward``."""
        self.writes.append((index, f'blocks.{index}.attn.forward', forward))
        self.forwards[index] = forward

    def left_in_place(self) -> bool:
        """True while no forward has been rebound."""
        return self.writes == [] and all(forward is stock_forward for forward in self.forwards)


class DeclaringPack:
    """The shape of an outside pack on this seam: declare, run, take it back.

    A pack never imports a host module. The path hands it the broker on the step's
    ``transformer_options``; the pack builds its terms from ``broker.AttentionTerm``
    — the host's *own* class, not a copy — publishes them under the key it owns for
    the duration of the call, and clears them again on the way out.
    """

    control = ''

    def terms(self, broker) -> tuple[AttentionTerm, ...]:
        """This pack's declared writes, built from the host's own term class."""
        raise NotImplementedError(f'{self.control}: declares nothing')

    def wrapper(self, executor, transformer_options):
        broker = transformer_options.get(BROKER_KEY)
        if broker is None or not hasattr(broker, 'AttentionTerm'):
            raise RuntimeError(f'{self.control}: nothing on transformer_options[{BROKER_KEY!r}] '
                               'declares a term')
        self.broker = broker
        transformer_options[DECLARATION_SLOT] = {DECLARATION_FIELD: self.terms(broker)}
        try:
            return executor(transformer_options)
        finally:
            transformer_options.pop(DECLARATION_SLOT, None)


class TaraH3(DeclaringPack):
    """TARA-H3 as this seam admits it: a *bounded* time bias, and no more.

    The pack owns the curve — here ``requested_bias``, the bias a frame distance
    would earn — and the bound it clamps that curve to; the host owns the algebra
    that adds it. Because the emitted amount never leaves ``TARA_BIAS_BOUND``, no
    frame distance can make the term anything but a bounded ``pull``.
    """

    control = 'tara.time-bias'

    def __init__(self, *, block: str = 'time_block/1', requested_bias: float = TARA_BIAS_BOUND):
        self.block = block
        self.requested_bias = requested_bias

    @property
    def bias(self) -> float:
        """The pack's own clamp: however far the curve runs, the bias stays bounded."""
        return min(self.requested_bias, TARA_BIAS_BOUND)

    def terms(self, broker) -> tuple[AttentionTerm, ...]:
        return (broker.AttentionTerm(self.control, 'pull', self.block, self.bias),)


class PromptRelay(DeclaringPack):
    """YCNodes' Prompt Relay, as a raw node on this path.

    A raw node is handed the live host objects. A pack that reaches the rows by
    *replacing* a block rebinds ``blocks[N].attn.forward`` on the blocks it is
    given; this one is handed the blocks — the replacement surface, every write
    journaled — and deliberately leaves them alone, publishing a declaration on the
    step's options instead. The journal is the proof it did.
    """

    control = 'yc.prompt-relay'

    def __init__(self, blocks: StockBlocks, *, block: str = 'time_block/0',
                 emphasis: float = RELAY_EMPHASIS):
        self.blocks = blocks
        self.block = block
        self.emphasis = emphasis

    def terms(self, broker) -> tuple[AttentionTerm, ...]:
        return (broker.AttentionTerm(self.control, 'pull', self.block, self.emphasis),)


class FixedPack(DeclaringPack):
    """A pack declaring one fixed list of ``(mode, rows, amount)`` writes.

    The order-invariance cases need the *same* writes under different names and in
    different declaration orders; nothing else about the pack matters.
    """

    def __init__(self, control: str, declaration):
        self.control = control
        self.declaration = tuple(declaration)

    def terms(self, broker) -> tuple[AttentionTerm, ...]:
        return tuple(broker.AttentionTerm(self.control, mode, rows, amount)
                     for mode, rows, amount in self.declaration)


def declaration_of(*packs: DeclaringPack) -> tuple[AttentionTerm, ...]:
    """The host's read of the packs that declared on one step, in that order."""
    broker = AttentionBroker()
    return tuple(term for pack in packs for term in pack.terms(broker))


def run(step: AttentionStep, pack: DeclaringPack, executor):
    """Publish the broker, let ``pack`` declare, and run ``executor`` on the options."""
    options = step.options({})
    return pack.wrapper(executor, options)


def composed(step: AttentionStep, declaration, logits=FLAT):
    """Compose one hand-built declaration on the step, the way the path reads a pack's own."""
    options = step.options({})
    options[DECLARATION_SLOT] = {DECLARATION_FIELD: tuple(declaration)}
    return step.compose(logits, options)


# --- 1. TARA-H3's bounded time bias is one `pull` on the softmax rows ---------

def test_the_tara_term_is_a_pull_on_the_canonical_attention_resource():
    """A `pull` adds to the canonical `attention` logits; it never redistributes mass."""
    assert ATTENTION == 'attention' and set(ATTENTION_MODES) == {'pull', 'share'}
    terms = TaraH3().terms(AttentionBroker())
    assert [term.control for term in terms] == ['tara.time-bias']
    assert [term.mode for term in terms] == ['pull']
    assert {term.mode for term in terms} <= set(ATTENTION_MODES)


def test_tara_h3s_bounded_time_bias_composes_as_a_pull_with_a_tiny_row():
    """Weights [1, 1, 2, 2] over four rows normalize once to 1/6, 1/6, 1/3, 1/3."""
    step = AttentionStep(PACKED)
    observed = {}

    def executor(options):
        observed['terms'] = step.declaration(options)
        observed['plan'] = step.plan(options)
        return step.compose(FLAT, options)

    row = run(step, TaraH3(), executor)
    assert row == pytest.approx((1 / 6, 1 / 6, 1 / 3, 1 / 3))
    assert observed['plan'].shares == ()  # a bias: nothing is redistributed
    assert observed['plan'].pulls == ((frozenset({2, 3}), TARA_BIAS_BOUND),)
    assert [term.mode for term in observed['terms']] == ['pull']


def test_a_larger_time_bias_curve_is_clamped_to_the_packs_own_bound():
    """The bound, not the curve, is what the broker composes: 10.0 buys nothing."""
    at_bound = TaraH3(requested_bias=TARA_BIAS_BOUND)
    over_bound = TaraH3(requested_bias=10.0)
    assert over_bound.bias == at_bound.bias == TARA_BIAS_BOUND
    assert TaraH3(requested_bias=TARA_BIAS_BOUND / 2).bias == TARA_BIAS_BOUND / 2
    step = AttentionStep(PACKED)
    bounded = run(step, at_bound, lambda options: step.compose(FLAT, options))
    clamped = run(step, over_bound, lambda options: step.compose(FLAT, options))
    assert clamped == bounded == pytest.approx((1 / 6, 1 / 6, 1 / 3, 1 / 3))


# --- 2. YCNodes' Prompt Relay composes as a term, not a block replacement ------

def test_the_relay_row_is_reached_through_plan_attention_and_compose():
    """The composed row is exactly what the broker's own algebra derives for the term."""
    step = AttentionStep(PACKED)
    observed = {}

    def executor(options):
        observed['terms'] = step.declaration(options)
        observed['plan'] = step.plan(options)
        return step.compose(FLAT, options)

    row = run(step, PromptRelay(StockBlocks(2)), executor)
    assert observed['plan'] == plan_attention(PACKED, observed['terms'])
    assert row == compose(PACKED, observed['terms'], logits=FLAT)
    assert row == pytest.approx((3 / 8, 3 / 8, 1 / 8, 1 / 8))


def test_the_relay_rebinds_no_block_forward_and_declares_only_a_pull():
    """The relay is handed the replacement surface and leaves every stock forward in place."""
    step = AttentionStep(PACKED)
    blocks = StockBlocks(2)
    relay = PromptRelay(blocks)
    observed = {}

    def executor(options):
        observed['terms'] = step.declaration(options)
        return step.compose(FLAT, options)

    row = run(step, relay, executor)
    assert blocks.writes == [] and blocks.left_in_place()
    assert [term.mode for term in observed['terms']] == ['pull']
    assert row == pytest.approx((3 / 8, 3 / 8, 1 / 8, 1 / 8))


def test_the_blocks_journal_records_the_replacement_the_relay_did_not_make():
    """The observer is live: installing a forward is exactly what it catches."""
    blocks = StockBlocks(2)
    blocks.replace(1, replacement_forward)
    assert blocks.writes == [(1, 'blocks.1.attn.forward', replacement_forward)]
    assert blocks.forwards[1] is replacement_forward
    assert not blocks.left_in_place()


# --- 3. v1 carries bias-only TARA: its redistribution stays refused ------------

def test_tara_redistribution_beside_ramp_share_refuses_by_the_brokers_own_name():
    """Two competing redistributions of one mass refuse while planning, in either order.

    ``ramp.share`` owns the later time block and ``tara.redistribute`` one row
    inside it. ``plan_attention`` is handed the layout and the declarations and
    nothing else, so the refusal is reached with no row loaded; the step seam
    surfaces the same refusal, read back by the runner's own remedy table.
    """
    ramp = FixedPack('ramp.share', [('share', 'time_block/1', 0.5)])
    tara = FixedPack('tara.redistribute', [('share', (1, 2), 0.5)])
    remedies = set()
    for first, second in ((ramp, tara), (tara, ramp)):
        declaration = declaration_of(first, second)
        with pytest.raises(PreparationError) as direct:
            plan_attention(PACKED, declaration)
        with pytest.raises(PreparationError) as via_seam:
            composed(AttentionStep(PACKED), declaration)
        message = str(direct.value)
        assert str(via_seam.value) == message
        assert 'ramp.share' in message and 'tara.redistribute' in message
        assert 'both share the attention rows' in message
        assert message.endswith(REMEDY) and message.count(REMEDY) == 1
        remedies.add(remedy_for('both share the attention rows'))
    assert remedies == {'keep one `share` per row: move one pack to a disjoint block, '
                        'or write it as a `pull`'}
    assert REMEDY == CONTRACT_REMEDY


def test_v1_composes_ramp_share_beside_tara_bias_only():
    """The shipped shape: TARA's bias is a `pull`, so it composes with RAMP's share.

    Weights [1, 1, 2, 2] after TARA's doubling; RAMP keeps half of the later
    block's 4/6, so the row is 1/3, 1/3, 1/6, 1/6 rather than a refusal.
    """
    declaration = declaration_of(TaraH3(), FixedPack('ramp.share', [('share', 'time_block/1', 0.5)]))
    assert composed(AttentionStep(PACKED), declaration) == pytest.approx((1 / 3, 1 / 3, 1 / 6, 1 / 6))


# --- 4. The host-fixed order: a rename or a reorder cannot move the row --------

def test_a_renamed_or_reordered_declaring_pack_cannot_move_the_compiled_row():
    """The host orders disjoint shares by their rows, never by pack id, read through the seam.

    ``zz.share`` owns the *earlier* time block and ``aa.share`` the later one, so
    the pack ids sort opposite to the rows they own; the composed row is the same
    however the packs are named or the declarations ordered.
    """
    rows_first = FixedPack('zz.share', [('share', 'time_block/0', 0.5)])
    rows_last = FixedPack('aa.share', [('share', 'time_block/1', 0.5)])
    expected = (5 / 16, 5 / 16, 3 / 16, 3 / 16)
    step = AttentionStep(PACKED)
    for declaration in (declaration_of(rows_first, rows_last),
                        declaration_of(rows_last, rows_first),
                        declaration_of(FixedPack('aa.share', [('share', 'time_block/0', 0.5)]),
                                       FixedPack('zz.share', [('share', 'time_block/1', 0.5)]))):
        row = composed(step, declaration)
        assert row == expected == pytest.approx(row)
        assert row == compose(PACKED, declaration, logits=FLAT)
