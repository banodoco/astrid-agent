import json

import pytest

from scripts import journey_update_live as live
from tests.journey_update_fixtures import SERVED


@pytest.mark.parametrize('mutate', [False, True])
def test_live_install_uses_served_bytes_and_checks_installed_identity(tmp_path, monkeypatch, mutate):
    raw = json.dumps({'release': 31, 'agent': {'sha': SERVED['agent']},
                      'runtime': {'sha': SERVED['runtime']}, 'tools': {'uv': {'version': '1'}}}).encode()
    fetched = []
    def get(url):
        fetched.append(url)
        return json.dumps({'app': SERVED['app']}).encode() if url.endswith('build.json') else raw
    monkeypatch.setattr(live, '_get', get)
    def export(app, source, *, release, app_sha, observed_app):
        assert release == 31 and app_sha == observed_app == SERVED['app']
        source.mkdir()
        manifest = source / 'install-manifest.json'
        manifest.write_bytes(raw)
        return manifest, {'source': 'pinned'}
    monkeypatch.setattr(live, 'export_served', export)
    calls = []
    monkeypatch.setattr(live.journey, 'bootstrap', lambda *args: calls.append(args))
    version_root = tmp_path / 'version'
    version_root.mkdir()
    installed = json.loads(raw)
    if mutate:
        installed['tools']['uv']['version'] = '2'
    installed_raw = (json.dumps(installed, indent=2, sort_keys=True) + '\n').encode()
    assert installed_raw != raw
    (version_root / 'manifest.json').write_bytes(installed_raw)
    monkeypatch.setattr(live.journey, 'installation', lambda root, data: (version_root / 'version.json', data, {'root': str(version_root)}))
    monkeypatch.setattr(live.journey, 'wait_ready', lambda data: None)
    monkeypatch.setattr(live.journey, 'healthy', lambda data: {'runtime_instance_id': 'live', 'identity': {'release': 31}})
    evidence = tmp_path / 'evidence'
    args = dict(app=tmp_path / 'app', root=tmp_path / 'root', data=tmp_path / 'data',
                evidence=evidence, origin='https://astrid.haus', served_release=31, served_app_sha=SERVED['app'])
    if mutate:
        with pytest.raises(ValueError, match='serialized served'):
            live.install_served(**args)
        return
    result = live.install_served(**args)
    assert fetched == ['https://astrid.haus/build.json', 'https://astrid.haus/install-manifest.json']
    assert calls[0][2:4] == ('bash', 'install')
    assert result['installed']['app'] == SERVED['app']
    assert (evidence / 'served-manifest.json').read_bytes() == raw
    assert (evidence / 'installed-manifest.json').read_bytes() == installed_raw


def test_foreign_origin_is_rejected_before_network(tmp_path):
    with pytest.raises(ValueError, match='origin'):
        live.install_served(app=tmp_path, root=tmp_path, data=tmp_path,
                               evidence=tmp_path, origin='https://example.com', served_release=31, served_app_sha=SERVED['app'])


def test_wrong_served_build_stops_before_install(tmp_path, monkeypatch):
    monkeypatch.setattr(live, '_get', lambda url: b'{"app":"wrong"}' if url.endswith('build.json') else b'{}')
    monkeypatch.setattr(live.journey, 'bootstrap', lambda *args: pytest.fail('must not install'))
    with pytest.raises(ValueError, match='identity'):
        live.install_served(app=tmp_path, root=tmp_path, data=tmp_path,
                               evidence=tmp_path / 'evidence', origin='https://astrid.haus', served_release=31, served_app_sha=SERVED['app'])
    assert (tmp_path / 'evidence' / 'served-build.json').exists()


def test_fixture_receipt_uses_saved_runtime_revision(tmp_path, monkeypatch):
    version = {'root': str(tmp_path)}
    monkeypatch.setattr(live.journey, 'installation', lambda root, data: (None, data, version))
    observed = {'project': 'project', 'timeline': 'timeline', 'ids': {'timeline': 'id'},
                'read': {'head_revision_id': 'r1', 'head_content_digest': 'd1'}}
    monkeypatch.setattr(live, 'save_fixture', lambda *args: observed)
    result = live.fixture_served(root=tmp_path, data=tmp_path, evidence=tmp_path, media=tmp_path)
    assert result['revision'] == 'r1' and result['digest'] == 'd1'
    assert result['media'] == ['image', 'video', 'audio'] and result['read'] == observed['read']


def test_r10_served_origin_admits_verified_manifest_tuple(tmp_path, monkeypatch):
    import hashlib
    from pathlib import Path
    from scripts.journey_update_attempt import R10_APP_SHA, R10_AGENT_SHA, R10_RUNTIME_SHA, R10_MANIFEST_SHA256
    from scripts.journey_update_start import installed_manifest_bytes

    raw = (Path(__file__).parent / 'fixtures/release10-install-manifest.json').read_bytes()
    assert hashlib.sha256(raw).hexdigest() == R10_MANIFEST_SHA256
    assert json.loads(raw)['agent']['sha'] == R10_AGENT_SHA
    assert json.loads(raw)['runtime']['sha'] == R10_RUNTIME_SHA
    monkeypatch.setattr(live, '_get', lambda url: json.dumps({'app': R10_APP_SHA}).encode()
                        if url.endswith('build.json') else raw)
    def export(app, source, *, release, app_sha, observed_app):
        assert release == 10 and app_sha == observed_app == R10_APP_SHA
        source.mkdir()
        manifest = source / 'install-manifest.json'
        manifest.write_bytes(raw)
        return manifest, {'source': 'pinned-release-10'}
    monkeypatch.setattr(live, 'export_served', export)
    version_root = tmp_path / 'version'
    version_root.mkdir()
    installed_raw = installed_manifest_bytes(raw)
    (version_root / 'manifest.json').write_bytes(installed_raw)
    bootstrap_calls = []
    monkeypatch.setattr(live.journey, 'bootstrap', lambda *args: bootstrap_calls.append(args))
    monkeypatch.setattr(live.journey, 'installation',
                        lambda root, data: (version_root / 'version.json', data, {'root': str(version_root)}))
    monkeypatch.setattr(live.journey, 'wait_ready', lambda data: None)
    monkeypatch.setattr(live.journey, 'healthy', lambda data: {
        'runtime_instance_id': 'served-r10', 'identity': {'release': 10}})

    evidence = tmp_path / 'evidence'
    result = live.install_served(app=tmp_path / 'served-app', root=tmp_path / 'root', data=tmp_path / 'data',
                                 evidence=evidence, origin='https://astrid.haus', served_release=10,
                                 served_app_sha=R10_APP_SHA, agent=tmp_path / 'agent')

    assert result['installed'] == {'app': R10_APP_SHA, 'agent': R10_AGENT_SHA, 'runtime': R10_RUNTIME_SHA,
                                   'release': 10, 'manifest_sha256': R10_MANIFEST_SHA256}
    assert bootstrap_calls[0][2:4] == ('bash', 'install')
    assert bootstrap_calls[0][-1] == tmp_path / 'agent'
    assert (evidence / 'served-manifest.json').read_bytes() == raw
    assert (evidence / 'installed-manifest.json').read_bytes() == installed_raw
