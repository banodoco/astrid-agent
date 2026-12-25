from pathlib import Path

import pytest
from vibecomfy.security.provenance import Provenance
from vibecomfy.workflow_bundle import load_bundle

from astrid.packs.h3_av.shared.compile import compile_preparation
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request


@pytest.mark.parametrize('with_reference', [False, True])
def test_v1_continuation_binds_explicit_strength_and_sampler(tmp_path: Path, with_reference: bool, valid_h3_av_source: Path):
    from astrid.packs.h3_av.shared.compile import CompilationError
    from astrid.packs.h3_av.shared.request import H3RequestError
    from tests.packs.h3_av.test_real_media_preflight import _ffmpeg

    source = tmp_path / 'silent-source.mp4'
    _ffmpeg('-i', str(valid_h3_av_source), '-map', '0:v:0', '-c:v', 'copy', '-an', str(source))
    assets = {'source.mp4': str(source)}
    references = []
    if with_reference:
        from PIL import Image
        image = tmp_path / 'reference.png'
        Image.new('RGB', (32, 32)).save(image)
        assets['reference.png'] = str(image)
        references.append({'asset': 'reference.png', 'role': 'reference', 'modality': 'image'})
    raw = {
        'version': 2, 'duration': 7, 'prompt': 'Continue the shot.',
        'media': [{'id': 'source', 'asset': 'source.mp4', 'role': 'timeline', 'modality': 'video',
                   'at': {'frame': 0}, 'range': [0, 4]}, *references],
        'settings': {'guidance': 1.0, 'sampler': 'euler'},
    }
    destination = tmp_path / 'result'
    with pytest.raises(H3RequestError) as retired:
        normalize_request({**raw, 'continuation': True})
    assert str(retired.value) == 'request contains unsupported field(s): continuation'
    assert not destination.exists()

    request = normalize_request(raw)
    silent = prepare_request(request, asset_map=assets)
    with pytest.raises(CompilationError) as missing_audio:
        compile_preparation(silent, out_dir=destination)
    assert str(missing_audio.value) == 'source: prefix continuation requires source audio covering the complete prefix'
    assert not list(destination.rglob('*'))

    assets['source.mp4'] = str(valid_h3_av_source)
    compiled = compile_preparation(prepare_request(request, asset_map=assets), out_dir=destination)
    assert compiled['capabilities']['reference_order'] == (['reference.png'] if with_reference else [])
    graph = load_bundle(compiled['workflow']['workflow.py']['path'], trust=Provenance.USER_CONFIRMED).workflow
    api = graph.compile('api', run_inputs=compiled['workflow_inputs'])
    assert api['prefix_context']['inputs']['insert_frame'] == 0
    refs = {k: v for k, v in api['target']['inputs'].items() if k.startswith('ref_images.')}
    assert refs == ({'ref_images.ref_image_0': ['reference_0', 0]} if with_reference else {})
    assert api['turbo_lora']['inputs']['lora_name'] == 'pika_h3_flex_turbo_8step_hd_ref2va.safetensors'
    assert api['turbo_lora']['inputs']['strength_model'] == 1.0
    assert api['sampler']['inputs']['sampler_name'] == 'euler'
    loras = [model for model in graph.requirements.models if model['subdir'] == 'loras']
    assert [model['name'] for model in loras] == ['pika_h3_flex_turbo_8step_hd_ref2va.safetensors']
    assert loras[0]['sha256'] == 'dfe46d972408d1094053ff1f30c720bf16176ec334962009767ab0fff29e6de2'
    assert compiled['effective_settings']['turbo']['strength'] == 1.0
    assert compiled['effective_settings']['sampler'] == 'euler'


def test_default_builder_and_disabled_turbo_requirements():
    from astrid.packs.h3_av.shared.generation import build_generation_workflow, generation_inputs_from_bindings

    args = dict(references=['reference.png'], prompt='A scene.', frames=24,
                model='minimax_h3_ref2va_pruned_int8_convrot.safetensors', steps=8, seed=1)
    enabled = build_generation_workflow(generation_inputs_from_bindings(**args))
    disabled = build_generation_workflow(generation_inputs_from_bindings(**args, turbo_enabled=False))
    enabled_loras = [row['name'] for row in enabled.requirements.models if row['subdir'] == 'loras']
    disabled_loras = [row['name'] for row in disabled.requirements.models if row['subdir'] == 'loras']
    assert enabled_loras == ['pika_h3_flex_turbo_8step_hd_ref2va.safetensors']
    assert disabled_loras == []
