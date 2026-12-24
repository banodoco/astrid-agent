"""The host side of the attention broker seam — Plan 151 ``OH3-3``, CPU half.

Evidence class: **before the wire freeze** — disposable CPU fixtures only. No
GPU, no model, no network, no torch: a packed layout is a plain row count and
the composition runs the broker's own algebra on tiny rows.

The seam is the one RAMP already speaks (``subpacks/ramp/ramp_paths.py``,
``AnchorAttention.wrapper`` / ``.declaration``): the pack names the packed rows a
write reaches and builds its term with the host's own class, and the host — not
the pack — resolves those rows against the packed layout and composes every
declared term once. This file proves, against the hand-derived RS1.5 row:

* a RAMP-shaped wrapper declares through the host-published broker and its terms
  land on ``transformer_options['was_ramp']['declaration']``;
* the host collects that declaration and composes it to the analytical row;
* a missing broker, and a second ``share`` on intersecting rows, each refuse
  with exactly one remedy — the broker's own clause;
* a ``share`` and a ``pull`` on the same layout compose in the frozen order
  (pulls summed, then the one share), so a declaration reorder cannot move the
  row.
"""
from __future__ import annotations

from math import inf, log

import pytest

from astrid.packs.h3_av.shared import attention_host as host
from astrid.packs.h3_av.shared.attention_broker import REMEDY, AttentionTerm, PackedLayout
from astrid.packs.h3_av.shared.errors import PreparationError

# --- The RS1.5 row, one softmax row of five keys ------------------------------
# Unnormalized weights start [1, 2, 1, 4, 5]. Key 3 is hard-excluded and key 4
# is already masked, although a pull below names each of them. Pulls multiply
# keys 0 and 1 by 2 and keys 1 and 2 by 3, giving [2, 12, 3]; the one share
# keeps half of key 1's 12/17 and moves the rest to keys 0 and 2 as 2:3. The
# frozen result is therefore [2*2.2, 6, 3*2.2]/17 = [22/85, 30/85, 33/85].
LOGITS = (0.0, log(2), 0.0, log(4), log(5))
MASK = (0.0, 0.0, 0.0, 0.0, -inf)
EXCLUDED = (3,)
LAYOUT = PackedLayout(rows=5, blocks={'double_block/0': (0, 1), 'double_block/1': (2, 3, 4)})

FROZEN_ROW = (22 / 85, 30 / 85, 33 / 85)

# The order the broker must *not* take: sharing [1, 2, 1] first halves key 1 and
# spreads the rest, then the pulls scale the result to [2/9, 4/9, 1/3].
SHARE_FIRST_ROW = (2 / 9, 4 / 9, 1 / 3)

DECLARATION_KEY = host.DECLARATION_KEYS[0]


class RampBrokerError(RuntimeError):
    """RAMP's own refusal when nothing on the slot declares a term."""


def ramp_declaration(broker):
    """RAMP's ``AnchorAttention.declaration`` shape: terms built by the host's class.

    One ``share`` owns keys 1 and 3 and two ``pull``s reweight the rows they
    name; every row is an explicit packed index, exactly as RAMP hands them over.
    """
    return (
        broker.AttentionTerm(control='ramp.share', mode='share', rows=(1, 3), amount=0.5),
        broker.AttentionTerm(control='ramp.pull', mode='pull', rows=(0, 1, 3), amount=log(2)),
        broker.AttentionTerm(control='ramp.pull', mode='pull', rows=(1, 2, 4), amount=log(3)),
    )


class RampWrapper:
    """RAMP's ``AnchorAttention.wrapper`` shape, read-only from ``ramp_paths.py``.

    Reads the broker off the slot, declares through it, runs the executor while
    the declaration is live, and takes it back on exit — refused at the top when
    no broker is published.
    """

    def __init__(self, declaration=ramp_declaration):
        self._declaration = declaration

    def wrapper(self, executor, transformer_options):
        broker = transformer_options.get(host.BROKER_KEY)
        if broker is None or not hasattr(broker, 'AttentionTerm'):
            raise RampBrokerError(
                f'RAMP: nothing on transformer_options[{host.BROKER_KEY!r}] declares an '
                'attention term')
        transformer_options[DECLARATION_KEY] = {'declaration': self._declaration(broker)}
        try:
            return executor(transformer_options)
        finally:
            transformer_options.pop(DECLARATION_KEY, None)


# --- 1. A RAMP-shaped wrapper declares through the published broker -----------

def test_a_ramp_wrapper_declares_through_the_host_published_broker():
    options: dict = {}
    published = host.publish_broker(options)
    seen: dict = {}

    def executor(opts):
        seen['declaration'] = opts[DECLARATION_KEY]['declaration']
        return 'ran'

    assert RampWrapper().wrapper(executor, options) == 'ran'
    assert options[host.BROKER_KEY] is published

    declared = seen['declaration']
    assert isinstance(declared, tuple) and len(declared) == 3
    assert all(isinstance(term, AttentionTerm) for term in declared)
    assert declared[0].control == 'ramp.share' and declared[0].mode == 'share'
    assert declared[0].rows == (1, 3) and declared[0].amount == 0.5
    assert [term.mode for term in declared] == ['share', 'pull', 'pull']

    assert DECLARATION_KEY not in options  # RAMP takes its declaration back on exit


def test_the_broker_exposes_the_host_term_class_and_nothing_else_is_needed():
    broker = host.AttentionBroker()
    assert broker.AttentionTerm is AttentionTerm
    assert host.publish_broker({}) is not None


# --- 2. The host collects the declaration and composes the analytical row -----

def test_the_host_composes_the_declaration_to_the_analytical_row():
    options: dict = {}
    row = host.run_declared(RampWrapper().wrapper, options, layout=LAYOUT,
                            logits=LOGITS, mask=MASK, excluded=EXCLUDED)
    assert row[:3] == pytest.approx(FROZEN_ROW)
    assert row[3:] == (0.0, 0.0)  # the exclusion and the existing mask both hold


def test_the_host_collects_every_declared_term_off_the_options():
    options = {host.BROKER_KEY: host.AttentionBroker(),
               DECLARATION_KEY: {'declaration': ramp_declaration(host.AttentionBroker())}}
    assert [term.control for term in host.collect_terms(options)] == \
        ['ramp.share', 'ramp.pull', 'ramp.pull']


def test_an_absent_declaration_is_simply_no_terms():
    broker = host.AttentionBroker()
    assert host.collect_terms({host.BROKER_KEY: broker}) == ()
    assert host.collect_terms({host.BROKER_KEY: broker, DECLARATION_KEY: {}}) == ()
    assert host.collect_terms({host.BROKER_KEY: broker,
                               DECLARATION_KEY: {'declaration': None}}) == ()


def test_the_host_admits_a_second_pack_key_in_the_same_pass():
    """A later pack adds its own key and is composed by the same admission.

    Base weights [1, 1, 1]; the pull lifts key 2 to 3; the share keeps half of
    keys 0+1 and moves the rest onto key 2, giving [0.5, 0.5, 4] / 5.
    """
    broker = host.AttentionBroker()
    options = {
        host.BROKER_KEY: broker,
        DECLARATION_KEY: {'declaration': (
            broker.AttentionTerm('ramp.share', 'share', (0, 1), 0.5),)},
        'x_other': {'declaration': (
            broker.AttentionTerm('other.pull', 'pull', (2,), log(3)),)},
    }
    row = host.admit(options, PackedLayout(rows=3), logits=(0.0, 0.0, 0.0),
                     keys=(DECLARATION_KEY, 'x_other'))
    assert row == pytest.approx((0.1, 0.1, 0.8))


# --- 3. One canonical resource, one remedy ------------------------------------

def test_a_missing_broker_refuses_with_the_one_remedy():
    options = {DECLARATION_KEY: {'declaration': ramp_declaration(host.AttentionBroker())}}
    with pytest.raises(PreparationError) as caught:
        host.collect_terms(options)
    message = str(caught.value)
    assert host.BROKER_KEY in message
    assert message.endswith(REMEDY) and message.count(REMEDY) == 1

    with pytest.raises(PreparationError) as caught:
        host.admit(options, LAYOUT, logits=LOGITS)
    assert str(caught.value).endswith(REMEDY) and str(caught.value).count(REMEDY) == 1


def test_a_second_share_on_intersecting_rows_refuses_through_the_plan():
    broker = host.AttentionBroker()
    options = {host.BROKER_KEY: broker, DECLARATION_KEY: {'declaration': (
        broker.AttentionTerm('ramp.share', 'share', (0, 1), 0.5),
        broker.AttentionTerm('other.share', 'share', (1, 2), 0.5))}}
    for terms in (options[DECLARATION_KEY]['declaration'],
                  options[DECLARATION_KEY]['declaration'][::-1]):
        options[DECLARATION_KEY] = {'declaration': terms}
        with pytest.raises(PreparationError) as caught:
            host.admit(options, PackedLayout(rows=3), logits=(0.0, 0.0, 0.0))
        message = str(caught.value)
        assert 'ramp.share' in message and 'other.share' in message
        assert 'both share the attention rows' in message
        assert message.endswith(REMEDY) and message.count(REMEDY) == 1


def test_a_declaration_that_is_not_a_mapping_refuses_with_the_one_remedy():
    options = {host.BROKER_KEY: host.AttentionBroker(), DECLARATION_KEY: 'nope'}
    with pytest.raises(PreparationError) as caught:
        host.collect_terms(options)
    assert str(caught.value).endswith(REMEDY)


def test_a_declaration_holding_something_other_than_a_term_refuses():
    options = {host.BROKER_KEY: host.AttentionBroker(),
               DECLARATION_KEY: {'declaration': ('not a term',)}}
    with pytest.raises(PreparationError) as caught:
        host.collect_terms(options)
    message = str(caught.value)
    assert 'not an attention term' in message
    assert message.endswith(REMEDY) and message.count(REMEDY) == 1


def test_the_host_reuses_the_brokers_own_remedy_clause():
    assert host.REMEDY == REMEDY


# --- 4. The frozen order: pulls summed, then the one share --------------------

def test_the_frozen_order_sums_pulls_before_the_one_share():
    row = host.run_declared(RampWrapper().wrapper, {}, layout=LAYOUT,
                            logits=LOGITS, mask=MASK, excluded=EXCLUDED)
    assert row[:3] == pytest.approx(FROZEN_ROW)
    # Sharing before pulling would give a different row: the order is frozen.
    assert row[:3] != pytest.approx(SHARE_FIRST_ROW)


def test_a_declaration_reorder_cannot_move_the_admitted_row():
    declared = ramp_declaration(host.AttentionBroker())
    for terms in (declared, declared[::-1]):
        options = {host.BROKER_KEY: host.AttentionBroker(),
                   DECLARATION_KEY: {'declaration': terms}}
        row = host.admit(options, LAYOUT, logits=LOGITS, mask=MASK, excluded=EXCLUDED)
        assert row[:3] == pytest.approx(FROZEN_ROW)
        assert row[3:] == (0.0, 0.0)
