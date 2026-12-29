"""Lightweight admission checks shared by the execution host and its worker."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping

from .host_errors import HostError


def _canonical_digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _capability_digest(value: Any) -> str:
    """Return the wire-format digest required by the Runtime capability contract."""
    return "sha256:" + _canonical_digest(value)


def _source_digest_for_roots(
    roots: tuple[Path, ...] | list[Path], *, captured_roots: Mapping[Path, Path] | None = None,
    _verified_digests: Mapping[Path, str] | None = None,
) -> str:
    from astrid.core.pack.identity import pack_digest

    # Relocation preserves legacy multi-root identity labels while measuring
    # independent captured bytes with the same pack-tree-v1 identity function.
    def observed(root: Path) -> str:
        measured_root = (captured_roots or {}).get(root, root).resolve()
        # A caller that already content-read this exact root (a whole-pack
        # validation in the same admission) hands back the digest it read rather
        # than reading the tree a second time. The map is keyed by resolved
        # identity and is always local to that admission, so a relocation, an
        # unlisted root or any later call still reads the complete tree.
        if _verified_digests is not None and measured_root in _verified_digests:
            return _verified_digests[measured_root]
        return pack_digest(measured_root)

    measured = [{"root": str(root.resolve()),
                 "digest": observed(root)} for root in roots]
    return measured[0]["digest"] if len(measured) == 1 else _canonical_digest(measured)


def _verify_action_admission(definition: Mapping[str, Any], admission: Mapping[str, Any]) -> None:
    """Tie Python source authority to the exact admitted whole-pack root."""
    metadata = definition.get("metadata", {})
    invocation = metadata.get("action_invocation") if isinstance(metadata, Mapping) else None
    if not isinstance(invocation, Mapping) or invocation.get("kind") != "python":
        return
    raw_root = metadata.get("pack_root")
    if not isinstance(raw_root, str) or not raw_root:
        raise HostError("Python action requires an admitted pack root")
    root = Path(raw_root).expanduser().resolve()
    roots = tuple(Path(str(value)).expanduser().resolve() for value in admission.get("source_roots", ()))
    if (not root.is_dir() or roots != (root,)
            or Path(str(admission.get("source_root") or "")).expanduser().resolve() != root):
        raise HostError("Python action pack root does not match the admitted source selection")
    if (not admission.get("source_digest") or not admission.get("capability_digest")
            or _capability_digest(definition) != admission["capability_digest"]):
        raise HostError("Python action requires a matching admitted definition digest")
    if admission.get("python_path_roots"):
        raise HostError("Python action pack imports must use the selected canonical namespace")
    selected = admission.get("selected_pack_map")
    if selected is not None:
        from astrid.core.pack.imports import validate_selected_pack_map

        try:
            selected = validate_selected_pack_map(selected, verify_digests=False,
                                                  verified_relocations=admission.get("verified_pack_relocations"))
        except (OSError, ValueError) as exc:
            raise HostError(str(exc)) from exc
        if selected.get(str(metadata.get("source_pack") or root.name)) != {
                "root": str(root), "source_digest": admission["source_digest"]}:
            raise HostError("Python action differs from the admitted pack map")
