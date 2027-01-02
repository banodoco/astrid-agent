"""Reference occurrence registry — Plan 151 `OH3-2`.

Evidence class: **before the wire freeze** (disposable CPU contract fixtures, no
installed primitives). Plan 151 `tasks.md` -> RS1 evidence bar: the contract
cases `E08`-`E13` reproduced here, plus the `hold` rule and the read-only source
handles. Everything runs on the pure module
``astrid.packs.h3_av.shared.references``: no GPU, no browser, no ComfyUI, no
install, nothing rendered, and no core wire-format edit.

Two kinds of case live in this file, and the report says which is which:

* **Disposable-fixture contract proofs** — `E08`-`E13`, the `hold`/`min`
  combination rule and the read-only sources. These are proved here against the
  module, on CPU fixtures.
* **Installed projections remain gated on `151-RS1`.** Nothing here proves that
  RefMod, Timed References or Motion Context really run: the three mechanisms
  are exercised as declarations, not as installed readers. The installed
  projections (`E08`-`E11` on the live path, `E21`-`E22` weight proofs) stay
  gated on `151-RS1`, as the plan's evidence bar records.
"""
from __future__ import annotations

import math

import pytest

from astrid.packs.h3_av.shared.references import (
    HOLD_DOMAINS,
    MECHANISMS,
    READ_ONLY_SOURCES,
    Admission,
    Lowering,
    MaskClaim,
    Projection,
    ReferenceContractError,
    ReferenceOccurrence,
    ReferenceOccurrenceRegistry,
    admit_lowering,
    admit_source,
    combine_holds,
    lower,
    region,
)

# --- Fixtures ----------------------------------------------------------------

def projection(mechanism, *, placement=None, order=0, token_cost=0, domain='video',
               coordinate_system=None):
    return Projection(mechanism, placement or f'{mechanism}:place', order, token_cost, domain,
                      coordinate_system)


def occurrence(asset, label, *, pack='pack-a', source='video', at_seconds=None, projections=None):
    return ReferenceOccurrence(pack, asset, label, source,
                               tuple(projections) if projections is not None
                               else (projection('conditioning'),),
                               at_seconds)


def refmod_entry():
    """RefMod latent conditioning — one projection of the shared occurrence."""
    return projection('conditioning', placement='per_branch:latents', order=0, domain='video')


def timed_reference_entry():
    """Timed References — a tokenizer edit that runs before encode."""
    return projection('tokenizer', placement='prefix:phrase', order=0, token_cost=12, domain='text')


def motion_context_entry():
    """Motion Context — host continuation, read last."""
    return projection('host_continuation', placement='tail:frames', order=0, domain='video')


# --- E08 three projections, one identity --------------------------------------

def test_e08_refmod_timed_references_and_motion_context_share_one_identity():
    registry = ReferenceOccurrenceRegistry()
    identity = registry.declare(occurrence(
        'refmod-asset', 'subject-a', source='video', at_seconds=0.0,
        projections=[refmod_entry(), timed_reference_entry(), motion_context_entry()]))

    placed = registry.projections()
    assert len(placed) == 3
    assert {row.occurrence_id for row in placed} == {identity}
    assert {row.mechanism for row in placed} == set(MECHANISMS) - {'packed_layout'}
    # One occurrence, one identity: the projections differ in representation only.
    assert registry.identities() == (identity,)
    # Timed edits run before encode, so the tokenizer projection sorts first.
    assert placed[0].mechanism == 'tokenizer'


def test_e08_a_projection_declares_its_coordinate_system_and_the_host_checks_it():
    registry = ReferenceOccurrenceRegistry()
    registry.declare(occurrence('asset-a', 'one', projections=[
        projection('tokenizer', coordinate_system='clip_time'),
        projection('conditioning', coordinate_system='latent_index'),
        projection('host_continuation', coordinate_system='frame'),
    ]))
    assert {(row.mechanism, row.coordinate_system) for row in registry.projections()} == {
        ('tokenizer', 'clip_time'),
        ('conditioning', 'latent_index'),
        ('host_continuation', 'frame'),
    }


def test_a_projection_may_not_claim_another_mechanism_coordinate_system():
    with pytest.raises(ReferenceContractError) as caught:
        projection('tokenizer', coordinate_system='frame')
    assert 'coordinate system' in str(caught.value)
    assert 'declare the' in str(caught.value)


# --- E09 same asset declared twice — two identities, no collapse --------------

def test_e09_the_same_asset_declared_twice_is_two_identities():
    registry = ReferenceOccurrenceRegistry()
    first = registry.declare(occurrence('shared-asset', 'subject-a'))
    second = registry.declare(occurrence('shared-asset', 'pose-b'))

    assert first != second
    assert registry.identities() == (first, second)
    assert len(registry.projections()) == 2


def test_e09_two_occurrences_of_one_asset_do_not_collide_in_the_packed_layout():
    registry = ReferenceOccurrenceRegistry()
    registry.declare(occurrence('shared-asset', 'subject-a'))
    registry.declare(occurrence('shared-asset', 'pose-b'))
    layout = registry.pack()
    assert {row.occurrence_id for row in layout.references} == set(registry.identities())
    assert len(layout.references) == 2


# --- two packs, one asset and label -- two identities, order-independent -------

def q3_declarations():
    """RS1.8 Q3: two packs name the same asset and label, at different costs."""
    return (
        occurrence('shared-asset', 'subject-a', pack='pack-a',
                   projections=[projection('tokenizer', token_cost=5, domain='text')]),
        occurrence('shared-asset', 'subject-a', pack='pack-b',
                   projections=[projection('tokenizer', token_cost=9, domain='text')]),
    )


@pytest.mark.parametrize('order', [(0, 1), (1, 0)], ids=['a-then-b', 'b-then-a'])
def test_two_packs_using_one_asset_and_label_both_pack(order):
    declarations = q3_declarations()
    registry = ReferenceOccurrenceRegistry()
    identities = [registry.declare(declarations[index]) for index in order]

    assert len(set(identities)) == 2
    assert [len(registry.takes(identity)) for identity in identities] == [1, 1]
    layout = registry.pack()
    assert [(row.occurrence_id, row.token_cost) for row in layout.references] == [
        ('pack-a/shared-asset~subject-a', 5),
        ('pack-b/shared-asset~subject-a', 9),
    ]
    assert layout.packed_tokens == 14


def test_two_packs_using_one_asset_and_label_pack_identically_in_both_orders():
    first, second = q3_declarations()
    forward, backward = ReferenceOccurrenceRegistry(), ReferenceOccurrenceRegistry()
    for entry in (first, second):
        forward.declare(entry)
    for entry in (second, first):
        backward.declare(entry)

    assert forward.pack() == backward.pack()


# --- E10 duplicate assets, removal and retry ----------------------------------

def test_e10_a_duplicate_declaration_is_a_retained_take_not_a_truncation():
    registry = ReferenceOccurrenceRegistry()
    identity = registry.declare(occurrence('dup-asset', 'shot-1'))
    assert registry.declare(occurrence('dup-asset', 'shot-1')) == identity

    takes = registry.takes(identity)
    assert [take.ordinal for take in takes] == [1, 2]
    assert registry.history() == takes
    assert registry.identities() == (identity,)


def test_e10_removal_leaves_other_identities_and_prior_takes_intact():
    registry = ReferenceOccurrenceRegistry()
    first = registry.declare(occurrence('asset-a', 'one'))
    second = registry.declare(occurrence('asset-b', 'two'))
    registry.declare(occurrence('asset-b', 'two'))

    registry.remove(first)
    assert registry.identities() == (second,)
    # Nothing is silently truncated: the removed identity keeps its take history.
    assert len(registry.takes(first)) == 1
    assert len(registry.takes(second)) == 2
    assert len(registry.history()) == 3


def test_e10_a_retry_after_removal_restores_the_identity_and_appends_a_take():
    registry = ReferenceOccurrenceRegistry()
    identity = registry.declare(occurrence('asset-a', 'one'))
    registry.remove(identity)
    assert registry.identities() == ()

    assert registry.declare(occurrence('asset-a', 'one')) == identity
    assert registry.identities() == (identity,)
    assert [take.ordinal for take in registry.takes(identity)] == [1, 2]


def test_e10_removing_an_unknown_identity_refuses_with_a_remedy():
    with pytest.raises(ReferenceContractError) as caught:
        ReferenceOccurrenceRegistry().remove('nobody~nowhere')
    assert 'is not declared' in str(caught.value)
    assert 'remove an occurrence that was declared' in str(caught.value)


# --- E11 equal timestamps in unrelated domains — not collapsed ----------------

def test_e11_equal_timestamps_in_unrelated_domains_are_not_collapsed():
    registry = ReferenceOccurrenceRegistry()
    video = registry.declare(occurrence('video-asset', 'a', at_seconds=3.2, projections=[
        projection('conditioning', domain='video')]))
    audio = registry.declare(occurrence('audio-asset', 'b', at_seconds=3.2, projections=[
        projection('conditioning', domain='audio')]))

    assert video != audio
    groups = registry.groups()
    assert [(domain, at) for domain, at, _ in groups] == [('audio', 3.2), ('video', 3.2)]
    assert len(groups) == 2
    assert {identity for _, _, ids in groups for identity in ids} == {video, audio}


def test_e11_equal_timestamps_in_one_domain_do_group_together():
    registry = ReferenceOccurrenceRegistry()
    first = registry.declare(occurrence('asset-a', 'one', at_seconds=1.0))
    second = registry.declare(occurrence('asset-b', 'two', at_seconds=1.0))
    assert registry.groups() == (('video', 1.0, (first, second)),)


# --- RS1.13 a reference time is a finite float --------------------------------

@pytest.mark.parametrize('value', [math.nan, math.inf, -math.inf],
                         ids=['nan', 'positive-infinity', 'negative-infinity'])
def test_rs113_a_reference_time_must_be_finite(value):
    with pytest.raises(ReferenceContractError) as caught:
        occurrence('asset-a', 'one', at_seconds=value)
    assert 'declare a finite float' in str(caught.value)


def test_rs113_a_non_numeric_reference_time_is_still_refused():
    with pytest.raises(ReferenceContractError) as caught:
        occurrence('asset-a', 'one', at_seconds='1.0')
    assert 'declare a finite float' in str(caught.value)


def test_rs113_a_finite_reference_time_is_admitted_and_kept():
    declared = occurrence('asset-a', 'one', at_seconds=3.2)
    assert declared.at_seconds == 3.2
    assert occurrence('asset-a', 'two', at_seconds=None).at_seconds is None


# --- E12 a multi-output lowering is admitted all-or-nothing -------------------

def test_e12_a_multi_output_lowering_is_admitted_all_or_nothing():
    lowering = Lowering('mmh3.reference', 'conditioning', reads=('clip', 'vae'),
                        assets=('asset-a',), slots=('conditioning', 'latents', 'mask'))
    produced = {'conditioning': 'c', 'latents': 'l', 'mask': 'm'}

    admitted = admit_lowering(lowering, 'pack')
    assert isinstance(admitted, Admission)
    assert admitted.slots == ('conditioning', 'latents', 'mask')
    assert tuple(lower(lowering, produced, 'pack')) == ('conditioning', 'latents', 'mask')


def test_e12_a_missing_declared_slot_refuses_the_whole_lowering():
    lowering = Lowering('mmh3.reference', 'conditioning', slots=('conditioning', 'latents', 'mask'))
    with pytest.raises(ReferenceContractError) as caught:
        lower(lowering, {'conditioning': 'c', 'mask': 'm'}, 'pack')
    assert "'latents'" in str(caught.value)
    assert 'produce every declared slot' in str(caught.value)


def test_e12_an_undeclared_output_is_refused_as_arbitrary_latents():
    lowering = Lowering('mmh3.reference', 'conditioning', slots=('conditioning',))
    with pytest.raises(ReferenceContractError) as caught:
        lower(lowering, {'conditioning': 'c', 'latents': 'l'}, 'pack')
    assert "'latents'" in str(caught.value)
    assert 'undeclared latent outputs are refused' in str(caught.value)


def test_e12_a_lowering_must_declare_at_least_one_slot():
    with pytest.raises(ReferenceContractError) as caught:
        admit_lowering(Lowering('mmh3.empty', 'conditioning', slots=()), 'pack')
    assert 'declares no output slot' in str(caught.value)


# --- E13 an asset bound to a non-`model` lowering -----------------------------

def test_e13_an_asset_on_a_non_model_lowering_is_admitted():
    for kind in ('conditioning', 'reference'):
        assert kind != 'model'
        admitted = admit_lowering(
            Lowering(f'pack.{kind}', kind, reads=('video',), assets=('asset-a',),
                     slots=('conditioning',)), 'pack')
        assert admitted.kind == kind
        assert admitted.reads == ('video',)


def test_e13_an_unknown_lowering_kind_is_still_refused():
    with pytest.raises(ReferenceContractError) as caught:
        admit_lowering(Lowering('pack.bogus', 'guider', slots=('conditioning',)), 'pack')
    assert 'unknown lowering kind' in str(caught.value)
    assert 'use one of' in str(caught.value)


# --- read-only sources --------------------------------------------------------

def test_clip_vae_and_video_are_admitted_read_only_sources():
    assert READ_ONLY_SOURCES == ('clip', 'vae', 'video')
    for kind in READ_ONLY_SOURCES:
        assert admit_source(kind, 'pack') == kind


def test_a_read_only_source_cannot_be_a_declared_output():
    with pytest.raises(ReferenceContractError) as caught:
        admit_lowering(Lowering('pack.writeback', 'conditioning', slots=('clip',)), 'pack')
    assert 'read-only source' in str(caught.value)
    assert 'may be read, never written' in str(caught.value)


def test_a_handle_is_admitted_only_from_the_stage_it_is_valid_at():
    assert admit_source('clip', 'encode') == 'clip'
    assert admit_source('clip', 'sample') == 'clip'
    with pytest.raises(ReferenceContractError) as caught:
        admit_source('clip', 'collect')
    assert 'not valid at stage' in str(caught.value)
    assert "read it at stage 'encode' or later" in str(caught.value)

    with pytest.raises(ReferenceContractError) as caught:
        ReferenceOccurrenceRegistry(stage='collect').declare(
            occurrence('asset-a', 'one', source='clip'))
    assert "'clip'" in str(caught.value)


def test_an_unknown_source_kind_is_refused():
    with pytest.raises(ReferenceContractError) as caught:
        admit_source('laser', 'pack')
    assert 'unknown handle kind' in str(caught.value)


# --- declarations are ordered by the host, not by the author -------------------

def test_declaration_order_does_not_change_the_packed_layout():
    entries = [
        occurrence('asset-a', 'one', at_seconds=2.0, projections=[
            projection('conditioning', order=1), projection('tokenizer', token_cost=4)]),
        occurrence('asset-b', 'two', at_seconds=1.0, projections=[
            projection('conditioning', order=0)]),
    ]
    forward, backward = ReferenceOccurrenceRegistry(), ReferenceOccurrenceRegistry()
    for entry in entries:
        forward.declare(entry)
    for entry in reversed(entries):
        backward.declare(entry)

    assert forward.pack() == backward.pack()
    assert forward.pack().digest == backward.pack().digest


def test_token_cost_is_declared_per_projection_and_summed_per_mechanism():
    registry = ReferenceOccurrenceRegistry()
    registry.declare(occurrence('asset-a', 'one', projections=[
        projection('tokenizer', token_cost=12), projection('tokenizer', order=1, token_cost=5),
        projection('packed_layout', token_cost=0)]))
    layout = registry.pack()
    assert layout.cost['tokenizer'] == 17
    assert layout.packed_tokens == 17


def test_the_layout_packs_once_and_freezes():
    registry = ReferenceOccurrenceRegistry()
    registry.declare(occurrence('asset-a', 'one'))
    registry.pack()
    assert registry.packed is True
    assert registry.pack().digest == registry.pack().digest  # idempotent read of the same layout

    with pytest.raises(ReferenceContractError) as caught:
        registry.declare(occurrence('asset-b', 'two'))
    assert 'packed and frozen' in str(caught.value)
    assert 'nothing rebuilds the layout later' in str(caught.value)


# --- the `hold` rule: elementwise min, video and audio held separately --------

def test_holds_combine_with_an_elementwise_min():
    first = region('video', 8, [(2, 5, 0.4)])
    second = region('video', 8, [(4, 7, 0.9)])
    combined = combine_holds([first, second], 8)['video']
    assert combined == (1.0, 1.0, 0.4, 0.4, 0.4, 0.9, 0.9, 1.0)


def test_a_hard_zero_stays_zero():
    hard = region('video', 6, [(2, 4, 0.0)])
    soft = region('video', 6, [(3, 5, 1.0)])
    assert combine_holds([hard, soft], 6)['video'] == (1.0, 1.0, 0.0, 0.0, 1.0, 1.0)


def test_no_claim_can_un_hold_anothers_region():
    holder = region('video', 6, [(1, 3, 0.25)])
    permissive = region('video', 6)  # all ones: asks for nothing
    assert combine_holds([holder, permissive], 6)['video'] == (1.0, 0.25, 0.25, 1.0, 1.0, 1.0)
    # Order cannot matter: min is commutative, so a later claim never lifts a hold.
    assert combine_holds([permissive, holder], 6)['video'] == combine_holds([holder, permissive],
                                                                           6)['video']


def test_a_partly_covered_tick_rounds_toward_protection():
    assert combine_holds([region('video', 4, [(1, 3, 0.3)]),
                          region('video', 4, [(1, 3, 0.8)])], 4)['video'][1] == 0.3


def test_video_and_audio_are_held_separately():
    combined = combine_holds([region('video', 4, [(0, 1, 0.0)]),
                              region('audio', 4, [(3, 4, 0.5)])], 4)
    assert set(combined) == set(HOLD_DOMAINS)
    assert combined['video'] == (0.0, 1.0, 1.0, 1.0)
    assert combined['audio'] == (1.0, 1.0, 1.0, 0.5)


def test_the_registry_owns_the_holds_and_packs_them_with_the_references():
    registry = ReferenceOccurrenceRegistry(hold_ticks=4)
    registry.declare(occurrence('asset-a', 'one'))
    registry.claim(region('video', 4, [(0, 2, 0.0)]))
    registry.claim(region('audio', 4, [(2, 4, 0.5)]))

    layout = registry.pack()
    assert layout.holds['video'] == (0.0, 0.0, 1.0, 1.0)
    assert layout.holds['audio'] == (1.0, 1.0, 0.5, 0.5)


def test_a_claim_of_the_wrong_length_is_refused():
    with pytest.raises(ReferenceContractError) as caught:
        combine_holds([region('video', 6)], 4)
    assert 'covers 6 ticks, not 4' in str(caught.value)
    assert 'one value per tick' in str(caught.value)


def test_a_hold_outside_the_unit_interval_is_refused():
    with pytest.raises(ReferenceContractError) as caught:
        MaskClaim('video', (0.5, 1.5))
    assert 'outside [0, 1]' in str(caught.value)


def test_a_claim_in_an_unknown_domain_is_refused():
    with pytest.raises(ReferenceContractError) as caught:
        region('depth', 4)
    assert 'unknown hold domain' in str(caught.value)
    with pytest.raises(ReferenceContractError) as caught:
        MaskClaim('text', (1.0,))
    assert 'hold one of' in str(caught.value)


def test_a_region_outside_its_ticks_is_refused():
    with pytest.raises(ReferenceContractError) as caught:
        region('video', 4, [(2, 9, 0.0)])
    assert 'outside 0..4' in str(caught.value)
    assert 'keep every span inside' in str(caught.value)


def test_claims_cannot_accumulate_after_the_layout_is_frozen():
    registry = ReferenceOccurrenceRegistry(hold_ticks=4)
    registry.pack()
    with pytest.raises(ReferenceContractError) as caught:
        registry.claim(region('video', 4, [(0, 1, 0.0)]))
    assert 'packed and frozen' in str(caught.value)
