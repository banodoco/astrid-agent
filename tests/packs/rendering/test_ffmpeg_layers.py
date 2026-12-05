from pathlib import Path

from astrid.packs.rendering.rendering.renderers.ffmpeg.command import RenderCommandInputs, build_filter_graph
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import structural_reasons


def _inputs(clips):
    timeline = {
        'theme_overrides': {'visual': {'canvas': {'width': 160, 'height': 90, 'fps': 10}}},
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
