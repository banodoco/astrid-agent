"""Source windows (from/to/speed) on world clips: add, import-scene, trim and slip."""
from __future__ import annotations

import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from astrid.sdk.timeline._command_state import CommandError, State
from astrid.sdk.timeline.commands import execute
from astrid.sdk.timeline.prepared_scene import import_prepared_scene
from tests.editing_conformance.test_recipe_m2_clip_trim import REF, bundle, clip
from tests.sdk.test_prepared_scene_import import encode, prepared

WORLD = 'haus.astrid.liveScene'
DURATION = 10


def scene(duration=DURATION):
    body = json.dumps({'manifest': {'formatVersion': 1, 'entry': 'index.html', 'duration': duration,
                                    'authoredFps': 30}, 'entry': {}, 'assets': []})
    return {'revision': 'sha256:' + '0' * 64, 'source': {'objectId': 'o', 'revision': 'sha256:' + '0' * 64},
            'packageBody': body, 'html': '<html></html>'}


def world_row(**changes):
    return {'id': 'world', 'track': 'picture', 'at': 1, 'clipType': WORLD, 'hold': 4,
            'app': {'liveScene': scene()}, **changes}


def add(original, row):
    return execute(original, [{'schema_version': 1, 'op': 'clip.add', 'version': '1',
                               'select': 'parent', 'args': {'row': row}, 'intent': {}}])


def added(row):
    plan = add(bundle(), row)
    return next(item for item in plan.bundle['parent']['clips'] if item['id'] == 'world')


def test_world_clip_add_accepts_a_source_window():
    row = added(world_row(**{'from': 2, 'to': 6, 'speed': 2}))
    assert (row['from'], row['to'], row['speed'], row['hold']) == (2, 6, 2, 4)


@pytest.mark.parametrize('key,value', [('from', 1), ('to', 3), ('speed', 2)])
@pytest.mark.parametrize('clip_type', ['am-type', 'am-sprite'])
def test_other_clip_types_still_refuse_a_source_window(clip_type, key, value):
    row = world_row(clipType=clip_type, **{key: value})
    row.pop('app')
    with pytest.raises(CommandError, match='clip.add v1'):
        add(bundle(), row)


@pytest.mark.parametrize('window', [
    {'from': -1, 'to': 3}, {'from': 3, 'to': 3}, {'from': 4, 'to': 3}, {'from': 2, 'to': 11},
    {'from': 10}, {'from': 12}, {'to': 11}, {'from': 'x'}, {'from': True}, {'speed': 0}, {'speed': -1},
    {'speed': True}, {'speed': 'fast'}])
def test_world_clip_add_refuses_out_of_range_windows(window):
    with pytest.raises(CommandError):
        add(bundle(), world_row(**window))


def test_world_clip_add_accepts_the_whole_scene():
    assert added(world_row(**{'from': 0, 'to': DURATION, 'hold': DURATION}))['to'] == DURATION


# -- import-scene --from / --to ------------------------------------------------------------------

def _import(monkeypatch, tmp_path, **kwargs):
    objects = {}
    class Media:
        def import_bytes(self, *, data, filename, media_type, project):
            digest = 'sha256:' + hashlib.sha256(data).hexdigest()
            objects[digest] = data
            return SimpleNamespace(ok=True, data={'object_id': digest, 'digest': digest,
                                   'size': len(data), 'media_type': media_type})
        def read_bytes(self, object_id):
            return objects[object_id]
    client = SimpleNamespace(media=Media())
    class Timeline:
        session = SimpleNamespace(client=client, project_id='project', timeline_id='film')
        bundle = {'parent': {'config': {'tracks': []}, 'clips': []}}
        def command(self, command, *, label):
            row = command['args']['row']
            if command['op'] == 'track.create':
                self.bundle['parent']['config']['tracks'].append(row)
            else:
                self.bundle['parent']['clips'].append(row)
        def commit(self, fn, *, label):
            fn(self)
            return {'label': label}
    timeline = Timeline()
    monkeypatch.setattr('astrid.sdk.timeline.commit_session.open', lambda *args, **kw: timeline)
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(prepared()))  # duration 2
    import_prepared_scene('project', 'film', path, client=client, **kwargs)
    return timeline.bundle['parent']['clips'][0]


def test_import_scene_from_writes_from_and_a_consistent_hold(monkeypatch, tmp_path):
    row = _import(monkeypatch, tmp_path, from_=0.5)
    assert (row['from'], row['hold']) == (0.5, 1.5)
    assert 'to' not in row


def test_import_scene_from_and_to_write_the_window(monkeypatch, tmp_path):
    row = _import(monkeypatch, tmp_path, from_=0.5, to=1.25)
    assert (row['from'], row['to'], row['hold']) == (0.5, 1.25, 0.75)


def test_import_scene_without_a_window_is_unchanged(monkeypatch, tmp_path):
    row = _import(monkeypatch, tmp_path)
    assert 'from' not in row and 'to' not in row and row['hold'] == 2


@pytest.mark.parametrize('window', [{'from_': -1}, {'from_': 2}, {'from_': 3}, {'to': 3}, {'to': 0},
                                    {'from_': 1, 'to': 1}, {'from_': 1.5, 'to': 1}])
def test_import_scene_refuses_out_of_range_windows(monkeypatch, tmp_path, window):
    with pytest.raises(ValueError, match='source window'):
        _import(monkeypatch, tmp_path, **window)
