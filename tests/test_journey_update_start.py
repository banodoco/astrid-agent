import json
import pytest
from tests.journey_update_fixtures import SERVED
from scripts.journey_update_start import admit_served


def served():
    return {'release': 21, 'agent': {'sha': SERVED['agent']}, 'runtime': {'sha': SERVED['runtime']}}


def test_admits_published_served_identity():
    result = admit_served(json.dumps(served()).encode(), release=21, app=SERVED['app'], observed_app=SERVED['app'])
    assert result['app'] == SERVED['app'] and len(result['manifest_sha256']) == 64


@pytest.mark.parametrize('name', ['app', 'agent', 'runtime', 'release'])
def test_rejects_wrong_or_missing_identity(name):
    data = served()
    app = SERVED['app']
    if name == 'app':
        app = ''
    else:
        data.pop(name)
    with pytest.raises(ValueError):
        admit_served(json.dumps(data).encode(), release=21, app=SERVED['app'], observed_app=app)


def test_rejects_invalid_manifest():
    with pytest.raises(ValueError):
        admit_served(b'{}', release=21, app=SERVED['app'], observed_app=SERVED['app'])


def test_candidate_requires_newer_release_and_exact_manifest():
    import hashlib
    from scripts.journey_update_start import admit_candidate
    manifest = {'release': 22, 'agent': {'sha': 'a' * 40}, 'runtime': {'sha': 'b' * 40}}
    raw = json.dumps(manifest).encode()
    candidate = {'app': 'c' * 40, 'agent': 'a' * 40, 'runtime': 'b' * 40,
                 'manifest_sha256': hashlib.sha256(raw).hexdigest(), 'pinokio': 'd' * 40}
    admit_candidate(raw, candidate, served_release=21)
    for bad in ({**manifest, 'release': 21}, {**manifest, 'release': True},
                {**manifest, 'agent': {'sha': 'd' * 40}}, {**manifest, 'runtime': {}}):
        with pytest.raises(ValueError):
            admit_candidate(json.dumps(bad).encode(), {**candidate, 'manifest_sha256': hashlib.sha256(json.dumps(bad).encode()).hexdigest()}, served_release=21)
    with pytest.raises(ValueError):
        admit_candidate(raw + b' ', candidate, served_release=21)
    with pytest.raises(ValueError, match='hash mismatch'):
        admit_candidate(json.dumps({**manifest, 'other': 'different'}).encode(), candidate, served_release=21)
    with pytest.raises(ValueError):
        admit_candidate(raw, {**candidate, 'app': 'bad'}, served_release=21)


def test_export_served_binds_checkout_and_separate_served_identity(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from scripts import journey_update_start as start
    app = tmp_path / 'app'
    app.mkdir()
    blobs = {'public/install-manifest.json': json.dumps(served()).encode(),
             'public/install': b'installer', 'public/install.ps1': b'windows'}
    def run(argv, **kwargs):
        if argv[-2:] == ['rev-parse', 'HEAD']:
            return SimpleNamespace(stdout=(SERVED['app'] + '\n').encode())
        return SimpleNamespace(stdout=blobs[argv[-1].split(':', 1)[1]])
    monkeypatch.setattr(__import__("subprocess"), 'run', run)
    output = tmp_path / 'export'
    path, receipt = start.export_served(app, output, release=21, app_sha=SERVED['app'], observed_app=SERVED['app'])
    assert path.read_bytes() == blobs['public/install-manifest.json']
    assert (output / 'public/install').read_bytes() == blobs['public/install']
    assert set(receipt['bootstrap_sha256']) == {'install', 'install.ps1'}
    with pytest.raises(ValueError):
        start.export_served(app, output, release=21, app_sha=SERVED['app'], observed_app='0' * 40)
    monkeypatch.setattr(__import__("subprocess"), 'run', lambda *a, **kw: SimpleNamespace(stdout=b'0' * 40))
    with pytest.raises(ValueError):
        start.export_served(app, output, release=21, app_sha=SERVED['app'], observed_app=SERVED['app'])
