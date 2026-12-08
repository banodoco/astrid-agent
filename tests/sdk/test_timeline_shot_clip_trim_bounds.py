"""A shot clip trimmed or extended to an exact frame count fits its millisecond shot."""
from __future__ import annotations

import copy
from fractions import Fraction

import pytest

from astrid.sdk.timeline._common import TimelineEditError
from astrid.sdk.timeline.checkout import Checkout


def _checkout(*, duration_ms=2583, clip=None):
    row = {'id': 'take', 'clipType': 'media', 'track': 'v', 'asset': 'a', 'at': 0, 'from': 0, 'to': 1, 'hold': 1}
    row.update(clip or {})
    return Checkout({
        'parent': {'config': {'theme_overrides': {'visual': {'canvas': {'fps': 24}}}, 'tracks': [], 'clips': []}},
        'placements': [{'occurrence_id': 'o1', 'shot_id': 's1', 'duration_ms': duration_ms,
                        'placement': {'start_ms': 0}}],
        'shots': {'s1': {'internal_timeline': {
            'tracks': [{'id': 'v', 'kind': 'visual'}],
            'clips': [row],
            'registry': {'assets': {'a': {'media_id': 'sha256:' + '0' * 64, 'type': 'video', 'duration': 4}}}}}},
    })


def _take(tl):
    return next(clip for clip in tl.clips if clip.id == 'take')


def _end(data):
    """The clip end as Runtime validation reads it: the decimal value of each JSON number."""
    return Fraction(str(data['at'])) + Fraction(str(data['hold'])) / Fraction(str(data.get('speed', 1)))


def test_trim_to_an_exact_frame_count_clamps_to_the_millisecond_shot_end():
    tl = _checkout()
    clip = _take(tl)
    assert tl.fps == 24
    # 62 frames from frame 8: 2.583334 s at six decimals, against a 2583 ms shot.
    clip.trim(8 / 24, 70 / 24)
    assert clip.data['from'] == 0.333333
    assert clip.data['hold'] == 2.583
    assert clip.data['to'] == 2.916333
    assert _end(clip.data) == Fraction(2583, 1000)
    assert Fraction(str(clip.data['to'])) - Fraction(str(clip.data['from'])) == Fraction(str(clip.data['hold']))


def test_trim_more_than_half_a_frame_past_the_shot_is_refused_with_the_overrun():
    tl = _checkout()
    clip = _take(tl)
    before = copy.deepcopy(clip.data)
    with pytest.raises(TimelineEditError, match=r'clip ends 42\.000 ms after its shot \(the shot is 2\.583 s\)'):
        clip.trim(8 / 24, 71 / 24)
    assert clip.data == before


def test_extend_to_an_exact_frame_count_clamps_and_larger_overruns_are_refused():
    tl = _checkout(clip={'at': 1, 'from': 0, 'to': 1, 'hold': 1})
    clip = _take(tl)
    clip.extend(frames=14)  # ends at 1 + 38/24 = 2.583333 s, a third of a millisecond past the shot
    assert _end(clip.data) == Fraction(2583, 1000)
    assert clip.data['to'] == clip.data['hold'] == 1.583
    before = copy.deepcopy(clip.data)
    with pytest.raises(TimelineEditError, match=r'clip ends 42\.000 ms after its shot'):
        clip.extend(frames=1)
    assert clip.data == before


def test_trim_inside_the_shot_is_unchanged():
    tl = _checkout()
    clip = _take(tl)
    clip.trim(8 / 24, 32 / 24)
    assert (clip.data['from'], clip.data['to'], clip.data['hold']) == (0.333333, 1.333333, 1.0)
