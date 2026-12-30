"""Pack inspection for the read-only manifest-ledger discovery surface."""

from __future__ import annotations

import argparse
import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from astrid.core.contracts.errors import AstridError
from astrid.core.pack import PackDefinition
from astrid.core.pack._common import (
    _COMPONENT_MANIFEST_NAMES as _INSPECT_COMPONENT_MANIFEST_NAMES,
    find_component_manifest as _find_component_manifest,
)

from ._cli_shared import _pack_payload, _pack_taxonomy, _print_taxonomy_block


def cmd_inspect(argv: list[str]) -> int:
    """Show details for a discovered manifest-ledger pack."""
    parser = argparse.ArgumentParser(
        prog="python3 -m astrid packs inspect",
        description="Show details for a discovered pack.",
    )
    parser.add_argument("pack_id", help="Pack identifier to inspect.")
    parser.add_argument("--agent", action="store_true", help="Emit the agent-facing pack view.")
    parser.add_argument("--json", action="store_true", dest="json", help="Output as JSON.")
    parser.add_argument(
        "--point", dest="point",
        help="Read one extension point's author contract instead of the pack view.",
    )
    parser.add_argument(
        "--relationships", action="store_true",
        help="Show the pack's declared relationships (extensions, works with, used by) from both ends.",
    )
    parser.add_argument(
        "--pack-root", action="append", dest="pack_roots",
        help="Additional pack collection root (also honors ASTRID_PACKS_PATH).",
    )
    args = parser.parse_args(argv)
    if args.relationships:
        return _inspect_relationships(pack_id=args.pack_id, json_output=bool(args.json))
    return _inspect_discovered_pack(
        pack_id=args.pack_id,
        agent=bool(args.agent),
        json_output=bool(args.json),
        pack_roots=tuple(args.pack_roots or ()),
        point=args.point,
    )


def _discover_named_packs(pack_roots: tuple[str, ...] = ()) -> dict[str, PackDefinition]:
    """Every pack ``packs list`` shows, by id, in the same layered order.

    Inspection and listing read one set of roots — the source tree's packs, the
    personal collection, managed sources, ``--pack-root`` and
    ``ASTRID_PACKS_PATH`` — so a pack one command shows is never unknown to the
    other. Where two roots hold one id, the higher layer wins, as in the list.
    """
    from astrid.core.pack.discovery import discover_pack_metadata
    from astrid.core.pack.personal import resolve_personal_packs_root

    personal_root = resolve_personal_packs_root()
    extra_roots = list(pack_roots)
    if personal_root is not None:
        extra_roots.append(str(personal_root))
    packs: dict[str, PackDefinition] = {}
    for record in discover_pack_metadata(
        extra_pack_roots=tuple(str(root) for root in extra_roots),
        include_hidden=True,
        personal_packs_root=personal_root,
    ):
        packs.setdefault(record.pack.id, record.pack)
    return packs


def _inspect_discovered_pack(
    *, pack_id: str, agent: bool, json_output: bool, pack_roots: tuple[str, ...] = (),
    point: str | None = None,
) -> int:
    pack = _discover_named_packs(pack_roots).get(pack_id)
    if pack is None:
        raise AstridError(
            f"packs inspect: unknown pack {pack_id!r}",
            recovery_command="List available packs: python3 -m astrid packs list",
        )

    if point is not None:
        return _inspect_point(pack, point, json_output=json_output)

    payload = pack.agent if agent else _pack_payload(pack)
    if json_output:
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    if agent:
        for key, value in sorted(payload.items()):
            print(f"{key}: {value}")
        return 0
    for key in (
        "id",
        "name",
        "version",
        "description",
        "status",
        "visibility",
        "root",
        "manifest_path",
        "documentation",
    ):
        print(f"{key}: {payload.get(key, '')}")
    _print_taxonomy_block(payload.get("taxonomy", _pack_taxonomy(pack)))
    for section in ("actions", "ui", "rendering", "documents"):
        declarations = payload.get(section, {})
        if declarations:
            print(f"{section}:")
            for key, value in sorted(declarations.items()):
                print(f"  {key}: {value}")
    if pack.content:
        print("content:")
        for key, value in sorted(pack.content.items()):
            print(f"  {key}: {value}")
    if pack.agent:
        print("agent:")
        for key, value in sorted(pack.agent.items()):
            print(f"  {key}: {value}")
    return 0


def _handle_inspect(args: argparse.Namespace) -> int:
    if getattr(args, "relationships", False):
        return _inspect_relationships(pack_id=args.pack_id, json_output=bool(args.json))
    return _inspect_discovered_pack(
        pack_id=args.pack_id,
        agent=bool(args.agent),
        json_output=bool(args.json),
        pack_roots=tuple(args.pack_roots or ()),
        point=getattr(args, "point", None),
    )


def _personal_collection_root() -> Path | None:
    """The canonical writable collection the management commands mutate, if absolute."""
    from astrid.core.pack.personal import resolve_personal_packs_root

    return resolve_personal_packs_root(Path.home() / "Astrid" / "packs")


def _names_pack(problem: Mapping[str, Any], pack_id: str) -> bool:
    """A problem names a pack through its contribution id or its point owner."""
    identifier = str(problem.get("id", ""))
    return (identifier == pack_id or identifier.startswith(pack_id + ".")
            or problem.get("point") == pack_id)


def _print_relationship_row(row: Mapping[str, Any]) -> None:
    """Render one pack's declared relationships, in both directions."""
    print(f"pack: {row['pack_id']}")
    print(f"installed: {row['installed']}")
    print(f"origin: {row.get('origin') or ''}")
    print(f"commit: {row.get('commit') or ''}")
    print(f"digest: {row.get('digest') or ''}")
    entries = row.get("public_entries") or ()
    print("public entries: " + (", ".join(
        f"{entry['id']} ({'active' if entry['active'] else 'inactive'}"
        f"{'; ' + entry['status'] if entry.get('status') else ''})"
        for entry in entries) or "none"))
    for label, key in (("requires", "requires"), ("required by", "required_by"),
                       ("recommends", "recommends"), ("recommended by", "recommended_by")):
        values = row.get(key) or ()
        print(f"{label}: " + (", ".join(values) or "none"))
    print("extensions:")
    for edge in row.get("extends") or ():
        print(f"  {edge['key']} -> {edge['point']} ({edge['state']})")
    if not row.get("extends"):
        print("  none")
    print("extended by:")
    for edge in row.get("extended_by") or ():
        print(f"  {edge['pack_id']}: {edge['key']} ({edge['state']})")
    if not row.get("extended_by"):
        print("  none")
    print("works with (declared calls):")
    for call in row.get("calls") or ():
        print(f"  {call['host']} {call['entry']} {call['operation']} v{call['version']}")
    if not row.get("calls"):
        print("  none")
    print("called by (declared calls):")
    for call in row.get("called_by") or ():
        print(f"  {call['pack_id']} -> {call['entry']} {call['operation']} v{call['version']}")
    if not row.get("called_by"):
        print("  none")
    print("used by (receipts):")
    for receipt in row.get("used_by") or ():
        print(f"  {receipt['pack_id']} -> {receipt['host']} {receipt['entry']} "
              f"{receipt['operation']} v{receipt['version']}")
    if not row.get("used_by"):
        print("  none")


def _inspect_relationships(*, pack_id: str, json_output: bool) -> int:
    """Show one pack's declared relationships; loads the registry, never pack code."""
    from astrid.core.pack.relationships import build_relationship_view
    from astrid.core.pack.transaction import read_group
    from astrid.pack_extensions import ExtensionRegistry

    root = _personal_collection_root()
    group = read_group(root) if root is not None else None
    view = build_relationship_view(registry=ExtensionRegistry().load(), group=group, packs_root=root)
    row = next((item for item in view["packs"] if item["pack_id"] == pack_id), None)
    problems = [item for item in view["problems"] if _names_pack(item, pack_id)]
    if row is None and not problems:
        raise AstridError(
            f"packs inspect: unknown pack {pack_id!r}",
            recovery_command="List available packs: python3 -m astrid packs list",
        )
    if json_output:
        print(json.dumps({"version": view["version"], "revision": view["revision"],
                          "transaction_id": view["transaction_id"], "pack": row,
                          "problems": problems}, indent=2, sort_keys=True))
        return 0
    if row is None:
        print(f"pack: {pack_id} (no admitted declaration)")
    else:
        _print_relationship_row(row)
    print("problems:")
    for problem in problems:
        print(f"  {problem['kind']}: {problem['id']} ({problem['path']})")
        print(f"    {problem['error']}")
        if problem.get("fix"):
            print(f"    fix: {problem['fix']}")
    if not problems:
        print("  none")
    return 0


def _inspect_point(pack: PackDefinition, point_id: str, *, json_output: bool) -> int:
    """Read one point's author contract; imports no contribution code."""
    from astrid.pack_extensions import (
        Contribution,
        ManifestError,
        describe_point,
        parse_contribution,
        parse_point,
        render_point_help,
    )

    owner, _, name = point_id.partition(".")
    manifest = pack.root / "extensions" / "points" / f"{name}.yaml"
    if owner != pack.id or not name or not manifest.is_file():
        raise AstridError(
            f"packs inspect: {pack.id!r} declares no point {point_id!r}",
            recovery_command=f"List this pack's points under {pack.root / 'extensions' / 'points'}",
        )
    try:
        point = parse_point(manifest, owner=pack.id)
    except ManifestError as exc:
        raise AstridError(
            f"packs inspect: {point_id} is not a valid point manifest: {exc}",
            recovery_command="Fix the point manifest, then re-run inspect",
        ) from None

    admitted: list[Contribution] = []
    folder = pack.root / "extensions" / point.id
    if folder.is_dir():
        for path in sorted(folder.glob("*.yaml")) + sorted(folder.glob("*.yml")):
            try:
                admitted.append(parse_contribution(
                    path, pack=pack.id, pack_root=pack.root, scope="installed", point=point,
                ))
            except ManifestError:
                continue

    contract = describe_point(point, pack_root=pack.root, contributions=admitted)
    if json_output:
        print(json.dumps(contract, indent=2, sort_keys=True))
    else:
        print(render_point_help(contract))
    return 0


__all__ = [
    "cmd_inspect",
    "_discover_named_packs",
    "_handle_inspect",
    "_inspect_discovered_pack",
    "_inspect_point",
    "_inspect_relationships",
    "_personal_collection_root",
    "_INSPECT_COMPONENT_MANIFEST_NAMES",
    "_find_component_manifest",
]
