"""HP-3: the media socket runs at init and after decode, typed and checked at both ends."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from astrid.packs.h3_av.shared.contributions import ProviderContribution, assemble_snapshot
from astrid.packs.h3_av.shared.generation import (
    MediaValue, check_media_transform, prepare_socket_assembly, run_media_socket,
)
from astrid.packs.h3_av.shared.timing import SampledClock, hold_map_frame_map

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / 'tests/fixtures/h3_provider/conditioning.yaml'
HOLDS = [1, 2, 1, 3]  # four world frames stretch to seven
CLOCK = SampledClock.from_frame_map(hold_map_frame_map(HOLDS, path='holds'), canvas_frames=4,
                                    padding_frames=0, path='holds')
PROPS = {
    'IMAGE': {'fps': 24, 'frames': 4, 'width': 64, 'height': 48},
    'AUDIO': {'sample_rate': 48000, 'channels': 2, 'samples': 4 * 2000},
    'LATENT': {'frames': 4, 'width': 8, 'height': 6},
}
COUNT = {'IMAGE': 'frames', 'AUDIO': 'samples', 'LATENT': 'frames'}
UNIT = {'IMAGE': 1, 'AUDIO': 2000, 'LATENT': 1}  # data items per world frame


def declaration(wire, time_map, *, at='init', exactness='exact'):
    return {'wire_type': wire, 'at': at, 'time_map': time_map, 'exactness': exactness}


def entry(owner, wire, time_map, **kwargs):
    return {'provider': owner, **declaration(wire, time_map, **kwargs)}


def value(wire, frames=4, **changes):
    props = {**PROPS[wire], COUNT[wire]: frames * UNIT[wire], **changes}
    return MediaValue(wire, props, data=[f'{wire}{n}' for n in range(frames)])


def with_count(wire, frames, **kwargs):
    props = {**PROPS[wire], COUNT[wire]: frames * UNIT[wire]}
    return MediaValue(wire, props, **kwargs)


def stretch(wire):
    def run(media, parameters):
        data = [media.data[frame] for frame in CLOCK.reads]
        return MediaValue(wire, {**media.properties, COUNT[wire]: len(data) * UNIT[wire]},
                          data=data, clock=CLOCK)
    return run


def select(wire):
    def run(media, parameters):
        picks = media.clock.recovery(path='fixture.select')
        data = [media.data[slot] for slot in picks]
        return MediaValue(wire, {**media.properties, COUNT[wire]: len(data) * UNIT[wire]},
                          data=data, picks=picks)
    return run


def pair_assembly(wire):
    return {'media': [entry('fixture.stretch', wire, 'emits', at='init'),
                      entry('fixture.select', wire, 'inverts', at='after_decode')],
            'parameters': {}}


@pytest.mark.parametrize('wire', ['IMAGE', 'AUDIO', 'LATENT'])
def test_stretch_and_select_pair_runs_between_passes_and_restores_both_ends(wire):
    assembly = pair_assembly(wire)
    transforms = {'fixture.stretch': stretch(wire), 'fixture.select': select(wire)}
    start = value(wire)
    stretched = run_media_socket(assembly, at='init', value=start, transforms=transforms)
    # The second pass samples the stretched run: seven frames, same rate and shape.
    assert stretched.properties[COUNT[wire]] == 7 * UNIT[wire]
    assert {k: v for k, v in stretched.properties.items() if k != COUNT[wire]} == {
        k: v for k, v in start.properties.items() if k != COUNT[wire]}
    sampled = MediaValue(wire, stretched.properties, data=stretched.data, clock=stretched.clock)
    restored = run_media_socket(assembly, at='after_decode', value=sampled, transforms=transforms)
    assert restored.properties == start.properties
    assert restored.data == start.data
    assert restored.clock is None


def test_image_rate_and_audio_properties_are_compared_at_both_ends():
    image = run_media_socket(pair_assembly('IMAGE'), at='init', value=value('IMAGE'),
                             transforms={'fixture.stretch': stretch('IMAGE')})
    assert image.properties['fps'] == 24 and image.properties['frames'] == 7
    audio = run_media_socket(pair_assembly('AUDIO'), at='init', value=value('AUDIO'),
                             transforms={'fixture.stretch': stretch('AUDIO')})
    assert (audio.properties['sample_rate'], audio.properties['channels'], audio.properties['samples']) == (
        48000, 2, 14000)


def test_a_wrong_wire_is_refused_on_the_way_in_and_out():
    declared = entry('fixture.stretch', 'IMAGE', 'emits')
    with pytest.raises(ValueError, match='takes LATENT but declares IMAGE'):
        check_media_transform('fixture.stretch', declared, value('LATENT'), value('IMAGE'))
    wrong = lambda media, parameters: with_count('LATENT', 7, clock=CLOCK)
    with pytest.raises(ValueError, match='returned LATENT but declares IMAGE'):
        run_media_socket({'media': [declared], 'parameters': {}}, at='init', value=value('IMAGE'),
                         transforms={'fixture.stretch': wrong})


@pytest.mark.parametrize('wire', ['IMAGE', 'AUDIO', 'LATENT'])
def test_a_transform_that_declares_no_retiming_cannot_change_the_count(wire):
    declared = entry('fixture.tint', wire, 'preserves')
    kept = with_count(wire, 4)
    check_media_transform('fixture.tint', declared, value(wire), kept)
    with pytest.raises(ValueError, match='undeclared retiming'):
        check_media_transform('fixture.tint', declared, value(wire), with_count(wire, 7))
    with pytest.raises(ValueError, match='undeclared retiming'):
        check_media_transform('fixture.tint', declared, value(wire), with_count(wire, 4, clock=CLOCK))


def test_an_emitting_transform_must_return_the_time_map_it_declares():
    declared = entry('fixture.stretch', 'IMAGE', 'emits')
    with pytest.raises(ValueError, match='emits but the transform returned no time map'):
        check_media_transform('fixture.stretch', declared, value('IMAGE'), with_count('IMAGE', 7))
    with pytest.raises(ValueError, match='time map mismatch: frames 4 -> 6'):
        check_media_transform('fixture.stretch', declared, value('IMAGE'), with_count('IMAGE', 6, clock=CLOCK))
    short = SampledClock.from_frame_map([0, 1, 2], canvas_frames=3, padding_frames=0, path='short')
    with pytest.raises(ValueError, match='reads 3 frames but the input has 4'):
        check_media_transform('fixture.stretch', declared, value('IMAGE'), with_count('IMAGE', 3, clock=short))


def test_an_inverting_transform_needs_a_prior_map_and_a_correct_selection():
    declared = entry('fixture.select', 'IMAGE', 'inverts', at='after_decode')
    stretched = with_count('IMAGE', 7, clock=CLOCK)
    with pytest.raises(ValueError, match='nothing was retimed'):
        check_media_transform('fixture.select', declared, with_count('IMAGE', 7), with_count('IMAGE', 4, picks=(0, 1, 3, 4)))
    with pytest.raises(ValueError, match='returned no inverse picks'):
        check_media_transform('fixture.select', declared, stretched, with_count('IMAGE', 4))
    with pytest.raises(ValueError, match='undeclared retiming: .*slot 2 reads frame 1, not 2'):
        check_media_transform('fixture.select', declared, stretched, with_count('IMAGE', 4, picks=(0, 1, 2, 4)))
    with pytest.raises(ValueError, match='undeclared retiming: .*inverse length 3'):
        check_media_transform('fixture.select', declared, stretched, with_count('IMAGE', 3, picks=(0, 1, 3)))
    check_media_transform('fixture.select', declared, stretched, with_count('IMAGE', 4, picks=(0, 1, 3, 4)))


@pytest.mark.parametrize('wire, change', [
    ('IMAGE', {'width': 32}), ('IMAGE', {'height': 24}), ('LATENT', {'width': 4}), ('LATENT', {'height': 3})])
def test_unsupported_resizing_is_refused(wire, change):
    declared = entry('fixture.resize', wire, 'preserves')
    resized = MediaValue(wire, {**value(wire).properties, **change})
    with pytest.raises(ValueError, match='unsupported resizing'):
        check_media_transform('fixture.resize', declared, value(wire), resized)


@pytest.mark.parametrize('wire, change', [
    ('IMAGE', {'fps': 12}), ('AUDIO', {'sample_rate': 24000}), ('AUDIO', {'channels': 1})])
def test_frame_rate_sample_rate_and_channels_are_kept(wire, change):
    declared = entry('fixture.resample', wire, 'preserves')
    changed = MediaValue(wire, {**value(wire).properties, **change})
    with pytest.raises(ValueError, match='the media socket keeps'):
        check_media_transform('fixture.resample', declared, value(wire), changed)


def test_audio_must_follow_the_declared_time_map_exactly():
    declared = entry('fixture.stretch', 'AUDIO', 'emits')
    start = MediaValue('AUDIO', {**PROPS['AUDIO'], 'samples': 4001})
    out = MediaValue('AUDIO', {**PROPS['AUDIO'], 'samples': 7002}, clock=CLOCK)
    with pytest.raises(ValueError, match='cannot follow a 4->7 frame time map exactly'):
        check_media_transform('fixture.stretch', declared, start, out)


def test_media_values_validate_their_properties():
    with pytest.raises(ValueError, match='exactly the properties'):
        MediaValue('IMAGE', {'frames': 4})
    with pytest.raises(ValueError, match='positive integer'):
        MediaValue('LATENT', {**PROPS['LATENT'], 'frames': 0})
    with pytest.raises(ValueError, match='must be one of'):
        MediaValue('VIDEO', {})


def test_a_missing_transform_is_refused():
    with pytest.raises(ValueError, match='no transform to run at init'):
        run_media_socket(pair_assembly('IMAGE'), at='init', value=value('IMAGE'), transforms={})


def test_providers_run_in_assembly_order_and_other_wires_are_untouched():
    seen = []

    def tint(name):
        def run(media, parameters):
            seen.append(name)
            return media
        return run
    assembly = {'media': [entry('a.first', 'IMAGE', 'preserves'), entry('b.audio', 'AUDIO', 'preserves'),
                          entry('c.second', 'IMAGE', 'preserves')], 'parameters': {}}
    run_media_socket(assembly, at='init', value=value('IMAGE'),
                     transforms={'a.first': tint('a'), 'b.audio': tint('b'), 'c.second': tint('c')})
    assert seen == ['a', 'c']


# --- admission and assembly through the real snapshot ------------------------

def provider(owner, wire, time_map, *, at='init', exactness='exact'):
    raw = yaml.safe_load(FIXTURE.read_text())
    for key in ('api', 'summary', 'example', 'version', 'effects'):
        raw.pop(key)
    raw.update({'sockets': ['media'], 'media': declaration(wire, time_map, at=at, exactness=exactness),
                'nodes': [], 'ports': {}, 'footprint': {'writes': [], 'requirements': [], 'refuses': [],
                                                       'cost': 0, 'runtime_hooks': [], 'self_clocking': False,
                                                       'node_classes': []},
                'actions': [], 'capabilities': {}})
    return ProviderContribution(owner, 1, {'pack': owner.split('.')[0], 'version': '1.0.0', 'digest': 'a' * 64}, raw)


def snapshot(*providers):
    base = {'prompt': {'status': 'compiles', 'node_requirements': [],
                       'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}}}
    return assemble_snapshot(base, list(providers), selected=[p.id for p in providers],
                             used_kinds=['prompt'], job_facts={'parameters': {}})


JOB = {'canvas': {'frames': 4}}


def assemble(snap, **kwargs):
    return prepare_socket_assembly(snap, JOB, frame_map=(0, 1, 2, 3), arrangement='native', **kwargs)


def test_assembly_carries_each_declaration_in_provider_dependency_order():
    first = provider('zeta.stretch', 'IMAGE', 'emits')
    second = provider('alpha.select', 'IMAGE', 'inverts', at='after_decode')
    rows = assemble(snapshot(second, first))['media']
    assert [(row['provider'], row['wire_type'], row['at'], row['time_map'], row['exactness']) for row in rows] == [
        ('alpha.select', 'IMAGE', 'after_decode', 'inverts', 'exact'),
        ('zeta.stretch', 'IMAGE', 'init', 'emits', 'exact')]


def test_a_soft_transform_cannot_feed_a_kept_span():
    soft = snapshot(provider('fixture.soft', 'IMAGE', 'preserves', exactness='soft'))
    assert assemble(soft)['media'][0]['exactness'] == 'soft'
    with pytest.raises(ValueError, match='fixture.soft: a soft media transform cannot feed a kept picture span'):
        assemble(soft, kept_frames=(0, 1))
    soft_audio = snapshot(provider('fixture.soft', 'AUDIO', 'preserves', exactness='soft'))
    assemble(soft_audio, kept_frames=(0, 1))
    with pytest.raises(ValueError, match='kept audio span'):
        assemble(soft_audio, kept_audio_samples=((0, 100),))
    exact = snapshot(provider('fixture.exact', 'IMAGE', 'preserves'))
    assert assemble(exact, kept_frames=(0, 1))['media'][0]['exactness'] == 'exact'


def test_admission_refuses_a_media_declaration_without_the_socket_or_a_bad_wire():
    good = provider('fixture.ok', 'IMAGE', 'emits')
    bad = ProviderContribution('fixture.bad', 1, good.provenance, {**good.fields, 'sockets': ['conditioning']})
    with pytest.raises(ValueError, match='fixture.bad: a media declaration requires the media socket'):
        snapshot(bad)
    wrong = ProviderContribution('fixture.wire', 1, good.provenance,
                                 {**good.fields, 'media': {**declaration('IMAGE', 'emits'), 'wire_type': 'MASK'}})
    with pytest.raises(ValueError, match='invalid H3 contribution'):
        snapshot(wrong)


# --- a transform belongs to the pass that names it ----------------------------

def test_assembly_names_the_pass_of_each_transform_and_leaves_unnamed_ones_shared():
    snap = snapshot(provider('a.tint', 'IMAGE', 'preserves'), provider('b.tint', 'IMAGE', 'preserves'),
                    provider('c.tint', 'IMAGE', 'preserves'))
    rows = assemble(snap, pass_providers={'pass-1': ('a.tint', 'b.tint'), 'pass-2': ('b.tint',), 'pass-3': ()})['media']
    assert [(row['provider'], row.get('pass')) for row in rows] == [
        ('a.tint', 'pass-1'), ('b.tint', 'pass-1'), ('b.tint', 'pass-2'), ('c.tint', None)]
    assert 'pass' not in rows[-1]
    # a job that declares no passes keeps its rows unnamed
    assert all('pass' not in row for row in assemble(snap)['media'])


def test_a_transform_runs_only_at_the_pass_that_names_it():
    seen = []

    def tint(name):
        def run(media, parameters):
            seen.append(name)
            return media
        return run
    transforms = {name: tint(name) for name in ('a.tint', 'b.tint', 'c.tint')}
    snap = snapshot(provider('a.tint', 'IMAGE', 'preserves'), provider('b.tint', 'IMAGE', 'preserves'),
                    provider('c.tint', 'IMAGE', 'preserves'))
    assembly = assemble(snap, pass_providers={'pass-1': ('a.tint',), 'pass-2': ('b.tint',), 'pass-3': ()})
    for ident, expected in (('pass-1', ['a.tint', 'c.tint']), ('pass-2', ['b.tint', 'c.tint']),
                            ('pass-3', ['c.tint'])):
        seen.clear()
        run_media_socket(assembly, at='init', value=value('IMAGE'), transforms=transforms, pass_id=ident)
        assert seen == expected, ident


def test_a_pass_named_transform_refuses_to_run_without_saying_which_pass():
    assembly = {'media': [{**entry('a.tint', 'IMAGE', 'preserves'), 'pass': 'pass-2'}], 'parameters': {}}
    with pytest.raises(ValueError, match="a.tint: the media socket names pass 'pass-2'; say which pass runs it at init"):
        run_media_socket(assembly, at='init', value=value('IMAGE'), transforms={'a.tint': lambda media, _: media})
    # the same transform at another pass is skipped, even with no transform supplied for it
    assert run_media_socket(assembly, at='init', value=value('IMAGE'), transforms={}, pass_id='pass-1').properties


def test_a_compiled_job_reports_which_pass_each_transform_belongs_to(tmp_path):
    from astrid.packs.h3_av.shared.contributions import ProviderInputs
    from tests.packs.h3_av.test_hp_1 import _compile

    tint = provider('fixture.tint', 'IMAGE', 'preserves')
    shared = provider('fixture.shared', 'IMAGE', 'preserves', at='after_decode')
    result, _ = _compile(tmp_path, [
        {'id': 'pass-1'},
        {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'}, 'providers': [tint.id]},
    ], provider_inputs=ProviderInputs(contributions=(tint, shared), selected=(tint.id, shared.id),
                                      parameters={tint.id: {}, shared.id: {}}))
    assembly = result['socket_assembly']
    assert [(row['provider'], row.get('pass')) for row in assembly['media']] == [
        ('fixture.shared', None), ('fixture.tint', 'pass-2')]
    assert assembly['shared_providers'] == ['fixture.shared']
    assert [row['providers'] for row in result['capabilities']['passes']] == [[], ['fixture.tint']]
