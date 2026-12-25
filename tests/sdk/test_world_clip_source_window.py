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
        def _stage_command(self, command, *, label, capture=False):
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


# -- trim and slip: bounded by the scene's manifest.duration ---------------------------------------

from astrid.sdk.timeline._common import TimelineEditError
from astrid.sdk.timeline._trim_commands import capture_clip_trim
from astrid.sdk.timeline_checkout import Clip


def world_bundle(**changes):
    original = bundle()
    for rows in (original['parent']['clips'], original['parent']['config']['clips']):
        rows[0].pop('asset', None)
        rows[0].update({'clipType': WORLD, 'app': {'liveScene': scene()}, 'from': 2, 'to': 6, 'hold': 4,
                        'speed': 1, 'at': 1, **changes})
    return original


def trimmed(original, **args):
    return clip(execute(original, [capture_clip_trim(original, REF, **args)]).bundle)


def model_clip(row):
    return Clip(SimpleNamespace(_is_audio=lambda *a: False), None, row)


@pytest.mark.parametrize('speed', [1, 2, .5])
def test_trim_of_a_world_clip_writes_the_window_and_keeps_the_start(speed):
    original = world_bundle(speed=speed)
    row = trimmed(original, in_s=1, out_s=5)
    assert (row['from'], row['to'], row['hold'], row['at'], row['speed']) == (1, 5, 4, 1, speed)
    assert row['clipType'] == WORLD and row['app'] == clip(original)['app']
    main = copy.deepcopy(clip(original))
    model_clip(main).trim(1, 5)
    assert row == main


def test_trim_of_a_world_clip_defaults_to_the_current_window_or_the_scene_end():
    assert [trimmed(world_bundle(), in_s=3)[key] for key in ('from', 'to', 'hold')] == [3, 6, 3]
    row = trimmed(world_bundle(to=None), in_s=3)
    assert (row['from'], row['to'], row['hold']) == (3, DURATION, DURATION - 3)


@pytest.mark.parametrize('args', [{'in_s': -1}, {'out_s': DURATION + 1}, {'in_s': 5, 'out_s': 5},
                                  {'in_s': 7, 'out_s': 3}])
def test_trim_of_a_world_clip_is_bounded_by_the_manifest_duration(args):
    original = world_bundle()
    with pytest.raises(CommandError):
        execute(original, [capture_clip_trim(original, REF, **args)])
    with pytest.raises(TimelineEditError, match=r'0.10'):
        model_clip(copy.deepcopy(clip(original))).trim(args.get('in_s'), args.get('out_s'))


def test_trim_of_a_world_clip_without_a_manifest_duration_is_refused():
    original = world_bundle(app={'liveScene': {}})
    with pytest.raises(CommandError, match='manifest duration'):
        execute(original, [capture_clip_trim(original, REF, in_s=1, out_s=2)])


def test_slip_of_a_world_clip_moves_the_window_and_keeps_start_and_span():
    row = copy.deepcopy(clip(world_bundle()))
    slipped = model_clip(row).slip(3)
    assert (row['from'], row['to'], row['hold'], row['at']) == (5, 9, 4, 1)
    assert slipped.duration == pytest.approx(4)


@pytest.mark.parametrize('seconds', [-2.5, 4.5, 100])
def test_slip_of_a_world_clip_is_bounded_by_the_manifest_duration(seconds):
    row = copy.deepcopy(clip(world_bundle()))
    with pytest.raises(TimelineEditError, match=r'0.10'):
        model_clip(row).slip(seconds)
    assert (row['from'], row['to']) == (2, 6)


def test_slip_of_a_world_clip_without_to_uses_the_source_hold():
    row = copy.deepcopy(clip(world_bundle(speed=2, to=None)))
    model_clip(row).slip(1)
    assert (row['from'], row['to']) == (3, 7)


def test_split_of_a_world_clip_writes_source_halves():
    from astrid.sdk.timeline._split_commands import capture_clip_split

    original = world_bundle()
    plan = execute(original, [capture_clip_split(original, REF, on=3, right_id='right')])
    left, right = plan.bundle['parent']['clips'][:2]
    assert (left['id'], left['at'], left['from'], left['to'], left['hold']) == ('clip-a', 1, 2, 4, 2)
    assert (right['id'], right['at'], right['from'], right['to'], right['hold']) == ('right', 3, 4, 6, 2)
    assert left['clipType'] == right['clipType'] == WORLD
    assert left['app'] == right['app'] == clip(original)['app']


def test_split_of_a_world_clip_at_speed_writes_source_halves():
    from astrid.sdk.timeline._split_commands import capture_clip_split

    original = world_bundle(speed=2)
    plan = execute(original, [capture_clip_split(original, REF, on=2, right_id='right')])
    left, right = plan.bundle['parent']['clips'][:2]
    assert (left['from'], left['to'], left['hold'], left['speed']) == (2, 4, 2, 2)
    assert (right['at'], right['from'], right['to'], right['hold']) == (2, 4, 6, 2)


def windowless_world_bundle(**changes):
    original = world_bundle()
    for rows in (original['parent']['clips'], original['parent']['config']['clips']):
        rows[0].pop('from', None)
        rows[0].pop('to', None)
        rows[0].update(changes)
    return original


@pytest.mark.parametrize('changes,on,expected', [
    ({}, 3, (0, 2, 4, 2, 2)),
    ({'from': 2}, 3, (2, 4, 6, 2, 2)),
    ({'from': None, 'to': None}, 3, (0, 2, 4, 2, 2)),
    ({'speed': 2}, 2, (0, 2, 4, 2, 2)),
    ({'from': 2, 'speed': 2}, 2, (2, 4, 6, 2, 2)),
    ({'speed': .5}, 3, (0, 1, 4, 1, 3)),
    ({}, 2.37, (0, 1.37, 4, 1.37, 2.63)),
    ({'speed': 2}, 1.63, (0, 1.26, 4, 1.26, 2.74)),
    ({'from': 2, 'speed': .5}, 2.37, (2, 2.685, 6, .685, 3.315)),
    ({'to': 4}, 3, (0, 2, 4, 2, 2)),
])
def test_split_of_a_windowless_world_clip_derives_a_window_that_adds_up(changes, on, expected):
    from astrid.core.timeline.duration import clip_end_frame, clip_start_frame
    from astrid.sdk.timeline._split_commands import capture_clip_split

    lo, mid, hi, left_hold, right_hold = expected
    original = windowless_world_bundle(**changes)
    plan = execute(original, [capture_clip_split(original, REF, on=on, right_id='right')])
    left, right = plan.bundle['parent']['clips'][:2]
    assert (left['id'], left['at']) == ('clip-a', 1)
    assert (right['id'], right['at']) == ('right', on)
    assert left['from'] == pytest.approx(lo)
    assert left['to'] == pytest.approx(mid) == right['from']
    assert right['to'] == pytest.approx(hi)
    assert left['hold'] == pytest.approx(left_hold)
    assert right['hold'] == pytest.approx(right_hold)
    assert left['hold'] + right['hold'] == pytest.approx(clip(original)['hold'])
    assert (right['to'] - right['from']) == pytest.approx(right['hold'])
    assert left['clipType'] == right['clipType'] == WORLD
    assert left['app'] == right['app'] == clip(original)['app']
    fps = 30000 / 1001
    assert clip_end_frame(left, fps) == clip_start_frame(right, fps)
    assert clip_end_frame(right, fps) == clip_end_frame(clip(original), fps)


@pytest.mark.parametrize('changes,match', [
    ({'from': 8}, 'exceeds the scene duration'),
    ({'hold': 11}, 'exceeds the scene duration'),
    ({'app': {'liveScene': {}}}, 'manifest duration'),
    ({'app': {'liveScene': {'packageBody': 'not json'}}}, 'manifest duration'),
])
def test_split_of_a_windowless_world_clip_refuses_an_unbounded_derived_window(changes, match):
    from astrid.sdk.timeline._split_commands import capture_clip_split

    original = windowless_world_bundle(**changes)
    before = copy.deepcopy(original)
    with pytest.raises(CommandError, match=match):
        execute(original, [capture_clip_split(original, REF, on=3, right_id='right')])
    assert original == before


def test_split_of_a_windowless_world_clip_without_a_hold_is_refused():
    from astrid.sdk.timeline._split_commands import capture_clip_split

    original = windowless_world_bundle()
    for rows in (original['parent']['clips'], original['parent']['config']['clips']):
        rows[0].pop('hold', None)
    before = copy.deepcopy(original)
    with pytest.raises(CommandError, match='hold'):
        execute(original, [capture_clip_split(original, REF, on=3, right_id='right')])
    assert original == before


def test_split_leaves_an_unsplit_windowless_world_clip_byte_identical():
    from astrid.sdk.timeline._split_commands import capture_clip_split

    original = windowless_world_bundle()
    for rows in (original['parent']['clips'], original['parent']['config']['clips']):
        rows[1].pop('asset', None)
        rows[1].pop('from', None)
        rows[1].pop('to', None)
        rows[1].update({'clipType': WORLD, 'app': {'liveScene': scene()}, 'hold': 3, 'at': 6})
    before_row = copy.deepcopy(
        next(row for row in original['parent']['clips'] if row['id'] == 'clip-b'))
    plan = execute(original, [capture_clip_split(original, REF, on=3, right_id='right')])
    after_row = next(row for row in plan.bundle['parent']['clips'] if row['id'] == 'clip-b')
    assert 'from' not in after_row and 'to' not in after_row
    assert after_row == before_row
    assert json.dumps(after_row) == json.dumps(before_row)


def test_split_of_an_explicit_world_clip_keeps_its_window_spelling():
    from astrid.sdk.timeline._split_commands import capture_clip_split

    original = world_bundle()
    plan = execute(original, [capture_clip_split(original, REF, on=3, right_id='right')])
    left, right = plan.bundle['parent']['clips'][:2]
    assert (left['from'], left['to'], right['from'], right['to']) == (2, 4, 4, 6)
    assert type(right['to']) is int and json.dumps(right['to']) == '6'


@pytest.mark.parametrize('changes', [{'to': 11, 'hold': 9}, {'app': {'liveScene': {}}}])
def test_split_of_a_world_clip_refuses_unbounded_or_windowless_shapes(changes):
    from astrid.sdk.timeline._split_commands import capture_clip_split

    original = world_bundle(**changes)
    before = copy.deepcopy(original)
    with pytest.raises(CommandError):
        execute(original, [capture_clip_split(original, REF, on=3, right_id='right')])
    assert original == before


def test_media_trim_is_unchanged(monkeypatch):
    original = bundle()
    monkeypatch.setattr(Clip, '_source_duration', lambda self: 10)
    row = trimmed(original, in_s=1, out_s=5)
    assert (row['from'], row['to'], row['hold'], row['asset'], row['speed']) == (1, 5, 4, 'picture', 2)
    with pytest.raises(CommandError, match='must fit inside the file'):
        execute(original, [capture_clip_trim(original, REF, out_s=11)])
    with pytest.raises(TimelineEditError, match='trim applies to media clips'):
        model_clip({'clipType': 'am-type', 'asset': None}).trim(0, 1)
    with pytest.raises(CommandError, match='applies to media clips'):
        text = world_bundle()
        for rows in (text['parent']['clips'], text['parent']['config']['clips']):
            rows[0]['clipType'] = 'am-type'
        execute(text, [capture_clip_trim(text, REF, in_s=1, out_s=2)])
