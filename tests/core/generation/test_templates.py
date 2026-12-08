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
             'inputs': [{'media': 'voice-id', 'use': 'voice', 'range': [0, 3], 'note': 'Delivery.'},
                        {'media': 'mask-id', 'use': 'mask', 'note': 'Mouth.'}]}}},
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
            '--write', str(path)]
    assert cli.main(args) == 0
    document = json.loads(path.read_text())
    assert document['prompt'] == 'She says, "Hello."'
    assert document['media'][0]['asset'] == 'source-id'
    assert document['media'][0]['range'] == [1, 4]
    assert document['media'][1]['asset'] == 'voice-id'
    assert document['media'][0]['edit'][0]['mask']['asset'] == 'mask-id'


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
        request['continuation'] = True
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



def test_tagged_hole_is_strict_with_a_shot_and_manual_without_one():
    doc = templates.find('h3:continuation')
    manual = ['duration=5', 'prompt="Continue."', 'source="manual"', 'source_range=[0,2]']
    assert templates.fill(doc, manual)['media'][0]['asset'] == 'manual'
    context = {'shot': {'inputs': [{'use': 'source', 'media': 'actual', 'range': [1, 3], 'note': 'Plate.'}]},
               'occurrence': {'shot_id': 's22', 'occurrence_id': 'o22'}}
    result = templates.fill(doc, manual[:2], context)
    assert result['media'][0]['asset'] == 'actual'
    assert result['media'][0]['range'] == [1, 3]
    with pytest.raises(ValueError, match=r"shot 's22'.*tag 'source'.*cannot be filled by --set"):
        templates.fill(doc, manual, context)
    context['shot']['inputs'].append(dict(context['shot']['inputs'][0]))
    with pytest.raises(ValueError, match=r"shot 's22'.*tag 'source'.*ambiguous"):
        templates.fill(doc, manual[:2], context)
    context['shot']['inputs'] = [{'use': 'source', 'make': 'Plate.', 'note': 'Not made.'}]
    with pytest.raises(ValueError, match=r"shot 's22'.*tag 'source'.*missing"):
        templates.fill(doc, manual[:2], context)
    context['shot']['inputs'] = []
    with pytest.raises(ValueError, match=r"shot 's22'.*tag 'source'.*missing"):
        templates.fill(doc, manual[:2], context)


def test_two_keyframes_are_selected_by_distinct_authored_positions():
    context = {'shot': {'inputs': [
        {'use': 'keyframe', 'media': 'later', 'at': 42, 'note': 'Later.'},
        {'use': 'keyframe', 'media': 'earlier', 'at': 14, 'note': 'Earlier.'}]},
        'occurrence': {'shot_id': 'keys'}}
    doc = templates.find('h3:soft-keyframe')
    request = templates.fill(doc, ['duration=3', 'prompt="Move."'], context)
    assert [(row['asset'], row['at']) for row in request['media']] == [
        ('earlier', {'frame': 14}), ('later', {'frame': 42})]
    context['shot']['inputs'][0]['at'] = 14
    with pytest.raises(ValueError, match=r"shot 'keys'.*keyframe.*ambiguous"):
        templates.fill(doc, ['duration=3', 'prompt="Move."'], context)


def test_reference_array_is_projected_from_tagged_inputs():
    doc = templates.find('h3:references')
    context = {'shot': {'inputs': [
        {'use': 'character', 'media': 'actor', 'for': 'Mink', 'note': 'Actor.'},
        {'use': 'voice', 'media': 'recording', 'range': [0, 2], 'note': 'Line.'},
        {'use': 'look', 'media': 'palette', 'note': 'Look.'}]},
        'occurrence': {'shot_id': 'refs'}}
    media = templates.fill(doc, ['duration=3', 'prompt="Move."'], context)['media']
    assert media == [
        {'asset': 'actor', 'role': 'reference', 'for': 'Mink'},
        {'asset': 'recording', 'role': 'reference', 'modality': 'audio', 'range': [0, 2]},
        {'asset': 'palette', 'role': 'reference', 'modality': 'image'}]
    context['shot']['inputs'][0].pop('for')
    with pytest.raises(ValueError, match=r"shot 'refs'.*character.*missing tagged input field 'for'"):
        templates.fill(doc, ['duration=3', 'prompt="Move."'], context)


@pytest.mark.parametrize('name', ['character-swap', 'references'])
def test_character_reference_modality_is_conditional_on_range(name):
    doc = templates.find(f'h3:{name}')
    context = {'shot': {'inputs': [
        {'use': 'character', 'media': 'actor-video', 'for': 'Mink',
         'range': [1, 3], 'note': 'Moving reference.'},
        {'use': 'character', 'media': 'actor-still', 'for': 'Mink', 'note': 'Still reference.'},
        {'use': 'voice', 'media': 'recording', 'range': [0, 2], 'note': 'Line.'}]},
        'occurrence': {'shot_id': 'refs'}}
    media = templates.fill(doc, ['duration=3', 'prompt="Move."'], context)['media']
    assert media == [
        {'asset': 'actor-video', 'role': 'reference', 'modality': 'video',
         'for': 'Mink', 'range': [1, 3]},
        {'asset': 'actor-still', 'role': 'reference', 'for': 'Mink'},
        {'asset': 'recording', 'role': 'reference', 'modality': 'audio', 'range': [0, 2]}]


@pytest.mark.parametrize('kind, value', [('clip', 'clip-id'),
                                        ('from', {'shot': 'other', 'take': 'chosen'})])
@pytest.mark.parametrize('name, tag', [('continuation', 'source'), ('references', 'character')])
def test_tagged_clip_and_from_inputs_are_refused_without_bundle_context(kind, value, name, tag):
    doc = templates.find(f'h3:{name}')
    row = {'use': tag, kind: value, 'range': [0, 2], 'note': 'Linked input.'}
    if tag == 'character':
        row['for'] = 'Mink'
    context = {'shot': {'inputs': [row]}, 'occurrence': {'shot_id': 'linked'}}
    with pytest.raises(ValueError, match=rf"shot 'linked'.*tag '{tag}': {kind} input cannot be resolved by this path"):
        templates.fill(doc, ['duration=3', 'prompt="Move."'], context)


def test_example_recipe_preserves_standalone_assets_and_uses_tagged_assets_with_shot():
    doc = templates.find('h3:regional-mask')
    assert templates.fill(doc, ['prompt="Move."'])['media'][0]['asset'] == 'bike.mp4'
    context = {'shot': {'inputs': [
        {'use': 'source', 'media': 'plate', 'range': [0, 3], 'note': 'Plate.'},
        {'use': 'mask', 'media': 'mask', 'note': 'Mask.'}]},
        'occurrence': {'shot_id': 'region'}}
    item = templates.fill(doc, ['prompt="Move."'], context)['media'][0]
    assert item['asset'] == 'plate'
    assert item['edit'][0]['mask']['asset'] == 'mask'



@pytest.mark.ffmpeg
@pytest.mark.parametrize('name', [
    'bridge', 'character-swap', 'continuation-guide', 'continuation',
    'edit-combined', 'edit-lens-reference', 'edit-mouth-replacement-audio',
    'exact-first-last', 'exact-mid-shot-still', 'first-frame-via-still',
    'fixed-audio-redub', 'guided-end', 'insert', 'mouth-mask-speaker',
    'references', 'regional-mask', 'shot-fixed-audio-redub', 'soft-keyframe',
    'source-free', 'start-still-speaker', 'temporal-edit',
])
def test_installed_h3_recipe_fills_from_tagged_plan_and_dry_runs(name, tmp_path):
    """Use real CPU media and the public dry-run route; no execution/provider calls."""
    from PIL import Image, ImageDraw
    from tests.packs.h3_av.test_skill_examples_admitted import _ffmpeg
    from astrid.sdk.generation import generate
    from astrid.sdk.shot_plan import validate_plan

    video = tmp_path / 'plate.mp4'
    _ffmpeg('-f', 'lavfi', '-i', 'color=c=blue:s=1024x576:r=24:d=6',
            '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=6',
            '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p',
            '-c:a', 'aac', '-shortest', video)
    voice = tmp_path / 'voice.wav'
    _ffmpeg('-f', 'lavfi', '-i', 'sine=frequency=660:sample_rate=48000:duration=6', voice)
    image = tmp_path / 'image.png'
    Image.new('RGB', (1024, 576), 'white').save(image)
    mask = tmp_path / 'mask.png'
    matte = Image.new('L', (1024, 576), 0)
    ImageDraw.Draw(matte).rectangle((256, 144, 768, 432), fill=255)
    matte.save(mask)
    assets = {'plate': str(video), 'voice': str(voice), 'image': str(image), 'mask': str(mask)}
    prompt = 'The person says, "Hello."'
    values = {'duration': 3, 'prompt': prompt, 'during': [0, 3]}
    def item(tag, media, **kw):
        return {'use': tag, 'media': media, 'note': f'Use the {tag}.', **kw}

    source = item('source', 'plate', range=[0, 3])
    start = item('start', 'image')
    end = item('end', 'image')
    voice_input = item('voice', 'voice', range=[0, 3])
    mask_input = item('mask', 'mask')
    look = item('look', 'image')
    rows = []
    occurrence = {'shot_id': 's22', 'occurrence_id': 'o22', 'media': 'plate', 'range': [1, 4]}
    if name in ('references', 'character-swap'):
        rows = [item('character', 'plate', range=[0, 2], **{'for': 'Speaker'}), look]
        values['prompt'] = 'In <Video 1> the person says, "Hello." See <Picture 1>.'
    elif name == 'continuation':
        rows = [item('source', 'plate', range=[0, 2])]
    elif name == 'continuation-guide':
        rows = [item('source', 'plate', range=[0, 1.625]), item('keyframe', 'image', at=62)]
        values['duration'] = 2.625
    elif name in ('bridge', 'insert'):
        from tests.packs.h3_av.test_handle_build_compose import _bridge_media_fixture
        left = tmp_path / 'left.mkv'
        _bridge_media_fixture(left, 72, 7)
        assets['left'] = str(left)
        values.update(duration='141/24', size=[64, 32])
        if name == 'bridge':
            right = tmp_path / 'right.mkv'
            _bridge_media_fixture(right, 72, 23)
            assets['right'] = str(right)
            rows = [item('source', 'right', at=102, range=[0, 1.625]),
                    item('source', 'left', at=0, range=[0, 1.625])]
        else:
            rows = [item('source', 'left', at=51, range=[0.5, 2.125])]
    elif name == 'fixed-audio-redub':
        rows = [source, mask_input, voice_input]
    elif name == 'shot-fixed-audio-redub':
        rows = [mask_input, voice_input]
    elif name == 'exact-first-last':
        rows = [start, end]
    elif name == 'exact-mid-shot-still':
        rows = [item('keyframe', 'image', at=37)]
    elif name == 'guided-end':
        rows = [end]
        values['duration'] = 1
    elif name == 'soft-keyframe':
        rows = [item('keyframe', 'image', at=5), item('keyframe', 'image', at=17)]
        values['duration'] = 1
    elif name == 'first-frame-via-still':
        rows = [item('start', 'plate')]
    elif name in ('temporal-edit', 'regional-mask'):
        rows = [source] + ([mask_input] if name == 'regional-mask' else [])
    elif name in ('edit-lens-reference', 'edit-mouth-replacement-audio', 'edit-combined'):
        rows = [source]
        if name == 'edit-combined':
            rows.extend([item('mask', 'mask', **{'for': 'lens'}), item('mask', 'mask', **{'for': 'mouth'})])
        else:
            rows.append(mask_input)
        if name != 'edit-mouth-replacement-audio':
            rows.append(look)
        if name != 'edit-lens-reference':
            rows.append(item('voice', 'voice', range=[0, 1.5]))
    elif name == 'start-still-speaker':
        rows = [start, item('voice', 'plate', range=[0, 3])]
        values['prompt'] = 'The woman at the window is <Subject 1> (S1). <Audio 1> is her voice reference. She says, "I saved you a seat."'
    elif name == 'mouth-mask-speaker':
        rows = [item('source', 'plate', range=[0, 6]), mask_input, voice_input]
        values['prompt'] = 'The woman at the window is <Subject 1> (S1). <Audio 1> is her voice reference. She says, "I saved you a seat."'
    else:
        assert name == 'source-free'

    plan = validate_plan({'line': prompt, 'inputs': rows})
    document = templates.find(f'h3:{name}')
    assignments = [hole['name'] + '=' + json.dumps(values[hole['name']])
                   for hole in document['template']['holes'] if 'set' in hole['source']]
    request = templates.fill(document, assignments, {'shot': plan, 'occurrence': occurrence})
    path = tmp_path / 'request.json'
    path.write_text(json.dumps(request))
    result = generate.video(entry='h3', placement='runpod', dry_run=True,
                            request=str(path), asset_map=assets)
    assert result['status'] == 'ready', result
