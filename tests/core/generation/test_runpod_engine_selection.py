"""RunPod engine selection and pending target admission."""
from __future__ import annotations

import hashlib
import json
import wave
from contextlib import contextmanager
from types import SimpleNamespace
from pathlib import Path

import pytest

import astrid.sdk.generation as generation
from astrid.core.contracts.errors import AstridError
from astrid.core.generation import entries
from astrid.sdk.generation import GenerationFacade
from astrid.sdk.results import InvocationResult

LIVE_PLACEMENT = {'kind': 'runpod', 'machine': 'pod-a'}
# Explicit refusals a target route may answer with instead of resolving.
# 'missing_node_pack': a typed readiness refusal with its own stable code whose message names the missing node
# and the fix (install it on the target, or choose a target that has it). With h3 declaring the kind's plain
# inputs (5fe9ed7a0), an attached video/i2v default resolves to h3 and may refuse this way (recorded no-LTX-fallback).
REFUSALS = {'runpod_engine_unavailable', 'missing_dependency',
            'engine_not_found', 'COMFY_TARGET_NO_MODEL', 'missing_node_pack'}
TARGETS = ('auto', 'managed', 'runpod', 'attached')


def _slot_kwargs(modality, mode, image, audio_ref=None):
    """Minimal public inputs per default slot; a new slot must be listed here."""
    return {('image', 't2i'): dict(prompt='a boat'),
            ('image', 'edit'): dict(mode='edit', prompt='a boat', image_ref=str(image)),
            ('audio', 'tts'): dict(mode='tts', text='hello'),
            ('audio', 'transcribe'): dict(mode='transcribe', audio_ref=str(audio_ref)),
            ('audio', 'music'): dict(mode='music', prompt='a song'),
            ('audio', 'sfx'): dict(mode='sfx'),
            ('video', 'i2v'): dict(prompt='a boat', image_ref=str(image))}[(modality, mode)]


# Default slots come from the facade's own mapping, plus the video default.
from tests.helpers.generation_defaults import default_entries
SLOT_DEFAULTS = default_entries()
SLOTS = sorted({*SLOT_DEFAULTS, ('video', 'i2v')})


@pytest.fixture
def image(tmp_path):
    from PIL import Image

    path = tmp_path / 'start.png'
    # H3 planning decodes the reference; use a real still at its output canvas size.
    Image.new('RGB', (1024, 576)).save(path, format='PNG')
    return path


@pytest.fixture
def audio_ref(tmp_path):
    path = tmp_path / 'reference.wav'
    with wave.open(str(path), 'wb') as stream:
        stream.setnchannels(1)
        stream.setsampwidth(2)
        stream.setframerate(16000)
        stream.writeframes(b'\0\0' * 16000)
    return path


@pytest.fixture
def attached_url():
    """A human-attached ComfyUI on loopback, provisioned like the stand-in pod: the default workflows'
    real node schemas and the model files each engine's install receipt lists (no weights on CPU)."""
    from tests.integrations.runpod_slot_pod import PodComfy, pin_object_info, receipt_files
    from tests.integrations.test_runpod_slot_path_cpu import SLOTS as CPU_SLOTS, SlotPod, _attached_comfy, _slot_classes
    classes = set().union(*(_slot_classes(slot) for slot in CPU_SLOTS))
    pod = SlotPod.__new__(SlotPod)  # receipts only: no provider HTTP
    pod.receipts, pod.schema, pod.volume = {}, pin_object_info(), None  # no network volume: the receipt's models root is the engine's own
    pod.volume = None
    files = []
    for engine in dict.fromkeys(("comfyui", *entries.runpod_engines())):
        files += receipt_files(pod._receipt_for(engine))
    with _attached_comfy(PodComfy(classes, lambda: files, extra=pin_object_info())) as url:
        yield url


def _target_value(target, request):
    """The request's target: 'attached' is the loopback ComfyUI's address, others pass through."""
    return request.getfixturevalue('attached_url') if target == 'attached' else target


@pytest.fixture
def live_machine(monkeypatch):
    from astrid.core.generation import placement
    monkeypatch.setattr(placement, '_runpod_leases', lambda kind: [
        {'machine': 'pod-a', 'id': 'pod-a', 'live': True}])


class NoPodClient:
    """Admission fake: records tasks; touching the RunPod owner fails the test."""

    def __init__(self):
        self.calls = []

    @property
    def runpod_generation_owner(self):
        pytest.fail('RunPod owner (pod creation) reached from the facade')

    @property
    def media(self):
        def import_file(*, project, path):
            digest = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
            return SimpleNamespace(ok=True, data={'object_id': digest, 'filename': path.name})
        return SimpleNamespace(import_file=import_file)

    def invoke_result(self, capability, **kwargs):
        self.calls.append((capability, kwargs))
        return InvocationResult(capability, 'executor', 'command', True,
                                kernel_task_id='task-a', raw_result={'state': 'queued'})


def test_managed_preview_and_live_freeze_declarations_with_installed_alternate(monkeypatch, tmp_path):
    from astrid.core.generation import preflight
    from astrid.core.generation.backends.comfy_target import _resolve_roles
    from astrid.core.generation.engine_local_endpoint import record_engine_root
    from astrid.core.model_catalog.registry import ModelRegistry

    # The target has only the second declared VAE choice. Managed selection
    # must freeze the first declaration for both calls and let the host verify
    # that exact selection after alignment, without consulting this inventory.
    alternate = SimpleNamespace(target=SimpleNamespace(url='http://127.0.0.1:8188'),
        object_info=lambda: {'VAELoader': {'input': {'required': {
            'vae_name': [[r'FLUX1\ae.safetensors']]}}}})
    declaration = ModelRegistry.load_default().get('z-image').modes['t2i'].backends['local'].model_roles['vae']
    resolved, failures = _resolve_roles(SimpleNamespace(model_roles={'vae': declaration}), alternate.object_info())
    assert resolved == {'vae': r'FLUX1\ae.safetensors'} and not failures
    selections = []
    # Keep real managed deferral: the installed client must never be bound
    # while preparing declarations. Admission only needs the registered root.
    record_engine_root('comfyui', str(tmp_path / 'engine'))
    monkeypatch.setattr(preflight, '_installed_managed_target',
                        lambda *args, **kwargs: selections.append(alternate) or alternate)
    graphs = []
    prepare = generation._prepare_catalog_target_workflow
    def capture(**kwargs):
        assert kwargs['target_client'] is None
        result = prepare(**kwargs)
        graphs.append(result[0].compile('api'))
        return result
    monkeypatch.setattr(generation, '_prepare_catalog_target_workflow', capture)
    facade = GenerationFacade()
    args = dict(entry='z-image', prompt='a boat', seed=7, placement='managed')
    dry = facade.image(**args, dry_run=True)
    client = NoPodClient()
    facade.image(**args, client=client, project='demo', wait=False)
    assert dry['status'] == 'ready'
    assert not selections
    assert len(graphs) == 2 and graphs[0] == graphs[1]
    vaes = [node['inputs']['vae_name'] for node in graphs[0].values()
            if node['class_type'] == 'VAELoader']
    assert vaes == ['ae.safetensors']
    assert 'comfy_url' not in client.calls[0][1]['inputs']


def _expected_engine(entry_id, mode):
    entry = entries.find_entry(entry_id)
    if entry is None:  # a catalog id: its local template owns the models
        from astrid.core.model_catalog.registry import ModelRegistry
        template = ModelRegistry.load_default().get(entry_id).modes[mode].backends['local'].template
        entry = entries.find_entry(template)
    return entries.runpod_engine(entry)


def _call(modality, mode, image, audio_ref=None, **kwargs):
    return getattr(GenerationFacade(), modality)(**_slot_kwargs(modality, mode, image, audio_ref), **kwargs)


# An attached ComfyUI resolves sfx and tts only where their model weights are installed; the CPU
# harness keeps none, so those two attached cells need a GPU host to resolve (readiness refuses with
# missing_model / input_rejected on CPU, as it should).
_NEEDS_WEIGHTS = {(('audio', 'sfx'), 'attached'), (('audio', 'tts'), 'attached')}
_CELLS = [pytest.param(slot, target, id=f"{'/'.join(slot)}-{target}",
                       marks=pytest.mark.gpu if (slot, target) in _NEEDS_WEIGHTS else ())
          for target in TARGETS for slot in SLOTS]


@pytest.mark.parametrize('slot,target', _CELLS)
# Measured 90 s on a hosted run (CI 43348849041); the suite default is 120 s.
@pytest.mark.timeout(300)
def test_default_slot_resolves_to_requested_target_or_refuses(slot, target, image, audio_ref, monkeypatch, request):
    modality, mode = slot
    if target != 'runpod':
        monkeypatch.setattr(entries, 'runpod_engine', lambda *a, **k: pytest.fail('RunPod engine chosen'))
        monkeypatch.setattr(generation, '_runpod_placement_policy', lambda *a, **k: pytest.fail('RunPod policy'))
    try:
        plan = _call(modality, mode, image, audio_ref=audio_ref,
                     placement=_target_value(target, request), dry_run=True)
    except AstridError as exc:
        assert exc.code in REFUSALS, (slot, target, exc.code, str(exc))
        return
    resolved = dict(plan)['target']
    if target == 'runpod':
        assert resolved['placement'] == 'runpod'
        assert resolved['engine'] == _expected_engine(dict(plan)['entry']['id'], mode)
    else:
        assert resolved.get('placement') != 'runpod'


@pytest.mark.parametrize('slot', [s for s in SLOTS if s[1] in {'t2i', 'edit', 'tts', 'music'}],
                         ids=lambda slot: '/'.join(slot))
# Measured 108 s on a hosted run (CI 43348849041); the suite default is 120 s.
@pytest.mark.timeout(300)
def test_dry_run_target_and_engine_equal_live_policy(slot, image, live_machine):
    modality, mode = slot
    plan = dict(_call(modality, mode, image, placement='runpod', dry_run=True))
    client = NoPodClient()
    _call(modality, mode, image, placement=LIVE_PLACEMENT, client=client, project='demo', wait=False)
    assert [capability for capability, _ in client.calls] == ['vibecomfy.run']
    inputs = client.calls[0][1]['inputs']
    policy = json.loads(inputs['placement_policy'])
    assert 'comfy_url' not in inputs  # never a local execution path
    assert (policy['kind'], policy['engine']) == (plan['target']['placement'], plan['target']['engine'])
    assert set(policy) <= {'kind', 'engine', 'machine'}
    assert inputs['generation_intent']['metadata']['model'] == plan['entry']['id']


@pytest.mark.parametrize('slot,engine', [(('audio', 'tts'), 'comfyui'), (('audio', 'music'), 'comfyui'),
                                         (('image', 't2i'), 'comfyui'), (('image', 'edit'), 'comfyui')],
                         ids=lambda value: '/'.join(value) if isinstance(value, tuple) else value)
# Measured 109 s on a hosted run (CI 43348849041); the suite default is 120 s.
@pytest.mark.timeout(300)
def test_runpod_engine_matches_slot_recipe(slot, engine, image, live_machine):
    modality, mode = slot
    plan = dict(_call(modality, mode, image, placement='runpod', dry_run=True))
    assert plan['target']['engine'] == engine
    client = NoPodClient()
    _call(modality, mode, image, placement=LIVE_PLACEMENT, client=client, project='demo', wait=False)
    policy = json.loads(client.calls[0][1]['inputs']['placement_policy'])
    assert policy == {'kind': 'runpod', 'engine': engine, 'machine': 'pod-a'}


@pytest.mark.parametrize('message', ['required values were not supplied', 'input contract incomplete'])
def test_automatic_selection_skips_only_typed_missing_entry_inputs(monkeypatch, message):
    from astrid.core.generation import defaults, settings, availability
    from astrid.core.generation import placement as placements

    candidates = [
        {'id': 'a-contributed', 'kind': 'video', 'modes': ['t2v'], 'bundle': 'a.py',
         'hooks_declared': True},
        {'id': 'b-ordinary', 'kind': 'video', 'modes': ['t2v'], 'bundle': 'b.py'},
    ]
    monkeypatch.setattr(settings, 'read', lambda *a, **k: {})
    monkeypatch.setattr(placements, 'resolve_placement', lambda *a, **k: SimpleNamespace(kind='runpod', machine=None))
    monkeypatch.setattr(placements, 'validate_placement', lambda value: value)
    monkeypatch.setattr(defaults, 'pinned_entry', lambda *a, **k: None)
    monkeypatch.setattr(defaults, 'ordered_ids', lambda *a, **k: ())
    monkeypatch.setattr(entries, 'user_entries', lambda: candidates)
    monkeypatch.setattr(entries, 'ready_entries', lambda: [])
    monkeypatch.setattr(availability, 'require_entry_available', lambda *a, **k: None)
    monkeypatch.setattr(entries, 'describe_entry', lambda *a, **k: {'inputs': [{'name': 'request'}]})
    monkeypatch.setattr(entries, 'validate_inputs', lambda *a, **k: (_ for _ in ()).throw(
        entries.MissingRequiredEntryInputsError(message)))
    monkeypatch.setattr(entries, 'runpod_engine', lambda *a, **k: 'comfyui')

    @contextmanager
    def snapshot(path):
        yield Path(path)

    class CandidateReached(Exception):
        pass

    monkeypatch.setattr(generation, '_snapshot_generation_workflow', snapshot)
    monkeypatch.setattr(entries, 'prepare', lambda frozen, **kw: (_ for _ in ()).throw(CandidateReached(str(frozen))))
    with pytest.raises(CandidateReached, match='b.py'):
        GenerationFacade()._generate_on_target_impl(
            _job_dirs=[], registry=SimpleNamespace(list_by_modality=lambda _: []), model=None,
            mode='t2v', modality='video', placement='runpod', execution=None,
            inputs={'prompt': 'boat'}, dry_run=True)


def test_runpod_request_never_selects_a_local_target(image, live_machine, monkeypatch):
    from astrid.core.generation import preflight
    monkeypatch.setattr(preflight, 'select_generation_target', lambda *a, **k: pytest.fail('local target selected'))
    client = NoPodClient()
    _call('audio', 'music', image, placement=LIVE_PLACEMENT, client=client, project='demo', wait=False)
    assert len(client.calls) == 1


@pytest.mark.parametrize('target', ['auto', 'managed'])
def test_local_request_never_reaches_runpod(target, image, monkeypatch):
    monkeypatch.setattr(entries, 'runpod_engine', lambda *a, **k: pytest.fail('RunPod engine chosen'))
    monkeypatch.setattr(generation, '_runpod_placement_policy', lambda *a, **k: pytest.fail('RunPod policy'))
    client = NoPodClient()
    with pytest.raises(AstridError) as raised:  # no local engine in the test environment
        _call('audio', 'music', image, placement=target, client=client, project='demo', wait=False)
    assert raised.value.code in REFUSALS
    assert client.calls == []


# Measured 112 s on a hosted run (CI 43348849041); the suite default is 120 s.
@pytest.mark.timeout(300)
def test_uncovered_entry_reaches_submission(image, live_machine):
    client = NoPodClient()
    _call('video', 'i2v', image, placement=LIVE_PLACEMENT, client=client, project='demo', wait=False)
    assert [capability for capability, _ in client.calls] == ['vibecomfy.run']


@pytest.mark.parametrize('pinned', [False, True])
def test_selected_h3_does_not_fall_back_when_required_inputs_missing(image, live_machine, monkeypatch, pinned):
    from astrid.core.generation import defaults
    if pinned:
        monkeypatch.setattr(defaults, 'pinned_entry', lambda *args: 'h3')
        monkeypatch.setattr(defaults, 'ordered_ids', lambda *args: ('h3',))
    client = NoPodClient()
    # h3 declares the kind's plain inputs (5fe9ed7a0): prompt alone still lacks a reference.
    with pytest.raises(Exception, match='requires a reference|prompt with exactly one of'):
        GenerationFacade().video(prompt='a boat', placement='runpod',
                                 client=client, project='demo', wait=False,
                                 **({} if pinned else {'entry': 'h3'}))
    assert client.calls == []


@pytest.mark.parametrize('pinned', [False, True])
def test_selected_h3_accepts_plain_image_inputs_without_falling_back(image, live_machine, monkeypatch, pinned):
    from astrid.core.generation import defaults
    if pinned:
        monkeypatch.setattr(defaults, 'pinned_entry', lambda *args: 'h3')
        monkeypatch.setattr(defaults, 'ordered_ids', lambda *args: ('h3',))
    chosen = []
    real = entries.runpod_engine
    monkeypatch.setattr(entries, 'runpod_engine', lambda entry: chosen.append(entry['id']) or real(entry))
    client = NoPodClient()
    GenerationFacade().video(prompt='a boat', image_ref=str(image), placement='runpod',
                             client=client, project='demo', wait=False,
                             **({} if pinned else {'entry': 'h3'}))
    assert chosen == ['h3']
    assert [capability for capability, _ in client.calls] == ['vibecomfy.run']


def test_uncovered_entry_selects_recipe():
    entry = entries.find_entry('video/ltx2_3_i2v')
    assert entry is not None
    assert entries.runpod_engine(entry) == 'comfyui'


def test_real_entry_declares_its_engine_beside_a_second_recipe(monkeypatch):
    """A resolved entry carries its declared engine, so two RunPod rows still resolve by identity.

    W2 adds the Wan2GP ``linux-x86_64-cu130`` row; the real ``h3`` and ``ltx2_3_i2v``
    entries must keep resolving to their own engine rather than being refused.
    """
    monkeypatch.setattr(entries, 'runpod_engines', lambda: ('comfyui', 'wan2gp'))
    for entry_id in ('h3', 'video/ltx2_3_i2v'):
        entry = entries.find_entry(entry_id)
        assert entry is not None and entry['engine'] == 'comfyui'
        assert entries.runpod_engine(entry) == 'comfyui'


def test_live_runpod_selection_defaults_the_workflow_engine_beside_a_second_recipe(monkeypatch, image, live_machine):
    """The facade's auto-selection hands ``runpod_engine`` a raw discovery row with no ``engine``.

    Once W2 adds the Wan2GP ``linux-x86_64-cu130`` row, an undecided workflow candidate must
    default to the local workflow engine rather than refuse (#4074/7890083114 finding 1).
    """
    monkeypatch.setattr(entries, 'runpod_engines', lambda: ('comfyui', 'wan2gp'))
    seen: list = []
    real = entries.runpod_engine
    monkeypatch.setattr(entries, 'runpod_engine', lambda entry: seen.append(entry) or real(entry))
    client = NoPodClient()
    _call('video', 'i2v', image, placement=LIVE_PLACEMENT, client=client, project='demo', wait=False)
    assert seen and seen[0]['engine'] == 'comfyui'


def test_engine_choice_is_by_declared_identity_not_recipe_order(monkeypatch):
    monkeypatch.setattr(entries, 'runpod_engines', lambda: ('comfyui', 'wan2gp'))
    assert entries.runpod_engine({'id': 'x', 'engine': 'wan2gp'}) == 'wan2gp'
    assert entries.runpod_engine({'id': 'x', 'engine': 'comfyui'}) == 'comfyui'
    for refused in ({'id': 'x'}, {'id': 'x', 'engine': 'other'}):
        with pytest.raises(AstridError) as raised:
            entries.runpod_engine(refused)
        assert raised.value.code == 'runpod_engine_unavailable'
    monkeypatch.setattr(entries, 'runpod_engines', lambda: ('comfyui',))
    assert entries.runpod_engine({'id': 'x'}) == 'comfyui'
    monkeypatch.setattr(entries, 'runpod_engines', lambda: ())
    with pytest.raises(AstridError) as raised:
        entries.runpod_engine({'id': 'x'})
    assert raised.value.code == 'runpod_engine_unavailable'


def test_pending_target_does_not_check_controller_lock():
    entry = {'needs': [{'class_type': 'UNETLoader', 'field': 'unet_name',
                        'value': 'diffusion_models/no_such_model.safetensors'}]}
    assert entries.target_schema(entry, None, None, engine='comfyui') is None


def test_h3_resolves_to_its_engine_through_the_same_helper(live_machine, monkeypatch, tmp_path):
    """H3 pins its Ref2V LoRA in its own graph; the comfyui lock supplies the rest."""
    from PIL import Image

    reference = tmp_path / 'look.png'
    Image.new('RGB', (16, 16), (32, 64, 128)).save(reference)
    request, assets = tmp_path / 'r.json', tmp_path / 'a.json'
    request.write_text(json.dumps({'version': 2, 'prompt': 'Animate <Picture 1>.', 'duration': 1,
        'media': [{'id': 'look', 'asset': 'look.png', 'role': 'reference', 'modality': 'image'}],
        'settings': {}}))
    assets.write_text(json.dumps({'look.png': str(reference)}))
    h3 = entries.find_entry('h3')
    assert entries.runpod_engine(h3) == 'comfyui'
    chosen = []
    real = entries.runpod_engine
    monkeypatch.setattr(entries, 'runpod_engine', lambda entry: chosen.append(entry['id']) or real(entry))
    client = NoPodClient()
    GenerationFacade().video(entry='h3', placement=LIVE_PLACEMENT, client=client, project='demo', wait=False,
                             inputs={'request': str(request), 'asset_map': str(assets)})
    assert chosen == ['h3']
    assert [capability for capability, _ in client.calls] == ['vibecomfy.run']
    assert json.loads(client.calls[0][1]['inputs']['placement_policy'])['engine'] == 'comfyui'




@pytest.fixture
def burst_pack(tmp_path, monkeypatch):
    """The selected kind is not a pack name. Only policy validation may execute locally."""
    root = tmp_path / 'burst_tools'
    folder = root / 'extensions/generation.machine'
    folder.mkdir(parents=True)
    (root / 'pack.yaml').write_text(
        "schema_version: 3\nid: burst_tools\nname: Offline tools\nversion: 1.0.0\n"
        "pack_api: '2.0'\ndocumentation: {kind: none, reason: Test fixture.}\n"
        "resources:\n  - {kind: extension, path: extensions/generation.machine/burst.yaml}\n"
        "  - {kind: implementation, path: extensions/generation.machine/machine.py}\n")
    (folder / 'burst.yaml').write_text(
        'api: 2\nsummary: Run one call\nexample: test\neffects: edit\n'
        'entry: machine.py:MACHINE\nlifecycle: per_call\npaid: false\n')
    (folder / 'machine.py').write_text("""
class Provider:
    def validate_policy(self, policy):
        assert policy['kind'] == 'burst'
        if policy.get('gpu_types') == ['unavailable']:
            raise ValueError('unsupported GPU')
        policy['kind'] = 'runpod'
    def binding(self, *, pack_roots, holds, credentials, environ): raise AssertionError
    def for_host(self, adapter): raise AssertionError
    def submit(self, job, *, cancelled, before_paid_call=None): raise AssertionError
    def recover(self, attempt): raise AssertionError
    def describe(self, call_id): raise AssertionError
    def poll(self, call_id): raise AssertionError
    def cancel(self, call_id): raise AssertionError
    def fetch(self, call_id, destination): raise AssertionError
MACHINE = Provider()
""")
    monkeypatch.setenv('ASTRID_PACKS_PATH', str(tmp_path))
    from astrid.core.generation import placement

    def forbid(*args, **kwargs):
        pytest.fail('a per-call placement reached RunPod')

    monkeypatch.setattr(placement, '_runpod_leases', forbid)
    monkeypatch.setattr(generation, '_runpod_placement_policy', forbid)
    monkeypatch.setattr(entries, 'runpod_engine', forbid)
    return root


def test_per_call_preview_and_submit_use_one_pinned_placement(burst_pack, monkeypatch):
    from astrid.core.generation import settings
    from astrid.core.pack.identity import pack_digest

    reads = []
    def changing_default(*args, **kwargs):
        reads.append(True)
        return {'kind': 'burst' if len(reads) == 1 else 'runpod'}

    monkeypatch.setattr(settings, 'placement_default', changing_default)
    client = NoPodClient()
    preview = GenerationFacade().image(entry='z-image', prompt='a boat', placement='auto',
                                        dry_run=True, client=client)
    assert not client.calls and len(reads) == 1
    target = preview['target']
    assert target['placement'] == 'burst' and target['machine_ref'].startswith('burst_tools.burst@')
    assert target['pack_digest'] == pack_digest(burst_pack)
    assert target['paid'] is False and target['lifecycle'] == 'per_call'
    reads.clear()
    GenerationFacade().image(entry='z-image', prompt='a boat', placement='auto', wait=False,
                             project='demo', client=client, consent=('user_env',))
    assert len(reads) == 1 and len(client.calls) == 1
    policy = json.loads(client.calls[0][1]['inputs']['placement_policy'])
    # A per-call policy carries exactly one lifetime bound; the preview names the same one.
    assert policy == {'kind': 'burst', 'engine': target['engine'], 'consent': ['user_env'],
                      **{key: target[key] for key in
                         ('machine_ref', 'pack_digest', 'lifecycle', 'paid', 'max_lifetime_s')}}


@pytest.mark.parametrize('options', [{'machine': 'pod-a'}, {'policy': {'idle_timeout_s': 0}}])
def test_per_call_rejects_lease_options_before_submit(burst_pack, options):
    client = NoPodClient()
    with pytest.raises(AstridError, match='per-call'):
        generation._admit_generation_placement({'kind': 'burst', **options}, client=client, dry_run=False)
    assert not client.calls


def test_per_call_rejects_invalid_policy_and_changed_source(burst_pack):
    placement = {'kind': 'burst', 'policy': {'gpu_types': ['unavailable']}}
    admitted = generation._admit_generation_placement(placement, dry_run=False)
    with pytest.raises(generation.GenerationInputError, match='unsupported GPU'):
        generation._machine_policy(admitted, engine='comfyui', consent=())
    (burst_pack / 'extensions/generation.machine/machine.py').write_text('raise AssertionError()\n')
    with pytest.raises(generation.GenerationInputError, match='source changed'):
        generation._machine_policy(admitted, engine='comfyui', consent=())


def test_per_call_preview_policy_validates_invalid_gpu_types(burst_pack):
    # preview=True (the quote path) runs the same local validate_policy as
    # submission, with zero binding or transport (the fixture's binding
    # raises AssertionError if ever constructed).
    admitted = generation._admit_generation_placement(
        {'kind': 'burst', 'policy': {'gpu_types': ['unavailable']}}, dry_run=True)
    with pytest.raises(generation.GenerationInputError, match='unsupported GPU'):
        generation._machine_policy(admitted, engine='comfyui', consent=(), preview=True)
    valid = generation._admit_generation_placement(
        {'kind': 'burst', 'policy': {'gpu_types': ['gpu-a']}}, dry_run=True)
    policy = generation._machine_policy(valid, engine='comfyui', consent=(), preview=True)
    assert policy['kind'] == 'burst' and policy['gpu_types'] == ['gpu-a']


def test_per_call_public_dry_run_rejects_invalid_policy(burst_pack):
    client = NoPodClient()
    with pytest.raises(generation.GenerationInputError, match='unsupported GPU'):
        GenerationFacade().image(
            entry='z-image', prompt='a boat', dry_run=True, client=client,
            placement={'kind': 'burst', 'policy': {'gpu_types': ['unavailable']}})
    assert not client.calls


def test_per_call_paid_quote_rejects_invalid_policy(burst_pack):
    manifest = burst_pack / 'extensions/generation.machine/burst.yaml'
    manifest.write_text(manifest.read_text().replace('paid: false', 'paid: true'))
    client = NoPodClient()
    with pytest.raises(generation.GenerationInputError, match='unsupported GPU'):
        GenerationFacade().image(
            entry='z-image', prompt='a boat', dry_run=True, client=client,
            placement={'kind': 'burst', 'policy': {'gpu_types': ['unavailable']}})
    assert not client.calls


def test_unapproved_paid_placement_stops_before_workflow_retention(burst_pack, monkeypatch, tmp_path):
    from astrid.core.generation import availability
    from contextlib import nullcontext

    manifest = burst_pack / 'extensions/generation.machine/burst.yaml'
    manifest.write_text(manifest.read_text().replace('paid: false', 'paid: true'))
    dry = generation._admit_generation_placement('burst', dry_run=True)
    assert dry.identity['paid'] is True
    monkeypatch.setattr(availability, 'require_bundled_workflow_available', lambda *args, **kwargs: None)
    monkeypatch.setattr(generation, '_snapshot_generation_workflow', nullcontext)
    monkeypatch.setattr(generation, '_retain_generation_source', lambda *args: pytest.fail('source transferred'))
    workflow = tmp_path / 'workflow.json'
    workflow.write_text('{}')
    client = NoPodClient()
    with pytest.raises(generation.GenerationInputError, match='approved paid execution'):
        GenerationFacade().workflow(workflow=workflow, placement='burst', client=client,
                                    consent=('user_env',), project='demo')
    assert not client.calls
