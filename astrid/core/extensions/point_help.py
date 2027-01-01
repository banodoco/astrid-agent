"""PK-6 — publish one extension point's author contract.

An extension point's owner publishes, as data, everything an author needs to
contribute to it: the owner and purpose, the API compatibility range, the
declared effects, the contribution fields the point accepts, its limits, a
runnable example, a starter template and a focused validation command. Reading
that contract is static: it parses manifests and imports no contribution code.
Only an explicit validation runs the point owner's own ``harness``.

The worked example is one non-video fixture (a colour pack that publishes a
palette point and two palette contributions). The video and graph integration
path is taught separately by Plan 141's EX-11 example; this standalone example
stays independent of it and of ComfyUI.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from astrid.core.extensions.model import (
    Contribution,
    ExtensionPoint,
    ManifestError,
    parse_contribution,
    parse_point,
)
from astrid.core.extensions.refs import one_line
from astrid.core.extensions.sidecar import iter_extension_manifests
from astrid.pack_validation import point_owner_problem

POINT_CONTRACT_VERSION = 1

# The installed workflow guide. The scaffold and the inspection help both link
# it; the guide's "Start here" section is the one decision table an author
# reads before choosing between a ready template and a build hook.
GUIDE_PATH = "docs/packs/workflow-authoring.md"
GUIDE_ANCHOR = "start-here"
GUIDE_LINK = f"{GUIDE_PATH}#{GUIDE_ANCHOR}"

# Only these bundled owners are exempt from the direct-dependency rule, and only
# at their bundled roots (mirrors ``astrid.core.pack.relationships``).
CORE_OWNERS = ("generation", "vibecomfy")

_CLI = "python3 -m astrid.core.pack.cli"


# ------------------------------------------------------------------ helpers


def _relative(path: Path | None, base: Path | None) -> str | None:
    """``path`` relative to ``base`` as POSIX text, or ``None`` when either is missing."""
    if path is None or base is None:
        return None
    try:
        return Path(os.path.relpath(Path(path), Path(base))).as_posix()
    except (OSError, ValueError):
        return None


def _ref_text(ref: Any, *, base: Path | None) -> str | None:
    """Render one parsed reference as a pack-relative path (files) or ``pkg.mod:attr``."""
    if ref is None:
        return None
    target = getattr(ref, "target", None)
    attr = getattr(ref, "attr", None)
    if getattr(ref, "kind", None) == "file":
        rendered = _relative(Path(str(target)), base) or str(target)
    else:
        rendered = str(target)
    return f"{rendered}:{attr}" if attr else rendered


def _split_error(exc: Exception) -> tuple[str, str]:
    """Split one manifest error into ``(reason, fix)``; the fix is always actionable."""
    text = one_line(exc)
    head, sep, fix = text.rpartition("; ")
    if not sep:
        return text, "fix the manifest at the path shown"
    return head, fix


def _declared_pack_id(pack_root: Path) -> str | None:
    """The ``id`` a pack manifest declares, or ``None`` when it cannot be read."""
    import yaml

    try:
        data = yaml.safe_load((pack_root / "pack.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None
    pack_id = data.get("id") if isinstance(data, Mapping) else None
    return pack_id if isinstance(pack_id, str) and pack_id else None


def _declared_dependencies(pack_root: Path) -> tuple[str, ...]:
    """The pack ids one manifest declares under ``dependencies.packs``."""
    import yaml

    try:
        data = yaml.safe_load((pack_root / "pack.yaml").read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return ()
    if not isinstance(data, Mapping):
        return ()
    dependencies = data.get("dependencies")
    packs = dependencies.get("packs") if isinstance(dependencies, Mapping) else None
    if not isinstance(packs, (list, tuple)):
        return ()
    return tuple(str(item) for item in packs)


def _bundled_point(point_id: str) -> ExtensionPoint | None:
    """The bundled core point named by ``point_id``, or ``None`` for anything else."""
    owner, _, name = point_id.partition(".")
    if owner not in CORE_OWNERS or not name:
        return None
    from astrid.core.pack.loader import packs_root

    path = packs_root() / owner / "extensions" / "points" / f"{name}.yaml"
    if not path.is_file():
        return None
    try:
        return parse_point(path, owner=owner)
    except ManifestError:
        return None


def _bundled_core_point(point: ExtensionPoint) -> bool:
    """True for a bundled point of the two core owners, the only exemption."""
    if point.owner not in CORE_OWNERS or point.path is None:
        return False
    from astrid.core.pack.loader import packs_root

    try:
        return Path(point.path).resolve().is_relative_to(packs_root().resolve())
    except OSError:
        return False


# ------------------------------------------------------------------ the contract


def describe_point(
    point: ExtensionPoint,
    *,
    pack_root: str | Path | None = None,
    contributions: Sequence[Contribution] = (),
) -> dict[str, Any]:
    """Describe one point as data: purpose, range, effects, fields, example and commands.

    ``contributions`` are the already-admitted contributions under this point;
    pass them to fill the example and the admitted list. Nothing here resolves a
    hook, imports a contribution or starts a job.
    """
    base = Path(pack_root) if pack_root is not None else (
        Path(point.path).parents[2] if point.path is not None else None
    )
    admitted = sorted(contributions, key=lambda item: item.id)
    examples = [item.example for item in admitted if item.example]
    return {
        "contract_version": POINT_CONTRACT_VERSION,
        "id": point.id,
        "owner": point.owner,
        "name": point.name,
        "purpose": point.description,
        "side": point.side,
        "cardinality": point.cardinality,
        "protocol": _ref_text(point.protocol, base=base) or "data",
        "compatibility": {
            "min_supported": point.min_supported,
            "version": point.version,
            "api": list(range(point.min_supported, point.version + 1)),
        },
        "effects": {
            "allowed": sorted(point.effects_allowed),
            "io_allowed": sorted(point.io_allowed),
        },
        "fields": dict(point.schema),
        "limits": {
            "cardinality": point.cardinality,
            "one_active": point.cardinality == "one",
            "effects": sorted(point.effects_allowed),
        },
        "example": examples[0] if examples else None,
        "template": _relative(point.template, base),
        "docs": _ref_text(point.docs, base=base),
        "harness": _ref_text(point.harness, base=base),
        "contributions": [
            {
                "id": item.id,
                "api": item.api,
                "status": item.status,
                "summary": item.summary,
                "example": item.example,
            }
            for item in admitted
        ],
        "commands": {
            "inspect": f"{_CLI} inspect {point.owner} --point {point.id}",
            "validate": f"{_CLI} validate . --point {point.id}",
            "scaffold": f"{_CLI} new <pack_id> --point {point.id}",
        },
        "guide": GUIDE_LINK,
    }


def render_point_help(contract: Mapping[str, Any]) -> str:
    """Render one contract as the human help an author reads before contributing."""
    compatibility = contract["compatibility"]
    effects = contract["effects"]
    lines = [
        f"{contract['id']} — {contract['purpose']}",
        f"  owner: {contract['owner']}   side: {contract['side']}   cardinality: {contract['cardinality']}",
        f"  api: {compatibility['min_supported']}..{compatibility['version']}"
        f"   effects: {', '.join(effects['allowed'])}",
        f"  protocol: {contract['protocol']}",
    ]
    if contract.get("template"):
        lines.append(f"  template: {contract['template']}")
    if contract.get("example"):
        lines.append(f"  example: {contract['example']}")
    if contract.get("harness"):
        lines.append(f"  host check: {contract['harness']}")
    lines.append("")
    lines.append("Read the author guide before you contribute:")
    lines.append(f"  {contract['guide']}")
    lines.append("Then scaffold, inspect and validate:")
    for name in ("scaffold", "inspect", "validate"):
        lines.append(f"  {contract['commands'][name]}")
    return "\n".join(lines)


def contract_schema() -> dict[str, Any]:
    """The JSON Schema every :func:`describe_point` result validates against."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "Extension point author contract",
        "type": "object",
        "additionalProperties": False,
        "required": [
            "contract_version", "id", "owner", "name", "purpose", "side", "cardinality",
            "protocol", "compatibility", "effects", "fields", "limits", "example", "template",
            "docs", "harness", "contributions", "commands", "guide",
        ],
        "properties": {
            "contract_version": {"const": POINT_CONTRACT_VERSION},
            "id": {"type": "string", "minLength": 1},
            "owner": {"type": "string", "minLength": 1},
            "name": {"type": "string", "minLength": 1},
            "purpose": {"type": "string", "minLength": 1},
            "side": {"enum": ["client", "agent"]},
            "cardinality": {"enum": ["many", "one"]},
            "protocol": {"type": "string", "minLength": 1},
            "compatibility": {
                "type": "object",
                "additionalProperties": False,
                "required": ["min_supported", "version", "api"],
                "properties": {
                    "min_supported": {"type": "integer", "minimum": 1},
                    "version": {"type": "integer", "minimum": 1},
                    "api": {"type": "array", "minItems": 1, "items": {"type": "integer", "minimum": 1}},
                },
            },
            "effects": {
                "type": "object",
                "additionalProperties": False,
                "required": ["allowed", "io_allowed"],
                "properties": {
                    "allowed": {
                        "type": "array", "minItems": 1, "uniqueItems": True,
                        "items": {"enum": ["none", "read", "edit"]},
                    },
                    "io_allowed": {"type": "array", "uniqueItems": True, "items": {"type": "string"}},
                },
            },
            "fields": {"type": "object"},
            "limits": {"type": "object"},
            "example": {"type": ["string", "null"]},
            "template": {"type": ["string", "null"]},
            "docs": {"type": ["string", "null"]},
            "harness": {"type": ["string", "null"]},
            "contributions": {
                "type": "array",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["id", "api", "status", "summary", "example"],
                    "properties": {
                        "id": {"type": "string", "minLength": 1},
                        "api": {"type": "integer", "minimum": 1},
                        "status": {"enum": ["active", "experimental", "deprecated"]},
                        "summary": {"type": "string"},
                        "example": {"type": "string"},
                    },
                },
            },
            "commands": {
                "type": "object",
                "additionalProperties": False,
                "required": ["inspect", "validate", "scaffold"],
                "properties": {
                    "inspect": {"type": "string", "minLength": 1},
                    "validate": {"type": "string", "minLength": 1},
                    "scaffold": {"type": "string", "minLength": 1},
                },
            },
            "guide": {"type": "string", "minLength": 1},
        },
    }


# ------------------------------------------------------------------ validation


def _problem(kind: str, identifier: str, point_id: str | None, path: Path,
             reason: str, fix: str) -> dict[str, Any]:
    return {"kind": kind, "id": identifier, "point": point_id, "path": str(path),
            "error": reason, "fix": fix}


def validate_contribution(
    point: ExtensionPoint,
    manifest_path: str | Path,
    *,
    pack_id: str,
    pack_root: str | Path,
    declared_packs: Sequence[str] = (),
) -> dict[str, Any]:
    """Validate one contribution manifest against one point's contract.

    The result is machine-readable and always names the declared effects, the
    compatibility range and, on refusal, one actionable ``reason``/``fix``. The
    generic checks run first; the point owner's own ``harness`` is only run by
    the caller that explicitly asks for it.
    """
    manifest = Path(manifest_path)
    result: dict[str, Any] = {
        "contract_version": POINT_CONTRACT_VERSION,
        "point": point.id,
        "contribution": f"{pack_id}.{manifest.stem}",
        "path": str(manifest),
        "effects": {"allowed": sorted(point.effects_allowed), "io_allowed": sorted(point.io_allowed)},
        "compatibility": {"min_supported": point.min_supported, "version": point.version},
        "checks": [],
        "ok": True,
        "reason": "",
        "fix": "",
    }
    owner_problem = point_owner_problem(
        contribution_id=result["contribution"], point_id=point.id, owner=point.owner,
        pack=pack_id, declared_packs=declared_packs, path=manifest,
    )
    if owner_problem is not None and not _bundled_core_point(point):
        result["checks"].append({"check": "owner", "ok": False})
        result.update(ok=False, reason=owner_problem.error, fix=owner_problem.fix)
        return result
    result["checks"].append({"check": "owner", "ok": True})
    try:
        contribution = parse_contribution(
            manifest, pack=pack_id, pack_root=Path(pack_root), scope="installed", point=point,
        )
    except ManifestError as exc:
        reason, fix = _split_error(exc)
        result["checks"].append({"check": "manifest", "ok": False})
        result.update(ok=False, reason=reason, fix=fix)
        return result
    result["checks"].append({"check": "manifest", "ok": True})
    result["api"] = contribution.api
    result["effects_declared"] = contribution.effects.level
    return result


def validate_pack_extensions(
    pack_root: str | Path,
    *,
    pack_id: str | None = None,
    owner_points: Mapping[str, ExtensionPoint] | None = None,
    point: str | None = None,
) -> dict[str, Any]:
    """Statically validate every point and contribution manifest in one pack.

    Owner points are resolved from the pack itself, from ``owner_points``, then
    from the bundled core packs. Nothing is imported and no live config is read,
    so a bad API version or an undeclared owner is refused from the manifests
    alone with one actionable reason and fix. ``point`` narrows the report to
    one point id and its contributions.
    """
    root = Path(pack_root).resolve()
    resolved_id = pack_id or _declared_pack_id(root) or root.name
    declared_packs = _declared_dependencies(root)
    supplied = dict(owner_points or {})
    # A contributor pack resolves the points it targets from its own siblings,
    # the working directory, then the bundled core packs.
    search_roots = (root.parent, Path.cwd())

    manifests = list(iter_extension_manifests(root))
    points: dict[str, ExtensionPoint] = {}
    problems: list[dict[str, Any]] = []
    for manifest in manifests:
        if manifest.kind != "point":
            continue
        identifier = f"{resolved_id}.{manifest.key}"
        try:
            declared_point = parse_point(manifest.path, owner=resolved_id)
        except ManifestError as exc:
            reason, fix = _split_error(exc)
            problems.append(_problem("point", identifier, None, manifest.path, reason, fix))
            continue
        if declared_point.id in points:
            problems.append(_problem(
                "point", identifier, declared_point.id, manifest.path,
                f"point {declared_point.id} is declared twice in {root}",
                "remove one of the two declarations, or rename one point",
            ))
            continue
        points[declared_point.id] = declared_point

    contributions: list[dict[str, Any]] = []
    for manifest in manifests:
        if manifest.kind != "contribution":
            continue
        point_id = manifest.point or ""
        identifier = f"{resolved_id}.{manifest.key}"
        owner_point = (
            points.get(point_id)
            or supplied.get(point_id)
            or _bundled_point(point_id)
            or resolve_point(point_id, *search_roots)
        )
        if owner_point is None:
            problems.append(_problem(
                "contribution", identifier, point_id, manifest.path,
                f"{identifier} contributes to unknown point {point_id!r}",
                f"declare {point_id!r} in this pack, or add its owner to dependencies.packs",
            ))
            continue
        result = validate_contribution(
            owner_point, manifest.path, pack_id=resolved_id, pack_root=root,
            declared_packs=declared_packs,
        )
        contributions.append(result)
        if not result["ok"]:
            problems.append(_problem(
                "contribution", identifier, point_id, manifest.path, result["reason"], result["fix"],
            ))

    if point is not None:
        matched = point in points or any(row["point"] == point for row in contributions)
        problems = [row for row in problems if row.get("point") == point]
        contributions = [row for row in contributions if row["point"] == point]
        points = {key: value for key, value in points.items() if key == point}
        if not matched:
            problems.append(_problem(
                "point", point, point, root,
                f"{resolved_id} declares no point {point!r} and no contribution to it",
                "check the point id, or scaffold one with --point",
            ))

    return {
        "contract_version": POINT_CONTRACT_VERSION,
        "pack_id": resolved_id,
        "root": str(root),
        "point": point,
        "ok": not problems,
        "points": [
            {
                "id": item.id,
                "version": item.version,
                "min_supported": item.min_supported,
                "effects": sorted(item.effects_allowed),
            }
            for item in sorted(points.values(), key=lambda entry: entry.id)
        ],
        "contributions": contributions,
        "problems": problems,
    }


def point_manifest_path(point_id: str, *roots: str | Path) -> Path | None:
    """Find the manifest of ``point_id`` under ``roots`` (then the bundled packs root)."""
    owner, _, name = point_id.partition(".")
    if not owner or not name:
        return None
    from astrid.core.pack.loader import packs_root

    for root in (*roots, packs_root()):
        candidate = Path(root) / owner / "extensions" / "points" / f"{name}.yaml"
        if candidate.is_file():
            return candidate
    return None


def resolve_point(point_id: str, *roots: str | Path) -> ExtensionPoint | None:
    """Parse the point ``point_id`` from ``roots`` (then the bundled packs root)."""
    path = point_manifest_path(point_id, *roots)
    if path is None:
        return None
    try:
        return parse_point(path, owner=point_id.partition(".")[0])
    except ManifestError:
        return None


def _placeholder(schema: Mapping[str, Any]) -> Any:
    """A minimal valid value for one JSON Schema property, for a starter manifest."""
    if "enum" in schema and schema["enum"]:
        return schema["enum"][0]
    if "const" in schema:
        return schema["const"]
    kind = schema.get("type")
    if kind == "array":
        return [_placeholder(schema.get("items", {}))]
    if kind == "object":
        required = schema.get("required", ())
        return {name: _placeholder(schema.get("properties", {}).get(name, {}))
                for name in required if isinstance(name, str)}
    if kind == "integer":
        return 0
    if kind == "number":
        return 0
    if kind == "boolean":
        return False
    return "example"


def _starter_manifest(point: ExtensionPoint, *, pack_id: str, key: str) -> str:
    """A minimal contribution manifest that satisfies the point's own checks."""
    import yaml

    levels = sorted(point.effects_allowed)
    level = "none" if "none" in levels else (levels[0] if levels else "none")
    row: dict[str, Any] = {
        "api": point.version,
        "summary": f"{pack_id}.{key} contributes to {point.id}",
        "example": f"{point.id} {key}",
        "effects": level,
    }
    if level != "none":
        row["entry"] = f"{key}.py:run"
    for name in point.schema.get("required", ()) or ():
        if isinstance(name, str) and name not in row:
            row[name] = _placeholder(point.schema.get("properties", {}).get(name, {}))
    return yaml.safe_dump(row, sort_keys=False)


def scaffold_contribution(
    point: ExtensionPoint,
    *,
    pack_id: str,
    key: str,
    pack_root: str | Path | None = None,
) -> dict[str, str]:
    """The starter files for one contribution to ``point``, keyed by pack-relative path.

    A declared ``template`` is copied verbatim; a generated manifest is added
    when the template does not already carry one. The result always validates
    against the point's contract.
    """
    target = f"extensions/{point.id}"
    files: dict[str, str] = {}
    template_manifest: Path | None = None
    if point.template is not None and point.template.exists():
        members = (
            [path for path in sorted(point.template.rglob("*")) if path.is_file()]
            if point.template.is_dir()
            else [point.template]
        )
        template_manifest = next(
            (path for path in members if path.suffix in (".yaml", ".yml")), None,
        )
        for path in members:
            if path is template_manifest:
                files[f"{target}/{key}.yaml"] = path.read_text(encoding="utf-8")
            else:
                name = (
                    path.relative_to(point.template).as_posix()
                    if point.template.is_dir()
                    else path.name
                )
                files[f"{target}/{name}"] = path.read_text(encoding="utf-8")
    manifest = f"{target}/{key}.yaml"
    if manifest not in files:
        files[manifest] = _starter_manifest(point, pack_id=pack_id, key=key)
    if f"{target}/{key}.py" not in files and "none" not in point.effects_allowed:
        files[f"{target}/{key}.py"] = (
            '"""Starter contribution. Return the point\'s declared value."""\n\n\n'
            "def run(*args, **kwargs):\n    raise NotImplementedError\n"
        )
    files[f"{target}/README.md"] = (
        f"# Contributing to {point.id}\n\n"
        f"Read the author guide: {GUIDE_LINK}\n\n"
        f"Inspect the contract and validate your contribution:\n\n"
        f"```bash\n{_CLI} inspect {point.owner} --point {point.id}\n"
        f"{_CLI} validate . --point {point.id}\n```\n"
    )
    return files


def validate_root_extensions(pack_root: str | Path, *, point: str | None = None) -> dict[str, Any]:
    """Validate one pack's extensions, or every pack under a first-party packs root."""
    from astrid.core.pack.validate_first_party import is_first_party_packs_root_candidate

    root = Path(pack_root).resolve()
    if is_first_party_packs_root_candidate(root):
        reports = [
            validate_pack_extensions(child, point=point)
            for child in sorted(root.iterdir())
            if child.is_dir() and (child / "pack.yaml").is_file()
        ]
        problems = [row for report in reports for row in report["problems"]]
        return {
            "contract_version": POINT_CONTRACT_VERSION,
            "root": str(root),
            "point": point,
            "ok": not problems,
            "packs": reports,
            "problems": problems,
        }
    return validate_pack_extensions(root, point=point)


def extension_problem_lines(report: Mapping[str, Any]) -> list[str]:
    """Render one :func:`validate_pack_extensions` report as CLI error lines."""
    lines: list[str] = []
    for problem in report.get("problems", ()):
        fix = problem.get("fix") or ""
        line = f"[extension] {problem['id']}: {problem['error']}"
        lines.append(f"{line}; fix: {fix}" if fix else line)
    return lines


def extension_json(report: Mapping[str, Any]) -> str:
    """Render one report as stable machine-readable JSON."""
    return json.dumps(report, indent=2, sort_keys=True)


__all__ = [
    "CORE_OWNERS",
    "GUIDE_ANCHOR",
    "GUIDE_LINK",
    "GUIDE_PATH",
    "POINT_CONTRACT_VERSION",
    "contract_schema",
    "describe_point",
    "extension_json",
    "extension_problem_lines",
    "point_manifest_path",
    "render_point_help",
    "resolve_point",
    "scaffold_contribution",
    "validate_contribution",
    "validate_pack_extensions",
    "validate_root_extensions",
]
