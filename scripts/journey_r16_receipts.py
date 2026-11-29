"""Fail-closed checks for the R16 R15 hosted rollback evidence.

These checks do not collect evidence or establish a completed journey. Inputs
must be independent observations produced by the installed journey.
"""
from __future__ import annotations

import re

if __package__:
    from .journey_r16_start import R15
    from .journey_ur_evidence import compare_stamps
else:
    from journey_r16_start import R15
    from journey_ur_evidence import compare_stamps

OPERATION = re.compile(r'^[0-9a-f]{32}$')


def rollback_errors(*, request: dict, job: dict, journal: dict, before: dict, after: dict) -> list[str]:
    """Bind an accepted hosted request to its own rolled-back transaction and R15 identity."""
    if any(not isinstance(value, dict) for value in (request, job, journal, before, after)):
        return ['hosted request, job, journal and both installation observations are required']
    errors = []
    operation = request.get('operation_id')
    if (request.get('method') != 'POST' or request.get('path') != '/api/runtime/v1/update'
            or request.get('origin') != 'https://astrid.haus' or type(request.get('content_length')) is not int
            or request.get('content_length') != 0
            or request.get('authorization') is not False or request.get('cookie') is not False
            or request.get('status') != 202 or not isinstance(operation, str) or not OPERATION.fullmatch(operation)):
        errors.append('hosted request was not an accepted Update now request')
    transaction = journal.get('operation_id')
    binding = journal.get('update_job')
    if (journal.get('format') != 'astrid-install-update/v1' or journal.get('step') != 'rolled_back'
            or not isinstance(transaction, str) or not OPERATION.fullmatch(transaction)
            or not isinstance(binding, dict) or binding.get('operation_id') != operation
            or job.get('operation_id') != operation or job.get('transaction_id') != transaction
            or job.get('state') != 'rolled_back'):
        errors.append('hosted operation is not bound to its rolled-back update transaction')
    if all(isinstance(item.get('health'), dict) for item in (before, after)):
        errors.extend(compare_stamps(before, after))
    else:
        errors.append('both Runtime health observations are required')
    prior_tuple, restored_tuple = before.get('tuple'), after.get('tuple')
    if (not isinstance(prior_tuple, dict) or not isinstance(restored_tuple, dict)
            or any(prior_tuple.get(k) != v or restored_tuple.get(k) != v
                   for k, v in {'release': 15, 'agent': R15['agent'], 'runtime': R15['runtime']}.items())):
        errors.append('restored release, Agent and Runtime are not the admitted R15 tuple')
    old = journal.get('old')
    candidate = journal.get('candidate')
    if (not isinstance(old, dict) or not isinstance(candidate, dict)
            or not isinstance(old.get('root'), str) or not old['root']
            or not isinstance(candidate.get('root'), str) or not candidate['root']
            or old['root'] == candidate['root']
            or old['root'].rstrip('/').rsplit('/', 1)[-1] != before.get('version_id')):
        errors.append('transaction does not identify the old and candidate versions')
    for phase, observation in (('before', before), ('after', after)):
        digest = observation.get('manifest_sha256')
        if not isinstance(digest, str) or re.fullmatch(r'[0-9a-f]{64}', digest) is None:
            errors.append(f'{phase} manifest hash is missing or malformed')
        instance = observation.get('runtime_instance_id')
        if not isinstance(instance, str) or not instance:
            errors.append(f'{phase} Runtime instance is missing')
        health = observation.get('health')
        identity = health.get('identity') if isinstance(health, dict) else None
        if not isinstance(health, dict) or health.get('status') != 'ok' or not isinstance(identity, dict) or identity.get('release') != 15:
            errors.append(f'{phase} R15 Runtime health is missing or unhealthy')
    return errors
