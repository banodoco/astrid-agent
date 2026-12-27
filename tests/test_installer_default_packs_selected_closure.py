"""Selected defaults through real Git, admission, publication and recovery.

Only candidate-version lookup uses the existing adapter fixture. The installed
manifest all-pins guard remains in force; these are not installed-release subset
activation claims.
"""
from __future__ import annotations

import copy
import json
import shutil
import subprocess
import sys

import pytest

from astrid.core.pack.identity import read_pin, write_pin
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.release_manifest import verify_release_default
from astrid.core.pack.transaction import install_group, read_group
from astrid.installer import default_packs as delivery
from tests import test_installer_default_packs

venue = test_installer_default_packs.venue


def _selection(repo, *roots):
    manifest = repo.defaults_manifest(("default_one", "default_two", "user_owned"))
    manifest["requested_packs"] = list(roots)
    return manifest


def _payloads(root):
    return {name: (path / "payload.txt").read_bytes() for name, path in read_group(root).paths.items()}


def test_unselected_optional_absence_is_healthy_and_replayable(venue):
    repo, root, candidate = venue
    manifest = _selection(repo, "default_one")
    folder = candidate("subset", manifest)
    delivery.prepare()
    assert set(read_group(folder / "default-packs-stage/packs").paths) == {"default_one"}
    assert not root.exists()
    applied = delivery.apply()
    assert applied["publication"]["pack_ids"] == ["default_one"]
    assert set(read_group(root).paths) == {"default_one"}
    assert verify_release_default(root / "default_one", manifest["packs"]["default_one"]) == read_pin(root / "default_one/PIN")
    assert delivery.needs_repair() == {"needed": False}
    identity = read_group(root).transaction_id
    assert delivery.apply()["status"] == "applied"
    assert delivery.apply(previous=folder)["status"] == "unchanged"
    assert read_group(root).transaction_id == identity
    assert delivery.rollback()["status"] == "rolled_back"
    assert not read_group(root).paths
    assert delivery.rollback()["status"] == "rolled_back"


def test_deselected_optional_has_exact_absence_receipt_and_rollback(venue):
    repo, root, candidate = venue
    old = candidate("both", _selection(repo, "default_one", "default_two"))
    delivery.prepare()
    delivery.apply()
    before = _payloads(root)
    folder = candidate("one", _selection(repo, "default_one"))
    delivery.prepare()
    applied = delivery.apply(previous=old)
    assert set(read_group(root).paths) == {"default_one"}
    assert read_group(root).removals == ()
    assert applied["publication"]["pins"]["default_two"] is None
    delivery._validate_receipt(applied, folder, root, _selection(repo, "default_one"))
    assert delivery.needs_repair() == {"needed": False}
    identity = read_group(root).transaction_id
    assert delivery.apply(previous=old)["status"] == "applied"
    assert read_group(root).transaction_id == identity
    assert delivery.rollback(previous=old)["status"] == "rolled_back"
    assert _payloads(root) == before
    assert delivery.rollback(previous=old)["status"] == "rolled_back"


def _interrupted(operation, folder, previous, phase):
    script = """
import json, os, sys
from pathlib import Path
from astrid.installer import default_packs as delivery
folder = Path(sys.argv[2])
manifest = json.loads((folder / 'manifest.json').read_text())
delivery._version = lambda: (folder, manifest)
delivery.installed_release_manifest = lambda: (folder, manifest)
def boundary(phase):
    if sys.argv[1] == 'rollback' and sys.argv[4] == 'swapped':
        if phase == 'before_swap':
            folder.chmod(0o500)
    elif phase == sys.argv[4]:
        os._exit(73)
try:
    getattr(delivery, sys.argv[1])(previous=Path(sys.argv[3]), boundary=boundary)
except PermissionError:
    if sys.argv[1] == 'rollback' and sys.argv[4] == 'swapped':
        os._exit(73)
    raise
"""
    # Rollback has no after-swap hook. As in the installed-delivery harness,
    # a real permission failure interrupts its final receipt write instead.
    mode = folder.stat().st_mode & 0o777
    try:
        ran = subprocess.run([sys.executable, "-c", script, operation, str(folder), str(previous), phase],
                             capture_output=True, text=True, timeout=90)
    finally:
        folder.chmod(mode)
    assert ran.returncode == 73, ran.stdout + ran.stderr


@pytest.mark.parametrize("phase", ["before_swap", "swapped"])
def test_deselected_optional_recovers_real_process_interruption(venue, phase):
    repo, root, candidate = venue
    old = candidate("before", _selection(repo, "default_one", "default_two"))
    delivery.prepare()
    first = delivery.apply()
    folder = candidate("after", _selection(repo, "default_one"))
    delivery.prepare()
    _interrupted("apply", folder, old, phase)
    pending = json.loads((folder / "default-packs.json").read_text())
    assert pending["status"] == "prepared"
    assert pending["publication"]["pins"]["default_two"] is None
    observed = read_group(root)
    expected = first if phase == "before_swap" else pending
    assert observed.transaction_id == expected["publication"]["transaction_id"]
    result = delivery.apply(previous=old)
    assert result["status"] == "applied"
    assert set(read_group(root).paths) == {"default_one"}
    assert read_group(root).removals == ()
    assert delivery.needs_repair() == {"needed": False}
    if phase == "swapped":
        assert read_group(root).transaction_id == pending["publication"]["transaction_id"]
    identity = read_group(root).transaction_id
    assert delivery.apply(previous=old)["status"] == "applied"
    assert read_group(root).transaction_id == identity


def _addons(repo, pack_id, *children):
    path = repo.work / pack_id / "pack.yaml"
    path.write_text(path.read_text() + "default_addons: " + json.dumps(list(children)) + "\n")


@pytest.mark.parametrize("selection_change", ["companion-removed", "empty-roots"])
def test_changed_closure_removes_defaults_without_removing_retained_user_pack(venue, selection_change):
    repo, root, candidate = venue
    _addons(repo, "default_one", "default_two")
    repo.publish()
    install_group(source=repo.bare.as_uri(), revision=repo.commit, packs={"user_owned": "user_owned"},
                  packs_root=root, python_packages={}, origin="user")
    user_pin = read_pin(root / "user_owned/PIN")
    old = candidate("old-closure", _selection(repo, "default_one"))
    delivery.prepare()
    delivery.apply()
    before = _payloads(root)
    if selection_change == "companion-removed":
        repo.write_pack("default_one", "new host without companion\n")
        repo.publish()
        manifest = _selection(repo, "default_one")
        expected = {"default_one", "user_owned"}
    else:
        manifest = _selection(repo)
        expected = {"user_owned"}
    folder = candidate("changed-closure", manifest)
    delivery.prepare()
    applied = delivery.apply(previous=old)
    assert set(read_group(root).paths) == expected
    assert read_group(root).removals == ()
    assert applied["publication"]["pins"]["default_two"] is None
    if selection_change == "empty-roots":
        assert applied["publication"]["pins"]["default_one"] is None
    assert read_pin(root / "user_owned/PIN") == user_pin
    assert _payloads(root)["user_owned"] == before["user_owned"]
    delivery._validate_receipt(applied, folder, root, manifest)
    assert delivery.needs_repair() == {"needed": False}
    identity = read_group(root).transaction_id
    assert delivery.apply(previous=old)["status"] == "applied"
    assert read_group(root).transaction_id == identity
    assert delivery.rollback(previous=old)["status"] == "rolled_back"
    assert _payloads(root) == before
    assert read_pin(root / "user_owned/PIN") == user_pin


def test_transitive_companion_closure_repair_and_tombstones(venue):
    repo, root, candidate = venue
    repo.write_pack("leaf", "transitive default\n")
    _addons(repo, "default_one", "default_two", "unapproved")
    _addons(repo, "default_two", "leaf")
    _addons(repo, "leaf", "default_one")
    repo.publish()
    manifest = repo.defaults_manifest(("default_one", "default_two", "leaf", "user_owned"))
    manifest["requested_packs"] = ["default_one"]
    folder = candidate("closure", manifest)
    delivery.prepare()
    delivery.apply()
    assert set(read_group(root).paths) == {"default_one", "default_two", "leaf"}
    assert delivery.needs_repair() == {"needed": False}
    shutil.rmtree(root / "leaf")
    assert delivery.needs_repair() == {"needed": True}
    assert delivery.apply(previous=folder)["status"] == "applied"
    assert set(read_group(root).paths) == {"default_one", "default_two", "leaf"}
    assert delivery.needs_repair() == {"needed": False}
    install_group(source="", packs={}, packs_root=root, python_packages={}, remove=("default_two",))
    assert delivery.needs_repair() == {"needed": True}
    applied = delivery.apply(previous=folder)
    assert applied["publication"]["pins"]["leaf"] is None
    assert set(read_group(root).paths) == {"default_one"}
    assert read_group(root).removals == ("default_two",)
    assert delivery.needs_repair() == {"needed": False}
    assert delivery.apply(previous=folder)["status"] == "unchanged"


@pytest.mark.parametrize("retained_host", [False, True], ids=["requested-host", "retained-host"])
def test_companions_respect_retained_user_origin_and_host_metadata(venue, retained_host):
    repo, root, candidate = venue
    _addons(repo, "user_owned" if retained_host else "default_one", "default_two")
    repo.publish()
    retained = "user_owned" if retained_host else "default_two"
    install_group(source=repo.bare.as_uri(), revision=repo.commit, packs={retained: retained},
                  packs_root=root, python_packages={}, origin="user")
    pin_before = read_pin(root / retained / "PIN")
    bytes_before = _payloads(root)[retained]
    manifest = _selection(repo, "default_one")
    candidate("with-user", manifest)
    delivery.prepare()
    applied = delivery.apply()
    assert applied["status"] == "applied"
    assert set(read_group(root).paths) == ({"default_one", "default_two", "user_owned"}
                                         if retained_host else {"default_one", "default_two"})
    assert read_pin(root / retained / "PIN") == pin_before
    assert _payloads(root)[retained] == bytes_before
    assert delivery.needs_repair() == {"needed": False}
    assert delivery.apply()["status"] == "applied"
    if retained_host:
        assert verify_release_default(root / "default_two", manifest["packs"]["default_two"])["origin"] == "default"


@pytest.mark.parametrize("damage", ["missing", "bytes", "definitions", "admission", "origin", "commit", "source", "digest"])
def test_selected_optional_identity_damage_refuses_recovery_without_publication(venue, damage):
    repo, root, candidate = venue
    candidate("selected", _selection(repo, "default_one", "default_two"))
    delivery.prepare()
    delivery.apply()
    assert delivery.needs_repair() == {"needed": False}
    pack = root / "default_two"
    if damage == "missing":
        (pack / "PIN").unlink()
    elif damage == "bytes":
        (pack / "payload.txt").write_text("altered selected optional")
    elif damage == "definitions":
        (pack / ".build/definitions.json").write_text("{}")
    elif damage == "admission":
        state = json.loads((root / ".group.json").read_text())
        state["admissions"].pop("default_two")
        (root / ".group.json").write_text(json.dumps(state))
    else:
        pin = read_pin(pack / "PIN")
        pin[damage] = {"origin": "user", "commit": "0" * 40,
                       "source": "https://example.invalid/other#default_two", "digest": "0" * 64}[damage]
        write_pin(pack / "PIN", pin)
    before = (root / ".group.json").read_bytes()
    payloads = _payloads(root)
    assert delivery.needs_repair() == {"needed": True}
    with pytest.raises(PackInstallError):
        delivery.apply()
    assert (root / ".group.json").read_bytes() == before
    assert _payloads(root) == payloads


@pytest.mark.parametrize("damage", ["root-null", "companion-null", "omitted-companion", "unselected-pin",
                                   "origin", "commit", "source", "digest"])
def test_receipt_requires_selected_closure_and_exact_pins(venue, damage):
    repo, root, candidate = venue
    _addons(repo, "default_one", "default_two")
    repo.publish()
    manifest = _selection(repo, "default_one")
    folder = candidate("receipt", manifest)
    delivery.prepare()
    applied = delivery.apply()
    forged = copy.deepcopy(applied)
    pins = forged["publication"]["pins"]
    if damage in {"root-null", "companion-null"}:
        pins["default_one" if damage == "root-null" else "default_two"] = None
    elif damage == "omitted-companion":
        pins.pop("default_two")
        forged["publication"]["pack_ids"] = sorted(pins)
    elif damage == "unselected-pin":
        selected = manifest["packs"]["user_owned"]
        pins["user_owned"] = {**pins["default_two"], "source": repo.bare.as_uri() + "#user_owned",
                              "digest": selected["digest"]}
        forged["publication"]["pack_ids"] = sorted(pins)
    else:
        pins["default_two"][damage] = {"origin": "user", "commit": "0" * 40,
                                       "source": "https://example.invalid/other#default_two", "digest": "0" * 64}[damage]
    receipt = folder / "default-packs.json"
    delivery._write_record(receipt, forged)
    before = (root / ".group.json").read_bytes()
    with pytest.raises(PackInstallError):
        delivery.apply()
    assert (root / ".group.json").read_bytes() == before
    assert json.loads(receipt.read_text()) == forged


@pytest.mark.parametrize("phase", ["before_swap", "swapped"])
def test_selected_companion_recovers_real_process_interruption(venue, phase):
    repo, root, candidate = venue
    old = candidate("empty", _selection(repo))
    delivery.prepare()
    assert delivery.apply()["status"] == "unchanged"
    _addons(repo, "default_one", "default_two")
    repo.publish()
    manifest = _selection(repo, "default_one")
    folder = candidate("companion", manifest)
    delivery.prepare()
    _interrupted("apply", folder, old, phase)
    pending = json.loads((folder / "default-packs.json").read_text())
    assert pending["publication"]["pack_ids"] == ["default_one", "default_two"]
    assert pending["publication"]["previous_revision"] == 0
    assert pending["publication"]["previous_transaction_id"] is None
    if phase == "before_swap":
        assert not read_group(root).paths
    result = delivery.apply(previous=old)
    assert result["status"] == "applied"
    assert set(read_group(root).paths) == {"default_one", "default_two"}
    assert delivery.needs_repair() == {"needed": False}
    if phase == "swapped":
        assert read_group(root).transaction_id == pending["publication"]["transaction_id"]


@pytest.mark.parametrize("phase", ["before_swap", "swapped"])
def test_deselected_optional_rollback_recovers_real_process_interruption(venue, phase):
    repo, root, candidate = venue
    old = candidate("rollback-old", _selection(repo, "default_one", "default_two"))
    delivery.prepare()
    delivery.apply()
    before = _payloads(root)
    folder = candidate("rollback-new", _selection(repo, "default_one"))
    delivery.prepare()
    applied = delivery.apply(previous=old)
    _interrupted("rollback", folder, old, phase)
    pending = json.loads((folder / "default-packs.json").read_text())
    assert pending["rollback"]["previous_transaction_id"] == applied["publication"]["transaction_id"]
    assert pending["rollback"]["pins"]["default_two"]["origin"] == "default"
    assert delivery.rollback(previous=old)["status"] == "rolled_back"
    assert _payloads(root) == before
    identity = read_group(root).transaction_id
    assert delivery.rollback(previous=old)["status"] == "rolled_back"
    assert read_group(root).transaction_id == identity
