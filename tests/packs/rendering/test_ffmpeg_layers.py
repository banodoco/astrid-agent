import json
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
    RenderCommandInputs,
    TextOverlaySpec,
    build_filter_graph,
    build_render_command_from_inputs,
)
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import structural_reasons


def _inputs(clips):
    # These witnesses require black beneath transparent pixels, not the built-in theme background.
    timeline = {
        'theme_overrides': {'visual': {
            'background': '#000000',
            'canvas': {'width': 160, 'height': 90, 'fps': 10},
        }},
        'tracks': [{'id': 'top', 'kind': 'visual'}, {'id': 'bottom', 'kind': 'visual'}],
        'clips': clips,
    }
    registry = {'assets': {c['asset']: {'file': c['asset']} for c in clips}}
    return RenderCommandInputs(Path('timeline'), Path('assets'), Path('out'), timeline, registry)


def _clip(id, track, at=0, duration=2):
    return {'id': id, 'track': track, 'clipType': 'media', 'asset': id,
            'at': at, 'from': 0, 'to': duration}


def test_two_opaque_tracks():
    inputs = _inputs([_clip('a', 'top'), _clip('b', 'bottom')])
    assert structural_reasons(inputs.timeline_data) == []
    graph, copy = build_filter_graph(inputs)
    assert copy is None
    assert sum('overlay=' in part for part in graph) == 2


def test_alpha_is_preserved_until_overlay():
    inputs = _inputs([_clip('alpha.mov', 'top'), _clip('base.mp4', 'bottom')])
    graph, _ = build_filter_graph(inputs)
    assert 'format=rgba' in next(part for part in graph if '[clip1]' in part)


def test_gaps_have_bounded_overlay_windows():
    inputs = _inputs([_clip('top', 'top', 1, 1), _clip('base', 'bottom')])
    assert structural_reasons(inputs.timeline_data) == []
    graph, _ = build_filter_graph(inputs)
    # 10 fps: frames 10..20, the window opens and closes half a frame early.
    assert any("gte(t,0.950000)*lt(t,1.950000)" in part for part in graph)


def test_first_authored_track_is_drawn_last():
    inputs = _inputs([_clip('top', 'top'), _clip('base', 'bottom')])
    graph, _ = build_filter_graph(inputs)
    clips = [part for part in graph if 'trim=start=' in part]
    assert clips[0].startswith('[1:v]')
    assert clips[1].startswith('[0:v]')


def test_render_composites_alpha_and_respects_window(tmp_path):
    import shutil
    import subprocess
    import pytest

    if not shutil.which('ffmpeg'):
        pytest.skip('ffmpeg unavailable')
    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import build_render_command_from_inputs

    def ffmpeg(*args):
        subprocess.run(['ffmpeg', '-v', 'error', '-y', *args], check=True, capture_output=True)

    base = tmp_path / 'base.mp4'
    alpha = tmp_path / 'alpha.mov'
    ffmpeg('-f', 'lavfi', '-i', 'color=red:s=160x90:r=10:d=2', '-c:v', 'libx264', str(base))
    ffmpeg('-f', 'lavfi', '-i', 'color=blue@0.5:s=160x90:r=10:d=1,format=rgba',
           '-c:v', 'prores_ks', '-profile:v', '4', '-pix_fmt', 'yuva444p10le', str(alpha))
    inputs = _inputs([_clip('alpha', 'top', 1, 1), _clip('base', 'bottom')])
    inputs.registry['assets']['alpha']['file'] = str(alpha)
    inputs.registry['assets']['base']['file'] = str(base)
    from dataclasses import replace
    inputs = replace(inputs, output_path=tmp_path / 'out.mp4')
    subprocess.run(build_render_command_from_inputs(inputs), check=True, capture_output=True)

    def pixel(second):
        frame = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(second), '-i', str(inputs.output_path),
                                '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                               check=True, capture_output=True).stdout
        offset = (45 * 160 + 80) * 3
        return tuple(frame[offset:offset + 3])

    before = pixel(0.5)
    during = pixel(1.5)
    assert before[0] > 200 and before[2] < 40
    assert 80 < during[0] < 180 and 80 < during[2] < 180


def test_adjacent_clips_leave_no_black_frame_at_their_boundary(tmp_path):
    """24 fps boundaries (7/24 s) are not representable in six decimals; neither clip may lose a frame."""
    import shutil
    import subprocess
    from dataclasses import replace

    import pytest

    if not shutil.which('ffmpeg'):
        pytest.skip('ffmpeg unavailable')
    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import build_render_command_from_inputs

    for name, colour in (('a.mp4', 'red'), ('b.mp4', 'lime'), ('c.mp4', 'blue'), ('base.mp4', 'white')):
        subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'color={colour}:s=160x90:r=24:d=2',
                        '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(tmp_path / name)], check=True, capture_output=True)
    # a: frames 0..7, b: 7..14, c: 14..20 on one track (non-terminating second values), white beneath
    frame = 1 / 24
    clips = [_clip('a', 'top', 0, 7 * frame), _clip('b', 'top', 7 * frame, 7 * frame), _clip('c', 'top', 14 * frame, 6 * frame),
             _clip('base', 'bottom', 0, 20 * frame)]  # a second track puts the layered graph in use
    inputs = _inputs(clips)
    inputs.timeline_data['theme_overrides']['visual']['canvas']['fps'] = 24
    for key in ('a', 'b', 'c', 'base'):
        inputs.registry['assets'][key]['file'] = str(tmp_path / f'{key}.mp4')
    inputs = replace(inputs, output_path=tmp_path / 'out.mp4')
    graph, _ = build_filter_graph(inputs)
    assert 'overlay=' in ''.join(graph)  # the layered graph, not the single-spine fast path
    subprocess.run(build_render_command_from_inputs(inputs), check=True, capture_output=True)
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(inputs.output_path), '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                         check=True, capture_output=True).stdout
    size = 160 * 90 * 3
    frames = [raw[i * size:(i + 1) * size] for i in range(len(raw) // size)]
    assert len(frames) == 20

    def dominant(data):
        r, g, b = (sum(data[c::3]) // (160 * 90) for c in range(3))
        return 'red' if r > 150 and g < 90 else 'green' if g > 150 and r < 90 else 'blue' if b > 150 and r < 90 else 'other'

    assert [dominant(f) for f in frames] == ['red'] * 7 + ['green'] * 7 + ['blue'] * 6


# --- EA-3a: transparency compositor and colour regression (RS1.7) ---
#
# Deterministic known-alpha pattern, identical in every fixture: three
# interior regions whose RGB under transparent and partial alpha is poison
# that must never show through unchanged.
#   x < 54:    RGBA (255, 0, 255, 0)    transparent, magenta underneath
#   x < 107:   RGBA (0, 255, 0, 255)    opaque green
#   otherwise: RGBA (255, 255, 255, 128) partial white
_ALPHA_W, _ALPHA_H, _ALPHA_FPS, _ALPHA_FRAMES = 160, 90, 10, 5
_ALPHA_POINTS = {'transparent': (20, 45), 'opaque': (80, 45), 'partial': (130, 45)}
_COLOUR_END = (
    'scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,'
    'setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv[vout]'
)


def _alpha_raw() -> bytes:
    row = bytearray()
    for x in range(_ALPHA_W):
        if x < 54:
            row += bytes((255, 0, 255, 0))
        elif x < 107:
            row += bytes((0, 255, 0, 255))
        else:
            row += bytes((255, 255, 255, 128))
    return bytes(row) * _ALPHA_H * _ALPHA_FRAMES


def _encoders() -> str:
    return subprocess.run(
        ['ffmpeg', '-hide_banner', '-encoders'], check=True, capture_output=True, text=True
    ).stdout


def _make_alpha_fixture(tmp_path: Path, kind: str) -> Path | subprocess.CalledProcessError | None:
    name = {
        'prores': 'element_alpha_prores.mov',
        'vp9': 'element_alpha_vp9.webm',
        'hevc': 'element_alpha_hevc.mov',
    }[kind]
    path = tmp_path / name
    base = [
        'ffmpeg', '-v', 'error', '-y',
        '-f', 'rawvideo', '-pix_fmt', 'rgba', '-s', f'{_ALPHA_W}x{_ALPHA_H}',
        '-r', str(_ALPHA_FPS), '-i', '-',
        '-frames:v', str(_ALPHA_FRAMES),
    ]
    if kind == 'prores':
        argv = [*base, '-c:v', 'prores_ks', '-profile:v', '4',
                '-pix_fmt', 'yuva444p10le', '-an', str(path)]
    elif kind == 'vp9':
        argv = [*base, '-c:v', 'libvpx-vp9', '-pix_fmt', 'yuva420p',
                '-crf', '0', '-b:v', '0', '-deadline', 'good', '-cpu-used', '4',
                '-an', str(path)]
    else:
        encoders = _encoders()
        if 'hevc_videotoolbox' in encoders:
            argv = [*base, '-c:v', 'hevc_videotoolbox', '-pix_fmt', 'bgra',
                    '-alpha_quality', '1.0', '-b:v', '4000k', '-an', str(path)]
        elif 'libx265' in encoders:
            argv = [*base, '-c:v', 'libx265', '-pix_fmt', 'yuva420p',
                    '-preset', 'ultrafast', '-crf', '0', '-tag:v', 'hvc1',
                    '-an', str(path)]
        else:
            return None
    try:
        subprocess.run(argv, input=_alpha_raw(), check=True, capture_output=True)
    except subprocess.CalledProcessError as exc:
        if kind != 'hevc':
            raise
        # Preserve the failed encode for the test's venue-refusal assertions.
        return exc
    return path


def _decode_raw(path: Path, pix_fmt: str, *, decoder: str | None = None) -> bytes:
    argv = ['ffmpeg', '-v', 'error']
    if decoder:
        argv += ['-c:v', decoder]
    argv += ['-i', str(path), '-f', 'rawvideo', '-pix_fmt', pix_fmt, '-']
    return subprocess.run(argv, check=True, capture_output=True).stdout


def _pixels(raw: bytes, channels: int, points: dict[str, tuple[int, int]]) -> dict[str, tuple[int, ...]]:
    frame = raw[:_ALPHA_W * _ALPHA_H * channels]
    return {
        label: tuple(frame[(y * _ALPHA_W + x) * channels:(y * _ALPHA_W + x) * channels + channels])
        for label, (x, y) in points.items()
    }


def _fixture_alphas(path: Path, kind: str) -> dict[str, tuple[int, ...]]:
    # Verify actual decoded alpha, never the container or codec label: VP9
    # alpha is only visible through libvpx (the native decoder drops it).
    decoder = 'libvpx-vp9' if kind == 'vp9' else None
    return _pixels(_decode_raw(path, 'rgba', decoder=decoder), 4, _ALPHA_POINTS)


def _assert_alpha_pattern(alphas: dict[str, tuple[int, ...]]) -> None:
    assert alphas['transparent'][3] <= 8, alphas
    assert alphas['opaque'][3] >= 247, alphas
    assert 120 <= alphas['partial'][3] <= 136, alphas


def _assert_close(actual: tuple[int, ...], expected: tuple[int, ...]) -> None:
    assert len(actual) == len(expected) and all(
        abs(a - e) <= 8 for a, e in zip(actual, expected)
    ), (actual, expected)


def _render_layered(tmp_path: Path, alpha_path: Path, *, lower: Path | None) -> Path:
    from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import INTERMEDIATE_PREFIX

    if lower is None:
        # EA-1 base-over-black: an element-window asset is forced onto the
        # layered path, whose base is opaque black.
        asset = f'{INTERMEDIATE_PREFIX}0'
        clips = [_clip(asset, 'top', 0, _ALPHA_FRAMES / _ALPHA_FPS)]
        files = {asset: alpha_path}
    else:
        clips = [_clip('alpha', 'top', 0, _ALPHA_FRAMES / _ALPHA_FPS),
                 _clip('base', 'bottom', 0, _ALPHA_FRAMES / _ALPHA_FPS)]
        files = {'alpha': alpha_path, 'base': lower}
    inputs = _inputs(clips)
    for key, file in files.items():
        inputs.registry['assets'][key]['file'] = str(file)
    inputs = replace(inputs, output_path=tmp_path / 'out.mp4')
    subprocess.run(build_render_command_from_inputs(inputs), check=True, capture_output=True)
    return inputs.output_path


def _composite_pixels(output: Path) -> dict[str, tuple[int, ...]]:
    raw = _decode_raw(output, 'rgb24')
    frame_size = _ALPHA_W * _ALPHA_H * 3
    assert len(raw) >= frame_size and len(raw) % frame_size == 0, len(raw)
    assert len(raw) // frame_size == _ALPHA_FRAMES, len(raw) // frame_size
    middle = raw[2 * frame_size:3 * frame_size]
    return _pixels(middle, 3, _ALPHA_POINTS)


def test_layered_graph_ends_in_bt709_limited_yuv420p_without_text() -> None:
    inputs = _inputs([_clip('a', 'top'), _clip('b', 'bottom')])
    graph, copy = build_filter_graph(inputs)
    assert copy is None
    # EA-1 base-over-black leads the layered graph.
    assert graph[0].startswith('color=c=0x000000:')
    assert 'format=rgba' in graph[0]
    assert graph[-1].endswith(_COLOUR_END)
    argv = build_render_command_from_inputs(inputs)
    assert argv[argv.index('-pix_fmt') + 1] == 'yuv420p'
    tags = argv[argv.index('-colorspace'):]
    assert tags[:8] == ['-colorspace', 'bt709', '-color_primaries', 'bt709',
                        '-color_trc', 'bt709', '-color_range', 'tv']


def test_layered_graph_ends_in_bt709_limited_yuv420p_with_text() -> None:
    inputs = _inputs([_clip('a', 'top'), _clip('b', 'bottom')])
    inputs = replace(
        inputs,
        text_overlays=(TextOverlaySpec(path='overlay.png', at=0.0, end=2.0,
                                       fade_in=0.0, fade_out=0.0),),
    )
    graph, copy = build_filter_graph(inputs)
    assert copy is None
    assert any('[ov0]overlay=' in part for part in graph)
    assert graph[-1].endswith(_COLOUR_END)


@pytest.mark.ffmpeg
def test_empty_timeline_renders_one_frame_of_resolved_theme_background(tmp_path: Path) -> None:
    # Accepted CR-4 (0f9dcbb9590e5d844eb006abccfe90782e89ce2f) replaces empty-film refusal.
    for name, background, expected in (
        ('default', None, (5, 8, 20)),
        ('override', '#1a1a2e', (26, 26, 46)),
    ):
        inputs = _inputs([])
        visual = inputs.timeline_data['theme_overrides']['visual']
        visual.pop('background')
        if background is not None:
            visual['color'] = {'bg': background}
        inputs = replace(inputs, output_path=tmp_path / f'{name}.mp4')
        graph, copy = build_filter_graph(inputs)
        assert graph
        assert copy is None
        subprocess.run(build_render_command_from_inputs(inputs), check=True, capture_output=True)
        raw = _decode_raw(inputs.output_path, 'rgb24')
        canvas = visual['canvas']
        assert len(raw) == canvas['width'] * canvas['height'] * 3, (name, len(raw))
        # Check every pixel, allowing the same RGB conversion tolerance as CR-4.
        for channel, component in enumerate(expected):
            observed = raw[channel::3]
            assert all(abs(value - component) <= 3 for value in observed), (
                name, channel, min(observed), max(observed), component,
            )


@pytest.mark.ffmpeg
@pytest.mark.parametrize('kind', ['prores', 'vp9'])
def test_true_alpha_fixtures_composite_over_black_and_colored_lower(tmp_path: Path, kind: str) -> None:
    fixture = _make_alpha_fixture(tmp_path, kind)
    assert fixture is not None
    _assert_alpha_pattern(_fixture_alphas(fixture, kind))

    over_black = _composite_pixels(_render_layered(tmp_path, fixture, lower=None))
    _assert_close(over_black['transparent'], (0, 0, 0))
    _assert_close(over_black['opaque'], (0, 255, 0))
    _assert_close(over_black['partial'], (128, 128, 128))

    lower = tmp_path / 'lower.mp4'
    subprocess.run(
        ['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
         f'color=c=blue:s={_ALPHA_W}x{_ALPHA_H}:r={_ALPHA_FPS}:d={_ALPHA_FRAMES / _ALPHA_FPS}',
         '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(lower)],
        check=True, capture_output=True,
    )
    over_blue = _composite_pixels(_render_layered(tmp_path, fixture, lower=lower))
    _assert_close(over_blue['transparent'], (0, 0, 255))
    _assert_close(over_blue['opaque'], (0, 255, 0))
    _assert_close(over_blue['partial'], (128, 128, 255))

    probe = json.loads(subprocess.run(
        ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
         'stream=pix_fmt,color_space,color_range,color_transfer,color_primaries',
         '-of', 'json', str(tmp_path / 'out.mp4')],
        check=True, capture_output=True, text=True,
    ).stdout)['streams'][0]
    assert probe['pix_fmt'] == 'yuv420p'
    assert probe['color_space'] == 'bt709'
    assert probe['color_range'] == 'tv'


@pytest.mark.ffmpeg
def test_hevc_alpha_mov_through_layered_compositor(tmp_path: Path) -> None:
    fixture = _make_alpha_fixture(tmp_path, 'hevc')
    if fixture is None:
        # Exact limitation, asserted rather than skipped: this venue's
        # ffmpeg has no HEVC encoder at all.
        assert 'hevc_videotoolbox' not in _encoders()
        assert 'libx265' not in _encoders()
        print('HEVC-alpha venue refusal: no hevc_videotoolbox or libx265 encoder; '
              'HEVC-alpha compositor assertions not executed.')
        return
    if isinstance(fixture, subprocess.CalledProcessError):
        # An encode refusal produces no film to probe. Accept only the observed
        # alpha-capability refusal; other encoder failures must still fail.
        assert fixture.returncode != 0
        assert fixture.cmd[fixture.cmd.index('-c:v') + 1] == 'libx265', fixture.cmd
        stderr = fixture.stderr.decode('utf-8', errors='replace')
        assert 'Loaded libx265 does not support alpha layer encoding' in stderr, stderr
        print(f'HEVC-alpha venue refusal: ffmpeg libx265 exited {fixture.returncode}; '
              'HEVC-alpha compositor assertions not executed.\n' + stderr.rstrip())
        return
    alphas = _fixture_alphas(fixture, 'hevc')
    try:
        _assert_alpha_pattern(alphas)
    except AssertionError:
        # Exact limitation, asserted rather than skipped or substituted: the
        # best available CPU encoder cannot write a genuine HEVC-alpha MOV
        # that ffmpeg decodes with alpha (libx265 lists no yuva* pixel
        # format; hevc_videotoolbox dropped the alpha plane from bgra input
        # with alpha_quality=1.0, leaving an opaque yuv420p stream). Pin
        # those observed facts; where a venue can encode real HEVC alpha,
        # the composite assertions below run instead.
        probe = json.loads(subprocess.run(
            ['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
             'stream=codec_name,pix_fmt', '-of', 'json', str(fixture)],
            check=True, capture_output=True, text=True,
        ).stdout)['streams'][0]
        assert probe['codec_name'] == 'hevc'
        assert not probe['pix_fmt'].startswith('yuva'), probe
        assert alphas['transparent'][3] > 247, alphas
        assert alphas['opaque'][3] > 247, alphas
        assert alphas['partial'][3] > 247, alphas
        print(f'HEVC-alpha venue refusal: decoded {probe["codec_name"]}/{probe["pix_fmt"]} '
              f'without alpha ({alphas}); HEVC-alpha compositor assertions not executed.')
        return
    over_black = _composite_pixels(_render_layered(tmp_path, fixture, lower=None))
    _assert_close(over_black['transparent'], (0, 0, 0))
    _assert_close(over_black['opaque'], (0, 255, 0))
    _assert_close(over_black['partial'], (128, 128, 128))
