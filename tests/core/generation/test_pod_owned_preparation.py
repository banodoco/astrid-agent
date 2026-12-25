"""Pod preparation retains custody through cancellation and drainage."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation import managed_preparation, target_inventory
from astrid.packs.vibecomfy import local_job, production_engine
from astrid.packs.vibecomfy.actions.run import run as action


def test_pod_cancellation_latches_until_preparation_drains(tmp_path, monkeypatch):
    workflow = tmp_path / 'workflow.py'
    workflow.write_text('pass')
    workflow.with_suffix('.vibe.json').write_text('{}')
    workflow.with_name('source.json').write_text('{}')
    events = []

    class Preparation:
        # The engine identity a run declares its engine-log slice from (8e9a3c3c5).
        root, recipe = str(tmp_path / 'engine'), SimpleNamespace(engine='comfyui')
        def __init__(self, **kwargs):
            self.cancelled = kwargs['cancelled']
        def prepare(self, path, **kwargs):
            events.append('prepared')
            return {'endpoint': 'http://127.0.0.1:8188'}
        def close(self, *, execution_root, worker_drained):
            assert worker_drained and self.cancelled()
            # A repeated signal during confirmed drainage must not unwind it.
            target_inventory.POD_STOP.get()(15, None)
            events.append('drained')

    monkeypatch.setattr(managed_preparation, 'ManagedEnginePreparation', Preparation)
    monkeypatch.setattr(managed_preparation, 'preparation_scope', lambda report: _scope())
    monkeypatch.setattr(production_engine, 'load_workflow_path', lambda *args: SimpleNamespace(resolved=object()))
    monkeypatch.setattr(production_engine, '_canonical_bundle_value', lambda value: SimpleNamespace(workflow=object()))
    monkeypatch.setattr(production_engine, 'loaded_workflow_execution_identity', lambda value: 'identity')
    def execute(*args, **kwargs):
        stop = target_inventory.POD_STOP.get()
        events.append('execute')
        try:
            stop(15, None)
        except SystemExit:
            stop(2, None)
            events.append('unwound')
            raise
    monkeypatch.setattr(action, '_run_and_settle', execute)
    with pytest.raises(SystemExit) as caught:
        local_job.run_owned_action(workflow, tmp_path / 'out', task_identity='task', attempt_identity='attempt',
                                   align='trust')
    assert caught.value.code == 143
    assert events == ['prepared', 'execute', 'unwound', 'drained']
    assert target_inventory.POD_STOP.get() is None


def _scope():
    from contextlib import nullcontext
    return nullcontext()


def test_pod_refuses_a_member_the_loader_changed_after_staging(tmp_path, monkeypatch):
    """SP-33: the one digest staging established is what the job still checks.

    Staging no longer re-reads a member to compare it with itself, so the check
    that a later stage changed the staged bytes is the digest the job carries.
    """
    workflow = tmp_path / 'workflow.py'
    workflow.write_text('pass')
    workflow.with_suffix('.vibe.json').write_text('{}')
    workflow.with_name('source.json').write_text('{}')
    events = []

    def load(path, scratch):
        path.write_text('changed')
        return SimpleNamespace(resolved=object())
    monkeypatch.setattr(production_engine, 'load_workflow_path', load)
    monkeypatch.setattr(production_engine, '_canonical_bundle_value',
                        lambda value: SimpleNamespace(workflow=object()))
    monkeypatch.setattr(production_engine, 'loaded_workflow_execution_identity', lambda value: 'identity')

    class Preparation:
        root, recipe = str(tmp_path / 'engine'), SimpleNamespace(engine='comfyui')
        def __init__(self, **kwargs):
            pass
        def prepare(self, *args, **kwargs):
            events.append('prepared')
            return {'endpoint': 'http://127.0.0.1:8188'}
        def close(self, *, execution_root, worker_drained):
            events.append('closed')

    monkeypatch.setattr(managed_preparation, 'ManagedEnginePreparation', Preparation)
    monkeypatch.setattr(action, '_run_and_settle', lambda *args, **kwargs:
                        pytest.fail('a member changed after staging must never execute'))
    with pytest.raises(local_job.JobFileError, match='changed during preparation'):
        local_job.run_owned_action(workflow, tmp_path / 'out', task_identity='task', attempt_identity='attempt',
                                   align='trust')
    assert events == ['prepared', 'closed']
    assert target_inventory.POD_STOP.get() is None


class _ReadBytes(bytes):
    """The bytes one read returned, with the path they came from."""

    source: str


def _count_member_io(monkeypatch):
    """Count every read, and every hash of bytes a read returned, with its caller."""
    import hashlib
    import sys
    reads, hashes = [], []
    real_read_bytes = Path.read_bytes

    def counting_read_bytes(self):
        reads.append(str(self))
        data = _ReadBytes(real_read_bytes(self))
        data.source = str(self)
        return data

    real_sha256 = hashlib.sha256

    def counting_sha256(data=b'', *args, **kwargs):
        if isinstance(data, _ReadBytes):
            hashes.append((sys._getframe(1).f_globals.get('__name__'), data.source))
        return real_sha256(data, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_bytes', counting_read_bytes)
    monkeypatch.setattr(hashlib, 'sha256', counting_sha256)
    return reads, hashes


def _prepared_child(tmp_path, monkeypatch, prepared):
    class Preparation:
        # The engine identity a run declares its engine-log slice from (8e9a3c3c5).
        root, recipe = str(tmp_path / 'engine'), SimpleNamespace(engine='comfyui')
        def __init__(self, **kwargs):
            pass
        def prepare(self, path, **kwargs):
            prepared.update({'path': path, 'inputs': kwargs['inputs'], 'digests': kwargs['input_digests']})
            return {'endpoint': 'http://127.0.0.1:8188'}
        def close(self, *, execution_root, worker_drained):
            pass

    monkeypatch.setattr(managed_preparation, 'ManagedEnginePreparation', Preparation)
    monkeypatch.setattr(managed_preparation, 'preparation_scope', lambda report: _scope())
    monkeypatch.setattr(production_engine, '_canonical_bundle_value',
                        lambda value: SimpleNamespace(workflow=object()))
    monkeypatch.setattr(production_engine, 'loaded_workflow_execution_identity', lambda value: 'identity')


def test_one_read_and_one_hash_per_member_is_the_admitted_identity(tmp_path, monkeypatch):
    """SP-33: the task child stages each member once and hashes it once.

    Every read of an admitted member and every hash computed over member bytes is
    counted, attributed to the module that made the call. Staging reads each
    member once, writes exactly those bytes, and hands that one digest on as the
    attempt's admitted identity, so no later stage re-reads or re-hashes it.
    """
    import hashlib
    workflow = tmp_path / 'workflow.py'
    workflow.write_text('pass')
    workflow.with_suffix('.vibe.json').write_text('{}')
    workflow.with_name('source.json').write_text('{}')
    admitted = [(path, path.read_bytes()) for path in
                (workflow, workflow.with_suffix('.vibe.json'), workflow.with_name('source.json'))]
    reads, hashes = _count_member_io(monkeypatch)
    prepared = {}
    _prepared_child(tmp_path, monkeypatch, prepared)
    monkeypatch.setattr(production_engine, 'load_workflow_path', lambda *args, **kwargs: SimpleNamespace(resolved=object()))
    monkeypatch.setattr(action, '_run_and_settle', lambda *args, **kwargs: {'ok': True})

    local_job._run_owned_action(workflow, tmp_path / 'out', task_identity='task', attempt_identity='attempt',
                                align='trust')

    for path, _data in admitted:
        assert reads.count(str(path)) == 1
        assert hashes.count(('astrid.packs.vibecomfy.local_job', str(path))) == 1
        assert hashes.count(('astrid.core.generation.managed_preparation', str(path))) == 0
    assert prepared['digests'] == {name: hashlib.sha256(data).hexdigest()
                                   for name, (_, data) in zip(('python', 'companion', 'source'), admitted)}
    assert sorted(prepared['inputs']) == ['companion', 'python', 'source', 'workflow_inputs']


def test_json_workflow_is_emitted_once_and_loaded_once(tmp_path, monkeypatch):
    """SP-33: a JSON workflow is converted once, never re-emitted and reloaded.

    The conversion the load performs already writes the canonical python, its
    companion and its source, and the load already returns that bundle: the job
    executes those bytes instead of emitting a second capsule and loading it.
    """
    import vibecomfy.workflow_bundle as workflow_bundle
    workflow = tmp_path / 'input.json'
    workflow.write_text('{"nodes": []}')
    converted = tmp_path / 'converted'
    converted.mkdir()
    (converted / 'workflow.py').write_text('pass')
    (converted / 'workflow.vibe.json').write_text('{}')
    (converted / 'source.json').write_text('{"nodes": []}')
    reads, hashes = _count_member_io(monkeypatch)
    prepared, loads, emits, executed = {}, [], [], {}
    _prepared_child(tmp_path, monkeypatch, prepared)

    def load(path, scratch, **kwargs):
        loads.append(str(path))
        # The real loader returns the canonical bundle its one UI conversion
        # emitted, with that bundle's identity; the job rebinds only the content
        # digest, to the emitted python it is about to execute.
        return production_engine.LoadedWorkflow(
            resolved=SimpleNamespace(python_path=converted / 'workflow.py'),
            model_id='converted', template_id='converted', workflow_identity='converted',
            workflow_revision='converted', workflow_content_digest='sha256:' + '0' * 64)

    monkeypatch.setattr(production_engine, 'load_workflow_path', load)
    monkeypatch.setattr(workflow_bundle, 'emit_bundle_with_candidate',
                        lambda *args, **kwargs: emits.append(args))
    monkeypatch.setattr(production_engine, 'run_dispatched_execution',
                        lambda path, *args, **kwargs: executed.update({'path': str(path)}) or {'ok': True})

    local_job._run_owned_action(workflow, tmp_path / 'out', task_identity='task', attempt_identity='attempt',
                                align='trust')

    assert reads.count(str(workflow)) == 1
    assert hashes.count(('astrid.packs.vibecomfy.local_job', str(workflow))) == 1
    # One load, of the staged copy of the admitted JSON — no second load of a
    # capsule this job would have emitted and reloaded itself.
    assert len(loads) == 1 and loads[0].endswith('selected/workflow.json')
    assert emits == []
    assert executed['path'] == str(converted / 'workflow.py')
    assert prepared['path'] == converted / 'workflow.py'


def test_a_member_changed_between_admission_and_staging_is_refused(tmp_path, monkeypatch):
    """SP-33: a member changed since admission is still refused before preparation."""
    from astrid.packs.vibecomfy.production_engine import (
        load_workflow_path,
        loaded_workflow_execution_identity,
    )
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.workflow_bundle import emit_bundle_with_candidate

    _, bundle = _emitted_cpu_bundle(tmp_path)
    admitted = loaded_workflow_execution_identity(load_workflow_path(bundle / 'workflow.py', tmp_path / 'admit'))
    # The member changes between the admission that fixed its identity and staging.
    (bundle / 'workflow.py').write_text((bundle / 'workflow.py').read_text() + '\n# changed after admission\n')
    monkeypatch.setattr(managed_preparation, 'ManagedEnginePreparation',
                        lambda **kwargs: pytest.fail('must refuse before engine preparation'))
    with pytest.raises(local_job.JobInputError, match='differs from the admitted request'):
        local_job.run_owned_action(bundle / 'workflow.py', tmp_path / 'out', task_identity='task',
                                   attempt_identity='attempt', align='trust',
                                   expected_execution_identity=admitted)
    assert target_inventory.POD_STOP.get() is None


def test_runtime_re_derives_the_identity_of_what_it_launches(tmp_path):
    """The pinned Runtime refuses a member that changed after the child admitted it."""
    from astrid.packs.vibecomfy.production_engine import (
        ProductionEngineError,
        load_workflow_path,
        loaded_workflow_execution_identity,
        run_workflow_path,
    )

    _, bundle = _emitted_cpu_bundle(tmp_path)
    identity = loaded_workflow_execution_identity(load_workflow_path(bundle / 'workflow.py', tmp_path / 'admit'))
    (bundle / 'workflow.py').write_text((bundle / 'workflow.py').read_text() + '\n# changed before launch\n')
    with pytest.raises(ProductionEngineError, match='workflow execution identity changed before launch'):
        run_workflow_path(bundle / 'workflow.py', tmp_path / 'out', task_identity='task',
                          expected_execution_identity=identity)


def _emitted_cpu_bundle(tmp_path):
    """One real CPU workflow bundle: the admitted members a job stages."""
    from vibecomfy.nodes.core import EmptyImage, SaveImage
    from vibecomfy.security.provenance import Provenance
    from vibecomfy.templates import OutputSpec, ReadyMetadata, new_workflow
    from vibecomfy.workflow_bundle import emit_bundle_with_candidate

    with new_workflow(ReadyMetadata.build(template_id='sp33-cpu', capability='image')) as workflow:
        image = EmptyImage(width=16, height=16, batch_size=1, color=0)
        saved = SaveImage(images=image.out('IMAGE'), filename_prefix='astrid')
        workflow.finalize({}, outputs=[OutputSpec(node=saved)])
    bundle = tmp_path / 'bundle'
    bundle.mkdir()
    emit_bundle_with_candidate(workflow, bundle / 'workflow.py', Provenance.USER_CONFIRMED, None)
    (bundle / 'source.json').write_text('{}')
    return workflow, bundle


def test_pod_preparation_failure_never_executes_and_closes(tmp_path, monkeypatch):
    workflow = tmp_path / 'workflow.py'
    workflow.write_text('pass')
    workflow.with_suffix('.vibe.json').write_text('{}')
    workflow.with_name('source.json').write_text('{}')
    calls = []

    class Preparation:
        # The engine identity a run declares its engine-log slice from (8e9a3c3c5).
        root, recipe = str(tmp_path / 'engine'), SimpleNamespace(engine='comfyui')
        def __init__(self, **kwargs): pass
        def prepare(self, *args, **kwargs):
            calls.append('prepare')
            raise ValueError('align failed')
        def close(self, *, execution_root, worker_drained):
            assert worker_drained
            calls.append('close')

    monkeypatch.setattr(managed_preparation, 'ManagedEnginePreparation', Preparation)
    monkeypatch.setattr(production_engine, 'load_workflow_path', lambda *args: SimpleNamespace(resolved=object()))
    monkeypatch.setattr(production_engine, '_canonical_bundle_value', lambda value: SimpleNamespace(workflow=object()))
    monkeypatch.setattr(production_engine, 'loaded_workflow_execution_identity', lambda value: 'identity')
    monkeypatch.setattr(action, '_run_and_settle', lambda *args, **kwargs: pytest.fail('must not execute'))
    with pytest.raises(ValueError, match='align failed'):
        local_job.run_owned_action(workflow, tmp_path / 'out', task_identity='task', attempt_identity='attempt',
                                   align='align')
    assert calls == ['prepare', 'close']


def test_execution_failure_closes_preparation_and_removes_scratch(tmp_path, monkeypatch):
    from astrid.core.generation.engine_contracts import DownloadError
    workflow = tmp_path / 'workflow.py'
    workflow.write_text('pass')
    workflow.with_suffix('.vibe.json').write_text('{}')
    workflow.with_name('source.json').write_text('{}')
    events = []
    class Preparation:
        # The engine identity a run declares its engine-log slice from (8e9a3c3c5).
        root, recipe = str(tmp_path / 'engine'), SimpleNamespace(engine='comfyui')
        def __init__(self, **kwargs):
            events.append('opened')
        def prepare(self, *args, **kwargs):
            return {'endpoint': 'http://127.0.0.1:8188'}
        def close(self, *, execution_root, worker_drained):
            assert worker_drained
            events.append('closed')
    monkeypatch.setattr(managed_preparation, 'ManagedEnginePreparation', Preparation)
    monkeypatch.setattr(managed_preparation, 'preparation_scope', lambda report: _scope())
    monkeypatch.setattr(production_engine, 'load_workflow_path', lambda *args: SimpleNamespace(resolved=object()))
    monkeypatch.setattr(production_engine, '_canonical_bundle_value', lambda value: SimpleNamespace(workflow=object()))
    monkeypatch.setattr(production_engine, 'loaded_workflow_execution_identity', lambda value: 'identity')
    def fail(*args, **kwargs):
        raise DownloadError('private failure')
    monkeypatch.setattr(action, '_run_and_settle', fail)
    with pytest.raises(DownloadError):
        local_job.run_owned_action(workflow, tmp_path / 'out', task_identity='task',
                                   attempt_identity='attempt', align='trust')
    assert events == ['opened', 'closed']
    assert target_inventory.POD_STOP.get() is None
    assert not list(tmp_path.glob('astrid-pod-preparation-*'))
