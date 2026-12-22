"""Actual whole-wheel archive tests; generated archives are incomplete fixtures."""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from astrid.core.generation import engine_release as release
from astrid.core.generation.engine_recipe import engine_source_revision
from tests._checkouts import (
    agent_checkout,
    runpod_checkout,
    runpod_lifecycle_checkout,
    runtime_checkout,
)

REPO = agent_checkout()
BASES = {
    'astrid': 'e9340851c165a157a2dbdd4764cc446e44e3b69f',
    'astrid-runtime': '470f6f4f49de3318e0e57cda19ca6dd666cd5cc4',
    'runpod-lifecycle': '96360a27a53c4608f780f7b370f747a2aa3c7ca8',
    'runpod': '0786b3d51855a66176fea1e7443b92e7ef2d01b5',
}


def test_checkout_resolvers_name_required_overrides_when_packages_are_unavailable(monkeypatch):
    import tests._checkouts as checkouts

    cases = (
        (checkouts.agent_checkout, 'ASTRID_AGENT_CHECKOUT'),
        (lambda: checkouts.runtime_checkout(require_git=True), 'ASTRID_RUNTIME_CHECKOUT'),
        (checkouts.runpod_lifecycle_checkout, 'ASTRID_RUNPOD_LIFECYCLE_CHECKOUT'),
        (checkouts.runpod_checkout, 'ASTRID_RUNPOD_CHECKOUT'),
    )
    monkeypatch.setattr(checkouts.importlib.util, 'find_spec', lambda _name: None)
    for resolver, env_var in cases:
        monkeypatch.delenv(env_var, raising=False)
        with pytest.raises(AssertionError, match=re.escape(env_var)):
            resolver()


@pytest.fixture(scope='module')
def wheel_inputs(tmp_path_factory):
    work = tmp_path_factory.mktemp('whole-wheel-inputs')
    local = {
        'astrid': REPO,
        'astrid-runtime': runtime_checkout(require_git=True),
        'runpod-lifecycle': runpod_lifecycle_checkout(),
        'runpod': runpod_checkout(),
    }
    required_env = {
        'astrid': 'ASTRID_AGENT_CHECKOUT',
        'astrid-runtime': 'ASTRID_RUNTIME_CHECKOUT',
        'runpod-lifecycle': 'ASTRID_RUNPOD_LIFECYCLE_CHECKOUT',
        'runpod': 'ASTRID_RUNPOD_CHECKOUT',
    }
    for name, checkout in local.items():
        assert (checkout / 'pyproject.toml').is_file(), (
            f"The {name} source checkout must contain pyproject.toml; "
            f"set {required_env[name]} to that checkout."
        )
    wheel_dir = work / 'wheels'
    wheel_dir.mkdir()
    # pip's local-directory wheel builds write build/ and egg-info artifacts
    # into source trees. Keep the reused source checkouts untouched and build
    # from disposable copies inside this test's isolated temp directory.
    build_sources = {}
    for name, source in local.items():
        build_source = work / 'sources' / name
        shutil.copytree(
            source,
            build_source,
            ignore=shutil.ignore_patterns('.git', 'build', '*.egg-info', '__pycache__', '*.py[cod]'),
        )
        build_sources[name] = build_source
    env = dict(os.environ, UV_CACHE_DIR=str(work / 'uv-cache'),
               PIP_CACHE_DIR=str(work / 'pip-cache'), PIP_NO_INDEX='1',
               SETUPTOOLS_SCM_PRETEND_VERSION_FOR_RUNPOD='1.12.0+astrid.2')
    built = subprocess.run([sys.executable, '-m', 'pip', 'wheel', '--no-deps', '--no-build-isolation',
                            '--wheel-dir', str(wheel_dir), *map(str, build_sources.values())],
                           env=env, capture_output=True, text=True, timeout=180)
    assert built.returncode == 0, built.stderr
    wheels = sorted(wheel_dir.glob('*.whl'))
    provenance = {}
    for name, source in local.items():
        commit = subprocess.check_output(['git', '-C', str(source), 'rev-parse', BASES[name]], text=True).strip()
        delta = subprocess.check_output(['git', '-C', str(source), 'diff', '--binary', commit])
        normal = name.replace('-', '_') + '-'
        wheel = next(w for w in wheels if w.name.startswith(normal))
        provenance[name] = {'commit': commit, 'patches': [] if not delta else [
            {'name': name + '-additional.patch', 'sha256': hashlib.sha256(delta).hexdigest()}],
            'wheel_sha256': hashlib.sha256(wheel.read_bytes()).hexdigest()}
    return work, wheels, provenance


@pytest.fixture(scope='module')
def archive_fixture(wheel_inputs):
    work, wheels, provenance = wheel_inputs
    archive, manifest = release.build_release(wheels, provenance, work / 'archives', fixture=True)
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    root = release.extract_release(archive, sha, work / 'retained')
    return archive, manifest, sha, root


def test_actual_whole_wheels_build_extract_installed_canonical_dryrun(archive_fixture, wheel_inputs):
    archive, manifest, sha, root = archive_fixture
    assert archive.name == 'sha256-' + sha + '.zip'
    assert manifest['fixture'] is True and manifest['complete'] is False
    assert manifest['python'] == release.interpreter_identity()
    _, wheels, _ = wheel_inputs
    agent_wheel = next(wheel for wheel in wheels if wheel.name.startswith('astrid-'))
    with zipfile.ZipFile(agent_wheel) as wheel:
        packaged_locks = {
            name for name in wheel.namelist()
            if name.startswith('astrid/') and name.endswith('.lock')
        }
    assert packaged_locks == {
        'astrid/packs/runpod/requirements.linux-cu130.lock',
    }
    recipe = json.loads((REPO / 'astrid/packs/runpod/recipe.linux-cu130.json').read_text())
    for env in recipe['environments']:
        if env['requirements']['mode'] != 'packaged':
            assert 'resolved-linux-lock:' + env['name'] in manifest['missing']
        else:
            ref = env['requirements']['packaged_lock']
            assert 'resolved-linux-lock:' + env['name'] not in manifest['missing']
            bundled = root / 'site/astrid' / ref['path']
            assert hashlib.sha256(bundled.read_bytes()).hexdigest() == ref['sha256']
            assert bundled.read_bytes() == (REPO / 'astrid' / ref['path']).read_bytes()
    if not (REPO / 'astrid/core/generation/engine_custody.py').exists():
        assert 'module:astrid/core/generation/engine_custody.py' in manifest['missing']
    assert any(m.startswith('dependency:') for m in manifest['missing'])
    # The shared pre-CLI bootstrap helper travels in the verified release.
    assert 'module:astrid/core/generation/_engine_python_bootstrap.py' not in manifest['missing']
    assert (root / 'site/astrid/core/generation/_engine_python_bootstrap.py').read_bytes() == (
        REPO / 'astrid/core/generation/_engine_python_bootstrap.py').read_bytes()
    # Whole ordinary packages and original initializers, never source stubs.
    for path in ('site/astrid/omp_agent.py', 'site/astrid/installer/backend.py',
                 'site/runtime_protocol/platform.py', 'site/runpod_lifecycle/pod_agent.py',
                 'site/runpod/api/ctl_commands.py'):
        assert (root / path).is_file()
    assert (root / 'site/astrid/__init__.py').read_bytes() == (REPO / 'astrid/__init__.py').read_bytes()
    result = subprocess.run([sys.executable, '-I', '-S', str(root / 'run.py'), 'cli',
                             'engines', 'install', 'comfyui', '--placement', 'local', '--dry-run'],
                            cwd=root.parent, env={'PATH': os.defpath, 'PYTHONPATH': '/nonexistent'},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    # An install is model-free (Plan 32 T5h): models arrive through align, one manifest row at a time.
    assert {step['kind'] for step in plan['plan']['steps']} == {'source', 'environment', 'start', 'health'}
    assert release.verify_tree(root) == manifest
    assert release.extract_release(archive, sha, root.parent) == root


def test_production_build_refuses_incomplete_inputs(wheel_inputs):
    work, wheels, provenance = wheel_inputs
    with pytest.raises(release.ReleaseError, match='incomplete release'):
        release.build_release(wheels, provenance, work / 'refused')
    assert not list((work / 'refused').glob('sha256-*.zip'))


def test_retained_release_binds_plain_comfyui_and_selected_client(archive_fixture):
    _, _, _, root = archive_fixture
    environment = release._handoff_recipe(root, engine='comfyui')
    assert environment == {'relative_path': 'runtime/venv', 'python_version': '3.12.10', 'uv_version': '0.11.32'}
    program = r'''
import json,sys
sys.dont_write_bytecode=True
sys.path.insert(0,sys.argv[1])
from astrid.core.generation.engine_recipe import load_recipe
recipe=load_recipe('comfyui','linux-x86_64-cu130')
print(json.dumps({s.name:{'repository':s.pin.repository,'revision':s.pin.revision,'path':s.relative_path}
                  for s in recipe.sources}))
'''
    result = subprocess.run([sys.executable, '-I', '-S', '-c', program, str(root / 'site')],
                            cwd=root.parent, env={'PATH': os.defpath},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        'comfyui': {'repository': 'https://github.com/Comfy-Org/ComfyUI.git',
                    'revision': '6bfaacc67c2103481e5f0c84d75257cd0581d86a', 'path': 'runtime/ComfyUI'},
        'vibecomfy': {'repository': 'https://github.com/banodoco/VibeComfy.git',
                      'revision': engine_source_revision('comfyui', 'windows-x86_64-cu130', 'vibecomfy'), 'path': 'runtime/vibecomfy'},
        # The custom nodes the engine installs are recipe sources too.
        'h3-motion-context': {
            'repository': 'https://github.com/seitanism/ComfyUI-H3-Motion-Context-MultiRef.git',
            'revision': '361624fb406b63eb6694442eac6c895fc1533a70',
            'path': 'runtime/ComfyUI/custom_nodes/ComfyUI-H3-Motion-Context-MultiRef'},
        'videohelpersuite': {
            'repository': 'https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git',
            'revision': '4ee72c065db22c9d96c2427954dc69e7b908444b',
            'path': 'runtime/ComfyUI/custom_nodes/ComfyUI-VideoHelperSuite'},
        'comfyui-hunyuanvideo-foley': {
            'repository': 'https://github.com/BobRandomNumber/ComfyUI-HunyuanVideo_Foley.git',
            'revision': 'b94f7aca877ff2be5bc264b057abee3dac682c1b',
            'path': 'runtime/ComfyUI/custom_nodes/ComfyUI-HunyuanVideo_Foley'},
        'comfyui-qwentts': {
            'repository': 'https://github.com/1038lab/ComfyUI-QwenTTS.git',
            'revision': 'd8122a8ba835b65fd65c113d2b273b1ad1579293',
            'path': 'runtime/ComfyUI/custom_nodes/ComfyUI-QwenTTS'},
        'comfyui-whisper': {
            'repository': 'https://github.com/yuvraj108c/ComfyUI-Whisper.git',
            'revision': '006a709848259ed3d69e2f9fcfd7a75f6c860ddd',
            'path': 'runtime/ComfyUI/custom_nodes/ComfyUI-Whisper'},
    }


def test_release_handoff_selects_the_declared_engine_not_a_fixed_name(tmp_path):
    inp = dict(archive='/release.zip', sha256='a' * 64, retain='/retained', root='/engine')
    for engine in ('comfyui', 'wan2gp'):
        args = ('engines', 'status', engine, '--root', '/engine')
        argv = release.release_cli_argv(**inp, engine=engine, cli_args=args)
        assert argv[argv.index('--engine') + 1] == engine
        assert argv[-len(args):] == args
    # The CLI engine must match the requested ``--engine``; an unknown token is refused.
    with pytest.raises(release.ReleaseError, match='handoff engine'):
        release.release_cli_argv(**inp, engine='comfyui',
                                 cli_args=('engines', 'status', 'wan2gp', '--root', '/engine'))
    with pytest.raises(release.ReleaseError, match='unsupported handoff engine'):
        release._handoff_recipe('/unread', engine='Not An Engine')
    # Two engines on one platform each resolve by identity, never by recipe order.
    for engine, pack in (('comfyui', 'vibecomfy'), ('wan2gp', 'wan2gp')):
        recipe = {'schema': 'astrid.engine-recipe.v1', 'engine': engine,
                  'platform': 'linux-x86_64-cu130', 'primary_environment': 'env',
                  'environments': [{'name': 'env', 'relative_path': f'runtime/{engine}',
                                    'python_version': '3.12.10', 'uv_version': '0.11.32'}]}
        raw = json.dumps(recipe).encode()
        rel = f'packs/{pack}/recipe.linux-cu130.json'
        ref = tmp_path / 'site/astrid' / rel
        ref.parent.mkdir(parents=True, exist_ok=True)
        ref.write_bytes(raw)
        manifest = tmp_path / 'site/astrid/packs' / pack / 'extensions/generation.engine'
        manifest.mkdir(parents=True, exist_ok=True)
        (manifest / f'{engine}.yaml').write_text(
            'api: 1\nrecipes:\n  - platform: linux-x86_64-cu130\n'
            f'    path: {rel}\n    sha256: "{hashlib.sha256(raw).hexdigest()}"\n')
    assert release._handoff_recipe(str(tmp_path), engine='comfyui')['relative_path'] == 'runtime/comfyui'
    assert release._handoff_recipe(str(tmp_path), engine='wan2gp')['relative_path'] == 'runtime/wan2gp'
    # An engine whose tree admits no linux recipe is refused, not resolved by order.
    (tmp_path / 'site/astrid/packs/wan2gp/extensions/generation.engine/wan2gp.yaml').write_text(
        'api: 1\nrecipes:\n  - platform: windows-x86_64-cu128\n    path: packs/wan2gp/w.json\n'
        f'    sha256: "{"c" * 64}"\n')
    with pytest.raises(release.ReleaseError, match='unique handoff recipe'):
        release._handoff_recipe(str(tmp_path), engine='wan2gp')


def test_release_handoff_refuses_an_ambiguous_engine_and_selects_the_qualified_pack(tmp_path):
    """A contribution's identity is its declaring pack plus the manifest stem, never the stem alone."""
    site = tmp_path / 'site/astrid'
    for pack, platform in (('alpha', 'linux-x86_64-cu130'), ('beta', 'windows-x86_64-cu128')):
        recipe = {'schema': 'astrid.engine-recipe.v1', 'engine': 'video', 'platform': platform,
                  'primary_environment': 'env',
                  'environments': [{'name': 'env', 'relative_path': f'runtime/{pack}',
                                    'python_version': '3.12.10', 'uv_version': '0.11.32'}]}
        raw = json.dumps(recipe).encode()
        rel = f'packs/{pack}/recipe.json'
        (site / rel).parent.mkdir(parents=True, exist_ok=True)
        (site / rel).write_bytes(raw)
        manifest = site / 'packs' / pack / 'extensions/generation.engine'
        manifest.mkdir(parents=True, exist_ok=True)
        (manifest / 'video.yaml').write_text(
            f'api: 1\nrecipes:\n  - platform: {platform}\n    path: {rel}\n'
            f'    sha256: "{hashlib.sha256(raw).hexdigest()}"\n')
    # Only alpha declares a Linux row, yet the bare name still belongs to two contributions.
    with pytest.raises(release.ReleaseError, match='ambiguous handoff engine: alpha.video, beta.video'):
        release._handoff_recipe(str(tmp_path), engine='video')
    assert release._handoff_recipe(str(tmp_path), engine='alpha.video')['relative_path'] == 'runtime/alpha'
    with pytest.raises(release.ReleaseError, match='no unique handoff recipe'):
        release._handoff_recipe(str(tmp_path), engine='beta.video')
    with pytest.raises(release.ReleaseError, match='unsupported handoff engine'):
        release._handoff_recipe(str(tmp_path), engine='alpha..video')
    declaration = site / 'packs/alpha/extensions/generation.engine/video.yaml'
    windows_row = (site / 'packs/beta/extensions/generation.engine/video.yaml').read_text().split('recipes:\n')[1]
    declaration.write_text(declaration.read_text() + windows_row * 2)
    with pytest.raises(release.ReleaseError, match='no unique handoff recipe'):
        release._handoff_recipe(tmp_path, engine='alpha.video')
    # A declaration whose recipe names another engine is not that engine's recipe.
    raw = json.dumps({'schema': 'astrid.engine-recipe.v1', 'engine': 'impostor',
                      'platform': 'linux-x86_64-cu130', 'primary_environment': 'env',
                      'environments': [{'name': 'env', 'relative_path': 'runtime/impostor',
                                        'python_version': '3.12.10', 'uv_version': '0.11.32'}]}).encode()
    (site / 'packs/gamma/recipe.json').parent.mkdir(parents=True)
    (site / 'packs/gamma/recipe.json').write_bytes(raw)
    (site / 'packs/gamma/extensions/generation.engine').mkdir(parents=True)
    (site / 'packs/gamma/extensions/generation.engine/video.yaml').write_text(
        'api: 1\nrecipes:\n  - platform: linux-x86_64-cu130\n    path: packs/gamma/recipe.json\n'
        f'    sha256: "{hashlib.sha256(raw).hexdigest()}"\n')
    with pytest.raises(release.ReleaseError, match='handoff recipe identity differs'):
        release._handoff_recipe(str(tmp_path), engine='gamma.video')


def test_release_handoff_binds_the_selected_contribution_not_a_same_owner_decoy(tmp_path, monkeypatch, capsys):
    from astrid.core.generation import engine_recipe as recipes
    from tests.core.generation.test_engine_recipe import _catalog

    engine = 'vibecomfy.comfyui'
    recipe_path = 'packs/runpod/recipe.linux-cu130.json'
    declaration = 'packs/vibecomfy/extensions/generation.engine/comfyui.yaml'
    bundled = recipes._ROOT
    recipe = recipes.load_recipe(engine, release.HANDOFF_PLATFORM)
    paths = [recipe_path, declaration, 'packs/vibecomfy/pack.yaml', 'packs/runpod/pack.yaml',
             recipe.models_lock.path, *(ref.path for ref in recipes.pin_set_refs(recipe.pins)),
             *(env.requirements.packaged_lock.path for env in recipe.environments),
             *(patch.replacement for patch in recipe.source_patches)]
    installed = tmp_path / 'installed'
    for path in paths:
        (installed / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(bundled / path, installed / path)
    # Same owner, engine and interpreter; the admitted recipe has a different health policy.
    raw = json.loads((installed / recipe_path).read_bytes())
    raw['health']['timeout_seconds'] += 1
    (installed / recipe_path).write_bytes(release.canonical(raw))
    original = (bundled / declaration).read_text()
    (installed / declaration).write_text(original.replace(
        release.digest((bundled / recipe_path).read_bytes()), release.digest((installed / recipe_path).read_bytes())))
    registry = _catalog(installed / 'packs', 'vibecomfy', 'runpod')
    selected, selection = recipes.load_recipe_selection(engine, release.HANDOFF_PLATFORM, registry=registry)
    assert selected.health != recipe.health
    identity = release.expected_identity('3.12.10')
    monkeypatch.setattr(release, 'interpreter_identity', lambda: identity)
    executed = []

    def record_exec(python, argv):
        executed.append(argv)
        raise SystemExit(0)
    monkeypatch.setattr(release.os, 'execv', record_exec)

    def launch(source, *, omit=None):
        # Even the decoy has a valid independent archive digest and every declared file hash.
        data = {'site/astrid/' + path: (source / path).read_bytes() for path in paths if path != omit}
        manifest = dict(format=1, complete=True, fixture=False, python=identity, missing=[], sources={}, wheels=[],
                        files={k: dict(sha256=release.digest(v), bytes=len(v)) for k, v in data.items()})
        data['release.json'] = release.canonical(manifest)
        archive = tmp_path / 'release.zip'
        with zipfile.ZipFile(archive, 'w') as bundle:
            for name, payload in data.items():
                item = zipfile.ZipInfo(name)
                item.create_system = 3
                item.external_attr = 0o100444 << 16
                bundle.writestr(item, payload)
        argv = release.release_cli_argv(archive=str(archive), sha256=release.digest(archive.read_bytes()),
                                        retain=str(tmp_path / 'keep'), root='/engine', engine=engine,
                                        selection_sha256=selection,
                                        cli_args=('engines', 'install', engine, '--root', '/engine'))
        return release.main(argv[5:])

    assert launch(bundled) == 1
    assert 'handoff selection differs from preview' in capsys.readouterr().err
    assert launch(installed, omit=recipe.pins.path) == 1
    assert 'handoff resource missing' in capsys.readouterr().err
    with (installed / 'packs/runpod/pack.yaml').open('a') as stream:
        stream.write('\n# changed owner\n')
    assert launch(installed) == 1
    assert 'handoff selection differs from preview' in capsys.readouterr().err
    shutil.copyfile(bundled / 'packs/runpod/pack.yaml', installed / 'packs/runpod/pack.yaml')
    assert not executed
    with pytest.raises(SystemExit):
        launch(installed)
    assert executed[0][-7:] == ['engines', 'install', engine, '--root', '/engine', '--selection-sha256', selection]


def test_fixture_cannot_launch_install_or_startup(archive_fixture):
    _, _, _, root = archive_fixture
    for args in (('cli', 'engines', 'install', 'comfyui', '--placement', 'local'),
                 ('startup', '--root', '/workspace/test', '--attempt', 'test'), ('check',)):
        result = subprocess.run([sys.executable, '-I', '-S', str(root / 'run.py'), *args],
                                capture_output=True, text=True, timeout=30)
        assert result.returncode == 1
        assert result.stderr.strip() == 'retained release execution refused'


def _refusal(stderr):
    """The canonical refusal line alone, or with a non-empty ``': <reason>'`` (R230.4.1)."""
    lines = stderr.strip().splitlines()
    if len(lines) != 1:
        return False
    line = lines[0]
    marker = 'release verification/build failed'
    return line == marker or (
        line.startswith(marker + ': ') and bool(line[len(marker) + 2:].strip()))


def test_explicit_entrypoint_verifier_refuses_fixture_and_tamper(archive_fixture, tmp_path):
    archive, _, sha, _ = archive_fixture
    argv = release.startup_argv(archive=str(archive), sha256=sha,
                                retain=str(tmp_path / 'retained'), root=str(tmp_path / 'engine'),
                                attempt='fixture', volume=str(tmp_path.parent), python=sys.executable)
    assert argv[:4] == (sys.executable, '-I', '-S', '-c')
    # Provider entrypoint/start-command arrays compose the exact same argv.
    entrypoint, start_command = argv[:4], argv[4:]
    result = subprocess.run([*entrypoint, *start_command], capture_output=True, text=True, timeout=30)
    assert result.returncode == 1 and _refusal(result.stderr)
    bad = tmp_path / 'bad.zip'
    bad.write_bytes(b'digest mismatch; never executed')
    args = list(argv)
    args[args.index('--archive') + 1] = str(bad)
    result = subprocess.run(args, capture_output=True, text=True, timeout=30)
    assert result.returncode == 1 and _refusal(result.stderr)
    assert not (tmp_path / 'engine').exists()


def test_archive_digest_tamper_refused_before_extraction(archive_fixture, tmp_path):
    archive, _, sha, _ = archive_fixture
    bad = tmp_path / 'bad.zip'
    data = bytearray(archive.read_bytes())
    data[len(data) // 2] ^= 1
    bad.write_bytes(data)
    with pytest.raises(release.ReleaseError, match='digest'):
        release.extract_release(bad, sha, tmp_path / 'retained')
    assert not (tmp_path / 'retained').exists()


def test_retained_file_tamper_and_extra_file_refused(archive_fixture):
    archive, _, sha, root = archive_fixture
    target = root / 'site/astrid/console.py'
    original = target.read_bytes()
    try:
        target.chmod(0o600)
        target.write_bytes(original + b'\n# tampered\n')
        with pytest.raises(release.ReleaseError, match='differs'):
            release.extract_release(archive, sha, root.parent)
    finally:
        target.write_bytes(original)
        target.chmod(0o444)
    extra = root / 'unexpected.py'
    try:
        extra.write_text('raise SystemExit(9)')
        with pytest.raises(release.ReleaseError, match='differs'):
            release.verify_tree(root)
    finally:
        extra.unlink()


@pytest.mark.parametrize('name,mode', [('../escape', 0o100444), ('/absolute', 0o100444),
                                      ('site/link', 0o120777), ('site/../escape', 0o100444)])
def test_archive_member_attack_refused(tmp_path, name, mode):
    archive = tmp_path / 'attack.zip'
    with zipfile.ZipFile(archive, 'w') as bundle:
        item = zipfile.ZipInfo(name)
        item.create_system = 3
        item.external_attr = mode << 16
        bundle.writestr(item, b'not executable')
    sha = hashlib.sha256(archive.read_bytes()).hexdigest()
    with pytest.raises(release.ReleaseError):
        release.extract_release(archive, sha, tmp_path / 'retained')
    assert not (tmp_path / 'escape').exists()


def test_provenance_must_bind_all_product_wheels(wheel_inputs):
    work, wheels, provenance = wheel_inputs
    changed = json.loads(json.dumps(provenance))
    changed['astrid']['wheel_sha256'] = '0' * 64
    with pytest.raises(release.ReleaseError, match='provenance'):
        release.build_release(wheels, changed, work / 'wrong-provenance', fixture=True)


def test_manifest_exact_member_set_and_duplicate_refused(tmp_path):
    for duplicate in (False, True):
        path = tmp_path / f'bad-{duplicate}.zip'
        with zipfile.ZipFile(path, 'w') as archive:
            for name, data in [('release.json', b'{"files":{}}'), ('extra.py', b'extra')]:
                item = zipfile.ZipInfo(name)
                item.create_system = 3
                item.external_attr = 0o100444 << 16
                archive.writestr(item, data)
            if duplicate:
                with pytest.warns(UserWarning):
                    archive.writestr(item, data)
        with pytest.raises(release.ReleaseError):
            release.extract_release(path, hashlib.sha256(path.read_bytes()).hexdigest(), tmp_path / 'retained')


def test_release_bootstrap_cli_requires_an_explicit_engine(capsys):
    """The public CLI must never silently pick a default engine (R195 finding 3)."""
    base = ['--archive', '/release.zip', '--sha256', 'a' * 64, '--retain', '/retained', '--root', '/engine']
    for argv in (['prepare-python', *base],
                 ['cli', *base, '--', 'engines', 'install', '/engine']):
        assert release.main(argv) == 1
        assert 'release bootstrap requires an explicit --engine' in capsys.readouterr().err
    # A conflicting selector is refused even though the canonical arguments name a real engine.
    assert release.main(['cli', *base, '--engine', 'wan2gp', '--', 'engines', 'install', 'comfyui', '--root', '/engine']) == 1
    assert 'must select the handoff engine' in capsys.readouterr().err

def test_release_cli_binds_embedded_selection_and_refuses_conflicting_preview():
    engine = 'vibecomfy.comfyui'
    kwargs = dict(archive='/release.zip', sha256='a' * 64, retain='/retained', root='/engine', engine=engine)
    args = ('engines', 'install', engine, '--root', '/engine', '--selection-sha256', 'b' * 64)
    argv = release.release_cli_argv(**kwargs, cli_args=args)
    handoff = argv[:argv.index('--')]
    assert handoff[handoff.index('--selection-sha256') + 1] == 'b' * 64
    with pytest.raises(release.ReleaseError, match='handoff contribution'):
        release.release_cli_argv(**kwargs, cli_args=args, selection_sha256='c' * 64)
    with pytest.raises(release.ReleaseError, match='handoff platform'):
        release.release_cli_argv(**kwargs, cli_args=(*args, '--platform=windows-x86_64-cu130'))


@pytest.mark.parametrize('engine', ['comfyui', 'wan2gp'])
def test_release_cli_argv_names_each_explicit_engine(engine):
    """Positive both-engine proof on the pure public argv (R195 finding 3)."""
    cli_args = ('engines', 'install', engine, '--root', '/engine')
    argv = release.release_cli_argv(archive='/release.zip', sha256='a' * 64, retain='/retained',
                                    root='/engine', cli_args=cli_args, engine=engine)
    assert argv[argv.index('--engine') + 1] == engine
    assert tuple(argv[-len(cli_args):]) == cli_args


@pytest.mark.parametrize('engine', ['comfyui', 'wan2gp'])
def test_release_bootstrap_cli_forwards_each_explicit_engine(engine, monkeypatch):
    """Both engines reach the interpreter handoff with the selector intact (R195 finding 3).

    The archive/interpreter work is stubbed so this proves engine identity on the
    public CLI alone: the engine is accepted, forwarded to the handoff unchanged,
    and the canonical CLI argv names the same engine.
    """
    cli_args = ('engines', 'install', engine, '--root', '/engine')
    parsed = {}
    monkeypatch.setattr(release, 'prepare_release_python',
                        lambda **kw: parsed.update(kw) or {'python': '/py', 'run': '/run'})

    def _record_exec(path, argv):
        parsed['exec'] = (path, tuple(argv))
        raise SystemExit(0)

    monkeypatch.setattr(release.os, 'execv', _record_exec)
    with pytest.raises(SystemExit):
        release.main(['cli', '--archive', '/release.zip', '--sha256', 'a' * 64, '--retain', '/retained',
                      '--root', '/engine', '--engine', engine, '--', *cli_args])
    assert parsed['engine'] == engine
    assert parsed['exec'][1][-len(cli_args):] == cli_args


@pytest.mark.parametrize('engine', ['vibecomfy.comfyui', 'wan2gp.wan2gp'])
def test_release_bootstrap_cli_forwards_a_qualified_engine(engine, monkeypatch):
    """A qualified ``<pack>.<engine>`` reaches the handoff and the canonical CLI unchanged."""
    cli_args = ('engines', 'status', engine, '--root', '/engine')
    argv = release.release_cli_argv(archive='/release.zip', sha256='a' * 64, retain='/retained',
                                    root='/engine', cli_args=cli_args, engine=engine)
    assert argv[argv.index('--engine') + 1] == engine
    parsed = {}
    monkeypatch.setattr(release, 'prepare_release_python',
                        lambda **kw: parsed.update(kw) or {'python': '/py', 'run': '/run'})

    def _record_exec(path, exec_argv):
        parsed['exec'] = (path, tuple(exec_argv))
        raise SystemExit(0)

    monkeypatch.setattr(release.os, 'execv', _record_exec)
    with pytest.raises(SystemExit):
        release.main(['cli', '--archive', '/release.zip', '--sha256', 'a' * 64, '--retain', '/retained',
                      '--root', '/engine', '--engine', engine, '--', *cli_args])
    assert parsed['engine'] == engine
    assert parsed['exec'][1][-len(cli_args):] == cli_args
    # The public parser still refuses a malformed selector before any release work.
    with pytest.raises(SystemExit) as stopped:
        release.main(['prepare-python', '--archive', '/release.zip', '--sha256', 'a' * 64,
                      '--retain', '/retained', '--root', '/engine', '--engine', 'Bad..Engine'])
    assert stopped.value.code == 2



def test_release_cli_argv_refuses_a_conflicting_explicit_engine():
    with pytest.raises(release.ReleaseError, match='must select the handoff engine'):
        release.release_cli_argv(archive='/release.zip', sha256='a' * 64, retain='/retained', root='/engine',
                                 cli_args=('engines', 'install', 'wan2gp', '--root', '/engine'), engine='comfyui')
