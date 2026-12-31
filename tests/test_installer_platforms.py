"""Service contracts and native command boundaries, exercised without OS services."""
import io
import json
import os
import plistlib
import subprocess
import sys
import tarfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

from astrid.installer import service, tools
from astrid.installer.backend import Backend
from astrid.installer.core import Version, read_json, write_json

FIXTURES = Path(__file__).parent / 'fixtures/installer'


def sample(system='linux'):
    root = PureWindowsPath('C:/Astrid/versions/v1') if system == 'win32' else Path('/astrid/versions/v1')
    python = root / ('py/Scripts/python.exe' if system == 'win32' else 'py/bin/python')
    version = Version(root, python, root / 'profile.json', {'PATH': 'C:\\Astrid\\tools;C:\\Windows\\System32' if system == 'win32' else '/astrid/tools:/usr/bin:/bin', 'PYTHONUTF8': '1'})
    data = PureWindowsPath('C:/Astrid Data') if system == 'win32' else Path('/astrid data')
    log = PureWindowsPath('C:/Astrid/logs/install.log') if system == 'win32' else Path('/logs/install.log')
    return version, data, log


def test_bun_build_environment_scrubs_ambient_policy_but_keeps_explicit_cache_and_ca(tmp_path, monkeypatch):
    ambient = {
        "BUN_INSTALL_GLOBAL_DIR": str(tmp_path / "outside"),
        "BUN_INSTALL_BIN": str(tmp_path / "outside-bin"),
        "BUN_CONFIG_NO_VERIFY": "1", "BUN_CONFIG_SKIP_LOAD_LOCKFILE": "1",
        "BUN_CONFIG_SKIP_SAVE_LOCKFILE": "1", "BUN_INSTALL_GLOBAL_STORE": "1",
        "BUN_INSTALL_CACHE_DIR": str(tmp_path / "ambient-cache"),
        "BUN_OPTIONS": "--preload=/outside/bun.ts", "NODE_OPTIONS": "--require=/outside/node.js",
        "HTTPS_PROXY": "http://proxy.invalid:8080", "NODE_EXTRA_CA_CERTS": "/chosen/ca.pem",
    }
    for key, value in ambient.items():
        monkeypatch.setenv(key, value)
    captured = []

    def execute(argv, **kwargs):
        captured.append(kwargs["env"])
        return subprocess.CompletedProcess(argv, 0, stdout="done")

    monkeypatch.setattr("astrid.installer.backend.subprocess.run", execute)
    backend = Backend(tmp_path / "program", tmp_path / "install.log", tmp_path / "uv")
    controlled = {"BUN_INSTALL_GLOBAL_DIR": str(tmp_path / "owned/global"),
                  "BUN_INSTALL_BIN": str(tmp_path / "owned/bin"),
                  "BUN_INSTALL_CACHE_DIR": str(tmp_path / "chosen-cache")}
    assert backend.run(["bun", "link"], extra_env=controlled, clean_bun_env=True) == "done"
    assert {key: value for key, value in captured[0].items() if key.startswith("BUN_")} == controlled
    assert "NODE_OPTIONS" not in captured[0]
    assert captured[0]["HTTPS_PROXY"] == ambient["HTTPS_PROXY"]
    assert captured[0]["NODE_EXTRA_CA_CERTS"] == ambient["NODE_EXTRA_CA_CERTS"]
    assert backend.run(["another-command"]) == "done"
    assert all(captured[1][key] == value for key, value in ambient.items())


def _runtime_argv(script):
    # The service command binds the Runtime argv before selecting the compatible main() signature.
    import ast
    tree = ast.parse(script)
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == '_args' for t in node.targets):
            return ast.literal_eval(node.value)
    raise AssertionError('the launch script does not bind Runtime argv')


def _service_envelope(rendered, system):
    """Freeze the platform service shape without coupling it to the live prelude.

    ``service.render`` deliberately embeds the current installer admission
    prelude.  That prelude has its own custody and recovery coverage; keeping
    it in these release-0 envelope snapshots would make an unrelated custody
    change look like a platform-definition regression.
    """
    if system == 'darwin':
        value = plistlib.loads(rendered.encode())
        arguments = value['ProgramArguments']
        assert len(arguments) == 6 and arguments[4] == '-c'
        arguments[5] = '<installer-launch-prelude>'
        return plistlib.dumps(value).decode()
    if system == 'linux':
        prefix, separator, remaining = rendered.partition('"-c" "')
        prelude, boundary, suffix = remaining.partition('"\nEnvironment=')
        assert separator and prelude and boundary
        return prefix + '"-c" "<installer-launch-prelude>"\nEnvironment=' + suffix
    prefix, separator, remaining = rendered.partition(' -c "')
    prelude, boundary, suffix = remaining.partition('"</Arguments>')
    assert separator and prelude and boundary
    return prefix + ' -c "<installer-launch-prelude>"</Arguments>' + suffix


@pytest.mark.parametrize('system,fixture', [('darwin','launchd.plist'), ('linux','systemd.service'), ('win32','task.xml')])
def test_service_definitions_match_reviewed_snapshots(system, fixture):
    version, data, log = sample(system)
    rendered = service.render(system, version, data, log, user='S-1-5-21-1234', home=Path('/Users/astrid-test'))
    if system == 'win32':
        root = ET.fromstring(rendered)
        ns = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}
        boundary = root.find('t:Triggers/t:TimeTrigger/t:StartBoundary', ns)
        if boundary is not None:
            rendered = rendered.replace(boundary.text, '2000-01-01T00:00:00+00:00')
    assert _service_envelope(rendered, system) == _service_envelope(
        (FIXTURES / fixture).read_text(encoding='utf-8'), system)
    assert 'npm' not in rendered and 'pack_host' not in rendered and 'chat' not in rendered
    assert 'runtime-service.log' in rendered and 'install.log' not in rendered


def test_launchd_is_foreground_keepalive_with_explicit_environment():
    version, data, log = sample('darwin')
    value = plistlib.loads(service.render('darwin', version, data, log).encode())
    assert value['KeepAlive'] == {'SuccessfulExit': False} and value['RunAtLoad'] is True
    arguments = value['ProgramArguments']
    assert arguments[:5] == [str(version.python), '-X', 'utf8', '-I', '-c']
    assert _runtime_argv(arguments[5]) == ['run', '--profile', 'astrid', '--data-root', str(data), '--source-manifest', str(version.profile)]
    assert value['EnvironmentVariables']['PATH'] == version.env['PATH']


def test_launchd_pins_the_install_time_home(tmp_path):
    version, data, log = sample('darwin')
    install_home = tmp_path / 'install-home'
    value = plistlib.loads(service.render('darwin', version, data, log, home=install_home).encode())
    assert value['EnvironmentVariables']['HOME'] == str(install_home)


def test_systemd_install_and_update_pin_personal_packs_home(tmp_path, monkeypatch):
    from astrid.personal_packs_root import resolve_personal_packs_root

    install_home = tmp_path / 'install home %'
    monkeypatch.setenv('HOME', str(install_home))
    expected = resolve_personal_packs_root()
    svc = service.Service(tmp_path / 'program', tmp_path / 'log', Mock(return_value=''),
                          home=install_home, system='linux')
    svc.systemd = Mock(return_value=True)
    svc.autostart_enabled = Mock(return_value=True)
    version, data, _ = sample()
    for attempt in range(2):
        if attempt:
            # An existing pre-fix unit is regenerated during an update.
            svc.path.write_text('\n'.join(line for line in svc.path.read_text().splitlines()
                                          if not line.startswith('Environment="HOME=')) + '\n')
        svc.register(version, data)
        unit = svc.path.read_text()
        assert 'Environment=' + service.systemd_quote('HOME=' + str(install_home)) in unit
        # Evaluate the value carried by the generated unit under a different manager HOME.
        line = next(line for line in unit.splitlines() if line.startswith('Environment="HOME='))
        import shlex
        binding = shlex.split(line[len('Environment='):])[0].replace('%%', '%')
        monkeypatch.setenv('HOME', '/different-manager-home')
        monkeypatch.setenv(*binding.split('=', 1))
        assert resolve_personal_packs_root() == expected


def test_windows_task_pins_userprofile_for_personal_packs(tmp_path, monkeypatch):
    import ntpath
    version, data, log = sample('win32')
    install_home = tmp_path / "install home"
    xml = service.render('win32', version, data, log, home=install_home)
    root = ET.fromstring(xml)
    ns = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}
    arguments = root.findtext('t:Actions/t:Exec/t:Arguments', namespaces=ns)
    assert f"os.environ['USERPROFILE']={str(install_home)!r}" in arguments
    monkeypatch.setenv('USERPROFILE', str(install_home))
    assert ntpath.expanduser('~') == str(install_home)


def _darwin_service(tmp_path, process_home):
    svc = service.Service(tmp_path / 'program', tmp_path / 'log', Mock(return_value=''),
                          home=process_home, system='darwin')
    svc.env_file = tmp_path / 'program' / 'service-env.json'
    return svc


def test_launchd_update_keeps_the_pinned_install_home(tmp_path):
    version, data, log = sample('darwin')
    install_home, update_home = tmp_path / 'install-home', tmp_path / 'launchd-home'
    svc = _darwin_service(tmp_path, update_home)
    svc.path.parent.mkdir(parents=True)
    svc.path.write_bytes(service.render('darwin', version, data, log, home=install_home).encode())
    assert svc._launch_home() == install_home


def test_launchd_plist_from_before_the_pin_is_rewritten_with_home(tmp_path):
    version, data, log = sample('darwin')
    update_home = tmp_path / 'launchd-home'
    svc = _darwin_service(tmp_path, update_home)
    svc.path.parent.mkdir(parents=True)
    old = plistlib.loads(service.render('darwin', version, data, log, home=tmp_path / 'x').encode())
    del old['EnvironmentVariables']['HOME']
    svc.path.write_bytes(plistlib.dumps(old))
    assert svc._launch_home() == update_home
    svc.settings = Mock(return_value={})
    svc.autostart_enabled = Mock(return_value=True)
    svc.run = Mock(return_value='')
    svc.register(version, data)
    rewritten = plistlib.loads(svc.path.read_bytes())
    assert rewritten['EnvironmentVariables']['HOME'] == str(update_home)


def test_launchd_operations_use_runtime_posix_user_identity(tmp_path, monkeypatch):
    current_user = Mock(return_value=501)
    monkeypatch.setattr(service.platform, 'current_user', current_user)
    runner = Mock(return_value='')
    manager = service.Service(tmp_path / 'program', tmp_path / 'log', runner,
                              home=tmp_path, system='darwin')
    version, data, _ = sample('darwin')
    manager.register(version, data)
    assert manager.start()
    with pytest.raises(RuntimeError, match='C1 stop callback'):
        manager.disable()
    target = f'gui/501/{service.LABEL}'
    assert [call.args[0] for call in runner.call_args_list] == [
        ['launchctl', 'bootstrap', 'gui/501', manager.path],
        ['launchctl', 'kickstart', target],
    ]
    assert current_user.call_count == 2


def test_windows_task_settings_and_no_console_executable():
    version, data, log = sample('win32')
    root = ET.fromstring(service.render('win32', version, data, log, user='S-1-5-21-1234'))
    ns = {'t': 'http://schemas.microsoft.com/windows/2004/02/mit/task'}
    def field(path):
        return root.find(path, ns).text
    assert field('t:Settings/t:ExecutionTimeLimit') == 'PT0S'
    assert field('t:Settings/t:DisallowStartIfOnBatteries') == 'false'
    assert field('t:Settings/t:StopIfGoingOnBatteries') == 'false'
    assert field('t:Settings/t:MultipleInstancesPolicy') == 'IgnoreNew'
    assert field('t:Principals/t:Principal/t:LogonType') == 'InteractiveToken'
    assert field('t:Principals/t:Principal/t:RunLevel') == 'LeastPrivilege'
    assert field('t:Triggers/t:LogonTrigger/t:UserId') == 'S-1-5-21-1234'
    logon = root.find('t:Triggers/t:LogonTrigger', ns)
    assert [child.tag.rsplit('}', 1)[-1] for child in logon] == ['Enabled', 'UserId']
    assert root.find('t:Triggers/t:LogonTrigger/t:Repetition', ns) is None
    assert root.find('t:Triggers/t:TimeTrigger', ns) is None
    assert root.find('t:Settings/t:RestartOnFailure/t:Interval', ns).text == 'PT1M'
    assert root.find('t:Settings/t:RestartOnFailure/t:Count', ns).text == '999'
    assert field('t:Actions/t:Exec/t:Command').endswith('pythonw.exe')
    arguments = field('t:Actions/t:Exec/t:Arguments')
    assert '-X utf8 -I -c' in arguments
    assert 'os.environ.update' in arguments and 'astrid_runtime.cli' in arguments
    assert 'open(' in arguments and 'encoding=' in arguments
    xml = service.render('win32', version, data, log)
    assert xml.startswith('<Task ')
    assert '<?xml' not in xml
    assert 'Hidden' not in service.render('win32', version, data, log)
    assert 'Hidden' not in xml


def test_systemd_quotes_spaces_percent_dollar_and_supply_tool_path():
    version, data, log = sample()
    version = Version(version.root, Path('/astrid %v $x/py/bin/python'), version.profile, version.env)
    unit = service.render('linux', version, data, log)
    assert 'ExecStart="/astrid %%v $$x/py/bin/python"' in unit
    assert "'--data-root', '/astrid data'" in unit
    assert 'Environment="PATH=/astrid/tools:/usr/bin:/bin"' in unit
    assert 'Restart=on-failure' in unit
    assert 'WantedBy=default.target' in unit


def test_non_systemd_fallback_is_explicit_and_requests_runtime_start(tmp_path):
    runner = Mock(side_effect=FileNotFoundError('systemctl'))
    lines = []
    manager = service.Service(tmp_path / 'program', tmp_path / 'log', runner, home=tmp_path, system='linux', say=lines.append)
    version = Version(tmp_path / 'program/versions/v1', tmp_path / 'python', tmp_path / 'profile', {'PATH': '/tools:/bin'})
    manager.register(version, tmp_path / 'data')
    assert manager.start() is False
    assert lines == [service.UNSUPERVISED_WARNING]
    assert "does not restart after a crash" in lines[0]
    assert "reboot" in lines[0] and "external supervisor" in lines[0]
    assert read_json(manager.selection)['data_root'] == str(tmp_path / 'data')
    assert 'version' not in read_json(manager.selection)
    assert not (service.default_program_root(tmp_path, 'linux') / 'service.json').exists()


def test_task_registration_is_no_profile_and_failure_is_not_hidden(tmp_path):
    runner = Mock(side_effect=subprocess.CalledProcessError(1, 'powershell'))
    manager = service.Service(tmp_path / 'program', tmp_path / 'log', runner, home=tmp_path, system='win32')
    with pytest.raises(subprocess.CalledProcessError):
        manager.powershell('Register-ScheduledTask')
    argv = runner.call_args.args[0]
    assert '-NoProfile' in argv and '-ExecutionPolicy' in argv
    assert "$ErrorActionPreference='Stop'" in argv[-1]


def test_service_record_preserves_an_unavailable_workspace_instead_of_falling_back(tmp_path):
    manager = service.Service(tmp_path / 'program', tmp_path / 'log', Mock(), home=tmp_path, system='linux')
    write_json(manager.selection, {'owner': service.LABEL, 'data_root': str(tmp_path / 'offline-drive')})
    assert manager.recorded()['data_root'] == str(tmp_path / 'offline-drive')


def test_ffmpeg_probe_checks_every_required_encoder_and_analysis_filter():
    encoders = '\n'.join(' V..... ' + name + ' description' for name in tools.ENCODERS)
    filters = '\n'.join(' ... ' + name + ' description' for name in tools.FILTERS)
    tools.probe_ffmpeg(encoders, filters)
    for name in tools.ENCODERS | tools.FILTERS:
        with pytest.raises(ValueError, match=name):
            tools.probe_ffmpeg(encoders.replace(name, 'absent'), filters.replace(name, 'absent'))
    with pytest.raises(ValueError, match='libx264'):
        tools.probe_ffmpeg('ffmpeg version 7.0.2', 'ffmpeg version 7.0.2')


@pytest.mark.parametrize('name', ['../escape', '/absolute', 'C:/windows', 'safe\\..\\escape'])
def test_downloaded_archives_cannot_escape_owned_staging_directory(tmp_path, name):
    archive = tmp_path / 'payload.zip'
    with zipfile.ZipFile(archive, 'w') as bundle:
        bundle.writestr(name, 'payload')
    with pytest.raises(ValueError, match='Unsafe archive'):
        tools.extract(archive, tmp_path / 'extract')
    assert not (tmp_path / 'escape').exists()


def test_tar_never_materializes_links_and_keeps_official_node_npm_entrypoint(tmp_path):
    archive = tmp_path / 'node.tar.gz'
    with tarfile.open(archive, 'w:gz') as bundle:
        entry = tarfile.TarInfo('node/bin/npm')
        entry.type = tarfile.SYMTYPE
        entry.linkname = '../lib/node_modules/npm/bin/npm-cli.js'
        bundle.addfile(entry)
        entry = tarfile.TarInfo('node/lib/node_modules/npm/bin/npm-cli.js')
        entry.size = 4
        bundle.addfile(entry, io.BytesIO(b'npm!'))
    tools.extract(archive, tmp_path / 'extract')
    assert not (tmp_path / 'extract/node/bin/npm').exists()
    assert tools.binary(tmp_path / 'extract', 'npm-cli.js').read_bytes() == b'npm!'


def test_uninstall_only_removes_owned_files_and_reports_windows_lock_residue(tmp_path, monkeypatch):
    program, data = tmp_path / 'program', tmp_path / 'data'
    program.mkdir()
    data.mkdir()
    sentinel = data / 'film'
    sentinel.write_text('keep')
    backend = Backend(program, tmp_path / 'log', tmp_path / 'uv')
    with pytest.raises(ValueError, match='unowned'):
        backend.remove(program, data, delete_data=False)
    write_json(program / 'install.json', {'owner': service.LABEL})
    (program / 'versions').mkdir()
    monkeypatch.setattr('shutil.rmtree', Mock(side_effect=PermissionError('locked DLL')))
    assert backend.remove(program, data, delete_data=False) == [program / 'versions']
    assert read_json(program / 'install.json')['owner'] == service.LABEL
    assert sentinel.read_text() == 'keep'


def test_backend_native_failures_reach_transaction_and_log_details(tmp_path, monkeypatch):
    backend = Backend(tmp_path / 'program', tmp_path / 'install.log', tmp_path / 'uv')
    monkeypatch.setattr(subprocess, 'run', Mock(return_value=subprocess.CompletedProcess(['tool'], 19, 'failure details')))
    with pytest.raises(subprocess.CalledProcessError) as error:
        backend.run(['tool'])
    assert error.value.returncode == 19
    assert 'failure details' in (tmp_path / 'install.log').read_text()


def test_stage_service_declaration_uses_candidate_and_preserves_chat_settings(tmp_path, monkeypatch):
    backend = Backend(tmp_path / 'program', tmp_path / 'install.log', tmp_path / 'uv')
    old_command = tmp_path / 'old astrid command.exe'
    old_command.write_text('external executable')
    old_command.chmod(0o755)
    old_profile = tmp_path / 'old' / 'profile.json'
    old_services = tmp_path / 'old' / 'services.json'
    old_profile.parent.mkdir()
    old_profile.write_text(json.dumps({'service_declaration': str(old_services)}))
    old_services.write_text(json.dumps({'version': 1, 'services': [{
        'name': 'chat', 'env': {
            'ASTRID_ACP_CWD': str(tmp_path / 'previous chat cwd'),
            'ASTRID_ACP_SESSION_DIR': str(tmp_path / 'chat sessions'),
            'ASTRID_ACP_PROFILE': 'film-profile',
            'ASTRID_ACP_COMMAND': str(old_command),
        },
    }]}))
    old = Version(tmp_path / 'old', tmp_path / 'old' / 'py' / 'bin' / 'python', old_profile, {})
    candidate_python = tmp_path / 'candidate' / 'py' / 'bin' / 'python'
    candidate_agent = tmp_path / 'candidate' / 'a'
    candidate_python.parent.mkdir(parents=True)
    (tmp_path / 'candidate').mkdir(exist_ok=True)
    candidate_data = tmp_path / 'workspace data'
    pinned_bun = str(tmp_path / 'candidate' / 'tools' / 'bun' / 'bun')
    recorded = {}

    def run(argv, *, extra_env, **_kwargs):
        recorded['argv'] = argv
        recorded['env'] = extra_env
        Path(argv[-1]).write_text('{"version":1,"services":[]}', encoding='utf-8')
        return ''

    monkeypatch.setattr(backend, 'run', run)
    services_path = backend._declare_services(
        folder=tmp_path / 'candidate', agent=candidate_agent, data=candidate_data,
        python=candidate_python, bun=pinned_bun, env={'PATH': str(candidate_python.parent)}, old=old,
    )

    assert recorded['argv'][0] == candidate_python
    assert recorded['argv'][1:5] == ['-X', 'utf8', '-I', '-c']
    assert 'from astrid.services import service_declaration' in recorded['argv'][5]
    assert str(candidate_agent) in recorded['argv'] and str(candidate_data) in recorded['argv']
    assert pinned_bun in recorded['argv']
    assert recorded['env']['ASTRID_ACP_SESSION_DIR'] == str(tmp_path / 'chat sessions')
    assert recorded['env']['ASTRID_ACP_PROFILE'] == 'film-profile'
    assert recorded['env']['ASTRID_ACP_COMMAND'] == str(old_command)
    assert Path(recorded['argv'][-2]) == tmp_path / 'previous chat cwd'
    assert services_path == tmp_path / 'candidate' / 'services.json'
    assert json.loads(services_path.read_text(encoding='utf-8')) == {'version': 1, 'services': []}


@pytest.mark.parametrize('prior_port,requested_port,expected_port', [
    (None, None, '17340'), ('17391', None, '17391'), ('17391', '17393', '17393'),
])
@pytest.mark.parametrize('managed_by', [None, 'pinokio'])
def test_stage_profile_points_to_candidate_service_declaration(tmp_path, monkeypatch, prior_port, requested_port, expected_port, managed_by):
    backend = Backend(tmp_path / 'program', tmp_path / 'install.log', tmp_path / 'uv', managed_by=managed_by)
    write_json(backend.root / 'install.json', {'owner': service.LABEL, 'managed_by': managed_by})
    backend.uv.touch()
    prior = Version(tmp_path / 'prior', tmp_path / 'python', tmp_path / 'profile',
                    {'ASTRID_RUNTIME_DOOR_PORT': prior_port}) if prior_port else None
    monkeypatch.setattr(backend, 'existing', lambda _data: prior)
    if requested_port:
        monkeypatch.setenv('ASTRID_RUNTIME_DOOR_PORT', requested_port)
    else:
        monkeypatch.delenv('ASTRID_RUNTIME_DOOR_PORT', raising=False)
    def source(name, _sha, destination, *, git_executable=None):
        if name == 'agent':
            root = Path(__file__).parents[1]
            for relative in (
                Path('astrid/core/timeline/schema/timeline-config.schema.json'),
                Path('runtime.lock.json'),
                Path('remotion/package.json'),
                Path('remotion/package-lock.json'),
            ):
                target = destination / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes((root / relative).read_bytes())
            (destination / 'remotion/node_modules').mkdir(parents=True)
            (destination / 'remotion/package-lock.json').write_text('{}\n')
            (destination / 'remotion/package.json').write_text('{}\n')
            (destination / 'config').mkdir()
            (destination / 'config/astrid-beta-capabilities.json').write_text('{"capabilities":[]}\n')
        return destination
    monkeypatch.setattr('astrid.installer.backend.source', source)
    monkeypatch.setattr('astrid.installer.backend.install_tools', lambda *_args, **_kwargs: {
        'PATH': str(tmp_path / 'tools'),
        'ASTRID_NODE_EXECUTABLE': str(tmp_path / 'tools/node'),
        'ASTRID_BUN_EXECUTABLE': str(tmp_path / 'tools/bun'),
    })
    monkeypatch.setattr('astrid.installer.backend.binary', lambda *_args: tmp_path / 'npm-cli.js')
    calls = []
    product_root = tmp_path / 'program' / 'versions'

    def installed_root(python, _env):
        root = next(product_root.iterdir()) / 'py' / 'Lib' / 'site-packages'
        root.mkdir(parents=True, exist_ok=True)
        from astrid.core.rendering import _local_schema

        checkout = Path(__file__).parents[1]
        # The wheel carries the schema, its reader modules and the Runtime lock under astrid/resources.
        for relative in (_local_schema.SCHEMA_RELATIVE_PATH, *_local_schema.READER_INPUTS):
            target = root / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes((checkout / relative).read_bytes())
        lock = root / 'astrid/resources/runtime.lock.json'
        lock.parent.mkdir(parents=True, exist_ok=True)
        lock.write_bytes((checkout / 'runtime.lock.json').read_bytes())
        return root

    monkeypatch.setattr(backend, '_installed_product_root', installed_root)
    digest_roots = []

    def run(argv, **_kwargs):
        calls.append(argv)
        if argv[0] == backend.uv and argv[1:] == ['--version']:
            return 'uv 1.0.0'
        if len(argv) > 5 and argv[3:5] == ['-I', '-c'] and 'service_declaration' in argv[5]:
            Path(argv[-1]).write_text('{"version":1,"services":[]}', encoding='utf-8')
        if len(argv) > 5 and argv[3:5] == ['-I', '-c'] and 'source_checkout_digest' in argv[5]:
            digest_roots.append(Path(argv[-1]))
            return 'digest-value'
        return ''

    monkeypatch.setattr(backend, 'run', run)
    manifest = {
        'release': 23,
        'agent': {'sha': 'a' * 40}, 'runtime': {'sha': 'b' * 40},
        'tools': {'uv': {'version': '1.0.0'}, 'python': {'version': '3.11.9'}},
    }

    version = backend.stage(manifest, tmp_path / 'program', tmp_path / 'workspace')

    assert version.env['ASTRID_RUNTIME_DOOR_PORT'] == expected_port
    assert version.release == 23 and version.managed_by == managed_by
    assert version.env['ASTRID_INSTALL_RELEASE'] == '23'
    assert version.env['ASTRID_INSTALL_MANAGED_BY'] == (managed_by or '')
    assert Version.load(read_json(version.root / 'version.json')) == version
    if managed_by is None and sys.platform != 'win32':
        # The registration interface uses the executable supplied by real
        # staging, with the candidate interpreter and immutable profile.
        runtime_launcher = version.root / 'bin/runtime'
        assert runtime_launcher.is_file() and os.access(runtime_launcher, os.X_OK)
        runner = (version.root / 'bin/runtime.py').read_text()
        assert str(version.python) in runtime_launcher.read_text()
        assert str(version.profile) in runner
        assert version.env['ASTRID_BUN_EXECUTABLE'] in runner
    profile = json.loads(version.profile.read_text(encoding='utf-8'))
    assert Path(profile['source_checkout']) == installed_root(version.python, version.env)
    assert digest_roots == [Path(profile['source_checkout'])]
    assert version.env['ASTRID_HOST_EXECUTION_PROFILE'] == 'installed'
    assert version.env['ASTRID_SOURCE_PROVENANCE_ROOT'] == str(version.root / 'a')
    assert version.env['ASTRID_REMOTION_PROJECT_DIR'] == str((version.root / 'a/remotion').resolve())
    assert version.env['ASTRID_CAPABILITY_MATRIX_PATH'] == str((version.root / 'a/config/astrid-beta-capabilities.json').resolve())
    declaration = Path(profile['service_declaration'])
    assert declaration == version.root / 'services.json'
    assert json.loads(declaration.read_text(encoding='utf-8')) == {'version': 1, 'services': []}
    service_call = next(argv for argv in calls if len(argv) > 5 and argv[3:5] == ['-I', '-c'] and 'service_declaration' in argv[5])
    assert Path(service_call[6]) == Path(profile['source_checkout'])
    assert any('service_declaration' in argv[5] for argv in calls if len(argv) > 5 and argv[3:5] == ['-I', '-c'])
    assert any('source_checkout_digest' in argv[5] for argv in calls if len(argv) > 5 and argv[3:5] == ['-I', '-c'])


def test_installed_product_root_uses_selected_interpreter_origins_and_rejects_checkout_imports(tmp_path):
    import json

    backend = Backend(tmp_path / 'program', tmp_path / 'install.log', tmp_path / 'uv')
    prefix = tmp_path / 'candidate' / 'py'
    product = prefix / 'Lib' / 'site-packages'
    checkout = tmp_path / 'candidate' / 'a'
    product.mkdir(parents=True)
    checkout.mkdir()
    module_names = ('host', 'child', 'action', 'client', 'sdk')
    origins = {}
    for name in module_names:
        path = product / 'astrid' / f'{name}.py'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('# selected install\n')
        origins[name] = str(path)
    result = json.dumps({'prefix': str(prefix), 'purelib': str(product), 'origins': origins})
    calls = []
    backend.run = lambda argv, **kwargs: (calls.append((argv, kwargs)) or result)

    assert backend._installed_product_root(prefix / 'Scripts' / 'python.exe', {}) == product.resolve()
    argv, _kwargs = calls[0]
    assert argv[0] == prefix / 'Scripts' / 'python.exe'
    assert argv[1:5] == ['-X', 'utf8', '-I', '-B']
    assert 'sysconfig.get_path' in argv[6]

    origins['action'] = str(checkout / 'astrid/packs/rendering/actions/render/run.py')
    (checkout / 'astrid/packs/rendering/actions/render').mkdir(parents=True)
    (checkout / 'astrid/packs/rendering/actions/render/run.py').write_text('# source checkout\n')
    backend.run = lambda *_args, **_kwargs: json.dumps(
        {'prefix': str(prefix), 'purelib': str(product), 'origins': origins})
    with pytest.raises(RuntimeError, match='outside its installed product tree'):
        backend._installed_product_root(prefix / 'Scripts' / 'python.exe', {})

    global_prefix = tmp_path / 'global-python'
    global_product = global_prefix / 'site-packages'
    global_product.mkdir(parents=True)
    global_origins = {}
    for name in module_names:
        path = global_product / 'astrid' / f'{name}.py'
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('# global install\n')
        global_origins[name] = str(path)
    backend.run = lambda *_args, **_kwargs: json.dumps(
        {'prefix': str(global_prefix), 'purelib': str(global_product), 'origins': global_origins})
    with pytest.raises(RuntimeError, match='outside its selected virtual environment'):
        backend._installed_product_root(prefix / 'Scripts' / 'python.exe', {})


def test_linux_backup_temporarily_starts_only_neutral_daemon_and_snapshots_stopped_support(tmp_path, monkeypatch):
    program, data, realm = tmp_path / 'program', tmp_path / 'data', tmp_path / 'data/runtime/realms/one'
    realm.mkdir(parents=True)
    (realm / 'film').write_text('large media')
    write_json(data / 'runtime/catalog.json', {'selected': 'one'})
    backend = Backend(program, tmp_path / 'log', tmp_path / 'uv')
    backend.service.system = 'linux'
    calls = []
    def runtime(version, root, *args, **kwargs):
        calls.append(args)
        if args[0] == 'backup':
            destination = Path(args[2])
            destination.mkdir(parents=True)
            (destination / 'authenticated-backup').write_text('verified')
        return {}
    backend.runtime = runtime
    backend.stop = lambda version, root: calls.append(('stop',))
    def run(argv, **kwargs):
        assert argv[:4] == [tmp_path / 'python', '-X', 'utf8', '-I']
        assert 'bootstrap(' in argv[5] and 'door=' not in argv[5]
        assert argv[6:] == [data, tmp_path / 'profile']
        calls.append(('bootstrap',))
    backend.run = run
    version = Version(program / 'versions/old', tmp_path / 'python', tmp_path / 'profile', {})
    result = backend.backup(version, data, {'realm_root': str(realm)})
    assert [call[0] for call in calls] == ['bootstrap', 'backup', 'stop']
    snapshot = Path(result['root']) / 'support'
    assert read_json(snapshot / 'runtime/catalog.json') == {'selected': 'one'}
    assert not (snapshot / 'runtime/realms').exists()
    assert (realm / 'film').read_text() == 'large media'


def test_mac_backup_uses_runtime_fsclone_only_after_stop_and_never_starts_daemon(tmp_path, monkeypatch):
    import shutil
    program, data, realm = tmp_path / 'program', tmp_path / 'data', tmp_path / 'realm'
    realm.mkdir()
    (realm / 'realm.sqlite3').write_text('stopped db')
    write_json(data / 'runtime/catalog.json', {'selected': 'one'})
    copies = []
    def clone(src, dst):
        copies.append((src, dst))
        shutil.copy2(src, dst)
    monkeypatch.setattr('runtime_protocol.fsclone.clone_or_copy_file', clone)
    backend = Backend(program, tmp_path / 'log', tmp_path / 'uv')
    backend.service.system = 'darwin'
    backend.runtime = Mock(side_effect=AssertionError('must remain stopped'))
    version = Version(program / 'versions/old', tmp_path / 'python', tmp_path / 'profile', {})
    result = backend.backup(version, data, {'realm_root': str(realm)})
    assert result['kind'] == 'clone'
    assert {src.name for src, dst in copies} == {'realm.sqlite3', 'catalog.json'}
    assert (Path(result['root']) / 'realm/realm.sqlite3').read_text() == 'stopped db'


def test_clone_rollback_restores_workspace_and_support_without_deleting_other_realms(tmp_path, monkeypatch):
    import shutil
    program, data = tmp_path / 'program', tmp_path / 'data'
    realm = data / 'runtime/realms/one'
    other = data / 'runtime/realms/two'
    realm.mkdir(parents=True)
    other.mkdir()
    (realm / 'realm.sqlite3').write_text('original')
    (other / 'unselected').write_text('keep')
    write_json(data / 'runtime/catalog.json', {
        'version': 1, 'selected_realm_id': 'one',
        'realms': [
            {'realm_id': 'one', 'display_name': 'One', 'data_root': str(realm)},
        ], 'source_profiles': {},
    })
    write_json(data / 'runtime/source-profiles/astrid.json', {'version': 'old'})
    monkeypatch.setattr('runtime_protocol.fsclone.clone_or_copy_file', lambda src, dst: shutil.copy2(src, dst))
    backend = Backend(program, tmp_path / 'log', tmp_path / 'uv')
    backend.service.system = 'darwin'
    version = Version(program / 'versions/old', tmp_path / 'python', tmp_path / 'profile', {})
    identity = {'realm_id': 'one', 'realm_root': str(realm)}
    backup = backend.backup(version, data, identity)
    (realm / 'realm.sqlite3').write_text('migrated')
    write_json(data / 'runtime/source-profiles/astrid.json', {'version': 'new'})
    backend.restore(version, data, identity, backup)
    assert (realm / 'realm.sqlite3').read_text() == 'original'
    assert read_json(data / 'runtime/source-profiles/astrid.json') == {'version': 'old'}
    assert (other / 'unselected').read_text() == 'keep'
    assert any((p / 'realm.sqlite3').read_text() == 'migrated' for p in realm.parent.glob('one.failed-*'))


@pytest.mark.parametrize('mismatch', [None, 'realm', 'instance', 'port', 'owner', 'restart-required'])
@pytest.mark.parametrize('door_port', [17340, 17391])
def test_door_verification_requires_selected_realm_recorded_instance_and_live_owner(tmp_path, monkeypatch, mismatch, door_port):
    import json

    from astrid.installer import backend as module
    program, data = tmp_path / 'program', tmp_path / 'data'
    version = Version(program / 'versions/old', tmp_path / 'python', tmp_path / 'profile',
                      {'ASTRID_RUNTIME_DOOR_PORT': str(door_port)})
    # Runtime publishes its startup identity on discovery and on door health.
    identity = {'release': 0, 'managed_by': None}
    discovery = {'active_realm': 'selected', 'runtime_instance_id': 'owned-instance',
                 'door_endpoint': f'http://127.0.0.1:{door_port}', 'identity': identity}
    if mismatch == 'port':
        discovery['door_endpoint'] = 'http://127.0.0.1:9999'
    write_json(data / 'runtime/discovery.json', discovery)
    (data / 'runtime/generic-host.ready.json').write_text('{}')
    health = {'status': 'ok', 'runtime_instance_id': 'foreign' if mismatch == 'instance' else 'owned-instance',
              'identity': identity, 'services': [{'name': 'pack-host', 'state': 'running'}]}
    realm = {'realm_id': 'other' if mismatch == 'realm' else 'selected'}
    def opening(request, timeout):
        if mismatch == 'restart-required':
            raise HTTPError(request.full_url, 503, 'Service Unavailable', {},
                            io.BytesIO(b'{"error":"runtime_identity_mismatch"}'))
        return io.BytesIO(json.dumps(health if request.full_url.endswith('/health') else realm).encode())
    opener = Mock()
    opener.open.side_effect = opening
    monkeypatch.setattr(module.urllib.request, 'build_opener', Mock(return_value=opener))
    ticks = iter([0, 0, 91])
    monkeypatch.setattr(module.time, 'monotonic', lambda: next(ticks))
    monkeypatch.setattr(module.time, 'sleep', lambda value: None)
    backend = Backend(program, tmp_path / 'log', tmp_path / 'uv')
    backend.runtime = Mock(return_value={'discovery': discovery, 'support': {'pid_alive': mismatch != 'owner'}})
    if mismatch:
        with pytest.raises(RuntimeError, match='door did not become ready'):
            backend.verify(version, data, 'selected')
    else:
        backend.verify(version, data, 'selected')
        assert all(call.args[0].headers['Origin'] == 'https://astrid.haus' for call in opener.open.call_args_list)


def test_door_verification_retries_status_observed_before_discovery_was_published(tmp_path, monkeypatch):
    from astrid.installer import backend as module

    program, data = tmp_path / "program", tmp_path / "data"
    version = Version(program / "versions/old", tmp_path / "python", tmp_path / "profile", {})
    identity = {"release": 0, "managed_by": None}
    discovery = {"active_realm": "selected", "runtime_instance_id": "owned-instance",
                 "door_endpoint": "http://127.0.0.1:17340", "identity": identity}
    write_json(data / "runtime/discovery.json", discovery)
    (data / "runtime/generic-host.ready.json").write_text("{}")
    health = {"status": "ok", "runtime_instance_id": "owned-instance", "identity": identity,
              "services": [{"name": "pack-host", "state": "running"}]}
    realm = {"realm_id": "selected"}
    opener = Mock()
    opener.open.side_effect = lambda request, timeout: io.BytesIO(json.dumps(
        health if request.full_url.endswith("/health") else realm).encode())
    monkeypatch.setattr(module.urllib.request, "build_opener", Mock(return_value=opener))
    monkeypatch.setattr(module.time, "monotonic", lambda: 0)
    sleep = Mock()
    monkeypatch.setattr(module.time, "sleep", sleep)
    backend = Backend(program, tmp_path / "log", tmp_path / "uv")
    backend.runtime = Mock(side_effect=[
        {"discovery": None, "support": {"pid_alive": True}},
        {"discovery": discovery, "support": {"pid_alive": True}},
    ])

    backend.verify(version, data, "selected")

    assert backend.runtime.call_count == 2
    assert opener.open.call_count == 4
    sleep.assert_called_once_with(0.25)


def test_door_verification_permanent_mismatch_reports_sanitized_endpoints(tmp_path, monkeypatch):
    from astrid.installer import backend as module

    program, data = tmp_path / "program", tmp_path / "data"
    version = Version(program / "versions/old", tmp_path / "python", tmp_path / "profile",
                      {"ASTRID_RUNTIME_DOOR_PORT": "17391"})
    discovery = {"runtime_instance_id": "cccccccccccccccccccccccccccccccc",
                 "door_endpoint": "http://user:secret@127.0.0.1:17340/private?token=hidden#fragment"}
    write_json(data / "runtime/discovery.json", discovery)
    backend = Backend(program, tmp_path / "log", tmp_path / "uv")
    backend.runtime = Mock(return_value={"discovery": discovery, "support": {"pid_alive": True}})
    ticks = iter([0, 0, 2])
    monkeypatch.setattr(module.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(module.time, "sleep", lambda value: None)

    with pytest.raises(RuntimeError) as raised:
        backend.verify(version, data, "selected", timeout=1,
                       pre_update_instance_id="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")

    message = str(raised.value)
    assert "expected endpoint: http://127.0.0.1:17391" in message
    assert "observed endpoint: http://127.0.0.1:17340" in message
    assert "discovery runtime_instance_id: cccccccccccccccccccccccccccccccc" in message
    assert "pre-update runtime_instance_id: aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa" in message
    assert all(secret not in message for secret in ("user", "secret", "/private", "token=hidden", "fragment"))


def test_door_verification_timeout_reports_sanitized_runtime_refusal_and_no_discovery(tmp_path, monkeypatch):
    from astrid.installer import backend as module
    from astrid.installer.core import RuntimeOperationError

    program, data = tmp_path / "program", tmp_path / "data"
    version = Version(program / "versions/old", tmp_path / "python", tmp_path / "profile",
                      {"ASTRID_RUNTIME_DOOR_PORT": "17391"})
    backend = Backend(program, tmp_path / "log", tmp_path / "uv")
    backend.runtime = Mock(side_effect=RuntimeOperationError(
        "Runtime admission refused for /private/person with token=hidden"))
    ticks = iter([0, 0, 2])
    monkeypatch.setattr(module.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(module.time, "sleep", lambda value: None)

    with pytest.raises(RuntimeError) as raised:
        backend.verify(version, data, "selected", timeout=1,
                       pre_update_instance_id="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb")

    message = str(raised.value)
    assert "expected endpoint: http://127.0.0.1:17391" in message
    assert "observed endpoint: <no discovery>" in message
    assert "discovery runtime_instance_id: <unavailable>" in message
    assert "pre-update runtime_instance_id: bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" in message
    assert "last Runtime status/startup error: Runtime admission refusal (details withheld)" in message
    assert all(secret not in message for secret in ("/private", "person", "token=hidden"))


def test_door_verification_retries_stale_discovery_until_candidate_endpoint_is_published(tmp_path, monkeypatch):
    import json

    from astrid.installer import backend as module

    program, data = tmp_path / "program", tmp_path / "data"
    version = Version(program / "versions/old", tmp_path / "python", tmp_path / "profile",
                      {"ASTRID_RUNTIME_DOOR_PORT": "17391"})
    identity = {"release": 0, "managed_by": None}
    stale = {"active_realm": "selected", "runtime_instance_id": "old-instance",
             "door_endpoint": "http://127.0.0.1:17340", "identity": identity}
    candidate = {"active_realm": "selected", "runtime_instance_id": "candidate-instance",
                 "door_endpoint": "http://127.0.0.1:17391", "identity": identity}
    write_json(data / "runtime/discovery.json", stale)
    (data / "runtime/generic-host.ready.json").write_text("{}")
    health = {"status": "ok", "runtime_instance_id": "candidate-instance", "identity": identity,
              "services": [{"name": "pack-host", "state": "running"}]}
    realm = {"realm_id": "selected"}
    opener = Mock()
    opener.open.side_effect = lambda request, timeout: io.BytesIO(json.dumps(
        health if request.full_url.endswith("/health") else realm).encode())
    monkeypatch.setattr(module.urllib.request, "build_opener", Mock(return_value=opener))
    monkeypatch.setattr(module.time, "monotonic", lambda: 0)
    monkeypatch.setattr(module.time, "sleep", lambda value: None)
    backend = Backend(program, tmp_path / "log", tmp_path / "uv")

    def status(*args, **kwargs):
        if backend.runtime.call_count == 2:
            write_json(data / "runtime/discovery.json", candidate)
        return {"discovery": stale if backend.runtime.call_count == 1 else candidate,
                "support": {"pid_alive": True}}

    backend.runtime = Mock(side_effect=status)
    backend.verify(version, data, "selected", timeout=1)

    assert backend.runtime.call_count == 2
    assert opener.open.call_count == 2


def test_service_log_capture_reports_bounded_tail_and_unavailable_states(tmp_path, monkeypatch):
    from astrid.installer import backend as module

    log = tmp_path / "service-pack-host.log"
    payload = b"start\n" + b"x" * 64 + b"\nlast line\n"
    log.write_bytes(payload)
    captured = module._last_service_log(log, tail=16)
    assert "bytes=" + str(len(payload)) in captured
    assert "tail_bytes=16; truncated=True" in captured
    assert "last line" in captured
    assert "start" not in captured
    assert len(captured.partition("\n")[2].encode("utf-8")) <= 16

    log.unlink()
    assert module._last_service_log(log) == "Service log capture: absent."
    log.write_bytes(b"")
    assert module._last_service_log(log) == "Service log capture: empty (bytes=0)."

    original_open = Path.open

    def denied_open(path, *args, **kwargs):
        if path == log:
            raise PermissionError("private machine-specific detail")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", denied_open)
    assert module._last_service_log(log) == "Service log capture: read_error=PermissionError."


@pytest.mark.parametrize("scenario", ["slow-ready", "recover-after-restart", "owner-changed", "crash", "failed", "hang"])
def test_pack_host_verification_uses_declared_readiness_timeout(tmp_path, monkeypatch, scenario):
    from astrid.installer import backend as module

    program, data = tmp_path / "program", tmp_path / "data"
    version_root = program / "versions" / "v1"
    version = Version(version_root, tmp_path / "python", version_root / "profile.json", {})
    endpoint = "http://127.0.0.1:17340"
    identity = {"release": 0, "managed_by": None}
    discovery = {"active_realm": "selected", "runtime_instance_id": "owned-instance",
                 "door_endpoint": endpoint, "identity": identity}
    write_json(data / "runtime" / "discovery.json", discovery)
    timeout = 2 if scenario in {"hang", "crash"} else 300
    declaration = tmp_path / "services.json"
    write_json(declaration, {"services": [{"name": "pack-host", "ready": {
        "file": "generic-host.ready.json", "timeout_seconds": timeout}}]})
    write_json(version.profile, {"service_declaration": str(declaration)})

    class Clock:
        now = 0.0

        def sleep(self, seconds):
            self.now += seconds

    clock = Clock()
    if scenario == "slow-ready":
        host_states = [{"name": "pack-host", "state": "starting"}]
    elif scenario in {"crash", "recover-after-restart"}:
        host_states = [{"name": "pack-host", "state": "restarting", "restart_count": 1,
                        "last_exit": 1, "reason": "host exited"}]
    elif scenario == "failed":
        host_states = [{"name": "pack-host", "state": "starting"},
                       {"name": "chat", "state": "failed", "reason": "chat exited", "last_exit": 3}]
    else:
        host_states = [{"name": "pack-host", "state": "starting"}]

    class Response:
        def __init__(self, value): self.value = value
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def read(self): return json.dumps(self.value).encode()

    class Opener:
        def open(self, request, timeout):
            if request.full_url.endswith("/realm"):
                return Response({"realm_id": "selected"})
            if ((scenario in {"slow-ready", "recover-after-restart"} and clock.now >= 100)
                    or (scenario == "owner-changed" and clock.now >= 0.25)):
                services = [{"name": "pack-host", "state": "running"}]
                (data / "runtime" / "generic-host.ready.json").write_text("{}")
            else:
                services = host_states
            instance = "different-instance" if scenario == "owner-changed" and clock.now >= 0.25 else "owned-instance"
            return Response({"status": "ok", "runtime_instance_id": instance,
                             "identity": identity, "services": services})

    monkeypatch.setattr(module.urllib.request, "build_opener", lambda *_: Opener())
    monkeypatch.setattr(module.time, "monotonic", lambda: clock.now)
    monkeypatch.setattr(module.time, "sleep", clock.sleep)
    monkeypatch.setattr(module.platform, "log_dir", lambda: tmp_path)
    (tmp_path / "service-pack-host.log").write_text("host startup detail\n")
    (tmp_path / "service-chat.log").write_text("chat startup detail\n")
    backend = Backend(program, tmp_path / "install.log", tmp_path / "uv")
    backend.runtime = lambda *_args, **_kwargs: {
        "discovery": {"runtime_instance_id": "owned-instance"}, "support": {"pid_alive": True}}

    if scenario in {"slow-ready", "recover-after-restart"}:
        backend.verify(version, data, "selected", timeout=90)
        assert clock.now >= 100
    elif scenario == "owner-changed":
        with pytest.raises(RuntimeError, match="Runtime changed while waiting"):
            backend.verify(version, data, "selected", timeout=90)
    elif scenario == "crash":
        with pytest.raises(RuntimeError, match="task host didn't finish starting in time") as failure:
            backend.verify(version, data, "selected", timeout=90)
        assert clock.now >= timeout
        assert "host startup detail" in str(failure.value)
        assert "Service log capture:" in str(failure.value)
        assert "truncated=False" in str(failure.value)
        assert "reason=host exited" in str(failure.value) and "last_exit=1" in str(failure.value)
    elif scenario == "failed":
        with pytest.raises(RuntimeError, match="An Astrid service stopped while starting") as failure:
            backend.verify(version, data, "selected", timeout=90)
        assert "failed_service=chat" in str(failure.value)
        assert f"log={tmp_path / 'service-chat.log'}" in str(failure.value)
        assert "chat startup detail" in str(failure.value)
        assert "host startup detail" not in str(failure.value)
    else:
        with pytest.raises(RuntimeError, match="task host didn't finish starting in time"):
            backend.verify(version, data, "selected", timeout=90)
        assert clock.now >= timeout


def test_source_archives_are_flattened_to_shallow_managed_paths(tmp_path, monkeypatch):
    def unpack(url, destination, *, strip_root=False, platform_name=None):
        child = destination if strip_root else destination / ('astrid-agent-' + 'a' * 40)
        child.mkdir(parents=True)
        (child / 'pyproject.toml').write_text('source')
    monkeypatch.setattr(tools, 'fetch_archive', unpack)
    root = tools.source('agent', 'a' * 40, tmp_path / 'a')
    assert root == tmp_path / 'a'
    assert (root / 'pyproject.toml').read_text() == 'source'
    assert not (tmp_path / 'a.unpack').exists()


def test_source_retries_windows_sharing_violation_on_publish(tmp_path, monkeypatch):
    import os

    from astrid.installer import tools

    calls = []
    def move(source, destination):
        calls.append((source, destination))
        if len(calls) == 1:
            error = PermissionError("file is in use")
            error.winerror = 32
            raise error
        os.replace(source, destination)

    monkeypatch.setattr(tools.platform.sys, "platform", "win32")
    monkeypatch.setattr(tools.platform, "_move_file_write_through", move)
    monkeypatch.setattr(tools.platform.time, "sleep", lambda _: None)
    def unpack(url, destination, *, strip_root=False, platform_name=None):
        child = destination if strip_root else destination / ('astrid-agent-' + 'a' * 40)
        child.mkdir(parents=True)
        (child / 'pyproject.toml').write_text('source')
    monkeypatch.setattr(tools, 'fetch_archive', unpack)

    root = tools.source('agent', 'a' * 40, tmp_path / 'a')

    assert len(calls) == 2
    assert (root / 'pyproject.toml').read_text() == 'source'


def test_python311_windows_reparse_points_are_rejected_using_mocked_file_attributes(monkeypatch):
    import stat
    from types import SimpleNamespace

    from astrid.installer.core import absolute, linked
    monkeypatch.setattr(Path, 'is_symlink', lambda path: False)
    monkeypatch.setattr(Path, 'lstat', lambda path: SimpleNamespace(st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT))
    assert linked(Path('/junction'))
    with pytest.raises(ValueError, match='cannot contain links'):
        absolute('/junction/workspace')


def test_delete_data_includes_identity_checked_external_attached_workspace(tmp_path, monkeypatch):
    program, data, external = tmp_path / 'program', tmp_path / 'support', tmp_path / 'film'
    data.mkdir()
    external.mkdir()
    (external / 'film.mov').write_text('media')
    write_json(program / 'install.json', {'owner': service.LABEL, 'data_root': str(data)})
    backend = Backend(program, tmp_path / 'log', tmp_path / 'uv')
    version = Version(program / 'versions/old', tmp_path / 'python', tmp_path / 'profile', {})
    monkeypatch.setattr(backend, 'existing', lambda path: version)
    monkeypatch.setattr(backend, 'workspace', lambda version, root: {'realm_root': str(external)})
    assert backend.remove(program, data, delete_data=True) == []
    assert not program.exists() and not data.exists() and not external.exists()


def test_no_systemd_starts_one_detached_runtime_with_recorded_birth_identity(tmp_path, monkeypatch):
    from runtime_protocol import platform
    run = Mock(side_effect=FileNotFoundError('no systemd'))
    manager = service.Service(tmp_path / 'program', tmp_path / 'log', run, home=tmp_path, system='linux')
    version = Version(tmp_path / 'program/versions/v1', tmp_path / 'python', tmp_path / 'profile', {'PATH': '/tools:/bin'})
    manager.register(version, tmp_path / 'data')
    spawn = Mock(return_value=Mock(pid=123))
    monkeypatch.setattr(platform, 'spawn_tree', spawn)
    monkeypatch.setattr(platform, 'process_identity', lambda pid: {'birth_id': 'birth-123'})
    manager.start_foreground(version, tmp_path / 'data')
    # The foreground owner loads the documented settings before invoking Runtime.
    assert spawn.call_args.args[0][1:5] == ['-X', 'utf8', '-I', '-c']
    assert 'from astrid_runtime.cli import main' in spawn.call_args.args[0][5]
    assert str(manager.env_file) in spawn.call_args.args[0][5]
    assert spawn.call_args.kwargs['detached'] is True
    assert spawn.call_args.kwargs['env']['PATH'] == '/tools:/bin'
    assert read_json(manager.selection)['foreground'] == {'pid': 123, 'birth_id': 'birth-123'}
    # PID reuse cannot make uninstall wait for an unrelated process.
    monkeypatch.setattr(platform, 'process_identity', lambda pid: {'birth_id': 'new-owner'})
    manager.stop()


def test_kept_reinstall_retains_explicit_chat_choices_from_external_selection(tmp_path, monkeypatch):
    backend = Backend(tmp_path / 'program', tmp_path / 'install.log', tmp_path / 'uv')
    data = tmp_path / 'workspace'
    settings = {'ASTRID_ACP_CWD': str(tmp_path / 'selected cwd'),
                'ASTRID_ACP_SESSION_DIR': str(tmp_path / 'sessions'),
                'ASTRID_ACP_PROFILE': 'selected-profile', 'UNRELATED_SECRET': 'excluded'}
    record = {'owner': service.LABEL, 'program_root': str(backend.root),
              'data_root': str(data), 'uninstalled': True, 'chat_settings': settings}
    monkeypatch.setattr(backend.service, 'recorded', lambda: record)

    cwd, options = backend._selected_chat_settings(None, data)

    assert cwd == tmp_path / 'selected cwd'
    assert options == {'ASTRID_ACP_SESSION_DIR': str(tmp_path / 'sessions'),
                       'ASTRID_ACP_PROFILE': 'selected-profile'}
    assert backend._selected_chat_settings(None, tmp_path / 'different workspace') == (
        tmp_path / 'different workspace' / 'chat', {})


def test_chat_declaration_failure_can_retry_without_claiming_fresh_workspace(tmp_path, monkeypatch):
    backend = Backend(tmp_path / 'program', tmp_path / 'install.log', tmp_path / 'uv')
    data = tmp_path / 'workspace'
    folder = tmp_path / 'candidate'
    folder.mkdir()
    monkeypatch.setattr(backend.service, 'recorded', lambda: {})
    failure = [True]

    def run(argv, **_kwargs):
        assert Path(argv[-2]) == data / 'chat'
        if failure[0]:
            raise subprocess.CalledProcessError(1, argv)
        Path(argv[-1]).write_text(json.dumps({'services': [{'name': 'chat', 'env': {
            'ASTRID_ACP_CWD': str(data / 'chat'),
        }}]}))
        return ''

    monkeypatch.setattr(backend, 'run', run)
    kwargs = dict(folder=folder, agent=folder / 'a', data=data, python=folder / 'python',
                  bun=str(folder / 'bun'), env={}, old=None)
    with pytest.raises(subprocess.CalledProcessError):
        backend._declare_services(**kwargs)
    assert not backend.has_workspace(data)
    failure[0] = False
    declaration = backend._declare_services(**kwargs)
    assert not backend.has_workspace(data)
    profile = folder / 'profile.json'
    profile.write_text(json.dumps({'service_declaration': str(declaration)}))
    version = Version(folder, folder / 'python', profile, {})
    backend.service.selection = tmp_path / 'outside' / 'selection.json'
    monkeypatch.setattr(backend.service, 'register', lambda *_args: (
        None if (data / 'chat').is_dir() else pytest.fail('managed chat cwd absent at registration')))
    monkeypatch.setattr(backend, 'workspace', lambda *_args: {'realm_id': 'selected', 'realm_root': str(data / 'realm')})
    backend.register(version, data)
    assert read_json(backend.service.selection)['chat_settings']['ASTRID_ACP_CWD'] == str(data / 'chat')

@pytest.mark.parametrize('kind', ['missing', 'bare', 'stale', 'version', 'external', 'directory'])
@pytest.mark.parametrize('mode', ['install', 'update'])
def test_chat_command_carryover_uses_selected_default_or_external(tmp_path, monkeypatch, kind, mode):
    from astrid.services import service_declaration

    root, data = tmp_path / 'program', tmp_path / 'data'
    folder = root / 'versions' / 'candidate'
    folder.mkdir(parents=True)
    python = folder / 'py' / 'bin' / 'python'
    bun = folder / 'bun'
    external = tmp_path / 'external command.exe'
    external.write_text('executable')
    external.chmod(0o755)
    internal = root / 'versions' / 'old' / 'astrid'
    internal.parent.mkdir(parents=True)
    internal.write_text('old executable')
    internal.chmod(0o755)
    non_executable = tmp_path / 'non-executable'
    non_executable.write_text('not executable')
    non_executable.chmod(0o644)
    values = {'missing': None, 'bare': 'astrid', 'stale': str(tmp_path / 'pruned'),
              'version': str(internal), 'external': str(external),
              'directory': str(tmp_path), 'non_executable': str(non_executable)}
    settings = {} if kind == 'missing' else {'ASTRID_ACP_COMMAND': values[kind]}
    backend = Backend(root, tmp_path / 'log', tmp_path / 'uv', say=lambda _: None)
    old = None
    if mode == 'install':
        monkeypatch.setattr(backend.service, 'recorded', lambda: {'data_root': str(data), 'chat_settings': settings})
    else:
        old_profile, old_services = internal.parent / 'profile.json', internal.parent / 'services.json'
        write_json(old_services, {'services': [{'name': 'chat', 'env': settings}]})
        write_json(old_profile, {'service_declaration': str(old_services)})
        old = Version(internal.parent, python, old_profile, {})
        monkeypatch.setattr(backend.service, 'recorded', lambda: {})
    monkeypatch.setenv('ASTRID_ACP_COMMAND', 'ambient-stale-command')

    def declare(argv, *, extra_env, **kwargs):
        with monkeypatch.context() as context:
            for key, value in extra_env.items():
                context.setenv(key, value)
            result = service_declaration(source_checkout=folder, data_root=data, python=str(python), bun=str(bun))
        write_json(Path(argv[-1]), result)
        return ''

    monkeypatch.setattr(backend, 'run', declare)
    result = read_json(backend._declare_services(folder=folder, agent=folder, data=data,
                                                  python=python, bun=str(bun), env={}, old=old))
    command = next(row for row in result['services'] if row['name'] == 'chat')['env']['ASTRID_ACP_COMMAND']
    default = str(python.with_name('astrid.exe')) if sys.platform == 'win32' else 'astrid'
    assert command == (str(external) if kind == 'external' else default)


@pytest.mark.parametrize('kind', ['missing', 'bare', 'stale', 'version', 'external'])
def test_repair_chat_command_uses_selected_default_or_external(tmp_path, kind):
    root = tmp_path / 'program'
    folder = root / 'versions' / 'selected'
    folder.mkdir(parents=True)
    python = folder / 'py' / 'bin' / 'python'
    internal = root / 'versions' / 'old' / 'astrid'
    internal.parent.mkdir(parents=True)
    internal.write_text('old')
    internal.chmod(0o755)
    external = tmp_path / 'external.exe'
    external.write_text('external')
    external.chmod(0o755)
    values = {'missing': None, 'bare': 'astrid-other', 'stale': str(tmp_path / 'missing'),
              'version': str(internal), 'external': str(external)}
    env = {} if kind == 'missing' else {'ASTRID_ACP_COMMAND': values[kind]}
    services, profile = folder / 'services.json', folder / 'profile.json'
    write_json(services, {'services': [{'name': 'chat', 'env': env}]})
    write_json(profile, {'service_declaration': str(services)})
    version = Version(folder, python, profile, {})
    backend = Backend(root, tmp_path / 'log', tmp_path / 'uv', say=lambda _: None)
    changed = backend.repair_chat_command(version)
    command = read_json(services)['services'][0]['env']['ASTRID_ACP_COMMAND']
    default = str(python.with_name('astrid.exe')) if sys.platform == 'win32' else 'astrid'
    assert command == (str(external) if kind == 'external' else default)
    assert changed == (kind != 'external')


@pytest.mark.windows_installer
def test_chat_command_windows_rejects_text_and_accepts_external_cmd(tmp_path):
    backend = Backend(tmp_path / 'program', tmp_path / 'log', tmp_path / 'uv')
    text_file = tmp_path / 'command.txt'
    text_file.write_text('not a command')
    command = tmp_path / 'command.CMD'
    command.write_text('@echo off\r\n')
    assert not backend._external_chat_command(str(text_file))
    assert backend._external_chat_command(str(command))


def test_chat_command_windows_extensions_without_native_runner(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import astrid.installer.backend as backend_module

    backend = Backend(tmp_path / 'program', tmp_path / 'log', tmp_path / 'uv')
    monkeypatch.setattr(backend_module, 'sys', SimpleNamespace(platform='win32'))
    for suffix, expected in [('.txt', False), ('.exe', True), ('.com', True), ('.CMD', True), ('.bat', True)]:
        command = tmp_path / ('command' + suffix)
        command.write_text('fixture')
        assert backend._external_chat_command(str(command)) is expected
    unsafe = tmp_path / 'unsafe%command.cmd'
    unsafe.write_text('fixture')
    assert not backend._external_chat_command(str(unsafe))


@pytest.mark.posix_native
def test_chat_command_rejects_non_executable_file(tmp_path):
    backend = Backend(tmp_path / 'program', tmp_path / 'log', tmp_path / 'uv')
    command = tmp_path / 'command'
    command.write_text('fixture')
    command.chmod(0o644)
    assert not backend._external_chat_command(str(command))


@pytest.mark.parametrize("observation", ["missing", "inactive", "other-owner", "timeout", "active"])
def test_supervision_warning_checks_systemd_owner_read_only(tmp_path, monkeypatch, observation):
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service, "install_selection", lambda *_args: tmp_path / "selection.json")
    write_json(tmp_path / "runtime/discovery.json", {"pid": 123})
    if observation == "missing":
        runner = Mock(side_effect=FileNotFoundError())
    elif observation == "timeout":
        runner = Mock(side_effect=subprocess.TimeoutExpired("systemctl", 3))
    else:
        runner = Mock(return_value=subprocess.CompletedProcess([], 0, stdout={
            "inactive": "0\n", "other-owner": "456\n", "active": "123\n"}[observation]))
    monkeypatch.setattr(service.subprocess, "run", runner)
    assert service.supervision_warning(tmp_path) == (None if observation == "active" else service.UNSUPERVISED_WARNING)
    assert runner.call_args.args[0] == [
        "systemctl", "--user", "show", "astrid.service", "--property=MainPID", "--value"]
    assert runner.call_args.kwargs["timeout"] == 3


def test_supervision_warning_respects_pinokio_and_other_platforms(tmp_path, monkeypatch):
    monkeypatch.setattr(service.sys, "platform", "linux")
    monkeypatch.setattr(service, "install_selection", lambda *_args: tmp_path / "selection.json")
    write_json(tmp_path / "selection.json", {"owner": service.LABEL, "managed_by": "pinokio"})
    runner = Mock(side_effect=AssertionError("must not query systemd"))
    monkeypatch.setattr(service.subprocess, "run", runner)
    assert service.supervision_warning(tmp_path) is None
    monkeypatch.setattr(service.sys, "platform", "darwin")
    assert service.supervision_warning(tmp_path) is None
    runner.assert_not_called()


def test_no_systemd_starts_foreground_runtime_supervisor_with_recorded_birth_identity(tmp_path, monkeypatch):
    from runtime_protocol import platform
    run = Mock(side_effect=FileNotFoundError('no systemd'))
    manager = service.Service(tmp_path / 'program', tmp_path / 'log', run, home=tmp_path, system='linux')
    version = Version(tmp_path / 'program/versions/v1', tmp_path / 'python', tmp_path / 'profile', {'PATH': '/tools:/bin'})
    manager.register(version, tmp_path / 'data')
    spawn = Mock(return_value=Mock(pid=123))
    monkeypatch.setattr(platform, 'spawn_tree', spawn)
    monkeypatch.setattr(platform, 'process_identity', lambda pid: {'birth_id': 'birth-123'})
    manager.start_foreground(version, tmp_path / 'data')
    # The foreground owner loads the documented settings before invoking Runtime.
    assert spawn.call_args.args[0][1:5] == ['-X', 'utf8', '-I', '-c']
    assert 'from astrid_runtime.cli import main' in spawn.call_args.args[0][5]
    assert str(manager.env_file) in spawn.call_args.args[0][5]
    assert spawn.call_args.kwargs['detached'] is True
    assert spawn.call_args.kwargs['env']['PATH'] == '/tools:/bin'
    assert read_json(manager.selection)['foreground'] == {'pid': 123, 'birth_id': 'birth-123'}
    # PID reuse cannot make uninstall wait for an unrelated process.
    monkeypatch.setattr(platform, 'process_identity', lambda pid: {'birth_id': 'new-owner'})
    manager.stop()
