"""MMH3Tools' Carry and Phrase attention, composed through the host broker.

Plan 151 ``OH3-3``. Evidence class: **before the wire freeze** — disposable CPU
fixtures only. No GPU, no model, no network, no torch, no engine.

``test_attention_broker.py`` proves the algebra and
``test_attention_broker_wiring.py`` the host seam. This file proves the ``OH3-3``
CPU piece that is neither: MMH3Tools' two attention nodes, read at
``ckinpdx/ComfyUI-MMH3Tools @ b37370ac``, arrive as the broker's own ``pull``
terms and compose with RAMP's single ``share``.

* Carry and Phrase sum as pulls beside one ``share``, in the broker's fixed
  order, and a pull of ``b`` multiplies its rows' share by ``e ** b``;
* no declaration order and no pack rename can move the compiled row;
* a second competing redistribution over intersecting rows refuses **before
  loading**, naming both controls and the contract's exactly one remedy;
* declaring only one of the two nodes, or neither, degrades nothing: the packs'
  pulls sum, a held-down row stays zero, and the step normalizes once.
"""
from __future__ import annotations

import itertools
from math import exp, inf, log

import pytest

from astrid.packs.h3_av.shared.attention_broker import (
    REMEDY,
    AttentionTerm,
    PackedLayout,
    compose,
)
from astrid.packs.h3_av.shared.attention_carry_phrase import (
    CONTROL_CARRY,
    CONTROL_PHRASE,
    LOOPING_CONTROL,
    CarryAttention,
    PackedSegments,
    PhraseAttention,
    block_indices,
    common_ends,
    phrase_anchor,
    refuse_looping_sampler,
)
from astrid.packs.h3_av.shared.attention_step import (
    DECLARATION_FIELD,
    DECLARATION_SLOT,
    AttentionBroker,
    AttentionStep,
)
from astrid.packs.h3_av.shared.conformance import CONTRACT_REMEDY, parse_refusal
from astrid.packs.h3_av.shared.errors import PreparationError

# --- The packed sequence, one softmax row per packed row ----------------------
# H3 packs references, the prompt and the sampled video and audio into one
# sequence; MMH3Tools reads the rows by segment kind off the layout it is handed.
SEGMENTS = ((0, 2, 'ref_img'), (2, 3, 'ref_audio'), (3, 8, 'text'), (8, 16, 'video'),
            (16, 17, 'cond'), (17, 18, 'cond_audio'), (18, 20, 'audio'))
SEQ_LEN = 20
#: ``(text_len, latent_t, lat_h, lat_w, audio_t)``: the video segment's 8 rows are
#: four latents of two rows, so two carried latents are rows 8..11.
SIGNATURE = (5, 4, 1, 1, 2)

LAYOUT = PackedLayout(rows=SEQ_LEN, blocks={kind: tuple(range(start, end))
                                            for start, end, kind in SEGMENTS})
PACKED = PackedSegments(seq_len=SEQ_LEN, segments=SEGMENTS, signature=SIGNATURE)

LOGITS = (0.0,) * SEQ_LEN
#: Row 19 is already held down by the caller's mask and row 17 by a hard
#: exclusion — row 17 is exactly the row Carry's guide-audio bias names.
MASK = (0.0,) * (SEQ_LEN - 1) + (-inf,)
EXCLUDED = (17,)

#: The prompt's tokens and the same prompt with the phrase removed, so the phrase
#: (tokens 11, 12) sits at rows 4..5 of the text segment, MMH3Tools' "from the
#: end of the segment" arithmetic included.
PROMPT_IDS = (10, 11, 12, 13, 14)
WITHOUT_PHRASE_IDS = (10, 13, 14)
PHRASE_ROWS = (4, 5)

CARRY = CarryAttention(carry_bias=-1.0, reference_bias=1.0, reference_audio_bias=0.5,
                       guide_bias=0.25, guide_audio_bias=0.5)
PHRASE = PhraseAttention(bias=3.0, prompt_ids=PROMPT_IDS, without_phrase_ids=WITHOUT_PHRASE_IDS)
CARRIED_LATENTS = 2

#: RAMP's landed declaration on the same step: one `share` over three video rows
#: the carried frames also touch.
RAMP = AttentionTerm('ramp.share', 'share', (9, 10, 11), 0.5)

BROKER = AttentionBroker()


def carry_terms(carry=CARRY, carried_latents=CARRIED_LATENTS, **kwargs):
    return carry.declaration(BROKER, PACKED, carried_latents=carried_latents, **kwargs)


def phrase_terms(phrase=PHRASE, **kwargs):
    return phrase.declaration(BROKER, PACKED, **kwargs)


def step_with(terms, *, logits=LOGITS, mask=MASK, excluded=EXCLUDED):
    """One step the way the host runs it: publish the broker, declare, compose."""
    step = AttentionStep(LAYOUT)
    options = step.options({DECLARATION_SLOT: {DECLARATION_FIELD: tuple(terms)}})
    return step, options, step.compose(logits, options, mask=mask, excluded=excluded)


def row_of(terms, **kwargs):
    return step_with(terms, **kwargs)[2]


# --- The two source nodes, read as declarations --------------------------------

def test_the_pinned_span_arithmetic_is_reproduced():
    """``_common``/``phrase_span``: the phrase is found from the prompt's end."""
    assert common_ends((10, 11, 12, 13, 14), (10, 13, 14)) == (1, 2)
    assert common_ends((1, 2, 3), (1, 2, 3)) == (3, 0)
    assert phrase_anchor(PROMPT_IDS, WITHOUT_PHRASE_IDS) == (4, 2)
    # A phrase that is not in the prompt removes nothing, so its span is empty.
    assert phrase_anchor(PROMPT_IDS, PROMPT_IDS) is None


def test_carry_reads_the_carried_rows_references_and_guides_off_the_layout():
    terms = carry_terms()
    assert [(tuple(term.rows), term.amount) for term in terms] == [
        ((8, 9, 10, 11), -1.0),   # the first two carried latents of the video segment
        ((0, 1), 1.0),            # reference image rows
        ((2,), 0.5),              # reference audio row
        ((16,), 0.25),            # guide rows
        ((17,), 0.5),             # guide audio row
    ]
    assert {term.control for term in terms} == {CONTROL_CARRY}
    assert {term.mode for term in terms} == {'pull'}


def test_phrase_reads_the_phrases_own_tokens_as_one_pull():
    assert [(tuple(term.rows), term.amount) for term in phrase_terms()] == [
        (PHRASE_ROWS, 3.0)]
    assert phrase_terms()[0].control == CONTROL_PHRASE
    assert phrase_terms()[0].mode == 'pull'


def test_the_pack_declares_with_the_hosts_own_term_class_and_the_host_reads_it_back():
    terms = carry_terms() + phrase_terms()
    assert all(type(term) is AttentionTerm for term in terms)
    options = {DECLARATION_SLOT: {DECLARATION_FIELD: terms}}
    assert BROKER.declared(options) == terms


def test_a_pull_multiplies_its_rows_share_by_e_to_the_amount():
    """MMH3Tools' own arithmetic: the biased rows' share scales by ``e ** bias``."""
    layout = PackedLayout(rows=3)
    terms = (AttentionTerm(CONTROL_PHRASE, 'pull', (1,), log(3.0)),)
    plain = compose(layout, (), logits=(0.0, 0.0, 0.0))
    biased = compose(layout, terms, logits=(0.0, 0.0, 0.0))
    assert plain == pytest.approx((1 / 3, 1 / 3, 1 / 3))
    assert biased[1] / biased[0] == pytest.approx(3.0)
    assert biased[1] / biased[2] == pytest.approx(3.0)
    assert sum(biased) == pytest.approx(1.0)


# --- Carry and Phrase compose as pulls beside RAMP's one share -----------------

def test_carry_and_phrase_compose_as_pulls_beside_ramps_one_share():
    terms = (RAMP,) + carry_terms() + phrase_terms()
    step, options, row = step_with(terms)

    # The step composes exactly the broker's own order over the same terms.
    assert row == compose(LAYOUT, terms, logits=LOGITS, mask=MASK, excluded=EXCLUDED)

    # One redistribution, and every MMH3Tools bias a pull on its declared rows.
    plan = step.plan(options)
    assert plan.shares == ((frozenset({9, 10, 11}), 0.5),)
    assert sorted((tuple(sorted(rows)), amount) for rows, amount in plan.pulls) == sorted([
        ((8, 9, 10, 11), -1.0), ((0, 1), 1.0), ((2,), 0.5), ((16,), 0.25), ((17,), 0.5),
        (PHRASE_ROWS, 3.0)])

    assert sum(row) == pytest.approx(1.0)
    assert row[17] == 0.0 and row[19] == 0.0  # pulls cannot resurrect a held row

    # The declaration moved the row: it is neither RAMP alone nor the pulls alone.
    assert row != row_of((RAMP,))
    assert row != row_of(carry_terms() + phrase_terms())


def test_no_declaration_order_and_no_pack_rename_can_move_the_compiled_row():
    terms = (RAMP,) + carry_terms() + phrase_terms()
    compiled = row_of(terms)

    renamed = tuple(AttentionTerm(f'zz.renamed.{index}', term.mode, term.rows, term.amount)
                    for index, term in enumerate(terms))
    for ordering in itertools.permutations(terms):
        assert row_of(ordering) == compiled
    assert row_of(renamed) == row_of(tuple(reversed(renamed))) == compiled


# --- A second competing redistribution refuses, by name, with one remedy -------

def test_a_second_share_over_intersecting_rows_refuses_by_name_with_one_remedy():
    tara = AttentionTerm('tara.redistribute', 'share', (10,), 2.0)
    for ordering in ((RAMP, tara) + carry_terms() + phrase_terms(),
                     (tara, RAMP) + phrase_terms() + carry_terms()):
        with pytest.raises(PreparationError) as caught:
            row_of(ordering)
        message = str(caught.value)
        writers, reason = parse_refusal(message)
        assert sorted(writers) == ['ramp.share', 'tara.redistribute']
        assert 'both share the attention rows' in reason
        assert message.count(REMEDY) == 1
        assert REMEDY == CONTRACT_REMEDY

    # Refused before loading: the logits are not even a row, and are never read.
    with pytest.raises(PreparationError, match='both share the attention rows'):
        compose(LAYOUT, (RAMP, tara), logits=())


def test_disjoint_shares_still_compose_so_the_refusal_is_about_intersection():
    tara = AttentionTerm('tara.redistribute', 'share', (PHRASE_ROWS[0],), 2.0)
    row = row_of((RAMP, tara) + carry_terms() + phrase_terms())
    assert sum(row) == pytest.approx(1.0)
    assert row[17] == 0.0 and row[19] == 0.0


# --- Neither pack degrades the other ------------------------------------------

def test_only_carry_or_only_phrase_changes_nothing_but_its_own_rows():
    carry = carry_terms()
    phrase = phrase_terms()
    both = row_of((RAMP,) + carry + phrase)
    carry_only = row_of((RAMP,) + carry)
    phrase_only = row_of((RAMP,) + phrase)
    bare = row_of((RAMP,))

    # Each declaration is exactly the broker's composition of the terms it names.
    assert carry_only == compose(LAYOUT, (RAMP,) + carry, logits=LOGITS, mask=MASK, excluded=EXCLUDED)
    assert phrase_only == compose(LAYOUT, (RAMP,) + phrase, logits=LOGITS, mask=MASK, excluded=EXCLUDED)
    for row in (both, carry_only, phrase_only, bare):
        assert sum(row) == pytest.approx(1.0)   # one normalization, always
        assert row[17] == 0.0 and row[19] == 0.0

    # A pull adds a logit, so the rows no share owns carry each pack's declared
    # amount exactly, whatever the other pack declared: the sums are independent.
    outside = (0, 1, 2, 4, 5, 16)
    carry_logit = {0: 1.0, 1: 1.0, 2: 0.5, 16: 0.25}   # the share's rows are not compared
    phrase_logit = {row: 3.0 for row in PHRASE_ROWS}
    for first, second in zip(outside, outside[1:]):
        assert both[first] / both[second] == pytest.approx(
            (carry_only[first] / carry_only[second]) * (phrase_only[first] / phrase_only[second]))
        assert log(both[first] / both[second]) - log(carry_only[first] / carry_only[second]) == \
            pytest.approx(phrase_logit.get(first, 0.0) - phrase_logit.get(second, 0.0))
        assert log(both[first] / both[second]) - log(phrase_only[first] / phrase_only[second]) == \
            pytest.approx(carry_logit.get(first, 0.0) - carry_logit.get(second, 0.0))


def test_a_zero_bias_and_a_gated_step_declare_nothing():
    assert CarryAttention().declaration(BROKER, PACKED, carried_latents=CARRIED_LATENTS) == ()
    assert phrase_terms(PhraseAttention(bias=0.0, prompt_ids=PROMPT_IDS,
                                        without_phrase_ids=WITHOUT_PHRASE_IDS)) == ()
    # A phrase that is not in this prompt declares nothing for this step.
    assert phrase_terms(PhraseAttention(bias=3.0, prompt_ids=PROMPT_IDS,
                                        without_phrase_ids=PROMPT_IDS)) == ()
    # MMH3Tools' block filter, its sigma window, and both at once.
    assert carry_terms(CarryAttention(carry_bias=-1.0, blocks='0-5'), block_index=12) == ()
    windowed = CarryAttention(carry_bias=-1.0, sigma_range=(0.2, 0.6))
    assert carry_terms(windowed, block_index=12, sigma=0.9) == ()
    assert carry_terms(windowed, block_index=12, sigma=None) == ()
    assert len(carry_terms(windowed, block_index=12, sigma=0.4)) == 1
    assert block_indices('0-1, 4') == frozenset({0, 1, 4})
    assert block_indices('') == frozenset()

    # A step that declares nothing composes its own softmax: no degradation.
    assert row_of(()) == compose(LAYOUT, (), logits=LOGITS, mask=MASK, excluded=EXCLUDED)


# --- Refused by name, with the contract's exactly one remedy -------------------

def test_the_looping_sampler_is_refused_by_name_with_one_remedy():
    with pytest.raises(PreparationError) as caught:
        refuse_looping_sampler()
    message = str(caught.value)
    assert parse_refusal(message)[0] == (LOOPING_CONTROL,)
    assert 'per-chunk masks' in message
    assert message.count(REMEDY) == 1


def test_a_value_row_scale_is_refused_rather_than_dropped():
    hand = PhraseAttention(bias=3.0, prompt_ids=PROMPT_IDS, without_phrase_ids=WITHOUT_PHRASE_IDS,
                           value_scale=0.5)
    with pytest.raises(PreparationError) as caught:
        phrase_terms(hand)
    message = str(caught.value)
    assert parse_refusal(message)[0] == (CONTROL_PHRASE,)
    assert 'value_scale' in message
    assert message.count(REMEDY) == 1
