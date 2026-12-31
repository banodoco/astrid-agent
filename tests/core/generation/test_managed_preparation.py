"""Host-origin preparation refuses drift and retains uncertain native custody."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from astrid.core.generation.engine_contracts import CommandResult, CustodyUnresolved, IntegrityError
from astrid.core.generation.managed_preparation import (
    ManagedEnginePreparation, PREPARATION_ENV, SCHEMA, digest, read_preparation,
)


@pytest.fixture
def preparation(tmp_path, monkeypatch):
    source = tmp_path / 'workflow.json'
    source.write_text('{}')
    manifest = {'engine': 'comfyui', 'base': None, 'models': [], 'extra': {'nodes': []},
                'models_root': str(tmp_path / 'models')}
    body = {'schema': SCHEMA, 'task_id': 'task', 'attempt_id': 'attempt', 'execution_identity': 'execution',
        'inputs': {'workflow': hashlib.sha256(source.read_bytes()).hexdigest()},
        'manifest': manifest, 'manifest_sha256': digest(manifest),
        'installation': {'root': str(tmp_path / 'install'), 'receipt_sha256': 'a' * 64,
                         'recipe_sha256': 'b' * 64, 'helper_sha256': 'c' * 64},
        'endpoint': 'http://127.0.0.1:8188', 'output_dir': str(tmp_path / 'output'), 'placement': 'managed',
        'mode': 'check', 'alignment': {'mode': 'check', 'missing': [], 'fetched': [], 'verified': True, 'status': 'ready'},
        'health': {'healthy': True, 'object_info_sha256': 'd' * 64, 'required_nodes_present': True}}
    monkeypatch.delenv('ASTRID_ALIGN', raising=False)
    return body, source


def test_preparation_engine_copies_table_entry_and_refuses_missing(monkeypatch):
    from astrid.core.contracts.errors import AstridValueError
    from astrid.core.generation import entries
    from astrid.core.generation.managed_preparation import _preparation_engine

    shared = SimpleNamespace(commands=None)
    monkeypatch.setattr(entries, 'engine_table', lambda: {'comfyui': shared})
    assert _preparation_engine('comfyui') is not shared
    assert _preparation_engine(None) is not shared
    for name, expected in [('unknown', 'unknown'), (None, 'comfyui')]:
        monkeypatch.setattr(entries, 'engine_table', lambda: {})
        with pytest.raises(AstridValueError) as caught:
            _preparation_engine(name)
        assert str(caught.value) == f"no generation.engine contribution for {expected!r}"


@pytest.mark.parametrize('missing_field', ['sha256', 'size'])
def test_judge_declarations_reports_every_unpinned_ready_model(tmp_path, monkeypatch, missing_field):
    import importlib.util
    from astrid.core.generation.managed_preparation import judge_declarations
    from vibecomfy.registry.ready import workflow_from_ready

    engine_path = Path(__file__).resolve().parents[3] / (
        'astrid/packs/vibecomfy/extensions/generation.engine/comfyui_engine.py')
    spec = importlib.util.spec_from_file_location('managed_preparation_test_engine', engine_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # Render the shipped ready template, then fill a real public input before
    # emitting it through judge_declarations' canonical ready-template path.
    workflow = workflow_from_ready('image/z_image_turbo')
    workflow.set_input('prompt', 'a small red lighthouse beside a quiet sea')
    assets = workflow.metadata['model_assets']
    assert len(assets) > 1
    model_names = [asset['name'] for asset in assets]
    engine = module.ComfyUIEngine()
    requirements = engine.workflow_requirements

    def incomplete_requirements(workflows):
        manifest = requirements(workflows)
        for row in manifest['models']:
            row[missing_field] = None
        return manifest

    # Keep the rendered workflow byte-for-byte semantically genuine. Inject
    # incomplete declaration rows at the engine's manifest boundary instead
    # of corrupting canonical workflow metadata before it is serialized.
    monkeypatch.setattr(engine, 'workflow_requirements', incomplete_requirements)

    with pytest.raises(IntegrityError, match='no declared digest') as caught:
        judge_declarations(workflow, tmp_path / 'scratch', engine)

    assert str(caught.value).endswith(', '.join(model_names))
    assert (tmp_path / 'scratch/canonical/workflow.py').is_file()


@pytest.mark.parametrize('change', ['task', 'mode', 'verified', 'manifest-extra', 'partial-inputs', 'relative-models', 'relative-output', 'source-drift'])
def test_preparation_refuses_other_attempt_or_changed_inputs(preparation, monkeypatch, change):
    body, source = preparation
    if change == 'task': body['task_id'] = 'another-task'
    if change == 'mode': body['mode'] = 'trust'
    if change == 'verified': body['alignment']['verified'] = False
    if change == 'manifest-extra':
        body['manifest']['lockfile'] = '/ambient/lock'
        body['manifest_sha256'] = digest(body['manifest'])
    if change == 'partial-inputs': body['inputs'] = {'python': 'a' * 64}
    if change == 'relative-models':
        body['manifest']['models_root'] = 'models'
        body['manifest_sha256'] = digest(body['manifest'])
    if change == 'relative-output': body['output_dir'] = 'output'
    if change == 'source-drift': source.write_text('{"changed":true}')
    monkeypatch.setenv(PREPARATION_ENV, json.dumps(body))
    with pytest.raises(ValueError):
        read_preparation(task='task', attempt='attempt', endpoint=body['endpoint'],
                         execution_identity='execution', inputs={'workflow': source})


def test_preparation_accepts_only_exact_host_attempt_bytes(preparation, monkeypatch):
    body, source = preparation
    monkeypatch.setenv(PREPARATION_ENV, json.dumps(body))
    assert read_preparation(task='task', attempt='attempt', endpoint=body['endpoint'],
                            execution_identity='execution', inputs={'workflow': source}) == body


@pytest.mark.parametrize("receipt_bytes", [None, "{"])
def test_preparation_keeps_installation_guidance_for_unreadable_receipt(tmp_path, monkeypatch, receipt_bytes):
    from astrid.core.generation import engine_local_endpoint
    from astrid.core.generation.engine_local_endpoint import EngineNotInstalled

    root = tmp_path / "engine"
    monkeypatch.setattr(engine_local_endpoint, "default_engine_root", lambda _engine: str(root))
    if receipt_bytes is not None:
        receipt = root / ".astrid-engine" / "install.json"
        receipt.parent.mkdir(parents=True)
        receipt.write_text(receipt_bytes)
    workflow = tmp_path / "workflow.json"
    workflow.write_text("{}")
    preparation = ManagedEnginePreparation(task="task", attempt="attempt", mode="check",
        deadline=time.monotonic() + 5, cancelled=lambda: False, scratch=tmp_path / "scratch")
    try:
        with pytest.raises(EngineNotInstalled, match="astrid engines install comfyui") as error:
            preparation.prepare(workflow, execution_identity="execution", inputs={},
                                canonical_workflow=SimpleNamespace(metadata={}), input_digests={})
        assert error.value.next_action == "astrid engines install comfyui"
    finally:
        preparation.close()


def test_uncertain_preparation_keeps_lock_and_canonical_staging(tmp_path):
    from astrid.packs.vibecomfy.shared.bundle_inputs import staged_workflow_path
    originals = {name: tmp_path / name for name in ('python', 'companion', 'source')}
    for path in originals.values(): path.write_text(path.name)
    staged = None
    with pytest.raises(CustodyUnresolved):
        with staged_workflow_path(workflow=None, **originals, scratch=tmp_path / 'staged',
                                  preserve_on_error=(CustodyUnresolved,)) as (workflow, _):
            staged = workflow
            raise CustodyUnresolved('owned command still may read this workflow')
    assert staged is not None and staged.is_file()
    assert staged.with_name('workflow.vibe.json').is_file()
    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep.uncertain = True
    prep.lock = SimpleNamespace(__exit__=lambda *args: pytest.fail('uncertain lock released'))
    with pytest.raises(CustodyUnresolved): prep.close()


def test_preparation_failure_remains_primary_when_owned_stop_is_unconfirmed(tmp_path):
    preparation = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    original = ValueError("alignment failed")
    preparation.uncertain = False
    preparation._prepare = lambda *args, **kwargs: (_ for _ in ()).throw(original)
    def fail_stop():
        preparation.uncertain = True
        raise CustodyUnresolved("owned engine stop is unconfirmed")
    preparation._stop_preparing_engine = fail_stop
    try:
        with pytest.raises(ValueError) as caught:
            preparation.prepare(tmp_path / "workflow", execution_identity="execution", inputs={},
                                canonical_workflow=None, input_digests={})
        assert caught.value is original
        assert any("owned engine stop is unconfirmed" in note for note in caught.value.__notes__)
        from astrid.core.generation import managed_preparation
        assert managed_preparation._UNRESOLVED_CUSTODY[id(preparation)] is preparation
    finally:
        from astrid.core.generation import managed_preparation
        managed_preparation._UNRESOLVED_CUSTODY.pop(id(preparation), None)


def test_owned_engine_stop_failure_is_logged_and_reported_as_unconfirmed_custody(monkeypatch, caplog, capsys):
    import logging

    from astrid.core.generation import managed_preparation

    stop_failure = RuntimeError("injected owned stop failure")
    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep._preparing_engine = True
    prep.uncertain = False
    service = SimpleNamespace(stop_owned=lambda **_kwargs: None)
    monkeypatch.setattr(service, 'stop_owned', lambda **_kwargs: (_ for _ in ()).throw(stop_failure))
    prep.context = SimpleNamespace(service_client=service)

    with caplog.at_level(logging.DEBUG, logger=managed_preparation.__name__):
        with pytest.raises(CustodyUnresolved) as caught:
            prep._stop_preparing_engine()

    assert prep.uncertain is True
    assert prep._preparing_engine is True
    assert caught.value.code == "custody_unresolved"
    assert str(caught.value) == "managed preparation failed; exact owned engine stop remains unconfirmed"
    assert caught.value.__notes__ == ["owned engine stop failed: RuntimeError"]
    assert "managed preparation owned-engine stop failed" in caplog.text
    assert "injected owned stop failure" in caplog.text
    assert not capsys.readouterr().err


@pytest.fixture
def doctor_case():
    """Keep one fake supervisor alive across separate preparation owners."""
    from astrid.core.generation import managed_preparation

    state = SimpleNamespace(running=True, failure=IntegrityError('unknown node input'),
                            health_failure=False, schema='d' * 64, stops=[], starts=[],
                            health_checks=0, preparations=[])

    def stop_owned(*, deadline):
        state.stops.append((time.monotonic(), deadline))
        state.running = False

    def start(*, readonly):
        assert readonly is False
        action = 'skipped' if state.running else 'executed'
        state.starts.append(action)
        state.running = True
        return action, {}

    def preparation():
        prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
        prep._preparing_engine = prep.uncertain = False
        prep.report = prep.lock = None
        prep._workflow_classes = ['SaveTranscript']
        prep.engine_restarted = False
        prep.deadline = time.monotonic() + 60
        prep.cancelled = lambda: False
        prep.recipe = SimpleNamespace(start=SimpleNamespace(port=8188))
        prep.context = SimpleNamespace(service_client=SimpleNamespace(stop_owned=stop_owned))
        prep._verify_alignment = lambda *args: None
        prep._alignment_verification = ()
        runner = SimpleNamespace(service_owner=None)

        def start_owned(*, readonly):
            if not state.running:
                assert runner.service_owner is None, 'the retired supervisor cannot own a fresh start'
            result = start(readonly=readonly)
            runner.service_owner = 'supervisor-' + str(len(state.stops))
            return result

        runner.start = start_owned

        def check_health():
            state.health_checks += 1
            if state.health_failure and state.health_checks > 1:
                raise IntegrityError('engine unhealthy')
            runner.health = SimpleNamespace(object_info_sha256=state.schema)
            return 'skipped', {}

        def native(*args, **kwargs):
            if kwargs['step'] == 'node_probe':
                return SimpleNamespace(stdout='[]')
            if state.failure is not None:
                raise state.failure
            return 'doctor passed'

        runner.check_health = check_health
        prep._alignment_runner = runner
        prep._native = native
        prep._prepare = lambda *args, **kwargs: prep._doctor(['doctor', 'workflow.py'])
        state.preparations.append(prep)
        return prep

    state.preparation = preparation
    state.prepare = lambda prep: prep.prepare(Path('workflow.py'), execution_identity='execution',
        inputs={}, canonical_workflow=None, input_digests={})
    yield state
    for prep in state.preparations:
        managed_preparation._UNRESOLVED_CUSTODY.pop(id(prep), None)


def test_reused_engine_doctor_failure_preserves_warm_engine_budget(doctor_case):
    c = doctor_case
    prep = c.preparation()
    with pytest.raises(IntegrityError) as caught:
        c.prepare(prep)
    assert caught.value is c.failure
    assert c.health_checks == 2
    prep.close()
    assert not prep.uncertain and c.stops == []
    c.failure = None
    following = c.preparation()
    assert c.prepare(following) == 'doctor passed'
    following.close()
    assert c.starts == ['skipped', 'skipped']
    assert c.stops == []  # CPU budget: no supervisor stop or engine restart.


@pytest.mark.parametrize('change', ['unhealthy', 'schema'])
def test_reused_engine_doctor_failure_stops_changed_engine(doctor_case, change):
    c = doctor_case
    prep = c.preparation()
    native = prep._native

    def fail_doctor(*args, **kwargs):
        if kwargs['step'] == 'node_probe':
            return native(*args, **kwargs)
        c.health_failure = change == 'unhealthy'
        if change == 'schema':
            c.schema = 'e' * 64
        return native(*args, **kwargs)

    prep._native = fail_doctor
    with pytest.raises(IntegrityError) as caught:
        c.prepare(prep)
    assert caught.value is c.failure
    prep.close()
    assert len(c.stops) == 1 and not c.running and not prep.uncertain


def test_fresh_engine_doctor_failure_stop_has_thirty_second_budget(doctor_case):
    c = doctor_case
    c.running = False
    prep = c.preparation()
    before = time.monotonic()
    with pytest.raises(IntegrityError) as caught:
        c.prepare(prep)
    assert caught.value is c.failure
    prep.close()
    assert c.starts == ['executed'] and len(c.stops) == 1
    assert c.stops[0][1] >= before + 30
    assert not c.running and not prep.uncertain


def test_fresh_engine_doctor_success_retains_custody_until_report(doctor_case):
    c = doctor_case
    c.running, c.failure = False, None
    prep = c.preparation()

    def finish_preparation(*args, **kwargs):
        result = prep._doctor(['doctor', 'workflow.py'])
        assert prep._preparing_engine
        return result

    prep._prepare = finish_preparation
    assert c.prepare(prep) == 'doctor passed'
    assert not prep._preparing_engine
    prep.close()
    assert c.stops == [] and c.running


def test_alignment_failure_keeps_native_stderr_out_of_public_error(tmp_path, caplog):
    from astrid.core.generation.engine_recipe import load_recipe
    from astrid.core.generation.engine_platforms import platform_adapter
    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep.check = lambda: None
    prep.root = str(tmp_path)
    prep.task, prep.attempt = 'task', 'attempt'
    prep.recipe = load_recipe('comfyui', 'linux-x86_64-cu130')
    prep.adapter = platform_adapter(prep.recipe.platform)
    prep.deadline = time.monotonic() + 10
    secret = 'PRIVATE_STDERR_SENTINEL'
    prep.context = SimpleNamespace(run=lambda request: CommandResult(9, '', secret, False, 0.1, None, False, False))
    with pytest.raises(IntegrityError) as error:
        prep._native('fixture program', step='doctor')
    assert secret not in str(error.value) and secret not in caplog.text
    assert 'host log' in str(error.value)


def test_configured_models_root_is_read_only_and_refuses_unsafe_receipt(tmp_path):
    from astrid.core.generation.managed_preparation import configured_models_root
    root = tmp_path / 'absent'
    assert configured_models_root(root=str(root)) == str(root / 'runtime/ComfyUI/models')
    assert not root.exists()
    receipt = root / '.astrid-engine/install.json'
    receipt.parent.mkdir(parents=True)
    receipt.write_text('{"invalid":true}')
    with pytest.raises((IntegrityError, ValueError)):
        configured_models_root(root=str(root))


@pytest.mark.parametrize('drained', [False, True])
def test_preparation_retains_lock_when_worker_or_prompt_drainage_is_unconfirmed(tmp_path, monkeypatch, drained):
    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep.uncertain = False
    prep.report = {'endpoint': 'http://127.0.0.1:8188'}
    released = []
    prep.lock = SimpleNamespace(__exit__=lambda *args: released.append(True))
    def cleanup(*args, **kwargs):
        assert kwargs['confirm'] is True
        raise TimeoutError('owned prompt remains running')
    monkeypatch.setattr('astrid.core.generation.backends.vibecomfy_local_server.cleanup_prompts', cleanup)
    with pytest.raises((CustodyUnresolved, TimeoutError)):
        prep.close(execution_root=tmp_path, worker_drained=drained)
    assert prep.uncertain and prep.lock is not None and not released


def test_prompt_cleanup_confirms_owned_absence_and_never_cancels_foreign(tmp_path, monkeypatch):
    from astrid.core.generation.backends.vibecomfy_local_server import cleanup_prompts
    path = tmp_path / '.vibecomfy-runtime/out/runs/owned/attempt.json'
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({'queue_acceptance': {'status': 'accepted', 'prompt_id': 'owned'}}))
    calls, observations = [], iter([['owned', 'foreign'], ['foreign']])
    class Client:
        def __init__(self, *args): pass
        def witness_prompt(self, value): calls.append(('witness', value))
        def cancel_prompt(self, value): calls.append(('cancel', value))
        def request_json(self, path):
            return {'queue_running': [[0, value] for value in next(observations)], 'queue_pending': []}
    monkeypatch.setattr('astrid.core.generation.backends.vibecomfy_local_server.ComfyTargetClient', Client)
    cleanup_prompts('http://127.0.0.1:8188', tmp_path, confirm=True)
    assert calls == [('witness', 'owned'), ('cancel', 'owned')]


def test_prompt_cleanup_timeout_and_unknown_acceptance_refuse_release(tmp_path, monkeypatch):
    from astrid.core.generation.backends.vibecomfy_local_server import cleanup_prompts
    path = tmp_path / '.vibecomfy-runtime/out/runs/owned/attempt.json'
    path.parent.mkdir(parents=True)
    class Client:
        def __init__(self, *args): pass
        def witness_prompt(self, value): pass
        def cancel_prompt(self, value): pass
        def request_json(self, path): return {'queue_running': [[0, 'owned']], 'queue_pending': []}
    monkeypatch.setattr('astrid.core.generation.backends.vibecomfy_local_server.ComfyTargetClient', Client)
    path.write_text(json.dumps({'queue_acceptance': {'status': 'accepted', 'prompt_id': 'owned'}}))
    with pytest.raises(TimeoutError, match='not drained'):
        cleanup_prompts('http://127.0.0.1:8188', tmp_path, confirm=True, timeout=0)
    path.write_text(json.dumps({'queue_acceptance': {'status': 'not_attempted', 'prompt_id': None},
                               'terminal': {'phase': 'prepared'}}))
    with pytest.raises(ValueError, match='prepared prompt outcome remains unconfirmed'):
        cleanup_prompts('http://127.0.0.1:8188', tmp_path, confirm=True, timeout=0)
    path.write_text(json.dumps({'queue_acceptance': {'status': 'unknown', 'prompt_id': None}}))
    with pytest.raises(ValueError, match='acceptance remains unconfirmed'):
        cleanup_prompts('http://127.0.0.1:8188', tmp_path, confirm=True, timeout=0)



@pytest.mark.parametrize('cancel', [False, True])
def test_host_canonical_preparation_preserves_cancel_and_readiness(tmp_path, monkeypatch, cancel):
    from astrid.core.execution.generic_host import _prepare_vibecomfy_execution_identity, HostCancelled, HostError
    from astrid.packs.vibecomfy import production_engine
    source = tmp_path / 'source.json'; source.write_text('{}')
    monkeypatch.setattr(production_engine, 'load_workflow_path', lambda *args, **kwargs: object())
    monkeypatch.setattr(production_engine, 'loaded_workflow_execution_identity', lambda *args: 'identity')
    error = HostCancelled('cancelled after schema preflight') if cancel else production_engine.ProductionEngineError('missing node')
    if not cancel:
        error.code = 'missing_nodes'
        error.readiness = {'placement': 'managed', 'target': {'kind': 'managed', 'endpoint': 'http://127.0.0.1:8188'}}
    def prepare(*args): raise error
    with pytest.raises(HostCancelled if cancel else HostError) as observed:
        _prepare_vibecomfy_execution_identity({'workflow': str(source)}, tmp_path / 'scratch', None, prepare_engine=prepare)
    if not cancel:
        assert observed.value.code == 'missing_nodes'
        assert observed.value.readiness == error.readiness


def test_trust_diagnostics_translate_only_exact_declared_operational_rows():
    from astrid.core.generation.backends.comfy_schema import TargetSchemaProvider
    row = {'name': 'absent.bin', 'subdir': 'aux', 'sha256': 'a' * 64, 'size': 123}
    provider = TargetSchemaProvider.from_object_info({}, server_url='http://127.0.0.1:8188')
    provider.trust_model_assets([row])
    diagnostic = {**row, 'code': 'target_model_asset', 'model_bytes_status': 'verified_target_provisioning'}
    unrelated = {**diagnostic, 'sha256': 'b' * 64}
    provider._approval_diagnostics = [diagnostic, unrelated]
    assert provider._approval_diagnostics[0]['model_bytes_status'] == 'declared_unverified'
    assert provider._approval_diagnostics[1] == unrelated
    assert diagnostic['model_bytes_status'] == 'verified_target_provisioning'



def test_native_asset_capsule_authoring(tmp_path):
    from vibecomfy.templates import ReadyMetadata, new_workflow, OutputSpec
    from vibecomfy.nodes.core import EmptyImage, SaveImage
    from vibecomfy.workflow_bundle import emit_bundle_with_candidate, load_bundle
    from vibecomfy.security.provenance import Provenance
    # Native ReadyMetadata stores source-backed rows as string witnesses;
    # author in its normalized key order so publication round-trips exactly.
    asset = {'name': 'cpu-required.bin', 'url': 'http://127.0.0.1:1234/model', 'subdir': 'checkpoints',
             'sha256': 'a' * 64, 'size_bytes': 22}
    with new_workflow(ReadyMetadata.build(template_id='plan32-cpu', capability='image', model_assets=[asset])) as workflow:
        image = EmptyImage(width=16, height=16, batch_size=1, color=0)
        saved = SaveImage(images=image.out('IMAGE'), filename_prefix='astrid')
        workflow.finalize({}, outputs=[OutputSpec(node=saved)])
    emitted = emit_bundle_with_candidate(workflow, tmp_path / 'workflow.py', Provenance.USER_CONFIRMED, None)
    loaded = load_bundle(emitted.python_path, trust=Provenance.USER_CONFIRMED)
    assert loaded.workflow.metadata['model_assets'] == [asset]



def test_preparation_scope_is_attempt_bound_and_does_not_leak_across_threads(preparation, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from astrid.core.generation.managed_preparation import preparation_scope
    body, source = preparation
    other = {**body, 'task_id': 'another-task'}
    monkeypatch.setenv(PREPARATION_ENV, json.dumps(other))
    def read():
        return read_preparation(task='task', attempt='attempt', endpoint=body['endpoint'],
                                execution_identity='execution', inputs={'workflow': source})
    with preparation_scope(body):
        assert read() == body
        with ThreadPoolExecutor(max_workers=1) as pool:
            with pytest.raises(ValueError): pool.submit(read).result()
    with pytest.raises(ValueError): read()



def test_native_pip_uses_real_python312_and_exact_recipe_selector(tmp_path):
    import importlib.util, os, shutil, subprocess
    from astrid.packs.vibecomfy.native_preparation import native_pip_program
    interpreter = shutil.which('python3.12')
    venv = tmp_path / 'python312'
    if interpreter is None:
        # Hosted images need not carry 3.12 in /usr/bin. As the engine does,
        # provision the recipe's managed Python with uv, within this test root.
        uv = shutil.which('uv')
        assert uv is not None, 'uv is required to provision the recipe Python'
        subprocess.run([uv, '--system-certs', '--no-config', 'venv', '--python', '3.12.10',
                        '--managed-python', str(venv)],
                       env={**os.environ, 'UV_PYTHON_INSTALL_DIR': str(tmp_path / 'interpreters'),
                            'UV_CACHE_DIR': str(tmp_path / 'uv-cache')},
                       check=True, capture_output=True, text=True, timeout=120)
    else:
        subprocess.run([interpreter, '-I', '-m', 'venv', '--without-pip', str(venv)],
                       check=True, capture_output=True, text=True, timeout=20)
    python = str(venv / 'bin/python')
    version = subprocess.run([python, '-I', '-c', 'import sys;print(sys.version_info[:2])'],
                             check=True, capture_output=True, text=True, timeout=10)
    assert version.stdout.strip() == '(3, 12)'
    completed = subprocess.run([python, '-I', '-c', native_pip_program(), json.dumps({'python_executable': python})],
                               check=True, capture_output=True, text=True, timeout=30)
    report = json.loads(completed.stdout)
    assert report['installed']['version'] == report['bundled_version'] and len(report['wheel_sha256']) == 64
    # A PATH interpreter can differ from the recipe's 3.12.10 binary. Exercise
    # the exact tagged selector source separately from the native pip bootstrap.
    path = Path(__file__).resolve().parents[2] / 'fixtures/plan32_cpython31210_ensurepip_selector.py'
    spec = importlib.util.spec_from_file_location('plan32_recipe_ensurepip', path)
    module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
    module._WHEEL_PKG_DIR = None; module._PACKAGES = None
    package = module._get_packages()['pip']
    assert package.wheel_name == f'pip-{module.version()}-py3-none-any.whl'
    assert package.wheel_path is None
    wheels = tmp_path / 'selected-wheels'; wheels.mkdir()
    (wheels / 'pip-99.0-py3-none-any.whl').write_bytes(b'selector-only fixture')
    module._WHEEL_PKG_DIR = str(wheels); module._PACKAGES = None
    assert module._get_packages()['pip'].wheel_path == str(wheels / 'pip-99.0-py3-none-any.whl')



def test_native_pip_rejects_a_selected_wheel_symlink_escape(tmp_path):
    import subprocess, sys
    from astrid.packs.vibecomfy.native_preparation import native_pip_program
    trusted = tmp_path / 'interpreter'; trusted.mkdir()
    outside = tmp_path / 'outside.whl'; outside.write_bytes(b'outside wheel')
    selected = trusted / 'pip.whl'; selected.symlink_to(outside)
    program = "import ensurepip,sys;from contextlib import nullcontext;sys.base_prefix=" + repr(str(trusted)) + ";ensurepip._get_pip_whl_path_ctx=lambda:nullcontext(" + repr(str(selected)) + ")\n" + native_pip_program()
    completed = subprocess.run([sys.executable, '-I', '-c', program, json.dumps({'python_executable': sys.executable})],
                               capture_output=True, text=True, timeout=10)
    assert completed.returncode != 0 and 'wheel escaped the verified interpreter' in completed.stderr


def test_native_alignment_diagnostics_never_forward_arbitrary_output(tmp_path, caplog):
    from astrid.core.generation.managed_preparation import native_failure_diagnostic
    from astrid.core.generation.engine_recipe import load_recipe
    from astrid.core.generation.engine_platforms import platform_adapter
    secret = 'PRIVATE_STDOUT_OR_TOKEN_SENTINEL'
    for step in ('runtime_inspect', 'nodes_restore', 'pip_bootstrap', 'fetch', 'prepare', 'doctor', secret):
        found, reason = native_failure_diagnostic(step, secret * 10000, secret * 10000)
        assert secret not in found + reason
    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep.check = lambda: None
    prep.root, prep.task, prep.attempt = str(tmp_path), 'task', 'attempt'
    prep.recipe = load_recipe('comfyui', 'linux-x86_64-cu130')
    prep.adapter = platform_adapter(prep.recipe.platform)
    prep.deadline = time.monotonic() + 10
    prep.context = SimpleNamespace(run=lambda request: CommandResult(1, secret, secret, False, 0.1, None, False, False))
    with pytest.raises(IntegrityError, match='step=fetch, reason=model_fetch_failed') as error:
        prep._command(['fetch', '/private/' + secret])
    assert secret not in str(error.value) + caplog.text
    assert 'stdout_sha256=' in caplog.text and 'stderr_sha256=' in caplog.text


def test_real_vibecomfy_doctor_stdout_failure_and_success_are_distinguished(tmp_path, caplog):
    """Run the pinned native CLI; no models, server, provider or GPU involved."""
    import os
    import shutil
    import subprocess
    import sys
    import venv
    import vibecomfy
    from astrid.core.generation.engine_recipe import load_recipe
    from astrid.core.generation.engine_platforms import platform_adapter
    from vibecomfy.templates import ReadyMetadata, new_workflow, OutputSpec
    from vibecomfy.nodes.core import EmptyImage, SaveImage
    from vibecomfy.workflow_bundle import emit_bundle_with_candidate
    from vibecomfy.security.provenance import Provenance

    native = tmp_path / 'native'
    venv.EnvBuilder(with_pip=False, symlinks=False).create(native)
    python = str(native / 'bin/python')
    site = next((native / 'lib').glob('python*/site-packages'))
    dependencies = Path(sys.prefix).resolve() / 'lib' / f'python{sys.version_info.major}.{sys.version_info.minor}' / 'site-packages'
    (site / 'test-dependencies.pth').write_text(str(dependencies) + '\n')
    staged = tmp_path / 'pinned-vibecomfy'
    shutil.copytree(Path(vibecomfy.__file__).resolve().parent.parent, staged,
                    ignore=shutil.ignore_patterns('.git', '__pycache__', '*.pyc', '.venv', 'node_modules', 'build', 'dist'))
    installed = subprocess.run([shutil.which('uv'), '--system-certs', 'pip', 'install', '--python', python,
                                '--no-deps', str(staged)],
                               capture_output=True, text=True, timeout=60)
    assert installed.returncode == 0, 'native VibeComfy fixture installation failed'

    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep.check = lambda: None
    prep.root, prep.task, prep.attempt = str(tmp_path), 'task', 'attempt'
    prep.recipe = load_recipe('comfyui', 'linux-x86_64-cu130')
    adapter = platform_adapter(prep.recipe.platform)
    prep.adapter = SimpleNamespace(join=adapter.join, venv_python=lambda root: python)
    prep.deadline = time.monotonic() + 60
    (tmp_path / 'runtime/ComfyUI').mkdir(parents=True)
    observed = []
    def run(request):
        completed = subprocess.run(request.argv, cwd=request.cwd, env={**os.environ, **request.env},
                                   capture_output=True, text=True, timeout=30)
        observed.append(completed)
        return CommandResult(completed.returncode, completed.stdout, completed.stderr, False, 0.1, None, False, False)
    prep.context = SimpleNamespace(run=run)
    secret = 'PRIVATE_NATIVE_WORKFLOW_PATH_SENTINEL'
    with pytest.raises(IntegrityError, match='step=doctor, reason=workflow_load_failed') as error:
        prep._native('import sys;from vibecomfy.cli import main;sys.exit(main(sys.argv[1:]))',
                     'doctor', str(tmp_path / secret / 'absent.py'), '--non-interactive', '--yes', '--json', step='doctor')
    assert observed[-1].returncode == 1 and observed[-1].stderr == ''
    report = json.loads(observed[-1].stdout)
    assert report['status'] == 'error' and report['layer'] == 'Python scratchpad import/build'
    assert secret not in str(error.value) + caplog.text

    with new_workflow(ReadyMetadata.build(template_id='native-doctor', capability='image')) as workflow:
        image = EmptyImage(width=16, height=16, batch_size=1, color=0)
        saved = SaveImage(images=image.out('IMAGE'), filename_prefix='astrid')
        workflow.finalize({}, outputs=[OutputSpec(node=saved)])
    emitted = emit_bundle_with_candidate(workflow, tmp_path / 'workflow.py', Provenance.USER_CONFIRMED, None)
    prep._native('import sys;from vibecomfy.cli import main;sys.exit(main(sys.argv[1:]))',
                 'doctor', str(emitted.python_path), '--non-interactive', '--yes', '--json', step='doctor')
    assert observed[-1].returncode == 0
    assert json.loads(observed[-1].stdout)["status"] in {"ok", "warning"}


def test_managed_node_lock_declares_real_recipe_patches(tmp_path):
    from astrid.core.generation.engine_recipe import load_recipe
    from astrid.core.generation.managed_preparation import _write_managed_nodes_lock
    from vibecomfy.node_packs import read_lockfile

    recipe = load_recipe('comfyui', 'linux-x86_64-cu130')
    patches = [p for p in recipe.source_patches if p.source == 'comfyui-qwentts']
    assert patches
    source = next(s for s in recipe.sources if s.name == patches[0].source)
    nodes = [{'repo': source.pin.repository, 'commit': source.pin.revision}]
    lock = tmp_path / 'custom_nodes.lock'
    _write_managed_nodes_lock(lock, nodes, recipe)
    entry = read_lockfile(lock)[0]
    assert entry.name == 'ComfyUI-QwenTTS'
    assert [(p.path, p.sha256) for p in entry.patches] == [
        (p.path, p.sha256_after) for p in patches
    ]


def test_managed_node_lock_without_patches_preserves_original_bytes(tmp_path):
    from dataclasses import replace
    from astrid.core.generation.engine_recipe import load_recipe
    from astrid.core.generation.managed_preparation import _write_managed_nodes_lock

    recipe = replace(load_recipe('comfyui', 'linux-x86_64-cu130'), source_patches=())
    lock = tmp_path / 'custom_nodes.lock'
    _write_managed_nodes_lock(lock, [{'repo': 'https://example.test/pack.git', 'commit': 'abc'}], recipe)
    assert lock.read_text() == ('[nodepacks."pack"]\nurl = "https://example.test/pack.git"\n'
                                'commit = "abc"\n')


def test_asset_alignment_accepts_only_verified_recipe_patch_at_recipe_pin(tmp_path, monkeypatch):
    import subprocess
    from dataclasses import replace
    from vibecomfy import resources
    from astrid.core.generation.asset_alignment import ManagedAssetTarget, _pack_state
    from astrid.core.generation.engine_recipe import load_recipe

    root = tmp_path / 'nodes'
    pack_path = root / 'ComfyUI-QwenTTS'
    pack_path.mkdir(parents=True)
    def git(*args):
        return subprocess.run(['git', '-C', str(pack_path), *args], check=True, capture_output=True, text=True).stdout.strip()
    git('init')
    git('config', 'user.name', 'Fixture')
    git('config', 'user.email', 'fixture@example.test')
    (pack_path / 'patched.py').write_text('before')
    git('add', 'patched.py')
    git('commit', '-m', 'fixture')
    revision = git('rev-parse', 'HEAD')
    repo = 'https://example.test/ComfyUI-QwenTTS.git'
    git('remote', 'add', 'origin', repo)
    (pack_path / 'patched.py').write_text('after')
    recipe = load_recipe('comfyui', 'linux-x86_64-cu130')
    old_patch = next(p for p in recipe.source_patches if p.source == 'comfyui-qwentts')
    patch = replace(old_patch, path='patched.py', sha256_after=hashlib.sha256(b'after').hexdigest())
    sources = tuple(replace(s, pin=replace(s.pin, repository=repo, revision=revision))
                    if s.name == patch.source else s for s in recipe.sources)
    recipe = replace(recipe, sources=sources, source_patches=(patch,))
    target = ManagedAssetTarget(tmp_path, tmp_path / 'models', root, 'python', 'http://localhost', '',
                                tmp_path / 'cache', recipe=recipe)
    pack = {'name': pack_path.name, 'repository': repo, 'revision': revision}
    # Supply a shipped catalog fixture, not a writable target lock or mocked verifier.
    shipped_patches = [{'path': 'patched.py', 'sha256': hashlib.sha256(b'after').hexdigest()}]
    shipped_row = {'url': repo, 'commit': revision, 'patches': shipped_patches}
    monkeypatch.setattr(resources, 'custom_nodes_lock', lambda: {'nodepacks': {pack_path.name: shipped_row}})
    assert _pack_state(target, pack) == 'verified'
    (pack_path / 'untracked').write_text('other')
    assert _pack_state(target, pack) == 'mismatch'
    (pack_path / 'untracked').unlink()

    # A target recipe cannot authorize an omitted patch or a different shipped hash.
    shipped_row['patches'] = []
    assert _pack_state(target, pack) == 'mismatch'
    shipped_row['patches'] = [{'path': 'patched.py', 'sha256': hashlib.sha256(b'wrong').hexdigest()}]
    assert _pack_state(target, pack) == 'mismatch'

    # Even matching declarations do not authorize different worktree bytes.
    shipped_row['patches'] = shipped_patches
    (pack_path / 'patched.py').write_text('wrong')
    assert _pack_state(target, pack) == 'mismatch'


def test_managed_node_lock_refuses_a_recipe_patch_at_another_commit(tmp_path):
    import pytest
    from astrid.core.generation.engine_contracts import IntegrityError
    from astrid.core.generation.engine_recipe import load_recipe
    from astrid.core.generation.managed_preparation import _write_managed_nodes_lock

    recipe = load_recipe('comfyui', 'linux-x86_64-cu130')
    patch = next(p for p in recipe.source_patches if p.source == 'comfyui-qwentts')
    source = next(s for s in recipe.sources if s.name == patch.source)
    with pytest.raises(IntegrityError, match='ComfyUI-QwenTTS'):
        _write_managed_nodes_lock(tmp_path / 'custom_nodes.lock',
                                  [{'repo': source.pin.repository, 'commit': '0' * 40}], recipe)


@pytest.fixture
def fetch_volume(tmp_path, monkeypatch):
    """Real preparation + engine alignment on a fake volume; no native download."""
    import os
    import subprocess

    mount = tmp_path / 'volume'
    models = mount / 'engine/models'
    (models / 'checkpoints').mkdir(parents=True)
    have = models / 'checkpoints/have.bin'
    have.write_bytes(b'have')
    rows = [
        {'name': 'have.bin', 'subdir': 'checkpoints', 'size': 4,
         'sha256': hashlib.sha256(b'have').hexdigest()},
        {'name': 'need.bin', 'subdir': 'checkpoints', 'size': 9,
         'sha256': hashlib.sha256(b'need-more').hexdigest()},
    ]
    manifest = {'models_root': str(models), 'models': rows, 'extra': {'nodes': []}}
    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep.mode = 'align'
    prep.code_approvals = []
    prep.placement_class = 'local'
    prep.deadline = time.monotonic() + 20
    prep.cancelled = lambda: False
    native, quota_calls = [], []
    prep._native = lambda *args, **kwargs: native.append(kwargs['step'])
    original_read = Path.read_text
    device = mount.stat().st_dev
    mountinfo = f'40 1 {os.major(device)}:{os.minor(device)} / {mount} rw - fuse.mfs mfs#host:9421 rw\n'
    monkeypatch.setattr(Path, 'read_text', lambda path, *a, **kw:
        state.mountinfo if str(path) == '/proc/self/mountinfo' else original_read(path, *a, **kw))
    state = SimpleNamespace(free=10, fs_free=10**12, unavailable=False,
                            fs_unavailable=False, query_failure=False, mountinfo=mountinfo,
                            transform=lambda text, _path: text)

    def filesystem_space(_path):
        if state.fs_unavailable:
            raise OSError('PRIVATE_PROVIDER_BODY')
        return SimpleNamespace(f_bavail=state.fs_free, f_frsize=1, f_blocks=10**15)

    monkeypatch.setattr(os, 'statvfs', filesystem_space)

    def quota(argv, **kwargs):
        quota_calls.append(argv)
        if state.unavailable:
            raise FileNotFoundError('PRIVATE_PROVIDER_BODY')
        if state.query_failure:
            return SimpleNamespace(returncode=1, stdout='PRIVATE_PROVIDER_BODY', stderr='PRIVATE_PROVIDER_BODY')
        text = ('quota:\nsoft quota grace period: default\n'
                '          | current value | soft quota | percent | hard quota | percent |\n'
                ' inodes   | 10 | - | - | - | - |\n'
                f' length   | 190 | - | - | {190 + state.free} | 95.00 |\n'
                ' size     | 200 | - | - | - | - |\n'
                ' realsize | 400 | - | - | - | - |\n')
        return SimpleNamespace(returncode=0, stdout=state.transform(text, argv[-1]),
                               stderr='PRIVATE_PROVIDER_BODY')

    monkeypatch.setattr(subprocess, 'run', quota)

    from contextlib import nullcontext
    from astrid.core.generation import engine_runner, entries, managed_preparation
    from astrid.core.generation.engine_recipe import load_recipe
    from tests.core.generation.test_run_local import mod

    # Installation custody is already proven by the existing installation tests.
    # Keep the actual _prepare -> engine.align -> managed _command fetch path.
    prep.root = str(tmp_path / 'install')
    prep.task = 'task-storage'
    prep.logs_root = tmp_path / 'out'
    prep.logs_root.mkdir()
    prep.scratch = tmp_path / 'scratch'
    prep.device = prep.visibility = None
    prep.recipe = load_recipe('comfyui', 'linux-x86_64-cu130')
    prep.adapter = SimpleNamespace(local_install_lock=lambda *a, **kw: nullcontext())
    prep.context = SimpleNamespace(read_json=lambda *a, **kw: {})
    prep._guard_runtime = lambda *a, **kw: None
    receipt = SimpleNamespace(status='installed', requirements_locks={}, source_commits={})
    runner = SimpleNamespace(helper_sha256='a' * 64, locks={}, commits={},
                             helper=lambda _op: {'helper_sha256': 'a' * 64})
    monkeypatch.setattr(engine_runner, '_parse_receipt', lambda *a: receipt)
    monkeypatch.setattr(engine_runner, 'plan_install', lambda *a, **kw: None)
    monkeypatch.setattr(engine_runner, 'plan_from_receipt', lambda *a, **kw: SimpleNamespace(steps=[]))
    monkeypatch.setattr(engine_runner, 'require_current_receipt', lambda *a: None)
    monkeypatch.setattr(engine_runner, '_Runner', lambda *a, **kw: runner)
    monkeypatch.setattr(managed_preparation, 'configured_models_root', lambda **kw: str(models))
    canonical = prep.scratch / 'canonical/workflow.py'
    canonical.parent.mkdir(parents=True)
    canonical.write_text('# canonical CPU fixture')
    monkeypatch.setattr(managed_preparation, 'judge_declarations', lambda *a: (manifest, 'scratchpad'))
    commands = SimpleNamespace(nodes_restore=lambda _nodes: None,
        fetch=lambda _rows: prep._command(['fetch', str(canonical)]),
        prepare_deps_sync=lambda: None, doctor=lambda: None)
    monkeypatch.setattr(entries, 'engine_table', lambda: {'comfyui': mod.ComfyUIEngine(commands)})
    source = tmp_path / 'workflow.json'
    source.write_text('{}')

    class AlignmentComplete(Exception):
        pass

    def alignment_complete(*_args):
        raise AlignmentComplete

    prep._verify_alignment = alignment_complete

    workflow = SimpleNamespace(metadata={}, compile=lambda backend, *, run_inputs: {})
    def fetch(**inputs):
        try:
            prep._prepare(source, execution_identity='execution', inputs=inputs,
                          canonical_workflow=workflow, input_digests={})
        except AlignmentComplete:
            pass  # Never start an engine in a CPU storage test.

    return SimpleNamespace(prep=prep, fetch=fetch, workflow=workflow, runner=runner, models=models, have=have, rows=rows,
                           state=state, native=native, quota_calls=quota_calls)


def test_fetch_storage_preflight_refuses_before_any_download(fetch_volume):
    c = fetch_volume
    c.have.unlink()
    with pytest.raises(IntegrityError) as caught:
        c.fetch()
    assert caught.value.code == 'insufficient_storage'
    assert caught.value.details == {'needed_bytes': 13, 'free_bytes': 10}
    assert str(caught.value) == ('Model download refused (reason=insufficient_storage): '
        '13 bytes needed, 10 bytes free; use a larger volume; '
        'see `astrid tasks logs task-storage` (storage.inventory).')
    assert c.native == []


def test_fetch_storage_preflight_enough_space_proceeds(fetch_volume):
    c = fetch_volume
    c.have.unlink()
    c.state.free = 13
    c.fetch()
    assert c.quota_calls, 'fetch bypassed the quota check'
    assert all(argv[:2] == ['mfsgetquota', '-n'] for argv in c.quota_calls)
    assert c.native == ['fetch']


def test_fetch_storage_preflight_skips_already_verified_models(fetch_volume):
    c = fetch_volume
    c.state.free = 9  # fits only the missing model, not the whole 13-byte lock
    c.fetch()
    assert c.quota_calls, 'fetch bypassed verified-present accounting'
    assert c.native == ['fetch']
    assert c.have.read_bytes() == b'have'


def test_fetch_storage_preflight_counts_same_size_bad_digest(fetch_volume):
    c = fetch_volume
    c.have.write_bytes(b'fake')
    c.state.free = 9
    with pytest.raises(IntegrityError) as caught:
        c.fetch()
    assert caught.value.details == {'needed_bytes': 13, 'free_bytes': 9}
    assert c.native == []


def test_fetch_storage_preflight_does_not_credit_unverified_partials(fetch_volume):
    c = fetch_volume
    (c.models / 'checkpoints/need.bin.part').write_bytes(b'need-mor')
    c.state.free = 8
    with pytest.raises(IntegrityError) as caught:
        c.fetch()
    assert caught.value.details == {'needed_bytes': 9, 'free_bytes': 8}
    assert c.native == []


@pytest.mark.parametrize('free,refused', [(8, True), (9, False)], ids=['below-full-size', 'fits-full-size'])
def test_fetch_storage_preflight_stale_part_requires_full_size(fetch_volume, free, refused):
    c = fetch_volume
    part = c.models / 'checkpoints/need.bin.part'
    part.write_bytes(b'need-mor')  # Eight of nine bytes, ignored by native VibeComfy fetch.
    c.state.free = free
    if refused:
        with pytest.raises(IntegrityError) as caught:
            c.fetch()
        assert caught.value.code == 'insufficient_storage'
        assert caught.value.details == {'needed_bytes': 9, 'free_bytes': free}
        assert c.native == []
    else:
        c.fetch()
        assert c.native == ['fetch']
    assert c.quota_calls, 'fetch bypassed the measured capacity check'
    assert part.read_bytes() == b'need-mor'
    assert c.have.read_bytes() == b'have'


def test_fetch_storage_preflight_also_respects_filesystem_free_space(fetch_volume):
    c = fetch_volume
    c.state.fs_free = 8
    with pytest.raises(IntegrityError) as caught:
        c.fetch()
    assert caught.value.details == {'needed_bytes': 9, 'free_bytes': 8}
    assert c.native == []


def _assert_storage_warning(c):
    from astrid.core._shared import run_logs

    collected = run_logs.collect(c.prep.logs_root)
    warning = next(row for row in collected if row['name'] == 'preparation.storage.stderr')
    assert warning['role'] == 'stderr'
    text = (c.prep.logs_root / 'logs' / warning['file']).read_text()
    assert text == 'storage capacity could not be measured; proceeding\n'
    assert 'PRIVATE_PROVIDER_BODY' not in text


def test_fetch_storage_preflight_falls_back_after_failed_quota_query(fetch_volume):
    c = fetch_volume
    c.state.query_failure = True
    c.fetch()
    assert c.native == ['fetch']
    _assert_storage_warning(c)


@pytest.mark.parametrize('kind,current', [('inodes', 10), ('size', 200), ('realsize', 400)])
def test_fetch_storage_preflight_falls_back_for_unaccounted_quota_dimensions(fetch_volume, kind, current):
    c = fetch_volume
    c.state.transform = lambda text, _path: text.replace(
        f'{kind:<8} | {current} | - | - | - | - |',
        f'{kind:<8} | {current} | - | - | 1000 | 1.00 |')
    c.fetch()
    assert c.native == ['fetch']
    _assert_storage_warning(c)


def test_fetch_storage_preflight_respects_soft_limit_without_grace(fetch_volume):
    c = fetch_volume
    c.state.free = 810  # usage190, hard1000; only the soft limit has eight bytes left.
    c.state.transform = lambda text, _path: text.replace(
        'soft quota grace period: default', 'soft quota grace period: 0').replace(
        'length   | 190 | - | - |', 'length   | 190 | 198 | 95.96 |')
    c.fetch()
    assert c.native == ['fetch']


@pytest.mark.parametrize('hard,refused', [(1000, False), (198, True)])
def test_fetch_storage_preflight_only_hard_quota_can_refuse(fetch_volume, hard, refused):
    c = fetch_volume
    c.state.free = hard - 190
    c.state.transform = lambda text, _path: text.replace(
        'soft quota grace period: default', 'soft quota grace period: 24h').replace(
        'length   | 190 | - | - |', 'length   | 190 | 198 | 95.96 |')
    if refused:
        with pytest.raises(IntegrityError) as caught:
            c.fetch()
        assert caught.value.details == {'needed_bytes': 9, 'free_bytes': 8}
        assert c.native == []
    else:
        c.fetch()
        assert c.native == ['fetch']


@pytest.mark.parametrize('first_size,refused', [(4, False), (5, True)])
def test_fetch_storage_preflight_keeps_destination_quota_scopes(fetch_volume, first_size, refused):
    c = fetch_volume
    c.have.unlink()
    first, second = c.models / 'first', c.models / 'second'
    first.mkdir()
    second.mkdir()
    c.rows[0].update(subdir='first', size=first_size,
                     sha256=hashlib.sha256(b'x' * first_size).hexdigest())
    c.rows[1]['subdir'] = 'second'
    c.state.free = 100
    headroom = {str(first): 4, str(second): 9}
    c.state.transform = lambda text, path: text.replace('| 290 |', f'| {190 + headroom.get(path, 100)} |')
    if refused:
        with pytest.raises(IntegrityError) as caught:
            c.fetch()
        assert caught.value.details == {'needed_bytes': 5, 'free_bytes': 4}
        assert '5 bytes needed, 4 bytes free' in str(caught.value)
        assert c.native == []
    else:
        c.fetch()
        assert c.native == ['fetch']
    assert str(first) in {argv[-1] for argv in c.quota_calls}
    if not refused:
        assert str(second) in {argv[-1] for argv in c.quota_calls}


@pytest.mark.parametrize('first_free,second_free', [(5, 10), (4, 9), (12, 12), (4, None)])
def test_fetch_storage_preflight_checks_each_directory_independently(fetch_volume, monkeypatch, first_free, second_free):
    import os

    c = fetch_volume
    c.have.unlink()
    first, second = c.models / 'first', c.models / 'second'
    first.mkdir()
    second.mkdir()
    assert first.stat().st_dev == second.stat().st_dev  # XFS projects may share a device.
    c.rows[0]['subdir'], c.rows[1]['subdir'] = 'first', 'second'
    c.state.mountinfo = c.state.mountinfo.replace('fuse.mfs mfs#host:9421', 'ext4 /dev/fake')
    def space(path):
        value = {first: first_free, second: second_free}.get(path, 1000)
        if value is None:
            raise OSError('PRIVATE_PROVIDER_BODY')
        return SimpleNamespace(f_bavail=value, f_frsize=1, f_blocks=1000)

    monkeypatch.setattr(os, 'statvfs', space)
    c.fetch()
    assert c.native == ['fetch']
    if second_free is None:
        _assert_storage_warning(c)


def test_fetch_storage_preflight_does_not_sum_different_directories_under_shared_quota(fetch_volume):
    c = fetch_volume
    c.have.unlink()
    first, second = c.models / 'first', c.models / 'second'
    first.mkdir()
    second.mkdir()
    c.rows[0]['subdir'], c.rows[1]['subdir'] = 'first', 'second'
    c.state.free = 100
    c.state.transform = lambda text, path: text.replace('| 290 |', '| 202 |') if path == str(c.models) else text
    c.fetch()
    assert c.native == ['fetch']


def test_fetch_storage_preflight_sums_only_one_destination_directory(fetch_volume):
    c = fetch_volume
    c.have.unlink()
    c.state.free = 12
    with pytest.raises(IntegrityError) as caught:
        c.fetch()
    assert caught.value.details == {'needed_bytes': 13, 'free_bytes': 12}
    assert c.native == []


@pytest.mark.parametrize('same_directory,refused', [(False, False), (True, True)])
def test_fetch_storage_preflight_keeps_missing_intended_directories_distinct(fetch_volume, same_directory, refused):
    c = fetch_volume
    c.have.unlink()
    c.rows[0]['subdir'] = 'missing/first'
    c.rows[1]['subdir'] = 'missing/first' if same_directory else 'missing/second'
    c.state.free = 12
    if refused:
        with pytest.raises(IntegrityError) as caught:
            c.fetch()
        assert caught.value.details == {'needed_bytes': 13, 'free_bytes': 12}
        assert c.native == []
    else:
        c.fetch()
        assert c.native == ['fetch']
    assert not (c.models / 'missing').exists()


def test_fetch_storage_preflight_checks_destination_ancestor_quota(fetch_volume):
    c = fetch_volume
    c.state.free = 100
    c.state.transform = lambda text, path: text.replace('| 290 |', '| 198 |') \
        if path == str(c.models / 'checkpoints') else text
    with pytest.raises(IntegrityError) as caught:
        c.fetch()
    assert caught.value.details == {'needed_bytes': 9, 'free_bytes': 8}
    assert c.native == []


def test_fetch_storage_preflight_falls_back_after_malformed_quota_output(fetch_volume):
    c = fetch_volume
    c.state.transform = lambda _text, _path: 'PRIVATE_PROVIDER_BODY'
    c.fetch()
    assert c.native == ['fetch']
    _assert_storage_warning(c)


def test_fetch_storage_preflight_no_quota_tool_with_ample_statvfs_proceeds_and_logs(fetch_volume):
    c = fetch_volume
    c.state.unavailable = True
    c.fetch()
    assert c.native == ['fetch']
    _assert_storage_warning(c)


def test_fetch_storage_preflight_no_quota_tool_with_low_statvfs_refuses(fetch_volume):
    c = fetch_volume
    c.state.unavailable = True
    c.state.fs_free = 8
    with pytest.raises(IntegrityError) as caught:
        c.fetch()
    assert caught.value.code == 'insufficient_storage'
    assert caught.value.details == {'needed_bytes': 9, 'free_bytes': 8}
    assert c.native == []
    names = {row['name'] for row in json.loads((c.prep.logs_root / 'logs.json').read_text())['logs']}
    assert 'storage.inventory' in names
    assert 'preparation.storage.stderr' not in names


def test_fetch_storage_preflight_both_measurements_unavailable_proceeds_and_logs(fetch_volume):
    c = fetch_volume
    c.state.unavailable = c.state.fs_unavailable = True
    c.fetch()
    assert c.native == ['fetch']
    _assert_storage_warning(c)


def test_fetch_storage_preflight_other_network_filesystem_uses_statvfs(fetch_volume):
    c = fetch_volume
    c.state.mountinfo = c.state.mountinfo.replace('fuse.mfs mfs#host:9421', 'nfs server:/volume')
    c.fetch()
    assert c.native == ['fetch'] and c.quota_calls == []
    _assert_storage_warning(c)


@pytest.mark.parametrize('choice', [None, True, False])
def test_fetch_storage_preflight_valid_quota_survives_unavailable_statvfs(
    fetch_volume, generation_settings_store, choice,
):
    c = fetch_volume
    if choice is not None:
        generation_settings_store.documents['generation'] = ({'models': {'trust_unchanged': choice}}, 1)
    c.state.fs_unavailable = True
    c.fetch()
    assert c.native == ['fetch'] and c.quota_calls
    declared = {row['name']: row for row in json.loads((c.prep.logs_root / 'logs.json').read_text())['logs']}
    assert set(declared) == {'preparation.model_verification.stdout', 'preparation.model_verification.stderr'}
    assert json.loads(Path(declared['preparation.model_verification.stdout']['path']).read_text()) == {
        'trust_unchanged': choice is not False, 'hashed': 1, 'skipped': 0,
        'files': [{'path': 'checkpoints/have.bin',
                   'outcome': 'hashed_opt_in' if choice is False else 'hashed_new'}]}
    assert Path(declared['preparation.model_verification.stderr']['path']).read_text() == ''


def test_fetch_preflight_accepts_real_vibecomfy_receipt(fetch_volume, generation_settings_store):
    from vibecomfy.fetch import verify

    c = fetch_volume
    generation_settings_store.documents['generation'] = ({}, 1)
    # Local fixture bytes only: use the pinned writer to prove format compatibility.
    verify({'name': c.have.name, 'sha256': c.rows[0]['sha256'], 'size_bytes': c.have.stat().st_size},
           c.have, root=c.models, force=True)
    c.fetch()
    assert c.native == ['fetch']
    value = json.loads((c.prep.logs_root / '.preparation-logs/model_verification.stdout.log').read_text())
    assert value == {'trust_unchanged': True, 'hashed': 0, 'skipped': 1,
                     'files': [{'path': 'checkpoints/have.bin', 'outcome': 'trusted_vibecomfy_receipt'}]}
    assert len(list((c.models / '.astrid/model-verification').glob('*.json'))) == 1


@pytest.fixture
def inventory_pod(fetch_volume, monkeypatch):
    import os

    c = fetch_volume
    c.state.fs_free = 8
    c.listings, c.listing_failed = [], False
    original = os.scandir

    def listing(path):
        c.listings.append(path)
        if c.listing_failed and not isinstance(path, int) and (
            Path(path) == c.models or c.models in Path(path).parents
        ):
            raise OSError('PRIVATE_PROVIDER_BODY')
        return original(path)

    monkeypatch.setattr(os, 'scandir', listing)
    return c


def _storage_inventory(c):
    from astrid.core._shared import run_logs

    row = next(row for row in run_logs.collect(c.prep.logs_root) if row['name'] == 'storage.inventory')
    return (c.prep.logs_root / 'logs' / row['file']).read_text()


def test_storage_refusal_declares_inventory_with_bounded_sorted_listing(inventory_pod):
    c = inventory_pod
    for i in range(1, 101):
        with (c.models / f'model-{i:03}.bin').open('wb') as stream:
            stream.truncate(2**30 + i)
    with pytest.raises(IntegrityError) as caught:
        c.fetch()
    assert caught.value.details == {'needed_bytes': 9, 'free_bytes': 8}
    text = _storage_inventory(c)
    assert 'fuse.mfs mfs#host:9421' in text and 'statvfs: free_bytes=8' in text
    assert '/model-100.bin' in text and '/model-040.bin\n' not in text
    assert text.index('/model-100.bin') < text.index('/model-099.bin')
    assert len(text.encode()) < 128 * 1024
    assert 'see `astrid tasks logs task-storage` (storage.inventory)' in str(caught.value)
    assert c.native == []


def test_storage_refusal_failed_inventory_preserves_numbers_and_note(inventory_pod):
    c = inventory_pod
    c.listing_failed = True
    with pytest.raises(IntegrityError) as caught:
        c.fetch()
    assert caught.value.code == 'insufficient_storage'
    assert caught.value.details == {'needed_bytes': 9, 'free_bytes': 8}
    assert 'incomplete' in _storage_inventory(c)
    assert 'PRIVATE_PROVIDER_BODY' not in _storage_inventory(c)
    assert c.native == []


def test_storage_inventory_never_deletes_volume_content(inventory_pod):
    c = inventory_pod
    (c.models / 'retained.bin').write_bytes(b'retained version')
    (c.models / 'checkpoints/need.bin.part').write_bytes(b'partial')
    # Include the now volume-local witness in the unchanged-content snapshot.
    c.prep._model_fact(str(c.have), str(c.models), c.rows[0]['sha256'])
    before = {str(p): p.read_bytes() for p in c.models.rglob('*') if p.is_file()}
    with pytest.raises(IntegrityError):
        c.fetch()
    assert {str(p): p.read_bytes() for p in c.models.rglob('*') if p.is_file()} == before
    assert c.models in c.listings
    assert 'storage.inventory' in (c.prep.logs_root / 'logs.json').read_text()


def test_nodes_restore_links_recipe_checkout_on_worker(tmp_path):
    """The managed worker runs the pinned checkout's node setup before restore."""
    import subprocess
    import sys

    checkout = tmp_path / 'runtime/vibecomfy'
    package = checkout / 'vibecomfy'
    commands = package / 'commands'
    commands.mkdir(parents=True)
    (package / '__init__.py').write_text('')
    (commands / '__init__.py').write_text('')
    (package / 'comfy_nodes').mkdir()
    (commands / 'runpod_setup.py').write_text(
        'def link_vibecomfy_custom_node(*, custom_nodes, package_root):\n'
        '    custom_nodes.mkdir(parents=True, exist_ok=True)\n'
        '    (custom_nodes / "vibecomfy_custom_nodes").symlink_to(package_root / "vibecomfy/comfy_nodes")\n'
    )
    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep.root = str(tmp_path)
    prep.mode = 'align'
    prep.recipe = SimpleNamespace(sources=[SimpleNamespace(name='vibecomfy', relative_path='runtime/vibecomfy'),
                                           SimpleNamespace(name='comfyui', relative_path='runtime/ComfyUI')])
    prep.adapter = SimpleNamespace(join=lambda *parts: str(Path(*parts)))
    calls = []

    def native(program, *args, step):
        calls.append((program, args, step))
        if len(calls) == 1:
            subprocess.run([sys.executable, '-I', '-c', program, *args], check=True)
        else:
            assert (tmp_path / 'runtime/ComfyUI/custom_nodes/vibecomfy_custom_nodes').resolve() == package / 'comfy_nodes'

    prep._native = native
    prep._command(['nodes', 'restore'])
    assert len(calls) == 2
    assert all(call[2] == 'nodes_restore' for call in calls)
    assert calls[1][1] == ('nodes', 'restore')


_RECEIPT = 'astrid.managed-nodes-receipt.v1'


def _node_lock(packs):
    """The managed node lock this workflow's approval pins produce."""
    lines = []
    for name, commit in packs.items():
        lines += [f'[nodepacks."{name}"]', f'url = "https://example.test/{name}.git"',
                  f'commit = "{commit}"']
    return '\n'.join(lines) + '\n'


def _install_node_checkout(custom_nodes, name, commit, *, detached=False, packed=False):
    """The Git files a finished restore leaves for one pack, without running Git."""
    import shutil
    shutil.rmtree(custom_nodes / name, ignore_errors=True)
    git = custom_nodes / name / '.git'
    (git / 'refs/heads').mkdir(parents=True)
    if detached:
        (git / 'HEAD').write_text(commit + '\n')
    else:
        (git / 'HEAD').write_text('ref: refs/heads/main\n')
        if packed:
            (git / 'packed-refs').write_text(f'# pack-refs with: peeled fully-peeled sorted\n{commit} refs/heads/main\n')
        else:
            (git / 'refs/heads/main').write_text(commit + '\n')


class _NodeLease:
    """One managed engine root with its locked node packs, lock and node receipt."""

    def __init__(self, tmp_path, packs):
        self.root = tmp_path / 'engine'
        self.custom_nodes = self.root / 'runtime/ComfyUI/custom_nodes'
        self.custom_nodes.mkdir(parents=True)
        self.packs = dict(packs)
        for name, commit in self.packs.items():
            _install_node_checkout(self.custom_nodes, name, commit)
        self.lock = tmp_path / 'scratch/managed-custom-nodes.lock'
        self.lock.parent.mkdir(parents=True, exist_ok=True)
        self.lock.write_text(_node_lock(self.packs))
        self.lock_sha256 = hashlib.sha256(self.lock.read_bytes()).hexdigest()
        self.native = []
        self.prep = self._preparation()
        self.install_native()

    def _preparation(self):
        from astrid.core.generation._engine_target_files import _TargetFiles

        files = _TargetFiles(str(self.root))
        prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
        prep.root = str(self.root)
        prep.mode = 'align'
        prep.deadline = time.monotonic() + 60
        prep.cancelled = lambda: False
        prep.recipe = SimpleNamespace(
            sources=[SimpleNamespace(name='vibecomfy', relative_path='runtime/vibecomfy'),
                     SimpleNamespace(name='comfyui', relative_path='runtime/ComfyUI')],
            environments=[SimpleNamespace(name='primary', relative_path='runtime/venv')],
            primary_environment='primary')
        prep.adapter = SimpleNamespace(join=lambda *parts: str(Path(*parts)),
                                       venv_python=lambda path: str(Path(path) / 'bin/python'))
        prep.context = SimpleNamespace(
            read_json=lambda path, *, deadline: files.read_json(path, deadline=deadline),
            write_json_atomic=lambda path, value, *, deadline: files.write_json_atomic(path, value, deadline=deadline),
            ensure_dir=lambda path, *, deadline: files.ensure_dir(path, deadline=deadline))
        prep._managed_node_packs = tuple(self.packs)
        prep._managed_nodes_lock_sha256 = self.lock_sha256
        prep._has_declared_nodes = bool(self.packs)
        return prep

    def relock(self, packs):
        """One job's _prepare: write the locked declaration and capture its digest."""
        self.packs = dict(packs)
        self.lock.write_text(_node_lock(self.packs))
        self.lock_sha256 = hashlib.sha256(self.lock.read_bytes()).hexdigest()
        self.prep._managed_node_packs = tuple(self.packs)
        self.prep._managed_nodes_lock_sha256 = self.lock_sha256

    def install_native(self, hook=None):
        def native(program, *args, step):
            self.native.append(step)
            if hook is not None:
                return hook(program, *args, step=step)
            return SimpleNamespace(stdout='{}' if step == 'pip_bootstrap' else '', stderr='')
        self.prep._native = native

    def job(self, lockfile=None):
        """Run one job's node command against this lease and record what it ran."""
        self.native = []
        self.prep._command(['nodes', '--non-interactive', 'restore',
                            '--lockfile', lockfile or str(self.lock)])
        return list(self.native)

    def receipt(self):
        return json.loads((self.root / '.astrid-engine/nodes.json').read_text())


def _forbid_processes(monkeypatch):
    import subprocess

    def forbidden(*args, **kwargs):
        raise AssertionError('the node receipt must not spawn a process')

    monkeypatch.setattr(subprocess, 'run', forbidden)
    monkeypatch.setattr(subprocess, 'Popen', forbidden)


def test_nodes_restore_records_receipt_then_a_second_job_runs_no_git_or_pip(tmp_path, monkeypatch):
    """A restore records the lock digest, pack commits and a clean marker; a warm job runs nothing."""
    lease = _NodeLease(tmp_path, {'ComfyUI-KJNodes': '1' * 40, 'rgthree-comfy': '2' * 40})
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']
    assert lease.receipt() == {'schema': _RECEIPT, 'dirty': False,
                               'lock_sha256': lease.lock_sha256, 'packs': dict(lease.packs)}
    # Restore rewrites the lock it was given; the recorded declaration still decides the skip.
    lease.lock.write_text('# Generated by vibecomfy nodes lock.\n'
                          + ''.join(f'{name} {commit} https://example.test/{name}.git\n'
                                    for name, commit in lease.packs.items()))
    _forbid_processes(monkeypatch)
    assert lease.job() == []


def test_nodes_restore_repeats_for_a_moved_commit(tmp_path):
    """A pack whose checkout moved off its recorded commit is restored and re-recorded."""
    name = 'rgthree-comfy'
    lease = _NodeLease(tmp_path, {name: '2' * 40})
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']
    _install_node_checkout(lease.custom_nodes, name, '3' * 40)
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']
    assert lease.receipt()['packs'] == {name: '3' * 40}


def test_nodes_restore_marker_survives_an_interrupted_restore(tmp_path):
    """A restore that stops mid-flight flips the dirty marker, so the same lease restores again."""
    name = 'rgthree-comfy'
    lease = _NodeLease(tmp_path, {name: '2' * 40})
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']
    first_lock = lease.lock_sha256
    # A later job locks one more pack; its restore is interrupted after the marker is written.
    _install_node_checkout(lease.custom_nodes, 'ComfyUI-KJNodes', '1' * 40)
    lease.relock({name: '2' * 40, 'ComfyUI-KJNodes': '1' * 40})

    def interrupted(program, *args, step):
        if len(lease.native) == 3:
            raise IntegrityError('restore interrupted')
        return SimpleNamespace(stdout='{}' if step == 'pip_bootstrap' else '', stderr='')

    lease.install_native(hook=interrupted)
    with pytest.raises(IntegrityError, match='restore interrupted'):
        lease.job()
    assert lease.receipt() == {'schema': _RECEIPT, 'dirty': True, 'packs': {name: '2' * 40},
                               'lock_sha256': first_lock}
    # Back on the first lock every recorded fact matches, so the marker alone restores.
    lease.relock({name: '2' * 40})
    lease.install_native()
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']
    assert lease.receipt() == {'schema': _RECEIPT, 'dirty': False, 'packs': {name: '2' * 40},
                               'lock_sha256': first_lock}


def test_nodes_restore_repeats_for_a_pack_missing_from_the_receipt(tmp_path):
    """A pack the receipt does not cover restores, even when the lock digest is unchanged."""
    lease = _NodeLease(tmp_path, {'rgthree-comfy': '2' * 40})
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']
    _install_node_checkout(lease.custom_nodes, 'ComfyUI-KJNodes', '1' * 40)
    lease.prep._managed_node_packs = ('rgthree-comfy', 'ComfyUI-KJNodes')
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']
    assert set(lease.receipt()['packs']) == {'rgthree-comfy', 'ComfyUI-KJNodes'}


def test_nodes_restore_repeats_when_the_lock_digest_changed(tmp_path):
    """A job that locks another pack restores, then records the wider lock."""
    lease = _NodeLease(tmp_path, {'rgthree-comfy': '2' * 40})
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']
    _install_node_checkout(lease.custom_nodes, 'ComfyUI-KJNodes', '1' * 40)
    lease.relock({'rgthree-comfy': '2' * 40, 'ComfyUI-KJNodes': '1' * 40})
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']
    assert lease.receipt()['lock_sha256'] == lease.lock_sha256


@pytest.mark.parametrize('damage', ['deleted', 'malformed', 'other-lock', 'unreadable-pack', 'symlinked-git'])
def test_nodes_restore_fails_closed_on_an_unusable_receipt(tmp_path, damage):
    """Every missing, malformed, mismatched or unattestable fact restores instead of skipping."""
    import shutil

    name = 'rgthree-comfy'
    lease = _NodeLease(tmp_path, {name: '2' * 40})
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']
    receipt = lease.root / '.astrid-engine/nodes.json'
    pack = lease.custom_nodes / name
    if damage == 'deleted':
        receipt.unlink()
    elif damage == 'malformed':
        receipt.write_text('{')
    elif damage == 'other-lock':
        receipt.write_text(json.dumps({**lease.receipt(), 'lock_sha256': '0' * 64}))
    elif damage == 'unreadable-pack':
        shutil.rmtree(pack / '.git')
    else:
        (pack / '.git').rename(pack / 'git-real')
        (pack / '.git').symlink_to(pack / 'git-real', target_is_directory=True)
    assert lease.job() == ['pip_bootstrap', 'nodes_restore', 'nodes_restore']


@pytest.mark.parametrize('layout', ['ref', 'detached', 'packed-ref', 'gitdir-pointer'])
def test_checkout_commit_reads_git_files_without_spawning_git(tmp_path, monkeypatch, layout):
    """Every checkout shape a restore can leave resolves from Git's own files."""
    from astrid.core.generation.managed_preparation import _checkout_commit

    _forbid_processes(monkeypatch)
    commit, pack = 'abc123' + '0' * 34, tmp_path / 'pack'
    _install_node_checkout(tmp_path, 'pack', commit, detached=layout == 'detached', packed=layout == 'packed-ref')
    if layout == 'gitdir-pointer':
        (pack / '.git').rename(pack / 'real-git')
        (pack / '.git').write_text('gitdir: real-git\n')
    assert _checkout_commit(pack) == commit


@pytest.mark.parametrize('state', ['no-git', 'empty-head', 'unknown-ref', 'short-commit', 'symlinked-git',
                                   'escaped-ref', 'oversized-head'])
def test_checkout_commit_refuses_unreadable_or_unsafe_git_state(tmp_path, monkeypatch, state):
    """An unreadable or unsafe checkout is unknown, never a commit the receipt can trust."""
    from astrid.core.generation.managed_preparation import _checkout_commit

    _forbid_processes(monkeypatch)
    pack = tmp_path / 'pack'
    pack.mkdir()
    if state != 'no-git':
        (pack / '.git/refs/heads').mkdir(parents=True)
    if state == 'empty-head':
        (pack / '.git/HEAD').write_text('')
    elif state == 'unknown-ref':
        (pack / '.git/HEAD').write_text('ref: refs/heads/other\n')
    elif state == 'short-commit':
        (pack / '.git/HEAD').write_text('abc123\n')
    elif state == 'symlinked-git':
        (pack / '.git').rename(pack / 'real-git')
        (pack / '.git').symlink_to(pack / 'real-git', target_is_directory=True)
    elif state == 'escaped-ref':
        (pack / '.git/HEAD').write_text('ref: refs/../../outside\n')
    elif state == 'oversized-head':
        (pack / '.git/HEAD').write_text('ref: refs/heads/' + 'x' * 8192 + '\n')
    assert _checkout_commit(pack) is None


@pytest.mark.parametrize('mode', ['align', 'check', 'trust'])
def test_preparation_probes_compiled_classes_in_every_mode(fetch_volume, mode):
    c = fetch_volume
    c.rows.clear()
    c.prep.mode = mode
    c.prep._verify_alignment = lambda *args: None
    events = []

    def compile_graph(backend, *, run_inputs):
        assert backend == 'api' and run_inputs == {'language': 'en'}
        return {'1': {'class_type': 'SaveTranscript'}, '2': {'class_type': 'Loader'},
                '3': {'class_type': 'Loader'}}

    def probe(program, request, *, step):
        assert step == 'node_probe'
        assert json.loads(request)['classes'] == ['Loader', 'SaveTranscript']
        events.append('probe')
        raise IntegrityError('probe unavailable')

    c.workflow.compile = compile_graph
    c.runner.start = lambda **kw: ('skipped', {})
    c.runner.check_health = lambda: events.append('health')
    c.prep._native = probe
    with pytest.raises(IntegrityError, match='probe unavailable'):
        c.fetch(workflow_inputs=json.dumps({'language': 'en'}))
    assert events == ['health', 'probe', 'probe']


@pytest.mark.parametrize('outcome', ['loaded', 'missing', 'start failure', 'transient'])
def test_doctor_checks_warm_engine_before_diagnosis(doctor_case, outcome):
    c = doctor_case
    c.failure = None
    prep = c.preparation()
    answers = iter([IntegrityError('unavailable'), []] if outcome == 'transient' else
                   [['SaveTranscript'], ['SaveTranscript'] if outcome == 'missing' else []])
    native = prep._native

    def probe(program, request, *, step):
        if step == 'doctor':
            return native(program, request, step=step)
        assert step == 'node_probe' and json.loads(request)['classes'] == ['SaveTranscript']
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return SimpleNamespace(stdout=json.dumps(answer))

    prep._native = probe
    if outcome == 'start failure':
        start = prep._alignment_runner.start
        def start_once(**kw):
            if not c.running:
                raise IntegrityError('restart refused')
            return start(**kw)
        prep._alignment_runner.start = start_once
        with pytest.raises(IntegrityError, match='restart refused'):
            c.prepare(prep)
        prep.close()
        assert len(c.stops) == 1
    elif outcome == 'missing':
        with pytest.raises(IntegrityError, match='even after a fresh start.*SaveTranscript'):
            c.prepare(prep)
        assert c.starts == ['skipped', 'executed'] and not c.running
    else:
        assert c.prepare(prep) == 'doctor passed'
        assert c.starts == (['skipped'] if outcome == 'transient' else ['skipped', 'executed'])
        assert len(c.stops) == (0 if outcome == 'transient' else 1)
    assert prep.checked_classes == ['SaveTranscript']
    assert prep.engine_restarted == (outcome != 'transient')


def test_fresh_engine_missing_workflow_class_fails_without_restart(doctor_case):
    c = doctor_case
    c.running = False
    prep = c.preparation()
    prep._native = lambda *args, **kwargs: SimpleNamespace(stdout='["SaveTranscript"]')
    with pytest.raises(IntegrityError, match='even after a fresh start.*SaveTranscript'):
        c.prepare(prep)
    assert c.starts == ['executed'] and len(c.stops) == 1
    assert prep.engine_restarted is False


def _engine_fixture_module():
    """The shared runner fixtures (FakeContext/FakeAdapter/install helpers)."""
    import importlib.util
    spec = importlib.util.spec_from_file_location('sp19_runner_fixtures', Path(__file__).with_name('test_engine_runner.py'))
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    return fixture


def _installed_engine(monkeypatch):
    """A real installed engine over the shared FakeContext, with its receipt and runner."""
    import sys
    import types
    from astrid.core.generation import engine_runner

    fixture = _engine_fixture_module()
    adapter, context = fixture.FakeAdapter(), fixture.FakeContext()
    deadline = time.monotonic() + 45
    context.deadline = deadline
    plan = engine_runner.plan_install(context.recipe, root=fixture.ROOT, placement='local')
    module = types.ModuleType('astrid.core.generation.engine_platforms')
    module.platform_adapter = lambda key: adapter
    module.LinuxPlatformAdapter = lambda key: adapter
    monkeypatch.setitem(sys.modules, module.__name__, module)
    receipt = engine_runner.install_engine(plan, context=context, adapter=adapter, deadline=deadline)
    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep.deadline = deadline
    prep.cancelled = lambda: False
    return fixture, prep, context, adapter, plan, receipt, deadline


def _audit_argv(context):
    return [event[1] for event in context.events if event[0] == 'argv']


def test_installation_audit_probes_once_and_reads_each_pinned_source_once(monkeypatch):
    """One installation audit is one environment probe and three git reads per pinned source."""
    from astrid.core.generation import engine_runner

    fixture, prep, context, adapter, plan, receipt, deadline = _installed_engine(monkeypatch)
    sources = [step.id for step in plan.steps if step.kind == 'source']
    assert sources  # the recipe's pinned sources are what the audit re-reads
    context.events.clear()
    prep._audit_installation(engine_runner._Runner(plan, context, adapter, deadline), receipt, plan.steps)
    argv = _audit_argv(context)
    git = [a for a in argv if a[0] == 'git']
    probes = [a for a in argv if a[0].endswith('/bin/python') and 'fake_environment' in a[-1]]
    assert prep.installation_audits == 1
    assert len(probes) == 1                                  # one environment probe
    assert len(git) == 3 * len(sources)                      # remote get-url, status, rev-parse
    assert len(git) <= 18 if len(sources) <= 6 else True     # the card's bound: six sources
    # A mutation invalidates the record, so the audit runs again and refuses the drift.
    context.sources[adapter.join(fixture.ROOT, 'runtime/ComfyUI')]['head'] = 'f' * 40
    with pytest.raises(IntegrityError, match='revision differs from canonical pin'):
        prep._audit_installation(engine_runner._Runner(plan, context, adapter, deadline), receipt, plan.steps)
    assert prep.installation_audits == 2


def _aligned_engine(tmp_path, monkeypatch, *, mutation=None, drift=False, start='skipped'):
    """Drive one managed align job on a real installed engine over the shared FakeContext.

    ``mutation`` names the alignment command that changes the installed base: a
    node restore (a dirty node receipt), an engine restart (a warm stamp under a
    live supervisor), or a workflow requirement the installed base does not
    hold. ``drift`` makes that mutation leave the base inconsistent with the
    install receipt, which only a later audit can observe. ``start`` is what the
    doctor's engine start reports: ``'skipped'`` for a healthy warm engine,
    otherwise the engine was launched by this job.
    """
    import sys
    import types
    from contextlib import nullcontext

    from astrid.core.generation import engine_runner, entries, managed_preparation
    from tests.core.generation.test_run_local import mod

    fixture = _engine_fixture_module()
    scratch = tmp_path / 'scratch'
    scratch.mkdir()
    lockfile = scratch / 'managed-custom-nodes.lock'
    receipt_path = fixture.ROOT + '/.astrid-engine/nodes.json'

    class Context(fixture.FakeContext):
        """The shared fake, serving this job's node receipt for the lock _prepare writes."""

        def read_json(self, path, *, deadline):
            if path == receipt_path:
                lock = lockfile.read_bytes() if lockfile.exists() else b'\n'
                return {'schema': 'astrid.managed-nodes-receipt.v1', 'dirty': mutation == 'node_restore',
                        'lock_sha256': hashlib.sha256(lock).hexdigest(), 'packs': {}}
            return super().read_json(path, deadline=deadline)

    class Adapter(fixture.FakeAdapter):
        def local_install_lock(self, root, *, deadline, cancelled=None, on_contention=None):
            return nullcontext()

    adapter, context = Adapter(), Context()
    deadline = time.monotonic() + 45
    context.deadline = deadline
    plan = engine_runner.plan_install(context.recipe, root=fixture.ROOT, placement='local')
    module = types.ModuleType('astrid.core.generation.engine_platforms')
    module.platform_adapter = lambda key: adapter
    module.LinuxPlatformAdapter = lambda key: adapter
    monkeypatch.setitem(sys.modules, module.__name__, module)
    engine_runner.install_engine(plan, context=context, adapter=adapter, deadline=deadline)
    context.held = True  # the preparation holds the install lock the adapter granted

    def drift_base():
        context.sources[adapter.join(fixture.ROOT, 'runtime/ComfyUI')]['head'] = 'f' * 40

    native, started, stops, invalidated = [], [], [], []
    prep = ManagedEnginePreparation.__new__(ManagedEnginePreparation)
    prep.task, prep.attempt, prep.mode = 'task', 'attempt', 'align'
    prep.code_approvals, prep.placement_class = [], 'local'
    prep.deadline, prep.cancelled = deadline, lambda: False
    prep.device = prep.visibility = None
    prep.root, prep.recipe = fixture.ROOT, context.recipe
    prep.adapter, prep.context, prep.scratch = adapter, context, scratch
    prep.logs_root = prep.on_phase = None
    prep.uncertain = prep._preparing_engine = False

    def native_step(program, *args, step='runtime_inspect'):
        native.append(step)
        if drift and step == {'node_restore': 'nodes_restore', 'changed_requirement': 'prepare'}.get(mutation):
            drift_base()
        return SimpleNamespace(stdout='{}', stderr='')

    prep._native = native_step

    def guard(workflow, runner, *, post):
        prep._runtime_requirements = None
        prep._runtime_launch_flags = []
        prep._sync_packages = ['newpkg'] if mutation == 'changed_requirement' else []
        prep._protected_packages = []

    prep._guard_runtime = guard

    def start_checked(runner):
        started.append(runner)
        runner.health = SimpleNamespace(healthy=True, object_info_sha256='d' * 64,
                                        required_nodes_present=True, status='healthy')
        return (start, {}), (start, {})

    prep._start_checked_engine = start_checked
    real_runner = engine_runner._Runner

    def runner_factory(*args, **kwargs):
        runner = real_runner(*args, **kwargs)
        runner.launch_spec = lambda: {'argv': []}
        runner.check_health = lambda: ('skipped', {})
        runner.service_owner = 'supervisor-0'
        return runner

    monkeypatch.setattr(engine_runner, '_Runner', runner_factory)
    manifest = {'engine': 'comfyui', 'base': None, 'models': [], 'extra': {'nodes': []},
                'models_root': str(tmp_path / 'models')}
    monkeypatch.setattr(managed_preparation, 'configured_models_root', lambda **kw: manifest['models_root'])
    monkeypatch.setattr(managed_preparation, 'judge_declarations', lambda *args: (manifest, 'scratchpad'))
    monkeypatch.setattr(entries, 'engine_table', lambda: {'comfyui': mod.ComfyUIEngine()})
    monkeypatch.setattr(engine_runner, 'refresh_installed_launch', lambda *args, **kwargs: 'f' * 64)
    if mutation == 'engine_restart':
        from astrid.packs.runpod import control_plane

        def stop_owned(*, deadline):
            stops.append(deadline)
            if drift:
                drift_base()

        context.service_client = SimpleNamespace(stop_owned=stop_owned)
        monkeypatch.setattr(control_plane, 'install_stamp_exists', lambda root: True)
        monkeypatch.setattr(control_plane, 'invalidate_install', lambda root, reason: invalidated.append(reason))

    canonical = scratch / 'canonical/workflow.py'
    canonical.parent.mkdir(parents=True)
    canonical.write_text('# canonical CPU fixture')
    source = tmp_path / 'workflow.json'
    source.write_text('{}')

    def run():
        prep._prepare(source, execution_identity='execution', inputs={},
                      canonical_workflow=SimpleNamespace(metadata={}, compile=lambda backend, *, run_inputs: {}),
                      input_digests={})

    return SimpleNamespace(prep=prep, run=run, native=native, started=started, stops=stops,
                           invalidated=invalidated)


@pytest.mark.parametrize('start', ['skipped', 'executed'])
def test_clean_alignment_audits_the_installation_once(tmp_path, monkeypatch, start):
    """An alignment that changed nothing is attested by the one pass before it, started engine or not."""
    lease = _aligned_engine(tmp_path, monkeypatch, start=start)
    lease.run()
    assert lease.prep.installation_audits == 1
    assert 'nodes_restore' not in lease.native  # the clean lease ran no node restore


@pytest.mark.parametrize('start', ['skipped', 'executed'])
@pytest.mark.parametrize('mutation', ['node_restore', 'engine_restart', 'changed_requirement'])
def test_alignment_that_changed_the_installed_base_audits_again(tmp_path, monkeypatch, mutation, start):
    """A node install, a restart or a changed requirement re-reads the base once more."""
    lease = _aligned_engine(tmp_path, monkeypatch, mutation=mutation, start=start)
    lease.run()
    assert lease.prep.installation_audits == 2


@pytest.mark.parametrize('mutation', ['node_restore', 'engine_restart', 'changed_requirement'])
def test_alignment_mutation_that_drifted_the_base_fails_closed_before_the_engine(tmp_path, monkeypatch, mutation):
    """The pass a mutation forces is the one that refuses a base the receipt no longer matches."""
    lease = _aligned_engine(tmp_path, monkeypatch, mutation=mutation, drift=True)
    with pytest.raises(IntegrityError, match='revision differs from canonical pin'):
        lease.run()
    assert lease.prep.installation_audits == 2  # the pass the mutation forced is the one that refused
    assert lease.started == []                  # refused before the engine was started


def test_preparation_carries_the_callers_member_digests_without_re_hashing_them(tmp_path, monkeypatch):
    """SP-33: the attempt's admitted member digests are carried, never re-derived.

    The caller staged and hashed each member once and hands those digests in as
    the attempt's admitted identity. This preparation starts from that identity —
    every hash it computes is over bytes of its own, never over an admitted
    member — so a member is read and hashed once per job, not once per stage.
    """
    import sys
    from astrid.core.generation import managed_preparation as mp

    members = {}
    for name in ('python', 'companion', 'source'):
        members[name] = tmp_path / name
        members[name].write_text(name)
    digests = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in members.items()}
    hashed = []
    real_sha256 = hashlib.sha256

    def counting_sha256(data=b'', *args, **kwargs):
        if data:
            hashed.append((sys._getframe(1).f_globals.get('__name__'), bytes(data)))
        return real_sha256(data, *args, **kwargs)

    class Admitted(Exception):
        pass

    class Lock:
        def __enter__(self):
            # Stop at the install lock: everything this preparation reads and
            # hashes before it has now been observed.
            raise Admitted
        def __exit__(self, *args):
            return False

    engine = SimpleNamespace(workflow_requirements=lambda workflows: {'extra': {'nodes': []}})
    monkeypatch.setattr(mp, '_preparation_engine', lambda name: engine)
    prep = mp.ManagedEnginePreparation.__new__(mp.ManagedEnginePreparation)
    prep.cancelled, prep.deadline = (lambda: False), time.monotonic() + 30
    prep.root, prep.scratch, prep.logs_root = str(tmp_path / 'root'), tmp_path / 'scratch', None
    prep.code_approvals, prep.placement_class = (), 'local'
    prep.adapter = SimpleNamespace(local_install_lock=lambda *args, **kwargs: Lock())
    monkeypatch.setattr(hashlib, 'sha256', counting_sha256)

    with pytest.raises(Admitted):
        prep._prepare(members['python'], execution_identity='execution',
                      inputs={**members, 'workflow_inputs': '{}'},
                      canonical_workflow=SimpleNamespace(metadata={}), input_digests=digests)

    for path in members.values():
        assert ('astrid.core.generation.managed_preparation', path.read_bytes()) not in hashed
