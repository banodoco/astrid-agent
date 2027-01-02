"""Release-manifest default installs compose through the real group transaction."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from astrid.core.pack.defaults import install_defaults, load_release_manifest
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.transaction import read_group
from tests.helpers.steerable_motion import host_packages


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


def pack_manifest(pack_id: str) -> str:
    return (f"schema_version: 3\nid: {pack_id}\nname: {pack_id}\nversion: 1.0.0\n"
            'pack_api: "2.0"\ndocumentation: {kind: none, reason: Fixture.}\n')


ROOT = Path(__file__).resolve().parents[3]
#: The stock default group is the Steerable Motion host and its NKD companion. The
#: host snapshot is the pinned flat copy; the NKD companion is a conforming
#: metadata-only fixture because the pinned flat ``nkd`` snapshot is not yet
#: installable through the group transaction.
HOST_SNAPSHOT = ROOT / "tests/fixtures/steerable_motion/steerable_motion"
#: The committed R19 companion snapshot (id ``nkd``). ``tests/fixtures/nkd_package/nkd``
#: never existed in this repository; the h3_nkd_package fixture is the released H3 id.
NKD_FIXTURE = ROOT / "tests/fixtures/steerable_motion/nkd"
HOST_PACKAGES = host_packages()
#: Named by the host's ``default_addons``; only ``nkd`` has an approved pin here.
UNPINNED_ADDONS = ("context_smashing", "dials", "ramp")


def stage_default_group(repo) -> None:
    """Copy the host snapshot and the NKD companion into a work repository."""
    shutil.copytree(HOST_SNAPSHOT, repo.work / "steerable_motion", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(NKD_FIXTURE, repo.work / "nkd")


class Repository:
    def __init__(self, root: Path):
        self.work = root / "work"
        self.bare = root / "source.git"
        self.work.mkdir(parents=True)
        git(self.work, "init", "-b", "main")
        git(self.work, "config", "user.name", "Defaults Test")
        git(self.work, "config", "user.email", "defaults@example.invalid")
        self.write_pack("default_one", "default v1\n")
        self.write_pack("default_two", "default two\n")
        self.write_pack("user_owned", "user data\n")
        self.commit = self.publish()
        git(root, "clone", "--bare", str(self.work), str(self.bare))

    def write_pack(self, pack_id: str, payload: str) -> None:
        root = self.work / pack_id
        root.mkdir(parents=True, exist_ok=True)
        (root / "pack.yaml").write_text(pack_manifest(pack_id), encoding="utf-8")
        (root / "payload.txt").write_text(payload, encoding="utf-8")

    def publish(self) -> str:
        git(self.work, "add", "-A")
        git(self.work, "commit", "-m", "fixture")
        self.commit = git(self.work, "rev-parse", "HEAD")
        if self.bare.exists():
            git(self.work, "push", str(self.bare), "HEAD:refs/heads/main")
        return self.commit

    def defaults_manifest(self, ids=("default_one", "default_two")) -> dict:
        packs = {}
        for pack_id in ids:
            packs[pack_id] = {
                "repo": str(self.bare),
                "commit": self.commit,
                "digest_rule": "pack-tree-v1",
                "digest": pack_digest(self.work / pack_id),
            }
        return {"agent": {"sha": "fixture"}, "packs": packs}


@pytest.fixture
def repo(tmp_path: Path) -> Repository:
    return Repository(tmp_path / "repository")


@pytest.fixture
def packs_root(tmp_path: Path) -> Path:
    return tmp_path / "Astrid" / "packs"


def accepted_refresh(**kwargs):
    return {"version": 1, "accepted": True,
            "revision": kwargs["committed_revision"], "reason": "ok"}


def test_release_defaults_install_as_one_group_and_record_default_provenance(repo, packs_root):
    result = install_defaults(repo.defaults_manifest(), packs_root=packs_root,
                              python_packages={}, refresh=accepted_refresh)

    assert result is not None
    snapshot = read_group(packs_root)
    assert set(snapshot.paths) == {"default_one", "default_two"}
    assert snapshot.transaction_id == result.transaction_id
    assert snapshot.revision == 1
    assert not snapshot.refresh_pending
    for pack_id, path in snapshot.paths.items():
        pin = read_pin(path / "PIN")
        assert pin["origin"] == "default"
        assert pin["commit"] == repo.commit
        assert pin["digest"] == repo.defaults_manifest()["packs"][pack_id]["digest"]
    durable_state = json.loads((packs_root / ".group.json").read_text(encoding="utf-8"))
    # No browser builds: each admission carries only its definitions-record binding.
    assert all(set(entry) >= {"definitionsDigest"} and "artifact_manifest" not in entry
               for entry in durable_state["admissions"].values())
    assert durable_state["removals"] == []


def test_defaults_leave_user_pack_untouched(repo, packs_root):
    from astrid.core.pack.transaction import install_group

    install_group(source=repo.bare, revision=repo.commit, packs={"user_owned": "user_owned"},
                  packs_root=packs_root, python_packages={}, origin="user")
    before = (packs_root / "user_owned" / "payload.txt").read_bytes()
    user_pin = read_pin(packs_root / "user_owned" / "PIN")

    install_defaults(repo.defaults_manifest(), packs_root=packs_root, python_packages={})

    snapshot = read_group(packs_root)
    assert set(snapshot.paths) == {"default_one", "default_two", "user_owned"}
    assert (snapshot.paths["user_owned"] / "payload.txt").read_bytes() == before
    assert read_pin(snapshot.paths["user_owned"] / "PIN") == user_pin


def test_failed_default_update_restores_previous_group_and_default_list(repo, packs_root):
    first = repo.defaults_manifest(("default_one",))
    initial = install_defaults(first, packs_root=packs_root, python_packages={})
    state_before = (packs_root / ".group.json").read_bytes()
    pin_before = read_pin(packs_root / "default_one" / "PIN")
    repo.write_pack("default_one", "default v2\n")
    repo.commit = repo.publish()
    update = repo.defaults_manifest(("default_one",))
    update["packs"]["default_one"]["digest"] = "0" * 64

    with pytest.raises(PackInstallError, match="expected digest"):
        install_defaults(update, packs_root=packs_root, python_packages={})

    assert (packs_root / ".group.json").read_bytes() == state_before
    assert read_group(packs_root).transaction_id == initial.transaction_id
    assert read_pin(packs_root / "default_one" / "PIN") == pin_before
    assert (packs_root / "default_one" / "payload.txt").read_text() == "default v1\n"


@pytest.mark.parametrize("mutate", [
    lambda value: value.update(packs=[]),
    lambda value: value["packs"].update(default_one={"repo": "x", "commit": "bad", "digest_rule": "pack-tree-v1", "digest": "0" * 64}),
    lambda value: value["packs"]["default_one"].update(digest_rule="other"),
])
def test_invalid_release_default_declarations_fail_closed(repo, packs_root, mutate):
    manifest = repo.defaults_manifest(("default_one",))
    mutate(manifest)
    with pytest.raises(PackInstallError) as failure:
        install_defaults(manifest, packs_root=packs_root, python_packages={})
    assert failure.value.code == "invalid_release_manifest"
    assert not packs_root.exists()


def test_release_manifest_uses_shared_json_yaml_parser(tmp_path):
    path = tmp_path / "release.yaml"
    path.write_text("schema_version: 1\npacks: {}\n", encoding="utf-8")
    assert load_release_manifest(path) == {"schema_version": 1, "packs": {}}


def test_default_pin_conflict_does_not_take_over_user_pack(repo, packs_root):
    from astrid.core.pack.transaction import install_group

    install_group(source=repo.bare, revision=repo.commit, packs={"default_one": "default_one"},
                  packs_root=packs_root, python_packages={}, origin="user")
    before = (packs_root / ".group.json").read_bytes()
    with pytest.raises(PackInstallError) as failure:
        install_defaults(repo.defaults_manifest(("default_one",)), packs_root=packs_root,
                         python_packages={})
    assert failure.value.code == "default_pin_conflict"
    assert (packs_root / ".group.json").read_bytes() == before


def test_user_removal_tombstone_survives_default_reconciliation(repo, packs_root):
    from astrid.core.pack.transaction import install_group

    install_defaults(repo.defaults_manifest(("default_one",)), packs_root=packs_root,
                     python_packages={})
    install_group(source=repo.bare, packs={}, packs_root=packs_root,
                  python_packages={}, remove=("default_one",))

    install_defaults(repo.defaults_manifest(("default_one",)), packs_root=packs_root,
                     python_packages={})

    snapshot = read_group(packs_root)
    assert "default_one" not in snapshot.paths
    assert snapshot.removals == ("default_one",)


def _companion_manifest(pack_id, *addons):
    return {"id": pack_id, "default_addons": list(addons)}


def _companion_pins(*pack_ids):
    return {
        pack_id: {
            "repo": "https://example.invalid/fixture.git", "commit": "1" * 40,
            "digest_rule": "pack-tree-v1", "digest": f"{index:064x}",
        }
        for index, pack_id in enumerate(sorted(pack_ids), start=1)
    }


def _select_companions(hosts, candidates, *, requested=(), pins=None, **options):
    from astrid.core.pack.defaults import select_default_addons

    approved = _companion_pins(*candidates) if pins is None else pins
    observed = _companion_pins(*candidates)
    return select_default_addons(
        requested=requested, hosts=hosts, approved_pins=approved,
        staged={key: (manifest, observed[key]) for key, manifest in candidates.items()},
        source="https://example.invalid/fixture.git", revision="1" * 40,
        **{"origin": "default", "installed_origins": {}, **options},
    )


def test_default_addon_selection_two_hosts_fanout_shared_descendant_and_soft_cycles():
    hosts = {
        "builtin_host": _companion_manifest("builtin_host", "first", "second"),
        "ordinary_host": _companion_manifest("ordinary_host", "second", "third"),
    }
    candidates = {
        "first": _companion_manifest("first", "shared"),
        "second": _companion_manifest("second", "shared"),
        "third": _companion_manifest("third", "third"),
        "shared": _companion_manifest("shared", "first"),
        "unrequested": _companion_manifest("unrequested"),
    }
    result = _select_companions(hosts, candidates, requested=("ordinary_host",))
    assert result.pack_ids == ("first", "ordinary_host", "second", "shared", "third")
    assert result.skipped == ()
    assert result.soft_cycles == (("shared", "first"), ("third", "third"))
    assert _select_companions(
        dict(reversed(list(hosts.items()))), dict(reversed(list(candidates.items()))),
        requested=("ordinary_host",),
    ) == result


def test_default_addon_selection_skips_missing_unapproved_and_cross_source_pins():
    hosts = {"host": _companion_manifest("host", "missing", "foreign", "moving", "valid")}
    candidates = {key: _companion_manifest(key) for key in ("foreign", "moving", "valid")}
    pins = _companion_pins(*candidates)
    pins["foreign"]["repo"] = "https://example.invalid/other.git"
    pins["moving"]["commit"] = "main"
    result = _select_companions(hosts, candidates, pins=pins, requested=("host",))
    assert result.pack_ids == ("host", "valid")
    assert result.skipped == (
        ("host", "foreign", "different_source"),
        ("host", "missing", "missing_approved_pin"),
        ("host", "moving", "missing_approved_pin"),
    )


def test_default_addon_selection_rejects_mismatched_staged_pin():
    hosts = {"host": _companion_manifest("host", "toolkit")}
    candidates = {"toolkit": _companion_manifest("toolkit")}
    pins = _companion_pins(*candidates)
    pins["toolkit"]["digest"] = "f" * 64
    with pytest.raises(PackInstallError) as failure:
        _select_companions(hosts, candidates, pins=pins, requested=("host",))
    assert failure.value.code == "pin_mismatch"


def test_default_addon_selection_honors_user_choices_without_following_skipped_hosts():
    hosts = {"host": _companion_manifest("host", "opted_out", "disabled", "user_owned", "new")}
    candidates = {
        key: _companion_manifest(key, "descendant")
        for key in ("opted_out", "disabled", "user_owned")
    }
    candidates.update(new=_companion_manifest("new"), descendant=_companion_manifest("descendant"))
    result = _select_companions(
        hosts, candidates, requested=("host",), removed=frozenset({"opted_out"}),
        disabled=frozenset({"disabled"}), installed_origins={"user_owned": "user"},
    )
    assert result.pack_ids == ("host", "new")
    assert result.skipped == (
        ("host", "disabled", "disabled"),
        ("host", "opted_out", "removed"),
        ("host", "user_owned", "retained_origin"),
    )


def test_default_addon_selection_does_not_take_over_existing_default_during_explicit_add():
    hosts = {"host": _companion_manifest("host", "old", "new")}
    candidates = {key: _companion_manifest(key) for key in ("old", "new")}
    result = _select_companions(
        hosts, candidates, requested=("host",), origin="user", installed_origins={"old": "default"},
    )
    assert result.pack_ids == ("host", "new")
    assert result.skipped == (("host", "old", "retained_origin"),)


def test_install_defaults_selects_only_reachable_approved_companions(repo, packs_root):
    manifest_path = repo.work / "default_one" / "pack.yaml"
    manifest_path.write_text(
        manifest_path.read_text() + "default_addons: [default_two, absent]\n", encoding="utf-8")
    repo.publish()
    data = repo.defaults_manifest(("default_one", "default_two", "user_owned"))
    data["requested_packs"] = ["default_one"]
    previews = []
    result = install_defaults(data, packs_root=packs_root, python_packages={},
                              consent=lambda changes: previews.append(changes) or True)
    assert result is not None
    assert set(result.paths) == {"default_one", "default_two"}
    assert result.default_addons.pack_ids == ("default_one", "default_two")
    # The bundled h3_av host still declares its NKD companion and this release approves no
    # pin for it, so the installer reports it skipped rather than installing it. The base
    # run produced exactly this entry; the merge dropped the expectation, not the skip.
    assert result.default_addons.skipped == (
        ("default_one", "absent", "missing_approved_pin"),
        ("h3_av", "h3_nkd_steering", "missing_approved_pin"),
    )
    assert len(previews) == 1
    assert set(previews[0]["packs"]) == {"default_one", "default_two"}
    for pack_id, path in result.paths.items():
        pin = read_pin(path / "PIN")
        assert pin["origin"] == "default"
        assert pin["commit"] == repo.commit
        assert pin["digest"] == data["packs"][pack_id]["digest"]


def test_auto_companion_does_not_take_over_user_owned_different_source(repo, packs_root, tmp_path):
    from astrid.core.pack.transaction import install_group

    other = Repository(tmp_path / "other_repository")
    other.write_pack("default_two", "my independent user data\n")
    other.publish()
    install_group(source=other.bare, revision=other.commit, packs={"default_two": "default_two"},
                  packs_root=packs_root, python_packages={}, origin="user")
    old_pin = read_pin(packs_root / "default_two" / "PIN")
    old_bytes = (packs_root / "default_two" / "payload.txt").read_bytes()
    manifest_path = repo.work / "default_one" / "pack.yaml"
    manifest_path.write_text(manifest_path.read_text() + "default_addons: [default_two]\n", encoding="utf-8")
    repo.publish()
    data = repo.defaults_manifest()
    data["requested_packs"] = ["default_one"]
    result = install_defaults(data, packs_root=packs_root, python_packages={})
    assert result.default_addons.pack_ids == ("default_one",)
    # Retaining the user-owned default_two must not hide the other companion this release
    # approves no pin for; the base run reported both.
    assert result.default_addons.skipped == (
        ("default_one", "default_two", "retained_origin"),
        ("h3_av", "h3_nkd_steering", "missing_approved_pin"),
    )
    assert set(result.paths) == {"default_one", "default_two"}
    assert read_pin(result.paths["default_two"] / "PIN") == old_pin
    assert (result.paths["default_two"] / "payload.txt").read_bytes() == old_bytes

def test_h3_nkd_default_selection_and_opt_out():
    """Use the actual Steerable Motion declaration and the exact reviewed NKD metadata bytes."""
    from astrid.core.pack import load_pack_manifest
    from astrid.core.pack.defaults import select_default_addons

    host = load_pack_manifest(HOST_SNAPSHOT / "pack.yaml").to_dict()
    nkd = load_pack_manifest(NKD_FIXTURE / "pack.yaml").to_dict()
    assert host["id"] == "steerable_motion"
    assert sorted(host["default_addons"]) == sorted(["nkd", "ramp", "dials", "context_smashing"])
    assert host["dependencies"]["packs"] == ["vibecomfy"]
    # The committed R19 companion snapshot itself: it names its python requirement's pack
    # as well as the host, and it declares the one permission it uses (FFmpeg for audio).
    assert nkd["dependencies"]["packs"] == ["steerable_motion", "vibecomfy"]
    assert [row["id"] for row in nkd["permissions"]] == ["subprocess"]
    pin = {
        "repo": "https://github.com/banodoco/poms_packs",
        "commit": "601ae1a2ea19079191c410085f6b4fa1af403a9e",
        "digest_rule": "pack-tree-v1",
        "digest": pack_digest(NKD_FIXTURE),
    }
    unpinned = tuple(("steerable_motion", name, "missing_approved_pin") for name in UNPINNED_ADDONS)
    args = dict(requested=(), hosts={"steerable_motion": host}, approved_pins={"nkd": pin},
                staged={"nkd": (nkd, pin)}, source=pin["repo"],
                revision=pin["commit"], origin="default", installed_origins={"steerable_motion": "default"})
    result = select_default_addons(**args)
    assert result.pack_ids == ("nkd",)
    assert result.skipped == unpinned
    assert result.soft_cycles == ()
    for choice, reason in (("removed", "removed"), ("disabled", "disabled")):
        result = select_default_addons(**args, **{choice: frozenset({"nkd"})})
        assert result.pack_ids == ()
        assert result.skipped == tuple(sorted((
            *unpinned, ("steerable_motion", "nkd", reason))))
    result = select_default_addons(**{**args, "approved_pins": {}, "staged": {}})
    assert result.pack_ids == ()
    assert result.skipped == tuple(sorted((
        *unpinned, ("steerable_motion", "nkd", "missing_approved_pin"))))


def _index_from(root: Path, *pack_ids: str) -> dict:
    """The agent-index facts the relationship view reads, derived from the fixture manifests."""
    from astrid.core.pack import load_pack_manifest

    rows = []
    for pack_id in pack_ids:
        data = load_pack_manifest(root / pack_id / "pack.yaml").to_dict()
        agent = data.get("agent", {})
        rows.append({"pack_id": pack_id, "dependencies": data.get("dependencies", {}),
                     "default_addons": data.get("default_addons", []),
                     "normal_entrypoints": agent.get("normal_entrypoints", [])})
    return {"packs": rows}


def _empty_registry(tmp_path: Path, monkeypatch):
    """A registry with no points and no contributions; the real config is never read."""
    from astrid.core.extensions import registry as reg
    from astrid.core.extensions.registry import ExtensionRegistry

    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())
    return ExtensionRegistry(roots=[], sdk_root=tmp_path / "no-sdk" / "extensions",
                             discover=lambda **_: [])


def test_relationship_view_projects_the_admitted_group(repo, packs_root, tmp_path, monkeypatch):
    from astrid.core.pack import capabilities
    from astrid.core.pack.relationships import build_relationship_view

    manifest_path = repo.work / "default_one" / "pack.yaml"
    manifest_path.write_text(
        manifest_path.read_text() + "default_addons: [default_two]\n"
        "agent: {normal_entrypoints: [default_one.run]}\n", encoding="utf-8")
    repo.publish()
    data = repo.defaults_manifest(("default_one", "default_two"))
    data["requested_packs"] = ["default_one"]
    install_defaults(data, packs_root=packs_root, python_packages={})

    # The registry the view reads is the one that publishes the admitted workflow entries.
    # The bundled point schema is closed, so a fixture manifest cannot declare one: stand in
    # for the projection with the single row an installed pack's entry resolves to.
    owner = (packs_root / "default_one").resolve()
    monkeypatch.setattr(capabilities, "_workflow_entries", lambda registry=None: [
        {"id": "run", "contribution": "default_one.run", "pack_root": str(owner),
         "needs": [], "binds": {}, "defaults": {}},
    ])
    view = build_relationship_view(
        packs_root=packs_root, registry=_empty_registry(tmp_path, monkeypatch),
        index=_index_from(repo.work, "default_one", "default_two"))
    packs = {row["pack_id"]: row for row in view["packs"]}

    assert view["revision"] == 1 and view["transaction_id"]
    assert {pid for pid, row in packs.items() if row["installed"]} == {"default_one", "default_two"}
    assert packs["default_one"]["recommends"] == ["default_two"]
    assert packs["default_two"]["recommended_by"] == ["default_one"]
    # An installed pack whose declared entrypoint resolves to exactly one admitted entry is
    # active and says why; the status key is the admitted-entry projection (8d697c40a).
    assert packs["default_one"]["public_entries"] == [
        {"id": "default_one.run", "active": True, "status": "admitted"}]
    assert packs["default_two"]["public_entries"] == []
    for pack_id in ("default_one", "default_two"):
        pin = read_pin(packs_root / pack_id / "PIN")
        assert packs[pack_id]["origin"] == pin["origin"] == "default"
        assert packs[pack_id]["commit"] == repo.commit
        assert packs[pack_id]["digest"] == pin["digest"]
    assert view["problems"] == []


def test_two_hosts_share_one_installed_companion_identity(repo, packs_root, tmp_path, monkeypatch):
    from astrid.core.pack.relationships import build_relationship_view

    repo.write_pack("shared_toolkit", "shared toolkit\n")
    for pack_id in ("default_one", "default_two"):
        path = repo.work / pack_id / "pack.yaml"
        path.write_text(path.read_text() + "default_addons: [shared_toolkit]\n", encoding="utf-8")
    repo.publish()
    data = repo.defaults_manifest(("default_one", "default_two", "shared_toolkit"))
    data["requested_packs"] = ["default_one", "default_two"]
    result = install_defaults(data, packs_root=packs_root, python_packages={})
    assert set(result.paths) == {"default_one", "default_two", "shared_toolkit"}

    view = build_relationship_view(
        packs_root=packs_root, registry=_empty_registry(tmp_path, monkeypatch),
        index=_index_from(repo.work, "default_one", "default_two", "shared_toolkit"))
    rows = view["packs"]
    assert [row["pack_id"] for row in rows].count("shared_toolkit") == 1
    toolkit = next(row for row in rows if row["pack_id"] == "shared_toolkit")
    assert toolkit["installed"] is True
    assert toolkit["recommended_by"] == ["default_one", "default_two"]
    assert toolkit["requires"] == [] and toolkit["required_by"] == []
    assert set(read_group(packs_root).paths) == {"default_one", "default_two", "shared_toolkit"}
