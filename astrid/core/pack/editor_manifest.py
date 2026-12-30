"""The App's installed-extension manifest rules, applied before a pack is staged.

The editor refuses an extension manifest that breaks any rule in the App's
``src/sdk/manifest.ts`` (``validateManifest`` in installed mode), and a pack whose
manifest it refuses installs and then never appears. ``packs validate``, ``packs add``
and the pinned builder (``astrid.pack_build``) therefore apply the same rules here,
reading the constants from one file, ``editor_manifest_rules.json``.

The App's ``manifest.checkout.test.ts`` keeps the two sides together: it compares every
list in that file with its own, and runs each case of ``tests/core/pack/editor_manifest_vectors.json``
through the App's checker while ``tests/core/pack/test_editor_manifest.py`` runs the same
cases through this one.

Where this side is stricter than the App, the reason is the builder's: ``apiVersion`` must
be the one integer the host speaks, and ``contributions`` must be present. Nothing here runs
pack code.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

__all__ = ["EDITOR_API_VERSION", "RULES", "manifest_problems"]

# What ``String.prototype.trim`` removes; ``str.strip()`` removes a different set.
_JS_SPACE = (
    "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u2028\u2029\u202f\u205f\u3000\ufeff"
)
_COMMAND_KINDS = frozenset({"command", "keybinding", "contextMenuItem"})
_DEPENDENCY_POSTURES = frozenset({"required", "optional"})
_MIGRATION_KINDS = frozenset({"settings", "contribution", "manifest"})
_ICON_DATA_URI = re.compile(r"^data:image/(?:png|gif|webp);base64,[a-z0-9+/]+={0,2}$", re.IGNORECASE)
_URL_SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)


@lru_cache(maxsize=1)
def _load() -> dict[str, Any]:
    path = Path(__file__).with_name("editor_manifest_rules.json")
    return json.loads(path.read_text(encoding="utf-8"))


RULES: dict[str, Any] = _load()
# The one extension API version the current editor host speaks.
EDITOR_API_VERSION: int = RULES["api_version"]
_ID = re.compile(RULES["id_pattern"])
_VERSION = re.compile(RULES["version_pattern"])
_KINDS = frozenset(RULES["contribution_kinds"])


def _blank(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip(_JS_SPACE)


def _id_problems(value: Any) -> list[str]:
    """Why *value* is not an extension or contribution id (empty when it is one)."""
    if not isinstance(value, str) or not value:
        return ["ID must be a non-empty string"]
    problems = []
    if len(value) > RULES["id_max_length"]:
        problems.append(f"ID must be {RULES['id_max_length']} characters or fewer")
    if not _ID.fullmatch(value):
        problems.append(
            "ID must be dot-separated segments that start with a letter and hold only "
            "letters, digits, hyphens and underscores"
        )
    return problems


def _is_integer(value: Any) -> bool:
    return type(value) is int


def _js_integer(value: Any) -> bool:
    """``Number.isInteger``: JSON ``1.0`` is the integer 1 to the App."""
    return type(value) is int or (type(value) is float and value.is_integer())


def _safe_icon(icon: str) -> bool:
    if len(icon.encode("utf-8")) > RULES["max_icon_bytes"]:
        return False
    if _ICON_DATA_URI.fullmatch(icon):
        return True
    if icon[:8].lower() == "https://":
        rest = icon[8:].split("/", 1)[0].split("?", 1)[0].split("#", 1)[0]
        return bool(rest) and "@" not in rest
    if _URL_SCHEME.match(icon) or icon.startswith("//") or "\\" in icon:
        return False
    path = re.split(r"[?#]", icon, maxsplit=1)[0]
    return bool(path) and "%" not in path and ".." not in path.split("/")


def manifest_problems(manifest: Mapping[str, Any], *, prefix: str = "extension manifest") -> list[str]:
    """Every rule of the App's installed-extension manifest check that *manifest* breaks.

    Each reason begins with *prefix*, which names the manifest to the person reading it.
    """
    problems: list[str] = []

    def refuse(text: str) -> None:
        problems.append(f"{prefix} {text}")

    try:
        size = len(json.dumps(manifest, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8"))
    except (TypeError, ValueError):
        refuse("must be JSON data.")
    else:
        if size > RULES["max_manifest_bytes"]:
            refuse(f"is {size} bytes; the editor accepts at most {RULES['max_manifest_bytes']}.")

    identifier = manifest.get("id")
    if not isinstance(identifier, str) or _id_problems(identifier):
        refuse(
            "id must be dot-separated identifier segments, starting with a letter and at most "
            f'{RULES["id_max_length"]} characters (for example "<pack_id>.panel"), not {identifier!r}.'
        )
    version = manifest.get("version")
    if not isinstance(version, str) or not _VERSION.match(version):
        refuse(f'version must be a semantic version such as "0.1.0", not {version!r}.')
    if _blank(manifest.get("label")):
        refuse("label must be non-blank text.")
    api_version = manifest.get("apiVersion")
    if not _is_integer(api_version) or api_version != EDITOR_API_VERSION:
        refuse(
            f"apiVersion must be {EDITOR_API_VERSION}, written as an integer (the version the current "
            f"editor host speaks), not {api_version!r}."
        )
    icon = manifest.get("icon")
    if "icon" in manifest and (not isinstance(icon, str) or not _safe_icon(icon)):
        refuse("icon must be a bounded HTTPS URL, a safe relative URL or a base64 PNG, GIF or WebP data URI.")

    _contribution_problems(manifest, identifier, refuse)
    _dependency_problems(manifest, identifier, refuse)

    schema = manifest.get("settingsSchema")
    if schema:
        settings_version = schema.get("version") if isinstance(schema, Mapping) else None
        if not _js_integer(settings_version) or settings_version < 0:
            refuse(f"settingsSchema.version must be a non-negative integer, not {settings_version!r}.")
    _migration_problems(manifest, refuse)

    for field in ("publisher", "license"):
        if _blank(manifest.get(field)):
            refuse(
                f"{field} is required for an installed extension"
                + ("; use an SPDX identifier such as MIT." if field == "license" else "; name who publishes the pack.")
            )
    return problems


def _contribution_problems(manifest: Mapping[str, Any], extension_id: Any, refuse: Any) -> None:
    contributions = manifest.get("contributions")
    if not isinstance(contributions, list):
        refuse("contributions must be a list, empty when the panel declares none.")
        return
    if len(contributions) > RULES["max_contributions"]:
        refuse(
            f"declares {len(contributions)} contributions; the editor accepts at most {RULES['max_contributions']}."
        )
    declared_commands = {
        item["command"]
        for item in contributions
        if isinstance(item, Mapping) and item.get("kind") == "command" and isinstance(item.get("command"), str)
    }
    seen: set[str] = set()
    for item in contributions:
        if not isinstance(item, Mapping):
            refuse("contributions must each be an object.")
            continue
        cid = item.get("id")
        for reason in _id_problems(cid):
            refuse(f"contribution {cid!r}: {reason}.")
        kind = item.get("kind")
        if not isinstance(kind, str) or not kind:
            refuse(f"contribution {cid!r} is missing a kind.")
            if isinstance(cid, str):
                if cid in seen:
                    refuse(f"has the contribution id {cid!r} twice.")
                seen.add(cid)
            continue
        scoped = f"{kind}:{cid}"
        if scoped in seen:
            refuse(f"has the contribution id {cid!r} twice for kind {kind!r}.")
        seen.add(scoped)
        if kind not in _KINDS:
            refuse(f"contribution {cid!r} has unknown kind {kind!r}; it must be one of: {', '.join(RULES['contribution_kinds'])}.")
            continue
        _kind_problems(item, cid, kind, extension_id, declared_commands, refuse)


def _kind_problems(
    item: Mapping[str, Any], cid: Any, kind: str, extension_id: Any, declared_commands: set[str], refuse: Any
) -> None:
    placement = item.get("placement")
    label = f"{kind} contribution {cid!r}"
    if kind in _COMMAND_KINDS:
        command = item.get("command")
        if not isinstance(command, str) or _id_problems(command):
            refuse(f"{label} must reference a valid command ID.")
        else:
            if isinstance(extension_id, str) and not command.startswith(f"{extension_id}."):
                refuse(f"{label}: command {command!r} must be namespaced under {extension_id + '.'!r}.")
            if kind != "command" and command not in declared_commands:
                refuse(f"{label} targets command {command!r} that this extension does not declare.")
    if kind == "slot":
        if placement is not None:
            refuse(f"{label} must not specify placement.")
        slot = item.get("slot")
        if isinstance(slot, str) and slot not in RULES["slot_names"]:
            refuse(f"{label} has unknown slot name {slot!r}; it must be one of: {', '.join(RULES['slot_names'])}.")
    elif kind in ("panel", "inspectorSection"):
        allowed = RULES["placements"][kind]
        if placement is not None and placement not in allowed:
            refuse(f"{label} placement must be one of: {', '.join(allowed)}, not {placement!r}.")
    elif kind == "assetDetailSection":
        allowed = RULES["placements"][kind]
        if _blank(item.get("title")):
            refuse(f"{label} must include a non-empty title.")
        if not isinstance(placement, str) or placement not in allowed:
            refuse(f"{label} must specify placement as one of: {', '.join(allowed)}, not {placement!r}.")
    elif kind == "timelineOverlay":
        if _blank(item.get("render")):
            refuse(f"{label} must include a non-blank render id.")
        if "when" in item:
            refuse(f'{label} must not declare a "when" clause.')
    elif kind == "dataKind":
        for field in ("kindId", "schemaRef"):
            if _blank(item.get(field)):
                refuse(f"{label} must include a non-empty {field}.")
        for field, allowed in (("shape", RULES["data_shapes"]), ("domain", RULES["data_domains"])):
            value = item.get(field)
            if value is not None and (not isinstance(value, str) or value not in allowed):
                refuse(f"{label} has unknown {field} {value!r}; it must be one of: {', '.join(allowed)}.")
        if "when" in item:
            refuse(f'{label} must not declare a "when" clause.')


def _dependency_problems(manifest: Mapping[str, Any], extension_id: Any, refuse: Any) -> None:
    dependencies = manifest.get("dependsOn")
    if not dependencies:
        return
    if not isinstance(dependencies, list):
        refuse("dependsOn must be a list.")
        return
    for dependency in dependencies:
        if not isinstance(dependency, Mapping):
            refuse("dependsOn entries must each be an object.")
            continue
        target = dependency.get("extensionId")
        for reason in _id_problems(target):
            refuse(f"dependency {target!r}: {reason}.")
        if target == extension_id:
            refuse(f"declares a dependency on itself ({target!r}).")
        posture = dependency.get("posture")
        if posture is not None and posture not in _DEPENDENCY_POSTURES:
            refuse(f'dependency {target!r} has invalid posture {posture!r}; it must be "required" or "optional".')


def _migration_problems(manifest: Mapping[str, Any], refuse: Any) -> None:
    migrations = manifest.get("migrations")
    if not migrations:
        return
    if not isinstance(migrations, list):
        refuse("migrations must be a list.")
        return
    for migration in migrations:
        if not isinstance(migration, Mapping) or "kind" not in migration:
            refuse('migrations entries need a "kind"; an installed extension declares typed migrations.')
            return
        if migration["kind"] not in _MIGRATION_KINDS:
            refuse(f"migration kind {migration['kind']!r} must be one of: settings, contribution, manifest.")
        for field in ("fromVersion", "toVersion"):
            value = migration.get(field)
            if not isinstance(value, str) or not _VERSION.match(value):
                refuse(f"migration {field} {value!r} must be a semantic version.")
