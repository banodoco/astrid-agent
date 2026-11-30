import hashlib
import json

import pytest

from scripts import journey_update_projection as projection


@pytest.fixture
def snapshot(tmp_path):
    bundle = tmp_path / 'bundle'
    bundle.write_text(json.dumps({'config': {}, 'registry': {'assets': {}}, 'bundle': {'a': 1}}))
    data = {'format_version': 1, 'agent_sha': 'a' * 40, 'app_sha': 'b' * 40,
            'snapshot': 'before-update', 'source_bundle_sha256': hashlib.sha256(b'{"a":1}').hexdigest(),
            'projection': {'tracks': [{'clips': ['image', 'video', 'audio']}]}, 'excluded_fields': []}
    path = tmp_path / 'snapshot.json'
    path.write_text(json.dumps(data))
    return path, bundle, data


def load(path, bundle):
    return projection.load_snapshot(path, snapshot='before-update', agent_sha='a' * 40, app_sha='b' * 40, seed=bundle)


def test_valid_snapshot_and_comparison(snapshot):
    path, bundle, _ = snapshot
    before = load(path, bundle)
    after = {**before, 'snapshot': 'after-rollback'}
    final = {**before, 'snapshot': 'after-re-update'}
    expected = {name: before['projection'] for name in projection.SNAPSHOTS}
    assert projection.compare([before, after, final], expected=expected, candidate_saved=before['projection'])['ok']
    final = {**final, 'projection': {'tracks': [{'clips': ['image', 'audio', 'video']}]}}
    assert projection.compare([before, after, final], expected=expected, candidate_saved=before['projection'])['differences']['after-re-update'] == ['$.tracks[0].clips[1]', '$.tracks[0].clips[2]']


@pytest.mark.parametrize('key,value', [('format_version', True), ('agent_sha', 'c' * 40), ('app_sha', 'c' * 40),
                                       ('source_bundle_sha256', '0' * 64), ('snapshot', 'after-rollback'),
                                       ('projection', {}), ('excluded_fields', [{'path': '$.x', 'reason': 'unknown'}])])
def test_reject_invalid_receipt(snapshot, key, value):
    path, bundle, data = snapshot
    data[key] = value
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load(path, bundle)


def test_missing_receipt_and_snapshots_fail(snapshot):
    path, bundle, data = snapshot
    path.unlink()
    with pytest.raises(FileNotFoundError):
        load(path, bundle)
    with pytest.raises(ValueError):
        projection.compare([data], expected={}, candidate_saved={})


def test_expected_edits_and_candidate_rollback_must_be_checked(snapshot):
    path, bundle, _ = snapshot
    before = load(path, bundle)
    changed = {'tracks': [{'clips': ['image', 'video', 'audio', 'edit']}]}
    after = {**before, 'snapshot': 'after-rollback', 'projection': changed}
    final = {**after, 'snapshot': 'after-re-update'}
    expected = {'before-update': before['projection'], 'after-rollback': changed, 'after-re-update': changed}
    assert projection.compare([before, after, final], expected=expected, candidate_saved=changed)['ok']
    assert not projection.compare([before, after, final], expected=expected, candidate_saved=before['projection'])['ok']
    with pytest.raises(ValueError):
        projection.compare([before, after, final], expected={}, candidate_saved=changed)


def test_adapter_invokes_projection_stub(snapshot, tmp_path):
    import sys

    path, bundle, data = snapshot
    stub = tmp_path / 'stub.py'
    stub.write_text("import json,sys\nfrom pathlib import Path\na=sys.argv\nd=json.loads(Path(a[1]).with_name('snapshot.json').read_text())\nd['snapshot']=a[2]\nprint(json.dumps(d))\n")
    result = projection.project([sys.executable, str(stub)], snapshot='after-rollback', seed=bundle,
                                agent_sha='a' * 40, app_sha='b' * 40, edited_clip_id='clip',
                                edited_start_seconds=4, output=tmp_path / 'result.json', app=tmp_path)
    assert result['snapshot'] == 'after-rollback'


def test_adapter_requires_tool_and_does_not_accept_stale_output(snapshot, tmp_path):
    import sys

    _, bundle, _ = snapshot
    output = tmp_path / 'stale.json'
    output.write_text('{}')
    with pytest.raises(ValueError):
        projection.project([sys.executable, '-c', 'pass'], snapshot='before-update', seed=bundle,
                           agent_sha='a' * 40, app_sha='b' * 40, edited_clip_id='clip', edited_start_seconds=4, output=output, app=tmp_path)
    with pytest.raises(ValueError):
        projection.project([], snapshot='before-update', seed=bundle, agent_sha='a' * 40,
                           app_sha='b' * 40, edited_clip_id='clip', edited_start_seconds=4, output=output, app=tmp_path)


def test_expected_move_changes_only_the_selected_clip_and_action():
    original = {'clips': [{'id': 'image', 'at': 0}, {'id': 'video', 'at': 1}],
                'rows': [{'id': 'picture', 'actions': [{'id': 'image', 'start': 0, 'end': 1},
                                                        {'id': 'video', 'start': 1, 'end': 2}]}]}
    moved = projection.expected_move(original, clip_id='video', old_start=1, new_start=2)
    assert moved['clips'][1]['at'] == 2
    assert moved['rows'][0]['actions'][1] == {'id': 'video', 'start': 2, 'end': 3}
    assert original['clips'][1]['at'] == 1
    assert projection.differences(original, moved) == ['$.clips[1].at', '$.rows[0].actions[1].end', '$.rows[0].actions[1].start']
    with pytest.raises(ValueError):
        projection.expected_move(original, clip_id='video', old_start=0, new_start=2)
    with pytest.raises(ValueError):
        projection.expected_move(original, clip_id='absent', old_start=1, new_start=2)
    with pytest.raises(ValueError):
        projection.expected_move(original, clip_id='video', old_start=1, new_start=float('nan'))
