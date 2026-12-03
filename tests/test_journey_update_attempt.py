import json
import hashlib
import os
import shutil
from contextlib import nullcontext
from pathlib import Path

import pytest

from scripts import journey_update_attempt as attempt
from scripts.journey_update_receipts import STAGES
from tests.journey_update_fixtures import SERVED


def test_media_generator_needs_provisioned_ffmpeg_and_creates_all_media(tmp_path, monkeypatch):
    ffmpeg = shutil.which('ffmpeg')
    assert ffmpeg, 'offline test requires ffmpeg to exercise the real fixture generator'
    monkeypatch.setenv('PATH', str(tmp_path / 'empty'))
    with pytest.raises(FileNotFoundError, match='ffmpeg'):
        attempt.media_files(tmp_path / 'missing')
    monkeypatch.setenv('PATH', os.path.dirname(ffmpeg))
    attempt.media_files(tmp_path / 'media')
    for name in ('image.png', 'video.mkv', 'audio.wav'):
        assert (tmp_path / 'media' / name).stat().st_size > 0


def setup_attempt(tmp_path, monkeypatch, fail=None):
    app = tmp_path / 'app'
    (app / 'public').mkdir(parents=True)
    (app / 'dist').mkdir()
    (app / 'public/install-manifest.json').write_text('{"release":22}')
    (app / 'dist/build.json').write_text('{"app":"candidate-app"}')
    root = tmp_path / 'run'
    ev = tmp_path / 'evidence'
    candidate = {'app': 'candidate-app', 'agent': 'candidate-agent', 'runtime': 'candidate-runtime', 'manifest_sha256': 'digest'}
    monkeypatch.setattr(attempt.journey, 'run_scope', lambda *args: None)
    monkeypatch.setattr(attempt.journey, 'isolated_environment', lambda *args: nullcontext())
    monkeypatch.setattr(attempt.journey, 'runner_identity', lambda: {})
    monkeypatch.setattr(attempt.journey, 'assert_runner_identity', lambda *args: None)
    monkeypatch.setattr(attempt.journey, 'assert_host_available', lambda *args: None)
    monkeypatch.setattr(attempt.journey, 'release1_manager_prerequisite', lambda *args: {'outcome': 'pass'})
    monkeypatch.setattr(attempt, 'admit_candidate', lambda *args, **kwargs: None)
    monkeypatch.setattr(attempt.hosted, 'page_routes', lambda *args: ({}, {}))
    monkeypatch.setattr(attempt.hosted, 'release_routes', lambda *args: {})
    monkeypatch.setattr(attempt.hosted, 'Intercept', lambda *args, **kwargs: nullcontext())
    (tmp_path / 'old/public').mkdir(parents=True)
    (tmp_path / 'old/public/install-manifest.json').write_text('{}')
    monkeypatch.setattr(attempt.live, 'install_served', lambda **kwargs: {'ok': True, 'installed': {'release': 21, **SERVED}})
    monkeypatch.setattr(attempt.gates, 'admission', lambda x: [])
    monkeypatch.setattr(attempt, 'assert_fixture_and_tool_isolation', lambda *args: None)
    def fixture(**kwargs):
        if fail == 'fixture':
            raise RuntimeError('save failed')
        return {'revision': 'r1'}
    monkeypatch.setattr(attempt.live, 'fixture_served', fixture)
    monkeypatch.setattr(attempt.gates, 'fixture', lambda x: [])
    def projection(**kwargs):
        kwargs['evidence'].mkdir(parents=True, exist_ok=True)
        return {'snapshot': {'projection': {'state': kwargs['position']}}}
    monkeypatch.setattr(attempt, 'capture_projection', projection)
    monkeypatch.setattr(attempt, 'move_video', lambda *args, **kwargs: {'head_revision_id': 'r2', 'head_content_digest': 'd2'})
    monkeypatch.setattr(attempt, 'expected_move', lambda *args, **kwargs: {'state': 2})
    monkeypatch.setattr(attempt.journey, 'installation', lambda *args: (None, None, {'python': 'python'}))
    monkeypatch.setattr(attempt.hosted, 'run_hosted_update', lambda **kwargs: {'request': {'status': 202}})
    monkeypatch.setattr(attempt.journey, 'wait_ready', lambda *args: None)
    installed_hash = hashlib.sha256(b'{\n  "release": 22\n}\n').hexdigest()
    old = {'tuple': {'release': 21, 'agent': SERVED['agent'], 'runtime': SERVED['runtime']},
           'manifest_sha256': hashlib.sha256(b'{}\n').hexdigest(), 'health': {'status': 'ok', 'identity': {'release': 21}}}
    new = {'tuple': {'release': 22, 'agent': 'candidate-agent', 'runtime': 'candidate-runtime'}, 'manifest_sha256': installed_hash, 'health': {'identity': {'release': 22}}}
    monkeypatch.setattr(attempt, 'observe', lambda *args: old if not (ev / 'update.json').exists() else new)
    monkeypatch.setattr(attempt.journey, 'runtime_processes', lambda *args: [])
    return dict(candidate=candidate, app=app, served_app=tmp_path / 'old', agent=tmp_path / 'agent', run_root=root, evidence=ev, media=tmp_path / 'media', served_release=21, served_app_sha=SERVED['app'])


def test_fixture_failure_stops_before_fault(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch, fail='fixture')
    monkeypatch.setattr(attempt, 'forced_cycle', lambda **kw: pytest.fail('must not update'))
    report = attempt.collect(**args)
    assert report['stages']['fixture'] == 'failed'
    assert report['failure'].startswith('fixture:')
    assert report['stages']['failure'] == 'not-run'
    assert report['cleanup'] == 'pass'


def test_r10_collects_verified_managed_hivemind_registration(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch, fail='fixture')
    args['served_release'] = 10
    from scripts.journey_update_attempt import R10_APP_SHA, R10_AGENT_SHA, R10_RUNTIME_SHA, R10_MANIFEST_SHA256
    from scripts.journey_update_start import installed_manifest_bytes
    args['served_app_sha'] = R10_APP_SHA
    manifest_raw = (Path(__file__).parent / 'fixtures/release10-install-manifest.json').read_bytes()
    selected_root = tmp_path / 'selected-r10'
    selected_root.mkdir()
    (selected_root / 'manifest.json').write_bytes(installed_manifest_bytes(manifest_raw))
    monkeypatch.setattr(attempt.journey, 'installation',
                        lambda root, data: (None, data, {'root': str(selected_root), 'python': 'python', 'env': {}}))
    seed = {'status': 'verified', 'active': True, 'pack_id': 'hivemind'}
    monkeypatch.setattr(attempt.live, 'install_served', lambda **kwargs: {
        'ok': True, 'manifest': manifest_raw.decode(),
        'installed': {'app': R10_APP_SHA, 'agent': R10_AGENT_SHA,
                                  'runtime': R10_RUNTIME_SHA, 'release': 10,
                                  'manifest_sha256': R10_MANIFEST_SHA256}})
    monkeypatch.setattr(attempt, 'provision_r10_hivemind_seed', lambda *args: seed)
    old = {'tuple': {'release': 10, 'agent': SERVED['agent'], 'runtime': SERVED['runtime']},
           'manifest_sha256': hashlib.sha256(b'{}\n').hexdigest(),
           'health': {'status': 'ok', 'identity': {'release': 10}}}
    monkeypatch.setattr(attempt, 'observe', lambda *args: old)

    report = attempt.collect(**args)

    admission = json.loads((args['evidence'] / 'admission.json').read_text())
    assert admission['hivemind_seed'] == seed
    assert report['stages']['admission'] == 'pass'
    assert report['stages']['fixture'] == 'failed'


def test_r10_hivemind_seed_records_active_pin_and_clean_checkout(tmp_path, monkeypatch):
    run_root = tmp_path / 'run'
    pack_root = run_root / 'home/.local/share/astrid/packs/hivemind'
    pack_root.mkdir(parents=True)
    state_home = run_root / 'home/.local/state'
    state_path = state_home / 'astrid/default/pack-sources.json'
    state_path.parent.mkdir(parents=True)
    from scripts.journey_update_attempt import R10_HIVEMIND_REPOSITORY, R10_HIVEMIND_REVISION
    source = {'pack_id': 'hivemind', 'pack_root': str(pack_root),
              'repository': R10_HIVEMIND_REPOSITORY, 'revision': R10_HIVEMIND_REVISION,
              'pack_subpath': '.', 'source_kind': 'managed',
              'manifest_sha256': 'a' * 64, 'tree_sha256': 'b' * 64}
    inventory_identity = hashlib.sha256(json.dumps(
        [source], sort_keys=True, separators=(',', ':')).encode()).hexdigest()
    state_path.write_text(json.dumps({'version': 1, 'active': {'hivemind': source},
                                      'cached': {'hivemind': source}, 'disabled': []}))
    inventory = {'ok': True, 'active': [source], 'disabled': [],
                 'source_inventory_identity': inventory_identity}
    monkeypatch.setattr(attempt.journey, 'installed_cli',
                        lambda version, argv, evidence, name, **kwargs:
                        json.dumps(inventory))
    provision_calls = []
    def run_provision(argv, log, *, env, timeout):
        provision_calls.append((argv, env, timeout))
        Path(log).write_text('managed Hivemind auth helper resolved\n')
        return ''
    monkeypatch.setattr(attempt.journey, 'run', run_provision)
    class Result:
        def __init__(self, stdout=''):
            self.stdout = stdout
    monkeypatch.setattr(attempt.subprocess, 'run',
                        lambda argv, **kwargs: Result(R10_HIVEMIND_REVISION + '\n' if 'rev-parse' in argv else ''))

    record = attempt.provision_r10_hivemind_seed(
        {'python': 'python', 'env': {'XDG_STATE_HOME': str(state_home)}},
        run_root, tmp_path / 'evidence')

    assert record['active'] is True and record['checkout_clean'] is True
    assert record['checkout_sha'] == R10_HIVEMIND_REVISION
    assert record['pack_root'] == 'home/.local/share/astrid/packs/hivemind'
    assert record['state_sha256'] == hashlib.sha256(state_path.read_bytes()).hexdigest()
    assert (tmp_path / 'evidence/r10-hivemind-seed/initial/pack-sources.json').read_bytes() == state_path.read_bytes()
    assert len(provision_calls) == 1
    assert provision_calls[0][0][0:2] == ['python', '-I']
    assert '_resolve_auth_cli(provision_if_missing=True)' in provision_calls[0][0][3]


def test_projection_failure_does_not_prevent_independent_fault(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch)
    monkeypatch.setattr(attempt, 'capture_projection', lambda **kw: (_ for _ in ()).throw(ValueError('bundle-dropped-on-save')))
    calls = []
    def forced_cycle(**kwargs):
        calls.append(kwargs['before'])
        raise RuntimeError('no worker witness')
    monkeypatch.setattr(attempt, 'forced_cycle', forced_cycle)
    report = attempt.collect(**args)
    assert calls == [None]
    assert report['stages']['before_projection'] == report['stages']['failure'] == 'failed'
    assert 'bundle-dropped-on-save' in report['failures']['before_projection']
    assert 'no worker witness' in report['failures']['failure']
    assert report['status'] == 'failed' and report['cleanup'] == 'pass'
    staged = json.loads((args['run_root'] / 'evidence-upload/after-cleanup/journey-result.json').read_text())
    assert staged['status'] == 'fail'


def test_fault_failure_prevents_normal_reupdate(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch)
    monkeypatch.setattr(attempt, 'forced_cycle', lambda **kw: (_ for _ in ()).throw(RuntimeError('missing witness')))
    monkeypatch.setattr(attempt.hosted, 'run_hosted_update', lambda **kw: pytest.fail('must not re-update'))
    report = attempt.collect(**args)
    assert report['stages']['failure'] == 'failed'
    assert report['stages']['reupdate'] == 'not-run'
    assert 'missing witness' in report['failure']


def test_wrong_baseline_identity_stops_before_fault(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch)
    monkeypatch.setattr(attempt, 'observe', lambda *args: {'tuple': {}, 'manifest_sha256': 'wrong', 'health': {}})
    monkeypatch.setattr(attempt, 'forced_cycle', lambda **kw: pytest.fail('must not update'))
    report = attempt.collect(**args)
    assert report['stages']['before_projection'] == 'failed'
    assert 'not the admitted healthy served release' in report['failure']
    assert report['stages']['failure'] == 'not-run'


def test_normal_reupdate_runs_after_forced_cycle_and_remains_fail_closed_without_receipt(tmp_path, monkeypatch):
    from scripts import journey_update_receipts
    args = setup_attempt(tmp_path, monkeypatch)
    order = []
    def forced_cycle(**kwargs):
        order.append('forced-and-restored')
        for stage in ('candidate_save', 'candidate_projection', 'failure', 'rollback', 'rollback_projection', 'old_edit'):
            kwargs['report']['stages'][stage] = 'pass'
        folder = kwargs['evidence'] / 'candidate_projection'
        folder.mkdir()
        (folder / 'snapshot.json').write_text(json.dumps({'projection': {'state': 2}}))
        return {'record': {'request': {'operation_id': 'first'}}, 'old_fixture': {'revision': 'r3'}}
    def update(**kwargs):
        order.append('normal-reupdate')
        return {'request': {'operation_id': 'second'}}
    monkeypatch.setattr(attempt, 'forced_cycle', forced_cycle)
    monkeypatch.setattr(attempt, 'assemble_receipt', lambda **kwargs: [])
    monkeypatch.setattr(attempt, 'lifecycle_observation', lambda **kwargs: (_ for _ in ()).throw(ValueError('missing lifecycle provenance')))
    monkeypatch.setattr(attempt.hosted, 'run_hosted_update', update)
    monkeypatch.setattr(journey_update_receipts, 'hosted_reupdate_errors', lambda *args: [])
    monkeypatch.setattr(attempt, 'expected_move', lambda *args, **kwargs: {'state': 3})
    report = attempt.collect(**args)
    assert order == ['forced-and-restored', 'normal-reupdate']
    assert report['stages']['reupdate'] == report['stages']['final_projection'] == 'pass'
    assert report['status'] == 'failed' and 'missing lifecycle provenance' in report['failure']
    assert report['receipt_validation'] == 'pass'


def test_complete_receipt_and_lifecycle_boundary_are_required_for_pass(tmp_path, monkeypatch):
    from scripts import journey_update_receipts
    from tests.test_journey_update_complete_receipt import complete_receipt
    args = setup_attempt(tmp_path, monkeypatch)
    receipt = complete_receipt()
    candidate = {**receipt['candidate'], 'pinokio': '8' * 40}
    args['candidate'] = candidate
    (args['app'] / 'public/install-manifest.json').write_text(candidate['manifest'])
    (args['app'] / 'dist/build.json').write_text(json.dumps({'app': candidate['app']}))
    def forced_cycle(**kwargs):
        for stage in ('candidate_save', 'candidate_projection', 'failure', 'rollback', 'rollback_projection', 'old_edit'):
            kwargs['report']['stages'][stage] = 'pass'
        folder = kwargs['evidence'] / 'candidate_projection'
        folder.mkdir()
        (folder / 'snapshot.json').write_text(json.dumps({'projection': {'state': 2}}))
        return {'record': {'request': {'operation_id': 'first'}}, 'old_fixture': {'revision': 'r3'}}
    def assemble_receipt(**kwargs):
        (kwargs['evidence'] / 'complete-receipt.json').write_text(json.dumps(receipt))
        return []
    def boundary(**kwargs):
        return {'runner_image': 'ubuntu-24.04', 'shell': 'sh', 'os_build': 'Linux-test',
                'runner_provenance': {'RUNNER_OS': 'Linux', 'ImageOS': 'ubuntu24', 'ImageVersion': 'test'},
                'source_override_test_mode': False,
                'candidate_checkouts': {name: {'sha': candidate[name]} for name in ('app', 'agent', 'runtime', 'pinokio')},
                'sources': {name: {'sha': candidate[name]} for name in ('app', 'agent', 'runtime')},
                'installed_tuple': {name: candidate[name] for name in ('app', 'agent', 'runtime')},
                'import_origins': {'astrid': '/installed'},
                'service_manager_prerequisite': {'required': True, 'outcome': 'pass', 'version': 'systemd 255', 'foreground_fallback': False},
                'service_manager': {'manager': 'systemd-user', 'foreground_fallback': False}}
    monkeypatch.setattr(attempt, 'forced_cycle', forced_cycle)
    monkeypatch.setattr(attempt, 'assemble_receipt', assemble_receipt)
    monkeypatch.setattr(attempt, 'lifecycle_observation', boundary)
    monkeypatch.setattr(journey_update_receipts, 'hosted_reupdate_errors', lambda *args: [])
    monkeypatch.setattr(attempt, 'expected_move', lambda *args, **kwargs: {'state': 3})
    report = attempt.collect(**args)
    assert report['status'] == 'pass' and report['cleanup'] == 'pass'
    saved = json.loads((args['run_root'] / 'evidence-upload/after-cleanup/journey-result.json').read_text())
    assert saved['status'] == 'pass' and saved['update_receipt'] == receipt


@pytest.mark.parametrize(('missing_witness', 'missed_window', 'projection_failure', 'rollback_failure'),
                         [(False, False, False, False), (True, False, False, False),
                          (False, True, False, False), (False, False, True, False), (False, False, False, True)])
def test_forced_cycle_saves_before_product_rollback_then_edits_old(tmp_path, monkeypatch, missing_witness, missed_window, projection_failure, rollback_failure):
    from tests.test_journey_update_receipts import evidence, failed_attempt_evidence
    old, failed = evidence(), failed_attempt_evidence()
    candidate = failed['candidate']
    journal = old['journal']
    journal['candidate']['identity'] = {'release': 22}
    journal['log_path'] = old['job']['log_path'] = '/program/logs/update.log'
    journal['old']['python'] = 'old-python'
    old['job']['old_version'] = dict(journal['old'])
    old['job'].update(format='astrid-update-job/v1', old_identity={'release': 21}, target_release=22)
    root, data, ev, app, old_app = (tmp_path / key for key in ('root', 'data', 'evidence', 'app', 'old'))
    for path in (root, data, ev, app / 'dist', old_app / 'dist', old_app / 'public'):
        path.mkdir(parents=True)
    (old_app / 'public/install-manifest.json').write_text('{}')
    op = old['job']['operation_id']
    before_journal = {**journal, 'step': 'switched'}
    (root / 'update-transaction.json').write_text(json.dumps(before_journal))
    (root / 'install.json').write_text(json.dumps({'update_job': old['job']}))
    order = []
    installed = {'candidate': True}
    def installation(*args):
        return None, None, {'python': 'candidate-python'} if installed['candidate'] else journal['old']
    monkeypatch.setattr(attempt.journey, 'installation', installation)
    monkeypatch.setattr(attempt.journey, 'wait_ready', lambda *args: None)
    monkeypatch.setattr(attempt, 'observe', lambda *args: (
        {**failed['staged'], 'health': {'status': 'starting'}} if missed_window else failed['staged']
    ) if installed['candidate'] else old['after'])
    def move(version, data, evidence, fixture, *, start_seconds, key):
        order.append(('move', start_seconds, installed['candidate']))
        return {'head_revision_id': 'r2' if start_seconds == 2 else 'r3', 'head_content_digest': 'digest',
                'parent_clips': []}
    monkeypatch.setattr(attempt, 'move_video', move)
    def projection(**kwargs):
        order.append(('projection', kwargs['position'], installed['candidate']))
        kwargs['evidence'].mkdir(parents=True, exist_ok=True)
        if projection_failure and installed['candidate']:
            raise ValueError('candidate projection failed')
        if rollback_failure and not installed['candidate']:
            raise ValueError('SERVED projection failed')
        return {'snapshot': {'projection': {'state': kwargs['position']}}}
    monkeypatch.setattr(attempt, 'capture_projection', projection)
    monkeypatch.setattr(attempt, 'expected_move', lambda *args, **kwargs: {'state': 2})
    monkeypatch.setattr(attempt, 'runtime_read', lambda *args: {'head_revision_id': 'r2',
                                                               'head_content_digest': 'digest', 'parent_clips': []})
    monkeypatch.setattr(attempt.hosted, 'page_routes', lambda *args: ({}, {}))
    monkeypatch.setattr(attempt.hosted, 'release_routes', lambda *args: {})
    monkeypatch.setattr(attempt.hosted, 'Intercept', lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(attempt.live, '_get', lambda url: json.dumps({'app': SERVED['app']}).encode() if url.endswith('build.json') else b'{}')
    def run(**kwargs):
        kwargs['fault_dir'].mkdir()
        (kwargs['fault_dir'] / 'fault-plan.json').write_text(json.dumps({'config': {'port': 17340}}))
        kwargs['window']()
        kwargs['window'](final=True)
        installed['candidate'] = False
        (root / 'update-transaction.json').write_text(json.dumps(journal))
        terminal = kwargs['evidence'] / 'worker-terminal'
        terminal.mkdir(parents=True)
        (terminal / 'install.json').write_text(json.dumps({'update_job': old['job']}))
        (terminal / 'update-transaction.json').write_text(json.dumps(journal))
        if not missing_witness:
            (terminal / 'reject.log').write_text(f'reject epoch=1 boot=1 pid=42 operation={op} step=switched current=new port=17340 errno=ECONNREFUSED\n')
        (terminal / 'installer.log').write_text(f'Traceback (most recent call last)\nverify\nVerificationError: expected endpoint: http://127.0.0.1:17340; discovery runtime_instance_id: candidate-instance\nAstrid did NOT update: the new version didn\'t start.\nAstrid went back to Release {21}.')
        phases = kwargs['evidence'] / 'journal-phases'
        phases.mkdir()
        for index, step in enumerate(('switched', 'rollback_selected')):
            (phases / f'{index:05}.json').write_text(json.dumps({**journal, 'step': step}))
        kwargs['after_rollback'](failed['record'])
        return failed['record']
    monkeypatch.setattr(attempt.forced, 'run', run)
    monkeypatch.setattr(attempt, 'manager_unit_config', lambda evidence: tmp_path / 'user-config')
    monkeypatch.setattr(attempt, 'verify_fault_cleanup', lambda *args: order.append(('cleanup', False)))
    fixture = {'project': 'p', 'timeline': 't', 'revision': 'r1', 'ids': {}}
    report = {'stages': {stage: 'not-run' for stage in STAGES}}
    kwargs = dict(root=root, data=data, evidence=ev, fixture=fixture,
                  before={'snapshot': {'projection': {'state': 1}}}, baseline=old['before'], app=app,
                  served_app=old_app, served_identity={**SERVED, 'release': 21}, candidate=candidate, raw=candidate['manifest'].encode(), report=report)
    if missed_window:
        with pytest.raises(ValueError, match='depends on the missed candidate save'):
            attempt.forced_cycle(**kwargs)
        assert report['rollback_verification'] == 'pass'
        assert (ev / 'failure/restored-identity.json').exists()
        assert order == []
        return
    result = attempt.forced_cycle(**kwargs)
    expected = [('move', 2, True), ('projection', 2, True)]
    if not projection_failure:
        expected.append(('projection', 2, False))
    assert order == expected + [('move', 3, False), ('cleanup', False)]
    assert result['old_fixture']['revision'] == 'r3'
    assert all(report['stages'][s] == 'pass' for s in ('candidate_save', 'rollback', 'old_edit'))
    assert report['stages']['candidate_projection'] == ('failed' if projection_failure else 'pass')
    assert report['stages']['rollback_projection'] == ('skipped-dependent' if projection_failure else 'failed' if rollback_failure else 'pass')
    assert report['stages']['failure'] == ('failed' if missing_witness else 'pass')
    assert bool(result['fault_errors']) is missing_witness


def test_cleanup_requires_no_arm_dropin_or_active_worker(tmp_path):
    import subprocess
    fault, evidence = tmp_path / 'fault', tmp_path / 'evidence'
    fault.mkdir()
    evidence.mkdir()
    arm, dropin = fault / 'armed', tmp_path / 'dropin'
    (fault / 'fault-plan.json').write_text(json.dumps({'config': {'armed': str(arm)}, 'dropin': str(dropin)}))
    def systemd(state):
        return lambda argv, **kwargs: subprocess.CompletedProcess(argv, 0, f'LoadState=loaded\nActiveState={state}\n'.encode(), b'')
    attempt.verify_fault_cleanup(fault, 'a' * 32, evidence, run=systemd('inactive'))
    collected = lambda argv, **kwargs: subprocess.CompletedProcess(argv, 1, b'LoadState=not-found\nActiveState=inactive\n', b'')
    attempt.verify_fault_cleanup(fault, 'a' * 32, evidence, run=collected)
    with pytest.raises(ValueError, match='active update worker'):
        attempt.verify_fault_cleanup(fault, 'a' * 32, evidence, run=systemd('active'))
    arm.touch()
    with pytest.raises(ValueError, match='fault arm'):
        attempt.verify_fault_cleanup(fault, 'a' * 32, evidence, run=systemd('inactive'))


def test_manager_dropin_path_must_match_isolated_manager(tmp_path, monkeypatch):
    import subprocess
    config = tmp_path / 'config'
    monkeypatch.setenv('XDG_CONFIG_HOME', str(config))
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, f'XDG_CONFIG_HOME={config}\nSECRET=do-not-copy\n'.encode(), b'')
    assert attempt.manager_unit_config(tmp_path, run=run) == config / 'systemd/user'
    assert b'SECRET' not in (tmp_path / 'manager-config.stdout').read_bytes()
    monkeypatch.setenv('XDG_CONFIG_HOME', str(tmp_path / 'other'))
    with pytest.raises(ValueError, match='not the isolated journey'):
        attempt.manager_unit_config(tmp_path, run=run)


def test_lifecycle_observation_binds_checkouts_and_installed_origins(tmp_path, monkeypatch):
    candidate = {'app': 'a' * 40, 'agent': 'b' * 40, 'runtime': 'c' * 40, 'pinokio': 'd' * 40}
    paths = {'app': tmp_path / 'app', 'agent': tmp_path / 'candidate-agent',
             'runtime': tmp_path / 'runtime', 'pinokio': tmp_path / 'pinokio'}
    names = {str(path): name for name, path in paths.items()}
    monkeypatch.setattr(attempt.journey, 'git_source', lambda path: {'sha': candidate[names[str(path)]]})
    monkeypatch.setattr(attempt.journey, 'installation', lambda *args: (tmp_path / 'version.json', None, {}))
    monkeypatch.setattr(attempt.journey, 'selected_tuple', lambda *args: {'agent': candidate['agent'], 'runtime': candidate['runtime']})
    monkeypatch.setattr(attempt.journey, 'assert_direct_service_ownership', lambda *args: {'manager': 'systemd-user'})
    monkeypatch.setattr(attempt.journey, 'runner_identity', lambda: {'runner_image': 'ubuntu-24.04'})
    verification = tmp_path / 'verify.json'
    verification.write_text(json.dumps({'details': {'origin.imports': {'astrid': '/installed'}}}))
    monkeypatch.setattr(attempt.journey, 'verify', lambda *args: verification)
    kwargs = {'root': tmp_path, 'data': tmp_path, 'evidence': tmp_path, 'app': paths['app'],
              'agent': paths['agent'], 'candidate': candidate,
              'manifest': {'agent': {'sha': candidate['agent']}, 'runtime': {'sha': candidate['runtime']}},
              'prerequisite': {'outcome': 'pass'}}
    result = attempt.lifecycle_observation(**kwargs)
    assert result['candidate_checkouts']['pinokio']['sha'] == candidate['pinokio']
    assert result['import_origins'] == {'astrid': '/installed'}
    verification.write_text('{}')
    with pytest.raises(ValueError, match='import origins'):
        attempt.lifecycle_observation(**kwargs)


def test_assemble_receipt_validates_real_saved_projection_inputs(tmp_path):
    from tests.test_journey_update_complete_receipt import r10_complete_receipt
    receipt = r10_complete_receipt()
    stages = {item['stage']: item for item in receipt['stages']}
    for name in ('before_projection', 'candidate_projection', 'rollback_projection', 'final_projection'):
        folder = tmp_path / name
        folder.mkdir()
        (folder / 'seed.json').write_text(json.dumps(stages[name]['seed']))
        (folder / 'snapshot.json').write_text(json.dumps(stages[name]['snapshot']))
    saved, edited = stages['candidate_save'], stages['old_edit']
    failure, rollback = stages['failure'], stages['rollback']
    proof = failure['fault']['proof']
    state = {'candidate_fixture': {'revision': saved['revision'], 'digest': saved['digest']},
             'old_fixture': {'revision': edited['revision'], 'digest': edited['digest']},
             'restored': rollback['installed'], 'staged': failure['staged'], 'record': failure['record'],
             'journal': failure['journal'], 'job': rollback['job'], **proof}
    candidate = receipt['candidate']
    errors = attempt.assemble_receipt(evidence=tmp_path, admission=stages['admission'], fixture=stages['fixture'],
        baseline=stages['baseline']['installed'], state=state, candidate=candidate,
        raw=candidate['manifest'].encode(), reupdate=stages['reupdate']['record'], final=stages['reupdate']['installed'])
    assert errors == []
    assembled = json.loads((tmp_path / 'complete-receipt.json').read_text())
    assert assembled['stages']
    assert assembled['served']['hivemind_seed'] == stages['admission']['hivemind_seed']


def test_preinstall_checks_both_tools_and_manager_paths_and_records_result(tmp_path, monkeypatch):
    import subprocess
    media = tmp_path / 'media'
    media.mkdir()
    for name in ('image.png', 'video.mkv', 'audio.wav'):
        (media / name).write_bytes(b'fixture')
    monkeypatch.setenv('PATH', '/installer')
    monkeypatch.setattr(attempt.subprocess, 'run', lambda *a, **k: subprocess.CompletedProcess(a, 0, 'PATH=/manager\n', ''))
    monkeypatch.setattr(attempt.shutil, 'which', lambda tool, path: None)
    attempt.assert_fixture_and_tool_isolation(media, tmp_path)
    record = json.loads((tmp_path / 'fixture-preinstall-tools.json').read_text())
    assert record['paths']['manager'] == '/manager'
    assert all(value is None for row in record['resolved'].values() for value in row.values())
    for tool in ('ffmpeg', 'ffprobe'):
        for path in ('/installer', '/manager', '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'):
            monkeypatch.setattr(attempt.shutil, 'which', lambda name, path, target=tool, selected=path: '/host/' + name if name == target and path == selected else None)
            with pytest.raises(ValueError, match='fixture-preinstall: host media tool visible'):
                attempt.assert_fixture_and_tool_isolation(media, tmp_path)
    (media / 'audio.wav').unlink()
    with pytest.raises(ValueError, match='fixture-preinstall: missing or empty media'):
        attempt.assert_fixture_and_tool_isolation(media, tmp_path)


def test_preinstall_failure_prevents_install_and_fixture_uses_prepared_media(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch)
    order = []
    def check(media, evidence):
        order.append(('check', media))
        raise ValueError('fixture-preinstall: ffprobe visible')
    monkeypatch.setattr(attempt, 'assert_fixture_and_tool_isolation', check)
    monkeypatch.setattr(attempt.live, 'install_served', lambda **kw: pytest.fail('installer must not start'))
    report = attempt.collect(**args)
    assert order == [('check', args['media'])]
    assert 'fixture-preinstall' in report['failure']
    monkeypatch.setattr(attempt, 'assert_fixture_and_tool_isolation', lambda media, evidence: order.append(('check', media)))
    monkeypatch.setattr(attempt.live, 'install_served', lambda **kw: order.append(('install', None)) or {'installed': {'release': 21, **SERVED}})
    def fixture(**kw):
        order.append(('fixture', kw['media']))
        raise ValueError('stop after fixture')
    monkeypatch.setattr(attempt.live, 'fixture_served', fixture)
    attempt.collect(**args)
    assert order[-3:] == [('check', args['media']), ('install', None), ('fixture', args['media'])]
