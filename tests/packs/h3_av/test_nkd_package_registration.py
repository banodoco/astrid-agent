"""Offline registration of the exact reviewed-source NKD metadata candidate.

This is not installation, activation, schema capture, or worker qualification.
The source receipt binds the fixture to the separately versioned poms pack.
"""
from __future__ import annotations

import hashlib
from importlib.metadata import version
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from astrid.core.extensions import registry as reg
from astrid.core.extensions.registry import ExtensionRegistry, ExtensionUnavailable, parse_staged_candidate
from astrid.core.extensions.scopes import Root
from astrid.core.pack import load_pack_manifest
from astrid import pack_api, sdk
from astrid.pack_api import VERSION
from astrid.pack_imports import ImportContract, check_pack_imports
from astrid.pack_validation import validate_pack
from astrid.packs.h3_av.shared.contributions import ProviderContribution, assemble_snapshot

ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / "tests/fixtures/h3_nkd_package"
PACK = FIXTURE / "h3_nkd_steering"
H3 = ROOT / "astrid/packs/h3_av"
SIDE = "extensions/h3_av.provider/nkd.yaml"
ID = "h3_nkd_steering.nkd"
ACTION = "h3_nkd_steering.media_curve"
VIBECOMFY = H3.parent / "vibecomfy"
POINT = "h3_av.provider"
PIN = "c157722a2b484d80dee6b6d3f166c90d9ec197b8"
NODE_REPO = "https://github.com/Nekodificador/ComfyUI-NKD-Basic-Tools.git"
CLASSES = ["NKDEventCurveAudio", "NKDMiniMaxGuides"]


def _manifest(root=PACK):
    return yaml.safe_load((root / "pack.yaml").read_text())


def test_fixture_is_exact_independent_source_metadata():
    receipt = json.loads((FIXTURE / "source.json").read_text())
    assert receipt["repository"] == "banodoco/poms_packs"
    assert receipt["commit"] == "fb65468aaff918b06f45254ec78b8c71ff3580b2"
    assert receipt["subpath"] == PACK.name
    assert {str(p.relative_to(PACK)) for p in PACK.rglob("*") if p.is_file()} == set(receipt["blobs"])
    for relative, expected in receipt["blobs"].items():
        data = (PACK / relative).read_bytes()
        assert hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() == expected
    assert {p.relative_to(PACK).as_posix() for p in PACK.rglob("*.py")} == {
        "__init__.py", "media_curve.py", "test_media_curve.py",
    }


def test_manifest_and_import_checks_use_real_package():
    pack = load_pack_manifest(PACK / "pack.yaml")
    raw = _manifest()
    assert pack.id == "h3_nkd_steering"
    assert pack.install_tier == "default"
    assert pack.dependencies["packs"] == ["h3_av", "vibecomfy"]
    assert pack.dependencies["python_requirements"] == ["vibecomfy"]
    assert [permission.to_dict() for permission in pack.permissions] == [{
        "id": "subprocess",
        "reason": "Use local FFmpeg to bound video input and convert the settled lossless audio result to PCM WAV.",
    }]
    assert {f"{pack.id}.{name}" for name in pack.actions} == {ACTION}
    assert "h3_nkd_steering" not in yaml.safe_load((H3 / "pack.yaml").read_text())["dependencies"]["packs"]
    contract = ImportContract(
        facade_exports=frozenset(pack_api.__all__), facade_version=VERSION,
        sdk_names=frozenset(sdk.__all__), core_pack_apis={"vibecomfy": "astrid.packs.vibecomfy.api"},
    )
    violations = check_pack_imports(PACK, contract=contract, manifest=raw)
    assert violations == []
    facts = {"id": pack.id, "canonical_root": str(PACK), "dependencies": raw["dependencies"]}
    kwargs = dict(mode="inventory", manifest=raw, candidate=facts, core_api=VERSION,
                  release_pins={}, python_packages={"vibecomfy": version("vibecomfy")},
                  import_violations=violations)
    owner = {"id": "h3_av", "dependencies": {"packs": []}}
    vibe_raw = _manifest(VIBECOMFY)
    vibe = {"id": "vibecomfy", "canonical_root": str(VIBECOMFY),
            "dependencies": vibe_raw.get("dependencies", {"packs": []})}
    selected = {"h3_av": owner, "vibecomfy": vibe}
    assert validate_pack(selected=selected, **kwargs)["ok"]
    missing = validate_pack(selected={"vibecomfy": vibe}, **kwargs)
    assert not missing["ok"] and missing["code"] == "missing_dep"
    incompatible = validate_pack(selected=selected, **{**kwargs, "manifest": {**raw, "pack_api": "99.0"}})
    assert not incompatible["ok"] and incompatible["code"] == "api_major"
    # The dependency's own pack API is checked by the same validator, not
    # inferred from the Python distribution's version or the consumer's API.
    incompatible_vibe = validate_pack(selected={"h3_av": owner}, **{
        **kwargs, "candidate": vibe, "manifest": {**vibe_raw, "pack_api": "99.0"},
    })
    assert not incompatible_vibe["ok"] and incompatible_vibe["code"] == "api_major"


def test_exact_node_declaration_and_schema_reference_without_capture():
    pin = json.loads((PACK / "node-source.json").read_text())
    sidecar = yaml.safe_load((PACK / SIDE).read_text())
    assert pin["repository"] == NODE_REPO and pin["commit"] == PIN
    assert pin["license"] == "GPL-3.0"
    assert f"/blob/{PIN}/LICENSE" in pin["license_url"]
    assert pin["object_info"] == {
        "pack_slug": "ComfyUI-NKD-Basic-Tools", "git_commit": PIN, "classes": CLASSES,
    }
    assert sidecar["nodes"] == [{"repository": NODE_REPO, "commit": PIN, "classes": CLASSES}]
    assert sidecar["actions"] == [ACTION] and sidecar["capabilities"] == {} and sidecar["sockets"] == []
    assert sidecar["effects"] == "none" and "entry" not in sidecar
    assert (PACK / sidecar["templates"][0]).is_file()
    assert (PACK / sidecar["skill_section"].split("#")[0]).is_file()


def test_staged_registry_admits_actual_bytes_without_activation(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("metadata admission attempted activation or live discovery")

    monkeypatch.setattr(reg, "_import_ref", forbidden)
    monkeypatch.setattr(ExtensionRegistry, "load", forbidden)
    monkeypatch.setattr(reg, "disabled_ids", forbidden)
    raw = _manifest()
    candidate = {raw["id"]: (PACK, raw)}
    owners = {"h3_av": H3}
    assert parse_staged_candidate(candidate, core_points=owners, sdk_root=tmp_path / "sdk") == ()
    missing = parse_staged_candidate(candidate, sdk_root=tmp_path / "sdk")
    assert len(missing) == 1 and missing[0].id == ID
    assert POINT in missing[0].error or POINT in str(missing[0].point)
    no_dep = {raw["id"]: (PACK, {**raw, "dependencies": {"packs": []}})}
    refused = parse_staged_candidate(no_dep, core_points=owners, sdk_root=tmp_path / "sdk")
    assert len(refused) == 1 and refused[0].id == ID and "direct dependency" in refused[0].error
    changed = tmp_path / PACK.name
    shutil.copytree(PACK, changed)
    data = yaml.safe_load((changed / SIDE).read_text())
    (changed / SIDE).write_text(yaml.safe_dump({**data, "api": 2}))
    incompatible = parse_staged_candidate({raw["id"]: (changed, raw)},
                                          core_points=owners, sdk_root=tmp_path / "sdk")
    assert len(incompatible) == 1 and incompatible[0].id == ID and "api 2" in incompatible[0].error


def test_registry_resolves_metadata_only_and_native_snapshot_stays_unchanged(tmp_path, monkeypatch):
    # The roots are explicit and isolated. The canonical parser reads the real
    # external package; only the inventory source is injected (not activation).
    def forbidden(*args, **kwargs):
        pytest.fail("provider discovery attempted an import")

    monkeypatch.setattr(reg, "_import_ref", forbidden)
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())
    owner = load_pack_manifest(H3 / "pack.yaml")
    external = load_pack_manifest(PACK / "pack.yaml")
    records = [SimpleNamespace(id=p.id, pack_dir=p.root, pack=p) for p in (owner, external)]
    roots = [Root("built-in", H3.parent, True, "source tree"),
             Root("installed", PACK.parent, True, "fixture")]
    registry = ExtensionRegistry(roots=roots, sdk_root=tmp_path / "sdk",
                                 discover=lambda **kwargs: records).load()
    found = registry.resolve(POINT, ID)
    assert found.id == ID and found.pack == external.id and found.api == 1
    assert found.entry is None and found.fields["actions"] == [ACTION]
    provider = ProviderContribution(found.id, found.api,
        {"pack": found.pack, "version": found.version, "digest": found.digest}, found.fields)
    limits = {"prompt": {"status": "compiles", "node_requirements": [],
                         "footprint": {"writes": [], "requirements": [], "refuses": [], "cost": 0}}}
    base = assemble_snapshot(limits, used_kinds=["prompt"])
    present = assemble_snapshot(limits, [provider], used_kinds=["prompt"], admitted_actions=(ACTION,))
    for key in ("capabilities", "selected", "requirements", "node_requirements", "cost", "footprints"):
        assert present.document[key] == base.document[key]
    assert present.document["node_requirements"] == ()
    with pytest.raises(ValueError, match=r"h3_nkd_steering\.nkd.*absent"):
        assemble_snapshot(limits, selected=[ID])
    with pytest.raises(ValueError, match="unsupported H3 contribution API"):
        assemble_snapshot(limits, [ProviderContribution(ID, 2, provider.provenance, provider.fields)])
    absent = ExtensionRegistry(roots=roots[:1], sdk_root=tmp_path / "sdk",
                               discover=lambda **kwargs: records[:1]).load()
    with pytest.raises(ExtensionUnavailable, match=ID):
        absent.resolve(POINT, ID)


def test_normal_discovery_admits_package_metadata_and_quarantines_incompatible_api(tmp_path, monkeypatch):
    from astrid.core.pack.discovery import discover_pack_metadata

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    monkeypatch.setenv("ASTRID_SOURCE_STATE", str(tmp_path / "source-state.json"))
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())

    def forbidden(*args, **kwargs):
        pytest.fail("metadata discovery attempted to import a contribution")

    monkeypatch.setattr(reg, "_import_ref", forbidden)
    collection = home / "Astrid" / "packs"
    installed = collection / PACK.name
    shutil.copytree(PACK, installed)

    def discover(**kwargs):
        return discover_pack_metadata(project_root=tmp_path,
                                      personal_packs_root=tmp_path / "personal-packs",
                                      **kwargs)

    inventory = {item.id: item for item in discover()}
    assert {"h3_av", "h3_nkd_steering"} <= set(inventory)
    assert inventory["h3_nkd_steering"].pack_dir == installed
    assert {f"{PACK.name}.{name}" for name in inventory[PACK.name].pack.actions} == {ACTION}
    roots = [Root("built-in", H3.parent, True, "source tree"),
             Root("installed", collection, True, "isolated collection")]
    registry = ExtensionRegistry(roots=roots, sdk_root=tmp_path / "sdk", discover=discover).load()
    assert registry.resolve(POINT, ID).entry is None

    raw = _manifest(installed)
    (installed / "pack.yaml").write_text(yaml.safe_dump({**raw, "pack_api": "99.0"}))
    after = {item.id for item in discover()}
    assert "h3_av" in after and "h3_nkd_steering" not in after
    with pytest.raises(ExtensionUnavailable, match=ID):
        registry.load(refresh=True).resolve(POINT, ID)
