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
    assert timeline.bundle['parent']['config']['tracks'] == [{'id': 'V1', 'kind': 'visual', 'label': 'V1'}]
    assert {k: clip[k] for k in ('track', 'at', 'clipType', 'from', 'to', 'speed')} == {
        'track': 'V1', 'at': 1.25, 'clipType': 'haus.astrid.liveScene', 'from': 0, 'to': 2, 'speed': 1}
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
