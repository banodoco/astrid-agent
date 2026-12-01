#!/usr/bin/env python3
"""CS-11 witness in the existing PACK-DELIVERY installed-interpreter venue.

Stage the scratch candidate with the real Backend.stage, as for
prove_installed_default_delivery.py. For an update, stage a second version
using the genuine R15 manifest and its own Backend.stage (R15 predates the
R16 default-delivery adapter). The prior's installed interpreter applies its
frozen manifest through the existing release pack group transaction.
Do not start services or select either version beforehand. Run this file with
the candidate's noneditable Python (-I), HOME/USERPROFILE set to the isolated
home, and a clean checkout of the exact reviewed poms_packs source.

Both program and home must be separate direct children of --scratch. Run
fresh and update in different scratch directories; --previous selects the
update case. The prior uses the historical R15 executable and motion pin.
This does not publish a release or provision ComfyUI.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

REPO = "https://github.com/banodoco/poms_packs"
COMMIT = "601ae1a2ea19079191c410085f6b4fa1af403a9e"
PRIOR = "2379ab54aca522019ff4f869cfdf9375bdb56dfc"
MOTION = "astrid_motion"
NKD = "h3_nkd_steering"
DIGESTS = {
    MOTION: "be6abd1feb9759eca56364c6a2ccded470977aaf965a8e208cdd4f1bedcf77cf",
    NKD: "faeb64cae20990eb1c8859f299dac7e5c623df22ddaec33d218cbee90df22c52",
}
TREES = {
    MOTION: "9668568025190d0a8b5742cda0aec32ffaf9d5d0",
    NKD: "f2d4ae8bc07db77b8df04bfded193f133f91e917",
}
FILE_COUNTS = {MOTION: 64, NKD: 5}
PRIOR_AGENT = "dc45d97c6bc2734cbfb9b2a25b43cb40ed5757e5"
PRIOR_DIGEST = "75234c10217e67ec0f111a4cb6be4a6252e172a9cd382506498d07ce1d241029"
PRIOR_TREE = "94f99abf95305d46b5bea205b39228f4246b98b1"
PRIOR_FILE_COUNT = 64


def _pin(pack_id, commit=COMMIT):
    assert commit == COMMIT or (commit == PRIOR and pack_id == MOTION)
    return {"repo": REPO, "commit": commit, "digest_rule": "pack-tree-v1",
            "digest": PRIOR_DIGEST if commit == PRIOR else DIGESTS[pack_id]}


def _json(path):
    return json.loads(path.read_bytes())


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot(root):
    return {p.relative_to(root).as_posix(): (None if p.is_dir() else _sha(p))
            for p in root.rglob("*")} if root.exists() else {}


def _provisioning_state(home):
    # Compare actual node/model directories within this isolated home, not
    # a real user's home or a synthetic populated Comfy installation.
    roots = [p for p in home.rglob("*") if p.is_dir() and p.name in {"custom_nodes", "models"}]
    return {p.relative_to(home).as_posix(): _snapshot(p) for p in roots}


def _source_receipt(source):
    from astrid.core.pack.identity import pack_digest

    def git(*args):
        return subprocess.check_output(["git", "-C", str(source), *args], text=True).strip()

    assert git("rev-parse", "HEAD") == COMMIT
    assert git("status", "--porcelain", "--untracked-files=all") == ""
    receipt = {}
    for pack_id, digest in DIGESTS.items():
        assert git("rev-parse", f"HEAD:{pack_id}") == TREES[pack_id]
        assert pack_digest(source / pack_id) == digest
        receipt[pack_id] = {"pin": _pin(pack_id), "git_tree": TREES[pack_id]}
    return receipt


def _installed_receipt(root, manifest, *, trees=TREES, file_counts=FILE_COUNTS):
    from astrid.core.pack.identity import pack_digest
    from astrid.core.pack.release_manifest import verify_release_default
    from astrid.core.pack.transaction import read_group

    snapshot = read_group(root)
    rows = {}
    for pack_id, expected in manifest["packs"].items():
        path = snapshot.paths[pack_id]
        pin = verify_release_default(path, expected)
        assert pack_digest(path) == expected["digest"]
        admission = snapshot.admissions[pack_id]
        definitions = path / ".build/definitions.json"
        assert _sha(definitions) == admission["definitionsDigest"]
        assert _json(definitions)["tree"] == trees[pack_id]
        files = [p for p in path.rglob("*") if p.is_file()
                 and p.name != "PIN" and ".build" not in p.relative_to(path).parts]
        assert len(files) == file_counts[pack_id]
        rows[pack_id] = {"pin": pin, "admission": admission,
                         "definitions": _json(definitions), "source_files": len(files)}
    return {"transaction_id": snapshot.transaction_id, "revision": snapshot.revision,
            "packs": rows, "removals": list(snapshot.removals)}


def _prior_python(previous, home, code, *args):
    env = {**os.environ, **previous.env, "HOME": str(home), "USERPROFILE": str(home)}
    return subprocess.check_output(
        [str(previous.python), "-I", "-B", "-c", code, str(previous.root), *map(str, args)],
        env=env, text=True,
    )


def _prior_receipt(root, manifest, previous, home):
    """Prove historical admission with its own reader, never waive R16 authority."""
    from astrid.core.pack.install import PackInstallError
    from astrid.core.pack.release_manifest import verify_release_default
    from astrid.core.pack.transaction import group_read_lock, read_group

    code = """
import hashlib
import json
import re
import sys
from pathlib import Path
from astrid.core.pack import identity, release_manifest, transaction

folder, root = map(Path, sys.argv[1:3])
expected, tree, count, pack_id = json.loads(sys.argv[3]), sys.argv[4], int(sys.argv[5]), sys.argv[6]
assert Path(sys.prefix) == folder / "py"
assert all(Path(module.__file__).is_relative_to(Path(sys.prefix))
           for module in (identity, release_manifest, transaction))
assert root == Path.home() / "Astrid/packs"
manifest = release_manifest.load_release_manifest(folder / "manifest.json")
assert manifest["release"] == 15 and manifest["packs"] == {pack_id: expected}
with transaction.group_read_lock(root):
    snapshot = transaction.read_group(root)
    path = snapshot.paths[pack_id]
    assert path == root / pack_id and pack_id not in snapshot.removals
    assert "h3_nkd_steering" not in snapshot.paths
    pin = identity.read_pin(path / "PIN")
    assert pin == {"version": 1, "origin": "default",
                   "source": expected["repo"] + "#" + pack_id,
                   "commit": expected["commit"], "digest_rule": expected["digest_rule"],
                   "digest": expected["digest"]}
    assert identity.pack_digest(path) == expected["digest"]
    admission = snapshot.admissions[pack_id]
    assert admission["packId"] == pack_id and admission["sourceDigest"] == expected["digest"]
    assert type(admission["committedRevision"]) is int
    assert 1 <= admission["committedRevision"] <= snapshot.revision
    assert re.fullmatch(r"[0-9a-f]{32}", admission["transactionId"])
    if admission["committedRevision"] == snapshot.revision:
        assert admission["transactionId"] == snapshot.transaction_id
    transaction._retained_build_records(root, {pack_id: admission}, snapshot.revision)
    raw = (path / ".build/definitions.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == admission["definitionsDigest"]
    definitions = json.loads(raw)
    assert definitions["version"] == 1
    assert definitions["repository"] == expected["repo"]
    assert definitions["revision"] == expected["commit"]
    assert definitions["tree"] == tree and definitions["subpath"] == pack_id
    assert definitions["source"] == {"kind": "git", "repository": expected["repo"],
                                     "revision": expected["commit"], "tree": tree}
    files = [p for p in path.rglob("*") if p.is_file()
             and p.name != "PIN" and ".build" not in p.relative_to(path).parts]
    assert len(files) == count
    receipt = {"transaction_id": snapshot.transaction_id, "revision": snapshot.revision,
               "removals": list(snapshot.removals),
               "packs": {pack_id: {"pin": pin, "admission": admission,
                                   "definitions": definitions, "source_files": len(files)}},
               "reader": {"prefix": sys.prefix, "python": sys.version}}
print(json.dumps(receipt, sort_keys=True))
"""
    expected = manifest["packs"][MOTION]
    assert expected == _pin(MOTION, PRIOR)
    receipt = json.loads(_prior_python(previous, home, code, root, json.dumps(expected),
                                       PRIOR_TREE, PRIOR_FILE_COUNT, MOTION))
    # R15's wire format predates independent group PIN bindings. Confirm the
    # R16 view of this same group, and expose its strict refusal separately.
    # This is NOT a successful R16 admission of historical bytes.
    with group_read_lock(root):
        snapshot = read_group(root)
        assert (snapshot.transaction_id, snapshot.revision) == (
            receipt["transaction_id"], receipt["revision"])
        assert snapshot.admissions[MOTION] == receipt["packs"][MOTION]["admission"]
        assert MOTION not in snapshot.pins
        try:
            verify_release_default(snapshot.paths[MOTION], expected)
        except PackInstallError as exc:
            assert exc.code == "pin_mismatch"
            assert str(exc) == "Default source or canonical admission differs from the selected release."
            receipt["r16_strict_verifier"] = {"status": "REFUSED", "code": exc.code,
                                              "message": str(exc), "pin_binding": None}
        else:
            raise AssertionError("R16 unexpectedly admitted a historical unbound default")
    return receipt


def _install_prior(previous, root, home):
    """Use R15's real, installed frozen-manifest group route, not R16's adapter."""
    code = """
import sys
from pathlib import Path
from importlib import metadata
from astrid.core.pack import release_manifest

assert Path(release_manifest.__file__).is_relative_to(Path(sys.prefix))
assert Path(sys.prefix) == Path(sys.argv[1]) / "py"
packages = {d.metadata["Name"].lower().replace("_", "-").replace(".", "-"): d.version
            for d in metadata.distributions() if d.metadata["Name"]}
release_manifest.install_release_manifest(
    manifest=Path(sys.argv[1]) / "manifest.json", packs_root=Path(sys.argv[2]),
    python_packages=packages,
)
"""
    assert not root.exists()
    env = {**os.environ, **previous.env, "HOME": str(home), "USERPROFILE": str(home)}
    subprocess.run([str(previous.python), "-I", "-c", code, str(previous.root), str(root)],
                   env=env, check=True)


def _discovery(present):
    from astrid.core.extensions.registry import ExtensionRegistry, ExtensionUnavailable
    from astrid.core.pack.loader import scan_configured_packs

    scan = scan_configured_packs()
    ids = {p.id for p in scan.packs}
    assert {"h3_av", MOTION} <= ids
    assert (NKD in ids) == present
    assert NKD not in {p.pack_id for p in scan.quarantined}
    registry = ExtensionRegistry().load()
    if not present:
        try:
            registry.resolve("h3_av.provider", NKD + ".nkd")
        except ExtensionUnavailable:
            return {"packs": sorted(ids), "provider": None}
        raise AssertionError("Removed provider is still discoverable")
    contribution = registry.resolve("h3_av.provider", NKD + ".nkd")
    assert contribution.pack == NKD and contribution.entry is None
    assert contribution.fields["actions"] == []
    return {"packs": sorted(ids), "provider": {"id": contribution.id,
            "pack": contribution.pack, "api": contribution.api, "digest": contribution.digest}}


def _native_graph(out):
    """CPU compilation only; no workflow submission, node or model setup."""
    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.packs.h3_av.shared import engine_facts
    from astrid.packs.h3_av.shared.compile import compile_preparation
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.request import normalize_request
    from vibecomfy.cli_loader import load_workflow_any

    engine_facts.install(comfyui_facts())
    prompt = "A quiet blue square on a table."
    request = normalize_request({"version": 2, "duration": 5, "prompt": prompt, "media": [],
                                 "settings": {"seed": 42, "steps": 8}})
    prepared = prepare_request(request, asset_map={})
    compiled = compile_preparation(prepared, out_dir=out)
    assert compiled["workflow_inputs"]["prompt"] == prompt
    workflow = load_workflow_any(compiled["workflow"]["workflow.py"]["path"])
    graph = workflow.compile("api", run_inputs=compiled["workflow_inputs"])
    classes = sorted(row["class_type"] for row in graph.values())
    assert classes and not any("NKD" in name for name in classes)
    return {"classes": classes, "prompt": prompt, "profile": compiled["profile"]}


def _add_user(root, home, packages, *, previous=None):
    from astrid.core.pack.transaction import install_group

    source = home / "user-source"
    source.mkdir()
    (source / "pack.yaml").write_text(
        'schema_version: 3\nid: user_fixture\nname: User fixture\nversion: 1.0.0\n'
        'pack_api: "2.0"\ndocumentation: {kind: none, reason: Proof fixture.}\n')
    (source / "notes.txt").write_bytes(b"CS-11 unrelated user bytes\x00preserved\n")
    if previous is None:
        install_group(source=source, packs={"user_fixture": "."}, packs_root=root,
                      python_packages=packages, origin="folder")
    else:
        # The user pack must also predate the update. Installing it with the
        # R16 transaction would introduce a new-format PIN binding into the
        # R15 group and make a genuine historical rollback unreadable by R15.
        code = """
import sys
from importlib import metadata
from pathlib import Path
from astrid.core.pack import transaction

folder, root, source = map(Path, sys.argv[1:4])
assert Path(sys.prefix) == folder / "py"
assert Path(transaction.__file__).is_relative_to(Path(sys.prefix))
assert root == Path.home() / "Astrid/packs"
packages = {d.metadata["Name"].lower().replace("_", "-").replace(".", "-"): d.version
            for d in metadata.distributions() if d.metadata["Name"]}
transaction.install_group(source=source, packs={"user_fixture": "."}, packs_root=root,
                          python_packages=packages, origin="folder")
"""
        _prior_python(previous, home, code, root, source)
    return _snapshot(root / "user_fixture")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scratch", required=True, type=Path)
    parser.add_argument("--version", required=True, type=Path)
    parser.add_argument("--home", required=True, type=Path)
    parser.add_argument("--source-checkout", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--previous", type=Path)
    args = parser.parse_args()
    scratch, folder, home, output = (p.absolute() for p in
                                     (args.scratch, args.version, args.home, args.output))
    program = folder.parent.parent
    assert folder.parent.name == "versions" and program.parent == scratch
    assert home.parent == scratch and home != program and home == Path.home()
    assert all(p.resolve() == p for p in (scratch, folder, home, program))
    assert output.parent == scratch and not output.exists()
    assert Path(sys.prefix) == folder / "py"
    assert not (program / "current").exists()
    root = home / "Astrid/packs"
    assert not root.exists(), "Use a fresh isolated home"
    assert not os.environ.get("ASTRID_PACKS_PATH"), "No external developer pack roots"

    from astrid.core.pack import loader
    from astrid.core.pack.identity import pack_digest, read_pin
    from astrid.core.pack.install import PackInstallError
    from astrid.core.pack.release_manifest import installed_release_manifest, install_release_manifest
    from astrid.core.pack.transaction import install_group, read_group
    from astrid.installer import default_packs as delivery
    from astrid.installer.backend import Backend
    from astrid.installer.core import Version, current, switch

    assert all(Path(m.__file__).is_relative_to(Path(sys.prefix)) for m in (delivery, loader))
    version = Version.load(_json(folder / "version.json"))
    os.environ.update(version.env)
    os.environ.update(HOME=str(home), USERPROFILE=str(home), ASTRID_NO_BROWSER="1",
                      XDG_CONFIG_HOME=str(home / ".config"), XDG_DATA_HOME=str(home / ".local/share"),
                      XDG_STATE_HOME=str(home / ".local/state"))
    assert Path.home() == home and not os.environ.get("ASTRID_PACKS_PATH")
    backend = Backend(program, output.with_suffix(".commands.log"),
                      Path(version.env["ASTRID_INSTALL_UV"]))
    manifest = installed_release_manifest(selected=False)[1]
    assert manifest["release"] == 16
    assert manifest["packs"] == {pack_id: _pin(pack_id) for pack_id in DIGESTS}
    assert "requested_packs" not in manifest
    prepared = _json(folder / "default-packs-prepared.json")
    assert prepared["manifest_sha256"] == _sha(folder / "manifest.json")
    assert set(prepared["proofs"]) == set(DIGESTS)
    compiler = prepared["proofs"][MOTION]["rendering"]
    assert len(compiler) == 20 and all(row["bytes"] > 0 and row["syntax_exit"] == 0 for row in compiler)
    nkd_consent = prepared["proofs"][NKD]["permissions"]
    assert nkd_consent["id"] == NKD and nkd_consent["commit"] == COMMIT
    assert nkd_consent["digest"] == DIGESTS[NKD]
    assert not any(nkd_consent[key] for key in ("permissions", "secrets", "action_secrets", "network"))
    assert prepared["proofs"][NKD]["rendering"] == []
    packages = delivery._packages()
    source = _source_receipt(args.source_checkout.absolute())
    evidence = {"venue": "Backend.stage; noneditable installed interpreter",
                "version": str(folder), "python": sys.version, "prefix": sys.prefix,
                "manifest": manifest, "manifest_sha256": _sha(folder / "manifest.json"),
                "source": source, "prepared": prepared, "cases": []}

    def passed(name, **details):
        evidence["cases"].append({"name": name, "status": "PASS", **details})
        output.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")
        print(name, flush=True)

    provision_before = _provisioning_state(home)
    previous = None
    user_before = None
    if args.previous:
        previous_folder = args.previous.absolute()
        assert previous_folder.parent == folder.parent and previous_folder != folder
        previous = Version.load(_json(previous_folder / "version.json"))
        prior_manifest = _json(previous_folder / "manifest.json")
        assert prior_manifest["release"] == 15
        assert prior_manifest["agent"]["sha"] == PRIOR_AGENT
        assert prior_manifest["packs"] == {MOTION: _pin(MOTION, PRIOR)}
        _install_prior(previous, root, home)
        switch(program, previous)
        prior_receipt = _prior_receipt(root, prior_manifest, previous, home)
        assert set(read_group(root).paths) == {MOTION}
        user_before = _add_user(root, home, packages, previous=previous)
        prior_with_user = _prior_receipt(root, prior_manifest, previous, home)
        assert prior_with_user["packs"][MOTION] == prior_receipt["packs"][MOTION]
        assert set(read_group(root).paths) == {MOTION, "user_fixture"}
        assert not read_group(root).pins
        passed("actual-motion-only-prior-fixture", previous_manifest_sha256=_sha(previous_folder / "manifest.json"),
               previous_manifest=prior_manifest, installed=prior_receipt, with_user=prior_with_user)

    # Refusal after real staging/consent and before group publication; the
    # adapter's durable prepared receipt is subsequently replayed by Backend.
    before = _snapshot(root)

    def refuse_before_swap(phase):
        if phase == "before_swap":
            raise RuntimeError("CS-11 staged interruption")

    try:
        delivery.apply(previous=previous.root if previous else None, boundary=refuse_before_swap)
    except RuntimeError as exc:
        assert str(exc) == "CS-11 staged interruption"
    else:
        raise AssertionError("Staged interruption did not refuse")
    assert _snapshot(root) == before
    assert current(program) == previous
    interrupted = _json(folder / "default-packs.json")
    assert interrupted["status"] == "prepared"
    passed("staged-failure-preserves-prior-group", receipt=interrupted)

    backend.apply_default_packs(version, previous)
    assert current(program) == previous
    switch(program, version)
    applied = _json(folder / "default-packs.json")
    installed = _installed_receipt(root, manifest)
    assert applied["status"] == "applied"
    assert applied["manifest_sha256"] == evidence["manifest_sha256"]
    assert applied["publication"]["transaction_id"] == installed["transaction_id"]
    assert applied["publication"]["revision"] == installed["revision"]
    assert applied["proofs"][NKD]["permissions"] == nkd_consent
    assert applied["publication"]["pins"] == {i: row["pin"] for i, row in installed["packs"].items()}
    assert backend.default_packs_need_repair(version) is False
    if user_before is not None:
        assert _snapshot(root / "user_fixture") == user_before
    passed("compatible-update" if previous else "fresh-default-delivery", receipt=applied,
           installed=installed, discovery=_discovery(True))

    # Actual retained generation rollback, not a re-fetch/copy of old source.
    backend.rollback_default_packs(previous, version)
    rolled_back = _json(folder / "default-packs.json")
    assert rolled_back["status"] == "rolled_back"
    assert NKD not in read_group(root).paths
    if previous:
        restored_prior = _prior_receipt(root, prior_manifest, previous, home)
        assert restored_prior["packs"][MOTION]["pin"] == prior_receipt["packs"][MOTION]["pin"]
        assert restored_prior["packs"][MOTION]["definitions"] == prior_receipt["packs"][MOTION]["definitions"]
        assert _snapshot(root / "user_fixture") == user_before
        switch(program, previous)
        passed("rollback", receipt=rolled_back, restored_prior=restored_prior)
    else:
        assert not read_group(root).paths
        passed("rollback", receipt=rolled_back)
    backend.apply_default_packs(version, previous or version)
    switch(program, version)
    _installed_receipt(root, manifest)
    if user_before is None:
        user_before = _add_user(root, home, packages)
    assert _snapshot(root / "user_fixture") == user_before

    before = _snapshot(root)
    bad = {**manifest, "packs": {**manifest["packs"], NKD: {**manifest["packs"][NKD], "digest": "0" * 64}}}
    try:
        install_release_manifest(manifest=bad, packs_root=root, python_packages=packages)
    except PackInstallError as exc:
        assert exc.code == "pin_mismatch"
    else:
        raise AssertionError("Incompatible digest accepted")
    assert _snapshot(root) == before
    passed("incompatible-pin-preserves-group")

    previews = []

    def decline(changes):
        previews.append({pack_id: {"after": item["after"], "permissions": item["permissions"]}
                         for pack_id, item in changes["packs"].items()})
        return False

    try:
        install_release_manifest(manifest=manifest, packs_root=root, python_packages=packages, consent=decline)
    except PackInstallError as exc:
        assert exc.code == "user_cancelled"
    else:
        raise AssertionError("Declined staged consent accepted")
    assert len(previews) == 1 and set(previews[0]) == set(DIGESTS)
    assert previews[0][NKD]["permissions"] == []
    assert _snapshot(root) == before
    passed("declined-consent-preserves-group", preview=previews[0])

    # Ordinary user removal and repair honor the tombstone.
    install_group(source="", packs={}, packs_root=root, python_packages=packages, remove=(NKD,))
    removed = read_group(root)
    assert removed.removals == (NKD,)
    assert backend.default_packs_need_repair(version) is False
    backend.apply_default_packs(version, version)
    assert read_group(root).transaction_id == removed.transaction_id
    assert not (root / NKD).exists()
    passed("opt-out-survives-default-reconcile", discovery=_discovery(False),
           transaction=removed.transaction_id, native_cpu_graph=_native_graph(scratch / "native-no-nkd"))

    # An explicit user-owned exact re-add clears the tombstone; a later default
    # repair must refuse taking over that user ownership, not silently convert it.
    readd_previews = []

    def consent_readd(changes):
        item = changes["packs"][NKD]
        assert item["after_digest"] == DIGESTS[NKD] and item["after"]["origin"] == "user"
        readd_previews.append(dict(item["after"]))
        return True

    install_group(source=REPO, revision=COMMIT, packs={NKD: NKD}, packs_root=root,
                  python_packages=packages, expected_digests={NKD: DIGESTS[NKD]},
                  origin="user", consent=consent_readd)
    assert read_group(root).removals == ()
    pin = read_pin(root / NKD / "PIN")
    assert pin["origin"] == "user" and pin["digest"] == pack_digest(root / NKD) == DIGESTS[NKD]
    assert readd_previews == [pin]
    before = _snapshot(root)
    try:
        delivery.apply(previous=folder)
    except PackInstallError as exc:
        assert exc.code == "default_pin_conflict"
    else:
        raise AssertionError("Default repair took over explicitly re-added user pack")
    assert _snapshot(root) == before
    assert _snapshot(root / "user_fixture") == user_before
    passed("explicit-readd-preserves-user-ownership", pin=pin, discovery=_discovery(True))
    assert _provisioning_state(home) == provision_before
    passed("no-node-model-provisioning-in-isolated-home",
           observed_directories=sorted(provision_before))
    evidence["result"] = "PASS"
    output.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    main()
