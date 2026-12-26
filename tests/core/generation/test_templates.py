from __future__ import annotations

import json

import pytest

from astrid.core.generation import cli, templates


def recipe():
    return {'template': {'name': 'test', 'purpose': 'test', 'holes': [
        {'name': 'line', 'type': 'string', 'help': 'dialogue', 'source': {'set': 'line'}},
        {'name': 'duration', 'type': 'number', 'help': 'seconds', 'source': {'set': 'duration'}},
        {'name': 'references', 'type': 'array', 'help': 'references', 'source': {'shot': 'inputs.references'}},
        {'name': 'occ', 'type': 'string', 'help': 'occurrence', 'source': {'occurrence': 'occurrence_id'}},
    ]}, 'request': {'prompt': {'$hole': 'line'}, 'duration': {'$hole': 'duration'},
                    'refs': {'$hole': 'references'}, 'occ': {'$hole': 'occ'}}}


def test_fill_types_and_sources():
    result = templates.fill(recipe(), ['line="She says, \\"yes.\\""', 'duration=3.5'],
                            {'shot': {'inputs': {'references': ['ref']}}, 'occurrence': {'occurrence_id': 'o2'}})
    assert result == {'prompt': 'She says, "yes."', 'duration': 3.5, 'refs': ['ref'], 'occ': 'o2'}


@pytest.mark.parametrize('assignments, message', [
    ([], 'missing fill.*line.*set'),
    (['other=1'], 'unknown hole.*other.*set'),
    (['line="a"', 'line="b"'], 'duplicate fill.*line.*set'),
    (['line=3'], 'hole.*line.*set.*string'),
    (['references=[]'], 'references.*shot.*cannot be filled'),
])
def test_fill_refusals(assignments, message):
    with pytest.raises(ValueError, match=message):
        templates.fill(recipe(), assignments)


def test_leftover_marker_and_ambiguous_name(monkeypatch):
    document = recipe()
    document['request']['extra'] = {'$hole': 'missing'}
    with pytest.raises(ValueError, match='leftover marker.*missing.*source'):
        templates.fill(document, ['line="a"', 'duration=1'],
                       {'shot': {'inputs': {'references': []}}, 'occurrence': {'occurrence_id': 'o'}})
    monkeypatch.setattr(templates, 'installed', lambda: [('a:test', None, document), ('b:test', None, document)])
    with pytest.raises(ValueError, match='a:test, b:test'):
        templates.find('test')


def test_write_is_a_request(tmp_path, capsys):
    path = tmp_path / 'request.json'
    assert cli.main(['video', '--entry', 'h3', '--template', 'source-free',
                     '--set', 'prompt="hello"', '--set', 'duration=3', '--write', str(path)]) == 0
    assert json.loads(path.read_text()) == {'version': 2, 'prompt': 'hello', 'duration': 3, 'media': []}
    assert str(path) in capsys.readouterr().out


def test_occurrence_media_respects_trim_and_refuses_choice():
    shot = {'internal_timeline': {'tracks': [{'id': 'plate', 'kind': 'visual'}],
            'clips': [{'id': 'clip', 'clipType': 'media', 'track': 'plate', 'asset': 'a',
                       'at': 0, 'from': 2, 'to': 10}],
            'registry': {'assets': {'a': {'media_id': 'media-1'}}}}}
    occurrence = {'occurrence_id': 'o2', 'source_offset': {'start': 1000}, 'duration_ms': 3000}
    assert templates.occurrence_media(shot, occurrence) == {
        'media': 'media-1', 'range': [3, 6], 'clip_id': 'clip'}
    shot['internal_timeline']['clips'].append({**shot['internal_timeline']['clips'][0], 'id': 'other'})
    with pytest.raises(ValueError, match='choices: clip, other'):
        templates.occurrence_media(shot, occurrence)


def test_reused_shot_selects_exact_occurrence_and_fills_request(tmp_path, monkeypatch):
    import contextlib

    from astrid.sdk import shot_plan

    shot = {'payload': {'metadata': {'plan': {'line': 'She says, "Hello."',
             'inputs': {'voice': {'media': 'voice-id', 'range': [0, 3]}}}}},
            'internal_timeline': {'tracks': [{'id': 'plate', 'kind': 'visual'}],
              'clips': [{'id': 'clip', 'clipType': 'media', 'track': 'plate', 'asset': 'a',
                         'at': 0, 'from': 0, 'to': 10}],
              'registry': {'assets': {'a': {'media_id': 'source-id'}}}}}
    rows = [{'shot_id': 's', 'occurrence_id': 'o1', 'duration_ms': 3000, 'source_offset': 0},
            {'shot_id': 's', 'occurrence_id': 'o2', 'duration_ms': 3000, 'source_offset': 1000}]
    monkeypatch.setattr(cli, '_open_client', lambda: contextlib.nullcontext(None))
    monkeypatch.setattr(shot_plan, '_open', lambda *args: {'shots': {'s': shot}, 'placements': rows})
    path = tmp_path / 'request.json'
    args = ['video', '--entry', 'h3', '--template', 'shot-fixed-audio-redub', '--from-shot', 'o2',
            '--project', 'p', '--timeline', 't', '--set', 'duration=3', '--set', 'during=[0,3]',
            '--set', 'mask="mask-id"', '--write', str(path)]
    assert cli.main(args) == 0
    document = json.loads(path.read_text())
    assert document['prompt'] == 'She says, "Hello."'
    assert document['media'][0]['asset'] == 'source-id'
    assert document['media'][0]['range'] == [1, 4]
    assert document['media'][1]['asset'] == 'voice-id'


@pytest.mark.parametrize('feature,label', [('control', 'control'), ('phase', 'settings.adapter.phase'),
                                           ('prefix', 'media[0].edit[0]')])
def test_template_route_refuses_reserved_features_before_build(feature, label, tmp_path, monkeypatch, capsys):
    from astrid.core.generation import entries, preflight, settings

    monkeypatch.setattr(settings, 'read', lambda *a, **kw: settings.Snapshot({'defaults': {}}, 1, 'runtime'))
    monkeypatch.setattr(preflight, 'select_generation_target', lambda *a, **kw: None)
    monkeypatch.setattr(preflight, 'require_generation_target_readiness', lambda *a, **kw: None)
    monkeypatch.setattr(entries, 'build_entry', lambda *a, **kw: pytest.fail('refusal reached build'))
    request = {'version': 2, 'duration': 5, 'prompt': {'$hole': 'line'}, 'media': [
        {'asset': 'clip.mp4', 'role': 'timeline', 'modality': 'video', 'at': {'frame': 0}, 'range': [0, 3]}]}
    if feature == 'control':
        request['media'][0]['role'] = 'control'
    elif feature == 'phase':
        request['settings'] = {'adapter': {'id': 'character_swap_v1', 'phase': 'late'}}
    else:
        request['media'][0]['edit'] = [{'stream': 'video', 'during': [1, 2], 'mask': {'full_frame': True}}]
    path = tmp_path / 'recipe.json'
    path.write_text(json.dumps({'template': {'name': 'reserved', 'purpose': 'refusal', 'holes': [
        {'name': 'line', 'type': 'string', 'help': 'line', 'source': {'set': 'line'}}]}, 'request': request}))
    assert cli.main(['video', '--entry', 'h3', '--template', str(path), '--set', 'line="test"',
                     '--placement', 'local', '--json', '--dry-run']) == 2
    assert label in capsys.readouterr().out


@pytest.mark.parametrize(('kind', 'raw'), [('array', '[{"$hole":"unfilled"}]'),
                                          ('object', '{"nested":{"$hole":"unfilled"}}')])
def test_supplied_nested_markers_are_refused(kind, raw):
    document = {'template': {'holes': [{'name': 'value', 'type': kind, 'help': 'value',
                                       'source': {'set': 'value'}}]},
                'request': {'value': {'$hole': 'value'}}}
    with pytest.raises(ValueError, match=r"leftover marker 'unfilled'.*hole 'value'.*set"):
        templates.fill(document, ['value=' + raw])


def test_occurrence_canonical_millisecond_clip_fields():
    shot = {'internal_timeline': {'tracks': [{'id': 'plate', 'kind': 'visual'}],
            'clips': [{'id': 'clip', 'clip_type': 'media', 'track': 'plate', 'asset_id': 'a',
                       'at_ms': 1000, 'from_ms': 0, 'to_ms': 5000}],
            'registry': {'assets': {'a': {'media_id': 'media-1'}}}}}
    occurrence = {'occurrence_id': 'o', 'source_offset': 1000, 'duration_ms': 3000}
    with pytest.raises(ValueError, match='does not start at the shot origin'):
        templates.occurrence_media(shot, occurrence)
    clip = shot['internal_timeline']['clips'][0]
    clip.pop('at_ms')
    clip['at'] = 1
    with pytest.raises(ValueError, match='does not start at the shot origin'):
        templates.occurrence_media(shot, occurrence)
    clip['at'] = 0
    assert templates.occurrence_media(shot, occurrence)['range'] == [1, 4]
    clip['from_ms'] = 2000
    clip['to_ms'] = 10000
    assert templates.occurrence_media(shot, occurrence)['range'] == [3, 6]


def test_write_refuses_marker_in_supplied_array(tmp_path):
    from astrid.core.generation.preflight import GenerationReadinessError

    path = tmp_path / 'request.json'
    with pytest.raises(GenerationReadinessError, match=r"leftover marker 'unknown'.*references.*set"):
        cli.main(['video', '--entry', 'h3', '--template', 'h3:references', '--set', 'duration=1',
                  '--set', 'prompt="hello"', '--set', 'references=[{"$hole":"unknown"}]', '--write', str(path)])
    assert not path.exists()


def tagged_recipe(selector, *, array=False, projections=None):
    hole = {'name': 'reference', 'source': {'shot': selector},
            'help': 'Shot reference', 'type': 'array' if array else 'string'}
    if projections is not None:
        hole['tag_items'] = projections
    return {'template': {'holes': [hole]}, 'request': {'media': {'$hole': 'reference'}}}


def tagged_shot(*entries):
    return {'shot': {'inputs': list(entries)}, 'occurrence': {'shot_id': 's22'}}


def test_tag_selector_is_strict_with_a_shot_and_manual_without_one():
    doc = tagged_recipe('inputs[use=character,for=lead].media')
    manual = ['reference="manual"']
    row = {'use': 'character', 'for': 'lead', 'media': 'portrait', 'note': 'Lead.'}
    other = {**row, 'for': 'understudy'}
    assert templates.fill(doc, manual) == {'media': 'manual'}
    assert templates.fill(doc, shot=tagged_shot(other, row)) == {'media': 'portrait'}
    with pytest.raises(ValueError, match=r"shot 's22'.*character.*cannot be filled by --set"):
        templates.fill(doc, manual, tagged_shot(row))
    with pytest.raises(ValueError, match=r"shot 's22'.*character.*ambiguous"):
        templates.fill(doc, shot=tagged_shot(row, row))
    with pytest.raises(ValueError, match=r"shot 's22'.*character.*missing"):
        templates.fill(doc, shot=tagged_shot(other))


def test_tag_order_uses_authored_positions_and_refuses_ties():
    doc = tagged_recipe('inputs[use=keyframe][0/2].media')
    late = {'use': 'keyframe', 'media': 'late', 'at': 42, 'note': 'Late.'}
    early = {'use': 'keyframe', 'media': 'early', 'at': 14, 'note': 'Early.'}
    assert templates.fill(doc, shot=tagged_shot(late, early)) == {'media': 'early'}
    with pytest.raises(ValueError, match=r"shot 's22'.*keyframe.*ambiguous"):
        templates.fill(doc, shot=tagged_shot(late, {**early, 'at': 42}))


def test_tag_array_preserves_authored_order_and_recipe_owns_projection():
    doc = tagged_recipe('inputs[use=character|look]', array=True, projections={
        'character': {'asset': {'field': 'media'}, 'for': {'field': 'for'},
                      'modality': {'field': 'range', 'optional': True, 'literal': 'video'},
                      'range': {'field': 'range', 'optional': True}},
        'look': {'asset': {'field': 'media'}, 'modality': 'image'},
    })
    portrait = {'use': 'character', 'media': 'actor', 'for': 'lead', 'note': 'Lead.'}
    motion = {**portrait, 'range': [0, 3]}
    look = {'use': 'look', 'media': 'lighting', 'note': 'Palette.'}
    result = templates.fill(doc, shot=tagged_shot(motion, look, portrait))
    assert result == {'media': [{'asset': 'actor', 'for': 'lead', 'modality': 'video', 'range': [0, 3]},
                                {'asset': 'lighting', 'modality': 'image'},
                                {'asset': 'actor', 'for': 'lead'}]}
    result['media'][0]['range'][0] = 9
    assert motion['range'] == [0, 3]


@pytest.mark.parametrize('link', [{'clip': 'unfinished'}, {'from': {'shot': 'other', 'take': 'approved'}}])
def test_tagged_links_require_explicit_resolution_before_template_fill(link):
    doc = tagged_recipe('inputs[use=look]', array=True, projections={'look': {'asset': {'field': 'media'}}})
    with pytest.raises(ValueError, match=r"shot 's22'.*look.*cannot be resolved"):
        templates.fill(doc, shot=tagged_shot({'use': 'look', **link, 'note': 'Colour.'}))
