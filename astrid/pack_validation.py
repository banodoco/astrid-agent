"""Metadata-only compatibility checks for pack and extension snapshots."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, TypedDict

from packaging.markers import (
    UndefinedComparison,
    UndefinedEnvironmentName,
    Variable,
    _evaluate_markers,
)
from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from astrid.core.extensions.model import (
    Contribution,
    ExtensionPoint,
    ManifestError,
    Quarantined,
    parse_contribution,
    parse_point,
)
from astrid.core.extensions.refs import one_line
from astrid.core.extensions.sidecar import (
    ManifestFile,
    iter_extension_manifests,
    iter_sdk_manifests,
)
from astrid.pack_imports import ImportViolation


class PackFacts(TypedDict, total=False):
    id: str
    canonical_root: str
    schema_version: int
    pack_api: str
    dependencies: Mapping[str, object]
    origin: str
    source: str
    commit: str
    installed_digest: str
    observed_digest: str


class PinFacts(TypedDict, total=False):
    commit: str
    digest: str


class CompatibilityResult(TypedDict):
    version: int
    pack_id: str
    ok: bool
    code: str
    reason: str
    fix: str
    dependencies: list[str]
    warnings: list[str]


_API_RE = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)$")
_CODES = {
    "unsupported_schema": ("Pack manifest schema is not supported.", "Use a supported pack schema version."),
    "schema_upgrade_required": ("Pack manifest needs an explicit schema upgrade.", "Migrate the manifest to schema v3 and add it again."),
    "invalid_manifest": ("Pack manifest is invalid.", "Correct the manifest fields and try again."),
    "duplicate_id": ("Another selected pack uses this id.", "Choose a unique pack id."),
    "reserved_id": ("This pack id is reserved by Astrid.", "Choose a non-reserved pack id."),
    "basename_mismatch": ("Pack id does not match its directory name.", "Rename the pack directory to match its id."),
    "api_missing": ("Pack does not declare pack_api compatibility.", "Add pack_api as major.minor to the manifest."),
    "api_major": ("Pack requires an incompatible pack_api major version.", "Update the pack for this Astrid release."),
    "api_minor": ("Pack requires a newer pack_api minor version.", "Update Astrid or lower the pack API requirement."),
    "missing_dep": ("A declared pack dependency is unavailable.", "Install the dependency pack or correct dependencies.packs."),
    "cycle": ("Pack dependencies contain a cycle.", "Remove a dependency edge to break the cycle."),
    "default_pin_conflict": ("Pack conflicts with a release default pin.", "Use the release-pinned pack version."),
    "pin_mismatch": ("Installed pack does not match its release pin.", "Reinstall the pinned pack source."),
    "missing_python": ("A declared Python dependency is unavailable.", "Install the required Python package."),
    "import_violation": ("Pack imports code outside its declared public dependencies.", "Fix the reported imports before installing this pack."),
}


def _api_version(value: object) -> tuple[int, int] | None:
    if not isinstance(value, str):
        return None
    match = _API_RE.fullmatch(value)
    return (int(match.group(1)), int(match.group(2))) if match else None


def _dep_ids(manifest: Mapping[str, object]) -> list[str] | None:
    raw_deps = manifest.get("dependencies", {})
    if not isinstance(raw_deps, Mapping):
        return None
    raw = raw_deps.get("packs", [])
    if not isinstance(raw, (list, tuple)) or any(not isinstance(item, str) or not item for item in raw):
        return None
    return sorted(set(raw))


def default_addon_ids(manifest: Mapping[str, object]) -> tuple[str, ...]:
    """Read soft companion IDs, without treating them as hard dependencies."""
    raw = manifest.get("default_addons", [])
    if (not isinstance(raw, (list, tuple))
            or any(not isinstance(item, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", item)
                   or item in {"core", "astrid", "personal"} for item in raw)
            or len(raw) != len(set(raw))):
        raise ValueError("default_addons must be a list of unique, non-reserved pack IDs.")
    return tuple(sorted(raw))


_MARKER_FIELDS = frozenset({
    "implementation_name", "implementation_version", "os_name", "platform_machine",
    "platform_release", "platform_system", "platform_version", "python_full_version",
    "platform_python_implementation", "python_version", "sys_platform",
})


def _declared_requirement_names(manifest: Mapping[str, object]) -> list[str] | None:
    """Return normalized declared Python distribution names (installer facts input)."""
    deps = manifest.get("dependencies", {})
    if not isinstance(deps, Mapping):
        return None
    raw = deps.get("python_requirements", [])
    if not isinstance(raw, (list, tuple)):
        return None
    packages = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return None
        match = re.match(r"\s*([A-Za-z0-9][A-Za-z0-9_.-]*)", item)
        if not match:
            return None
        packages.append(match.group(1).lower().replace("_", "-").replace(".", "-"))
    return sorted(set(packages))


def _marker_variables(nodes) -> set[str]:
    names: set[str] = set()
    for node in nodes:
        if isinstance(node, list):
            names.update(_marker_variables(node))
        elif isinstance(node, tuple):
            names.update(item.value for item in (node[0], node[2]) if isinstance(item, Variable))
    return names


def _requirements(manifest: Mapping[str, object], packages: Mapping[str, str],
                  environment: Mapping[str, str] | None) -> tuple[str, str] | None:
    """Check PEP 508 against supplied immutable interpreter facts, never the host."""
    deps = manifest.get("dependencies", {})
    raw = deps.get("python_requirements", []) if isinstance(deps, Mapping) else None
    if not isinstance(raw, (list, tuple)):
        return "invalid_manifest", "dependencies.python_requirements must be a list."
    installed = {canonicalize_name(name): version for name, version in packages.items()}
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return "invalid_manifest", f"Invalid Python requirement {item!r}."
        try:
            req = Requirement(item)
        except InvalidRequirement as exc:
            return "invalid_manifest", f"Invalid Python requirement {item!r}: {exc}"
        if req.url or req.extras:
            return "invalid_manifest", f"Python requirement {item!r} cannot be verified from the locked version snapshot (URL or extras)."
        if req.marker:
            extra_only = _marker_variables(req.marker._markers) <= {"extra"}
            if not extra_only and (environment is None or not _MARKER_FIELDS.issubset(environment)):
                return "invalid_manifest", f"Python requirement {item!r} needs an explicit interpreter marker environment (including python_version)."
            try:
                # Marker.evaluate() reads the host environment even when overrides
                # are supplied; evaluate its parsed expression with only the snapshot.
                # Base installs select no extras, independently of platform.
                # Never infer interpreter/platform facts from the host here.
                marker_env = {"extra": "", **(environment or {})}
                if not _evaluate_markers(req.marker._markers, marker_env):
                    continue
            except (UndefinedComparison, UndefinedEnvironmentName, ValueError, TypeError) as exc:
                return "invalid_manifest", f"Python requirement {item!r} has an invalid marker environment: {exc}"
        version = installed.get(canonicalize_name(req.name))
        if version is None:
            return "missing_python", f"Python requirement {item!r} is missing from the locked interpreter."
        try:
            parsed_version = Version(version)
        except (InvalidVersion, TypeError):
            return "missing_python", f"Python requirement {item!r} has invalid installed version {version!r}."
        if not req.specifier.contains(parsed_version, prereleases=None):
            return "missing_python", f"Python requirement {item!r} is incompatible with locked version {version!r}."
    return None


def _has_cycle(pack_id: str, deps: list[str], selected: Mapping[str, PackFacts]) -> bool:
    visiting: set[str] = {pack_id}
    visited: set[str] = set()

    def visit(current: str) -> bool:
        if current in visiting:
            return True
        if current in visited:
            return False
        visiting.add(current)
        facts = selected.get(current)
        dep_map = facts.get("dependencies", {}) if isinstance(facts, Mapping) else {}
        children = dep_map.get("packs", ()) if isinstance(dep_map, Mapping) else ()
        if isinstance(children, (list, tuple, set, frozenset)):
            for child in children:
                if isinstance(child, str) and visit(child):
                    return True
        visiting.remove(current)
        visited.add(current)
        return False

    return any(visit(dep) for dep in deps)


def validate_pack(*, mode: Literal["install", "inventory", "execute"],
                  manifest: Mapping[str, object], candidate: PackFacts,
                  selected: Mapping[str, PackFacts], core_api: tuple[int, int],
                  release_pins: Mapping[str, PinFacts], python_packages: Mapping[str, str],
                  import_violations: Sequence[ImportViolation],
                  canonical_personal_root: str | None = None,
                  internal_pack_ids: frozenset[str] = frozenset(),
                  python_environment: Mapping[str, str] | None = None) -> CompatibilityResult:
    """Validate immutable manifest and inventory snapshots without side effects."""
    pack_id_value = manifest.get("id", candidate.get("id", ""))
    pack_id = pack_id_value if isinstance(pack_id_value, str) else ""
    code = "compatible"
    deps: list[str] = []
    warnings: list[str] = []
    detail = ""

    def fail(name: str) -> None:
        nonlocal code
        code = name

    if mode not in {"install", "inventory", "execute"} or not isinstance(manifest, Mapping) or not isinstance(candidate, Mapping):
        fail("invalid_manifest")
    schema = manifest.get("schema_version", manifest.get("version")) if isinstance(manifest, Mapping) else None
    if code == "compatible":
        if type(schema) is not int:
            fail("invalid_manifest")
        elif schema not in {1, 2, 3}:
            fail("unsupported_schema")
        elif schema in {1, 2}:
            fail("schema_upgrade_required")
    if code == "compatible":
        if not pack_id or not re.fullmatch(r"[a-z][a-z0-9_]*", pack_id):
            fail("invalid_manifest")
    if code == "compatible":
        collision = any(
            isinstance(facts, Mapping) and (key == pack_id or facts.get("id") == pack_id) and
            (facts.get("id") != pack_id or not candidate.get("canonical_root") or
             facts.get("canonical_root") != candidate.get("canonical_root"))
            for key, facts in selected.items()
        )
        if collision:
            fail("duplicate_id")
        elif pack_id in {"core", "astrid", "_core"} or (
            pack_id == "personal" and (not canonical_personal_root or candidate.get("id") != "personal" or
                                       candidate.get("canonical_root") != canonical_personal_root)
        ):
            fail("reserved_id")
            if pack_id == "personal":
                detail = f"Personal pack root {candidate.get('canonical_root')!r} is not the configured canonical personal identity {canonical_personal_root!r}."
        elif candidate.get("canonical_root") and not candidate.get("named_by_manifest") and str(candidate["canonical_root"]).rstrip("/\\").split("/")[-1].split("\\")[-1] != pack_id:
            fail("basename_mismatch")
    if code == "compatible":
        api_raw = manifest.get("pack_api")
        api = _api_version(api_raw)
        if api_raw is None:
            fail("api_missing")
        elif api_raw == "internal":
            pin = release_pins.get(pack_id, {})
            commit = pin.get("commit")
            digest = pin.get("digest")
            if (pack_id not in internal_pack_ids or not isinstance(commit, str) or
                not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit) or
                not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or
                candidate.get("commit") != commit or candidate.get("installed_digest") != digest):
                fail("api_major")
                detail = f"Pack {pack_id!r} cannot use internal API without its authorized, exact release commit and digest PIN."
        elif api is None:
            fail("invalid_manifest")
        elif api[0] != core_api[0]:
            fail("api_major")
        elif api[1] > core_api[1]:
            fail("api_minor")
    if code == "compatible":
        try:
            default_addon_ids(manifest)
        except ValueError as exc:
            fail("invalid_manifest")
            detail = str(exc)
    if code == "compatible":
        parsed = _dep_ids(manifest)
        if parsed is None:
            fail("invalid_manifest")
        else:
            deps = parsed
            if any(dep not in selected for dep in deps):
                fail("missing_dep")
            elif _has_cycle(pack_id, deps, selected):
                fail("cycle")
            elif any(dep in release_pins and isinstance(selected.get(dep), Mapping) and
                     (selected[dep].get("commit") != release_pins[dep].get("commit") or
                      selected[dep].get("installed_digest") != release_pins[dep].get("digest"))
                     for dep in deps):
                fail("default_pin_conflict")
            elif mode == "install" and pack_id in release_pins and (
                candidate.get("commit") != release_pins[pack_id].get("commit") or
                candidate.get("installed_digest") != release_pins[pack_id].get("digest")
            ):
                fail("pin_mismatch")
            else:
                requirement_failure = _requirements(manifest, python_packages, python_environment)
                if requirement_failure:
                    fail(requirement_failure[0])
                    detail = requirement_failure[1]
                elif import_violations:
                    fail("import_violation")
    reason, fix = ("", "") if code == "compatible" else _CODES[code]
    if code == "missing_dep":
        missing = sorted(dep for dep in deps if dep not in selected)
        reason = f"{reason} Missing: {', '.join(missing)}."
    if detail:
        reason = detail
    return {
        "version": 1, "pack_id": pack_id, "ok": code == "compatible", "code": code,
        "reason": reason, "fix": fix, "dependencies": deps, "warnings": sorted(set(warnings)),
    }


SCOPE_RANK = {"built-in": 0, "installed": 1, "user": 2, "project": 3}
RESERVED_OWNERS = ("timeline", "astrid")
SDK_OWNER = "timeline"
_DEFAULT_SDK_ROOT = Path(__file__).resolve().parent / "sdk" / "timeline" / "extensions"


@dataclass(frozen=True)
class _Pack:
    id: str
    root: Path
    version: str
    scope: str
    sdk: bool = False


@dataclass(frozen=True)
class _Entry:
    """One contribution manifest after parsing: either a Contribution or a Quarantined (never neither)."""

    point: str
    key: str
    id: str
    scope: str
    path: Path
    contribution: Contribution | None
    quarantine: Quarantined | None
    reason: str  # for quarantine: "incompatible" (api/compatibility) or "quarantined"


@dataclass(frozen=True)
class _Snapshot:
    points: Mapping[str, ExtensionPoint]
    point_problems: tuple[Quarantined, ...]
    entries: tuple[_Entry, ...]  # best first (scope, then pack id, then path)


def _split(exc: Exception) -> tuple[str, str]:
    """A ManifestError is ``<path>: <field>: <what>; <fix>``; split off the one-line fix."""
    text = one_line(exc)
    head, sep, fix = text.rpartition("; ")
    if not sep:
        return text, "fix the manifest at the path shown"
    return head, fix


def _quarantine(exc: Exception, cid: str, point: str | None, path: Path) -> Quarantined:
    error, fix = _split(exc)
    return Quarantined(id=cid, point=point, path=path, error=error, fix=fix)


_FIELD_RE = re.compile(r"^.*?: ([A-Za-z_][\w.-]*): ")


def _reason(q: Quarantined | None) -> str:
    """ "incompatible" when the failing field is api or compatibility (the field follows the path)."""
    if q is None:
        return ""
    match = _FIELD_RE.match(q.error)
    if match and match.group(1) in ("api", "compatibility"):
        return "incompatible"
    return "quarantined"


def _parse(items: Sequence[tuple[ManifestFile, _Pack]]) -> _Snapshot:
    """Parse points first, then contributions. Only manifests are read; no contribution code runs."""
    ordered = sorted(items, key=lambda it: (-SCOPE_RANK[it[1].scope], it[1].id, str(it[0].path)))
    points: dict[str, ExtensionPoint] = {}
    point_problems: list[Quarantined] = []
    failed: set[str] = set()
    for m, pack in ordered:
        if m.kind != "point":
            continue
        guess = f"{pack.id}.{m.key}"
        if pack.id in RESERVED_OWNERS and not pack.sdk:
            point_problems.append(
                Quarantined(
                    id=guess,
                    point=None,
                    path=m.path,
                    error=f"{pack.id!r} is a reserved namespace; only the SDK declares its points",
                    fix="move the point into the pack under its own id, or declare it in the SDK",
                )
            )
            failed.add(guess)
            continue
        try:
            point = parse_point(m.path, owner=pack.id)
        except ManifestError as exc:
            point_problems.append(_quarantine(exc, guess, None, m.path))
            failed.add(guess)
            continue
        except Exception as exc:  # noqa: BLE001 - any other failure is still a loud quarantine
            point_problems.append(
                Quarantined(
                    id=guess,
                    point=None,
                    path=m.path,
                    error=one_line(f"{m.path}: {type(exc).__name__}: {exc}"),
                    fix="fix the point manifest at the path shown",
                )
            )
            failed.add(guess)
            continue
        if point.id in points:
            point_problems.append(
                Quarantined(
                    id=point.id,
                    point=point.id,
                    path=m.path,
                    error=f"point {point.id} is already declared at {points[point.id].path}",
                    fix="remove one of the two declarations, or rename one point",
                )
            )
            continue
        points[point.id] = point

    entries: list[_Entry] = []
    known = ", ".join(sorted(points)) or "none"
    for m, pack in ordered:
        if m.kind != "contribution":
            continue
        cid = f"{pack.id}.{m.key}"
        point_id = m.point or ""
        contribution_point = points.get(point_id)
        contribution: Contribution | None = None
        quarantine: Quarantined | None = None
        if point_id in failed:
            quarantine = Quarantined(
                id=cid,
                point=point_id,
                path=m.path,
                error=f"point {point_id} is quarantined, so this contribution cannot be checked",
                fix=f"fix the point {point_id} first (see its quarantine)",
            )
        elif contribution_point is None:
            quarantine = Quarantined(
                id=cid,
                point=point_id,
                path=m.path,
                error=f"unknown point {point_id!r}; known points: {known}",
                fix="move the file into the folder of a known point, or declare that point",
            )
        else:
            try:
                contribution = parse_contribution(
                    m.path,
                    pack=pack.id,
                    pack_root=pack.root,
                    scope=pack.scope,
                    pack_version=pack.version,
                    point=contribution_point,
                )
            except ManifestError as exc:
                quarantine = _quarantine(exc, cid, point_id, m.path)
            except Exception as exc:  # noqa: BLE001 - a loud quarantine, never a silent skip
                quarantine = Quarantined(
                    id=cid,
                    point=point_id,
                    path=m.path,
                    error=one_line(f"{m.path}: {type(exc).__name__}: {exc}"),
                    fix="fix the manifest at the path shown",
                )
        entries.append(
            _Entry(
                point=point_id,
                key=m.key,
                id=cid,
                scope=pack.scope,
                path=m.path,
                contribution=contribution,
                quarantine=quarantine,
                reason=_reason(quarantine),
            )
        )
    return _Snapshot(points, tuple(point_problems), tuple(entries))


def point_owner_problem(*, contribution_id: str, point_id: str, owner: str, pack: str,
                        declared_packs: Sequence[str], path: Path) -> Quarantined | None:
    """Report a contribution whose point owner is neither itself, the SDK, nor a declared dependency.

    One pack contributes to another's point only through a direct
    ``dependencies.packs`` edge. Bundled-core exemptions stay with the caller,
    which knows which roots it supplied.
    """
    if owner in (pack, SDK_OWNER) or owner in declared_packs:
        return None
    return Quarantined(
        id=contribution_id, point=point_id, path=path,
        error=f"{contribution_id} contributes to {point_id} without a direct dependency on {owner}",
        fix=f"add {owner!r} to dependencies.packs in {pack}/pack.yaml",
    )


def parse_staged_candidate(
    packs: Mapping[str, tuple[Path, Mapping[str, Any]]],
    *,
    core_points: Mapping[str, Path] | None = None,
    sdk_root: Path | None = None,
) -> tuple[Quarantined, ...]:
    """Report admission problems in an explicit, unpublished pack inventory.

    The transaction supplies exact roots and already-validated manifests for
    its resulting collection and admitted dependencies. Supporting core roots
    supply points only; their identity is verified by the caller. Only the
    generation/vibecomfy owners receive the core exemption, and only at those
    supplied roots, never from an origin label or pack name alone. No discovery,
    live config, cache, resolution or activation participates in this metadata-only check.
    """
    items: list[tuple[ManifestFile, _Pack]] = []
    for pack_id, (root, manifest) in sorted(packs.items()):
        pack = _Pack(pack_id, Path(root), str(manifest.get("version", "0.0.0")), "installed")
        items.extend((m, pack) for m in iter_extension_manifests(pack.root) if m.kind != "legacy")
    core_paths: set[Path] = set()
    for pack_id, root in sorted((core_points or {}).items()):
        pack = _Pack(pack_id, Path(root), "0.0.0", "built-in")
        for m in iter_extension_manifests(pack.root):
            if m.kind == "point":
                if pack_id in ("generation", "vibecomfy"):
                    core_paths.add(m.path.resolve())
                # A selected core dependency may already supply this same file.
                if pack_id not in packs or packs[pack_id][0].resolve() != pack.root.resolve():
                    items.append((m, pack))
    sdk_path = Path(sdk_root) if sdk_root is not None else _DEFAULT_SDK_ROOT
    sdk_pack = _Pack(SDK_OWNER, sdk_path.parent, "0.0.0", "built-in", sdk=True)
    items.extend((m, sdk_pack) for m in iter_sdk_manifests(sdk_path))
    snapshot = _parse(items)
    problems = list(snapshot.point_problems)
    for entry in snapshot.entries:
        if entry.quarantine is not None:
            problems.append(entry.quarantine)
            continue
        contribution = entry.contribution
        if contribution is None or contribution.pack not in packs:
            continue
        point = snapshot.points[entry.point]
        if (point.owner in (contribution.pack, SDK_OWNER)
                or (point.path is not None and point.path.resolve() in core_paths)):
            continue
        manifest = packs[contribution.pack][1]
        dependencies = manifest.get("dependencies", {})
        owners = dependencies.get("packs", ()) if isinstance(dependencies, Mapping) else ()
        problem = point_owner_problem(
            contribution_id=entry.id, point_id=point.id, owner=point.owner, pack=contribution.pack,
            declared_packs=owners if isinstance(owners, (list, tuple)) else (), path=entry.path,
        )
        if problem is not None:
            problems.append(problem)
    return tuple(problems)
