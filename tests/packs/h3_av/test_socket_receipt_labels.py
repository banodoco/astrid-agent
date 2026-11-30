"""Data-only receipt projection; these fixtures are not executed kit proof."""
from copy import deepcopy
import hashlib
import json

import pytest

from astrid.packs.h3_av.shared.contributions import assemble_snapshot
from astrid.packs.h3_av.shared.generation import contribution_receipt_labels


def _seal(receipt):
    receipt.pop('receipt_digest', None)
    receipt['receipt_digest'] = hashlib.sha256(json.dumps(
        receipt, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
    return receipt


def _proof():
    snapshot = assemble_snapshot({'prompt': {'status': 'compiles', 'node_requirements': [],
        'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}}}, used_kinds=['prompt'])
    receipt = _seal({'api': 1, 'status': 'verified compiles', 'kit_sha256': 'a' * 64,
        'snapshot_digest': snapshot.digest, 'selected': ['h3_av.prompt'],
        'engine': {'comfyui': {'repository': 'https://github.com/Comfy-Org/ComfyUI.git',
                             'revision': 'b' * 40}, 'packages': {'torch': '2.10.0+cpu'}},
        'adapters': {'h3_av.prompt': {'source_tree_sha256': 'c' * 64,
                                     'adapter_sha256': 'd' * 64, 'symbol': 'apply'}},
        'observed': {'model_calls': 1, 'baseline_model_calls': 1,
                     'worker_routes_reachable': False},
        'findings': [], 'limits': ['one tiny CPU step; no live quality claim'],
        'individual_measurements': []})
    expected = {key: deepcopy(receipt[key]) for key in ('receipt_digest', 'kit_sha256', 'engine', 'adapters')}
    return snapshot, receipt, expected


def test_absent_receipt_stays_untested_without_measured_cost():
    snapshot, _, _ = _proof()
    assert contribution_receipt_labels(snapshot) == {
        'combination_status': 'untested',
        'cost': {'declared_evaluations_per_step': [0.0], 'measured_additional_evaluations': None},
        'testkit': None}


def test_matching_receipt_labels_only_its_first_cpu_step():
    snapshot, receipt, expected = _proof()
    before = snapshot.as_dict()
    labels = contribution_receipt_labels(snapshot, receipt, expected=expected)
    assert labels['combination_status'] == 'verified'
    assert labels['cost']['measured_additional_evaluations'] == {
        'step_index': 0, 'value': 0, 'scope': 'tiny CPU test-kit step'}
    assert labels['testkit']['receipt_digest'] == expected['receipt_digest']
    assert labels['testkit']['limits'] == receipt['limits']
    assert snapshot.as_dict() == before
    assert snapshot.as_dict()['combination_status'] == 'untested'


def test_self_consistent_receipt_alone_is_not_proof_identity():
    snapshot, receipt, expected = _proof()
    with pytest.raises(ValueError, match='independent expected proof identity'):
        contribution_receipt_labels(snapshot, receipt)
    receipt['limits'].append('changed after the proof was recorded')
    _seal(receipt)
    with pytest.raises(ValueError, match='independently recorded proof'):
        contribution_receipt_labels(snapshot, receipt, expected=expected)


@pytest.mark.parametrize('change,message', [
    ({'snapshot_digest': 'e' * 64}, 'admitted job'),
    ({'selected': []}, 'admitted job'),
    ({'status': 'refused'}, 'does not verify'),
    ({'findings': ['undeclared mask write']}, 'does not verify'),
    ({'kit_sha256': 'e' * 64}, 'identity mismatch'),
    ({'individual_measurements': [{}]}, 'individual contribution'),
])
def test_receipt_scope_and_findings_fail_closed(change, message):
    snapshot, receipt, expected = _proof()
    receipt.update(change)
    _seal(receipt)
    expected['receipt_digest'] = receipt['receipt_digest']
    with pytest.raises(ValueError, match=message):
        contribution_receipt_labels(snapshot, receipt, expected=expected)


def test_receipt_digest_and_cost_are_both_checked():
    snapshot, receipt, expected = _proof()
    receipt['observed']['model_calls'] = 2
    with pytest.raises(ValueError, match='digest mismatch'):
        contribution_receipt_labels(snapshot, receipt, expected=expected)
    _seal(receipt)
    expected['receipt_digest'] = receipt['receipt_digest']
    with pytest.raises(ValueError, match='first-step cost'):
        contribution_receipt_labels(snapshot, receipt, expected=expected)


def fixture_receipt_for_native_snapshot(snapshot):
    """Synthetic identity-matched data, not a CPU-kit run or measured cost."""
    document = snapshot.as_dict()
    owners = sorted(document['selected'])
    assert owners
    # Native contributions declare zero additional evaluations. These test
    # counters are fixed fixture values, not measurements inferred from cost.
    assert all(document['footprints'][owner]['cost'][0] == 0 for owner in owners)
    engine = {'comfyui': {'repository': 'https://example.invalid/fixture.git',
                         'revision': 'b' * 40}, 'packages': {'torch': 'fixture'}}
    adapters = {owner: {'source_tree_sha256': 'c' * 64,
                        'adapter_sha256': 'd' * 64, 'symbol': 'fixture_apply'}
                for owner in owners}

    def probe(selected):
        return _seal({'api': 1, 'status': 'verified compiles', 'kit_sha256': 'a' * 64,
                      'snapshot_digest': snapshot.digest, 'selected': selected,
                      'engine': engine, 'adapters': {owner: adapters[owner] for owner in selected},
                      'observed': {'model_calls': 1, 'baseline_model_calls': 1,
                                   'worker_routes_reachable': False},
                      'findings': [], 'limits': ['synthetic projection fixture; no executed kit or live proof'],
                      'individual_measurements': []})

    receipt = probe(owners)
    if len(owners) > 1:
        receipt['individual_measurements'] = [probe([owner]) for owner in owners]
        _seal(receipt)
    # This fixture stands in for the independent expected record at the
    # existing label producer's test boundary; no production caller gets it.
    expected = {'receipt_digest': receipt['receipt_digest'], 'kit_sha256': 'a' * 64,
                'engine': deepcopy(engine), 'adapters': deepcopy(adapters)}
    return receipt, expected
