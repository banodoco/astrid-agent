"""Version 1 local fixture; materialize media and seed a detached checkout."""
from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path

from astrid.sdk.timeline_checkout import Checkout
from tests.editing_conformance.fixture_loader import load_fixture

ROOT = Path(__file__).resolve().parents[2] / 'fixtures' / 'timeline_editing'


def build(directory: Path) -> Checkout:
    directory.mkdir(parents=True, exist_ok=True)
    # A single deterministic frame, a silent PCM stream, and a lossless video.
    commands = [
        ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=16x16', '-frames:v', '1', '-threads', '1', '-y', str(directory / 'image.png')],
        ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=16x16:r=30:d=1', '-c:v', 'ffv1', '-threads', '1', '-fflags', '+bitexact', '-flags:v', '+bitexact', '-map_metadata', '-1', '-y', str(directory / 'video.mkv')],
        ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'anullsrc=r=8000:cl=mono', '-t', '1', '-c:a', 'pcm_s16le', '-map_metadata', '-1', '-y', str(directory / 'audio.wav')],
    ]
    for command in commands:
        subprocess.run(command, check=True, capture_output=True)
    media = {}
    for name in ('image.png', 'video.mkv', 'audio.wav'):
        data = (directory / name).read_bytes()
        media[name] = {'sha256': hashlib.sha256(data).hexdigest(), 'bytes': len(data)}
    (directory / 'manifest.json').write_text(json.dumps({'recipe_version': 1, 'media': media, 'commands': commands}, indent=2) + '\n')
    # Consume both checked-in seeds so fixture changes are visible to this recipe.
    raw = load_fixture(ROOT / 'tiny.json')
    publishable = load_fixture(ROOT / 'tiny_publishable.json')
    raw['schema_version'] = 1
    raw['base_parent'] = publishable['base_parent']
    tracks = [{'id': 'picture', 'kind': 'visual'}, {'id': 'sound', 'kind': 'audio'}]
    clips = [
        {'id': 'image', 'clipType': 'image', 'track': 'picture', 'asset': 'image', 'at': 0, 'hold': 1},
        {'id': 'video', 'clipType': 'media', 'track': 'picture', 'asset': 'video', 'at': 1, 'from': 0, 'to': 1},
        {'id': 'audio', 'clipType': 'media', 'track': 'sound', 'asset': 'audio', 'at': 0, 'from': 0, 'to': 1},
    ]
    registry = {'assets': {key: {'file': filename, 'type': kind, 'media_id': 'sha256:' + media[filename]['sha256'], 'duration': 1}
                           for key, filename, kind in [('image', 'image.png', 'image'), ('video', 'video.mkv', 'video'), ('audio', 'audio.wav', 'audio')]}}
    raw['parent']['tracks'] = tracks
    raw['parent']['clips'] = clips
    raw['parent']['registry'] = registry
    raw['parent']['config'].update({'tracks': tracks, 'clips': clips, 'output': {'fps': 30, 'resolution': '16x16', 'file': 'out.mp4'},
                                    'bundle': {'schema_version': 1, 'itemsBySchemaRef': {}}})
    Checkout._pin_initial_base(raw)
    return Checkout(raw, path=directory / 'draft.json')
