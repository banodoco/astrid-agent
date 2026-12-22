"""The installed stock group: Steerable Motion host, NKD and Dials (Plan 141 / EX-5).

Each test installs the flat bundle through the real release-manifest and group
transactions into a scratch collection, then checks what is installed against the
published ``installed-baseline.json``. Nothing here derives a pin from the tree it checks.
"""
from __future__ import annotations

import json
import subprocess
from importlib import metadata
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.generation.vibecomfy_dependency import (
    VIBECOMFY_CHECKOUT_ENV, VIBECOMFY_ENGINE_REVISION, VibeComfyDependencyError, configured_vibecomfy_checkout)
from astrid.core.pack import load_pack_manifest
from astrid.core.pack.defaults import select_default_addons
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.release_manifest import verify_release_default
from astrid.core.pack.transaction import install_group, read_group, rollback_group
from tests.helpers.steerable_motion import HOST, host_packages
from tests.packs.h3_av import stock_bundle as sb
from tests.packs.h3_av.stock_bundle import CHILDREN, CONSUMERS, STOCK, StockSource

RETIRED_CHILD = "h3_nkd_steering"
#: Named by the host's ``default_addons`` and never pinned: the group has no RAMP, context-smashing or Tessera.
UNPINNED = ("context_smashing", "ramp")


def _install(manifest, root, **options):
    return sb.install(manifest, root, **options)


def _group(tmp: Path, name: str) -> tuple[StockSource, Path]:
    source = StockSource(tmp / name)
    return source, tmp / name / "Astrid" / "packs"


def _lanpaint(root: Path) -> list[str]:
    """Every installed file or dependency naming LanPaint.

    Markdown may still say the archived workflows are gone; no name, manifest, code, graph or
    group record may carry one.
    """
    hits = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if "lanpaint" in relative.lower():
            hits.append(relative)
        elif path.is_file() and not path.is_symlink() and path.suffix != ".md" \
                and "lanpaint" in path.read_bytes().decode("utf-8", "replace").lower():
            hits.append(relative)
    return hits


@pytest.fixture(scope="module")
def stock(tmp_path_factory):
    """One clean install of the baseline pins, shared by the read-only tests."""
    tmp = tmp_path_factory.mktemp("stock-group")
    source, root = _group(tmp, "fresh")
    source.stage_stock()
    source.publish()
    manifest = sb.pinned_manifest(source, CONSUMERS[0])
    _install(manifest, root)
    return SimpleNamespace(source=source, root=root, manifest=manifest, tmp=tmp)


# --- the bundle and its published baseline ----------------------------------------------


def test_the_bundle_is_three_flat_packs_with_no_embedded_child_content():
    for pack_id in STOCK:
        folder = sb.SOURCES[pack_id]
        manifests = sorted(path.relative_to(folder).as_posix() for path in folder.rglob("pack.yaml"))
        assert manifests == ["pack.yaml"], f"{pack_id} embeds another pack"
        assert load_pack_manifest(folder / "pack.yaml").to_dict()["id"] == pack_id
        names = [path.name for path in folder.rglob("*") if path.is_file()]
        assert not [name for name in names if name.startswith("test_") or name == "conftest.py"], pack_id
    host = sb.SOURCES[HOST]
    assert not {"subpacks", *CHILDREN} & {path.name for path in host.rglob("*")}
    assert not {path.name for path in sb.BUNDLE.iterdir()} - {*CHILDREN, "source.json"}


def test_the_stock_group_depends_on_no_ramp_or_tessera():
    for pack_id in STOCK:
        manifest = load_pack_manifest(sb.SOURCES[pack_id] / "pack.yaml").to_dict()
        declared = set(manifest["dependencies"].get("packs", ()))
        assert declared <= {HOST, "vibecomfy"}, (pack_id, declared)
    forbidden = {"ramp", "tessera"}
    for pack_id in STOCK:
        assert not forbidden & {path.name.lower() for path in sb.SOURCES[pack_id].rglob("*")}


def test_the_published_baseline_is_the_committed_bundle_at_one_tree(tmp_path):
    measured = sb.measure(tmp_path)
    published = sb.baseline()
    assert published["packs"] == measured["packs"]
    assert published["group_tree"] == measured["group_tree"]
    assert set(published["packs"]) == set(STOCK)
    assert published["digest_rule"] == "pack-tree-v1"
    assert set(published["excluded"]) == {"ramp", "context_smashing", "tessera"}
    assert set(published["consumers"]) == set(CONSUMERS)


@pytest.mark.parametrize("consumer", CONSUMERS)
def test_every_consumer_resolves_the_published_pins_never_a_scratch_pin(consumer, stock):
    pins = sb.resolve(consumer)
    published = sb.baseline()["packs"]
    assert set(pins) == set(STOCK)
    for pack_id, pin in pins.items():
        assert pin["digest"] == published[pack_id]["digest"] and pin["tree"] == published[pack_id]["tree"]
        assert len(pin["digest"]) == 64 and len(pin["tree"]) == 40
        # The pin is the content a scratch install reproduces, but it is not read from it.
        assert pack_digest(stock.root / pack_id) == pin["digest"]
        installed = {"repo": str(stock.source.bare), "commit": stock.source.commit,
                     "digest_rule": pin["digest_rule"], "digest": pin["digest"]}
        assert verify_release_default(stock.root / pack_id, installed)["origin"] == "default"


# --- the installed group ---------------------------------------------------------------


def test_one_install_pins_host_nkd_and_dials_at_one_commit(stock):
    state = read_group(stock.root)
    assert set(state.paths) == set(STOCK) and state.removals == ()
    pins = {pack_id: read_pin(stock.root / pack_id / "PIN") for pack_id in STOCK}
    assert {pin["commit"] for pin in pins.values()} == {stock.source.commit}
    assert {pin["origin"] for pin in pins.values()} == {"default"}
    assert {pin["digest"] for pin in pins.values()} == {sb.baseline()["packs"][pack_id]["digest"] for pack_id in STOCK}
    for pack_id in STOCK:
        # The group transaction adds only its own PIN and the admitted ``.build`` record.
        installed = {path.relative_to(stock.root / pack_id).as_posix() for path in (stock.root / pack_id).rglob("*")
                     if path.is_file() and path.name != "PIN" and ".build" not in path.parts}
        staged = {path.relative_to(sb.SOURCES[pack_id]).as_posix() for path in sb.SOURCES[pack_id].rglob("*")
                  if path.is_file() and "__pycache__" not in path.parts}
        assert installed == staged, pack_id


def test_a_fresh_install_carries_no_lanpaint_file_or_dependency(stock):
    assert _lanpaint(stock.root) == []
    assert not {"ramp", "tessera", "context_smashing", "h3_av", RETIRED_CHILD} & set(read_group(stock.root).paths)


def test_the_retired_job_is_refused_before_dispatch(stock, monkeypatch, tmp_path):
    from astrid.core.execution.executor.registry import load_default_registry

    registry = load_default_registry(project_root=tmp_path / "project", extra_pack_roots=(str(stock.root),))
    assert registry.get("nkd.media_curve").metadata["source_pack"] == "nkd"

    def forbidden(*_args, **_kwargs):
        raise AssertionError("a retired job must be refused before anything is launched")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(subprocess, "run", forbidden)
    for retired in ("h3_av.transform", "h3_nkd_steering.media_curve"):
        with pytest.raises(KeyError, match="unknown executor"):
            registry.get(retired)


# --- the four ways the group is not satisfied, one at a time -----------------------------


def _refused(tmp_path, **options):
    """Install the baseline pins under one changed condition; return the refusal and the collection."""
    source, root = _group(tmp_path, "refused")
    source.stage_stock()
    source.publish()
    with pytest.raises(PackInstallError) as refusal:
        _install(sb.pinned_manifest(source, CONSUMERS[0]), root, **options)
    return refusal.value, root


def _published(root: Path) -> bool:
    return root.exists() and bool(read_group(root).paths)


def test_a_missing_pack_is_refused_whole(tmp_path):
    empty = tmp_path / "no-core-packs"
    empty.mkdir()
    refusal, root = _refused(tmp_path, core_root=empty)
    assert refusal.code == "missing_dep" and "Missing: vibecomfy" in str(refusal)
    assert not _published(root)


def test_a_missing_sdk_is_refused_whole(tmp_path):
    packages = {name: version for name, version in host_packages().items() if name != "vibecomfy"}
    refusal, root = _refused(tmp_path, python_packages=packages)
    assert refusal.code == "missing_python" and "is missing from the locked interpreter" in str(refusal)
    assert "incompatible" not in str(refusal)
    assert not _published(root)


def test_an_incompatible_sdk_is_refused_whole(tmp_path, monkeypatch):
    site = tmp_path / "older-sdk"
    info = site / "vibecomfy-2.7.0.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text("Metadata-Version: 2.1\nName: vibecomfy\nVersion: 2.7.0\n", encoding="utf-8")
    monkeypatch.syspath_prepend(str(site))
    assert metadata.version("vibecomfy") == "2.7.0"
    refusal, root = _refused(tmp_path, python_packages={**host_packages(), "vibecomfy": "2.7.0"})
    assert refusal.code == "missing_python" and "incompatible with locked version '2.7.0'" in str(refusal)
    assert "is missing" not in str(refusal)
    assert not _published(root)


def test_a_matching_distribution_with_the_wrong_engine_source_is_refused_on_its_own(stock, tmp_path):
    """The distribution check passed (the shared install above), so only the engine source can fail."""
    assert metadata.version("vibecomfy") == host_packages()["vibecomfy"]
    assert set(read_group(stock.root).paths) == set(STOCK)

    checkout = tmp_path / "vibecomfy-checkout"
    (checkout / "vibecomfy").mkdir(parents=True)
    (checkout / "vibecomfy" / "__init__.py").write_text("", encoding="utf-8")
    for args in (("init", "-q", "-b", "main"), ("config", "user.name", "t"), ("config", "user.email", "t@example.invalid"),
                 ("add", "-A"), ("commit", "-q", "-m", "wrong engine source")):
        subprocess.run(["git", "-C", str(checkout), *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    head = subprocess.run(["git", "-C", str(checkout), "rev-parse", "HEAD"], check=True, text=True,
                          stdout=subprocess.PIPE).stdout.strip()
    assert head != VIBECOMFY_ENGINE_REVISION

    assert configured_vibecomfy_checkout({}) is None
    with pytest.raises(VibeComfyDependencyError, match="must resolve to VibeComfy revision"):
        configured_vibecomfy_checkout({VIBECOMFY_CHECKOUT_ENV: str(checkout)})
    # The refusal leaves the installed group exactly as the baseline published it.
    for pack_id in STOCK:
        assert pack_digest(stock.root / pack_id) == sb.baseline()["packs"][pack_id]["digest"]


# --- upgrade: migrated NKD, unrelated subtrees, retained opt-outs ---------------------------


def _bundled_era(tmp: Path, name: str):
    """A collection a prior release left behind: its default NKD child and one user pack."""
    source, root = _group(tmp, name)
    source.write(RETIRED_CHILD, "retired default child\n")
    source.publish()
    _install(source.manifest((RETIRED_CHILD,)), root, python_packages={})
    install_group(source=source.bare.as_uri(), revision=source.commit, packs={"user_owned": "user_owned"},
                  packs_root=root, python_packages={}, origin="user")
    return source, root


def _upgrade_manifest(source: StockSource) -> dict:
    import shutil

    shutil.rmtree(source.work / RETIRED_CHILD)
    source.stage_stock()
    source.publish()
    return sb.pinned_manifest(source, CONSUMERS[0])


def test_the_upgrade_migrates_nkd_and_leaves_unrelated_subtrees_unchanged(tmp_path):
    source, root = _bundled_era(tmp_path, "upgrade")
    user_before = sb.tree_bytes(root / "user_owned")
    user_digest = pack_digest(root / "user_owned")
    era = read_group(root)

    _install(_upgrade_manifest(source), root)

    state = read_group(root)
    assert state.revision == era.revision + 1
    assert set(state.paths) == {*STOCK, "user_owned"} and state.removals == ()
    assert not (root / RETIRED_CHILD).exists()
    published = sb.baseline()["packs"]
    for pack_id in STOCK:
        assert pack_digest(root / pack_id) == published[pack_id]["digest"]
        assert read_pin(root / pack_id / "PIN")["origin"] == "default"
    assert sb.tree_bytes(root / "user_owned") == user_before
    assert pack_digest(root / "user_owned") == user_digest
    assert read_pin(root / "user_owned" / "PIN")["origin"] == "user"
    assert _lanpaint(root) == []


def test_a_declined_nkd_stays_declined_under_its_new_id_and_a_declined_dials_stays_declined(tmp_path):
    source, root = _bundled_era(tmp_path, "optout")
    install_group(source="", packs={}, packs_root=root, python_packages={}, remove=(RETIRED_CHILD,))
    manifest = _upgrade_manifest(source)

    _install(manifest, root)
    assert set(read_group(root).paths) == {HOST, "dials", "user_owned"}
    assert read_group(root).removals == ("nkd",)
    install_group(source="", packs={}, packs_root=root, python_packages=host_packages(), core_root=sb.CORE_ROOT,
                  remove=("dials",))
    assert read_group(root).removals == ("dials", "nkd")

    before = sb.packs_bytes(root)
    _install(manifest, root)
    assert sb.packs_bytes(root) == before
    assert set(read_group(root).paths) == {HOST, "user_owned"}
    assert read_group(root).removals == ("dials", "nkd")
    assert pack_digest(root / HOST) == sb.baseline()["packs"][HOST]["digest"]


# --- rollback and the reopened project -------------------------------------------------


def test_rollback_restores_the_baseline_pair_and_the_old_project_runs_its_stock_fixture(tmp_path):
    source, root = _group(tmp_path, "rollback")
    source.stage_stock()
    source.publish()
    manifest = sb.pinned_manifest(source, CONSUMERS[0])
    _install(manifest, root)
    baseline_bytes = {pack_id: sb.tree_bytes(root / pack_id) for pack_id in STOCK}

    project = tmp_path / "project"
    record = sb.make_project(project, root)
    project_bytes = sb.tree_bytes(project)
    assert set(record["requests"]) == {"image-guided-speech.json", "rectangle-edit.json"}
    stock_run = sb.run_stock_fixture(root, project)
    assert {row["passes"] for row in stock_run.values()} == {1}

    # A newer release replaces the host and NKD; the project still opens against it.
    (source.work / HOST / "README.md").write_text(
        (source.work / HOST / "README.md").read_text(encoding="utf-8") + "\nnewer\n", encoding="utf-8")
    (source.work / "nkd" / "README.md").write_text(
        (source.work / "nkd" / "README.md").read_text(encoding="utf-8") + "\nnewer\n", encoding="utf-8")
    source.publish()
    newer = sb.pinned_manifest(source, CONSUMERS[0])
    for pack_id in (HOST, "nkd"):
        newer["packs"][pack_id]["digest"] = pack_digest(source.work / pack_id)
    _install(newer, root)
    assert pack_digest(root / HOST) != sb.baseline()["packs"][HOST]["digest"]
    assert sb.run_stock_fixture(root, project) == stock_run

    rollback_group(packs_root=root, python_packages=host_packages(), core_root=sb.CORE_ROOT)

    for pack_id in STOCK:
        assert sb.tree_bytes(root / pack_id) == baseline_bytes[pack_id], pack_id
        assert pack_digest(root / pack_id) == sb.baseline()["packs"][pack_id]["digest"]
        assert verify_release_default(root / pack_id, manifest["packs"][pack_id])["origin"] == "default"
    assert sb.tree_bytes(project) == project_bytes
    reopened = json.loads((project / "project.json").read_text(encoding="utf-8"))
    assert reopened["packs"] == {pack_id: sb.baseline()["packs"][pack_id]["digest"] for pack_id in STOCK}
    assert sb.run_stock_fixture(root, project) == stock_run


# --- the frozen Release 17 Q4 cases ---------------------------------------------------


def test_q4_single_pass_promise_holds_for_the_installed_stock_host(stock, tmp_path):
    project = tmp_path / "single-pass"
    sb.make_project(project, stock.root)
    rows = sb.run_stock_fixture(stock.root, project)
    assert rows.keys() == {"image-guided-speech.json", "rectangle-edit.json"}
    assert all(row["passes"] == 1 and len(row["digest"]) == 64 for row in rows.values())


def test_q4_default_nkd_is_selected_by_the_installed_host_and_an_opt_out_wins(stock):
    host = load_pack_manifest(stock.root / HOST / "pack.yaml").to_dict()
    nkd = load_pack_manifest(stock.root / "nkd" / "pack.yaml").to_dict()
    dials = load_pack_manifest(stock.root / "dials" / "pack.yaml").to_dict()
    assert sorted(host["default_addons"]) == sorted(["nkd", "dials", *UNPINNED])
    assert nkd["dependencies"]["packs"] == [HOST, "vibecomfy"] and dials["dependencies"]["packs"] == [HOST]
    pins = {pack_id: {**stock.manifest["packs"][pack_id]} for pack_id in CHILDREN}
    args = dict(requested=(), hosts={HOST: host}, approved_pins=pins,
                staged={"nkd": (nkd, pins["nkd"]), "dials": (dials, pins["dials"])},
                source=pins["nkd"]["repo"], revision=pins["nkd"]["commit"], origin="default",
                installed_origins={HOST: "default"})
    unpinned = {(HOST, name, "missing_approved_pin") for name in UNPINNED}

    chosen = select_default_addons(**args)
    assert set(chosen.pack_ids) == set(CHILDREN) and set(chosen.skipped) == unpinned
    assert chosen.soft_cycles == ()
    declined = select_default_addons(**args, removed=frozenset({"nkd"}))
    assert declined.pack_ids == ("dials",)
    assert set(declined.skipped) == {*unpinned, (HOST, "nkd", "removed")}
    assert select_default_addons(**{**args, "approved_pins": {}, "staged": {}}).pack_ids == ()


def test_q4_removal_with_a_shared_provider_still_required_keeps_the_host(tmp_path):
    source, root = _group(tmp_path, "removal")
    source.stage_stock()
    source.publish()
    _install(sb.pinned_manifest(source, CONSUMERS[0]), root)
    options = dict(source="", packs={}, packs_root=root, python_packages=host_packages(), core_root=sb.CORE_ROOT)
    before, revision = sb.packs_bytes(root), read_group(root).revision

    # Both children still need the host's provider point, so the host cannot go first.
    with pytest.raises(PackInstallError) as refusal:
        install_group(**options, remove=(HOST,))
    assert refusal.value.code == "missing_dep" and HOST in str(refusal.value)
    assert sb.packs_bytes(root) == before and read_group(root).revision == revision

    # Removing one child leaves the provider and the other child intact; the host is still required.
    install_group(**options, remove=("nkd",))
    assert set(read_group(root).paths) == {HOST, "dials"} and read_group(root).removals == ("nkd",)
    with pytest.raises(PackInstallError) as refusal:
        install_group(**options, remove=(HOST,))
    assert refusal.value.code == "missing_dep"
    assert pack_digest(root / HOST) == sb.baseline()["packs"][HOST]["digest"]
    assert pack_digest(root / "dials") == sb.baseline()["packs"]["dials"]["digest"]

    # Only when no child still needs it can the host be removed.
    install_group(**options, remove=("dials", HOST))
    assert set(read_group(root).paths) == set()
    assert set(read_group(root).removals) == {HOST, "dials", "nkd"}
