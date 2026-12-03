"""Fail-closed checks for the candidate served release hosted rollback evidence.

These checks do not collect evidence or establish a completed journey. Inputs
must be independent observations produced by the installed journey.
"""
from __future__ import annotations

import re

if __package__:
    from .journey_ur_evidence import compare_stamps
else:
    from journey_ur_evidence import compare_stamps

OPERATION = re.compile(r'^[0-9a-f]{32}$')
R10_HIVEMIND_REPOSITORY = 'https://github.com/banodoco/hivemind.git'
R10_HIVEMIND_REVISION = 'a4c6610cba1032adb3b4bec541ccf821afba6ba8'
R10_APP_SHA = '1db36e66043618f345cc4ecb461a6212b97c6588'
R10_AGENT_SHA = '6e9c4f9c8f4b53aa7c16d4e3e098ab75218bdc45'
R10_RUNTIME_SHA = '52ec0578963847693a0df758d9bc1d55325f518f'
R10_MANIFEST_SHA256 = '19094b9f72dc23866dc857db16600463a1b5eb5d46edbaa677eda56864c35160'
DIGEST = re.compile(r'^[0-9a-f]{64}$')


def r10_hivemind_seed_errors(seed: dict, *, phase: str = 'initial') -> list[str]:
    """Require the released R10 Hivemind source to be active and verified in-run."""
    import hashlib
    import json
    from pathlib import Path
    if not isinstance(seed, dict):
        return ['R10 managed Hivemind seed evidence is missing']
    errors = []
    if (seed.get('status') != 'verified' or seed.get('active') is not True
            or seed.get('pack_id') != 'hivemind'
            or seed.get('repository') != R10_HIVEMIND_REPOSITORY
            or seed.get('revision') != R10_HIVEMIND_REVISION
            or seed.get('checkout_sha') != R10_HIVEMIND_REVISION
            or seed.get('checkout_clean') is not True
            or seed.get('source_kind') != 'managed'):
        errors.append('R10 managed Hivemind registration or checkout identity is invalid')
    if seed.get('pack_root') != 'home/.local/share/astrid/packs/hivemind':
        errors.append('R10 managed Hivemind checkout is outside the run-owned pack path')
    prefix = f'r10-hivemind-seed/{phase}'
    expected_evidence = {'state_evidence': f'{prefix}/pack-sources.json',
                         'check_evidence': f'{prefix}/check.json'}
    if phase == 'initial':
        expected_evidence['provision_evidence'] = f'{prefix}/auth-provision.log'
    elif seed.get('provision_evidence') is not None:
        errors.append('R10 transition check unexpectedly ran source provisioning')
    if any(seed.get(field) != path for field, path in expected_evidence.items()):
        errors.append('R10 managed Hivemind registration evidence paths are missing or invalid')
    try:
        raw_state = seed['state_json'].encode('utf-8')
        state = json.loads(raw_state)
        checked = seed['check_report']
        checked_sources = checked['active']
        if (hashlib.sha256(raw_state).hexdigest() != seed['state_sha256']
                or checked.get('ok') is not True or not isinstance(checked_sources, list)
                or len(checked_sources) != 1 or not isinstance(checked_sources[0], dict)):
            raise ValueError('state or verified source inventory is incomplete')
        row = checked_sources[0]
        registration = state['active']['hivemind']
        if (set(state['active']) != {'hivemind'} or 'hivemind' in state.get('disabled', [])
                or not isinstance(registration, dict)):
            raise ValueError('active Hivemind registration is absent or ambiguous')
        fields = ('pack_id', 'repository', 'revision', 'pack_subpath', 'manifest_sha256',
                  'tree_sha256', 'source_kind', 'pack_root')
        if any(registration.get(field) != row.get(field) for field in fields):
            raise ValueError('pack-sources registration differs from the verified inventory')
        if (row.get('pack_id') != 'hivemind' or row.get('repository') != R10_HIVEMIND_REPOSITORY
                or row.get('revision') != R10_HIVEMIND_REVISION or row.get('source_kind') != 'managed'
                or row.get('pack_subpath') != '.' or not isinstance(row.get('pack_root'), str)
                or not row['pack_root'].replace('\\', '/').endswith('/home/.local/share/astrid/packs/hivemind')
                or not isinstance(seed.get('run_root'), str) or not seed['run_root'].startswith('/')
                or row.get('pack_root') != str(Path(seed['run_root']) / seed['pack_root'])
                or row.get('manifest_sha256') != seed.get('manifest_sha256')
                or row.get('tree_sha256') != seed.get('tree_sha256')):
            raise ValueError('verified source inventory differs from the recorded R10 pin')
        inventory_payload = [{field: row[field] for field in (
            'pack_id', 'pack_root', 'repository', 'revision', 'pack_subpath',
            'manifest_sha256', 'tree_sha256', 'source_kind')}]
        inventory_identity = hashlib.sha256(json.dumps(
            inventory_payload, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        if (checked.get('source_inventory_identity') != seed.get('source_inventory_identity')
                or inventory_identity != seed.get('source_inventory_identity')
                or not isinstance(seed.get('source_inventory_identity'), str)
                or not DIGEST.fullmatch(seed['source_inventory_identity'])):
            raise ValueError('verified source inventory identity is missing or malformed')
    except (KeyError, TypeError, ValueError, UnicodeDecodeError) as exc:
        errors.append(f'R10 managed Hivemind receipt does not bind source evidence: {exc}')
    for field in ('state_sha256', 'manifest_sha256', 'tree_sha256', 'source_inventory_identity'):
        if not isinstance(seed.get(field), str) or not DIGEST.fullmatch(seed[field]):
            errors.append(f'R10 managed Hivemind {field} is missing or malformed')
    return errors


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
        if admitted['release'] == 10:
            if (admitted.get('app') != R10_APP_SHA or admitted.get('agent') != R10_AGENT_SHA
                    or admitted.get('runtime') != R10_RUNTIME_SHA
                    or admitted.get('manifest_sha256') != R10_MANIFEST_SHA256):
                raise ValueError('served R10 bytes or tuple differ from the verified release source')
            seed_rows = {
                'initial': ('hivemind_seed', 'hivemind_seed'),
                'after-rollback': ('hivemind_seed_after_rollback', 'hivemind_seed_after_rollback'),
                'after-reupdate': ('hivemind_seed_after_reupdate', 'hivemind_seed_after_reupdate'),
            }
            baseline_seed = admission.get('hivemind_seed')
            stable_fields = ('active', 'pack_id', 'repository', 'revision', 'checkout_sha',
                             'checkout_clean', 'source_kind', 'pack_root', 'state_sha256',
                             'state_json', 'manifest_sha256', 'tree_sha256', 'source_inventory_identity')
            for phase, (admission_key, served_key) in seed_rows.items():
                seed = admission.get(admission_key)
                if served_input.get(served_key) != seed:
                    raise ValueError(f'R10 Hivemind {phase} identity differs between served and admission evidence')
                errors.extend(r10_hivemind_seed_errors(seed, phase=phase))
                if phase != 'initial' and any(
                        not isinstance(baseline_seed, dict) or baseline_seed.get(field) != seed.get(field)
                        for field in stable_fields):
                    errors.append(f'R10 managed Hivemind identity changed after {phase}')
        elif any(admission.get(key) is not None or served_input.get(key) is not None for key in (
                'hivemind_seed', 'hivemind_seed_after_rollback', 'hivemind_seed_after_reupdate')):
            raise ValueError('managed Hivemind seed evidence is only valid for the R10 served release')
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
