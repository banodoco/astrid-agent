"""HP-9b: a Dials time curve lands at the same real time in every pass, through the public compile path on CPU.

What this proves: the Dial Rack (the pinned MAINodes sidecar, with a synthetic dial library) can be named by two
declared passes of one job. Its dial loads once and wires into each pass; the curve audio the rack reads is the job's
own for a pass on the job's clock, and its own run input for a pass that a hold map retimes. That pass's curve is
written from its composed clock (job clock composed with the hold map ``run_pass_actions`` measured), and a curve
keyed at delivered frame N is heard at the same real time N/24 in both passes, heard once per held copy in the
stretched one. A clock-typed value that would compile to a graph literal cannot follow the retimed clock and is refused.

What it does not prove: nothing is sampled, the Jerk Oracle is a stand-in runner returning a fixed hold map (HP-8
runs the pinned node), the rack's loader and MAIDialRack are not executed (HP-8 measures the rack), and the
run-time step that writes the retimed pass's curve and binds it as that pass's input is driven here by the test, not
by a shipped orchestrator.
"""
from __future__ import annotations

import json
import shutil
import wave
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.core.generation.templates import fill, find
from astrid.core.pack.identity import pack_digest
from astrid.packs.h3_av.shared.budget import ActionEmission, run_pass_actions
from astrid.packs.h3_av.shared.compile import compile_job
from astrid.packs.h3_av.shared.contributions import ProviderContribution, ProviderInputs, _binding_key, host_provider_inputs, thaw
from astrid.packs.h3_av.shared.errors import CompilationError
from astrid.packs.h3_av.shared.generation import pass_audio_input, write_curve_audio
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.packs.h3_av.shared.spec import resolve_declared_passes
from astrid.packs.h3_av.shared.timing import SampledClock, job_clock, pass_clocks
from tests.core.pack.test_transaction import Repository, accepted_refresh, install
from tests.packs.h3_av.test_hp_1 import _compile, _providers
from tests.packs.h3_av.test_hp_7 import _compile_guided
from tests.packs.h3_av.test_hp_9 import JERK, _provider
from tests.packs.h3_av.test_socket_assembly import _api, _socket_provider

ROOT = Path(__file__).resolve().parents[3]
RACK = ROOT / 'tests/fixtures/h3_mainodes_derope/dials_rack_mainodes.yaml'
LOADER, RACK_NODE = json.loads(RACK.read_text())['nodes']
CURVE = {'occurrence': 'curve'}
DIAL = {'contribution': 'dial_library.sample', 'entry': 'synthetic'}
SECONDS, WORLD = 2, 48
FILL = {'duration': SECONDS, 'prompt': 'A rider turns and pedals on, tyres hissing.', 'denoise_start': 0.55,
        'max_frames': 345, 'max_model_calls': 12}
# one real-time moment (frame 10) is held ten times, so the second pass samples a longer run on the model grid
HOLDS = [1] * 10 + [10] + [1] * (WORLD - 11)
POINTS = (0, 5, 9, 10, 11, 23, 47)


def _write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


@pytest.fixture
def rack(tmp_path, monkeypatch):
    """The Dial Rack as an installed pack with a synthetic dial library; no node source is provisioned."""
    from astrid.packs.h3_av.shared import engine_facts

    monkeypatch.delenv('ASTRID_PACKS_PATH', raising=False)
    repo = Repository(tmp_path / 'source')
    repo.write_pack('dials', 'test consumer', dependencies=('h3_av',))
    consumer = repo.work / 'packs/dials'
    sidecar = consumer / 'extensions/h3_av.provider/rack.yaml'
    sidecar.parent.mkdir(parents=True)
    shutil.copyfile(RACK, sidecar)
    (consumer / 'docs/templates').mkdir(parents=True)
    (consumer / 'docs/SKILL.md').write_text('# Dial Rack\nFixture only.\n')
    (consumer / 'docs/templates/steer-a-shot-with-a-dial.md').write_text('Fixture only.\n')
    manifest = yaml.safe_load((consumer / 'pack.yaml').read_text())
    manifest['resources'] = [{'kind': 'extension', 'path': 'extensions/h3_av.provider/rack.yaml'},
                             {'kind': 'documentation', 'path': 'docs/SKILL.md'},
                             {'kind': 'documentation', 'path': 'docs/templates/steer-a-shot-with-a-dial.md'}]
    _write(consumer / 'pack.yaml', manifest)

    repo.write_pack('dial_library', 'synthetic content only', dependencies=('h3_av',))
    library = repo.work / 'packs/dial_library'
    import hashlib
    data = b'a synthetic dial, bytes only'
    info = {'version': 2, 'description': 'Synthetic', 'kind': 'motion'}
    _write(library / 'extensions/h3_av.library/sample.yaml', {
        'api': 1, 'summary': 'Synthetic pinned dial content', 'example': 'Select by entry ID', 'version': '1.0.0',
        'effects': 'none', 'status': 'experimental',
        'intent': {'line': 'Choose a synthetic dial', 'choose_when': 'A test contrast is useful',
                   'gives_up': 'No trained dial or real worker claim'},
        'skill_section': 'docs/SKILL.md#library', 'templates': ['docs/template.md'],
        'entries': {'synthetic': {'asset': 'synthetic.safetensors', 'sha256': hashlib.sha256(data).hexdigest(),
                                  'license': 'CC0-1.0', 'metadata': {'asset_type': 'DIAL', 'dial_info': info}}}})
    (library / 'synthetic.safetensors').write_bytes(data)
    (library / 'docs').mkdir()
    (library / 'docs/SKILL.md').write_text('# Library\nSynthetic fixture.\n')
    (library / 'docs/template.md').write_text('Choose synthetic.\n')
    manifest = yaml.safe_load((library / 'pack.yaml').read_text())
    manifest['resources'] = [{'kind': 'asset', 'path': 'synthetic.safetensors'},
                             {'kind': 'extension', 'path': 'extensions/h3_av.library/sample.yaml'},
                             {'kind': 'documentation', 'path': 'docs/SKILL.md'},
                             {'kind': 'documentation', 'path': 'docs/template.md'}]
    _write(library / 'pack.yaml', manifest)
    repo.publish()
    roots = {'dials': 'packs/dials', 'dial_library': 'packs/dial_library'}
    install(repo, Path.home() / 'Astrid/packs', packs=roots,
            expected_digests={key: pack_digest(repo.work / rel) for key, rel in roots.items()},
            consent=lambda _preview: True, refresh=accepted_refresh)
    host = host_provider_inputs(comfyui_facts(ExtensionRegistry().load()))
    assert 'dials.rack' in {row.id for row in host.contributions} and len(host.libraries) == 1
    native = engine_facts.facts()
    sources = {**native.custom_node_sources(),
               'Astrid-Dials-Loader': SimpleNamespace(repository=LOADER['repository'], revision=LOADER['commit']),
               'ComfyUI-MAINodes': SimpleNamespace(repository=RACK_NODE['repository'], revision=RACK_NODE['commit'])}
    monkeypatch.setattr(engine_facts, '_FACTS', replace(native, custom_node_sources=lambda: sources))
    jerk = _provider('jerk_oracle')
    return replace(host, contributions=(*host.contributions, jerk), selected=('dials.rack', jerk.id),
                   parameters={'dials.rack': {'dial_asset': DIAL, 'curve': CURVE}, jerk.id: {}},
                   admitted_actions=(JERK,))


def _curve_wav(path):
    """One 48 kHz mono block per clip frame; frame f holds the value f + 1, so no frame is silent."""
    with wave.open(str(path), 'wb') as stream:
        stream.setparams((1, 2, 48000, 0, 'NONE', 'not compressed'))
        stream.writeframes(b''.join((frame + 1).to_bytes(2, 'little') * 2000 for frame in range(WORLD)))
    return path


def _blocks(path):
    """The value each sampled slot of a curve file carries."""
    with wave.open(str(path)) as stream:
        raw = stream.readframes(stream.getnframes())
    values = [int.from_bytes(raw[start:start + 2], 'little') for start in range(0, len(raw), 2)]
    assert all(len(set(values[start:start + 2000])) == 1 for start in range(0, len(values), 2000))
    return values[::2000]


def _job(tmp_path, inputs, records=None, **fill_changes):
    request = fill(find('h3:dial-across-passes'),
                   [f'{key}={json.dumps(value)}' for key, value in {**FILL, **fill_changes}.items()])
    request['output'] = {'size': [64, 64]}
    if records is not None:
        request['passes'] = records
    prepared = prepare_request(normalize_request(request), asset_map={'curve.wav': str(_curve_wav(tmp_path / 'curve.wav'))},
                               out_dir=tmp_path / 'prepare', provider_inputs=inputs)
    return prepared['job'], prepared


def _plain_passes():
    return [{'id': 'base', 'providers': ['dials.rack']},
            {'id': 'refine', 'init': {'pass': 'base', 'output': 'decoded'}, 'providers': ['dials.rack']}]


# --- the recipe ---------------------------------------------------------------------------------------------------

def test_the_recipe_fills_and_declares_the_rack_in_both_passes():
    request = fill(find('h3:dial-across-passes'), [f'{key}={json.dumps(value)}' for key, value in FILL.items()])
    assert [row['providers'] for row in request['passes']] == [['dials.rack']] * 2
    assert request['passes'][1]['actions'][0]['emits'] == 'hold_map'
    assert normalize_request(request).value['passes'] == request['passes']


# --- compile: one dial, one curve input per clock ---------------------------------------------------------------

def test_a_rack_named_by_two_passes_loads_its_dial_once_and_gives_the_retimed_pass_its_own_curve(tmp_path, rack):
    job, prepared = _job(tmp_path, rack)
    compiled = compile_job(job, prepared, tmp_path / 'out')
    graph = _api(compiled)
    racks = sorted((key for key, row in graph.items() if row['class_type'] == 'MAIDialRack'))
    assert racks == ['socket_dials_rack_apply::base', 'socket_dials_rack_apply::derope']
    loaders = [key for key, row in graph.items() if row['class_type'] == 'AstridDialsLoadAdmittedDial']
    assert len(loaders) == 1
    assert {graph[key]['inputs']['dials.dial_0'][0] for key in racks} == set(loaders)
    dial = _binding_key('dials.rack', 'apply', 'dials.dial_0')
    curve = _binding_key('dials.rack', 'apply', 'curve_audio')
    assert loaders == [dial]
    own = pass_audio_input(curve, 'derope')
    first, second = (graph[key]['inputs']['curve_audio'][0] for key in racks)
    assert (first, second) == (curve, own) and graph[own]['class_type'] == 'LoadAudio'
    # the retimed pass's curve is a required run input, not a staged asset: its clock does not exist yet
    staged = {row['binding'] for row in compiled['managed_assets']['manifest']['assets']}
    assert {dial, curve} <= staged and own not in staged
    base, derope = compiled['capabilities']['passes']
    assert 'clock' not in base
    assert derope['clock'] == {'source': 'action', 'action': 'jerk', 'run_inputs': [own]}


def test_a_rack_named_by_two_passes_on_one_clock_shares_the_curve_too(tmp_path, rack):
    job, prepared = _job(tmp_path, rack, _plain_passes())
    graph = _api(compile_job(job, prepared, tmp_path / 'out'))
    racks = [key for key, row in graph.items() if row['class_type'] == 'MAIDialRack']
    assert len(racks) == 2
    assert len({graph[key]['inputs']['curve_audio'][0] for key in racks}) == 1
    assert len({graph[key]['inputs']['dials.dial_0'][0] for key in racks}) == 1
    curves = [key for key, row in graph.items() if row['class_type'] == 'LoadAudio' and key.startswith('provider_asset_')]
    assert curves == [_binding_key('dials.rack', 'apply', 'curve_audio')]


def test_a_clock_typed_graph_literal_cannot_follow_a_retimed_pass(tmp_path, monkeypatch):
    plain = _socket_provider('model', anchor='before_sample')
    fields = thaw(plain.fields)
    fields['ports']['at'] = 'INT'
    fields['lowerings'][0]['inputs']['at'] = {'parameter': 'at'}  # a clip-time point, lowered to a graph literal
    model = ProviderContribution(plain.id, plain.api, plain.provenance, fields)
    jerk = _provider('jerk_oracle')
    base = _providers(monkeypatch, model)
    inputs = ProviderInputs(contributions=(model, jerk), selected=(model.id, jerk.id), admitted_actions=(JERK,),
                            parameters={**base.parameters, jerk.id: {}})
    stretched = {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'}, 'providers': [model.id],
                 'budget': {'max_frames': 345, 'max_model_calls': 12},
                 'actions': [{'id': 'jerk', 'action': JERK, 'after': 'pass-1', 'emits': 'hold_map'}]}
    with pytest.raises(CompilationError, match="pass 'pass-2' is retimed by the hold map of action 'jerk'.*"
                                               "clock-typed parameter 'at'.*Carry the curve as audio"):
        _compile(tmp_path, [{'id': 'pass-1'}, stretched], inputs)
    # the same provider on a pass the hold map does not reach compiles
    _compile(tmp_path / 'plain', [{'id': 'pass-1'}, {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'},
                                                    'providers': [model.id]}], base)


def test_a_rack_curve_cannot_restart_in_every_window_of_a_repeated_pass(tmp_path, rack):
    # one job-length curve would be read from its start by each window, contrary to HP-7
    records = [{'id': 'base', 'providers': ['dials.rack']},
               {'id': 'again', 'init': {'pass': 'base', 'output': 'decoded'}, 'providers': ['dials.rack'],
                'budget': {'max_frames': 345, 'max_model_calls': 40}, 'repeat': {'count': 2, 'carry': 0}}]
    job, prepared = _job(tmp_path, rack, records)
    with pytest.raises(CompilationError, match="pass 'again' cannot repeat: .*provider dials.rack carries curve "
                                               "audio .*one job-length input that would restart in every window"):
        compile_job(job, prepared, tmp_path / 'out')


def _stretched(provider):
    return {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'}, 'providers': [provider],
            'budget': {'max_frames': 345, 'max_model_calls': 12},
            'actions': [{'id': 'jerk', 'action': JERK, 'after': 'pass-1', 'emits': 'hold_map'}]}


def _jerk_inputs(monkeypatch, *providers):
    base = _providers(monkeypatch, *providers)
    jerk = _provider('jerk_oracle')
    return ProviderInputs(contributions=(*providers, jerk), selected=(*base.selected, jerk.id),
                          admitted_actions=(JERK,), parameters={**base.parameters, jerk.id: {}})


def test_a_timed_guide_cannot_follow_a_retimed_pass(tmp_path, monkeypatch):
    # the guide sits in the job-clock conditioning every pass reuses: on a stretched clock it lands at the wrong time
    model = _socket_provider('model', anchor='before_sample')
    inputs = _jerk_inputs(monkeypatch, model)
    with pytest.raises(CompilationError, match="pass 'pass-2' is retimed by the hold map of action 'jerk', so the "
                                               "guide would land at the wrong real time.*timed guide 'cue'"):
        _compile_guided(tmp_path, [{'id': 'pass-1'}, _stretched(model.id)], inputs)
    # the same guide on passes the hold map does not reach compiles
    _compile_guided(tmp_path / 'plain', [{'id': 'pass-1'}, {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'}}])


def test_a_clock_typed_conditioning_fill_cannot_follow_a_retimed_pass(tmp_path, monkeypatch):
    # not named by the pass, so only the job-wide fill check sees it; its literal is evaluated on the job clock
    shared = _socket_provider('conditioning')
    stretched = _socket_provider('model', anchor='before_sample')
    inputs = _jerk_inputs(monkeypatch, shared, stretched)
    with pytest.raises(CompilationError, match="pass 'pass-2' is retimed by the hold map of action 'jerk'.*"
                                               "provider fixture.conditioning lowers clock-typed parameter 'at'.*"
                                               "every pass reuses"):
        _compile(tmp_path, [{'id': 'pass-1'}, _stretched(stretched.id)], inputs)
    _compile(tmp_path / 'plain', [{'id': 'pass-1'}, {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'},
                                                    'providers': [stretched.id]}], inputs)


# --- run time: the composed clock per pass writes each pass's curve -----------------------------------------------

def test_a_curve_keyed_at_delivered_frame_n_lands_at_the_same_real_time_in_both_passes(tmp_path, rack):
    job, prepared = _job(tmp_path, rack)
    out = tmp_path / 'out'
    compiled = compile_job(job, prepared, out)
    assembly = compiled['socket_assembly']
    curve = _binding_key('dials.rack', 'apply', 'curve_audio')
    receipt = job['contribution_snapshot']['document']['asset_bindings'][curve]
    source = Path(next(row['path'] for row in prepared['assets'] if row['asset'] == receipt['asset']))

    # the base pass's curve is the one compile wrote on the job's own sampled run
    declared = resolve_declared_passes(job['passes'], job['sampling'])
    base_clock = job_clock(assembly['frame_map'], canvas_frames=assembly['canvas_frames'], path='job')
    one = _blocks(out / f'{curve}.wav')
    assert one == [frame + 1 if frame < WORLD else 0 for frame in assembly['frame_map']]

    # the action measures a hold map; run_pass_actions turns it into the pass's clock inside its consented ceiling
    runners = {JERK: lambda output, parameters: ActionEmission('hold_map', {'holds': HOLDS, 'world_len': WORLD}, 0, 1)}
    results = run_pass_actions(compiled['capabilities']['budget'], declared[1], {'base': object()}, runners)
    stretch = results['jerk'].clock
    clocks = pass_clocks(declared, base=base_clock, retimes={'derope': stretch})
    assert clocks['base'] is base_clock and clocks['derope'] is not base_clock
    assert clocks['derope'].delivered_length == WORLD == base_clock.delivered_length
    assert len(clocks['derope'].reads) > len(base_clock.reads)

    # that pass writes its own curve from its composed clock and binds it as its run input
    own = pass_audio_input(curve, 'derope')
    two = _blocks(write_curve_audio(source, receipt, clocks['derope'].delivered, tmp_path / f'{own}.wav'.replace('::', '_')))
    assert len(two) == len(clocks['derope'].reads) != len(one)
    for point in POINTS:
        for name, blocks, clock in (('base', one, clocks['base']), ('derope', two, clocks['derope'])):
            heard = [slot for slot, value in enumerate(blocks) if value == point + 1]
            assert heard, (name, point)
            assert {clock.real_time(slot, path=name) for slot in heard} == {Fraction(point, 24)}
    # the held moment is heard once per copy in the stretched pass and once in the base pass
    assert [value for value in two if value == 11] == [11] * 10 and [value for value in one if value == 11] == [11]
    assert two.count(0) == clocks['derope'].padding_frames
    # a point read on a clock that ignored the stretch would land elsewhere
    naive = SampledClock.from_frame_map(range(len(two)), canvas_frames=len(two), padding_frames=0, path='naive')
    late = [slot for slot, value in enumerate(two) if value == 24][0]
    assert naive.real_time(late, path='naive') != Fraction(23, 24)
    assert clocks['derope'].real_time(late, path='derope') == Fraction(23, 24)


def test_pass_clocks_refuse_a_retime_with_nothing_earlier_to_compose():
    declared = resolve_declared_passes([{'id': 'a'}, {'id': 'b', 'init': {'pass': 'a', 'output': 'decoded'}}],
                                       {'steps': 8, 'scheduler': 'simple', 'sampler': 'euler', 'seed': 1})
    base = SampledClock.padded(tuple(range(8)), canvas_frames=8, path='base')
    retime = SampledClock.from_frame_map((0, 0, 1, 2, 3, 4, 5, 6, 7), canvas_frames=8, padding_frames=0, path='retime')
    assert pass_clocks(declared, base=base, retimes={'b': retime})['b'].delivered_length == 8
    with pytest.raises(ValueError, match="no init"):
        pass_clocks(declared, base=base, retimes={'a': retime})
    with pytest.raises(ValueError, match="'c' is not declared"):
        pass_clocks(declared, base=base, retimes={'c': retime})
    with pytest.raises(ValueError, match='media map reads 5 frames'):
        pass_clocks(declared, base=base, retimes={'b': SampledClock.from_frame_map(
            (0, 1, 2, 3, 4), canvas_frames=5, padding_frames=0, path='short')})
