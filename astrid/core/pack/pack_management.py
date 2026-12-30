"""Pack management v1: one fixed JSON operation behind the Runtime door.

The Runtime door serves a single versioned operation (``/v1/packs/management``)
and dispatches its fixed JSON payload to the selected installation's Python by
the managed-helper pattern (``astrid.installer.pack_management``). This module
owns the operation, and the helper is only the entry point:

* ``view``    — the PK-1 relationship projection over the admitted collection.
* ``choices`` — the release offer and explicit restorations, before a decision.
* ``preview`` — the lock-free add/remove impact of one proposed companion
  selection, at the collection revision and staged identities a confirmation
  must carry back.
* ``commit``  — forwards the approved preview revision, the staged identities,
  the selected and explicitly declined ids and the caller's attempt id to the
  PK-8b group transaction. An identical retry reuses the committed Agent
  receipt instead of minting a new attempt; a stale preview is refused.
* ``cancel``  — a local no-op: an attempt holds nothing durable to release, so
  nothing is written.

The operation is a *change* operation: the door requires the ``packs:manage``
permission (``CHANGE_PERMISSION``) before it dispatches, and cancellation is
answered by the door without a helper call. This module writes no transaction
or release-manifest file of its own: the commit goes through the existing group
transaction, which owns its own durable records.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from uuid import uuid4

from astrid.core.pack.install import PackInstallError

PACK_MANAGEMENT_VERSION = 1

VIEW = "view"
CHOICES = "choices"
PREVIEW = "preview"
COMMIT = "commit"
CANCEL = "cancel"
ACTIONS = (VIEW, CHOICES, PREVIEW, COMMIT, CANCEL)
SELECTION_ACTIONS = (PREVIEW, COMMIT)

# The change permission the Runtime door requires before it dispatches this
# operation. The helper is reachable only through that authenticated route, so
# the operation is never served to a read-only caller.
CHANGE_PERMISSION = "packs:manage"

_ATTEMPT_ID = re.compile(r"[0-9a-f]{32}\Z")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._~:-]{0,255}\Z")
_MAX_IDS = 64
_MAX_IDENTITIES = 64

# The fixed envelope: exactly these fields, per action, and nothing else.
_FIELDS = {
    CHOICES: frozenset({"version", "action"}),
    VIEW: frozenset({"version", "action"}),
    PREVIEW: frozenset({"version", "action", "revision", "selected", "declined", "restored"}),
    COMMIT: frozenset({"version", "action", "revision", "selected", "declined", "restored", "identities", "review", "attempt_id"}),
    CANCEL: frozenset({"version", "action", "attempt_id"}),
}


def _ids(value: object, field: str) -> list[str]:
    if not isinstance(value, list) or len(value) > _MAX_IDS:
        raise PackInstallError("invalid_request", f"pack management {field} must be a bounded list of ids")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _ID.fullmatch(item):
            raise PackInstallError("invalid_request", f"pack management {field} must contain ids only")
        result.append(item)
    if len(set(result)) != len(result):
        raise PackInstallError("invalid_request", f"pack management {field} must not repeat an id")
    return result


def _identities(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or len(value) > _MAX_IDENTITIES:
        raise PackInstallError("invalid_request", "pack management identities must be a bounded object")
    for pack_id, identity in value.items():
        if (not isinstance(pack_id, str) or not _ID.fullmatch(pack_id)
                or not isinstance(identity, str) or not identity or len(identity) > 256):
            raise PackInstallError("invalid_request", "pack management identities must map pack ids to staged identities")
    return dict(value)


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def _review(value: object) -> dict[str, Any]:
    fields = {"commit", "release", "source", "roots", "staged", "removed", "dependents", "decision"}
    if not isinstance(value, dict) or set(value) != fields:
        raise PackInstallError("invalid_request", "Resubmit with the complete staged review.")
    for name in ("commit", "release", "source", "decision"):
        size = 40 if name == "commit" else 64
        if not isinstance(value[name], str) or not re.fullmatch(r"[a-f0-9]{%d}" % size, value[name]):
            raise PackInstallError("invalid_request", f"Invalid review {name}.")
    staged = _identities(value["staged"])
    if any(not re.fullmatch(r"[a-f0-9]{64}", digest) for digest in staged.values()):
        raise PackInstallError("invalid_request", "Invalid staged digest.")
    roots = _ids(value["roots"], "roots")
    if not roots or not set(roots).issubset(staged):
        raise PackInstallError("invalid_request", "Missing staged review root.")
    return {**value, "staged": staged, "roots": roots,
            **{name: _ids(value[name], name) for name in ("removed", "dependents")}}


def _reviewed_changes(release: Mapping[str, Any], changes: Mapping[str, Any]) -> dict[str, Any]:
    from astrid.core.pack.defaults import _requested_pack_ids

    addons = changes["default_addons"]
    review = {"commit": changes["revision"], "source": changes["source_identity"],
              "release": _digest(release), "roots": list(_requested_pack_ids(release, release["packs"])),
              "staged": {key: item["after_digest"] for key, item in changes["packs"].items()},
              "removed": changes["removed"], "dependents": changes["dependents"]}
    # Bind the complete decision, including declines absent from the installed
    # inventory. Never send local staging paths or the full manifest to the App.
    review["decision"] = _digest({
        **review, "revision": addons["group_revision"], "offered": addons["offered"],
        "restorable": addons.get("restorable", {}), "restored": addons.get("restored", []),
        "confirmed": addons.get("confirmed", []), "declined": addons.get("declined", []),
        "skipped": addons["skipped"], "removals": changes["removals"],
        "before": {key: item["before_digest"] for key, item in changes["packs"].items()},
    })
    return _review(review)


def _payload(request: object) -> dict[str, Any]:
    """Validate the fixed pack-management v1 request envelope."""
    if not isinstance(request, Mapping):
        raise PackInstallError("invalid_request", "pack management request must be a JSON object")
    if type(request.get("version")) is not int or request["version"] != PACK_MANAGEMENT_VERSION:
        raise PackInstallError("invalid_request", "pack management version must be 1")
    action = request.get("action")
    if action not in ACTIONS:
        raise PackInstallError("invalid_request", "pack management action must be view, choices, preview, commit or cancel")
    if set(request) - _FIELDS[action]:
        raise PackInstallError("invalid_request", "pack management request has an unexpected field")
    payload: dict[str, Any] = {"version": PACK_MANAGEMENT_VERSION, "action": action}
    if action in SELECTION_ACTIONS:
        revision = request.get("revision")
        if type(revision) is not int or revision < 0:
            raise PackInstallError("invalid_request", "pack management revision must be a non-negative integer")
        payload["revision"] = revision
        payload["selected"] = _ids(request.get("selected"), "selected")
        payload["declined"] = _ids(request.get("declined"), "declined")
        # Explicit restoration of a tombstoned approved companion; omitted means none.
        payload["restored"] = _ids(request.get("restored", []), "restored")
    if action == COMMIT:
        payload["identities"] = _identities(request.get("identities"))
        payload["review"] = _review(request.get("review"))
    if action in (COMMIT, CANCEL):
        attempt_id = request.get("attempt_id")
        if not isinstance(attempt_id, str) or not _ATTEMPT_ID.fullmatch(attempt_id):
            raise PackInstallError("invalid_request", "pack management attempt_id must be 32 lowercase hex characters")
        payload["attempt_id"] = attempt_id
    return payload


def _collection_root() -> Path:
    # The canonical writable collection the host and the management commands
    # share. ASTRID_PACKS_PATH extends discovery; it never selects this root.
    from astrid.core.pack.cli_manage import _selected_root
    return _selected_root(None)


def _release_manifest(manifest: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """The selected installation's release manifest, or the caller's override."""
    if manifest is not None:
        return manifest
    from astrid.core.pack.release_manifest import installed_release_manifest
    installed = installed_release_manifest()
    if installed is None:
        raise PackInstallError(
            "no-release-manifest",
            "Pack management needs the selected installation's release manifest.")
    return installed[1]


def _packages() -> dict[str, str]:
    import importlib.metadata
    packages: dict[str, str] = {}
    for dist in importlib.metadata.distributions():
        name = dist.metadata["Name"]
        if name:
            packages[name.lower().replace("_", "-").replace(".", "-")] = dist.version
    return packages


def _registry(registry: Any) -> Any:
    if registry is not None:
        return registry
    from astrid.core.extensions.registry import ExtensionRegistry
    return ExtensionRegistry().load()


def view(*, packs_root: str | Path | None = None, registry: Any = None,
         index: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The PK-1 relationship projection, unchanged."""
    from astrid.core.pack.relationships import build_relationship_view
    root = Path(packs_root) if packs_root is not None else _collection_root()
    return {"version": PACK_MANAGEMENT_VERSION,
            "view": build_relationship_view(registry=_registry(registry), packs_root=root, index=index)}


def _companion_choice(manifest: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
    from astrid.core.pack.defaults import _default_pins
    _, commit, _, digests = _default_pins(manifest)
    selected, declined, restored = payload["selected"], payload["declined"], payload["restored"]
    if (len({*selected, *declined, *restored}) != len(selected) + len(declined) + len(restored)
            or {*selected, *declined, *restored} - digests.keys()):
        raise PackInstallError("invalid_request", "Choose distinct approved companions.")
    # An unpublished attempt follows exactly the confirmation's selection,
    # including omitted defaults and opt-outs. The callback always declines.
    choice = {"attempt_id": uuid4().hex, "revision": commit, "group_revision": payload["revision"],
              "confirmed": {key: digests[key] for key in selected},
              "declined": {key: digests[key] for key in declined}}
    if restored:
        choice["restored"] = {key: digests[key] for key in restored}
    return choice


def choices(*, packs_root: str | Path | None = None, manifest: Mapping[str, Any] | None = None,
            python_packages: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Discover the actual offer without guessing a decision or changing the installed view.

    This explicit request may fetch and validate a release. Never do that on a
    passive relationship read. Only a separate, complete preview can produce
    a review, and the same transaction still checks that review at commit.
    """
    root = Path(packs_root) if packs_root is not None else _collection_root()
    packages = _packages() if python_packages is None else dict(python_packages)
    changes = _staged_changes(_release_manifest(manifest), root, packages, None)
    plan = changes.get("default_addons")
    if not plan:
        raise PackInstallError("no-release-manifest", "This release has no managed pack offer.")
    return {"version": PACK_MANAGEMENT_VERSION, "choices": {
        "revision": plan["group_revision"],
        "offered": sorted(plan["offered"]),
        "restorable": sorted(plan.get("restorable", {})),
    }}


def _staged_changes(manifest: Mapping[str, Any], root: Path,
                    packages: Mapping[str, str], payload: Mapping[str, Any] | None) -> dict[str, Any]:
    """Run the real release planning with a declining consent: nothing is published."""
    from astrid.core.pack.release_manifest import install_release_manifest
    seen: dict[str, Any] = {}

    def capture(changes: Mapping[str, Any]) -> bool:
        seen.update(json.loads(json.dumps(changes)))
        return False

    choice = _companion_choice(manifest, payload) if payload is not None else None
    try:
        install_release_manifest(manifest=manifest, packs_root=root, python_packages=packages,
                                 companions=choice, consent=capture)
    except PackInstallError as exc:
        if exc.code != "user_cancelled" or not seen:
            raise
    for change in seen.get("packs", {}).values():
        change.pop("staged_root", None)
    return seen


def preview(payload: Mapping[str, Any], *, packs_root: str | Path | None = None,
            manifest: Mapping[str, Any] | None = None,
            python_packages: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The add/remove impact of one proposed companion selection, without writing."""
    root = Path(packs_root) if packs_root is not None else _collection_root()
    release = _release_manifest(manifest)
    packages = _packages() if python_packages is None else dict(python_packages)
    changes = _staged_changes(release, root, packages, payload)
    plan = changes.get("default_addons") or {}
    if payload["revision"] != plan.get("group_revision"):
        raise PackInstallError("stale_preview", "The pack view is stale; refresh it before previewing.")
    offered = plan.get("offered") or {}
    selected = set(payload["selected"])
    declined = set(payload["declined"])
    restored = set(payload["restored"])
    restorable = plan.get("restorable") or {}
    unknown = sorted(((selected | declined) - set(offered)) | (restored - set(restorable)))
    if unknown:
        raise PackInstallError("invalid_request",
                               "These ids are not offered companions of the selected release: "
                               + ", ".join(unknown) + ".")
    overlap = sorted(selected & declined)
    if overlap:
        raise PackInstallError("invalid_request",
                               "A companion cannot be both selected and declined: " + ", ".join(overlap) + ".")
    # Report the same locked snapshot as staging, even if another writer
    # publishes immediately after the declining callback returns.
    installed = {key for key, row in changes["packs"].items() if row["before"] is not None}
    installed.update(changes["removed"])
    return {"version": PACK_MANAGEMENT_VERSION, "preview": {
        "revision": plan.get("group_revision", 0),
        "commit": changes.get("revision"),
        "review": _reviewed_changes(release, changes),
        "offered": sorted(offered),
        "identities": {pack_id: item["digest"] for pack_id, item in sorted(offered.items())},
        # Tombstoned approved companions only an explicit restoration installs: never
        # part of ``offered``, so the ordinary selection cannot choose them again.
        "restorable": sorted(restorable),
        "restorable_identities": {pack_id: item["digest"] for pack_id, item in sorted(restorable.items())},
        "restored": sorted(restored),
        "add": sorted(pack_id for pack_id in selected | restored if pack_id not in installed),
        "remove": sorted(pack_id for pack_id in declined if pack_id in installed),
        "kept": sorted(pack_id for pack_id in selected if pack_id in installed),
        "skipped": [list(row) for row in plan.get("skipped", ())],
    }}


def commit(payload: Mapping[str, Any], *, packs_root: str | Path | None = None,
           manifest: Mapping[str, Any] | None = None,
           python_packages: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Forward one approved selection to the group transaction and report its receipt."""
    root = Path(packs_root) if packs_root is not None else _collection_root()
    from astrid.core.pack.release_manifest import install_release_manifest
    from astrid.core.pack.transaction import reviewed_attempt

    reviewed = payload["review"]
    selected, declined, restored = payload["selected"], payload["declined"], payload["restored"]
    identities = payload["identities"]
    overlap = sorted(set(selected) & set(declined))
    if overlap:
        raise PackInstallError("invalid_request",
                               "A companion cannot be both selected and declined: " + ", ".join(overlap) + ".")
    if set(restored) & (set(selected) | set(declined)):
        raise PackInstallError("invalid_request",
                               "A restored companion cannot also be selected or declined.")
    if set(selected) | set(declined) | set(restored) != set(identities):
        raise PackInstallError(
            "invalid_request",
            "Commit identities must cover exactly the selected, declined and restored companions.")
    companions = {
        "attempt_id": payload["attempt_id"],
        "revision": reviewed["commit"],
        "review": _digest(reviewed),
        "group_revision": payload["revision"],
        "confirmed": {pack_id: identities[pack_id] for pack_id in sorted(selected)},
        "declined": {pack_id: identities[pack_id] for pack_id in sorted(declined)},
    }
    if restored:
        companions["restored"] = {pack_id: identities[pack_id] for pack_id in sorted(restored)}
    recorded = reviewed_attempt(root, reviewed["source"], companions)
    if recorded is not None:
        return {"version": PACK_MANAGEMENT_VERSION, "receipt": {
            "attempt_id": payload["attempt_id"], "preview_revision": payload["revision"], **recorded}}

    release = _release_manifest(manifest)
    if _digest(release) != reviewed["release"]:
        raise PackInstallError("stale_preview", "The release changed. Review the current installation again.")

    def verify(changes: Mapping[str, Any]) -> bool:
        if _reviewed_changes(release, changes) != reviewed:
            raise PackInstallError("stale_preview", "The staged changes differ from the approved preview.")
        return True

    packages = _packages() if python_packages is None else dict(python_packages)
    result = install_release_manifest(manifest=release, packs_root=root, python_packages=packages,
                                      companions=companions, consent=verify)
    return {"version": PACK_MANAGEMENT_VERSION, "receipt": {
        "attempt_id": payload["attempt_id"],
        "preview_revision": payload["revision"],
        "revision": result.revision,
        "transaction_id": result.transaction_id,
        "changed_ids": list(result.changed_ids),
        "replayed": result.replayed,
    }}


def cancel(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Acknowledge a local cancellation: an attempt holds nothing durable to release."""
    return {"version": PACK_MANAGEMENT_VERSION, "cancelled": True, "attempt_id": payload["attempt_id"]}


def handle(request: object, *, packs_root: str | Path | None = None,
           manifest: Mapping[str, Any] | None = None, registry: Any = None,
           index: Mapping[str, Any] | None = None,
           python_packages: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Validate and dispatch one fixed pack-management v1 request."""
    payload = _payload(request)
    action = payload["action"]
    if action == VIEW:
        return view(packs_root=packs_root, registry=registry, index=index)
    if action == CHOICES:
        return choices(packs_root=packs_root, manifest=manifest, python_packages=python_packages)
    if action == PREVIEW:
        return preview(payload, packs_root=packs_root, manifest=manifest, python_packages=python_packages)
    if action == COMMIT:
        return commit(payload, packs_root=packs_root, manifest=manifest, python_packages=python_packages)
    return cancel(payload)


__all__ = [
    "ACTIONS",
    "CANCEL",
    "CHANGE_PERMISSION",
    "CHOICES",
    "COMMIT",
    "PACK_MANAGEMENT_VERSION",
    "PREVIEW",
    "SELECTION_ACTIONS",
    "VIEW",
    "cancel",
    "choices",
    "commit",
    "handle",
    "preview",
    "view",
]
