"""C6 release reconciliation is one atomic default-owned transition."""
from __future__ import annotations

import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from astrid.core.pack.identity import pack_digest, read_pin, write_pin
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.release_manifest import install_release_manifest, load_release_manifest
from astrid.core.pack.transaction import install_group, read_group, rollback_group

from tests.core.pack.test_transaction import Repository, accepted_refresh
from tests.packs.h3_av.stock_bundle import CONSUMERS


def release(repo: Repository, *pack_ids: str) -> dict:
    # C6 maps each default id to its same-named pack directory in the source.
    # Mirror the general transaction fixture's packs/<id> layout at repo root.
    for pack_id in pack_ids:
        shutil.copytree(repo.work / "packs" / pack_id, repo.work / pack_id, dirs_exist_ok=True)
    if pack_ids:
        repo.publish()
    return {
        "release": {"channel": "fixture"},
        "packs": {
            pack_id: {
                "repo": str(repo.bare),
                "commit": repo.commit,
                "digest_rule": "pack-tree-v1",
                "digest": pack_digest(repo.work / pack_id),
            }
            for pack_id in pack_ids
        },
    }


def test_release_manifest_uses_shared_parser_and_frozen_c6_pin_shape(
        tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repository")
    data = release(repo, "alpha", "shared")
    pin = data["packs"]["alpha"]
    path = tmp_path / "release.yaml"
    path.write_text(
        "release: {channel: fixture}\npacks:\n"
        f"  alpha: {{repo: '{pin['repo']}', commit: '{pin['commit']}', digest_rule: pack-tree-v1, digest: '{pin['digest']}'}}\n"
        f"  shared: {{repo: '{data['packs']['shared']['repo']}', commit: '{data['packs']['shared']['commit']}', digest_rule: pack-tree-v1, digest: '{data['packs']['shared']['digest']}'}}\n",
        encoding="utf-8",
    )
    assert load_release_manifest(path)["release"] == {"channel": "fixture"}
    root = tmp_path / "Astrid" / "packs"
    install_release_manifest(manifest=path, packs_root=root)
    assert set(read_group(root).paths) == {"alpha", "shared"}
    assert read_pin(read_group(root).paths["alpha"] / "PIN")["origin"] == "default"


def test_release_list_change_removes_only_owned_defaults_and_is_not_user_removal(
        tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"
    install_release_manifest(manifest=release(repo, "alpha", "shared"), packs_root=root)
    repo.write_pack("user_pack", "user-v1\n")
    repo.publish()
    shutil.copytree(repo.work / "packs" / "user_pack", repo.work / "user_pack", dirs_exist_ok=True)
    repo.publish()
    install_group(source=repo.bare, revision=repo.commit, packs={"user_pack": "user_pack"},
                  packs_root=root, python_packages={}, origin="user")
    # Folder and personal installations remain byte-for-byte intact.
    folder = root / "folder_pack"
    folder.mkdir()
    (folder / "pack.yaml").write_text(
        "schema_version: 3\nid: folder_pack\nname: Folder\nversion: 1.0.0\npack_api: '2.0'\nactions: {}\n",
        encoding="utf-8",
    )
    write_pin(folder / "PIN", {"version": 1, "source": folder.as_uri(), "commit": None,
                                "digest_rule": "pack-tree-v1", "digest": None, "origin": "folder"})
    (folder / "marker").write_bytes(b"folder")
    personal = root / "personal"
    personal.mkdir()
    (personal / "pack.yaml").write_text(
        "schema_version: 3\nid: personal\nname: Personal\nversion: 1.0.0\npack_api: '2.0'\nactions: {}\n",
        encoding="utf-8",
    )
    write_pin(personal / "PIN", {"version": 1, "source": personal.as_uri(), "commit": None,
                                  "digest_rule": "pack-tree-v1", "digest": None, "origin": "personal"})
    (personal / "marker").write_bytes(b"personal")
    repo.next_revision()
    install_release_manifest(manifest=release(repo, "shared"), packs_root=root)
    snapshot = read_group(root)
    assert "alpha" not in snapshot.paths
    assert snapshot.removals == ()
    assert set(snapshot.paths) == {"shared", "user_pack", "folder_pack", "personal"}
    assert (snapshot.paths["folder_pack"] / "marker").read_bytes() == b"folder"
    assert (snapshot.paths["personal"] / "marker").read_bytes() == b"personal"
    assert read_pin(snapshot.paths["user_pack"] / "PIN")["origin"] == "user"


def test_empty_release_list_removes_defaults_but_keeps_user_owned_packs(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"
    install_release_manifest(manifest=release(repo, "alpha", "shared"), packs_root=root)
    repo.write_pack("user_owned", "user-v1\n")
    repo.publish()
    install_group(source=repo.bare, revision=repo.commit, packs={"user_owned": "packs/user_owned"},
                  packs_root=root, python_packages={}, origin="user")

    install_release_manifest(manifest=release(repo), packs_root=root)

    snapshot = read_group(root)
    assert set(snapshot.paths) == {"user_owned"}
    assert snapshot.removals == ()
    assert read_pin(snapshot.paths["user_owned"] / "PIN")["origin"] == "user"


def test_user_manifest_does_not_bulk_remove_other_user_packs(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"
    install_group(source=repo.bare, revision=repo.commit, packs={"shared": "packs/shared"},
                  packs_root=root, python_packages={}, origin="user")

    install_release_manifest(manifest=release(repo, "alpha", "shared"), packs_root=root, origin="user")

    snapshot = read_group(root)
    assert set(snapshot.paths) == {"alpha", "shared"}
    assert {read_pin(path / "PIN")["origin"] for path in snapshot.paths.values()} == {"user"}


def test_actual_release_rollback_restores_previous_list_but_keeps_current_removals(
        tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"
    install_release_manifest(manifest=release(repo, "alpha", "shared"), packs_root=root,
                             refresh=accepted_refresh)
    install_group(source=repo.bare, revision=repo.commit, packs={}, packs_root=root,
                  python_packages={}, origin="default", remove=("alpha",))
    repo.next_revision()
    updated = install_release_manifest(manifest=release(repo, "shared"), packs_root=root,
                                        refresh=accepted_refresh)
    rolled_back = rollback_group(packs_root=root, transaction_id=updated.transaction_id,
                                 refresh=accepted_refresh)
    snapshot = read_group(root)
    assert "alpha" not in snapshot.paths
    assert snapshot.removals == ("alpha",)
    assert set(snapshot.paths) == {"shared"}
    assert (snapshot.paths["shared"] / "payload.txt").read_text() == "shared-v1\n"
    assert snapshot.revision == rolled_back.revision
    assert snapshot.refresh_pending is False


def test_rollback_after_release_list_explicit_readd_uses_current_removal_snapshot(
        tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"
    initial_release = release(repo, "alpha", "shared")
    install_release_manifest(manifest=initial_release, packs_root=root)

    # A removal writes the user's current preference. An explicit re-add via
    # the shared release parser/transaction clears it before rollback.
    install_group(source=repo.bare, revision=repo.commit, packs={}, packs_root=root,
                  python_packages={}, remove=("alpha",))
    assert read_group(root).removals == ("alpha",)
    explicit_readd = {"release": initial_release["release"], "packs": {"alpha": initial_release["packs"]["alpha"]}}
    readded = install_release_manifest(manifest=explicit_readd, packs_root=root, origin="user")
    assert "alpha" in read_group(root).paths
    assert read_group(root).removals == ()

    rollback_group(packs_root=root, pack_ids=("alpha",), transaction_id=readded.transaction_id)
    rolled_back = read_group(root)
    assert "alpha" not in rolled_back.paths
    assert rolled_back.removals == ()

    # A later default-list reconciliation can install alpha again. The stale
    # tombstone from the re-add's retired generation must not suppress it.
    install_release_manifest(manifest=initial_release, packs_root=root)
    reconciled = read_group(root)
    assert "alpha" in reconciled.paths
    assert reconciled.removals == ()
    assert read_pin(reconciled.paths["alpha"] / "PIN")["origin"] == "default"


def test_failed_release_publication_keeps_live_generation(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"
    initial = install_release_manifest(manifest=release(repo, "alpha", "shared"), packs_root=root)
    before = {key: (path / "payload.txt").read_bytes() for key, path in read_group(root).paths.items()}
    repo.next_revision()

    def fail_before_swap(phase: str) -> None:
        if phase == "before_swap":
            raise RuntimeError("injected publication failure")

    with pytest.raises(RuntimeError, match="injected"):
        install_release_manifest(manifest=release(repo, "shared"), packs_root=root,
                                 boundary=fail_before_swap)
    after = read_group(root)
    assert after.transaction_id == initial.transaction_id
    assert {key: (path / "payload.txt").read_bytes() for key, path in after.paths.items()} == before


def test_pin_mismatch_refuses_publication(tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"
    bad = release(repo, "alpha")
    bad["packs"]["alpha"]["digest"] = "0" * 64
    with pytest.raises(PackInstallError) as failure:
        install_release_manifest(manifest=bad, packs_root=root)
    assert failure.value.code == "pin_mismatch"
    assert read_group(root).revision == 0


def test_interleaved_writer_cannot_be_deleted_by_stale_release_list(
        tmp_path: Path) -> None:
    repo = Repository(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"
    install_release_manifest(manifest=release(repo, "alpha", "shared"), packs_root=root)
    repo.next_revision()
    at_before_swap = threading.Event()
    writer_started = threading.Event()

    def boundary(phase: str) -> None:
        if phase == "before_swap":
            at_before_swap.set()
            assert writer_started.wait(timeout=5)

    def replace_stale_default() -> None:
        assert at_before_swap.wait(timeout=5)
        writer_started.set()
        install_group(source=repo.bare, revision=repo.commit, packs={"alpha": "packs/alpha"},
                      packs_root=root, python_packages={}, origin="user")

    with ThreadPoolExecutor(max_workers=2) as pool:
        writer = pool.submit(replace_stale_default)
        release_run = pool.submit(
            install_release_manifest, manifest=release(repo, "shared"), packs_root=root,
            boundary=boundary,
        )
        release_run.result(timeout=15)
        writer.result(timeout=15)

    snapshot = read_group(root)
    assert read_pin(snapshot.paths["alpha"] / "PIN")["origin"] == "user"
    assert set(snapshot.paths) == {"alpha", "shared"}


def test_reconciled_default_removals_are_in_the_consent_preview(tmp_path: Path) -> None:
    """LB-TXN r1 finding 4 (new): consent is shown every pack the staged change
    deletes, including omitted defaults removed by reconciliation (which are
    deliberately not user tombstones)."""
    repo = Repository(tmp_path / "repository")
    root = tmp_path / "Astrid" / "packs"
    install_release_manifest(manifest=release(repo, "alpha", "shared"), packs_root=root,
                             refresh=accepted_refresh)
    before = read_group(root)
    repo.next_revision()
    seen: list[dict] = []

    def decline(changes):
        seen.append(dict(changes))
        return False

    with pytest.raises(PackInstallError) as refused:
        install_release_manifest(manifest=release(repo, "shared"), packs_root=root, consent=decline)
    assert refused.value.code == "user_cancelled"
    assert seen and seen[0]["removed"] == ["alpha"]
    assert seen[0]["removals"] == []
    assert read_group(root).transaction_id == before.transaction_id


def _companion_release_fixture(tmp_path):
    from tests.core.pack.test_transaction import manifest, _provider_point, _provider_contribution

    repo = Repository(tmp_path / "source")
    core = tmp_path / "bundled"
    builtin = core / "builtin_host"
    builtin.mkdir(parents=True)
    (builtin / "pack.yaml").write_text(
        manifest("builtin_host") + "default_addons: [companion_a, companion_b]\n", encoding="utf-8")
    _provider_point(builtin)
    external = tmp_path / "external" / "packs"
    install_group(source=repo.bare, revision=repo.commit, packs={"shared": "packs/shared"},
                  packs_root=external, python_packages={}, core_root=core)
    external_bytes = {p.relative_to(external): p.read_bytes() for p in external.rglob("*") if p.is_file()}
    rows = {
        "ordinary_host": ((), ("companion_b", "companion_c", "missing")),
        "companion_a": (("builtin_host",), ("shared_child",)),
        "companion_b": (("ordinary_host",), ("shared_child",)),
        "companion_c": (("shared",), ()),
        "shared_child": (("companion_a",), ("companion_a",)),
        "unused": ((), ()),
    }
    for pack_id, (deps, addons) in rows.items():
        folder = repo.work / pack_id
        folder.mkdir()
        text = manifest(pack_id, deps)
        if addons:
            text += "default_addons: [" + ", ".join(addons) + "]\n"
        if pack_id == "companion_b":
            text += "permissions: [{id: network, reason: Fixture network declaration.}]\n"
        (folder / "pack.yaml").write_text(text, encoding="utf-8")
        (folder / "payload.txt").write_text(pack_id, encoding="utf-8")
    _provider_contribution(repo.work / "companion_a", "builtin_host")
    _provider_point(repo.work / "companion_a")
    _provider_contribution(repo.work / "shared_child", "companion_a")
    repo.publish()
    data = {
        "packs": {
            pack_id: {"repo": str(repo.bare), "commit": repo.commit, "digest_rule": "pack-tree-v1",
                      "digest": pack_digest(repo.work / pack_id)}
            for pack_id in rows
        },
        "requested_packs": ["ordinary_host"],
    }
    return repo, core, external, external_bytes, data


def test_release_companions_two_real_hosts_fanout_shared_child_and_admission(tmp_path, monkeypatch):
    from astrid.core.extensions import registry

    repo, core, external, external_bytes, data = _companion_release_fixture(tmp_path)
    root = tmp_path / "Astrid" / "packs"
    previews = []

    def forbidden(*args, **kwargs):
        raise AssertionError("companion selection must not activate extension code")

    monkeypatch.setattr(registry.ExtensionRegistry, "load", forbidden)
    monkeypatch.setattr(registry, "_import_ref", forbidden)
    expected = {"ordinary_host", "companion_a", "companion_b", "companion_c", "shared_child"}
    first = install_release_manifest(
        manifest=data, packs_root=root, core_root=core, selected_roots=(external,),
        consent=lambda preview: previews.append(preview) or True, refresh=accepted_refresh)
    assert first.revision == 1
    assert set(first.paths) == expected
    assert set(first.default_addons.pack_ids) == expected
    assert first.default_addons.skipped == (("ordinary_host", "missing", "missing_approved_pin"),)
    assert ("shared_child", "companion_a") in first.default_addons.soft_cycles
    assert set(read_group(root).admissions) == expected
    assert len(previews) == 1
    assert set(previews[0]["packs"]) == expected
    assert previews[0]["packs"]["companion_b"]["permissions"] == [
        {"id": "network", "reason": "Fixture network declaration."}]
    for pack_id in expected:
        change = previews[0]["packs"][pack_id]
        pin = read_pin(first.paths[pack_id] / "PIN")
        assert pin["commit"] == repo.commit
        assert pin["digest"] == data["packs"][pack_id]["digest"] == change["after_digest"]
        assert pin["origin"] == "default"
        assert change["after"] == pin
    assert {p.relative_to(external): p.read_bytes() for p in external.rglob("*") if p.is_file()} == external_bytes
    second = install_release_manifest(
        manifest=data, packs_root=root, core_root=core, selected_roots=(external,), refresh=accepted_refresh)
    assert second.default_addons == first.default_addons
    assert set(second.paths) == expected
    assert second.revision == 2


def test_release_companion_disable_tombstone_survives_reconcile_rollback_and_explicit_readd(tmp_path):
    repo, core, external, _, data = _companion_release_fixture(tmp_path)
    root = tmp_path / "Astrid" / "packs"
    context = {"core_root": core, "selected_roots": (external,)}
    install_release_manifest(manifest=data, packs_root=root, **context)
    install_group(source=repo.bare, packs={}, packs_root=root, python_packages={},
                  remove=("companion_b",), **context)
    assert read_group(root).removals == ("companion_b",)
    assert "companion_b" not in read_group(root).paths
    rollback_group(packs_root=root, **context)
    assert read_group(root).removals == ("companion_b",)
    assert "companion_b" not in read_group(root).paths
    result = install_release_manifest(manifest=data, packs_root=root, **context)
    assert "companion_b" not in result.paths
    assert ("builtin_host", "companion_b", "removed") in result.default_addons.skipped
    assert ("ordinary_host", "companion_b", "removed") in result.default_addons.skipped
    assert read_group(root).removals == ("companion_b",)
    # A deliberate explicit add, not an automatic companion, clears the opt-out.
    install_group(source=repo.bare, revision=repo.commit, packs={"companion_b": "companion_b"},
                  packs_root=root, python_packages={}, origin="user", **context)
    assert read_group(root).removals == ()
    before = {p.relative_to(root / "companion_b"): p.read_bytes()
              for p in (root / "companion_b").rglob("*") if p.is_file()}
    result = install_release_manifest(manifest=data, packs_root=root, **context)
    assert "companion_b" in result.paths
    assert "companion_b" not in result.default_addons.pack_ids
    assert read_pin(result.paths["companion_b"] / "PIN")["origin"] == "user"
    assert {p.relative_to(result.paths["companion_b"]): p.read_bytes()
            for p in result.paths["companion_b"].rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("failure", ["bad_pin", "declined", "before_swap"])
def test_release_companion_refusal_preserves_entire_collection(tmp_path, failure):
    from tests.core.pack.test_transaction import tree_snapshot

    repo, core, external, _, data = _companion_release_fixture(tmp_path)
    root = tmp_path / "Astrid" / "packs"
    context = {"core_root": core, "selected_roots": (external,)}
    install_release_manifest(manifest=data, packs_root=root, **context)
    before = tree_snapshot(root)
    previews = []

    def consent(preview):
        previews.append(preview)
        return failure != "declined"

    def boundary(phase):
        if failure == "before_swap" and phase == "before_swap":
            raise RuntimeError("fixture interrupted before swap")

    if failure == "bad_pin":
        data["packs"]["shared_child"]["digest"] = "0" * 64
    with pytest.raises(RuntimeError if failure == "before_swap" else PackInstallError) as caught:
        install_release_manifest(manifest=data, packs_root=root, consent=consent,
                                 boundary=boundary, **context)
    if failure == "bad_pin":
        assert caught.value.code == "pin_mismatch"
        assert previews == []
    elif failure == "declined":
        assert caught.value.code == "user_cancelled"
        assert len(previews) == 1
    else:
        assert len(previews) == 1
    assert tree_snapshot(root) == before


@pytest.mark.parametrize("roots", [["unknown"], ["alpha", "alpha"], "alpha", [1]])
def test_release_requested_packs_requires_unique_approved_ids(tmp_path, roots):
    repo = Repository(tmp_path / "repository")
    data = release(repo, "alpha", "shared")
    data["requested_packs"] = roots
    root = tmp_path / "Astrid" / "packs"
    with pytest.raises(PackInstallError) as caught:
        install_release_manifest(manifest=data, packs_root=root)
    assert caught.value.code == "invalid_release_manifest"
    assert not root.exists()


def test_release_companions_can_select_from_builtin_host_without_external_roots(tmp_path):
    from tests.core.pack.test_transaction import manifest

    repo = Repository(tmp_path / "source")
    core = tmp_path / "bundled"
    builtin = core / "builtin_host"
    builtin.mkdir(parents=True)
    (builtin / "pack.yaml").write_text(
        manifest("builtin_host") + "default_addons: [toolkit]\n", encoding="utf-8")
    toolkit = repo.work / "toolkit"
    toolkit.mkdir()
    (toolkit / "pack.yaml").write_text(manifest("toolkit", ("builtin_host",)), encoding="utf-8")
    repo.publish()
    data = {
        "requested_packs": [],
        "packs": {"toolkit": {"repo": str(repo.bare), "commit": repo.commit,
                             "digest_rule": "pack-tree-v1", "digest": pack_digest(toolkit)}},
    }
    result = install_release_manifest(manifest=data, packs_root=tmp_path / "Astrid" / "packs", core_root=core)
    assert set(result.paths) == {"toolkit"}
    assert result.default_addons.pack_ids == ("toolkit",)
    assert result.default_addons.skipped == ()
    assert read_pin(result.paths["toolkit"] / "PIN")["digest"] == data["packs"]["toolkit"]["digest"]


@pytest.mark.parametrize("selected", [True, False], ids=["selected", "candidate"])
@pytest.mark.parametrize("requested,accepted", [
    (None, True), (["shared", "alpha"], True), (["alpha"], True), ([], True),
], ids=["implicit-all", "explicit-all", "subset", "empty"])
def test_installed_release_manifest_enforces_complete_requested_pins(
        tmp_path, monkeypatch, selected, requested, accepted):
    """The installed authority boundary keeps recovery's all-pins contract.

    This is a unit fixture for the module context, not an installed-interpreter
    claim. Manifest, version, pointer and path validation execute unchanged.
    The source-checkout companion tests above retain their subset semantics.
    """
    import json
    from types import SimpleNamespace

    from runtime_protocol import platform

    from astrid.core.pack import release_manifest
    from astrid.installer.core import Version
    from astrid.installer.tools import DEFAULT_OMP_SOURCE

    root = tmp_path / "program"
    folder = root / "versions" / "fixture"
    prefix = folder / "py"
    module = prefix / "lib" / "astrid" / "core" / "pack" / "release_manifest.py"
    module.parent.mkdir(parents=True)
    module.write_bytes(Path(release_manifest.__file__).read_bytes())
    python = prefix / "python"
    python.touch()
    version = Version(folder, python, folder / "profile", {}, release=16)
    data = {
        "schema_version": 1, "release": 16,
        "agent": {"sha": "a" * 40}, "runtime": {"sha": "b" * 40},
        "tools": {name: {"version": value} for name, value in (
            ("uv", "0.11.32"), ("python", "3.11.13"), ("bun", "1.3.14"),
            ("node", "20.19.4"), ("ffmpeg", "7.0.2"))},
        "packs": {name: {"repo": "https://github.com/example/packs.git",
                          "commit": "c" * 40, "digest_rule": "pack-tree-v1",
                          "digest": "d" * 64} for name in ("alpha", "shared")},
    }
    data["tools"]["omp"] = {"source": DEFAULT_OMP_SOURCE}
    if requested is not None:
        data["requested_packs"] = requested
    (folder / "manifest.json").write_text(json.dumps(data), encoding="utf-8")
    (folder / "version.json").write_text(json.dumps(version.document()), encoding="utf-8")
    (root / "current").write_text("fixture\n", encoding="utf-8")
    for path in (root, root / "versions", folder, prefix):
        platform.owner_only(path)
    for path in (folder / "manifest.json", folder / "version.json", root / "current"):
        platform.owner_only(path)
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    monkeypatch.setattr(release_manifest, "sys", SimpleNamespace(prefix=str(prefix), executable=str(python)))
    monkeypatch.setattr(release_manifest, "__file__", str(module))

    if accepted:
        assert release_manifest.installed_release_manifest(selected=selected) == (folder, data)
    else:
        with pytest.raises(PackInstallError) as caught:
            release_manifest.installed_release_manifest(selected=selected)
        assert caught.value.code == "invalid_release_manifest"
        assert "must request every approved pack" in str(caught.value.__cause__)
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before

def test_h3_nkd_frozen_release_pin_group(tmp_path):
    """Real group transaction, local Git fixture (not the published source or installed venue)."""
    from astrid.core.pack.release_manifest import verify_release_default
    from tests.core.pack.test_defaults import Repository as DefaultRepository
    from tests.core.pack.test_transaction import tree_snapshot

    from tests.core.pack.test_defaults import HOST_PACKAGES, stage_default_group

    repo = DefaultRepository(tmp_path / "source")
    repo.write_pack("astrid_motion", "synthetic motion control, not the released motion pack\n")
    stage_default_group(repo)
    repo.publish()
    data = repo.defaults_manifest(("astrid_motion", "steerable_motion", "nkd"))
    root = tmp_path / "Astrid/packs"
    previews, receipts = [], []
    result = install_release_manifest(
        manifest=data, packs_root=root, python_packages=HOST_PACKAGES,
        consent=lambda preview: previews.append(preview) or True,
        on_prepared=receipts.append)
    assert result.revision == 1
    assert set(result.paths) == set(data["packs"])
    assert len(previews) == len(receipts) == 1
    assert set(previews[0]["packs"]) == set(data["packs"])
    assert receipts[0]["transaction_id"] == result.transaction_id
    assert receipts[0]["pack_ids"] == sorted(data["packs"])
    for pack_id, pin in data["packs"].items():
        installed = verify_release_default(root / pack_id, pin)
        assert receipts[0]["pins"][pack_id] == installed == previews[0]["packs"][pack_id]["after"]
    assert previews[0]["packs"]["nkd"]["permissions"] == []
    before = tree_snapshot(root)
    bad = {**data, "packs": {**data["packs"], "nkd": {
        **data["packs"]["nkd"], "digest": "0" * 64}}}
    with pytest.raises(PackInstallError) as failure:
        install_release_manifest(manifest=bad, packs_root=root, python_packages=HOST_PACKAGES)
    assert failure.value.code == "pin_mismatch"
    assert tree_snapshot(root) == before

    # Separate requested roots from approved candidates: the Steerable Motion host's
    # actual declaration is the only route by which the omitted root can join.
    soft_root = tmp_path / "soft/packs"
    soft = install_release_manifest(
        manifest={**data, "requested_packs": ["astrid_motion", "steerable_motion"]}, packs_root=soft_root, python_packages=HOST_PACKAGES)
    assert soft.default_addons.pack_ids == ("astrid_motion", "nkd", "steerable_motion")
    assert set(soft.paths) == set(data["packs"])
    install_group(source="", packs={}, packs_root=soft_root, python_packages=HOST_PACKAGES,
                  remove=("nkd",))
    opt_out = install_release_manifest(
        manifest={**data, "requested_packs": ["astrid_motion", "steerable_motion"]}, packs_root=soft_root, python_packages=HOST_PACKAGES)
    assert set(opt_out.paths) == {"astrid_motion", "steerable_motion"}
    assert ("steerable_motion", "nkd", "removed") in opt_out.default_addons.skipped
    assert read_group(soft_root).removals == ("nkd",)


def test_stock_group_is_repinned_to_one_commit_as_a_whole(tmp_path: Path) -> None:
    """Host, nkd and dials move together or not at all; a split-commit manifest is refused untouched."""
    from tests.helpers.steerable_motion import host_packages
    from tests.packs.h3_av import stock_bundle as sb

    source = sb.StockSource(tmp_path / "source")
    source.write("user_owned", "unrelated\n")
    source.stage_stock()
    first = source.publish()
    root = tmp_path / "Astrid" / "packs"
    manifest = sb.pinned_manifest(source, sb.CONSUMERS[0])
    assert {pin["commit"] for pin in manifest["packs"].values()} == {first}
    sb.install(manifest, root)
    install_group(source=source.bare.as_uri(), revision=first, packs={"user_owned": "user_owned"},
                  packs_root=root, python_packages=host_packages(), core_root=sb.CORE_ROOT, origin="user")
    before = read_group(root)
    user = pack_digest(root / "user_owned")

    for pack_id in ("steerable_motion", "nkd"):
        readme = source.work / pack_id / "README.md"
        readme.write_text(readme.read_text(encoding="utf-8") + "\nrepinned\n", encoding="utf-8")
    second = source.publish()
    repinned = sb.pinned_manifest(source, sb.CONSUMERS[0])
    for pack_id in ("steerable_motion", "nkd"):
        repinned["packs"][pack_id]["digest"] = pack_digest(source.work / pack_id)

    split = {**repinned, "packs": {**repinned["packs"], "dials": {**repinned["packs"]["dials"], "commit": first}}}
    with pytest.raises(PackInstallError) as refusal:
        sb.install(split, root)
    assert refusal.value.code == "invalid_release_manifest"
    assert read_group(root).revision == before.revision

    sb.install(repinned, root)
    after = read_group(root)
    assert after.revision == before.revision + 1
    assert {read_pin(root / pack_id / "PIN")["commit"] for pack_id in sb.STOCK} == {second}
    assert pack_digest(root / "dials") == sb.baseline()["packs"]["dials"]["digest"]
    assert pack_digest(root / "steerable_motion") != sb.baseline()["packs"]["steerable_motion"]["digest"]
    assert pack_digest(root / "user_owned") == user
    assert read_pin(root / "user_owned" / "PIN")["origin"] == "user"


@pytest.mark.parametrize("consumer", CONSUMERS)
def test_every_consumer_installs_the_recorded_flat_distribution_without_a_scratch_commit(tmp_path: Path, consumer: str) -> None:
    """Each consumer row and the CP-8 stage resolve one retrievable flat commit and install exactly it."""
    from astrid.core.pack.release_manifest import verify_release_default
    from tests.packs.h3_av import stock_bundle as sb

    recorded = sb.baseline()["distribution"]
    distribution = sb.Distribution(tmp_path)
    # The revision is the recorded one: flat, three packs, no reviewed-source layout, the baseline's tree.
    assert distribution.commit == recorded["commit"] and recorded["tree"] == sb.baseline()["group_tree"]
    assert sb._git(distribution.bare, "rev-parse", f"{distribution.commit}^{{tree}}") == recorded["tree"]
    assert {path.split("/")[0] for path in distribution.listing()} == set(sb.STOCK)
    assert not any(path.startswith("subpacks/") for path in distribution.listing())
    assert recorded["commit"] != sb.baseline()["source"]["base"]["commit"]

    manifest = sb.distribution_manifest(distribution, consumer)
    assert {pin["commit"] for pin in manifest["packs"].values()} == {recorded["commit"]}
    assert {pin["repo"] for pin in manifest["packs"].values()} == {str(distribution.bare)}
    root = tmp_path / "Astrid" / "packs"
    sb.install(manifest, root)

    published = sb.baseline()["packs"]
    assert set(read_group(root).paths) == set(sb.STOCK)
    for pack_id in sb.STOCK:
        assert pack_digest(root / pack_id) == published[pack_id]["digest"]
        assert verify_release_default(root / pack_id, manifest["packs"][pack_id])["origin"] == "default"
        pin = read_pin(root / pack_id / "PIN")
        assert (pin["commit"], pin["origin"]) == (recorded["commit"], "default")
    assert sb.measure(tmp_path / "again")["group_tree"] == recorded["tree"]


def test_a_mixed_or_unretrievable_distribution_revision_is_refused_untouched(tmp_path: Path) -> None:
    """One pack at another revision, a wrong digest, or the reviewed source commit installs nothing."""
    from tests.packs.h3_av import stock_bundle as sb

    distribution = sb.Distribution(tmp_path)
    consumer = sb.CONSUMERS[0]
    manifest = sb.distribution_manifest(distribution, consumer)
    # A later flat revision of the same repository: only nkd's README differs.
    work = tmp_path / "later"
    sb._git(tmp_path, "clone", "-q", str(distribution.bare), str(work))
    readme = work / "nkd" / "README.md"
    readme.write_text(readme.read_text(encoding="utf-8") + "\nlater\n", encoding="utf-8")
    sb._git(work, "-c", "user.name=Later", "-c", "user.email=later@example.invalid", "commit", "-q", "-am", "later")
    later = sb._git(work, "rev-parse", "HEAD")
    sb._git(work, "push", "-q", "origin", "HEAD:refs/heads/main")
    assert later != distribution.commit

    mixed = {**manifest, "packs": {**manifest["packs"], "nkd": {**manifest["packs"]["nkd"], "commit": later,
                                                                 "digest": pack_digest(work / "nkd")}}}
    wrong = {**manifest, "packs": {**manifest["packs"], "dials": {**manifest["packs"]["dials"], "digest": "0" * 64}}}
    source = sb.baseline()["source"]["base"]["commit"]
    reviewed = {**manifest, "packs": {pack_id: {**pin, "commit": source} for pack_id, pin in manifest["packs"].items()}}
    for index, (refused, code) in enumerate(((mixed, "invalid_release_manifest"), (wrong, "pin_mismatch"),
                                             (reviewed, "unreachable_revision"))):
        root = tmp_path / f"refused-{index}" / "packs"
        with pytest.raises(PackInstallError) as refusal:
            sb.install(refused, root)
        assert refusal.value.code == code
        assert not root.exists() or not read_group(root).paths

    # The same manifest at the one recorded commit installs, so the refusals above were about the pins alone.
    root = tmp_path / "ok" / "packs"
    sb.install(manifest, root)
    assert set(read_group(root).paths) == set(sb.STOCK)


def test_the_stock_children_differ_from_the_reviewed_source_only_by_recorded_edits() -> None:
    """Every difference between a flat child and its upstream subpack is named in source.json; nothing else."""
    from tests.packs.h3_av import stock_bundle as sb

    record = sb.source_record()
    seen: set[str] = set()
    for child in sb.CHILDREN:
        upstream = record["upstream_blobs"][child]
        actual = {path.relative_to(sb.BUNDLE / child).as_posix(): sb.blob_id(path.read_bytes())
                  for path in (sb.BUNDLE / child).rglob("*") if path.is_file() and "__pycache__" not in path.parts}
        differing = {path for path in upstream.keys() | actual.keys() if upstream.get(path) != actual.get(path)}
        declared = {key.split("/", 1)[1] for key in (*record["changes"], *record["omitted"]) if key.split("/", 1)[0] == child}
        assert differing == declared, (child, sorted(differing ^ declared))
        seen |= {f"{child}/{path}" for path in declared}
        # The recorded upstream blobs are the recorded upstream tree.
        assert sb.tree_id(upstream) == record["trees"][child]
    assert seen == {*record["changes"], *record["omitted"]}
    # Edits to content are the two admission changes; the rest of the difference is dropped pack-local tests.
    assert all(Path(key).name.startswith(("test_", "conftest")) for key in record["omitted"])
    assert {key for key in record["changes"]} == {
        "nkd/extensions/steerable_motion.provider/nkd.yaml", "dials/pack.yaml", "dials/comfy_nodes/__init__.py"}
