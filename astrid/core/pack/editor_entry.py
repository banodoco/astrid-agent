"""The one set of rules a pack's browser editor entry must meet.

``packs validate`` and ``packs add`` refuse the same entry for the same reasons, and
neither one runs pack code: every check reads ``pack.yaml``, the entry's own text and
the one extension manifest beside it.

**Where the boundary is.** A pack under Astrid's own ``astrid/packs/`` is compiled by
the App's build from the source checkout: ``scripts/gen_editor_extension_catalog.py``
imports every editor entry it declares through the ``@astrid`` alias, and its manifest
may live inline in the entry (all three bundled panels do). Nothing stages or builds
those packs, so the App's build stays the only judge of them and this module says
nothing about them. Every other pack arrives through the install route: ``packs add``
compiles its one browser entry with the release-pinned Node/esbuild lock into an
artifact manifest whose ``extensionManifest`` is this sidecar JSON, the App's installed
mode then requires a publisher and an SPDX license (``src/sdk/manifest.ts``), and a
loaded module whose manifest differs from the admitted one is refused
(``extensionLoader.ts``). Those are the rules below. They apply to every pack outside
``astrid/packs/`` — including the one ``packs new --role ui`` writes — and always to
``packs add``.

The manifest the entry exports is the manifest the editor admits, so the entry must
read it from the sidecar file rather than repeat it: the pinned builder inlines a
relative ``.json`` import, and the loader then compares the two.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

__all__ = [
    "BUNDLED_PACKS_ROOT",
    "EDITOR_API_VERSION",
    "MANIFEST_FILE_NAMES",
    "EditorEntry",
    "read_editor_entry",
    "uses_installed_rules",
]

# The App's extension-id contract (``src/sdk/ids.ts``).
_EXTENSION_ID_RE = re.compile(r"^[a-z][a-z0-9_-]*(\.[a-z][a-z0-9_-]*)*$", re.IGNORECASE)
# ``isValidSemver`` in ``src/sdk/manifest.ts``.
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+")
_DEFAULT_EXPORT_RE = re.compile(r"export\s+default\b|export\s*\{[^}]*\bas\s+default\b")
_EDITOR_SDK = "@astrid/editor-sdk"

# The one extension API version the current editor host speaks.
EDITOR_API_VERSION = 1
# The one host that mounts an installed editor extension, and the manifest
# declaration that names its API version (see ``read_editor_entry``).
_EDITOR_TARGET = "video-editor"
_EDITOR_COMPATIBILITY: Mapping[str, Any] = {"sdk": "1"}
# Beside the entry, exactly one of these names the extension.
MANIFEST_FILE_NAMES = ("astrid-extension.json", "extension.json")
# Packs the App's own build compiles from this checkout.
BUNDLED_PACKS_ROOT = Path(__file__).resolve().parents[2] / "packs"


@dataclass(frozen=True)
class EditorEntry:
    """A pack's one ``ui.<name>`` browser entry and the manifest that owns it."""

    name: str
    entry: str
    manifest_path: Path | None
    manifest: Mapping[str, Any] | None
    source: str


def uses_installed_rules(pack_root: Path) -> bool:
    """Whether *pack_root* arrives through the install route (see the module docstring)."""
    return not pack_root.resolve().is_relative_to(BUNDLED_PACKS_ROOT)


def read_editor_entry(
    pack_root: Path,
    pack_data: Any,
    *,
    installed: bool,
) -> tuple[EditorEntry | None, list[str]]:
    """Return the pack's one editor entry, or every reason it cannot be admitted.

    ``pack_data`` is the parsed ``pack.yaml``. ``None`` with no problems means this
    pack is not checked here: it declares no ``ui`` editor entry, or it is a bundled
    pack, which the App's own build compiles from this checkout (see the module
    docstring). ``installed`` names the route: only a pack the install route admits is
    checked against the rules below.
    """
    if not installed:
        return None, []
    ui = pack_data.get("ui") if isinstance(pack_data, Mapping) else None
    if not isinstance(ui, Mapping):
        return None, []
    editors = sorted(
        str(name)
        for name, item in ui.items()
        if isinstance(item, Mapping) and item.get("type") == "editor"
    )
    if not editors:
        return None, []
    if len(editors) > 1:
        named = ", ".join(f"ui.{name}" for name in editors)
        return None, [
            f"ui declares more than one editor entry ({named}); one browser panel per pack is supported."
        ]

    name = editors[0]
    location = f"ui.{name}"
    # The one editor host that mounts an installed extension, and the one API
    # version it speaks; the App's build refuses anything else
    # (``scripts/gen_editor_extension_catalog.py``), and a pack that names another
    # host installs and then never appears. ``ui.<name>.type: tool`` is a separate
    # host projection and is not read here.
    declared_target = ui[name].get("target", _EDITOR_TARGET)
    if declared_target != _EDITOR_TARGET:
        return None, [
            f"{location}.target must be {_EDITOR_TARGET!r} or omitted (the one host that mounts an "
            f"installed editor extension), not {declared_target!r}."
        ]
    compatibility = ui[name].get("compatibility", _EDITOR_COMPATIBILITY)
    if compatibility != _EDITOR_COMPATIBILITY:
        return None, [
            f"{location}.compatibility must be omitted or {_EDITOR_COMPATIBILITY!r} (the extension API "
            f"the current editor host speaks), not {compatibility!r}."
        ]
    entry = ui[name].get("entry")
    parts = PurePosixPath(entry).parts if isinstance(entry, str) else ()
    if (
        not isinstance(entry, str)
        or not entry
        or "\\" in entry
        or PurePosixPath(entry).is_absolute()
        or any(part in ("", ".", "..") for part in parts)
    ):
        return None, [f"{location}.entry must be a relative path inside the pack."]
    if not entry.endswith(".tsx"):
        return None, [
            f"{location}.entry must be a relative .tsx path: the pinned builder compiles one "
            "TypeScript React entry."
        ]

    source_path = pack_root.joinpath(*parts)
    if not source_path.is_file() or source_path.is_symlink():
        return None, [f"{location}.entry names no regular file inside the pack: {entry}"]
    try:
        source = source_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return None, [f"{location}.entry cannot be read: {exc}"]

    manifest_path, manifest, problems = _sidecar_manifest(source_path.parent, location=location)
    if manifest is None:
        return None, problems

    if not _imports(source, _EDITOR_SDK):
        problems.append(
            f"{location}.entry must import the editor SDK ('{_EDITOR_SDK}') so it can define an extension."
        )
    if not _DEFAULT_EXPORT_RE.search(source):
        problems.append(
            f"{location}.entry must default-export the extension; the host loads that one value."
        )
    if manifest_path is not None and not _imports(source, manifest_path.name):
        # The manifest is the admitted one; repeating it in the entry would let the
        # loaded manifest and the admitted one drift apart.
        problems.append(
            f"{location}.entry must import its manifest from '{manifest_path.name}' instead of "
            "repeating it, so the manifest the editor admits and the one the module exports cannot differ."
        )
    if problems:
        return None, problems
    return (
        EditorEntry(
            name=name, entry=entry, manifest_path=manifest_path, manifest=manifest, source=source
        ),
        [],
    )


def _sidecar_manifest(
    folder: Path, *, location: str
) -> tuple[Path | None, dict[str, Any] | None, list[str]]:
    """Read the one extension manifest beside the entry, and check its identity."""
    found = [
        folder / name
        for name in MANIFEST_FILE_NAMES
        if (folder / name).is_file() and not (folder / name).is_symlink()
    ]
    if not found:
        return None, None, [
            f"{location} needs exactly one extension manifest beside its entry "
            f"({' or '.join(MANIFEST_FILE_NAMES)}); the build admits that file as this panel's manifest."
        ]
    if len(found) > 1:
        return None, None, [
            f"{location} has more than one extension manifest beside its entry "
            f"({', '.join(item.name for item in found)}); keep one."
        ]
    manifest_path = found[0]
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        return manifest_path, None, [
            f"{location} extension manifest {manifest_path.name} is not valid JSON: {exc}"
        ]
    if not isinstance(manifest, dict):
        return manifest_path, None, [
            f"{location} extension manifest {manifest_path.name} must be a JSON object."
        ]

    problems: list[str] = []
    identifier = manifest.get("id")
    if not isinstance(identifier, str) or not _EXTENSION_ID_RE.fullmatch(identifier):
        problems.append(
            f"{location} extension manifest id must be dot-separated identifier segments, "
            f'starting with a letter (for example "<pack_id>.panel"), not {identifier!r}.'
        )
    version = manifest.get("version")
    if not isinstance(version, str) or not _VERSION_RE.match(version):
        problems.append(
            f"{location} extension manifest version must be a semantic version such as "
            f'"0.1.0", not {version!r}.'
        )
    label = manifest.get("label")
    if not isinstance(label, str) or not label.strip():
        problems.append(f"{location} extension manifest label must be non-blank text.")
    api_version = manifest.get("apiVersion")
    if api_version != EDITOR_API_VERSION or isinstance(api_version, bool):
        problems.append(
            f"{location} extension manifest apiVersion must be {EDITOR_API_VERSION} (the version the "
            f"current editor host speaks), not {api_version!r}."
        )
    if not isinstance(manifest.get("contributions"), list):
        problems.append(
            f"{location} extension manifest contributions must be a list, empty when the panel declares none."
        )

    for field in ("publisher", "license"):
        value = manifest.get(field)
        if not isinstance(value, str) or not value.strip():
            problems.append(
                f"{location} extension manifest {field} is required for an installed extension"
                + ("; use an SPDX identifier such as MIT." if field == "license" else
                   "; name who publishes the pack.")
            )
    return manifest_path, manifest, problems


def _imports(source: str, specifier: str) -> bool:
    """Whether *source* names *specifier* as an imported module, from this folder or above it."""
    return re.search(rf"""['"](?:\./|\.\./)*{re.escape(specifier)}['"]""", source) is not None
