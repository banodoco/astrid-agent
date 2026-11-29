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
                report['failure'] = 'before_projection and remaining stages: not run'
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
    report = collect(candidate=json.loads(args.candidate.read_text()), app=args.app.resolve(),
                     r15_app=args.r15_app.resolve(), agent=args.agent.resolve(), run_root=args.run_root.resolve(), evidence=args.evidence.resolve())
    print(json.dumps(report, indent=2), flush=True)
    return 1  # This attempt cannot satisfy the complete receipt contract.


if __name__ == '__main__':
    sys.exit(main())
