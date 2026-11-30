import json

import pytest
from scripts.journey_update_seed import export_provider_seed


class Client:
    def __init__(self):
        self.head = {'head_revision_id': 'r1', 'head_publication_id': 'p1'}
        self.revision = {'revision_id': 'r1', 'project_id': 'project', 'timeline_id': 'timeline',
                         'payload': {'config': {'bundle': {'schema_version': 1}}, 'registry': {'assets': {}}}}
        self.reads = 0
        self.change_after = None

    def request(self, method, route, *, binary=False):
        if '/composition-revisions/' in route:
            return json.dumps(self.revision, indent=3).encode() if binary else self.revision
        self.reads += 1
        return {'head_revision_id': 'other', 'head_publication_id': 'p1'} if self.reads == self.change_after else self.head


def test_export_same_revision(tmp_path):
    client = Client()
    output = tmp_path / 'seed.json'
    result = export_provider_seed(client, 'project', 'timeline', output)
    assert result['revision_id'] == 'r1' and result['publication_id'] == 'p1'
    assert json.loads((tmp_path / 'revision.json').read_text()) == client.revision
    assert json.loads(output.read_text()) == {'config': client.revision['payload']['config'],
                                              'registry': {'assets': {}}, 'bundle': {'schema_version': 1}}


@pytest.mark.parametrize('mutation', ['head', 'revision', 'config', 'registry', 'assets', 'bundle', 'race'])
def test_export_rejects_missing_or_changed_authority(tmp_path, mutation):
    client = Client()
    if mutation == 'head': client.head['head_revision_id'] = None
    if mutation == 'revision': client.revision['revision_id'] = 'different'
    if mutation == 'config': client.revision['payload'].pop('config')
    if mutation == 'registry': client.revision['payload'].pop('registry')
    if mutation == 'assets': client.revision['payload']['registry'].pop('assets')
    if mutation == 'bundle': client.revision['payload']['config'].pop('bundle')
    if mutation == 'race': client.change_after = 3
    output = tmp_path / 'seed.json'
    output.write_text('stale')
    with pytest.raises(ValueError):
        export_provider_seed(client, 'project', 'timeline', output)
    assert not output.exists()


def test_failed_seed_preserves_actual_saved_revision(tmp_path):
    client = Client()
    client.revision['payload'] = {'config': {'clips': []}, 'registry': {}, 'clips': [], 'occurrences': []}
    with pytest.raises(ValueError, match='bundle-dropped-on-save'):
        export_provider_seed(client, 'project', 'timeline', tmp_path / 'seed.json')
    assert json.loads((tmp_path / 'revision.json').read_text()) == client.revision
    assert not (tmp_path / 'seed.json').exists()


def test_missing_bundle_has_explicit_failure_and_retains_revision(tmp_path):
    client = Client()
    del client.revision['payload']['config']['bundle']
    with pytest.raises(ValueError, match='bundle-dropped-on-save'):
        export_provider_seed(client, 'project', 'timeline', tmp_path / 'seed.json')
    assert json.loads((tmp_path / 'revision.json').read_text()) == client.revision


def test_revision_is_preserved_as_received_bytes(tmp_path):
    client = Client()
    export_provider_seed(client, 'project', 'timeline', tmp_path / 'seed.json')
    assert (tmp_path / 'revision.json').read_bytes() == json.dumps(client.revision, indent=3).encode()
