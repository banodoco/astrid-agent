"""HP-7: bounded repeat for windows and extend."""
from __future__ import annotations

import hashlib
import json

import pytest

from astrid.packs.h3_av.shared.budget import plan_pass_budgets
from PIL import Image

from astrid.packs.h3_av.shared.compile import CompilationError, compile_job
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.planner import _declared_pass_view
from astrid.packs.h3_av.shared.spec import H3SpecError, PassRepeat, resolve_declared_passes
from astrid.packs.h3_av.shared.timing import SampledClock
from astrid.packs.h3_av.shared.windows import plan_windows
from tests.packs.h3_av.test_hp_1 import _compile
from tests.packs.h3_av.test_socket_assembly import _admit_fixture

W = 124  # smallest_h3_run_at_least(124): an ordinary pass's sampled frames
EMPTY = {'providers': [], 'selected': []}
STEPS = 8  # sampler steps of every pass: one model call each
BUDGET = {'max_frames': 372, 'max_model_calls': 3 * STEPS}  # three windows
HOLD_MAP = {'id': 'jerk', 'action': 'fixture.jerk', 'after': 'pass-1', 'emits': 'hold_map'}
WORKLOAD = {'windows': 2, 'model_calls': 1, 'pixels': 100, 'tiles': 4, 'scratch_bytes': 1000}


def _repeat(count=3, carry=0, budget=BUDGET):
    return resolve_declared_passes(
        [{'id': 'pass-1', 'budget': budget, 'repeat': {'count': count, 'carry': carry}}],
        {'seed': 11, 'steps': STEPS})


def _clip_outputs(plan, clip):
    """Each window's decoded output: the clip frames it sampled."""
    return [list(clip[window.start:window.stop]) for window in plan.windows]


# --- the window plan: overlapping windows on one clip clock ---

@pytest.mark.parametrize('carry', [0, 17])
def test_windows_overlap_by_the_carry_and_deliver_one_contiguous_clip(carry):
    plan = plan_windows(3, carry, W, 11, path='pass-1.repeat')
    assert (plan.count, plan.carry, plan.window_frames) == (3, carry, W)
    assert plan.delivered_frames == 3 * W - 2 * carry
    assert [window.index for window in plan.windows] == [0, 1, 2]
    assert [window.seed for window in plan.windows] == [11, 12, 13]  # pass seed + i
    stride = W - carry
    assert [(window.start, window.stop) for window in plan.windows] == [
        (0, W), (stride, stride + W), (2 * stride, 2 * stride + W)]
    assert [window.trim for window in plan.windows] == [0, carry, carry]
    assert [window.carry_in for window in plan.windows] == [0, carry, carry]
    delivered = [window.delivered for window in plan.windows]
    assert delivered == [(0, W), (W, stride + W), (stride + W, plan.delivered_frames)]
    # carried context is delivered once: the ranges abut and cover the clip
    assert [frame for first, stop in delivered for frame in range(first, stop)] == list(range(plan.delivered_frames))
    assert plan.record() == {'count': 3, 'carry': carry, 'window_frames': W,
                             'delivered_frames': plan.delivered_frames,
                             'windows': [window.record() for window in plan.windows]}


def test_deliver_trims_each_carried_head_and_checks_the_length():
    plan = plan_windows(3, 17, W, 11, path='pass-1.repeat')
    clip = list(range(600))
    outputs = _clip_outputs(plan, clip)
    delivered = plan.deliver(outputs)
    assert len(delivered) == plan.delivered_frames == 338
    assert delivered == list(range(338))  # no frame is delivered twice
    # the carried head of window i is the tail of window i-1
    for index in (1, 2):
        first, stop = plan.carry_source(index)
        assert (first, stop) == (W - 17, W)
        assert outputs[index][:17] == outputs[index - 1][first:stop]


def test_deliver_refuses_a_mismatched_carried_head_and_a_wrong_length():
    plan = plan_windows(3, 17, W, 11, path='pass-1.repeat')
    outputs = _clip_outputs(plan, list(range(600)))
    outputs[1][0] = 'not the carried frame'
    with pytest.raises(ValueError, match='window 1 does not start with the carried context of window 0'):
        plan.deliver(outputs)
    outputs = _clip_outputs(plan, list(range(600)))
    outputs[2] = outputs[2][:-1]
    with pytest.raises(ValueError, match='window 2 produced 123 frames but sampled 124'):
        plan.deliver(outputs)
    with pytest.raises(ValueError, match='one output per window: 3 windows, 2 outputs'):
        plan.deliver(outputs[:2])
    outputs = _clip_outputs(plan, list(range(600)))
    outputs[1] = outputs[1][1:] + [999]  # right length, but its carried head is not window 0's tail
    with pytest.raises(ValueError, match='window 1 does not start with the carried context of window 0'):
        plan.deliver(outputs)


def test_carry_source_is_refused_without_a_previous_window_or_carry():
    plan = plan_windows(3, 17, W, 11, path='pass-1.repeat')
    assert plan.carry_source(1) == (107, 124) == plan.carry_source(2)
    with pytest.raises(ValueError, match='window 0 .* has no carried context'):
        plan.carry_source(0)
    with pytest.raises(ValueError, match='carry is 0'):
        plan_windows(3, 0, W, 11, path='pass-1.repeat').carry_source(1)
    with pytest.raises(ValueError, match='outside the repeated pass'):
        plan.carry_source(3)


@pytest.mark.parametrize('arguments, match', [
    ((1, 0, W, 11), 'repeat count must be an integer from 2 to 16'),
    ((17, 0, W, 11), 'repeat count must be an integer from 2 to 16'),
    ((True, 0, W, 11), 'repeat count must be an integer from 2 to 16'),
    ((3.0, 0, W, 11), 'repeat count must be an integer from 2 to 16'),
    ((3, W, W, 11), 'carry must be an integer from 0 to 123'),
    ((3, -1, W, 11), 'carry must be an integer from 0 to 123'),
    ((3, True, W, 11), 'carry must be an integer from 0 to 123'),
    ((3, 0, 0, 11), 'window length must be a positive integer'),
    ((3, 0, W, -1), 'window seeds must start from a non-negative integer'),
    ((3, 0, W, True), 'window seeds must start from a non-negative integer'),
])
def test_an_unbounded_window_plan_is_refused_with_its_path(arguments, match):
    with pytest.raises(ValueError, match=rf'pass-1\.repeat: {match}'):
        plan_windows(*arguments, path='pass-1.repeat')


# --- the clip clock: a clip-keyed curve keeps running across windows ---

def test_each_window_reads_clip_frames_so_a_clip_curve_does_not_restart():
    plan = plan_windows(3, 17, W, 11, path='pass-1.repeat')
    total = plan.delivered_frames
    keys = [[0, 0], [100, 50], [total, total]]  # piecewise linear over the whole clip
    whole = SampledClock.from_frame_map(range(total), canvas_frames=total, padding_frames=0, path='clip')
    expected = whole.evaluate_curve(keys, path='clip')
    for window in plan.windows:
        clock = plan.clock(window.index, path='pass-1.repeat')
        assert clock.canvas_frames == total and clock.padding_frames == 0
        assert list(clock.reads) == list(range(window.start, window.stop))
        assert list(plan.curve(window.index, keys, path='pass-1.repeat')) == list(expected[window.start:window.stop])
    # the overlap slots of window i are the tail slots of window i-1
    for index in (1, 2):
        assert plan.clock(index, path='p').reads[:17] == plan.clock(index - 1, path='p').reads[-17:]
    # a curve restarted on range(W) would answer with the clip's opening frames
    restart = SampledClock.from_frame_map(range(W), canvas_frames=W, padding_frames=0, path='restart')
    restarting = restart.evaluate_curve(keys, path='restart')
    assert list(plan.curve(1, keys, path='pass-1.repeat')) != list(restarting)
    assert restarting[0] == expected[0] and restarting[0] != expected[plan.windows[1].start]


def test_the_last_window_ends_on_the_delivered_canvas():
    plan = plan_windows(3, 17, W, 11, path='pass-1.repeat')
    last = plan.clock(2, path='pass-1.repeat')
    assert last.canvas_frames == plan.delivered_frames == 338
    assert last.reads[-1] == 337
    with pytest.raises(ValueError, match="window 3 is outside the repeated pass"):
        plan.clock(3, path='pass-1.repeat')


# --- spec: repeat is a bounded, consented, final-pass declaration ---

@pytest.mark.parametrize('repeat, match', [
    ({}, 'must be exactly'),
    (None, 'must be exactly'),
    ({'carry': 0}, 'must be exactly'),
    ({'count': True, 'carry': 0}, 'integer from 2 to 16'),
    ({'count': 3.0, 'carry': 0}, 'integer from 2 to 16'),
    ({'count': '3', 'carry': 0}, 'integer from 2 to 16'),
    ({'count': 1, 'carry': 0}, 'integer from 2 to 16'),
    ({'count': 17, 'carry': 0}, 'integer from 2 to 16'),
    ({'count': 3, 'carry': 0, 'stride': 5}, 'must be exactly'),
    ({'count': 3, 'carry': -1}, 'non-negative integer'),
    ({'count': 3, 'carry': 1.5}, 'non-negative integer'),
])
def test_an_unbounded_or_malformed_repeat_is_refused(repeat, match):
    with pytest.raises(H3SpecError, match=match) as caught:
        resolve_declared_passes([{'id': 'pass-1'},
                                 {'id': 'pass-2', 'budget': BUDGET, 'repeat': repeat}], {'seed': 11})
    assert caught.value.field.startswith('job.passes[1].repeat')


def test_repeat_needs_a_budget_and_the_last_pass():
    with pytest.raises(H3SpecError, match='job.passes\\[1\\] declares repeat without a budget, so its work is unconsented'):
        resolve_declared_passes([{'id': 'pass-1'},
                                 {'id': 'pass-2', 'repeat': {'count': 3, 'carry': 0}}], {'seed': 11})
    with pytest.raises(H3SpecError, match='job.passes\\[0\\] declares repeat but is not the last pass'):
        resolve_declared_passes([{'id': 'pass-1', 'budget': BUDGET, 'repeat': {'count': 3, 'carry': 0}},
                                 {'id': 'pass-2'}], {'seed': 11})


def test_a_repeated_pass_may_not_consume_a_hold_map():
    with pytest.raises(H3SpecError, match='job.passes\\[1\\] declares repeat and a hold-map action'):
        resolve_declared_passes([{'id': 'pass-1'},
                                 {'id': 'pass-2', 'budget': BUDGET, 'repeat': {'count': 3, 'carry': 0},
                                  'actions': [HOLD_MAP]}], {'seed': 11})


def test_a_single_pass_with_repeat_is_validated_and_resolved():
    declared, = _repeat(carry=17)
    assert declared.id == 'pass-1'
    assert (declared.repeat.count, declared.repeat.carry) == (3, 17)
    assert declared.budget == BUDGET
    assert declared.record()['repeat'] == {'count': 3, 'carry': 17}
    assert PassRepeat(**declared.record()['repeat']) == declared.repeat  # the record round-trips
    # a bare single pass is the default job; any other record is validated like a longer list
    plain, = resolve_declared_passes([{'id': 'pass-1'}], {})
    assert plain.repeat is None and 'repeat' not in plain.record()
    with pytest.raises(H3SpecError, match='unsupported fields'):
        resolve_declared_passes([{'id': 'pass-1', 'unsupported': 1}], {})


def test_the_planner_reports_a_single_repeated_pass():
    job = {'sampling': {'seed': 11},
           'passes': [{'id': 'pass-1', 'budget': BUDGET, 'repeat': {'count': 3, 'carry': 17}}]}
    view = _declared_pass_view({'job': job})
    assert [row['id'] for row in view] == ['pass-1']
    assert view[0]['repeat'] == {'count': 3, 'carry': 17}
    assert _declared_pass_view({'job': {'sampling': {}, 'passes': [{'id': 'pass-1'}]}}) == []


# --- budget: every window's work is counted against one consent ---

def test_three_affordable_windows_above_the_consent_are_refused_together():
    with pytest.raises(ValueError, match='pass-1: repeat of 3 windows plans 372 frames \\(124 each\\), '
                                         'exceeding the consented ceiling of 300'):
        plan_pass_budgets(_repeat(budget={'max_frames': 300, 'max_model_calls': 24}), EMPTY, frames=W)
    with pytest.raises(ValueError, match='pass-1: repeat of 3 windows plans 24 model calls \\(8 each: '
                                         '8 sampler steps \\+ 0 provider evaluations \\+ 0 declared workload calls\\), '
                                         'exceeding the consented ceiling of 23'):
        plan_pass_budgets(_repeat(budget={'max_frames': 372, 'max_model_calls': 23}), EMPTY, frames=W)


def test_a_repeated_pass_plans_the_total_and_shows_its_windows():
    budget = plan_pass_budgets(_repeat(carry=17), EMPTY, frames=W)
    row, = budget['passes']
    assert row['planned']['frames'] == 3 * W == 372
    assert row['planned']['model_calls'] == 3 * STEPS
    assert row['sampler'] == {'steps': STEPS, 'extra_evaluations': 0, 'model_calls': STEPS}
    assert row['ceiling'] == BUDGET and row['declared'] is True
    assert row['repeat'] == plan_windows(3, 17, W, 11, path='pass-1.repeat').record()
    assert [window['index'] for window in row['repeat']['windows']] == [0, 1, 2]
    assert row['repeat']['delivered_frames'] == 338
    assert budget['totals']['frames'] == 372
    assert budget['consent']['repeats'] == {'pass-1': {'count': 3, 'carry': 17}}
    assert budget['consent']['ceilings'] == {'pass-1': BUDGET}


def test_consent_covers_the_window_count_and_is_unchanged_without_repeat():
    def digest(count):
        declared = _repeat(count=count, budget={'max_frames': 800, 'max_model_calls': 40})
        return plan_pass_budgets(declared, EMPTY, frames=W)['consent']['digest']
    assert digest(3) != digest(4)  # same ceilings, a different consented count
    declared = resolve_declared_passes([{'id': 'pass-1'}, {'id': 'pass-2', 'budget': BUDGET}],
                                       {'seed': 11, 'steps': STEPS})
    consent = plan_pass_budgets(declared, EMPTY, frames=W)['consent']
    assert 'repeats' not in consent
    # the pre-change formula: only the ceilings, exactly as before repeat existed
    assert consent['digest'] == hashlib.sha256(json.dumps(
        consent['ceilings'], sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def test_each_window_repeats_the_work_the_pass_pulls_in():
    document = {'providers': [{'id': 'fixture.jerk', 'fields': {'workload': WORKLOAD, 'sockets': ()}}],
                'selected': ['fixture.jerk'], 'footprints': {'fixture.jerk': {'cost': [1.0] * STEPS}}}
    declared = resolve_declared_passes(
        [{'id': 'pass-1', 'budget': {'max_frames': 372, 'max_model_calls': 54}, 'providers': ['fixture.jerk'],
          'repeat': {'count': 3, 'carry': 0}}], {'seed': 11, 'steps': STEPS})
    row, = plan_pass_budgets(declared, document, frames=W)['passes']
    # per window: 8 sampler steps + 8 provider evaluations + 2 declared workload calls, three times
    assert row['planned'] == {'frames': 372, 'windows': 6, 'model_calls': 3 * (STEPS + STEPS + 2),
                               'pixels': W * 100 * 2 * 3, 'tiles': W * 4 * 2 * 3,
                               'scratch_bytes': 1000}  # scratch is a peak, not a sum
    assert row['sources'][0]['workload'] == {'windows': 2, 'model_calls': 1, 'pixels': 100, 'tiles': 4,
                                              'scratch_bytes': 1000}


def test_a_declared_repeat_pass_is_planned_by_a_full_compile(tmp_path):
    record = [{'id': 'pass-1'},
              {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'latent'},
               'budget': {'max_frames': 372, 'max_model_calls': 24}, 'repeat': {'count': 3, 'carry': 17}}]
    result, _ = _compile(tmp_path, record)
    budget = result['capabilities']['budget']
    first, second = budget['passes']
    assert second['planned']['frames'] == 3 * first['planned']['frames']
    assert second['repeat']['delivered_frames'] == 3 * first['planned']['frames'] - 2 * 17
    assert budget['consent']['repeats'] == {'pass-2': {'count': 3, 'carry': 17}}
    assert [(row['repeat']['count'], row['repeat']['carry'])
            for row in result['capabilities']['passes'] if 'repeat' in row] == [(3, 17)]


# --- part B: repeat windows compiled into the sampled graph ---

RUN_BUDGET = {'max_frames': 117, 'max_model_calls': 24}  # three windows of the sampled run
WINDOW = 39  # smallest_h3_run_at_least(24): the sampled frames of one window


def _repeat_pass(count=3, carry=17, budget=RUN_BUDGET, **changes):
    return {'id': 'pass-1', 'budget': budget, 'repeat': {'count': count, 'carry': carry}, **changes}


def _windows(result):
    record, = [row for row in result['capabilities']['passes'] if 'repeat' in row]
    return record['repeat']


def _class(graph, name):
    return [key for key, row in graph.items() if row['class_type'] == name]


def _combine(graph):
    combine, = _class(graph, 'VHS_VideoCombine')
    return graph[combine]


def test_three_carry_windows_sample_in_order_and_deliver_one_clip(tmp_path):
    result, graph = _compile(tmp_path, [_repeat_pass(carry=17)])
    samplers = _class(graph, 'SamplerCustomAdvanced')
    assert samplers == ['8', 'sample::pass-1.w1', 'sample::pass-1.w2']
    plan = _windows(result)
    assert plan['delivered_frames'] == 3 * WINDOW - 2 * 17 == 83
    assert result['capabilities']['repeat_delivered_frames'] == plan['delivered_frames']
    assert result['limitations'][-1].startswith('bounded repeat windows')
    assert 'single pass' not in ' '.join(result['limitations'])

    # window 0 samples the pass's own empty latent
    assert graph[samplers[0]]['inputs']['latent_image'] == ['target', 1]
    decoded, decoded_audio = {}, {}
    for klass, target in (('VAEDecode', decoded), ('VAEDecodeAudio', decoded_audio)):
        for key, row in graph.items():
            if row['class_type'] == klass:
                target[next(index for index, sampler in enumerate(samplers)
                             if row['inputs']['samples'][0] == sampler)] = key
    assert set(decoded) == set(decoded_audio) == {0, 1, 2}
    assert decoded[0] == '9' and decoded[1] == 'init_decoded::pass-1.w2'
    assert decoded_audio[0] == '10' and decoded_audio[1] == 'init_audio::pass-1.w2'
    for index in (1, 2):
        window = graph[samplers[index]]
        mask = graph[window['inputs']['latent_image'][0]]
        assert mask['class_type'] == 'MiniMaxH3SetAVNoiseMask'
        encode = graph[mask['inputs']['latent'][0]]
        assert encode['class_type'] == 'H3V2VGranularFractionalDenoise'
        assert encode['inputs']['source_fit'] == 'start'
        frames = graph[encode['inputs']['source_frames'][0]]
        sound = graph[encode['inputs']['source_audio'][0]]
        assert frames['class_type'] == 'ImageFromBatch'
        assert (frames['inputs']['batch_index'], frames['inputs']['length']) == (WINDOW - 17, 17)
        assert (sound['inputs']['start_index'], sound['inputs']['duration']) == ((WINDOW - 17) / 24, 17 / 24)
        # the tail comes from the previous window's decode
        assert frames['inputs']['image'] == [decoded[index - 1], 0]
        assert sound['inputs']['audio'] == [decoded_audio[index - 1], 0]

    assert [graph[node]['inputs']['noise_seed'] for node in _class(graph, 'RandomNoise')] == [
        123456789, 123456790, 123456791]
    assert graph[samplers[1]]['inputs']['noise'] == ['noise::pass-1.w1', 0]
    assert graph[samplers[2]]['inputs']['noise'] == ['noise::pass-1.w2', 0]

    # delivery trims each carried head and concatenates the windows in order
    trims = {key: row for key, row in graph.items() if key.startswith('trim::')}
    assert sorted(trims) == ['trim::pass-1.w1', 'trim::pass-1.w2']
    for row in trims.values():
        assert (row['inputs']['batch_index'], row['inputs']['length']) == (17, WINDOW - 17)
    audio_trims = {key: row for key, row in graph.items() if key.startswith('trim_audio::')}
    assert sorted(audio_trims) == ['trim_audio::pass-1.w1', 'trim_audio::pass-1.w2']
    for row in audio_trims.values():
        assert (row['inputs']['start_index'], row['inputs']['duration']) == (17 / 24, (WINDOW - 17) / 24)
    concats = [key for key in _class(graph, 'ImageBatch') if key.startswith('concat::')]
    assert concats == ['concat::pass-1.w1', 'concat::pass-1.w2']
    assert graph[concats[0]]['inputs'] == {'image1': ['9', 0], 'image2': ['trim::pass-1.w1', 0]}
    assert graph[concats[1]]['inputs'] == {'image1': [concats[0], 0], 'image2': ['trim::pass-1.w2', 0]}
    assert _combine(graph)['inputs']['images'] == [concats[-1], 0]
    assert _combine(graph)['inputs']['audio'] == ['concat_audio::pass-1.w2', 0]

    receipt, = [row for row in result['capabilities']['passes'] if 'repeat' in row]
    assert receipt['repeat']['windows'][1]['sampler_node'] == samplers[1]
    assert receipt['repeat']['windows'][1]['init_encoding'] == {
        'node': 'H3V2VGranularFractionalDenoise', 'status': 'structure_only'}
    assert 'init_encoding' not in receipt['repeat']['windows'][0]


def _slots(graph, ref):
    """Per-frame values of a compiled MASK/IMAGE built from solid masks, repeats and joins."""
    row = graph[ref[0]]
    inputs, klass = row['inputs'], row['class_type']
    if klass == 'SolidMask':
        return [inputs['value']]
    if klass in ('ImageToMask', 'MaskToImage'):
        return _slots(graph, inputs['image' if klass == 'ImageToMask' else 'mask'])
    if klass == 'RepeatImageBatch':
        return _slots(graph, inputs['image']) * inputs['amount']
    assert klass == 'ImageBatch'
    return _slots(graph, inputs['image1']) + _slots(graph, inputs['image2'])


def _window_masks(graph, sampler):
    """The picture and sound denoise strength per slot that a window's sampler is handed."""
    audio_node = graph[graph[sampler]['inputs']['latent_image'][0]]
    encode = graph[audio_node['inputs']['latent'][0]]
    assert (encode['inputs']['inside_strength'], encode['inputs']['outside_strength']) == (1, 0)
    return _slots(graph, encode['inputs']['source_mask']), _slots(graph, audio_node['inputs']['audio_mask'])


@pytest.mark.parametrize('carry', [1, 17])
def test_carried_windows_keep_the_carry_slots_and_regenerate_the_rest(tmp_path, carry):
    _, graph = _compile(tmp_path, [_repeat_pass(carry=carry)])
    samplers = _class(graph, 'SamplerCustomAdvanced')
    for sampler in samplers[1:]:
        picture, sound = _window_masks(graph, sampler)
        assert picture == sound == [0.0] * carry + [1.0] * (WINDOW - carry)


@pytest.mark.parametrize('carry', [1, 17])
def test_a_mask_respecting_sampler_gives_windows_that_deliver_one_clip(tmp_path, carry):
    result, graph = _compile(tmp_path, [_repeat_pass(carry=carry)])
    plan = plan_windows(3, carry, WINDOW, 123456789, path='pass-1.repeat')
    samplers = _class(graph, 'SamplerCustomAdvanced')
    for stream in (0, 1):  # picture, then sound
        outputs = [[('window', 0, slot) for slot in range(WINDOW)]]
        for index in (1, 2):
            strength = _window_masks(graph, samplers[index])[stream]
            tail = outputs[-1][WINDOW - carry:]
            # a slot at strength 0 keeps the carried frame; any other regenerates
            outputs.append([tail[slot] if value == 0 else ('window', index, slot)
                            for slot, value in enumerate(strength)])
        delivered = plan.deliver(outputs)
        assert len(delivered) == _windows(result)['delivered_frames']
        assert delivered[:WINDOW] == outputs[0]
        # the clip is continuous: each seam keeps the earlier window's own frames
        assert delivered[WINDOW - carry:WINDOW] == outputs[0][WINDOW - carry:]


def test_an_all_regenerate_head_is_refused_by_delivery():
    plan = plan_windows(2, 17, WINDOW, 11, path='pass-1.repeat')
    outputs = [[('window', index, slot) for slot in range(WINDOW)] for index in (0, 1)]
    with pytest.raises(ValueError, match='does not start with the carried context'):
        plan.deliver(outputs)


def test_zero_carry_windows_start_empty_and_deliver_every_frame(tmp_path):
    result, graph = _compile(tmp_path, [_repeat_pass(carry=0)])
    samplers = _class(graph, 'SamplerCustomAdvanced')
    assert samplers == ['8', 'sample::pass-1.w1', 'sample::pass-1.w2']
    for ident in samplers[1:]:
        assert graph[ident]['inputs']['latent_image'] == ['target', 1]
        assert graph[graph[ident]['inputs']['guider'][0]]['inputs']['model'] == ['6', 0]
    assert not [key for key in graph if key.startswith('trim')]
    plan = _windows(result)
    assert plan['delivered_frames'] == 3 * WINDOW
    assert result['capabilities']['repeat_delivered_frames'] == 3 * WINDOW
    assert _combine(graph)['inputs']['images'] == ['concat::pass-1.w2', 0]
    assert all('init_encoding' not in window for window in plan['windows'])


def test_one_repeat_pass_compiles_and_a_plain_pass_stays_single(tmp_path):
    result, _ = _compile(tmp_path, [_repeat_pass()])
    assert result['capabilities']['pass_count'] == 1
    receipt, = result['capabilities']['passes']
    assert receipt['id'] == 'pass-1' and receipt['repeat']['count'] == 3
    assert receipt['sampler_node'] == 'sample::pass-1.w2'
    assert result['capabilities']['budget']['passes'][0]['repeat']['delivered_frames'] == 3 * WINDOW - 34
    plain, _ = _compile(tmp_path, [{'id': 'pass-1'}], name='plain')
    assert 'passes' not in plain['capabilities']
    assert 'repeat_delivered_frames' not in plain['capabilities']
    assert 'single pass, up to 3592 frames' in plain['limitations'][-1]


def test_repeat_refusals_name_the_pass_and_the_totals(tmp_path):
    with pytest.raises(CompilationError, match='must be exactly'):
        _compile(tmp_path, [{'id': 'pass-1', 'repeat': {'carry': 17}}])
    with pytest.raises(CompilationError, match='declares repeat without a budget'):
        _compile(tmp_path, [{'id': 'pass-1', 'repeat': {'count': 3, 'carry': 17}}])
    with pytest.raises(CompilationError, match='pass-1: repeat of 3 windows plans 117 frames '
                                             '\\(39 each\\), exceeding the consented ceiling of 78'):
        _compile(tmp_path, [_repeat_pass(budget={'max_frames': 78, 'max_model_calls': 24})])
    with pytest.raises(CompilationError, match='carry must be an integer from 0 to 38'):
        _compile(tmp_path, [_repeat_pass(carry=WINDOW)])


# --- R1.17: a truncated schedule needs content to start from ------------------

KNOTS_BELOW_FULL = [0.9, 0.8, 0.7, 0.6, 0.5, 0.4, 0.3, 0.2]  # one per step, starting below 1.0


def test_a_carry_zero_repeat_may_not_start_below_full(tmp_path):
    # carry 0 leaves every window after the first starting from the empty target latent
    with pytest.raises(CompilationError, match="pass 'pass-1' repeats with carry 0"):
        _compile(tmp_path, [_repeat_pass(carry=0, denoise={'start': 0.55})])
    assert not (tmp_path / 'compiled').exists()


def test_a_carry_zero_repeat_may_not_start_from_a_knot_below_full(tmp_path):
    with pytest.raises(CompilationError, match="pass 'pass-1' repeats with carry 0"):
        _compile(tmp_path, [_repeat_pass(carry=0, denoise={'knots': KNOTS_BELOW_FULL})])


def test_a_carry_zero_repeat_starting_at_full_is_allowed(tmp_path):
    result, _ = _compile(tmp_path, [_repeat_pass(carry=0, denoise={'start': 1.0})])
    assert _windows(result)['carry'] == 0


def test_repeat_refuses_a_provider_that_declares_clocks(tmp_path, monkeypatch):
    from tests.packs.h3_av.test_hp_1 import _providers
    from tests.packs.h3_av.test_socket_assembly import _socket_provider

    provider = _socket_provider('model', anchor='before_sample')
    inputs = _providers(monkeypatch, provider)
    with pytest.raises(CompilationError, match='repeat windows evaluate clip-time through the window clock; '
                                             'provider fixture.model declares clock-typed parameters'):
        _compile(tmp_path, [_repeat_pass(providers=['fixture.model'])], inputs)


def test_repeat_windows_keep_a_clip_keyed_curve_continuous(tmp_path):
    result, _ = _compile(tmp_path, [_repeat_pass(carry=17)])
    record = _windows(result)
    plan = plan_windows(record['count'], record['carry'], record['window_frames'],
                        record['windows'][0]['seed'], path='pass-1.repeat')
    rebuilt = plan.record()
    assert {key: value for key, value in rebuilt.items() if key != 'windows'} == {
        key: value for key, value in record.items() if key != 'windows'}
    keys = [[0, 0], [record['delivered_frames'], record['delivered_frames']]]
    curves = [plan.curve(index, keys, path=f'window {index}') for index in range(plan.count)]
    # one curve keyed over the whole clip: each window reads the clip frames it
    # samples, so the overlap continues the previous window instead of restarting
    assert curves[1][:17] == curves[0][-17:]
    assert curves[2][:17] == curves[1][-17:]
    assert curves[1][0] == 22 and curves[2][0] == 44  # clip frames, not window-local frames
    assert curves[0][0] == 0 and curves[2][-1] == record['delivered_frames'] - 1


def _compile_guided(tmp_path, passes, provider_inputs=None):
    """Compile the HP-1 fixture job with one timed image guide at delivered frame 3."""
    tmp_path.mkdir(parents=True, exist_ok=True)
    image = tmp_path / 'guide.png'
    Image.new('RGB', (64, 64), 'teal').save(image)
    prepared = prepare_request(normalize_request({
        'version': 2, 'duration': 1, 'prompt': 'A subject waves.', 'output': {'size': [64, 64]},
        'media': [{'id': 'cue', 'asset': 'cue', 'role': 'guide', 'modality': 'image', 'at': {'frame': 3}}],
        'settings': {'turbo': {'enabled': False}},
    }), asset_map={'cue': str(image)})
    prepared['job']['passes'] = passes
    job, bindings = _admit_fixture(prepared, provider_inputs)
    assert job['guides'][0]['resolved_frame'] == 3
    return compile_job(job, bindings, tmp_path / 'compiled')


def test_a_timed_guide_cannot_ride_every_window_of_a_repeated_pass(tmp_path):
    # the guide lives in the conditioning every window reuses: frame 3 would land in each window
    with pytest.raises(CompilationError, match="pass 'pass-1' repeats, so every window would carry the guide "
                                               "at the same job frame: timed guide 'cue'"):
        _compile_guided(tmp_path, [_repeat_pass(carry=17)])
    # without the repeat the same guide compiles
    _compile_guided(tmp_path / 'plain', [{'id': 'pass-1'}])


def test_repeat_refuses_a_clock_typed_conditioning_fill_every_window_reuses(tmp_path, monkeypatch):
    from tests.packs.h3_av.test_hp_1 import _providers
    from tests.packs.h3_av.test_socket_assembly import _socket_provider

    provider = _socket_provider('conditioning')  # shared fill: lowers clock-typed `at` to a graph literal
    inputs = _providers(monkeypatch, provider)
    with pytest.raises(CompilationError, match="pass 'pass-1' cannot repeat: provider fixture.conditioning "
                                               "lowers clock-typed parameter 'at'.*every window reuses"):
        _compile(tmp_path, [_repeat_pass()], inputs)
    _compile(tmp_path / 'plain', [{'id': 'pass-1'}], inputs)


# --- the delivered length: plan, composition and verification agree ---

@pytest.mark.ffmpeg
def test_three_windows_plan_compose_and_verify_the_same_delivered_length(tmp_path):
    import subprocess

    from astrid.packs.h3_av.shared.compose import compose_candidate
    from astrid.packs.h3_av.shared.planner import plan_request
    from astrid.packs.h3_av.shared.verify import VerificationError, verify_candidate

    tmp_path.mkdir(parents=True, exist_ok=True)
    portrait = tmp_path / 'portrait.png'
    Image.new('RGB', (64, 64), 'teal').save(portrait)
    delivered = 3 * WINDOW - 2 * 17  # one second asked for; three carried windows of 39 frames
    request = normalize_request({
        'version': 2, 'duration': 1, 'prompt': 'A subject waves.', 'output': {'size': [64, 64]},
        'media': [{'id': 'portrait', 'asset': 'portrait', 'role': 'reference', 'modality': 'image'}],
        'settings': {'turbo': {'enabled': False}},
        'passes': [_repeat_pass(carry=17)],
    })
    assets = {'portrait': str(portrait)}

    # plan: the planner and the compiled capabilities report the repeat's length
    plan = plan_request(request, asset_map=assets, out_dir=tmp_path / 'plan')
    assert plan['timing']['requested']['frames'] == plan['timing']['raw']['frames'] == delivered
    assert plan['timing']['trim']['tail_frames'] == 0
    assert plan['timing']['details']['repeat']['delivered_frames'] == delivered

    preparation = prepare_request(request, asset_map=assets)
    job, bindings = _admit_fixture(preparation, None)
    compiled = compile_job(job, bindings, tmp_path / 'compiled')
    capabilities = compiled['capabilities']
    assert capabilities['repeat_delivered_frames'] == delivered
    assert capabilities['generation_timing']['requested_frames'] == delivered
    assert capabilities['generation_timing']['raw_frames'] == delivered
    assert capabilities['generation_timing']['trim_tail_frames'] == 0
    assert job['canvas']['frames'] == 24  # the canvas is shorter than what the windows deliver

    # composition and verification: a synthetic three-window output of that length
    generated = tmp_path / 'generated.mkv'
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
                    '-f', 'lavfi', '-i', 'color=c=red:s=64x64:r=24',
                    '-f', 'lavfi', '-i', 'sine=frequency=880:sample_rate=48000',
                    '-frames:v', str(delivered), '-t', str(delivered / 24),
                    '-c:v', 'ffv1', '-c:a', 'pcm_s16le', str(generated)], check=True)
    composition = compose_candidate(preparation=preparation, generated=generated, out_dir=tmp_path / 'composed')
    assert composition['coverage']['generated']['video']['frames'] == delivered
    assert composition['coverage']['candidate']['video']['frames'] == delivered
    assert composition['composition']['requested_frames'] == delivered
    verification = verify_candidate(preparation=preparation, composition=composition)
    assert verification['status'] == 'verified'
    assert verification['coverage']['video']['frames'] == delivered

    # a candidate trimmed to the canvas is refused rather than passed as the planned length
    canvas = tmp_path / 'canvas.mkv'
    subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', composition['candidate']['path'],
                    '-frames:v', '24', '-t', '1', '-c:v', 'ffv1', '-c:a', 'pcm_s16le', str(canvas)], check=True)
    forged = {**composition, 'candidate': {'path': str(canvas), 'sha256': hashlib.sha256(canvas.read_bytes()).hexdigest(),
                                           'size': canvas.stat().st_size}}
    with pytest.raises(VerificationError, match='does not match requested frame coverage'):
        verify_candidate(preparation=preparation, composition=forged)
