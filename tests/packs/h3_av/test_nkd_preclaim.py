"""CS-1: the reviewed NKD metadata crosses the existing host admission seam.

A local Git mirror of the exact source fixture supplies a normal group
receipt. This is not a release install, action execution or node activation.
"""
from dataclasses import replace
from importlib.metadata import version
import json
from pathlib import Path
import shutil

import pytest

from astrid.core.extensions import registry as registry_module
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.packs.h3_av.shared.contributions import host_provider_inputs
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request
from astrid.core.pack.transaction import install_group
from tests.core.pack.test_transaction import Repository, accepted_refresh
from tests.packs.h3_av.test_nkd_package_registration import (
    PACK, ID, PIN, NODE_REPO, CLASSES, SIDE, POINT, ACTION,
)
from tests.packs.h3_av.test_provider_snapshot_integration import _document, _image, _hooks


NODES = [{"repository": NODE_REPO, "commit": PIN, "classes": CLASSES}]


@pytest.fixture
def nkd_group(tmp_path, monkeypatch):
    repository = Repository(tmp_path / "source")
    candidate = repository.work / "packs" / PACK.name
    shutil.copytree(PACK, candidate)
    repository.publish()
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    result = install_group(
        source=repository.bare, revision=repository.commit, packs_root=Path.home() / "Astrid/packs",
        python_packages={"vibecomfy": version("vibecomfy")},
        packs={PACK.name: "packs/" + PACK.name},
        expected_digests={PACK.name: pack_digest(PACK)},
        consent=lambda preview: True, refresh=accepted_refresh,
    )
    installed = result.paths[PACK.name]
    assert read_pin(installed / "PIN")["commit"] == repository.commit
    assert pack_digest(installed) == pack_digest(PACK)

    def forbidden(*args, **kwargs):
        pytest.fail("NKD metadata discovery attempted Python activation")

    monkeypatch.setattr(registry_module, "_import_ref", forbidden)
    return installed


def _prepare(tmp_path, inputs, name):
    request = normalize_request(_document(tmp_path / "request.json"))
    files = {"palette.png": str(_image(tmp_path / "palette.png"))}
    return prepare_request(request, asset_map=files, out_dir=tmp_path / name,
                           provider_inputs=inputs)


def test_admitted_nkd_discovery_names_owner_pin_and_nodes_with_action(nkd_group):
    registry = ExtensionRegistry().load()
    admitted = registry.resolve(POINT, ID)
    engine = comfyui_facts(registry)
    description = _hooks().capabilities(engine=engine, intent=True)
    by_id = {item["id"]: item for group in description["intent_index"]
             for item in group["contributions"]}
    nkd = by_id[ID]
    assert nkd["provenance"] == {
        "pack": PACK.name, "version": admitted.version, "digest": admitted.digest,
    }
    assert engine.extension_facts[ID]["group_identity"]["sourceDigest"] == pack_digest(nkd_group)
    assert nkd["nodes"] == NODES
    assert nkd["actions"] == [ACTION]
    assert nkd["capabilities"] == []
    assert description["capabilities"]["preprocessing_actions"] == {
        ACTION: {"providers": [{"id": ID, "api": admitted.api, "provenance": nkd["provenance"]}]},
    }
    assert engine.extension_facts[ID]["action_ids"] == (ACTION,)
    assert admitted.entry is None


def test_nkd_node_requirements_are_selected_only_when_requested(nkd_group, tmp_path):
    inputs = host_provider_inputs(comfyui_facts(ExtensionRegistry()))
    assert [provider.id for provider in inputs.contributions] == [ID]
    assert inputs.selected == ()
    assert inputs.admitted_actions == (ACTION,)
    native = _prepare(tmp_path, type(inputs)(), "native")["job"]["contribution_snapshot"]["document"]
    unused = _prepare(tmp_path, inputs, "unused")["job"]["contribution_snapshot"]["document"]
    # Presence changes inventory, not native admission or node provisioning.
    for key in ("selected", "used_kinds", "requirements", "node_requirements",
                "model_requirements", "cost", "footprints", "capabilities"):
        assert unused[key] == native[key]
    assert ID not in unused["selected"]
    assert all(row["repository"] != NODE_REPO for row in unused["node_requirements"])
    # Exercise the explicit host selection at preparation, before a claim.
    # The standalone action is admitted but does not select an H3 provider by default.
    selected = _prepare(tmp_path, replace(inputs, selected=(ID,)), "selected")
    snapshot = selected["job"]["contribution_snapshot"]["document"]
    assert ID in snapshot["selected"]
    assert [row for row in snapshot["node_requirements"] if row["repository"] == NODE_REPO] == NODES
    assert snapshot["requirements"] == native["requirements"]


@pytest.mark.parametrize("damage", ["missing", "incompatible"])
def test_nkd_missing_or_incompatible_refuses_explicit_selection_before_claim(
        nkd_group, tmp_path, damage):
    assert ID in comfyui_facts(ExtensionRegistry()).extension_facts
    sidecar = nkd_group / SIDE
    if damage == "missing":
        sidecar.unlink()
    else:
        data = json.loads(sidecar.read_text())
        data["api"] = 2
        sidecar.write_text(json.dumps(data))
    engine = comfyui_facts(ExtensionRegistry())
    assert ID not in engine.extension_facts
    assert ID not in engine.extension_metadata
    inputs = host_provider_inputs(engine)
    # Base jobs still prepare after the provider has been refused.
    base = _prepare(tmp_path, inputs, "base")["job"]["contribution_snapshot"]["document"]
    assert all(row["repository"] != NODE_REPO for row in base["node_requirements"])
    with pytest.raises(ValueError, match=r"h3_nkd_steering\.nkd.*provider is absent"):
        _prepare(tmp_path, replace(inputs, selected=(ID,)), "refused")
    assert not list((tmp_path / "refused").rglob("workflow.py"))
