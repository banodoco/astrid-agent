"""One read-only relationship view over admitted packs and extension points.

Projects the admitted group (``read_group``), the extension registry's points,
contributions and problems, and the agent index into one JSON-serializable
view. Nothing here imports contribution code: ``ExtensionRegistry.entry`` is
never called, so listing relationships can neither run a provider nor spend.

The plan keeps four questions apart (``plans/142-pack-relationships/plan.md``):

* ``requires``   — ``dependencies.packs``: what must be present to install.
* ``recommends`` — ``default_addons``: offered together, with no reverse
  requirement.
* ``extends``    — a contribution under a host's versioned point. Ownership is
  derived from the point, never from the contributor.
* ``calls``      — a declared public call ``(host, entry, operation, version)``.
  The display summary is never part of the identity.
* ``used_by``    — actual use with a receipt. A declared dependency or a
  declared call alone never becomes use.

Every edge is listed in both directions (``extends``/``extended_by``,
``requires``/``required_by``, ``recommends``/``recommended_by``) so a caller can
follow a relationship from either end.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrid.core.pack.agent_index import build_agent_index
from astrid.core.pack.loader import load_pack_manifest, pack_manifest_path, packs_root
from astrid.core.pack.transaction import GroupSnapshot, read_group
from astrid.pack_validation import point_owner_problem

RELATIONSHIP_VIEW_VERSION = 1

REQUIRES = "requires"
RECOMMENDS = "recommends"
EXTENDS = "extends"
CALLS = "calls"
USED_BY = "used_by"
DIRECTIONS = (REQUIRES, RECOMMENDS, EXTENDS, CALLS, USED_BY)

# Only these bundled owners are exempt from the direct-dependency rule, and only
# at their bundled roots (mirrors ``astrid.pack_validation.parse_staged_candidate``).
CORE_OWNERS = ("generation", "vibecomfy")

_OPERATION = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\Z")


@dataclass(frozen=True)
class PublicCall:
    """A declared public call. Identity is ``(host, entry, operation, version)``."""

    caller: str
    host: str
    entry: str
    operation: str
    version: int
    summary: str = ""

    @property
    def identity(self) -> tuple[str, str, str, int]:
        return (self.host, self.entry, self.operation, self.version)


def public_call(value: Mapping[str, Any]) -> PublicCall:
    """Validate one declared call record; the summary is display intent only."""
    if not isinstance(value, Mapping):
        raise ValueError("a public call must be a mapping")
    caller, host, entry = value.get("caller"), value.get("host"), value.get("entry")
    operation, version, summary = value.get("operation"), value.get("version"), value.get("summary", "")
    if not all(isinstance(item, str) and item for item in (caller, host, entry)):
        raise ValueError("a public call needs a caller, a host and an entry")
    if not isinstance(operation, str) or not _OPERATION.fullmatch(operation):
        raise ValueError("a public call needs a dotted machine-readable operation")
    if type(version) is not int or version < 1:
        raise ValueError("a public call needs a positive integer operation version")
    if not isinstance(summary, str):
        raise ValueError("a public call summary must be text")
    return PublicCall(caller, host, entry, operation, version, summary)


# The shared caller fixture frozen for PK-5, SM-2, RS1 and RT-3
# (plans/140-h3-reference-controls/inputs.md#references). The operation and its
# version identify the call; the summary is display intent and never identity.
SHARED_CALLER_FIXTURE = PublicCall(
    caller="retake",
    host="steerable_motion",
    entry="h3",
    operation="reference.strength",
    version=1,
    summary="Reference strength",
)
SHARED_CALLER_SCHEMA = {"type": "number", "minimum": 0, "maximum": 1, "default": 1}


def _manifest_facts(root: Path | None) -> Mapping[str, Any]:
    """Declared facts read from one pack manifest, without importing pack code."""
    if root is None:
        return {}
    try:
        path = pack_manifest_path(root)
        if path is None:
            return {}
        data = load_pack_manifest(path).to_dict()
    except Exception:  # noqa: BLE001 - descriptive only; the registry reports a bad manifest
        return {}
    agent = data.get("agent", {})
    return {
        "dependencies": data.get("dependencies", {}),
        "default_addons": data.get("default_addons", []),
        "normal_entrypoints": agent.get("normal_entrypoints", []) if isinstance(agent, Mapping) else [],
    }


def _pack_facts(pack_id: str, root: Path | None, entry: Mapping[str, Any] | None) -> dict[str, Any]:
    """Declared pack facts from the agent index, falling back to the pack manifest."""
    data: Mapping[str, Any] = entry if isinstance(entry, Mapping) else _manifest_facts(root)
    dependencies = data.get("dependencies", {})
    packs = dependencies.get("packs", ()) if isinstance(dependencies, Mapping) else ()
    addons = data.get("default_addons", ())
    entries = data.get("normal_entrypoints", ())
    return {
        "requires": sorted({str(item) for item in packs}) if isinstance(packs, (list, tuple)) else [],
        "recommends": sorted({str(item) for item in addons}) if isinstance(addons, (list, tuple)) else [],
        "public_entries": [str(item) for item in entries] if isinstance(entries, (list, tuple)) else [],
    }


def _extension_edges(registry: Any) -> list[dict[str, Any]]:
    """Every admitted contribution, plus the disabled ones the registry keeps as problems."""
    points = {point.id: point for point in registry.points()}
    edges: dict[str, dict[str, Any]] = {}
    for point_id in sorted(points):
        for contribution in registry.contributions(point_id, include_experimental=True):
            edges[contribution.id] = {
                "pack_id": contribution.pack,
                "point": contribution.point,
                "owner": points[contribution.point].owner,
                "key": contribution.key,
                "contribution": contribution.id,
                "state": contribution.status,
                "path": str(contribution.path),
                "point_path": _point_path(points[contribution.point]),
            }
    for problem in registry.problems():
        if not _is_disabled(problem) or problem.id in edges:
            continue
        pack, _, key = problem.id.partition(".")
        point = points.get(problem.point or "")
        edges[problem.id] = {
            "pack_id": pack,
            "point": problem.point,
            "owner": point.owner if point is not None else None,
            "key": key,
            "contribution": problem.id,
            "state": "disabled",
            "path": str(problem.path),
            "point_path": _point_path(point),
        }
    return [edges[contribution_id] for contribution_id in sorted(edges)]


def _is_disabled(problem: Any) -> bool:
    """``Disabled`` carries a path and neither an error nor a loser path."""
    return (hasattr(problem, "path") and not hasattr(problem, "error")
            and not hasattr(problem, "loser_path"))


def _is_shadowed(problem: Any) -> bool:
    """``Shadowed`` is the only problem that names the declaration it displaced."""
    return hasattr(problem, "loser_path")


def _point_path(point: Any) -> str | None:
    """The point manifest path, or ``None`` for a point the registry did not read from a file."""
    path = getattr(point, "path", None)
    return str(path) if path is not None else None


def _pack_roots(registry: Any, edges: Sequence[Mapping[str, Any]]) -> dict[str, Path]:
    roots: dict[str, Path] = {}
    for point in registry.points():
        if point.path is not None:
            roots.setdefault(point.owner, point.path.parents[2])
    for edge in edges:
        roots.setdefault(str(edge["pack_id"]), Path(str(edge["path"])).parents[2])
    return roots


def _core_point_paths(registry: Any) -> frozenset[Path]:
    """Bundled points of the two core owners, the only direct-dependency exemption."""
    bundled = packs_root().resolve()
    paths: set[Path] = set()
    for point in registry.points():
        if point.owner not in CORE_OWNERS or point.path is None:
            continue
        try:
            resolved = point.path.resolve()
        except OSError:
            continue
        if resolved.is_relative_to(bundled):
            paths.add(resolved)
    return frozenset(paths)


def _owner_problems(edges: Sequence[Mapping[str, Any]], declared: Mapping[str, Sequence[str]],
                    core_paths: frozenset[Path]) -> list[dict[str, Any]]:
    problems: list[dict[str, Any]] = []
    for edge in edges:
        owner = edge["owner"]
        if owner is None:
            continue
        point_path = edge.get("point_path")
        if point_path is not None:
            try:
                if Path(str(point_path)).resolve() in core_paths:
                    continue
            except OSError:
                pass
        path = Path(str(edge["path"]))
        problem = point_owner_problem(
            contribution_id=str(edge["contribution"]), point_id=str(edge["point"]), owner=str(owner),
            pack=str(edge["pack_id"]), declared_packs=declared.get(str(edge["pack_id"]), ()), path=path,
        )
        if problem is None:
            continue
        problems.append({"kind": "undeclared_owner", "id": problem.id, "point": problem.point,
                         "path": str(problem.path), "error": problem.error, "fix": problem.fix})
    return problems


def _repeated_key_problems(registry: Any,
                           winners: Mapping[str, tuple[str, str]]) -> list[dict[str, Any]]:
    """Report one contribution key reused across two points of the same pack.

    A filename key is part of the identity, so the registry keeps only one of
    the two declarations. Diagnose both paths and suggest a distinct name
    instead of silently hiding one contribution.
    """
    problems: list[dict[str, Any]] = []
    for problem in registry.problems():
        if not _is_shadowed(problem) or problem.winner != problem.id:
            continue
        held = winners.get(problem.id)
        if held is None or held[0] == problem.point:
            continue
        point, path = held
        key = problem.id.split(".", 1)[1] if "." in problem.id else problem.id
        problems.append({
            "kind": "repeated_key",
            "id": problem.id,
            "point": problem.point,
            "path": str(problem.loser_path),
            "error": (f"{problem.id} is declared for two points: {point} ({path}) and "
                      f"{problem.point} ({problem.loser_path})"),
            "fix": f"rename one contribution file; for example {point.split('.')[0]}_{key}",
        })
    return problems


def _problem_record(problem: Any) -> dict[str, Any]:
    """Project one registry problem.

    ``astrid.core.pack`` must not import ``astrid.core.extensions`` (the
    cross-package import-cycle gate), so the three problem shapes are recognised
    by their fields rather than by class.
    """
    identifier = str(getattr(problem, "id", ""))
    point = getattr(problem, "point", None)
    if _is_shadowed(problem):
        winner = getattr(problem, "winner", "")
        return {"kind": "shadowed", "id": identifier, "point": point,
                "path": str(problem.loser_path),
                "error": f"{identifier} is shadowed by {winner}",
                "fix": "remove the shadowed declaration or give it a distinct id",
                "winner": winner, "scope": getattr(problem, "loser_scope", "")}
    if hasattr(problem, "error"):
        return {"kind": "quarantined", "id": identifier, "point": point,
                "path": str(getattr(problem, "path", "")), "error": problem.error,
                "fix": getattr(problem, "fix", "")}
    if _is_disabled(problem):
        return {"kind": "disabled", "id": identifier, "point": point,
                "path": str(problem.path), "error": f"{identifier} is disabled",
                "fix": f"remove {identifier!r} from [extensions] disable in .astrid/config.toml"}
    return {"kind": "unknown", "id": identifier, "point": point, "path": "",
            "error": str(problem), "fix": ""}


def _edge_row(edge: Mapping[str, Any]) -> dict[str, Any]:
    return {"pack_id": edge["pack_id"], "point": edge["point"], "owner": edge["owner"],
            "contribution": edge["contribution"], "key": edge["key"], "state": edge["state"]}


def _call_row(record: PublicCall) -> dict[str, Any]:
    return {"host": record.host, "entry": record.entry, "operation": record.operation,
            "version": record.version, "summary": record.summary}


def _receipt(value: Mapping[str, Any]) -> dict[str, Any]:
    call = public_call(value)
    receipt = value.get("receipt")
    if not isinstance(receipt, Mapping) or not receipt:
        raise ValueError("actual use needs a non-empty receipt")
    return {"pack_id": call.caller, "host": call.host, "entry": call.entry,
            "operation": call.operation, "version": call.version, "receipt": dict(receipt)}


def build_relationship_view(
    *,
    registry: Any,
    packs_root: str | Path | None = None,
    group: GroupSnapshot | None = None,
    index: Mapping[str, Any] | None = None,
    calls: Sequence[Mapping[str, Any] | PublicCall] = (),
    receipts: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Project one read-only relationship view.

    ``registry`` is required: the caller loads it (``ExtensionRegistry().load()``)
    so this package keeps no import edge into ``astrid.core.extensions``.
    ``group``/``packs_root`` supply the admitted collection and ``index``
    defaults to the live agent index. ``calls`` are declared public calls and
    ``receipts`` are execution receipts; neither is inferred from the other.
    """
    if group is None and packs_root is not None:
        group = read_group(packs_root)
    if index is None:
        index = build_agent_index()
    index_packs = {str(row["pack_id"]): row for row in index.get("packs", ())
                   if isinstance(row, Mapping) and "pack_id" in row}

    installed = dict(group.paths) if group is not None else {}
    pins = dict(group.pins) if group is not None else {}
    edges = _extension_edges(registry)
    roots = _pack_roots(registry, edges)
    core_paths = _core_point_paths(registry)

    facts = {
        pack_id: _pack_facts(pack_id, roots.get(pack_id), index_packs.get(pack_id))
        for pack_id in {*index_packs, *roots, *(edge["pack_id"] for edge in edges),
                        *(edge["owner"] for edge in edges if edge["owner"] is not None)}
    }
    declared = {pack_id: tuple(row["requires"]) for pack_id, row in facts.items()}

    calls_by_caller: dict[str, list[PublicCall]] = {}
    for value in calls:
        record = value if isinstance(value, PublicCall) else public_call(value)
        calls_by_caller.setdefault(record.caller, []).append(record)
    used_by: dict[str, list[dict[str, Any]]] = {}
    for value in receipts:
        record = _receipt(value)
        used_by.setdefault(record["host"], []).append(record)

    rows: list[dict[str, Any]] = []
    for pack_id in sorted(facts):
        row = facts[pack_id]
        pin = pins.get(pack_id, {})
        rows.append({
            "pack_id": pack_id,
            "installed": pack_id in installed,
            "origin": pin.get("origin"),
            "source": pin.get("source"),
            "commit": pin.get("commit"),
            "digest": pin.get("digest"),
            "public_entries": [{"id": entry, "active": pack_id in installed}
                               for entry in row["public_entries"]],
            "requires": list(row["requires"]),
            "required_by": sorted(other for other, deps in declared.items() if pack_id in deps),
            "recommends": list(row["recommends"]),
            "recommended_by": sorted(other for other, other_row in facts.items()
                                     if pack_id in other_row["recommends"]),
            "extends": [_edge_row(edge) for edge in edges if edge["pack_id"] == pack_id],
            "extended_by": [_edge_row(edge) for edge in edges if edge["owner"] == pack_id],
            "calls": [_call_row(record) for record in calls_by_caller.get(pack_id, ())],
            "used_by": sorted(used_by.get(pack_id, ()),
                              key=lambda item: (item["pack_id"], item["entry"],
                                                item["operation"], item["version"])),
        })

    winners = {edge["contribution"]: (edge["point"], edge["path"]) for edge in edges}
    problems = [_problem_record(problem) for problem in registry.problems()]
    problems.extend(_owner_problems(edges, declared, core_paths))
    problems.extend(_repeated_key_problems(registry, winners))
    problems.sort(key=lambda item: (item["kind"], item["id"], item["path"]))

    return {
        "version": RELATIONSHIP_VIEW_VERSION,
        "revision": group.revision if group is not None else 0,
        "transaction_id": group.transaction_id if group is not None else None,
        "packs": rows,
        "problems": problems,
    }


__all__ = [
    "CALLS",
    "DIRECTIONS",
    "EXTENDS",
    "PublicCall",
    "RECOMMENDS",
    "RELATIONSHIP_VIEW_VERSION",
    "REQUIRES",
    "SHARED_CALLER_FIXTURE",
    "SHARED_CALLER_SCHEMA",
    "USED_BY",
    "build_relationship_view",
    "public_call",
]
