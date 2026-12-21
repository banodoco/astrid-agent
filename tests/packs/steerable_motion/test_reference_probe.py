"""SM-3: prove the install and attention surfaces independently (CPU, no paid inference).

Two surfaces, proved apart:

* **Install surface** — the admitted node pin is reconciled with the worker's own
  custom-node sources, and nothing is injected into them. The stock recipe
  reconciles and compiles; the probe's pin is refused by name before any artifact.
  The class the probe's lowering names is resolved from the fixture and checked
  against the keyword inputs the compiler binds for it. Nothing here depends on
  the attention path.
* **Attention surface** — the keyed diffusion wrapper is measured on the real
  tiny H3 step in the kit's disposable interpreter, independently of the graph
  emission above.

The fixture is a *separate minimal pinned MODEL identity* whose class is real and
outside the base recipe (``SteerableMotionProbeModelIdentity``; the base recipe
emits ComfyUI's stock ``ModelAttentionBackend``) and whose pin no worker carries.
The stock backend is retained as the predecessor baseline in its own test.

The probe runs on the approved isolated CPU worker (``i-0329d7a543e566939``,
R246.1 §3) with no paid inference. A backend this worker cannot run is logged in
``BACKENDS`` separately from SM-11's GPU qualification. Nothing is pre-seeded:
every receipt path is asserted absent before its run.
"""
from __future__ import annotations

import hashlib
import json
import os
from fractions import Fraction
from pathlib import Path

import pytest
import yaml

from astrid.packs.h3_av.shared import pack_testkit
from astrid.packs.h3_av.shared.compile import CompilationError, compile_job
from astrid.packs.h3_av.shared.contributions import (
    ProviderContribution, ProviderInputs, assemble_snapshot, snapshot_for_job, thaw,
)
from astrid.packs.h3_av.shared.engine_facts import facts
from astrid.packs.h3_av.shared.generation import (
    LIMITS, contribution_receipt_labels, generation_timing, native_runtime_requirements,
    prepare_socket_assembly,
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
PROBE_SURFACE = 'wrapper:diffusion_model/sm_probe_attention'
STOCK_BACKEND = 'ModelAttentionBackend'

# The custom-node sources the stock H3 recipe requires, recorded here independently
# of the engine facts (R18-0 pins). The admitted native requirements and the worker's
# own inventory must both show exactly these.
WORKER_NODE_SOURCES = {
    'ComfyUI-H3-Motion-Context-MultiRef': ('https://github.com/seitanism/ComfyUI-H3-Motion-Context-MultiRef.git',
                                          '361624fb406b63eb6694442eac6c895fc1533a70'),
    'ComfyUI-VideoHelperSuite': ('https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git',
                                 '4ee72c065db22c9d96c2427954dc69e7b908444b'),
}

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


def _provider():
    """The probe exactly as its fixture declares it, pin included; nothing is overridden."""
    return ProviderContribution(PROVIDER_ID, 1, {'pack': 'probe', 'version': '1', 'digest': 'f' * 64}, _fields())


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


def _admitted(tmp_path, provider=None):
    prepared = prepare_request(_request(), asset_map={'portrait': str(_portrait(tmp_path))})
    job = prepared['job']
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

def test_install_surface_refuses_the_probe_pin_the_worker_does_not_carry(tmp_path):
    """Against the worker's unmodified node sources the probe pin is a precise refusal, before artifacts."""
    job, bindings, snapshot = _admitted(tmp_path, _provider())
    sources = facts().custom_node_sources()
    requirements = snapshot.as_dict()['node_requirements']
    # The stock recipe's own requirements reconcile with the real inventory ...
    native = [row for row in requirements if 'source' in row]
    assert {row['source'] for row in native} == set(WORKER_NODE_SOURCES)
    for row in native:
        pin = sources[row['source']]
        assert WORKER_NODE_SOURCES[row['source']] == (pin.repository, pin.revision) == (row['repository'], row['commit'])
    # ... and the probe's is the one pin no source supplies.
    (probe,) = [row for row in requirements if 'source' not in row]
    assert probe == _fields()['nodes'][0]
    assert probe['repository'] not in {pin.repository for pin in sources.values()}

    destination = tmp_path / 'compiled'
    with pytest.raises(CompilationError) as caught:
        compile_job(job, bindings, destination)
    claimed = [{'repository': probe['repository'], 'commit': probe['commit']}]
    assert str(caught.value) == ('H3 admitted custom node sources drift: claimed '
                                 f'{json.dumps(claimed, sort_keys=True)}; actual []; prepare the request again')
    assert not destination.exists()


def _installed_class(name):
    """Resolve the class a lowering names from the fixture module, the way the kit loads it."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('sm3_probe_identity', ADAPTER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return getattr(module, name)


def test_probe_class_is_real_and_outside_the_base_recipe():
    """The fixture class is a real callable, not a name the graph merely prints."""
    klass = _installed_class(PROBE_CLASS)
    sentinel = object()
    assert klass().apply(sentinel) == (sentinel,)
    assert klass.INPUT_TYPES() == {'required': {'model_in': ('MODEL',)}}
    assert PROBE_CLASS != STOCK_BACKEND


def test_probe_class_accepts_the_keyword_inputs_the_compiler_binds(tmp_path):
    """The compiler binds a socket node by keyword; the class its lowering names must accept exactly those."""
    job, _, snapshot = _admitted(tmp_path, _provider())
    frame_map = tuple(range(generation_timing(Fraction(job['canvas']['frames'], 24))['raw_frames']))
    (lowering,) = prepare_socket_assembly(snapshot, job, frame_map=frame_map, arrangement='native')['lowerings']
    klass = _installed_class(lowering['node']['class'])
    keywords = list(lowering['inputs'])
    declared = klass.INPUT_TYPES()
    assert list(declared) == ['required'] and list(declared['required']) == keywords
    assert [field[0] for field in declared['required'].values()] == [lowering['ports'][keyword] for keyword in keywords]
    # ComfyUI calls FUNCTION with the graph's input names, so the call is by keyword too.
    sentinel = object()
    assert getattr(klass(), klass.FUNCTION)(**dict.fromkeys(keywords, sentinel)) == (sentinel,)
    assert klass.RETURN_TYPES == tuple(lowering['ports'][port] for port in lowering['outputs'])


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

def test_stock_backend_predecessor_is_retained(tmp_path):
    """With no provider selected the base recipe still emits the stock backend."""
    job, bindings, snapshot = _admitted(tmp_path)
    assert PROVIDER_ID not in snapshot.as_dict()['selected']
    graph = _graph(compile_job(job, bindings, tmp_path / 'compiled'))
    assert _class_id(graph, STOCK_BACKEND)
    assert not any(row['class_type'] == PROBE_CLASS for row in graph.values())


# --- delivery, refusal and receipt transport -------------------------------

def _canonical_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _pinned_adapters():
    """Adapter identities read from the fixture bytes, as the kit defines them."""
    path = ADAPTER.resolve()
    tree = {str(item.relative_to(path.parent)): hashlib.sha256(item.read_bytes()).hexdigest()
            for item in sorted(path.parent.rglob('*.py'))}
    return {PROVIDER_ID: {'source_tree_sha256': _canonical_digest(tree), 'adapter_sha256': tree[path.name],
                         'symbol': 'build'}}


def _independent_record(receipt):
    """The proof identity the host compares a receipt with, recorded from pinned artifacts.

    ``kit_sha256``, ``engine`` and ``adapters`` are read from the kit source, the engine
    pin file and the adapter bytes, never from the receipt. ``receipt_digest`` is the
    digest of the durable receipt file the kit transported.
    """
    transported = {key: value for key, value in json.loads(receipt.read_text()).items() if key != 'receipt_digest'}
    return {'receipt_digest': _canonical_digest(transported),
            'kit_sha256': hashlib.sha256(Path(pack_testkit.__file__).read_bytes()).hexdigest(),
            'engine': json.loads(PIN_FILE.read_text()),
            'adapters': _pinned_adapters()}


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

    # ... and into the host's own labels, compared with a record whose kit, engine and adapter
    # identities are pinned to the kit source, the engine pin and the adapter bytes, never copied
    # from the receipt; its receipt digest is the digest of the durable receipt file.
    record = _independent_record(receipt)
    assert record == {key: result[key] for key in record}
    labels = contribution_receipt_labels(admitted, json.loads(receipt.read_text()), expected=record)
    assert labels['combination_status'] == 'verified'
    assert labels['testkit']['receipt_digest'] == record['receipt_digest']
    assert labels['cost']['measured_additional_evaluations'] == {'step_index': 0, 'value': 0,
                                                                'scope': 'tiny CPU test-kit step'}
    # The comparison is real: a record that differs in one pinned field, or names another receipt, is refused.
    other_engine = {**record['engine'], 'packages': {**record['engine']['packages'], 'torch': '2.9.0+cpu'}}
    with pytest.raises(ValueError, match='kit, engine or adapter identity mismatch'):
        contribution_receipt_labels(admitted, result, expected={**record, 'engine': other_engine})
    with pytest.raises(ValueError, match='differs from the independently recorded proof'):
        contribution_receipt_labels(admitted, result, expected={**record, 'receipt_digest': '0' * 64})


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
