"""HP-8: the MAINodes de-rope proof pack, run through H3's passes on CPU.

What this proves: the ``mainodes_derope`` fixture pack pins ComfyUI-MAINodes at one commit; a two-pass de-rope
job compiles with it; and the job's steps run the pinned node classes themselves on CPU (Jerk Oracle as an action
after the base pass, Time Smear emitting the time map, Exact Recover and Audio Recover inverting it), inside the
checks H3 already has for actions, budgets, media transforms and exact kept content. With MAINodes installed its
copy of the Dials package provides the Dial Rack (ComfyUI-Dials ``ownership.py``), so the rack's footprint is
measured again from that copy by the pack test kit.

What it does not prove: the base pass and the second pass are stand-in samplers (no weights, no GPU), so nothing
here says anything about motion quality, seams or recovered-audio quality. Two lane limits are stood in and named
where they occur: the lane cannot install torchaudio (``testkit/torchaudio_lane.py``), and the kit's Dial Rack
adapter replaces ``server``, ``aiohttp.web`` and ``comfy_extras.nodes_minimax_h3`` (``testkit/dial_rack.py``).

Known gap, outside this task: a pass record may set only seed, steps, sampler and scheduler, so a compiled
two-pass job cannot yet carry the second pass's ``denoise.start``. The schedule that pass would use is proved
through HP-2's own entry point, and the job's other pass fields compile as declared.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shutil
from pathlib import Path

import pytest
import torch

from astrid.core.extensions.model import parse_contribution, parse_point
from astrid.core.pack.canonical import validate_canonical_pack
from astrid.packs.h3_av.shared.budget import ActionEmission, guard_pass_start, run_pass_actions
from astrid.packs.h3_av.shared.compile import CompilationError
from astrid.packs.h3_av.shared.compose import (
    build_pass_receipt, check_pass_rows, pass_receipt_rows, restore_world_clock,
)
from astrid.packs.h3_av.shared.contributions import (
    ProviderContribution, ProviderInputs, assemble_snapshot, thaw,
)
from astrid.packs.h3_av.shared.generation import MediaValue, prepare_socket_assembly, run_media_socket
from astrid.packs.h3_av.shared.pack_testkit import measure
from astrid.packs.h3_av.shared.spec import resolve_declared_passes
from astrid.packs.h3_av.shared.timing import SampledClock, hold_map_frame_map
from astrid.packs.h3_av.shared.verify import verify_world_ownership
from tests.fixtures.h3_mainodes_derope import support
from tests.packs.h3_av.test_hp_1 import _compile
from tests.packs.h3_av.test_hp_2 import _api as _generation_api, _one, _oracle_basic_scheduler

pytestmark = pytest.mark.engine_deps

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = support.FIXTURE
PACK = support.PACK
POINT = ROOT / 'astrid/packs/h3_av/extensions/points/provider.yaml'
MAINODES = support.MAINODES
PIN, REPO = MAINODES['commit'], MAINODES['repository']
DIALS_PIN, DIALS_REPO = support.DIALS['commit'], support.DIALS['repository']
STEPS = ('jerk_oracle', 'time_smear', 'exact_recover', 'audio_recover')
JERK = 'mainodes_derope.jerk_oracle'
SMEAR, EXACT, AUDIO = (f'mainodes_derope.{step}' for step in STEPS[1:])
WORLD = 124  # five 17-frame groups and a tail: a legal H3 length
FPS, RATE, CHANNELS = 24, 48000, 2
SAMPLES_PER_FRAME = RATE // FPS


# --- the pinned sources and the pack ----------------------------------------------------------------------

@pytest.fixture(scope='module')
def custom_nodes(tmp_path_factory):
    return support.materialize(tmp_path_factory.mktemp('mainodes'))


@pytest.fixture(scope='module')
def motion(custom_nodes):
    """The pinned ``motion.py`` module the ``nodes`` classes are defined in, loaded once so a trap on it bites."""
    return support.load_motion(custom_nodes)


@pytest.fixture(scope='module')
def nodes(motion):
    return support.classes(motion)


@pytest.fixture(scope='module')
def runners():
    return support.load_runners()


def _provider(step):
    path = PACK / 'extensions/h3_av.provider' / f'{step}.yaml'
    manifest = parse_contribution(path, pack='mainodes_derope', pack_root=PACK, scope='installed',
                                  point=parse_point(POINT, owner='h3_av'), text=path.read_text(encoding='utf-8'))
    return ProviderContribution(manifest.id, manifest.api,
                                {'pack': manifest.pack, 'version': manifest.version, 'digest': manifest.digest},
                                manifest.fields)


def _fields(step):
    return thaw(_provider(step).fields)


def _inputs():
    """The four providers; the steps run beside the compiled graph, so no host node source is added for them."""
    providers = tuple(_provider(step) for step in STEPS)
    return ProviderInputs(contributions=providers, selected=tuple(row.id for row in providers),
                          parameters={row.id: {} for row in providers}, admitted_actions=(JERK,))


def test_the_vendored_sources_are_the_pinned_upstream_blobs(tmp_path, monkeypatch):
    assert (PIN, DIALS_PIN) == ('e019112ad20cdec3b1483c68fc1aefff401d2452', 'a0a8a8f6ebe3f2b78904a6a106501f1bfdcb3a0c')
    support.materialize(tmp_path / 'good')
    for key in support.FOLDERS:
        for name, blob in support.RECEIPT[key]['blobs'].items():
            data = (tmp_path / 'good' / 'custom_nodes' / support.FOLDERS[key] / name).read_bytes()
            assert support.git_blob(data) == blob
    # a copy that is not the pinned blob is refused rather than run
    copy_root = tmp_path / 'upstream'
    shutil.copytree(support.UPSTREAM, copy_root)
    victim = copy_root / 'mainodes/motion.py.txt'
    victim.write_bytes(victim.read_bytes() + b'\n# edited\n')
    monkeypatch.setattr(support, 'UPSTREAM', copy_root)
    with pytest.raises(ValueError, match='mainodes/motion.py is not the pinned blob'):
        support.materialize(tmp_path / 'bad')


def test_the_pack_pins_one_commit_and_exposes_only_the_four_steps():
    validate_canonical_pack(PACK)
    manifest = json.loads((PACK / 'pack.yaml').read_text())
    assert manifest['dependencies']['packs'] == ['h3_av'] and manifest['permissions'] == []
    assert set(manifest['actions']) == {'jerk_oracle'}
    source = json.loads((PACK / 'node-source.json').read_text())
    assert (source['repository'], source['commit']) == (REPO, PIN)
    assert source['object_info']['classes'] == sorted(support.STEPS.values())
    assert set(source['not_exposed']) == {'H3TrueClock', 'H3DyRoPE'}
    runners = support.load_runners()
    assert runners.PIN == {'repository': REPO, 'commit': PIN} and runners.CLASSES == support.STEPS
    assert {p.stem for p in (PACK / 'extensions/h3_av.provider').glob('*.yaml')} == set(STEPS)
    exposed = set()
    for step in STEPS:
        assert _provider(step).id == f'mainodes_derope.{step}'
        fields = _fields(step)
        # the steps run beside the compiled graph, so no graph node requirement names them; the pin is the pack's
        assert fields['nodes'] == []
        assert fields['footprint']['noise_mask'] is False and not fields['footprint']['writes']
        assert fields['footprint']['node_classes'] == [support.STEPS[step]]
        exposed.update(fields['footprint']['node_classes'])
    assert exposed == set(support.STEPS.values()) and not exposed & {'H3TrueClock', 'H3DyRoPE'}
    for text in [(PACK / 'extensions/h3_av.provider' / f'{step}.yaml').read_text() for step in STEPS]:
        assert 'TrueClock' not in text and 'DyRoPE' not in text
    # the steps in the pack's runners are the steps the pinned file defines
    classes = re.findall(r'^class (H3\w+)', (FIXTURE / 'upstream/mainodes/motion.py.txt').read_text(), re.M)
    assert set(support.STEPS.values()) <= set(classes)


def test_each_step_declares_the_socket_the_proof_runs_it_through():
    jerk, smear, exact, audio = (_fields(step) for step in STEPS)
    assert jerk['sockets'] == ['actions'] and jerk['actions'] == [JERK]
    assert jerk['workload'] == {'windows': 1, 'model_calls': 0, 'pixels': 0, 'tiles': 0, 'scratch_bytes': 536870912}
    expected = {SMEAR: (smear, 'IMAGE', 'init', 'emits', 'exact'),
                EXACT: (exact, 'IMAGE', 'after_decode', 'inverts', 'exact'),
                AUDIO: (audio, 'AUDIO', 'after_decode', 'inverts', 'soft')}
    for owner, (fields, wire, at, time_map, exactness) in expected.items():
        assert fields['sockets'] == ['media'] and not fields.get('lowerings') and not fields['actions'], owner
        assert fields['media'] == {'wire_type': wire, 'at': at, 'time_map': time_map, 'exactness': exactness}, owner


def test_profiles_come_from_the_pinned_data_point_and_nothing_else(nodes, motion, runners, custom_nodes, monkeypatch, tmp_path):
    # the trap below rebinds the name a step resolves, so it must sit on the module the ``nodes`` classes live in
    assert motion.__dict__ is nodes['jerk_oracle'].read.__globals__
    profiles = support.load_module('mainodes_pinned_profiles', custom_nodes / 'ComfyUI-MAINodes/model_profiles.py')
    point = json.loads((PACK / 'data/model_profile.json').read_text())
    digest = hashlib.sha256((PACK / 'data/model_profile.json').read_bytes()).hexdigest()
    assert all(_fields(step)['data_points'] == [{'asset': 'data/model_profile.json', 'sha256': digest,
                                                 'license': 'GPL-3.0-or-later'}] for step in STEPS)
    pinned = profiles.normalize('minimax-h3', profiles.PRESETS['minimax-h3'])
    assert profiles.normalize('minimax-h3', point['minimax-h3']) == pinned
    assert runners.profile() == point['minimax-h3'] and (pinned['fps'], pinned['legal']) == (24.0, (17, 5))
    latent = _latent()
    clean = runners.jerk_oracle({'samples': latent}, WORLD, node=nodes['jerk_oracle'])
    # a registry named by the environment, a user registry and a sidecar are never read by a step
    hostile = tmp_path / 'registry.json'
    hostile.write_text(json.dumps({'minimax-h3': {'block': 8, 'hold_scale': 4, 'legal': [8, 1], 'fps': 48}}))
    monkeypatch.setenv('MAINODES_MODELS_JSON', str(hostile))
    monkeypatch.setattr(motion, '_load_profiles', lambda: (_ for _ in ()).throw(AssertionError('profiles read')))
    plan = runners.jerk_oracle({'samples': latent}, WORLD, node=nodes['jerk_oracle'])
    assert plan == clean, 'the environment registry must not change the hold map'
    held, used, length = runners.time_smear(_world_images(), plan, node=nodes['time_smear'])
    assert length == 260 == sum(used['holds']) and used['world_len'] == WORLD
    assert not list(tmp_path.glob('*.holdmap*')) and not list(tmp_path.glob('x0_step*'))


def test_the_torchaudio_stand_in_matches_real_torchaudio_values():
    import sys
    sys.path.insert(0, str(support.KIT))
    import torchaudio_lane
    golden = json.loads((FIXTURE / 'receipts/phase_vocoder.json').read_text())
    generator = torch.Generator().manual_seed(golden['seed'])
    wave = torch.randn(2, 6000, generator=generator)
    window = torch.hann_window(2048)
    spec = torch.stft(wave, 2048, 512, window=window, return_complex=True)
    advance = torch.linspace(0, torch.pi * 512, 1025)[..., None]
    for rate, row in golden['rates'].items():
        out = torch.view_as_real(torchaudio_lane.phase_vocoder(spec, float(rate), advance))
        assert list(out.shape) == row['shape']
        assert torch.allclose(out.flatten()[::97][:len(row['samples'])], torch.tensor(row['samples']), atol=1e-4), rate
    assert 'real torchaudio 2.10.0+cpu' in golden['made_with']


# --- the Dial Rack, owned by the MAINodes copy --------------------------------------------------------------

def _dials_roots(tmp_path):
    support.materialize(tmp_path)
    root = tmp_path / 'custom_nodes'
    return root, root / support.FOLDERS['dials'], root / support.FOLDERS['mainodes']


def test_with_mainodes_installed_its_copy_provides_the_dial_rack(tmp_path):
    root, dials, mainodes = _dials_roots(tmp_path)
    ownership = support.load_module('dials_pinned_ownership', dials / 'ownership.py')
    ids = lambda path: re.findall(r'node_id="(\w+)"', (path / 'dials/nodes.py').read_text())
    # both packs carry the Dial Rack under the same node ids, so exactly one may provide them
    assert 'MAIDialRack' in ids(dials) and set(ids(dials)) == set(ids(mainodes))
    assert ownership.has_mainodes_dials(str(mainodes)) and not ownership.has_mainodes_dials(str(dials))
    assert ownership.find_mainodes(str(dials), roots=[str(root)]) == str(mainodes)
    # alone, Dials provides its own rack
    alone = tmp_path / 'alone'
    alone.mkdir()
    (alone / 'ComfyUI-Dials').symlink_to(dials, target_is_directory=True)
    assert ownership.find_mainodes(str(dials), roots=[str(alone)]) is None
    # a MAINodes folder ComfyUI skips does not own the rack
    skipped = tmp_path / 'skipped'
    skipped.mkdir()
    (skipped / 'ComfyUI-MAINodes.disabled').symlink_to(mainodes, target_is_directory=True)
    assert ownership.find_mainodes(str(dials), roots=[str(skipped)]) is None


def _rack_fields():
    fields = json.loads((FIXTURE / 'dials_rack_mainodes.yaml').read_text())
    for key in ('api', 'summary', 'example', 'version', 'effects', 'status'):
        fields.pop(key)
    return fields


def _rack(footprint=None):
    fields = _rack_fields()
    if footprint is not None:
        fields['footprint'] = {**fields['footprint'], 'writes': footprint}
    return ProviderContribution('dials.rack', 1, {'pack': 'dials', 'version': '0.1.0', 'digest': 'a' * 64}, fields)


def _snapshot(*providers, selected=None):
    parameters = {'dials.rack': {'dial_asset': {'contribution': 'dial_library.sample', 'entry': 'synthetic'}}}
    return assemble_snapshot({}, list(providers), selected=selected or [row.id for row in providers],
                             admitted_actions=(JERK,), job_facts={'parameters': parameters})


def test_the_rack_provider_moves_to_mainodes_and_nothing_else_changes():
    old = json.loads((ROOT / 'tests/packs/dials/fixtures/rack.yaml').read_text())
    new = json.loads((FIXTURE / 'dials_rack_mainodes.yaml').read_text())
    changed = []

    def walk(a, b, path=''):
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(set(a) | set(b)):
                walk(a.get(key), b.get(key), f'{path}/{key}')
        elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
            for index, (x, y) in enumerate(zip(a, b)):
                walk(x, y, f'{path}[{index}]')
        elif a != b:
            changed.append(path)
    walk(old, new)
    assert changed == ['/capabilities/dials.rack/limits/footprint_status', '/capabilities/dials.rack/source_ref',
                       '/lowerings[0]/node/commit', '/lowerings[0]/node/repository',
                       '/nodes[1]/commit', '/nodes[1]/repository']
    assert old['nodes'][1]['commit'] == DIALS_PIN and old['nodes'][1]['repository'] == DIALS_REPO
    assert new['nodes'][1] == {'repository': REPO, 'commit': PIN, 'classes': ['MAIDialRack']}
    assert new['lowerings'][0]['node'] == {'repository': REPO, 'commit': PIN, 'class': 'MAIDialRack'}
    # the loader, ports, parameters and measured-in-source footprint are the dials pack's, untouched
    assert new['nodes'][0] == old['nodes'][0] and new['ports'] == old['ports'] and new['footprint'] == old['footprint']
    assert new['lowerings'][0]['inputs'] == old['lowerings'][0]['inputs']


def test_every_node_class_has_one_owning_pin_across_the_combined_selection():
    snapshot = _snapshot(*(_provider(step) for step in STEPS), _rack())
    owners = {}
    for row in snapshot.as_dict()['node_requirements']:
        for name in row['classes']:
            owners.setdefault(name, set()).add((row['repository'], row['commit']))
    assert owners['MAIDialRack'] == {(REPO, PIN)}
    assert owners['AstridDialsLoadAdmittedDial'] == {('https://github.com/banodoco/poms_packs.git', '02b4e01a49f265da765d62a9c9d5459f64387893')}
    assert all(len(pins) == 1 for pins in owners.values())
    # the de-rope steps are not graph nodes; their pin is the pack's, and it is the rack's: one MAINodes source serves both
    runners = support.load_runners()
    assert (runners.PIN['repository'], runners.PIN['commit']) == next(iter(owners['MAIDialRack']))
    assert not set(support.STEPS.values()) & set(owners)
    assert {klass for step in STEPS for klass in _fields(step)['footprint']['node_classes']} == set(support.STEPS.values())
    # the old pin names a rack MAINodes now provides: a host that has only MAINodes refuses it
    old = json.loads((ROOT / 'tests/packs/dials/fixtures/rack.yaml').read_text())
    assert old['nodes'][1]['repository'] == DIALS_REPO != REPO


@pytest.mark.parametrize('scenario, modes, writes', [
    ('both', 'both', [{'surface': 'weights:diffusion_model.condition_proj.bias', 'mode': 'additive', 'scope': 'global'},
                      {'surface': 'wrapper:diffusion_model/mai_dial_post', 'mode': 'chain', 'scope': 'global'}]),
    ('pre', 'pre', [{'surface': 'weights:diffusion_model.condition_proj.bias', 'mode': 'additive', 'scope': 'global'}]),
    ('post', 'post', [{'surface': 'wrapper:diffusion_model/mai_dial_post', 'mode': 'chain', 'scope': 'global'}]),
])
def test_the_dial_rack_footprint_measured_from_the_mainodes_copy_matches(tmp_path, scenario, modes, writes):
    """Pre dial, post dial and both in one rack, each against its own declaration, on the tiny real H3."""
    support.materialize(tmp_path / 'scratch', 'mainodes')
    receipt = tmp_path / 'receipt.json'
    snapshot = _snapshot(_rack(writes))
    result = measure(snapshot, {'dials.rack': f'{support.KIT / "dial_rack.py"}:{modes}'},
                     engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch', receipt=receipt)
    assert result['status'] == 'verified compiles', result['findings']
    recorded = json.loads((FIXTURE / 'receipts/dial_rack.json').read_text())
    expected = recorded['measurements'][scenario]
    assert result['observed']['surfaces'] == [row['surface'] for row in writes] == expected['surfaces']
    assert result['snapshot_digest'] == snapshot.digest == expected['snapshot_digest']
    for key in ('model_calls', 'baseline_model_calls', 'output_matches_baseline', 'http_routes', 'output_shapes',
                'worker_routes_reachable', 'runtime_hooks'):
        assert result['observed'][key] == expected[key], key
    assert json.loads(receipt.read_text()) == result
    # the receipt names exactly the MAINodes copy that was measured
    assert recorded['source'] == {'repository': REPO, 'commit': PIN, 'blobs': MAINODES['blobs']}
    assert recorded['ownership'] == 'ComfyUI-Dials ownership.py: MAINodes provides the Dial Rack when installed'


def test_a_footprint_that_misses_what_the_mainodes_rack_does_is_refused(tmp_path):
    support.materialize(tmp_path / 'scratch', 'mainodes')
    only_weights = [{'surface': 'weights:diffusion_model.condition_proj.bias', 'mode': 'additive', 'scope': 'global'}]
    result = measure(_snapshot(_rack(only_weights)), {'dials.rack': f'{support.KIT / "dial_rack.py"}:both'},
                     engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']), scratch=tmp_path / 'scratch')
    assert result['status'] == 'refused'
    assert 'undeclared surface: wrapper:diffusion_model/mai_dial_post' in result['findings']


def test_the_stand_in_constants_match_the_engines_own_file():
    text = (Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']) / 'comfy_extras/nodes_minimax_h3.py').read_text()
    adapter = (support.KIT / 'dial_rack.py').read_text()
    values = {name: int(re.search(rf'^{name} = (\d+)$', text, re.M).group(1))
              for name in ('CANVAS_MULTIPLE', 'REF_IMAGE_SHORT_EDGE', 'FPS', 'AUDIO_LATENT_FPS')}
    assert values == {'CANVAS_MULTIPLE': 32, 'REF_IMAGE_SHORT_EDGE': 2048, 'FPS': 24, 'AUDIO_LATENT_FPS': 40}
    assert 'minimax.CANVAS_MULTIPLE, minimax.REF_IMAGE_SHORT_EDGE, minimax.FPS, minimax.AUDIO_LATENT_FPS = 32, 2048, 24, 40' in adapter


# --- the job: compile, then run the pinned steps -----------------------------------------------------------------

def _latent():
    """A 124-frame video latent whose middle tokens are far jerkier than the rest."""
    generator = torch.Generator().manual_seed(3)
    latent = torch.randn(1, 24, 37, 4, 4, generator=generator) * 0.1
    latent[:, :, 14:24] += torch.randn(1, 24, 10, 4, 4, generator=generator) * 3
    return latent


def _world_images():
    """Each frame is one flat colour whose value names it, so any mix-up is visible byte by byte."""
    return torch.stack([torch.full((8, 8, 3), (index + 1) / 255.0) for index in range(WORLD)])


def _world_audio():
    generator = torch.Generator().manual_seed(11)
    return {'waveform': torch.rand(1, CHANNELS, WORLD * SAMPLES_PER_FRAME, generator=generator) * 1.6 - 0.8,
            'sample_rate': RATE}


def _passes(max_frames=345, max_calls=12):
    return [{'id': 'pass-1'},
            {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'}, 'sampling': {'seed': 12},
             'budget': {'max_frames': max_frames, 'max_model_calls': max_calls},
             'actions': [{'id': 'jerk', 'action': JERK, 'after': 'pass-1', 'emits': 'hold_map'}]}]


def _image(frames, count=None):
    return MediaValue('IMAGE', {'fps': FPS, 'frames': count or WORLD, 'width': 8, 'height': 8}, data=frames)


def _audio(waveform, **changes):
    return MediaValue('AUDIO', {'sample_rate': RATE, 'channels': CHANNELS, 'samples': waveform['waveform'].shape[-1]},
                      data=waveform, **changes)


class Run:
    """One de-rope job on CPU. The two samplers are stand-ins; every de-rope step is the pinned node."""

    def __init__(self, nodes, runners, assembly, budget, declared):
        self.nodes, self.runners, self.assembly, self.budget, self.declared = nodes, runners, assembly, budget, declared
        self.used = None
        self.dispatched = []

    def actions(self):
        def jerk(output, parameters):
            plan = self.runners.jerk_oracle(output, WORLD, parameters, node=self.nodes['jerk_oracle'])
            return ActionEmission('hold_map', plan, 0, 1)
        return {JERK: jerk}

    def transforms(self):
        runners, nodes = self.runners, self.nodes

        def smear(media, parameters):
            held, self.used, length = runners.time_smear(media.data, self.plan, parameters, node=nodes['time_smear'])
            clock = SampledClock.from_frame_map(hold_map_frame_map(self.used, path='smear'),
                                                canvas_frames=media.properties['frames'], padding_frames=0, path='smear')
            return MediaValue('IMAGE', {**media.properties, 'frames': length}, data=held, clock=clock)

        def exact(media, parameters):
            picks = media.clock.recovery(path='exact')
            images = runners.exact_recover(media.data, self.used, node=nodes['exact_recover'])
            return MediaValue('IMAGE', {**media.properties, 'frames': len(picks)}, data=images, picks=picks)

        def audio(media, parameters):
            recovered = runners.audio_recover(media.data, self.used, node=nodes['audio_recover'])
            return MediaValue('AUDIO', {**media.properties, 'samples': recovered['waveform'].shape[-1]},
                              data=recovered, picks=media.clock.recovery(path='audio'))
        return {SMEAR: smear, EXACT: exact, AUDIO: audio}

    def run(self, images, audio, latent):
        """Pass 1's outputs in, delivered media out; returns the stretched pass-2 input and the recovered media."""
        outputs = {'pass-1': {'samples': latent}}
        results = run_pass_actions(self.budget, self.declared[1], outputs, self.actions())
        self.dispatched.append('pass-1')
        self.plan = results['jerk'].data
        self.action = results['jerk']
        transforms = self.transforms()
        stretched = run_media_socket(self.assembly, at='init', value=_image(images), transforms=transforms)
        guard_pass_start(self.budget, 'pass-2', frames=stretched.properties['frames'])
        self.stretched = stretched
        # pass 2: a stand-in sampler regenerates every slot with values the source never has
        regenerated = stretched.data * 0.5 + 0.25
        generated_audio = {'waveform': torch.rand(1, CHANNELS, stretched.properties['frames'] * SAMPLES_PER_FRAME,
                                                  generator=torch.Generator().manual_seed(21)) - 0.5,
                           'sample_rate': RATE}
        self.dispatched.append('pass-2')
        sampled = MediaValue('IMAGE', stretched.properties, data=regenerated, clock=stretched.clock)
        recovered = run_media_socket(self.assembly, at='after_decode', value=sampled, transforms=transforms)
        heard = run_media_socket(self.assembly, at='after_decode', value=_audio(generated_audio, clock=stretched.clock),
                                 transforms=transforms)
        self.generated_audio, self.regenerated = generated_audio, regenerated
        return recovered, heard


def _compiled(tmp_path, monkeypatch, passes=None, **kwargs):
    result, graph = _compile(tmp_path, passes or _passes(**kwargs), _inputs())
    return result, graph


def _run_for(tmp_path, monkeypatch, nodes, runners, **kwargs):
    result, _ = _compiled(tmp_path, monkeypatch, **kwargs)
    declared = resolve_declared_passes(_passes(**kwargs), {'steps': 8, 'scheduler': 'simple', 'sampler': 'euler', 'seed': 1})
    return result, Run(nodes, runners, result['socket_assembly'], result['capabilities']['budget'], declared)


def test_the_derope_job_compiles_with_a_bounded_second_pass_and_a_dry_run(tmp_path, monkeypatch):
    result, graph = _compiled(tmp_path, monkeypatch)
    samplers = [key for key, row in graph.items() if row['class_type'] == 'SamplerCustomAdvanced']
    assert len(samplers) == 2 and result['capabilities']['pass_count'] == 2
    budget = result['capabilities']['budget']
    first, second = budget['passes']
    assert second['ceiling'] == {'max_frames': 345, 'max_model_calls': 12} and second['declared'] is True
    assert second['actions'] == [{'id': 'jerk', 'action': JERK, 'after': 'pass-1', 'emits': 'hold_map', 'provider': JERK}]
    # the oracle reads a latent and runs no model: it adds one window and no model call to the pass's own eight sampler steps
    assert second['planned']['windows'] == 1 and second['planned']['model_calls'] == 8
    assert second['planned']['scratch_bytes'] == 536870912 and first['declared'] is False
    assert budget['consent']['ceilings']['pass-2'] == second['ceiling']
    media = {row['provider']: row for row in result['socket_assembly']['media']}
    assert media[SMEAR]['time_map'] == 'emits' and media[EXACT]['time_map'] == 'inverts'
    assert media[AUDIO]['exactness'] == 'soft' and media[EXACT]['exactness'] == media[SMEAR]['exactness'] == 'exact'


def test_the_second_pass_schedule_comes_from_denoise_start():
    api = _generation_api(denoise={'start': 0.55})
    schedule = _one(api, 'BasicScheduler')
    assert schedule['inputs']['denoise'] == 0.55
    truncated = _oracle_basic_scheduler(12.0, 8, 0.55)
    full = _oracle_basic_scheduler(12.0, 8, 1.0)
    assert len(truncated) == len(full) == 9 and truncated[0] < full[0] == pytest.approx(1.0)


def test_the_job_runs_on_cpu_through_the_pinned_nodes(tmp_path, monkeypatch, nodes, runners):
    result, run = _run_for(tmp_path, monkeypatch, nodes, runners)
    # every step is a class from the pinned file: its source is the pinned blob, not a copy or a stand-in
    pinned = support.RECEIPT['mainodes']['blobs']['motion.py']
    for step, klass in nodes.items():
        assert klass.__name__ == support.STEPS[step]
        assert support.git_blob(Path(inspect.getfile(klass)).read_bytes()) == pinned
    images = _world_images()
    recovered, heard = run.run(images, _world_audio(), _latent())
    assert run.dispatched == ['pass-1', 'pass-2']
    # the action: a real Jerk Oracle read of the base latent
    holds = run.plan['holds']
    assert run.plan['world_len'] == WORLD == len(holds) and max(holds) == 4 and holds[0] == holds[-1] == 1
    # the stretch: a real Time Smear, raised to a legal H3 length, and bounded before pass 2 sampled
    assert run.stretched.properties['frames'] == sum(run.used['holds']) == 260 == run.action.frames
    assert run.stretched.properties['frames'] <= run.budget['passes'][1]['ceiling']['max_frames']
    stretched = run.stretched.data
    assert torch.equal(stretched, images[torch.tensor([i for i, h in enumerate(run.used['holds']) for _ in range(h)])])
    # the inverse: a real Exact Recover, the first frame of every hold group of the regenerated pass
    starts = torch.tensor(run.stretched.clock.recovery(path='test'))
    assert recovered.properties == {'fps': FPS, 'frames': WORLD, 'width': 8, 'height': 8}
    assert torch.equal(recovered.data, run.regenerated[starts]) and recovered.picks == tuple(starts.tolist())
    assert len(recovered.picks) == run.stretched.clock.delivered_length == WORLD
    # audio comes back to the real length through a real Audio Recover
    assert heard.properties == {'sample_rate': RATE, 'channels': CHANNELS, 'samples': WORLD * SAMPLES_PER_FRAME}
    assert heard.data['waveform'].shape == (1, CHANNELS, WORLD * SAMPLES_PER_FRAME) and heard.data['sample_rate'] == RATE


def test_an_unstretched_job_recovers_the_clip_it_started_with(tmp_path, monkeypatch, nodes, runners):
    """The inverse of the smear, on the pinned nodes alone, returns every source frame."""
    plan = {'holds': [1, 3, 1, 2] * 31, 'world_len': WORLD}
    held, used, length = runners.time_smear(_world_images(), plan, node=nodes['time_smear'])
    assert length == 5 + 17 * -(-(sum(plan['holds']) - 5) // 17) == sum(used['holds'])
    assert torch.equal(runners.exact_recover(held, used, node=nodes['exact_recover']), _world_images())


def _pcm(waveform):
    """Interleaved 16-bit samples, the form the kept-sample copy works in."""
    data = waveform.squeeze(0).clamp(-1, 1).mul(32767).round().to(torch.int16)
    return data.t().contiguous().numpy().tobytes()


def _frames(images):
    return [frame.contiguous().numpy().tobytes() for frame in images]


def test_kept_frames_are_exact_and_recovered_audio_is_labelled_soft(tmp_path, monkeypatch, nodes, runners):
    result, run = _run_for(tmp_path, monkeypatch, nodes, runners)
    images, audio = _world_images(), _world_audio()
    recovered, heard = run.run(images, audio, _latent())
    kept_frames = [0, 1, 2, 3, 100, 101, 123]
    kept_samples = [[0, 4000], [124000, 130000]]
    clock, picks = run.stretched.clock, recovered.picks
    source, final = _frames(images), _frames(recovered.data)
    # a kept frame that came from the passes is not the source frame, so exactness must come from restoration
    assert all(final[frame] != source[frame] for frame in kept_frames)
    composed = restore_world_clock(clock=clock, picks=picks, pass_frames=_frames(run.regenerated),
                                   source_frames=source, kept_frames=kept_frames,
                                   pass_samples=_pcm(heard.data['waveform']), source_samples=_pcm(audio['waveform']),
                                   kept_samples=kept_samples, channels=CHANNELS)
    assert len(composed.frames) == WORLD
    for frame in range(WORLD):
        assert composed.frames[frame] == (source[frame] if frame in kept_frames else final[frame])
    proof = verify_world_ownership(composed.ownership, source_frames=source, final_frames=composed.frames,
                                   source_samples=_pcm(audio['waveform']), final_samples=composed.samples)
    assert proof['status'] == 'source_owned_byte_identical' and proof['audio'] == kept_samples
    width = CHANNELS * 2
    original, delivered, soft = _pcm(audio['waveform']), composed.samples, _pcm(heard.data['waveform'])
    for start, end in kept_samples:
        assert delivered[start * width:end * width] == original[start * width:end * width]
    # outside the kept spans the audio is the recovered track, which is not the source track
    assert delivered[4000 * width:124000 * width] == soft[4000 * width:124000 * width] != original[4000 * width:124000 * width]
    # the declaration says so, and a soft transform cannot feed a kept audio span
    assert {row['provider']: row['exactness'] for row in run.assembly['media']}[AUDIO] == 'soft'
    snapshot = _snapshot(*(_provider(step) for step in STEPS))
    with pytest.raises(ValueError, match=f'{AUDIO}: a soft media transform cannot feed a kept audio span'):
        prepare_socket_assembly(snapshot, {'canvas': {'frames': WORLD}}, frame_map=tuple(range(WORLD)), arrangement='native',
                                kept_audio_samples=tuple(map(tuple, kept_samples)))
    prepare_socket_assembly(snapshot, {'canvas': {'frames': WORLD}}, frame_map=tuple(range(WORLD)), arrangement='native',
                            kept_frames=tuple(kept_frames))  # exact picture transforms may feed kept frames
    # the per-pass receipt names the soft step and the pin of the code that ran
    transforms = {'pass-2': [{'provider': row['provider'], 'wire_type': row['wire_type'], 'at': row['at'],
                              'time_map': row['time_map'], 'exactness': row['exactness'], 'pin': PIN}
                             for row in run.assembly['media']]}
    records = [{'id': 'pass-1', 'init': None, 'sampling': {'seed': 11, 'steps': 8, 'sampler': 'euler'}, 'overrides': [],
                'providers': []},
               {'id': 'pass-2', 'init': {'pass': 'pass-1', 'output': 'decoded'},
                'sampling': {'seed': 12, 'steps': 8, 'sampler': 'euler'}, 'overrides': ['seed'], 'providers': []}]
    rows = pass_receipt_rows(records, source_sha256=hashlib.sha256(b''.join(source)).hexdigest(), transforms=transforms)
    receipt = build_pass_receipt(rows, composed.ownership)
    assert check_pass_rows(receipt['passes']) and [row['exactness'] for row in receipt['passes'][1]['transforms']].count('soft') == 1
    assert all(row['pin'] == PIN for row in receipt['passes'][1]['transforms'])


def test_the_stretch_respects_its_budget(tmp_path, monkeypatch, nodes, runners):
    # exactly at the measured stretch: runs
    _, run = _run_for(tmp_path / 'at', monkeypatch, nodes, runners, max_frames=260)
    run.run(_world_images(), _world_audio(), _latent())
    assert run.dispatched == ['pass-1', 'pass-2']
    # one frame under it: stopped before the second sampler, with nothing stretched or sampled
    _, run = _run_for(tmp_path / 'under', monkeypatch, nodes, runners, max_frames=259)
    with pytest.raises(ValueError, match='pass-2: measured stretch of 260 frames exceeds the accepted ceiling of 259; the pass is not dispatched'):
        run.run(_world_images(), _world_audio(), _latent())
    assert run.dispatched == [] and run.used is None
    # a hold-map action with no declared ceiling is refused before claim: its length is unknown until the oracle ran
    unbounded = [{'id': 'pass-1'}, {key: value for key, value in _passes()[1].items() if key != 'budget'}]
    with pytest.raises(CompilationError, match='pass-2: action jerk emits a hold map, so the pass length is unbounded'):
        _compiled(tmp_path / 'plan', monkeypatch, unbounded)


def test_a_smear_that_grows_past_the_oracles_map_is_stopped_before_the_second_sampler(tmp_path, monkeypatch, nodes, runners):
    """expand_to_end runs a short hot span to the last frame, so the stretch can exceed the length the plan was bounded at."""
    plan = {'holds': [1] * 100 + [4] * 10 + [1] * 14, 'world_len': WORLD}
    _, run = _run_for(tmp_path, monkeypatch, nodes, runners, max_frames=200)
    results = run_pass_actions(run.budget, run.declared[1], {'pass-1': None},
                               {JERK: lambda output, parameters: ActionEmission('hold_map', plan, 0, 1)})
    # the plan alone pads to 158 frames, inside the 200-frame ceiling, so the action passes the guard
    assert results['jerk'].frames == 158
    run.plan = results['jerk'].data
    stretched = run.transforms()[SMEAR](_image(_world_images()), {})
    assert stretched.properties['frames'] == 209 and run.used['holds'][-1] > 1
    # the measured media stretch is held to the same ceiling before pass 2 is dispatched
    with pytest.raises(ValueError, match='pass-2: measured stretch of 209 frames exceeds the accepted ceiling of 200; the pass is not dispatched'):
        guard_pass_start(run.budget, 'pass-2', frames=stretched.properties['frames'])
    # the same map with expand_to_end off keeps the plan's length
    held, used, length = runners.time_smear(_world_images(), plan, {'expand_to_end': False}, node=nodes['time_smear'])
    assert length == 158 == len(held)


# --- a submitted job: build, then run the passes through the shipped stage runner ------------------------------

RECIPE_WORLD, RECIPE_SAMPLED = 120, 124  # the de-rope recipe at 5 s: a 120-frame clip on a 124-frame run


def _derope_build(tmp_path, monkeypatch, **fills):
    """Build the filled ``h3:de-rope`` recipe through the H3 entry's own build hook, as a dry run."""
    from PIL import Image

    from astrid.core.generation.engine_facts import comfyui_facts
    from tests.packs.h3_av.test_hp_9 import _derope_host, _filled
    from tests.packs.h3_av.test_provider_snapshot_integration import _hooks

    hooks = _hooks()
    _derope_host(monkeypatch)
    tmp_path.mkdir(parents=True, exist_ok=True)
    request = tmp_path / 'request.json'
    request.write_text(json.dumps(_filled('de-rope', **fills)))
    unused = tmp_path / 'unused.png'
    Image.new('RGB', (64, 64), 'teal').save(unused)
    inputs = {'request': str(request), 'asset_map': {'unused': str(unused)}}
    engine = comfyui_facts()
    built = hooks.build(inputs, {}, tmp_path / 'job', engine=engine)
    return hooks, built, inputs, engine


class Stages:
    """A stand-in stage executor: records what each pass is dispatched with and samples nothing."""

    def __init__(self, hooks):
        self.pass_run, self.generation = hooks._shared('pass_run'), hooks._shared('generation')
        self.seen = []

    def __call__(self, stage):
        self.seen.append(stage)
        frames, media = stage.frames, self.generation.MediaValue
        if stage.init is None:
            images = torch.stack([torch.full((8, 8, 3), (index + 1) / 255.0) for index in range(frames)])
        else:  # regenerate every slot with values the earlier pass never has
            images = stage.init.images.data * 0.5 + 0.25
        self.regenerated = images
        waveform = torch.rand(1, CHANNELS, frames * SAMPLES_PER_FRAME, generator=torch.Generator().manual_seed(21)) - 0.5
        return self.pass_run.PassOutput(
            {'samples': _latent()}, media('IMAGE', {'fps': FPS, 'frames': frames, 'width': 8, 'height': 8}, data=images),
            media('AUDIO', {'sample_rate': RATE, 'channels': CHANNELS, 'samples': frames * SAMPLES_PER_FRAME},
                  data={'waveform': waveform, 'sample_rate': RATE}))


def _steps(hooks, nodes, runners, jerk=None):
    """The pinned de-rope steps as the host's runners; Time Smear reads the map its action emitted."""
    budget, generation, timing = (hooks._shared(name) for name in ('budget', 'generation', 'timing'))
    used = {}

    def oracle(output, parameters):
        return budget.ActionEmission('hold_map', runners.jerk_oracle(
            output.latent, output.images.properties['frames'], parameters, node=nodes['jerk_oracle']), 0, 1)

    def transforms(pass_id, results):
        def smear(media, parameters):
            held, used['map'], length = runners.time_smear(media.data, results['jerk'].data, parameters,
                                                           node=nodes['time_smear'])
            clock = timing.SampledClock.from_frame_map(timing.hold_map_frame_map(used['map'], path='smear'),
                                                       canvas_frames=media.properties['frames'], padding_frames=0,
                                                       path='smear')
            return generation.MediaValue('IMAGE', {**media.properties, 'frames': length}, data=held, clock=clock)

        def exact(media, parameters):
            picks = media.clock.recovery(path='exact')
            images = runners.exact_recover(media.data, used['map'], node=nodes['exact_recover'])
            return generation.MediaValue('IMAGE', {**media.properties, 'frames': len(picks)}, data=images, picks=picks)

        def audio(media, parameters):
            recovered = runners.audio_recover(media.data, used['map'], node=nodes['audio_recover'])
            return generation.MediaValue('AUDIO', {**media.properties, 'samples': recovered['waveform'].shape[-1]},
                                         data=recovered, picks=media.clock.recovery(path='audio'))
        return {SMEAR: smear, EXACT: exact, AUDIO: audio}

    return hooks._shared('pass_run').PassSteps({JERK: jerk or oracle}, transforms), used


def test_a_submitted_derope_job_runs_its_steps_between_passes_and_delivers_the_world_length(
        tmp_path, monkeypatch, nodes, runners):
    hooks, built, _, _ = _derope_build(tmp_path, monkeypatch)
    view = built['plan']['resolved_job_view']
    assert view['run_time_steps'] == {'actions': {'derope': ['jerk']},
                                      'media': {'init': [SMEAR], 'after_decode': [AUDIO, EXACT]}}
    sample = Stages(hooks)
    steps, used = _steps(hooks, nodes, runners)
    run = hooks.run_passes(tmp_path / 'job', sample=sample, steps=steps)
    base, derope = sample.seen
    assert (base.pass_id, derope.pass_id) == ('base', 'derope')
    # the base pass samples the job's own run; the oracle reads it and plans the stretch over the clip
    assert base.frames == RECIPE_SAMPLED and base.init is None
    holds = run.actions['derope']['jerk'].data['holds']
    assert len(holds) == RECIPE_WORLD and max(holds) > 1
    # the second pass is dispatched at the measured stretch, from the stretched clip, inside its ceiling
    stretched = derope.init.images
    assert derope.frames == stretched.properties['frames'] == sum(used['map']['holds']) > RECIPE_SAMPLED
    assert stretched.clock is not None and derope.frames <= 345
    assert derope.record['denoise'] == {'start': 0.55}
    # the delivered clip is back on the world clock: the first slot of every hold group of the regenerated pass
    assert run.images.properties['frames'] == RECIPE_WORLD == run.clocks['derope'].delivered_length
    assert run.images.clock is None and len(run.images.picks) == RECIPE_WORLD
    assert torch.equal(run.images.data, sample.regenerated[torch.tensor(run.images.picks)])
    assert run.audio.properties['samples'] == RECIPE_WORLD * SAMPLES_PER_FRAME


def test_an_over_ceiling_measured_stretch_stops_before_the_second_sampler(tmp_path, monkeypatch, nodes, runners):
    hooks, _, _, _ = _derope_build(tmp_path, monkeypatch, max_frames=180)
    plan = {'holds': [1] * 96 + [4] * 10 + [1] * 14, 'world_len': RECIPE_WORLD}
    emission = hooks._shared('budget').ActionEmission
    # the plan alone pads to 158 frames, inside the ceiling; expand_to_end grows the smear past it
    steps, _ = _steps(hooks, nodes, runners, jerk=lambda output, parameters: emission('hold_map', plan, 0, 1))
    sample = Stages(hooks)
    with pytest.raises(ValueError, match=r'derope: measured stretch of (\d+) frames exceeds the accepted ceiling '
                                         r'of 180; the pass is not dispatched') as refused:
        hooks.run_passes(tmp_path / 'job', sample=sample, steps=steps)
    assert int(re.search(r'stretch of (\d+)', str(refused.value)).group(1)) == 192
    assert [stage.pass_id for stage in sample.seen] == ['base']


def test_a_live_build_of_a_derope_job_is_refused_before_claim(tmp_path, monkeypatch):
    hooks, _, inputs, engine = _derope_build(tmp_path / 'dry', monkeypatch)

    def publish(path, expected):
        raise AssertionError('nothing is published for a job the engine refuses')
    with pytest.raises(ValueError, match='this engine submits one graph and cannot run them, so the job is '
                                         'refused before claim'):
        hooks.build(inputs, {}, tmp_path / 'live', engine=engine, publish_source=publish)
