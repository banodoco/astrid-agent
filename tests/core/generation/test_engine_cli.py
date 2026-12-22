from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from dataclasses import dataclass

import pytest

from astrid.core import engine_cli
from astrid.core.generation.engine_contracts import (
    CommandFailed, CustodyUnresolved, EndpointOwnershipError, custody_diagnostics, custody_message, engine_reason,
)
from astrid.core.generation.engine_local_endpoint import recorded_engine_root
from astrid.core.generation.vibecomfy_dependency import VIBECOMFY_ENGINE_REVISION

@dataclass
class InstallResult:
    status: str


ROOT = '/TARGET_ONLY/engine'
BASE = ['comfyui', '--root', ROOT]


def invoke(args, capsys, **kwargs):
    code = engine_cli.main(args, **kwargs)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def _runner_fixture():
    spec = importlib.util.spec_from_file_location('runner_fixtures', Path(__file__).with_name('test_engine_runner.py'))
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    return fixture


def test_packaged_vibecomfy_checkout_supports_generate_list_json(tmp_path):
    import sysconfig
    import runtime_protocol
    from astrid.core.generation.engine_recipe import load_recipe

    repo = Path(__file__).resolve().parents[3]
    recipe = load_recipe('comfyui', 'linux-x86_64-cu130')
    source = next(s for s in recipe.sources if s.name == 'vibecomfy')
    assert source.pin.repository == 'https://github.com/banodoco/VibeComfy.git'
    assert source.pin.revision == VIBECOMFY_ENGINE_REVISION
    source_checkout = Path(os.environ['ASTRID_VIBECOMFY_CHECKOUT'])
    packaged = tmp_path / 'packaged-vibecomfy'
    for argv in (
        ['git', 'clone', '-q', '--shared', '--no-checkout', str(source_checkout), str(packaged)],
        ['git', '-C', str(packaged), 'checkout', '-q', '--detach', source.pin.revision],
    ):
        subprocess.run(argv, check=True, capture_output=True, text=True, timeout=30)

    runtime = Path(runtime_protocol.__file__).resolve().parent.parent
    # -I -S excludes ambient PYTHONPATH, user site, and editable .pth hooks.
    # Only this selected checkout supplies VibeComfy; the shared site supplies
    # third-party dependencies without executing its startup hooks.
    sites = [p for p in sys.path if Path(p).name in {'site-packages', 'dist-packages'}]
    roots = list(dict.fromkeys([str(repo), str(runtime), str(runtime / 'packages/python'),
                                str(packaged), sysconfig.get_path('purelib'), *sites]))
    program = r'''
import json,runpy,sys
from pathlib import Path
sys.dont_write_bytecode=True
sys.path[:0]=json.loads(sys.argv[1])
selected=Path(sys.argv[2]).resolve()
assert [Path(p).resolve() for p in sys.path if p and (Path(p)/'vibecomfy/__init__.py').is_file()]==[selected]
from astrid.core.generation.vibecomfy_dependency import configured_vibecomfy_checkout
assert configured_vibecomfy_checkout()==selected
import vibecomfy.entries
assert Path(vibecomfy.entries.__file__).resolve().is_relative_to(selected)
from astrid.core.generation import listing
listing._targets=lambda: []  # No live endpoint is needed for inventory.
sys.argv=['astrid','generate','list','--json']
try:
    runpy.run_module('astrid',run_name='__main__')
finally:
    for name,module in tuple(sys.modules.items()):
        if name=='vibecomfy' or name.startswith('vibecomfy.'):
            assert Path(module.__file__).resolve().is_relative_to(selected), name
'''
    env = {key: os.environ[key] for key in ('PATH', 'HOME', 'TMPDIR', 'XDG_STATE_HOME', 'XDG_DATA_HOME')
           if key in os.environ}
    env['ASTRID_VIBECOMFY_CHECKOUT'] = str(packaged)
    result = subprocess.run([sys.executable, '-I', '-S', '-c', program, json.dumps(roots), str(packaged)],
                            cwd=tmp_path, env=env, capture_output=True, text=True, timeout=90)
    assert result.returncode == 0, result.stderr
    rows = json.loads(result.stdout)
    assert isinstance(rows, list) and rows
    templates = [row for row in rows if row['source'] == 'ready-template']
    assert any(row['id'] == 'audio/ace_step_1_5_t2a_song' for row in templates)
    assert all(Path(row['template']).is_relative_to(packaged) for row in templates)


@pytest.fixture(autouse=True)
def ample_disk(monkeypatch):
    monkeypatch.setattr(engine_cli, '_disk_anchor', lambda root: ('/', 1, 1, 10**15))


@pytest.mark.parametrize(('free', 'status'), [(10**15, 'ok'), (1, 'blocked')])
def test_install_disk_check_is_read_only_on_refusal(tmp_path, monkeypatch, capsys, free, status):
    root = tmp_path / 'new' / 'engine'
    from astrid.core.generation import engine_runner
    monkeypatch.setattr(engine_cli, '_disk_anchor', engine_runner._disk_anchor)
    monkeypatch.setattr(engine_runner.os, 'fstatvfs', lambda fd: SimpleNamespace(f_bavail=free, f_frsize=1))
    seen = []
    monkeypatch.setattr(engine_cli, 'install_engine', lambda *a, **kw: seen.append('install') or InstallResult('installed'))
    def backend(**kwargs):
        seen.append('backend')
        return object(), object()
    monkeypatch.setattr('astrid.core.generation.engine_local_endpoint.record_engine_root', lambda *a: None)
    rc, out, err = invoke(['install', 'comfyui', '--root', str(root)], capsys, backend_factory=backend)
    if status == 'blocked':
        error = json.loads(err)['error']
        assert rc == 1 and not out and not seen and not root.exists()
        assert error['code'] == 'ENGINE_INSTALL_INSUFFICIENT_DISK'
        assert error['reason'] == 'insufficient disk space for engine installation'
        assert engine_reason(error['reason']) == error['reason']
        assert error['free_bytes'] == free and error['required_bytes'] > free
        assert '--root' in error['message']
    else:
        assert rc == 0 and seen == ['backend', 'install'] and not err
    rc, out, err = invoke(['install', 'comfyui', '--root', str(root), '--dry-run'], capsys)
    disk = json.loads(out)['disk_check']
    assert rc == 0 and not err and disk == {'required_bytes': engine_cli.ENGINE_INSTALL_MIN_FREE_BYTES,
                                           'free_bytes': free, 'status': status, 'basis': 'minimum_free_space_floor'}
    assert not root.exists()


def test_dry_run_is_pure_and_includes_identity(monkeypatch, capsys):
    import builtins
    import socket
    original = builtins.__import__
    def guarded(name, *args, **kwargs):
        assert not any(x in name for x in ('engine_execution', 'engine_platforms', 'runpod', 'credential', 'astrid_runtime'))
        return original(name, *args, **kwargs)
    monkeypatch.setattr(builtins, '__import__', guarded)
    monkeypatch.setattr(socket, 'socket', lambda *a, **k: pytest.fail('network'))
    monkeypatch.setattr(Path, 'mkdir', lambda *a, **k: pytest.fail('mutation'))
    code, out, err = invoke(['install', *BASE, '--dry-run'], capsys, backend_factory=lambda **kw: pytest.fail('backend'))
    data = json.loads(out)
    assert code == 0 and not err
    assert {step['kind'] for step in data['plan']['steps']} == {'source', 'environment', 'start', 'health'}
    assert data['plan']['steps'][-1]['depends_on'] == ['start']
    assert data['recipe']['pins']['sha256'] and data['plan']['models_lock_sha256']
    assert data['recipe']['sources'][0]['pin']['revision']
    assert data['recipe']['start']['bind_host'] == '127.0.0.1'


def test_cli_requires_the_previewed_contribution_before_execution(capsys):
    args = ['install', 'vibecomfy.comfyui', '--root', ROOT]
    code, out, _ = invoke([*args, '--dry-run'], capsys)
    assert code == 0
    preview = json.loads(out)
    assert preview['recipe']['owner'] == preview['plan']['owner'] == 'vibecomfy'
    selection = preview['selection_sha256']
    assert len(selection) == 64 and selection != preview['plan']['recipe_sha256']
    code, out, _ = invoke([*args, '--selection-sha256', selection, '--dry-run'], capsys)
    assert code == 0 and json.loads(out)['selection_sha256'] == selection
    code, _, err = invoke([*args, '--selection-sha256', '0' * 64], capsys,
                          backend_factory=lambda **kw: pytest.fail('backend'))
    assert code == 1 and json.loads(err)['error']['code'] == 'invalid_recipe'


def test_comfyui_linux_dry_run_resolves_packaged_recipe_and_model_lock(capsys):
    code, out, err = invoke(
        ['install', 'comfyui', '--platform', 'linux-x86_64-cu130', '--root', '/tmp/astrid-comfyui-resolution', '--dry-run'],
        capsys,
    )
    data = json.loads(out)
    assert code == 0 and not err
    assert data['recipe']['engine'] == 'comfyui'
    assert data['recipe']['platform'] == 'linux-x86_64-cu130'
    assert data['recipe']['environments'][0]['requirements']['packaged_lock'] == {
        'path': 'packs/runpod/requirements.linux-cu130.lock',
        'sha256': 'e6e9f858e082845ba799172149c6db40a18ab0e648ac704960ea4322d422ab7e',
    }
    assert data['recipe']['models_lock']['path'] == 'packs/runpod/models.lock.json'
    assert data['plan']['models_lock_sha256'] == data['recipe']['models_lock']['sha256']
    assert data['recipe']['start']['argv'][-2:] == ['--models-directory', '{models_root}']


@pytest.mark.parametrize('placement', ['local', 'runpod'])
def test_target_planning(placement, capsys):
    code, out, _ = invoke(['install', *BASE, '--placement', placement, '--dry-run'], capsys)
    assert code == 0 and json.loads(out)['plan']['placement'] == placement


def test_install_cache_argument_reaches_installer_without_changing_local_root(monkeypatch, capsys):
    seen = {}
    def backend(**kwargs):
        seen['backend'] = kwargs
        return object(), object()
    def install(plan, **kwargs):
        seen['plan'], seen['install'] = plan, kwargs
        return InstallResult(status='installed')
    monkeypatch.setattr(engine_cli, 'install_engine', install)
    rc, out, err = invoke(['install', *BASE, '--models-root', '/mounted/models'], capsys,
                          backend_factory=backend)
    assert rc == 0 and not err and json.loads(out)['status'] == 'installed'
    # The model directory is part of the install plan; the engine root and backend are unchanged.
    assert seen['plan'].models_root == '/mounted/models'
    assert seen['plan'].root == seen['backend']['root'] == ROOT
    assert 'models_root' not in seen['backend']
    assert recorded_engine_root('comfyui') == ROOT


def test_model_cache_is_an_install_only_argument(capsys):
    with pytest.raises(SystemExit) as caught:
        engine_cli.main(['status', *BASE, '--models-root', '/mounted/models'])
    assert caught.value.code == 2
    capsys.readouterr()


@pytest.mark.parametrize(('models_root', 'placement', 'error'), [
    (ROOT, 'local', 'unsafe_path'),
    (ROOT + '/models', 'local', 'unsafe_path'),
    ('/TARGET_ONLY', 'local', 'unsafe_path'),
    ('relative/cache', 'local', 'unsafe_path'),
    ('/mounted/models', 'runpod', 'unsupported_placement'),
])
def test_invalid_models_root_refuses_before_backend(models_root, placement, error, capsys):
    rc, out, err = invoke(['install', *BASE, '--placement', placement, '--models-root', models_root], capsys,
                          backend_factory=lambda **kw: pytest.fail('backend'))
    assert rc == 1 and not out and json.loads(err)['error']['code'] == error


@pytest.mark.parametrize(('args', 'code'), [
    (['install', 'unknown', '--dry-run'], 'unknown_engine'),
    (['install', *BASE, '--platform', 'linux-x86_64-cu124', '--dry-run'], 'unsupported_platform'),
    (['install', 'comfyui', '--root', '../bad', '--dry-run'], 'unsafe_path'),
    (['install', *BASE, '--deadline', 'nan', '--dry-run'], 'invalid_recipe'),
    (['install', *BASE, '--placement', 'runpod'], 'unsupported_placement'),
    (['install', 'comfyui', '--platform', 'windows-x86_64-cu130', '--root', 'C:\\engines\\h3', '--placement', 'runpod', '--dry-run'], 'unsupported_platform'),
    (['install', 'comfyui', '--platform', 'windows-x86_64-cu130', '--root', 'C:\\engines\\h3'], 'unsupported_platform'),
])
def test_errors(args, code, capsys):
    rc, out, err = invoke(args, capsys)
    assert rc == 1 and not out and json.loads(err)['error']['code'] == code


def test_parser_does_not_echo_untrusted_arguments(capsys):
    with pytest.raises(SystemExit) as exc:
        engine_cli.main(['install', '--secret-token'])
    assert exc.value.code == 2
    assert 'secret-token' not in capsys.readouterr().err


def test_runner_execution_and_missing_status(capsys):
    spec = importlib.util.spec_from_file_location('runner_fixtures', Path(__file__).with_name('test_engine_runner.py'))
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    context = fixture.FakeContext()
    seen = []
    def backend(**kwargs):
        seen.append(kwargs)
        context.deadline = kwargs['deadline']
        return context, context.adapter
    rc, out, _ = invoke(['status', *BASE], capsys, backend_factory=backend)
    assert rc == 0 and json.loads(out) is None
    rc, out, _ = invoke(['install', *BASE], capsys, backend_factory=backend)
    result = json.loads(out)
    assert rc == 0 and result['status'] == 'installed' and result['qualified'] is False
    assert seen[-1]['root'] == ROOT and seen[-1]['placement'] == 'local'
    # Plan 32 T5h: the install is model-free, so it downloads nothing.
    assert not any(event[0] == 'download' for event in context.events)


def test_status_json_retains_integrity_gate_without_raw_target_output(monkeypatch, capsys):
    fixture = _runner_fixture()
    context = fixture.FakeContext()
    import astrid.core.generation.engine_platforms as platforms
    monkeypatch.setattr(platforms, 'platform_adapter', lambda *_: context.adapter)
    def backend(**kwargs):
        context.deadline = kwargs['deadline']
        return context, context.adapter
    rc, _, err = invoke(['install', *BASE], capsys, backend_factory=backend)
    assert rc == 0 and not err
    rc, out, err = invoke(['status', *BASE], capsys, backend_factory=backend)
    assert rc == 0 and not err
    assert json.loads(out)['status'] == 'installed' and json.loads(out)['failed_step_id'] is None
    context.sources[ROOT + '/runtime/ComfyUI']['dirty'] = '/private/PRIVATE_INPUT_SENTINEL'
    rc, out, err = invoke(['status', *BASE], capsys, backend_factory=backend)
    data = json.loads(out)
    assert rc == 0 and not err
    assert (data['status'], data['error_code'], data['failed_step_id']) == (
        'failed', 'integrity_failed', 'source:comfyui')
    assert '/private/' not in out and 'PRIVATE_INPUT_SENTINEL' not in out


def test_error_is_bounded_and_secret_free(capsys):
    def fail(**kwargs):
        raise CommandFailed('secret' * 10000, step_id='source:comfyui')
    rc, out, err = invoke(['install', *BASE], capsys, backend_factory=fail)
    assert rc == 1 and not out and json.loads(err) == {'error': {'code': 'command_failed', 'step': 'source:comfyui', 'retryable': False, 'recovery_handle': None, 'message': 'Engine operation failed.'}}


def test_recovery_handle_is_preserved(capsys):
    def fail(**kwargs):
        raise CustodyUnresolved("reconcile", recovery_handle="/custody/exact-job-97")
    rc, _, err = invoke(["status", *BASE], capsys, backend_factory=fail)
    assert rc == 1 and json.loads(err)["error"]["recovery_handle"] == "/custody/exact-job-97"


def test_custody_diagnostic_is_allowlisted_and_fixed_vocabulary(capsys):
    details = {
        'reason': 'owner_alive', 'owner_state': 'alive', 'lock_state': 'held',
        'evidence': 'flock', 'marker_path': ROOT + '/.astrid-engine/session/session.json',
        'root': ROOT, 'engine': 'comfyui', 'helper_sha256': 'abcdef012345',
        'owner_id': 'PRIVATE_OWNER_SENTINEL', 'transport_text': 'PRIVATE_TRANSPORT_SENTINEL',
    }
    def fail(**kwargs):
        error = CustodyUnresolved('PRIVATE_EXCEPTION_SENTINEL')
        error.custody_details = details
        raise error
    rc, out, err = invoke(['status', *BASE], capsys, backend_factory=fail)
    payload = json.loads(err)['error']
    assert rc == 1 and not out
    assert payload['custody'] == {
        'reason': 'owner_alive', 'owner_state': 'alive', 'lock_state': 'held',
        'evidence': 'flock', 'marker_path': details['marker_path'], 'root': ROOT,
        'engine': 'comfyui', 'helper_sha256': 'abcdef012345',
        'next_action': 'Wait for the active owner to exit, then retry.',
    }
    assert all(secret not in err for secret in ('PRIVATE_OWNER_SENTINEL', 'PRIVATE_TRANSPORT_SENTINEL',
                                                  'PRIVATE_EXCEPTION_SENTINEL'))


@pytest.mark.parametrize(('error_type', 'code'), [
    (EndpointOwnershipError, 'endpoint_ownership'), (CustodyUnresolved, 'custody_unresolved'),
])
def test_custody_errors_have_safe_fallback_messages(capsys, error_type, code):
    def fail(**kwargs):
        raise error_type('private data')
    rc, out, err = invoke(['status', *BASE], capsys, backend_factory=fail)
    payload = json.loads(err)['error']
    assert rc == 1 and not out and payload['code'] == code
    assert payload['message'] != 'Engine operation failed.' and 'private data' not in err


def test_custody_validation_rejects_untrusted_identity_and_reason():
    valid = {
        'reason': 'owner_alive', 'owner_state': 'alive', 'lock_state': 'held',
        'evidence': 'flock', 'marker_path': ROOT + '/.astrid-engine/session/session.json',
        'root': ROOT, 'engine': 'comfyui', 'helper_sha256': 'abcdef012345',
    }
    assert custody_diagnostics(valid)['reason'] == 'owner_alive'
    assert 'PRIVATE' not in custody_message(valid)
    spaced_root = '/tmp/engine root'
    spaced = dict(valid, root=spaced_root,
                  marker_path=spaced_root + '/.astrid-engine/session/session.json')
    assert custody_diagnostics(spaced)['root'] == spaced_root
    for key, value in (('reason', 'PRIVATE_REASON'), ('engine', 'comfyui\nowner_id=secret'),
                       ('root', ROOT + '\nsecret'), ('marker_path', '/tmp/private'),
                       ('helper_sha256', 'abcdef0123456789'), ('reason', []),
                       ('owner_state', {}), ('lock_state', []), ('evidence', {})):
        hostile = dict(valid, **{key: value})
        assert custody_diagnostics(hostile) is None


def test_declared_installed_entrypoint_and_module_dispatch(tmp_path):
    repo = Path(__file__).resolve().parents[3]
    script = '''
import importlib, importlib.metadata, json, sys
entry = next(e for e in importlib.metadata.distribution("astrid").entry_points if e.group == "console_scripts" and e.name == "astrid")
assert entry.value == "astrid.console:main"
fn = entry.load()
import astrid.console
assert astrid.console.__file__.startswith(sys.argv[1])
sys.argv = ["astrid", "engines", "install", "comfyui", "--root", sys.argv[2], "--dry-run"]
rc = fn()
assert not any(name == "omp" or name.startswith("omp.") or name in ("astrid.omp_agent", "astrid.core.auth") for name in sys.modules)
raise SystemExit(rc)
'''
    root = tmp_path / 'never-created'
    env = dict(os.environ, PYTHONPATH=str(repo), PYTHONDONTWRITEBYTECODE='1')
    for command in ([sys.executable, '-c', script, str(repo), str(root)],
                    [sys.executable, '-m', 'astrid', 'engines', 'install', 'comfyui', '--root', str(root), '--dry-run']):
        result = subprocess.run(command, env=env, cwd=tmp_path, text=True, capture_output=True, timeout=30)
        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)['plan']['engine'] == 'comfyui'
        assert not root.exists()


def test_default_factory_constructs_agreed_client(monkeypatch, tmp_path):
    import sys
    import time
    import types
    from astrid.core.generation.engine_execution import LocalLinuxExecutionContext
    captured = {}
    class Client:
        def __init__(self, **kw):
            captured.update(kw)
    module = types.ModuleType('astrid.core.generation.engine_custody')
    module.LinuxEngineServiceClient = Client
    monkeypatch.setitem(sys.modules, module.__name__, module)
    root = str(tmp_path / 'engine')
    context, adapter = engine_cli._default_backend(engine='comfyui', platform='linux-x86_64-cu130',
                                                   placement='local', root=root, deadline=time.monotonic() + 10)
    assert isinstance(context, LocalLinuxExecutionContext) and context.adapter is adapter
    assert captured['root'] == root and captured['engine'] == 'comfyui'
    assert len(captured['recipe_sha256']) == len(captured['helper_sha256']) == 64
    assert not (tmp_path / 'engine').exists()


def test_successful_local_install_records_its_root(capsys):
    context = _runner_fixture().FakeContext()
    def backend(**kwargs):
        context.deadline = kwargs['deadline']
        return context, context.adapter
    rc, out, _ = invoke(['install', *BASE], capsys, backend_factory=backend)
    assert rc == 0 and json.loads(out)['status'] == 'installed'
    assert recorded_engine_root('comfyui') == ROOT


def test_failed_install_records_nothing(capsys):
    def fail(**kwargs):
        raise CommandFailed('secret', step_id='source:comfyui')
    rc, _, _ = invoke(['install', *BASE], capsys, backend_factory=fail)
    assert rc == 1 and recorded_engine_root('comfyui') is None


def test_dry_run_and_runpod_install_record_nothing(capsys):
    rc, _, _ = invoke(['install', *BASE, '--dry-run'], capsys, backend_factory=lambda **kw: pytest.fail('backend'))
    assert rc == 0 and recorded_engine_root('comfyui') is None
    class RunpodContext(_runner_fixture().FakeContext):
        placement = 'runpod'
    context = RunpodContext()
    def backend(**kwargs):
        context.deadline = kwargs['deadline']
        return context, context.adapter
    rc, out, _ = invoke(['install', *BASE, '--placement', 'runpod'], capsys, backend_factory=backend)
    assert rc == 0 and json.loads(out)['status'] == 'installed'
    assert recorded_engine_root('comfyui') is None


def test_fuse_workspace_custody_install_refuses_a_777_directory_before_any_backend(tmp_path, capsys):
    root = tmp_path / 'engine'
    custody = root / '.astrid-engine'
    custody.mkdir(parents=True)
    custody.chmod(0o777)
    code, _, err = invoke(['install', 'comfyui', '--root', str(root)], capsys,
                          backend_factory=lambda **kwargs: pytest.fail('backend built for an unsafe custody directory'))
    assert code == 1 and json.loads(err)['error']['code'] == 'custody_not_owner_only'
    assert '/workspace' in err and 'FUSE-unsafe' in err
    details = json.loads(err)['error']['custody']
    assert details['marker_path'] == str(root / '.astrid-engine/session/session.json')
    assert details['helper_sha256'] == 'unknown' and details['lock_state'] == 'unknown'
    assert details['evidence'] == 'none' and details['next_action']
    assert recorded_engine_root('comfyui') is None


def test_fuse_workspace_custody_owner_only_directory_passes_the_preflight(tmp_path, capsys):
    root = tmp_path / 'engine'
    custody = root / '.astrid-engine'
    custody.mkdir(parents=True)
    custody.chmod(0o700)
    reached = []
    def backend(**kwargs):
        reached.append(kwargs['root'])
        raise CommandFailed('stop after preflight', step_id='preflight')
    _, _, err = invoke(['install', 'comfyui', '--root', str(root)], capsys, backend_factory=backend)
    assert reached == [str(root)] and 'custody_not_owner_only' not in err



def test_last_explicit_install_drives_implicit_install_status_and_run(tmp_path, monkeypatch, capsys):
    from astrid.core.generation.engine_contracts import HealthEvidence
    from astrid.core.generation.engine_local_endpoint import local_engine_endpoint

    monkeypatch.delenv('ASTRID_ENGINE_ROOT', raising=False)
    roots = [str(tmp_path / 'first'), str(tmp_path / 'second')]
    seen = []
    def backend(**kwargs):
        seen.append(kwargs['root'])
        return object(), object()
    monkeypatch.setattr(engine_cli, 'install_engine', lambda *args, **kwargs: InstallResult(status='installed'))
    monkeypatch.setattr(engine_cli, 'engine_status', lambda *args, **kwargs: None)
    run_roots = []
    def status(engine, **kwargs):
        run_roots.append(kwargs['root'])
        return SimpleNamespace(status='installed', health=HealthEvidence('healthy', '2026-10-28T00:00:00Z', 'ab' * 32, True))
    for root in roots:
        rc, _, err = invoke(['install', 'comfyui', '--root', root], capsys, backend_factory=backend)
        assert rc == 0, err
        assert recorded_engine_root('comfyui') == root
        rc, _, err = invoke(['status', 'comfyui'], capsys, backend_factory=backend)
        assert rc == 0, err
        receipt = Path(root) / '.astrid-engine' / 'install.json'
        receipt.parent.mkdir(parents=True, mode=0o700)
        receipt.write_text('{}')
        local = local_engine_endpoint(context=object(), status=status)
        assert run_roots[-1] == root
        assert local.endpoint.attestation.install_receipt_path == str(receipt)

    rc, _, err = invoke(['install', 'comfyui'], capsys, backend_factory=backend)
    assert rc == 0, err
    assert seen == [roots[0], roots[0], roots[1], roots[1], roots[1]]
    assert run_roots == roots


def test_implicit_local_root_without_registration_uses_default(monkeypatch, capsys):
    from astrid.core.generation.engine_local_endpoint import EngineNotInstalled, local_engine_endpoint

    monkeypatch.delenv('ASTRID_ENGINE_ROOT', raising=False)
    expected = str(Path.home() / '.astrid-data' / 'engines' / 'comfyui')
    seen = []
    def backend(**kwargs):
        seen.append(kwargs['root'])
        return object(), object()
    monkeypatch.setattr(engine_cli, 'install_engine', lambda *args, **kwargs: InstallResult(status='failed'))
    monkeypatch.setattr(engine_cli, 'engine_status', lambda *args, **kwargs: None)
    for command in ('status', 'install'):
        rc, _, err = invoke([command, 'comfyui'], capsys, backend_factory=backend)
        assert rc == 0, err
    def status(engine, **kwargs):
        seen.append(kwargs['root'])
        return None
    with pytest.raises(EngineNotInstalled):
        local_engine_endpoint(context=object(), status=status)
    assert seen == [expected, expected, expected]


def test_implicit_cli_root_prefers_record_to_environment(monkeypatch, tmp_path, capsys):
    from astrid.core.generation.engine_local_endpoint import record_engine_root

    registered = str(tmp_path / 'registered')
    record_engine_root('comfyui', registered)
    override = str(tmp_path / 'override')
    monkeypatch.setenv('ASTRID_ENGINE_ROOT', override)
    rc, out, err = invoke(['install', 'comfyui', '--dry-run'], capsys)
    assert rc == 0, err
    assert json.loads(out)['plan']['root'] == registered


def test_only_successful_explicit_local_installs_change_registration(monkeypatch, tmp_path, capsys):
    from astrid.core.generation.engine_local_endpoint import record_engine_root

    engine = 'comfyui'
    original = str(tmp_path / 'original')
    other = str(tmp_path / 'other')
    record_engine_root(engine, original)
    seen = []
    def backend(**kwargs):
        seen.append(kwargs['root'])
        return object(), object()
    monkeypatch.setattr(engine_cli, 'install_engine', lambda *args, **kwargs: InstallResult(status='failed'))
    rc, _, _ = invoke(['install', engine, '--root', other], capsys, backend_factory=backend)
    assert rc == 0 and recorded_engine_root(engine) == original
    def fail(*args, **kwargs):
        raise CommandFailed('install failed')
    monkeypatch.setattr(engine_cli, 'install_engine', fail)
    rc, _, _ = invoke(['install', engine, '--root', other], capsys, backend_factory=backend)
    assert rc == 1 and recorded_engine_root(engine) == original
    monkeypatch.setattr(engine_cli, 'engine_status', lambda *args, **kwargs: None)
    rc, _, _ = invoke(['status', engine, '--root', other], capsys, backend_factory=backend)
    assert rc == 0 and seen == [other, other, other]
    assert recorded_engine_root(engine) == original

    # An implicit successful install uses a fallback but must not create a record.
    (Path.home() / '.astrid-data' / 'engines' / f'{engine}.root.json').unlink()
    monkeypatch.setenv('ASTRID_ENGINE_ROOT', other)
    monkeypatch.setattr(engine_cli, 'install_engine', lambda *args, **kwargs: InstallResult(status='installed'))
    rc, _, _ = invoke(['install', engine], capsys, backend_factory=backend)
    assert rc == 0 and seen[-1] == other and recorded_engine_root(engine) is None


def test_qualified_selection_records_the_bare_engine_run_path_resolves(monkeypatch, tmp_path, capsys):
    """A ``<owner>.<engine>`` selection records the bare engine run-path resolution looks up.

    The declaring owner is selection provenance; the local install and endpoint identity is the
    bare engine ``InstallPlan.engine`` carries. A record keyed by the dotted name would be
    invisible to the callers that look the root up by the bare engine, so it collapses to the stem.
    """
    from astrid.core.generation.engine_contracts import UnsafePathError
    from astrid.core.generation.engine_local_endpoint import default_engine_root, record_engine_root

    monkeypatch.delenv('ASTRID_ENGINE_ROOT', raising=False)
    engines = tmp_path / 'engines'
    monkeypatch.setattr('astrid.core.generation.engine_local_endpoint._engines_dir', lambda: engines)
    root = str(tmp_path / 'engine')

    context = _runner_fixture().FakeContext(root)
    def backend(**kwargs):
        context.deadline = kwargs['deadline']
        return context, context.adapter
    rc, out, err = invoke(['install', 'vibecomfy.comfyui', '--root', root], capsys, backend_factory=backend)
    assert rc == 0, err
    assert json.loads(out)['status'] == 'installed'
    # Run-path resolution and the pack host look the root up by the bare engine.
    assert recorded_engine_root('comfyui') == root
    assert recorded_engine_root('vibecomfy.comfyui') == root
    assert (engines / 'comfyui.root.json').is_file()
    assert not (engines / 'vibecomfy.comfyui.root.json').exists()

    # Without a record the fallback root is the bare engine directory, never the dotted name.
    (engines / 'comfyui.root.json').unlink()
    assert default_engine_root('vibecomfy.comfyui') == str(engines / 'comfyui')

    # A malformed id is still refused, never canonicalised into a record.
    for malformed in ('a.b.c', '.comfyui', 'comfyui.', 'ComfyUI'):
        with pytest.raises(UnsafePathError):
            record_engine_root(malformed, root)
        assert recorded_engine_root(malformed) is None


def test_failed_engine_command_prints_fixed_reason_without_command_output(capsys):
    """The install log names the failed check without copying command output."""
    def fail(**kwargs):
        error = CommandFailed('engine command exited with a nonzero status', step_id='environment:comfy')
        error.command_output = {'argv': ['uv', 'pip', 'install', '-r', 'support.lock'], 'exit_code': 2,
                                'stdout': 'Resolved 183 packages\n',
                                'stderr': 'error: no wheel for comfy-kitchen==0.2.35 on this platform\n',
                                'truncated': False}
        raise error
    rc, out, err = invoke(['install', *BASE], capsys, backend_factory=fail)
    assert rc == 1 and not out
    assert json.loads(err)['error'] == {'code': 'command_failed', 'step': 'environment:comfy', 'retryable': False,
                                       'recovery_handle': None, 'message': 'Engine operation failed.',
                                       'reason': 'engine command exited with a nonzero status'}
    assert 'support.lock' not in err and 'Resolved 183 packages' not in err and 'comfy-kitchen' not in err


# These profiles are CPU contract fixtures, not a production Linux measurement.
@pytest.fixture
def measured_managed_offer(tmp_path, monkeypatch):
    from astrid.core.generation.engine_recipe import recipe_digest, load_recipe
    root = tmp_path.resolve() / 'stage'
    temp = tmp_path.resolve() / 'scratch'
    temp.mkdir()
    previous = tmp_path.resolve() / 'last-working'
    previous.mkdir()
    (previous / 'keep').write_bytes(b'last working bytes')
    monkeypatch.setattr(engine_cli, '_linux_supported', lambda plan: True)
    monkeypatch.setattr(engine_cli, '_managed_locations', lambda plan: {'root': plan.root, 'temp': str(temp)})
    monkeypatch.setattr('astrid.core.generation.engine_local_endpoint.default_engine_root', lambda engine: str(previous))
    monkeypatch.delenv('ASTRID_INSTALL_UV', raising=False)
    components = dict(download_bytes=10, unpack_bytes=20, environment_bytes=30,
                      model_bytes=0, cleanup_reserve_bytes=4, concurrent_bytes=6)
    profile = dict(recipe_sha256=recipe_digest(load_recipe('comfyui', 'linux-x86_64-cu130')),
                   receipt_sha256='ab' * 32, measured_seconds=50, estimated_seconds=60,
                   retained_working_copy_sample_bytes=200, bootstrap_kind='system_pip',
                   locations={'root': dict(components), 'temp': dict(components)})
    monkeypatch.setattr(engine_cli, '_LINUX_MANAGED_MEASUREMENT', profile)
    free = {'root': 1000, 'temp': 1000}
    devices = {'root': 1, 'temp': 2}
    def anchor(path):
        role = 'temp' if path == str(temp) else 'root'
        actual = str(temp) if role == 'temp' else str(root) if root.is_dir() else str(root.parent)
        return actual, devices[role], 1, free[role]
    monkeypatch.setattr(engine_cli, '_disk_anchor', anchor)
    return SimpleNamespace(root=root, previous=previous, temp=temp, profile=profile,
                           free=free, devices=devices, args=['install', 'comfyui', '--root', str(root)])


def managed_preview(case, capsys):
    rc, out, err = invoke(case.args + ['--dry-run'], capsys,
                          backend_factory=lambda **kw: pytest.fail('preview built backend'))
    assert rc == 0 and not err
    return json.loads(out)['managed_offer']


def test_unmeasured_managed_preview_does_not_offer_floor_as_peak(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(engine_cli, '_linux_supported', lambda plan: True)
    monkeypatch.setattr(engine_cli, '_LINUX_MANAGED_MEASUREMENT', None)
    root = tmp_path / 'missing'
    args = ['install', 'comfyui', '--root', str(root)]
    rc, out, err = invoke(args + ['--dry-run'], capsys, backend_factory=lambda **kw: pytest.fail('backend'))
    offer = json.loads(out)['managed_offer']
    assert rc == 0 and not err and not root.exists()
    assert offer['reason'] == 'measurement_unavailable' and not offer['available']
    assert offer['offer_sha256'] is None and offer['estimated_seconds'] is None
    assert offer['peak_additional_bytes'] is None and offer['model_download_bytes'] == 0
    assert offer['size_basis'] == 'unmeasured'
    rc, out, err = invoke(args + ['--apply', 'ab' * 32], capsys,
                          backend_factory=lambda **kw: pytest.fail('unmeasured apply'))
    assert rc == 1 and not out and json.loads(err)['error']['reason'] == 'measurement_unavailable'
    assert not root.exists()


def test_managed_volume_peak_and_digest_are_separate_from_free_space(measured_managed_offer, capsys):
    case = measured_managed_offer
    # R279.2 Option A: only a qualified `<owner>.<engine>` run (or an explicit
    # `--selection-sha256`) binds the previewed contribution; a bare-engine dry-run
    # resolves the recipe alone. Exercise the qualified path here so the offer's
    # `--selection-sha256` binding stays covered.
    case.args = ['install', 'vibecomfy.comfyui', '--root', str(case.root)]
    offer = managed_preview(case, capsys)
    assert offer['available'] and offer['cost_usd'] == 0 and offer['models_included'] is False
    assert offer['location'] == str(case.root) and offer['estimated_seconds'] == 60
    assert offer['peak_additional_bytes'] == 140 and offer['previous_root'] == str(case.previous)
    assert offer['size_basis'] == 'receipt_derived_bounds'
    assert [row['required_bytes'] for row in offer['volumes']] == [70, 70]
    assert offer['retained_working_copy_sample_bytes'] == 200
    assert offer['apply_argv'][-2:] == ['--apply', offer['offer_sha256']]
    assert offer['apply_argv'][3] == 'vibecomfy.comfyui'
    assert offer['apply_argv'][-4] == '--selection-sha256'
    case.free['temp'] = 69
    blocked = managed_preview(case, capsys)
    assert not blocked['available'] and blocked['reason'] == 'insufficient_disk'
    assert blocked['offer_sha256'] == offer['offer_sha256']
    assert blocked['apply_argv'] is None and not case.root.exists()
    case.free['temp'] = 1000
    case.devices['temp'] = 1
    combined = managed_preview(case, capsys)
    assert combined['available'] and combined['offer_sha256'] != offer['offer_sha256']
    assert len(combined['volumes']) == 1 and combined['volumes'][0]['required_bytes'] == 140
    case.free['temp'] = 139
    assert managed_preview(case, capsys)['reason'] == 'insufficient_disk'


def test_a_pure_selection_owner_does_not_move_the_managed_offer_token(measured_managed_offer, monkeypatch, capsys):
    """Plan 12 W1: `owner` is selection provenance, not recipe content.

    It is excluded from the canonical serialization, so `recipe_sha256` already
    determines the installed bytes; a different declaring pack is a byte-identical
    offer and must not invalidate the outstanding `--apply` token.
    """
    from dataclasses import replace
    case = measured_managed_offer
    digest = managed_preview(case, capsys)['offer_sha256']
    real = engine_cli.plan_install
    monkeypatch.setattr(engine_cli, 'plan_install',
                        lambda *args, **kwargs: replace(real(*args, **kwargs), owner='another-pack'))
    assert managed_preview(case, capsys)['offer_sha256'] == digest


@pytest.mark.parametrize('change', ['duration', 'budget', 'capacity', 'foreign'])
def test_managed_apply_rejects_changed_offer_before_backend(measured_managed_offer, monkeypatch, capsys, change):
    case = measured_managed_offer
    digest = managed_preview(case, capsys)['offer_sha256']
    if change == 'duration':
        case.profile['estimated_seconds'] += 1
    elif change == 'budget':
        case.profile['locations']['root']['unpack_bytes'] += 1
    elif change == 'capacity':
        case.free['temp'] = 1
    else:
        case.root.mkdir()
        (case.root / 'foreign').write_bytes(b'not ours')
    rc, out, err = invoke(case.args + ['--apply', digest], capsys,
                          backend_factory=lambda **kw: pytest.fail('refused apply reached backend'))
    expected = {'duration': 'offer_changed', 'budget': 'offer_changed',
                'capacity': 'insufficient_disk', 'foreign': 'root_not_owned_or_empty'}[change]
    assert rc == 1 and not out and json.loads(err)['error']['reason'] == expected
    assert (case.previous / 'keep').read_bytes() == b'last working bytes'
    if change == 'foreign':
        assert list(case.root.iterdir()) == [case.root / 'foreign']
        assert (case.root / 'foreign').read_bytes() == b'not ours'
    else:
        assert not case.root.exists()


def test_managed_apply_passes_exact_digest_and_rechecks_before_transaction(measured_managed_offer, monkeypatch, capsys):
    case = measured_managed_offer
    digest = managed_preview(case, capsys)['offer_sha256']
    seen = []
    def install(plan, *, context, adapter, deadline, managed_offer_sha256, before_managed_install):
        assert managed_offer_sha256 == digest and plan.root == str(case.root)
        case.free['temp'] = 1
        before_managed_install()
        pytest.fail('lost capacity was accepted')
    monkeypatch.setattr(engine_cli, 'install_engine', install)
    monkeypatch.setattr('astrid.core.generation.engine_local_endpoint.record_engine_root',
                        lambda *a: pytest.fail('failed install changed selection'))
    rc, out, err = invoke(case.args + ['--apply', digest], capsys,
                          backend_factory=lambda **kw: (seen.append(kw) or object(), object()))
    assert rc == 1 and not out and json.loads(err)['error']['reason'] == 'insufficient_disk'
    assert len(seen) == 1 and not case.root.exists()
    assert (case.previous / 'keep').read_bytes() == b'last working bytes'


def test_managed_repeat_is_receipt_only_and_requires_exact_digest(measured_managed_offer, monkeypatch, capsys):
    case = measured_managed_offer
    digest = managed_preview(case, capsys)['offer_sha256']
    case.root.mkdir()
    monkeypatch.setattr(engine_cli, '_managed_root_state', lambda *a, **kw: ('installed', digest))
    monkeypatch.setattr('astrid.core.generation.engine_local_endpoint.record_engine_root',
                        lambda *a: pytest.fail('receipt-only repeat changed selection'))
    def no_backend(**kw):
        pytest.fail('completed receipt repeat built a backend')
    rc, out, err = invoke(case.args + ['--apply', digest], capsys, backend_factory=no_backend)
    assert rc == 0 and not err
    result = json.loads(out)
    assert result['status'] == 'already_installed' and result['basis'] == 'install_receipt'
    assert result['live_verified'] is False
    assert result['next_argv'] == ['astrid', 'engines', 'status', 'comfyui', '--platform',
                                   'linux-x86_64-cu130', '--placement', 'local', '--root', str(case.root)]
    rc, out, err = invoke(case.args + ['--apply', '00' * 32], capsys, backend_factory=no_backend)
    assert rc == 1 and not out and json.loads(err)['error']['reason'] == 'already_installed'
    assert not list(case.root.iterdir())
    assert (case.previous / 'keep').read_bytes() == b'last working bytes'
