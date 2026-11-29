import json
import pytest
from scripts.journey_r16_start import R15, admit_served_manifest


def served():
    return {'release': 15, 'agent': {'sha': R15['agent']}, 'runtime': {'sha': R15['runtime']}}


def test_admits_published_served_identity():
    result = admit_served_manifest(json.dumps(served()).encode(), served_app_sha=R15['app'])
    assert result['app'] == R15['app'] and len(result['manifest_sha256']) == 64


@pytest.mark.parametrize('name', ['app', 'agent', 'runtime', 'release'])
def test_rejects_wrong_or_missing_identity(name):
    data = served()
    app = R15['app']
    if name == 'app':
        app = ''
    else:
        data.pop(name)
    with pytest.raises(ValueError):
        admit_served_manifest(json.dumps(data).encode(), served_app_sha=app)


def test_rejects_invalid_manifest():
    with pytest.raises(ValueError):
        admit_served_manifest(b'{}', served_app_sha=R15['app'])
