import json

import pytest
from scripts import journey_r16_fixture as fixture


def test_installed_fixture_saves_and_reads_all_media(tmp_path, monkeypatch):
    media = tmp_path / 'media'
    media.mkdir()
    for name in ('image.png', 'video.mkv', 'audio.wav'):
        (media / name).write_bytes(b'media')
    calls = []
    monkeypatch.setattr(fixture.journey, 'installed_cli', lambda *a, **k: json.dumps({'timeline_id': 't1'}))
    monkeypatch.setattr(fixture.journey, 'run', lambda argv, *a, **k: calls.append(argv) or '{"committed": true}')
    def read(data, project, timeline, ids):
        ids['project'] = 'p1'
        return {'head_revision_id': 'r1', 'head_content_digest': 'digest',
                'parent_clips': [{'clip_id': key} for key in ('image', 'video', 'audio')]}
    monkeypatch.setattr(fixture, 'runtime_read', read)
    result = fixture.save_fixture({'python': '/installed/python', 'env': {}}, tmp_path, tmp_path / 'evidence', media)
    assert result['ids'] == {'project': 'p1', 'timeline': 't1'}
    assert calls[0][:3] == ['/installed/python', '-I', '-c']
    assert calls[0][-3:] == [str(media / name) for name in ('image.png', 'video.mkv', 'audio.wav')]


def test_missing_media_fails_before_project_creation(tmp_path):
    with pytest.raises(ValueError):
        fixture.save_fixture({}, tmp_path, tmp_path / 'evidence', tmp_path)
