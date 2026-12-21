import base64
import hashlib
import io
import json
import lzma
import os
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

import pytest

from astrid.core.generation import engine_bootstrap as bootstrap
from astrid.core.generation.engine_contracts import IntegrityError, RecipeValidationError, UnsafePathError

ARGV = ('engines', 'install', 'comfyui', '--dry-run', '--root', '/tmp/astrid-plan')


def run(bundle, env=None, loader=None):
    command = list(bundle.command)
    if loader is not None:
        command[-1] = loader
    return subprocess.run(command, env={**{key: os.environ[key] for key in ('PATH', 'TMPDIR')
                                          if key in os.environ}, **(env or bundle.env)},
                          text=True, capture_output=True, timeout=30)


def repack(bundle, archive=None, spec=None):
    env = dict(bundle.env)
    spec = spec or json.loads(base64.b64decode(env['ASTRID_ENGINE_SPEC']))
    if archive is not None:
        env['ASTRID_ENGINE_SOURCE'] = base64.b64encode(lzma.compress(archive)).decode()
        spec['source_sha256'] = hashlib.sha256(archive).hexdigest()
    raw = json.dumps(spec, sort_keys=True, separators=(',', ':'), ensure_ascii=False).encode()
    old = hashlib.sha256(base64.b64decode(bundle.env['ASTRID_ENGINE_SPEC'])).hexdigest()
    loader = bundle.command[-1].replace(old, hashlib.sha256(raw).hexdigest())
    env['ASTRID_ENGINE_SPEC'] = base64.b64encode(raw).decode()
    return env, loader


def unzip(bundle):
    return lzma.decompress(base64.b64decode(bundle.env['ASTRID_ENGINE_SOURCE']))


def copy_closure(monkeypatch, tmp_path, *, metadata=True):
    root = Path(bootstrap.__file__).resolve().parents[3]
    receipt_files = ['astrid/' + name for name in
                     bootstrap.engine_recipe.selection_receipt_paths(*bootstrap._selection_target(ARGV))]
    for name in (*bootstrap._FILES, *bootstrap._data_files(), *receipt_files):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(root / name, target)
    fake = tmp_path / 'astrid/core/generation/engine_bootstrap.py'
    fake.write_text('')
    shutil.copyfile(root / 'astrid/core/generation/_engine_bootstrap_loader.py',
                    fake.parent / '_engine_bootstrap_loader.py')
    shutil.copyfile(root / 'pyproject.toml', tmp_path / 'pyproject.toml')
    if metadata:
        shutil.copytree(root / 'astrid.egg-info', tmp_path / 'astrid.egg-info')
    monkeypatch.setattr(bootstrap, '__file__', str(fake))
    monkeypatch.setattr(bootstrap.engine_recipe, '_ROOT', tmp_path / 'astrid')


def test_console_dry_run_and_help_are_isolated_and_exact():
    b = bootstrap.build_cli_bootstrap(ARGV)
    free_bytes = 2**63 - 1
    loader = b.command[-1].replace(
        "raise SystemExit(entries[0].load()())",
        "entry = entries[0].load()\n"
        "    print('ORIGIN=' + sys.modules['astrid.console'].__file__, file=sys.stderr)\n"
        "    import astrid.core.engine_cli as _cli\n"
        f"    _cli._disk_anchor = lambda root: (root, 1, 1, {free_bytes})\n"
        "    raise SystemExit(entry())",
    )
    result = run(b, loader=loader)
    assert result.returncode == 0, result.stderr
    assert 'ORIGIN=' in result.stderr and 'astrid-engine-cli-' in result.stderr
    plan = json.loads(result.stdout)
    assert {step['kind'] for step in plan['plan']['steps']} == {'source', 'environment', 'start', 'health'}
    # Plan 32 T5h: an install is model-free; the gate is the policy free-space floor, not model bytes.
    from astrid.core.engine_cli import ENGINE_INSTALL_MIN_FREE_BYTES
    assert plan['disk_check'] == {
        'required_bytes': ENGINE_INSTALL_MIN_FREE_BYTES, 'free_bytes': free_bytes,
        'status': 'ok', 'basis': 'minimum_free_space_floor',
    }
    local_code = (
        f"import astrid.core.engine_cli as c; c._disk_anchor = lambda root: (root, 1, 1, {free_bytes}); "
        "from astrid.console import main; raise SystemExit(main())"
    )
    local = subprocess.run([sys.executable, '-c', local_code, *ARGV],
                           env={**os.environ, 'PYTHONDONTWRITEBYTECODE': '1'}, text=True, capture_output=True)
    assert local.returncode == 0 and result.stdout == local.stdout
    help_result = run(bootstrap.build_cli_bootstrap(('engines', '--help')))
    assert help_result.returncode == 0 and 'astrid engines' in help_result.stdout
    assert not Path('/tmp/astrid-plan').exists()


def test_exact_bytes_determinism_and_identity():
    a = bootstrap.build_cli_bootstrap(ARGV)
    b = bootstrap.build_cli_bootstrap(ARGV)
    assert a == b
    with zipfile.ZipFile(io.BytesIO(unzip(a))) as z:
        for name in (*bootstrap._FILES, *bootstrap._data_files()):
            content = Path(name).read_bytes()
            assert z.read(name) == content
            assert a.files[name] == hashlib.sha256(content).hexdigest()
        assert z.read('astrid-0.1.0.dist-info/entry_points.txt').find(b'astrid = astrid.console:main') >= 0


def test_change_and_missing_source(monkeypatch, tmp_path):
    copy_closure(monkeypatch, tmp_path)
    initial = bootstrap.build_cli_bootstrap(ARGV)
    for name in ('astrid/core/engine_cli.py', bootstrap._data_files()[0]):
        path = tmp_path / name
        original = path.read_bytes()
        path.write_bytes(original + b' ')
        assert bootstrap.build_cli_bootstrap(ARGV).source_sha256 != initial.source_sha256
        path.write_bytes(original)
    recipe = bootstrap.engine_recipe.load_recipe(ARGV[2], 'linux-x86_64-cu130')
    pins = tmp_path / 'astrid' / recipe.pins.path
    original = pins.read_bytes()
    pins.write_bytes(original + b' ')
    with pytest.raises(IntegrityError, match='digest mismatch'):
        bootstrap.build_cli_bootstrap(ARGV)
    pins.write_bytes(original)
    (tmp_path / bootstrap._FILES[0]).unlink()
    with pytest.raises(IntegrityError):
        bootstrap.build_cli_bootstrap(ARGV)


def test_new_declared_patch_is_bundled(monkeypatch, tmp_path):
    copy_closure(monkeypatch, tmp_path)
    entry = next(entry for entry in bootstrap.engine_recipe.load_recipe_index().entries
                 if entry.engine == ARGV[2] and entry.platform == 'linux-x86_64-cu130')
    recipe_path = tmp_path / 'astrid' / entry.recipe.path
    recipe = json.loads(recipe_path.read_bytes())
    replacement = 'packs/bootstrap-fixture/replacement.txt'
    content = b'# declared replacement\n'
    digest = hashlib.sha256(content).hexdigest()
    target = tmp_path / 'astrid' / replacement
    target.parent.mkdir(parents=True)
    target.write_bytes(content)
    recipe.setdefault('source_patches', []).append({
        'source': recipe['source_bindings'][0]['name'], 'path': 'extra.py',
        'sha256_before': '0' * 64, 'sha256_after': digest, 'replacement': replacement,
    })
    recipe_path.write_text(json.dumps(recipe))
    recipe_digest = hashlib.sha256(recipe_path.read_bytes()).hexdigest()
    for name in bootstrap.engine_recipe.declaration_paths():
        declaration = tmp_path / 'astrid' / name
        declaration.write_text(declaration.read_text().replace(entry.recipe.sha256, recipe_digest))
    bundle = bootstrap.build_cli_bootstrap(ARGV)
    name = 'astrid/' + replacement
    assert bundle.files[name] == digest
    with zipfile.ZipFile(io.BytesIO(unzip(bundle))) as archive:
        assert archive.read(name) == content
    result = run(bundle)
    assert result.returncode == 0, result.stderr
    target.write_bytes(content + b'changed')
    with pytest.raises(IntegrityError, match='digest mismatch'):
        bootstrap.build_cli_bootstrap(ARGV)


def test_real_patch_closure_and_source_budget():
    # The source travels in an environment variable via exec, with no remote caller.
    # 120 KiB admits the declared patch closure (~103 KiB with the transformers 5 TTS
    # patches), below Linux's 128 KiB per-string limit. The independent 136 KiB
    # aggregate budget still applies, and the loader enforces the same two numbers.
    assert bootstrap._SOURCE_LIMIT == 122880
    assert bootstrap._TOTAL_LIMIT == 139264
    loader = (Path(bootstrap.__file__).with_name('_engine_bootstrap_loader.py')).read_text()
    assert 'SOURCE_LIMIT = 122880\n' in loader and '> 139264):' in loader
    bundle = bootstrap.build_cli_bootstrap(ARGV)
    recipe = bootstrap.engine_recipe.load_recipe(ARGV[2], 'linux-x86_64-cu130')
    assert recipe.source_patches
    for patch in recipe.source_patches:
        assert bundle.files['astrid/' + patch.replacement] == patch.sha256_after
    source_size = len(bundle.env['ASTRID_ENGINE_SOURCE'])
    # The closure outgrew the old 64 KiB budget once declared patch files travel with the recipe;
    # the limit is our own (an env string, under Linux's 131072-byte per-string cap).
    assert 65536 < source_size <= bootstrap._SOURCE_LIMIT < 131072
    assert len('ASTRID_ENGINE_SOURCE=') + bootstrap._SOURCE_LIMIT + 1 <= 131072


@pytest.mark.parametrize('parent', [False, True])
def test_declared_patch_symlinks_refused(monkeypatch, tmp_path, parent):
    copy_closure(monkeypatch, tmp_path)
    recipe = bootstrap.engine_recipe.load_recipe(ARGV[2], 'linux-x86_64-cu130')
    path = tmp_path / 'astrid' / recipe.source_patches[0].replacement
    if parent:
        path = path.parent
    moved = path.with_name(path.name + '-moved')
    path.rename(moved)
    path.symlink_to(moved, target_is_directory=parent)
    # A symlinked patch file is refused by recipe loading (unsafe path); a symlinked
    # parent directory is refused by the bootstrap's own closure check (integrity).
    with pytest.raises((IntegrityError, UnsafePathError)):
        bootstrap.build_cli_bootstrap(ARGV)


@pytest.mark.parametrize('argv', [(), ('status',), ('engines', 'install', 'comfyui'),
    ('engines', 'install', 'comfyui', '--dry-run', '--token', 'secret'),
    ('engines', 'install', 'comfyui', '--dry-run', '--root', '/x?token=secret'),
    ('engines', 'install', 'comfyui', '--dry-run', '--dry-run')])
def test_public_argv_refusal(argv):
    with pytest.raises(RecipeValidationError): bootstrap.build_cli_bootstrap(argv)


@pytest.mark.parametrize('name', ['_SOURCE_LIMIT', '_ARCHIVE_LIMIT', '_SPEC_LIMIT', '_TOTAL_LIMIT'])
def test_all_builder_caps(monkeypatch, name):
    monkeypatch.setattr(bootstrap, name, 1)
    with pytest.raises((IntegrityError, RecipeValidationError)): bootstrap.build_cli_bootstrap(ARGV)


def test_tampering_and_amplification():
    b = bootstrap.build_cli_bootstrap(ARGV)
    for key in b.env:
        env = dict(b.env); env[key] = env[key][:-4] + 'AAAA'
        assert run(b, env).returncode != 0
    env = dict(b.env)
    env['ASTRID_ENGINE_SOURCE'] = base64.b64encode(lzma.compress(b'x' * 1000000)).decode()
    assert run(b, env).returncode != 0
    env = dict(b.env); env['ASTRID_ENGINE_SOURCE'] = 'A' * (bootstrap._SOURCE_LIMIT + 4)
    assert run(b, env).returncode != 0
    spec = json.loads(base64.b64decode(b.env['ASTRID_ENGINE_SPEC']))
    spec['files']['astrid/__init__.py'] = '0' * 64
    env, loader = repack(b, spec=spec)
    assert run(b, env, loader).returncode != 0


@pytest.mark.parametrize('kind', ['duplicate', 'unsafe', 'alias', 'symlink', 'oversize', 'missing'])
def test_bad_zip_members_refused(kind):
    b = bootstrap.build_cli_bootstrap(ARGV)
    original = unzip(b)
    with zipfile.ZipFile(io.BytesIO(original)) as src:
        entries = [(i, src.read(i)) for i in src.infolist()]
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w') as dst:
        for i, data in entries:
            if kind == 'missing' and i.filename == 'astrid/__init__.py': continue
            if i.filename == 'astrid/__init__.py':
                if kind == 'unsafe': i.filename = '../escape'
                if kind == 'alias': i.filename = 'astrid/./__init__.py'
                if kind == 'symlink': i.external_attr = 0o120777 << 16
                if kind == 'oversize': data = b'x' * 524289
            dst.writestr(i, data)
        if kind == 'duplicate': dst.writestr(entries[0][0], entries[0][1])
    spec = json.loads(base64.b64decode(b.env['ASTRID_ENGINE_SPEC']))
    if kind in ('unsafe', 'alias'):
        spec['files']['../escape' if kind == 'unsafe' else 'astrid/./__init__.py'] = spec['files'].pop('astrid/__init__.py')
    env, loader = repack(b, out.getvalue(), spec)
    assert run(b, env, loader).returncode != 0


def test_execution_is_not_qualified():
    with pytest.raises(RecipeValidationError):
        bootstrap.build_cli_bootstrap(('engines', 'install', 'comfyui'))


def test_real_console_execution_refuses_without_a2(tmp_path):
    # The CLI has a real backend; this fixture stops at the free-space floor gate
    # before backend/custody/install work can begin.
    b = bootstrap.build_cli_bootstrap(ARGV)
    spec = json.loads(base64.b64decode(b.env['ASTRID_ENGINE_SPEC']))
    root = tmp_path / 'uncreated-engine-root'
    assert not root.exists()
    spec['argv'] = ['engines', 'install', 'comfyui', '--root', str(root)]
    env, loader = repack(b, spec=spec)
    sentinel = tmp_path / 'operation-sentinel'
    loader = loader.replace(
        "raise SystemExit(entries[0].load()())",
        "import astrid.core.engine_cli as _cli\n"
        "    def _unexpected(*args, **kwargs):\n"
        f"        open({str(sentinel)!r}, 'w').write('entered')\n"
        "        raise RuntimeError('bootstrap fixture operation sentinel entered')\n"
        "    _cli._disk_anchor = lambda root: (root, 1, 1, 0)\n"
        "    _cli._default_backend = _unexpected\n"
        "    _cli._custody_preflight = _unexpected\n"
        "    _cli.install_engine = _unexpected\n"
        "    raise SystemExit(entries[0].load()())",
    )
    result = run(b, env, loader)
    assert result.returncode == 1
    from astrid.core.engine_cli import ENGINE_INSTALL_MIN_FREE_BYTES
    assert json.loads(result.stderr) == {'error': {
        'code': 'ENGINE_INSTALL_INSUFFICIENT_DISK', 'step': None,
        # 9bbd06e35: every engine refusal names the check that fired.
        'reason': 'insufficient disk space for engine installation',
        'retryable': True, 'recovery_handle': None,
        'message': 'Free disk space or choose a different --root, then retry.',
        'required_bytes': ENGINE_INSTALL_MIN_FREE_BYTES, 'free_bytes': 0,
    }}
    assert not sentinel.exists()
    assert not root.exists()


def test_loader_spec_and_archive_boundaries():
    b = bootstrap.build_cli_bootstrap(ARGV)
    env = dict(b.env)
    env['ASTRID_ENGINE_SPEC'] = base64.b64encode(b'x' * 16385).decode()
    assert run(b, env).returncode != 0
    env = dict(b.env)
    env['ASTRID_ENGINE_SOURCE'] = base64.b64encode(lzma.compress(b'x' * 524289)).decode()
    assert run(b, env).returncode != 0


@pytest.mark.parametrize('form', ['egg-info', 'dist-info'])
def test_real_path_distribution_metadata_forms(monkeypatch, tmp_path, form):
    import importlib.metadata

    original = importlib.metadata.distribution('astrid')
    original_root = Path(original._path)
    metadata_file = 'PKG-INFO' if original_root.name.endswith('.egg-info') else 'METADATA'
    metadata = (original_root / metadata_file).read_bytes()
    entries = (original_root / 'entry_points.txt').read_bytes()
    root = tmp_path / ('astrid.' + form if form == 'egg-info' else 'astrid-0.1.0.dist-info')
    root.mkdir()
    (root / ('PKG-INFO' if form == 'egg-info' else 'METADATA')).write_bytes(metadata)
    (root / 'entry_points.txt').write_bytes(entries)
    dist = importlib.metadata.PathDistribution(root)
    monkeypatch.setattr(bootstrap.importlib.metadata, 'distributions', lambda **kwargs: [dist])
    bundle = bootstrap.build_cli_bootstrap(ARGV)
    with zipfile.ZipFile(io.BytesIO(unzip(bundle))) as archive:
        assert archive.read(f'astrid-{dist.version}.dist-info/METADATA') == metadata
        assert archive.read(f'astrid-{dist.version}.dist-info/entry_points.txt') == entries
    result = run(bundle)
    assert result.returncode == 0, result.stderr
    assert {s['kind'] for s in json.loads(result.stdout)['plan']['steps']} == {'source', 'environment', 'start', 'health'}


def test_missing_or_unsupported_distribution_metadata(monkeypatch, tmp_path):
    import importlib.metadata

    for dirname in ('astrid.egg-info', 'astrid-0.1.0.dist-info', 'astrid.other'):
        root = tmp_path / dirname
        root.mkdir()
        monkeypatch.setattr(bootstrap.importlib.metadata, 'distributions',
                            lambda **kwargs: [importlib.metadata.PathDistribution(root)])
        with pytest.raises(IntegrityError):
            bootstrap.build_cli_bootstrap(ARGV)
    root = tmp_path / 'partial.egg-info'
    root.mkdir()
    (root / 'PKG-INFO').write_bytes(b'Metadata-Version: 2.1\nName: astrid\nVersion: 0.1.0\n')
    monkeypatch.setattr(bootstrap.importlib.metadata, 'distributions',
                        lambda **kwargs: [importlib.metadata.PathDistribution(root)])
    with pytest.raises(IntegrityError):
        bootstrap.build_cli_bootstrap(ARGV)
    monkeypatch.setattr(bootstrap.importlib.metadata, 'distributions', lambda **kwargs: [object()])
    with pytest.raises(IntegrityError):
        bootstrap.build_cli_bootstrap(ARGV)


def test_stale_or_missing_local_metadata_refused(monkeypatch, tmp_path):
    import importlib.metadata

    root = Path(bootstrap.__file__).resolve().parents[3]
    copy_closure(monkeypatch, tmp_path, metadata=False)
    with pytest.raises(IntegrityError):
        bootstrap.build_cli_bootstrap(ARGV)
    shutil.copytree(root / 'astrid.egg-info', tmp_path / 'astrid.egg-info')
    entries = tmp_path / 'astrid.egg-info/entry_points.txt'
    entries.write_text(entries.read_text().replace('astrid.console:main', 'astrid.omp_agent:main'))
    with pytest.raises(IntegrityError):
        bootstrap.build_cli_bootstrap(ARGV)
    shutil.copyfile(root / 'astrid.egg-info/entry_points.txt', entries)
    metadata = tmp_path / 'astrid.egg-info/PKG-INFO'
    metadata.write_text(metadata.read_text().replace('Version: 0.1.0', 'Version: 9.9.9'))
    with pytest.raises(IntegrityError):
        bootstrap.build_cli_bootstrap(ARGV)


def test_implicit_local_root_planning_in_bootstrap(tmp_path):
    from astrid.core.generation.engine_local_endpoint import record_engine_root

    root = str(tmp_path / 'registered')
    record_engine_root('comfyui', root)
    bundle = bootstrap.build_cli_bootstrap(('engines', 'install', 'comfyui', '--dry-run'))
    result = run(bundle, env={**bundle.env, 'HOME': str(Path.home())})
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['plan']['root'] == root


def test_sealed_selection_receipt_matches_direct_selection(monkeypatch, tmp_path):
    recipes = bootstrap.engine_recipe
    engine, platform = 'comfyui', recipes.DEFAULT_PLATFORM
    direct = recipes.load_recipe_selection(engine, platform)[1]
    receipt = recipes.build_selection_receipt(engine, platform)
    path = tmp_path / '_bootstrap_selection.json'
    path.write_text(json.dumps(receipt), encoding='utf-8')
    monkeypatch.setattr(recipes, '_SELECTION_RECEIPT', path)
    assert recipes.load_recipe_selection(engine, platform)[1] == direct

    lock = sorted(receipt['verified_locks'])[0]
    tampered = {**receipt, 'verified_locks': {**receipt['verified_locks'], lock: '0' * 64}}
    path.write_text(json.dumps(tampered), encoding='utf-8')
    with pytest.raises(IntegrityError):
        recipes.load_recipe_selection(engine, platform)

    owner = sorted(receipt['pack_manifests'])[0]
    unverified = {**receipt, 'pack_manifests': {k: v for k, v in receipt['pack_manifests'].items() if k != owner}}
    path.write_text(json.dumps(unverified), encoding='utf-8')
    with pytest.raises(IntegrityError):
        recipes.load_recipe_selection(engine, platform)


def test_bootstrap_seals_the_installed_selection_identity(tmp_path):
    from astrid.core.generation.engine_local_endpoint import record_engine_root

    record_engine_root('comfyui', str(tmp_path / 'registered'))
    bundle = bootstrap.build_cli_bootstrap(ARGV)
    with zipfile.ZipFile(io.BytesIO(unzip(bundle))) as bundle_zip:
        sealed = json.loads(bundle_zip.read('astrid/core/generation/_bootstrap_selection.json'))
    assert sealed == bootstrap.engine_recipe.build_selection_receipt('comfyui', bootstrap.engine_recipe.DEFAULT_PLATFORM)
    assert sealed['pack_manifests'] and sealed['verified_locks']
    result = run(bundle, env={**bundle.env, 'HOME': str(Path.home())})
    assert result.returncode == 0, result.stderr


def test_bootstrap_refuses_a_planted_selection_receipt(monkeypatch, tmp_path):
    copy_closure(monkeypatch, tmp_path)
    (tmp_path / 'astrid/core/generation/_bootstrap_selection.json').write_text('{}', encoding='utf-8')
    with pytest.raises(IntegrityError):
        bootstrap.build_cli_bootstrap(ARGV)
