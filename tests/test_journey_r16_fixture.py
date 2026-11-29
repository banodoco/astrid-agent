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


def test_video_move_requires_new_revision_and_matching_position(tmp_path, monkeypatch):
    before = {'head_revision_id': 'r1', 'head_content_digest': 'd1'}
    after = {'head_revision_id': 'r2', 'head_content_digest': 'd2',
             'parent_clips': [{'clip_id': 'video', 'start': [2, 1]}]}
    state = [before, after]
    monkeypatch.setattr(fixture, 'runtime_read', lambda *args: state.pop(0))
    monkeypatch.setattr(fixture.journey, 'run', lambda *args, **kwargs: '{"committed": true}')
    seed = {'project': 'p', 'timeline': 't', 'ids': {}}
    assert fixture.move_video({'python': 'python', 'env': {}}, tmp_path, tmp_path, seed,
                              start_seconds=2, key='candidate-save') == after
    state[:] = [before, {**after, 'head_revision_id': 'r1'}]
    with pytest.raises(RuntimeError):
        fixture.move_video({'python': 'python', 'env': {}}, tmp_path, tmp_path, seed,
                           start_seconds=2, key='candidate-save')
    state[:] = [before, after]
    with pytest.raises(RuntimeError):
        fixture.move_video({'python': 'python', 'env': {}}, tmp_path, tmp_path, seed,
                           start_seconds=3, key='old-save')
