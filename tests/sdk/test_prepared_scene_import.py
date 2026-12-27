import hashlib
import json

import pytest

from types import SimpleNamespace

from astrid.sdk.timeline.prepared_scene import import_prepared_scene, parse_prepared_scene
from astrid.packs.rendering.shared.live_scenes.package import validate_package


def prepared():
    html = '<html>café</html>'
    data = html.encode()
    return {'manifest': {'formatVersion': 1, 'entry': 'index.html', 'duration': 2, 'authoredFps': 30},
            'entry': {'digest': 'sha256:' + hashlib.sha256(data).hexdigest(), 'media_type': 'text/html',
                      'size': len(data), 'filename': 'index.html'}, 'assets': [], 'html': html}


def encode(value):
    return json.dumps(value, ensure_ascii=False).encode()


@pytest.mark.parametrize('mutation', [
    lambda p: p['manifest'].update(extra=1),
    lambda p: p['manifest'].update(entry='../index.html'),
    lambda p: p['manifest'].update(duration=True),
    lambda p: p['entry'].update(filename='wrong.html'),
    lambda p: p['entry'].update(media_type='application/html'),
    lambda p: p['entry'].update(size=1),
    lambda p: p['entry'].update(digest='sha256:' + '0' * 64),
    lambda p: p.update(assets=[{}]),
    lambda p: p.update(revision='bad'),
])
def test_rejects_invalid_prepared_scene(mutation):
    value = prepared()
    mutation(value)
    with pytest.raises(ValueError):
        parse_prepared_scene(encode(value))


def test_rejects_bad_utf8():
    with pytest.raises(ValueError, match='UTF-8'):
        parse_prepared_scene(b'\xff')


def test_import_round_trip(monkeypatch, tmp_path):
    objects = {}
    class Media:
        def import_bytes(self, *, data, filename, media_type, project):
            digest = 'sha256:' + hashlib.sha256(data).hexdigest()
            objects[digest] = data
            return SimpleNamespace(ok=True, data={'object_id': digest, 'digest': digest,
                                   'size': len(data), 'media_type': media_type})
        def read_bytes(self, object_id):
            return objects[object_id]
    client = SimpleNamespace(media=Media())
    class Timeline:
        session = SimpleNamespace(client=client, project_id='project', timeline_id='film')
        bundle = {'parent': {'config': {'tracks': []}, 'clips': []}}
        def _stage_command(self, command, *, label, capture=False):
            # The importer must stage captured commands; an uncaptured raw command is
            # rejected by the Runtime as "provider executed a different command".
            assert capture is True
            self.command(command, label=label)
        def command(self, command, *, label):
            row = command['args']['row']
            if command['op'] == 'track.create':
                self.bundle['parent']['config']['tracks'].append(row)
            else:
                self.bundle['parent']['clips'].append(row)
        def commit(self, fn, *, label):
            fn(self)
            return {'label': label}
    timeline = Timeline()
    monkeypatch.setattr('astrid.sdk.timeline.commit_session.open', lambda *args, **kwargs: timeline)
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(prepared()))
    result = import_prepared_scene('project', 'film', path, at=1.25, client=client)
    clip = timeline.bundle['parent']['clips'][0]
    assert clip['id'] == result['clip_id']
    assert timeline.bundle['parent']['config']['tracks'][0]['id'] == 'V1'
    assert {k: clip[k] for k in ('track', 'at', 'clipType', 'hold')} == {
        'track': 'V1', 'at': 1.25, 'clipType': 'haus.astrid.liveScene', 'hold': 2}
    scene = clip['app']['liveScene']
    validate_package(scene)
    assert client.media.read_bytes(scene['source']['objectId']) == scene['packageBody'].encode()
    assert client.media.read_bytes(json.loads(scene['packageBody'])['entry']['object_id']) == prepared()['html'].encode()
    again = import_prepared_scene('project', 'film', path, client=client)
    assert again['clip_id'] == 'live-scene-import-2'


def test_import_uses_timeline_commit_engine(connected, monkeypatch, tmp_path):
    from astrid.sdk.timeline import commit_session
    from astrid.sdk.contracts import DomainResult
    client, generated, outbox = connected
    from astrid.sdk.timeline.commit import bundle_from_document
    from tests.sdk.test_timeline_reader_roundtrip import _document_of
    generated.bundles['r0'] = bundle_from_document(_document_of({'config': {'output': {'fps': 30}, 'tracks': []}, 'clips': [], 'occurrences': []}, 'r0'))
    objects = {}
    class Media:
        def import_bytes(self, *, data, filename, media_type, project):
            digest = 'sha256:' + hashlib.sha256(data).hexdigest()
            objects[digest] = data
            return DomainResult.success({'object_id': digest, 'digest': digest,
                                         'size': len(data), 'media_type': media_type})
        def read_bytes(self, object_id):
            return objects[object_id]
    client.media = Media()
    real_open = commit_session.open
    monkeypatch.setattr(commit_session, 'open', lambda project, timeline, client: real_open(
        project, timeline, client=client, outbox_path=outbox))
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(prepared()))
    result = import_prepared_scene('project-slug', 'timeline-slug', path, client=client)
    assert result['clip_id'] == 'live-scene-import'
    assert len(generated.accepted) == 1
    payload = next(iter(generated.accepted.values()))[1]['data']['canonical_document']['parent_revision']['payload']
    clip = next(row for row in payload['clips'] if row['id'] == result['clip_id'])
    validate_package(clip['app']['liveScene'])


from tests.sdk.test_timeline_sync import connected


@pytest.mark.integration
@pytest.mark.parametrize('with_media', [False, True])
def test_import_on_runtime_created_timeline(real_runtime, monkeypatch, tmp_path, with_media):
    from PIL import Image
    from astrid.sdk import AstridClient
    from astrid.sdk.timeline import Timeline, commit_session
    from tests.helpers.runtime import use_runtime

    use_runtime()
    daemon = real_runtime(authoring_profile='astrid')
    project = daemon.service.create_project({'slug': 'scene-import', 'name': 'Scene import'})['id']
    with AstridClient.open(endpoint=daemon.endpoint, credential=daemon.credential_path,
                           realm_id=daemon.service.realm['id'], actor_id='owner',
                           client_name='scene-import-test', client_version='1',
                           protocol_version='workspace.v1') as client:
        created = client.timelines.create_empty(project=project, timeline_id='film',
                                                idempotency_key='create-film')
        assert created.ok, created.as_dict()
        if with_media:
            image = tmp_path / 'image.png'
            Image.new('RGB', (4, 4), 'red').save(image)
            timeline = Timeline.open(project, 'film', client=client, outbox_path=tmp_path / 'media-outbox.json')
            timeline.commit(lambda t: t.add(image, at=0, duration=2, id='existing'), label='Add media')
        real_open = commit_session.open
        monkeypatch.setattr(commit_session, 'open', lambda project, timeline, client: real_open(
            project, timeline, client=client, outbox_path=tmp_path / 'scene-outbox.json'))
        path = tmp_path / 'scene.json'
        path.write_bytes(encode(prepared()))
        result = import_prepared_scene(project, 'film', path, at=29.625, client=client)
        reopened = real_open(project, 'film', client=client, outbox_path=tmp_path / 'read-outbox.json')
        parent = reopened.bundle['parent']
        assert parent['clips'] == parent['config']['clips']
        rows = parent['clips']
        assert [row['id'] for row in rows] == (['existing'] if with_media else []) + [result['clip_id']]
        clip = rows[-1]
        assert clip['at'] == 29.625
        validate_package(clip['app']['liveScene'])


from tests.v10.test_timelines_create import runtime_create_case


@pytest.mark.integration
@pytest.mark.parametrize('with_media', [False, True])
def test_import_preserves_created_parent_mirrors(runtime_create_case, connected, monkeypatch, tmp_path, with_media):
    import copy
    from astrid.sdk.timeline import commit_session
    from astrid.sdk.timeline.commit import bundle_from_document, _digest
    from astrid.sdk.contracts import DomainResult

    case = runtime_create_case
    created = case.timelines.create_empty(project=case.project, timeline_id='film', idempotency_key='create')
    assert created.ok, created.as_dict()
    document = copy.deepcopy(created.data['canonical_document'])
    document['project_id'], document['timeline_id'] = 'p', 't'
    document['parent_revision']['revision_id'] = 'r0'
    payload = document['parent_revision']['payload']
    if with_media:
        clip = {'id': 'existing', 'clipType': 'media', 'track': 'V1', 'asset': 'image',
                'at': 0, 'hold': 2}
        payload['clips'].append(clip)
        payload['config']['clips'] = copy.deepcopy(payload['clips'])
        registry = {'assets': {'image': {'type': 'image', 'path': 'existing.png'}}}
        payload['registry'] = copy.deepcopy(registry)
        payload['config']['registry'] = copy.deepcopy(registry)
    assert payload['clips'] == payload['config']['clips']
    document['parent_revision']['content_digest'] = _digest(payload)
    client, generated, outbox = connected
    generated.bundles['r0'] = bundle_from_document(document)
    objects = {}
    class Media:
        def import_bytes(self, *, data, filename, media_type, project):
            digest = 'sha256:' + hashlib.sha256(data).hexdigest()
            objects[digest] = data
            return DomainResult.success({'object_id': digest, 'digest': digest,
                                         'size': len(data), 'media_type': media_type})
        def read_bytes(self, object_id):
            return objects[object_id]
    client.media = Media()
    real_open = commit_session.open
    monkeypatch.setattr(commit_session, 'open', lambda project, timeline, client: real_open(
        project, timeline, client=client, outbox_path=outbox))
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(prepared()))
    result = import_prepared_scene('project-slug', 'timeline-slug', path, at=29.625, client=client)
    body, response = next(iter(generated.accepted.values()))
    commands = json.loads(body)['commands']
    assert [cmd['op'] for cmd in commands] == ['clip.add']
    assert commands[0]['created'] == [f"parent/clip:{result['clip_id']}"]
    updated = response['data']['canonical_document']['parent_revision']['payload']
    assert updated['clips'] == updated['config']['clips']
    assert [row['id'] for row in updated['clips']] == (['existing'] if with_media else []) + [result['clip_id']]
    validate_package(updated['clips'][-1]['app']['liveScene'])


def _big_prepared(extra):
    html = '<html>' + 'x' * extra + '</html>'
    data = html.encode()
    value = prepared()
    value['html'] = html
    value['entry'].update(size=len(data), digest='sha256:' + hashlib.sha256(data).hexdigest())
    return value


def test_oversize_scene_fails_before_ingest_or_commit(monkeypatch, tmp_path):
    calls = []
    client = SimpleNamespace(media=SimpleNamespace(
        import_bytes=lambda **kw: calls.append(kw), read_bytes=lambda *a: calls.append(a)))
    monkeypatch.setattr('astrid.sdk.timeline.commit_session.open',
                        lambda *a, **kw: calls.append('open') or pytest.fail('opened'))
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(_big_prepared(1_400_000)))
    with pytest.raises(ValueError, match=r'too large.*1,048,576.*--minify'):
        import_prepared_scene('project', 'film', path, client=client)
    assert calls == []


def test_scene_under_the_commit_limit_passes_the_precheck():
    from astrid.sdk.timeline.prepared_scene import check_commit_size

    assert check_commit_size({'html': 'x' * 900_000}) > 900_000
    with pytest.raises(ValueError, match='too large'):
        check_commit_size({'html': 'é' * 600_000})  # escaped to \\u00e9 in the request


@pytest.mark.integration
def test_oversize_commit_is_a_definite_failure_and_leaves_the_timeline_usable(real_runtime, monkeypatch, tmp_path):
    from astrid.sdk import AstridClient
    from astrid.sdk.timeline import commit_session
    from astrid.sdk.timeline.sync import CommitTooLarge
    from tests.helpers.runtime import use_runtime

    use_runtime()
    daemon = real_runtime(authoring_profile='astrid')
    project = daemon.service.create_project({'slug': 'scene-import', 'name': 'Scene import'})['id']
    with AstridClient.open(endpoint=daemon.endpoint, credential=daemon.credential_path,
                           realm_id=daemon.service.realm['id'], actor_id='owner',
                           client_name='scene-import-test', client_version='1',
                           protocol_version='workspace.v1') as client:
        client.timelines.create_empty(project=project, timeline_id='film', idempotency_key='create-film')
        outbox = tmp_path / 'scene-outbox.json'
        real_open = commit_session.open
        monkeypatch.setattr(commit_session, 'open', lambda project, timeline, client: real_open(
            project, timeline, client=client, outbox_path=outbox))
        path = tmp_path / 'scene.json'
        path.write_bytes(encode(_big_prepared(1_400_000)))
        # Bypass the early check to exercise Runtime's own 413 and the client mapping.
        monkeypatch.setattr('astrid.sdk.timeline.prepared_scene.check_commit_size', lambda *a, **kw: 0)
        with pytest.raises(CommitTooLarge) as error:
            import_prepared_scene(project, 'film', path, client=client)
        assert error.value.limit == 1048576 and error.value.outcome == 'not_applied'
        state = json.loads(outbox.read_bytes())
        assert state['flight'] is None and state['pending'] == [] and outbox.stat().st_size < 10_000
        # Nothing is left to be re-sent by the next commit on this timeline.
        assert real_open(project, 'film', client=client, outbox_path=outbox).session.outbox.read()['flight'] is None


def _fake_world_timeline(monkeypatch, commit):
    objects = {}
    class Media:
        def import_bytes(self, *, data, filename, media_type, project):
            digest = 'sha256:' + hashlib.sha256(data).hexdigest()
            objects[digest] = data
            return SimpleNamespace(ok=True, data={'object_id': digest, 'digest': digest,
                                   'size': len(data), 'media_type': media_type})
        def read_bytes(self, object_id):
            return objects[object_id]
    client = SimpleNamespace(media=Media())
    class Timeline:
        session = SimpleNamespace(client=client, project_id='project', timeline_id='film')
        bundle = {'parent': {'config': {'tracks': []}, 'clips': []}}
        def _stage_command(self, command, *, label, capture=False):
            row = command['args']['row']
            key = 'tracks' if command['op'] == 'track.create' else 'clips'
            (self.bundle['parent']['config'] if key == 'tracks' else self.bundle['parent'])[key].append(row)
        def commit(self, fn, *, label):
            fn(self)
            return commit()
    monkeypatch.setattr('astrid.sdk.timeline.commit_session.open', lambda *a, **k: Timeline())
    return client


def _big_receipt():
    # The real receipt repeats the inline world html several times over (> 4 MiB).
    blob = 'x' * (700 * 1024)
    return {'receipt_id': 'rcpt-1', 'command_kind': 'timeline.commit', 'idempotency_key': 'k1',
            'result': {'status': 'accepted', 'accepted_revision_id': 'rev-2', 'accepted_publication_id': 'rcpt-1',
                       'documents': [blob] * 8}, 'commands': [blob] * 2}


def _parsed(path, client, **extra):
    fields = dict(project='project', timeline='film', path=path, at=0, track='V1', clip_id=None,
                  from_s=None, to_s=None, client=client, json=True)
    fields.update(extra)
    return SimpleNamespace(**fields)


def test_import_returns_small_summary_not_full_receipt(monkeypatch, tmp_path):
    client = _fake_world_timeline(monkeypatch, _big_receipt)
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(prepared()))
    result = import_prepared_scene('project', 'film', path, at=2, client=client)
    assert len(json.dumps(result)) < 4096
    assert {k: result[k] for k in ('project_id', 'timeline_id', 'clip_id', 'track', 'at', 'hold')} == {
        'project_id': 'project', 'timeline_id': 'film', 'clip_id': 'live-scene-import',
        'track': 'V1', 'at': 2, 'hold': 2}
    assert result['commit']['receipt_id'] == 'rcpt-1'
    assert result['commit']['accepted_revision_id'] == 'rev-2'
    assert result['commit']['status'] == 'accepted'


def test_cli_reports_committed_world_as_ok_despite_huge_receipt(monkeypatch, tmp_path, capsys):
    from astrid.packs.timeline.cli import _cmd_import_scene
    client = _fake_world_timeline(monkeypatch, _big_receipt)
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(prepared()))
    assert _cmd_import_scene(_parsed(path, client)) == 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope['ok'] is True
    assert envelope['data']['clip_id'] == 'live-scene-import'


def test_cli_says_committed_when_printing_fails_after_commit(monkeypatch, tmp_path, capsys):
    from astrid.packs.timeline import cli
    client = _fake_world_timeline(monkeypatch, _big_receipt)
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(prepared()))
    def boom(*a, **k):
        raise ValueError('canonical JSON exceeds 4194304 bytes')
    monkeypatch.setattr(cli, 'print_result', boom)
    cli._cmd_import_scene(_parsed(path, client))
    err = capsys.readouterr().err
    assert 'live-scene-import' in err and 'WAS committed' in err


def test_cli_reports_refused_import_as_failed(monkeypatch, tmp_path, capsys):
    from astrid.packs.timeline.cli import _cmd_import_scene
    def refuse():
        raise ValueError('Prepared scene placement ID collision: x')
    client = _fake_world_timeline(monkeypatch, refuse)
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(prepared()))
    assert _cmd_import_scene(_parsed(path, client)) != 0
    envelope = json.loads(capsys.readouterr().out)
    assert envelope['ok'] is False
    assert envelope['error']['code'] == 'validation_error'


def test_cli_clip_id_reaches_import_and_help_lists_it(monkeypatch, tmp_path, capsys):
    from astrid.packs.timeline import cli as timeline_cli
    import astrid.sdk.timeline as sdk_timeline

    seen = {}
    def fake_import(project, timeline, path, **kwargs):
        seen.update(kwargs, project=project, timeline=timeline)
        return {'clip_id': kwargs['clip_id']}
    monkeypatch.setattr(sdk_timeline, 'import_prepared_scene', fake_import)
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(prepared()))
    parser = timeline_cli.build_parser(None)

    parsed = parser.parse_args(['import-scene', '--project', 'p1', '--timeline', 'film', str(path), '--clip-id', 'hero'])
    assert parsed.handler(parsed) == 0
    assert seen['clip_id'] == 'hero'
    assert (seen['project'], seen['timeline']) == ('p1', 'film')

    parsed = parser.parse_args(['import-scene', '--project', 'p1', str(path)])
    assert parsed.handler(parsed) == 0
    assert seen['clip_id'] is None

    with pytest.raises(SystemExit) as excinfo:
        parser.parse_args(['import-scene', '--help'])
    assert excinfo.value.code == 0
    assert '--clip-id' in capsys.readouterr().out


def test_cli_reports_clip_id_collision_cleanly(monkeypatch, tmp_path, capsys):
    from astrid.packs.timeline import cli as timeline_cli
    import astrid.sdk.timeline as sdk_timeline

    def collide(*_args, **_kwargs):
        raise ValueError('Prepared scene placement ID collision: hero')
    monkeypatch.setattr(sdk_timeline, 'import_prepared_scene', collide)
    path = tmp_path / 'scene.json'
    path.write_bytes(encode(prepared()))
    parsed = timeline_cli.build_parser(None).parse_args(
        ['import-scene', '--project', 'p1', str(path), '--clip-id', 'hero', '--json'])
    assert parsed.handler(parsed) != 0
    assert 'ID collision: hero' in capsys.readouterr().out
