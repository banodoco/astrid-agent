"""The host attention broker and its refusal gate — Plan 151 ``OH3-3``, CPU half.

Evidence class: **before the wire freeze** — disposable CPU fixtures only. No
GPU, no model, no network, no torch: every case runs the broker's own algebra on
tiny rows.

The broker is the execution half of the rule admission already enforces, so this
file proves three things the RS1.5 fixture could not:

* the composition order compiles the same row the RS1.5 fixture
  (``tests/core/pack/test_attention_algebra_fixture.py``) derived by hand, and
  the compiled row cannot move under a declaration reorder or a pack rename;
* a second ``share`` on intersecting rows refuses **before loading**, in either
  declaration order, naming both controls and exactly one remedy — the same
  refusal admission raises, read back by the same
  :func:`astrid.packs.h3_av.shared.conformance.parse_refusal` table;
* the guard refuses before the sampling step is entered, with its ceiling
  supplied as a constructor parameter.
"""
from __future__ import annotations

from math import inf, log

import pytest

from astrid.packs.h3_av.shared.attention_broker import (
    ALL_ROWS,
    REMEDY,
    AttentionGuard,
    AttentionRefusal,
    AttentionTerm,
    PackedLayout,
    compose,
    plan_attention,
    resolve,
    sample_under_guard,
)
from astrid.packs.h3_av.shared.conformance import CONTRACT_REMEDY, parse_refusal, remedy_for
from astrid.packs.h3_av.shared.errors import PreparationError

# --- The RS1.5 row, one softmax row of five keys ------------------------------
# Unnormalized weights start [1, 2, 1, 4, 5]. Key 3 is hard-excluded and key 4
# is already masked, although a term below names each of them.
LOGITS = (0.0, log(2), 0.0, log(4), log(5))
MASK = (0.0, 0.0, 0.0, 0.0, -inf)
EXCLUDED = (3,)
LAYOUT = PackedLayout(rows=5, blocks={'double_block/0': (0, 1), 'double_block/1': (2, 3, 4)})

SHARE = AttentionTerm('aa.share', 'share', (1, 3), 0.5)
PULL_A = AttentionTerm('zz.pull-a', 'pull', (0, 1, 3), log(2))
PULL_B = AttentionTerm('zz.pull-b', 'pull', (1, 2, 4), log(3))

# --- The guard, on ceilings the host supplies ---------------------------------
MIB = 1 << 20
GUARD = AttentionGuard(peak_vram_bytes=2048 * MIB, token_length=4096)


# --- Resolving packed-layout selectors ----------------------------------------

def test_a_selector_resolves_to_the_rows_the_layout_names():
    assert resolve(LAYOUT, ALL_ROWS) == frozenset(range(5))
    assert resolve(LAYOUT, 'double_block/1') == frozenset({2, 3, 4})
    assert resolve(LAYOUT, 2) == frozenset({2})
    assert resolve(LAYOUT, (3, 0)) == frozenset({0, 3})
    with pytest.raises(PreparationError, match='no such block'):
        resolve(LAYOUT, 'double_block/9')
    with pytest.raises(PreparationError, match='not a row'):
        resolve(LAYOUT, (5,))


def test_a_block_selector_composes_the_rows_its_indices_name():
    layout = PackedLayout(rows=3, blocks={'double_block/0': (0, 1)})
    by_block = [AttentionTerm('aa.pull', 'pull', 'double_block/0', log(2))]
    by_index = [AttentionTerm('aa.pull', 'pull', (0, 1), log(2))]
    assert compose(layout, by_block, logits=(0.0, 0.0, 0.0)) == \
        compose(layout, by_index, logits=(0.0, 0.0, 0.0))


# --- The fixed composition order ----------------------------------------------

@pytest.mark.parametrize('order', [1, -1], ids=['declared', 'reversed'])
@pytest.mark.parametrize('terms,expected', [
    # Pulls give [2, 12, 3], total 17. The share keeps half of key 1's 12/17;
    # keys 0 and 2 split the other 11/17 as 2:3. Sharing before pulling would
    # give [2/9, 4/9, 1/3] instead.
    pytest.param([SHARE, PULL_A, PULL_B], [22 / 85, 30 / 85, 33 / 85], id='overlapping-spans'),
    # A gain above 1 doubles key 1's weight: [2, 24, 3].
    pytest.param([AttentionTerm('aa.share', 'share', (1, 3), 2.0), PULL_A, PULL_B],
                 [2 / 29, 24 / 29, 3 / 29], id='share-above-one'),
    # Zero pulls leave [1, 2, 1]; the share halves key 1's 1/2.
    pytest.param([SHARE, AttentionTerm('zz.pull-a', 'pull', PULL_A.rows, 0.0),
                  AttentionTerm('zz.pull-b', 'pull', PULL_B.rows, 0.0)],
                 [3 / 8, 1 / 4, 3 / 8], id='zero-pulls'),
    # A zero share empties its keys; keys 0 and 2 keep their 2:3.
    pytest.param([AttentionTerm('aa.share', 'share', (1, 3), 0.0), PULL_A, PULL_B],
                 [2 / 5, 0.0, 3 / 5], id='zero-share'),
])
def test_the_fixed_order_matches_the_hand_derived_row(terms, expected, order):
    row = compose(LAYOUT, terms[::order], logits=LOGITS, mask=MASK, excluded=EXCLUDED)
    assert row[:3] == pytest.approx(expected)
    assert row[3:] == (0.0, 0.0)  # hard exclusion and existing mask both hold


def test_declaration_order_and_a_pack_rename_cannot_move_the_compiled_row():
    declared = (SHARE, PULL_A, PULL_B)
    renamed = (AttentionTerm('zz.share', 'share', (1, 3), 0.5),
               AttentionTerm('aa.pull', 'pull', (0, 1, 3), log(2)),
               AttentionTerm('mm.pull', 'pull', (1, 2, 4), log(3)))
    compiled = compose(LAYOUT, declared, logits=LOGITS, mask=MASK, excluded=EXCLUDED)
    for terms in (declared[::-1], renamed, renamed[::-1]):
        assert compose(LAYOUT, terms, logits=LOGITS, mask=MASK, excluded=EXCLUDED) == compiled


def test_the_host_orders_disjoint_shares_by_their_rows_not_by_pack_id():
    """Two shares on disjoint rows compose in one host order, whatever they are called.

    The rows are the order, never the pack id: applying ``{1, 2}`` first would
    give ``[0.291667, 0.354167, 0.354167]``, so the pack ids here sort opposite
    to the rows they own.
    """
    layout = PackedLayout(rows=3)
    operates_on_row_zero = AttentionTerm('zz.share', 'share', (0,), 0.5)
    operates_on_rows_one_two = AttentionTerm('aa.share', 'share', (1, 2), 0.5)
    expected = (3.25 / 6, 1.1 / 6, 1.65 / 6)
    for terms in ([operates_on_row_zero, operates_on_rows_one_two],
                  [operates_on_rows_one_two, operates_on_row_zero]):
        assert compose(layout, terms, logits=(0.0, log(2), log(3))) == pytest.approx(expected)


# --- One canonical attention resource, one share per row ----------------------

def test_a_second_share_on_intersecting_rows_refuses_in_either_declaration_order():
    """E25 — refused while planning, before a single row is loaded.

    ``plan_attention`` is handed the layout and the declarations and nothing
    else, so the refusal is reached without any tensor existing. The shared
    conformance runner reads the same refusal back out.
    """
    layout = PackedLayout(rows=3)
    first = AttentionTerm('aa.share', 'share', (0, 1), 0.5)
    second = AttentionTerm('zz.share', 'share', (1, 2), 0.5)
    remedies = set()
    for terms in ([first, second], [second, first]):
        with pytest.raises(ValueError) as caught:
            plan_attention(layout, terms)
        message = str(caught.value)
        assert 'aa.share' in message and 'zz.share' in message
        assert 'both share the attention rows' in message
        assert message.endswith(REMEDY) and message.count(REMEDY) == 1
        writers, reason = parse_refusal(message)
        assert set(writers) == {'aa.share', 'zz.share'}
        remedies.add(remedy_for(reason))
    assert len(remedies) == 1  # one remedy, whichever order declared the two shares
    assert remedies == {'keep one `share` per row: move one pack to a disjoint block, '
                        'or write it as a `pull`'}
    assert REMEDY == CONTRACT_REMEDY


def test_shares_on_disjoint_rows_are_one_plan():
    plan = plan_attention(PackedLayout(rows=3), [AttentionTerm('aa.share', 'share', (0,), 0.5),
                                                 AttentionTerm('zz.share', 'share', (2,), 1.5)])
    assert plan.shares == ((frozenset({0}), 0.5), (frozenset({2}), 1.5))


def test_two_shares_declared_jointly_are_one_redistribution():
    """The rule stays precise: shares declared as one are one, not competing."""
    layout = PackedLayout(rows=3)
    joint = [AttentionTerm('aa.share', 'share', (0, 1), 0.5, joint='lift'),
             AttentionTerm('zz.share', 'share', (1, 2), 0.5, joint='lift')]
    assert plan_attention(layout, joint).shares == ((frozenset({0, 1, 2}), 0.5),)
    whole = [AttentionTerm('xx.share', 'share', (0, 1, 2), 0.5)]
    assert compose(layout, joint, logits=(0.0, 0.0, 0.0)) == \
        compose(layout, whole, logits=(0.0, 0.0, 0.0))


def test_one_joint_id_cannot_declare_two_amounts():
    with pytest.raises(ValueError, match='one joint redistribution'):
        plan_attention(PackedLayout(rows=3),
                       [AttentionTerm('aa.share', 'share', (0, 1), 0.5, joint='lift'),
                        AttentionTerm('zz.share', 'share', (1, 2), 0.25, joint='lift')])


def test_a_share_beside_a_competing_redistribution_refuses():
    """E03 — the canonical resource carries the two verbs, and no third."""
    with pytest.raises(ValueError) as caught:
        plan_attention(PackedLayout(rows=3),
                       [AttentionTerm('ramp.share', 'share', (0, 1), 0.5),
                        AttentionTerm('tara.redistribute', 'redistribute', (1, 2), 1.0)])
    message = str(caught.value)
    assert 'redistribute' in message and 'tara.redistribute' in message
    assert message.endswith(REMEDY) and message.count(REMEDY) == 1


# --- Existing masks and hard exclusions are preserved -------------------------

def test_a_hard_zero_stays_zero_under_pulls_and_a_share():
    row = compose(PackedLayout(rows=3),
                  [AttentionTerm('aa.pull', 'pull', (0, 1, 2), log(4)),
                   AttentionTerm('zz.share', 'share', (1, 2), 2.0)],
                  logits=(0.0, 0.0, 0.0), mask=(0.0, -inf, 0.0), excluded=(2,))
    assert row == pytest.approx((1.0, 0.0, 0.0))
    assert row[1] == 0.0 and row[2] == 0.0  # nothing resurrected a held-down row


def test_a_mask_can_only_hold_a_row_down():
    with pytest.raises(PreparationError, match='hold a row down'):
        compose(PackedLayout(rows=2), [], logits=(0.0, 0.0), mask=(0.0, 1.0))


# --- The guard refuses before the sampling step -------------------------------

def test_the_guard_refuses_before_the_sampling_step_is_entered():
    calls: list[str] = []
    with pytest.raises(AttentionRefusal) as caught:
        sample_under_guard(GUARD, lambda: calls.append('sampled'),
                           peak_vram_bytes=3072 * MIB, token_length=1024)
    assert calls == []
    message = str(caught.value)
    assert '3072' in message and '2048' in message  # the ceiling that was exceeded
    assert 'raise the guard ceiling' in message     # and the one fix
    assert caught.value.fix in message


def test_the_token_length_ceiling_refuses_before_sampling_too():
    calls: list[str] = []
    with pytest.raises(AttentionRefusal, match='8192 tokens'):
        sample_under_guard(GUARD, lambda: calls.append('sampled'),
                           peak_vram_bytes=1024 * MIB, token_length=8192)
    assert calls == []


def test_a_request_inside_every_ceiling_runs_the_sampling_step_once():
    calls: list[str] = []
    run = sample_under_guard(GUARD, lambda: calls.append('sampled') or 'done',
                             peak_vram_bytes=1024 * MIB, token_length=4096)
    assert run == 'done' and calls == ['sampled']


def test_the_guard_ceilings_are_constructor_parameters():
    """The finally agreed numbers drop in here: only the parameter moves."""
    calls: list[str] = []
    tighter = AttentionGuard(peak_vram_bytes=1024 * MIB, token_length=2048)
    with pytest.raises(AttentionRefusal, match='2048'):
        sample_under_guard(tighter, lambda: calls.append('sampled'),
                           peak_vram_bytes=1024 * MIB, token_length=4096)
    assert calls == []
    with pytest.raises(PreparationError, match='token-length ceiling'):
        AttentionGuard(peak_vram_bytes=1024 * MIB, token_length=-1)
