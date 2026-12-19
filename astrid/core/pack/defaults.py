"""Release-manifest defaults routed through the durable pack group transaction.

The release manifest is the sole source of default pack pins. Installed
presence and removal preference remain in the group collection record; this
module only translates the manifest into one M1-16 transaction request.
"""
from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrid.core.pack.install import PackInstallError
from astrid.core.pack.manifest import load_manifest_mapping
from astrid.core.pack.transaction import GroupResult, install_group
from astrid.pack_validation import default_addon_ids

_PACK_ID = re.compile(r"[a-z][a-z0-9_]*\Z")
_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_PIN_FIELDS = {"repo", "commit", "digest_rule", "digest"}
_GROUP_OPTIONS = {
    "selected", "selected_roots", "core_root", "release_pins", "import_contract", "builds", "toolchain",
    "refresh", "consent", "boundary",
}


@dataclass(frozen=True)
class DefaultAddonSelection:
    """One deterministic selection; diagnostics are (host, companion, reason)."""

    pack_ids: tuple[str, ...]
    skipped: tuple[tuple[str, str, str], ...]
    soft_cycles: tuple[tuple[str, str], ...]


def _exact_pin(value: object) -> bool:
    return (isinstance(value, Mapping) and set(value) == _PIN_FIELDS
            and isinstance(value.get("repo"), str) and bool(value["repo"].strip())
            and isinstance(value.get("commit"), str) and bool(_COMMIT.fullmatch(value["commit"]))
            and value.get("digest_rule") == "pack-tree-v1"
            and isinstance(value.get("digest"), str) and bool(_DIGEST.fullmatch(value["digest"])))


def _soft_cycles(graph: Mapping[str, tuple[str, ...]]) -> tuple[tuple[str, str], ...]:
    """Report deterministic DFS back edges, not hard-dependency failures."""
    colors: dict[str, int] = {}
    cycles: set[tuple[str, str]] = set()
    for root in sorted(graph):
        if root in colors:
            continue
        colors[root] = 1
        stack = [(root, iter(graph[root]))]
        while stack:
            parent, children = stack[-1]
            child = next(children, None)
            if child is None:
                colors[parent] = 2
                stack.pop()
            elif colors.get(child) == 1:
                cycles.add((parent, child))
            elif child not in colors:
                colors[child] = 1
                stack.append((child, iter(graph.get(child, ()))))
    return tuple(sorted(cycles))


def select_default_addons(
    *,
    requested: Sequence[str],
    hosts: Mapping[str, Mapping[str, Any]],
    approved_pins: Mapping[str, Mapping[str, Any]],
    staged: Mapping[str, tuple[Mapping[str, Any], Mapping[str, Any]]],
    source: str | None,
    revision: str | None,
    origin: str,
    installed_origins: Mapping[str, str],
    removed: frozenset[str] = frozenset(),
    disabled: frozenset[str] = frozenset(),
    confirmed: frozenset[str] | None = None,
) -> DefaultAddonSelection:
    """Select soft companions from admitted metadata and exact staged candidates.

    Requested IDs are the install roots after the caller applies its existing
    explicit/default intent rules; hosts are those roots plus selected retained
    or bundled hosts, not the whole source directory. Staged entries pair a
    canonical manifest with its observed repo/commit/digest-rule/digest identity.
    Both identities must be exact and match the caller's approved pin and group.
    Existing user/folder/core origins are never implicitly replaced. No IO,
    discovery, hard-dependency resolution, consent, or publication occurs here.
    ``confirmed`` is the caller's explicit subset of reachable companion IDs to
    admit, bound to the same staged identities and revision; ``None`` keeps the
    legacy all-reachable behaviour. A reachable companion outside a supplied
    subset is reported as ``declined`` rather than silently joining.
    """
    chosen = set(requested)
    effective = dict(hosts)
    if chosen - effective.keys() or origin not in {"default", "user", "folder"}:
        raise PackInstallError("invalid_request", "Default companion roots need selected host metadata and a valid origin.")
    pending = sorted(effective, reverse=True)
    graph: dict[str, tuple[str, ...]] = {}
    skipped: set[tuple[str, str, str]] = set()

    def select(parent: str, child: str) -> bool:
        reason = "missing_approved_pin"
        if child in removed:
            reason = "removed"
        elif child in disabled:
            reason = "disabled"
        elif child in effective:
            return True
        elif child in installed_origins and not (
                origin == "default" and installed_origins[child] == "default"):
            reason = "retained_origin"
        elif confirmed is not None and child not in confirmed:
            reason = "declined"
        else:
            pin = approved_pins.get(child)
            if not _exact_pin(pin):
                reason = "missing_approved_pin"
            elif pin["repo"].strip() != source or pin["commit"] != revision:
                reason = "different_source"
            else:
                entry = staged.get(child)
                if entry is None or entry[1] != pin or entry[0].get("id") != child:
                    raise PackInstallError("pin_mismatch", f"Default companion {child} does not match its approved exact staged pin.")
                chosen.add(child)
                effective[child] = entry[0]
                pending.append(child)
                return True
        skipped.add((parent, child, reason))
        return False

    while pending:
        parent = pending.pop()
        if parent in graph or parent in removed or parent in disabled:
            continue
        manifest = effective[parent]
        if manifest.get("id") != parent:
            raise PackInstallError("invalid_manifest", f"Default companion host {parent} has a different manifest ID.")
        try:
            children = default_addon_ids(manifest)
        except ValueError as exc:
            raise PackInstallError("invalid_manifest", f"Pack {parent}: {exc}") from exc
        graph[parent] = tuple(child for child in children if select(parent, child))
    return DefaultAddonSelection(tuple(sorted(chosen)), tuple(sorted(skipped)), _soft_cycles(graph))


def load_release_manifest(path: str | Path) -> dict[str, Any]:
    """Read the already-defined JSON/YAML release-manifest mapping."""
    try:
        return load_manifest_mapping(path, manifest_kind="release")
    except ValueError as exc:
        raise PackInstallError("invalid_release_manifest", "Release manifest must be a valid mapping.") from exc


def _default_pins(release_manifest: Mapping[str, Any]) -> tuple[str, str, dict[str, str], dict[str, str]]:
    if not isinstance(release_manifest, Mapping):
        raise PackInstallError("invalid_release_manifest", "Release manifest must be a mapping.")
    raw_packs = release_manifest.get("packs", {})
    if not isinstance(raw_packs, Mapping):
        raise PackInstallError("invalid_release_manifest", "Release manifest packs must be a mapping of pack ids to pins.")

    repositories: set[str] = set()
    revisions: set[str] = set()
    packs: dict[str, str] = {}
    digests: dict[str, str] = {}
    for pack_id, raw_pin in raw_packs.items():
        if not isinstance(pack_id, str) or not _PACK_ID.fullmatch(pack_id):
            raise PackInstallError("invalid_release_manifest", "Release manifest contains an invalid default pack id.")
        if not isinstance(raw_pin, Mapping) or set(raw_pin) != _PIN_FIELDS:
            raise PackInstallError("invalid_release_manifest", "Each default pack pin must contain repo, commit, digest_rule, and digest.")
        repo = raw_pin.get("repo")
        commit = raw_pin.get("commit")
        digest = raw_pin.get("digest")
        if not _exact_pin(raw_pin):
            raise PackInstallError("invalid_release_manifest", "Default pack pins require a repository, full commit, pack-tree-v1 rule, and full SHA-256 digest.")
        repositories.add(repo.strip())
        revisions.add(commit)
        packs[pack_id] = pack_id
        digests[pack_id] = digest
    if len(repositories) > 1 or len(revisions) > 1:
        raise PackInstallError("invalid_release_manifest", "Defaults in one release manifest must share one repository and commit for atomic group installation.")
    if not packs:
        return "", "", packs, digests
    return next(iter(repositories)), next(iter(revisions)), packs, digests


def _requested_pack_ids(manifest: Mapping[str, Any], packs: Mapping[str, str]) -> tuple[str, ...]:
    """Legacy frozen manifests request all pins; a subset names install roots."""
    if "requested_packs" not in manifest:
        return tuple(sorted(packs))
    roots = manifest["requested_packs"]
    if (not isinstance(roots, (list, tuple))
            or any(not isinstance(i, str) or i not in packs for i in roots)
            or len(set(roots)) != len(roots)):
        raise PackInstallError("invalid_release_manifest", "requested_packs must name unique approved pack IDs.")
    return tuple(sorted(roots))


def install_defaults(
    release_manifest: Mapping[str, Any],
    *,
    packs_root: str | Path,
    python_packages: Mapping[str, str],
    **group_options: Any,
) -> GroupResult | None:
    """Install this release's defaults as one M1-16 group transaction.

    Empty/missing ``packs`` is a no-op. Existing user packs are not named in
    the transaction and therefore remain byte-for-byte unchanged. Group
    publication owns provenance, removal tombstones, and rollback recovery.
    """
    if set(group_options) - _GROUP_OPTIONS:
        raise PackInstallError("invalid_request", "Defaults accept only the group transaction's validation, build, refresh, and boundary options.")
    source, revision, packs, digests = _default_pins(release_manifest)
    roots = _requested_pack_ids(release_manifest, packs)
    if not packs:
        return None
    return install_group(
        source=source,
        revision=revision,
        packs={pack_id: packs[pack_id] for pack_id in roots},
        approved_pins=release_manifest["packs"],
        packs_root=packs_root,
        python_packages=python_packages,
        origin="default",
        expected_digests=digests,
        intent="defaults",
        **group_options,
    )


__all__ = ["DefaultAddonSelection", "install_defaults", "load_release_manifest", "select_default_addons"]
