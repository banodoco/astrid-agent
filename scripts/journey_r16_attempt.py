"""First hosted R16 attempt. Missing stages remain NOT RUN and the row fails closed."""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path

from . import ci_journey as journey
from . import journey_hosted_update as hosted
from . import journey_r16_gates as gates
from . import journey_r16_live as live
from .journey_r16_receipts import STAGES
from .journey_r16_start import admit_candidate, installed_manifest_bytes
from .journey_r16_staged import _write
from .journey_ur_stack import observe
from . import journey_live_workspace as workspace
from .journey_r16_seed import export_provider_seed
from .journey_r16_projection import project, expected_move, differences
from .journey_r16_fixture import move_video
from .journey_r16_start import R15
from .journey_r16_fault import unwind_on_sigterm


def capture_projection(*, data, fixture, app, identity, snapshot, position, evidence):
    evidence.mkdir(parents=True, exist_ok=True)
    tool = Path(__file__).resolve().parents[1] / 'tests/editing_conformance/app_open/project-snapshot.mts'
    tsx = app / 'node_modules/.bin/tsx'
    if not tool.is_file() or not (tool.parent / 'node-guard.cjs').is_file():
        raise ValueError('row 4 projection tool is missing')
    if not app.is_dir() or not tsx.is_file() or not (app / 'tsconfig.json').is_file():
        raise ValueError('App checkout or npm ci dependencies missing')
    node = subprocess.run(['node', '--version'], check=True, capture_output=True, text=True).stdout.strip()
    if node != 'v20.19.4':
        raise ValueError('projection requires Node 20.19.4')
    sha = subprocess.run(['git', '-C', str(app), 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
    if sha != identity['app']:
        raise ValueError('projection App checkout identity mismatch')
    discovery = journey.read_json(data / 'runtime/discovery.json')
    client = workspace.LiveWorkspace(discovery['endpoint'], workspace.credential_token(Path(discovery['credential_file'])))
    seed = evidence / 'seed.json'
    captured = export_provider_seed(client, fixture['ids']['project'], fixture['ids']['timeline'], seed)
    if captured['revision_id'] != fixture['revision']:
        raise ValueError('projection seed revision differs from saved fixture')
    _write(evidence / 'capture.json', captured)
    result = project([str(tsx), str(tool)], snapshot=snapshot, seed=seed, agent_sha=identity['agent'],
                     app_sha=identity['app'], edited_clip_id='video', edited_start_seconds=position,
                     output=evidence / 'snapshot.json', app=app)
    return {'capture': captured, 'snapshot': result}


def media_files(path):
    path.mkdir(parents=True, exist_ok=True)
    commands = [
        ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=red:s=16x16', '-frames:v', '1', '-threads', '1', '-y', str(path / 'image.png')],
        ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=c=blue:s=16x16:r=30:d=1', '-c:v', 'ffv1', '-threads', '1', '-fflags', '+bitexact', '-flags:v', '+bitexact', '-map_metadata', '-1', '-y', str(path / 'video.mkv')],
        ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'anullsrc=r=8000:cl=mono', '-t', '1', '-c:a', 'pcm_s16le', '-map_metadata', '-1', '-y', str(path / 'audio.wav')],
    ]
    for command in commands:
        subprocess.run(command, check=True, capture_output=True, timeout=120)


def collect(*, candidate, app, r15_app, agent, run_root, evidence):
    """Capture early stages in execution order; never interpret a partial run as a pass."""
    report = {'status': 'failed', 'stages': {name: 'not-run' for name in STAGES},
              'post_update_identity': 'not-run', 'failure': None, 'cleanup': 'not-run'}
    evidence.mkdir(parents=True, exist_ok=True)
    _write(evidence / 'report.json', report)
    stage = 'setup'
    root, data = run_root / 'program', run_root / 'data'
    try:
        journey.run_scope(run_root, root, data, 'fresh-install')
        with journey.isolated_environment(run_root, root, data):
            try:
                journey.assert_runner_identity(journey.runner_identity())
                journey.assert_host_available('fresh-install', root, data)
                raw = (app / 'public/install-manifest.json').read_bytes()
                manifest = json.loads(raw)
                admit_candidate(manifest, candidate, raw)
                stage = 'admission'
                routes, types = hosted.page_routes(r15_app / 'dist')
                routes.update(hosted.release_routes(r15_app, (r15_app / 'public/install-manifest.json').read_bytes()))
                with hosted.Intercept(routes, python=sys.executable, types=types):
                    admission = live.install_release15(app=r15_app, root=root, data=data,
                                                       evidence=evidence / stage, origin=hosted.ORIGIN, agent=agent)
                errors = gates.admission({'stages': [{'stage': stage, **admission}]})
                if errors:
                    raise ValueError('; '.join(errors))
                _write(evidence / 'admission.json', admission)
                report['stages'][stage] = 'pass'
                _write(evidence / 'report.json', report)
                stage = 'fixture'
                media_files(run_root / 'media')
                fixture = live.fixture_release15(root=root, data=data, evidence=evidence / stage, media=run_root / 'media')
                errors = gates.fixture({'stages': [{'stage': stage, **fixture}]})
                if errors:
                    raise ValueError('; '.join(errors))
                _write(evidence / 'fixture.json', fixture)
                report['stages'][stage] = 'pass'
                _write(evidence / 'report.json', report)
                stage = 'before_projection'
                baseline = observe(root, data)
                _write(evidence / 'pre-update-identity.json', baseline)
                if (any(baseline['tuple'].get(k) != v for k, v in
                        {'release': 15, 'agent': R15['agent'], 'runtime': R15['runtime']}.items())
                        or baseline['manifest_sha256'] != hashlib.sha256(installed_manifest_bytes(
                            (r15_app / 'public/install-manifest.json').read_bytes())).hexdigest()
                        or baseline['health'].get('status') != 'ok'
                        or (baseline['health'].get('identity') or {}).get('release') != 15):
                    raise ValueError('pre-update installation is not the admitted healthy R15')
                before = capture_projection(data=data, fixture=fixture, app=r15_app, identity=R15,
                                            snapshot='before-update', position=1, evidence=evidence / stage)
                report['stages'][stage] = 'pass'
                _write(evidence / 'report.json', report)
                stage = 'update'
                _, _, version = journey.installation(root, data)
                build = json.loads((app / 'dist/build.json').read_text())
                if build.get('app') != candidate['app']:
                    raise ValueError('hosted candidate build identity differs from candidate App checkout')
                (evidence / stage).mkdir(parents=True, exist_ok=True)
                update = hosted.run_hosted_update(python=version['python'], app=app, manifest=raw,
                                                  door_base=journey.HEALTH_URL, root=root,
                                                  evidence=evidence / stage, dist=app / 'dist')
                _write(evidence / 'update.json', update)
                report['stages'][stage] = 'pass'
                _write(evidence / 'report.json', report)
                stage = 'post_update_identity'
                journey.wait_ready(data)
                observation = observe(root, data)
                if (observation['tuple']['release'] != manifest['release'] or
                    observation['tuple']['agent'] != candidate['agent'] or
                    observation['tuple']['runtime'] != candidate['runtime'] or
                    observation['manifest_sha256'] != hashlib.sha256(installed_manifest_bytes(raw)).hexdigest() or
                    (observation['health'].get('identity') or {}).get('release') != manifest['release']):
                    raise ValueError('installed and healthy candidate identity does not match candidate')
                _write(evidence / 'post_update_identity.json', observation)
                report[stage] = 'pass'
                _write(evidence / 'report.json', report)
                stage = 'candidate_save'
                _, _, version = journey.installation(root, data)
                (evidence / stage).mkdir(parents=True, exist_ok=True)
                saved = move_video(version, data, evidence / stage, fixture, start_seconds=2, key='r16-candidate-move')
                candidate_fixture = {**fixture, 'revision': saved['head_revision_id'], 'digest': saved['head_content_digest']}
                _write(evidence / 'candidate_save.json', candidate_fixture)
                report['stages'][stage] = 'pass'
                _write(evidence / 'report.json', report)
                stage = 'candidate_projection'
                projected = capture_projection(data=data, fixture=candidate_fixture, app=app, identity=candidate,
                                               snapshot='after-rollback', position=2, evidence=evidence / stage)
                expected = expected_move(before['snapshot']['projection'], clip_id='video', old_start=1, new_start=2)
                changes = differences(expected, projected['snapshot']['projection'])
                _write(evidence / stage / 'comparison.json', {'differences': changes})
                if changes:
                    raise ValueError(f'candidate projection differs from expected edit: {changes}')
                report['stages'][stage] = 'pass'
                report['failure'] = 'baseline and remaining stages: not run'
            finally:
                try:
                    if (root / 'current').is_file():
                        _, _, version = journey.installation(root, data)
                        journey.installed_cli(version, ['install', '--uninstall', '--root', str(root), '--data-root', str(data)],
                                              evidence, 'final-uninstall.log', timeout=1800)
                    if journey.runtime_processes(data):
                        raise RuntimeError('Runtime processes remain after uninstall')
                    journey.assert_host_available('cleanup', root, data)
                    report['cleanup'] = 'pass'
                except Exception as exc:
                    report['cleanup'] = f'failed: {type(exc).__name__}: {exc}'
    except Exception as exc:
        if stage in report['stages']:
            report['stages'][stage] = 'failed'
        elif stage == 'post_update_identity':
            report[stage] = 'failed'
        report['failure'] = f'{stage}: {type(exc).__name__}: {exc}'
    finally:
        _write(evidence / 'report.json', report)
        # The generic artifact boundary requires a lifecycle result even for a
        # partial driver. Publish a truthful failure, never a complete receipt.
        staged = run_root / 'evidence-upload' / 'after-cleanup'
        staged.mkdir(parents=True, exist_ok=True)
        _write(staged / 'journey-result.json', {
            'schema_version': 2, 'receipt_kind': 'release1-installed-lifecycle',
            'job_id': 'direct-linux-r15-update-now', 'mode': 'direct',
            'scenario': 'release15-then-update-now', 'status': 'fail',
            'error': report['failure'] or 'incomplete R16 journey',
            'r16_partial_report': report,
        })
    return report


def main():
    parser = argparse.ArgumentParser()
    for name in ('candidate', 'app', 'r15-app', 'agent', 'run-root', 'evidence'):
        parser.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args()
    with unwind_on_sigterm():
        report = collect(candidate=json.loads(args.candidate.read_text()), app=args.app.resolve(),
                         r15_app=args.r15_app.resolve(), agent=args.agent.resolve(), run_root=args.run_root.resolve(), evidence=args.evidence.resolve())
    print(json.dumps(report, indent=2), flush=True)
    return 1  # This attempt cannot satisfy the complete receipt contract.


if __name__ == '__main__':
    sys.exit(main())
