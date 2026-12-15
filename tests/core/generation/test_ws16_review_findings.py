"""Independent red controls for held R-WS16 findings; no production edits."""
import json
from types import SimpleNamespace

import pytest

from astrid.core.generation import asset_alignment as alignment, asset_gaps, cli
from tests.core.generation.test_generate_align import DATA, fake, request_bytes


def test_malformed_fetch_digest_refuses_before_any_plan(monkeypatch, capsys):
    calls = []
    plan = {'entry': 'z-image', 'mode': 't2i', 'target': 'http://127.0.0.1:8188',
            'files': [], 'plan_sha256': 'c' * 64}
    monkeypatch.setattr(asset_gaps, 'plan_attached_model_download',
                        lambda *a, **k: calls.append('plan') or plan)
    monkeypatch.setattr(asset_gaps, 'apply_attached_model_download',
                        lambda *a, **k: pytest.fail('malformed confirmation reached writer'))
    args = SimpleNamespace(entry='z-image', mode='t2i', comfy_url='http://127.0.0.1:8188',
                           apply='bad', json=True)
    assert asset_gaps.main(args) == 1
    error = json.loads(capsys.readouterr().err)['error']
    assert error['code'] == 'confirmation_required'
    assert calls == []


def test_previously_verified_file_disappearing_refuses_new_download(fake, monkeypatch, capsys):
    path = fake.target.models_root / fake.model.destination
    path.parent.mkdir(parents=True)
    path.write_bytes(DATA)
    displaced = path.with_suffix('.displaced')
    monkeypatch.setattr(alignment.ManagedAssetTarget, 'verify_installation',
                        lambda self, **kwargs: path.rename(displaced))
    transfer = alignment._transfer_selected
    calls = []
    def local_transfer(action, *, deadline, client, check, **kwargs):
        return transfer(action, deadline=deadline, client=request_bytes(calls), check=check, **kwargs)
    monkeypatch.setattr(alignment, '_transfer_selected', local_transfer)
    result = cli.main(['align', '--entry', 'fake', '--apply', '--consent', 'user_env', '--json'])
    output = capsys.readouterr()
    assert not calls and not path.exists(), (result, output.out, output.err, calls, path.exists())
    assert result != 0
    assert displaced.read_bytes() == DATA


def test_changed_stage_never_leaves_corrupt_final(fake, monkeypatch, capsys):
    fetch = alignment.fetch_verified
    requests = []
    def tamper(entry, path, **kwargs):
        kwargs['client'] = request_bytes(requests)
        resumed = fetch(entry, path, **kwargs)
        path.write_bytes(b'X' * len(DATA))
        return resumed
    monkeypatch.setattr(alignment, 'fetch_verified', tamper)
    result = cli.main(['align', '--entry', 'fake', '--apply', '--consent', 'user_env', '--json'])
    output = capsys.readouterr()
    final = fake.target.models_root / fake.model.destination
    assert result != 0
    assert not final.exists(), (output.out, output.err, final.read_bytes())
    assert not list(fake.target.models_root.rglob('*.partial'))


def test_align_real_writer_is_admitted_by_ws3_runner(fake, monkeypatch, capsys):
    """Red control: a successful legacy CLI write must enter the shared WS-3 authority."""
    from astrid.core.generation.requirements_resume import OperationRunner
    starts, transfers = [], []
    original_start = OperationRunner.start
    def observed_start(self, *args, **kwargs):
        starts.append((args, kwargs))
        return original_start(self, *args, **kwargs)
    monkeypatch.setattr(OperationRunner, 'start', observed_start)
    fetch = alignment.fetch_verified
    def local_fetch(*args, **kwargs):
        kwargs['client'] = request_bytes(transfers)
        return fetch(*args, **kwargs)
    monkeypatch.setattr(alignment, 'fetch_verified', local_fetch)
    rc = cli.main(['align', '--entry', 'fake', '--apply', '--consent', 'user_env', '--json'])
    output = capsys.readouterr()
    final = fake.target.models_root / fake.model.destination
    assert starts, (rc, transfers, final.exists(), output.out, output.err)
    assert rc == 0 and final.read_bytes() == DATA and len(transfers) == 1

from tests.core.generation.test_attached_model_download import comfy, models, file_server, _sources, _http


def test_fetch_real_writer_is_admitted_by_ws3_runner(comfy, models, file_server, monkeypatch, capsys):
    """Red control: the real attached writer must enter the same WS-3 authority."""
    from astrid.core.generation.requirements_resume import OperationRunner
    starts = []
    original_start = OperationRunner.start
    def observed_start(self, *args, **kwargs):
        starts.append((args, kwargs))
        return original_start(self, *args, **kwargs)
    monkeypatch.setattr(OperationRunner, 'start', observed_start)
    planner = asset_gaps.plan_attached_model_download
    writer = asset_gaps.apply_attached_model_download
    sources = _sources(file_server)
    plan = planner(comfy.client, 'z-image', 't2i', sources=sources)
    monkeypatch.setattr(asset_gaps, 'plan_attached_model_download',
                        lambda client, entry, mode, **kwargs: planner(client, entry, mode, sources=kwargs.get('sources', sources)))
    monkeypatch.setattr(asset_gaps, 'apply_attached_model_download',
                        lambda client, entry, mode, *, plan_sha256: writer(
                            client, entry, mode, plan_sha256=plan_sha256, sources=sources, http_client=_http()))
    args = SimpleNamespace(entry='z-image', mode='t2i', comfy_url='http://127.0.0.1:8188',
                           apply=plan['plan_sha256'], json=True)
    rc = asset_gaps.main(args)
    output = capsys.readouterr()
    files = list(models[0].rglob('*.safetensors'))
    assert starts, (rc, len(files), file_server.requested, output.out, output.err)
    assert rc == 0 and len(files) == 3
