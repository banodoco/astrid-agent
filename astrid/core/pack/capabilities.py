"""PK-5 — describe a host's public entries and preflight one optional feature.

Two surfaces, kept apart on purpose (``plans/142-pack-relationships/plan.md``):

* :func:`describe_public_entries` is a static listing. It reads declared
  metadata only — the pack manifest, the extension registry's admitted points
  and contributions, and the workflow entry projection — and never imports a
  contribution or a host hook. Listing a pack can neither run a provider nor
  spend.
* :func:`preflight` is the one explicit call that asks the authorized host
  about an actual request. It resolves the host entry named by the query, runs
  only that host's declared ``preflight`` hook with the shot context, and
  submits no job. Provider contributions are never run here; they are only
  listed as compatible choices.
* :func:`recheck_selection` revalidates one preview or saved selection at
  submit time: the host, the entry, the selected owner, the contribution and
  the revision must all still match. A stale or withdrawn selection is refused
  with a remedy; it is never silently changed, dropped or substituted.

The host owns the domain decision — whether the operation applies to this shot
and which implementations it admits. Astrid owns discovery, version checks,
consent and diagnostics, so nothing here grants a permission or creates a job.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrid.core.pack.agent_index import build_agent_index
from astrid.core.pack.loader import load_pack_manifest, pack_manifest_path, packs_root
from astrid.pack_validation import point_owner_problem

CAPABILITY_CONTRACT_VERSION = 1

# Answer statuses. ``OK`` and ``CHOOSE`` are the usable ones: one compatible
# choice, or several the caller must pick between. ``NONE`` leaves stock
# generation usable without the effect. The rest are refusals.
OK = "ok"
CHOOSE = "choose"
NONE = "none"
NOT_APPLICABLE = "not_applicable"
UNAVAILABLE = "unavailable"
INCOMPATIBLE = "incompatible"
CONFLICT = "conflict"

# Only these bundled owners are exempt from the direct-dependency rule, and only
# at their bundled roots (mirrors ``astrid.core.pack.relationships``).
CORE_OWNERS = ("generation", "vibecomfy")

_OPERATION = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*\Z")
_COMPONENT = re.compile(r"[a-z][a-z0-9_]*\Z")
_QUERY_FIELDS = ("host", "entry", "operation", "version", "shot_occurrence",
                 "input_id", "component", "expected_revision")
_CONTRACT_FIELDS = ("operation", "version", "components", "summary", "schema")
_VERDICT_FIELDS = ("applicable", "components", "limits", "reason", "fix")


@dataclass(frozen=True)
class OperationContract:
    """One declared ``operation`` at one ``version``.

    ``components`` narrows where the operation applies (empty = anywhere the
    host says). ``schema`` describes the value the caller may set. A
    declaration is descriptive: it grants no permission and creates no install
    edge.
    """

    operation: str
    version: int
    components: tuple[str, ...] = ()
    summary: str = ""
    schema: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {"operation": self.operation, "version": self.version}
        if self.components:
            row["components"] = list(self.components)
        if self.summary:
            row["summary"] = self.summary
        if self.schema is not None:
            row["schema"] = dict(self.schema)
        return row


@dataclass(frozen=True)
class CapabilityQuery:
    """One scoped question: a public host entry, an operation and a version."""

    host: str
    entry: str
    operation: str
    version: int
    shot_occurrence: str = ""
    input_id: str = ""
    component: str = ""
    expected_revision: str = ""

    @property
    def identity(self) -> tuple[str, str, str, int]:
        return (self.host, self.entry, self.operation, self.version)

    def to_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in _QUERY_FIELDS}


def parse_query(value: Mapping[str, Any]) -> CapabilityQuery:
    """Validate one capability query. Unknown fields are refused, not ignored."""
    if not isinstance(value, Mapping):
        raise ValueError("a capability query must be a mapping")
    extra = sorted(set(value) - set(_QUERY_FIELDS))
    if extra:
        raise ValueError(f"a capability query has unknown field {extra[0]!r}")
    host, entry = value.get("host"), value.get("entry")
    operation, version = value.get("operation"), value.get("version")
    if not isinstance(host, str) or not host:
        raise ValueError("a capability query needs a host pack id")
    if not isinstance(entry, str) or not entry:
        raise ValueError("a capability query needs a public entry id")
    if not isinstance(operation, str) or not _OPERATION.fullmatch(operation):
        raise ValueError("a capability query needs a dotted machine-readable operation")
    if type(version) is not int or version < 1:
        raise ValueError("a capability query needs a positive integer operation version")
    text: dict[str, str] = {}
    for name in ("shot_occurrence", "input_id", "component", "expected_revision"):
        raw = value.get(name, "")
        if not isinstance(raw, str):
            raise ValueError(f"a capability query {name} must be text")
        text[name] = raw
    if text["component"] and not _COMPONENT.fullmatch(text["component"]):
        raise ValueError("a capability query component must be a lowercase word")
    return CapabilityQuery(host, entry, operation, version, **text)


def operation_contracts(value: Any, *, where: str) -> tuple[OperationContract, ...]:
    """Validate one declared ``operations`` list. Descriptive metadata only."""
    if value is None:
        return ()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or not value:
        raise ValueError(f"{where}: operations must be a non-empty list")
    out: list[OperationContract] = []
    seen: set[tuple[str, int]] = set()
    for index, raw in enumerate(value):
        if not isinstance(raw, Mapping):
            raise ValueError(f"{where}: operations[{index}] must be a mapping")
        extra = sorted(set(raw) - set(_CONTRACT_FIELDS))
        if extra:
            raise ValueError(f"{where}: operations[{index}] has unknown field {extra[0]!r}")
        operation, version = raw.get("operation"), raw.get("version")
        if not isinstance(operation, str) or not _OPERATION.fullmatch(operation):
            raise ValueError(f"{where}: operations[{index}] needs a dotted machine-readable operation")
        if type(version) is not int or version < 1:
            raise ValueError(f"{where}: operations[{index}] needs a positive integer version")
        components = raw.get("components", ())
        if not isinstance(components, Sequence) or isinstance(components, (str, bytes)):
            raise ValueError(f"{where}: operations[{index}].components must be a list")
        for component in components:
            if not isinstance(component, str) or not _COMPONENT.fullmatch(component):
                raise ValueError(f"{where}: operations[{index}].components has an invalid component")
        summary = raw.get("summary", "")
        if not isinstance(summary, str):
            raise ValueError(f"{where}: operations[{index}].summary must be text")
        schema = raw.get("schema")
        if schema is not None and not isinstance(schema, Mapping):
            raise ValueError(f"{where}: operations[{index}].schema must be a mapping")
        if (operation, version) in seen:
            raise ValueError(f"{where}: operations[{index}] repeats {operation} v{version}")
        seen.add((operation, version))
        out.append(OperationContract(operation, version, tuple(components), summary,
                                     None if schema is None else dict(schema)))
    return tuple(out)


# ------------------------------------------------------------------ declared facts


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
        "normal_entrypoints": agent.get("normal_entrypoints", []) if isinstance(agent, Mapping) else [],
        "public_operations": agent.get("public_operations") if isinstance(agent, Mapping) else None,
    }


def _declared_packs(pack_id: str, root: Path | None, entry: Mapping[str, Any] | None) -> tuple[str, ...]:
    data: Mapping[str, Any] = entry if isinstance(entry, Mapping) else _manifest_facts(root)
    dependencies = data.get("dependencies", {})
    packs = dependencies.get("packs", ()) if isinstance(dependencies, Mapping) else ()
    return tuple(str(item) for item in packs) if isinstance(packs, (list, tuple)) else ()


def _declared_entrypoints(pack_id: str, root: Path | None, entry: Mapping[str, Any] | None) -> tuple[str, ...]:
    data: Mapping[str, Any] = entry if isinstance(entry, Mapping) else _manifest_facts(root)
    rows = data.get("normal_entrypoints", ())
    return tuple(str(item) for item in rows) if isinstance(rows, (list, tuple)) else ()


def _pack_roots(registry: Any) -> dict[str, Path]:
    """Every admitted pack id and the root its manifests live under."""
    roots: dict[str, Path] = {}
    for point in registry.points():
        if point.path is not None:
            roots.setdefault(point.owner, point.path.parents[2])
    for point_id in sorted(point.id for point in registry.points()):
        for contribution in registry.contributions(point_id, include_experimental=True):
            roots.setdefault(contribution.pack, contribution.path.parents[2])
    return roots


def _entries_for(entries: Sequence[Mapping[str, Any]], pack_id: str,
                 roots: Mapping[str, Path]) -> list[dict[str, Any]]:
    """The workflow entry rows owned by one pack, matched by pack root then by contribution id."""
    resolved = {identifier: path.resolve() for identifier, path in roots.items()}
    out: list[dict[str, Any]] = []
    for row in entries or ():
        if not isinstance(row, Mapping):
            continue
        root = row.get("pack_root")
        owner = None
        if isinstance(root, str) and root:
            try:
                target = Path(root).resolve()
            except OSError:
                target = None
            owner = next((identifier for identifier, path in resolved.items() if path == target), None)
        if owner is None:
            owner = str(row.get("contribution", "")).split(".", 1)[0] or None
        if owner == pack_id:
            out.append(dict(row))
    return out


def _entry_contribution(entry: Mapping[str, Any], registry: Any) -> Any:
    """The admitted contribution that publishes one entry row, or ``None``."""
    identifier = entry.get("contribution")
    if not isinstance(identifier, str) or not identifier:
        return None
    pack_root = entry.get("pack_root")
    target = None
    if isinstance(pack_root, str) and pack_root:
        try:
            target = Path(pack_root).resolve()
        except OSError:
            target = None
    for point in registry.points():
        for contribution in registry.contributions(point.id, include_experimental=True):
            if contribution.id != identifier:
                continue
            if target is not None and contribution.path.parents[2].resolve() != target:
                continue
            return contribution
    return None


def _bundled_core_point(point: Any) -> bool:
    """True for a bundled point of the two core owners, the only exemption."""
    if point.owner not in CORE_OWNERS or point.path is None:
        return False
    try:
        return point.path.resolve().is_relative_to(packs_root().resolve())
    except OSError:
        return False


def _manifest_operations(path: Any, *, where: str) -> tuple[OperationContract, ...]:
    """Best-effort declared operations of a manifest the registry did not admit."""
    try:
        import yaml

        data = yaml.safe_load(Path(str(path)).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - an unreadable manifest is already reported by the registry
        return ()
    if not isinstance(data, Mapping):
        return ()
    try:
        return operation_contracts(data.get("operations"), where=where)
    except ValueError:
        return ()


def _remedy(reason: str, fix: str) -> dict[str, str]:
    return {"reason": reason, "fix": fix}


def _declared_operations(fields: Mapping[str, Any], *, where: str) -> tuple[OperationContract, ...]:
    return operation_contracts(fields.get("operations"), where=where)


def _entry_operations(entry: Mapping[str, Any], pack_id: str, registry: Any) -> tuple[OperationContract, ...]:
    """Project a host's public contracts only onto its admitted, matching entry."""
    where = f"entry {entry.get('id')!r}"
    if "operations" in entry:
        return _declared_operations(entry, where=where)
    # Strict workflow schemas do not accept entry.operations. A host may
    # instead publish the contract once, in its own agent.public_operations.
    owner = _entry_contribution(entry, registry)
    if owner is None or owner.pack != pack_id:
        return ()
    listed = owner.fields.get("entries", ())
    if not any(isinstance(row, Mapping) and row.get("id") == entry.get("id") for row in listed):
        return ()
    declared = _manifest_facts(owner.path.parents[2]).get("public_operations")
    if declared is None:
        return ()
    if not isinstance(declared, list):
        raise ValueError(f"{where}: agent.public_operations must be a list")
    contracts = []
    for row in declared:
        if not isinstance(row, Mapping) or not isinstance(row.get("entry"), str):
            raise ValueError(f"{where}: each agent.public_operations item needs an entry")
        if row["entry"] == entry.get("id"):
            # The host owns the default. Keep unknown fields for normal validation.
            contracts.append({k: v for k, v in row.items() if k not in ("entry", "default")})
    return operation_contracts(contracts or None, where=where)


# ------------------------------------------------------------------ static listing


def describe_public_entries(
    *,
    pack_id: str,
    registry: Any,
    index: Mapping[str, Any] | None = None,
    entries: Sequence[Mapping[str, Any]] | None = None,
    group: Any = None,
) -> dict[str, Any]:
    """Describe one pack's public entries, operations and extension points.

    Reads declared metadata only. ``entries`` defaults to the EX-9 workflow
    projection; pass rows explicitly to stage a fixture. Nothing here resolves
    a hook or imports a contribution.
    """
    if index is None:
        index = build_agent_index()
    if entries is None:
        entries = _workflow_entries()
    index_packs = {str(row["pack_id"]): row for row in (index or {}).get("packs", ())
                   if isinstance(row, Mapping) and "pack_id" in row}
    roots = _pack_roots(registry)
    installed = set(group.paths) if group is not None else set()

    rows: list[dict[str, Any]] = []
    operations: list[dict[str, Any]] = []
    for entry in _entries_for(entries, pack_id, roots):
        try:
            contracts = _entry_operations(entry, pack_id, registry)
        except ValueError as exc:
            contracts = ()
            rows.append({"id": str(entry.get("id", "")), "kind": entry.get("kind"),
                         "modes": [], "active": False, "source": entry.get("source"),
                         "operations": [], "inputs": [], "error": str(exc)})
            continue
        declared = [contract.to_dict() for contract in contracts]
        rows.append({
            "id": str(entry.get("id", "")),
            "kind": entry.get("kind"),
            "modes": [str(mode) for mode in entry.get("modes", ()) or ()],
            "active": pack_id in installed,
            "source": entry.get("source"),
            "operations": declared,
            "inputs": [dict(item) for item in entry.get("inputs", ()) or ()
                       if isinstance(item, Mapping)],
        })
        operations.extend({**contract.to_dict(), "entry": str(entry.get("id", ""))}
                          for contract in contracts)

    contributions: list[dict[str, Any]] = []
    problems: list[dict[str, Any]] = []
    for point in registry.points():
        if point.owner != pack_id:
            continue
        for contribution in registry.contributions(point.id, include_experimental=True):
            try:
                declared = [contract.to_dict()
                            for contract in _declared_operations(contribution.fields,
                                                                 where=contribution.id)]
            except ValueError as exc:
                declared = []
                problems.append({"kind": "declaration", "id": contribution.id, "point": point.id,
                                 "path": str(contribution.path), "error": str(exc), "fix": ""})
            contributions.append({
                "id": contribution.id, "point": point.id, "owner": point.owner,
                "pack": contribution.pack, "api": contribution.api,
                "status": contribution.status, "digest": contribution.digest,
                "summary": contribution.summary, "operations": declared,
                "path": str(contribution.path),
            })
    for problem in registry.problems():
        if getattr(problem, "point", None) not in {point.id for point in registry.points()
                                                   if point.owner == pack_id}:
            continue
        problems.append(_problem_row(problem))

    root = roots.get(pack_id)
    return {
        "contract_version": CAPABILITY_CONTRACT_VERSION,
        "pack_id": pack_id,
        "installed": pack_id in installed,
        "public_entrypoints": list(_declared_entrypoints(pack_id, root, index_packs.get(pack_id))),
        "entries": sorted(rows, key=lambda row: row["id"]),
        "operations": sorted(operations, key=lambda row: (row["entry"], row["operation"], row["version"])),
        "contributions": sorted(contributions, key=lambda row: row["id"]),
        "problems": sorted(problems, key=lambda row: (row["kind"], row["id"], row["path"])),
    }


def _problem_row(problem: Any) -> dict[str, Any]:
    identifier = str(getattr(problem, "id", ""))
    return {
        "kind": "disabled" if _is_disabled(problem) else "quarantined",
        "id": identifier,
        "point": getattr(problem, "point", None),
        "path": str(getattr(problem, "path", "")),
        "error": getattr(problem, "error", str(problem)),
        "fix": getattr(problem, "fix", ""),
    }


def _is_disabled(problem: Any) -> bool:
    """``Disabled`` carries a path and neither an error nor a loser path."""
    return (hasattr(problem, "path") and not hasattr(problem, "error")
            and not hasattr(problem, "loser_path"))


def _problem_reason_fix(problem: Any) -> tuple[str, str]:
    """One remedy for a contribution the registry did not admit."""
    identifier = str(getattr(problem, "id", ""))
    if _is_disabled(problem):
        return (f"{identifier} is disabled",
                f"remove {identifier!r} from [extensions] disable in .astrid/config.toml")
    return (getattr(problem, "error", f"{identifier} is not admitted"),
            getattr(problem, "fix", "") or f"fix {identifier} before selecting it")


def _workflow_entries() -> list[dict[str, Any]]:
    """EX-9's static workflow-entry projection, imported lazily."""
    from astrid.core.generation.entries import contributed_entries

    return list(contributed_entries())


# ------------------------------------------------------------------ preflight


def preflight(
    query: Mapping[str, Any] | CapabilityQuery,
    *,
    registry: Any,
    index: Mapping[str, Any] | None = None,
    entries: Sequence[Mapping[str, Any]] | None = None,
    group: Any = None,
    shot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Ask the authorized host whether one optional operation applies to this shot.

    Runs only the host entry named by the query, and only its declared
    ``preflight`` hook. Provider contributions are listed, never run; no job is
    created and nothing is spent.
    """
    parsed = query if isinstance(query, CapabilityQuery) else parse_query(query)
    if index is None:
        index = build_agent_index()
    if entries is None:
        entries = _workflow_entries()
    index_packs = {str(row["pack_id"]): row for row in (index or {}).get("packs", ())
                   if isinstance(row, Mapping) and "pack_id" in row}
    roots = _pack_roots(registry)
    installed = set(group.paths) if group is not None else set()
    points = [point for point in registry.points() if point.owner == parsed.host]

    answer: dict[str, Any] = {
        "contract_version": CAPABILITY_CONTRACT_VERSION,
        "status": UNAVAILABLE,
        "host": parsed.host,
        "entry": parsed.entry,
        "operation": parsed.operation,
        "version": parsed.version,
        "installed": parsed.host in installed,
        "applicability": {"applicable": False, "source": "none", "components": [], "limits": []},
        "choices": [],
        "limitations": [],
        "remedies": [],
        "schema": None,
        "selection_revision": "",
        "shot": dict(shot) if shot is not None else None,
    }

    known = sorted({*index_packs, *roots})
    if parsed.host not in index_packs and not roots.get(parsed.host):
        return _refuse(answer, UNAVAILABLE,
                       f"no admitted pack {parsed.host!r}",
                       f"ask for one of: {', '.join(known) or 'no admitted pack'}")

    rows = _entries_for(entries, parsed.host, roots)
    matched = [row for row in rows if str(row.get("id", "")) == parsed.entry]
    if not matched:
        declared = ", ".join(sorted(str(row.get("id", "")) for row in rows)) or "none"
        return _refuse(answer, UNAVAILABLE,
                       f"{parsed.host} declares no public entry {parsed.entry!r}",
                       f"ask for one of: {declared}")

    if len(matched) != 1:
        return _refuse(answer, UNAVAILABLE, f"{parsed.host}.{parsed.entry} is ambiguous",
                       "restore a single admitted host entry and preview again")
    entry = matched[0]
    host = _entry_contribution(entry, registry)
    if (host is None or host.pack != parsed.host or host.status == "experimental" or
            not any(isinstance(row, Mapping) and row.get("id") == parsed.entry
                    for row in host.fields.get("entries", ()))):
        return _refuse(answer, UNAVAILABLE, f"{parsed.host}.{parsed.entry} is not an admitted contribution",
                       "restore the host entry and preview again")
    try:
        host = registry._require_current(host)
    except Exception as exc:  # noqa: BLE001 - a changed contribution is a refusal
        return _refuse(answer, UNAVAILABLE, str(exc), "reload the host entry and preview again")
    answer["host_entry"] = {"contribution": host.id, "point": host.point, "api": host.api,
                            "digest": host.digest, "version": host.version, "scope": host.scope}
    try:
        contracts = _entry_operations(entry, parsed.host, registry)
    except ValueError as exc:
        return _refuse(answer, UNAVAILABLE, str(exc),
                       f"fix the operations declared by {parsed.host}.{parsed.entry}")

    matching = [contract for contract in contracts if contract.operation == parsed.operation]
    if not matching:
        declared = ", ".join(sorted({contract.operation for contract in contracts})) or "none"
        return _refuse(answer, UNAVAILABLE,
                       f"{parsed.host}.{parsed.entry} does not expose {parsed.operation!r}",
                       f"ask for one of: {declared}")
    contract = next((item for item in matching if item.version == parsed.version), None)
    if contract is None:
        declared = ", ".join(f"v{item.version}" for item in sorted(matching, key=lambda i: i.version))
        return _refuse(answer, INCOMPATIBLE,
                       f"{parsed.host}.{parsed.entry} exposes {parsed.operation} at {declared}, "
                       f"not v{parsed.version}",
                       f"ask for {parsed.operation} at one of: {declared}")

    answer["schema"] = None if contract.schema is None else dict(contract.schema)
    answer["applicability"] = {"applicable": True, "source": "declared",
                               "components": list(contract.components), "limits": []}
    if contract.components and parsed.component and parsed.component not in contract.components:
        answer["applicability"]["applicable"] = False
        return _refuse(answer, NOT_APPLICABLE,
                       f"{parsed.operation} v{parsed.version} does not apply to "
                       f"{parsed.component!r} on {parsed.host}.{parsed.entry}",
                       f"use a component it covers: {', '.join(contract.components)}")

    refusal = _shot_problem(parsed, shot)
    if refusal is not None:
        answer["applicability"]["applicable"] = False
        return _refuse(answer, *refusal)

    verdict, verdict_problem = _run_host(parsed, entry, registry, shot)
    if verdict_problem is not None:
        # The host was asked and could not answer: nothing determined applicability.
        answer["applicability"] = {"applicable": False, "source": "none",
                                   "components": [], "limits": []}
        return _refuse(answer, UNAVAILABLE, verdict_problem["reason"], verdict_problem["fix"])
    if verdict is not None:
        answer["applicability"]["source"] = "host"
        answer["applicability"]["limits"] = list(verdict.get("limits", ()))
        if verdict.get("components"):
            answer["applicability"]["components"] = list(verdict["components"])
        if not verdict["applicable"]:
            answer["applicability"]["applicable"] = False
            return _refuse(answer, NOT_APPLICABLE,
                           verdict.get("reason") or f"{parsed.host}.{parsed.entry} refuses this request",
                           verdict.get("fix") or "adjust the shot or ask the host for its supported inputs")

    component = parsed.component
    if not component and parsed.input_id and shot is not None:
        component = next((item.get("component", "") for item in shot.get("inputs", ())
                          if isinstance(item, Mapping) and item.get("input_id") == parsed.input_id), "")
    supported = answer["applicability"]["components"]
    if component and supported and component not in supported:
        answer["applicability"]["applicable"] = False
        return _refuse(answer, NOT_APPLICABLE, f"the host does not support {component!r}",
                       "choose a component covered by this host")
    choices, limitations = _provider_rows(parsed, points, registry, index_packs, roots, component=component)
    answer["choices"] = choices
    answer["limitations"].extend(limitations)
    answer["status"] = NONE if not choices else (OK if len(choices) == 1 else CHOOSE)
    if not choices:
        answer["remedies"].append(_remedy(
            f"no admitted provider implements {parsed.operation} v{parsed.version}",
            "generate without the effect: stock generation stays usable, and a provider can be "
            "installed and selected later"))
    answer["selection_revision"] = _selection_revision(
        parsed, choices, group, host=host, contract=contract, component=component)
    return answer


def _shot_problem(parsed: CapabilityQuery, shot: Mapping[str, Any] | None) -> tuple[str, str, str] | None:
    """Applicability to the supplied shot context, before the host is asked."""
    if shot is None:
        return None
    if not isinstance(shot, Mapping):
        raise ValueError("a shot context must be a mapping")
    occurrence = shot.get("occurrence", "")
    if parsed.shot_occurrence and occurrence and str(occurrence) != parsed.shot_occurrence:
        return (UNAVAILABLE,
                f"the shot context is {occurrence!r}, not {parsed.shot_occurrence!r}",
                "re-read the shot before asking about it")
    revision = str(shot.get("revision", ""))
    if parsed.expected_revision and revision and revision != parsed.expected_revision:
        return (CONFLICT,
                f"the shot is at revision {revision}, not {parsed.expected_revision}",
                "re-read the shot and preview the operation again")
    if parsed.input_id:
        inputs = [item for item in shot.get("inputs", ()) or () if isinstance(item, Mapping)]
        found = next((item for item in inputs if str(item.get("input_id", "")) == parsed.input_id), None)
        if found is None:
            return (NOT_APPLICABLE,
                    f"the shot has no input {parsed.input_id!r}",
                    "name an input the shot carries, or add it before asking")
        if parsed.component and str(found.get("component", "")) != parsed.component:
            return (NOT_APPLICABLE,
                    f"input {parsed.input_id!r} is {found.get('component')!r}, not {parsed.component!r}",
                    "ask about the component the shot actually carries")
    return None


def _run_host(parsed: CapabilityQuery, entry: Mapping[str, Any], registry: Any,
              shot: Mapping[str, Any] | None) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
    """Run only the authorized host entry's own declared preflight hook."""
    reference = entry.get("preflight")
    if reference is None:
        return None, None
    where = f"{parsed.host}.{parsed.entry}"
    if not isinstance(reference, str) or not reference.strip():
        return None, _remedy(f"{where} declares an unusable preflight reference",
                             f"write preflight: hooks.py:fn in {where}'s manifest")
    contribution = _entry_contribution(entry, registry)
    if contribution is None:
        return None, _remedy(f"{where} is not an admitted contribution",
                             f"install the pack that publishes {where} before preflighting it")
    try:
        # EX-9's rule: re-admit the exact contribution revision before running its code.
        contribution = registry._require_current(contribution)
    except Exception as exc:  # noqa: BLE001 - a withdrawn or changed host is a remedy
        return None, _remedy(
            f"{where} is no longer the admitted contribution: {exc}",
            getattr(exc, "fix", "") or f"re-resolve {where} before preflighting it")
    try:
        from astrid.core.extensions.refs import parse_ref
        from astrid.core.extensions.registry import _import_ref

        ref = parse_ref(reference, base_dir=contribution.path.parent,
                        pack_root=Path(str(entry.get("pack_root") or contribution.path.parents[2])),
                        allow_module=False)
        hook = _import_ref(ref)
    except Exception as exc:  # noqa: BLE001 - a broken host hook is a remedy, not a traceback
        return None, _remedy(f"{where} could not load its preflight hook: {exc}",
                             f"fix preflight: {reference} in {where}'s manifest")
    if not callable(hook):
        return None, _remedy(f"{where} preflight {reference!r} is not callable",
                             f"point preflight at a function in {reference}")
    try:
        value = hook(query=parsed.to_dict(), shot=None if shot is None else dict(shot))
    except Exception as exc:  # noqa: BLE001 - the host's own refusal is reported as a remedy
        return None, _remedy(f"{where} preflight refused: {exc}",
                             f"fix the request or the host's preflight in {reference}")
    try:
        return _host_verdict(value, where=where), None
    except ValueError as exc:
        return None, _remedy(str(exc), f"return applicable, components, limits, reason and fix from {reference}")


def _host_verdict(value: Any, *, where: str) -> dict[str, Any]:
    """Validate the host's own domain answer. Unknown fields are refused."""
    if not isinstance(value, Mapping):
        raise ValueError(f"{where} preflight must return a mapping")
    extra = sorted(set(value) - set(_VERDICT_FIELDS))
    if extra:
        raise ValueError(f"{where} preflight has unknown field {extra[0]!r}")
    applicable = value.get("applicable")
    if type(applicable) is not bool:
        raise ValueError(f"{where} preflight needs a boolean applicable")
    components = value.get("components", ())
    if not isinstance(components, Sequence) or isinstance(components, (str, bytes)):
        raise ValueError(f"{where} preflight components must be a list")
    limits = value.get("limits", ())
    if not isinstance(limits, Sequence) or isinstance(limits, (str, bytes)):
        raise ValueError(f"{where} preflight limits must be a list")
    out: dict[str, Any] = {"applicable": applicable,
                           "components": [str(item) for item in components],
                           "limits": [str(item) for item in limits]}
    for name in ("reason", "fix"):
        raw = value.get(name, "")
        if not isinstance(raw, str):
            raise ValueError(f"{where} preflight {name} must be text")
        out[name] = raw
    return out


def _provider_rows(parsed: CapabilityQuery, points: Sequence[Any], registry: Any,
                   index_packs: Mapping[str, Any], roots: Mapping[str, Path], *, component: str,
                   ) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Admitted contributions under the host's points that implement the operation."""
    choices: list[dict[str, Any]] = []
    limitations: list[dict[str, str]] = []
    for point in points:
        for contribution in registry.contributions(point.id, include_experimental=True):
            try:
                contracts = _declared_operations(contribution.fields, where=contribution.id)
            except ValueError as exc:
                limitations.append(_remedy(str(exc), f"fix the operations declared by {contribution.id}"))
                continue
            matching = [item for item in contracts if item.operation == parsed.operation]
            if not matching:
                continue
            owner_problem = None
            if not _bundled_core_point(point):
                owner_problem = point_owner_problem(
                    contribution_id=contribution.id, point_id=point.id, owner=point.owner,
                    pack=contribution.pack,
                    declared_packs=_declared_packs(contribution.pack, roots.get(contribution.pack),
                                                   index_packs.get(contribution.pack)),
                    path=contribution.path)
            if owner_problem is not None:
                limitations.append(_remedy(owner_problem.error, owner_problem.fix))
                continue
            compatible = [item for item in matching if item.version == parsed.version]
            if not compatible:
                declared = ", ".join(f"v{item.version}" for item in sorted(matching, key=lambda i: i.version))
                limitations.append(_remedy(
                    f"{contribution.id} implements {parsed.operation} at {declared}, not v{parsed.version}",
                    f"ask for a version {contribution.id} declares, or update {contribution.id}"))
                continue
            if component and not any(not item.components or component in item.components for item in compatible):
                limitations.append(_remedy(
                    f"{contribution.id} does not cover {component!r}",
                    "select a provider that covers this component or reset the effect"))
                continue
            choices.append({
                "provider": contribution.id,
                "point_version": point.version,
                "scope": contribution.scope,
                "version": contribution.version,
                "owner": point.owner,
                "point": point.id,
                "pack": contribution.pack,
                "api": contribution.api,
                "status": contribution.status,
                "digest": contribution.digest,
                "summary": contribution.summary,
                "components": sorted({component for item in compatible for component in item.components}),
            })
    for problem in registry.problems():
        if getattr(problem, "point", None) not in {point.id for point in points}:
            continue
        declared = _manifest_operations(getattr(problem, "path", ""), where=str(getattr(problem, "id", "")))
        if not any(item.operation == parsed.operation and item.version == parsed.version
                   for item in declared):
            continue
        limitations.append(_remedy(*_problem_reason_fix(problem)))
    choices.sort(key=lambda row: row["provider"])
    return choices, limitations


def _selection_revision(parsed: CapabilityQuery, choices: Sequence[Mapping[str, Any]], group: Any, *,
                        host: Any, contract: OperationContract, component: str) -> str:
    """A content-derived revision for one preview; a later inventory yields another."""
    payload = {
        "contract_version": CAPABILITY_CONTRACT_VERSION,
        "query": parsed.to_dict(),
        "component": component,
        "host_entry": [host.pack, host.id, host.point, host.api, host.version, host.digest, host.scope,
                       str(host.path.parents[2].resolve())],
        "contract": contract.to_dict(),
        "choices": [{key: row[key] for key in ("owner", "point", "point_version", "pack", "provider",
                                                "api", "version", "digest", "scope", "components")}
                    for row in choices],
        "revision": group.revision if group is not None else 0,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:12]


def _refuse(answer: dict[str, Any], status: str, reason: str, fix: str) -> dict[str, Any]:
    answer["status"] = status
    answer["remedies"].append(_remedy(reason, fix))
    return answer


# ------------------------------------------------------------------ submit-time recheck


def recheck_selection(
    selection: Mapping[str, Any],
    *,
    registry: Any,
    index: Mapping[str, Any] | None = None,
    entries: Sequence[Mapping[str, Any]] | None = None,
    group: Any = None,
    shot: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Revalidate one preview or saved selection at submit time.

    Rechecks the host, the entry, the selected owner, the contribution and the
    revision. A selection that no longer matches is refused with a remedy and
    its intent preserved: it is never silently changed, dropped or substituted.
    """
    if not isinstance(selection, Mapping):
        raise ValueError("a selection must be a mapping")
    extra = sorted(set(selection) - set(_QUERY_FIELDS) - {"provider", "digest", "selection_revision"})
    if extra:
        raise ValueError(f"a selection has unknown field {extra[0]!r}")
    parsed = parse_query({name: selection[name] for name in _QUERY_FIELDS if name in selection})
    provider = selection.get("provider")
    if not isinstance(provider, str) or not provider:
        raise ValueError("a selection needs the provider it selected")
    digest = selection.get("digest", "")
    if not isinstance(digest, str):
        raise ValueError("a selection digest must be text")
    revision = selection.get("selection_revision", "")
    if not isinstance(revision, str):
        raise ValueError("a selection revision must be text")

    answer = preflight(parsed, registry=registry, index=index, entries=entries, group=group, shot=shot)
    intent = {"operation": parsed.operation, "version": parsed.version,
              "provider": provider, "digest": digest}
    current = answer["selection_revision"]
    matched = [row for row in answer["choices"] if row["provider"] == provider]
    if len(matched) != 1:
        return {"status": UNAVAILABLE, "intent": intent, "revision": current,
                "limitations": answer["limitations"], "remedies": [_remedy(
                    f"{provider} is not an admitted compatible provider for "
                    f"{parsed.operation} v{parsed.version}",
                    "restore the pinned provider, re-select a compatible one with a new preview, "
                    "or reset the effect")]}
    choice = matched[0]
    if revision != current:
        return {"status": CONFLICT, "intent": intent, "revision": current, "remedies": [_remedy(
            "the selection was previewed against an older inventory",
            "preview the operation again before submitting")]}
    if digest and choice["digest"] != digest:
        return {"status": CONFLICT, "intent": intent, "revision": current, "remedies": [_remedy(
            f"{provider} changed since the preview",
            "preview the operation again before submitting")]}
    return {"status": OK, "intent": intent, "revision": current, "choices": answer["choices"],
            "binding": {"host": parsed.host, "entry": parsed.entry, "host_entry": answer["host_entry"],
                        "owner": choice["owner"], "point": choice["point"], "pack": choice["pack"],
                        "operation": parsed.operation, "version": parsed.version, "provider": provider,
                        "digest": choice["digest"], "selection_revision": current}}


def recheck_workflow_operations(
    entry: Mapping[str, Any], selections: tuple[Mapping[str, Any], ...], *,
    shot: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Bind the host's inspected selections against a fresh installed inventory.

    Call at input admission and again before dispatch. Never infer a provider
    from a request, rewrite the host's controls or fall back to another entry.
    """
    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.pack.transaction import group_read_lock, read_group

    if not isinstance(selections, tuple) or not selections:
        raise ValueError("the host must return a non-empty tuple of operation selections")
    if not isinstance(entry, Mapping) or not entry.get("pack_root") or not entry.get("contribution"):
        raise ValueError("the selected host entry is no longer available; restore it or reset the effect")
    root = Path(entry["pack_root"]).resolve()
    with group_read_lock(root.parent):
        group = read_group(root.parent)
        registry = ExtensionRegistry().load()
        rows = _workflow_entries()
        index = build_agent_index()
        bindings = []
        for selected in selections:
            if not isinstance(selected, Mapping):
                raise ValueError("an inspected operation selection must be a mapping")
            host = selected.get("host")
            if (not isinstance(host, str) or host not in group.paths or group.paths[host].resolve() != root
                    or selected.get("entry") != entry.get("id")):
                raise ValueError("the selected host or entry changed; preview again or reset the effect")
            if (selected.get("shot_occurrence") and (not shot or shot.get("occurrence") != selected["shot_occurrence"])
                    or selected.get("expected_revision") and (not shot or shot.get("revision") != selected["expected_revision"])):
                raise ValueError("the selected shot changed; preview again or reset the effect")
            checked = recheck_selection(selected, registry=registry, index=index,
                                        entries=rows, group=group, shot=shot)
            if checked["status"] != OK:
                remedy = checked["remedies"][0]
                raise ValueError(f"{remedy['reason']}. {remedy['fix']}")
            binding = checked["binding"]
            if binding["host_entry"]["contribution"] != entry["contribution"]:
                raise ValueError("the host contribution changed; preview again or reset the effect")
            bindings.append(binding)
        return bindings


__all__ = [
    "CAPABILITY_CONTRACT_VERSION",
    "CHOOSE",
    "CONFLICT",
    "INCOMPATIBLE",
    "NONE",
    "NOT_APPLICABLE",
    "OK",
    "UNAVAILABLE",
    "CapabilityQuery",
    "OperationContract",
    "describe_public_entries",
    "operation_contracts",
    "parse_query",
    "preflight",
    "recheck_selection",
    "recheck_workflow_operations",
]
