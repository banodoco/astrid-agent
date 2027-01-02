"""CC-13b: concrete socket/branch edges through the one H3 compiler."""
from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from PIL import Image

from astrid.packs.h3_av.shared.compile import compile_job
from astrid.packs.h3_av.shared.contributions import ProviderContribution, ProviderInputs, snapshot_for_job, thaw
from astrid.packs.h3_av.shared.generation import (
    LIMITS, build_generation_workflow, generation_inputs_from_bindings,
    native_runtime_requirements,
)
from astrid.packs.h3_av.shared.prepare import (
    _native_host_lock_identity, _native_model_pins, _native_workflow_sources,
    prepare_request,
)
from astrid.packs.h3_av.shared.request import normalize_request


def _prepared(tmp_path, *, branches=None, provider_inputs=None):
    portrait = tmp_path / 'portrait.png'
    Image.new('RGB', (64, 64), 'teal').save(portrait)
    prepared = prepare_request(normalize_request({
        'version': 2, 'duration': 1, 'prompt': 'A subject waves.',
        'output': {'size': [64, 64]},
        'media': [{'id': 'portrait', 'asset': 'portrait', 'role': 'reference', 'modality': 'image'}],
        'settings': {'turbo': {'enabled': False}},
    }), asset_map={'portrait': str(portrait)})
    job = prepared['job']
    if branches is not None:
        job['branches'] = branches
    return _admit_fixture(prepared, provider_inputs)


def _admit_fixture(prepared, provider_inputs):
    # Author a new resolved fixture and admit it once after selecting branches;
    # the preparation's original Omni snapshot cannot authorize changed facts.
    job = prepared['job']
    models = _native_model_pins(job)
    snapshot = snapshot_for_job(LIMITS, job, provider_inputs,
        native_models=models, native_runtime=native_runtime_requirements(),
        native_workflow_sources=_native_workflow_sources(job),
        native_host_lock_identity=_native_host_lock_identity(models))
    job['contribution_snapshot'] = {'document': snapshot.as_dict(), 'digest': snapshot.digest}
    bindings = {key: prepared[key] for key in ('assets', 'occurrence_bindings', 'request_digest')}
    return job, bindings


def _api(result):
    from vibecomfy.cli_loader import load_workflow_any
    return load_workflow_any(result['workflow']['workflow.py']['path']).compile(
        'api', run_inputs=result['workflow_inputs'])


def test_two_encoded_branches_join_into_one_sampler(tmp_path):
    job, bindings = _prepared(tmp_path, branches=[
        {'id': 'omni', 'encoder': 'Omni'},
        {'id': 'first', 'encoder': 'FirstFrame'},
    ])
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    assert graph['target']['class_type'] == 'MiniMaxH3ReferenceToVideo'
    assert graph['target_1']['class_type'] == 'MiniMaxH3ImageToVideo'
    for target in ('target', 'target_1'):
        values = graph[target]['inputs']
        assert (values['width'], values['height'], values['length']) == (64, 64, 39)
        # VibeComfy folds PrimitiveString into each API prompt input.
        assert values['prompt'] == job['prompt']
    first_ref = graph['target']['inputs']['ref_images.ref_image_0']
    assert graph['target_1']['inputs']['first_frame'] == first_ref
    assert graph[first_ref[0]]['inputs']['image'] == result['workflow_inputs']['reference_0']
    join = graph['branch_join_1']
    assert join['class_type'] == 'ConditioningCombine'
    assert join['inputs'] == {'conditioning_1': ['target', 0], 'conditioning_2': ['target_1', 0]}
    guider = next(row for row in graph.values() if row['class_type'] == 'BasicGuider')
    assert guider['inputs']['conditioning'] == ['branch_join_1', 0]
    samplers = [row for row in graph.values() if row['class_type'] == 'SamplerCustomAdvanced']
    assert len(samplers) == 1
    assert samplers[0]['inputs']['latent_image'] == ['target', 1]
    assert result['contribution_snapshot_digest'] == job['contribution_snapshot']['digest']


def test_multiple_branches_share_the_registered_prompt_input():
    inputs = generation_inputs_from_bindings(references=['portrait'], prompt='Original.',
        frames=24, model='minimax_h3_ref2va_pruned_int8_convrot.safetensors', steps=8, seed=1)
    inputs = replace(inputs, branches=(
        {'id': 'left', 'encoder': 'Omni'}, {'id': 'right', 'encoder': 'Omni'}))
    workflow = build_generation_workflow(inputs)
    assert workflow.inputs['prompt'].node_id == 'branch_prompt'
    assert {(edge.from_node, edge.to_node, edge.to_input) for edge in workflow.edges
            if edge.to_input == 'prompt'} == {
                ('branch_prompt', 'target', 'prompt'),
                ('branch_prompt', 'target_1', 'prompt'),
            }
    graph = workflow.compile('api', run_inputs={
        'prompt': 'Both branches change.', 'reference_0': 'portrait.png'})
    assert graph['target']['inputs']['prompt'] == graph['target_1']['inputs']['prompt']
    assert graph['target']['inputs']['prompt'] == 'Both branches change.'


def test_duplicate_branch_identity_is_refused():
    inputs = generation_inputs_from_bindings(references=[], prompt='Scene.', frames=24,
        model='minimax_h3_ref2va_pruned_int8_convrot.safetensors', steps=8, seed=1)
    with pytest.raises(ValueError, match='duplicate branch id: left'):
        build_generation_workflow(replace(inputs, branches=(
            {'id': 'left', 'encoder': 'Omni'}, {'id': 'left', 'encoder': 'Omni'})))


def _socket_provider(socket, **record_changes):
    signatures = {
        'model': {'model': 'MODEL'}, 'conditioning': {'conditioning': 'CONDITIONING'},
        'guider': {'model': 'MODEL', 'conditioning': 'CONDITIONING'},
        'sampler_wrap': {'sampler': 'SAMPLER'},
        'loop': {'guider': 'GUIDER', 'sampler': 'SAMPLER', 'latent': 'LATENT',
                 'sigmas': 'SIGMAS', 'noise': 'NOISE', 'length': 'INT'},
    }
    output = {'model': 'MODEL', 'conditioning': 'CONDITIONING', 'guider': 'GUIDER',
              'sampler_wrap': 'SAMPLER', 'loop': 'LATENT'}[socket]
    klass = 'Fixture' + ''.join(part.title() for part in socket.split('_'))
    identity = {'repository': 'https://example.invalid/h3-socket-fixture.git',
                'commit': 'd' * 40, 'class': klass}
    ports = {f'{name}_in': wire for name, wire in signatures[socket].items()}
    ports.update(result=output, amount='FLOAT')
    inputs = {f'{name}_in': {'source': name} for name in signatures[socket]}
    inputs['amount'] = {'value': 0.375}
    record = {'id': 'apply', 'socket': socket, 'node': identity, 'inputs': inputs,
              'outputs': ['result'], 'output': 'result', **record_changes}
    if socket == 'model':
        record.setdefault('anchor', 'after_shift')
    if socket == 'conditioning':
        record.setdefault('stage', 'post_join')
        ports['at'] = 'INT'
        inputs['at'] = {'parameter': 'at'}
    fields = {'sockets': [socket], 'nodes': [{key: value for key, value in identity.items() if key != 'class'}
                                          | {'classes': [klass]}],
        'ports': ports, 'parameters_schema': {'type': 'object', 'additionalProperties': False,
            'properties': {'at': {'type': 'number', 'default': 0.5}}},
        'clocks': {'at': {'clock': 'clip_time', 'kept_policy': 'allow', 'unsampled_policy': 'refuse'}},
        # OH3-1 makes a contribution that ships raw node code exclusive over the
        # whole model unless its manifest bounds it with a declared write, so the
        # fixture declares the wrapper its node installs over the socket it takes
        # over -- the same shape the admitted ``h3_experiments.timeline_offset``
        # manifest uses for its ``model`` socket. ``_mask_provider`` clears it
        # with the node, since that one declares mask claims instead.
        'footprint': {'writes': [{'surface': f'wrapper:{socket}/fixture_{socket}_apply',
                                 'mode': 'single', 'scope': 'global'}],
                      'requirements': [], 'refuses': [], 'cost': 0,
                      'node_classes': [klass]}, 'dependencies': [], 'capabilities': {}, 'actions': [],
        'intent': {'line': 'Inspect a socket fixture', 'choose_when': 'Prove concrete graph bindings.',
                   'gives_up': 'This synthetic fixture has no live execution claim.'},
        'templates': [f'fixture:{socket}'], 'skill_section': 'docs/fixture.md#sockets',
        'lowerings': [record]}
    if socket == 'loop':
        fields['loop'] = {'length': 39, 'time_map': list(range(39)), 'arrangement': 'native'}
    return ProviderContribution(f'fixture.{socket}', 1,
        {'pack': 'fixture', 'version': '1', 'digest': 'e' * 64}, fields)


def _socket_inputs(monkeypatch, provider):
    from astrid.packs.h3_av.shared import engine_facts
    native = engine_facts.facts()
    sources = native.custom_node_sources()
    sources['h3-socket-fixture'] = SimpleNamespace(
        repository='https://example.invalid/h3-socket-fixture.git', revision='d' * 40)
    monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(**{
        **vars(native), 'custom_node_sources': lambda: sources}))
    return ProviderInputs(contributions=(provider,), selected=(provider.id,),
                          parameters={provider.id: {'at': 0.5}})


def _class_id(graph, name):
    ids = [key for key, row in graph.items() if row['class_type'] == name]
    assert len(ids) == 1, (name, ids)
    return ids[0]


@pytest.mark.parametrize('socket', ['model', 'conditioning', 'guider', 'sampler_wrap', 'loop'])
def test_each_socket_emits_its_asserted_graph_inputs(tmp_path, monkeypatch, socket):
    provider = _socket_provider(socket)
    injected = _socket_inputs(monkeypatch, provider)
    job, bindings = _prepared(tmp_path, provider_inputs=injected,
        branches=[{'id': 'left', 'encoder': 'Omni'}, {'id': 'right', 'encoder': 'Omni'}])
    before = job['contribution_snapshot']['digest']
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    ident = 'socket_fixture_sampler__wrap_apply' if socket == 'sampler_wrap' else f'socket_fixture_{socket}_apply'
    node = graph[ident]
    assert node['class_type'] == provider.fields['lowerings'][0]['node']['class']
    assert node['inputs']['amount'] == 0.375
    if socket == 'model':
        assert node['inputs']['model_in'] == [_class_id(graph, 'MiniMaxH3SigmaShift'), 0]
        assert graph['schedule']['inputs']['model'] == [ident, 0]
    elif socket == 'conditioning':
        assert node['inputs']['conditioning_in'] == ['branch_join_1', 0]
        assert node['inputs']['at'] == 12
        assert graph[_class_id(graph, 'BasicGuider')]['inputs']['conditioning'] == [ident, 0]
        assert result['socket_assembly']['parameters'][provider.id]['at'] == 12
    elif socket == 'guider':
        assert node['inputs']['conditioning_in'] == ['branch_join_1', 0]
        assert node['inputs']['model_in'] == graph['schedule']['inputs']['model']
        assert graph[_class_id(graph, 'SamplerCustomAdvanced')]['inputs']['guider'] == [ident, 0]
    elif socket == 'sampler_wrap':
        assert node['inputs']['sampler_in'] == ['sampler', 0]
        assert graph[_class_id(graph, 'SamplerCustomAdvanced')]['inputs']['sampler'] == [ident, 0]
    else:
        assert node['inputs'] == {'amount': 0.375, 'guider_in': [_class_id(graph, 'BasicGuider'), 0],
            'sampler_in': ['sampler', 0], 'latent_in': ['target', 1],
            'sigmas_in': ['schedule', 0], 'noise_in': ['noise', 0], 'length_in': 39}
        assert all(graph[_class_id(graph, name)]['inputs']['samples'] == [ident, 0]
                   for name in ('VAEDecode', 'VAEDecodeAudio'))
        assert not any(row['class_type'] == 'SamplerCustomAdvanced' for row in graph.values())
    assert result['socket_assembly']['calls'][0]['inputs'] == node['inputs']
    assert result['socket_assembly']['receipt_labels']['combination_status'] == 'untested'
    assert result['contribution_snapshot_digest'] == job['contribution_snapshot']['digest'] == before


@pytest.mark.parametrize('field,value,reason', [
    ('length', 38, 'declared loop length 38'),
    ('arrangement', 'different', 'declared loop arrangement differs'),
])
def test_wrong_declared_loop_refuses_before_graph_artifacts(tmp_path, monkeypatch, field, value, reason):
    provider = _socket_provider('loop')
    fields = thaw(provider.fields)
    fields['loop'][field] = value
    provider = replace(provider, fields=fields)
    job, bindings = _prepared(tmp_path, provider_inputs=_socket_inputs(monkeypatch, provider))
    destination = tmp_path / 'must-not-exist'
    with pytest.raises(ValueError, match=reason):
        compile_job(job, bindings, destination)
    assert not destination.exists()


def test_external_noise_mask_output_is_refused_before_compile(tmp_path, monkeypatch):
    provider = _socket_provider('loop')
    fields = thaw(provider.fields)
    fields['ports']['noise_mask'] = 'MASK'
    fields['lowerings'][0]['outputs'].append('noise_mask')
    provider = replace(provider, fields=fields)
    with pytest.raises(ValueError, match='undeclared noise_mask write'):
        _prepared(tmp_path, provider_inputs=_socket_inputs(monkeypatch, provider))


def _mask_provider():
    provider = _socket_provider('conditioning')
    fields = thaw(provider.fields)
    fields.update(lowerings=[], sockets=[], nodes=[], ports={})
    fields['footprint']['node_classes'] = []
    fields['footprint']['writes'] = []
    for name, interval in [('first', [2, 10]), ('second', [6, 14]), ('audio', [4, 7])]:
        fields['parameters_schema']['properties'][name] = {
            'type': 'array', 'items': {'type': 'integer'}, 'default': interval}
        fields['clocks'][name] = {'clock': 'mask_time', 'space': 'frames',
                                 'kept_policy': 'allow', 'unsampled_policy': 'refuse'}
    fields['mask_claims'] = [
        {'stream': 'video', 'during': 'first', 'strength': 0.25},
        {'stream': 'video', 'during': 'second', 'strength': 0.5},
        {'stream': 'audio', 'during': 'audio', 'strength': 0.75},
    ]
    return replace(provider, fields=fields)


def _mask_values(graph, ident):
    row = graph[ident]
    values = row['inputs']
    if row['class_type'] == 'SolidMask':
        return [values['value']]
    if row['class_type'] in ('MaskToImage', 'ImageToMask'):
        return _mask_values(graph, values.get('mask', values.get('image'))[0])
    if row['class_type'] == 'RepeatImageBatch':
        return _mask_values(graph, values['image'][0]) * values['amount']
    assert row['class_type'] == 'ImageBatch'
    return _mask_values(graph, values['image1'][0]) + _mask_values(graph, values['image2'][0])


@pytest.mark.parametrize('encoder', ['Omni', 'FirstFrame'])
def test_mask_claims_use_h3_paired_writer_and_multiply_overlaps(tmp_path, monkeypatch, encoder):
    provider = _mask_provider()
    job, bindings = _prepared(tmp_path, provider_inputs=_socket_inputs(monkeypatch, provider),
                              branches=[{'id': 'primary', 'encoder': encoder}])
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    writer = graph['socket_mask_apply']
    assert writer['class_type'] == 'MiniMaxH3SetAVNoiseMask'
    assert writer['inputs'] == {'latent': ['target', 1],
        'video_mask': ['socket_mask_video', 0], 'audio_mask': ['socket_mask_audio', 0]}
    assert graph[_class_id(graph, 'SamplerCustomAdvanced')]['inputs']['latent_image'] == ['socket_mask_apply', 0]
    assert _mask_values(graph, 'socket_mask_video') == [1] * 2 + [0.25] * 4 + [0.125] * 4 + [0.5] * 4 + [1] * 25
    assert _mask_values(graph, 'socket_mask_audio') == [1] * 4 + [0.75] * 3 + [1] * 32
    assert all((row['inputs']['width'], row['inputs']['height']) == (64, 64)
               for ident, row in graph.items() if ident.startswith('socket_mask_video_') and row['class_type'] == 'SolidMask')
    assert all((row['inputs']['width'], row['inputs']['height']) == (1, 1)
               for ident, row in graph.items() if ident.startswith('socket_mask_audio_') and row['class_type'] == 'SolidMask')
    assert 'MiniMaxH3SetAVNoiseMask' in {name for row in result['provider_requirements']['nodes'] for name in row['classes']}
    assert result['socket_assembly']['mask_claims'] == [
        {'provider': provider.id, 'stream': 'video', 'interval': [2, 10], 'strength': 0.25},
        {'provider': provider.id, 'stream': 'video', 'interval': [6, 14], 'strength': 0.5},
        {'provider': provider.id, 'stream': 'audio', 'interval': [4, 7], 'strength': 0.75},
    ]


def test_mask_claims_restrict_native_permission_before_its_writer(tmp_path, monkeypatch):
    from tests.packs.h3_av.test_native_masked_edit import _prepare

    provider_inputs = _socket_inputs(monkeypatch, _mask_provider())
    prepared = _prepare({'version': 2, 'duration': 1, 'prompt': 'Change the open region.',
        'output': {'size': [1024, 576]}, 'settings': {'turbo': {'enabled': False}},
        'media': [{'id': 'source', 'asset': 'source', 'role': 'timeline', 'modality': 'video',
                   'at': {'frame': 0}, 'range': [0, 1], 'edit': [
                       {'stream': 'video', 'during': [0, 1], 'mask': {'rectangle': [0, 0, 48, 48]}}
                   ]}]}, tmp_path)
    job = prepared['job']
    models = _native_model_pins(job)
    snapshot = snapshot_for_job(LIMITS, job, provider_inputs,
        native_models=models, native_runtime=native_runtime_requirements(),
        native_workflow_sources=_native_workflow_sources(job),
        native_host_lock_identity=_native_host_lock_identity(models))
    job['contribution_snapshot'] = {'document': snapshot.as_dict(), 'digest': snapshot.digest}
    bindings = {key: prepared[key] for key in ('assets', 'occurrence_bindings', 'request_digest')}
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    native = graph['masked_edit']['inputs']
    restriction = graph['socket_mask_video_restrict']
    assert restriction['class_type'] == 'MaskComposite'
    assert restriction['inputs']['destination'] == ['socket_mask_video', 0]
    source = graph[restriction['inputs']['source'][0]]
    assert source['class_type'] == 'LoadImageMask'
    assert source['inputs']['channel'] == 'red'
    assert restriction['inputs']['operation'] == 'multiply'
    assert (restriction['inputs']['x'], restriction['inputs']['y']) == (0, 0)
    assert native['source_mask'] == ['socket_mask_video_restrict', 0]
    assert (native['outside_strength'], native['audio_strength'], native['invert_mask']) == (0, 0, False)
    assert native['mask_temporal_reduce'] == 'max'
    # The source audio is fixed: an audio claim cannot turn its zero mask back on.
    assert not any(row['class_type'] == 'MiniMaxH3SetAVNoiseMask' for row in graph.values())
    assert _mask_values(graph, 'socket_mask_video') == [1] * 2 + [0.25] * 4 + [0.125] * 4 + [0.5] * 4 + [1] * 25


def _continuation_fixture(tmp_path, provider_inputs, *, branches=None, reference=False):
    from tests.packs.h3_av.test_native_v2_contract import _av

    source = tmp_path / 'source.mkv'
    _av(source, frames=120, color='blue', frequency=440)
    files = {'source': str(source)}
    references = []
    if reference:
        portrait = tmp_path / 'portrait.png'
        Image.new('RGB', (64, 64), 'teal').save(portrait)
        files['portrait'] = str(portrait)
        references.append({'asset': 'portrait', 'role': 'reference', 'modality': 'image'})
    prepared = prepare_request(normalize_request({'version': 2, 'duration': 6,
        'prompt': 'Continue the action.', 'media': [{'id': 'prefix', 'asset': 'source',
            'role': 'timeline', 'modality': 'video', 'at': {'frame': 0}, 'range': [0, 5]}, *references]}),
        asset_map=files)
    if branches is not None:
        prepared['job']['branches'] = branches
    return _admit_fixture(prepared, provider_inputs)


@pytest.mark.parametrize('socket', ['model', 'conditioning', 'guider', 'sampler_wrap', 'loop'])
def test_continuation_sockets_keep_context_and_map_canvas_frame(tmp_path, monkeypatch, socket):
    provider = _socket_provider(socket)
    fields = thaw(provider.fields)
    fields['parameters_schema']['properties']['at'] = {'type': 'object'}
    if socket == 'loop':
        fields['loop'] = {'length': 73, 'time_map': list(range(81, 154)), 'arrangement': 'continuation'}
    provider = replace(provider, fields=fields)
    injected = replace(_socket_inputs(monkeypatch, provider), parameters={provider.id: {'at': {'frame': 143}}})
    job, bindings = _continuation_fixture(tmp_path, injected,
        branches=[{'id': 'left', 'encoder': 'Omni'}, {'id': 'right', 'encoder': 'Omni'}])
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    ident = 'socket_fixture_sampler__wrap_apply' if socket == 'sampler_wrap' else f'socket_fixture_{socket}_apply'
    assert graph[ident]['inputs']['amount'] == 0.375
    assert graph['target']['inputs']['prompt'] == graph['target_1']['inputs']['prompt'] == job['prompt']
    assert graph['branch_join_1']['inputs'] == {'conditioning_1': ['target', 0], 'conditioning_2': ['target_1', 0]}
    context = graph['prefix_context']
    assert context['class_type'] == 'MiniMaxH3ExistingVideoMaskedContext'
    assert context['inputs']['context_length'] == 39
    assert context['inputs']['audio_feather_ticks'] == 8
    assert not any(row['class_type'] == 'MiniMaxH3SetAVNoiseMask' for row in graph.values())
    if socket == 'loop':
        assert graph[ident]['inputs'] == {'amount': 0.375, 'guider_in': [_class_id(graph, 'BasicGuider'), 0],
            'sampler_in': ['sampler', 0], 'latent_in': ['prefix_context', 0],
            'sigmas_in': [_class_id(graph, 'BasicScheduler'), 0], 'noise_in': ['noise', 0], 'length_in': 73}
        video_id, audio_id = _class_id(graph, 'VAEDecode'), _class_id(graph, 'VAEDecodeAudio')
        # CC-7a replaces the captured stream's extension_1 inlet with decoded,
        # trimmed AV. Keep the loop-to-final-output ownership check on that path.
        assembled = graph['prefix_assemble']
        assert assembled['class_type'] == 'MiniMaxH3AssembleExtension'
        assert assembled['inputs']['continuation_images'] == ['prefix_generated_pictures', 0]
        assert graph['prefix_generated_pictures']['inputs']['image'] == [video_id, 0]
        assert assembled['inputs']['continuation_audio'] == ['prefix_generated_audio', 0]
        assert graph['prefix_generated_audio']['inputs']['audio'] == ['prefix_checked_audio', 0]
        assert graph['prefix_checked_audio']['inputs']['audio1'] == [audio_id, 0]
        mux = graph[_class_id(graph, 'VHS_VideoCombine')]['inputs']
        assert mux['images'] == ['prefix_assemble', 0]
        assert mux['audio'] == ['prefix_assemble', 1]
        assert graph[video_id]['inputs']['samples'] == graph[audio_id]['inputs']['samples'] == [ident, 0]
        assert not any(row['class_type'] == 'SamplerCustomAdvanced' for row in graph.values())
    else:
        assert graph[_class_id(graph, 'SamplerCustomAdvanced')]['inputs']['latent_image'] == ['prefix_context', 0]
        if socket == 'model':
            assert graph[ident]['inputs']['model_in'] == [_class_id(graph, 'MiniMaxH3SigmaShift'), 0]
            assert graph[_class_id(graph, 'BasicGuider')]['inputs']['model'] == graph[_class_id(graph, 'BasicScheduler')]['inputs']['model'] == [ident, 0]
        elif socket == 'conditioning':
            assert graph[ident]['inputs']['conditioning_in'] == ['branch_join_1', 0]
            assert graph[ident]['inputs']['at'] == 62
            assert graph[_class_id(graph, 'BasicGuider')]['inputs']['conditioning'] == [ident, 0]
        elif socket == 'guider':
            assert graph[ident]['inputs']['conditioning_in'] == ['branch_join_1', 0]
            assert graph[ident]['inputs']['model_in'] == [_class_id(graph, 'MiniMaxH3SigmaShift'), 0]
            assert graph[_class_id(graph, 'SamplerCustomAdvanced')]['inputs']['guider'] == [ident, 0]
        else:
            assert graph[ident]['inputs']['sampler_in'] == ['sampler', 0]
            assert graph[_class_id(graph, 'SamplerCustomAdvanced')]['inputs']['sampler'] == [ident, 0]
    assert result['socket_assembly']['frame_map'] == list(range(81, 154))
    assert result['socket_assembly']['parameters'][provider.id]['at'] == 62
    assert result['socket_assembly']['calls'][0]['inputs'] == graph[ident]['inputs']
    assert result['socket_assembly']['receipt_labels']['combination_status'] == 'untested'


def test_continuation_mask_claim_has_named_refusal_before_artifacts(tmp_path, monkeypatch):
    injected = _socket_inputs(monkeypatch, _mask_provider())
    job, bindings = _continuation_fixture(tmp_path, injected)
    destination = tmp_path / 'refused'
    with pytest.raises(ValueError) as caught:
        compile_job(job, bindings, destination)
    assert str(caught.value) == (
        'prefix: fixture.conditioning: provider mask_claims and captured continuation context: '
        'the captured initializer owns context and feather masks and exposes no mask inlet; '
        'Use source-free Omni or native masked edit, or remove the provider mask claim.')
    assert not destination.exists()


def test_captured_continuation_mask_claim_has_named_refusal_before_artifacts(tmp_path, monkeypatch):
    from tests.packs.h3_av.test_real_media_preflight import _ffmpeg

    injected = _socket_inputs(monkeypatch, _mask_provider())
    source = tmp_path / 'source.mkv'
    _ffmpeg('-f', 'lavfi', '-i', 'color=c=blue:s=1024x576:r=24',
            '-frames:v', '120', '-c:v', 'ffv1', '-an', str(source))
    prepared = prepare_request(normalize_request({
        'version': 2, 'duration': 6, 'prompt': 'Continue the captured source.',
        'media': [{'id': 'prefix', 'asset': 'source', 'role': 'timeline', 'modality': 'video',
                   'at': {'frame': 0}, 'range': [0, 5]}],
    }), asset_map={'source': str(source)}, provider_inputs=injected)
    job = prepared['job']
    # R1.3 retired the captured route: the typed prefix seals the ported continuation.
    conditions = job['contribution_snapshot']['document']['requirement_conditions']
    assert 'continuation' in conditions and 'captured_continuation' not in conditions
    bindings = {key: prepared[key] for key in ('assets', 'occurrence_bindings', 'request_digest')}
    destination = tmp_path / 'refused'
    with pytest.raises(ValueError) as caught:
        compile_job(job, bindings, destination)
    assert str(caught.value) == (
        'prefix: fixture.conditioning: provider mask_claims and captured continuation context: '
        'the captured initializer owns context and feather masks and exposes no mask inlet; '
        'Use source-free Omni or native masked edit, or remove the provider mask claim.')
    assert not destination.exists()


def test_continuation_firstframe_branch_binds_its_image_and_prompt(tmp_path):
    job, bindings = _continuation_fixture(tmp_path, None,
        branches=[{'id': 'first', 'encoder': 'FirstFrame'}, {'id': 'omni', 'encoder': 'Omni'}], reference=True)
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    first = graph['target']
    assert first['class_type'] == 'MiniMaxH3ImageToVideo'
    assert first['inputs']['first_frame'] == ['reference_0', 0]
    assert first['inputs']['prompt'] == graph['target_1']['inputs']['prompt'] == job['prompt']
    assert graph['prefix_context']['inputs']['latent'] == ['target', 1]
    assert graph['branch_join_1']['inputs'] == {'conditioning_1': ['target', 0],
                                               'conditioning_2': ['target_1', 0]}
    assert graph[_class_id(graph, 'SamplerCustomAdvanced')]['inputs']['latent_image'] == ['prefix_context', 0]


def test_per_branch_and_post_join_stack_with_converted_range_endpoints(tmp_path, monkeypatch):
    provider = _socket_provider('conditioning', stage='per_branch', branch='right')
    fields = thaw(provider.fields)
    fields['parameters_schema']['properties']['window'] = {'type': 'array', 'default': [4, 8]}
    fields['clocks']['window'] = {'clock': 'frame_range', 'kept_policy': 'allow', 'unsampled_policy': 'refuse'}
    first = fields['lowerings'][0]
    first['inputs']['at'] = {'parameter': 'window', 'index': 0}
    second = {key: value for key, value in first.items() if key != 'branch'}
    second.update(id='joined', stage='post_join',
                  inputs={**first['inputs'], 'at': {'parameter': 'window', 'index': 1}})
    fields['lowerings'].append(second)
    provider = replace(provider, fields=fields)
    job, bindings = _prepared(tmp_path, provider_inputs=_socket_inputs(monkeypatch, provider),
        branches=[{'id': 'left', 'encoder': 'Omni'}, {'id': 'right', 'encoder': 'Omni'}])
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    assert graph['socket_fixture_conditioning_apply::right']['inputs'] == {
        'amount': 0.375, 'at': 4, 'conditioning_in': ['target_1', 0]}
    assert graph['branch_join_1']['inputs'] == {'conditioning_1': ['target', 0],
        'conditioning_2': ['socket_fixture_conditioning_apply::right', 0]}
    assert graph['socket_fixture_conditioning_joined']['inputs'] == {
        'amount': 0.375, 'at': 8, 'conditioning_in': ['branch_join_1', 0]}
    assert graph[_class_id(graph, 'BasicGuider')]['inputs']['conditioning'] == ['socket_fixture_conditioning_joined', 0]
    assert result['socket_assembly']['parameters'][provider.id]['window'] == [4, 8]
    assert {row['node_id'] for row in result['socket_assembly']['calls']} == {
        'socket_fixture_conditioning_apply::right', 'socket_fixture_conditioning_joined'}


@pytest.mark.parametrize('port,wire,value,reason', [
    ('amount', 'FLOAT', 'not a float', 'literal value does not match FLOAT'),
    ('_mode', 'INT', 4, 'cannot set graph construction controls'),
])
def test_lowering_literals_cannot_change_wire_types_or_graph_controls(tmp_path, monkeypatch, port, wire, value, reason):
    provider = _socket_provider('model')
    fields = thaw(provider.fields)
    fields['ports'][port] = wire
    fields['lowerings'][0]['inputs'][port] = {'value': value}
    with pytest.raises(ValueError, match=reason):
        _prepared(tmp_path, provider_inputs=_socket_inputs(monkeypatch, replace(provider, fields=fields)))


def test_socket_parameters_cannot_carry_local_locator_keys(tmp_path, monkeypatch):
    provider = _socket_provider('model')
    fields = thaw(provider.fields)
    fields['parameters_schema']['properties']['config'] = {
        'type': 'object', 'default': {'local_path': '/untrusted/model.bin'}}
    job, bindings = _prepared(tmp_path, provider_inputs=_socket_inputs(monkeypatch, replace(provider, fields=fields)))
    destination = tmp_path / 'refused'
    with pytest.raises(ValueError, match='socket data cannot contain local locator key local_path'):
        compile_job(job, bindings, destination)
    assert not destination.exists()
