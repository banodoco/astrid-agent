"""U6b review controls: stream ownership, effective masks and provider semantics."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
import struct
import subprocess
import zipfile

import pytest

from astrid.packs.h3_av.shared.compile import CompilationError, compile_job
from astrid.packs.h3_av.shared.contributions import assemble_snapshot, thaw
from astrid.packs.h3_av.shared.generation import (
    LIMITS, describe_capabilities, describe_intent_index,
)
from astrid.packs.h3_av.shared.stages import _sealed_plan
from tests.packs.h3_av.test_native_masked_edit import _prepare
from tests.packs.h3_av.test_provider_contributions import fixture
from tests.packs.h3_av.test_socket_assembly import (
    _admit_fixture, _api, _class_id, _mask_provider, _mask_values,
    _prepared, _socket_inputs, _socket_provider,
)


def _timeline(tmp_path, *, audio_edits=(), video_strength=1, extra_media=()):
    return _prepare({
        'version': 2, 'duration': 1, 'prompt': 'Exercise independent stream permissions.',
        'output': {'size': [64, 64]}, 'settings': {'turbo': {'enabled': False}},
        'media': [{'id': 'source', 'asset': 'source', 'role': 'timeline',
                   'modality': 'video', 'at': {'frame': 0}, 'range': [0, 1],
                   'edit': [{'stream': 'video', 'during': [0, 1],
                             'mask': {'full_frame': True}, 'strength': video_strength},
                            *audio_edits]}, *extra_media],
    }, tmp_path)


def _audio_provider():
    provider = _socket_provider('conditioning')
    fields = thaw(provider.fields)
    fields['parameters_schema']['properties']['at'] = {
        'oneOf': [{'type': 'number'}, {'type': 'object'}]}
    fields['clocks']['at'] = {
        'clock': 'audio_time', 'kept_policy': 'refuse', 'unsampled_policy': 'refuse'}
    return replace(provider, fields=fields)


@pytest.mark.parametrize('video_strength,audio_range,position,allowed_sample', [
    (1, None, 0.5, None),
    (0, [0, 1], 0.5, 24000),
    (1, ['24017/48000', 1], {'sample': 24016}, None),
    (1, ['24017/48000', 1], {'sample': 24017}, 24017),
    (1, ['24017/48000', '24018/48000'], {'sample': 24018}, None),
], ids=['audio-kept-picture-released', 'audio-released-picture-kept',
        'same-frame-kept-sample', 'same-frame-released-sample', 'half-open-end-kept'])
def test_audio_clock_uses_exact_pcm_ownership_through_compile(
        tmp_path, monkeypatch, video_strength, audio_range, position, allowed_sample):
    provider = _audio_provider()
    injected = replace(_socket_inputs(monkeypatch, provider),
                       parameters={provider.id: {'at': position}})
    prepared = _timeline(tmp_path, video_strength=video_strength,
        audio_edits=[] if audio_range is None else [{'stream': 'audio', 'during': audio_range}])
    job, bindings = _admit_fixture(prepared, injected)
    assert [(row['interval'], row['clock']) for row in job['placed']
            if row['stream'] == 'audio'] == [([0, 48000], 48000)]
    destination = tmp_path / 'compiled'
    if allowed_sample is None:
        sample = 24000 if position == 0.5 else position['sample']
        with pytest.raises(CompilationError, match=rf'fixture.conditioning.*audio sample {sample}.*kept'):
            compile_job(job, bindings, destination)
        assert not destination.exists()
    else:
        result = compile_job(job, bindings, destination)
        graph = _api(result)
        assert result['socket_assembly']['parameters'][provider.id]['at'] == allowed_sample
        assert graph['socket_fixture_conditioning_apply']['inputs']['at'] == allowed_sample
        assert result['socket_assembly']['calls'][0]['inputs']['at'] == allowed_sample
        if video_strength == 0:
            assert graph['masked_edit']['inputs']['inside_strength'] == 0


def _decode_managed_audio_mask(compilation, tmp_path):
    row = next(row for row in compilation['managed_assets']['manifest']['assets']
               if row['binding'] == 'audio_time_mask')
    member = row['member']
    assert Path(member).name == compilation['workflow_inputs']['audio_time_mask']
    path = tmp_path / 'decoded-input-mask.mkv'
    with zipfile.ZipFile(compilation['managed_assets']['path']) as archive:
        path.write_bytes(archive.read(member))
    pixels = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(path),
                             '-pix_fmt', 'rgba64le', '-f', 'rawvideo', '-'],
                            check=True, capture_output=True).stdout
    assert len(pixels) % (8 * 8 * 8) == 0
    frames = []
    for start in range(0, len(pixels), 512):
        red = [struct.unpack_from('<H', pixels, start + index * 8)[0] for index in range(64)]
        assert len(set(red)) == 1
        frames.append(red[0] / 65535)
    return frames


def _linear_audio_ticks(frame_values, ticks):
    # Independent rational coordinates for the pinned node's align_corners=False
    # interpolation. The input values come from the emitted graph and its ZIP.
    result = []
    for tick in range(ticks):
        position = max(Fraction(0), min(Fraction(len(frame_values) - 1),
            Fraction((2 * tick + 1) * len(frame_values), 2 * ticks) - Fraction(1, 2)))
        left = position.numerator // position.denominator
        right = min(left + 1, len(frame_values) - 1)
        weight = position - left
        result.append(float(frame_values[left] * (1 - weight) + frame_values[right] * weight))
    return result


@pytest.mark.parametrize('partial_fixed', [False, True], ids=['full-grant', 'partial-fixed-padding'])
def test_effective_audio_ticks_match_emitted_provider_mask(tmp_path, monkeypatch, partial_fixed):
    if partial_fixed:
        edits = [
            {'stream': 'audio', 'during': ['8001/48000', '9999/48000']},
            {'stream': 'audio', 'during': ['10000/48000', '12000/48000'], 'guides': ['fixed']},
            {'stream': 'audio', 'during': ['12001/48000', '13999/48000']},
        ]
        extra = [{'id': 'fixed', 'asset': 'fixed', 'role': 'reference',
                  'modality': 'audio', 'range': [0, '2000/48000']}]
    else:
        edits, extra = [{'stream': 'audio', 'during': [0, 1]}], []
    prepared = _timeline(tmp_path, audio_edits=edits, extra_media=extra)
    job, bindings = _admit_fixture(prepared, _socket_inputs(monkeypatch, _mask_provider()))
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    writer = graph['audio_time_mask_apply']
    assert writer['class_type'] == 'MiniMaxH3SetAVNoiseMask'
    assert writer['inputs']['audio_mask'] == ['socket_mask_audio_restrict', 0]
    restriction = graph['socket_mask_audio_restrict']
    assert restriction['class_type'] == 'MaskComposite'
    assert restriction['inputs']['operation'] == 'multiply'
    assert restriction['inputs']['destination'] == ['socket_mask_audio', 0]
    assert graph[restriction['inputs']['source'][0]]['class_type'] == 'CropMask'
    sampler = graph[_class_id(graph, 'SamplerCustomAdvanced')]
    assert sampler['inputs']['latent_image'] == ['audio_time_mask_apply', 0]

    source_frames = _decode_managed_audio_mask(result, tmp_path)
    factors = _mask_values(graph, 'socket_mask_audio')
    assert len(source_frames) == len(factors) == 39
    assert factors == [1] * 4 + [0.75] * 3 + [1] * 32
    evidence = result['capabilities']['audio_time_mask']
    assert evidence['decoded_frame_values'] == source_frames
    assert source_frames[24:] == [0] * 15
    assert evidence['padding'] == 'keep'
    if partial_fixed:
        assert evidence['requested_frame_values'][4:7] == [1998 / 2000, 0, 1998 / 2000]
        assert source_frames[4:7] == [round(1998 / 2000 * 65535) / 65535, 0,
                                     round(1998 / 2000 * 65535) / 65535]
        assert {'samples': [10000, 12000], 'source': 'fixed'} in result['capabilities']['expected_delivered_audio_spans']
    else:
        assert source_frames[:24] == [1] * 24

    effective_frames = [source * factor for source, factor in zip(source_frames, factors, strict=True)]
    expected = _linear_audio_ticks(effective_frames, 65)
    assert evidence['resampled_40hz'] == pytest.approx(expected, abs=1e-7)
    assert evidence['source_resampled_40hz'] == pytest.approx(_linear_audio_ticks(source_frames, 65))
    assert evidence['provider_frame_multipliers'] == factors
    assert evidence['effective_frame_values'] == effective_frames
    if not partial_fixed:
        assert expected[6:12] == pytest.approx([0.9, 0.75, 0.75, 0.75, 0.75, 0.85])
        assert evidence['resampled_40hz'][8] == 0.75
        assert expected[39:41] == pytest.approx([0.8, 0.2])
    assert expected[41:] == [0] * 24
    plan = _sealed_plan(result)
    published = plan['reference_view']['audio']
    assert published['effective_40hz_mask']['values'] == pytest.approx(expected, abs=1e-7)
    assert published['decoded_frame_mask'] == source_frames


def test_native_audio_mask_without_provider_retains_source_evidence(tmp_path):
    prepared = _timeline(tmp_path, audio_edits=[{'stream': 'audio', 'during': [0, 1]}])
    job, bindings = _admit_fixture(prepared, None)
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    source_frames = _decode_managed_audio_mask(result, tmp_path)
    evidence = result['capabilities']['audio_time_mask']
    assert source_frames == [1] * 24 + [0] * 15
    assert evidence['decoded_frame_values'] == source_frames
    assert evidence['resampled_40hz'] == pytest.approx(_linear_audio_ticks(source_frames, 65))
    assert not any(key.startswith('socket_mask_') for key in graph)
    assert 'provider_frame_multipliers' not in evidence


@pytest.mark.parametrize('case', ['missing-loop', 'partial-multisocket'])
def test_selected_executable_socket_requires_its_lowering(tmp_path, monkeypatch, case):
    provider = _socket_provider('loop' if case == 'missing-loop' else 'model')
    fields = thaw(provider.fields)
    if case == 'missing-loop':
        fields.pop('lowerings')
        fields.update(nodes=[], ports={})
        fields['footprint']['node_classes'] = []
        fields['loop'] = {'length': 1, 'time_map': [0], 'arrangement': 'native'}
        missing = 'loop'
    else:
        fields['sockets'].append('sampler_wrap')
        missing = 'sampler_wrap'
    provider = replace(provider, fields=fields)
    job, bindings = _prepared(tmp_path, provider_inputs=_socket_inputs(monkeypatch, provider))
    # Older metadata remains admissible; executable selection is the boundary.
    assert provider.id in job['contribution_snapshot']['document']['selected']
    destination = tmp_path / 'refused'
    with pytest.raises(CompilationError, match=rf'{provider.id}.*{missing}.*lowering'):
        compile_job(job, bindings, destination)
    assert not destination.exists()


def test_unselected_metadata_only_loop_remains_discoverable(tmp_path, monkeypatch):
    provider = _socket_provider('loop')
    fields = thaw(provider.fields)
    fields.pop('lowerings')
    fields['loop'] = {'length': 1, 'time_map': [0], 'arrangement': 'legacy-description'}
    provider = replace(provider, fields=fields)
    injected = replace(_socket_inputs(monkeypatch, provider), selected=())
    job, bindings = _prepared(tmp_path, provider_inputs=injected)
    document = job['contribution_snapshot']['document']
    assert provider.id in {row['id'] for row in document['providers']}
    assert provider.id not in document['selected']
    result = compile_job(job, bindings, tmp_path / 'compiled')
    assert result['socket_assembly']['calls'] == []
    assert _class_id(_api(result), 'SamplerCustomAdvanced')


def test_selected_action_only_provider_needs_no_graph_lowering(tmp_path, monkeypatch):
    provider = _socket_provider('model')
    fields = thaw(provider.fields)
    fields.update(sockets=['actions'], lowerings=[], nodes=[], ports={},
                  actions=['fixture.make_palette'])
    fields['footprint']['node_classes'] = []
    provider = replace(provider, fields=fields)
    injected = replace(_socket_inputs(monkeypatch, provider),
                       admitted_actions=('fixture.make_palette',))
    job, bindings = _prepared(tmp_path, provider_inputs=injected)
    result = compile_job(job, bindings, tmp_path / 'compiled')
    assert provider.id in job['contribution_snapshot']['document']['selected']
    assert provider.id in {row['id'] for row in result['providers']}
    assert result['socket_assembly']['calls'] == []
    assert _class_id(_api(result), 'SamplerCustomAdvanced')


def test_implemented_loop_still_replaces_sampler_and_feeds_decoders(tmp_path, monkeypatch):
    provider = _socket_provider('loop')
    job, bindings = _prepared(tmp_path, provider_inputs=_socket_inputs(monkeypatch, provider))
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    ident = _class_id(graph, 'FixtureLoop')
    assert graph[ident]['inputs']['length_in'] == 39
    assert graph[_class_id(graph, 'VAEDecode')]['inputs']['samples'] == [ident, 0]
    assert graph[_class_id(graph, 'VAEDecodeAudio')]['inputs']['samples'] == [ident, 0]
    assert not any(row['class_type'] == 'SamplerCustomAdvanced' for row in graph.values())


def _default_provider(kind, default):
    provider = _socket_provider('model')
    fields = thaw(provider.fields)
    properties = {'mix': {'type': 'number', 'minimum': 0, 'maximum': 1, 'default': default}}
    schema = {'type': 'object', 'additionalProperties': False, 'properties': properties}
    if kind == 'cross-property':
        properties['mode'] = {'type': 'string', 'enum': ['restricted', 'open'], 'default': 'restricted'}
        schema['if'] = {'properties': {'mode': {'const': 'restricted'}}, 'required': ['mode']}
        schema['then'] = {'properties': {'mix': {'maximum': 0.5}}}
    fields.update(parameters_schema=schema, clocks={})
    fields['lowerings'][0]['inputs']['amount'] = {'parameter': 'mix'}
    return replace(provider, fields=fields)


@pytest.mark.parametrize('kind,invalid', [('numeric', 2), ('cross-property', 0.75)])
@pytest.mark.parametrize('explicit', [False, True], ids=['omitted', 'supplied'])
def test_invalid_effective_defaults_and_explicit_values_refuse_before_emission(
        tmp_path, monkeypatch, kind, invalid, explicit):
    provider = _default_provider(kind, invalid)
    parameters = {'mix': invalid} if explicit else {}
    if explicit and kind == 'cross-property':
        parameters['mode'] = 'restricted'
    injected = replace(_socket_inputs(monkeypatch, provider), parameters={provider.id: parameters})
    destination = tmp_path / 'refused'
    with pytest.raises(ValueError, match=r'fixture.model and job parameters'):
        job, bindings = _prepared(tmp_path, provider_inputs=injected)
        compile_job(job, bindings, destination)
    assert not destination.exists()


@pytest.mark.parametrize('kind', ['numeric', 'cross-property'])
@pytest.mark.parametrize('explicit', [False, True], ids=['omitted', 'supplied'])
def test_valid_effective_defaults_reach_graph_without_mutating_snapshot(
        tmp_path, monkeypatch, kind, explicit):
    provider = _default_provider(kind, 0.25)
    parameters = {'mix': 0.375} if explicit else {}
    if explicit and kind == 'cross-property':
        parameters['mode'] = 'restricted'
    original_parameters = deepcopy(parameters)
    original_fields = thaw(provider.fields)
    injected = replace(_socket_inputs(monkeypatch, provider), parameters={provider.id: parameters})
    job, bindings = _prepared(tmp_path, provider_inputs=injected)
    snapshot_before = deepcopy(job['contribution_snapshot'])
    assert snapshot_before['document']['job_facts']['parameters'][provider.id] == original_parameters
    result = compile_job(job, bindings, tmp_path / 'compiled')
    expected = 0.375 if explicit else 0.25
    assert _api(result)['socket_fixture_model_apply']['inputs']['amount'] == expected
    assert result['socket_assembly']['parameters'][provider.id]['mix'] == expected
    assert parameters == original_parameters
    assert thaw(provider.fields) == original_fields
    assert job['contribution_snapshot'] == snapshot_before


def test_h3_owned_declared_provider_keeps_authored_intent_section():
    external = fixture()
    external_fields = thaw(external.fields)
    external_fields['intent']['line'] = 'Steer appearance, motion or sound'
    external = replace(external, fields=external_fields)
    owned_fields = deepcopy(external_fields)
    owned_fields['capabilities'] = {'h3_av.palette_look': owned_fields['capabilities']['fixture.tint']}
    owned_fields['actions'] = []
    owned_fields['skill_section'] = 'docs/palette.md#authored-look'
    owned_fields['templates'] = ['h3:palette-look']
    owned = replace(external, id='h3_av.palette_look',
                    provenance={**thaw(external.provenance), 'pack': 'h3_av'}, fields=owned_fields)
    snapshot = assemble_snapshot(LIMITS, [owned, external], admitted_actions=['fixture.palette'])
    before = snapshot.as_dict()
    capabilities = describe_capabilities(snapshot)
    group = next(row for row in describe_intent_index(snapshot)
                 if row['intent'] == 'Steer appearance, motion or sound')
    indexed = {item['id']: item for item in group['contributions']}
    assert set(indexed) == {'h3_av.reference', 'h3_av.guide', 'h3_av.palette_look', 'fixture.tint'}
    assert indexed['h3_av.reference']['skill_section'] == 'docs/SKILL.md#time-regions-and-kinds'
    assert indexed[owned.id]['skill_section'] == 'docs/palette.md#authored-look'
    assert indexed[owned.id]['templates'] == ['h3:palette-look']
    assert indexed[external.id]['skill_section'] == external_fields['skill_section']
    assert indexed[external.id]['templates'] == external_fields['templates']
    assert snapshot.as_dict() == before
    assert describe_capabilities(snapshot) == capabilities


@pytest.mark.parametrize('span,sample,fixed,kept_policy,refused', [
    ([0, 48000], 24000, True, 'refuse', True),
    ([24017, 24018], 24017, True, 'refuse', True),
    ([24017, 24018], 24016, True, 'refuse', True),
    ([24017, 24018], 24018, True, 'refuse', True),
    ([24017, 24018], 24017, False, 'refuse', False),
    ([24017, 24018], 24017, True, 'allow', False),
], ids=['full-fixed-refused', 'single-fixed-refused', 'before-fixed-source-refused',
        'after-fixed-source-refused', 'ordinary-generated-allowed', 'fixed-explicit-allow'])
def test_audio_clock_counts_fixed_pcm_owners_through_compile(
        tmp_path, monkeypatch, span, sample, fixed, kept_policy, refused):
    import wave

    replacement = tmp_path / 'replacement-input.wav'
    fixed_frame = struct.pack('<hh', 8192, -16384)
    with wave.open(str(replacement), 'wb') as audio:
        audio.setnchannels(2)
        audio.setsampwidth(2)
        audio.setframerate(48000)
        audio.writeframes(fixed_frame * 48000)
    audio_edit = {'stream': 'audio', 'during': [f'{value}/48000' for value in span]}
    if fixed:
        audio_edit['guides'] = ['fixed']
    prepared = _prepare({
        'version': 2, 'duration': 1, 'prompt': 'Keep supplied PCM exactly.',
        'output': {'size': [64, 64]}, 'settings': {'turbo': {'enabled': False}},
        'media': [{'id': 'source', 'asset': 'source', 'role': 'timeline',
                   'modality': 'video', 'at': {'frame': 0}, 'range': [0, 1],
                   'edit': [{'stream': 'video', 'during': [0, 1],
                             'mask': {'full_frame': True}}, audio_edit]},
                  *([{'id': 'fixed', 'asset': 'fixed', 'role': 'reference',
                      'modality': 'audio', 'range': [0, 1]}] if fixed else [])],
    }, tmp_path, asset_overrides={'fixed': str(replacement)} if fixed else None)
    audio_grant = next(row for row in prepared['job']['grants'] if row['stream'] == 'audio')
    assert audio_grant['interval'] == span
    assert audio_grant['action'] == 'generate' and audio_grant['strength'] > 0
    if fixed:
        reference = next(row for row in prepared['job']['conditioning'] if row['id'] == 'fixed')
        assert reference['use'] == 'replacement'
        assert audio_grant['references'] == [{'id': 'fixed', 'occurrence': reference['occurrence']}]
    else:
        assert audio_grant['references'] == []

    def admitted(policy):
        provider = _audio_provider()
        fields = thaw(provider.fields)
        fields['clocks']['at']['kept_policy'] = policy
        provider = replace(provider, fields=fields)
        injected = replace(_socket_inputs(monkeypatch, provider),
                           parameters={provider.id: {'at': {'sample': sample}}})
        return _admit_fixture(deepcopy(prepared), injected)

    # Compile the same fixed/source owners with explicit permission first, so
    # refusal cannot pass by losing the supplied PCM or rejecting its setup.
    job, bindings = admitted('allow' if refused else kept_policy)
    result = compile_job(job, bindings, tmp_path / 'control')
    graph = _api(result)
    assert result['socket_assembly']['parameters']['fixture.conditioning']['at'] == sample
    assert graph['socket_fixture_conditioning_apply']['inputs']['at'] == sample
    assert result['socket_assembly']['calls'][0]['inputs']['at'] == sample
    expected = ([{'samples': [0, span[0]], 'source': 'source'}] if span[0] else [])
    expected += [{'samples': span, 'source': 'fixed' if fixed else 'generated'}]
    expected += ([{'samples': [span[1], 48000], 'source': 'source'}] if span[1] < 48000 else [])
    assert result['capabilities']['expected_delivered_audio_spans'] == expected
    if fixed:
        row = next(row for row in result['managed_assets']['manifest']['assets']
                   if row['binding'] == 'source_audio_prepared')
        bound_name = result['workflow_inputs']['source_audio_prepared']
        assert Path(row['member']).name == bound_name
        concat = graph[graph['masked_edit']['inputs']['source_audio'][0]]
        assert concat['class_type'] == 'AudioConcat'
        loader = graph[concat['inputs']['audio1'][0]]
        assert loader['class_type'] == 'LoadAudio'
        assert loader['inputs']['audio'] == bound_name
        assert graph['masked_edit']['inputs']['audio_strength'] == 0
        managed_pcm = tmp_path / 'managed-source-audio.wav'
        with zipfile.ZipFile(result['managed_assets']['path']) as archive:
            managed_pcm.write_bytes(archive.read(row['member']))
        decoded = subprocess.run(['ffmpeg', '-v', 'error', '-i', str(managed_pcm),
                                  '-map', '0:a:0', '-c:a', 'pcm_s16le', '-f', 's16le', '-'],
                                 check=True, capture_output=True).stdout
        assert decoded == (bytes(span[0] * 4) + fixed_frame * (span[1] - span[0])
                           + bytes((48000 - span[1]) * 4))
    else:
        assert 'source_audio_prepared' not in result['workflow_inputs']
    if refused:
        job, bindings = admitted(kept_policy)
        destination = tmp_path / 'refused'
        with pytest.raises(CompilationError,
                           match=rf'fixture.conditioning.*audio sample {sample}.*kept'):
            compile_job(job, bindings, destination)
        assert not destination.exists()
