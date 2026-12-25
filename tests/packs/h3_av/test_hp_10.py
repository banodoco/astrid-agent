"""HP-10: composed time maps carry holds, grid padding and inverses through every clock."""
from __future__ import annotations

import json
import re
from fractions import Fraction
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared.timing import (
    SampledClock,
    convert_clock_parameter,
    hold_map_frame_map,
)

FIXTURE = Path(__file__).parent / 'fixtures' / 'hold_padding_clock.json'
POINT = {'clock': 'clip_time', 'kept_policy': 'allow', 'unsampled_policy': 'refuse'}
MASK = {'clock': 'mask_time', 'space': 'latent', 'kept_policy': 'allow', 'unsampled_policy': 'refuse'}
MAINODES = {'holds': [1, 2, 1, 3, 1, 1, 2], 'world_len': 7}


def _cases():
    return json.loads(FIXTURE.read_text())['cases']


def _clock(name):
    case = _cases()[name]
    return SampledClock.from_frame_map(case['frame_map'], canvas_frames=case['canvas_frames'],
        padding_frames=case['padding_frames'], path=f'fixture.{name}')


@pytest.mark.parametrize('name', list(_cases()))
def test_parameters_through_the_composed_clock_match_every_hp4_case(name):
    case, clock = _cases()[name], _clock(name)
    for mask in case['masks']:
        got = convert_clock_parameter(list(mask['delivered']), MASK, canvas_frames=case['canvas_frames'],
            clock_map=clock, path='fixture.mask')
        assert got == mask['latent']
        assert convert_clock_parameter(list(mask['delivered']), {**MASK, 'space': 'frames'},
            canvas_frames=case['canvas_frames'], clock_map=clock, path='fixture.mask') == mask['sampled']
    for row in case['lookups']:
        if 'selector' in row:
            continue  # a selector picks among copies; the point conversion never does
        frame = {'frame': row['frame']}
        if 'refused' in row:
            with pytest.raises(ValueError, match=re.escape(row['refused'])):
                convert_clock_parameter(frame, POINT, canvas_frames=case['canvas_frames'],
                    clock_map=clock, path='fixture.point')
        else:
            assert convert_clock_parameter(frame, POINT, canvas_frames=case['canvas_frames'],
                clock_map=clock, path='fixture.point') == row['slot']
    assert clock.evaluate_curve(case['curve_keys'], path='fixture.curve') == tuple(
        Fraction(str(value)) for value in case['curve'])
    assert clock.delivered_length == len(clock.recovery(path='fixture.recovery'))


def test_a_clock_and_a_raw_frame_map_are_not_both_accepted():
    clock = _clock('hold')
    with pytest.raises(ValueError, match='either a frame map or a composed clock'):
        convert_clock_parameter({'frame': 0}, POINT, canvas_frames=3, frame_map=(0, 1, 1, 2),
            clock_map=clock, path='fixture.both')
    with pytest.raises(ValueError, match='differs from the composed clock'):
        convert_clock_parameter({'frame': 0}, POINT, canvas_frames=4, clock_map=clock, path='fixture.canvas')
    with pytest.raises(ValueError, match='nonnegative integer frames'):
        convert_clock_parameter({'frame': 0}, POINT, canvas_frames=3, path='fixture.none')


def test_mainodes_hold_map_composes_and_inverts_to_the_world_length():
    world = len(MAINODES['holds'])
    first = SampledClock.padded(tuple(range(world)), canvas_frames=world, path='pass1')
    media = SampledClock.from_frame_map(hold_map_frame_map(MAINODES, path='holds'),
        canvas_frames=world, padding_frames=0, path='holds')
    assert hold_map_frame_map([1, 2, 1], path='bare') == (0, 1, 1, 2)
    composed = first.compose(media, path='compose')
    assert composed.reads == media.reads == (0, 1, 1, 2, 3, 3, 3, 4, 5, 6, 6)
    assert composed.delivered_length == world
    inverse = first.compose_inverse(media, earlier_picks=first.recovery(path='first'),
        media_picks=media.recovery(path='media'), path='compose')
    assert inverse == composed.recovery(path='composed') == (0, 1, 3, 4, 7, 8, 9)
    assert len(inverse) == world
    # Another copy of a held frame is as good as the first; the length is not negotiable.
    assert composed.check_inverse((0, 2, 3, 6, 7, 8, 10), path='copy') == (0, 2, 3, 6, 7, 8, 10)
    with pytest.raises(ValueError, match='length'):
        composed.check_inverse(inverse[:-1], path='short')


def test_composition_survives_padding_in_either_pass():
    holds = hold_map_frame_map([1, 2, 1], path='holds')
    first = SampledClock.from_frame_map((0, 1, 2, 2), canvas_frames=3, padding_frames=1, path='pass1')
    media = SampledClock.from_frame_map((*holds, 2), canvas_frames=3, padding_frames=1, path='media')
    composed = first.compose(media, path='compose')
    assert composed.reads == (0, 1, 1, 2, 2) and composed.delivered == (0, 1, 1, 2, None)
    assert first.compose_inverse(media, earlier_picks=(0, 1, 2), media_picks=(0, 1, 3), path='compose') == (0, 1, 3)
    with pytest.raises(ValueError, match='slot 4 is padding'):
        first.compose_inverse(media, earlier_picks=(0, 1, 2), media_picks=(0, 1, 4), path='compose')


def test_dial_keyed_at_a_delivered_frame_lands_at_the_same_real_time_in_both_passes():
    world = 24
    holds = [1] * 10 + [3] + [1] * 13
    first = SampledClock.padded(tuple(range(world)), canvas_frames=world, path='pass1')
    media = SampledClock.from_frame_map(hold_map_frame_map(holds, path='holds'),
        canvas_frames=world, padding_frames=0, path='holds')
    second = first.compose(media, path='compose')
    for frame in (0, 5, 9, 11, 23):
        declaration = {'frame': frame}
        slot_one = convert_clock_parameter(declaration, POINT, canvas_frames=world, clock_map=first, path='p1')
        slot_two = convert_clock_parameter(declaration, POINT, canvas_frames=world, clock_map=second, path='p2')
        assert first.real_time(slot_one, path='p1') == second.real_time(slot_two, path='p2') == Fraction(frame, 24)
    with pytest.raises(ValueError, match='ambiguous'):
        convert_clock_parameter({'frame': 10}, POINT, canvas_frames=world, clock_map=second, path='p2')
    keys = [[0, 0], [10, 1], [23, 0]]
    one, two = first.evaluate_curve(keys, path='p1'), second.evaluate_curve(keys, path='p2')
    assert two == tuple(one[frame] for frame in second.reads)
    assert one[10] == 1 and {two[slot] for slot in range(10, 13)} == {Fraction(1)}


def test_identity_120_pads_to_124_and_restores_each_position_once():
    clock = SampledClock.padded(tuple(range(120)), canvas_frames=120, path='identity')
    assert len(clock.reads) == 124 and clock.padding_frames == 4
    assert clock.reads[-5:] == (119,) * 5 and clock.delivered[-4:] == (None,) * 4
    picks = clock.recovery(path='identity.recovery')
    assert picks == tuple(range(120)) and len(set(picks)) == 120 and max(picks) < 120
    assert clock.check_inverse(picks, path='identity.inverse') == picks
    assert clock.delivered_length == 120
    with pytest.raises(ValueError, match='padding'):
        clock.check_inverse((*picks[:-1], 120), path='identity.inverse')
    with pytest.raises(ValueError, match='length'):
        clock.check_inverse((*picks, 120), path='identity.inverse')
    # A run that is already on the grid takes no padding.
    assert SampledClock.padded(tuple(range(124)), canvas_frames=124, path='grid').padding_frames == 0


def test_a_mismatched_inverse_or_media_map_is_refused():
    world = 4
    first = SampledClock.padded(tuple(range(world)), canvas_frames=world, path='pass1')
    media = SampledClock.from_frame_map((0, 1, 1, 2, 3), canvas_frames=world, padding_frames=0, path='media')
    good_first, good_media = first.recovery(path='first'), media.recovery(path='media')
    assert first.compose_inverse(media, earlier_picks=good_first, media_picks=good_media, path='c') == (0, 1, 3, 4)
    with pytest.raises(ValueError, match='reads frame 1, not 2'):
        first.compose_inverse(media, earlier_picks=good_first, media_picks=(0, 1, 2, 4), path='c')
    with pytest.raises(ValueError, match='length'):
        first.compose_inverse(media, earlier_picks=good_first, media_picks=good_media[:-1], path='c')
    with pytest.raises(ValueError, match='length'):
        first.compose_inverse(media, earlier_picks=good_first[:-1], media_picks=good_media, path='c')
    wrong_world = SampledClock.from_frame_map((0, 1, 2), canvas_frames=3, padding_frames=0, path='media')
    with pytest.raises(ValueError, match='media map reads 3 frames but the earlier pass delivered 4'):
        first.compose(wrong_world, path='c')
    # Padding the earlier pass does not change what it delivered.
    padded_first = SampledClock.padded(tuple(range(120)), canvas_frames=120, path='pass1')
    with pytest.raises(ValueError, match='delivered 120'):
        padded_first.compose(SampledClock.from_frame_map(tuple(range(124)), canvas_frames=124,
            padding_frames=0, path='media'), path='c')


@pytest.mark.parametrize(('payload', 'reason'), [
    ({'holds': []}, "non-empty 'holds'"),
    ({'holds': [1, 0]}, 'positive integers'),
    ({'holds': [1, True]}, 'positive integers'),
    ({'holds': [1, 2], 'world_len': 3}, 'does not match 2 holds'),
    ({'holds': [1, 2], 'world_len': True}, 'does not match 2 holds'),
])
def test_hold_map_refusals(payload, reason):
    with pytest.raises(ValueError, match=reason):
        hold_map_frame_map(payload, path='holds')


def test_padded_refuses_an_impossible_grid():
    with pytest.raises(ValueError, match='cannot hold'):
        SampledClock.padded((0, 1, 2), canvas_frames=3, path='bad', grid=lambda delivered: delivered - 1)
