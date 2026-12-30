"""Which pack declares a document kind, at what format version, with which schema.

A pack declares a data format under ``documents`` in its manifest, and the kind is
the full ``<pack_id>.<format>`` identity.  This module answers which admitted pack
owns a kind so a write can be checked against exactly one schema before it lands.
Only manifests and schema files are read: no pack code runs and nothing is fetched.

A kind whose declaration cannot produce exactly one usable schema is refused
rather than reported as undeclared, because a silent ``None`` would let an
unchecked write through.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from jsonschema.exceptions import SchemaError
from jsonschema.validators import validator_for

from astrid.core.pack._common import PackValidationError
from astrid.core.pack.definition import PackDefinition
from astrid.core.pack.document_schema import pattern_problems
from astrid.core.pack.loader import (
    PackScan,
    QuarantinedPack,
    load_pack_manifest,
    pack_manifest_path,
    scan_configured_packs,
)
from astrid.core.pack.manifest import ManifestParseError, load_manifest_payload

__all__ = ["DeclaredDocumentKind", "DocumentKindError", "find_document_kind"]


class DocumentKindError(ValueError):
    """A declared document kind does not resolve to exactly one usable schema."""

    def __init__(self, message: str, *, kind: str, packs: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.kind = kind
        self.packs = tuple(packs)


@dataclass(frozen=True)
class DeclaredDocumentKind:
    """The one pack declaration that owns a document kind."""

    kind: str
    pack: PackDefinition
    format_version: int | str
    schema: bool | dict[str, Any]
    schema_path: Path | None


def find_document_kind(
    kind: str,
    *,
    extra_pack_roots: tuple[str | Path, ...] = (),
) -> DeclaredDocumentKind | None:
    """Return the declaration of *kind*, or ``None`` when no pack declares it.

    Packs come from the configured scan: bundled packs, the user's pack
    collections, managed installs and any *extra_pack_roots*.  The scan is taken
    once per command, so repeated lookups do not re-read every manifest.
    """
    roots = tuple(str(Path(root).expanduser().resolve()) for root in extra_pack_roots)
    try:
        return _resolve_document_kind(kind, _configured_scan(roots))
    except PackValidationError:
        # One duplicated or unreadable pack refuses the whole collection at once, which
        # would refuse writes to kinds that have nothing to do with it. Read the same
        # roots one manifest at a time instead: a pack that cannot be read is
        # quarantined, so only a kind in that pack's own namespace is refused.
        return _resolve_document_kind(kind, _readable_scan(roots))


def _readable_scan(extra_pack_roots: tuple[str, ...]) -> PackScan:
    """Read each configured root one directory at a time, refusing nothing.

    A pack that cannot be read becomes a quarantined record, which still refuses a
    write to a kind in its namespace. Managed installs are read like the configured
    scan reads them; an inventory that cannot be read at all contributes no packs.
    """
    from astrid.core.pack.loader import _default_pack_roots
    from astrid.core.pack.source_setup import active_source_inventory

    try:
        sources = active_source_inventory().sources
    except PackValidationError:
        sources = ()
    managed = {Path(source.pack_root).resolve(): source.pack_id for source in sources}
    roots = (*_default_pack_roots(), *(Path(source.pack_root) for source in sources),
             *(Path(root) for root in extra_pack_roots))
    packs: list[PackDefinition] = []
    quarantined: list[QuarantinedPack] = []
    for root in dict.fromkeys(Path(root).expanduser().resolve() for root in roots):
        try:
            children = (root,) if (root / "pack.yaml").is_file() else tuple(sorted(root.iterdir()))
        except OSError:
            continue
        for child in children:
            if not child.is_dir() or child.name.startswith(".") or child.name == "__pycache__":
                continue
            manifest_path: Path | None = None
            try:
                manifest_path = pack_manifest_path(child)
                if manifest_path is None:
                    continue
                packs.append(load_pack_manifest(manifest_path, expected_pack_id=managed.get(child.resolve())))
            except PackValidationError as exc:
                quarantined.append(
                    QuarantinedPack(
                        pack_id=child.name,
                        pack_dir=child,
                        manifest_path=manifest_path or (child / "pack.yaml"),
                        error=" ".join(str(exc).split()),
                    )
                )
    return PackScan(tuple(packs), tuple(quarantined))


def _configured_scan(extra_pack_roots: tuple[str, ...]) -> PackScan:
    """Reuse one configured scan per command through the discovery cache."""
    from astrid.core.pack.discovery import reuse_discovery

    def scan() -> PackScan:
        # A hidden pack still owns its kinds, so its declaration is checked too.
        return scan_configured_packs(extra_pack_roots, include_hidden=True)

    return reuse_discovery(
        ("document-kinds", *extra_pack_roots), scan, extra_pack_roots=extra_pack_roots
    )


def _resolve_document_kind(kind: str, scan: PackScan) -> DeclaredDocumentKind | None:
    declarations = [
        (pack, declaration)
        for pack in scan.packs
        for key, declaration in pack.documents.items()
        if f"{pack.id}.{key}" == kind
    ]
    quarantined = [record for record in scan.quarantined if _quarantined_declares(record, kind)]
    if quarantined:
        named = "; ".join(
            f"{record.pack_id!r} ({record.error}); fix: {record.fix}" for record in quarantined
        )
        raise DocumentKindError(
            f"kind {kind!r} is declared by a quarantined pack: {named}. "
            "Fix the pack before writing its data.",
            kind=kind,
            packs=tuple(record.pack_id for record in quarantined),
        )
    if len(declarations) > 1:
        named = ", ".join(f"{pack.id!r} ({pack.manifest_path})" for pack, _ in declarations)
        raise DocumentKindError(
            f"kind {kind!r} is declared by more than one pack: {named}. "
            "A kind has one owning pack; remove one declaration.",
            kind=kind,
            packs=tuple(pack.id for pack, _ in declarations),
        )
    if not declarations:
        return None
    pack, declaration = declarations[0]
    return _load_declaration(kind, pack, declaration)


def _load_declaration(
    kind: str, pack: PackDefinition, declaration: Mapping[str, Any]
) -> DeclaredDocumentKind:
    schema = declaration["schema"]
    schema_path: Path | None = None
    if isinstance(schema, str):
        schema_path = _schema_path(kind, pack, schema)
        try:
            schema = load_manifest_payload(schema_path, manifest_kind="JSON Schema")
        except ManifestParseError as exc:
            raise _refused(kind, pack, str(exc)) from exc
    where = schema_path or "the inline schema"
    if not isinstance(schema, (bool, Mapping)):
        raise _refused(kind, pack, f"{where} must be a JSON object or boolean")
    if problem := next(pattern_problems(schema), None):
        raise _refused(kind, pack, f"outside the supported draft-07 subset at {problem.path}: {problem.expected}")
    try:
        validator_for(schema).check_schema(schema)
    except SchemaError as exc:
        raise _refused(
            kind, pack, f"{where} is not a valid JSON Schema: {getattr(exc, 'message', exc)}"
        ) from exc
    return DeclaredDocumentKind(
        kind=kind,
        pack=pack,
        format_version=declaration["format_version"],
        schema=schema,
        schema_path=schema_path,
    )


def _schema_path(kind: str, pack: PackDefinition, relative: str) -> Path:
    root = pack.root.resolve()
    path = (root / relative).resolve()
    if not path.is_relative_to(root):
        raise _refused(kind, pack, f"schema {relative!r} is outside the pack")
    return path


def _quarantined_declares(record: QuarantinedPack, kind: str) -> bool:
    """Whether a quarantined pack declares *kind*.

    A manifest that still parses is read for its declared ``documents``; when it
    cannot be read at all, its own namespace counts as its own so that a kind in
    it refuses instead of passing unchecked.
    """
    manifest = _raw_manifest(record.manifest_path)
    if manifest is None:
        return kind.startswith(f"{record.pack_id}.")
    pack_id = manifest.get("id")
    if not isinstance(pack_id, str) or not pack_id:
        pack_id = record.pack_id
    documents = manifest.get("documents")
    if not isinstance(documents, Mapping):
        return False
    return any(f"{pack_id}.{key}" == kind for key in documents)


def _raw_manifest(path: Path | None) -> Mapping[str, Any] | None:
    if path is None:
        return None
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    return data if isinstance(data, Mapping) else None


def _refused(kind: str, pack: PackDefinition, problem: str) -> DocumentKindError:
    return DocumentKindError(
        f"pack {pack.id!r} declares kind {kind!r} with a schema that cannot be used: {problem}",
        kind=kind,
        packs=(pack.id,),
    )
