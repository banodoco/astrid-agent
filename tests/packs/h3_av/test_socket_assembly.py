"""CC-13b: concrete socket/branch edges through the one H3 compiler."""
from __future__ import annotations

from dataclasses import replace

import pytest
from PIL import Image

from astrid.packs.h3_av.shared.compile import compile_job
from astrid.packs.h3_av.shared.contributions import snapshot_for_job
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
    # Author a new resolved fixture and admit it once after selecting branches;
    # the preparation's original Omni snapshot cannot authorize changed facts.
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
