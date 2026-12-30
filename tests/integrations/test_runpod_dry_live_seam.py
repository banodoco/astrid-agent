"""Compare controller preparation with the real runner of a shipped CPU job."""
from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import os
import subprocess
import tarfile
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.sdk.generation import GenerationFacade
from astrid.core.execution.machine_run import MachineJob
from astrid.core.generation.local_job import run_job
from astrid.packs.runpod import machine
from tests.core.generation.test_runpod_engine_selection import NoPodClient, live_machine  # noqa: F401
from tests.integrations.test_dry_run_equals_live_run import Recorder, _built, _graph
from tests.integrations.test_remote_machine_job_seam_cpu import FileTransport, LeaseOwner
from tests.core.generation.test_engine_custody import session  # noqa: F401
from tests.integrations._pinned_source import (  # noqa: F401
    pinned_comfy_source, pinned_managed_install,
)
from tests.integrations.test_runpod_slot_path_cpu import (
    H3_REQUEST, PROMPTS, SLOTS, SlotPod, _h3_built_classes, _slot_classes, _video_source,
    pinned_h3_managed_install,  # noqa: F401
)
from tests.integrations.test_dry_run_equals_live_run import H3_CLASSES

pytestmark = pytest.mark.integration



class CaptureClient(NoPodClient):
    def __init__(self):
        super().__init__()
        self.members = {}

    @property
    def media(self):
        def import_file(*, project, path):
            assert project == 'demo'
            data = path.read_bytes()
            digest = 'sha256:' + hashlib.sha256(data).hexdigest()
            self.members[digest] = (path.name, data)
            return SimpleNamespace(ok=True, data={'object_id': digest, 'filename': path.name})

        def show(project, digest):
            if project != 'demo' or digest not in self.members:
                return SimpleNamespace(ok=False, data=None, error=SimpleNamespace(
                    code='not_found', message='media not found in project'))
            filename, data = self.members[digest]
            return SimpleNamespace(ok=True, data={
                'digest': digest, 'filename': filename, 'size': len(data),
                'media_type': mimetypes.guess_type(filename)[0] or 'application/octet-stream'})

        def open_media(project, digest, *, materialize, cache_root, preview_bytes, max_bytes):
            result = show(project, digest)
            if not result.ok:
                return result
            filename, data = self.members[digest]
            assert materialize and preview_bytes == 0 and len(data) <= max_bytes
            assert digest == 'sha256:' + hashlib.sha256(data).hexdigest()
            path = Path(cache_root) / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            return SimpleNamespace(ok=True, data={'local_path': str(path)})

        return SimpleNamespace(import_file=import_file, show=show, open=open_media)


def _spy_host_align(monkeypatch):
    from astrid.core.generation import entries

    observed = []
    # cause be0027945; ruling: machines 11:35 Sat
    cls = type(entries.engine_table()['comfyui'])
    align = cls.align
    def spy(self, manifest, mode, **kwargs):
        observed.append((dict(manifest), mode, kwargs.get('workflow')))
        return align(self, manifest, mode, **kwargs)
    monkeypatch.setattr(cls, 'align', spy)
    return observed


@pytest.mark.parametrize('cell', [*SLOTS, ('video', 'h3')], ids=lambda cell: '/'.join(cell))
# Slow on purpose: the video/h3 case measured about 165 s on hosted Lanes; the suite default is 120 s.
@pytest.mark.timeout(300)
def test_runpod_dry_live_shipped_t2i(cell, tmp_path, monkeypatch, live_machine, request):  # noqa: F811
    # H3 needs the real canonical custom-node source inventory; other cells
    # retain the generic pinned CPU installation.
    pinned_managed_install = request.getfixturevalue(
        'pinned_h3_managed_install' if cell == ('video', 'h3') else 'pinned_managed_install')
    recorder = Recorder(monkeypatch)
    client = CaptureClient()
    facade = GenerationFacade()
    modality, mode = cell
    h3 = cell == ('video', 'h3')
    transcribe = cell == ('audio', 'transcribe')
    align = 'align' if transcribe else 'trust'
    extra_classes = set()
    values = dict(PROMPTS.get(cell, {}))
    if cell == ('image', 'edit'):
        from PIL import Image
        source = tmp_path / 'source.png'
        Image.new('RGB', (64, 64), (200, 30, 30)).save(source)
        values['image'] = str(source)
    if cell == ('audio', 'sfx'):
        values['video_ref'] = str(_video_source(tmp_path / 'source.mp4', '256x144'))
    if transcribe:
        source = tmp_path / 'source.wav'
        with wave.open(str(source), 'wb') as audio:
            audio.setnchannels(1)
            audio.setsampwidth(2)
            audio.setframerate(16000)
            audio.writeframes(b'\0\0' * 16000)
        values['audio_ref'] = str(source)
    if h3:
        from vibecomfy.registry import pack_resolver

        registry_cache = tmp_path / 'vibecomfy-registry-cache'
        monkeypatch.setenv('VIBECOMFY_REGISTRY_CACHE', str(registry_cache))
        monkeypatch.setattr(pack_resolver, 'DEFAULT_CACHE_ROOT', registry_cache)
        source = tmp_path / 'source.mp4'
        subprocess.run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'lavfi', '-i',
                        'color=c=blue:s=1024x576:r=24', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=3',
                        '-frames:v', '57', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest',
                        str(source)], check=True, timeout=120)
        # The request's handle must name the actual generated bytes in this project.
        source_digest = client.media.import_file(project='demo', path=source).data['object_id']
        h3_request = json.loads(H3_REQUEST.read_text())
        h3_request['media'][0]['asset']['id'] = source_digest
        h3_request_path = tmp_path / H3_REQUEST.name
        h3_request_path.write_text(json.dumps(h3_request))
        assets = tmp_path / 'assets.json'
        assets.write_text(json.dumps({source_digest: str(source), 'source': str(source)}))
        values = dict(entry='h3', request=str(h3_request_path), asset_map=str(assets))
        extra_classes = set(json.loads(H3_CLASSES.read_text())) | _h3_built_classes(
            h3_request_path, json.loads(assets.read_text()), tmp_path, registry_cache)
    else:
        values['mode'] = mode
    method = {'image': facade.image, 'audio': facade.audio, 'video': facade.video}[modality]
    args = dict(placement='runpod', align=align, client=client, project='demo', **values)
    dry = method(**args, dry_run=True)
    dry_graph, dry_bindings, workflow = _built(recorder.take())
    if h3:
        # Freeze the independent dry preparation identity before live publication.
        conform = dry['entry']['build_plan']['source_conform']
        original_bytes = source.read_bytes()
        assert source_digest == 'sha256:' + hashlib.sha256(original_bytes).hexdigest()
        assert client.members[source_digest][1] == original_bytes
        assert conform['source']['sha256'] == source_digest.removeprefix('sha256:')
        assert conform['source']['range_seconds'] == h3_request['media'][0]['range'] == ['0', '19/8']
        prepared_sha256 = conform['output']['sha256']
        prepared_digest = 'sha256:' + prepared_sha256
        assert prepared_digest != source_digest and prepared_digest not in client.members
        expected_lineage = {
            'kind': 'h3_source_conform', 'sha256': prepared_digest,
            'source_sha256': source_digest,
            'source_range_seconds': list(conform['source']['range_seconds']),
            'fit': conform['output']['fit'],
        }
    seed = dry['entry']['bindings'].get('seed')
    if not h3 and seed is not None:
        args['seed'] = seed
    method(**args, wait=False)
    live_graph, live_bindings, _ = _built(recorder.take())
    assert dry_graph == live_graph and dry_bindings == live_bindings
    assert dry['status'] == 'ready'
    if transcribe:
        assert 'alignment' not in dry
    else:
        assert dry['alignment'] == {'mode': 'trust', 'verified': False}
    assert len(client.calls) == 1
    capability, call = client.calls[0]
    assert capability == 'vibecomfy.run'
    inputs = dict(call['inputs'])
    for name, value in list(inputs.items()):
        if isinstance(value, dict) and value.get('digest') in client.members:
            filename, data = client.members[value['digest']]
            path = tmp_path / 'materialized' / name / filename
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            inputs[name] = str(path)
    if h3:
        # CaptureClient stands in for admission, so reproduce the host's
        # retained execution context from the live controller's authority.
        from astrid.core.execution.build_commitment import _prepare_build_execution, retain_context

        retained = retain_context(call['idempotency_context'], task_id='task', attempt_id='attempt')
        assert retained is not None
        inputs = _prepare_build_execution(retained, inputs)
    transport, owner = FileTransport(), LeaseOwner()
    started = []
    def job_start(command, *, job_id):
        started.append(command)
        return {'id': job_id, 'dir': str(tmp_path / 'pod-agent' / job_id)}
    adapter = SimpleNamespace(placement=transport, lease_owner=owner)
    # cause 9e5a1963a; ruling: machines 11:35 Sat
    # The job's verified-input cache is scoped to its lease's operation (Plan 132 CT-10).
    lease = machine.MachineLease(SimpleNamespace(claim=owner.record, operation_id='0' * 32),
                                 SimpleNamespace(ops=SimpleNamespace(job_start=job_start)),
                                 SimpleNamespace(note=lambda *args, **kwargs: None, steps=[]), {}, False)
    monkeypatch.setattr(machine, 'RUNS_ROOT', str(tmp_path / 'pod' / 'runs'))
    scratch = tmp_path / 'controller'
    scratch.mkdir()
    job = MachineJob(entry=inputs['generation_intent']['metadata']['model'],
                     mode=inputs['generation_intent']['metadata']['mode'], policy=json.loads(inputs['placement_policy']),
                     inputs=inputs, invocation_id='task:attempt', task_id='task', attempt_id='attempt',
                     scratch=scratch, progress_path=scratch / 'progress.json', align=align)
    remote = machine.RunPodMachine(adapter).start(lease, job)
    # The job ships as one handoff archive; the product's own detached start command extracts it
    # on the pod (`tar -xf job-inputs.tar -C <run root> || exit 3`). Run that command's
    # handoff rows (its extraction, then removal of the archive) as the pod would, so
    # every file read below was produced by the product's command and not by this test.
    # Source: CT-11a a21fa799e3 (extraction moved into the existing detached start).
    assert len(started) == 1
    handoff = str(Path(remote.remote_root) / 'job-inputs.tar')
    job_path = Path(remote.remote_root) / 'job.json'
    assert not job_path.exists() and Path(handoff).is_file()
    uploaded = transport.uploads[handoff]
    rows = [row for row in started[0].splitlines() if row.startswith(('tar -xf ', 'rm -f '))]
    pod = subprocess.run(['bash', '-c', 'set -e\n' + '\n'.join(rows)], capture_output=True, text=True, timeout=60)
    assert pod.returncode == 0, pod.stderr
    assert job_path.is_file() and not Path(handoff).exists()
    with tarfile.open(fileobj=io.BytesIO(uploaded)) as handoff_archive:
        assert job_path.read_bytes() == handoff_archive.extractfile('job.json').read()
    shipped = json.loads(job_path.read_bytes())
    dry_values = json.loads(dry_bindings)
    media_bindings = {}
    if h3:
        assert 'managed_assets' in shipped['execution']
        assert shipped['execution']['build_execution_context'] == retained.for_role('vibecomfy_run:0')
        assert 'build_execution_context' not in shipped['inputs']
    if 'managed_assets' in shipped['execution']:
        from astrid.packs.vibecomfy.asset_manifest import read_archive
        archive = read_archive(shipped['execution']['managed_assets'])
        media_bindings = archive.bindings
        if h3:
            # This fixed request has one source and no other media bindings.
            assert [row['binding'] for row in archive.manifest['assets']] == ['source_video']
        for row in archive.manifest['assets']:
            dry_value = dry_values[row['binding']]
            if h3:
                assert Path(dry_value).name == dry_value
                assert archive.bindings['source_video'] == Path(row['member']).name
                assert row['sha256'] == prepared_sha256
                assert row['lineage'] == expected_lineage
                prepared_name, prepared_bytes = client.members[prepared_digest]
                member_bytes = archive.members[row['member']]
                descriptor = call['inputs']['source_video']
                assert descriptor == {'digest': prepared_digest, 'sha256': prepared_sha256,
                                      'bytes': len(prepared_bytes), 'filename': prepared_name}
                assert member_bytes == prepared_bytes
                assert len(member_bytes) == row['size'] == descriptor['bytes']
                assert hashlib.sha256(member_bytes).hexdigest() == hashlib.sha256(prepared_bytes).hexdigest() == prepared_sha256
                assert Path(shipped['execution']['source_video']).read_bytes() == prepared_bytes
                shipped_map = shipped['inputs']['asset_map']
                handoff = json.loads(Path(shipped_map['__astrid_h3_prepared__']).read_text())
                assert handoff['managed_source'] == descriptor and handoff['asset'] == source_digest
                assert handoff['conform']['source']['sha256'] == expected_lineage['source_sha256'].removeprefix('sha256:')
                assert handoff['conform']['source']['range_seconds'] == expected_lineage['source_range_seconds']
                assert handoff['conform']['output']['sha256'] == prepared_sha256
                assert handoff['conform']['output']['fit'] == expected_lineage['fit']
                assert Path(shipped_map[source_digest]).read_bytes() == prepared_bytes
            else:
                assert archive.members[row['member']] == Path(dry_value).read_bytes()
    assert shipped['bindings'] == {name: value for name, value in dry_values.items() if name not in media_bindings}

    from astrid.packs.vibecomfy import local_server_engine
    observed, runtime, namespaces = _spy_host_align(monkeypatch), [], []
    approve, bundle = local_server_engine._approve_live, local_server_engine.local_server_bundle
    def spy_approve(bundle, bindings, provider):
        runtime.append(dict(bindings))
        return approve(bundle, bindings, provider)
    def spy_bundle(*args, **kwargs):
        if kwargs.get('output_identity') is not None:
            namespaces.append(kwargs['output_identity'])
        return bundle(*args, **kwargs)
    monkeypatch.setattr(local_server_engine, '_approve_live', spy_approve)
    monkeypatch.setattr(local_server_engine, 'local_server_bundle', spy_bundle)
    if transcribe:
        # The selected Agent contribution is absent from the packaged slot lookup.
        extra_classes |= {node.class_type for node in workflow.runtime_nodes().values()}
    provider = SlotPod(tmp_path / 'claim.json', tmp_path / 'attempts', _slot_classes(cell) | extra_classes)
    from vibecomfy.model_assets import _referenced_model_values
    from tests.integrations._pinned_source import owned_cpu_peer, read_peer_events

    if transcribe:
        from tests.integrations._pinned_source import _sparse_model_inventory
        _sparse_model_inventory(
            provider, pinned_managed_install, monkeypatch,
            transcript_checkpoint=os.environ.get('ASTRID_TEST_TRANSCRIPT_CHECKPOINT'),
        )
    files = [value for ref in _referenced_model_values(workflow)
             for value in (ref['value'], ref['subdir'] + '/' + ref['value'])]
    root = pinned_managed_install[3]
    provider.comfy.h3_output = h3
    with owned_cpu_peer(provider, pinned_managed_install, monkeypatch, extra_files=files) as records:
        result = run_job(job.entry, job_path, Path(remote.remote_root) / 'out', mode=job.mode)
    read_peer_events(provider, records)
    assert (Path(remote.remote_root) / 'out' / result['managed_generation_result_path']).is_file()
    assert len(observed) == len(runtime) == len(namespaces) == 1
    assert observed[0][1] == align
    # Pin the managed layout independently of the product's path resolver.
    assert observed[0][0] == {**dry['entry']['requirements'],
                              'models_root': str(root / "runtime" / "ComfyUI" / "models")}
    from astrid.packs.vibecomfy.local_server_engine import run_scoped_overrides
    scoped = run_scoped_overrides(workflow, namespaces[0])
    for name, filename in media_bindings.items():
        assert str(runtime[0][name]).endswith(filename)
    for name, value in runtime[0].items():
        if str(getattr(scoped.inputs[name], 'media_semantics', '') or '').lower() not in {'image', 'mask', 'audio', 'video'}:
            assert shipped['bindings'].get(name, scoped.inputs[name].value) == value
    expected = json.loads(_graph(scoped, run_inputs=runtime[0]))['api']
    assert provider.comfy.prompts[-1]['prompt'] == expected
