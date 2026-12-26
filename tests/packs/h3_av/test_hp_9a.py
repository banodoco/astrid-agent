"""HP-9a: declared passes compose with masked edit evidence, through the public dry run on CPU.

What this proves: the installed ``h3:edit-then-extend`` recipe fills, is admitted by the request reader, dry-runs
through ``generate.video`` and compiles as one two-pass request. The pass that starts from the job's own edited
latent keeps the masked edit; the later pass that declares ``edit: carry`` re-encodes the earlier pass's decoded
picture and sound through the *same* edit mask, with the edit's own inside strength, so the edit's regions survive
into pass two's init and its receipt. A masked edit with passes that carry nothing is still refused, and each
malformed ``edit`` declaration is refused at admission.

What it does not prove: nothing is sampled. Edit quality, seams and GPU behaviour are not measured here.
"""
from __future__ import annotations

import copy
import json
import subprocess

import pytest

from astrid.core.generation import entries
from astrid.core.generation.templates import fill, find
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request
from astrid.sdk.generation import generate

pytestmark = pytest.mark.ffmpeg

PROMPT = 'The rider turns and pedals on, tyres hissing on the road.'
VALUES = {'prompt': PROMPT, 'denoise_start': 0.55, 'extend_seed': 7}


def _filled(**changes):
    values = {**VALUES, **changes}
    template = find('h3:edit-then-extend')
    assert set(values) == {hole['name'] for hole in template['template']['holes']}
    return fill(template, [f'{key}={json.dumps(value)}' for key, value in values.items()])


@pytest.fixture
def bike(tmp_path):
    video = tmp_path / 'bike.mp4'
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i',
                    'testsrc2=s=1024x576:r=24:d=3', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=3',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', str(video)],
                   check=True)
    return {'bike.mp4': str(video)}


def _dry_run(tmp_path, monkeypatch, request, assets):
    path = tmp_path / 'request.json'
    path.write_text(json.dumps(request))
    observed = {}
    real_build = entries.build_entry

    def capture(*args, **kwargs):
        built = real_build(*args, **kwargs)
        observed['graph'] = built['workflow'].compile('api', run_inputs=built['bindings'])
        return built

    monkeypatch.setattr(entries, 'build_entry', capture)
    result = generate.video(entry='h3', placement='runpod', dry_run=True, request=str(path), asset_map=assets)
    return result, observed['graph']


def _samplers(graph):
    return [key for key, row in graph.items() if row['class_type'] == 'SamplerCustomAdvanced']


# --- the recipe fills and is admitted ---------------------------------------------------------------------------

def test_the_recipe_fills_and_declares_an_edit_pass_then_a_carrying_pass():
    request = _filled()
    assert request['passes'] == [
        {'id': 'edit'},
        {'id': 'extend', 'init': {'pass': 'edit', 'output': 'decoded'}, 'edit': 'carry',
         'sampling': {'seed': 7}, 'denoise': {'start': 0.55}},
    ]
    assert request['media'][0]['edit'][0]['mask'] == {'full_frame': True}
    assert normalize_request(request).value['passes'] == request['passes']


# --- one two-pass request dry-runs and compiles, with the edit's evidence in pass two ------------------------

def test_edit_then_extend_dry_runs_as_one_two_pass_request_and_keeps_the_edit_into_pass_two(
        tmp_path, monkeypatch, bike):
    result, graph = _dry_run(tmp_path, monkeypatch, _filled(), bike)

    view = result['entry']['build_plan']['resolved_job_view']
    rows = view['passes']
    assert [row['id'] for row in rows] == ['edit', 'extend']
    assert rows[1]['init'] == {'pass': 'edit', 'output': 'decoded'}
    assert rows[1]['edit'] == 'carry'
    assert rows[1]['overrides'] == ['seed']
    assert 'edit' not in rows[0]

    # The edit's masked evidence is named by the pass that sampled it and by the pass that carries it.
    first, second = rows
    assert first['edit_evidence'] == second['edit_evidence']
    assert first['edit_evidence']['during_frames'] == [36, 72]
    assert first['edit_evidence']['mask_kind'] == 'video'

    samplers = _samplers(graph)
    assert len(samplers) == 2
    assert graph[samplers[0]]['inputs']['latent_image'] == ['masked_edit', 0]
    # Pass two starts from pass one's decoded picture and sound, re-encoded through the edit's own mask.
    init = graph['init_encode::extend']
    assert init['class_type'] == 'H3V2VGranularFractionalDenoise'
    assert graph[samplers[1]]['inputs']['latent_image'] == ['init_encode::extend', 0]
    assert init['inputs']['source_mask'] == graph['masked_edit']['inputs']['source_mask']
    assert init['inputs']['inside_strength'] == graph['masked_edit']['inputs']['inside_strength']
    assert init['inputs']['outside_strength'] == 0
    assert second['init_encoding']['edit']['mask_node'] == graph['masked_edit']['inputs']['source_mask'][0]
    assert 'SolidMask' not in {row['class_type'] for row in graph.values()}


def test_a_refine_style_pass_over_an_edit_keeps_the_full_frame_mask_when_it_does_not_carry(
        tmp_path, monkeypatch, bike):
    request = _filled()
    del request['passes'][1]['edit']
    with pytest.raises(Exception, match='declared passes cannot compose with masked edit evidence'):
        _dry_run(tmp_path, monkeypatch, request, bike)


# --- the declaration is checked ----------------------------------------------------------------------------------

@pytest.mark.parametrize('change, match', [
    ({'edit': 'keep'}, r'edit must be one of'),
    ({'edit': 'carry', 'init': {'pass': 'edit', 'output': 'latent'}}, 'does not init from a decoded pass'),
    ({'edit': 'carry', 'init': None}, 'does not init from a decoded pass'),
])
def test_a_malformed_edit_carry_is_refused_at_admission(change, match):
    request = _filled()
    second = copy.deepcopy(request['passes'][1])
    second.update(change)
    if second.get('init') is None:
        del second['init']
    request['passes'][1] = second
    with pytest.raises(H3RequestError, match=match):
        normalize_request(request)


def test_edit_carry_cannot_read_a_pass_that_neither_samples_nor_carries_the_edit():
    request = _filled()
    request['passes'] = [
        {'id': 'edit'},
        {'id': 'plain', 'init': {'pass': 'edit', 'output': 'decoded'}},
        {'id': 'extend', 'init': {'pass': 'plain', 'output': 'decoded'}, 'edit': 'carry'},
    ]
    with pytest.raises(H3RequestError, match='neither samples the masked edit nor carries it'):
        normalize_request(request)


def test_edit_carry_without_a_masked_edit_is_refused_at_compile(tmp_path, monkeypatch):
    request = _filled()
    request['media'] = []
    request['duration'] = 2.0
    with pytest.raises(Exception, match=r"declares edit: carry, but the job has no masked video edit"):
        _dry_run(tmp_path, monkeypatch, request, {'unused': str(tmp_path / 'unused')})
