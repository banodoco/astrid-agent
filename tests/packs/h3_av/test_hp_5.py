"""HP-5: actions after a pass, per-pass budget ceilings and consent."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest
import yaml
from PIL import Image

from astrid.packs.h3_av.shared.budget import (
    ActionEmission, guard_pass_start, plan_pass_budgets, run_pass_actions,
)
from astrid.packs.h3_av.shared.compile import CompilationError
from astrid.packs.h3_av.shared.contributions import (
    ProviderContribution, ProviderInputs, assemble_snapshot,
)
from astrid.packs.h3_av.shared.compile import compile_preparation
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.spec import H3SpecError, resolve_declared_passes
from astrid.packs.h3_av.shared.stages import _resolved_job_view, stable_digest
from astrid.packs.h3_av.shared.timing import smallest_h3_run_at_least
from tests.packs.h3_av.test_hp_1 import _compile, _providers
from tests.packs.h3_av.test_socket_assembly import _admit_fixture, _socket_provider

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / 'tests/fixtures/h3_provider/conditioning.yaml'
WORKLOAD = {'windows': 2, 'model_calls': 1, 'pixels': 100, 'tiles': 4, 'scratch_bytes': 1000}
MODEL = {'id': 'fixture-jerk-net', 'repository': 'https://example.invalid/jerk.git',
         'revision': 'a' * 40, 'path': 'jerk.safetensors', 'sha256': 'b' * 64}
JERK = {'id': 'jerk', 'action': 'fixture.jerk', 'after': 'pass-1', 'emits': 'hold_map'}


def action_provider(name='fixture.jerk', *, workload=None, models=(MODEL,), **changes):
    workload = {**WORKLOAD, 'models': list(models)} if workload is None else workload
    raw = yaml.safe_load(FIXTURE.read_text())
    for key in ('api', 'summary', 'example', 'version', 'effects'):
        raw.pop(key)
    raw.update({'sockets': ['actions'], 'nodes': [], 'ports': {}, 'capabilities': {}, 'actions': [name],
                'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0,
                              'runtime_hooks': [], 'self_clocking': False, 'node_classes': []},
                **({'workload': workload} if workload else {}), **changes})
    return ProviderContribution(name, 1, {'pack': name.split('.')[0], 'version': '1.0.0', 'digest': 'a' * 64}, raw)


def inputs(monkeypatch, *providers):
    base = _providers(monkeypatch, *providers)
    return ProviderInputs(contributions=base.contributions, selected=base.selected,
                          parameters={row.id: {} for row in providers},
                          admitted_actions=tuple(a for row in providers for a in row.fields['actions']))


def passes(*, budget=None, actions=(JERK,), second=None):
    return [{'id': 'pass-1'},
            {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'},
             **({'budget': budget} if budget else {}), **({'actions': list(actions)} if actions else {}),
             **(second or {})}]


def planned(tmp_path, monkeypatch, record, provider=None):
    result, _ = _compile(tmp_path, record, inputs(monkeypatch, provider or action_provider()))
    return result['capabilities']['budget']


def test_dry_run_lists_each_pass_ceiling_and_the_work_providers_declare(tmp_path, monkeypatch):
    budget = planned(tmp_path, monkeypatch, passes(budget={'max_frames': 345, 'max_model_calls': 12}))
    first, second = budget['passes']
    base = first['planned']['frames']
    # An ordinary pass is its own ceiling: one model call per sampler step (8), no declared work.
    assert (first['declared'], first['ceiling']) == (False, {'max_frames': base, 'max_model_calls': 8})
    assert first['planned'] == {'frames': base, 'windows': 0, 'model_calls': 8, 'pixels': 0, 'tiles': 0,
                                'scratch_bytes': 0}
    # The hold-map pass is planned at its consented ceiling; the action reads pass 1's frames.
    assert (second['declared'], second['ceiling']) == (True, {'max_frames': 345, 'max_model_calls': 12})
    assert second['planned'] == {'frames': 345, 'windows': 2, 'model_calls': 10, 'pixels': base * 100 * 2,
                                 'tiles': base * 4 * 2, 'scratch_bytes': 1000}
    assert second['actions'] == [{**JERK, 'provider': 'fixture.jerk'}]
    assert second['models'] == [MODEL] == budget['models']
    assert budget['totals']['frames'] == base + 345
    assert budget['totals']['model_calls'] == 18
    assert budget['consent']['ceilings'] == {'pass-1': first['ceiling'], 'pass-2': second['ceiling']}
    assert len(budget['consent']['digest']) == 64


def test_the_dry_run_view_lists_per_pass_ceilings_and_consent(tmp_path, monkeypatch):
    portrait = tmp_path / 'portrait.png'
    Image.new('RGB', (64, 64), 'teal').save(portrait)
    prepared = prepare_request(normalize_request({
        'version': 2, 'duration': 1, 'prompt': 'A subject waves.', 'output': {'size': [64, 64]},
        'media': [{'id': 'portrait', 'asset': 'portrait', 'role': 'reference', 'modality': 'image'}],
        'settings': {'turbo': {'enabled': False}},
    }), asset_map={'portrait': str(portrait)})
    prepared['job']['passes'] = passes(budget={'max_frames': 345, 'max_model_calls': 12})
    _admit_fixture(prepared, inputs(monkeypatch, action_provider()))
    prepared['job_digest'] = stable_digest({key: prepared[key] for key in (
        'job', 'occurrence_bindings', 'measurements', 'intent', 'intent_digest')})
    view = _resolved_job_view(prepared, compile_preparation(prepared, out_dir=tmp_path / 'compiled'))
    assert [row['id'] for row in view['passes']] == ['pass-1', 'pass-2']
    assert view['passes'][1]['budget'] == {'max_frames': 345, 'max_model_calls': 12}
    assert view['passes'][1]['actions'] == [JERK]
    assert view['budget']['consent']['ceilings']['pass-2'] == {'max_frames': 345, 'max_model_calls': 12}
    assert view['budget']['models'] == [MODEL]


def test_consent_digest_follows_the_declared_ceilings(tmp_path, monkeypatch):
    one = planned(tmp_path / 'a', monkeypatch, passes(budget={'max_frames': 345, 'max_model_calls': 12}))
    two = planned(tmp_path / 'b', monkeypatch, passes(budget={'max_frames': 345, 'max_model_calls': 13}))
    assert one['consent']['digest'] != two['consent']['digest']


def test_a_single_pass_job_gains_no_budget(tmp_path):
    result, _ = _compile(tmp_path, [{'id': 'pass-1'}])
    assert 'budget' not in result['capabilities']


def test_a_hold_map_action_needs_a_declared_ceiling(tmp_path, monkeypatch):
    with pytest.raises(CompilationError, match='pass-2: action jerk emits a hold map, so the pass length is unbounded'):
        planned(tmp_path, monkeypatch, passes())


def test_work_above_the_consented_ceiling_is_refused_before_claim(tmp_path, monkeypatch):
    with pytest.raises(CompilationError, match=r'pass-2: planned 10 model calls exceed the consented ceiling of 9 '
                                               r'\(8 sampler steps \+ 0 provider evaluations \+ 2 declared workload calls\)'):
        planned(tmp_path, monkeypatch, passes(budget={'max_frames': 345, 'max_model_calls': 9}))
    with pytest.raises(CompilationError, match=r'pass-2: planned \d+ frames exceed the consented ceiling of 4'):
        planned(tmp_path / 'frames', monkeypatch,
                passes(budget={'max_frames': 4, 'max_model_calls': 12}, actions=(), second={'providers': []}),
                provider=action_provider())


def test_unbounded_work_is_refused(tmp_path, monkeypatch):
    with pytest.raises(CompilationError, match='action jerk: fixture.jerk declares no workload, so its work is unbounded'):
        planned(tmp_path, monkeypatch, passes(budget={'max_frames': 345, 'max_model_calls': 12}),
                provider=action_provider(workload={}))
    for loop in (0, None, 'unbounded', True):
        with pytest.raises(ValueError, match='invalid H3 contribution at workload.windows'):
            assemble_snapshot({}, [action_provider(workload={**WORKLOAD, 'windows': loop})],
                              selected=['fixture.jerk'], admitted_actions=['fixture.jerk'])
    with pytest.raises(ValueError, match='invalid H3 contribution'):
        assemble_snapshot({}, [action_provider(workload={'windows': 1, 'model_calls': 1})],
                          selected=['fixture.jerk'], admitted_actions=['fixture.jerk'])


def test_a_loop_provider_in_a_pass_must_declare_its_workload():
    loop = _socket_provider('loop')
    document = {'providers': [{'id': loop.id, 'fields': loop.fields}], 'selected': [loop.id],
                'footprints': {loop.id: {'cost': [0.0] * 8}}}
    declared = resolve_declared_passes([{'id': 'pass-1'}, {'id': 'pass-2', 'providers': [loop.id]}], {'steps': 8})
    with pytest.raises(ValueError, match='pass pass-2: fixture.loop declares no workload, so its work is unbounded'):
        plan_pass_budgets(declared, document, frames=39)
    bounded = {**loop.fields, 'workload': {**WORKLOAD, 'windows': 3}}
    document['providers'][0]['fields'] = bounded
    row = plan_pass_budgets(declared, document, frames=39)['passes'][1]
    assert row['planned']['windows'] == 3 and row['planned']['model_calls'] == 11


def _media_document(*, time_map='preserves', at='init', workload=WORKLOAD, name='fixture.media'):
    fields = {'sockets': ['media'], 'actions': [], 'lowerings': [],
              'media': {'wire_type': 'IMAGE', 'at': at, 'time_map': time_map, 'exactness': 'exact'},
              **({'workload': workload} if workload else {})}
    return {'providers': [{'id': name, 'fields': fields}], 'selected': [name], 'footprints': {}}


def test_a_pass_reading_a_stretched_pass_is_bounded_and_consented_before_claim(tmp_path, monkeypatch):
    ceiling = {'max_frames': 345, 'max_model_calls': 12}
    third = {'id': 'pass-3', 'init': {'pass': 'pass-2', 'output': 'latent'}}
    record = [*passes(budget=ceiling), third]
    with pytest.raises(CompilationError, match='pass-3: pass reads pass-2, whose length is stretched, so the pass '
                                               'length is unbounded; declare budget.max_frames'):
        planned(tmp_path, monkeypatch, record)
    budget = planned(tmp_path / 'ok', monkeypatch, [*passes(budget=ceiling), {**third, 'budget': {'max_frames': 345,
                                                                                               'max_model_calls': 8}}])
    row = budget['passes'][2]
    assert row['planned']['frames'] == 345 and row['declared'] is True
    assert budget['consent']['ceilings']['pass-3'] == {'max_frames': 345, 'max_model_calls': 8}
    # a ceiling below the one inherited is refused, not silently shrunk
    with pytest.raises(CompilationError, match=r'pass-3: planned 345 frames exceed the consented ceiling of 100'):
        planned(tmp_path / 'low', monkeypatch, [*passes(budget=ceiling), {**third, 'budget': {'max_frames': 100,
                                                                                            'max_model_calls': 8}}])


def test_a_pass_reading_an_unstretched_pass_keeps_the_ordinary_frame_count():
    document = _media_document(workload=None)
    declared = resolve_declared_passes([{'id': 'pass-1'}, {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}},
                                        {'id': 'pass-3', 'init': {'pass': 'pass-2', 'output': 'latent'}}], {'steps': 8})
    rows = plan_pass_budgets(declared, document, frames=39)['passes']
    assert [row['planned']['frames'] for row in rows] == [39, 39, 39]


def test_a_media_transform_that_emits_a_time_map_needs_a_ceiling():
    document = _media_document(time_map='emits')
    record = [{'id': 'pass-1'}, {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'}}]
    with pytest.raises(ValueError, match='pass-2: media transform fixture.media emits a time map, so the pass length '
                                         'is unbounded; declare budget.max_frames'):
        plan_pass_budgets(resolve_declared_passes(record, {'steps': 8}), document, frames=39)
    record[1]['budget'] = {'max_frames': 100, 'max_model_calls': 20}
    row = plan_pass_budgets(resolve_declared_passes(record, {'steps': 8}), document, frames=39)['passes'][1]
    assert row['planned']['frames'] == 100 and row['ceiling'] == {'max_frames': 100, 'max_model_calls': 20}
    # named by the pass, it bounds that pass only
    named = [{'id': 'pass-1'}, {'id': 'pass-2', 'providers': ['fixture.media']}]
    with pytest.raises(ValueError, match='pass-2: media transform fixture.media emits a time map'):
        plan_pass_budgets(resolve_declared_passes(named, {'steps': 8}), {**document, 'footprints': {
            'fixture.media': {'cost': 0}}}, frames=39)
    # a transform that keeps the clock stretches nothing
    plain = plan_pass_budgets(resolve_declared_passes(record[:1] + [{'id': 'pass-2', 'init': record[1]['init']}], {'steps': 8}),
                              _media_document(), frames=39)
    assert plain['passes'][1]['planned']['frames'] == 39


def test_a_media_transform_workload_is_counted_in_sources_and_totals():
    document = _media_document(at='after_decode')
    record = [{'id': 'pass-1'}, {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'}}]
    budget = plan_pass_budgets(resolve_declared_passes(record, {'steps': 8}), document, frames=39)
    first, last = budget['passes']
    # runs once, after the final decode
    assert first['sources'] == []
    assert last['sources'] == [{'provider': 'fixture.media', 'for': 'pass pass-2',
                                'workload': {key: WORKLOAD[key] for key in WORKLOAD}}]
    assert last['planned'] == {'frames': 39, 'windows': 2, 'model_calls': 10, 'pixels': 39 * 100 * 2,
                               'tiles': 39 * 4 * 2, 'scratch_bytes': 1000}
    assert budget['totals']['windows'] == 2 and budget['totals']['model_calls'] == 18
    init = plan_pass_budgets(resolve_declared_passes(record, {'steps': 8}), _media_document(), frames=39)
    assert [len(row['sources']) for row in init['passes']] == [0, 1]


def _costed(cost, *, steps):
    """One pass naming one provider whose footprint declares ``cost`` evaluations per job step."""
    provider = _socket_provider('loop')
    fields = {**provider.fields, 'workload': {**WORKLOAD, 'windows': 1, 'model_calls': 0}}
    document = {'providers': [{'id': provider.id, 'fields': fields}], 'selected': [provider.id],
                'footprints': {provider.id: {'cost': cost}}}
    return document, lambda sampling_steps, budget=None: resolve_declared_passes(
        [{'id': 'pass-0'}, {'id': 'pass-1', 'sampling': {'steps': sampling_steps}, 'providers': [provider.id],
                            **({'budget': budget} if budget else {})}], {'steps': steps})


def test_planned_model_calls_scale_with_the_pass_steps_and_include_provider_cost():
    document, declare = _costed([2.0] * 8, steps=8)
    for steps in (8, 20, 200):
        _, row = plan_pass_budgets(declare(steps), document, frames=39)['passes']
        # one evaluation per sampler step plus the provider's two extra evaluations per step
        assert row['planned']['model_calls'] == 3 * steps
        assert row['sampler'] == {'steps': steps, 'extra_evaluations': 2 * steps, 'model_calls': 3 * steps}
        assert row['ceiling']['max_model_calls'] == 3 * steps
    # a per-step schedule is read at the same point of a pass with another step count
    document, declare = _costed([0, 0, 0, 0, 4, 4, 4, 4], steps=8)
    _, row = plan_pass_budgets(declare(16), document, frames=39)['passes']
    assert row['sampler'] == {'steps': 16, 'extra_evaluations': 32, 'model_calls': 48}
    # a fractional cost rounds up, so the bound never undercounts
    document, declare = _costed([0.25] * 8, steps=8)
    _, row = plan_pass_budgets(declare(10), document, frames=39)['passes']
    assert row['sampler']['extra_evaluations'] == 3


def test_raising_steps_past_the_ceiling_is_refused_before_claim(tmp_path, monkeypatch):
    document, declare = _costed([1.0] * 8, steps=8)
    budget = {'max_frames': 345, 'max_model_calls': 40}
    assert plan_pass_budgets(declare(20, budget), document, frames=39)['passes'][1]['planned']['model_calls'] == 40
    with pytest.raises(ValueError, match=r'pass-1: planned 42 model calls exceed the consented ceiling of 40 '
                                         r'\(21 sampler steps \+ 21 provider evaluations \+ 0 declared workload calls\)'):
        plan_pass_budgets(declare(21, budget), document, frames=39)
    # the same refusal through a full compile, before anything is claimed
    record = passes(budget={'max_frames': 345, 'max_model_calls': 12}, second={'sampling': {'steps': 11}})
    with pytest.raises(CompilationError, match=r'pass-2: planned 13 model calls exceed the consented ceiling of 12 '
                                               r'\(11 sampler steps'):
        planned(tmp_path, monkeypatch, record)


def test_a_provider_without_a_recorded_footprint_is_unbounded():
    document, declare = _costed([0.0] * 8, steps=8)
    document['footprints'] = {}
    with pytest.raises(ValueError, match='fixture.loop: the admitted snapshot records no footprint'):
        plan_pass_budgets(declare(8), document, frames=39)


def test_an_action_must_be_declared_by_a_selected_provider(tmp_path, monkeypatch):
    other = action_provider('fixture.other')
    with pytest.raises(CompilationError, match='pass-2: action jerk names fixture.jerk, which no selected provider declares'):
        planned(tmp_path, monkeypatch, passes(budget={'max_frames': 345, 'max_model_calls': 12}), provider=other)


@pytest.mark.parametrize('record, match', [
    ({'budget': {'max_frames': 10}}, 'budget must be exactly'),
    ({'budget': {'max_frames': 10, 'max_model_calls': 0}}, 'positive integers'),
    ({'budget': {'max_frames': True, 'max_model_calls': 1}}, 'positive integers'),
    ({'actions': [{**JERK, 'after': 'pass-2'}]}, 'reads .pass-2., which does not run before pass-2'),
    ({'actions': [{**JERK, 'after': 'missing'}]}, 'reads .missing., which does not run before'),
    ({'actions': [{**JERK, 'emits': 'latent'}]}, 'emits must be one of'),
    ({'actions': [{**JERK, 'action': 'jerk'}]}, 'must be a qualified action id'),
    ({'actions': [{'id': 'jerk'}]}, 'must be exactly'),
    ({'actions': [JERK, JERK]}, 'Duplicate action id'),
])
def test_pass_budget_and_action_records_are_validated(record, match):
    with pytest.raises(H3SpecError, match=match):
        resolve_declared_passes([{'id': 'pass-1'}, {'id': 'pass-2', **record}], {})


def test_an_action_may_read_any_earlier_pass_not_only_the_previous_one(tmp_path, monkeypatch):
    record = [{'id': 'pass-1'}, {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'}},
              {'id': 'pass-3', 'init': {'pass': 'pass-2', 'output': 'latent'},
               'budget': {'max_frames': 345, 'max_model_calls': 12}, 'actions': [{**JERK, 'emits': 'data'}]}]
    budget = planned(tmp_path, monkeypatch, record)
    assert [row['pass'] for row in budget['passes']] == ['pass-1', 'pass-2', 'pass-3']
    third = budget['passes'][2]
    # Data does not stretch the pass: it stays at the ordinary frame count.
    assert third['planned']['frames'] == budget['passes'][0]['planned']['frames']
    assert third['actions'][0]['after'] == 'pass-1'


# --- run time: actions after a pass feed the next pass, and measured work is bounded ---

class Driver:
    """Dispatch passes in order, as the runtime does; record each sampler it starts."""

    def __init__(self, budget, declared, runners):
        self.budget, self.declared, self.runners = budget, declared, runners
        self.dispatched, self.emitted = [], {}
        self.outputs = {}

    def run(self):
        for declared in self.declared:
            if declared.actions:
                self.emitted[declared.id] = run_pass_actions(self.budget, declared, self.outputs, self.runners)
            self.dispatched.append(declared.id)  # the sampler would run here
            self.outputs[declared.id] = f'{declared.id}-output'
        return self


def stretch(factor, *, calls=1, windows=2):
    def run(output, parameters):
        assert output == 'pass-1-output'  # the action reads the pass it names
        return ActionEmission('hold_map', {'holds': [factor] * 124, 'world_len': 124}, calls, windows)
    return run


def runtime_plan(tmp_path, monkeypatch, ceiling):
    budget = planned(tmp_path, monkeypatch, passes(budget={'max_frames': ceiling, 'max_model_calls': 12}))
    return budget, resolve_declared_passes(passes(budget={'max_frames': ceiling, 'max_model_calls': 12}), {'steps': 8})


def test_an_action_after_pass_one_emits_the_hold_map_pass_two_consumes(tmp_path, monkeypatch):
    budget, declared = runtime_plan(tmp_path, monkeypatch, 345)
    driver = Driver(budget, declared, {'fixture.jerk': stretch(2)}).run()
    assert driver.dispatched == ['pass-1', 'pass-2']
    result = driver.emitted['pass-2']['jerk']
    # 124 world frames held twice sample 248 frames, padded to the next native run (5 + 17k).
    assert result.kind == 'hold_map' and result.frames == smallest_h3_run_at_least(248) == 260
    assert result.clock.padding_frames == 12 and result.clock.canvas_frames == 124
    assert result.clock.delivered_length == 124
    assert len(result.clock.recovery(path='test')) == 124
    assert 'pass-1' not in driver.emitted


def test_a_measured_stretch_above_the_limit_stops_before_the_second_sampler(tmp_path, monkeypatch):
    # 124 frames held three times sample 372, padded to 379, above the 345 a clip once grew to.
    budget, declared = runtime_plan(tmp_path, monkeypatch, 345)
    driver = Driver(budget, declared, {'fixture.jerk': stretch(3)})
    with pytest.raises(ValueError, match='pass-2: measured stretch of 379 frames exceeds the accepted ceiling of 345; '
                                         'the pass is not dispatched'):
        driver.run()
    assert driver.dispatched == ['pass-1']
    assert 'pass-2' not in driver.emitted


def test_the_stretch_at_exactly_the_ceiling_runs(tmp_path, monkeypatch):
    budget, declared = runtime_plan(tmp_path, monkeypatch, 260)
    assert Driver(budget, declared, {'fixture.jerk': stretch(2)}).run().dispatched == ['pass-1', 'pass-2']
    budget, declared = runtime_plan(tmp_path / 'under', monkeypatch, 259)
    driver = Driver(budget, declared, {'fixture.jerk': stretch(2)})
    with pytest.raises(ValueError, match='measured stretch of 260 frames exceeds the accepted ceiling of 259'):
        driver.run()
    assert driver.dispatched == ['pass-1']


@pytest.mark.parametrize('emission, match', [
    (ActionEmission('data', {}, 0, 1), 'action emitted data but declared hold_map'),
    (ActionEmission('hold_map', {'holds': [1] * 124}, 0, 3), '3 windows exceed the declared bound of 2'),
    (ActionEmission('hold_map', {'holds': [1] * 124}, 5, 2), '5 model calls exceed the declared bound of 2 for 2 windows'),
    (ActionEmission('hold_map', {'holds': [1] * 124, 'world_len': 5}, 1, 1), 'does not match 124 holds'),
    (ActionEmission('hold_map', {'holds': [0] * 124}, 1, 1), 'hold factors must be positive integers'),
])
def test_an_action_cannot_exceed_what_its_provider_declared(tmp_path, monkeypatch, emission, match):
    budget, declared = runtime_plan(tmp_path, monkeypatch, 345)
    driver = Driver(budget, declared, {'fixture.jerk': lambda output, parameters: emission})
    with pytest.raises(ValueError, match=match):
        driver.run()
    assert driver.dispatched == ['pass-1']


def test_a_missing_runner_or_output_is_refused(tmp_path, monkeypatch):
    budget, declared = runtime_plan(tmp_path, monkeypatch, 345)
    with pytest.raises(ValueError, match='action jerk has no runner for fixture.jerk'):
        Driver(budget, declared, {}).run()
    with pytest.raises(ValueError, match='reads pass-1, which has produced no output'):
        run_pass_actions(budget, declared[1], {}, {'fixture.jerk': stretch(1)})
    with pytest.raises(ValueError, match='must return an ActionEmission'):
        Driver(budget, declared, {'fixture.jerk': lambda output, parameters: {}}).run()


def test_guard_bounds_any_measured_pass_including_a_media_stretch(tmp_path, monkeypatch):
    budget, _ = runtime_plan(tmp_path, monkeypatch, 345)
    guard_pass_start(budget, 'pass-2', frames=345, model_calls=12)
    with pytest.raises(ValueError, match='measured stretch of 346 frames'):
        guard_pass_start(budget, 'pass-2', frames=346)
    with pytest.raises(ValueError, match='13 model calls exceed the accepted ceiling of 12'):
        guard_pass_start(budget, 'pass-2', frames=10, model_calls=13)
    with pytest.raises(ValueError, match='pass-3: pass has no budget'):
        guard_pass_start(budget, 'pass-3', frames=10)
    with pytest.raises(ValueError, match='positive integer'):
        guard_pass_start(budget, 'pass-2', frames=0)


def test_run_time_counts_the_sampler_steps_and_provider_cost_against_the_ceiling(tmp_path, monkeypatch):
    budget, declared = runtime_plan(tmp_path, monkeypatch, 345)
    assert budget['passes'][1]['sampler'] == {'steps': 8, 'extra_evaluations': 0, 'model_calls': 8}
    tight = copy.deepcopy(budget)
    tight['passes'][1]['ceiling']['max_model_calls'] = 9
    # 8 sampler steps + the action's 2 measured calls is 10: refused before the sampler is dispatched
    driver = Driver(tight, declared, {'fixture.jerk': stretch(2, calls=2)})
    with pytest.raises(ValueError, match='pass-2: 10 model calls exceed the accepted ceiling of 9'):
        driver.run()
    assert driver.dispatched == ['pass-1']
