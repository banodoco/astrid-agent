"""The staged release, selection and removal impact are one reviewed decision."""
from types import SimpleNamespace

import pytest

from astrid.core.pack.identity import pack_digest
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.transaction import read_group
from astrid.core.pack.release_manifest import install_release_manifest
from tests.core.pack.test_pack_management import Repository, _call, _preview, _commit_request, _tree


@pytest.fixture
def world(tmp_path):
    # No independently pinned dependencies that could cause an unrelated
    # default_pin_conflict and mask the release switch.
    repo = Repository(tmp_path / "source")
    for name in ("host", "nkd", "ramp", "retired"):
        repo.write_pack(name, name + " initial payload")
    host = repo.work / "host" / "pack.yaml"
    host.write_text(host.read_text() + "default_addons: [nkd, ramp]\n")
    repo.publish()
    pins = {name: dict(repo=str(repo.bare), commit=repo.commit, digest_rule="pack-tree-v1",
                       digest=pack_digest(repo.work / name)) for name in ("host", "nkd", "ramp", "retired")}
    manifest = {"agent": {"sha": "fixture"}, "requested_packs": ["host", "retired"], "packs": pins}
    root = tmp_path / "Astrid" / "packs"
    install_release_manifest(manifest=manifest, packs_root=root, python_packages={})
    return SimpleNamespace(repo=repo, root=root, manifest=manifest)


def _new_release(world):
    (world.repo.work / "host" / "payload.txt").write_text("unreviewed host")
    world.repo.publish()
    del world.manifest["packs"]["retired"]
    world.manifest["requested_packs"] = ["host"]
    for name, pin in world.manifest["packs"].items():
        pin.update(commit=world.repo.commit, digest=pack_digest(world.repo.work / name))


def _refuse(world, request, code):
    before = _tree(world.root)
    with pytest.raises(PackInstallError) as error:
        _call(world, request)
    assert error.value.code == code
    assert _tree(world.root) == before


def test_changed_host_and_omitted_default_require_new_preview(world):
    preview = _preview(world, selected=["nkd"], declined=["ramp"])
    request = _commit_request(preview, "d" * 32)
    assert preview["review"]["roots"] == ["host", "retired"]
    assert set(preview["review"]["staged"]) == {"host", "retired", "nkd"}
    assert preview["review"]["removed"] == ["ramp"]
    _new_release(world)
    assert preview["commit"] != world.repo.commit
    for name in ("nkd", "ramp"):
        assert preview["identities"][name] == world.manifest["packs"][name]["digest"]
    _refuse(world, request, "stale_preview")
    updated = _preview(world, selected=["nkd"], declined=["ramp"])
    assert updated["review"]["roots"] == ["host"]
    assert updated["review"]["removed"] == ["ramp", "retired"]
    assert set(updated["review"]["staged"]) == {"host", "nkd"}
    _call(world, _commit_request(updated, "d" * 32))
    assert set(read_group(world.root).paths) == {"host", "nkd"}


def test_lost_reply_is_reconciled_before_loading_the_release(world):
    preview = _preview(world, selected=["nkd"], declined=["ramp"])
    request = _commit_request(preview, "e" * 32)
    initial = _call(world, request)["receipt"]
    assert not initial["replayed"]
    before = _tree(world.root)
    _new_release(world)
    assert _call(world, request)["receipt"] == {**initial, "replayed": True}
    world.manifest.clear()
    assert _call(world, request)["receipt"] == {**initial, "replayed": True}
    assert _tree(world.root) == before
    _refuse(world, {**request, "selected": ["ramp"], "declined": ["nkd"]}, "attempt_conflict")
    _refuse(world, {**request, "review": {**preview["review"], "removed": []}}, "attempt_conflict")


def test_review_integrity_and_exact_selection(world):
    preview = _preview(world, selected=["nkd"], declined=["ramp"])
    request = _commit_request(preview, "a" * 32)
    _refuse(world, {k: v for k, v in request.items() if k != "review"}, "invalid_request")
    for field, value in (("roots", ["host"]), ("staged", {**preview["review"]["staged"], "nkd": "1" * 64}), ("source", "0" * 64),
                         ("removed", []), ("dependents", ["extra"]), ("decision", "1" * 64)):
        _refuse(world, {**request, "review": {**preview["review"], field: value}}, "stale_preview")
    _refuse(world, {**request, "selected": ["ramp"], "declined": ["nkd"]}, "stale_preview")


def test_reverse_dependency_impact_includes_indirect_users():
    from astrid.core.pack.transaction import _affected_dependents
    facts = {"primary": {}, "indirect": {"dependencies": {"packs": ["downstream"]}},
             "downstream": {"dependencies": {"packs": ["primary"]}}, "independent": {}}
    assert _affected_dependents(facts, {"primary"}) == ["downstream", "indirect"]
