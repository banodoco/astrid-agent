import json
import pytest
from scripts.journey_update_start import R15, admit_served_manifest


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


def test_candidate_requires_newer_release_and_exact_manifest():
    import hashlib
    from scripts.journey_update_start import admit_candidate
    manifest = {'release': 16, 'agent': {'sha': 'a' * 40}, 'runtime': {'sha': 'b' * 40}}
    raw = json.dumps(manifest).encode()
    candidate = {'app': 'c' * 40, 'agent': 'a' * 40, 'runtime': 'b' * 40,
                 'manifest_sha256': hashlib.sha256(raw).hexdigest()}
    admit_candidate(manifest, candidate, raw)
    for bad in ({**manifest, 'release': 15}, {**manifest, 'release': True},
                {**manifest, 'agent': {'sha': 'd' * 40}}, {**manifest, 'runtime': {}}):
        with pytest.raises(ValueError):
            admit_candidate(bad, candidate, raw)
    with pytest.raises(ValueError):
        admit_candidate(manifest, candidate, raw + b' ')
    with pytest.raises(ValueError, match='differs from hashed bytes'):
        admit_candidate({**manifest, 'other': 'different'}, candidate, raw)
    with pytest.raises(ValueError):
        admit_candidate(manifest, {**candidate, 'app': 'bad'}, raw)


def test_export_release15_binds_checkout_and_separate_served_identity(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts import journey_update_start as start
    app = tmp_path / 'app'
    app.mkdir()
    blobs = {'public/install-manifest.json': json.dumps(served()).encode(),
             'public/install': b'installer', 'public/install.ps1': b'windows'}
    def run(argv, **kwargs):
        if argv[-2:] == ['rev-parse', 'HEAD']:
            return SimpleNamespace(stdout=(R15['app'] + '\n').encode())
        return SimpleNamespace(stdout=blobs[argv[-1].split(':', 1)[1]])
    monkeypatch.setattr(start.subprocess, 'run', run)
    output = tmp_path / 'export'
    path, receipt = start.export_release15(app, output, served_app_sha=R15['app'])
    assert path.read_bytes() == blobs['public/install-manifest.json']
    assert (output / 'public/install').read_bytes() == blobs['public/install']
    assert set(receipt['bootstrap_sha256']) == {'install', 'install.ps1'}
    with pytest.raises(ValueError):
        start.export_release15(app, output, served_app_sha='0' * 40)
    monkeypatch.setattr(start.subprocess, 'run', lambda *a, **kw: SimpleNamespace(stdout=b'0' * 40))
    with pytest.raises(ValueError):
        start.export_release15(app, output, served_app_sha=R15['app'])
