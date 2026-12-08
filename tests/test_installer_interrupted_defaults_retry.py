"""Offline reproduction of a first install killed after default publication."""
from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from astrid.installer import core
from astrid.installer.backend import Backend
from astrid.installer.core import Installer, Version, write_json
from astrid.installer.service import LABEL, venv_python


@pytest.fixture
def interrupted(tmp_path, monkeypatch):
    from astrid_runtime.bootstrap import SourceProfile
    from astrid_runtime.paths import RuntimePaths

    root, data = tmp_path / "program", tmp_path / "data"
    home = tmp_path / "home"
    backend = Backend(root, tmp_path / "install.log", tmp_path / "uv")
    monkeypatch.setattr(backend.service, "home", home)
    monkeypatch.setattr(backend.service, "recorded", lambda: {})
    monkeypatch.setattr(backend.service, "path", tmp_path / "no-service")
    folder = root / "versions" / "abcdef012345"
    runtime, environment = folder / "r", folder / "py"
    product = environment / "lib" / "site-packages"
    runtime.mkdir(parents=True)
    product.mkdir(parents=True)
    python = venv_python(environment)
    python.parent.mkdir(parents=True, exist_ok=True)
    python.touch()
    write_json(folder / "services.json", {"services": []})
    staged = {"profile": "astrid", "runtime_checkout": str(runtime),
              "source_checkout": str(product), "runtime_environment": str(environment),
              "source_digest": "a" * 64, "service_declaration": str(folder / "services.json")}
    write_json(folder / "profile.json", staged)
    paths = RuntimePaths.current(data_root=data)
    write_json(paths.source_profiles_dir / "astrid.json", SourceProfile.from_mapping(staged).as_dict())
    write_json(paths.catalog_path, {"realm_id": "retained"})
    write_json(root / "install.json", {"owner": LABEL, "data_root": str(data)})
    version = Version(folder, python, folder / "profile.json", {
        "ASTRID_RUNTIME_DATA_ROOT": str(data),
        "ASTRID_HOST_EXECUTION_PROFILE": "installed",
        "ASTRID_SOURCE_PROVENANCE_ROOT": str(folder / "a"),
    }, release=16)
    write_json(folder / "version.json", version.document())
    pin = {"commit": "b" * 40, "digest": "c" * 64, "repo": "https://github.com/example/packs"}
    manifest = {"release": 16, "packs": {"astrid_motion": pin}}
    write_json(folder / "manifest.json", manifest)
    digest = hashlib.sha256((folder / "manifest.json").read_bytes()).hexdigest()
    common = {"schema": "astrid-installed-defaults/v1", "manifest_sha256": digest}
    write_json(folder / "default-packs-prepared.json", common)
    collection = home / "Astrid" / "packs"
    binding = {**pin, "origin": "default"}
    publication = {"transaction_id": "d" * 32, "revision": 1,
                   "previous_transaction_id": None, "previous_revision": 0,
                   "pack_ids": ["astrid_motion"], "pins": {"astrid_motion": binding}}
    write_json(folder / "default-packs.json", {
        **common, "status": "prepared", "collection": str(collection),
        "previous": None, "previous_manifest_sha256": None, "publication": publication,
    })
    write_json(collection / ".group.json", {"version": 1, "transaction_id": "d" * 32,
                                          "revision": 1, "pins": publication["pins"]})
    return backend, data, folder, collection, manifest


def test_retry_after_publication_restages_and_attaches_without_using_retained_python(interrupted, monkeypatch):
    backend, data, folder, collection, manifest = interrupted
    assert not (folder / "r" / ".git").exists()
    assert not (backend.root / "current").exists()
    assert not backend.source_checkout_ownership(data)
    assert backend.existing(data) is None
    assert backend.reinstallable(data)

    candidate_root = backend.root / "versions" / "012345abcdef"
    candidate_root.mkdir()
    candidate = Version(candidate_root, candidate_root / "python", candidate_root / "profile.json", {}, 16)
    events = []

    def stage(requested, root, selected_data):
        assert requested == manifest and root == backend.root and selected_data == data
        assert backend.existing(data) is None
        events.append("stage")
        return candidate

    def attach(version, selected_data):
        assert version == candidate and selected_data == data
        events.append("attach")
        return {"realm_id": "retained"}

    def apply(version, previous=None):
        assert version == candidate and previous is None
        assert core.read_json(collection / ".group.json")["transaction_id"] == "d" * 32
        events.append("apply defaults")

    monkeypatch.setattr(backend, "stage", stage)
    monkeypatch.setattr(backend, "attach_existing", attach)
    monkeypatch.setattr(backend, "apply_default_packs", apply)
    monkeypatch.setattr(backend, "create", lambda *_: pytest.fail("must not create a replacement workspace"))
    monkeypatch.setattr(backend, "register", lambda *_: events.append("register"))
    monkeypatch.setattr(backend, "start", lambda *_: None)
    monkeypatch.setattr(backend, "verify", lambda *_a, **_kw: None)
    monkeypatch.setattr(backend, "sync_skills", lambda *_: {})
    monkeypatch.setattr(backend, "finish", lambda *_: None)
    monkeypatch.setattr(backend, "open", lambda: None)
    monkeypatch.setattr(backend.service, "login_service_exists", lambda: False)
    monkeypatch.setattr(core, "install_launcher", lambda *_: None)

    Installer(backend.root, data, backend)._run_locked("install", manifest)
    assert events == ["stage", "attach", "apply defaults", "register"]
    assert (backend.root / "current").read_text().strip() == candidate_root.name
    assert (folder / "r").is_dir()


@pytest.mark.parametrize("damage", ["marker", "profile", "version", "manifest", "prepared",
                                     "receipt", "group", "foreign-profile", "linked-runtime"])
def test_unverified_interrupted_profile_still_refuses(interrupted, damage):
    backend, data, folder, collection, _ = interrupted
    files = {"marker": backend.root / "install.json", "profile": folder / "profile.json",
             "version": folder / "version.json", "manifest": folder / "manifest.json",
             "prepared": folder / "default-packs-prepared.json",
             "receipt": folder / "default-packs.json", "group": collection / ".group.json"}
    if damage == "foreign-profile":
        retained = data / "runtime" / "source-profiles" / "astrid.json"
        value = core.read_json(retained)
        foreign = folder / "py" / "foreign"
        foreign.mkdir()
        value["source_checkout"] = str(foreign)
        write_json(retained, value)
    elif damage == "linked-runtime":
        runtime = folder / "r"
        runtime.rmdir()
        runtime.symlink_to(folder / "py", target_is_directory=True)
    else:
        files[damage].unlink()
    with pytest.raises(ValueError, match="Retained Runtime source configuration cannot be verified"):
        backend.source_checkout_ownership(data)
    assert not backend.reinstallable(data)
