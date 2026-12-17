"""Fail-closed checks for the candidate served release hosted rollback evidence.

These checks do not collect evidence or establish a completed journey. Inputs
must be independent observations produced by the installed journey.
"""
from __future__ import annotations

import re
from pathlib import PurePosixPath

if __package__:
    from .journey_ur_evidence import compare_stamps
else:
    from journey_ur_evidence import compare_stamps

OPERATION = re.compile(r'^[0-9a-f]{32}$')


def installed_hash(candidate: dict) -> str | None:
    """Bind served raw bytes to the frozen tuple before hashing installer serialization."""
    import hashlib
    import json
    if __package__:
        from .journey_update_start import installed_manifest_bytes
    else:
        from journey_update_start import installed_manifest_bytes
    try:
        raw = candidate['manifest'].encode('utf-8')
        manifest = json.loads(raw)
        if (hashlib.sha256(raw).hexdigest() != candidate['manifest_sha256']
                or manifest['release'] != candidate['release']
                or any(manifest[k]['sha'] != candidate[k] for k in ('agent', 'runtime'))):
            return None
        return hashlib.sha256(installed_manifest_bytes(raw)).hexdigest()
    except (KeyError, TypeError, ValueError, AttributeError):
        return None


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
    if (type(candidate.get('release')) is not int or (type(candidate.get('served_release')) is not int or candidate['release'] <= candidate['served_release'])
            or not isinstance(installed, dict) or installed.get('release') != candidate['release']
            or any(not isinstance(candidate.get(key), str) or re.fullmatch(r'[0-9a-f]{40}', candidate[key]) is None
                   or installed.get(key) != candidate[key] for key in ('agent', 'runtime'))
            or not isinstance(candidate.get('app'), str) or re.fullmatch(r'[0-9a-f]{40}', candidate['app']) is None
            or not isinstance(candidate.get('manifest_sha256'), str)
            or re.fullmatch(r'[0-9a-f]{64}', candidate['manifest_sha256']) is None
            or installed_hash(candidate) is None or staged.get('manifest_sha256') != installed_hash(candidate)
            or not isinstance(health, dict) or health.get('status') != 'ok'
            or not isinstance(health_identity, dict) or health_identity.get('release') != candidate['release']
            or not isinstance(staged.get('runtime_instance_id'), str) or not staged['runtime_instance_id']):
        errors.append('live staged candidate identity, manifest or health does not match')
    return errors


def rollback_errors(*, request: dict, job: dict, journal: dict, before: dict, after: dict, served: dict) -> list[str]:
    """Bind an accepted hosted request to its own rolled-back transaction and served release identity."""
    if any(not isinstance(value, dict) for value in (request, job, journal, before, after, served)):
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
    if (type(served.get('release')) is not int or served['release'] < 1
            or any(not isinstance(served.get(k), str) or not re.fullmatch(r'[0-9a-f]{40}', served[k]) for k in ('agent', 'runtime'))
            or not isinstance(prior_tuple, dict) or not isinstance(restored_tuple, dict)
            or any(prior_tuple.get(k) != v or restored_tuple.get(k) != v
                   for k, v in {k: served.get(k) for k in ('release', 'agent', 'runtime')}.items())):
        errors.append('restored release, Agent and Runtime are not the admitted served release tuple')
    old = journal.get('old')
    candidate = journal.get('candidate')
    if not isinstance(old, dict) or job.get('old_version') != old:
        errors.append('worker accepted old version does not match the rollback transaction')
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
        if not isinstance(health, dict) or health.get('status') != 'ok' or not isinstance(identity, dict) or identity.get('release') != served.get('release'):
            errors.append(f'{phase} served release Runtime health is missing or unhealthy')
    return errors


def final_update_unit(record: dict, first_operation: str | None = None) -> str:
    """Only an accepted, successfully completed hosted operation owns a final unit."""
    request, terminal = record.get('request'), record.get('final')
    operation = request.get('operation_id') if isinstance(request, dict) else None
    if (not isinstance(operation, str) or not OPERATION.fullmatch(operation)
            or request.get('status') != 202 or operation == first_operation
            or not isinstance(terminal, dict) or terminal.get('operation_id') != operation
            or terminal.get('state') != 'terminal' or terminal.get('outcome') != 'updated'
            or terminal.get('job_name', f'astrid-update-{operation}') != f'astrid-update-{operation}'):
        raise ValueError('missing or mismatched final hosted operation')
    return f'astrid-update-{operation}.service'


def manager_scope(uid: str) -> str:
    return f'/user.slice/user-{uid}.slice/user@{uid}.service'


def check_updater_owner(record: dict, unit: str) -> None:
    proof = record['updater_cleanup']
    job = proof['job']
    operation = record['request']['operation_id']
    uid, root = proof['uid'], PurePosixPath(proof['program_root'])
    log = PurePosixPath(job['log_path'])
    if (not isinstance(uid, str) or not re.fullmatch(r'[0-9]+', uid)
            or not root.is_absolute() or root.name != 'program' or '..' in root.parts
            or not log.is_relative_to(root) or '..' in log.parts or log == root
            or job['format'] != 'astrid-update-job/v1' or job['state'] != 'updated'
            or job['cleanup_status'] not in ('pending', 'attempting', 'deferred', 'clean')
            or job['operation_id'] != operation or job['job_name'] != unit.removesuffix('.service')
            or job['program_root'] != str(root) or job['data_root'] != str(root.parent / 'data')
            or job['platform'] != {'format': 'astrid-update-platform/v1', 'system': 'linux',
                                   'kind': 'systemd-user-transient', 'operation_id': operation,
                                   'user': uid, 'program_root': str(root), 'log_path': str(log),
                                   'name': unit, 'unit': unit}):
        raise ValueError('installed final updater ownership mismatch')


def updater_cleanup_errors(record: dict, first_operation: str | None = None) -> list[str]:
    """Recheck the retained read, independently of worker cleanup status and teardown."""
    try:
        unit = final_update_unit(record, first_operation)
        check_updater_owner(record, unit)
        proof = record['updater_cleanup']
        manager = proof['manager']
        terminal, read = record['terminal_observed_ns'], manager['read_ns']
        finished = proof['job']['finished_at']
        if (any(type(value) is not int or value <= 0 for value in (terminal, read, finished))
                or read <= terminal or read <= finished * 1_000_000_000):
            raise ValueError('manager read must follow terminal update')
        fields = {}
        for line in manager['stdout'].splitlines():
            key, value = line.split('=', 1)
            if key in fields:
                raise ValueError('ambiguous systemd output')
            fields[key] = value
        collected = fields['LoadState'] == 'not-found'
        # systemctl show can exit 1 for a collected transient even with a complete response.
        code = manager['returncode']
        if (manager['unit'] != unit or fields['Id'] != unit or manager['stderr'] != ''
                or type(code) is not int or not (code == 0 or (collected and code == 1))
                or fields['ActiveState'] != 'inactive' or fields['MainPID'] != '0' or fields['ControlPID'] != '0'
                or fields['Transient'] != ('no' if collected else 'yes')
                or fields['LoadState'] not in ('loaded', 'not-found')):
            raise ValueError('final updater manager read failed, ambiguous or still active')
        scope = proof['process_scope']
        parent = manager_scope(proof['uid'])
        groups = scope['groups']
        if (scope['manager'] != parent or scope['unit'] != unit or not isinstance(groups, list)
                or len(groups) > 1 or (not groups and fields['ControlGroup'])):
            raise ValueError('missing or ambiguous updater process scope')
        for group in groups:
            path = PurePosixPath(group['path'])
            if (not path.is_relative_to(parent) or path.name != unit
                    or any(not part.endswith('.slice') for part in path.relative_to(parent).parts[:-1])
                    or fields['ControlGroup'] not in ('', str(path))
                    or [line for line in group['events'].splitlines() if line.startswith('populated ')] != ['populated 0']):
                raise ValueError('updater cgroup is unverified or still populated')
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        return [f'final updater cleanup: {exc}']
    return []


def hosted_reupdate_errors(record: dict, candidate: dict, final: dict, first_operation: str) -> list[str]:
    """Require a distinct accepted hosted re-update ending on the exact candidate."""
    if not all(isinstance(value, dict) for value in (record, candidate, final)):
        return ['re-update record, candidate and final observation are required']
    errors = updater_cleanup_errors(record, first_operation)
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
            or (type(candidate.get('served_release')) is not int or candidate['release'] <= candidate['served_release']) or installed.get('release') != candidate['release']
            or any(installed.get(key) != candidate.get(key) or not isinstance(candidate.get(key), str)
                   or re.fullmatch(r'[0-9a-f]{40}', candidate[key]) is None for key in ('agent', 'runtime'))
            or installed_hash(candidate) is None or final.get('manifest_sha256') != installed_hash(candidate)
            or not isinstance(candidate.get('manifest_sha256'), str)
            or re.fullmatch(r'[0-9a-f]{64}', candidate['manifest_sha256']) is None
            or not isinstance(health, dict) or health.get('status') != 'ok'
            or not isinstance(identity, dict) or identity.get('release') != candidate['release']):
        errors.append('final installed candidate tuple, manifest or healthy Runtime does not match')
    return errors


def projection_chain_errors(before: dict, saved: dict, rollback: dict, reupdate: dict, *, candidate: dict, served: dict) -> list[str]:
    """Check the saved candidate view, old Runtime reopen and the two explicit moves.

    Call only with snapshots individually validated against their captured seeds
    by journey_update_projection.load_snapshot; this check cannot prove provenance.
    """
    if __package__:
        from .journey_update_projection import differences, expected_move
    else:
        from journey_update_projection import differences, expected_move
    if not all(isinstance(value, dict) for value in (before, saved, rollback, reupdate, candidate, served)):
        return ['four projection snapshots and candidate are required']
    errors = []
    for name, snap, agent, app in (
            ('before-update', before, served.get('agent'), served.get('app')),
            ('after-rollback', saved, candidate.get('agent'), candidate.get('app')),
            ('after-rollback', rollback, served.get('agent'), served.get('app')),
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

# Complete offline receipt contract. Collectors are responsible for capturing
# observations independently; these checks do not turn claims into observations.
STAGES = ('admission', 'fixture', 'before_projection', 'baseline', 'update', 'candidate_save',
          'candidate_projection', 'failure', 'rollback',
          'rollback_projection', 'old_edit', 'reupdate', 'final_projection')


def receipt_errors(receipt: dict) -> list[str]:
    """Validate all ordered evidence in a v1 journey receipt; never accept partial data."""
    import json
    import tempfile
    import subprocess
    from pathlib import Path
    if __package__:
        from .journey_update_start import installed_manifest_bytes
        from .journey_update_start import admit_served
        from .journey_update_projection import load_snapshot, compare
    else:
        from journey_update_start import installed_manifest_bytes
        from journey_update_start import admit_served
        from journey_update_projection import load_snapshot, compare
    if not isinstance(receipt, dict) or receipt.get('format') != 'astrid-update-journey/v1':
        return ['missing or unsupported journey receipt']
    stages = receipt.get('stages')
    if not isinstance(stages, list) or [s.get('stage') if isinstance(s, dict) else None for s in stages] != list(STAGES):
        return ['every journey stage must be present in order']
    s = {item['stage']: item for item in stages}
    errors = []
    try:
        candidate = receipt['candidate']
        if not isinstance(candidate, dict) or not re.fullmatch(r'[0-9a-f]{40}', candidate['app']):
            raise ValueError('candidate App identity missing')
        admission = s['admission']
        served_input = receipt['served']
        admitted = admit_served(admission['manifest'].encode('utf-8'), release=served_input['release'], app=served_input['app'], observed_app=admission['served_app_sha'])
        if candidate.get('served_release') != admitted['release']:
            raise ValueError('candidate served release differs from admission')
        if admission['installed'] != admitted:
            raise ValueError('installed served release identity differs from served admission')
        fixture = s['fixture']
        if (not fixture['project'] or not fixture['timeline'] or set(fixture['media']) != {'image', 'video', 'audio'}
                or not fixture['revision'] or not fixture['digest']):
            raise ValueError('three-media saved fixture incomplete')
        initial = s['update']
        for name, old_revision, position, identity in (
            ('candidate_save', fixture['revision'], 2, candidate),
            ('old_edit', s['candidate_save']['revision'], 3, admitted),
        ):
            item = s[name]
            if (item['project'] != fixture['project'] or item['timeline'] != fixture['timeline']
                    or item['previous_revision'] != old_revision or not item['revision']
                    or item['revision'] == old_revision or not item['digest']
                    or item['clip'] != 'video' or type(item['position']) is not int or item['position'] != position
                    or item['runtime'] != identity['runtime']):
                raise ValueError(f'{name} save or Runtime identity mismatch')
        baseline = s['baseline']
        if baseline['project_revision'] != fixture['revision']:
            raise ValueError('served release baseline does not identify the initial fixture revision')
        failed = s['failure']
        journal = failed['journal']
        if initial['record'] != failed['record'] or initial['installed'] != failed['staged']:
            raise ValueError('candidate save and failure must belong to the same forced update')
        errors.extend('failed attempt: ' + e for e in failed_hosted_attempt_errors(failed['record'], journal, candidate, failed['staged']))
        fault = failed['fault']
        if (fault['operation_id'] != failed['record']['request']['operation_id'] or not fault['mechanism']
                or fault['armed'] is not True or fault['health_failed'] is not True or fault['cleaned'] is not True
                or not fault['evidence']):
            raise ValueError('forced health failure and cleanup not established')
        rollback = s['rollback']
        if __package__:
            from .journey_update_fault_evidence import proof_errors
        else:
            from journey_update_fault_evidence import proof_errors
        proof = fault['proof']
        errors.extend('fault proof: ' + e for e in proof_errors(
            job=rollback['job'], journal=journal, phases=proof['phases'], witness=proof['witness'],
            installer_log=proof['installer_log'], port=proof['port'],
            candidate_instance=failed['staged']['runtime_instance_id'], candidate_release=candidate['release'], served_release=admitted['release']))
        errors.extend('rollback: ' + e for e in rollback_errors(request=failed['record']['request'], job=rollback['job'],
                      journal=journal, before=baseline['installed'], after=rollback['installed'], served=admitted))
        import hashlib
        old_installed_hash = hashlib.sha256(installed_manifest_bytes(admission['manifest'].encode('utf-8'))).hexdigest()
        for observation in (baseline['installed'], rollback['installed']):
            if observation['manifest_sha256'] != old_installed_hash or observation['served_app_sha'] != admitted['app']:
                raise ValueError('restored App or manifest differs from admitted served release')
        if rollback['opened_project'] != fixture['project'] or rollback['opened_revision'] != s['candidate_save']['revision']:
            raise ValueError('old Runtime did not open candidate-saved project')
        reupdate = s['reupdate']
        errors.extend('re-update: ' + e for e in hosted_reupdate_errors(reupdate['record'], candidate, reupdate['installed'],
                      failed['record']['request']['operation_id']))
        ops = [failed['record']['request']['operation_id'], reupdate['record']['request']['operation_id']]
        if len(set(ops)) != 2:
            raise ValueError('forced update and re-update must be distinct')
        if initial['served_app_sha'] != candidate['app'] or reupdate['served_app_sha'] != candidate['app'] or failed['staged']['served_app_sha'] != candidate['app']:
            raise ValueError('candidate served App identity mismatch')
        snapshots = []
        with tempfile.TemporaryDirectory() as directory:
            for stage, snapshot, identity, revision in (
                ('before_projection', 'before-update', admitted, fixture['revision']),
                ('candidate_projection', 'after-rollback', candidate, s['candidate_save']['revision']),
                ('rollback_projection', 'after-rollback', admitted, s['candidate_save']['revision']),
                ('final_projection', 'after-re-update', candidate, s['old_edit']['revision']),
            ):
                item = s[stage]
                if item['revision'] != revision:
                    raise ValueError(f'{stage} revision mismatch')
                seed, output = Path(directory) / 'seed.json', Path(directory) / 'snapshot.json'
                seed.write_text(json.dumps(item['seed']), encoding='utf-8')
                output.write_text(json.dumps(item['snapshot']), encoding='utf-8')
                snapshots.append(load_snapshot(output, snapshot=snapshot, agent_sha=identity['agent'], app_sha=identity['app'], seed=seed))
        errors.extend(projection_chain_errors(*snapshots, candidate=candidate, served=admitted))
        comparison = compare([snapshots[0], snapshots[2], snapshots[3]], expected=receipt['expected'], candidate_saved=snapshots[1]['projection'])
        if not comparison['ok']:
            errors.append('projection differs from independently captured expected state')
    except (KeyError, TypeError, ValueError, AttributeError, OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        errors.append(f'incomplete or invalid journey evidence: {exc}')
    return errors
