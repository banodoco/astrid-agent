"""IP1: clean installer baseline over two versioned fixture repositories.

Each fixture pack is published from its own temporary bare Git origin and
installed through the real group transaction into a temporary collection.
Metadata discovery over the installed collection must import no fixture code.
Refusals (unsupported pack API, duplicate pack ID, escaping resource) must
leave the collection byte-for-byte unchanged.
"""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.transaction import install_group, read_group
from tests.core.pack.test_transaction import accepted_refresh, tree_snapshot

FIXTURES = (
    Path(__file__).resolve().parents[2] / "fixtures" / "portable_generation" / "installed"
)

# Each test installs both fixture packs through the real transaction.
pytestmark = pytest.mark.timeout(600)


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ).stdout.strip()


class Origin:
    """One fixture pack published from its own bare Git origin."""

    def __init__(self, base: Path, fixture: str):
        self.base = base
        self.work = base / "work"
        self.bare = base / "source.git"
        self.dir = self.work / "packs" / fixture
        self.work.mkdir(parents=True)
        git(self.work, "init", "-b", "main")
        git(self.work, "config", "user.name", "Portable Install Test")
        git(self.work, "config", "user.email", "portable@example.invalid")
        shutil.copytree(FIXTURES / fixture, self.dir)
        self.commit = self.publish()
        git(base, "clone", "--bare", str(self.work), str(self.bare))

    def publish(self) -> str:
        git(self.work, "add", "-A")
        git(self.work, "commit", "-m", "fixture")
        self.commit = git(self.work, "rev-parse", "HEAD")
        if self.bare.exists():
            git(self.work, "push", str(self.bare), "HEAD:refs/heads/main")
        return self.commit

    def digest(self) -> str:
        return pack_digest(self.dir)

    def mutate_manifest(self, mutate) -> None:
        path = self.dir / "pack.yaml"
        manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
        mutate(manifest)
        path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
        self.publish()


def install_origin(origin: Origin, packs_root: Path, *, intent: str | None = None, **kwargs):
    pack_id = origin.dir.name
    return install_group(
        source=origin.bare, revision=origin.commit,
        packs={pack_id: f"packs/{pack_id}"}, packs_root=packs_root,
        python_packages={}, expected_digests={pack_id: origin.digest()},
        intent=intent or "explicit", **kwargs,
    )


@pytest.fixture
def packs_root(tmp_path: Path) -> Path:
    return tmp_path / "Astrid" / "packs"


@pytest.fixture
def installed_baseline(tmp_path: Path, packs_root: Path):
    """Both fixture packs, each from its own origin, in one collection."""
    origins = {
        pack_id: Origin(tmp_path / f"origin-{pack_id}", pack_id)
        for pack_id in ("portable_alpha", "portable_beta")
    }
    consent: list = []
    for pack_id, origin in origins.items():
        result = install_origin(
            origin, packs_root,
            consent=lambda preview: consent.append(preview) or True,
            refresh=accepted_refresh,
        )
        assert pack_id in result.paths
    assert len(consent) == 2, "each origin must pass through ordinary consent"
    return {"root": packs_root, "origins": origins}


def test_two_fixture_origins_install_clean_baseline(installed_baseline):
    root = installed_baseline["root"]
    origins = installed_baseline["origins"]
    assert origins["portable_alpha"].bare != origins["portable_beta"].bare

    snapshot = read_group(root)
    assert set(snapshot.paths) == {"portable_alpha", "portable_beta"}
    assert snapshot.transaction_id and snapshot.revision >= 1

    expected_payloads = {
        "portable_alpha": b"portable_alpha v1.0.0\n",
        "portable_beta": b"portable_beta v1.1.0\n",
    }
    for pack_id, origin in origins.items():
        installed = snapshot.paths[pack_id]
        pin = read_pin(installed / "PIN")
        assert pin["commit"] == origin.commit
        assert pin["digest"] == origin.digest() == pack_digest(installed)
        assert (installed / "payload.txt").read_bytes() == expected_payloads[pack_id]


def test_metadata_discovery_imports_no_fixture_code(installed_baseline, tmp_path, monkeypatch):
    from astrid.core.extensions import registry as registry_module
    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.extensions.scopes import Root

    def forbidden(*_args, **_kwargs):
        pytest.fail("metadata discovery imported fixture code")

    monkeypatch.setattr(registry_module, "_import_ref", forbidden)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    root = Root("installed", installed_baseline["root"], True, "test")
    registry = ExtensionRegistry(roots=(root,)).load()

    rows = registry.contributions("h3_av.provider")
    ours = {row.id: row for row in rows if row.pack in {"portable_alpha", "portable_beta"}}
    assert set(ours) == {"portable_alpha.card", "portable_beta.strip"}
    for pack_id, suffix in (("portable_alpha", "card"), ("portable_beta", "strip")):
        contribution = registry.resolve("h3_av.provider", f"{pack_id}.{suffix}")
        assert contribution.pack == pack_id
        assert contribution.path == (
            installed_baseline["root"] / pack_id / "extensions/h3_av.provider" / f"{suffix}.yaml"
        )


@pytest.mark.parametrize(("pack_api", "code"), [("99.0", "api_major"), ("2.99", "api_minor")])
def test_unsupported_pack_api_refused_without_mutation(
        installed_baseline, tmp_path, pack_api, code):
    root = installed_baseline["root"]
    before = tree_snapshot(root)
    # Mutate the installed pack's own origin so the update reaches pack
    # validation instead of being refused earlier for a source mismatch.
    origin = installed_baseline["origins"]["portable_alpha"]
    origin.mutate_manifest(lambda m: m.__setitem__("pack_api", pack_api))
    consent: list = []
    with pytest.raises(PackInstallError):
        install_origin(
            origin, root, intent="update",
            consent=lambda preview: consent.append(preview) or True,
            refresh=accepted_refresh,
        )
    assert consent == []
    assert tree_snapshot(root) == before


def test_duplicate_pack_id_refused_without_mutation(installed_baseline, tmp_path):
    root = installed_baseline["root"]
    before = tree_snapshot(root)
    # A second, separate origin declaring the already-installed pack ID.
    origin = Origin(tmp_path / "duplicate", "portable_alpha")
    (origin.dir / "payload.txt").write_text("portable_alpha impostor\n", encoding="utf-8")
    origin.publish()
    consent: list = []
    with pytest.raises(PackInstallError):
        install_origin(
            origin, root, intent="update",
            consent=lambda preview: consent.append(preview) or True,
            refresh=accepted_refresh,
        )
    assert consent == []
    assert tree_snapshot(root) == before


def test_escaping_resource_refused_without_mutation(installed_baseline, tmp_path):
    root = installed_baseline["root"]
    before = tree_snapshot(root)
    # Same installed origin, so the update reaches resource validation.
    origin = installed_baseline["origins"]["portable_alpha"]

    def escape(manifest):
        manifest["resources"].append({"kind": "documentation", "path": "../outside.txt"})

    (origin.work / "packs" / "outside.txt").write_text("outside the pack\n", encoding="utf-8")
    origin.mutate_manifest(escape)
    consent: list = []
    with pytest.raises(PackInstallError):
        install_origin(
            origin, root, intent="update",
            consent=lambda preview: consent.append(preview) or True,
            refresh=accepted_refresh,
        )
    assert consent == []
    assert tree_snapshot(root) == before
