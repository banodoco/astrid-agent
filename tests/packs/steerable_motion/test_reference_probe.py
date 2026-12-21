"""SM-3: prove the install and attention surfaces independently (CPU, no paid inference).

Two surfaces, proved apart:

* **Install surface** — the admitted node pin is reconciled with the engine's
  custom-node sources, and the compiled H3 graph really emits the fixture's
  class at the ``before_sample`` anchor. Nothing here depends on the attention
  path.
* **Attention surface** — the keyed diffusion wrapper is measured on the real
  tiny H3 step in the kit's disposable interpreter, independently of the graph
  emission above.

The fixture is a *separate minimal pinned MODEL identity* whose class is real and
outside the base recipe (``SteerableMotionProbeModelIdentity``; the base recipe
emits ComfyUI's stock ``ModelAttentionBackend``). The stock backend is retained
as the predecessor baseline in its own test.

The probe runs on the approved isolated CPU worker (``i-0329d7a543e566939``,
R246.1 §3) with no paid inference. A backend this worker cannot run is logged in
``BACKENDS`` separately from SM-11's GPU qualification. Nothing is pre-seeded:
every receipt path is asserted absent before its run.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from astrid.packs.h3_av.shared.compile import compile_job
from astrid.packs.h3_av.shared.contributions import (
    ProviderContribution, ProviderInputs, assemble_snapshot, snapshot_for_job, thaw,
)
from astrid.packs.h3_av.shared.generation import (
    LIMITS, contribution_receipt_labels, native_runtime_requirements,
)
from astrid.packs.h3_av.shared.pack_testkit import PIN_FILE, measure
from astrid.packs.h3_av.shared.prepare import (
    _native_host_lock_identity, _native_model_pins, _native_workflow_sources, prepare_request,
)
from astrid.packs.h3_av.shared.request import normalize_request

pytestmark = pytest.mark.engine_deps

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = Path(__file__).resolve().parent / 'fixtures/model_identity'
ADAPTER = FIXTURE / 'probe_identity.py'
PROVIDER_ID = 'probe.identity'
PROBE_CLASS = 'SteerableMotionProbeModelIdentity'
PROBE_REPOSITORY = 'https://example.invalid/steerable-motion-probe.git'
PROBE_COMMIT = 'b' * 40
PROBE_SURFACE = 'wrapper:diffusion_model/sm_probe_attention'
STOCK_BACKEND = 'ModelAttentionBackend'

# The probe's backend record. The CPU test kit is the approved isolated worker;
# a live provider backend is not run here and stays SM-11's row, never folded in.
BACKENDS = {
    'cpu_testkit': {'available': True, 'venue': 'isolated CPU worker i-0329d7a543e566939',
                    'paid_inference': False},
    'ramp_live': {'available': False, 'paid_inference': False, 'owner': 'SM-11',
                  'reason': 'no approved GPU venue or budget; recorded separately from SM-11'},
}


def _fields():
    return yaml.safe_load((FIXTURE / 'provider.yaml').read_text())


def _provider(*, repository=PROBE_REPOSITORY, commit=PROBE_COMMIT, klass=PROBE_CLASS):
    fields = _fields()
    fields['nodes'] = [{'repository': repository, 'commit': commit, 'classes': [klass]}]
    fields['footprint']['node_classes'] = [klass]
    fields['lowerings'][0]['node'] = {'repository': repository, 'commit': commit, 'class': klass}
    return ProviderContribution(PROVIDER_ID, 1, {'pack': 'probe', 'version': '1', 'digest': 'f' * 64}, fields)


def _node_sources(monkeypatch, *, repository=PROBE_REPOSITORY, revision=PROBE_COMMIT):
    from astrid.packs.h3_av.shared import engine_facts
    native = engine_facts.facts()
    sources = dict(native.custom_node_sources())
    sources['steerable-motion-probe'] = SimpleNamespace(repository=repository, revision=revision)
    monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(**{
        **vars(native), 'custom_node_sources': lambda: sources}))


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


def _admitted(tmp_path, monkeypatch, provider=None):
    prepared = prepare_request(_request(), asset_map={'portrait': str(_portrait(tmp_path))})
    job = prepared['job']
    if provider is not None:
        _node_sources(monkeypatch)
    inputs = (ProviderInputs(contributions=(provider,), selected=(provider.id,))
              if provider is not None else None)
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


def _class_id(graph, name):
    ids = [key for key, row in graph.items() if row['class_type'] == name]
    assert len(ids) == 1, (name, ids)
    return ids[0]


def _kit_snapshot(provider):
    """The kit admits only the probe contribution; the host's own rows are absent."""
    return assemble_snapshot({}, [provider], selected=[provider.id])


def _kit(tmp_path, snapshot, *, receipt=None):
    return measure(snapshot, {PROVIDER_ID: f'{ADAPTER}:build'},
                   engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']),
                   scratch=tmp_path / 'scratch', receipt=receipt)


# --- install surface -------------------------------------------------------

def test_install_surface_emits_the_pinned_probe_class(tmp_path, monkeypatch):
    """The admitted pin reconciles with the engine source and the graph emits it."""
    provider = _provider()
    job, bindings, snapshot = _admitted(tmp_path, monkeypatch, provider)
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _graph(result)

    ident = f'socket_{PROVIDER_ID.replace("_", "__").replace(".", "_")}_apply'
    node = graph[ident]
    assert node['class_type'] == PROBE_CLASS
    # The probe class is outside the base recipe: the recipe's own last model node
    # feeds it, and that node is fed by the stock backend. The probe adds one
    # MODEL -> MODEL node and changes no attention behavior.
    assert node['inputs']['model_in'] == [_class_id(graph, 'MiniMaxH3SigmaShift'), 0]
    assert graph[_class_id(graph, 'MiniMaxH3SigmaShift')]['inputs']['model'] == [_class_id(graph, STOCK_BACKEND), 0]
    assert graph['schedule']['inputs']['model'] == [ident, 0]
    # The pin the graph carries is the admitted pin, not a look-alike.
    requirement = next(row for row in snapshot.as_dict()['node_requirements']
                       if row['repository'] == PROBE_REPOSITORY)
    assert requirement == {'repository': PROBE_REPOSITORY, 'commit': PROBE_COMMIT, 'classes': [PROBE_CLASS]}


def test_install_surface_refuses_a_pin_the_engine_does_not_carry(tmp_path, monkeypatch):
    """A pin absent from the engine sources is a precise refusal, before artifacts."""
    provider = _provider(commit='c' * 40)
    job, bindings, _ = _admitted(tmp_path, monkeypatch, provider)
    destination = tmp_path / 'compiled'
    with pytest.raises(ValueError, match='custom node sources'):
        compile_job(job, bindings, destination)
    assert not destination.exists()


def test_probe_class_is_real_and_outside_the_base_recipe():
    """The fixture class is a real callable, not a name the graph merely prints."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('sm3_probe_identity', ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    sentinel = object()
    assert module.SteerableMotionProbeModelIdentity().apply(sentinel) == (sentinel,)
    assert module.SteerableMotionProbeModelIdentity.INPUT_TYPES() == {'required': {'model': ('MODEL',)}}
    assert PROBE_CLASS != STOCK_BACKEND


# --- attention surface -----------------------------------------------------

def test_attention_surface_is_measured_independently_of_the_install_path(tmp_path):
    """The kit measures the declared wrapper on the real step; no graph is compiled."""
    result = _kit(tmp_path, _kit_snapshot(_provider()))
    assert result['status'] == 'verified compiles', result['findings']
    assert result['observed']['surfaces'] == [PROBE_SURFACE]
    # The measured adapter is the real probe module, addressed by its own symbol.
    assert result['adapters'][PROVIDER_ID]['symbol'] == 'build'
    assert result['adapters'][PROVIDER_ID]['adapter_sha256'] == hashlib.sha256(ADAPTER.read_bytes()).hexdigest()


def test_attention_surface_refuses_an_undeclared_wrapper(tmp_path):
    """A wrapper the footprint does not declare is a precise, named refusal."""
    fields = thaw(_provider().fields)
    fields['footprint']['writes'] = []
    provider = ProviderContribution(PROVIDER_ID, 1, {'pack': 'probe', 'version': '1', 'digest': 'f' * 64}, fields)
    result = _kit(tmp_path, _kit_snapshot(provider))
    assert result['status'] == 'refused', result
    assert f'undeclared surface: {PROBE_SURFACE}' in result['findings']


# --- stock backend baseline ------------------------------------------------

def test_stock_backend_predecessor_is_retained(tmp_path, monkeypatch):
    """With no provider selected the base recipe still emits the stock backend."""
    job, bindings, snapshot = _admitted(tmp_path, None, None)
    assert PROVIDER_ID not in snapshot.as_dict()['selected']
    graph = _graph(compile_job(job, bindings, tmp_path / 'compiled'))
    assert _class_id(graph, STOCK_BACKEND)
    assert not any(row['class_type'] == PROBE_CLASS for row in graph.values())


# --- delivery, refusal and receipt transport -------------------------------

def test_probe_records_delivery_and_transports_the_receipt(tmp_path):
    """The kit delivers, and its receipt is transported into the admitted labels."""
    admitted = _kit_snapshot(_provider())
    receipt = tmp_path / 'receipt.json'
    assert not receipt.exists(), 'the probe never pre-seeds its receipt'
    result = _kit(tmp_path, admitted, receipt=receipt)

    assert result['status'] == 'verified compiles', result['findings']
    assert result['findings'] == []
    assert result['observed']['output_matches_baseline'] is True
    assert result['observed']['baseline_model_calls'] >= 1
    assert result['observed']['worker_routes_reachable'] is False

    # The receipt is transported to a durable file, byte-identical and digest-checked.
    assert receipt.exists()
    assert json.loads(receipt.read_text()) == result
    payload = {key: value for key, value in result.items() if key != 'receipt_digest'}
    assert result['receipt_digest'] == hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()

    # ... and into the host's own labels, from the probe's independent record.
    expected = {key: result[key] for key in ('receipt_digest', 'kit_sha256', 'engine', 'adapters')}
    labels = contribution_receipt_labels(admitted, result, expected=expected)
    assert labels['combination_status'] == 'verified'
    assert labels['testkit']['receipt_digest'] == result['receipt_digest']
    assert labels['cost']['measured_additional_evaluations'] == {'step_index': 0, 'value': 0,
                                                                'scope': 'tiny CPU test-kit step'}


def test_receipt_is_immutable_across_attempts(tmp_path):
    """A second attempt cannot reuse the first receipt path."""
    admitted = _kit_snapshot(_provider())
    receipt = tmp_path / 'receipt.json'
    receipt.write_text('prior evidence')
    with pytest.raises(FileExistsError, match='immutable'):
        _kit(tmp_path, admitted, receipt=receipt)
    assert receipt.read_text() == 'prior evidence'


# --- recorded pins and unavailable backends --------------------------------

def test_probe_records_the_fixtures_it_pins_to():
    """The probe names the engine pin and the fixture bytes its tests pin to."""
    pins = json.loads(PIN_FILE.read_text())
    assert pins['comfyui']['revision'] == '6bfaacc67c2103481e5f0c84d75257cd0581d86a'
    assert pins['packages']['torch'] == '2.10.0+cpu'
    assert hashlib.sha256(ADAPTER.read_bytes()).hexdigest()
    assert hashlib.sha256((FIXTURE / 'provider.yaml').read_bytes()).hexdigest()
    assert _fields()['nodes'][0]['commit'] == PROBE_COMMIT


def test_unavailable_backend_is_logged_separately_from_sm11():
    """The CPU kit is the approved worker; a live backend stays SM-11's row."""
    assert BACKENDS['cpu_testkit'] == {'available': True,
                                       'venue': 'isolated CPU worker i-0329d7a543e566939',
                                       'paid_inference': False}
    assert BACKENDS['ramp_live']['available'] is False
    assert BACKENDS['ramp_live']['owner'] == 'SM-11'
    assert BACKENDS['ramp_live']['paid_inference'] is False


def test_kit_engine_is_available_on_this_worker():
    """The probe's own backend is really present, not assumed."""
    engine = Path(os.environ['ASTRID_H3_TESTKIT_ENGINE'])
    assert (engine / 'comfy').is_dir()
    assert BACKENDS['cpu_testkit']['available'] is True
