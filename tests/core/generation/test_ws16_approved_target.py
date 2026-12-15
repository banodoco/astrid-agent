from tests.core.generation.test_generate_align import DATA, fake, request_bytes, alignment, cli
import pytest

@pytest.mark.parametrize('change', [False, True], ids=['unchanged-control', 'target-changed-after-preview'])
def test_ws16_real_cli_approved_target_binding(fake, monkeypatch, tmp_path, capsys, change):
    """Use real Linux install lock and publisher; the approved target must survive lock acquisition."""
    from dataclasses import replace
    from astrid.core.generation.engine_platforms import platform_adapter

    alternate = replace(fake.target, root=tmp_path / 'other', models_root=tmp_path / 'other/models',
                        custom_nodes_root=tmp_path / 'other/runtime/ComfyUI/custom_nodes')
    observed = []
    def selected():
        observed.append(len(observed) + 1)
        return alternate if change and len(observed) >= 3 else fake.target
    monkeypatch.setattr(alignment, 'selected_target', selected)
    monkeypatch.setattr(alignment.ManagedAssetTarget, 'install_lock',
                        lambda self, *, deadline: platform_adapter('linux-x86_64-cu124').local_install_lock(str(self.root), deadline=deadline))
    real_transfer = alignment._transfer_selected
    requests = []
    def transfer(action, *, deadline, client, check, **kwargs):
        return real_transfer(action, deadline=deadline, client=request_bytes(requests), check=check, **kwargs)
    monkeypatch.setattr(alignment, '_transfer_selected', transfer)
    result = cli.main(['align', '--apply', '--consent', 'user_env', '--entry', 'fake', '--json'])
    captured = capsys.readouterr()
    approved_file = fake.target.models_root / fake.model.destination
    other_file = alternate.models_root / fake.model.destination
    if change:
        assert not requests and not approved_file.exists() and not other_file.exists(), (result, captured.out, captured.err, requests, other_file.exists())
        assert result != 0, 'changed selected target was accepted'
    else:
        assert result == 0, (captured.out, captured.err)
        assert len(requests) == 1 and approved_file.read_bytes() == DATA
        assert not other_file.exists()
