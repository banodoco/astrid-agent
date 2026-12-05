import hashlib
import json
import struct
import subprocess
import wave
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.packs.rendering.actions.timeline_visualize import filmstrip_execution as execution
from astrid.packs.rendering.actions.timeline_visualize.filmstrip_cards import plan_filmstrip
from astrid.packs.rendering.actions.timeline_visualize.filmstrip_options import filmstrip_options
from astrid.packs.rendering.actions.timeline_visualize.inspection_contract import project_input_window




@pytest.mark.parametrize('include_media', [False, True])
@pytest.mark.parametrize('show_inputs', [False])
def test_composed_capture_uses_remotion_for_requested_frames_without_video_frame_source(
    tmp_path, monkeypatch, include_media, show_inputs,
):
    from PIL import Image
    from astrid.packs.rendering.actions.timeline_visualize import composed_frame

    timeline_path = tmp_path / 'saved-timeline.json'
    assets_path = tmp_path / 'saved-assets.json'
    timeline_path.write_text('{}')
    assets_path.write_text('{"assets":{}}')
    materialized_root = tmp_path / 'materialized'
    materialized_root.mkdir()
    materialized_objects = {'sha256:' + 'b' * 64: str(materialized_root / 'asset')}
    providers = []

    class _FrameProvider:
        def __init__(self, snapshot, **kwargs):
            self.snapshot = snapshot
            self.kwargs = kwargs
            self.requested = []
            providers.append(self)

        def capture(self, cards, out_root, resolution):
            self.requested = [int(card['frame']) for card in cards]
            for card in cards:
                destination = Path(out_root) / str(card['image'])
                destination.parent.mkdir(parents=True, exist_ok=True)
                Image.new('RGB', (64, 36), '#224466').save(destination)
            return {
                'evidence_source': 'fresh_capture',
                'requested_frames': list(self.requested),
                'resolution': resolution,
            }

        def close(self, *, force=False):
            return None

    monkeypatch.setattr(composed_frame, 'RemotionFrameProvider', _FrameProvider)
    revision_id = 'saved-revision-7'
    capture_identity = 'sha256:' + 'c' * 64
    attached_video = tmp_path / 'matching-render.mp4'
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'color=blue:size=64x36:rate=24:duration=2', '-c:v', 'libx264',
                    '-y', str(attached_video)], check=True)
    attached_video_digest = 'sha256:' + hashlib.sha256(attached_video.read_bytes()).hexdigest()
    snapshot = {
        'project_slug': 'demo', 'timeline_id': 'main', 'timeline_name': 'Main',
        'render_run_id': f'composed-capture:main:{revision_id}',
        'video_digest': capture_identity, 'fps_rational': [24, 1],
        'duration_frames': 48, 'clips': [], 'tracks': [], 'scripts': [],
        'occurrences': [], 'registry': {'assets': {}},
        'metadata': {
            'selection': 'composed_frame_capture',
            'capture_authority': {'timeline_id': 'main', 'parent_revision_id': revision_id},
            'capture_identity': capture_identity,
        },
    }
    # A real canonical address in the snapshot makes the outer export, not
    # just build_filmstrip_pack's temporary receipt, the tested boundary.
    from astrid.sdk import timeline_intent as intent
    clip = {'id': 'visible-title', 'clipType': 'text-card', 'track': 'picture',
            'at': 0, 'hold': 2, 'text': {'content': 'Visible'}, 'opacity': 1}
    intent.set_cut(clip, 'c1')
    intent.set_layer(clip, 'title')
    snapshot['config'] = {
        'tracks': [{'id': 'picture', 'kind': 'visual'}], 'clips': [clip],
        'theme_overrides': {'visual': {'canvas': {'width': 64, 'height': 36, 'fps': 24}}},
    }
    snapshot['tracks'] = snapshot['config']['tracks']
    snapshot['clips'] = [{**clip, 'kind': 'visual', 'duration': 2,
                          'start_frame': 0, 'end_frame': 48}]
    authority = {
        'mode': 'filmstrip' if include_media else 'composed_capture',
        'capture_snapshot': snapshot, 'capture_identity': capture_identity,
        'include_media': include_media,
        **({'frame_source': 'composed_capture', 'video_digest': attached_video_digest,
            'video_object_id': attached_video_digest, 'render_run_id': 'matching-render'}
           if include_media else {}),
    }
    args = Namespace(
        filmstrip_authority=json.dumps(authority), project_slug='demo',
        range_value=None, out=tmp_path / 'output', include_media=include_media,
        timeline=timeline_path, assets_registry=assets_path,
        materialized_root=materialized_root, materialized_objects=materialized_objects,
        frame=7, show=['output', 'inputs'] if show_inputs else ['output'],
        **({'rendered_video': attached_video} if include_media else {}),
    )
    if not include_media:
        assert not hasattr(args, 'rendered_video')

    result = execution.execute_filmstrip(args)

    assert result['returncode'] == 0
    import zipfile
    # Verify the actual published ZIP bytes and its manifest-covered final
    # frame-index, after paired/output-only rewriting and atomic packaging.
    with zipfile.ZipFile(result['outputs']['filmstrip_bundle']) as archive:
        exported = archive.read('frame-index.json')
        final_index = json.loads(exported)
        manifest = json.loads(archive.read('manifest.json'))
        member = next(row for row in manifest['outputs'] if row['path'] == 'frame-index.json')
        assert member['bytes'] == len(exported)
        assert member['content_hash'] == 'sha256:' + hashlib.sha256(exported).hexdigest()
        assert len(final_index['cards']) == 1
        assert final_index['cards'][0]['frame'] == 7
        assert final_index['cards'][0]['addresses'] == ['c1.title']
        assert final_index['provenance']['frame_capture']['evidence_source'] == 'fresh_capture'
        assert archive.read('frames/frame-000000007.png').startswith(b'\x89PNG\r\n\x1a\n')
    assert providers[0].requested == [7]
    assert providers[0].snapshot['video_digest'] == capture_identity
    assert attached_video_digest not in json.dumps(providers[0].snapshot)
    assert providers[0].snapshot['metadata']['capture_authority']['parent_revision_id'] == revision_id
    assert providers[0].kwargs['timeline_path'] == timeline_path
    assert providers[0].kwargs['assets_path'] == assets_path
    assert providers[0].kwargs['materialized_objects'] == materialized_objects
    assert 'rendered_video' not in result['cas']
    if include_media:
        frame_index = json.loads((Path(result['outputs']['pack_root']) / 'frame-index.json').read_text())
        assert frame_index['media']['digest'] == attached_video_digest
        assert frame_index['media']['source_digest'] == attached_video_digest
        assert frame_index['media']['render_run_id'] == 'matching-render'
        assert frame_index['provenance']['render_run_id'] == f'composed-capture:main:{revision_id}'
        # Use the real producer and compact serializer's receipt through the
        # actual public facade and FastLane consumer, never a hand-built index.
        from astrid.sdk.client import AstridClient
        from astrid.sdk.remote import RemoteAstridClient
        from astrid.packs.rendering.actions.timeline_visualize import fast_lane
        from tests.sdk.test_native_timeline_facades import _NativeTransport
        import astrid.sdk.invocation as invocation
        remote = RemoteAstridClient(_NativeTransport())
        client = AstridClient(remote=remote)
        actual_media = Path(result['outputs']['pack_root']) / 'media/rendered-video.mp4'
        actual_index = Path(result['outputs']['pack_root']) / 'frame-index.json'
        calls = []
        def dispatch(capability_id, **kwargs):
            calls.append((capability_id, kwargs))
            return SimpleNamespace(ok=True, outputs={'media': str(actual_media), 'frame_index': str(actual_index)})
        monkeypatch.setattr(invocation, '_invoke_internal_result', dispatch)
        assert fast_lane._invoke_video(client, 'demo', 'main', 'matching-render', 7) == actual_media
        assert calls[0][1]['inputs']['render_run'] == 'matching-render'
        # ac6295d62 selects the actual video for an explicit render run.
        assert calls[0][1]['inputs']['composed_capture'] is False
        assert (Path(result['outputs']['pack_root']) / 'media/rendered-video.mp4').is_file()


@pytest.mark.ffmpeg
def test_explicit_render_fast_lane_receipt_uses_admitted_video(tmp_path, monkeypatch):
    """ac6295d62 routes explicit runs to their actual video and receipt."""
    from astrid.packs.rendering.actions.timeline_visualize import fast_lane
    from astrid.sdk.client import AstridClient
    from astrid.sdk.remote import RemoteAstridClient
    from astrid.sdk.timeline_filmstrip import prepare_filmstrip
    from tests.sdk.test_native_timeline_facades import _NativeTransport
    from tests.sdk.test_timeline_filmstrip import FakeClient, envelope
    import astrid.sdk.invocation as invocation

    video = tmp_path / 'render.mp4'
    subprocess.run(['ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i',
                    'color=blue:size=64x64:rate=24:duration=1', '-c:v', 'libx264',
                    '-y', str(video)], check=True)
    digest = 'sha256:' + hashlib.sha256(video.read_bytes()).hexdigest()
    runtime = FakeClient()
    runtime.get_task = lambda ref: {'state': 'succeeded', 'capability_id': 'rendering.render',
        'spec': {'spec': envelope()}, 'result': {'outputs': [{'name': 'video', 'digest': digest}]}}
    runtime.list_project_objects = lambda project, **kwargs: [[{'object_id': digest}], None]
    seen = []

    def dispatch(capability_id, **kwargs):
        inputs = kwargs['inputs']
        seen.append(inputs)
        authority = prepare_filmstrip({**inputs, 'timeline_slug': 'cut', 'timeline_ref': 'tl'}, project='p', client=runtime)
        assert authority['mode'] == 'filmstrip'
        assert authority['filmstrip_snapshot']['metadata']['selection'] == 'explicit_current_render'
        assert authority['video_digest'] == digest
        args = Namespace(filmstrip_authority=json.dumps(authority), project_slug='p',
                         rendered_video=video, range_value=None, out=tmp_path / 'actual',
                         include_media=True, frame=0, show=['output'])
        result = execution.execute_filmstrip(args)
        root = Path(result['outputs']['pack_root'])
        return SimpleNamespace(ok=True, outputs={'media': str(root / 'media/rendered-video.mp4'),
                                                  'frame_index': str(root / 'frame-index.json')})

    monkeypatch.setattr(invocation, '_invoke_internal_result', dispatch)
    client = AstridClient(remote=RemoteAstridClient(_NativeTransport()))
    actual = fast_lane._invoke_video(client, 'p', 'main', 'run', 0)
    assert seen[0]['render_run'] == 'run' and seen[0]['composed_capture'] is False
    assert actual.read_bytes() == video.read_bytes()
    receipt = json.loads((actual.parent.parent / 'frame-index.json').read_text())
    assert receipt['media']['render_run_id'] == 'run'
    assert receipt['media']['verified'] is True
    assert receipt['media']['digest'] == digest
    assert receipt['provenance']['render_run_id'] == 'run'


def test_bundle_publication_keeps_previous_complete_bundle_on_archive_failure(
    tmp_path, monkeypatch
):
    """A failed archive build cannot advertise a partial replacement."""
    source_root = tmp_path / 'filmstrip-view'
    source_root.mkdir()
    (source_root / 'manifest.json').write_text('{"complete":true}\n')
    destination = tmp_path / 'filmstrip-bundle.zip'
    destination.write_bytes(b'previous-complete-bundle')

    def fail_write(self, filename, arcname=None, compress_type=None):
        raise OSError('synthetic archive failure')

    monkeypatch.setattr(execution.zipfile.ZipFile, 'write', fail_write)
    with pytest.raises(OSError, match='synthetic archive failure'):
        execution._write_zip_atomic(destination, source_root)

    assert destination.read_bytes() == b'previous-complete-bundle'
    assert not list(tmp_path.glob('.filmstrip-bundle.zip.*.tmp'))


def test_managed_coverage_projects_actual_overview_source_pack():
    source = plan_filmstrip(
        {
            'fps_rational': [24, 1],
            'duration_frames': 48,
            'clips': [],
            'occurrences': [],
            'scripts': [],
            'metadata': {},
        },
        filmstrip_options({"sample": "interval"}),
    )

    managed = execution._filmstrip_managed_coverage(source)

    assert managed == {
        'sampling': {
            'mode': 'interval',
            'range': {'start': 0, 'end': 48},
            'step_frames_rational': {'numerator': 12, 'denominator': 1},
            'every': 0.5,
        },
    }


def test_managed_coverage_keeps_exact_frame_in_frozen_range(tmp_path):
    source = plan_filmstrip(
        {
            'fps_rational': [24, 1],
            'duration_frames': 48,
            'clips': [],
            'occurrences': [],
            'scripts': [],
            'metadata': {},
        },
        filmstrip_options({'frame': 7}),
    )

    managed = execution._filmstrip_managed_coverage(source)

    assert managed['sampling']['range'] == {'start': 7, 'end': 8}
    assert 'frame' not in managed['sampling']


def test_input_projection_filters_pinned_shot_alias_membership():
    projection = project_input_window(
        [
            {'id': 'clip-a', 'track': 'picture', 'asset': 'a', 'at': 0, 'hold': 2},
            {'id': 'clip-b', 'track': 'picture', 'asset': 'b', 'at': 2, 'hold': 2},
        ],
        start_frame=0, end_frame=120, fps=30,
        shot_id='shot-b',
        shot_groups=[
            {'shotId': 'shot-a', 'clipIds': ['clip-a'], 'name': 'Opening'},
            {'shotId': 'shot-b', 'clipIds': ['clip-b'], 'name': 'Middle'},
        ],
    )
    clips = projection['tracks'][0]['clips']
    assert [clip['clip_id'] for clip in clips] == ['clip-b']
    assert clips[0]['shot_id'] == 'shot-b'
    assert clips[0]['shot_name'] == 'Middle'






@pytest.mark.ffmpeg
def test_input_audio_visualizer_discovers_audio_embedded_in_verified_video(tmp_path):
    source = tmp_path / 'source.mp4'
    subprocess.run([
        'ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i',
        'color=blue:size=32x32:rate=4:duration=1', '-f', 'lavfi', '-i',
        'sine=frequency=440:sample_rate=8000:duration=1', '-c:v', 'libx264',
        '-c:a', 'aac', '-shortest', '-y', str(source),
    ], check=True)
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    projection = {
        'window': {'fps': [4, 1], 'start_frame': 0, 'end_frame': 4},
        'tracks': [{
            'track_id': 'picture',
            'clips': [{
                'clip_id': 'picture-source', 'asset_key': 'picture',
                'window': [0, 4], 'window_seconds': [[0, 1], [1, 1]],
                'source_time': [[0, 1], [1, 1]],
                'source_preview': {'status': 'verified', 'media_type': 'video/mp4'},
            }],
        }],
        'track_bands': [{'track_ids': ['picture'], 'label': 'pictures'}],
    }
    execution.attach_input_audio_waveforms(
        projection,
        integrity={'picture': {
            'state': 'verified_original', 'path': str(source),
            'observed_sha256': digest,
        }},
        out_root=tmp_path,
        count=16,
    )
    signifier = projection['tracks'][0]['clips'][0].get('audio_signifier')
    assert signifier is not None
    assert signifier['basis'] == 'source_audio_analysis'
    assert max(signifier['waveform']['amplitudes']) > 0.1


def test_alignment_uses_decoded_eof_and_marks_excess_tail_unmapped(monkeypatch, tmp_path):
    snapshot = {
        'fps_rational': [24, 1], 'duration_frames': 72,
        'clips': [
            {'id': 'authored', 'at': 0, 'duration': 3, 'start_frame': 0, 'end_frame': 72,
             'shot_id': 'unproven', 'shot_name': 'must not reach tail'},
        ],
        'occurrences': [{'occurrence_id': 'shot-occ', 'shot_id': 'shot',
                         'shot_name': 'Shot', 'start': 0, 'end': 3,
                         'start_frame': 0, 'end_frame': 72}],
        'scripts': [{'start': 0, 'end': 3, 'text': 'line'}],
        'metadata': {},
    }
    monkeypatch.setattr(execution, '_rendered_timing', lambda video, fps: (120, 5.0))

    execution._align_snapshot_to_render(snapshot, tmp_path / 'render.mp4')

    assert snapshot['duration_frames'] == 120
    assert snapshot['metadata']['duration_basis'] == 'rendered_video'
    assert snapshot['metadata']['rendered_duration_seconds'] == 5.0
    assert snapshot['metadata']['authored_duration_seconds'] == 3.0
    tail = snapshot['metadata']['rendered_tail']
    assert tail == snapshot['unmapped_regions'][0]
    assert tail['status'] == tail['mapping_status'] == 'unmapped'
    assert (tail['start_frame'], tail['end_frame']) == (72, 120)
    tail_clip = snapshot['clips'][-1]
    assert tail_clip['render_tail'] is True
    assert tail_clip['mapping_status'] == 'unmapped'
    assert tail_clip['end_frame'] == 120
    assert 'shot_id' not in tail_clip and 'shot_name' not in tail_clip
    assert snapshot['occurrences'][0]['end_frame'] == 72


def test_alignment_clamps_short_render_without_changing_identity(monkeypatch, tmp_path):
    snapshot = {'fps_rational': [24, 1], 'duration_frames': 120,
                'clips': [{'id': 'clip', 'at': 0, 'duration': 5,
                           'start_frame': 0, 'end_frame': 120}],
                'occurrences': [], 'scripts': [], 'metadata': {}}
    monkeypatch.setattr(execution, '_rendered_timing', lambda video, fps: (72, 3.0))

    execution._align_snapshot_to_render(snapshot, tmp_path / 'render.mp4')

    assert snapshot['duration_frames'] == 72
    assert snapshot['unmapped_regions'] == []
    assert snapshot['metadata']['rendered_tail'] is None
    assert snapshot['clips'][0]['end_frame'] == 72


def test_alignment_preserves_declared_authored_clock_when_snapshot_duration_is_rendered(
    monkeypatch, tmp_path
):
    snapshot = {
        'fps_rational': [30, 1], 'duration_frames': 9000,
        'clips': [{'id': 'clip', 'start_frame': 0, 'end_frame': 8910}],
        'occurrences': [], 'scripts': [],
        'metadata': {'authored_duration_frames': 8910},
    }
    monkeypatch.setattr(execution, '_rendered_timing', lambda video, fps: (9000, 300.0))

    execution._align_snapshot_to_render(snapshot, tmp_path / 'render.mp4')

    assert snapshot['duration_frames'] == 9000
    assert snapshot['metadata']['authored_duration_frames'] == 8910
    assert snapshot['metadata']['rendered_tail']['start_frame'] == 8910


def test_managed_execution_verifies_video_before_extracting(tmp_path, monkeypatch):
    video = tmp_path / 'video'
    video.write_bytes(b'actual video')
    snapshot = dict(project_slug='demo', timeline_id='main', render_run_id='run',
                    video_digest='sha256:' + hashlib.sha256(video.read_bytes()).hexdigest(),
                    fps_rational=[24, 1])
    authority = dict(mode='filmstrip', filmstrip_snapshot=snapshot,
                     video_digest=snapshot['video_digest'])
    args = Namespace(filmstrip_authority=json.dumps(authority), project_slug='demo',
                     rendered_video=video, range_value=None, out=tmp_path / 'output')
    called = []
    def build(**kwargs):
        called.append(kwargs)
        root = kwargs['out_root']
        root.mkdir(parents=True)
        (root / 'filmstrip-001.png').write_bytes(b'png')
        (root / 'filmstrip-001.svg').write_text('<svg/>')
        (root / 'filmstrip.md').write_text('# Filmstrip')
        (root / 'frame-index.json').write_text('{}')
        return {
            'frame_index': {
                'provenance': {'fps_rational': [24, 1]},
                'coverage': {'window_seconds': [0.0, 1.0]},
                'sampling': {
                    'mode': 'interval',
                    'density': {'mode': 'every_seconds', 'value': 0.5},
                    'step_frames_rational': [12, 1],
                },
                'cards': [
                    {
                        'frame': 0,
                        'time_seconds': 0.0,
                        'time_rational': [0, 1],
                        'sample_reasons': ['interval'],
                    },
                ],
            },
            'paths': {
                'png': [str(root / 'filmstrip-001.png')],
                'svg': [str(root / 'filmstrip-001.svg')],
                'markdown': str(root / 'filmstrip.md'),
                'json': str(root / 'frame-index.json'),
            },
        }
    monkeypatch.setattr(execution, 'build_filmstrip_pack', build)
    result = execution.execute_filmstrip(args)
    manifest = json.loads(open(result['manifest_path']).read())
    assert manifest['kind'] == 'timeline_filmstrip'
    assert [o['path'] for o in manifest['outputs'] if o['is_primary']] == ['filmstrip-001.png']
    assert 'filmstrip.html' not in {o['path'] for o in manifest['outputs']}
    host_manifest = json.loads((tmp_path / 'output' / 'manifest.json').read_text())
    assert host_manifest['kind'] == 'timeline_filmstrip_result'
    assert {entry['name'] for entry in host_manifest['outputs']} == {
        'filmstrip_manifest', 'filmstrip_bundle'
    }
    assert all('content_hash' in entry and 'bytes' in entry for entry in host_manifest['outputs'])
    bundle_entry = next(entry for entry in host_manifest['outputs'] if entry['name'] == 'filmstrip_bundle')
    manifest_entry = next(entry for entry in host_manifest['outputs'] if entry['name'] == 'filmstrip_manifest')
    assert bundle_entry['path'] == 'filmstrip-bundle.zip'
    assert bundle_entry['is_primary'] is True
    assert bundle_entry['durability'] == 'durable'
    assert manifest_entry['is_primary'] is False
    assert manifest_entry['durability'] == 'temporary'
    expected_coverage = {
        'sampling': {
            'mode': 'interval',
            'range': {'start': 0, 'end': 24},
            'step_frames_rational': {'numerator': 12, 'denominator': 1},
            'every': 0.5,
            'cards': [{
                'frame': 0,
                'time_seconds': 0.0,
                'time_rational': {'numerator': 0, 'denominator': 1},
                'sample_reasons': ['interval'],
            }],
        },
    }
    for entry in host_manifest['outputs']:
        assert entry['producer'] == {'capability_id': 'rendering.timeline_visualize', 'view': 'filmstrip'}
        assert entry['provenance'] == {
            'render_run_id': 'run', 'timeline_id': 'main',
            'video_digest': snapshot['video_digest'],
        }
        regeneration = entry['regeneration']
        assert regeneration['available'] is True
        assert regeneration['capability_id'] == 'rendering.timeline_visualize'
        assert regeneration['source_refs'] == [snapshot['video_digest']]
        assert regeneration['exact_inputs']['render_run_id'] == 'run'
        assert regeneration['exact_inputs']['timeline_id'] == 'main'
        assert regeneration['exact_inputs']['video_digest'] == snapshot['video_digest']
        assert regeneration['recipe_digest'].startswith('sha256:')
        assert entry['coverage'] == expected_coverage
    assert result['identity']['render'] == {
        'render_run_id': 'run', 'timeline_id': 'main',
        'video_digest': snapshot['video_digest'],
    }
    assert result['cas']['rendered_video'] == snapshot['video_digest']
    assert result['identity']['manifest']['content_hash'] == (
        'sha256:' + hashlib.sha256(Path(result['manifest_path']).read_bytes()).hexdigest()
    )
    assert result['entrypoints'] == {
        'manifest': 'filmstrip-view/manifest.json',
        'frame_index': 'filmstrip-view/frame-index.json',
        'png': 'filmstrip-view/filmstrip-001.png',
        'markdown': 'filmstrip-view/filmstrip.md',
        'bundle': 'filmstrip-bundle.zip',
    }
    assert not any(key in host_manifest for key in ('mutation', 'mutation_receipt', 'events'))
    assert called[0]['snapshot'] == snapshot
    video.write_bytes(b'changed')
    with pytest.raises(ValueError, match='digest'):
        execution.execute_filmstrip(args)
    assert len(called) == 1


def test_execution_requires_admitted_authority(tmp_path):
    with pytest.raises(ValueError, match='admission'):
        execution.execute_filmstrip(Namespace(filmstrip_authority=None))














def test_paired_navigation_describes_pages_and_drill_down():
    from astrid.packs.rendering.actions.timeline_visualize.filmstrip_cards import _navigation_usage

    navigation = _navigation_usage(
        {'project_slug': 'demo', 'timeline_id': 'main', 'render_run_id': 'run'},
        {'components': ['output', 'text', 'audio', 'inputs'], 'columns': 5, 'page_size': 50, 'page_size_explicit': False},
    )
    assert any('one row' in note for note in navigation['notes'])
    assert any('numbered PNG pages' in note for note in navigation['keyboard'])
    assert '--page-size' not in navigation['commands']['rerun_base']


@pytest.mark.ffmpeg
def test_execution_delivers_audio_sidecar_optional_media_and_reuses_cache(tmp_path, monkeypatch):
    video = tmp_path / 'video.mp4'
    subprocess.run([
        'ffmpeg', '-loglevel', 'error', '-f', 'lavfi', '-i', 'color=blue:size=64x64:rate=4:duration=1',
        '-f', 'lavfi', '-i', 'sine=frequency=440:sample_rate=8000:duration=1',
        '-c:v', 'libx264', '-c:a', 'aac', '-shortest', '-y', str(video)
    ], check=True)
    digest = 'sha256:' + hashlib.sha256(video.read_bytes()).hexdigest()
    snapshot = dict(project_slug='demo', timeline_id='main', timeline_name='Main', render_run_id='run',
                    video_digest=digest, fps_rational=[4, 1], duration_frames=4, clips=[], tracks=[], scripts=[])
    authority = dict(mode='filmstrip', filmstrip_snapshot=snapshot, video_digest=digest)
    calls = []
    original = execution.analyze_audio
    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)
    monkeypatch.setattr(execution, 'analyze_audio', counted)

    def args(out):
        return Namespace(filmstrip_authority=json.dumps(authority), project_slug='demo', rendered_video=video,
                         range_value=None, out=out, include_media=True, every=0.5)

    first = execution.execute_filmstrip(args(tmp_path / 'one'))
    second = execution.execute_filmstrip(args(tmp_path / 'two'))
    assert len(calls) == 1
    for result in (first, second):
        index = json.loads((Path(result['outputs']['pack_root']) / 'frame-index.json').read_text())
        assert index['schema'] == 'astrid.filmstrip.v2'
        assert 'audio' not in index
        assert index['audio_sidecar']['verified'] is True
        assert index['audio_sidecar']['digest'].startswith('sha256:')
        assert index['media']['source_digest'] == digest
        manifest = json.loads(open(result['manifest_path']).read())
        paths = {entry['path'] for entry in manifest['outputs']}
        assert 'audio-analysis.json' in paths and 'media/rendered-video.mp4' in paths
        host_manifest = json.loads((Path(result['run_root']) / 'manifest.json').read_text())
        assert any(entry['name'] == 'filmstrip_bundle' for entry in host_manifest['outputs'])


def test_filmstrip_preserves_session_primary_through_all_capture_cleanup_layers(tmp_path, monkeypatch, capsys):
    """Real session/protocol parser, worker, provider and outer export; fake host lease only.

    The renderer bridge supplies the same session argument projection without
    invoking compilation or Chrome. This is an error-lifetime proof, not pixels.
    """
    from astrid.packs.rendering.actions.timeline_visualize import composed_frame
    from astrid.packs.rendering.rendering.renderers.remotion import run as backend
    session = backend.PersistentRemotionFrameSession()
    sent = []
    class Channel:
        def __init__(self, reply):
            self.reply = reply
        def recv(self, _size):
            return self.reply
    class HostLease:
        """The inherited host renderer lease; the session's real parser reads each reply."""
        def request(self, identity, request, parser):
            assert identity == "same-owner"
            sent.append(request["type"])
            primary = request["type"] == "render"
            return parser(Channel(json.dumps({"ok": False, "error": "E1 original capture" if primary else "E2 original cleanup",
                "cleanup_uncertain": True,
                "error_details": {"name": "Error", "message": "E1 original capture" if primary else "E2 original cleanup",
                                  "stack": "PRIMARY_STACK" if primary else "CLEANUP_STACK"}}).encode() + b"\n"))
    monkeypatch.setattr("astrid.core.execution.remotion_host_session.host_remotion_client", lambda: HostLease())
    class Renderer:
        def __call__(self, frames, output_dir, resolution):
            session.render(project_dir=tmp_path, composition_id="Fixture", node_executable=tmp_path / "node",
                remotion_cli=tmp_path / "cli", props_path=tmp_path / "props", output_dir=output_dir,
                frames=frames, resolution=tuple(resolution) if resolution is not None else None, port=3333, environment={}, identity="same-owner")
            raise AssertionError("failed request returned success")
        def close(self, *, force=False): session.close(force=force)
    real_provider = composed_frame.RemotionFrameProvider
    providers = []
    def provider(snapshot, **kwargs):
        value = real_provider(snapshot, **kwargs, renderer=Renderer(),
            cache=composed_frame.FrameCaptureCache(tmp_path / "cache"))
        providers.append(value)
        return value
    monkeypatch.setattr(composed_frame, "RemotionFrameProvider", provider)
    snapshot = {'project_slug': 'demo', 'timeline_id': 'main', 'render_run_id': 'capture-main',
        'video_digest': 'sha256:' + 'c' * 64, 'fps_rational': [24, 1], 'duration_frames': 48,
        'clips': [], 'tracks': [], 'scripts': [], 'occurrences': [], 'registry': {'assets': {}},
        'metadata': {'capture_identity': 'sha256:' + 'c' * 64}}
    authority = {'mode': 'composed_capture', 'capture_snapshot': snapshot,
                 'capture_identity': snapshot['video_digest']}
    args = Namespace(filmstrip_authority=json.dumps(authority), project_slug='demo', range_value=None,
        out=tmp_path / 'out', timeline=tmp_path / 'timeline.json', assets_registry=tmp_path / 'assets.json',
        frame=7, show=['output'])
    with pytest.raises(RuntimeError, match='^E1 original capture$') as caught:
        execution.execute_filmstrip(args)
    assert caught.value.frame_owner_failure['error_details']['stack'] == 'PRIMARY_STACK'
    assert caught.value.__cause__ is not None
    assert 'cleanup' in str(caught.value.__cause__)
    assert sent.count('render') == 1 and sent.count('release') >= 1
    assert providers[0].worker._closed and not providers[0].worker.started
    assert not list(tmp_path.glob('astrid-frame-capture-*'))
    diagnostics = [json.loads(line) for line in capsys.readouterr().err.splitlines()]
    assert diagnostics[0]['error'] == 'E1 original capture'
    assert any(row['error'] == 'E2 original cleanup' for row in diagnostics)


def test_filmstrip_successful_capture_does_not_swallow_close_failure(tmp_path, monkeypatch):
    from PIL import Image
    from astrid.packs.rendering.actions.timeline_visualize import composed_frame
    cleanup = RuntimeError('successful capture cleanup remains uncertain')
    class Provider:
        def __init__(self, *_args, **_kwargs): pass
        def capture(self, cards, root, resolution):
            for card in cards:
                target = root / card['image']
                target.parent.mkdir(parents=True, exist_ok=True)
                Image.new('RGB', (32, 18), '#224466').save(target)
            return {'evidence_source': 'fresh_capture', 'requested_frames': [7], 'resolution': resolution}
        def close(self, *, force=False): raise cleanup
    monkeypatch.setattr(composed_frame, 'RemotionFrameProvider', Provider)
    snapshot = {'project_slug': 'demo', 'timeline_id': 'main', 'render_run_id': 'capture-main',
        'video_digest': 'sha256:' + 'c' * 64, 'fps_rational': [24, 1], 'duration_frames': 48,
        'clips': [], 'tracks': [], 'scripts': [], 'occurrences': [], 'registry': {'assets': {}},
        'metadata': {'capture_identity': 'sha256:' + 'c' * 64}}
    authority = {'mode': 'composed_capture', 'capture_snapshot': snapshot,
                 'capture_identity': snapshot['video_digest']}
    args = Namespace(filmstrip_authority=json.dumps(authority), project_slug='demo', range_value=None,
        out=tmp_path / 'out', timeline=tmp_path / 'timeline.json', assets_registry=tmp_path / 'assets.json',
        frame=7, show=['output'])
    with pytest.raises(RuntimeError) as caught:
        execution.execute_filmstrip(args)
    assert caught.value is cleanup


