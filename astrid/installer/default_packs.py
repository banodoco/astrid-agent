"""Installed release defaults through the existing canonical group transaction.

This adapter runs in the real version's noneditable interpreter. Preparation
is private; application is called only after the installer's existing stop
fence. A write-ahead group receipt makes application and rollback replayable.
No acquisition, collection exchange, or build policy is implemented here.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
from dataclasses import replace
from importlib import metadata
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrid.installer.core import absolute

if TYPE_CHECKING:  # the names _load() binds at run time; type checkers see the real ones
    from astrid.core.pack.identity import _validate_pin, pack_digest, read_pin
    from astrid.core.pack.install import PackInstallError, _git_source
    from astrid.core.pack.release_manifest import (
        _default_pins,
        install_release_manifest,
        installed_release_manifest,
        load_release_manifest,
        release_pins,
        verify_release_default,
    )
    from astrid.core.pack.transaction import group_read_lock, read_group, rollback_group

# The pack machinery needs third-party packages that the stdlib-only installer bootstrap does not have, while
# this module runs in the installed version's own environment. Bind it on first use so that importing every
# installer module (the bootstrap's cold-import check) stays stdlib-only.


def _load() -> None:
    global _validate_pin, pack_digest, read_pin, PackInstallError, _git_source, _default_pins, install_release_manifest, installed_release_manifest, load_release_manifest, release_pins, verify_release_default, group_read_lock, read_group, rollback_group
    if "read_group" in globals():
        return
    from astrid.core.pack.identity import _validate_pin, pack_digest, read_pin
    from astrid.core.pack.install import PackInstallError, _git_source
    from astrid.core.pack.release_manifest import (
        _default_pins,
        install_release_manifest,
        installed_release_manifest,
        load_release_manifest,
        release_pins,
        verify_release_default,
    )
    from astrid.core.pack.transaction import group_read_lock, read_group, rollback_group


_PACK_NAMES = frozenset({
    "_validate_pin", "pack_digest", "read_pin", "PackInstallError", "_git_source", "_default_pins",
    "install_release_manifest", "installed_release_manifest", "load_release_manifest", "release_pins",
    "verify_release_default", "group_read_lock", "read_group", "rollback_group",
})


def __getattr__(name: str) -> Any:
    """Module attribute access (and a test patching a name) binds the pack machinery first."""
    if name in _PACK_NAMES:
        _load()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

_RECEIPT = "default-packs.json"
_PREPARED = "default-packs-prepared.json"
_SCHEMA = "astrid-installed-defaults/v1"


def _read_record(path: Path, *, required: bool = False) -> dict:
    """Receipts cannot follow aliases or silently accept duplicate JSON keys."""
    _load()
    from runtime_protocol import platform

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate receipt field.")
            result[key] = value
        return result

    try:
        absolute(path)
        info = path.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or not platform.is_current_user(info)
                or (os.name != "nt" and info.st_mode & 0o022)
                or (os.name == "nt" and not platform.is_owner_only(path))):
            raise ValueError("Untrusted receipt file.")
        value = json.loads(path.read_bytes(), object_pairs_hook=unique)
        if not isinstance(value, dict):
            raise ValueError("Receipt must be an object.")
        return value
    except FileNotFoundError:
        if not required:
            return {}
        raise PackInstallError("invalid_state", "The installed default-delivery receipt is missing.") from None
    except (OSError, ValueError, TypeError) as exc:
        raise PackInstallError("invalid_state", "The installed default-delivery receipt is invalid.") from exc


def _write_record(path: Path, value: dict) -> None:
    from runtime_protocol import platform

    absolute(path)
    fd, temporary = platform.private_temporary(path.parent, ".default-packs-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write((json.dumps(value, sort_keys=True, allow_nan=False) + "\n").encode())
            stream.flush()
            os.fsync(stream.fileno())
        platform.durable_replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _packages() -> dict[str, str]:
    found: dict[str, str] = {}
    for dist in metadata.distributions():
        name = dist.metadata["Name"]
        if name:
            found[name.lower().replace("_", "-").replace(".", "-")] = dist.version
    return found


def _manifest_hash(folder: Path) -> str:
    return hashlib.sha256((folder / "manifest.json").read_bytes()).hexdigest()


def _collection() -> Path:
    # The same canonical writable collection as packs add/remove and the host.
    # ASTRID_PACKS_PATH never changes the identity of this collection.
    from astrid.core.pack.cli_manage import _selected_root
    return _selected_root(None)


def _version() -> tuple[Path, dict[str, Any]]:
    _load()
    installed = installed_release_manifest(selected=False)
    if installed is None:
        raise PackInstallError("invalid_release_manifest", "Default delivery requires the version's installed interpreter.")
    return installed


def _rendering_proof(root: Path) -> list[dict[str, Any]]:
    """Validate the declared rendering union with the existing strict compiler.

    Developer preview programs are retained and hashed by pack-tree-v1, but
    are not passed off as project browser modules. The project-pack gate is
    unchanged and continues to reject unsupported preview code loading.
    """
    _load()
    from astrid.core.element import project_packs as pp
    from astrid.pack_build import compile_element_module

    entry, resources = pp._resources(root, expected_pack_id=root.name)
    rendering = entry.definition.rendering
    if not rendering:
        return []
    names = {item["path"] for item in rendering.values()}
    names.update(resource["path"] for item in rendering.values() for resource in item.get("resources", ()))
    pp._check_imports(root, {name: resources[name] for name in sorted(names)})
    node, api = pp._renderer_compiler()
    contract = Path(__file__).resolve().parents[1] / "packs/rendering/shared/element_contracts.ts"
    before, contract_hash = pack_digest(root), hashlib.sha256(contract.read_bytes()).hexdigest()
    results = []
    with tempfile.TemporaryDirectory(prefix="astrid-default-compile-") as directory:
        for index, (definition, _descriptor) in enumerate(pp._definitions(root, entry)):
            component = definition.component.relative_to(root).as_posix()
            if component not in names:
                raise ValueError("Rendering entry is outside its declared resource union.")
            output = compile_element_module(node, api, root, component, pp._node_env(), rendering_contract=contract)
            if not output.strip():
                raise ValueError("Rendering compiler returned an empty module.")
            target = Path(directory) / f"{index}.mjs"
            target.write_bytes(output)
            checked = subprocess.run([str(node), "--check", str(target)], env=pp._node_env(),
                                     stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
            if checked.returncode:
                raise ValueError("Compiled rendering module failed Node syntax validation.")
            results.append({"id": definition.id, "component": component, "bytes": len(output),
                            "sha256": hashlib.sha256(output).hexdigest(), "syntax_exit": checked.returncode,
                            "contract_sha256": contract_hash})
    if pack_digest(root) != before or hashlib.sha256(contract.read_bytes()).hexdigest() != contract_hash:
        raise ValueError("Rendering validation changed its source or selected contract.")
    return results


def _install(manifest: dict, root: Path, *, on_prepared=None, boundary=None, companions=None):
    _load()
    from astrid.core.pack.cli_manage import (
        TOOLCHAIN_ENV,
        _build_inputs,
        _check_staged_builds,
        _consent_details,
    )

    source, revision, packs, _digests = _default_pins(manifest)
    builds, toolchain = (_build_inputs(source, revision, packs, os.environ.get(TOOLCHAIN_ENV))
                         if packs else ({}, None))
    proofs: dict[str, Any] = {}

    def consent(changes):
        # The enclosing install/update consent selects this exact release.
        # It grants no pack capability or secret access. Bind that selection
        # to the staged identities before any builder or publication runs.
        _check_staged_builds(changes, builds)
        for pack_id, change in changes["packs"].items():
            pin = manifest["packs"][pack_id]
            if (change["after"]["commit"] != pin["commit"]
                    or change["after_digest"] != pin["digest"]
                    or change["after"]["origin"] != "default"):
                raise PackInstallError("pin_mismatch", "Staged defaults differ from the selected release.")
            staged = Path(change["staged_root"])
            proofs[pack_id] = {"permissions": _consent_details(staged, source=source, commit=revision),
                               "rendering": _rendering_proof(staged)}
        return True

    result = install_release_manifest(manifest=manifest, packs_root=root, python_packages=_packages(),
                                      builds=builds, toolchain=toolchain, consent=consent,
                                      on_prepared=on_prepared, boundary=boundary,
                                      **({} if companions is None else {"companions": companions}))
    return result, proofs


def prepare(companions: dict | None = None) -> dict:
    """Stage the selected release's defaults; a companion confirmation is staged identically.

    The staging collection is a private proof, not the user's: it has its own
    group revision, so only the source revision and staged identities bind.
    """
    folder, manifest = _version()
    if "packs" not in manifest:
        return {"status": "legacy-no-default-list"}
    root = folder / "default-packs-stage" / "packs"
    staged = None if companions is None else {k: v for k, v in companions.items() if k != "group_revision"}
    result, proofs = _install(manifest, root, companions=staged)
    record = {"schema": _SCHEMA, "manifest_sha256": _manifest_hash(folder),
              "transaction_id": result.transaction_id, "revision": result.revision, "proofs": proofs}
    _write_record(folder / _PREPARED, record)
    return record


def _matches(manifest: dict, root: Path) -> bool:
    _load()
    with group_read_lock(root):
        return _matches_locked(manifest, root)


def _selected_default_pins(manifest: dict, snapshot, *, candidates=()) -> dict:
    """Project the existing companion policy from verified, already-local packs.

    The collection supplies removal/retained-origin context. Candidate groups
    supply exact release metadata, including a prepared version during recovery.
    Nothing is acquired, built or published to answer this read-only question.
    """
    _load()
    from astrid.core.pack.canonical import validate_canonical_pack
    from astrid.core.pack.defaults import _requested_pack_ids, select_default_addons
    from astrid.core.pack.release_manifest import admitted_pack_pin
    from astrid.core.pack.transaction import _BUNDLED_CORE_ROOT, _facts, _paths

    source, revision, packs, _digests = _default_pins(manifest)
    approved = manifest.get("packs", {})
    requested = _requested_pack_ids(manifest, packs)
    if set(requested) == set(packs):
        return approved  # Legacy/all-pins manifests retain their strict policy.
    source = _git_source(source) if source else None
    removed = frozenset(snapshot.removals)
    requested = tuple(i for i in requested if i not in removed)
    pins = {i: {**pin, "repo": source} for i, pin in approved.items()}
    staged = {}
    for pack_id, pin in approved.items():
        for candidate in candidates or (snapshot,):
            path = candidate.paths.get(pack_id)
            if path is None:
                continue
            try:
                with group_read_lock(path.parent):
                    verify_release_default(path, pin)
                    metadata = validate_canonical_pack(path, expected_pack_id=pack_id).definition.to_dict()
                staged[pack_id] = (metadata, pins[pack_id])
                break
            except (OSError, ValueError, PackInstallError):
                # An unavailable unselected optional pack is irrelevant. The
                # selector refuses if a reachable companion needs this entry.
                continue
    if any(i not in staged for i in requested):
        raise PackInstallError("pin_mismatch", "A selected default has no exact admitted source metadata.")
    hosts = {i: staged[i][0] for i in requested}
    installed_origins = {}
    for pack_id, path in snapshot.paths.items():
        pin = (admitted_pack_pin(path) if pack_id in snapshot.pins
               else read_pin(path / "PIN") if (path / "PIN").is_file() else {})
        if pin is None:
            raise PackInstallError("pin_mismatch", "A retained pack lost its canonical PIN binding.")
        origin = pin.get("origin", "folder")
        installed_origins[pack_id] = (
            "other_source" if origin == "default" and pin.get("source", "").split("#", 1)[0] != source
            else origin)
        if pack_id not in hosts and pack_id not in removed and pack_id != "personal" and origin != "default":
            metadata, _facts_record = _facts(path)
            if metadata.get("default_addons"):
                hosts[pack_id] = metadata
    for pack_id, path in _paths(_BUNDLED_CORE_ROOT).items():
        if pack_id == "personal" or pack_id in removed:
            continue
        installed_origins.setdefault(pack_id, "core")
        if pack_id in hosts:
            continue
        try:
            metadata = validate_canonical_pack(path, expected_pack_id=pack_id).definition.to_dict()
        except (OSError, ValueError):
            continue  # Match the transaction's canonical bundled-host policy.
        if metadata.get("default_addons"):
            hosts[pack_id] = metadata
    selection = select_default_addons(
        requested=requested, hosts=hosts, approved_pins=pins, staged=staged,
        source=source, revision=revision, origin="default",
        installed_origins=installed_origins, removed=removed)
    return {i: approved[i] for i in selection.pack_ids}


def _matches_locked(manifest: dict, root: Path) -> bool:
    _load()
    snapshot = read_group(root)
    try:
        wanted = _selected_default_pins(manifest, snapshot)
    except (OSError, ValueError, PackInstallError):
        return False
    for pack_id, pin in wanted.items():
        if pack_id in snapshot.removals:
            continue
        path = snapshot.paths.get(pack_id)
        if path is None:
            return False
        try:
            verify_release_default(path, pin)
        except (OSError, ValueError, PackInstallError):
            return False
    for pack_id, path in snapshot.paths.items():
        if pack_id not in wanted and (path / "PIN").is_file() and read_pin(path / "PIN")["origin"] == "default":
            return False
    return True


def needs_repair() -> dict:
    _load()
    folder, manifest = _version()
    prepared = _read_record(folder / _PREPARED, required=True)
    if prepared.get("schema") != _SCHEMA or prepared.get("manifest_sha256") != _manifest_hash(folder):
        raise PackInstallError("invalid_state", "The selected version's default preparation receipt changed.")
    return {"needed": "packs" in manifest and not _matches(manifest, _collection())}


def apply(*, previous: Path | None = None, boundary=None, companions: dict | None = None) -> dict:
    _load()
    folder, manifest = _version()
    if "packs" not in manifest:
        return {"status": "legacy-no-default-list"}
    root = _collection()
    prepared = _read_record(folder / _PREPARED, required=True)
    if prepared.get("schema") != _SCHEMA or prepared.get("manifest_sha256") != _manifest_hash(folder):
        raise PackInstallError("invalid_release_manifest", "Prepare the selected release defaults before activation.")
    if previous is not None:
        previous = absolute(previous)
        if previous.parent != folder.parent:
            raise PackInstallError("invalid_release_manifest", "Previous release must belong to this installation.")
    receipt_path = folder / _RECEIPT
    prior_receipt = _read_record(receipt_path)
    if prior_receipt and prior_receipt.get("status") != "rolled_back":
        _validate_receipt(prior_receipt, folder, root, manifest)
        active = read_group(root)
        proposed = prior_receipt["publication"]
        repairing = previous == folder
        if repairing:
            # A new, explicitly requested repair of the selected release may
            # follow user group transactions. Defaults still honor tombstones
            # and cannot take over user/folder packs. An update recovery must
            # instead match its exact recorded publication below.
            installed_release_manifest()
        elif (active.transaction_id, active.revision) == (proposed["transaction_id"], proposed["revision"]):
            if not _matches(manifest, root):
                raise PackInstallError("pin_mismatch", "Published defaults changed; preserve them and retry the update explicitly.")
            prior_receipt["status"] = "applied"
            _write_record(receipt_path, prior_receipt)
            if companions is None:
                return prior_receipt
            # The publication is final; a confirmation still goes to the
            # transaction to replay its attempt or refuse changed input.
        elif (active.transaction_id, active.revision) != (proposed["previous_transaction_id"], proposed["previous_revision"]):
            raise PackInstallError("rollback_conflict", "The collection advanced outside this interrupted default delivery.")
    # A confirmation always goes to the transaction: it replays an identical
    # committed attempt, refuses a changed one and records declines on commit.
    if companions is None and _matches(manifest, root):
        return {"status": "unchanged", "manifest_sha256": _manifest_hash(folder)}
    record = {"schema": _SCHEMA, "status": "prepared", "manifest_sha256": _manifest_hash(folder),
              "collection": str(root), "previous": str(previous) if previous is not None else None,
              "previous_manifest_sha256": _manifest_hash(previous) if previous is not None else None}
    if companions is not None:
        record["companions"] = {"confirmed": sorted(companions["confirmed"]), "declined": sorted(companions["declined"])}

    def before_publication(value):
        record["publication"] = dict(value)
        _write_record(receipt_path, record)

    result, proofs = _install(manifest, root, on_prepared=before_publication, boundary=boundary,
                              companions=companions)
    if result.replayed:
        # The identical attempt committed before; its receipt was written then.
        return {"status": "replayed", "manifest_sha256": _manifest_hash(folder),
                "transaction_id": result.transaction_id, "revision": result.revision}
    record.update(status="applied", proofs=proofs)
    if (result.transaction_id, result.revision) != (record["publication"]["transaction_id"], record["publication"]["revision"]):
        raise PackInstallError("invalid_state", "Default publication differs from its prepared receipt.")
    _write_record(receipt_path, record)
    return record


def _validate_receipt(record: dict, folder: Path, root: Path, manifest: dict) -> None:
    _load()
    fields = {"schema", "status", "manifest_sha256", "collection", "previous",
              "previous_manifest_sha256", "publication"}
    if (record.get("schema") != _SCHEMA or record.get("manifest_sha256") != _manifest_hash(folder)
            or record.get("collection") != str(root) or not fields <= set(record)
            or set(record) - fields - {"proofs", "rollback", "companions"}
            or record.get("status") not in {"prepared", "applied", "rolled_back"}):
        raise PackInstallError("invalid_state", "Default-delivery receipt disagrees with the installed version or collection.")
    try:
        if record["previous"] is None:
            if record["previous_manifest_sha256"] is not None:
                raise ValueError("Unexpected previous manifest digest.")
        elif (absolute(record["previous"]).parent != folder.parent
              or not re.fullmatch(r"[0-9a-f]{64}", record["previous_manifest_sha256"])):
            raise ValueError("Invalid previous version.")
        for kind in ("publication", "rollback"):
            if kind not in record:
                continue
            value = record[kind]
            if (not isinstance(value, dict) or set(value) != {"transaction_id", "revision", "previous_transaction_id",
                                                            "previous_revision", "pack_ids", "pins"}
                    or not re.fullmatch(r"[0-9a-f]{32}", value["transaction_id"])
                    or type(value["revision"]) is not int or type(value["previous_revision"]) is not int
                    or value["previous_revision"] < 0 or value["revision"] != value["previous_revision"] + 1
                    or (value["previous_transaction_id"] is None) != (value["previous_revision"] == 0)
                    or (value["previous_transaction_id"] is not None
                        and not re.fullmatch(r"[0-9a-f]{32}", value["previous_transaction_id"]))
                    or not isinstance(value["pack_ids"], list) or not value["pack_ids"]
                    or any(not isinstance(i, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", i)
                           or i in {"personal", "core", "astrid"} for i in value["pack_ids"])
                    or value["pack_ids"] != sorted(set(value["pack_ids"]))
                    or not isinstance(value["pins"], dict) or set(value["pins"]) != set(value["pack_ids"])):
                raise ValueError("Invalid prepared group identity.")
            selected_pins = manifest.get("packs", {})
            if kind == "publication" and "requested_packs" in manifest:
                from astrid.core.pack.defaults import _requested_pack_ids

                _source, _revision, approved, _digests = _default_pins(manifest)
                if set(_requested_pack_ids(manifest, approved)) != set(approved):
                    # A receipt describes its own publication, not today's
                    # user choices. Before exchange the prior is live; after
                    # exchange it is retained under this exact transaction ID.
                    with group_read_lock(root):
                        active = read_group(root)
                        previous_identity = (value["previous_transaction_id"], value["previous_revision"])
                        retained = root.parent / ".astrid-retired" / value["transaction_id"]
                        prior = active
                        if (prior.transaction_id, prior.revision) != previous_identity:
                            if not retained.is_dir():
                                raise ValueError("The receipt's prior collection is unavailable.")
                            prior = read_group(retained)
                        if (prior.transaction_id, prior.revision) != previous_identity:
                            raise ValueError("The receipt's prior collection identity changed.")
                        prepared = _read_record(folder / _PREPARED, required=True)
                        if (prepared.get("schema") != _SCHEMA
                                or prepared.get("manifest_sha256") != record["manifest_sha256"]):
                            raise ValueError("The receipt's prepared release changed.")
                        stage = folder / "default-packs-stage/packs"
                        with group_read_lock(stage):
                            staged = read_group(stage)
                            if (staged.transaction_id, staged.revision) != (prepared.get("transaction_id"), prepared.get("revision")):
                                raise ValueError("The prepared release collection identity changed.")
                            candidates = [staged, active]
                            if retained.is_dir():
                                candidates.append(read_group(retained))
                            # The publication omits what its confirmation declined, and only that.
                            choices = record.get("companions", {"confirmed": [], "declined": []})
                            if (not isinstance(choices, dict) or set(choices) != {"confirmed", "declined"}
                                    or any(not isinstance(choices[name], list) or choices[name] != sorted(set(choices[name]))
                                           or any(not isinstance(i, str) or i not in manifest.get("packs", {}) for i in choices[name])
                                           for name in choices)
                                    or set(choices["declined"]) & set(_requested_pack_ids(manifest, approved))):
                                raise ValueError("The receipt's companion choices are invalid.")
                            declined = set(choices["declined"])
                            selected_pins = _selected_default_pins(
                                manifest, replace(prior, removals=tuple(sorted(set(prior.removals) | declined))),
                                candidates=candidates)
                        if not set(selected_pins) <= set(value["pins"]) or not set(choices["confirmed"]) <= set(selected_pins):
                            raise ValueError("Publication omits a selected default.")
            for pack_id, pin in value["pins"].items():
                if pin is not None and _validate_pin(pin)["origin"] != "default":
                    raise ValueError("Default delivery cannot roll back a user pack.")
                if kind == "publication":
                    selected = selected_pins.get(pack_id)
                    expected = (None if selected is None else {"version": 1, "origin": "default",
                                "source": _git_source(selected["repo"]) + "#" + pack_id,
                                "commit": selected["commit"], "digest_rule": "pack-tree-v1", "digest": selected["digest"]})
                    if pin != expected:
                        raise ValueError("Publication differs from the selected source.")
            if kind == "rollback":
                applied = record["publication"]
                if (value["pack_ids"] != applied["pack_ids"]
                        or value["previous_transaction_id"] != applied["transaction_id"]
                        or value["previous_revision"] != applied["revision"]):
                    raise ValueError("Rollback differs from the applied transaction.")
    except (ValueError, TypeError, KeyError) as exc:
        raise PackInstallError("invalid_state", "The prepared default-delivery identity is invalid.") from exc


def rollback(*, previous: Path | None = None, boundary=None) -> dict:
    _load()
    folder, manifest = _version()
    receipt_path = folder / _RECEIPT
    record = _read_record(receipt_path)
    if not record:
        return {"status": "not-applied"}
    root = _collection()
    _validate_receipt(record, folder, root, manifest)
    if (str(previous) if previous is not None else None) != record.get("previous"):
        raise PackInstallError("rollback_conflict", "The previous version differs from the prepared default delivery.")
    old_manifest = {}
    if previous is not None:
        previous = absolute(previous)
        if previous.parent != folder.parent or _manifest_hash(previous) != record.get("previous_manifest_sha256"):
            raise PackInstallError("rollback_conflict", "The retained previous release manifest changed.")
        old_manifest = load_release_manifest(previous / "manifest.json")
    active = read_group(root)
    proposed = record["publication"]
    active_identity = (active.transaction_id, active.revision)
    rollback_receipt = record.get("rollback")
    if (active_identity == (proposed["previous_transaction_id"], proposed["previous_revision"])
            or (rollback_receipt and active_identity == (rollback_receipt["transaction_id"], rollback_receipt["revision"]))):
        record["status"] = "rolled_back"
        _write_record(receipt_path, record)
        return record
    if active_identity != (proposed["transaction_id"], proposed["revision"]):
        raise PackInstallError("rollback_conflict", "The collection changed after default delivery; its state was preserved.")

    def before_publication(value):
        record["rollback"] = dict(value)
        _write_record(receipt_path, record)

    rollback_group(packs_root=root, transaction_id=proposed["transaction_id"],
                   pack_ids=proposed["pack_ids"], expected_pins=proposed["pins"],
                   expected_previous=(proposed["previous_transaction_id"], proposed["previous_revision"]),
                   release_pins=release_pins(old_manifest), python_packages=_packages(),
                   on_prepared=before_publication, boundary=boundary)
    record["status"] = "rolled_back"
    _write_record(receipt_path, record)
    return record


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("prepare", "apply", "rollback", "needs-repair"))
    parser.add_argument("--previous", type=Path)
    parser.add_argument("--companions", type=Path,
                        help="JSON file: one attempt-bound confirmation of the offered companions")
    args = parser.parse_args()
    companions = _read_record(args.companions, required=True) if args.companions is not None else None
    if companions is not None and args.operation not in {"prepare", "apply"}:
        parser.error("--companions applies to prepare and apply only")
    if args.operation == "prepare":
        value = prepare(companions)
    elif args.operation == "needs-repair":
        value = needs_repair()
    elif args.operation == "apply":
        value = apply(previous=args.previous, companions=companions)
    else:
        value = rollback(previous=args.previous)
    print(json.dumps(value, sort_keys=True))


if __name__ == "__main__":
    main()
