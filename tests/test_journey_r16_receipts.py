import copy

import pytest

from scripts.journey_r16_receipts import rollback_errors
from scripts.journey_r16_start import R15


def evidence():
    request = {'method': 'POST', 'path': '/api/runtime/v1/update', 'origin': 'https://astrid.haus',
               'content_length': 0, 'authorization': False, 'cookie': False, 'status': 202, 'operation_id': 'a' * 32}
    job = {'operation_id': 'a' * 32, 'transaction_id': 'b' * 32, 'state': 'rolled_back'}
    journal = {'format': 'astrid-install-update/v1', 'operation_id': 'b' * 32, 'step': 'rolled_back',
               'update_job': {'operation_id': 'a' * 32}, 'old': {'root': '/program/versions/old'},
               'candidate': {'root': '/program/versions/new'}}
    health = {'status': 'ok', 'identity': {'release': 15, 'managed_by': None},
              'schema_digest': 'schema', 'protocol': 'workspace.v1'}
    before = {'version_id': 'old', 'identity': {'release': 15}, 'manifest_sha256': 'c' * 64,
              'tuple': {'release': 15, 'agent': R15['agent'], 'runtime': R15['runtime']},
              'runtime_instance_id': 'first', 'health': health}
    after = copy.deepcopy(before)
    after['runtime_instance_id'] = 'second'
    return dict(request=request, job=job, journal=journal, before=before, after=after)


def test_exact_hosted_operation_and_restored_tuple_pass():
    assert rollback_errors(**evidence()) == []


@pytest.mark.parametrize('section,key,value', [
    ('request', 'method', 'GET'), ('request', 'path', '/other'), ('request', 'origin', 'https://other'),
    ('request', 'content_length', 1), ('request', 'authorization', True), ('request', 'cookie', True),
    ('request', 'status', 200), ('request', 'operation_id', 'bad'),
    ('job', 'operation_id', 'd' * 32), ('job', 'transaction_id', 'd' * 32), ('job', 'state', 'failed'),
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
