import json
import hashlib
import os
import shutil
from contextlib import nullcontext

import pytest

from scripts import journey_r16_attempt as attempt
from scripts.journey_r16_receipts import STAGES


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
    (app / 'public/install-manifest.json').write_text('{"release":16}')
    (app / 'dist/build.json').write_text('{"app":"candidate-app"}')
    root = tmp_path / 'run'
    ev = tmp_path / 'evidence'
    candidate = {'app': 'candidate-app', 'agent': 'candidate-agent', 'runtime': 'candidate-runtime', 'manifest_sha256': 'digest'}
    monkeypatch.setattr(attempt.journey, 'run_scope', lambda *args: None)
    monkeypatch.setattr(attempt.journey, 'isolated_environment', lambda *args: nullcontext())
    monkeypatch.setattr(attempt.journey, 'runner_identity', lambda: {})
    monkeypatch.setattr(attempt.journey, 'assert_runner_identity', lambda *args: None)
    monkeypatch.setattr(attempt.journey, 'assert_host_available', lambda *args: None)
    monkeypatch.setattr(attempt, 'admit_candidate', lambda *args: None)
    monkeypatch.setattr(attempt.hosted, 'page_routes', lambda *args: ({}, {}))
    monkeypatch.setattr(attempt.hosted, 'release_routes', lambda *args: {})
    monkeypatch.setattr(attempt.hosted, 'Intercept', lambda *args, **kwargs: nullcontext())
    (tmp_path / 'r15/public').mkdir(parents=True)
    (tmp_path / 'r15/public/install-manifest.json').write_text('{}')
    monkeypatch.setattr(attempt.live, 'install_release15', lambda **kwargs: {'ok': True})
    monkeypatch.setattr(attempt.gates, 'admission', lambda x: [])
    monkeypatch.setattr(attempt, 'media_files', lambda *args: None)
    def fixture(**kwargs):
        if fail == 'fixture':
            raise RuntimeError('save failed')
        return {'revision': 'r1'}
    monkeypatch.setattr(attempt.live, 'fixture_release15', fixture)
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
    installed_hash = hashlib.sha256(b'{\n  "release": 16\n}\n').hexdigest()
    old = {'tuple': {'release': 15, 'agent': attempt.R15['agent'], 'runtime': attempt.R15['runtime']},
           'manifest_sha256': hashlib.sha256(b'{}\n').hexdigest(), 'health': {'status': 'ok', 'identity': {'release': 15}}}
    new = {'tuple': {'release': 16, 'agent': 'candidate-agent', 'runtime': 'candidate-runtime'}, 'manifest_sha256': installed_hash, 'health': {'identity': {'release': 16}}}
    monkeypatch.setattr(attempt, 'observe', lambda *args: old if not (ev / 'update.json').exists() else new)
    monkeypatch.setattr(attempt.journey, 'runtime_processes', lambda *args: [])
    return dict(candidate=candidate, app=app, r15_app=tmp_path / 'r15', agent=tmp_path / 'agent', run_root=root, evidence=ev)


def test_partial_attempt_runs_update_and_fails_closed(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch)
    report = attempt.collect(**args)
    assert report['status'] == 'failed'
    assert [report['stages'][s] for s in ('admission', 'fixture', 'update')] == ['pass'] * 3
    assert report['post_update_identity'] == 'pass'
    assert report['stages']['before_projection'] == 'pass'
    assert report['stages']['candidate_save'] == report['stages']['candidate_projection'] == 'pass'
    assert all(report['stages'][s] == 'not-run' for s in STAGES if s not in ('admission', 'fixture', 'before_projection', 'update', 'candidate_save', 'candidate_projection'))
    assert report['cleanup'] == 'pass'
    assert json.loads((args['evidence'] / 'report.json').read_text()) == report
    assert (args['evidence'] / 'update.json').exists()
    staged = json.loads((args['run_root'] / 'evidence-upload/after-cleanup/journey-result.json').read_text())
    assert staged['status'] == 'fail'
    assert staged['error'] == report['failure']
    assert staged['r16_partial_report'] == report


def test_failure_names_stage_and_does_not_run_later_steps(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch, fail='fixture')
    monkeypatch.setattr(attempt.hosted, 'run_hosted_update', lambda **kw: pytest.fail('must not update'))
    report = attempt.collect(**args)
    assert report['stages']['fixture'] == 'failed'
    assert report['failure'].startswith('fixture:')
    staged = json.loads((args['run_root'] / 'evidence-upload/after-cleanup/journey-result.json').read_text())
    assert staged['status'] == 'fail' and staged['error'] == report['failure']
    assert report['stages']['update'] == 'not-run'
    assert report['cleanup'] == 'pass'


def test_wrong_candidate_identity_fails_after_update(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch)
    original = attempt.observe
    monkeypatch.setattr(attempt, 'observe', lambda *values: {'tuple': {'release': 15, 'agent': 'wrong', 'runtime': 'wrong'}, 'manifest_sha256': 'wrong', 'health': {'identity': {'release': 15}}} if (args['evidence'] / 'update.json').exists() else original(*values))
    report = attempt.collect(**args)
    assert report['stages']['update'] == 'pass'
    assert report['post_update_identity'] == 'failed'
    assert report['failure'].startswith('post_update_identity:')
    assert report['cleanup'] == 'pass'


def test_projection_failure_names_stage_and_prevents_update(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch)
    def fail(**kwargs):
        raise FileNotFoundError('node')
    monkeypatch.setattr(attempt, 'capture_projection', fail)
    monkeypatch.setattr(attempt.hosted, 'run_hosted_update', lambda **kwargs: pytest.fail('must not update'))
    report = attempt.collect(**args)
    assert report['stages']['before_projection'] == 'failed'
    assert report['failure'].startswith('before_projection:')
    assert report['stages']['update'] == 'not-run'


def test_candidate_projection_mismatch_fails_closed(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch)
    monkeypatch.setattr(attempt, 'expected_move', lambda *args, **kwargs: {'state': 'different'})
    report = attempt.collect(**args)
    assert report['stages']['candidate_save'] == 'pass'
    assert report['stages']['candidate_projection'] == 'failed'
    assert report['failure'].startswith('candidate_projection:')
    assert report['stages']['baseline'] == 'not-run'
    assert json.loads((args['evidence'] / 'candidate_projection/comparison.json').read_text())['differences']


def test_changed_installed_manifest_fails_after_update(tmp_path, monkeypatch):
    args = setup_attempt(tmp_path, monkeypatch)
    original = attempt.observe
    monkeypatch.setattr(attempt, 'observe', lambda *values: {
        'tuple': {'release': 16, 'agent': 'candidate-agent', 'runtime': 'candidate-runtime'},
        'manifest_sha256': hashlib.sha256(b'changed').hexdigest(),
        'health': {'identity': {'release': 16}}} if (args['evidence'] / 'update.json').exists() else original(*values))
    report = attempt.collect(**args)
    assert report['stages']['update'] == 'pass'
    assert report['post_update_identity'] == 'failed'
