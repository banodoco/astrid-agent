"""SM-8: the worker's own inventory, never recipe metadata, decides what the built graph carries."""
import dataclasses
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from astrid.packs.h3_av.shared import engine_facts
from astrid.packs.h3_av.shared.compile import CompilationError, compile_job
from astrid.packs.h3_av.shared.contributions import ProviderContribution, ProviderInputs, snapshot_for_job
from astrid.packs.h3_av.shared.engine_facts import facts
from astrid.packs.h3_av.shared.generation import LIMITS, native_runtime_requirements
from astrid.packs.h3_av.shared.prepare import (
    _native_host_lock_identity, _native_model_pins, _native_workflow_sources, prepare_request,
)
from astrid.packs.h3_av.shared.request import normalize_request

pytestmark = pytest.mark.engine_deps

FIXTURE = Path(__file__).resolve().parent / 'fixtures/model_identity'
MOTION = 'ComfyUI-H3-Motion-Context-MultiRef'
VIDEO_HELPER = 'ComfyUI-VideoHelperSuite'
CLASS_A = 'SteerableMotionReferenceStrengthA'
CLASS_B = 'SteerableMotionReferenceStrengthB'
PROBE_CLASS = 'SteerableMotionProbeModelIdentity'
A, B, C = 'refa.strength', 'refb.strength', 'refc.strength'
TEMPLATE_PIN = {'repository': 'https://example.invalid/steerable-motion-probe.git', 'commit': 'b' * 40}


def _pin(source):
    pin = facts().custom_node_sources()[source]
    return {'repository': pin.repository, 'commit': pin.revision}


def _provider(provider_id, klass, source=None, surface='sm_probe_attention', *, lowerings=True):
    """The fixture's shape under another identity; an eligible pin is read from the worker's inventory."""
    fields = yaml.safe_load((FIXTURE / 'provider.yaml').read_text())
    node = {**TEMPLATE_PIN, **(_pin(source) if source is not None else {}), 'classes': [klass]}
    fields['nodes'][0] = node
    fields['footprint']['node_classes'] = [klass]
    fields['footprint']['writes'][0]['surface'] = f'wrapper:diffusion_model/{surface}'
    if lowerings:
        fields['lowerings'][0]['node'] = {key: node[key] for key in ('repository', 'commit')} | {'class': klass}
    else:
        fields['sockets'], fields['lowerings'] = [], []
    provenance = {'pack': provider_id.split('.')[0], 'version': '1', 'digest': 'f' * 64}
    return ProviderContribution(provider_id, 1, provenance, fields)


def _request():
    return normalize_request({
        'version': 2, 'duration': 1, 'prompt': 'A subject waves.',
        'output': {'size': [64, 64]},
        'media': [{'id': 'portrait', 'asset': 'portrait', 'role': 'reference', 'modality': 'image'}],
        'settings': {'turbo': {'enabled': False}},
    })


def _portrait(tmp_path):
    from PIL import Image
    portrait = tmp_path / 'portrait.png'
    Image.new('RGB', (64, 64), 'teal').save(portrait)
    return portrait


def _admitted(tmp_path, providers=(), selected=()):
    """Admit the stock job with every installed provider recorded and only ``selected`` requested."""
    prepared = prepare_request(_request(), asset_map={'portrait': str(_portrait(tmp_path))})
    job = prepared['job']
    inputs = ProviderInputs(contributions=tuple(providers), selected=tuple(selected))
    models = _native_model_pins(job)
    snapshot = snapshot_for_job(LIMITS, job, inputs, native_models=models,
        native_runtime=native_runtime_requirements(),
        native_workflow_sources=_native_workflow_sources(job),
        native_host_lock_identity=_native_host_lock_identity(models))
    job['contribution_snapshot'] = {'document': snapshot.as_dict(), 'digest': snapshot.digest}
    bindings = {key: prepared[key] for key in ('assets', 'occurrence_bindings', 'request_digest')}
    return job, bindings, snapshot


def _graph(result):
    from vibecomfy.cli_loader import load_workflow_any
    return load_workflow_any(result['workflow']['workflow.py']['path']).compile(
        'api', run_inputs=result['workflow_inputs'])


def _emitted(graph, klass):
    return [key for key, row in graph.items() if row['class_type'] == klass]


def _digest(graph):
    return hashlib.sha256(json.dumps(graph, sort_keys=True).encode()).hexdigest()


def test_worker_inventory_matches_stock_graph_requirements(tmp_path):
    """The stock job compiles against the worker's own pins, and the built graph needs exactly them."""
    job, bindings, snapshot = _admitted(tmp_path)
    result = compile_job(job, bindings, tmp_path / 'compiled')
    sources = facts().custom_node_sources()
    native = [row for row in snapshot.as_dict()['node_requirements'] if 'source' in row]
    assert {row['source'] for row in native} == {MOTION, VIDEO_HELPER}
    for row in native:
        assert (row['repository'], row['commit']) == (sources[row['source']].repository,
                                                     sources[row['source']].revision)
    graph = _graph(result)
    for klass in {name for row in native for name in row['classes']}:
        assert len(_emitted(graph, klass)) == 1, klass
    from vibecomfy.cli_loader import load_workflow_any
    built = load_workflow_any(result['workflow']['workflow.py']['path'])
    refs = built.requirements.custom_node_refs or built.metadata['requirements']['custom_node_refs']
    assert {ref['url'] for ref in refs} == {sources[MOTION].repository, sources[VIDEO_HELPER].repository}
    for ref in refs:
        pin = next(pin for pin in sources.values() if pin.repository == ref['url'])
        assert ref['commit'] == pin.revision
    assert result['provider_requirements']['nodes'] == snapshot.as_dict()['node_requirements']


def test_two_eligible_installed_providers_pin_only_the_selected(tmp_path):
    """Both providers are installed; only the selected one reaches the requirements, the graph and the calls."""
    providers = (_provider(A, CLASS_A, MOTION, 'sm_reference_a'), _provider(B, CLASS_B, VIDEO_HELPER, 'sm_reference_b'))
    pins = {CLASS_A: _pin(MOTION), CLASS_B: _pin(VIDEO_HELPER)}
    digests = set()
    for selected in ((A,), (B,), (A, B)):
        job, bindings, snapshot = _admitted(tmp_path, providers, selected)
        result = compile_job(job, bindings, tmp_path / '-'.join(selected))
        nodes = snapshot.as_dict()['node_requirements']
        assert {row['source'] for row in nodes if 'source' in row} == {MOTION, VIDEO_HELPER}
        expected = {klass for klass, provider in ((CLASS_A, A), (CLASS_B, B)) if provider in selected}
        external = [row for row in nodes if 'source' not in row]
        assert {(row['repository'], row['commit'], tuple(row['classes'])) for row in external} == {
            (pins[klass]['repository'], pins[klass]['commit'], (klass,)) for klass in expected}
        graph = _graph(result)
        for klass, provider in ((CLASS_A, A), (CLASS_B, B)):
            assert len(_emitted(graph, klass)) == (1 if provider in selected else 0), klass
        digests.add(_digest(graph))
        calls = result['socket_assembly']['calls']
        assert [row['provider'] for row in calls] and {row['provider'] for row in calls} == set(selected)
        assert len(calls) == len(selected)
        if selected == (A, B):
            by_provider = {row['provider']: row for row in calls}
            assert by_provider[B]['inputs']['model_in'] == [by_provider[A]['node_id'], 0]
    assert len(digests) == 3


def test_metadata_alone_does_not_satisfy_requirements(tmp_path):
    """A pinned, footprinted class no lowering emits is refused by the built graph, not admitted by metadata."""
    provider = _provider(A, CLASS_A, MOTION, 'sm_reference_a', lowerings=False)
    job, bindings, _ = _admitted(tmp_path, (provider,), (A,))
    assert CLASS_A in {name for row in job['contribution_snapshot']['document']['node_requirements']
                       for name in row['classes']}
    destination = tmp_path / 'compiled'
    with pytest.raises(CompilationError) as caught:
        compile_job(job, bindings, destination)
    claimed, actual = str(caught.value).split('; actual ', 1)
    assert claimed.startswith('H3 admitted native node usage drift: claimed ')
    assert CLASS_A in json.loads(claimed.split('claimed ', 1)[1])
    assert CLASS_A not in json.loads(actual.rsplit('; prepare the request again', 1)[0])
    assert not list(destination.rglob('compilation.json'))


def test_ineligible_provider_is_refused_before_artifacts(tmp_path):
    """The template's example.invalid pin is refused by name before any artifact exists."""
    provider = _provider(C, PROBE_CLASS, surface='sm_reference_c')
    job, bindings, _ = _admitted(tmp_path, (provider,), (C,))
    destination = tmp_path / 'compiled'
    with pytest.raises(CompilationError) as caught:
        compile_job(job, bindings, destination)
    assert str(caught.value) == ('H3 admitted custom node sources drift: claimed '
                                 f'{json.dumps([TEMPLATE_PIN], sort_keys=True)}; actual []; prepare the request again')
    assert not destination.exists()


def test_cross_worker_retry_cannot_reuse_the_first_worker_evidence(tmp_path):
    """The same admitted job is refused on a worker carrying another pin, then reproduces on the first."""
    provider = _provider(A, CLASS_A, MOTION, 'sm_reference_a')
    job, bindings, snapshot = _admitted(tmp_path, (provider,), (A,))
    assert compile_job(job, bindings, tmp_path / 'worker1')['contribution_snapshot_digest'] == snapshot.digest
    real = facts()
    real_pin = real.custom_node_sources()[MOTION]
    drifted = {**real.custom_node_sources(),
                MOTION: SimpleNamespace(repository=real_pin.repository, revision='c' * 40)}
    engine_facts.install(dataclasses.replace(real, custom_node_sources=lambda: drifted))
    refused = tmp_path / 'worker2'
    try:
        with pytest.raises(CompilationError) as caught:
            compile_job(job, bindings, refused)
    finally:
        engine_facts.install(real)
    claimed, actual = str(caught.value).split('; actual ', 1)
    assert claimed.startswith('H3 admitted custom node sources drift: claimed ')
    assert real_pin.revision in claimed and 'c' * 40 not in claimed
    assert 'c' * 40 in actual and real_pin.revision not in actual
    assert not refused.exists()
    retried = compile_job(job, bindings, tmp_path / 'retry')
    fresh = compile_job(job, bindings, tmp_path / 'fresh')
    assert retried['compilation_digest'] == fresh['compilation_digest']
    assert retried['contribution_snapshot_digest'] == snapshot.digest
    assert not refused.exists()


def test_interrupted_compile_leaves_no_evidence_for_a_retry(tmp_path, monkeypatch):
    """A compile interrupted before sealing leaves an unsealed manifest; the retry into it reproduces a clean one."""
    from astrid.packs.h3_av.shared import compile as compile_module
    job, bindings, snapshot = _admitted(tmp_path)
    destination = tmp_path / 'compiled'

    def interrupt(manifest, sealed):
        raise KeyboardInterrupt

    monkeypatch.setattr(compile_module, '_seal_contribution_snapshot', interrupt)
    with pytest.raises(KeyboardInterrupt):
        compile_job(job, bindings, destination)
    monkeypatch.undo()
    # _compile_manifest writes compilation.json before the snapshot is sealed into it.
    stale = json.loads((destination / 'compilation.json').read_text())
    assert 'contribution_snapshot_digest' not in stale and 'providers' not in stale
    clean = compile_job(job, bindings, tmp_path / 'clean')
    retried = compile_job(job, bindings, destination)
    assert retried['compilation_digest'] == clean['compilation_digest'] != stale['compilation_digest']
    assert {name: row['sha256'] for name, row in retried['workflow'].items()} == {
        name: row['sha256'] for name, row in clean['workflow'].items()}
    sealed = json.loads((destination / 'compilation.json').read_text())
    assert sealed['compilation_digest'] == retried['compilation_digest']
    assert sealed['contribution_snapshot_digest'] == snapshot.digest


def test_graph_model_loaders_resolve_to_the_workers_locked_models(tmp_path):
    """Every model file the built graph loads is a worker-locked file with the admitted size and digest."""
    job, bindings, snapshot = _admitted(tmp_path)
    graph = _graph(compile_job(job, bindings, tmp_path / 'compiled'))
    locked = facts().locked_models()
    by_name = {Path(destination).name: model for destination, model in locked.items()}
    admitted = {row['name']: row for row in snapshot.as_dict()['model_requirements']}
    loaded = {row['inputs'][field] for row in graph.values()
              for field in ('unet_name', 'clip_name', 'vae_name') if field in row['inputs']}
    assert loaded and loaded <= set(admitted)
    for name in loaded:
        model = by_name[name]
        assert (admitted[name]['sha256'], admitted[name]['size_bytes'], f"{admitted[name]['subdir']}/{name}") == (
            model.sha256, model.bytes, model.destination)
        assert model.revision in admitted[name]['url']


def test_model_identity_drift_between_admission_and_worker_is_refused(tmp_path):
    """An admitted model pin the worker does not lock is refused before any artifact exists."""
    job, bindings, _ = _admitted(tmp_path)
    document = job['contribution_snapshot']['document']
    native = next(row for row in document['providers'] if row['id'] == 'h3_av.settings')
    native['fields']['models'][0]['sha256'] = '0' * 64
    encoded = json.dumps(document, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()
    job['contribution_snapshot']['digest'] = hashlib.sha256(encoded).hexdigest()
    destination = tmp_path / 'compiled'
    with pytest.raises(CompilationError, match='H3 admitted model pins drift') as caught:
        compile_job(job, bindings, destination)
    assert not destination.exists(), caught.value
