"""rendering.ffmpeg draws a positioned media clip (x, y, width, height) inside its box.

The box is in canvas px and the media is fitted with contain, centred, as Remotion's
VisualClip draws it. A partial box or a positioned text clip is still refused.
"""
from dataclasses import replace
from pathlib import Path
import shutil
import subprocess

import pytest

from astrid.packs.rendering.rendering.renderers.ffmpeg.command import (
    RenderCommandInputs, build_filter_graph, clip_box,
)
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import structural_reasons

BOX = {'x': 40, 'y': 20, 'width': 80, 'height': 45}


def _inputs(clips):
    timeline = {
        'theme_overrides': {'visual': {'canvas': {'width': 160, 'height': 90, 'fps': 10}}},
        'tracks': [{'id': 'top', 'kind': 'visual', 'app': {'clipPlacementVersion': 1}},
                   {'id': 'bottom', 'kind': 'visual'}],
        'clips': clips,
    }
    registry = {'assets': {c['asset']: {'file': c['asset']} for c in clips}}
    return RenderCommandInputs(Path('timeline'), Path('assets'), Path('out'), timeline, registry)


def _clip(id, track, at=0, duration=2, **extra):
    return {'id': id, 'track': track, 'clipType': 'media', 'asset': id,
            'at': at, 'from': 0, 'to': duration, **extra}


def test_positioned_clip_is_supported_and_overlaid_at_its_box():
    inputs = _inputs([_clip('film', 'top', fit='contain', **BOX), _clip('base', 'bottom')])
    assert structural_reasons(inputs.timeline_data) == []
    graph, copy = build_filter_graph(inputs)
    assert copy is None
    film = next(part for part in graph if part.startswith('[0:v]trim'))
    assert 'scale=80:45:force_original_aspect_ratio=decrease' in film
    assert 'pad=80:45:(ow-iw)/2:(oh-ih)/2:color=black@0' in film
    assert any('overlay=40:20:' in part for part in graph)
    # Unpositioned clips keep the full-canvas placement.
    assert any('overlay=0:0:' in part for part in graph)


def test_a_single_positioned_clip_leaves_the_single_spine_path():
    inputs = _inputs([_clip('film', 'top', fit='contain', **BOX)])
    graph, copy = build_filter_graph(inputs)
    assert copy is None
    assert any('overlay=40:20:' in part for part in graph)


def test_clip_box_reads_canvas_px():
    assert clip_box({'x': 280, 'y': 36, 'width': 720, 'height': 405}) == (280, 36, 720, 405)
    assert clip_box({'x': 1}) is None


@pytest.mark.parametrize('clip, reason', [
    (_clip('a', 'top', x=10), 'unsupported transforms'),
    (_clip('a', 'top', fit='contain', **{**BOX, 'width': 0}), 'width must be positive'),
    (_clip('a', 'top', fit='contain', **{**BOX, 'y': 'top'}), 'y must be a finite number'),
])
def test_invalid_boxes_are_refused(clip, reason):
    reasons = structural_reasons(_inputs([clip, _clip('base', 'bottom')]).timeline_data)
    assert any(reason in item for item in reasons), reasons


def test_render_draws_the_clip_inside_its_box(tmp_path):
    if not shutil.which('ffmpeg'):
        pytest.skip('ffmpeg unavailable')
    from astrid.packs.rendering.rendering.renderers.ffmpeg.command import build_render_command_from_inputs

    def ffmpeg(*args):
        subprocess.run(['ffmpeg', '-v', 'error', '-y', *args], check=True, capture_output=True)

    base, film = tmp_path / 'base.mp4', tmp_path / 'film.mp4'
    ffmpeg('-f', 'lavfi', '-i', 'color=red:s=160x90:r=10:d=2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(base))
    ffmpeg('-f', 'lavfi', '-i', 'color=blue:s=320x180:r=10:d=2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', str(film))
    inputs = _inputs([_clip('film', 'top', fit='contain', **BOX), _clip('base', 'bottom')])
    inputs.registry['assets']['film']['file'] = str(film)
    inputs.registry['assets']['base']['file'] = str(base)
    inputs = replace(inputs, output_path=tmp_path / 'out.mp4')
    subprocess.run(build_render_command_from_inputs(inputs), check=True, capture_output=True)

    frame = subprocess.run(['ffmpeg', '-v', 'error', '-ss', '1', '-i', str(inputs.output_path),
                            '-frames:v', '1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                           check=True, capture_output=True).stdout

    def rgb(x, y):
        offset = (y * 160 + x) * 3
        return tuple(frame[offset:offset + 3])

    inside, outside = rgb(80, 42), rgb(10, 10)
    assert inside[2] > 150 and inside[0] < 80, inside      # blue film in the box
    assert outside[0] > 150 and outside[2] < 80, outside   # red base outside it
