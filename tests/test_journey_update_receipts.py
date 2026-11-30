import copy

import pytest

from scripts.journey_update_receipts import rollback_errors
from tests.journey_update_fixtures import SERVED


def evidence():
    request = {'method': 'POST', 'path': '/api/runtime/v1/update', 'origin': 'https://astrid.haus',
               'content_length': 0, 'authorization': False, 'cookie': False, 'status': 202, 'operation_id': 'a' * 32}
    job = {'operation_id': 'a' * 32, 'transaction_id': 'b' * 32, 'state': 'rolled_back'}
    journal = {'format': 'astrid-install-update/v1', 'operation_id': 'b' * 32, 'step': 'rolled_back',
               'update_job': {'operation_id': 'a' * 32}, 'old': {'root': '/program/versions/old'},
               'candidate': {'root': '/program/versions/new'}}
    job['old_version'] = copy.deepcopy(journal['old'])
    health = {'status': 'ok', 'identity': {'release': 21, 'managed_by': None},
              'schema_digest': 'schema', 'protocol': 'workspace.v1'}
    before = {'version_id': 'old', 'identity': {'release': 21}, 'manifest_sha256': 'c' * 64,
              'tuple': {'release': 21, 'agent': SERVED['agent'], 'runtime': SERVED['runtime']},
              'runtime_instance_id': 'first', 'health': health}
    after = copy.deepcopy(before)
    after['runtime_instance_id'] = 'second'
    return dict(request=request, job=job, journal=journal, before=before, after=after, served={**SERVED, 'release': 21})


def test_exact_hosted_operation_and_restored_tuple_pass():
    assert rollback_errors(**evidence()) == []


@pytest.mark.parametrize('section,key,value', [
    ('request', 'method', 'GET'), ('request', 'path', '/other'), ('request', 'origin', 'https://other'),
    ('request', 'content_length', 1), ('request', 'authorization', True), ('request', 'cookie', True),
    ('request', 'status', 200), ('request', 'operation_id', 'bad'),
    ('job', 'operation_id', 'd' * 32), ('job', 'transaction_id', 'd' * 32), ('job', 'state', 'failed'),
    ('job', 'old_version', {'root': '/program/versions/other'}),
    ('journal', 'format', 'other'), ('journal', 'step', 'complete'), ('journal', 'operation_id', 'bad'),
    ('journal', 'update_job', {}), ('journal', 'old', {}), ('journal', 'candidate', {}),
    ('after', 'version_id', 'new'), ('after', 'identity', {}), ('after', 'manifest_sha256', 'd' * 64),
    ('after', 'tuple', {}), ('after', 'runtime_instance_id', 'first'), ('after', 'health', {}),
    ('before', 'runtime_instance_id', None), ('before', 'health', None),
])
def test_rejects_missing_or_mismatched_evidence(section, key, value):
    data = evidence()
    data[section][key] = value
    assert rollback_errors(**data)


def test_rejects_non_object_inputs():
    data = evidence()
    data['journal'] = None
    assert rollback_errors(**data)


def reupdate_evidence():
    import hashlib
    import json
    from scripts.journey_update_start import installed_manifest_bytes
    data = evidence()
    request = {**data['request'], 'operation_id': 'e' * 32}
    raw = json.dumps({'release': 22, 'agent': {'sha': 'f' * 40}, 'runtime': {'sha': '9' * 40}})
    candidate = {'served_release': 21, 'release': 22, 'agent': 'f' * 40, 'runtime': '9' * 40,
                 'manifest': raw, 'manifest_sha256': hashlib.sha256(raw.encode()).hexdigest()}
    record = {'request': request, 'final': {'state': 'terminal', 'operation_id': 'e' * 32, 'outcome': 'updated'},
              'served': {'/install': 1, '/install-manifest.json': 1}, 'intercept_reverted': True}
    final = {'tuple': {'release': 22, 'agent': 'f' * 40, 'runtime': '9' * 40}, 'manifest_sha256': hashlib.sha256(installed_manifest_bytes(raw.encode())).hexdigest(),
             'health': {'status': 'ok', 'identity': {'release': 22}}}
    return dict(record=record, candidate=candidate, final=final, first_operation='a' * 32)


def test_reupdate_binds_new_hosted_operation_and_candidate():
    from scripts.journey_update_receipts import hosted_reupdate_errors
    assert hosted_reupdate_errors(**reupdate_evidence()) == []


def test_raw_manifest_must_bind_both_hash_and_candidate_pins():
    from scripts.journey_update_receipts import hosted_reupdate_errors
    data = reupdate_evidence()
    assert data['candidate']['manifest_sha256'] != data['final']['manifest_sha256']
    data['candidate']['manifest'] += ' '
    assert hosted_reupdate_errors(**data)
    data = reupdate_evidence()
    data['candidate']['agent'] = 'a' * 40
    data['final']['tuple']['agent'] = 'a' * 40
    assert hosted_reupdate_errors(**data)


@pytest.mark.parametrize('field', ['same-operation', 'wrong-outcome', 'wrong-terminal-operation', 'manifest-not-served',
                                    'bootstrap-not-served', 'cleanup', 'release', 'agent', 'runtime', 'hash', 'health'])
def test_reupdate_rejects_unproven_state(field):
    from scripts.journey_update_receipts import hosted_reupdate_errors
    data = reupdate_evidence()
    record, final = data['record'], data['final']
    if field == 'same-operation': record['request']['operation_id'] = data['first_operation']
    if field == 'wrong-outcome': record['final']['outcome'] = 'rolled_back'
    if field == 'wrong-terminal-operation': record['final']['operation_id'] = 'a' * 32
    if field == 'manifest-not-served': record['served']['/install-manifest.json'] = 0
    if field == 'bootstrap-not-served': record['served']['/install'] = 0
    if field == 'cleanup': record['intercept_reverted'] = False
    if field == 'release': final['tuple']['release'] = 21
    if field == 'agent': final['tuple']['agent'] = 'a' * 40
    if field == 'runtime': final['tuple']['runtime'] = 'a' * 40
    if field == 'hash': final['manifest_sha256'] = 'a' * 64
    if field == 'health': final['health']['status'] = 'failed'
    assert hosted_reupdate_errors(**data)


def projection_evidence():
    from scripts.journey_update_projection import expected_move
    initial = {'clips': [{'id': 'video', 'at': 1}],
               'rows': [{'id': 'v', 'actions': [{'id': 'video', 'start': 1, 'end': 2}]}]}
    edit1 = expected_move(initial, clip_id='video', old_start=1, new_start=2)
    edit2 = expected_move(edit1, clip_id='video', old_start=2, new_start=3)
    candidate = {'app': 'a' * 40, 'agent': 'b' * 40}
    def snap(name, agent, app, projection):
        return {'format_version': 1, 'snapshot': name, 'agent_sha': agent, 'app_sha': app, 'projection': projection}
    return {'before': snap('before-update', SERVED['agent'], SERVED['app'], initial),
            'saved': snap('after-rollback', candidate['agent'], candidate['app'], edit1),
            'rollback': snap('after-rollback', SERVED['agent'], SERVED['app'], copy.deepcopy(edit1)),
            'reupdate': snap('after-re-update', candidate['agent'], candidate['app'], edit2),
            'candidate': candidate, 'served': SERVED}


def test_projection_chain_checks_the_two_documented_moves():
    from scripts.journey_update_receipts import projection_chain_errors
    assert projection_chain_errors(**projection_evidence()) == []


@pytest.mark.parametrize('field', ['identity', 'candidate-edit', 'rollback-edit', 'reupdate-edit', 'missing'])
def test_projection_chain_rejects_unexplained_changes(field):
    from scripts.journey_update_receipts import projection_chain_errors
    data = projection_evidence()
    if field == 'identity': data['rollback']['app_sha'] = 'f' * 40
    if field == 'candidate-edit': data['saved']['projection']['clips'][0]['at'] = 5
    if field == 'rollback-edit': data['rollback']['projection']['clips'][0]['at'] = 5
    if field == 'reupdate-edit': data['reupdate']['projection']['rows'][0]['actions'][0]['end'] = 8
    if field == 'missing': data['saved'] = {}
    assert projection_chain_errors(**data)


def failed_attempt_evidence():
    data = reupdate_evidence()
    record = copy.deepcopy(data['record'])
    record['request']['operation_id'] = 'a' * 32
    record['final'].update(operation_id='a' * 32, outcome='rolled_back')
    candidate = {**data['candidate'], 'app': '7' * 40}
    journal = {'update_job': {'operation_id': 'a' * 32},
               'candidate': {'root': '/program/versions/new', 'identity': {'release': 22}}}
    staged = {**data['final'], 'version_id': 'new', 'runtime_instance_id': 'candidate-instance'}
    return dict(record=record, journal=journal, candidate=candidate, staged=staged)


def test_failed_attempt_binds_hosted_operation_and_live_candidate():
    from scripts.journey_update_receipts import failed_hosted_attempt_errors
    assert failed_hosted_attempt_errors(**failed_attempt_evidence()) == []


@pytest.mark.parametrize('section,key,value', [
    ('record', 'request', None), ('record', 'final', None), ('record', 'served', None),
    ('record', 'intercept_reverted', False), ('journal', 'update_job', {}),
    ('journal', 'candidate', {}), ('candidate', 'release', 21), ('candidate', 'release', True),
    ('candidate', 'app', 'bad'), ('candidate', 'agent', 'bad'), ('candidate', 'runtime', 'bad'),
    ('candidate', 'manifest_sha256', 'bad'), ('staged', 'version_id', 'old'),
    ('staged', 'tuple', {}), ('staged', 'health', {}), ('staged', 'runtime_instance_id', ''),
    ('staged', 'manifest_sha256', '0' * 64),
])
def test_failed_attempt_rejects_missing_or_mismatched_fields(section, key, value):
    from scripts.journey_update_receipts import failed_hosted_attempt_errors
    data = failed_attempt_evidence()
    data[section][key] = value
    assert failed_hosted_attempt_errors(**data)


@pytest.mark.parametrize('section,key,value', [
    ('request', 'method', 'GET'), ('request', 'path', '/other'), ('request', 'origin', 'other'),
    ('request', 'content_length', True), ('request', 'content_length', 1),
    ('request', 'authorization', True), ('request', 'cookie', True), ('request', 'status', 500),
    ('request', 'operation_id', 'bad'), ('final', 'state', 'active'),
    ('final', 'outcome', 'failed'), ('final', 'operation_id', 'b' * 32),
    ('served', '/install', 0), ('served', '/install-manifest.json', True),
])
def test_failed_attempt_rejects_bad_hosted_record(section, key, value):
    from scripts.journey_update_receipts import failed_hosted_attempt_errors
    data = failed_attempt_evidence()
    data['record'][section][key] = value
    assert failed_hosted_attempt_errors(**data)


def test_failed_attempt_rejects_non_object_evidence():
    from scripts.journey_update_receipts import failed_hosted_attempt_errors
    data = failed_attempt_evidence()
    data['staged'] = None
    assert failed_hosted_attempt_errors(**data)
