"""CS-9 independent portions through real installed collection and registry paths.

The upstream NKD bytes stay exact. The local Git transport is a test source,
not a replay of CS-11's installed-release receipt. No host projection, curve
action or executable external lowering is manufactured by these fixtures.
"""
from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from astrid.core.extensions import registry as registry_module
from astrid.core.extensions.registry import ExtensionRegistry, ExtensionUnavailable
from astrid.core.pack.discovery import discover_pack_metadata
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.release_manifest import install_release_manifest, verify_release_default
from astrid.core.pack.transaction import install_group, read_group, rollback_group
from tests.core.pack.test_defaults import Repository, accepted_refresh
from tests.core.pack.test_transaction import tree_snapshot

ROOT = Path(__file__).resolve().parents[3]
FIXTURES = ROOT / "tests/fixtures/h3_toolkits"
NKD = "h3_nkd_steering"
TOOLKITS = ("h3_toolkit_story", "h3_toolkit_finish")
POINT = "h3_av.provider"
NKD_DIGEST = "faeb64cae20990eb1c8859f299dac7e5c623df22ddaec33d218cbee90df22c52"


def _no_import(*args, **kwargs):
    pytest.fail("metadata installation or discovery imported contribution code")


def _case(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = home / "project"
    project.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("ASTRID_SOURCE_STATE", str(home / "source-state.json"))
    monkeypatch.setenv("VIBECOMFY_ENTRIES_DIR", str(home / "entries"))
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    monkeypatch.delenv("ASTRID_USER_PACKS", raising=False)
    monkeypatch.chdir(project)
    root = home / "Astrid/packs"

    # Reuse the existing local Git test source and real frozen-manifest route.
    # Only NKD is selected from this source, with no synthetic replacement for
    # its upstream files and no hand-seeded installed folders/PINs/admissions.
    nkd_repo = Repository(tmp_path / "nkd-source")
    shutil.copytree(ROOT / "tests/fixtures/h3_nkd_package" / NKD, nkd_repo.work / NKD)
    nkd_repo.publish()
    manifest = nkd_repo.defaults_manifest((NKD,))
    assert manifest["packs"][NKD]["digest"] == NKD_DIGEST
    install_release_manifest(manifest=manifest, packs_root=root, refresh=accepted_refresh)
    assert verify_release_default(root / NKD, manifest["packs"][NKD])["digest"] == NKD_DIGEST

    repo = Repository(tmp_path / "toolkit-source")
    for pack_id in TOOLKITS:
        shutil.copytree(FIXTURES / pack_id, repo.work / pack_id)
    repo.publish()
    return SimpleNamespace(home=home, project=project, root=root, repo=repo,
                           nkd_repo=nkd_repo, nkd_manifest=manifest,
                           nkd_receipt=_installed_identity(root, NKD))


@pytest.fixture
def toolkit_case(tmp_path, monkeypatch):
    return _case(tmp_path, monkeypatch)


def _install(case, ids=TOOLKITS, **overrides):
    options = dict(source=case.repo.bare, revision=case.repo.commit,
                   packs={pack_id: pack_id for pack_id in ids}, packs_root=case.root,
                   python_packages={}, refresh=accepted_refresh,
                   expected_digests={pack_id: pack_digest(case.repo.work / pack_id)
                                     for pack_id in ids})
    options.update(overrides)
    return install_group(**options)


def _installed_identity(root, pack_id):
    snapshot = read_group(root)
    path = snapshot.paths[pack_id]
    definitions = (path / ".build/definitions.json").read_bytes()
    admission = snapshot.admissions[pack_id]
    assert admission["definitionsDigest"] == hashlib.sha256(definitions).hexdigest()
    pin = read_pin(path / "PIN")
    assert pin["digest"] == pack_digest(path)
    return {"pin": pin, "admission": admission, "definitions": definitions,
            "tree": tree_snapshot(path)}


def _registry():
    # The fixture has isolated HOME/cwd/source state. Use actual discovery,
    # never an injected list of admitted records or active-source identities.
    return ExtensionRegistry().load()


def _chained_source(case):
    """Use the same two packs for a second ordinary owner-chain topology."""
    finish = case.repo.work / TOOLKITS[1]
    path = finish / "pack.yaml"
    manifest = yaml.safe_load(path.read_text())
    manifest["dependencies"]["packs"].append(TOOLKITS[0])
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    sidecar = finish / f"extensions/{TOOLKITS[0]}.preset/quiet.yaml"
    sidecar.parent.mkdir(parents=True)
    sidecar.write_text(json.dumps({
        "api": 1, "summary": "A fixture prompt preset for the story recipe.",
        "example": "Use this prompt in the installed story recipe.",
        "effects": "none", "prompt": "A quiet reaction to the teal reference palette.",
    }, indent=2) + "\n")
    case.repo.publish()
    return sidecar


def test_real_install_and_discovery_share_one_unchanged_nkd(toolkit_case, monkeypatch):
    case = toolkit_case
    previews, receipts = [], []
    with monkeypatch.context() as guarded:
        guarded.setattr(registry_module, "_import_ref", _no_import)
        # Staged admission must use its explicit candidate, not live registry.
        guarded.setattr(ExtensionRegistry, "load", _no_import)
        guarded.setattr(registry_module, "disabled_ids", _no_import)
        installed = _install(case, consent=lambda value: previews.append(value) or True,
                             on_prepared=receipts.append)
    monkeypatch.setattr(registry_module, "_import_ref", _no_import)
    assert set(installed.paths) == {NKD, *TOOLKITS}
    assert len(previews) == len(receipts) == 1
    assert set(previews[0]["packs"]) == set(TOOLKITS)
    assert receipts[0]["transaction_id"] == installed.transaction_id
    assert _installed_identity(case.root, NKD) == case.nkd_receipt

    inventory = discover_pack_metadata(project_root=case.project)
    for pack_id in ("h3_av", NKD, *TOOLKITS):
        matches = [item for item in inventory if item.id == pack_id]
        assert len(matches) == 1
        if pack_id != "h3_av":
            assert matches[0].pack_dir == case.root / pack_id
    registry = _registry()
    expected = {f"{NKD}.nkd", *(f"{pack_id}.recipe" for pack_id in TOOLKITS)}
    assert expected <= {row.id for row in registry.contributions(POINT)}
    for pack_id in TOOLKITS:
        contribution = registry.resolve(POINT, f"{pack_id}.recipe")
        assert contribution.pack == pack_id and contribution.scope == "installed"
        assert contribution.entry is None and contribution.fields["actions"] == []
        assert contribution.fields["nodes"] == []
        assert (case.root / pack_id / contribution.fields["templates"][0]).is_file()
        receipt = _installed_identity(case.root, pack_id)
        assert receipt["pin"]["commit"] == case.repo.commit
        assert receipt["pin"]["origin"] == "user"
    # Upstream byte provenance and local transport identities are separate.
    source = json.loads((ROOT / "tests/fixtures/h3_nkd_package/source.json").read_text())
    assert source["commit"] == "601ae1a2ea19079191c410085f6b4fa1af403a9e"
    assert case.nkd_receipt["pin"]["commit"] == case.nkd_repo.commit
    assert case.nkd_receipt["pin"]["commit"] != source["commit"]


@pytest.mark.parametrize("first", TOOLKITS)
def test_either_toolkit_can_be_removed_without_removing_shared_nkd(toolkit_case, first):
    case = toolkit_case
    _install(case)
    other = next(pack_id for pack_id in TOOLKITS if pack_id != first)
    retained = _installed_identity(case.root, other)
    install_group(source="", packs={}, packs_root=case.root, python_packages={},
                  remove=(first,), refresh=accepted_refresh)
    assert set(read_group(case.root).paths) == {other, NKD}
    assert _installed_identity(case.root, other) == retained
    assert _installed_identity(case.root, NKD) == case.nkd_receipt
    with pytest.raises(ExtensionUnavailable):
        _registry().resolve(POINT, f"{first}.recipe")

    before = tree_snapshot(case.root)
    consent = []
    with pytest.raises(PackInstallError) as caught:
        install_group(source="", packs={}, packs_root=case.root, python_packages={},
                      remove=(NKD,), consent=lambda value: consent.append(value) or True)
    assert caught.value.code == "missing_dep"
    assert NKD in str(caught.value)
    assert caught.value.compatibility["pack_id"] == other
    assert consent == [] and tree_snapshot(case.root) == before
    install_group(source="", packs={}, packs_root=case.root, python_packages={}, remove=(other,))
    assert set(read_group(case.root).paths) == {NKD}
    assert _installed_identity(case.root, NKD) == case.nkd_receipt


def test_repeated_install_is_noop_and_compatible_upgrade_rolls_back(toolkit_case):
    case = toolkit_case
    first = _install(case)
    before = tree_snapshot(case.root)
    repeated = _install(case, intent="update")
    assert repeated.changed_ids == () and repeated.retired_root is None
    assert (repeated.transaction_id, repeated.revision) == (first.transaction_id, first.revision)
    assert tree_snapshot(case.root) == before
    originals = {pack_id: _installed_identity(case.root, pack_id) for pack_id in TOOLKITS}

    path = case.repo.work / TOOLKITS[0] / "docs/recipes/shot.json"
    recipe = json.loads(path.read_text())
    recipe["prompt"] = "A second compatible story recipe."
    path.write_text(json.dumps(recipe, indent=2) + "\n")
    case.repo.publish()
    updated = _install(case, ids=(TOOLKITS[0],), intent="update")
    assert updated.changed_ids == (TOOLKITS[0],)
    assert _installed_identity(case.root, TOOLKITS[0])["pin"]["commit"] == case.repo.commit
    assert _installed_identity(case.root, TOOLKITS[1]) == originals[TOOLKITS[1]]
    assert _installed_identity(case.root, NKD) == case.nkd_receipt
    rollback_group(packs_root=case.root, pack_ids=(TOOLKITS[0],),
                   transaction_id=updated.transaction_id, python_packages={}, refresh=accepted_refresh)
    assert {pack_id: _installed_identity(case.root, pack_id) for pack_id in TOOLKITS} == originals
    assert _installed_identity(case.root, NKD) == case.nkd_receipt


@pytest.mark.parametrize("defect", ["api", "owner-dependency", "point", "schema", "pin"])
def test_bad_toolkit_candidate_refuses_before_consent_and_preserves_collection(toolkit_case, defect):
    case = toolkit_case
    _install(case)
    before = tree_snapshot(case.root)
    pack = case.repo.work / TOOLKITS[1]
    sidecar = pack / f"extensions/{POINT}/recipe.yaml"
    data = yaml.safe_load(sidecar.read_text())
    options = {}
    if defect == "api":
        data["api"] = 2
    elif defect == "schema":
        data["nodes"] = [{"repository": "fixture", "commit": "main", "classes": ["NeverInstalled"]}]
    elif defect == "owner-dependency":
        path = pack / "pack.yaml"
        manifest = yaml.safe_load(path.read_text())
        # NKD transitively depends on H3; that must not replace a direct owner edge.
        manifest["dependencies"]["packs"] = [NKD]
        path.write_text(json.dumps(manifest) + "\n")
    elif defect == "point":
        sidecar.unlink()
        sidecar = pack / f"extensions/{NKD}.preset/recipe.yaml"
        sidecar.parent.mkdir(parents=True)
    else:
        options["expected_digests"] = {TOOLKITS[1]: "0" * 64}
        data["summary"] = "Changed bytes with an unapproved expected digest."
    sidecar.write_text(json.dumps(data, indent=2) + "\n")
    case.repo.publish()
    consent = []
    with pytest.raises(PackInstallError) as caught:
        _install(case, ids=(TOOLKITS[1],), intent="update",
                 consent=lambda value: consent.append(value) or True, **options)
    assert caught.value.code == ("pin_mismatch" if defect == "pin" else "invalid_extension")
    assert consent == [] and tree_snapshot(case.root) == before
    assert _registry().resolve(POINT, f"{TOOLKITS[1]}.recipe").api == 1


def test_missing_shared_package_is_not_implicitly_fetched(toolkit_case):
    case = toolkit_case
    install_group(source="", packs={}, packs_root=case.root, python_packages={}, remove=(NKD,))
    before = tree_snapshot(case.root)
    with pytest.raises(PackInstallError) as caught:
        _install(case)
    assert caught.value.code == "missing_dep" and NKD in str(caught.value)
    assert tree_snapshot(case.root) == before
    assert NKD not in read_group(case.root).paths


def test_real_disable_configuration_filters_only_the_named_contribution(toolkit_case):
    case = toolkit_case
    _install(case)
    before = tree_snapshot(case.root)
    config = case.project / ".astrid/config.toml"
    config.parent.mkdir()
    disabled = f"{TOOLKITS[0]}.recipe"
    config.write_text(f'[extensions]\ndisable = ["{disabled}"]\n')
    registry = _registry()
    with pytest.raises(ExtensionUnavailable, match="disabled"):
        registry.resolve(POINT, disabled)
    assert registry.resolve(POINT, f"{TOOLKITS[1]}.recipe").pack == TOOLKITS[1]
    assert registry.resolve(POINT, f"{NKD}.nkd").pack == NKD
    assert tree_snapshot(case.root) == before
    config.write_text('[extensions]\ndisable = []\n')
    assert registry.load(refresh=True).resolve(POINT, disabled).pack == TOOLKITS[0]


def test_same_two_packs_admit_an_arbitrary_owner_chain_and_distinct_keys(toolkit_case, monkeypatch):
    case = toolkit_case
    _chained_source(case)
    monkeypatch.setattr(registry_module, "_import_ref", _no_import)
    _install(case)
    registry = _registry()
    recipe = registry.resolve(POINT, f"{TOOLKITS[1]}.recipe")
    preset = registry.resolve(f"{TOOLKITS[0]}.preset", f"{TOOLKITS[1]}.quiet")
    assert recipe.pack == preset.pack == TOOLKITS[1]
    assert recipe.id != preset.id and recipe.point != preset.point
    assert preset.fields["prompt"] == "A quiet reaction to the teal reference palette."
    assert _installed_identity(case.root, NKD) == case.nkd_receipt
    before = tree_snapshot(case.root)
    with pytest.raises(PackInstallError) as caught:
        install_group(source="", packs={}, packs_root=case.root, python_packages={}, remove=(TOOLKITS[0],))
    assert caught.value.code == "missing_dep" and TOOLKITS[0] in str(caught.value)
    assert caught.value.compatibility["pack_id"] == TOOLKITS[1]
    assert tree_snapshot(case.root) == before


def test_chained_owner_incompatible_upgrade_refuses_without_changing_shared_group(toolkit_case):
    case = toolkit_case
    _chained_source(case)
    _install(case)
    before = tree_snapshot(case.root)
    path = case.repo.work / TOOLKITS[0] / "extensions/points/preset.yaml"
    point = yaml.safe_load(path.read_text())
    point.update(version=2, min_supported=2)
    path.write_text(yaml.safe_dump(point))
    case.repo.publish()
    with pytest.raises(PackInstallError) as caught:
        _install(case, ids=(TOOLKITS[0],), intent="update")
    assert caught.value.code == "invalid_extension"
    assert f"{TOOLKITS[1]}.quiet" in str(caught.value)
    assert tree_snapshot(case.root) == before
