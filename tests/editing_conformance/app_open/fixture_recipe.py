"""Version 1 local fixture; materialize media and seed a detached checkout."""
from __future__ import annotations

import copy
import hashlib
import json
import subprocess
from pathlib import Path

from astrid.sdk.timeline_checkout import Checkout
from astrid.sdk import timeline_intent
from astrid.sdk.timeline.commit import _digest, _manifest, bundle_from_document
from tests.editing_conformance.fixture_loader import load_fixture

ROOT = Path(__file__).resolve().parents[2] / 'fixtures' / 'timeline_editing'


def build(directory: Path, *, no_child_intent: bool = False, placement_ready: bool = False, no_video_file: bool = False,
          project_id: str = "p", video_effect: bool = False) -> Checkout:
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
    raw['project_id'] = project_id
    publishable = load_fixture(ROOT / 'tiny_publishable.json')
    raw['schema_version'] = 1
    raw['base_parent'] = publishable['base_parent']
    tracks = [{'id': 'picture', 'kind': 'visual'}, {'id': 'sound', 'kind': 'audio'}]
    clips = [
        {'id': 'image', 'clipType': 'image', 'track': 'picture', 'asset': 'image', 'at': 0, 'hold': 1},
        {'id': 'video', 'clipType': 'media', 'track': 'picture', 'asset': 'video', 'at': 1, 'from': 0, 'to': 1},
        {'id': 'audio', 'clipType': 'media', 'track': 'sound', 'asset': 'audio', 'at': 0, 'from': 0, 'to': 1},
    ]
    if video_effect:
        clips[1]['elementRef'] = {'id': 'reveal', 'kind': 'effect', 'revision': 'draft-reveal'}
    registry = {'assets': {key: {'file': filename, 'type': kind, 'media_id': 'sha256:' + media[filename]['sha256'], 'duration': 1}
                           for key, filename, kind in [('image', 'image.png', 'image'), ('video', 'video.mkv', 'video'), ('audio', 'audio.wav', 'audio')]}}
    if no_video_file:
        registry['assets']['video'].pop('file')
    raw['parent']['tracks'] = tracks
    raw['parent']['clips'] = clips
    raw['parent']['registry'] = registry
    raw['parent']['config'].update({'tracks': tracks, 'clips': clips, 'output': {'fps': 30, 'resolution': '16x16', 'file': 'out.mp4'},
                                    'bundle': {'schema_version': 1, 'itemsBySchemaRef': {}}})
    for shot in raw['shots'].values():
        shot['internal_timeline']['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
    if placement_ready:
        for placement in raw['placements']:
            placement.setdefault('placement', {})['track'] = 'picture'
        for shot in raw['shots'].values():
            internal = shot['internal_timeline']
            internal['tracks'].append({'id': 'picture', 'kind': 'visual'})
            internal['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
    # The delete recipe refuses any declared timeline relation anywhere in the
    # closure. Its deliberately relation-free variant is still three-media.
    if no_child_intent:
        from astrid.sdk.timeline._delete_commands import RELATIONS
        for shot in raw['shots'].values():
            for clip in shot['internal_timeline']['clips']:
                for container in (clip.get('app', {}), clip.get('app', {}).get('astrid', {})):
                    for key in RELATIONS:
                        container.pop(key, None)
    # Normalize tiny's legacy intent before recording its source baseline.
    timeline_intent.migrate(raw)
    # Build a real pinned source document, then use the Agent's own adapter.
    # The tiny fixtures provide the authored rows; local media replaces their
    # non-content-addressed example IDs so the candidate can be validated.
    parent = copy.deepcopy(raw['parent'])
    placements = copy.deepcopy(raw['placements'])
    shots, internals = [], []
    for shot_id, row in raw['shots'].items():
        internal = copy.deepcopy(row['internal_timeline'])
        for key, entry in internal.get('registry', {}).get('assets', {}).items():
            source = {'P': 'image', 'R': 'video', 'Q': 'audio'}.get(key, 'image')
            entry['media_id'] = registry['assets'][source]['media_id']
        internal_id = 'internal-' + shot_id
        shot_payload = copy.deepcopy(row.get('payload', {}))
        shot_payload['internal_timeline_revision_id'] = internal_id
        shots.append({'shot_id': shot_id, 'revision_id': 'shot-' + shot_id,
                      'internal_timeline_revision_id': internal_id,
                      'payload': shot_payload, 'content_digest': _digest(shot_payload)})
        internals.append({'timeline_id': 't', 'revision_id': internal_id,
                          'payload': internal, 'content_digest': _digest(internal)})
    for placement in placements:
        placement['shot_revision_id'] = 'shot-' + placement['shot_id']
    parent['occurrences'] = placements
    parent_revision = {'revision_id': 'rev-0', 'payload': parent, 'content_digest': _digest(parent)}
    pins = [{'media_id': entry['media_id'], 'content_digest': entry['media_id']}
            for entry in registry['assets'].values()]
    document = {'schema_version': 1, 'project_id': raw['project_id'], 'timeline_id': raw['timeline_id'],
                'parent_revision': parent_revision, 'shot_revisions': shots,
                'internal_timeline_revisions': internals,
                'dependency_manifest': _manifest(shots, internals, pins, [])}
    return Checkout(bundle_from_document(document), path=directory / 'draft.json')
