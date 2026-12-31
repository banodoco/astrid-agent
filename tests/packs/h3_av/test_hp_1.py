"""HP-1: declared ordered passes through the one H3 compiler."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from PIL import Image

from astrid.packs.h3_av.shared.compile import CompilationError, compile_job
from astrid.packs.h3_av.shared.contributions import ProviderInputs
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.spec import H3SpecError, declares_pass_graph, resolve_declared_passes
from tests.packs.h3_av.test_socket_assembly import (
    _admit_fixture, _api, _socket_provider,
)


def _prepared_job(tmp_path, *, passes=None, provider_inputs=None):
    """Build the socket fixture job, then declare passes before admission."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    portrait = tmp_path / 'portrait.png'
    Image.new('RGB', (64, 64), 'teal').save(portrait)
    prepared = prepare_request(normalize_request({
        'version': 2, 'duration': 1, 'prompt': 'A subject waves.',
        'output': {'size': [64, 64]},
        'media': [{'id': 'portrait', 'asset': 'portrait', 'role': 'reference', 'modality': 'image'}],
        'settings': {'turbo': {'enabled': False}},
    }), asset_map={'portrait': str(portrait)})
    if passes is not None:
        prepared['job']['passes'] = passes
    return _admit_fixture(prepared, provider_inputs)


def _providers(monkeypatch, *providers):
    """Admit fixture providers that share one custom-node repository."""
    from astrid.packs.h3_av.shared import engine_facts
    native = engine_facts.facts()
    sources = native.custom_node_sources()
    sources['h3-socket-fixture'] = SimpleNamespace(
        repository='https://example.invalid/h3-socket-fixture.git', revision='d' * 40)
    monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(**{
        **vars(native), 'custom_node_sources': lambda: sources}))
    return ProviderInputs(contributions=providers, selected=tuple(row.id for row in providers),
                          parameters={row.id: {'at': 0.5} for row in providers})


def _compile(tmp_path, passes, provider_inputs=None, name='compiled'):
    job, bindings = _prepared_job(tmp_path, passes=passes, provider_inputs=provider_inputs)
    result = compile_job(job, bindings, tmp_path / name)
    return result, _api(result)


def _sampler(graph, ident):
    row = graph[ident]
    assert row['class_type'] == 'SamplerCustomAdvanced'
    return row


def _graph_sources(row):
    """Node ids a row reads directly, ignoring literal inputs."""
    return [value[0] for value in row['inputs'].values()
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str)]


def _output_ancestors(graph):
    """Every node reachable by walking inputs back from a node nothing else consumes."""
    consumed = {source for row in graph.values() for source in _graph_sources(row)}
    seen, stack = set(), [ident for ident in graph if ident not in consumed]
    while stack:
        ident = stack.pop()
        if ident in seen or ident not in graph:
            continue
        seen.add(ident)
        stack.extend(_graph_sources(graph[ident]))
    return seen


def _assert_every_receipted_sampler_reaches_an_output(graph, result):
    """R1.16: a receipt's sampler_node must be an ancestor of an output node, or the graph never runs it."""
    ancestors = _output_ancestors(graph)
    for row in result['capabilities']['passes']:
        assert row['sampler_node'] in ancestors, row['id']
        for window in row.get('repeat', {}).get('windows', ()):
            assert window['sampler_node'] in ancestors, row['id']


def test_one_declared_pass_matches_the_default_job(tmp_path):
    default, default_graph = _compile(tmp_path / 'default', None, name='compiled')
    explicit, explicit_graph = _compile(tmp_path / 'explicit', [{'id': 'pass-1'}], name='compiled')
    assert default['compilation_digest'] == explicit['compilation_digest']
    assert default_graph == explicit_graph
    assert 'passes' not in default['capabilities']
    assert 'passes' not in explicit['capabilities']
    assert 'pass_count' not in explicit['capabilities']


# R1.18: freeze the one-pass result against base 61b4071438b9 so a move from that
# head is visible. `test_one_declared_pass_matches_the_default_job` compares two
# compilations on the same head, so it cannot see one. The graph is byte-identical
# to base; the assembly gains exactly the two intended fields below.
_FROZEN_BASE_GRAPH = {
    '1': {'class_type': 'CLIPLoader',
          'inputs': {'clip_name': 'qwen3vl_32b_minimax_h3_int8_convrot.safetensors',
                     'device': 'default', 'type': 'minimax'}},
    '2': {'class_type': 'VAELoader',
          'inputs': {'vae_name': 'minimax_h3_video_vae_int8_convrot.safetensors'}},
    '3': {'class_type': 'VAELoader',
          'inputs': {'vae_name': 'minimax_h3_audio_vae_fp32.safetensors'}},
    '4': {'class_type': 'MiniMaxH3AudioVAECompatibility', 'inputs': {'audio_vae': ['3', 0]}},
    '5': {'class_type': 'ModelAttentionBackend',
          'inputs': {'attention': 'comfy kitchen attention', 'model': ['model', 0]}},
    '6': {'class_type': 'MiniMaxH3SigmaShift',
          'inputs': {'model': ['5', 0], 'shift_audio': 3.0, 'shift_video': 12.0}},
    '7': {'class_type': 'BasicGuider',
          'inputs': {'conditioning': ['target', 0], 'model': ['6', 0]}},
    '8': {'class_type': 'SamplerCustomAdvanced',
          'inputs': {'guider': ['7', 0], 'latent_image': ['target', 1], 'noise': ['noise', 0],
                     'sampler': ['sampler', 0], 'sigmas': ['schedule', 0]}},
    '9': {'class_type': 'VAEDecode', 'inputs': {'samples': ['8', 0], 'vae': ['2', 0]}},
    '10': {'class_type': 'VAEDecodeAudio', 'inputs': {'samples': ['8', 0], 'vae': ['4', 0]}},
    '11': {'class_type': 'VHS_VideoCombine',
           'inputs': {'audio': ['10', 0], 'crf': 19, 'filename_prefix': 'h3_av/generated',
                      'format': 'video/h264-mp4', 'frame_rate': 24, 'images': ['9', 0],
                      'loop_count': 0, 'pingpong': False, 'pix_fmt': 'yuv420p',
                      'save_metadata': False, 'save_output': True, 'trim_to_audio': False}},
    'model': {'class_type': 'UNETLoader',
              'inputs': {'unet_name': 'minimax_h3_ref2va_pruned_int8_convrot.safetensors',
                         'weight_dtype': 'default'}},
    'noise': {'class_type': 'RandomNoise', 'inputs': {'noise_seed': 123456789}},
    'reference_0': {'class_type': 'LoadImage', 'inputs': {'image': 'e241890768200c94-portrait.png'}},
    'sampler': {'class_type': 'KSamplerSelect', 'inputs': {'sampler_name': 'res_multistep'}},
    'schedule': {'class_type': 'BasicScheduler',
                 'inputs': {'denoise': 1.0, 'model': ['6', 0], 'scheduler': 'simple', 'steps': 8}},
    'target': {'class_type': 'MiniMaxH3ReferenceToVideo',
               'inputs': {'audio_vae': ['4', 0], 'clip': ['1', 0], 'height': 64, 'length': 39,
                          'prompt': 'A subject waves.', 'ref_image_size': 'match',
                          'ref_images.ref_image_0': ['reference_0', 0], 'vae': ['2', 0],
                          'width': 64}},
}
_FROZEN_BASE_ASSEMBLY = {
    'arrangement': 'native',
    'calls': [],
    'frame_map': list(range(39)),
    'lowerings': [],
    'mask_claims': [],
    'parameters': {},
    'receipt_labels': {
        'combination_status': 'untested',
        'cost': {'declared_evaluations_per_step': [0.0] * 8,
                 'measured_additional_evaluations': None},
        'testkit': None},
}
# The two fields `prepare_socket_assembly` now always adds (HP-3's media socket
# and HP-9b's composed clock), including for a one-pass job. They are intended;
# because the sealed manifest carries the assembly, the one-pass compilation
# digest moves from its base value. Recorded here, not treated as a regression.
_ONE_PASS_ASSEMBLY_ADDITIONS = {'canvas_frames': 24, 'media': []}


def test_one_pass_result_matches_the_frozen_base_graph_and_assembly(tmp_path):
    result, graph = _compile(tmp_path, None, name='compiled')
    assert graph == _FROZEN_BASE_GRAPH
    assembly = result['socket_assembly']
    assert {key: assembly[key] for key in _ONE_PASS_ASSEMBLY_ADDITIONS} == _ONE_PASS_ASSEMBLY_ADDITIONS
    assert {key: value for key, value in assembly.items()
            if key not in _ONE_PASS_ASSEMBLY_ADDITIONS} == _FROZEN_BASE_ASSEMBLY


def test_two_passes_sample_in_declared_order(tmp_path):
    result, graph = _compile(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}},
    ])
    samplers = [key for key, row in graph.items() if row['class_type'] == 'SamplerCustomAdvanced']
    assert len(samplers) == 2
    first, second = _sampler(graph, samplers[0]), _sampler(graph, samplers[1])
    assert first['inputs']['latent_image'] == ['target', 1]
    assert second['inputs']['latent_image'] == [samplers[0], 0]
    assert second['inputs']['guider'] == first['inputs']['guider']
    assert second['inputs']['noise'] == first['inputs']['noise'] == ['noise', 0]
    assert second['inputs']['sampler'] == first['inputs']['sampler'] == ['sampler', 0]
    assert second['inputs']['sigmas'] == first['inputs']['sigmas'] == ['schedule', 0]
    for klass in ('VAEDecode', 'VAEDecodeAudio'):
        decode = next(row for row in graph.values() if row['class_type'] == klass)
        assert decode['inputs']['samples'] == [samplers[1], 0]
    receipts = result['capabilities']['passes']
    assert result['capabilities']['pass_count'] == 2
    assert [row['id'] for row in receipts] == ['pass-1', 'pass-2']
    assert [row['sampler_node'] for row in receipts] == samplers
    assert receipts[1]['init'] == {'pass': 'pass-1', 'output': 'latent'}
    assert 'init_encoding' not in receipts[1]


def test_a_pass_no_later_pass_reads_is_refused_by_id(tmp_path):
    # R1.16: only the final pass is decoded, so pass-2 here is disconnected from the
    # graph's outputs and ComfyUI would never run it, yet it carried a sampler_node receipt.
    _refused(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'sampling': {'steps': 12}},
        {'id': 'pass-3', 'init': {'pass': 'pass-1', 'output': 'latent'}},
    ], "pass 'pass-2' is not read by any later pass")


def test_a_pass_read_only_by_an_action_is_refused_by_id(tmp_path):
    # An action reads a pass at run time but adds no graph edge, so pass-1 is still unread.
    _refused(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'actions': [{'id': 'jerk', 'action': 'fixture.jerk',
                                      'after': 'pass-1', 'emits': 'data'}]},
    ], "pass 'pass-1' is not read by any later pass")


def test_a_three_pass_chain_samples_in_order_and_every_sampler_reaches_an_output(tmp_path):
    result, graph = _compile(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}, 'sampling': {'steps': 12}},
        {'id': 'pass-3', 'init': {'pass': 'pass-2', 'output': 'latent'}},
    ])
    second, third = (_sampler(graph, key) for key in ('sample::pass-2', 'sample::pass-3'))
    assert second['inputs']['latent_image'] == ['8', 0]
    assert second['inputs']['sigmas'] == ['schedule::pass-2', 0]
    assert graph['schedule::pass-2']['class_type'] == 'BasicScheduler'
    assert graph['schedule::pass-2']['inputs']['steps'] == 12
    assert third['inputs']['latent_image'] == ['sample::pass-2', 0]
    assert third['inputs']['sigmas'] == ['schedule', 0]
    assert [row['sampler_node'] for row in result['capabilities']['passes']] == [
        '8', 'sample::pass-2', 'sample::pass-3']
    _assert_every_receipted_sampler_reaches_an_output(graph, result)


def test_explicit_pass_settings_override_and_shared_defaults_apply(tmp_path):
    result, graph = _compile(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'},
         'sampling': {'seed': 42, 'steps': 3, 'sampler': 'euler', 'scheduler': 'karras'}},
    ])
    assert graph['noise']['inputs'] == {'noise_seed': 123456789}
    assert graph['schedule']['inputs']['steps'] == 8
    assert graph['schedule']['inputs']['scheduler'] == 'simple'
    assert graph['noise::pass-2']['class_type'] == 'RandomNoise'
    assert graph['noise::pass-2']['inputs'] == {'noise_seed': 42}
    assert graph['schedule::pass-2']['inputs']['steps'] == 3
    assert graph['schedule::pass-2']['inputs']['scheduler'] == 'karras'
    assert graph['sampler::pass-2']['class_type'] == 'KSamplerSelect'
    assert graph['sampler::pass-2']['inputs'] == {'sampler_name': 'euler'}
    second = _sampler(graph, 'sample::pass-2')
    assert second['inputs']['noise'] == ['noise::pass-2', 0]
    assert second['inputs']['sigmas'] == ['schedule::pass-2', 0]
    assert second['inputs']['sampler'] == ['sampler::pass-2', 0]
    assert result['capabilities']['passes'][1]['overrides'] == ['seed', 'steps', 'sampler', 'scheduler']
    assert result['capabilities']['passes'][1]['sampling'] == {
        'seed': 42, 'steps': 3, 'sampler': 'euler', 'scheduler': 'karras'}


def test_provider_fills_apply_only_in_their_selected_pass(tmp_path, monkeypatch):
    model = _socket_provider('model', anchor='before_sample')
    wrap = _socket_provider('sampler_wrap')
    inputs = _providers(monkeypatch, model, wrap)
    result, graph = _compile(tmp_path, [
        {'id': 'pass-1', 'providers': ['fixture.model']},
        {'id': 'pass-2', 'providers': ['fixture.sampler_wrap'],
         'init': {'pass': 'pass-1', 'output': 'latent'}},
    ], provider_inputs=inputs)
    first, second = _sampler(graph, '8'), _sampler(graph, 'sample::pass-2')
    assert first['inputs']['sampler'] == ['sampler', 0]
    assert second['inputs']['sampler'] == ['socket_fixture_sampler__wrap_apply::pass-2', 0]
    assert graph['socket_fixture_sampler__wrap_apply::pass-2']['inputs']['sampler_in'] == ['sampler', 0]
    assert graph['socket_fixture_model_apply::pass-1']['inputs']['model_in'] == ['6', 0]
    assert graph['schedule::pass-1']['inputs']['model'] == ['socket_fixture_model_apply::pass-1', 0]
    assert graph['guider::pass-1']['inputs']['model'] == ['socket_fixture_model_apply::pass-1', 0]
    assert first['inputs']['sigmas'] == ['schedule::pass-1', 0]
    assert first['inputs']['guider'] == ['guider::pass-1', 0]
    assert graph['schedule']['inputs']['model'] == ['6', 0]
    assert second['inputs']['sigmas'] == ['schedule', 0]
    assert second['inputs']['guider'] == ['7', 0]
    assert not any(row['class_type'] == 'BasicScheduler' and row['inputs']['model'][0].startswith(
        'socket_fixture_model_apply::pass-2') for row in graph.values())
    calls = {row['node_id'] for row in result['socket_assembly']['calls']}
    assert calls == {'socket_fixture_model_apply::pass-1',
                     'socket_fixture_sampler__wrap_apply::pass-2'}
    assert [row['providers'] for row in result['capabilities']['passes']] == [
        ['fixture.model'], ['fixture.sampler_wrap']]


def test_decoded_init_encoding_is_structural_only(tmp_path):
    result, graph = _compile(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'}},
    ])
    encode = graph['init_encode::pass-2']
    assert encode['class_type'] == 'H3V2VGranularFractionalDenoise'
    assert graph['init_decoded::pass-2']['class_type'] == 'VAEDecode'
    assert graph['init_decoded::pass-2']['inputs']['samples'] == ['8', 0]
    assert graph['init_audio::pass-2']['class_type'] == 'VAEDecodeAudio'
    assert graph['init_audio::pass-2']['inputs']['samples'] == ['8', 0]
    assert encode['inputs']['source_frames'] == ['init_decoded::pass-2', 0]
    assert encode['inputs']['source_audio'] == ['init_audio::pass-2', 0]
    assert encode['inputs']['latent'] == ['target', 1]
    assert (encode['inputs']['global_strength'], encode['inputs']['inside_strength'],
            encode['inputs']['outside_strength'], encode['inputs']['audio_strength']) == (
                0.9995, 1, 0, 1)
    assert encode['inputs']['source_mask'] == ['12', 0]
    assert graph['12']['class_type'] == 'SolidMask'
    assert graph['12']['inputs'] == {'value': 1.0, 'width': 64, 'height': 64}
    assert _sampler(graph, 'sample::pass-2')['inputs']['latent_image'] == ['init_encode::pass-2', 0]
    receipt = result['capabilities']['passes'][1]
    assert receipt['init'] == {'pass': 'pass-1', 'output': 'decoded'}
    assert receipt['init_encoding'] == {'node': 'H3V2VGranularFractionalDenoise',
                                       'status': 'structure_only'}
    assert 'init_encoding' not in result['capabilities']['passes'][0]


def _refused(tmp_path, passes, match, provider_inputs=None):
    job, bindings = _prepared_job(tmp_path, passes=passes, provider_inputs=provider_inputs)
    destination = tmp_path / 'compiled'
    with pytest.raises((CompilationError, ValueError), match=match):
        compile_job(job, bindings, destination)
    assert not destination.exists()


def test_forward_and_self_init_are_refused_before_any_artifact(tmp_path):
    _refused(tmp_path, [
        {'id': 'pass-1', 'init': {'pass': 'pass-2', 'output': 'latent'}},
        {'id': 'pass-2'},
    ], 'forward init reference')
    _refused(tmp_path, [
        {'id': 'pass-1', 'init': {'pass': 'pass-1', 'output': 'latent'}},
        {'id': 'pass-2'},
    ], "reads 'pass-1'")


def test_cyclic_init_is_refused(tmp_path):
    _refused(tmp_path, [
        {'id': 'pass-1', 'init': {'pass': 'pass-2', 'output': 'latent'}},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}},
    ], 'cyclic')


def test_unknown_init_pass_is_refused(tmp_path):
    _refused(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'init': {'pass': 'nope', 'output': 'latent'}},
    ], 'reads unknown pass')


def test_duplicate_pass_id_is_refused(tmp_path):
    _refused(tmp_path, [{'id': 'pass-1'}, {'id': 'pass-1'}], 'Duplicate pass id')


def test_unsupported_sampling_override_is_refused(tmp_path):
    _refused(tmp_path, [{'id': 'pass-1'}, {'id': 'pass-2', 'sampling': {'model': 'other'}}],
             'may set only')


def test_invalid_init_output_is_refused(tmp_path):
    _refused(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'frames'}},
    ], 'latent or decoded')


def test_sampler_phase_provider_named_by_no_pass_is_refused(tmp_path, monkeypatch):
    inputs = _providers(monkeypatch, _socket_provider('model', anchor='before_sample'))
    _refused(tmp_path, [{'id': 'pass-1'},
                        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}}],
             'no pass names it', provider_inputs=inputs)


def test_pass_naming_provider_with_nothing_to_select_is_refused(tmp_path, monkeypatch):
    inputs = _providers(monkeypatch, _socket_provider('conditioning'))
    _refused(tmp_path, [
        {'id': 'pass-1', 'providers': ['fixture.absent']},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}},
    ], 'declares no pass-scoped fill or media transform', provider_inputs=inputs)


def test_pass_naming_a_fill_built_into_the_job_graph_is_refused(tmp_path, monkeypatch):
    inputs = _providers(monkeypatch, _socket_provider('model', anchor='after_adapters'))
    _refused(tmp_path, [
        {'id': 'pass-1', 'providers': ['fixture.model']},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}},
    ], "model lowering 'apply' at after_adapters is built once into the job's graph", provider_inputs=inputs)


def test_conditioning_fill_named_by_one_pass_never_reaches_another(tmp_path, monkeypatch):
    fill = _socket_provider('conditioning')
    result, graph = _compile(tmp_path, [
        {'id': 'pass-1', 'providers': [fill.id]},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}},
    ], provider_inputs=_providers(monkeypatch, fill))
    applied = 'socket_fixture_conditioning_apply::pass-1'
    first, second = _sampler(graph, '8'), _sampler(graph, 'sample::pass-2')
    assert graph['guider::pass-1']['inputs']['conditioning'] == [applied, 0]
    assert first['inputs']['guider'] == ['guider::pass-1', 0]
    # pass 2 keeps the job's own guider, whose conditioning is the unfilled job conditioning
    assert second['inputs']['guider'] == ['7', 0]
    assert graph['7']['inputs']['conditioning'] == graph[applied]['inputs']['conditioning_in']
    assert [key for key in graph if key.startswith('socket_fixture_conditioning_apply')] == [applied]
    assert {row['node_id'] for row in result['socket_assembly']['calls']} == {applied}
    assert result['socket_assembly']['shared_providers'] == []


def test_conditioning_fill_named_by_the_second_pass_leaves_the_first_alone(tmp_path, monkeypatch):
    fill = _socket_provider('conditioning')
    _, graph = _compile(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}, 'providers': [fill.id]},
    ], provider_inputs=_providers(monkeypatch, fill))
    assert _sampler(graph, '8')['inputs']['guider'] == ['7', 0]
    assert graph['7']['inputs']['conditioning'] != ['socket_fixture_conditioning_apply::pass-2', 0]
    assert _sampler(graph, 'sample::pass-2')['inputs']['guider'] == ['guider::pass-2', 0]
    assert graph['guider::pass-2']['inputs']['conditioning'] == ['socket_fixture_conditioning_apply::pass-2', 0]


def test_model_fill_after_the_shift_applies_only_in_its_named_pass(tmp_path, monkeypatch):
    model = _socket_provider('model')  # anchored after the sigma shift
    _, graph = _compile(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}, 'providers': [model.id]},
    ], provider_inputs=_providers(monkeypatch, model))
    assert graph['7']['inputs']['model'] == ['6', 0]
    assert graph['guider::pass-2']['inputs']['model'] == ['socket_fixture_model_apply::pass-2', 0]
    assert graph['socket_fixture_model_apply::pass-2']['inputs']['model_in'] == ['6', 0]


def test_provider_no_pass_names_is_reported_shared_not_inherited_silently(tmp_path, monkeypatch):
    fill = _socket_provider('conditioning')
    result, graph = _compile(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}},
    ], provider_inputs=_providers(monkeypatch, fill))
    assert result['socket_assembly']['shared_providers'] == ['fixture.conditioning']
    # the one job-wide guider both passes read carries the fill, and no pass applies it again
    assert graph['7']['inputs']['conditioning'] == ['socket_fixture_conditioning_apply', 0]
    assert _sampler(graph, 'sample::pass-2')['inputs']['guider'] == ['7', 0]
    assert result['capabilities']['passes'][0]['providers'] == []


def test_timed_guide_refuses_a_conditioning_fill_a_pass_names(tmp_path, monkeypatch):
    from tests.packs.h3_av.test_hp_7 import _compile_guided

    fill = _socket_provider('conditioning')
    with pytest.raises(CompilationError, match="timed guide 'cue' is chained into the job conditioning"):
        _compile_guided(tmp_path, [{'id': 'pass-1', 'providers': [fill.id]},
                                   {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}}],
                        _providers(monkeypatch, fill))


def test_loop_provider_is_refused_with_multiple_passes(tmp_path, monkeypatch):
    inputs = _providers(monkeypatch, _socket_provider('loop'))
    _refused(tmp_path, [{'id': 'pass-1'},
                        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}}],
             'loop', provider_inputs=inputs)


def test_a_bare_one_pass_record_resolves_to_the_shared_defaults():
    shared = {'seed': 7, 'steps': 8, 'sampler': 'res_multistep', 'scheduler': 'simple'}
    for records in ([{'id': 'pass-1'}], [{'id': 'only', 'sampling': {}}]):
        passes = resolve_declared_passes(records, shared)
        assert len(passes) == 1
        assert passes[0].init is None
        assert passes[0].sampling == shared
        assert passes[0].overrides == ()
        assert passes[0].providers == ()
        assert not declares_pass_graph(passes)
    assert resolve_declared_passes([], shared)[0].id == 'pass-1'
    assert resolve_declared_passes([{'id': 'only'}], shared)[0].id == 'only'


def test_one_pass_record_applies_its_overrides_or_is_refused():
    shared = {'seed': 7, 'steps': 8, 'sampler': 'res_multistep', 'scheduler': 'simple'}
    budget = {'max_frames': 100, 'max_model_calls': 100}
    only, = resolve_declared_passes([{'id': 'only', 'sampling': {'seed': 9}, 'denoise': {'start': 0.5},
                                      'budget': budget, 'providers': ['fixture.model']}], shared)
    assert only.sampling == {**shared, 'seed': 9}
    assert only.overrides == ('seed',)
    assert only.denoise == {'start': 0.5} and only.budget == budget and only.providers == ('fixture.model',)
    assert declares_pass_graph((only,))
    for record, code in (({'id': 'only', 'unsupported': 1}, 'pass_record'),
                         ({'id': 'only', 'sampling': {'model': 'other'}}, 'pass_sampling'),
                         ({'id': 'only', 'denoise': {'start': 7}}, 'pass_denoise'),
                         ({'id': 'only', 'budget': {'max_frames': 1}}, 'pass_budget'),
                         ({'id': ' '}, 'pass_id'), ({}, 'pass_id'),
                         ({'id': 'only', 'init': {'pass': 'only', 'output': 'latent'}}, 'pass_init_order')):
        with pytest.raises(H3SpecError) as caught:
            resolve_declared_passes([record], shared)
        assert caught.value.code == f'h3.spec.{code}'


def test_one_pass_with_seed_denoise_and_budget_compiles_with_all_three_applied_and_shown(tmp_path):
    budget = {'max_frames': 100, 'max_model_calls': 100}
    result, graph = _compile(tmp_path, [{'id': 'only', 'sampling': {'seed': 7}, 'denoise': {'start': 0.5},
                                         'budget': budget}])
    sampler, = (row for row in graph.values() if row['class_type'] == 'SamplerCustomAdvanced')
    assert graph[sampler['inputs']['noise'][0]]['inputs'] == {'noise_seed': 7}
    assert graph[sampler['inputs']['sigmas'][0]]['inputs']['denoise'] == 0.5
    assert graph['noise']['inputs'] == {'noise_seed': 123456789}  # the shared seed is not the one sampled
    receipt, = result['capabilities']['passes']
    assert result['capabilities']['pass_count'] == 1
    assert receipt['id'] == 'only' and receipt['overrides'] == ['seed'] and receipt['sampling']['seed'] == 7
    assert receipt['denoise'] == {'start': 0.5}
    assert receipt['budget'] == budget
    consent = result['capabilities']['budget']
    assert consent['passes'][0]['ceiling'] == budget
    assert consent['consent']['ceilings'] == {'only': budget}


def test_one_pass_over_its_budget_or_with_an_unknown_field_is_refused_before_any_artifact(tmp_path):
    _refused(tmp_path / 'ceiling', [{'id': 'only', 'budget': {'max_frames': 1, 'max_model_calls': 100}}],
             'exceed the consented ceiling')
    _refused(tmp_path / 'unknown', [{'id': 'only', 'unsupported': 1}], 'unsupported fields')


def test_later_pass_overrides_shadow_shared_settings():
    shared = {'seed': 7, 'steps': 8, 'sampler': 'res_multistep', 'scheduler': 'simple'}
    passes = resolve_declared_passes([
        {'id': 'pass-1'},
        {'id': 'pass-2', 'sampling': {'steps': 12, 'seed': 9}},
    ], shared)
    assert passes[0].sampling == shared
    assert passes[1].sampling == {**shared, 'steps': 12, 'seed': 9}
    assert passes[1].overrides == ('seed', 'steps')
    assert passes[1].record() == {
        'id': 'pass-2', 'init': None, 'sampling': {**shared, 'steps': 12, 'seed': 9},
        'overrides': ['seed', 'steps'], 'providers': []}


@pytest.mark.parametrize('records,kind', [
    ([{'id': 'pass-1', 'init': {'pass': 'pass-2', 'output': 'latent'}}, {'id': 'pass-2'}], 'forward'),
    ([{'id': 'pass-1', 'init': {'pass': 'pass-2', 'output': 'latent'}},
      {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}}], 'cyclic'),
])
def test_resolver_refuses_broken_init_order(records, kind):
    with pytest.raises(H3SpecError) as caught:
        resolve_declared_passes(records, {'steps': 8})
    assert caught.value.code == 'h3.spec.pass_init_order'
    assert kind in str(caught.value)


def test_plan_and_resolved_job_view_report_the_declared_list_only(tmp_path):
    from astrid.packs.h3_av.shared.compile import compile_preparation
    from astrid.packs.h3_av.shared.planner import _declared_pass_view
    from astrid.packs.h3_av.shared.stages import _resolved_job_view, stable_digest

    tmp_path.mkdir(parents=True, exist_ok=True)
    portrait = tmp_path / 'portrait.png'
    Image.new('RGB', (64, 64), 'teal').save(portrait)
    prepared = prepare_request(normalize_request({
        'version': 2, 'duration': 1, 'prompt': 'A subject waves.',
        'output': {'size': [64, 64]},
        'media': [{'id': 'portrait', 'asset': 'portrait', 'role': 'reference', 'modality': 'image'}],
        'settings': {'turbo': {'enabled': False}},
    }), asset_map={'portrait': str(portrait)})
    assert _declared_pass_view(prepared) == []
    declared = [{'id': 'pass-1'}, {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'},
                                    'sampling': {'steps': 4}}]
    prepared['job']['passes'] = declared
    _admit_fixture(prepared, None)
    prepared['job_digest'] = stable_digest({key: prepared[key] for key in (
        'job', 'occurrence_bindings', 'measurements', 'intent', 'intent_digest')})
    view = _declared_pass_view(prepared)
    assert [row['id'] for row in view] == ['pass-1', 'pass-2']
    assert view[1]['init'] == {'pass': 'pass-1', 'output': 'latent'}
    assert view[1]['sampling']['steps'] == 4 and view[0]['sampling']['steps'] == 8
    compiled = compile_preparation(prepared, out_dir=tmp_path / 'compiled')
    resolved = _resolved_job_view(prepared, {**compiled, 'capabilities': compiled['capabilities']})
    assert [row['id'] for row in resolved['passes']] == ['pass-1', 'pass-2']
    assert resolved['job']['passes'] == declared
    # A broken list leaves the plan on its derived view; compilation reports the refusal.
    prepared['job']['passes'] = [{'id': 'pass-1', 'init': {'pass': 'pass-2', 'output': 'latent'}}, {'id': 'pass-2'}]
    assert _declared_pass_view(prepared) == []


_TWO_PASSES = [{'id': 'pass-1'}, {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'}}]


def _continuation_job(tmp_path):
    from tests.packs.h3_av.test_native_v2_contract import _av
    source = tmp_path / 'source.mkv'
    _av(source, frames=120, color='blue', frequency=440)
    prepared = prepare_request(normalize_request({'version': 2, 'duration': 6,
        'prompt': 'Continue the action.', 'media': [{'id': 'prefix', 'asset': 'source',
            'role': 'timeline', 'modality': 'video', 'at': {'frame': 0}, 'range': [0, 5]}]}),
        asset_map={'source': str(source)})
    prepared['job']['passes'] = _TWO_PASSES
    return _admit_fixture(prepared, None)


def _bridge_job(tmp_path):
    from tests.packs.h3_av.test_native_v2_contract import _bridge_prepared_fixture
    prepared = _bridge_prepared_fixture(tmp_path)[0]
    prepared['job']['passes'] = _TWO_PASSES
    return _admit_fixture(prepared, None)


@pytest.mark.parametrize('build,kind', [(_continuation_job, 'continuation'), (_bridge_job, 'bridge')])
def test_multi_pass_continuation_and_bridge_are_refused_before_any_artifact(tmp_path, build, kind):
    job, bindings = build(tmp_path)
    destination = tmp_path / 'compiled'
    with pytest.raises(CompilationError, match=f'{kind} jobs take one pass'):
        compile_job(job, bindings, destination)
    assert not destination.exists()
