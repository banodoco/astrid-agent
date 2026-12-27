"""Element dependency tracking: declared vs importable, with a tested repair proposal."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import yaml

from astrid.core.element import cli
from astrid.core.element.dependencies import (
    MISSING,
    MISMATCH,
    SATISFIED,
    all_satisfied,
    dependency_reports,
    installed_python_versions,
    unsatisfied,
)
from astrid.core.element.schema import ElementDependencies
from tests.helpers.cli_runner import run_cli

# The renderer import contract the element compiler enforces.
PROVIDED_JS = frozenset({"react", "remotion", "@astrid-rendering"})


def _reports(dependencies: ElementDependencies, *, python_versions=None):
    return dependency_reports(
        dependencies,
        python_versions=python_versions if python_versions is not None else {},
        provided_js_roots=PROVIDED_JS,
    )


def test_satisfied_python_and_js_are_reported_satisfied() -> None:
    reports = _reports(
        ElementDependencies(js_packages=("react",), python_requirements=("pyyaml>=6",)),
        python_versions={"pyyaml": "6.0.5"},
    )
    assert [(r.ecosystem, r.status) for r in reports] == [("js", SATISFIED), ("python", SATISFIED)]
    assert all_satisfied(reports)
    assert unsatisfied(reports) == []
    assert reports[1].installed == "6.0.5"
    assert reports[1].constraint == ">=6"


def test_missing_python_dependency_is_missing_and_proposes_an_install() -> None:
    (report,) = _reports(ElementDependencies(python_requirements=("astrid-dep-absent==1.0",)))
    assert report.status == MISSING
    assert report.installed is None
    assert report.fixable
    # The smallest concrete repair names the exact declared requirement.
    assert report.repair == "install the declared requirement: pip install 'astrid-dep-absent==1.0'"
    assert not all_satisfied([report])


def test_version_mismatch_is_mismatch_and_proposes_a_satisfying_install() -> None:
    (report,) = _reports(
        ElementDependencies(python_requirements=("pyyaml>=9999",)),
        python_versions={"pyyaml": "6.0.5"},
    )
    assert report.status == MISMATCH
    assert report.installed == "6.0.5"
    assert report.constraint == ">=9999"
    assert report.fixable
    assert "pip install 'pyyaml>=9999'" in report.repair
    assert "installed pyyaml 6.0.5" in report.repair


def test_url_requirement_is_unfixable_and_truthfully_reasoned() -> None:
    (report,) = _reports(
        ElementDependencies(
            python_requirements=("astrid-dep @ https://example.invalid/astrid_dep-1.0-py3-none-any.whl",)
        )
    )
    assert report.status != SATISFIED
    assert not report.fixable
    assert report.repair is None
    assert "cannot be verified" in report.reason


def test_js_package_outside_the_renderer_contract_is_unfixable() -> None:
    (report,) = _reports(ElementDependencies(js_packages=("three",)))
    assert report.status == MISSING
    assert not report.fixable
    assert report.repair is None
    assert "renderer import contract provides only" in report.reason


def test_js_version_range_cannot_be_verified_against_an_unversioned_contract() -> None:
    (report,) = _reports(ElementDependencies(js_packages=("react@^18",)))
    assert report.status == MISMATCH
    assert report.name == "react"
    assert report.constraint == "^18"


def test_inapplicable_marker_requirement_is_inert_not_a_failure() -> None:
    reports = _reports(
        ElementDependencies(python_requirements=('pyyaml>=6; python_version < "3"',)),
        python_versions={"pyyaml": "6.0.5"},
    )
    assert reports[0].status == SATISFIED
    assert "does not apply" in reports[0].reason


def test_installed_python_versions_reads_this_interpreter() -> None:
    versions = installed_python_versions()
    assert versions.get("pyyaml")  # the interpreter running these tests has PyYAML


def _write_pack(root: Path) -> Path:
    """A v3 pack declaring one satisfied and one unsatisfied element."""
    pack_root = root / "demo"
    pack_root.mkdir(parents=True)
    rendering: dict[str, object] = {}
    for element_id, dependencies in (
        ("glow", {"js_packages": ["react"], "python_requirements": ["PyYAML>=6"]}),
        (
            "broken",
            {
                "js_packages": ["three"],
                "python_requirements": ["astrid-dep-absent==1.0", "PyYAML>=9999"],
            },
        ),
    ):
        element_root = pack_root / "rendering" / "elements" / "widgets" / element_id
        element_root.mkdir(parents=True)
        (element_root / "component.tsx").write_text(
            "export default function Widget() { return null; }\n", encoding="utf-8"
        )
        (element_root / "element.yaml").write_text(
            yaml.safe_dump(
                {
                    "id": element_id,
                    "kind": "widget",
                    "pack_id": "demo",
                    "metadata": {"label": element_id},
                    "schema": {"type": "object"},
                    "defaults": {},
                    "dependencies": dependencies,
                },
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        rendering[f"widgets/{element_id}"] = {
            "type": "element",
            "path": f"rendering/elements/widgets/{element_id}/element.yaml",
        }
    (pack_root / "pack.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 3,
                "id": "demo",
                "name": "Demo Pack",
                "version": "0.1.0",
                "pack_api": "2.3",
                "documentation": {"kind": "none", "reason": "element deps test pack"},
                "extensions": {"elements": {"kinds": [{"id": "widgets", "singular": "widget"}]}},
                "rendering": rendering,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return pack_root


def _capture(argv):
    result = run_cli(cli.main, argv)
    return result.exit_code, result.stdout, result.stderr


def test_cli_deps_reports_satisfied_with_zero_exit() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        pack_root = _write_pack(Path(tmp))
        code, stdout, stderr = _capture(
            ["--pack-root", str(pack_root), "deps", "widget", "glow", "--json"]
        )
        assert code == 0, stderr
        payload = json.loads(stdout)
        assert payload["satisfied"] is True
        (record,) = payload["elements"]
        assert record["id"] == "glow"
        assert record["pack_id"] == "demo"
        assert [dep["status"] for dep in record["dependencies"]] == ["satisfied", "satisfied"]


def test_cli_deps_fails_truthfully_and_proposes_repairs_for_unsatisfied() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        pack_root = _write_pack(Path(tmp))
        code, stdout, stderr = _capture(
            ["--pack-root", str(pack_root), "deps", "widget", "broken", "--json"]
        )
        assert code != 0, stderr
        payload = json.loads(stdout)
        assert payload["satisfied"] is False
        (record,) = payload["elements"]
        by_name = {dep["name"]: dep for dep in record["dependencies"]}
        assert by_name["astrid-dep-absent"]["status"] == MISSING
        assert by_name["astrid-dep-absent"]["repair"].startswith("install the declared requirement:")
        assert by_name["pyyaml"]["status"] == MISMATCH
        assert "pip install 'PyYAML>=9999'" in by_name["pyyaml"]["repair"]
        assert by_name["three"]["status"] == MISSING
        assert by_name["three"]["fixable"] is False


def test_cli_deps_over_a_pack_exits_non_zero_when_any_element_is_unsatisfied() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        pack_root = _write_pack(Path(tmp))
        code, stdout, stderr = _capture(
            ["--pack-root", str(pack_root), "deps", "--pack", "demo", "--json"]
        )
        assert code != 0, stderr
        payload = json.loads(stdout)
        assert {record["id"] for record in payload["elements"]} == {"glow", "broken"}
        assert payload["satisfied"] is False


def test_cli_deps_text_output_names_the_repair() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        pack_root = _write_pack(Path(tmp))
        code, stdout, stderr = _capture(
            ["--pack-root", str(pack_root), "deps", "widget", "broken"]
        )
        assert code != 0, stderr
        assert "UNSATISFIED" in stdout
        assert "repair:" in stdout
        assert "astrid-dep-absent" in stdout
