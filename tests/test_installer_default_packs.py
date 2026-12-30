"""Adapter unit tests; installed-interpreter proof is a separate real venue."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.release_manifest import install_release_manifest, verify_release_default
from astrid.core.pack.transaction import install_group, read_group
from astrid.installer import default_packs as delivery
from tests.core.pack.test_defaults import HOST_PACKAGES, Repository


@pytest.fixture
def venue(tmp_path, monkeypatch):
    repo = Repository(tmp_path / "repository")
    versions = tmp_path / "program/versions"
    selected = []
    home = Path.home()
    root = home / "Astrid/packs"

    def candidate(name, manifest=None):
        folder = versions / name
        folder.mkdir(parents=True)
        manifest = manifest or repo.defaults_manifest()
        (folder / "manifest.json").write_text(json.dumps(manifest))
        selected[:] = [folder, manifest]
        return folder

    # This seam models only candidate selection for unit tests. No sys.prefix
    # or import-path spoofing: the separate installed proof uses a real venv.
    monkeypatch.setattr(delivery, "_version", lambda: tuple(selected))
    monkeypatch.setattr(delivery, "installed_release_manifest", lambda: tuple(selected))
    return repo, root, candidate


def test_private_prepare_clean_apply_idempotent_repair_and_initial_rollback(venue):
    repo, root, candidate = venue
    folder = candidate("first")
    delivery.prepare()
    assert not root.exists()
    applied = delivery.apply()
    assert applied["status"] == "applied"
    identity = read_group(root).transaction_id
    for pack_id, pin in repo.defaults_manifest()["packs"].items():
        assert verify_release_default(root / pack_id, pin)["origin"] == "default"
    assert delivery.needs_repair() == {"needed": False}
    assert delivery.apply(previous=folder)["status"] == "unchanged"
    assert read_group(root).transaction_id == identity
    delivery.rollback()
    assert not read_group(root).paths
    assert delivery.rollback()["status"] == "rolled_back"


def test_repair_reinstalls_missing_default_and_keeps_explicit_removal(venue):
    repo, root, candidate = venue
    folder = candidate("repair")
    delivery.prepare()
    delivery.apply()
    # An explicit removal is the only way to add a tombstone. Another missing
    # pack models an interrupted external cleanup and is repaired canonically.
    install_group(source="", packs={}, packs_root=root, python_packages={}, remove=("default_two",))
    import shutil
    shutil.rmtree(root / "default_one")
    assert delivery.needs_repair() == {"needed": True}
    record = delivery.apply(previous=folder)
    assert record["previous"] == str(folder)
    state = read_group(root)
    assert set(state.paths) == {"default_one"}
    assert state.removals == ("default_two",)
    assert delivery.needs_repair() == {"needed": False}


def test_update_rollback_restores_defaults_and_preserves_user_pack(venue):
    repo, root, candidate = venue
    old = candidate("old")
    delivery.prepare()
    delivery.apply()
    install_group(source=repo.bare.as_uri(), revision=repo.commit, packs={"user_owned": "user_owned"},
                  packs_root=root, python_packages={}, origin="user")
    user_before = {p.relative_to(root / "user_owned"): p.read_bytes()
                   for p in (root / "user_owned").rglob("*") if p.is_file()}
    repo.write_pack("default_one", "new release\n")
    repo.publish()
    candidate("new", repo.defaults_manifest(("default_one",)))
    delivery.prepare()
    assert (root / "default_one/payload.txt").read_text() == "default v1\n"
    delivery.apply(previous=old)
    assert set(read_group(root).paths) == {"default_one", "user_owned"}
    delivery.rollback(previous=old)
    assert (root / "default_one/payload.txt").read_text() == "default v1\n"
    assert (root / "default_two").is_dir()
    assert user_before == {p.relative_to(root / "user_owned"): p.read_bytes()
                           for p in (root / "user_owned").rglob("*") if p.is_file()}


@pytest.mark.parametrize("damage", ["missing", "bytes", "definitions", "admission", "epoch", "malformed-definitions", "origin", "commit", "source"])
def test_real_admission_is_required_for_default_inventory(venue, damage):
    repo, root, candidate = venue
    candidate("damaged")
    delivery.prepare()
    delivery.apply()
    pack = root / "default_one"
    if damage == "missing":
        (pack / "PIN").unlink()
    elif damage == "bytes":
        (pack / "payload.txt").write_text("changed")
    elif damage == "definitions":
        (pack / ".build/definitions.json").write_text("{}")
    elif damage == "admission":
        state = json.loads((root / ".group.json").read_text())
        state["admissions"].pop("default_one")
        (root / ".group.json").write_text(json.dumps(state))
    elif damage in {"epoch", "malformed-definitions"}:
        import hashlib
        state = json.loads((root / ".group.json").read_text())
        if damage == "epoch":
            state["admissions"]["default_one"]["transactionId"] = "0" * 32
        else:
            (pack / ".build/definitions.json").write_text("[]")
            state["admissions"]["default_one"]["definitionsDigest"] = hashlib.sha256(b"[]").hexdigest()
        (root / ".group.json").write_text(json.dumps(state))
    else:
        from astrid.core.pack.identity import write_pin
        pin = read_pin(pack / "PIN")
        pin[damage] = {"origin": "user", "commit": "0" * 40, "source": "https://example.invalid/other#default_one"}[damage]
        write_pin(pack / "PIN", pin)
    with pytest.raises((PackInstallError, OSError, ValueError)):
        verify_release_default(pack, repo.defaults_manifest()["packs"]["default_one"])
    assert delivery.needs_repair() == {"needed": True}


@pytest.mark.parametrize("damage", ["missing-prepared", "manifest", "scope", "epoch", "duplicate", "link"])
def test_invalid_receipt_or_manifest_refuses_without_collection_mutation(venue, damage):
    repo, root, candidate = venue
    folder = candidate("invalid")
    delivery.prepare()
    delivery.apply()
    before = (root / ".group.json").read_bytes()
    receipt = folder / "default-packs.json"
    record = json.loads(receipt.read_text())
    if damage == "missing-prepared":
        (folder / "default-packs-prepared.json").unlink()
    elif damage == "manifest":
        (folder / "manifest.json").write_text("{}")
    elif damage == "scope":
        record["publication"]["pack_ids"].append("personal")
        receipt.write_text(json.dumps(record))
    elif damage == "epoch":
        record["publication"]["previous_revision"] = 100
        receipt.write_text(json.dumps(record))
    elif damage == "duplicate":
        receipt.write_text('{"schema":"wrong",' + receipt.read_text()[1:])
    else:
        saved = folder / "kept.json"
        receipt.rename(saved)
        receipt.symlink_to(saved)
    with pytest.raises(PackInstallError):
        delivery.apply()
    assert (root / ".group.json").read_bytes() == before


def test_conflicting_user_pin_and_newer_group_are_preserved(venue):
    repo, root, candidate = venue
    candidate("conflict")
    delivery.prepare()
    install_release_manifest(manifest=repo.defaults_manifest(), packs_root=root, origin="user")
    before = (root / ".group.json").read_bytes()
    with pytest.raises(PackInstallError):
        delivery.apply()
    assert (root / ".group.json").read_bytes() == before
    assert read_pin(root / "default_one/PIN")["origin"] == "user"

def test_h3_nkd_candidate_reconcile_and_explicit_readd(venue):
    """Adapter unit control with exact NKD metadata; real staged venv proof is separate."""
    import shutil
    from tests.core.pack.test_transaction import tree_snapshot

    repo, root, candidate = venue
    repo.write_pack("astrid_motion", "synthetic retained motion\n")
    repo.publish()
    old_manifest = repo.defaults_manifest(("astrid_motion",))
    old = candidate("old-h3", old_manifest)
    delivery.prepare()
    delivery.apply()
    install_group(source=repo.bare.as_uri(), revision=repo.commit, packs={"user_owned": "user_owned"},
                  packs_root=root, python_packages={}, origin="user")
    old_motion = read_pin(root / "astrid_motion/PIN")
    user_before = tree_snapshot(root / "user_owned")
    checkout = Path(__file__).resolve().parents[1]
    shutil.copytree(checkout / "tests/fixtures/h3_nkd_package/h3_nkd_steering",
                    repo.work / "h3_nkd_steering")
    repo.publish()
    data = repo.defaults_manifest(("astrid_motion", "h3_nkd_steering"))
    bad = {**data, "packs": {**data["packs"], "h3_nkd_steering": {
        **data["packs"]["h3_nkd_steering"], "digest": "0" * 64}}}
    candidate("bad-h3", bad)
    before = tree_snapshot(root)
    with pytest.raises(PackInstallError) as failure:
        delivery.prepare()
    assert failure.value.code == "pin_mismatch"
    assert tree_snapshot(root) == before

    new = candidate("new-h3", data)
    prepared = delivery.prepare()
    assert tree_snapshot(root) == before
    assert prepared["proofs"]["h3_nkd_steering"]["permissions"]["permissions"] == []
    applied = delivery.apply(previous=old)
    assert applied["status"] == "applied"
    assert set(applied["publication"]["pack_ids"]) == set(data["packs"])
    assert applied["proofs"]["h3_nkd_steering"]["permissions"]["digest"] == data["packs"]["h3_nkd_steering"]["digest"]
    assert verify_release_default(root / "h3_nkd_steering", data["packs"]["h3_nkd_steering"])["origin"] == "default"
    assert read_pin(root / "astrid_motion/PIN")["digest"] == old_motion["digest"]
    assert tree_snapshot(root / "user_owned") == user_before
    delivery.rollback(previous=old)
    assert not (root / "h3_nkd_steering").exists()
    assert read_pin(root / "astrid_motion/PIN") == old_motion
    assert tree_snapshot(root / "user_owned") == user_before

    delivery.apply(previous=old)
    install_group(source="", packs={}, packs_root=root, python_packages={},
                  remove=("h3_nkd_steering",))
    assert delivery.needs_repair() == {"needed": False}
    before = tree_snapshot(root)
    assert delivery.apply(previous=new)["status"] == "unchanged"
    assert tree_snapshot(root) == before
    assert read_group(root).removals == ("h3_nkd_steering",)
    install_group(source=repo.bare.as_uri(), revision=repo.commit, packs={"h3_nkd_steering": "h3_nkd_steering"},
                  packs_root=root, python_packages={}, origin="user")
    assert read_group(root).removals == ()
    assert read_pin(root / "h3_nkd_steering/PIN")["origin"] == "user"
    # Same-ID explicit user ownership is not permission for defaults to take
    # it over; the existing frozen-list policy safely refuses reconciliation.
    before = tree_snapshot(root)
    with pytest.raises(PackInstallError) as failure:
        delivery.apply(previous=new)
    assert failure.value.code == "default_pin_conflict"
    assert tree_snapshot(root) == before
    assert tree_snapshot(root / "user_owned") == user_before


def test_stock_group_candidate_delivers_the_published_baseline_and_rolls_back(venue):
    """The adapter delivers host, nkd and dials at the published pins; rollback returns the prior pair."""
    from tests.core.pack.test_transaction import tree_snapshot
    from tests.packs.h3_av import stock_bundle as sb

    repo, root, candidate = venue
    repo.write_pack("astrid_motion", "synthetic retained motion\n")
    repo.publish()
    old = candidate("old-stock", repo.defaults_manifest(("astrid_motion",)))
    delivery.prepare()
    delivery.apply()
    install_group(source=repo.bare.as_uri(), revision=repo.commit, packs={"user_owned": "user_owned"},
                  packs_root=root, python_packages=HOST_PACKAGES, origin="user")
    old_motion = read_pin(root / "astrid_motion/PIN")
    user_before = tree_snapshot(root / "user_owned")

    sb.stage(repo.work)
    repo.publish()
    stock = sb.pinned_manifest(repo, sb.CONSUMERS[0])
    data = {**repo.defaults_manifest(("astrid_motion",)), "packs": {
        **repo.defaults_manifest(("astrid_motion",))["packs"], **stock["packs"]}}
    new = candidate("new-stock", data)
    before = tree_snapshot(root)
    prepared = delivery.prepare()
    assert tree_snapshot(root) == before
    assert set(prepared["proofs"]) >= set(sb.STOCK)

    applied = delivery.apply(previous=old)
    assert applied["status"] == "applied"
    assert set(applied["publication"]["pack_ids"]) == set(data["packs"])
    published = sb.baseline()["packs"]
    for pack_id in sb.STOCK:
        assert applied["proofs"][pack_id]["permissions"]["digest"] == published[pack_id]["digest"]
        assert verify_release_default(root / pack_id, data["packs"][pack_id])["origin"] == "default"
        assert pack_digest(root / pack_id) == published[pack_id]["digest"]
    assert {pin["commit"] for pin in (read_pin(root / p / "PIN") for p in sb.STOCK)} == {repo.commit}
    assert read_pin(root / "astrid_motion/PIN")["digest"] == old_motion["digest"]
    assert tree_snapshot(root / "user_owned") == user_before

    delivery.rollback(previous=old)
    assert not any((root / pack_id).exists() for pack_id in sb.STOCK)
    assert read_pin(root / "astrid_motion/PIN") == old_motion
    assert tree_snapshot(root / "user_owned") == user_before

    # Forward again, then a recorded opt-out of the children survives a repeated delivery.
    delivery.apply(previous=old)
    install_group(source="", packs={}, packs_root=root, python_packages=HOST_PACKAGES, remove=("dials", "nkd"))
    assert delivery.needs_repair() == {"needed": False}
    kept = tree_snapshot(root)
    assert delivery.apply(previous=new)["status"] == "unchanged"
    assert tree_snapshot(root) == kept
    assert read_group(root).removals == ("dials", "nkd")
    assert pack_digest(root / sb.HOST) == published[sb.HOST]["digest"]


# --- One attempt-bound companion confirmation through the installer's prepare and apply. ---
#
# A real release whose host offers two companions. The confirmation names the attempt, the
# release commit and the staged digest of every offered companion. Every case reads the
# collection, its attempt evidence and the receipt back from disk; a "restart" is a new process.

ATTEMPT = "companion-attempt-1"


@pytest.fixture
def offered(venue):
    repo, root, candidate = venue
    release = SimpleNamespace(repo=repo, root=root, candidate=candidate)

    def publish(name: str, payload: str = "v1"):
        for pack_id in ("host", "nkd", "ramp"):
            repo.write_pack(pack_id, f"{pack_id} {payload}\n")
        host = repo.work / "host/pack.yaml"
        host.write_text(host.read_text().split("default_addons:")[0] + "default_addons: [nkd, ramp]\n")
        repo.publish()
        manifest = {"agent": {"sha": "fixture"}, "requested_packs": ["host"],
                    "packs": repo.defaults_manifest(("host", "nkd", "ramp"))["packs"]}
        return candidate(name, manifest), manifest

    def choice(manifest, attempt=ATTEMPT, confirmed=("nkd",), declined=("ramp",)):
        pins = manifest["packs"]
        return {"attempt_id": attempt, "revision": pins["host"]["commit"],
                "confirmed": {i: pins[i]["digest"] for i in confirmed},
                "declined": {i: pins[i]["digest"] for i in declined}}

    release.publish, release.choice = publish, choice
    return release


_FRESH_PROCESS = """
import json, os, sys, time
from pathlib import Path
from astrid.core.pack.install import PackInstallError
from astrid.installer import default_packs as delivery

folder, manifest, request = Path(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[3])
delivery._version = delivery.installed_release_manifest = lambda *args, **kwargs: (folder, manifest)

def boundary(phase):
    if phase == request.get("die_at"):
        os._exit(73)
    if phase == request.get("hold_at"):
        Path(request["marker"]).write_text(phase)
        time.sleep(request["hold"])

try:
    previous = Path(request["previous"]) if request.get("previous") else None
    if request["operation"] == "prepare":
        value = delivery.prepare(request["companions"])
    else:
        value = delivery.apply(previous=previous, boundary=boundary, companions=request["companions"])
    print(json.dumps(value))
except PackInstallError as exc:
    print(json.dumps({"error": exc.code}))
"""


def _spawn(folder, manifest, companions, operation="apply", **extra):
    request = {"operation": operation, "companions": companions, **extra}
    return subprocess.Popen([sys.executable, "-B", "-c", _FRESH_PROCESS, str(folder), json.dumps(manifest),
                             json.dumps(request)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def _finish(process, *, code=0):
    out, err = process.communicate(timeout=300)
    assert process.returncode == code, err
    return json.loads(out) if out.strip() else None


def _state(root: Path) -> dict:
    return json.loads((root / ".group.json").read_bytes())


def _attempts(root: Path) -> dict:
    sidecar = root / ".group-attempts.json"
    return _state(root).get("attempts") or (json.loads(sidecar.read_bytes())["attempts"] if sidecar.exists() else {})


def _receipt(folder: Path) -> dict:
    return json.loads((folder / "default-packs.json").read_bytes())


def test_first_decline_is_one_publication_that_ordinary_default_repair_never_repeats(offered):
    from tests.core.pack.test_transaction import tree_snapshot

    folder, manifest = offered.publish("first")
    root, confirmation = offered.root, offered.choice(manifest)
    prepared = delivery.prepare(confirmation)
    # Staging is a private proof: the user's collection does not exist yet.
    assert not root.exists()
    stage = read_group(folder / "default-packs-stage/packs")
    assert (stage.transaction_id, stage.revision) == (prepared["transaction_id"], prepared["revision"])
    assert set(stage.paths) == {"host", "nkd"} and stage.removals == ("ramp",)

    applied = delivery.apply(companions=confirmation)
    assert applied["status"] == "applied"
    assert applied["companions"] == {"confirmed": ["nkd"], "declined": ["ramp"]}
    group = read_group(root)
    assert set(group.paths) == {"host", "nkd"} and group.removals == ("ramp",) and group.revision == 1
    assert not (root / "ramp").exists()
    evidence = _attempts(root)[ATTEMPT]
    assert evidence["transaction_id"] == group.transaction_id == applied["publication"]["transaction_id"]
    assert (evidence["result"]["confirmed"], evidence["result"]["declined"]) == (["nkd"], ["ramp"])
    assert _receipt(folder)["status"] == "applied"
    assert delivery.needs_repair() == {"needed": False}
    assert delivery.apply(previous=folder)["status"] == "unchanged"

    # Ordinary default repair of the same release is a different publication: no attempt is
    # taken, none is added, the decline is kept and the receipt carries no confirmation.
    shutil.rmtree(root / "nkd")
    assert delivery.needs_repair() == {"needed": True}
    repaired = delivery.apply(previous=folder)
    assert repaired["status"] == "applied" and "companions" not in repaired
    assert repaired["publication"]["transaction_id"] != evidence["transaction_id"]
    assert set(read_group(root).paths) == {"host", "nkd"} and read_group(root).removals == ("ramp",)
    assert verify_release_default(root / "nkd", manifest["packs"]["nkd"])["origin"] == "default"
    assert set(_attempts(root)) == {ATTEMPT} and _attempts(root)[ATTEMPT] == evidence

    # The confirmation is still answered from its own commit, not from the repair that followed it.
    before = tree_snapshot(root)
    replay = delivery.apply(previous=folder, companions=confirmation)
    assert replay == {"status": "replayed", "manifest_sha256": replay["manifest_sha256"],
                      "transaction_id": evidence["transaction_id"], "revision": evidence["revision"]}
    assert tree_snapshot(root) == before


@pytest.mark.parametrize("phase", ["before_swap", "swapped"])
def test_a_process_lost_before_or_after_publication_is_recovered_by_the_retry_from_a_fresh_process(offered, phase):
    folder, manifest = offered.publish("interrupted")
    root, confirmation = offered.root, offered.choice(manifest)
    delivery.prepare(confirmation)
    _finish(_spawn(folder, manifest, confirmation, die_at=phase), code=73)

    receipt = _receipt(folder)
    assert receipt["status"] == "prepared" and receipt["companions"] == {"confirmed": ["nkd"], "declined": ["ramp"]}
    if phase == "before_swap":
        # Nothing was published and nothing of the attempt was kept.
        assert not (root / ".group.json").exists() and not (root / ".group-attempts.json").exists()
    else:
        published = read_group(root)
        assert (published.transaction_id, published.revision) == (
            receipt["publication"]["transaction_id"], receipt["publication"]["revision"])
        assert published.removals == ("ramp",) and set(_attempts(root)) == {ATTEMPT}

    retry = _finish(_spawn(folder, manifest, confirmation))
    group = read_group(root)
    assert set(group.paths) == {"host", "nkd"} and group.removals == ("ramp",) and group.revision == 1
    if phase == "before_swap":
        assert retry["status"] == "applied" and retry["publication"]["revision"] == 1
    else:
        assert retry == {"status": "replayed", "manifest_sha256": retry["manifest_sha256"],
                         "transaction_id": receipt["publication"]["transaction_id"], "revision": 1}
    final = _receipt(folder)
    assert final["status"] == "applied" and final["publication"]["transaction_id"] == group.transaction_id
    assert _attempts(root)[ATTEMPT]["transaction_id"] == group.transaction_id
    assert delivery.needs_repair() == {"needed": False}


def test_racing_confirmations_publish_once_and_a_changed_one_is_refused(offered):
    folder, manifest = offered.publish("racing")
    root, confirmation = offered.root, offered.choice(manifest)
    delivery.prepare(confirmation)
    marker = folder / "winner-holds-custody"
    winner = _spawn(folder, manifest, confirmation, hold_at="before_swap", marker=str(marker), hold=8)
    deadline = time.monotonic() + 180
    while not marker.exists():
        assert winner.poll() is None and time.monotonic() < deadline, "the first confirmation never reached publication"
        time.sleep(0.05)
    identical = _spawn(folder, manifest, confirmation)
    changed = _spawn(folder, manifest, offered.choice(manifest, confirmed=("ramp",), declined=("nkd",)))
    won = _finish(winner)
    assert won["status"] == "applied"
    published = read_group(root)
    assert (published.transaction_id, published.revision) == (won["publication"]["transaction_id"], 1)
    assert _finish(identical) == {"status": "replayed", "manifest_sha256": won["manifest_sha256"],
                                  "transaction_id": published.transaction_id, "revision": 1}
    assert _finish(changed) == {"error": "attempt_conflict"}
    assert read_group(root).transaction_id == published.transaction_id
    assert set(read_group(root).paths) == {"host", "nkd"} and read_group(root).removals == ("ramp",)
    assert _receipt(folder)["status"] == "applied" and set(_attempts(root)) == {ATTEMPT}


def test_a_changed_release_payload_cannot_reuse_the_attempt_and_an_update_keeps_the_decision(offered):
    from tests.core.pack.test_transaction import tree_snapshot

    first, one = offered.publish("one")
    root = offered.root
    install_group(source=offered.repo.bare.as_uri(), revision=offered.repo.commit, packs={"user_owned": "user_owned"},
                  packs_root=root, python_packages={}, origin="user")
    user = tree_snapshot(root / "user_owned")
    confirmation = offered.choice(one)
    delivery.prepare(confirmation)
    decided = delivery.apply(companions=confirmation)
    old = {i: (root / i / "payload.txt").read_text() for i in ("host", "nkd")}
    assert old == {"host": "host v1\n", "nkd": "nkd v1\n"} and decided["status"] == "applied"

    second, two = offered.publish("two", "v2")
    changed = offered.choice(two)  # the same attempt ID, now naming another commit and other digests
    delivery.prepare(changed)
    before = tree_snapshot(root)
    with pytest.raises(PackInstallError) as conflict:
        delivery.apply(previous=first, companions=changed)
    assert conflict.value.code == "attempt_conflict"
    assert tree_snapshot(root) == before
    assert not (second / "default-packs.json").exists()  # no publication was prepared for the refused input

    # The release itself still updates through ordinary delivery, and the decision survives it.
    updated = delivery.apply(previous=first)
    assert updated["status"] == "applied" and "companions" not in updated
    assert {i: (root / i / "payload.txt").read_text() for i in ("host", "nkd")} == {"host": "host v2\n", "nkd": "nkd v2\n"}
    assert read_group(root).removals == ("ramp",) and not (root / "ramp").exists()
    assert tree_snapshot(root / "user_owned") == user and read_pin(root / "user_owned/PIN")["origin"] == "user"
    assert _attempts(root)[ATTEMPT]["transaction_id"] == decided["publication"]["transaction_id"]
    with pytest.raises(PackInstallError) as still:
        delivery.apply(previous=first, companions=changed)
    assert still.value.code == "attempt_conflict"

    delivery.rollback(previous=first)
    assert {i: (root / i / "payload.txt").read_text() for i in ("host", "nkd")} == old
    assert read_group(root).removals == ("ramp",) and not (root / "ramp").exists()
    assert tree_snapshot(root / "user_owned") == user and read_pin(root / "user_owned/PIN")["origin"] == "user"


def test_rolling_back_a_decision_keeps_the_decline_and_the_evidence_and_never_commits_it_twice(offered):
    from tests.core.pack.test_transaction import tree_snapshot

    folder, manifest = offered.publish("rollback")
    root, confirmation = offered.root, offered.choice(manifest)
    install_group(source=offered.repo.bare.as_uri(), revision=offered.repo.commit, packs={"user_owned": "user_owned"},
                  packs_root=root, python_packages={}, origin="user")
    user = tree_snapshot(root / "user_owned")
    delivery.prepare(confirmation)
    decided = delivery.apply(companions=confirmation)
    assert set(read_group(root).paths) == {"host", "nkd", "user_owned"}

    rolled = delivery.rollback()
    assert rolled["status"] == "rolled_back" and rolled["companions"] == decided["companions"]
    group = read_group(root)
    assert set(group.paths) == {"user_owned"} and group.removals == ("ramp",)
    assert tree_snapshot(root / "user_owned") == user and read_pin(root / "user_owned/PIN")["origin"] == "user"
    assert _attempts(root)[ATTEMPT]["transaction_id"] == decided["publication"]["transaction_id"]

    # The attempt is spent: the same confirmation is replayed, not published again.
    before = tree_snapshot(root)
    assert delivery.apply(companions=confirmation)["status"] == "replayed"
    assert tree_snapshot(root) == before
