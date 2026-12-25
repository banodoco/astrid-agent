"""SM-8: delivery, footprints and receipt transport for two installed reference providers.

Runs the pinned CPU test kit (real tiny H3, one Euler step) with two providers whose strengths
really change the step, then checks what the host would trust: distinct observed outputs, the
selected-only pins, an ignored declared value, a replayed or stale receipt, conflicts, drift,
retry, interruption and digest forgery. Every identity the host compares a receipt with is read
from the kit source, the engine pin file and the adapter bytes, never from the receipt.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path

import pytest
import yaml

from astrid.packs.h3_av.shared import pack_testkit
from astrid.packs.h3_av.shared.contributions import (
    ContributionSnapshot, ProviderContribution, assemble_snapshot,
)
from astrid.packs.h3_av.shared.generation import contribution_receipt_labels
from astrid.packs.h3_av.shared.pack_testkit import PIN_FILE, measure

pytestmark = pytest.mark.engine_deps

HERE = Path(__file__).resolve().parent
TEMPLATE = HERE / 'fixtures/model_identity/provider.yaml'
ADAPTERS = HERE / 'fixtures/reference_worker/adapters.py'
A, B = 'refa.strength', 'refb.strength'
IDENTITIES = {
    A: {'class': 'SteerableMotionReferenceStrengthA', 'surface': 'wrapper:diffusion_model/sm_reference_a',
        'repository': 'https://example.invalid/sm-reference-a.git', 'commit': 'a' * 40, 'strength': 0.25},
    B: {'class': 'SteerableMotionReferenceStrengthB', 'surface': 'wrapper:diffusion_model/sm_reference_b',
        'repository': 'https://example.invalid/sm-reference-b.git', 'commit': 'c' * 40, 'strength': -0.5},
}
SYMBOLS = {A: 'reference_a', B: 'reference_b'}


def _fields(owner, *, surface=None, mode='chain', commit=None):
    row = IDENTITIES[owner]
    fields = yaml.safe_load(TEMPLATE.read_text())
    node = {'repository': row['repository'], 'commit': commit or row['commit'], 'classes': [row['class']]}
    fields['nodes'] = [node]
    fields['parameters_schema']['properties'] = {'strength': {'type': 'number', 'default': row['strength']}}
    fields['footprint']['writes'] = [{'surface': surface or row['surface'], 'mode': mode, 'scope': 'global'}]
    fields['footprint']['node_classes'] = [row['class']]
    fields['lowerings'][0]['node'] = {**node, 'class': row['class']}
    del fields['lowerings'][0]['node']['classes']
    return fields


def _provider(owner, **changes):
    return ProviderContribution(owner, 1, {'pack': owner.split('.')[0], 'version': '1', 'digest': 'f' * 64},
                                _fields(owner, **changes))


def _snapshot(*selected, installed=(A, B), providers=None):
    providers = providers if providers is not None else [_provider(owner) for owner in installed]
    return assemble_snapshot({}, providers, selected=list(selected))


def _declared_strength(snapshot, owner):
    row = next(row for row in snapshot.as_dict()['providers'] if row['id'] == owner)
    return row['fields']['parameters_schema']['properties']['strength']['default']


def _builders(owners, symbols=SYMBOLS):
    return {owner: f'{ADAPTERS}:{symbols[owner]}' for owner in owners}


def _measure(tmp_path, snapshot, builders, *, receipt=None, name='scratch'):
    return measure(snapshot, builders, engine=Path(os.environ['ASTRID_H3_TESTKIT_ENGINE']),
                   scratch=tmp_path / name, receipt=receipt)


def _observed(scratch):
    rows = [line.split() for line in (scratch / 'observed.log').read_text().splitlines()]
    return [(owner, digest) for owner, digest in rows]


def _canonical_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _adapter_identity(symbol):
    tree = {str(item.relative_to(ADAPTERS.parent)): hashlib.sha256(item.read_bytes()).hexdigest()
            for item in sorted(ADAPTERS.parent.rglob('*.py'))}
    return {'source_tree_sha256': _canonical_digest(tree), 'adapter_sha256': tree[ADAPTERS.name], 'symbol': symbol}


def _record(receipt_path, symbols):
    """The proof identity recorded from pinned artifacts; the receipt supplies only its own file digest."""
    transported = {key: value for key, value in json.loads(receipt_path.read_text()).items() if key != 'receipt_digest'}
    return {'receipt_digest': _canonical_digest(transported),
            'kit_sha256': hashlib.sha256(Path(pack_testkit.__file__).read_bytes()).hexdigest(),
            'engine': json.loads(PIN_FILE.read_text()),
            'adapters': {owner: _adapter_identity(symbol) for owner, symbol in symbols.items()}}


def _ignored_values(snapshot, measurements):
    """Owners whose non-neutral declared strength left the measured step output unchanged."""
    return sorted(owner for owner, measurement in measurements.items()
                  if _declared_strength(snapshot, owner) != 0 and measurement['observed']['output_matches_baseline'])


class Attempt:
    def __init__(self, tmp, snapshot, symbols):
        self.snapshot, self.symbols = snapshot, symbols
        self.receipt = tmp / 'receipt.json'
        self.result = _measure(tmp, snapshot, _builders(symbols, symbols), receipt=self.receipt)
        self.scratch = tmp / 'scratch'
        self.record = _record(self.receipt, symbols)


@pytest.fixture(scope='module')
def both(tmp_path_factory):
    return Attempt(tmp_path_factory.mktemp('both'), _snapshot(A, B), SYMBOLS)


@pytest.fixture(scope='module')
def only_a(tmp_path_factory):
    return Attempt(tmp_path_factory.mktemp('only-a'), _snapshot(A), {A: 'reference_a'})


@pytest.fixture(scope='module')
def ignored(tmp_path_factory):
    return Attempt(tmp_path_factory.mktemp('ignored'), _snapshot(A), {A: 'reference_a_ignored'})


# --- two eligible installed providers: distinct observed outputs -------------

def test_two_installed_providers_change_the_step_to_distinct_outputs(both, only_a):
    result = both.result
    assert result['status'] == 'verified compiles', result['findings']
    assert result['selected'] == [A, B]
    solo = {probe['selected'][0]: probe for probe in result['individual_measurements']}
    assert sorted(solo) == [A, B]
    for owner, probe in solo.items():
        assert probe['observed']['output_matches_baseline'] is False
        assert probe['observed']['surfaces'] == [IDENTITIES[owner]['surface']]
    assert result['observed']['output_matches_baseline'] is False
    assert result['observed']['surfaces'] == sorted(IDENTITIES[owner]['surface'] for owner in (A, B))

    rows = _observed(both.scratch)
    # one wrapper call for A alone, one for B alone, then both in the combined step
    assert [owner for owner, _ in rows[:2]] == ['a', 'b'] and len(rows) == 4
    solo_a, solo_b = rows[0][1], rows[1][1]
    combined_final = rows[-1][1]  # the outermost wrapper returns last, so it holds the step output
    assert len({solo_a, solo_b, combined_final}) == 3
    # the same adapter measured in another selection reproduces the same solo output
    assert _observed(only_a.scratch) == [('a', solo_a)]


def test_receipt_is_transported_and_projects_verified_labels(both):
    admitted = both.snapshot
    receipt = json.loads(both.receipt.read_text())
    assert receipt == both.result
    labels = contribution_receipt_labels(admitted, receipt, expected=both.record)
    assert labels['combination_status'] == 'verified'
    assert labels['testkit']['receipt_digest'] == both.record['receipt_digest']
    assert labels['cost']['measured_additional_evaluations'] == {'step_index': 0, 'value': 0,
                                                                'scope': 'tiny CPU test-kit step'}
    assert sorted(receipt['adapters']) == [A, B]


# --- selected-only pins -------------------------------------------------------

def test_only_the_selected_provider_contributes_pins_and_adapters(only_a, tmp_path):
    document = only_a.snapshot.as_dict()
    assert sorted(row['id'] for row in document['providers'] if row['id'].startswith('ref')) == [A, B]
    assert document['selected'] == [A]
    pins = {(row['repository'], row['commit']) for row in document['node_requirements']}
    assert pins == {(IDENTITIES[A]['repository'], IDENTITIES[A]['commit'])}
    assert document['footprints'].keys() == {A}
    assert only_a.result['selected'] == [A]
    assert sorted(only_a.result['adapters']) == [A]
    # an adapter for an installed but unselected provider is refused before any child runs
    with pytest.raises(ValueError, match='exactly match the admitted selection'):
        _measure(tmp_path, only_a.snapshot, _builders((A, B)))
    assert not (tmp_path / 'scratch').exists()


def test_receipt_for_one_selection_is_not_proof_for_another(both, only_a):
    with pytest.raises(ValueError, match='differs from the admitted job or selection'):
        contribution_receipt_labels(both.snapshot, only_a.result,
                                    expected={**both.record, 'receipt_digest': only_a.record['receipt_digest']})
    with pytest.raises(ValueError, match='expected adapters must match the admitted selection'):
        contribution_receipt_labels(both.snapshot, only_a.result, expected=only_a.record)


# --- ignored value ------------------------------------------------------------

def test_ignored_declared_value_is_detected_from_the_measured_step(only_a, ignored):
    assert _declared_strength(ignored.snapshot, A) == IDENTITIES[A]['strength'] != 0
    assert _ignored_values(only_a.snapshot, {A: only_a.result}) == []
    assert _ignored_values(ignored.snapshot, {A: ignored.result}) == [A]
    # the adapter did install the declared wrapper, so the footprint alone cannot tell the two apart
    assert ignored.result['status'] == only_a.result['status'] == 'verified compiles'
    assert ignored.result['observed']['surfaces'] == only_a.result['observed']['surfaces']
    assert _observed(ignored.scratch)[0][1] != _observed(only_a.scratch)[0][1]


# --- replayed and stale receipts ----------------------------------------------

def test_stale_receipt_cannot_stand_for_a_retried_attempt(only_a, ignored):
    """A retry measures the same selection with other adapter code: the earlier receipt is stale."""
    assert only_a.snapshot.digest == ignored.snapshot.digest
    assert contribution_receipt_labels(ignored.snapshot, ignored.result, expected=ignored.record)['combination_status'] == 'verified'
    with pytest.raises(ValueError, match='kit, engine or adapter identity mismatch'):
        contribution_receipt_labels(only_a.snapshot, ignored.result,
                                    expected={**only_a.record, 'receipt_digest': ignored.record['receipt_digest']})
    with pytest.raises(ValueError, match='differs from the independently recorded proof'):
        contribution_receipt_labels(only_a.snapshot, ignored.result,
                                    expected={**ignored.record, 'receipt_digest': only_a.record['receipt_digest']})


def test_receipt_cannot_be_rewritten_by_a_replayed_attempt(only_a):
    before = only_a.receipt.read_bytes()
    with pytest.raises(FileExistsError, match='immutable'):
        _measure(only_a.receipt.parent, only_a.snapshot, _builders((A,)), receipt=only_a.receipt, name='replay')
    assert only_a.receipt.read_bytes() == before


# --- conflicts ----------------------------------------------------------------

def test_incompatible_installed_writes_are_refused_before_the_kit_runs(tmp_path):
    clashing = [_provider(A), _provider(B, surface=IDENTITIES[A]['surface'], mode='exclusive')]
    with pytest.raises(ValueError, match='incompatible writes to wrapper:diffusion_model/sm_reference_a'):
        _snapshot(A, B, providers=clashing)
    # unselected, the same pair is only inventory: no write is claimed and no pin is required
    unselected = _snapshot(A, providers=clashing)
    assert unselected.as_dict()['footprints'].keys() == {A}


def test_provider_cannot_hide_behind_the_other_providers_declaration(tmp_path):
    result = _measure(tmp_path, _snapshot(A, B), {A: f'{ADAPTERS}:reference_b', B: f'{ADAPTERS}:reference_b'})
    assert result['status'] == 'refused'
    assert f'{A}: undeclared surface: {IDENTITIES[B]["surface"]}' in result['findings']
    assert f'{A}: unobserved declared surface: {IDENTITIES[A]["surface"]}' in result['findings']
    assert not (tmp_path / 'receipt.json').exists()


# --- drift --------------------------------------------------------------------

def test_admitted_pin_drift_changes_the_snapshot_and_orphans_the_receipt(only_a):
    drifted = _snapshot(A, providers=[_provider(A, commit='d' * 40), _provider(B)])
    assert drifted.digest != only_a.snapshot.digest
    assert {row['commit'] for row in drifted.as_dict()['node_requirements']} == {'d' * 40}
    with pytest.raises(ValueError, match='differs from the admitted job or selection'):
        contribution_receipt_labels(drifted, only_a.result, expected=only_a.record)


def test_snapshot_document_drift_is_refused_on_restore(only_a):
    document = only_a.snapshot.as_dict()
    document['node_requirements'][0]['commit'] = 'd' * 40
    with pytest.raises(ValueError, match='digest or API mismatch'):
        ContributionSnapshot.restore(document, only_a.snapshot.digest)


@pytest.mark.parametrize('drift', ['kit', 'engine', 'adapter_source', 'adapter_symbol'])
def test_pinned_identity_drift_is_refused(only_a, drift):
    record = copy.deepcopy(only_a.record)
    if drift == 'kit':
        record['kit_sha256'] = '0' * 64
    elif drift == 'engine':
        record['engine']['comfyui']['revision'] = '0' * 40
    elif drift == 'adapter_source':
        record['adapters'][A]['adapter_sha256'] = '0' * 64
    else:
        record['adapters'][A]['symbol'] = 'reference_b'
    with pytest.raises(ValueError, match='kit, engine or adapter identity mismatch'):
        contribution_receipt_labels(only_a.snapshot, only_a.result, expected=record)


# --- retry and interruption ---------------------------------------------------

def test_interrupted_worker_leaves_no_receipt_and_a_retry_reproduces_the_clean_run(only_a, tmp_path):
    receipt = tmp_path / 'receipt.json'
    with pytest.raises(RuntimeError, match=r'engine_deps test kit failed \(-9\)'):
        _measure(tmp_path, only_a.snapshot, {A: f'{ADAPTERS}:reference_a_interrupted'}, receipt=receipt)
    assert not receipt.exists()
    assert not (tmp_path / 'scratch/testkit-result-0.json').exists()
    assert not (tmp_path / 'scratch/observed.log').exists()

    retried = _measure(tmp_path, only_a.snapshot, _builders((A,)), receipt=receipt)
    assert retried['status'] == 'verified compiles', retried['findings']
    assert retried == only_a.result
    assert _observed(tmp_path / 'scratch') == _observed(only_a.scratch)
    assert json.loads(receipt.read_text()) == only_a.result


def test_refused_attempt_writes_no_receipt_so_the_retry_owns_the_path(only_a, tmp_path):
    receipt = tmp_path / 'receipt.json'
    refused = _measure(tmp_path, _snapshot(A), {A: f'{ADAPTERS}:reference_b'}, receipt=receipt, name='first')
    assert refused['status'] == 'refused' and not receipt.exists()
    retried = _measure(tmp_path, _snapshot(A), _builders((A,)), receipt=receipt, name='second')
    assert retried == only_a.result and json.loads(receipt.read_text()) == only_a.result


# --- digest mismatch ----------------------------------------------------------

def test_edited_receipt_fails_its_own_digest(only_a):
    receipt = json.loads(only_a.receipt.read_text())
    receipt['observed']['model_calls'] += 1
    with pytest.raises(ValueError, match='test-kit receipt digest mismatch'):
        contribution_receipt_labels(only_a.snapshot, receipt, expected=only_a.record)


def test_self_consistent_forgery_fails_the_independent_record(only_a):
    forged = json.loads(only_a.receipt.read_text())
    forged['observed']['conditioning_keys'] = ['forged']
    forged.pop('receipt_digest')
    forged['receipt_digest'] = _canonical_digest(forged)
    with pytest.raises(ValueError, match='differs from the independently recorded proof'):
        contribution_receipt_labels(only_a.snapshot, forged, expected=only_a.record)


def test_expected_record_must_be_independent_and_complete(only_a):
    with pytest.raises(ValueError, match='requires an independent expected proof identity'):
        contribution_receipt_labels(only_a.snapshot, only_a.result, expected=None)
    with pytest.raises(ValueError, match='requires an independent expected proof identity'):
        contribution_receipt_labels(only_a.snapshot, only_a.result,
                                    expected={key: value for key, value in only_a.record.items() if key != 'engine'})
