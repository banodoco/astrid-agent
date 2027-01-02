"""Explicit pack installation and removal commands.

Mutations go through the M1-16 dependency-group transaction. This module only
collects source facts and obtains user consent; it never imports pack code.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Mapping
from uuid import uuid4

import yaml

from astrid.core.env_vars import ASTRID_PACKS_PATH
from astrid.core.pack.canonical import validate_canonical_pack
from astrid.core.pack.defaults import _exact_pin
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.install import PackInstallError, _fetch_tree, _git_source
from astrid.core.pack.personal import resolve_personal_packs_root
from astrid.core.pack.transaction import (
    GroupCommitError,
    install_group,
    preview_companions,
    read_group,
    rollback_group,
)
from astrid.installer._pack_cleanup import remove_pack_tree

_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_OBJECT_ID = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(item) for item in value)
    return value


def _consent_details(pack_root: Path, *, source: str, commit: str | None) -> dict[str, Any]:
    manifest = validate_canonical_pack(pack_root).definition.to_dict()
    secrets = manifest.get("secrets", [])
    actions = manifest.get("actions", {})
    action_secrets = {
        action_id: action["secrets"]
        for action_id, action in actions.items()
        if isinstance(action, dict) and action.get("secrets")
    }
    permissions = manifest.get("permissions", [])
    network = [permission for permission in permissions
               if isinstance(permission, dict) and permission.get("id") in {"network", "external_services"}]
    return {"id": manifest["id"], "name": manifest["name"], "source": source,
            "commit": commit, "digest": pack_digest(pack_root), "secrets": secrets,
            "action_secrets": action_secrets, "network": network, "permissions": permissions}


def _show_consent(details: dict[str, Any]) -> None:
    print(f"Pack: {details['id']} ({details['name']})")
    print(f"Source: {details['source']}")
    print(f"Commit: {details['commit'] or '(local folder; unpinned)'}")
    print(f"Tree digest: {details['digest']}")
    print("Declared permissions:")
    print(json.dumps(details["permissions"], indent=2, sort_keys=True) if details["permissions"] else "  none")
    print("Declared secrets:")
    print(json.dumps(details["secrets"], indent=2, sort_keys=True) if details["secrets"] else "  none")
    print("Action-scoped secrets:")
    if details["action_secrets"]:
        for action_id, secrets in details["action_secrets"].items():
            print(f"  actions.{action_id}.secrets:")
            print(json.dumps(secrets, indent=2, sort_keys=True))
    else:
        print("  none")
    print("Declared network access:")
    print(json.dumps(details["network"], indent=2, sort_keys=True) if details["network"] else "  none")


def _confirm(prompt: str, *, yes: bool) -> bool:
    if yes:
        return True
    try:
        return input(prompt).strip().lower() in {"y", "yes"}
    except EOFError:
        return False



# ── Browser build inputs (PK-14 prerequisite) ───────────────────────────────
# A pack's `ui.<name>` editor entry is built by the pinned builder inside the
# transaction (astrid.pack_build). The CLI only derives the frozen build inputs
# from the pack bytes and selects the release-pinned toolchain; it never runs
# pack code and never downloads a tool.
TOOLCHAIN_ENV = "ASTRID_PACK_TOOLCHAIN"
_EXTENSION_MANIFEST_NAMES = ("astrid-extension.json", "extension.json")
_TOOLCHAIN_FIELDS = frozenset({"version", "node_path", "node_version", "node_sha256", "esbuild_path",
                               "esbuild_version", "esbuild_sha256", "shared_modules_lock"})


def _editor_build(pack_root: Path) -> dict[str, Any] | None:
    """Return the transaction build input for the pack's one `ui.<name>` editor entry.

    A missing or unreadable manifest yields None: the transaction then refuses it
    with its own validation error. A declared editor entry must be complete.
    """
    try:
        data = yaml.safe_load((pack_root / "pack.yaml").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        return None
    ui = data.get("ui") if isinstance(data, dict) else None
    if not isinstance(ui, dict):
        return None
    editors = sorted(name for name, item in ui.items() if isinstance(item, dict) and item.get("type") == "editor")
    if not editors:
        return None
    if len(editors) > 1:
        raise PackInstallError("invalid_request", "The pack declares more than one ui editor entry ("
                               + ", ".join(f"ui.{name}" for name in editors)
                               + "); the build hook admits one browser entry per pack.")
    name = editors[0]
    entry = ui[name].get("entry")
    parts = PurePosixPath(entry).parts if isinstance(entry, str) else ()
    if (not isinstance(entry, str) or not entry.endswith(".tsx") or "\\" in entry
            or PurePosixPath(entry).is_absolute() or any(part in {"", ".", ".."} for part in parts)):
        raise PackInstallError("invalid_request", f"ui.{name}.entry must be a relative .tsx path inside the pack.")
    folder = pack_root.joinpath(*parts[:-1])
    found = [folder / manifest_name for manifest_name in _EXTENSION_MANIFEST_NAMES
             if (folder / manifest_name).is_file() and not (folder / manifest_name).is_symlink()]
    if len(found) != 1:
        raise PackInstallError("invalid_request", f"ui.{name} needs exactly one extension manifest beside its entry ("
                               + " or ".join(_EXTENSION_MANIFEST_NAMES) + ").")
    try:
        manifest = json.loads(found[0].read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise PackInstallError("invalid_request", f"ui.{name} extension manifest {found[0].name} is not valid JSON.") from exc
    if not isinstance(manifest, dict):
        raise PackInstallError("invalid_request", f"ui.{name} extension manifest {found[0].name} must be an object.")
    return {"entry": entry, "extension_manifest": manifest}


def _source_builds(source: str, revision: str | None, packs: Mapping[str, str]) -> dict[str, dict[str, Any]]:
    """Read build inputs from the selected source before any collection state is written.

    A Git source is read from the same declared refs the transaction fetches, into
    a private temporary directory outside every packs root. The consent check
    re-derives them from the staged bytes, so a moved ref cannot change them.
    """
    builds: dict[str, dict[str, Any]] = {}
    if revision is None:
        for pack_id, subpath in packs.items():
            build = _editor_build(Path(source).expanduser() / subpath)
            if build is not None:
                builds[pack_id] = build
        return builds
    work = Path(tempfile.mkdtemp(prefix="astrid-pack-review-"))
    try:
        text = _git_source(str(source))
        for index, (pack_id, subpath) in enumerate(sorted(packs.items())):
            prepared = work / str(index)
            prepared.mkdir()
            stage = prepared / "pack"
            stage.mkdir()
            _fetch_tree(prepared, text, revision, subpath, stage)
            build = _editor_build(stage)
            if build is not None:
                builds[pack_id] = build
    finally:
        remove_pack_tree(work, ignore_errors=True)
    return builds


def _check_staged_builds(changes: Mapping[str, Any], builds: Mapping[str, Any]) -> None:
    """Bind the frozen build inputs to the exact staged bytes the user reviews."""
    for pack_id, change in changes["packs"].items():
        if _editor_build(Path(change["staged_root"])) != builds.get(pack_id):
            raise PackInstallError("source_changed", f"The ui entry of {pack_id} changed between review and staging; review it again.")


def _file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _managed_toolchain() -> Path | None:
    """Find a descriptor only in the currently selected, executing install."""
    from runtime_protocol import platform

    from astrid.installer.core import current

    prefix = Path(sys.prefix)
    if not prefix.is_absolute() or prefix.name != "py":
        return None
    version_root = prefix.parent
    if version_root.parent.name != "versions":
        return None
    install_root = version_root.parent.parent
    descriptor = version_root / "pack-build" / "toolchain.json"
    try:
        # No aliases, reparse points, foreign ownership or group/world-writable
        # selection/descriptor components may authorize an implicit default.
        for item in (install_root, version_root.parent, version_root, prefix,
                     install_root / "current", version_root / "version.json",
                     descriptor.parent, descriptor):
            info = item.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0):
                return None
            if hasattr(os, "getuid") and info.st_uid != os.getuid():
                return None
            if os.name == "nt":
                if not platform.is_owner_only(item):
                    return None
            elif info.st_mode & 0o022:
                return None
        if not descriptor.is_file() or descriptor.stat().st_nlink != 1:
            return None
        module = Path(__file__)
        if (not module.is_absolute() or module.resolve() != module
                or not module.is_relative_to(prefix)):
            return None
        if prefix.resolve() != prefix or descriptor.resolve() != descriptor:
            return None
        selected = current(install_root)
        if selected is None or selected.root != version_root or not selected.python.is_relative_to(prefix):
            return None
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        return None
    return descriptor


def _toolchain(selected: str | None) -> dict[str, Any]:
    """Load and verify the release-pinned browser toolchain lock; refuse when unavailable.

    The lock names absolute Node and esbuild binaries with their pinned versions
    and sha256, and the App's shared-module lock (its sha256 is the toolchain
    digest recorded in every artifact manifest).
    """
    from astrid import pack_build

    def refuse(reason: str) -> PackInstallError:
        return PackInstallError("toolchain_unavailable", reason + " Nothing was changed.")

    value = selected if selected is not None else os.environ.get(TOOLCHAIN_ENV)
    implicit = value is None
    if implicit:
        value = _managed_toolchain()
    if not value:
        raise refuse("This pack declares a browser ui entry, but no pinned build toolchain is selected:"
                     f" pass --toolchain <toolchain.json> or set {TOOLCHAIN_ENV}.")
    path = Path(value).expanduser()
    try:
        if implicit:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path, flags)
            with os.fdopen(fd, "r", encoding="utf-8") as stream:
                info = os.fstat(stream.fileno())
                actual = path.lstat()
                if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                        or (info.st_dev, info.st_ino) != (actual.st_dev, actual.st_ino)
                        or (os.name != "nt" and (info.st_mode & 0o022 or info.st_uid != os.getuid()))
                        or _managed_toolchain() != path):
                    raise OSError("Managed descriptor changed or is unsafe")
                lock = json.load(stream)
        else:
            lock = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise refuse(f"The build toolchain lock {path} is unreadable.") from exc
    if (not isinstance(lock, dict) or set(lock) != _TOOLCHAIN_FIELDS or lock["version"] != 1
            or not all(isinstance(lock[key], str) and lock[key] for key in _TOOLCHAIN_FIELDS - {"version"})):
        raise refuse(f"The build toolchain lock {path} must hold exactly: " + ", ".join(sorted(_TOOLCHAIN_FIELDS)) + ".")
    node, esbuild, shared_lock = (Path(lock[key]) for key in ("node_path", "esbuild_path", "shared_modules_lock"))
    if not all(item.is_absolute() for item in (node, esbuild, shared_lock)):
        raise refuse("The build toolchain lock must name absolute node, esbuild and shared-module lock paths.")
    if lock["esbuild_version"] != "0.27.7":
        raise refuse("The pinned builder accepts only esbuild 0.27.7.")
    env = {"PATH": "", "LANG": "C.UTF-8", "ESBUILD_BINARY_PATH": str(esbuild)}
    for label, binary, version in (("node", node, "v" + lock["node_version"]),
                                   ("esbuild", esbuild, lock["esbuild_version"])):
        try:
            if not binary.is_file() or _file_sha256(binary) != lock[f"{label}_sha256"]:
                raise refuse(f"The {label} binary {binary} is missing or does not match its pinned sha256.")
            observed = subprocess.run([str(binary), "--version"], capture_output=True, text=True, env=env,
                                      timeout=15).stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise refuse(f"The {label} binary {binary} cannot be run.") from exc
        if observed != version:
            raise refuse(f"The {label} binary {binary} reports {observed or 'nothing'}, not the pinned {version}.")
    api = esbuild.parent.parent / "lib" / "main.js"
    try:
        api_ok = _file_sha256(api) == pack_build._API_HASH
    except OSError:
        api_ok = False
    if not api_ok:
        raise refuse(f"The esbuild JavaScript API {api} does not match the pinned builder.")
    try:
        shared_bytes = shared_lock.read_bytes()
        shared = json.loads(shared_bytes)["shared_modules"]
    except (OSError, UnicodeError, ValueError, KeyError, TypeError) as exc:
        raise refuse(f"The shared-module lock {shared_lock} is unreadable.") from exc
    if not isinstance(shared, dict) or set(shared) != pack_build._SINGLETONS:
        raise refuse(f"The shared-module lock {shared_lock} must map exactly: " + ", ".join(sorted(pack_build._SINGLETONS)) + ".")
    return {"node_path": str(node), "node_version": lock["node_version"], "node_sha256": lock["node_sha256"],
            "esbuild_path": str(esbuild), "esbuild_version": lock["esbuild_version"],
            "esbuild_sha256": lock["esbuild_sha256"], "lock_sha256": hashlib.sha256(shared_bytes).hexdigest(),
            "shared_modules": shared}


def _build_inputs(source: str, revision: str | None, packs: Mapping[str, str],
                  selected_toolchain: str | None) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    builds = _source_builds(source, revision, packs)
    return builds, (_toolchain(selected_toolchain) if builds else None)


PACK_AVAILABLE_AFTER_HOST_START = "The pack is installed. Host refresh is pending."
PACK_REFRESHED_BY_HOST = "The pack is installed. The host has refreshed; the refresh was acknowledged."


def _host_refresh_still_pending(result: Any, root: Path) -> bool:
    """Whether the running host still owes a refresh for this install.

    The install result's snapshot predates this report and the host
    acknowledges asynchronously by polling the committed outbox, so a
    pending snapshot may already have been acknowledged. Re-read the
    committed group: only this transaction (and revision, when the result
    carries one) cleared counts as refreshed, so completion is never
    claimed before acknowledgement.
    """
    if not result.refresh_pending:
        return False
    try:
        current = read_group(root)
    except Exception:  # noqa: BLE001 - an unreadable group cannot prove acknowledgement
        return True
    if current.refresh_pending or current.transaction_id is None:
        return True
    if current.transaction_id != getattr(result, "transaction_id", None):
        return True
    revision = getattr(result, "revision", None)
    return revision is not None and current.revision != revision


def _companion_decisions(args: argparse.Namespace, offered: Mapping[str, Mapping[str, str]]
                         ) -> tuple[dict[str, str], dict[str, str]]:
    """Resolve the user's individual companion choices against the previewed offer.

    ``--host-only`` takes the host and its required dependencies alone;
    ``--companion`` names the recommended add-ons to confirm, so every other
    offered one is declined; ``--decline`` names the ones to leave out, so every
    other offered one is confirmed. Every offered companion is decided, binding
    the confirmation to the exact staged identities the preview reported.
    """
    confirm = tuple(dict.fromkeys(getattr(args, "companion", None) or ()))
    decline = tuple(dict.fromkeys(getattr(args, "decline", None) or ()))
    host_only = bool(getattr(args, "host_only", False))
    unknown = sorted({*confirm, *decline} - set(offered))
    if unknown:
        raise PackInstallError("invalid_request",
                               "These packs are not offered companions of this install: " + ", ".join(unknown) + ".")
    if set(confirm) & set(decline):
        raise PackInstallError("invalid_request", "A companion cannot be both selected and declined: "
                               + ", ".join(sorted(set(confirm) & set(decline))) + ".")
    if host_only and (confirm or decline):
        raise PackInstallError("invalid_request", "--host-only cannot be combined with --companion or --decline.")
    if host_only:
        confirmed: set[str] = set()
    elif confirm:
        confirmed = set(confirm)
    else:
        confirmed = set(offered) - set(decline)
    return ({pack_id: offered[pack_id]["digest"] for pack_id in sorted(confirmed)},
            {pack_id: offered[pack_id]["digest"] for pack_id in sorted(set(offered) - confirmed)})


def _select_companions(args: argparse.Namespace, *, source: str, revision: str | None, pack_id: str,
                       subpath: str, root: Path, packages: Mapping[str, str], pins: Mapping[str, Any],
                       approved_pins: Mapping[str, Mapping[str, Any]], selected_roots: tuple[Path, ...],
                       core_root: Path, origin: str) -> dict[str, Any]:
    """Preview the offered companions, then bind the user's decision to their staged identities.

    The preview stages and validates the real candidate without holding custody
    across the review; the returned choice carries the source revision, the
    collection revision and every offered companion's digest, so the confirming
    transaction refuses a selection taken from a different offer.
    """
    if revision is None:
        raise PackInstallError(
            "invalid_request",
            "Individual companion selection needs a Git --revision; a local folder install takes its approved"
            " companions as one group.")
    offer = preview_companions(source=source, revision=revision, packs={pack_id: subpath}, packs_root=root,
                               selected_roots=selected_roots, core_root=core_root, python_packages=packages,
                               release_pins=pins, approved_pins=approved_pins, origin=origin)
    plan = offer.get("default_addons") or {}
    confirmed, declined = _companion_decisions(args, plan.get("offered") or {})
    return {"attempt_id": uuid4().hex, "revision": offer["revision"],
            "group_revision": plan.get("group_revision"), "confirmed": confirmed, "declined": declined}


def _show_companion_choice(choice: Mapping[str, Any]) -> None:
    """Report the exact staged identities this confirmation binds to."""
    print("Selected companions: " + (", ".join(sorted(choice["confirmed"])) or "none"))
    print("Declined companions: " + (", ".join(sorted(choice["declined"])) or "none"))


def _handle_add(args: argparse.Namespace) -> int:
    pack_id = args.pack_id
    subpath = args.subpath
    source = args.source
    root = _selected_root(args.packs_root)
    selecting = bool(getattr(args, "host_only", False)
                     or getattr(args, "companion", None) or getattr(args, "decline", None))

    builds, toolchain = _build_inputs(source, args.revision, {pack_id: subpath}, args.toolchain)

    def plan_companion_builds(staged_roots):
        nonlocal toolchain
        extra_builds = {}
        for companion_id, staged_root in staged_roots.items():
            build = _editor_build(staged_root)
            if build is not None:
                extra_builds[companion_id] = build
        builds.update(extra_builds)
        if builds and toolchain is None:
            toolchain = _toolchain(args.toolchain)
        return extra_builds, toolchain

    def consent(changes: dict[str, Any]) -> bool:
        staged_root = Path(changes["packs"][pack_id]["staged_root"])
        _check_staged_builds(changes, builds)
        for selected_id, change in changes["packs"].items():
            details = _consent_details(Path(change["staged_root"]), source=source, commit=changes["revision"])
            if details["id"] != selected_id:
                raise PackInstallError("pack_id_mismatch", "Selected manifest id does not match --pack-id." if selected_id == pack_id
                                       else "Companion manifest id does not match the reviewed staged pack.")
            if details["digest"] != change["after_digest"]:
                raise PackInstallError("source_changed", "Pack bytes changed during review; review them again.")
            if selected_id != pack_id:
                print(f"Default companion: {selected_id}")
            _show_consent(details)
        plan = changes.get("default_addons", {})
        for host, companion, reason in plan.get("skipped", ()):
            print(f"Optional companion {companion} for {host} not selected: {reason}.")
        for host, companion in plan.get("soft_cycles", ()):
            print(f"Soft companion cycle: {host} -> {companion} (deduplicated).")
        accepted = _confirm("Install this exact staged pack through the dependency-group transaction? [y/N] ",
                             yes=args.yes)
        if accepted and args.revision is None:
            live_root = Path(source).expanduser() / subpath
            if pack_digest(live_root) != pack_digest(staged_root):
                raise PackInstallError("source_changed", "Pack source changed during consent; review it again.")
        return accepted

    root_was_present = root.exists()
    try:
        packages, pins = _validation_snapshot()
        approved_pins = {i: pin for i, pin in pins.items() if _exact_pin(pin)}
        origin = "folder" if args.revision is None else "user"
        selected_roots = _composition_roots(root, include_default=args.packs_root is None)
        core_root = _core_root()
        companions = None
        if selecting:
            companions = _select_companions(args, source=source, revision=args.revision, pack_id=pack_id,
                                            subpath=subpath, root=root, packages=packages, pins=pins,
                                            approved_pins=approved_pins, selected_roots=selected_roots,
                                            core_root=core_root, origin=origin)
            _show_companion_choice(companions)
        result = install_group(source=source, revision=args.revision, packs={pack_id: subpath},
                              packs_root=root, selected_roots=selected_roots, core_root=core_root,
                              python_packages=packages, release_pins=pins, approved_pins=approved_pins,
                              origin=origin, builds=builds, toolchain=toolchain, consent=consent,
                              plan_companion_builds=plan_companion_builds, companions=companions)
    except PackInstallError as exc:
        if exc.code in {"user_cancelled", "source_changed"} and not root_was_present:
            try:
                root.rmdir()
            except OSError:
                pass
        raise
    print(f"Installed {pack_id} at {result.paths[pack_id]} (transaction {result.transaction_id}).")
    if _host_refresh_still_pending(result, root):
        print(PACK_AVAILABLE_AFTER_HOST_START)
    else:
        print(PACK_REFRESHED_BY_HOST)
    return 0


def _required_dependents(root: Path, ids: tuple[str, ...]) -> dict[str, list[str]]:
    """Installed packs that declare a required dependency on any pack being removed.

    Removal must explain the dependants it would break. The transaction refuses
    the same break independently; this reports it, by name, before consent.
    """
    from astrid.core.pack.loader import load_pack_manifest, pack_manifest_path
    from astrid.core.pack.transaction import read_group

    targets = set(ids)
    dependents: dict[str, set[str]] = {}
    for pack_id, path in read_group(root).paths.items():
        if pack_id in targets:
            continue
        manifest_path = pack_manifest_path(path)
        if manifest_path is None:
            continue
        try:
            data = load_pack_manifest(manifest_path).to_dict()
        except Exception:  # noqa: BLE001 - an unreadable pack is the transaction's refusal to make
            continue
        declared = data.get("dependencies", {})
        declared = declared.get("packs", ()) if isinstance(declared, Mapping) else ()
        for dependency in declared:
            if dependency in targets:
                dependents.setdefault(dependency, set()).add(pack_id)
    return {dependency: sorted(users) for dependency, users in dependents.items()}


def _handle_remove(args: argparse.Namespace) -> int:
    root = _selected_root(args.packs_root)
    ids = tuple(dict.fromkeys(args.pack_ids))
    if not ids:
        raise PackInstallError("invalid_request", "Supply at least one pack id to remove.")
    blocked = _required_dependents(root, ids)
    if blocked:
        detail = "; ".join(f"{dependency} is required by {', '.join(users)};"
                           " removing it would leave an unavailable dependency"
                           for dependency, users in sorted(blocked.items()))
        raise PackInstallError("required_dependency", f"Refusing to remove packs: {detail}.")
    print("Remove packs through the dependency-group transaction: " + ", ".join(ids))
    if not _confirm("Continue? [y/N] ", yes=args.yes):
        print("Pack removal cancelled.")
        return 1
    packages, pins = _validation_snapshot()
    result = install_group(source=".", packs={}, packs_root=root,
                          selected_roots=_composition_roots(root, include_default=args.packs_root is None),
                          core_root=_core_root(), python_packages=packages, release_pins=pins, remove=ids)
    print(f"Removed {', '.join(ids)} (transaction {result.transaction_id}).")
    if result.refresh_pending:
        print("Refresh acknowledgment is pending; retry the committed transaction refresh.", file=sys.stderr)
    return 0


def _handle_add_error(args: argparse.Namespace) -> int:
    try:
        return _handle_add(args)
    except PackInstallError as exc:
        if exc.code == "user_cancelled":
            print("Pack installation cancelled.")
            return 1
        print(f"packs add: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, GroupCommitError, subprocess.SubprocessError, yaml.YAMLError) as exc:
        print(f"packs add: {exc}", file=sys.stderr)
        return 1


def _handle_remove_error(args: argparse.Namespace) -> int:
    try:
        return _handle_remove(args)
    except (OSError, ValueError, GroupCommitError) as exc:
        print(f"packs remove: {exc}", file=sys.stderr)
        return 1


def build_add_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("add", help="Review and install a pack through one transaction.")
    parser.add_argument("source", help="Folder or Git source containing the pack.")
    parser.add_argument("--pack-id", required=True, help="Pack identifier declared in pack.yaml.")
    parser.add_argument("--subpath", default=".", help="Pack path inside the source (default: .).")
    parser.add_argument("--revision", help="Git ref or commit to resolve and show before consent.")
    parser.add_argument("--packs-root", help="User pack collection root (defaults to ~/Astrid/packs).")
    parser.add_argument("--companion", action="append", metavar="PACK_ID",
                        help="Confirm one offered companion (repeatable); every other offered companion is declined."
                             " Needs a Git --revision.")
    parser.add_argument("--decline", action="append", metavar="PACK_ID",
                        help="Decline one offered companion (repeatable); every other offered companion is confirmed."
                             " Needs a Git --revision.")
    parser.add_argument("--host-only", action="store_true", dest="host_only",
                        help="Install the host and its required dependencies without any offered companion.")
    parser.add_argument("--yes", action="store_true", help="Accept the displayed source and permission declarations.")
    add_toolchain_argument(parser)
    parser.set_defaults(handler=_handle_add_error)


def add_toolchain_argument(parser: Any) -> None:
    parser.add_argument("--toolchain", metavar="TOOLCHAIN_JSON",
                        help="Release-pinned browser build toolchain lock, required for a pack with a ui editor"
                             f" entry (default: ${TOOLCHAIN_ENV}).")


def build_remove_parser(subparsers: Any) -> None:
    parser = subparsers.add_parser("remove", help="Remove packs through one dependency-group transaction.")
    parser.add_argument("pack_ids", nargs="+", help="Pack identifiers to remove.")
    parser.add_argument("--packs-root", help="User pack collection root (defaults to ~/Astrid/packs).")
    parser.add_argument("--yes", action="store_true", help="Confirm the removal transaction.")
    parser.set_defaults(handler=_handle_remove_error)
# The Runtime refuses an installed collection with this text (verified_host_launch
# _no_alias, which walks the path and every parent). Keep the two strings identical:
# tests/core/pack/test_cli_symlink_collection.py asserts both.
SYMLINKED_COLLECTION_REFUSAL = "import materialization contains a symlink"


def _refuse_symlinked_collection(candidate: Path) -> None:
    # Mirror the Runtime's _no_alias walk: the un-resolved path and every parent.
    # Nothing is written when any of them is a symlink.
    for ancestor in (candidate, *candidate.parents):
        if ancestor.is_symlink():
            # The shared reason stays exact; the offending link is named after it.
            raise PackInstallError("unsafe_path", f"{SYMLINKED_COLLECTION_REFUSAL}: {ancestor}")


def _selected_root(override: str | None) -> Path:
    # ASTRID_PACKS_PATH extends discovery; it does not choose the collection
    # that management commands mutate. Only --packs-root may override the
    # default writable personal collection.
    default_root = Path.home() / "Astrid" / "packs"
    candidate = Path(override).expanduser() if override is not None else default_root
    if candidate.is_absolute():
        _refuse_symlinked_collection(candidate)
    root = resolve_personal_packs_root(override if override is not None else default_root)
    if root is None:
        raise PackInstallError("unsafe_path", "Use an absolute writable collection with --packs-root.")
    return root


def _composition_roots(target_root: Path, *, include_default: bool) -> tuple[Path, ...]:
    """Freeze the host's explicitly selected external roots at CLI entry."""
    configured = os.environ.get(ASTRID_PACKS_PATH)
    values = ([Path.home() / "Astrid" / "packs"] if include_default else [])
    if configured is not None:
        values.extend(Path(item).expanduser() for item in configured.split(os.pathsep) if item)
    roots = []
    for value in values:
        if not value.is_absolute():
            raise PackInstallError("unsafe_path", "Selected external pack roots must be absolute paths.")
        resolved = value.resolve()
        if resolved != target_root.resolve():
            roots.append(resolved)
    return tuple(dict.fromkeys(roots))


def _core_root() -> Path:
    from .loader import packs_root
    return packs_root().resolve()


def _validation_snapshot() -> tuple[Mapping[str, str], Mapping[str, Mapping[str, str]]]:
    packages = {
        dist.metadata.get("Name", "").lower().replace("_", "-").replace(".", "-"): dist.version
        for dist in importlib.metadata.distributions() if dist.metadata.get("Name")
    }
    # The installed version owns its release policy. Explicit source-checkout
    # policy remains available, but cannot override a selected managed release.
    from .release_manifest import installed_release_manifest
    installed = installed_release_manifest()
    if installed is not None and "packs" in installed[1]:
        # Keep the complete validated pin for exact same-source companion selection.
        return MappingProxyType(packages), _freeze(installed[1]["packs"])
    # Release policy is an independently supplied, verified snapshot. Source
    # declarations describe acquisition and may intentionally be unpinned.
    pins: dict[str, Mapping[str, str]] = {}
    pin_file = os.environ.get("ASTRID_RELEASE_PACK_PINS")
    if pin_file:
        try:
            raw_pins = json.loads(Path(pin_file).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PackInstallError("invalid_pin", "The authoritative release pack-pin snapshot is unreadable.") from exc
        if not isinstance(raw_pins, dict):
            raise PackInstallError("invalid_pin", "The authoritative release pack-pin snapshot must be an object.")
        for pack_id, value in raw_pins.items():
            if (not isinstance(pack_id, str) or not isinstance(value, dict)
                    or (set(value) != {"commit", "digest"} and not _exact_pin(value))
                    or not isinstance(value["commit"], str) or not _OBJECT_ID.fullmatch(value["commit"])
                    or not isinstance(value["digest"], str) or not _SHA256.fullmatch(value["digest"])
                    or value["commit"] != value["commit"].lower()):
                raise PackInstallError("invalid_pin", "Release pack pins require a full lowercase commit and tree digest.")
            pins[pack_id] = _freeze(dict(value))
    return MappingProxyType(packages), MappingProxyType(pins)


def _pack_specs(values: list[str]) -> dict[str, str]:
    result: dict[str, str] = {}
    for value in values:
        pack_id, separator, subpath = value.partition("=")
        if not separator or not pack_id or not subpath or pack_id in result:
            raise PackInstallError("invalid_request", "Select packs as unique ID=SUBPATH values.")
        result[pack_id] = subpath
    return result


def _confirm_update(changes: dict[str, Any]) -> bool:
    print("Proposed dependency group update:", file=sys.stderr)
    print(f"  source: {changes['source']}", file=sys.stderr)
    print(f"  target revision: {changes['revision']}", file=sys.stderr)
    for pack_id, change in changes["packs"].items():
        print(f"  {pack_id}: {change['before'] or 'not installed'} -> {change['after']}", file=sys.stderr)
        print(f"    tree: {change['before_digest'] or 'none'} -> {change['after_digest']}", file=sys.stderr)
    if changes.get("removed"):
        print(f"  removing: {', '.join(changes['removed'])}", file=sys.stderr)
    print(f"  preserved removals: {', '.join(changes['removals']) or 'none'}", file=sys.stderr)
    return input("Commit this validated group update? [y/N] ").strip().lower() in {"y", "yes"}


def _confirm_rollback(changes: dict[str, Any]) -> bool:
    print("Proposed dependency group rollback:", file=sys.stderr)
    for pack_id, change in changes["packs"].items():
        print(f"  {pack_id}: {change['current'] or 'not installed'} -> {change['restore'] or 'absent'}", file=sys.stderr)
        print(f"    tree: {change['current_digest'] or 'none'} -> {change['restore_digest'] or 'none'}", file=sys.stderr)
    print(f"  preserved removals: {', '.join(changes['removals']) or 'none'}", file=sys.stderr)
    return input("Commit this rollback? [y/N] ").strip().lower() in {"y", "yes"}


def _handle_update(args: argparse.Namespace) -> int:
    try:
        packs = _pack_specs(args.packs)
        root = _selected_root(args.packs_root)
        selected_roots = _composition_roots(root, include_default=args.packs_root is None)
        packages, pins = _validation_snapshot()
        builds, toolchain = _build_inputs(args.source, args.revision, packs, getattr(args, "toolchain", None))

        def consent(changes: dict[str, Any]) -> bool:
            _check_staged_builds(changes, builds)
            return _confirm_update(changes)

        result = install_group(source=args.source, revision=args.revision, packs=packs,
                               packs_root=root, selected_roots=selected_roots,
                               core_root=_core_root(),
                               python_packages=packages, release_pins=pins, intent="update",
                               builds=builds, toolchain=toolchain, consent=consent)
    except (PackInstallError, OSError, EOFError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not result.changed_ids:
        # Equal-byte update: nothing was published or retired.
        print(f"{', '.join(sorted(packs))} unchanged (generation {result.transaction_id}).")
        return 0
    print(f"Updated {', '.join(sorted(packs))} in committed generation {result.transaction_id}.")
    return 0


def _handle_rollback(args: argparse.Namespace) -> int:
    try:
        root = _selected_root(args.packs_root)
        selected_roots = _composition_roots(root, include_default=args.packs_root is None)
        packages, pins = _validation_snapshot()
        result = rollback_group(packs_root=root, pack_ids=args.pack_ids,
                                transaction_id=args.transaction_id, consent=_confirm_rollback,
                                selected_roots=selected_roots, core_root=_core_root(),
                                python_packages=packages, release_pins=pins)
    except (PackInstallError, OSError, EOFError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(f"Rolled back {', '.join(sorted(set(args.pack_ids)))} in committed generation {result.transaction_id}.")
    return 0


__all__ = ["_handle_update", "_handle_rollback"]


def origin_and_modified(pack: Any) -> tuple[str, bool | None]:
    """Return installed provenance, with unknown modification for unpinned packs."""
    from astrid.core.pack.transaction import group_read_lock

    pin_path = pack.root / "PIN"
    try:
        pin_mode = pin_path.lstat().st_mode
    except FileNotFoundError:
        return str(getattr(pack, "origin", "unknown")), None
    if not stat.S_ISREG(pin_mode):
        return "unknown", None
    try:
        with group_read_lock(pack.root.parent):
            pin = read_pin(pin_path)
            origin = pin["origin"]
            expected = pin["digest"]
            modified = None if expected is None else pack_digest(pack.root) != expected
            return origin, modified
    except (OSError, ValueError):
        return "unknown", None
