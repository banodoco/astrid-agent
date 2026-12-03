import copy
import hashlib
import json

import pytest

from scripts.journey_update_receipts import STAGES, receipt_errors
from tests.journey_update_fixtures import SERVED
from tests.test_journey_update_receipts import evidence, failed_attempt_evidence, projection_evidence, reupdate_evidence


def complete_receipt():
    manifest = json.dumps({'release': 21, 'agent': {'sha': SERVED['agent']}, 'runtime': {'sha': SERVED['runtime']}})
    admitted = {**SERVED, 'release': 21, 'manifest_sha256': hashlib.sha256(manifest.encode()).hexdigest()}
    failed = failed_attempt_evidence()
    candidate = failed['candidate']
    rollback = evidence()
    rollback['journal']['candidate']['identity'] = {'release': 22}
    for item in (rollback['before'], rollback['after']):
        from scripts.journey_update_start import installed_manifest_bytes
        item['manifest_sha256'] = hashlib.sha256(installed_manifest_bytes(manifest.encode())).hexdigest()
        item['served_app_sha'] = SERVED['app']
    final = reupdate_evidence()
    projections = projection_evidence()
    projections['candidate'].update(candidate)
    projections['saved']['agent_sha'], projections['saved']['app_sha'] = candidate['agent'], candidate['app']
    projections['reupdate']['agent_sha'], projections['reupdate']['app_sha'] = candidate['agent'], candidate['app']
    seed = {'config': {'x': 1}, 'registry': {'x': 1}, 'bundle': {'x': 1}}
    digest = hashlib.sha256(b'{"x":1}').hexdigest()
    rollback['job'].update(format='astrid-update-job/v1', old_identity={'release': 21}, target_release=22)
    journal = rollback['journal']
    journal['log_path'] = rollback['job']['log_path'] = '/program/logs/update.log'
    proof = {'phases': [{**journal, 'step': step} for step in ('switched', 'rollback_selected', 'rolled_back')],
             'witness': 'reject epoch=1 boot=1 pid=42 operation=' + 'a' * 32 + ' step=switched current=new port=17340 errno=ECONNREFUSED\n',
             'installer_log': f'Traceback (most recent call last)\nverify\nVerificationError: expected endpoint: http://127.0.0.1:17340; discovery runtime_instance_id: candidate-instance\nAstrid did NOT update: the new version didn\'t start.\nAstrid went back to Release {21}.',
             'port': 17340}
    def projection(name, revision):
        snap = copy.deepcopy(projections[name])
        snap.update(source_bundle_sha256=digest, excluded_fields=[])
        return {'revision': revision, 'seed': seed, 'snapshot': snap}
    records = {
        'admission': {'manifest': manifest, 'served_app_sha': SERVED['app'], 'installed': admitted},
        'fixture': {'project': 'p', 'timeline': 't', 'media': ['image', 'video', 'audio'], 'revision': 'r1', 'digest': 'd1'},
        'before_projection': projection('before', 'r1'),
        'update': {'record': failed['record'], 'installed': {**failed['staged'], 'served_app_sha': candidate['app']}, 'served_app_sha': candidate['app']},
        'candidate_save': {'project': 'p', 'timeline': 't', 'previous_revision': 'r1', 'revision': 'r2', 'digest': 'd2', 'clip': 'video', 'position': 2, 'runtime': candidate['runtime']},
        'candidate_projection': projection('saved', 'r2'),
        'baseline': {'project_revision': 'r1', 'installed': rollback['before']},
        'failure': {'record': failed['record'], 'staged': {**failed['staged'], 'served_app_sha': candidate['app']}, 'journal': rollback['journal'], 'fault': {'operation_id': 'a' * 32, 'mechanism': 'injected', 'armed': True, 'health_failed': True, 'cleaned': True, 'evidence': 'health log', 'proof': proof}},
        'rollback': {'job': rollback['job'], 'installed': rollback['after'], 'opened_project': 'p', 'opened_revision': 'r2'},
        'rollback_projection': projection('rollback', 'r2'),
        'old_edit': {'project': 'p', 'timeline': 't', 'previous_revision': 'r2', 'revision': 'r3', 'digest': 'd3', 'clip': 'video', 'position': 3, 'runtime': SERVED['runtime']},
        'reupdate': {'record': final['record'], 'installed': final['final'], 'served_app_sha': candidate['app']},
        'final_projection': projection('reupdate', 'r3'),
    }
    return {'format': 'astrid-update-journey/v1', 'candidate': candidate, 'served': {'release': 21, 'app': SERVED['app']},
            'stages': [{'stage': k, **records[k]} for k in STAGES],
            'expected': {'before-update': projections['before']['projection'], 'after-rollback': projections['rollback']['projection'], 'after-re-update': projections['reupdate']['projection']}}


def test_complete_receipt():
    assert receipt_errors(complete_receipt()) == []


def r10_hivemind_seed():
    import json
    from scripts.journey_update_attempt import R10_HIVEMIND_REPOSITORY, R10_HIVEMIND_REVISION
    row = {'pack_id': 'hivemind', 'repository': R10_HIVEMIND_REPOSITORY,
           'revision': R10_HIVEMIND_REVISION, 'pack_subpath': '.',
           'pack_root': '/tmp/run/home/.local/share/astrid/packs/hivemind',
           'manifest_sha256': '2' * 64, 'tree_sha256': '3' * 64, 'source_kind': 'managed'}
    state_json = json.dumps({'version': 1, 'active': {'hivemind': row}, 'cached': {'hivemind': row}, 'disabled': []})
    inventory_identity = hashlib.sha256(json.dumps(
        [row], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    inventory = {'ok': True, 'active': [row], 'disabled': [], 'source_inventory_identity': inventory_identity}
    return {'status': 'verified', 'active': True, 'pack_id': 'hivemind',
            'repository': R10_HIVEMIND_REPOSITORY, 'revision': R10_HIVEMIND_REVISION,
            'checkout_sha': R10_HIVEMIND_REVISION, 'checkout_clean': True,
            'source_kind': 'managed',
            'run_root': '/tmp/run',
            'pack_root': 'home/.local/share/astrid/packs/hivemind',
            'state_json': state_json, 'check_report': inventory,
            'state_evidence': 'r10-hivemind-seed/initial/pack-sources.json',
            'provision_evidence': 'r10-hivemind-seed/initial/auth-provision.log',
            'check_evidence': 'r10-hivemind-seed/initial/check.json',
            'state_sha256': hashlib.sha256(state_json.encode()).hexdigest(),
            'manifest_sha256': row['manifest_sha256'], 'tree_sha256': row['tree_sha256'],
            'source_inventory_identity': inventory_identity}


def r10_complete_receipt():
    from pathlib import Path
    from scripts.journey_update_attempt import R10_APP_SHA, R10_AGENT_SHA, R10_RUNTIME_SHA
    data = complete_receipt()
    stages = {row['stage']: row for row in data['stages']}
    admission = stages['admission']
    admission['manifest'] = (Path(__file__).parent / 'fixtures/release10-install-manifest.json').read_text()
    admission['served_app_sha'] = R10_APP_SHA
    admission['installed'] = {'app': R10_APP_SHA, 'agent': R10_AGENT_SHA, 'runtime': R10_RUNTIME_SHA,
                              'release': 10, 'manifest_sha256': hashlib.sha256(admission['manifest'].encode()).hexdigest()}
    admission['hivemind_seed'] = r10_hivemind_seed()
    data['served'].update(release=10, app=R10_APP_SHA,
                          hivemind_seed=copy.deepcopy(admission['hivemind_seed']))
    data['candidate']['served_release'] = 10
    seed = admission['hivemind_seed']
    for phase in ('after-rollback', 'after-reupdate'):
        transition = copy.deepcopy(seed)
        transition['state_evidence'] = f'r10-hivemind-seed/{phase}/pack-sources.json'
        transition['check_evidence'] = f'r10-hivemind-seed/{phase}/check.json'
        transition['provision_evidence'] = None
        admission[f'hivemind_seed_{phase.replace("-", "_")}'] = transition
        data['served'][f'hivemind_seed_{phase.replace("-", "_")}'] = copy.deepcopy(transition)
    manifest_raw = admission['manifest'].encode()
    manifest = json.loads(manifest_raw)
    from scripts.journey_update_start import installed_manifest_bytes
    installed_hash = hashlib.sha256(installed_manifest_bytes(manifest_raw)).hexdigest()
    for name in ('baseline', 'rollback'):
        installed = stages[name]['installed']
        installed['tuple']['release'] = 10
        installed['tuple']['agent'] = R10_AGENT_SHA
        installed['tuple']['runtime'] = R10_RUNTIME_SHA
        installed['health']['identity']['release'] = 10
        installed['manifest_sha256'] = installed_hash
        installed['served_app_sha'] = R10_APP_SHA
    # The complete receipt uses the same legacy R10 source identity on both sides
    # of rollback while retaining the candidate identity for the candidate snapshots.
    for name in ('before_projection', 'rollback_projection'):
        stages[name]['snapshot']['agent_sha'] = R10_AGENT_SHA
        stages[name]['snapshot']['app_sha'] = R10_APP_SHA
    stages['old_edit']['runtime'] = R10_RUNTIME_SHA
    stages['rollback']['job']['old_identity']['release'] = 10
    stages['failure']['fault']['proof']['installer_log'] = (
        stages['failure']['fault']['proof']['installer_log'].replace('Release 21.', 'Release 10.'))
    return data


def test_r10_complete_receipt_requires_exact_active_hivemind_seed():
    data = r10_complete_receipt()
    assert receipt_errors(data) == []
    data['served']['hivemind_seed']['revision'] = 'f' * 40
    assert any('Hivemind' in error for error in receipt_errors(data))


def test_r10_complete_receipt_checks_seed_survived_rollback_and_reupdate():
    data = r10_complete_receipt()
    assert receipt_errors(data) == []
    data['served']['hivemind_seed_after_rollback']['checkout_sha'] = 'f' * 40
    data['stages'][STAGES.index('admission')]['hivemind_seed_after_rollback']['checkout_sha'] = 'f' * 40
    assert any('identity changed' in error or 'checkout identity' in error
               for error in receipt_errors(data))


def test_r10_complete_receipt_binds_state_digest_to_registration_bytes():
    data = r10_complete_receipt()
    assert receipt_errors(data) == []
    seed = data['stages'][STAGES.index('admission')]['hivemind_seed']
    seed['state_sha256'] = 'f' * 64
    data['served']['hivemind_seed']['state_sha256'] = 'f' * 64
    assert any('does not bind source evidence' in error for error in receipt_errors(data))


def test_r10_complete_receipt_rejects_missing_seed_identity():
    data = r10_complete_receipt()
    del data['stages'][STAGES.index('admission')]['hivemind_seed']
    assert receipt_errors(data)


@pytest.mark.parametrize('stage', STAGES)
def test_missing_or_partial_stage_fails(stage):
    data = complete_receipt()
    index = STAGES.index(stage)
    del data['stages'][index]
    assert receipt_errors(data)
    data = complete_receipt()
    data['stages'][index] = {'stage': stage}
    assert receipt_errors(data)


@pytest.mark.parametrize('stage,key,value', [
    ('admission', 'served_app_sha', '0' * 40), ('fixture', 'media', ['video']),
    ('update', 'served_app_sha', '0' * 40), ('candidate_save', 'runtime', '0' * 40),
    ('baseline', 'project_revision', 'wrong'), ('rollback', 'opened_revision', 'wrong'),
    ('old_edit', 'position', 4), ('reupdate', 'served_app_sha', '0' * 40),
])
def test_mismatched_stage_fails(stage, key, value):
    data = complete_receipt()
    data['stages'][STAGES.index(stage)][key] = value
    assert receipt_errors(data)


def test_unexplained_projection_difference_fails():
    data = complete_receipt()
    data['stages'][STAGES.index('rollback_projection')]['snapshot']['projection']['clips'][0]['at'] = 9
    assert receipt_errors(data)


def test_forced_failure_and_projection_provenance_required():
    data = complete_receipt()
    data['stages'][STAGES.index('failure')]['fault']['cleaned'] = False
    assert receipt_errors(data)
    data = complete_receipt()
    data['stages'][STAGES.index('final_projection')]['seed']['bundle'] = {'changed': True}
    assert receipt_errors(data)


def test_candidate_save_and_forced_rollback_share_one_update():
    data = complete_receipt()
    data['stages'][STAGES.index('update')]['record'] = copy.deepcopy(data['stages'][STAGES.index('update')]['record'])
    data['stages'][STAGES.index('update')]['record']['request']['operation_id'] = '1' * 32
    assert receipt_errors(data)


def test_malformed_projection_seed_fails_closed():
    data = complete_receipt()
    data['stages'][STAGES.index('final_projection')]['seed'] = {}
    assert receipt_errors(data)


def test_receipt_binds_selected_release_for_another_upgrade():
    data = complete_receipt()
    # Rebuild the candidate and served manifest hashes after changing releases.
    candidate = data['candidate']
    candidate['served_release'], candidate['release'] = 31, 32
    candidate_manifest = json.loads(candidate['manifest'])
    candidate_manifest['release'] = 32
    candidate['manifest'] = json.dumps(candidate_manifest)
    candidate['manifest_sha256'] = hashlib.sha256(candidate['manifest'].encode()).hexdigest()
    data['served']['release'] = 31
    stages = {row['stage']: row for row in data['stages']}
    admission = stages['admission']
    manifest = json.loads(admission['manifest'])
    manifest['release'] = 31
    admission['manifest'] = json.dumps(manifest)
    admission['installed']['release'] = 31
    admission['installed']['manifest_sha256'] = hashlib.sha256(admission['manifest'].encode()).hexdigest()
    from scripts.journey_update_start import installed_manifest_bytes
    old_hash = hashlib.sha256(installed_manifest_bytes(admission['manifest'].encode())).hexdigest()
    new_hash = hashlib.sha256(installed_manifest_bytes(candidate['manifest'].encode())).hexdigest()
    for observation in (stages['baseline']['installed'], stages['rollback']['installed']):
        observation['tuple']['release'] = observation['health']['identity']['release'] = 31
        observation['manifest_sha256'] = old_hash
    for stage, key in (('update', 'installed'), ('failure', 'staged'), ('reupdate', 'installed')):
        observation = stages[stage][key]
        observation['tuple']['release'] = observation['health']['identity']['release'] = 32
        observation['manifest_sha256'] = new_hash
    stages['failure']['journal']['candidate']['identity']['release'] = 32
    job = stages['rollback']['job']
    job['old_identity']['release'], job['target_release'] = 31, 32
    proof = stages['failure']['fault']['proof']
    proof['installer_log'] = proof['installer_log'].replace(f'Release {21}.', f'Release {31}.')
    assert receipt_errors(data) == []
    data['served']['release'] = 30
    assert receipt_errors(data)
