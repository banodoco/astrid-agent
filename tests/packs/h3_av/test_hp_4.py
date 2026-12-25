"""HP-4: declared padding separates sampled reads from delivered frames."""
from __future__ import annotations

import json
import re
from fractions import Fraction
from pathlib import Path

import pytest

from astrid.packs.h3_av.shared.timing import SampledClock, convert_clock_parameter

FIXTURE = Path(__file__).parent / 'fixtures' / 'hold_padding_clock.json'


def _cases():
    return json.loads(FIXTURE.read_text())['cases']


def _clock(name):
    case = _cases()[name]
    return SampledClock.from_frame_map(case['frame_map'], canvas_frames=case['canvas_frames'],
        padding_frames=case['padding_frames'], path=f'fixture.{name}')


def _curve(keys, frame):
    if frame <= keys[0][0]:
        return Fraction(keys[0][1])
    for (x0, y0), (x1, y1) in zip(keys, keys[1:]):
        if frame <= x1:
            return Fraction(y0) + (Fraction(frame) - x0) * (Fraction(y1) - y0) / (x1 - x0)
    return Fraction(keys[-1][1])


@pytest.mark.parametrize('name', list(_cases()))
def test_sampled_clock_table(name):
    case = _cases()[name]
    clock = _clock(name)
    assert clock.reads == tuple(case['reads'])
    assert clock.delivered == tuple(case['delivered'])
    assert [delivered is None for delivered in clock.delivered] == case['padding']
    recovery = clock.recovery(path='fixture.recovery')
    assert recovery == tuple(case['recovery'])
    assert clock.check_inverse(recovery, path='fixture.inverse') == tuple(case['recovery'])
    curve = tuple(_curve(case['curve_keys'], frame) for frame in clock.reads)
    assert curve == tuple(Fraction(str(value)) for value in case['curve'])
    audio = tuple(None if delivered is None else delivered * 2000 for delivered in clock.delivered)
    assert audio == tuple(case['audio_offsets'])


@pytest.mark.parametrize('name', list(_cases()))
def test_sampled_clock_masks(name):
    case = _cases()[name]
    clock = _clock(name)
    for mask in case['masks']:
        sampled = clock.interval(*mask['delivered'], path='fixture.mask')
        assert sampled == tuple(mask['sampled'])
        latent = convert_clock_parameter(sampled,
            {'clock': 'mask_time', 'space': 'latent', 'kept_policy': 'allow', 'unsampled_policy': 'refuse'},
            canvas_frames=len(case['frame_map']), frame_map=tuple(range(len(case['frame_map']))),
            path='fixture.mask.latent')
        assert latent == mask['latent']


@pytest.mark.parametrize('name', list(_cases()))
def test_sampled_clock_lookups(name):
    clock = _clock(name)
    for row in _cases()[name]['lookups']:
        selector = row.get('selector')
        if 'refused' in row:
            with pytest.raises(ValueError, match=re.escape(row['refused'])):
                clock.slot(row['frame'], path='fixture.slot', selector=selector)
        else:
            assert clock.slot(row['frame'], path='fixture.slot', selector=selector) == row['slot']


@pytest.mark.parametrize('name', list(_cases()))
def test_sampled_clock_bad_inverses(name):
    clock = _clock(name)
    for row in _cases()[name]['bad_inverses']:
        with pytest.raises(ValueError, match=re.escape(row['refused'])):
            clock.check_inverse(row['picks'], path='fixture.inverse')


def test_repeated_and_running_tails_give_equal_clocks():
    repeated = _clock('hold_repeated_tail')
    running = _clock('hold_running_tail')
    held = _clock('held_final_frame')
    assert repeated == running
    assert held.reads == repeated.reads
    assert held != repeated
    assert held.recovery(path='fixture.held') == repeated.recovery(path='fixture.repeated')
    assert held.interval(2, 3, path='fixture.held') != repeated.interval(2, 3, path='fixture.repeated')


def test_any_copy_of_a_hold_is_a_valid_inverse():
    assert _clock('hold').check_inverse((0, 2, 3), path='fixture.hold') == (0, 2, 3)


def test_sampled_clock_agrees_with_the_donor():
    frame_map = tuple(range(81, 154))
    clock = SampledClock.from_frame_map(frame_map, canvas_frames=144, padding_frames=10, path='fixture.donor')
    assert clock.slot(143, path='fixture.donor') == 62
    assert clock.interval(120, 144, path='fixture.donor') == (39, 63)
    declaration = {'clock': 'clip_time', 'kept_policy': 'allow', 'unsampled_policy': 'refuse'}
    assert convert_clock_parameter({'frame': 143}, declaration, canvas_frames=144,
        frame_map=frame_map, path='fixture.donor') == 62
    assert convert_clock_parameter([120, 'end'], {**declaration, 'clock': 'frame_range'},
        canvas_frames=144, frame_map=frame_map, path='fixture.donor') == [39, 63]
    with pytest.raises(ValueError, match='ambiguous'):
        convert_clock_parameter({'frame': 1}, declaration, canvas_frames=3,
            frame_map=(0, 1, 1, 2), path='fixture.donor')


@pytest.mark.parametrize(('frame_map', 'padding_frames', 'reason'), [
    ([0, 1, 1, 2, 3], 0, 'beyond the canvas'),
    ([0, 1, 1, 2], 2, 'slot 2 is declared padding but reads frame 1'),
    ([0, 1, 2], 3, 'must leave a delivered frame'),
    ([0, True, 2], 0, 'nonnegative integer frames'),
    ([0, 1, 2], -1, 'must leave a delivered frame'),
])
def test_sampled_clock_refuses_bad_construction(frame_map, padding_frames, reason):
    with pytest.raises(ValueError, match=reason):
        SampledClock.from_frame_map(frame_map, canvas_frames=3, padding_frames=padding_frames, path='fixture.bad')


def test_sampled_clock_interval_refusals():
    clock = _clock('hold')
    with pytest.raises(ValueError, match='end must follow its start'):
        clock.interval(3, 2, path='fixture.interval')
    sparse = SampledClock.from_frame_map((0, 2), canvas_frames=3, padding_frames=0, path='fixture.sparse')
    with pytest.raises(ValueError, match='frame 1 is unsampled'):
        sparse.interval(0, 3, path='fixture.interval')
    scrambled = SampledClock.from_frame_map((0, 2, 1), canvas_frames=3, padding_frames=0, path='fixture.scrambled')
    with pytest.raises(ValueError, match='not contiguous'):
        scrambled.interval(0, 2, path='fixture.interval')
    with pytest.raises(ValueError, match='not contiguous'):
        scrambled.interval(1, 3, path='fixture.interval')
