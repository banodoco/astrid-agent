"""One-level bundle sources: a host pack plus its immediate ``subpacks/<id>`` children."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.install import (
    PackInstallError,
    resolve_bundle,
    write_bundle_scaffold,
    write_flat_release_tree,
)
from astrid.core.pack.release_manifest import bundle_release_pins, install_release_manifest
from astrid.core.pack.transaction import install_bundle, install_group, read_group

HOST = "steerable_motion"
CHILDREN = ("nkd", "ramp", "dials", "context_smashing")


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(root), *args], check=True, text=True,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE).stdout.strip()


def pack_manifest(pack_id: str, *, deps=(), addons=()) -> str:
    text = (f"schema_version: 3\nid: {pack_id}\nname: {pack_id}\nversion: 1.0.0\n"
            'pack_api: "2.0"\ndocumentation: {kind: none, reason: Fixture.}\n')
    if deps:
        text += "dependencies:\n  packs: [" + ", ".join(deps) + "]\n"
    if addons:
        text += "default_addons: [" + ", ".join(addons) + "]\n"
    return text


def publish_bundle(source: Path, bare: Path) -> str:
    """Commit a local bundle tree and publish it as a bare Git source.

    The tree already holds its ``pack.yaml`` layout. Returns the commit the bare
    source advertises, so a caller can resolve and install it by revision.
    """
    if not (source / ".git").exists():
        git(source, "init", "-b", "main")
        git(source, "config", "user.name", "Bundle Test")
        git(source, "config", "user.email", "bundle@example.invalid")
    git(source, "add", "-A")
    git(source, "commit", "-m", "fixture")
    commit = git(source, "rev-parse", "HEAD")
    if bare.exists():
        git(source, "push", str(bare), "HEAD:refs/heads/main")
    else:
        git(source, "clone", "--bare", str(source), str(bare))
    return commit


class Bundle:
    """A reviewed bundle checkout: the host pack at the root, children under subpacks/."""

    def __init__(self, root: Path, *, host: str = HOST, children=CHILDREN):
        self.checkout = root / "Steerable-Motion"
        self.checkout.mkdir(parents=True)
        self.host = host
        self.children = tuple(children)
        (self.checkout / "pack.yaml").write_text(pack_manifest(host, addons=self.children), encoding="utf-8")
        (self.checkout / "generation.py").write_text("VALUE = 1\n", encoding="utf-8")
        for child in self.children:
            self.write_child(child, f"{child} payload\n")
        self.bare = root / "source.git"
        self.commit = self.publish()

    def child_root(self, child: str) -> Path:
        return self.checkout / "subpacks" / child

    def write_child(self, child: str, payload: str, *, pack_id: str | None = None) -> None:
        root = self.child_root(child)
        root.mkdir(parents=True, exist_ok=True)
        (root / "pack.yaml").write_text(pack_manifest(pack_id or child, deps=(self.host,)), encoding="utf-8")
        (root / "payload.txt").write_text(payload, encoding="utf-8")

    def publish(self) -> str:
        self.commit = publish_bundle(self.checkout, self.bare)
        return self.commit


@pytest.fixture
def bundle(tmp_path: Path) -> Bundle:
    return Bundle(tmp_path / "bundle")


@pytest.fixture
def packs_root(tmp_path: Path) -> Path:
    return tmp_path / "home" / "Astrid" / "packs"


def test_local_bundle_resolves_the_host_and_every_immediate_child(bundle):
    layout = resolve_bundle(bundle.checkout)

    assert layout.revision is None
    assert layout.host == HOST
    assert dict(layout.children) == {child: f"subpacks/{child}" for child in CHILDREN}
    assert layout.pack_ids() == (HOST, *sorted(CHILDREN))
    assert layout.subpath(HOST) == "."
    assert layout.subpath("nkd") == "subpacks/nkd"
    assert layout.omissions(HOST) == ("subpacks",)
    assert layout.omissions("nkd") == ()
    # A direct checkout with no approved pins offers the host alone.
    assert layout.roots() == {HOST: "."}
    assert layout.roots(["ramp"]) == {HOST: ".", "ramp": "subpacks/ramp"}
    assert set(layout.digests) == set(layout.pack_ids())
    with pytest.raises(PackInstallError) as unknown:
        layout.roots(["retake"])
    assert unknown.value.code == "invalid_request"


def test_git_bundle_resolves_the_same_layout_as_the_checkout(bundle):
    local = resolve_bundle(bundle.checkout)
    remote = resolve_bundle(bundle.bare, revision=bundle.commit)

    assert remote.revision == bundle.commit
    assert remote.host == local.host
    assert dict(remote.children) == dict(local.children)
    assert dict(remote.digests) == dict(local.digests)


def test_host_only_without_pins_installs_the_host_alone(bundle, packs_root):
    result = install_bundle(source=bundle.checkout, packs_root=packs_root, python_packages={})

    assert result.changed_ids == (HOST,)
    assert set(read_group(packs_root).paths) == {HOST}
    assert read_pin(packs_root / HOST / "PIN")["origin"] == "folder"
    # The source collection is layout, never host payload.
    assert not (packs_root / HOST / "subpacks").exists()
    for child in CHILDREN:
        assert not (packs_root / child).exists()


def test_named_children_install_beside_the_host_from_their_own_subpaths(bundle, packs_root):
    layout = resolve_bundle(bundle.bare, revision=bundle.commit)

    install_bundle(source=bundle.bare, revision=bundle.commit, packs_root=packs_root,
                   pack_ids=("nkd", "ramp"), python_packages={})

    assert set(read_group(packs_root).paths) == {HOST, "nkd", "ramp"}
    assert read_pin(packs_root / HOST / "PIN")["source"] == bundle.bare.as_uri()
    assert read_pin(packs_root / "nkd" / "PIN")["source"] == f"{bundle.bare.as_uri()}#subpacks/nkd"
    assert (packs_root / "nkd" / "payload.txt").read_text() == "nkd payload\n"
    assert pack_digest(packs_root / HOST) == layout.digests[HOST]
    assert pack_digest(packs_root / "nkd") == layout.digests["nkd"]


def test_a_recommended_companion_installs_from_its_bundle_subpath(bundle, packs_root):
    # The host is the only requested root; nkd joins as an approved recommended
    # companion, so it must be fetched from its own subpacks/<id> source path.
    layout = resolve_bundle(bundle.bare, revision=bundle.commit)
    pin = {"repo": str(bundle.bare), "commit": bundle.commit,
           "digest_rule": "pack-tree-v1", "digest": layout.digests["nkd"]}

    result = install_bundle(source=bundle.bare, revision=bundle.commit, packs_root=packs_root,
                            pack_ids=(), python_packages={}, approved_pins={"nkd": pin},
                            companions={"attempt_id": "bundle-companion-1", "revision": bundle.commit,
                                        "confirmed": {"nkd": pin["digest"]}, "declined": {}})

    assert set(read_group(packs_root).paths) == {HOST, "nkd"}
    assert set(result.default_addons.pack_ids) == {HOST, "nkd"}
    # The host is staged without the source collection; nkd keeps its own subpath.
    assert not (packs_root / HOST / "subpacks").exists()
    assert read_pin(packs_root / "nkd" / "PIN")["source"] == f"{bundle.bare.as_uri()}#subpacks/nkd"
    assert (packs_root / "nkd" / "payload.txt").read_text() == "nkd payload\n"
    assert pack_digest(packs_root / "nkd") == layout.digests["nkd"]


def test_a_scaffolded_bundle_resolves_and_installs_like_an_authored_one(tmp_path, packs_root):
    source = tmp_path / "Steerable-Motion"

    write_bundle_scaffold(source, host=HOST, children=("ramp", "nkd"))

    layout = resolve_bundle(source)
    assert layout.host == HOST
    assert dict(layout.children) == {"nkd": "subpacks/nkd", "ramp": "subpacks/ramp"}
    assert layout.roots(["nkd"]) == {HOST: ".", "nkd": "subpacks/nkd"}

    install_bundle(source=source, packs_root=packs_root, pack_ids=("nkd",), python_packages={})
    assert set(read_group(packs_root).paths) == {HOST, "nkd"}
    # The scaffold's source collection is layout, never host payload.
    assert not (packs_root / HOST / "subpacks").exists()
    assert pack_digest(packs_root / "nkd") == layout.digests["nkd"]


def test_a_scaffolded_bundle_installs_its_recommended_child_through_companions(tmp_path, packs_root):
    # The scaffold's host manifest declares the child as a recommended addon, so a
    # host-only request offers it and an approved confirmation installs it from its
    # own subpacks/<id> source path — never a bare top-level child folder.
    source = tmp_path / "Steerable-Motion"
    write_bundle_scaffold(source, host=HOST, children=("nkd",))
    bare = tmp_path / "source.git"
    commit = publish_bundle(source, bare)

    layout = resolve_bundle(bare, revision=commit)
    pin = {"repo": str(bare), "commit": commit,
           "digest_rule": "pack-tree-v1", "digest": layout.digests["nkd"]}
    install_bundle(source=bare, revision=commit, packs_root=packs_root, pack_ids=(),
                   python_packages={}, approved_pins={"nkd": pin},
                   companions={"attempt_id": "scaffold-companion-1", "revision": commit,
                               "confirmed": {"nkd": pin["digest"]}, "declined": {}})

    assert set(read_group(packs_root).paths) == {HOST, "nkd"}
    assert not (packs_root / HOST / "subpacks").exists()
    assert not (packs_root / "nkd" / "subpacks").exists()
    assert read_pin(packs_root / "nkd" / "PIN")["source"].endswith("#subpacks/nkd")
    assert pack_digest(packs_root / "nkd") == layout.digests["nkd"]


def test_a_bundle_scaffold_refuses_a_bad_id_and_an_existing_file(tmp_path):
    with pytest.raises(PackInstallError) as bad_host:
        write_bundle_scaffold(tmp_path / "bundle", host="NotAnId")
    assert bad_host.value.code == "invalid_bundle"
    with pytest.raises(PackInstallError) as bad_child:
        write_bundle_scaffold(tmp_path / "bundle", host=HOST, children=(HOST,))
    assert bad_child.value.code == "invalid_bundle"

    source = tmp_path / "bundle"
    write_bundle_scaffold(source, host=HOST, children=("nkd",))
    with pytest.raises(PackInstallError) as existing:
        write_bundle_scaffold(source, host=HOST, children=("nkd",))
    assert existing.value.code == "unsafe_path"
    write_bundle_scaffold(source, host=HOST, children=("nkd",), force=True)


def test_a_child_that_nests_another_collection_is_refused(bundle):
    nested = bundle.child_root("nkd") / "subpacks" / "inner"
    nested.mkdir(parents=True)
    (nested / "pack.yaml").write_text(pack_manifest("inner", deps=("nkd",)), encoding="utf-8")

    with pytest.raises(PackInstallError) as refused:
        resolve_bundle(bundle.checkout)
    assert refused.value.code == "invalid_bundle"
    assert "one level" in str(refused.value)


def test_a_child_that_repeats_an_approved_id_is_refused(bundle):
    shadow = bundle.checkout / "subpacks" / HOST
    shadow.mkdir()
    (shadow / "pack.yaml").write_text(pack_manifest(HOST), encoding="utf-8")

    with pytest.raises(PackInstallError) as refused:
        resolve_bundle(bundle.checkout)
    assert refused.value.code == "duplicate_pack_id"


def test_a_child_path_that_is_not_its_declared_id_is_refused(bundle):
    bundle.write_child("nkd", "renamed\n", pack_id="steering_extras")

    with pytest.raises(PackInstallError) as refused:
        resolve_bundle(bundle.checkout)
    assert refused.value.code == "path_mismatch"


def test_a_source_collection_entry_that_is_not_a_pack_directory_is_refused(bundle):
    (bundle.checkout / "subpacks" / "README.md").write_text("not a pack\n", encoding="utf-8")

    with pytest.raises(PackInstallError) as refused:
        resolve_bundle(bundle.checkout)
    assert refused.value.code == "invalid_bundle"


def test_a_link_inside_the_bundle_is_refused(bundle):
    (bundle.child_root("nkd") / "linked.py").symlink_to(bundle.checkout / "generation.py")

    with pytest.raises(PackInstallError) as refused:
        resolve_bundle(bundle.checkout)
    assert refused.value.code == "unsafe_path"


def test_changing_one_child_leaves_the_other_four_payloads_unchanged(bundle):
    before = resolve_bundle(bundle.checkout)

    bundle.write_child("ramp", "ramp v2\n")
    after = resolve_bundle(bundle.checkout)

    assert after.digests["ramp"] != before.digests["ramp"]
    for pack_id in (HOST, "nkd", "dials", "context_smashing"):
        assert after.digests[pack_id] == before.digests[pack_id]


def test_flat_release_tree_matches_the_nested_projection(bundle, tmp_path):
    layout = resolve_bundle(bundle.checkout)
    flat = tmp_path / "poms_packs"

    digests = write_flat_release_tree(layout, flat)

    assert digests == dict(layout.digests)
    assert sorted(path.name for path in flat.iterdir()) == sorted(layout.pack_ids())
    assert not (flat / HOST / "subpacks").exists()
    for pack_id in layout.pack_ids():
        assert pack_digest(flat / pack_id) == layout.digests[pack_id]


def test_flat_release_tree_refuses_a_source_that_moved_under_it(bundle, tmp_path):
    layout = resolve_bundle(bundle.checkout)
    bundle.write_child("dials", "dials v2\n")

    with pytest.raises(PackInstallError) as refused:
        write_flat_release_tree(layout, tmp_path / "poms_packs")
    assert refused.value.code == "pin_mismatch"


def test_released_flat_tree_installs_the_same_packs_as_the_bundle(bundle, tmp_path, packs_root):
    layout = resolve_bundle(bundle.checkout)
    flat = tmp_path / "poms_packs"
    write_flat_release_tree(layout, flat)
    git(flat, "init", "-b", "main")
    git(flat, "config", "user.name", "Release Test")
    git(flat, "config", "user.email", "release@example.invalid")
    git(flat, "add", "-A")
    git(flat, "commit", "-m", "flat release tree")
    commit = git(flat, "rev-parse", "HEAD")
    released = tmp_path / "released.git"
    git(flat, "clone", "--bare", str(flat), str(released))

    manifest = {"packs": bundle_release_pins(layout, repo=str(released), commit=commit)}
    install_release_manifest(manifest=manifest, packs_root=packs_root)
    nested_root = tmp_path / "nested" / "Astrid" / "packs"
    install_bundle(source=bundle.checkout, packs_root=nested_root, pack_ids=CHILDREN, python_packages={})

    assert set(read_group(packs_root).paths) == set(read_group(nested_root).paths) == set(layout.pack_ids())
    for pack_id in layout.pack_ids():
        assert pack_digest(packs_root / pack_id) == pack_digest(nested_root / pack_id) == layout.digests[pack_id]


def test_an_external_extension_joins_without_changing_the_bundle(bundle, tmp_path, packs_root):
    install_bundle(source=bundle.checkout, packs_root=packs_root, pack_ids=CHILDREN, python_packages={})
    before = {pack_id: pack_digest(packs_root / pack_id) for pack_id in (HOST, *CHILDREN)}

    external = tmp_path / "third-party"
    (external / "third_party").mkdir(parents=True)
    (external / "third_party" / "pack.yaml").write_text(
        pack_manifest("third_party", deps=(HOST,)), encoding="utf-8")
    (external / "third_party" / "payload.txt").write_text("third party\n", encoding="utf-8")
    git(external, "init", "-b", "main")
    git(external, "config", "user.name", "External Test")
    git(external, "config", "user.email", "external@example.invalid")
    git(external, "add", "-A")
    git(external, "commit", "-m", "external extension")
    commit = git(external, "rev-parse", "HEAD")
    bare = tmp_path / "third-party.git"
    git(external, "clone", "--bare", str(external), str(bare))

    install_group(source=bare, revision=commit, packs={"third_party": "third_party"}, packs_root=packs_root,
                  python_packages={}, origin="user")

    assert set(read_group(packs_root).paths) == {HOST, *CHILDREN, "third_party"}
    assert read_pin(packs_root / "third_party" / "PIN")["origin"] == "user"
    assert {pack_id: pack_digest(packs_root / pack_id) for pack_id in (HOST, *CHILDREN)} == before


def test_a_request_for_an_unapproved_subpath_is_refused(bundle, packs_root):
    layout = resolve_bundle(bundle.checkout)

    with pytest.raises(PackInstallError) as mismatched:
        install_group(source=bundle.checkout, packs={"nkd": "nkd"}, bundle=layout, packs_root=packs_root,
                      python_packages={})
    assert mismatched.value.code == "path_mismatch"
    with pytest.raises(PackInstallError) as unapproved:
        install_group(source=bundle.checkout, packs={"retake": "."}, bundle=layout, packs_root=packs_root,
                      python_packages={})
    assert unapproved.value.code == "invalid_request"
    assert not packs_root.exists()
