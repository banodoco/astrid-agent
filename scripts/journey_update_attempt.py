"""First hosted candidate attempt. Missing stages remain NOT RUN and the row fails closed."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import ci_journey as journey
from . import journey_hosted_update as hosted
from . import journey_update_gates as gates
from . import journey_update_live as live
from .journey_update_receipts import STAGES, r10_hivemind_seed_errors
from .journey_update_start import installed_manifest_bytes
from .journey_update_start import admit_candidate
from .journey_update_staged import _write
from .journey_ur_stack import observe
from . import journey_live_workspace as workspace
from .journey_update_seed import export_provider_seed
from .journey_update_projection import project, expected_move, differences
from .journey_update_fixture import move_video
from .journey_update_fault import unwind_on_sigterm
from . import journey_update_forced as forced
from .journey_update_window import CandidateWindow
from .journey_update_fault_evidence import proof_errors
from .journey_update_receipts import failed_hosted_attempt_errors, rollback_errors
from .journey_ur_stack import runtime_read
from .journey_ur_evidence import compare_reads

R10_HIVEMIND_REPOSITORY = 'https://github.com/banodoco/hivemind.git'
R10_HIVEMIND_REVISION = 'a4c6610cba1032adb3b4bec541ccf821afba6ba8'
R10_APP_SHA = '1db36e66043618f345cc4ecb461a6212b97c6588'
R10_AGENT_SHA = '6e9c4f9c8f4b53aa7c16d4e3e098ab75218bdc45'
R10_RUNTIME_SHA = '52ec0578963847693a0df758d9bc1d55325f518f'
R10_MANIFEST_SHA256 = '19094b9f72dc23866dc857db16600463a1b5eb5d46edbaa677eda56864c35160'


def _r10_hivemind_seed_observation(version, run_root, evidence, *, phase, provision):
    """Observe the managed-source inventory from the selected installed Agent."""
    evidence.mkdir(parents=True, exist_ok=True)
    if provision:
        # This is the exact Release 10 auth path up to (but not including) the
        # Hivemind auth command. It provisions the released default source pin
        # and checks the helper's --help response; no login or approval starts.
        env = {key: value for key, value in os.environ.items()
               if key not in {'PYTHONPATH', 'PYTHONHOME'}}
        env.update(version['env'])
        journey.run([version['python'], '-I', '-c',
                     'from astrid.core.auth import _resolve_auth_cli; '
                     '_resolve_auth_cli(provision_if_missing=True)'],
                    evidence / 'auth-provision.log', env=env, timeout=900)
    checked = json.loads(journey.installed_cli(
        version, ['--check'], evidence, 'check.json',
        module='astrid.core.pack.source_setup', timeout=120))
    sources = checked.get('active') if isinstance(checked, dict) else None
    if (checked.get('ok') is not True or not isinstance(sources, list) or len(sources) != 1
            or not isinstance(sources[0], dict)):
        raise ValueError('Release 10 did not activate exactly one verified managed source')
    source = sources[0]
    if (source.get('pack_id') != 'hivemind'
            or source.get('repository') != R10_HIVEMIND_REPOSITORY
            or source.get('revision') != R10_HIVEMIND_REVISION
            or source.get('source_kind') != 'managed'):
        raise ValueError('Release 10 active Hivemind source differs from its released pin')
    pack_root = Path(source.get('pack_root', ''))
    run_root = Path(run_root).resolve(strict=True)
    if pack_root.is_symlink() or not pack_root.is_dir() or not pack_root.resolve().is_relative_to(run_root):
        raise ValueError('Release 10 Hivemind checkout is outside the isolated journey')
    checkout = subprocess.run(['git', '-C', str(pack_root), 'rev-parse', 'HEAD'],
                              check=True, capture_output=True, text=True, timeout=30).stdout.strip()
    dirty = subprocess.run(['git', '-C', str(pack_root), 'status', '--porcelain=v1'],
                           check=True, capture_output=True, text=True, timeout=30).stdout
    if checkout != R10_HIVEMIND_REVISION or dirty:
        raise ValueError('Release 10 Hivemind checkout identity is not clean at the released pin')
    state_home = version.get('env', {}).get('XDG_STATE_HOME')
    if not isinstance(state_home, str) or not state_home:
        raise ValueError('isolated Release 10 state home is missing')
    state_path = Path(state_home) / 'astrid' / 'default' / 'pack-sources.json'
    if state_path.is_symlink() or not state_path.is_file() or not state_path.resolve().is_relative_to(run_root):
        raise ValueError('Release 10 active source registration is outside the isolated journey')
    state_bytes = state_path.read_bytes()
    state_sha256 = hashlib.sha256(state_bytes).hexdigest()
    state_evidence = evidence / 'pack-sources.json'
    state_evidence.write_bytes(state_bytes)
    prefix = f'r10-hivemind-seed/{phase}'
    result = {
        'status': 'verified', 'active': True, 'pack_id': 'hivemind',
        'repository': R10_HIVEMIND_REPOSITORY, 'revision': R10_HIVEMIND_REVISION,
        'checkout_sha': checkout, 'checkout_clean': True,
        'source_kind': source['source_kind'],
        'run_root': str(run_root),
        'pack_root': pack_root.resolve().relative_to(run_root).as_posix(),
        'state_sha256': state_sha256,
        'state_json': state_bytes.decode('utf-8'),
        'state_evidence': f'{prefix}/pack-sources.json',
        'provision_evidence': f'{prefix}/auth-provision.log' if provision else None,
        'check_evidence': f'{prefix}/check.json',
        'check_report': checked,
        'manifest_sha256': source.get('manifest_sha256'),
        'tree_sha256': source.get('tree_sha256'),
        'source_inventory_identity': checked.get('source_inventory_identity'),
    }
    seed_errors = r10_hivemind_seed_errors(result, phase=phase)
    if seed_errors:
        raise ValueError('; '.join(seed_errors))
    _write(evidence / 'seed.json', result)
    return result


def provision_r10_hivemind_seed(version, run_root, evidence):
    """Run Release 10's released managed-source provisioner without auth sign-in."""
    return _r10_hivemind_seed_observation(
        version, run_root, evidence / 'r10-hivemind-seed' / 'initial',
        phase='initial', provision=True)


def observe_r10_hivemind_seed(version, run_root, evidence, *, phase):
    """Recheck the active registration and checkout after a release transition."""
    return _r10_hivemind_seed_observation(
        version, run_root, evidence / 'r10-hivemind-seed' / phase,
        phase=phase, provision=False)


def require_r10_hivemind_seed_preserved(before, after, phase):
    fields = ('active', 'pack_id', 'repository', 'revision', 'checkout_sha', 'checkout_clean',
              'source_kind', 'pack_root', 'state_sha256', 'state_json', 'manifest_sha256',
              'tree_sha256', 'source_inventory_identity')
    if any(before.get(field) != after.get(field) for field in fields):
        raise ValueError(f'R10 managed Hivemind identity changed after {phase}')


def capture_projection(*, data, fixture, app, identity, snapshot, position, evidence):
    evidence.mkdir(parents=True, exist_ok=True)
    discovery = journey.read_json(data / 'runtime/discovery.json')
    client = workspace.LiveWorkspace(discovery['endpoint'], workspace.credential_token(Path(discovery['credential_file'])))
    seed = evidence / 'seed.json'
    captured = export_provider_seed(client, fixture['ids']['project'], fixture['ids']['timeline'], seed)
    if captured['revision_id'] != fixture['revision']:
        raise ValueError('projection seed revision differs from saved fixture')
    _write(evidence / 'capture.json', captured)
    tool = Path(__file__).resolve().parents[1] / 'tests/editing_conformance/app_open/project-snapshot.mts'
    tsx = app / 'node_modules/.bin/tsx'
    if not tool.is_file() or not (tool.parent / 'node-guard.cjs').is_file():
        raise ValueError('saved-project projection tool is missing')
    if not app.is_dir() or not tsx.is_file() or not (app / 'tsconfig.json').is_file():
        raise ValueError('App checkout or npm ci dependencies missing')
    node = subprocess.run(['node', '--version'], check=True, capture_output=True, text=True).stdout.strip()
    if node != 'v20.19.4':
        raise ValueError('projection requires Node 20.19.4')
    sha = subprocess.run(['git', '-C', str(app), 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
    if sha != identity['app']:
        raise ValueError('projection App checkout identity mismatch')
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



def assert_fixture_and_tool_isolation(media, evidence):
    """Fail before installation if fixture files or host tool isolation are missing."""
    for name in ('image.png', 'video.mkv', 'audio.wav'):
        file = media / name
        if not file.is_file() or file.stat().st_size == 0:
            raise ValueError(f'fixture-preinstall: missing or empty media {file}')
    manager = subprocess.run(['systemctl', '--user', 'show-environment'], check=True,
                             capture_output=True, text=True, timeout=30)
    manager_path = next((line[5:] for line in manager.stdout.splitlines() if line.startswith('PATH=')), '')
    paths = {'installer': os.environ.get('PATH', ''), 'manager': manager_path,
             'system-default': '/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin'}
    found = {scope: {tool: shutil.which(tool, path=path) if path else None
                     for tool in ('ffmpeg', 'ffprobe')} for scope, path in paths.items()}
    _write(evidence / 'fixture-preinstall-tools.json', {'paths': paths, 'resolved': found})
    if any(location for tools in found.values() for location in tools.values()):
        raise ValueError(f'fixture-preinstall: host media tool visible on PATH: {found}')

def verify_fault_cleanup(fault_dir, operation, evidence, *, run=subprocess.run):
    """Check the owned arm and drop-in are gone and the worker is inactive."""
    import re
    if not isinstance(operation, str) or not re.fullmatch(r'[0-9a-f]{32}', operation):
        raise ValueError('cannot identify worker for cleanup verification')
    plan = json.loads((fault_dir / 'fault-plan.json').read_text())
    result = run(['systemctl', '--user', 'show', f'astrid-update-{operation}.service',
                  '--property=LoadState,ActiveState'], capture_output=True, timeout=30, check=False)
    (evidence / 'cleanup-systemctl.stdout').write_bytes(result.stdout)
    (evidence / 'cleanup-systemctl.stderr').write_bytes(result.stderr)
    (evidence / 'cleanup-systemctl.exit').write_text(str(result.returncode) + '\n')
    fields = dict(line.split('=', 1) for line in result.stdout.decode('utf-8', errors='replace').splitlines() if '=' in line)
    collected = result.returncode == 1 and fields.get('LoadState') == 'not-found' and fields.get('ActiveState') == 'inactive'
    if (Path(plan['config']['armed']).exists() or Path(plan['dropin']).exists()
            or (result.returncode != 0 and not collected) or fields.get('ActiveState') not in {'inactive', 'failed'}):
        raise ValueError('fault arm, drop-in or active update worker remains')


def manager_unit_config(evidence, *, run=subprocess.run):
    """Use the manager's actual config directory, verified against the run."""
    result = run(['systemctl', '--user', 'show-environment'], capture_output=True, timeout=30, check=False)
    config_lines = [line for line in result.stdout.splitlines(keepends=True) if line.startswith(b'XDG_CONFIG_HOME=')]
    (evidence / 'manager-config.stdout').write_bytes(b''.join(config_lines))
    (evidence / 'manager-environment.stderr').write_bytes(result.stderr)
    (evidence / 'manager-environment.exit').write_text(str(result.returncode) + '\n')
    fields = dict(line.split('=', 1) for line in result.stdout.decode('utf-8', errors='replace').splitlines() if '=' in line)
    configured, manager = os.environ.get('XDG_CONFIG_HOME'), fields.get('XDG_CONFIG_HOME')
    if (result.returncode != 0 or not configured or not manager
            or not Path(configured).is_absolute() or Path(manager) != Path(configured)):
        raise ValueError('user manager config is not the isolated journey config')
    return Path(manager) / 'systemd' / 'user'


def forced_cycle(*, root, data, evidence, fixture, before, baseline, app, served_app, served_identity, candidate, raw, report):
    """Save inside one forced update, then verify and edit the restored served release."""
    fault_dir, evidence = evidence / 'fault', evidence / 'failure'
    state = {}
    candidate = {**candidate, 'served_release': baseline['tuple']['release'], 'release': json.loads(raw)['release'], 'manifest': raw.decode('utf-8')}

    def save_and_project():
        report['active_stage'] = 'candidate_save'
        _, _, version = journey.installation(root, data)
        target = evidence.parent / 'candidate_save'
        target.mkdir(parents=True, exist_ok=True)
        saved = move_video(version, data, target, fixture, start_seconds=2, key='update-candidate-move')
        current = {**fixture, 'revision': saved['head_revision_id'], 'digest': saved['head_content_digest'], 'read': saved}
        _write(evidence.parent / 'candidate_save.json', current)
        journal_bytes = (root / 'update-transaction.json').read_bytes()
        (target / 'save-transaction.json').write_bytes(journal_bytes)
        save_transaction = json.loads(journal_bytes)
        _write(target / 'save-time.json', {'wall_ns': time.time_ns(), 'monotonic_ns': time.monotonic_ns()})
        if save_transaction.get('step') != 'switched':
            raise ValueError('candidate save missed the switched verification phase')
        state['candidate_fixture'] = current
        state['save_transaction'] = save_transaction
        report['active_stage'] = 'candidate_projection'
        projection = capture_projection(data=data, fixture=current, app=app, identity=candidate,
                                        snapshot='after-rollback', position=2,
                                        evidence=evidence.parent / 'candidate_projection')
        if before is not None:
            expected = expected_move(before['snapshot']['projection'], clip_id='video', old_start=1, new_start=2)
            changes = differences(expected, projection['snapshot']['projection'])
            _write(evidence.parent / 'candidate_projection/comparison.json', {'differences': changes})
            if changes:
                raise ValueError(f'candidate projection differs from expected edit: {changes}')
        _write(evidence.parent / 'report.json', report)
        return {'fixture': current, 'projection': projection}

    window = CandidateWindow(root, evidence / 'window', candidate=candidate,
                             observe=lambda: observe(root, data), save_and_project=save_and_project)

    def after_rollback(record):
        terminal = evidence / 'worker-terminal'
        saved = window.result or {}
        window_ok = saved.get('status') == 'pass'
        save_transaction = state.get('save_transaction', {})
        candidate_saved = bool(state.get('candidate_fixture')) and save_transaction.get('step') == 'switched'
        if not candidate_saved:
            report['stages']['candidate_save'] = 'failed'
            report['stages']['candidate_projection'] = 'skipped-dependent'
            report.setdefault('failures', {})['candidate_save'] = 'candidate save and projection did not finish in the verification window'
            report['failure'] = report.get('failure') or 'candidate save and projection did not finish in the verification window'
        else:
            report['stages']['candidate_save'] = 'pass'
            report['stages']['candidate_projection'] = ('pass' if before is not None else 'skipped-dependent') if window_ok else 'failed'
            if not window_ok:
                report.setdefault('failures', {})['candidate_projection'] = saved.get('error') or 'candidate projection missed the verification window'
                report['failure'] = report.get('failure') or 'candidate projection: ' + report['failures']['candidate_projection']
        report['active_stage'] = 'failure'
        journal = json.loads((terminal / 'update-transaction.json').read_text())
        if candidate_saved and save_transaction.get('operation_id') != journal.get('operation_id'):
            raise ValueError('candidate save belongs to a different transaction')
        job = json.loads((terminal / 'install.json').read_text())['update_job']
        plan = json.loads((fault_dir / 'fault-plan.json').read_text())
        phases = []
        for path in sorted((evidence / 'journal-phases').glob('[0-9][0-9][0-9][0-9][0-9].json')):
            try:
                phases.append(json.loads(path.read_text()))
            except (OSError, ValueError):
                pass
        phases.append(journal)
        staged = {**saved.get('observation', {}), 'served_app_sha': candidate['app']}
        def text_or_empty(name):
            try:
                return (terminal / name).read_text()
            except OSError:
                return ''
        witness, installer_log = text_or_empty('reject.log'), text_or_empty('installer.log')
        fault_errors = failed_hosted_attempt_errors(record, journal, candidate, staged)
        fault_errors += proof_errors(job=job, journal=journal, phases=phases,
                               witness=witness, installer_log=installer_log,
                               port=plan['config']['port'], candidate_instance=staged.get('runtime_instance_id'),
                               candidate_release=candidate['release'], served_release=baseline['tuple']['release'])
        journey.wait_ready(data)
        restored = observe(root, data)
        errors = rollback_errors(request=record['request'], job=job, journal=journal,
                                 before=baseline, after=restored, served=baseline['tuple'])
        routes, types = hosted.page_routes(served_app / 'dist')
        routes.update(hosted.release_routes(served_app, (served_app / 'public/install-manifest.json').read_bytes()))
        with hosted.Intercept(routes, python=sys.executable, types=types):
            build = live._get(hosted.ORIGIN + '/build.json')
            restored_manifest = live._get(hosted.ORIGIN + '/install-manifest.json')
        (evidence / 'restored-served-build.json').write_bytes(build)
        (evidence / 'restored-served-manifest.json').write_bytes(restored_manifest)
        if (json.loads(build).get('app') != served_identity['app']
                or restored_manifest != (served_app / 'public/install-manifest.json').read_bytes()):
            errors.append('restored served App does not match admitted served release')
        _, _, restored_version = journey.installation(root, data)
        if restored_version != journal.get('old'):
            errors.append('selected version document differs from transaction old')
        _write(evidence / 'restored-identity.json', restored)
        if errors:
            raise ValueError('; '.join(errors))
        report['rollback_verification'] = 'pass'
        if fault_errors:
            report['stages']['failure'] = 'failed'
            report.setdefault('failures', {})['failure'] = '; '.join(fault_errors)
            report['failure'] = report.get('failure') or 'failure: ' + '; '.join(fault_errors)
        else:
            report['stages']['failure'] = 'pass'
        report['active_stage'] = 'rollback'
        if not candidate_saved:
            report['stages']['rollback'] = 'skipped-dependent'
            raise ValueError('served release project reopen depends on the missed candidate save')
        current = state['candidate_fixture']
        opened = runtime_read(data, current['project'], current['timeline'], current['ids'])
        _write(evidence / 'reopened.json', opened)
        if opened.get('head_revision_id') != current['revision']:
            raise ValueError('served release did not open the candidate-saved revision')
        read_comparison = compare_reads(current['read'], opened)
        _write(evidence / 'reopened-comparison.json', read_comparison)
        if not read_comparison['ok']:
            raise ValueError(f'served release project read differs from candidate save: {read_comparison}')
        report['stages']['rollback'] = 'pass'
        report['active_stage'] = 'rollback_projection'
        if window_ok:
            try:
                projected = capture_projection(data=data, fixture=current, app=served_app, identity=served_identity,
                                               snapshot='after-rollback', position=2,
                                               evidence=evidence.parent / 'rollback_projection')
                changes = differences(saved['saved']['projection']['snapshot']['projection'], projected['snapshot']['projection'])
                _write(evidence.parent / 'rollback_projection/comparison.json', {
                    'differences': changes, 'old_excluded_fields': projected['snapshot'].get('excluded_fields', [])})
                if changes:
                    raise ValueError(f'rollback projection differs from candidate: {changes}')
                report['stages']['rollback_projection'] = 'pass'
            except Exception as exc:
                error = f'rollback_projection: {type(exc).__name__}: {exc}'
                report['stages']['rollback_projection'] = 'failed'
                report.setdefault('failures', {})['rollback_projection'] = error
                report['failure'] = report.get('failure') or error
        else:
            report['stages']['rollback_projection'] = 'skipped-dependent'
        report['active_stage'] = 'old_edit'
        target = evidence.parent / 'old_edit'
        target.mkdir(parents=True, exist_ok=True)
        edit = move_video(restored_version, data, target, current, start_seconds=3, key='update-old-move')
        state['old_fixture'] = {**current, 'revision': edit['head_revision_id'], 'digest': edit['head_content_digest'], 'read': edit}
        _write(evidence.parent / 'old_edit.json', state['old_fixture'])
        report['stages']['old_edit'] = 'pass'
        state.update(job=job, journal=journal, phases=phases, staged=staged, restored=restored,
                     witness=witness, installer_log=installer_log,
                     port=plan['config']['port'], candidate_fixture=current, fault_errors=fault_errors)
        _write(evidence.parent / 'report.json', report)

    _, _, version = journey.installation(root, data)
    evidence.mkdir(parents=True, exist_ok=True)
    unit_config = manager_unit_config(evidence)
    record = forced.run(root=root, unit_config=unit_config, fault_dir=fault_dir,
                        evidence=evidence, window=window, python=version['python'], app=app, manifest=raw,
                        door_base=journey.HEALTH_URL, dist=app / 'dist', served_release=baseline['tuple']['release'], after_rollback=after_rollback)
    report['active_stage'] = 'fault_cleanup'
    verify_fault_cleanup(fault_dir, record['request']['operation_id'], evidence)
    report['active_stage'] = None
    state['record'] = record
    return state


def assemble_receipt(*, evidence, admission, fixture, baseline, state, candidate, raw, reupdate, final):
    """Assemble the complete receipt only from retained stage observations."""
    from .journey_update_receipts import receipt_errors
    identity = {**candidate, 'served_release': admission['installed']['release'], 'release': json.loads(raw)['release'], 'manifest': raw.decode('utf-8')}
    saved, edited = state['candidate_fixture'], state['old_fixture']
    def projection(name, revision):
        folder = evidence / name
        return {'revision': revision, 'seed': json.loads((folder / 'seed.json').read_text()),
                'snapshot': json.loads((folder / 'snapshot.json').read_text())}
    before = projection('before_projection', fixture['revision'])
    candidate_projection = projection('candidate_projection', saved['revision'])
    rollback_projection = projection('rollback_projection', saved['revision'])
    final_projection = projection('final_projection', edited['revision'])
    initial_projection = before['snapshot']['projection']
    expected_candidate = expected_move(initial_projection, clip_id='video', old_start=1, new_start=2)
    expected_final = expected_move(expected_candidate, clip_id='video', old_start=2, new_start=3)
    served_identity = admission['installed']
    restored = {**state['restored'], 'served_app_sha': served_identity['app']}
    prior = {**baseline, 'served_app_sha': served_identity['app']}
    staged = state['staged']
    record = state['record']
    proof = {key: state[key] for key in ('phases', 'witness', 'installer_log', 'port')}
    rows = {
        'admission': admission, 'fixture': fixture, 'before_projection': before,
        'baseline': {'project_revision': fixture['revision'], 'installed': prior},
        'update': {'record': record, 'installed': staged, 'served_app_sha': identity['app']},
        'candidate_save': {'project': fixture['project'], 'timeline': fixture['timeline'],
                           'previous_revision': fixture['revision'], 'revision': saved['revision'],
                           'digest': saved['digest'], 'clip': 'video', 'position': 2, 'runtime': identity['runtime']},
        'candidate_projection': candidate_projection,
        'failure': {'record': record, 'staged': staged, 'journal': state['journal'],
                    'fault': {'operation_id': record['request']['operation_id'], 'mechanism': 'worker-door-refusal',
                              'armed': True, 'health_failed': True, 'cleaned': True,
                              'evidence': 'failure/worker-terminal', 'proof': proof}},
        'rollback': {'job': state['job'], 'installed': restored, 'opened_project': fixture['project'],
                     'opened_revision': saved['revision']},
        'rollback_projection': rollback_projection,
        'old_edit': {'project': fixture['project'], 'timeline': fixture['timeline'],
                     'previous_revision': saved['revision'], 'revision': edited['revision'],
                     'digest': edited['digest'], 'clip': 'video', 'position': 3, 'runtime': served_identity['runtime']},
        'reupdate': {'record': reupdate, 'installed': final, 'served_app_sha': identity['app']},
        'final_projection': final_projection,
    }
    receipt = {'format': 'astrid-update-journey/v1', 'candidate': identity,
               'served': {'release': admission['installed']['release'], 'app': admission['installed']['app'],
                          'hivemind_seed': admission.get('hivemind_seed'),
                          'hivemind_seed_after_rollback': admission.get('hivemind_seed_after_rollback'),
                          'hivemind_seed_after_reupdate': admission.get('hivemind_seed_after_reupdate')},
               'expected': {'before-update': initial_projection, 'after-rollback': expected_candidate,
                            'after-re-update': expected_final},
               'stages': [{'stage': name, **rows[name]} for name in STAGES]}
    _write(evidence / 'complete-receipt.json', receipt)
    return receipt_errors(receipt)


def lifecycle_observation(*, root, data, evidence, app, agent, candidate, manifest, prerequisite):
    """Collect the common lifecycle boundary from the final installed candidate."""
    paths = {'app': app, 'agent': agent, 'runtime': app.parent / 'runtime', 'pinokio': app.parent / 'pinokio'}
    checkouts = {name: journey.git_source(path) for name, path in paths.items()}
    if any(checkouts[name].get('sha') != candidate.get(name) for name in paths):
        raise ValueError('candidate checkout differs from frozen tuple')
    version_path, _, version = journey.installation(root, data)
    installed = {'app': checkouts['app']['sha'], **journey.selected_tuple(manifest, version)}
    manager = journey.assert_direct_service_ownership(root, data)
    receipt_path = journey.verify('install', version_path, data, evidence)
    origins = (json.loads(receipt_path.read_text()).get('details') or {}).get('origin.imports')
    if not origins:
        raise ValueError('installed import origins are missing')
    return {'runner_image': 'ubuntu-24.04', 'shell': 'sh', 'os_build': platform.platform(),
            **journey.runner_identity(), 'source_override_test_mode': False,
            'candidate_checkouts': checkouts,
            'sources': {'app': checkouts['app'], 'agent': manifest['agent'], 'runtime': manifest['runtime']},
            'installed_tuple': installed, 'import_origins': origins,
            'service_manager_prerequisite': prerequisite, 'service_manager': manager}


def collect(*, candidate, app, served_app, agent, run_root, evidence, media, served_release, served_app_sha):
    """Capture early stages in execution order; never interpret a partial run as a pass."""
    report = {'status': 'failed', 'stages': {name: 'not-run' for name in STAGES},
              'post_update_identity': 'not-run', 'failure': None, 'failures': {}, 'cleanup': 'not-run'}
    evidence.mkdir(parents=True, exist_ok=True)
    _write(evidence / 'report.json', report)
    stage = 'setup'
    root, data = run_root / 'program', run_root / 'data'
    boundary = None
    try:
        journey.run_scope(run_root, root, data, 'fresh-install')
        with journey.isolated_environment(run_root, root, data):
            try:
                journey.assert_runner_identity(journey.runner_identity())
                journey.assert_host_available('fresh-install', root, data)
                from types import SimpleNamespace
                prerequisite = journey.release1_manager_prerequisite(
                    SimpleNamespace(job_id='direct-linux-update-rollback', mode='direct'), evidence)
                raw = (app / 'public/install-manifest.json').read_bytes()
                manifest = json.loads(raw)
                admit_candidate(raw, candidate, served_release=served_release)
                stage = 'fixture-preinstall'
                assert_fixture_and_tool_isolation(media, evidence)
                stage = 'admission'
                routes, types = hosted.page_routes(served_app / 'dist')
                routes.update(hosted.release_routes(served_app, (served_app / 'public/install-manifest.json').read_bytes()))
                with hosted.Intercept(routes, python=sys.executable, types=types):
                    admission = live.install_served(app=served_app, root=root, data=data,
                                                       evidence=evidence / stage, origin=hosted.ORIGIN, served_release=served_release, served_app_sha=served_app_sha, agent=agent)
                if served_release == 10:
                    expected = {'app': R10_APP_SHA, 'agent': R10_AGENT_SHA,
                                'runtime': R10_RUNTIME_SHA, 'release': 10,
                                'manifest_sha256': R10_MANIFEST_SHA256}
                    if served_app_sha != R10_APP_SHA or any(
                            admission['installed'].get(key) != value for key, value in expected.items()):
                        raise ValueError('served R10 install differs from the verified App manifest and tuple')
                    _, _, served_version = journey.installation(root, data)
                    installed_manifest = Path(served_version['root']) / 'manifest.json'
                    if installed_manifest.read_bytes() != installed_manifest_bytes(admission['manifest'].encode()):
                        raise ValueError('selected installed Agent does not match the served R10 manifest')
                    admission['hivemind_seed'] = provision_r10_hivemind_seed(
                        served_version, run_root, evidence)
                served_identity = admission['installed']
                errors = gates.admission({'served': {'release': served_release, 'app': served_app_sha}, 'stages': [{'stage': stage, **admission}]})
                if errors:
                    raise ValueError('; '.join(errors))
                _write(evidence / 'admission.json', admission)
                report['stages'][stage] = 'pass'
                _write(evidence / 'report.json', report)
                stage = 'fixture'
                fixture = live.fixture_served(root=root, data=data, evidence=evidence / stage, media=media)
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
                        {'release': served_release, 'agent': served_identity['agent'], 'runtime': served_identity['runtime']}.items())
                        or baseline['manifest_sha256'] != hashlib.sha256(installed_manifest_bytes(
                            (served_app / 'public/install-manifest.json').read_bytes())).hexdigest()
                        or baseline['health'].get('status') != 'ok'
                        or (baseline['health'].get('identity') or {}).get('release') != served_release):
                    raise ValueError('pre-update installation is not the admitted healthy served release')
                report['stages']['baseline'] = 'pass'
                before = None
                try:
                    before = capture_projection(data=data, fixture=fixture, app=served_app, identity=served_identity,
                                                snapshot='before-update', position=1, evidence=evidence / stage)
                    report['stages'][stage] = 'pass'
                except Exception as exc:
                    report['stages'][stage] = 'failed'
                    report['failure'] = f'{stage}: {type(exc).__name__}: {exc}'
                    report['failures'][stage] = report['failure']
                _write(evidence / 'report.json', report)
                stage = 'failure'
                build = json.loads((app / 'dist/build.json').read_text())
                if build.get('app') != candidate['app']:
                    raise ValueError('hosted candidate build identity differs from candidate App checkout')
                state = forced_cycle(root=root, data=data, evidence=evidence, fixture=fixture, before=before,
                                     baseline=baseline, app=app, served_app=served_app, served_identity=served_identity, candidate=candidate,
                                     raw=raw, report=report)
                if served_release == 10:
                    _, _, restored_version = journey.installation(root, data)
                    restored_seed = observe_r10_hivemind_seed(
                        restored_version, run_root, evidence, phase='after-rollback')
                    require_r10_hivemind_seed_preserved(
                        admission['hivemind_seed'], restored_seed, 'rollback')
                    admission['hivemind_seed_after_rollback'] = restored_seed
                    _write(evidence / 'admission.json', admission)
                report['stages']['update'] = 'pass'
                stage = 'reupdate'
                _, _, version = journey.installation(root, data)
                (evidence / stage).mkdir(parents=True, exist_ok=True)
                reupdate = hosted.run_hosted_update(python=version['python'], app=app, manifest=raw,
                                                    door_base=journey.HEALTH_URL, root=root,
                                                    evidence=evidence / stage, dist=app / 'dist')
                _write(evidence / 'reupdate.json', reupdate)
                from .journey_update_receipts import hosted_reupdate_errors
                journey.wait_ready(data)
                final = observe(root, data)
                candidate_identity = {**candidate, 'served_release': admission['installed']['release'], 'release': manifest['release'], 'manifest': raw.decode('utf-8')}
                errors = hosted_reupdate_errors(reupdate, candidate_identity, final,
                                                state['record']['request']['operation_id'])
                if errors:
                    raise ValueError('; '.join(errors))
                if served_release == 10:
                    _, _, updated_version = journey.installation(root, data)
                    updated_seed = observe_r10_hivemind_seed(
                        updated_version, run_root, evidence, phase='after-reupdate')
                    require_r10_hivemind_seed_preserved(
                        admission['hivemind_seed'], updated_seed, 're-update')
                    admission['hivemind_seed_after_reupdate'] = updated_seed
                    _write(evidence / 'admission.json', admission)
                report['stages'][stage] = 'pass'
                _write(evidence / 'final-identity.json', final)
                stage = 'final_projection'
                final_projection = capture_projection(data=data, fixture=state['old_fixture'], app=app,
                    identity=candidate, snapshot='after-re-update', position=3, evidence=evidence / stage)
                candidate_snapshot = evidence / 'candidate_projection/snapshot.json'
                if candidate_snapshot.is_file():
                    candidate_projection = json.loads(candidate_snapshot.read_text())
                    expected = expected_move(candidate_projection['projection'], clip_id='video', old_start=2, new_start=3)
                    changes = differences(expected, final_projection['snapshot']['projection'])
                    _write(evidence / stage / 'comparison.json', {'differences': changes})
                    if changes:
                        raise ValueError(f'final projection differs from expected edit: {changes}')
                    report['stages'][stage] = 'pass'
                else:
                    report['stages'][stage] = 'skipped-dependent'
                if any(report['stages'][name] != 'pass' for name in STAGES):
                    report['receipt_validation'] = 'skipped-dependent'
                else:
                    errors = assemble_receipt(evidence=evidence, admission=admission, fixture=fixture,
                                              baseline=baseline, state=state, candidate=candidate,
                                              raw=raw, reupdate=reupdate, final=final)
                    _write(evidence / 'receipt-validation.json', {'errors': errors})
                    report['receipt_validation'] = 'failed' if errors else 'pass'
                    if errors:
                        report['failures']['receipt_validation'] = '; '.join(errors)
                        report['failure'] = report['failure'] or 'complete receipt: ' + '; '.join(errors)
                    else:
                        stage = 'lifecycle_observation'
                        boundary = lifecycle_observation(root=root, data=data, evidence=evidence, app=app, agent=agent,
                                                         candidate=candidate, manifest=manifest, prerequisite=prerequisite)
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
                    report['failure'] = report['failure'] or 'final cleanup failed'
    except Exception as exc:
        stage = report.get('active_stage') or stage
        if stage in report['stages'] and report['stages'][stage] != 'skipped-dependent':
            report['stages'][stage] = 'failed'
        elif stage == 'post_update_identity':
            report[stage] = 'failed'
        error = f'{stage}: {type(exc).__name__}: {exc}'
        report['failures'][stage] = error
        report['failure'] = report['failure'] or error
    finally:
        staged = run_root / 'evidence-upload' / 'after-cleanup'
        staged.mkdir(parents=True, exist_ok=True)
        lifecycle = {
            'schema_version': 2, 'receipt_kind': 'release1-installed-lifecycle',
            'job_id': 'direct-linux-update-rollback', 'mode': 'direct',
            'scenario': 'served-then-update-rollback', 'status': 'fail',
            'error': report['failure'] or 'incomplete candidate journey',
            'update_partial_report': report,
        }
        if boundary is not None and report['cleanup'] == 'pass' and not report['failure']:
            try:
                from .check_journey_evidence import _release1_row_errors
                lifecycle.update(boundary, status='pass', final_cleanup='pass',
                                 update_receipt=json.loads((evidence / 'complete-receipt.json').read_text()))
                contract = {'job_id': 'direct-linux-update-rollback', 'mode': 'direct',
                            'runner': 'ubuntu-24.04', 'shell': 'sh', 'leg': 'served-then-update-rollback'}
                errors = _release1_row_errors(candidate, contract, lifecycle)
            except Exception as exc:
                errors = [f'{type(exc).__name__}: {exc}']
            if errors:
                lifecycle['status'] = 'fail'
                report['failure'] = 'lifecycle artifact boundary: ' + '; '.join(errors)
                lifecycle['error'] = report['failure']
            else:
                report['status'] = 'pass'
                lifecycle.pop('error', None)
        _write(evidence / 'report.json', report)
        _write(staged / 'journey-result.json', lifecycle)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser()
    for name in ('candidate', 'app', 'served-app', 'agent', 'run-root', 'evidence', 'media'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--served-release', type=int, required=True)
    parser.add_argument('--served-app-sha', required=True)
    args = parser.parse_args(argv)
    with unwind_on_sigterm():
        report = collect(candidate=json.loads(args.candidate.read_text()), app=args.app.resolve(),
                         served_app=args.served_app.resolve(), agent=args.agent.resolve(), run_root=args.run_root.resolve(), evidence=args.evidence.resolve(), media=args.media.resolve(), served_release=args.served_release, served_app_sha=args.served_app_sha)
    print(json.dumps(report, indent=2), flush=True)
    return 0 if report['status'] == 'pass' else 1


if __name__ == '__main__':
    sys.exit(main())
