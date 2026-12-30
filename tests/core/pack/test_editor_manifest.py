"""The editor-manifest rules, and the entry's imports, as ``packs validate`` applies them.

The cases in ``editor_manifest_vectors.json`` are the ones the App's checkout test runs
through its own ``validateManifest``; here they run through the rules ``packs validate``,
``packs add`` and the builder share. Where the App says no, this side must say no with
the words the vector gives.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from astrid.core.pack.editor_manifest import EDITOR_API_VERSION, RULES, manifest_problems
from astrid.core.pack.js_imports import exports_default, module_imports

VECTORS = json.loads((Path(__file__).with_name("editor_manifest_vectors.json")).read_text(encoding="utf-8"))
CASES = VECTORS["cases"]


def build(case: dict[str, Any]) -> dict[str, Any]:
    return {**VECTORS["base"], **case.get("patch", {})}


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_every_shared_case_gets_the_apps_verdict(case: dict[str, Any]) -> None:
    problems = manifest_problems(build(case))

    if case["ok"]:
        assert problems == []
    else:
        assert problems, "the App refuses this manifest, so must the rules here"
        assert any(case["say"] in problem for problem in problems), problems


@pytest.mark.parametrize("value", [2, 1.0, "1", True, None])
def test_the_api_version_is_the_integer_the_host_speaks(value: Any) -> None:
    problems = manifest_problems({**VECTORS["base"], "apiVersion": value})

    assert len(problems) == 1 and "apiVersion must be 1, written as an integer" in problems[0]


def test_the_api_version_is_required() -> None:
    manifest = dict(VECTORS["base"])
    del manifest["apiVersion"]

    assert EDITOR_API_VERSION == 1
    assert len(manifest_problems(manifest)) == 1


def test_a_float_that_is_a_whole_number_is_a_whole_number_to_the_settings_version() -> None:
    assert manifest_problems({**VECTORS["base"], "settingsSchema": {"version": 1.0}}) == []


def test_the_rules_file_is_complete() -> None:
    assert RULES["contribution_kinds"] and RULES["slot_names"] and set(RULES["placements"]) == {
        "panel", "inspectorSection", "assetDetailSection"}


ENTRY_IMPORTS = [
    ("import { a } from '@astrid/editor-sdk';", [("@astrid/editor-sdk", True, False)]),
    ("import './style.css';", [("./style.css", False, False)]),
    ("import type { A } from '@astrid/editor-sdk';", [("@astrid/editor-sdk", True, True)]),
    ("import { type A, b } from '@astrid/editor-sdk';", [("@astrid/editor-sdk", True, False)]),
    ("import manifest from './astrid-extension.json'\nexport default manifest", [("./astrid-extension.json", True, False)]),
    ("export * from './more';", [("./more", True, False)]),
    ("export { a as b } from './more';", [("./more", True, False)]),
    ("const lazy = import('./lazy');", [("./lazy", True, False)]),
    ("import a, * as ns from \"./both\";", [("./both", True, False)]),
]


@pytest.mark.parametrize("source,expected", ENTRY_IMPORTS)
def test_real_imports_are_found(source: str, expected: list[tuple[str, bool, bool]]) -> None:
    assert [(item.specifier, item.binds, item.type_only) for item in module_imports(source)] == expected


@pytest.mark.parametrize(
    "source",
    [
        "// import x from '@astrid/editor-sdk';",
        "/* import x from '@astrid/editor-sdk'; */",
        "/* a\n import x from '@astrid/editor-sdk'; \n*/ const a = 1;",
        "const text = \"import x from '@astrid/editor-sdk'\";",
        "const text = 'import x from \"@astrid/editor-sdk\"';",
        "const text = `import x from '@astrid/editor-sdk'`;",
        "const text = `a ${ b } import x from '@astrid/editor-sdk'`;",
        "const pattern = /import x from '@astrid\\/editor-sdk'/;",
        "const sdk = '@astrid/editor-sdk';\nconst x = a / b; // from '@astrid/editor-sdk'",
        "foo.import('@astrid/editor-sdk');",
        "const x = { import: '@astrid/editor-sdk' };",
    ],
)
def test_a_quoted_name_that_is_not_an_import_is_not_one(source: str) -> None:
    assert module_imports(source) == []


def test_an_import_after_comments_and_strings_is_still_found() -> None:
    source = "// first\nconst url = 'http://example.test/';\n/* two */ import x from '@astrid/editor-sdk';\n"

    assert [item.specifier for item in module_imports(source)] == ["@astrid/editor-sdk"]


@pytest.mark.parametrize(
    "source,expected",
    [
        ("export default defineExtension({});", True),
        ("const x = 1;\nexport { x as default };", True),
        ("export { x as y, z };", False),
        ("export const extension = 1;", False),
        ("// export default x", False),
        ("const s = 'export default x';", False),
    ],
)
def test_the_default_export_is_read_from_code(source: str, expected: bool) -> None:
    assert exports_default(source) is expected
