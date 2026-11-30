"""The inherited visualize channel acquires its renderer lease on first miss."""
import os
import socket

import pytest

from astrid.core.execution import remotion_host_session as host
from tests.core.execution.test_remotion_host_session import environment, owner


@pytest.mark.parametrize('misses', [0, 1, 2])
def test_renderer_lease_only_on_first_remotion_miss(tmp_path, monkeypatch, misses):
    manager, _ = owner(tmp_path)
    env = environment(tmp_path)
    calls = []
    def acquire():
        calls.append('lease')
        return manager.lease(env, attempt=tmp_path)
    channel = host.DeferredRemotionLease(acquire)
    sock = socket.socket(fileno=os.dup(channel.inherited_fd()))
    sock.settimeout(300.0)
    client = host.HostRemotionClient(sock)
    channel.launched()
    try:
        assert calls == []  # FFmpeg captures and cache hits need no handshake.
        for _ in range(misses):
            client.prepare()
        assert calls == (['lease'] if misses else [])
    finally:
        client.close()
        channel.close()
        manager.close()
    assert not manager._leases


@pytest.mark.parametrize('mode,expected', [('ffmpeg', 0), ('cached', 0), ('cached_remotion', 0), ('mixed', 1), ('failed_grab', 1)])
def test_visualize_command_leases_only_for_remotion_misses(tmp_path, monkeypatch, mode, expected):
    """Exercise host launch -> inherited fd -> frame planning/cache -> capture lock."""
    import json
    import os
    from types import SimpleNamespace

    from PIL import Image

    from astrid.core.execution import generic_host
    from astrid.packs.rendering.actions.timeline_visualize import composed_frame as frames
    from astrid.packs.rendering.rendering.renderers.remotion import lock, run
    from tests.test_generic_host import _write_manifest

    _write_manifest(tmp_path / 'pack', capability_id='rendering.timeline_visualize')
    pack_host = generic_host.GenericPackHost(pack_roots=[tmp_path / 'pack'])
    record = pack_host.discover()[0]
    manager, _ = owner(tmp_path)
    env = environment(tmp_path)
    calls = []
    def acquire(*args, **kwargs):
        assert not lock.remotion_render_lock_held()
        calls.append('lease')
        with lock.remotion_render_lock():
            return manager.lease(env, attempt=tmp_path)
    from astrid.core.rendering import remotion_runtime
    readiness = []
    monkeypatch.setattr(generic_host, '_record_may_render', lambda record: True)
    monkeypatch.setenv('ASTRID_REMOTION_VALIDATION_ROLE', 'host')
    monkeypatch.setenv('ASTRID_REMOTION_PROJECT_DIR', str(tmp_path))
    monkeypatch.setattr(remotion_runtime, 'ensure_remotion_validation', lambda: None)
    def validate(*args, **kwargs):
        assert calls == []
        assert not lock.remotion_render_lock_held()
        readiness.append('validation')
    monkeypatch.setattr(remotion_runtime, '_validated_runtime', validate)
    monkeypatch.setattr(pack_host, '_renderer_task_lease', acquire)
    monkeypatch.setattr(generic_host, '_network_sandbox_argv', lambda argv, *a: argv)
    timeline = tmp_path / 'timeline.json'
    assets = tmp_path / 'assets.json'
    config = {'tracks': [], 'clips': []}
    timeline.write_text(json.dumps(config))
    assets.write_text('{"assets":{}}')
    cache = frames.FrameCaptureCache(tmp_path / 'cache')
    provider = frames.RemotionFrameProvider(
        {'config': config, 'fps_rational': [30, 1], 'duration_frames': 900},
        timeline_path=timeline, assets_path=assets, project_dir=tmp_path,
        cache=cache, renderer=lambda *a: {})
    monkeypatch.setattr(frames, 'frame_cache_key', lambda snapshot, frame, resolution: f'{frame:064x}')
    def plan(config, frame, **kwargs):
        if mode == 'cached_remotion' or (mode == 'mixed' and frame == 601):
            return None
        return SimpleNamespace(frame=frame, cache_key=lambda resolution: f'{frame + 1000:064x}')
    monkeypatch.setattr(frames, 'plan_frame_grab', plan)
    def png(path):
        Image.new('RGB', (16, 16)).save(path)
        return path
    def grab(plans, root, resolution):
        return {} if mode == 'failed_grab' else {p.frame: png(root / f'{p.frame}.png') for p in plans}
    monkeypatch.setattr(frames, 'grab_frames', grab)
    def execute(*args, **kwargs):
        assert calls == ['lease']
        assert lock.remotion_render_lock_held()
        for frame in kwargs['frame_numbers']:
            png(kwargs['frame_output_dir'] / f'frame-{frame}.png')
    monkeypatch.setattr(run, '_execute_remotion_locked', execute)
    provider.worker.renderer = lambda numbers, root, resolution: run.capture_remotion_frames(
        provider.timeline_path, provider.assets_path, root, numbers, project_dir=tmp_path)
    cards = [{'frame': frame, 'image': f'{frame}.png'} for frame in (600, 601)]
    if mode in {'cached', 'cached_remotion'}:
        data = png(tmp_path / 'cached.png').read_bytes()
        for frame in (600, 601):
            cache.write(f'{frame + (1000 if mode == "cached" else 0):064x}', data)
        monkeypatch.setattr(frames, 'grab_frames', lambda *a: pytest.fail('cache must avoid capture'))
    class Captured(Exception):
        pass
    def launch(argv, **kwargs):
        fd = int(argv[argv.index('--renderer-command') + 1])
        assert fd in kwargs['pass_fds']
        client = host.install_host_remotion_client(os.dup(fd))
        try:
            provider.capture(cards, tmp_path / 'frames-out')
        finally:
            client.close()
        raise Captured
    monkeypatch.setattr(generic_host, 'spawn_task_scope', launch)
    attempt = tmp_path / 'attempt'
    attempt.mkdir()
    try:
        with pytest.raises(Captured):
            pack_host._run_command_definition(record, {}, attempt / 'outputs', attempt)
        assert calls == ['lease'] * expected
        assert readiness == ['validation'] * expected
    finally:
        provider.close()
        manager.close()


def test_deferred_channel_forwards_to_original_host_owner(tmp_path, monkeypatch):
    from contextvars import ContextVar

    from tests.core.execution.test_remotion_host_session import fake_native, request
    selection = ContextVar('admitted_selection', default=None)
    selection.set('host-selection')
    manager, _ = owner(tmp_path)
    env = environment(tmp_path)
    processes = fake_native(monkeypatch, manager)
    def acquire():
        assert selection.get() == 'host-selection'
        return manager.lease(env, attempt=tmp_path)
    channel = host.DeferredRemotionLease(acquire)
    client = host.install_host_remotion_client(os.dup(channel.inherited_fd()))
    channel.launched()
    frame = request(env, tmp_path)
    try:
        refused = client.request(frame['identity'], frame['request'], host._read)
        assert refused['ok'] is False
        assert not manager._leases and not processes
        client.prepare()
        first = client.request(frame['identity'], frame['request'], host._read)
        client.prepare()
        second = client.request(frame['identity'], frame['request'], host._read)
        assert first == second and first['ok'] is True
        assert len(processes) == 1
    finally:
        client.close()
        channel.close()
        manager.close()
    assert not manager._leases
    assert processes[0].waited


def test_preparation_failure_reaches_worker_and_closes_channel(tmp_path):
    def fail():
        raise ValueError('admitted source changed')
    channel = host.DeferredRemotionLease(fail)
    client = host.install_host_remotion_client(os.dup(channel.inherited_fd()))
    channel.launched()
    try:
        with pytest.raises(RuntimeError, match='admitted source changed'):
            client.prepare()
    finally:
        client.close()
        channel.close()
    assert not channel.thread.is_alive()

@pytest.mark.parametrize('mode', ['ffmpeg', 'miss', 'failure'])
def test_visualize_defers_worker_readiness_until_first_miss(tmp_path, monkeypatch, mode):
    from astrid.core.execution import generic_host
    from astrid.core.rendering import remotion_runtime
    from tests.test_generic_host import _write_manifest

    _write_manifest(tmp_path / 'pack', capability_id='rendering.timeline_visualize')
    pack_host = generic_host.GenericPackHost(pack_roots=[tmp_path / 'pack'])
    record = pack_host.discover()[0]
    monkeypatch.setenv('ASTRID_REMOTION_VALIDATION_ROLE', 'host')
    monkeypatch.setenv('ASTRID_REMOTION_PROJECT_DIR', str(tmp_path))
    monkeypatch.setattr(generic_host, '_record_may_render', lambda record: True)
    monkeypatch.setattr(remotion_runtime, 'ensure_remotion_validation', lambda: None)
    calls = []
    def validate(*args, **kwargs):
        calls.append('validation')
        if mode == 'failure':
            raise ValueError('readiness failed')
    monkeypatch.setattr(remotion_runtime, '_validated_runtime', validate)
    deferred = []
    env, secrets = pack_host._child_environment(record, tmp_path, deferred_readiness=deferred)
    assert calls == []
    def acquire():
        deferred[0]()
        calls.append('lease')
        class Lease:
            def close(self): pass
        return Lease()
    if mode != 'ffmpeg':
        channel = host.DeferredRemotionLease(acquire)
        client = host.install_host_remotion_client(os.dup(channel.inherited_fd()))
        channel.launched()
        try:
            if mode == 'failure':
                with pytest.raises(RuntimeError, match='readiness failed'):
                    client.prepare()
            else:
                client.prepare()
                client.prepare()
        finally:
            client.close()
            channel.close()
    assert calls == {'ffmpeg': [], 'miss': ['validation', 'lease'], 'failure': ['validation']}[mode]
    secrets.clear()
