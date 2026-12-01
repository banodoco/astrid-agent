"""Exercise the checked-in SERVED workflow commands up to the network boundary."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import textwrap

from scripts import journey_matrix as matrix
from scripts import pinokio_row_driver

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / '.github/workflows/journey.yml').read_text()


def step(name):
    block = WORKFLOW.split(f'      - name: {name}\n', 1)[1].split('\n      - ', 1)[0]
    return textwrap.dedent(block.split('        run: |\n', 1)[1])


def test_workflow_job_ids_are_admitted_by_script_tables():
    # These are the matrix sources selected in the config program for the two
    # script entry points; also cover the dedicated SERVED driver's shared lookup.
    assert "--job-id '${{ matrix.job_id }}'" in WORKFLOW
    assert '--job-id "$JOB_ID" --os "$JOB_OS"' in WORKFLOW
    direct = (*matrix.RELEASE1_MATRIX, *matrix.RELEASE11_UPDATE_MATRIX,
              *matrix.RELEASE13_UPDATE_MATRIX, *matrix.RELEASE13_KILLED_MATRIX,
              *matrix.FIX17_MATRIX, matrix.FIX17_RELOAD_INFLIGHT_ROW,
              matrix.UPDATE_JOURNEY_ROW)
    for row in direct:
        if row['mode'] == 'direct':
            assert matrix.validate_job(row['job_id'], row['mode']) == row
    for row in matrix.RELEASE1_1_PINOKIO_MATRIX:
        assert pinokio_row_driver.JOB_OS[row['job_id']] == row['os']
    assert matrix.validate_job('direct-windows', 'direct')['os'] == 'windows'


def test_old_workflow_script_steps_reach_network_boundary(tmp_path):
    # Run the workflow's actual shell bodies with the same relative workspace,
    # module invocation, arguments and ordering. Only host probes and the first
    # network intercept are faked; the lookup and candidate checks stay real.
    (tmp_path / 'agent').symlink_to(ROOT, target_is_directory=True)
    for directory in ('app/public', 'served-app/public', 'served-app/dist', 'candidate-agent', 'bin', 'fake'):
        (tmp_path / directory).mkdir(parents=True)
    raw = json.dumps({'release': 32, 'agent': {'sha': 'a' * 40}, 'runtime': {'sha': 'b' * 40}}).encode()
    (tmp_path / 'app/public/install-manifest.json').write_bytes(raw)
    artifacts = {}
    for name in ('public/install', 'public/install.sh', 'public/install.ps1'):
        (tmp_path / 'app' / name).write_bytes(name.encode())
        artifacts[name] = hashlib.sha256(name.encode()).hexdigest()
    subprocess.run(['git', 'init', '-q', 'app'], cwd=tmp_path, check=True)
    subprocess.run(['git', '-C', 'app', '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                    'commit', '--allow-empty', '-qm', 'fixture'], cwd=tmp_path, check=True)
    sha = subprocess.check_output(['git', '-C', 'app', 'rev-parse', 'HEAD'], cwd=tmp_path, text=True).strip()
    candidate = {'app': sha, 'agent': 'a' * 40, 'runtime': 'b' * 40, 'pinokio': 'd' * 40,
                 'manifest_sha256': hashlib.sha256(raw).hexdigest(), 'artifacts': artifacts}
    (tmp_path / 'served-app/public/install-manifest.json').write_text('{}')
    (tmp_path / 'served-app/public/install').write_text('fake installer')
    for name in ('index.html', 'build.json'):
        (tmp_path / 'served-app/dist' / name).write_text('{}')
    sudo = tmp_path / 'bin/sudo'
    sudo.write_text('#!/bin/sh\nif [ "$2" = remove ]; then rm -f "$FAKE_BIN/ffmpeg"; fi\n')
    sudo.chmod(0o755)
    ffmpeg = tmp_path / 'bin/ffmpeg'
    ffmpeg.write_text('#!/bin/sh\nfor last do :; done\nprintf media > "$last"\n')
    ffmpeg.chmod(0o755)
    (tmp_path / 'fake/sitecustomize.py').write_text(textwrap.dedent('''
        from scripts import ci_journey, journey_hosted_update, journey_update_attempt
        import os
        def assert_isolated(media, evidence):
            assert not os.path.exists(os.environ["FAKE_BIN"] + "/ffmpeg")
            assert all((media / name).read_text() == "media" for name in ("image.png", "video.mkv", "audio.wav"))
        journey_update_attempt.assert_fixture_and_tool_isolation = assert_isolated
        ci_journey.assert_runner_identity = lambda *a: None
        ci_journey.assert_host_available = lambda *a, **kw: None
        ci_journey._manager_probe = lambda *a, **kw: 'systemd 255'
        ci_journey.runtime_processes = lambda *a: []
        class StopAtNetwork:
            def __init__(self, *args, **kwargs): pass
            def __enter__(self): raise RuntimeError('OFFLINE_NETWORK_BOUNDARY')
            def __exit__(self, *args): pass
        journey_hosted_update.Intercept = StopAtNetwork
        journey_hosted_update.revert = lambda: []
    '''))
    env = dict(os.environ, RUNNER_TEMP=str(tmp_path), RUN_ROOT=str(tmp_path / 'run'), SERVED_RELEASE='31', SERVED_APP_SHA='c' * 40,
               PYTHONPATH=f'{tmp_path}/fake:{ROOT}', PATH=f'{tmp_path}/bin:{os.environ["PATH"]}',
               FAKE_BIN=str(tmp_path / 'bin'), CANDIDATE=json.dumps(candidate), GITHUB_OUTPUT=str(tmp_path / 'github-output'))
    def run(name):
        return subprocess.run(['bash', '-c', step(name)], cwd=tmp_path, env=env, text=True, capture_output=True)
    (tmp_path / 'candidate.json').write_text(json.dumps(candidate))
    for name in ('Initialize update journey report', 'Prepare fixture media'):
        result = run(name)
        assert result.returncode == 0, result.stdout + result.stderr
    assert WORKFLOW.index('- name: Prepare fixture media') < WORKFLOW.index('- name: Establish isolated Linux user service manager') < WORKFLOW.index('- name: Run hosted update and rollback journey')
    result = run('Run hosted update and rollback journey')
    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads((tmp_path / 'update-attempt/report.json').read_text())
    assert report['failure'] == 'admission: RuntimeError: OFFLINE_NETWORK_BOUNDARY'
    assert report['status'] == 'failed'
    assert all(value != 'pass' for value in report['stages'].values())
    result = run('Clean up worker fault and hosted intercept')
    assert result.returncode == 0, result.stdout + result.stderr


def test_cleanup_attempts_both_and_fails_if_either_fails(tmp_path):
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    calls = tmp_path / 'calls'
    python = bindir / 'python'
    python.write_text('#!/bin/sh\necho "$2" >> "$CALLS"\ncase "$2" in *update_fault) exit 1;; esac\n')
    python.chmod(0o755)
    env = dict(os.environ, PATH=str(bindir), RUNNER_TEMP=str(tmp_path), CALLS=str(calls))
    result = subprocess.run(['/bin/bash', '-e', '-c', step('Clean up worker fault and hosted intercept')],
                            cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert calls.read_text().splitlines() == ['scripts.journey_update_fault', 'scripts.journey_hosted_update']
