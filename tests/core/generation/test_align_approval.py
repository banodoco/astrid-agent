"""CLI consent must bind the actual writer under the approved target's lock."""
import json
from contextlib import contextmanager, nullcontext
from dataclasses import replace
import sys

import pytest

from astrid.core.generation import asset_alignment as alignment, cli, node_approvals, requirements_alignment
from astrid.core.generation.engine_platforms import platform_adapter
from tests.core.generation.test_generate_align import DATA, fake, request_bytes


@pytest.mark.parametrize('change', [
    'stable', 'root', 'models_root', 'interpreter', 'source', 'destination', 'bytes', 'sha256',
    'operation', 'digest', 'recipe', 'during_transfer',
])
def test_approved_cli_write(change, fake, monkeypatch, tmp_path, capsys):
    requests, locks, published = [], [], []
    active = False

    @contextmanager
    def lock(target, *, deadline):
        nonlocal active
        assert target == fake.target
        held = (platform_adapter('linux-x86_64-cu124').local_install_lock(str(target.root), deadline=deadline)
                if sys.platform == 'linux' else nullcontext())
        with held:
            locks.append(target.root)
            active = True
            try:
                yield
            finally:
                active = False

    def select():
        target = fake.target
        if change == 'models_root' and selections:
            target = replace(target, models_root=tmp_path / 'different')
        if active and change == 'root':
            target = replace(target, root=tmp_path / 'other')
        if active and change == 'interpreter':
            target = replace(target, python='/other/python')
        selections.append(target)
        return target

    selections = []
    mode = fake.manifests[0]['modes'][0]
    if change == 'recipe':
        mode['node_packs'] = [dict(name='pack', repository='https://example.invalid/pack',
                                   revision='b' * 40, pip_no_deps=['one==1'])]
        monkeypatch.setattr(alignment, '_pack_state', lambda *args: 'missing')

    def catalog(entry):
        changed = {'source': {'url': 'https://models.invalid/changed/fake'},
                   'destination': {'destination': 'diffusion_models/changed.safetensors'},
                   'bytes': {'bytes': len(DATA) + 1}, 'sha256': {'sha256': 'c' * 64}}
        if active and change in changed:
            mode['models'] = [replace(fake.model, **changed[change])]
        if active and change == 'recipe':
            mode['node_packs'][0]['pip_no_deps'] = ['one==2']
        return fake.manifests

    actions = alignment.selected_actions.cli_actions
    def current_actions(*args):
        rows = actions(*args)
        if active and change == 'operation':
            return (replace(rows[0], policy='observed_url'),)
        return rows

    if change == 'digest':
        apply = requirements_alignment.CommandPlanApply.apply
        def wrong_digest(self, plan, *, approved_digest, consent):
            return apply(self, plan, approved_digest='0' * 64, consent=consent)
        monkeypatch.setattr(requirements_alignment.CommandPlanApply, 'apply', wrong_digest)

    transfer = alignment.fetch_verified
    def local_fetch(*args, **kwargs):
        assert active
        kwargs['client'] = request_bytes(requests)
        result = transfer(*args, **kwargs)
        if change == 'during_transfer':
            mode['models'] = [replace(fake.model, url='https://models.invalid/changed/fake')]
        return result

    publish = alignment._rename_noreplace
    def checked_publish(staged, destination):
        assert active
        published.append(destination)
        return publish(staged, destination)

    monkeypatch.setattr(alignment.ManagedAssetTarget, 'install_lock', lock)
    monkeypatch.setattr(alignment, 'selected_target', select)
    monkeypatch.setattr(alignment, 'catalog_manifests', catalog)
    monkeypatch.setattr(alignment.selected_actions, 'cli_actions', current_actions)
    monkeypatch.setattr(alignment, 'fetch_verified', local_fetch)
    monkeypatch.setattr(alignment, '_rename_noreplace', checked_publish)
    monkeypatch.setattr(node_approvals, 'authorize_nodes', lambda *a, **k: pytest.fail('unexpected approval'))
    rc = cli.main(['align', '--entry', 'fake', '--apply', '--consent', 'user_env', '--json'])
    output = capsys.readouterr()
    assert not active
    if change == 'stable':
        path = fake.target.models_root / fake.model.destination
        assert rc == 0 and json.loads(output.out)['applied']
        assert published == [path] and path.read_bytes() == DATA
        assert locks == [fake.target.root] and len(requests) == 1
    else:
        assert rc == 1 and 'changed' in json.loads(output.err)['error']['message'].lower()
        assert len(requests) == (1 if change == 'during_transfer' else 0)
        assert not published and not list(tmp_path.rglob('*.safetensors'))
        assert not list(tmp_path.rglob('*.partial'))
