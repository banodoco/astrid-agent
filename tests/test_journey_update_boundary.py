import copy

from scripts.check_journey_evidence import _release1_row_errors
from tests.test_journey_update_complete_receipt import complete_receipt


def test_update_lifecycle_boundary_requires_complete_candidate_bound_receipt():
    receipt = complete_receipt()
    candidate = {**receipt['candidate'], 'pinokio': '8' * 40}
    contract = {'job_id': 'direct-linux-update-rollback', 'mode': 'direct', 'runner': 'ubuntu-24.04',
                'shell': 'sh', 'leg': 'served-then-update-rollback'}
    row = {'receipt_kind': 'release1-installed-lifecycle', 'status': 'pass', 'mode': 'direct',
           'scenario': contract['leg'], 'runner_image': 'ubuntu-24.04', 'shell': 'sh',
           'runner_provenance': {'RUNNER_OS': 'Linux', 'ImageOS': 'ubuntu24', 'ImageVersion': 'test'},
           'os_build': 'Linux-test', 'source_override_test_mode': False, 'final_cleanup': 'pass',
           'candidate_checkouts': {name: {'sha': candidate[name]} for name in ('app', 'agent', 'runtime', 'pinokio')},
           'sources': {name: {'sha': candidate[name]} for name in ('app', 'agent', 'runtime')},
           'installed_tuple': {name: candidate[name] for name in ('app', 'agent', 'runtime')},
           'import_origins': {'astrid': '/installed'},
           'service_manager_prerequisite': {'required': True, 'outcome': 'pass', 'version': 'systemd 255', 'foreground_fallback': False},
           'service_manager': {'manager': 'systemd-user', 'foreground_fallback': False}, 'update_receipt': receipt}
    assert _release1_row_errors(candidate, contract, row) == []
    bad = copy.deepcopy(row)
    bad['update_receipt']['stages'].pop()
    assert _release1_row_errors(candidate, contract, bad)
    bad = copy.deepcopy(row)
    bad['update_receipt']['candidate']['app'] = '0' * 40
    assert _release1_row_errors(candidate, contract, bad)
    bad = copy.deepcopy(row)
    bad['service_manager']['foreground_fallback'] = True
    assert _release1_row_errors(candidate, contract, bad)


def test_update_lifecycle_boundary_admits_r10_seed_and_rejects_mismatch():
    from tests.test_journey_update_complete_receipt import r10_complete_receipt

    receipt = r10_complete_receipt()
    candidate = {**receipt['candidate'], 'pinokio': '8' * 40}
    contract = {'job_id': 'direct-linux-update-rollback', 'mode': 'direct', 'runner': 'ubuntu-24.04',
                'shell': 'sh', 'leg': 'served-then-update-rollback'}
    row = {'receipt_kind': 'release1-installed-lifecycle', 'status': 'pass', 'mode': 'direct',
           'scenario': contract['leg'], 'runner_image': 'ubuntu-24.04', 'shell': 'sh',
           'runner_provenance': {'RUNNER_OS': 'Linux', 'ImageOS': 'ubuntu24', 'ImageVersion': 'test'},
           'os_build': 'Linux-test', 'source_override_test_mode': False, 'final_cleanup': 'pass',
           'candidate_checkouts': {name: {'sha': candidate[name]} for name in ('app', 'agent', 'runtime', 'pinokio')},
           'sources': {name: {'sha': candidate[name]} for name in ('app', 'agent', 'runtime')},
           'installed_tuple': {name: candidate[name] for name in ('app', 'agent', 'runtime')},
           'import_origins': {'astrid': '/installed'},
           'service_manager_prerequisite': {'required': True, 'outcome': 'pass', 'version': 'systemd 255', 'foreground_fallback': False},
           'service_manager': {'manager': 'systemd-user', 'foreground_fallback': False}, 'update_receipt': receipt}

    assert _release1_row_errors(candidate, contract, row) == []

    bad = copy.deepcopy(row)
    bad_receipt = bad['update_receipt']
    for seed in (bad_receipt['served']['hivemind_seed_after_rollback'],
                 bad_receipt['stages'][0]['hivemind_seed_after_rollback']):
        seed['checkout_sha'] = 'f' * 40
    errors = _release1_row_errors(candidate, contract, bad)
    assert any('identity changed after after-rollback' in error for error in errors)
