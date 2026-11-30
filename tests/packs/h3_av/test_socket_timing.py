"""Typed provider parameters keep delivered and sampled clocks distinct."""
from fractions import Fraction

import pytest

from astrid.packs.h3_av.shared.timing import convert_clock_parameter, validate_loop_time_map


def test_declared_loop_preserves_the_compilers_sampled_arrangement():
    expected = tuple(range(81, 154))
    declaration = {'length': 73, 'time_map': list(expected), 'arrangement': 'fixture-prefix'}
    assert validate_loop_time_map(declaration, frame_map=expected,
        arrangement='fixture-prefix', path='fixture.loop') == expected


@pytest.mark.parametrize(('changes', 'reason'), [
    ({'length': 72}, 'declared loop length 72 differs from time-map length 73'),
    ({'length': 72, 'time_map': list(range(81, 153))}, 'differs from compiler length 73'),
    ({'arrangement': 'fixture-unrelated'}, 'declared loop arrangement differs'),
    ({'time_map': list(range(80, 153))}, 'declared loop time map differs'),
    ({'time_map': [False, *range(82, 154)]}, 'nonnegative integer frames'),
])
def test_declared_loop_cannot_change_length_or_arrangement(changes, reason):
    expected = tuple(range(81, 154))
    declaration = {'length': 73, 'time_map': list(expected), 'arrangement': 'fixture-prefix', **changes}
    with pytest.raises(ValueError, match=reason):
        validate_loop_time_map(declaration, frame_map=expected,
            arrangement='fixture-prefix', path='fixture.loop')


def _convert(value, *, clock='clip_time', frame_map=None, **changes):
    declaration = {'clock': clock, 'kept_policy': 'allow', 'unsampled_policy': 'refuse'}
    declaration.update(changes.pop('declaration', {}))
    return convert_clock_parameter(value, declaration, canvas_frames=144,
        frame_map=tuple(range(81, 154)) if frame_map is None else frame_map,
        path='fixture.position.at', **changes)


@pytest.mark.parametrize('value', [Fraction(143, 24), {'frame': 143}, 'end', {'seconds': Fraction(143, 24)}])
def test_clock_point_maps_delivered_end_to_sampled_frame(value):
    assert _convert(value) == 62


def test_clock_half_open_range_and_audio_sample_offset():
    assert _convert([120, 'end'], clock='frame_range') == [39, 63]
    assert _convert({'sample': 143 * 2000 + 17}, clock='audio_time') == 62 * 2000 + 17


def test_mask_clock_uses_h3_chunk_boundaries():
    assert _convert([3, 6], clock='mask_time', frame_map=tuple(range(154)),
                    declaration={'space': 'latent'}) == [1, 3]


def test_kept_unsampled_and_noncontiguous_clocks_refuse():
    with pytest.raises(ValueError, match='frame 80 is unsampled'):
        _convert({'frame': 80})
    with pytest.raises(ValueError, match='frame 120 is kept'):
        _convert({'frame': 120}, kept_frames=(120,), declaration={'kept_policy': 'refuse'})
    with pytest.raises(ValueError, match='not contiguous'):
        _convert([0, 3], clock='frame_range', frame_map=(0, 2, 1))
    with pytest.raises(ValueError, match='ambiguous'):
        _convert({'frame': 1}, frame_map=(0, 1, 1, 2))


def test_progress_and_depth_are_not_converted_as_clip_seconds():
    assert _convert(Fraction(1, 2), clock='denoising_progress') == 0.5
    assert _convert(12, clock='block_depth') == 12
    with pytest.raises(ValueError, match='between zero and one'):
        _convert(2, clock='denoising_progress')


@pytest.mark.parametrize('clock', ['reference_media_time', 'out_of_canvas_position'])
def test_clocks_without_source_or_spatial_maps_refuse_explicitly(clock):
    with pytest.raises(ValueError, match=f"clock '{clock}' requires an explicit source or spatial map"):
        _convert(0, clock=clock)
