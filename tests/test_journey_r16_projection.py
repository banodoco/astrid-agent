import hashlib
import json

import pytest

from scripts import journey_r16_projection as projection


@pytest.fixture
def snapshot(tmp_path):
    bundle = tmp_path / 'bundle'
    bundle.write_bytes(b'saved')
    data = {'format_version': 1, 'agent_sha': 'a' * 40, 'app_sha': 'b' * 40,
            'snapshot': 'before-update', 'source_bundle_sha256': hashlib.sha256(b'saved').hexdigest(),
            'projection': {'tracks': [{'clips': ['image', 'video', 'audio']}]}, 'excluded_fields': []}
    path = tmp_path / 'snapshot.json'
    path.write_text(json.dumps(data))
    return path, bundle, data


def load(path, bundle):
    return projection.load_snapshot(path, snapshot='before-update', agent_sha='a' * 40, app_sha='b' * 40, bundle=bundle)


def test_valid_snapshot_and_comparison(snapshot):
    path, bundle, _ = snapshot
    before = load(path, bundle)
    after = {**before, 'snapshot': 'after-rollback'}
    final = {**before, 'snapshot': 'after-re-update'}
    assert projection.compare([before, after, final])['ok']
    final = {**final, 'projection': {'tracks': [{'clips': ['image', 'audio', 'video']}]}}
    assert projection.compare([before, after, final])['differences']['after-re-update'] == ['$.tracks[0].clips[1]', '$.tracks[0].clips[2]']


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
        projection.compare([data])


def test_adapter_invokes_projection_stub(snapshot, tmp_path):
    import sys

    path, bundle, data = snapshot
    stub = tmp_path / 'stub.py'
    stub.write_text("import json,sys\nfrom pathlib import Path\na=sys.argv\nd=json.loads(Path(a[a.index('--bundle')+1]).with_name('snapshot.json').read_text())\nd['snapshot']=a[a.index('--snapshot')+1]\nPath(a[a.index('--out')+1]).write_text(json.dumps(d))\n")
    result = projection.project([sys.executable, str(stub)], snapshot='after-rollback', bundle=bundle,
                                agent_sha='a' * 40, app_sha='b' * 40, output=tmp_path / 'result.json')
    assert result['snapshot'] == 'after-rollback'


def test_adapter_requires_tool_and_does_not_accept_stale_output(snapshot, tmp_path):
    import sys

    _, bundle, _ = snapshot
    output = tmp_path / 'stale.json'
    output.write_text('{}')
    with pytest.raises(FileNotFoundError):
        projection.project([sys.executable, '-c', 'pass'], snapshot='before-update', bundle=bundle,
                           agent_sha='a' * 40, app_sha='b' * 40, output=output)
    with pytest.raises(ValueError):
        projection.project([], snapshot='before-update', bundle=bundle, agent_sha='a' * 40,
                           app_sha='b' * 40, output=output)
