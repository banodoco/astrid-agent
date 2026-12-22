"""Command-line interface for Astrid elements."""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from astrid.core.cli.choices_registry import add_kind_arg
from astrid.core.contracts.errors import AstridError
from astrid.core.pack import ELEMENT_KIND_REGISTRY
from astrid.core.search import (
    SearchRecord,
    short_description_or_truncated,
)
from astrid.core.search import (
    search as run_search,
)

from .registry import ElementRegistryError, load_default_registry
from .schema import ElementDefinition, ElementValidationError, to_capability_handle


def route_argv(rest: list[str]) -> list[str] | None:
    """Return the element CLI argv for a launcher ``rest`` (``astrid <family> ...``), or None.

    ``project-pack`` is a dedicated family name and always routes, with its tail
    unchanged. ``elements`` routes only when the next token is a real element CLI
    subcommand (read from the parser), so prompts such as ``elements are broken``
    still fall through to the agent.
    """
    if not rest:
        return None
    if rest[0] == "project-pack":
        return list(rest)
    if rest[0] == "elements" and len(rest) > 1:
        choices: set[str] = set()
        for action in build_parser()._actions:
            if isinstance(action, argparse._SubParsersAction):
                choices.update(action.choices)
        if rest[1] in choices:
            return list(rest[1:])
    return None


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if getattr(args, 'project_pack_action', None) == 'resolve':
            from .project_packs import resolve_admitted_element
            record=resolve_admitted_element(args.realm,args.project,{'packId':args.pack,'id':args.element,'kind':ELEMENT_KIND_REGISTRY.singular(args.kind),'revision':args.revision})
            print(json.dumps(record,indent=2,sort_keys=True))
            return 0
        if getattr(args, 'project_pack_action', None):
            from .project_packs import (
                admit_project_pack,
                init_project_pack,
                inspect_project_pack,
                materialize_project_pack,
            )
            operation = {'init':init_project_pack,'inspect':inspect_project_pack,'admit':admit_project_pack,'materialize':materialize_project_pack}[args.project_pack_action]
            print(json.dumps(operation(args.realm,args.project,collection=args.collection),indent=2,sort_keys=True))
            return 0
        project_root = _project_root_from_args(args)
        if getattr(args,'project',None) and getattr(args,'realm',None):
            from .project_packs import project_location
            configured=Path(project_location(args.realm,args.project)['packRoot'])
            if (configured/'pack.yaml').is_file():args.pack_root.append(str(configured))
        registry = load_default_registry(
            project_root=project_root,
            extra_pack_roots=tuple(args.pack_root),
        )
        _normalize_kind_args(args, registry)
        return int(args.handler(args, registry))
    except (KeyError, ElementRegistryError, ElementValidationError, ValueError) as exc:
        raise AstridError(str(exc)) from exc


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m astrid elements",
        description="List, inspect, and validate Astrid render elements.",
    )
    parser.add_argument("--project-root", type=Path, help="Project root for local pack discovery. Defaults to current working directory.")
    parser.add_argument("--pack-root", action="append", default=[], metavar="PATH", help="Extra pack root directory to discover elements from; may be repeated.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    list_parser = subparsers.add_parser("list", aliases=["ls"], help="List available elements.")
    list_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    list_parser.add_argument("--kind", help="Filter by element kind.")
    list_parser.add_argument("--pack", help="Filter elements by pack id.")
    list_parser.add_argument("--no-describe", action="store_true", help="Omit the short_description column for legacy parsers.")
    list_parser.set_defaults(handler=_cmd_list)

    search_parser = subparsers.add_parser("search", help="Search elements by id, keywords, and descriptions.")
    search_parser.add_argument("terms", nargs="+", help="One or more search terms.")
    search_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    search_parser.add_argument("--limit", type=int, default=25, help="Maximum number of hits (default 25).")
    search_parser.add_argument("--pack", help="Filter elements by pack id.")
    search_parser.set_defaults(handler=_cmd_search)

    inspect_parser = subparsers.add_parser("inspect", help="Inspect one element.")
    inspect_parser.add_argument("kind")
    inspect_parser.add_argument("element_id")
    inspect_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON.")
    inspect_parser.add_argument("--pack", help="Require the resolved element to belong to this pack id.")
    inspect_parser.set_defaults(handler=_cmd_inspect)

    validate_parser = subparsers.add_parser("validate", help="Validate element metadata.")
    validate_parser.add_argument("kind", nargs="?")
    validate_parser.add_argument("element_id", nargs="?")
    validate_parser.set_defaults(handler=_cmd_validate)

    project_pack = subparsers.add_parser('project-pack',help='Explicitly create, inspect or admit a durable project drafts source pack.')
    actions=project_pack.add_subparsers(dest='project_pack_action',required=True)
    for action in ('init','inspect','admit','materialize','resolve'):
        item=actions.add_parser(action)
        item.add_argument('--realm',required=True)
        item.add_argument('--project',required=True,help='Canonical Runtime project ID, not a guessed filesystem slug.')
        item.add_argument('--collection',default='default',help='default or an additional stable pack owner ID; never a global config array.')
        if action=='resolve':
            item.add_argument('--pack',required=True)
            item.add_argument('--element',required=True)
            add_kind_arg(item,'--kind',catalog='element',required=True)
            item.add_argument('--revision',required=True)
    for item in (list_parser,inspect_parser):
        item.add_argument('--realm',help='Current canonical realm for project source selection.')
        item.add_argument('--project',help='Current canonical project ID; includes its configured draft pack.')
    return parser


def _normalize_kind_args(args: argparse.Namespace, registry: Any) -> None:
    kind_attrs = (
        "kind",
    )
    kind_registry = registry.element_kind_registry
    for attr in kind_attrs:
        value = getattr(args, attr, None)
        if value is None:
            continue
        setattr(args, attr, kind_registry.normalize(value, error_cls=ElementRegistryError))


def _project_root_from_args(args: argparse.Namespace) -> Path:
    return getattr(args, "project_root", None) or Path.cwd()


def _cmd_list(args: argparse.Namespace, registry: Any) -> int:
    elements = _filter_by_pack(registry.list(kind=args.kind), getattr(args, "pack", None))
    if args.json:
        result = []
        for item in elements:
            handle = to_capability_handle(item)
            entry = {'_capability': handle.to_dict(), 'pack_id': _element_pack_id(item), **item.to_dict(), **_authoring(args,item)}
            result.append(entry)
        print(json.dumps({'elements': result}, indent=2, sort_keys=True))
        return 0
    no_describe = bool(getattr(args, "no_describe", False))
    for element in elements:
        editability = "editable" if element.editable else "managed"
        if no_describe:
            print(f"{element.kind}\t{element.id}\t{element.source}\t{editability}")
        else:
            short = short_description_or_truncated(element.short_description, element.description)
            print(f"{element.kind}\t{element.id}\t{element.source}\t{editability}\t{short}")
    return 0


def _cmd_search(args: argparse.Namespace, registry: Any) -> int:
    records = [_element_search_record(element) for element in _filter_by_pack(registry.list(), getattr(args, "pack", None))]
    hits = run_search(records, list(args.terms), limit=int(args.limit))
    if args.json:
        payload = [
            {
                "id": hit.record.id,
                "kind": hit.record.kind,
                "score": round(hit.score, 3),
                "short_description": hit.record.short_description,
            }
            for hit in hits
        ]
        print(json.dumps({"hits": payload}, indent=2, sort_keys=True))
        return 0
    for hit in hits:
        print(f"{hit.score:.2f}\t{hit.record.id}\t{hit.record.kind}\t{hit.record.short_description}")
    return 0


def _element_search_record(element: ElementDefinition) -> SearchRecord:
    short = short_description_or_truncated(element.short_description, element.description)
    fields = {
        "id": element.id,
        "name": str(element.metadata.get("name") or element.metadata.get("label") or element.id),
        "short_description": element.short_description,
        "description": element.description,
        "keywords": " ".join(element.keywords),
        "pack_id": str(element.metadata.get("pack_id") or ""),
        "version": str(element.metadata.get("version") or ""),
        "category": str(element.metadata.get("category") or element.kind),
    }
    return SearchRecord(id=element.id, kind=element.kind, short_description=short, fields=fields)


def _cmd_inspect(args: argparse.Namespace, registry: Any) -> int:
    # Resolve element_id before registry.get(kind, resolved_id).
    resolver = registry.alias_resolver
    resolved_id = resolver.resolve(args.element_id) if resolver else args.element_id
    element = registry.get(args.kind, resolved_id)
    _require_pack_match(element, getattr(args, "pack", None))
    if args.json:
        handle = to_capability_handle(element)
        if resolver is not None:
            aliases = resolver.get_aliases_for(resolved_id)
            handle = replace(handle, aliases=tuple(aliases))
        result = {"_capability": handle.to_dict(), **element.to_dict(), **_authoring(args,element)}
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    print(f"id: {element.id}")
    print(f"kind: {element.kind}")
    print(f"source: {element.source}")
    print(f"editable: {str(element.editable).lower()}")
    print(f"root: {element.root}")
    if element.short_description:
        print(f"short_description: {element.short_description}")
    if element.description:
        print(f"description: {element.description}")
    if element.keywords:
        print(f"keywords: {', '.join(element.keywords)}")
    return 0


def _authoring(args: argparse.Namespace, element: ElementDefinition) -> dict[str, Any]:
    if not getattr(args,'project',None) or not getattr(args,'realm',None):return {}
    from .project_packs import inspect_project_pack
    context=inspect_project_pack(args.realm,args.project)
    rows=[e for e in context.get('elements',[]) if e['descriptor']['id']==element.id and e['descriptor']['packId']==_element_pack_id(element)]
    return {'project_authoring':context if not rows else {**{k:context[k] for k in ('projectId','packId','packRoot','status','initCommand','inspectCommand','admitCommand','manifestPath')},**rows[0]}}


def _element_pack_id(element: ElementDefinition) -> str:
    return str(element.metadata.get("pack_id") or "")


def _filter_by_pack(elements: list[ElementDefinition], pack_id: str | None) -> list[ElementDefinition]:
    if not pack_id:
        return elements
    return [element for element in elements if _element_pack_id(element) == pack_id]


def _require_pack_match(element: ElementDefinition, pack_id: str | None) -> None:
    if pack_id and _element_pack_id(element) != pack_id:
        raise ValueError(f"element {element.kind}/{element.id!r} does not belong to pack {pack_id!r}")


def _cmd_validate(args: argparse.Namespace, registry: Any) -> int:
    if args.kind and args.element_id:
        registry.get(args.kind, args.element_id)
        print(f"{args.kind}/{args.element_id}: ok")
        return 0
    elements = registry.list(kind=args.kind)
    print(f"{len(elements)} element(s): ok")
    return 0




if __name__ == "__main__":
    raise SystemExit(main())
