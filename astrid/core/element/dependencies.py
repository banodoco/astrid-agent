"""Resolve declared element dependencies against the environment this host can import.

Read-only: it reports the declared constraint, whether the installed/importable
environment satisfies it, and the smallest concrete repair. It never installs
anything and never edits a manifest.

No resolver is invented. Python requirements are checked against the installed
distribution metadata (``importlib.metadata``) with ``packaging``'s PEP 508 /
PEP 440 machinery, and JavaScript packages against the same renderer import
contract the element compiler enforces (``project_packs._ALLOWED_IMPORTS``).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from importlib import metadata
from typing import Mapping, Sequence

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

from .schema import ElementDependencies

SATISFIED = "satisfied"
MISSING = "missing"
MISMATCH = "mismatch"
INVALID = "invalid"

PYTHON = "python"
JS = "js"


@dataclass(frozen=True)
class DependencyReport:
    """One declared dependency resolved against the importable environment."""

    ecosystem: str
    declared: str
    name: str
    constraint: str
    status: str
    installed: str | None
    fixable: bool
    reason: str
    repair: str | None

    @property
    def satisfied(self) -> bool:
        return self.status == SATISFIED

    def to_dict(self) -> dict[str, object]:
        data = asdict(self)
        data["satisfied"] = self.satisfied
        return data


def installed_python_versions() -> dict[str, str]:
    """Normalized installed distribution name -> version, read from this interpreter."""
    versions: dict[str, str] = {}
    for distribution in metadata.distributions():
        name = distribution.metadata["Name"]
        if name:
            versions[canonicalize_name(name)] = distribution.version
    return versions


def _provided_js_roots() -> frozenset[str]:
    """Top-level package roots the renderer import contract provides to elements."""
    from .project_packs import _ALLOWED_IMPORTS

    return frozenset(specifier.split("/", 1)[0] for specifier in _ALLOWED_IMPORTS)


def _split_js_specifier(declared: str) -> tuple[str, str]:
    """Split ``name[@range]``; a scoped ``@scope/name`` keeps its leading ``@``."""
    specifier = declared.strip()
    at = specifier.rfind("@")
    if at > 0:
        return specifier[:at], specifier[at + 1 :]
    return specifier, ""


def _js_report(declared: str, provided_roots: frozenset[str]) -> DependencyReport:
    name, constraint = _split_js_specifier(declared)
    if not name:
        return DependencyReport(
            JS, declared, declared, "", INVALID, None, False,
            "empty JavaScript package declaration", None,
        )
    if name.split("/", 1)[0] not in provided_roots:
        provided = ", ".join(sorted(provided_roots))
        return DependencyReport(
            JS, declared, name, constraint, MISSING, None, False,
            f"the renderer import contract provides only {provided}, so {declared!r} can never be imported",
            None,
        )
    if constraint:
        return DependencyReport(
            JS, declared, name, constraint, MISMATCH, None, False,
            f"the renderer import contract provides {name!r} without a version, so the range {constraint!r} cannot be verified",
            None,
        )
    return DependencyReport(
        JS, declared, name, "", SATISFIED, None, True,
        "provided by the renderer import contract", None,
    )


def _python_report(declared: str, installed: Mapping[str, str]) -> DependencyReport:
    text = declared.strip()
    try:
        requirement = Requirement(text)
    except InvalidRequirement as exc:
        return DependencyReport(
            PYTHON, declared, text, "", INVALID, None, False,
            f"not a valid PEP 508 requirement: {exc}", None,
        )
    name = canonicalize_name(requirement.name)
    constraint = str(requirement.specifier)
    if requirement.url is not None or requirement.extras:
        return DependencyReport(
            PYTHON, declared, name, constraint, INVALID, installed.get(name), False,
            "a URL or extras requirement cannot be verified from installed distribution metadata",
            None,
        )
    if requirement.marker is not None and not requirement.marker.evaluate():
        return DependencyReport(
            PYTHON, declared, name, constraint, SATISFIED, installed.get(name), True,
            f"the environment marker {requirement.marker} does not apply on this host, so the requirement is inert",
            None,
        )
    version = installed.get(name)
    if version is None:
        return DependencyReport(
            PYTHON, declared, name, constraint, MISSING, None, True,
            f"{name} is not installed in this interpreter",
            f"install the declared requirement: pip install {text!r}",
        )
    try:
        parsed = Version(version)
    except InvalidVersion:
        return DependencyReport(
            PYTHON, declared, name, constraint, MISMATCH, version, False,
            f"installed {name} version {version!r} is not a valid version", None,
        )
    if not requirement.specifier.contains(parsed, prereleases=None):
        return DependencyReport(
            PYTHON, declared, name, constraint, MISMATCH, version, True,
            f"installed {name} {version} does not satisfy {constraint}",
            f"install a version satisfying {text!r}: pip install {text!r} (installed {name} {version})",
        )
    return DependencyReport(
        PYTHON, declared, name, constraint, SATISFIED, version, True,
        f"installed {name} {version}", None,
    )


def dependency_reports(
    dependencies: ElementDependencies,
    *,
    python_versions: Mapping[str, str] | None = None,
    provided_js_roots: frozenset[str] | None = None,
) -> list[DependencyReport]:
    """Report every declared dependency for one element, in declaration order.

    ``python_versions`` and ``provided_js_roots`` override the live environment
    facts for deterministic callers; the default reads this interpreter.
    """
    installed = installed_python_versions() if python_versions is None else python_versions
    roots = _provided_js_roots() if provided_js_roots is None else provided_js_roots
    reports = [_js_report(item, roots) for item in dependencies.js_packages]
    reports += [_python_report(item, installed) for item in dependencies.python_requirements]
    return reports


def all_satisfied(reports: Sequence[DependencyReport]) -> bool:
    """True when every reported dependency is satisfied."""
    return all(report.satisfied for report in reports)


def unsatisfied(reports: Sequence[DependencyReport]) -> list[DependencyReport]:
    """The unsatisfied dependencies, in report order, for a repair proposal."""
    return [report for report in reports if not report.satisfied]
