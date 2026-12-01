"""F4 selected identity exercised through real align ingress; fake effects only."""
from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest

from astrid.core.generation import asset_alignment as alignment
from astrid.core.generation import selected_model_actions as actions
from astrid.core.generation.engine_contracts import IntegrityError
from tests.core.generation.test_generate_align import DATA, fake
from tests.core.generation.test_run_local import FakeCommands, mod


def manifest_for(fake):
    model = fake.model
    folder, name = model.destination.rsplit("/", 1)
    return {"models_root": str(fake.target.models_root), "extra": {"nodes": []},
        "models": [{"name": name, "subdir": folder, "url": model.url,
                    "size": model.bytes, "sha256": model.sha256}]}


def test_real_cli_engine_check_observe_identical_selected_action(fake, monkeypatch, capsys):
    observed = []
    original = actions.observe_action

    def spy(action, **kwargs):
        result = original(action, **kwargs)
        observed.append(result)
        return result

    monkeypatch.setattr(actions, "observe_action", spy)
    assert alignment.main(SimpleNamespace(entry="fake", all=False, apply=False,
                                         consent=(), json=True)) == 0
    report = json.loads(capsys.readouterr().out)
    commands = FakeCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    checked = engine.align(manifest_for(fake), "check")
    assert report["entries"][0]["modes"][0]["models"][0]["status"] == "missing"
    assert checked["missing"] == [fake.model.destination]
    assert len(observed) == 2 and observed[0] == observed[1]
    assert observed[0].action.target.interpreter == fake.target.python
    assert observed[0].action.source_url == fake.model.url
    assert observed[0].action.destination == fake.model.destination
    assert not commands.calls and not fake.target.root.exists()


def test_selected_check_verified_present_and_trust_unverified(fake, monkeypatch):
    path = fake.target.models_root / fake.model.destination
    path.parent.mkdir(parents=True)
    path.write_bytes(DATA)
    commands = FakeCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    assert alignment.align()["entries"][0]["modes"][0]["models"][0]["status"] == "verified"
    assert engine.align(manifest_for(fake), "check")["status"] == "ready"
    monkeypatch.setattr(actions, "observe_action", lambda *a, **k: pytest.fail("trust verified bytes"))
    result = engine.align(manifest_for(fake), "trust")
    assert result["status"] == "unverified" and result["verified"] is False
    assert not commands.calls


@pytest.mark.parametrize("field,value", [
    ("url", "https://models.invalid/immutable/other"),
    ("name", "other.safetensors"),
    ("subdir", "other"),
])
def test_engine_changed_source_or_destination_refuses_before_fetch(fake, field, value):
    manifest = manifest_for(fake)

    class ChangingCommands(FakeCommands):
        def nodes_restore(self, nodes):
            super().nodes_restore(nodes)
            manifest["models"][0][field] = value

    commands = ChangingCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    with pytest.raises(IntegrityError, match="source or destination changed"):
        engine.align(manifest, "align")
    assert commands.calls == ["nodes restore"]
    assert not fake.target.root.exists()


def test_engine_changed_selected_root_refuses_before_effects(fake):
    manifest = manifest_for(fake)
    manifest["models_root"] += "-other"
    commands = FakeCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    with pytest.raises(IntegrityError, match="target model destination root changed"):
        engine.align(manifest, "align")
    assert not commands.calls and not fake.target.root.exists()


def test_cli_refuses_changed_source_after_installation_verification(fake, monkeypatch):
    def change(_target, **kwargs):
        fake.manifests[0]["modes"][0]["models"][0] = replace(
            fake.model, url="https://models.invalid/immutable/other")

    monkeypatch.setattr(alignment.ManagedAssetTarget, "verify_installation", change)
    monkeypatch.setattr(alignment, "_fetch_model", lambda *a, **k: pytest.fail("stale action fetched"))
    with pytest.raises(IntegrityError, match="source or destination changed"):
        alignment.align(apply=True, consent=["user_env"])
    assert not fake.target.root.exists()


def test_changed_target_receipt_refused_before_model_write(fake, monkeypatch):
    path = fake.target.root / ".astrid-engine/install.json"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old")
    target = replace(fake.target, receipt_sha256=hashlib.sha256(b"old").hexdigest())

    def change(_target, **kwargs):
        path.write_bytes(b"new")

    monkeypatch.setattr(alignment.ManagedAssetTarget, "verify_installation", change)
    monkeypatch.setattr(alignment, "_fetch_model", lambda *a, **k: pytest.fail("stale target fetched"))
    with pytest.raises(IntegrityError, match="target receipt changed"):
        alignment.align(target=target, apply=True, consent=["user_env"])
    assert not target.models_root.exists()


def test_conflicting_model_destination_rejected_before_effects(fake):
    manifest = manifest_for(fake)
    manifest["models"].append({**manifest["models"][0], "url": "https://models.invalid/other"})
    commands = FakeCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    with pytest.raises(IntegrityError, match="Conflicting selected model actions"):
        engine.align(manifest, "align")
    assert not commands.calls and not fake.target.root.exists()


def test_selected_engine_retains_managed_verification_adapter(fake):
    calls = []

    def observe(path, root, digest):
        calls.append((path, root, digest))
        return SimpleNamespace(exists=False, regular=False, symlink=False, bytes=None, sha256=None)

    commands = FakeCommands()
    engine = mod.ComfyUIEngine(commands, selected_asset_target=fake.target)
    engine.selected_asset_observer = observe
    assert engine.align(manifest_for(fake), "check")["missing"] == [fake.model.destination]
    assert calls == [(str(fake.target.models_root / fake.model.destination),
                      str(fake.target.models_root), fake.model.sha256)]
    assert not commands.calls and not fake.target.root.exists()


def test_placement_change_is_not_same_model_action(fake):
    local = actions.SelectedTarget.from_managed(fake.target)
    other = actions.SelectedTarget.from_managed(fake.target, placement_class="runpod")
    with pytest.raises(IntegrityError, match="target, model source or destination changed"):
        actions.require_same_actions(actions.cli_actions(local, fake.manifests),
                                     actions.cli_actions(other, fake.manifests))
