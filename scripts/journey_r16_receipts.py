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


def failed_hosted_attempt_errors(record: dict, journal: dict, candidate: dict, staged: dict) -> list[str]:
    """Bind the failed request, staged manifest and transaction to the same candidate.

    This is only one part of the receipt: it does not establish why health
    verification failed, that a candidate save occurred, or cleanup of a fault.
    ``staged`` must be captured from the selected candidate while it is live.
    """
    if not all(isinstance(value, dict) for value in (record, journal, candidate, staged)):
        return ['failed hosted attempt, journal, candidate and staged observation are required']
    errors = []
    request, terminal, served = record.get('request'), record.get('final'), record.get('served')
    operation = request.get('operation_id') if isinstance(request, dict) else None
    if (not isinstance(request, dict) or request.get('method') != 'POST'
            or request.get('path') != '/api/runtime/v1/update' or request.get('origin') != 'https://astrid.haus'
            or type(request.get('content_length')) is not int or request.get('content_length') != 0
            or request.get('authorization') is not False or request.get('cookie') is not False
            or request.get('status') != 202 or not isinstance(operation, str) or not OPERATION.fullmatch(operation)):
        errors.append('failed attempt was not an accepted hosted Update now request')
    if (not isinstance(terminal, dict) or terminal.get('state') != 'terminal'
            or terminal.get('outcome') != 'rolled_back' or terminal.get('operation_id') != operation):
        errors.append('failed attempt did not terminate as rolled back for that operation')
    if (record.get('intercept_reverted') is not True or not isinstance(served, dict)
            or any(type(served.get(path)) is not int or served[path] < 1
                   for path in ('/install-manifest.json', '/install'))):
        errors.append('failed attempt did not serve the candidate or clean up the intercept')
    binding, version = journal.get('update_job'), journal.get('candidate')
    identity = version.get('identity') if isinstance(version, dict) else None
    if (not isinstance(binding, dict) or binding.get('operation_id') != operation
            or not isinstance(version, dict) or not isinstance(identity, dict)
            or identity.get('release') != candidate.get('release')
            or not isinstance(version.get('root'), str) or not version['root']
            or staged.get('version_id') != version['root'].rstrip('/').rsplit('/', 1)[-1]):
        errors.append('staged version is not the candidate in the hosted transaction')
    installed, health = staged.get('tuple'), staged.get('health')
    health_identity = health.get('identity') if isinstance(health, dict) else None
    if (type(candidate.get('release')) is not int or candidate['release'] <= 15
            or not isinstance(installed, dict) or installed.get('release') != candidate['release']
            or any(not isinstance(candidate.get(key), str) or re.fullmatch(r'[0-9a-f]{40}', candidate[key]) is None
                   or installed.get(key) != candidate[key] for key in ('agent', 'runtime'))
            or not isinstance(candidate.get('app'), str) or re.fullmatch(r'[0-9a-f]{40}', candidate['app']) is None
            or not isinstance(candidate.get('manifest_sha256'), str)
            or re.fullmatch(r'[0-9a-f]{64}', candidate['manifest_sha256']) is None
            or staged.get('manifest_sha256') != candidate['manifest_sha256']
            or not isinstance(health, dict) or health.get('status') != 'ok'
            or not isinstance(health_identity, dict) or health_identity.get('release') != candidate['release']
            or not isinstance(staged.get('runtime_instance_id'), str) or not staged['runtime_instance_id']):
        errors.append('live staged candidate identity, manifest or health does not match')
    return errors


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


def hosted_reupdate_errors(record: dict, candidate: dict, final: dict, first_operation: str) -> list[str]:
    """Require a distinct accepted hosted re-update ending on the exact candidate."""
    if not all(isinstance(value, dict) for value in (record, candidate, final)):
        return ['re-update record, candidate and final observation are required']
    errors = []
    request = record.get('request')
    terminal = record.get('final')
    served = record.get('served')
    if not isinstance(request, dict):
        return ['re-update request is missing']
    operation = request.get('operation_id')
    if (request.get('method') != 'POST' or request.get('path') != '/api/runtime/v1/update'
            or request.get('origin') != 'https://astrid.haus' or type(request.get('content_length')) is not int
            or request.get('content_length') != 0 or request.get('status') != 202
            or request.get('authorization') is not False or request.get('cookie') is not False
            or not isinstance(operation, str) or OPERATION.fullmatch(operation) is None
            or operation == first_operation):
        errors.append('re-update is not a distinct accepted hosted request')
    if (not isinstance(terminal, dict) or terminal.get('state') != 'terminal'
            or terminal.get('operation_id') != operation or terminal.get('outcome') != 'updated'):
        errors.append('re-update did not finish as updated for that operation')
    if (record.get('intercept_reverted') is not True or not isinstance(served, dict)
            or type(served.get('/install-manifest.json')) is not int or served['/install-manifest.json'] < 1
            or type(served.get('/install')) is not int or served['/install'] < 1):
        errors.append('candidate manifest/bootstrap serving and intercept cleanup are not established')
    installed = final.get('tuple')
    health = final.get('health')
    identity = health.get('identity') if isinstance(health, dict) else None
    if (not isinstance(installed, dict) or type(candidate.get('release')) is not int
            or candidate['release'] <= 15 or installed.get('release') != candidate['release']
            or any(installed.get(key) != candidate.get(key) or not isinstance(candidate.get(key), str)
                   or re.fullmatch(r'[0-9a-f]{40}', candidate[key]) is None for key in ('agent', 'runtime'))
            or final.get('manifest_sha256') != candidate.get('manifest_sha256')
            or not isinstance(candidate.get('manifest_sha256'), str)
            or re.fullmatch(r'[0-9a-f]{64}', candidate['manifest_sha256']) is None
            or not isinstance(health, dict) or health.get('status') != 'ok'
            or not isinstance(identity, dict) or identity.get('release') != candidate['release']):
        errors.append('final installed candidate tuple, manifest or healthy Runtime does not match')
    return errors


def projection_chain_errors(before: dict, saved: dict, rollback: dict, reupdate: dict, *, candidate: dict) -> list[str]:
    """Check the saved candidate view, old Runtime reopen and the two explicit moves.

    Call only with snapshots individually validated against their captured seeds
    by journey_r16_projection.load_snapshot; this check cannot prove provenance.
    """
    if __package__:
        from .journey_r16_projection import differences, expected_move
    else:
        from journey_r16_projection import differences, expected_move
    if not all(isinstance(value, dict) for value in (before, saved, rollback, reupdate, candidate)):
        return ['four projection snapshots and candidate are required']
    errors = []
    for name, snap, agent, app in (
            ('before-update', before, R15['agent'], R15['app']),
            ('after-rollback', saved, candidate.get('agent'), candidate.get('app')),
            ('after-rollback', rollback, R15['agent'], R15['app']),
            ('after-re-update', reupdate, candidate.get('agent'), candidate.get('app'))):
        if (type(snap.get('format_version')) is not int or snap['format_version'] != 1
                or snap.get('snapshot') != name or snap.get('agent_sha') != agent or snap.get('app_sha') != app
                or not isinstance(agent, str) or re.fullmatch(r'[0-9a-f]{40}', agent) is None
                or not isinstance(app, str) or re.fullmatch(r'[0-9a-f]{40}', app) is None
                or not isinstance(snap.get('projection'), dict) or not snap['projection']):
            errors.append(f'{name} projection has invalid source identity or content')
    if errors:
        return errors
    try:
        initial = before['projection']
        after_candidate_edit = expected_move(initial, clip_id='video', old_start=1, new_start=2)
        after_old_edit = expected_move(after_candidate_edit, clip_id='video', old_start=2, new_start=3)
        for name, expected, actual in (
                ('candidate save', after_candidate_edit, saved['projection']),
                ('rollback reopen', saved['projection'], rollback['projection']),
                ('re-update', after_old_edit, reupdate['projection'])):
            changes = differences(expected, actual)
            errors.extend(f'{name}: unexpected change {path}' for path in changes)
    except (TypeError, ValueError, KeyError) as exc:
        errors.append(f'projection edit expectation invalid: {exc}')
    return errors
