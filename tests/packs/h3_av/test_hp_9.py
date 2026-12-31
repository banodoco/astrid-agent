"""HP-9: the de-rope and refine recipes and the skill's passes section, through the public dry run on CPU.

What this proves: an external provider pack (``mainodes_derope``, outside ``astrid/packs/h3_av``) is admitted
through H3's own provider point and used by a recipe without any H3 code naming it; each installed recipe fills,
is admitted by the request reader, dry-runs through ``generate.video`` and compiles to the declared passes; a
reader who starts from the skill alone reaches a de-rope dry run and can report each pass's ceiling and
planned cost and which transform is soft. It also pins two limits the skill names: a pass-level ``denoise`` is
refused when it is out of range, and declared passes still refuse an edit of placed footage.

What it does not prove: nothing is sampled. The dry run builds and compiles graphs on CPU; motion quality, seams,
recovered-audio quality and GPU behaviour are not measured here (HP-8 runs the pinned steps on CPU stand-in samplers).

Known gap: ``schemas/request.v2.json`` is byte-pinned by ``test_spec.py`` (``SCHEMA_DIGESTS``), so the request reader
admits ``passes`` but the published schema does not list it yet; a schema validator rejects a recipe request.

Not delivered, blocked in the donor, with the refusal each one raises:

* edit-then-extend: ``declared passes cannot compose with masked edit evidence`` (pinned below);
* a Dials time curve across passes: a provider that binds an asset in its sampler-phase lowering may be named by
  one pass only, and ``compile`` evaluates clock-typed parameters on the job's one frame map, not on each pass's
  composed clock.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from astrid.core.extensions.model import parse_contribution, parse_point
from astrid.core.generation import entries
from astrid.core.generation.templates import fill, find, installed
from astrid.packs.h3_av.shared.contributions import ProviderContribution, ProviderInputs
from astrid.packs.h3_av.shared.request import H3RequestError, normalize_request
from astrid.sdk.generation import generate
from tests.fixtures.h3_mainodes_derope import support
from tests.packs.h3_av.test_hp_1 import _compile
from tests.packs.h3_av.test_provider_snapshot_integration import _hooks

ROOT = Path(__file__).resolve().parents[3]
H3 = ROOT / 'astrid/packs/h3_av'
SKILL = H3 / 'docs/SKILL.md'
POINT = H3 / 'extensions/points/provider.yaml'
STEPS = ('jerk_oracle', 'time_smear', 'exact_recover', 'audio_recover')
JERK = 'mainodes_derope.jerk_oracle'
FILLS = {
    'de-rope': {'duration': 5, 'prompt': 'A runner sprints along a beach, waves behind, surf and footsteps.',
                'denoise_start': 0.55, 'max_frames': 345, 'max_model_calls': 12},
    'refine': {'duration': 5, 'prompt': 'A runner sprints along a beach, waves behind, surf and footsteps.',
               'denoise_start': 0.55, 'refine_seed': 7},
}


# --- the external provider and the public dry run ------------------------------------------------------------

def _provider(step):
    path = support.PACK / 'extensions/h3_av.provider' / f'{step}.yaml'
    manifest = parse_contribution(path, pack='mainodes_derope', pack_root=support.PACK, scope='installed',
                                  point=parse_point(POINT, owner='h3_av'), text=path.read_text(encoding='utf-8'))
    return ProviderContribution(manifest.id, manifest.api,
                                {'pack': manifest.pack, 'version': manifest.version, 'digest': manifest.digest},
                                manifest.fields)


def _derope_host(monkeypatch):
    """The host admits the four de-rope providers, as it would for an installed, admitted pack."""
    providers = tuple(_provider(step) for step in STEPS)
    inputs = ProviderInputs(contributions=providers, selected=tuple(row.id for row in providers),
                            parameters={row.id: {} for row in providers}, admitted_actions=(JERK,))
    monkeypatch.setattr(_hooks()._shared('contributions'), 'host_provider_inputs', lambda engine: inputs)


@pytest.fixture
def unused_asset(tmp_path):
    """A source-free job still needs a nonempty asset map to enter the public path."""
    path = tmp_path / 'unused.png'
    Image.new('RGB', (64, 64), 'teal').save(path)
    return {'unused': str(path)}


def _filled(name, **changes):
    template = find(f'h3:{name}')
    values = {**FILLS[name], **changes}
    assert set(values) == {hole['name'] for hole in template['template']['holes']}
    return fill(template, [f'{key}={json.dumps(value)}' for key, value in values.items()])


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
    return result, observed.get('graph')


def _view(result):
    return result['entry']['build_plan']['resolved_job_view']


def _samplers(graph):
    return [key for key, row in graph.items() if row['class_type'] == 'SamplerCustomAdvanced']


def test_an_external_provider_fits_without_editing_h3():
    """The pack lives outside H3, parses under H3's provider point, and no H3 code names it."""
    assert H3 not in support.PACK.parents
    assert {row.id for row in map(_provider, STEPS)} == {f'mainodes_derope.{step}' for step in STEPS}
    named = [path.relative_to(ROOT) for path in H3.rglob('*')
             if path.is_file() and path.suffix in {'.py', '.yaml', '.json'} and 'docs' not in path.relative_to(H3).parts
             and 'mainodes_derope' in path.read_text(encoding='utf-8')]
    assert named == []


# --- every installed recipe fills, is admitted, dry-runs and compiles -----------------------------------------

@pytest.mark.parametrize('name', sorted(FILLS))
def test_each_recipe_fills_and_is_admitted_by_the_request_reader(name):
    request = _filled(name)
    # request.v2.json is byte-pinned by test_spec.py, so the schema does not list passes; the reader admits them.
    normalized = normalize_request(request)
    assert [row['id'] for row in normalized.value['passes']] == ['base', name if name == 'refine' else 'derope']
    assert normalized.digest != normalize_request({key: val for key, val in request.items() if key != 'passes'}).digest
    template = find(f'h3:{name}')
    with pytest.raises(ValueError, match="missing fill for hole 'denoise_start'"):
        fill(template, [f'{key}={json.dumps(value)}' for key, value in FILLS[name].items() if key != 'denoise_start'])


def test_the_refine_recipe_dry_runs_to_two_ordered_passes(tmp_path, monkeypatch, unused_asset):
    result, graph = _dry_run(tmp_path, monkeypatch, _filled('refine'), unused_asset)
    assert result['status'] == 'ready' and result['issues'] == [] and result['fixes'] == []
    first, second = _samplers(graph)
    assert graph[second]['inputs']['latent_image'] != [first, 0]  # re-encoded from the decoded first pass
    assert graph['schedule']['inputs']['denoise'] == 1.0 and graph['schedule::refine']['inputs']['denoise'] == 0.55
    rows = _view(result)['passes']
    assert [row['id'] for row in rows] == ['base', 'refine']
    assert rows[1]['init'] == {'pass': 'base', 'output': 'decoded'} and rows[1]['denoise'] == {'start': 0.55}
    assert rows[1]['sampling']['seed'] == 7 and rows[1]['sampling']['seed'] != rows[0]['sampling']['seed']
    assert rows[1]['overrides'] == ['seed']


def test_the_derope_recipe_dry_runs_with_the_external_provider(tmp_path, monkeypatch, unused_asset):
    _derope_host(monkeypatch)
    result, graph = _dry_run(tmp_path, monkeypatch, _filled('de-rope'), unused_asset)
    assert result['status'] == 'ready' and result['issues'] == [] and result['fixes'] == []
    assert len(_samplers(graph)) == 2 and graph['schedule::derope']['inputs']['denoise'] == 0.55
    view = _view(result)
    second = view['passes'][1]
    assert second['actions'] == [{'id': 'jerk', 'action': JERK, 'after': 'base', 'emits': 'hold_map'}]
    assert second['budget'] == {'max_frames': 345, 'max_model_calls': 12}
    assert {row['id'] for row in view['providers']} >= {f'mainodes_derope.{step}' for step in STEPS}


def test_the_derope_recipe_is_refused_before_claim_when_the_host_has_no_provider(tmp_path, monkeypatch, unused_asset):
    with pytest.raises(Exception, match=re.escape(JERK)):
        _dry_run(tmp_path, monkeypatch, _filled('de-rope'), unused_asset)


# --- where the packs these recipes need come from -------------------------------------------------------------

FIXTURE = ROOT / 'tests/fixtures/h3_mainodes_derope'
DEROPE_PACK = FIXTURE / 'mainodes_derope'
RACK = FIXTURE / 'dials_rack_mainodes.yaml'


def test_the_recipes_and_the_skill_say_where_the_packs_they_need_are():
    """A reader told to install the packs can find them: the recipes and the skill name the fixture location."""
    skill = ' '.join(SKILL.read_text(encoding='utf-8').split())
    for name in ('de-rope', 'dial-across-passes'):
        purpose = json.loads((H3 / f'docs/recipes/{name}.json').read_text(encoding='utf-8'))['template']['purpose']
        purpose = ' '.join(purpose.split())
        assert 'not published' in purpose, name
        assert 'tests/fixtures/h3_mainodes_derope/mainodes_derope' in purpose, name
    assert 'not published' in skill
    assert 'tests/fixtures/h3_mainodes_derope/mainodes_derope' in skill
    assert 'tests/fixtures/h3_mainodes_derope/dials_rack_mainodes.yaml' in skill
    # the locations the docs name are the ones this proof drives: the pack manifest and the Dial Rack declaration
    assert support.PACK == DEROPE_PACK
    assert json.loads((DEROPE_PACK / 'pack.yaml').read_text(encoding='utf-8'))['id'] == 'mainodes_derope'
    assert sorted(path.stem for path in (DEROPE_PACK / 'extensions/h3_av.provider').glob('*.yaml')) == sorted(STEPS)
    assert json.loads(RACK.read_text(encoding='utf-8'))['capabilities']['dials.rack']['status'] == 'unavailable'


# --- the skill alone reaches a de-rope dry run and a report -----------------------------------------------------

def test_a_cold_reader_follows_the_skill_to_a_derope_dry_run_and_reports_cost_and_soft(
        tmp_path, monkeypatch, unused_asset):
    text = SKILL.read_text(encoding='utf-8')
    # 1. the skill names the recipe by intent and says where the dry run is read
    assert re.findall(r'\[de-rope\]\(recipes/(de-rope)\.json\)', text) == ['de-rope']
    section = text.split('## Passes, budgets and soft audio', 1)[1]
    for words in ('ceiling of frames and model calls', 'soft', 'build_plan.resolved_job_view.budget',
                  'build_plan.resolved_job_view.media_transforms'):
        assert words in ' '.join(section.split()), words
    # 2. the recipe is installed under that name, and its holes say what to supply
    assert 'h3:de-rope' in {name for name, _, _ in installed()}
    holes = {hole['name']: hole for hole in find('h3:de-rope')['template']['holes']}
    assert all(hole['help'] for hole in holes.values()) and set(holes) == set(FILLS['de-rope'])
    # 3. fill it from those holes and dry-run it through the one public entry
    _derope_host(monkeypatch)
    result, _ = _dry_run(tmp_path, monkeypatch, _filled('de-rope'), unused_asset)
    assert result['status'] == 'ready'
    # 4. read only the paths the skill names; both exist and give per-pass cost and what is soft
    view = result['entry']['build_plan']['resolved_job_view']
    budget, transforms = view['budget'], view['media_transforms']
    report = {row['pass']: {'ceiling': row['ceiling'], 'planned_frames': row['planned']['frames'],
                            'model_calls': row['planned']['model_calls']} for row in budget['passes']}
    assert report == {'base': {'ceiling': {'max_frames': 124, 'max_model_calls': 8}, 'planned_frames': 124, 'model_calls': 8},
                      'derope': {'ceiling': {'max_frames': 345, 'max_model_calls': 12}, 'planned_frames': 345, 'model_calls': 8}}
    assert budget['totals']['frames'] == 469 and budget['consent']['ceilings']['derope'] == report['derope']['ceiling']
    soft = [row['provider'] for row in transforms if row['exactness'] == 'soft']
    exact = sorted(row['provider'] for row in transforms if row['exactness'] == 'exact')
    assert soft == ['mainodes_derope.audio_recover']
    assert exact == ['mainodes_derope.exact_recover', 'mainodes_derope.time_smear']
    assert {row['provider']: row['time_map'] for row in transforms}['mainodes_derope.time_smear'] == 'emits'


# --- the pass-level denoise the recipes use ----------------------------------------------------------------------

def _two(**second):
    return [{'id': 'pass-1'}, {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'}, **second}]


def test_a_pass_denoise_start_and_knots_lower_to_their_own_schedule(tmp_path):
    _, start = _compile(tmp_path / 'start', _two(denoise={'start': 0.4}))
    assert start['schedule']['inputs']['denoise'] == 1.0 and start['schedule::pass-2']['inputs']['denoise'] == 0.4
    knots = [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2]
    _, manual = _compile(tmp_path / 'knots', _two(denoise={'knots': knots}))
    row = manual['schedule::pass-2']
    assert row['class_type'] == 'ManualSigmas' and len(row['inputs']['sigmas'].split(', ')) == len(knots) + 1
    assert manual['schedule']['class_type'] == 'BasicScheduler'


@pytest.mark.parametrize('denoise, match', [
    ({'start': 0}, r'passes\[1\]\.denoise: settings\.denoise\.start must be in \(0, 1\]'),
    ({'start': 1.5}, r'denoise\.start must be in \(0, 1\]'),
    ({'start': 0.5, 'knots': [0.5]}, 'needs exactly one of `start` or `knots`'),
    ({'knots': [0.9, 0.5]}, 'has 2 entries but steps is 8'),
    ({'begin': 0.5}, 'unknown fields'),
])
def test_an_out_of_range_pass_denoise_is_refused_at_admission(denoise, match):
    request = _filled('refine')
    request['passes'][1]['denoise'] = denoise
    with pytest.raises(H3RequestError, match=match) as caught:
        normalize_request(request)
    assert caught.value.field == 'job.passes[1].denoise'


def test_a_pass_record_with_an_unknown_field_is_refused_by_the_reader():
    request = _filled('refine')
    request['passes'][1]['loops'] = 3
    with pytest.raises(H3RequestError, match='unsupported fields'):
        normalize_request(request)


# --- the limit the skill names: edit then extend is still two jobs ------------------------------------------------

@pytest.mark.ffmpeg
def test_declared_passes_still_refuse_an_edit_of_placed_footage(tmp_path, monkeypatch):
    video = tmp_path / 'bike.mp4'
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i',
                    'testsrc2=s=1024x576:r=24:d=3', '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=48000:duration=3',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', str(video)],
                   check=True)
    request = fill(find('h3:temporal-edit'), ['prompt=' + json.dumps('The rider turns and pedals on.')])
    request['passes'] = _two()
    with pytest.raises(Exception, match='declared passes cannot compose with masked edit evidence'):
        _dry_run(tmp_path, monkeypatch, request, {'bike.mp4': str(video)})
