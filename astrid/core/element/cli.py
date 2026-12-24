"""Command-line interface for Astrid elements."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import tempfile
from dataclasses import replace
from pathlib import Path
from typing import Any

import yaml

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

from .registry import (
    ElementRegistryError,
    clear_default_registry_cache,
    load_default_registry,
)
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
        if getattr(args, "refresh", False):
            clear_default_registry_cache()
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
            preview = {'dry_run':args.dry_run} if args.project_pack_action=='admit' else {}
            print(json.dumps(operation(args.realm,args.project,collection=args.collection,**preview),indent=2,sort_keys=True))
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
    parser.add_argument("--refresh", action="store_true", help="Clear the shared element registry cache before discovery.")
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

    new_parser = subparsers.add_parser("new", aliases=["scaffold"], help="Scaffold a new element source directory under a pack root.")
    new_parser.add_argument("kind", help="Element kind, singular or plural.")
    new_parser.add_argument("element_id", help="New element id; becomes the source directory name.")
    # Keep the global --pack-root usable either before or after the subcommand: SUPPRESS
    # means a trailing flag appends to the global list instead of clobbering it with [].
    new_parser.add_argument("--pack-root", action="append", default=argparse.SUPPRESS, metavar="PATH", help="Pack root to write into; same as the global --pack-root.")
    new_parser.add_argument("--json", action="store_true", help="Emit the created paths as JSON.")
    new_parser.set_defaults(handler=_cmd_new)

    compile_parser = subparsers.add_parser("compile", help="Compile one declared element's component to an ESM module with no Runtime client.")
    compile_parser.add_argument("kind", help="Element kind, singular or plural.")
    compile_parser.add_argument("element_id", help="Declared element id to compile.")
    compile_parser.add_argument("--pack-root", action="append", default=argparse.SUPPRESS, metavar="PATH", help="Pack root holding the pack; same as the global --pack-root.")
    compile_parser.add_argument("--json", action="store_true", help="Emit the compiled module path and digest as JSON.")
    compile_parser.set_defaults(handler=_cmd_compile)

    deps_parser = subparsers.add_parser("deps", help="Report declared element dependency versions against the importable environment and propose tested repairs.")
    deps_parser.add_argument("kind", nargs="?", help="Element kind, singular or plural.")
    deps_parser.add_argument("element_id", nargs="?", help="One declared element id to check.")
    deps_parser.add_argument("--pack-root", action="append", default=argparse.SUPPRESS, metavar="PATH", help="Pack root to read; same as the global --pack-root.")
    deps_parser.add_argument("--pack", help="Filter elements by pack id.")
    deps_parser.add_argument("--json", action="store_true", help="Emit per-dependency status and repair as JSON.")
    deps_parser.set_defaults(handler=_cmd_deps)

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
        if action=='admit':
            item.add_argument('--dry-run',action='store_true',help='Validate and compile the declared elements, then report the pending descriptors and closure digest without writing a Runtime document, snapshot, manifest or index.')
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


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


def _cmd_new(args: argparse.Namespace, registry: Any) -> int:
    """Scaffold a real element source (``element.yaml`` + ``component.tsx``) in a pack.

    Writes the declaration the loader reads, so the result loads, validates and
    appears in ``list`` immediately; nothing is generated only in memory.
    """
    pack_root = _single_pack_root(args)
    manifest_path = pack_root / "pack.yaml"
    payload = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError(f"{manifest_path} must contain a mapping")
    pack_id = str(payload.get("id") or "")
    if not pack_id:
        raise ValueError(f"{manifest_path} declares no pack id")
    element_id = args.element_id
    _validate_element_id(element_id)
    kind = args.kind
    schema_version = payload.get("schema_version")
    declaration: dict[str, Any] | None = None
    if schema_version == 3:
        # v3 packs project only declared descriptors: element files live under
        # rendering/ and pack.yaml names each one.
        relative = Path("rendering") / "elements" / kind / element_id
        declaration_key = f"{kind}/{element_id}"
        rendering = payload.get("rendering") or {}
        if not isinstance(rendering, dict):
            raise ValueError(f"{manifest_path}: rendering must be an object")
        if declaration_key in rendering:
            raise ValueError(f"element {declaration_key!r} is already declared in {manifest_path}")
        declaration = {
            "type": "element",
            "path": (relative / "element.yaml").as_posix(),
            "resources": [{"kind": "implementation", "path": (relative / "component.tsx").as_posix()}],
        }
        rendering[declaration_key] = declaration
        payload["rendering"] = rendering
    else:
        # v1/v2 packs discover element folders under <pack-root>/elements/<kind>/<id>/.
        relative = Path("elements") / kind / element_id
    element_root = pack_root / relative
    if element_root.exists():
        raise ValueError(f"element source already exists: {element_root}")
    element_root.mkdir(parents=True)
    manifest_body = {
        "schema_version": 1,
        "id": element_id,
        "kind": registry.element_kind_registry.singular(kind, error_cls=ElementRegistryError),
        "pack_id": pack_id,
        "short_description": f"{_title_from_id(element_id)} element.",
        "metadata": {"label": _title_from_id(element_id)},
        "schema": {"type": "object", "additionalProperties": True},
        "defaults": {},
        "dependencies": {"js_packages": [], "python_requirements": []},
    }
    (element_root / "element.yaml").write_text(
        yaml.safe_dump(manifest_body, sort_keys=False), encoding="utf-8"
    )
    (element_root / "component.tsx").write_text(_component_stub(element_id), encoding="utf-8")
    if declaration is not None:
        manifest_path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    files = [str(element_root / "element.yaml"), str(element_root / "component.tsx")]
    if declaration is not None:
        files.append(str(manifest_path))
    if getattr(args, "json", False):
        print(json.dumps(
            {"kind": kind, "id": element_id, "pack_id": pack_id, "element_root": str(element_root), "files": files},
            indent=2,
            sort_keys=True,
        ))
        return 0
    print(f"created {kind}/{element_id} in pack {pack_id!r}")
    for path in files:
        print(f"  {path}")
    return 0


def _cmd_compile(args: argparse.Namespace, registry: Any) -> int:
    """Compile one declared element's component to ESM with **no** Runtime client.

    Reuses the project-pack admission recipe (``_resources`` + ``_definitions`` +
    ``_compile_components``) so an agent can see the exact module ``admit`` would
    publish, without opening a Runtime or publishing anything.
    """
    from . import project_packs as packs

    pack_root = _single_pack_root(args)
    element_id = args.element_id
    _validate_element_id(element_id)
    requested_kind = registry.element_kind_registry.normalize(args.kind, error_cls=ElementRegistryError)
    entry, resources = packs._resources(pack_root)
    packs._check_imports(pack_root, resources)
    definitions = packs._definitions(pack_root, entry)
    declared = [f"{definition.kind}/{definition.id}" for definition, _ in definitions]
    target = next(
        (
            definition
            for definition, _ in definitions
            if definition.id == element_id
            and registry.element_kind_registry.normalize(definition.kind, error_cls=ElementRegistryError) == requested_kind
        ),
        None,
    )
    if target is None:
        raise ValueError(
            f"pack {entry.definition.id!r} declares no {requested_kind}/{element_id}; "
            f"declared: {', '.join(declared) or 'none'}"
        )
    component = target.component.relative_to(pack_root).as_posix()
    # Stage the pack verbatim (relative imports resolve inside it), then compile the one component.
    staging = Path(tempfile.mkdtemp(prefix="astrid-element-compile-"))
    try:
        for relative, handle in sorted(resources.items()):
            payload = (pack_root / relative).read_bytes()
            if hashlib.sha256(payload).hexdigest() != handle.sha256:
                raise ValueError("Source changed during compile; run it again")
            destination = staging / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(payload)
        packs._compile_components(staging, [component])
        module = (staging / packs._compiled_path(component)).read_bytes()
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    digest = hashlib.sha256(module).hexdigest()
    result = {
        "kind": target.kind,
        "id": target.id,
        "pack_id": entry.definition.id,
        "component": component,
        "compiled_path": packs._compiled_path(component),
        "sha256": digest,
        "size": len(module),
    }
    if getattr(args, "json", False):
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    print(f"compiled {target.kind}/{target.id}: {result['compiled_path']} ({len(module)} bytes, sha256 {digest})")
    return 0


def _cmd_deps(args: argparse.Namespace, registry: Any) -> int:
    """Report declared element dependency versions and propose the smallest repair.

    Read-only: it never installs a dependency, edits a manifest or mutates the
    environment. Exit status is non-zero when any declared dependency is not
    satisfied, so a caller can gate on it.
    """
    from .dependencies import all_satisfied, dependency_reports

    if args.element_id and not args.kind:
        raise ValueError("elements deps needs a kind when an element id is given")
    if args.kind and args.element_id:
        resolver = registry.alias_resolver
        resolved = resolver.resolve(args.element_id) if resolver else args.element_id
        elements = [registry.get(args.kind, resolved)]
    else:
        elements = registry.list(kind=args.kind)
    elements = _filter_by_pack(elements, getattr(args, "pack", None))

    records: list[dict[str, Any]] = []
    ok = True
    for element in elements:
        reports = dependency_reports(element.dependencies)
        satisfied = all_satisfied(reports)
        ok = ok and satisfied
        records.append({
            "kind": element.kind,
            "id": element.id,
            "pack_id": _element_pack_id(element),
            "satisfied": satisfied,
            "dependencies": [report.to_dict() for report in reports],
        })
    if args.json:
        print(json.dumps({"elements": records, "satisfied": ok}, indent=2, sort_keys=True))
        return 0 if ok else 1
    for record in records:
        state = "ok" if record["satisfied"] else "UNSATISFIED"
        print(f"{record['kind']}/{record['id']} (pack {record['pack_id'] or 'unknown'}): {state}")
        for dependency in record["dependencies"]:
            installed = dependency["installed"] or "-"
            print(f"  {dependency['ecosystem']}\t{dependency['declared']}\t{dependency['status']}\tinstalled {installed}")
            if dependency["repair"]:
                print(f"      repair: {dependency['repair']}")
            elif not dependency["satisfied"]:
                print(f"      unfixable: {dependency['reason']}")
    return 0 if ok else 1


def _single_pack_root(args: argparse.Namespace) -> Path:
    """Resolve the one pack a command reads or writes from ``--pack-root``.

    Accepts either the pack directory itself (holds ``pack.yaml``) or a
    container directory holding exactly one pack.
    """
    roots = [Path(item).expanduser().resolve() for item in (getattr(args, "pack_root", None) or [])]
    if len(roots) != 1:
        raise ValueError("this command needs exactly one --pack-root: the pack to read or write")
    root = roots[0]
    if (root / "pack.yaml").is_file():
        return root
    candidates = sorted(child for child in root.glob("*/pack.yaml"))
    if len(candidates) == 1:
        return candidates[0].parent
    raise ValueError(f"pack root {root} holds no pack.yaml and is not a container of exactly one pack")


def _validate_element_id(value: str) -> None:
    if not isinstance(value, str) or not _ID_RE.match(value) or value in {".", ".."}:
        raise ValueError("element id must be a safe non-empty identifier")


def _title_from_id(element_id: str) -> str:
    return " ".join(part.capitalize() for part in re.split(r"[-_.]+", element_id) if part) or element_id


def _component_stub(element_id: str) -> str:
    name = "".join(part.capitalize() for part in re.split(r"[^A-Za-z0-9]+", element_id) if part) or "Element"
    return (
        "import type {CSSProperties, ReactElement} from 'react';\n\n"
        f"export default function {name}(): ReactElement {{\n"
        "  const style: CSSProperties = {width: '100%', height: '100%'};\n"
        f"  return <div data-element=\"{element_id}\" style={{style}} />;\n"
        "}\n"
    )


if __name__ == "__main__":
    raise SystemExit(main())
