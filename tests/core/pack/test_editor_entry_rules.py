"""The one editor-entry rule set, as `packs validate` and `packs add` both apply it.

A pack outside Astrid's own ``astrid/packs/`` names one ``.tsx`` entry, keeps exactly
one extension manifest beside it and imports that manifest instead of repeating it —
the pin the App's installed loader checks. A pack under ``astrid/packs/`` is compiled
by the App's build from this checkout and is left alone. Nothing here runs pack code.

The starter is the file other people copy, so the first test reads the pack
``packs new --role ui`` writes rather than a hand-built fixture.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
from typing import Any, Callable

import pytest
import yaml

from astrid.core.pack import loader
from astrid.core.pack.cli_basic import cmd_new
from astrid.core.pack.cli_manage import _editor_build
from astrid.core.pack.document_kinds import find_document_kind
from astrid.core.pack.document_schema import check_document, subset_problems
from astrid.core.pack.editor_entry import read_editor_entry, uses_installed_rules
from astrid.core.pack.install import PackInstallError
from astrid.core.pack.validate import validate_pack

REPO_ROOT = Path(__file__).resolve().parents[3]
BUNDLED_RECORDER = REPO_ROOT / "astrid" / "packs" / "recorder"
PACK_ID = "panel_demo"
ENTRY = "ui/editor/extension.tsx"
MANIFEST = "ui/editor/astrid-extension.json"


@pytest.fixture
def panel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The pack `packs new --role ui` writes, with every pack root inside the test."""
    home = tmp_path / "home"
    bundled = tmp_path / "bundled"
    collection = tmp_path / "packs"
    for folder in (home, bundled, collection):
        folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    monkeypatch.setattr(loader, "packs_root", lambda: bundled)
    destination = collection / PACK_ID
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cmd_new([PACK_ID, "--destination", str(destination), "--role", "ui"]) == 0
    return destination


def rules(root: Path, *, installed: bool = True) -> tuple[Any, list[str]]:
    """The editor-entry rules for *root*, as a caller that knows its route applies them."""
    data = yaml.safe_load((root / "pack.yaml").read_text(encoding="utf-8"))
    return read_editor_entry(root, data, installed=installed)


def rewrite_manifest(root: Path, **fields: Any) -> None:
    """Set or (with None) remove fields from the sidecar manifest."""
    path = root / MANIFEST
    manifest = json.loads(path.read_text(encoding="utf-8"))
    for key, value in fields.items():
        if value is None:
            manifest.pop(key, None)
        else:
            manifest[key] = value
    path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")


def rewrite_entry(root: Path, change: Callable[[str], str]) -> None:
    path = root / ENTRY
    path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")


def rewrite_manifest_yaml(root: Path, change: Callable[[str], str]) -> None:
    path = root / "pack.yaml"
    path.write_text(change(path.read_text(encoding="utf-8")), encoding="utf-8")


def test_the_generated_panel_passes_the_installed_rules(panel: Path) -> None:
    entry, problems = rules(panel)

    assert problems == []
    assert entry is not None
    assert entry.entry == ENTRY
    assert entry.manifest_path == panel / MANIFEST
    assert entry.manifest is not None
    assert entry.manifest["id"] == f"{PACK_ID}.panel"
    assert uses_installed_rules(panel) is True
    # The pack the starter writes is one `packs add` would also build.
    assert _editor_build(panel) == {"entry": ENTRY, "extension_manifest": entry.manifest}


def test_the_generated_data_matches_the_format_the_starter_declares(panel: Path) -> None:
    """The sample the pack ships is data the declared kind accepts, not a copy of it."""
    declaration = find_document_kind(f"{PACK_ID}.note", extra_pack_roots=(panel.parent,))
    assert declaration is not None
    assert declaration.format_version == 1
    assert declaration.schema_path == panel / "schemas" / "note.schema.json"

    schema = declaration.schema
    assert subset_problems(schema) == []
    example = json.loads((panel / "examples" / "note.json").read_text(encoding="utf-8"))
    assert check_document(schema, example) is None
    assert example["schema"] == f"{PACK_ID}.note/v1"
    # The same format refuses a note whose marker or items are wrong, by field.
    assert check_document(schema, dict(example, schema="other.note/v1")).path == "schema"
    assert check_document(schema, {**example, "items": [{"id": "a", "text": "t"}]}).path == "items[0].done"


def test_a_bundled_pack_is_left_to_the_app_build() -> None:
    """Under astrid/packs/ the App's own build is the judge; these rules say nothing."""
    assert uses_installed_rules(BUNDLED_RECORDER) is False
    # Nonsense that every rule below refuses, under the bundled root: no problems here.
    assert read_editor_entry(
        BUNDLED_RECORDER,
        {"ui": {"editor": {"type": "editor", "entry": "ui/editor/extension.ts"}}},
        installed=uses_installed_rules(BUNDLED_RECORDER),
    ) == (None, [])


def test_a_pack_without_an_editor_entry_is_valid(panel: Path) -> None:
    manifest = yaml.safe_load((panel / "pack.yaml").read_text(encoding="utf-8"))
    del manifest["ui"]
    (panel / "pack.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    entry, problems = rules(panel)

    assert (entry, problems) == (None, [])
    errors, _warnings = validate_pack(panel)
    assert errors == []


def test_packs_validate_reports_the_rule_function_verbatim(panel: Path) -> None:
    """One source of truth: `packs validate` says what the rule function says."""
    rewrite_manifest(panel, publisher=None)

    _entry, problems = rules(panel)
    errors, _warnings = validate_pack(panel)

    assert len(problems) == 1
    assert errors == [f"pack.yaml: {problems[0]}"]


REFUSALS: list[tuple[str, Callable[[Path], None], str]] = [
    (
        "entry is not .tsx",
        lambda root: (
            rewrite_manifest_yaml(root, lambda t: t.replace(ENTRY, ENTRY[:-4] + ".ts")),
            (root / ENTRY).rename(root / (ENTRY[:-4] + ".ts")),
        ),
        "entry must be a relative .tsx path",
    ),
    (
        "two editor entries",
        lambda root: rewrite_manifest_yaml(
            root,
            lambda t: t.replace(
                "ui:\n  editor:\n",
                "ui:\n  notes:\n    type: editor\n    entry: " + ENTRY + "\n  editor:\n",
            ),
        ),
        "ui declares more than one editor entry",
    ),
    ("no manifest beside the entry", lambda root: (root / MANIFEST).unlink(), "needs exactly one extension manifest"),
    (
        "two manifests beside the entry",
        lambda root: (root / "ui" / "editor" / "extension.json").write_text("{}", encoding="utf-8"),
        "more than one extension manifest",
    ),
    ("manifest is not JSON", lambda root: (root / MANIFEST).write_text("{oops", encoding="utf-8"), "is not valid JSON"),
    ("manifest is not an object", lambda root: (root / MANIFEST).write_text('["x"]', encoding="utf-8"), "must be a JSON object"),
    ("no publisher", lambda root: rewrite_manifest(root, publisher=None), "publisher is required"),
    ("blank publisher", lambda root: rewrite_manifest(root, publisher="   "), "publisher is required"),
    ("no license", lambda root: rewrite_manifest(root, license=None), "license is required"),
    ("apiVersion 2", lambda root: rewrite_manifest(root, apiVersion=2), "apiVersion must be 1"),
    ("apiVersion 1.0", lambda root: rewrite_manifest(root, apiVersion=1.0), "apiVersion must be 1, written as an integer"),
    (
        "the same contribution twice",
        lambda root: rewrite_manifest(
            root, contributions=[{"id": f"{PACK_ID}.view", "kind": "panel"}] * 2
        ),
        "twice for kind 'panel'",
    ),
    (
        "a panel placed in the sidebar",
        lambda root: rewrite_manifest(
            root, contributions=[{"id": f"{PACK_ID}.view", "kind": "panel", "placement": "sidebar"}]
        ),
        "placement must be one of: asset-panel",
    ),
    (
        "a contribution of an unknown kind",
        lambda root: rewrite_manifest(root, contributions=[{"id": f"{PACK_ID}.view", "kind": "sidebar"}]),
        "unknown kind 'sidebar'",
    ),
    (
        "a contribution id with a space",
        lambda root: rewrite_manifest(root, contributions=[{"id": "two words", "kind": "panel"}]),
        "contribution 'two words'",
    ),
    ("blank label", lambda root: rewrite_manifest(root, label="  "), "label must be non-blank"),
    ("id is not a dotted id", lambda root: rewrite_manifest(root, id=f"{PACK_ID} panel"), "manifest id"),
    ("version is not a version", lambda root: rewrite_manifest(root, version="v1"), "manifest version"),
    ("contributions is not a list", lambda root: rewrite_manifest(root, contributions={}), "contributions must be a list"),
    (
        "manifest targets another host",
        lambda root: rewrite_manifest_yaml(
            root, lambda t: t.replace("    target: video-editor\n", "    target: astrid\n")
        ),
        "must be 'video-editor' or omitted",
    ),
    (
        "manifest declares another SDK line",
        lambda root: rewrite_manifest_yaml(
            root, lambda t: t.replace("      sdk: '1'\n", "      sdk: '2'\n")
        ),
        "must be omitted or {'sdk': '1'}",
    ),
    (
        "entry does not import the editor SDK",
        lambda root: rewrite_entry(root, lambda t: t.replace("@astrid/editor-sdk", "./notes")),
        "must import the editor SDK",
    ),
    (
        "entry has no default export",
        lambda root: rewrite_entry(root, lambda t: t.replace("export default defineExtension", "export const extension = defineExtension")),
        "must default-export the extension",
    ),
    (
        "entry names the editor SDK only in a comment",
        lambda root: rewrite_entry(
            root, lambda t: t.replace("from '@astrid/editor-sdk';", "from './notes'; // '@astrid/editor-sdk'")
        ),
        "must import the editor SDK",
    ),
    (
        "entry names its default export only in a comment",
        lambda root: rewrite_entry(
            root,
            lambda t: t.replace(
                "export default defineExtension", "// export default defineExtension\nexport const extension = defineExtension"
            ),
        ),
        "must default-export the extension",
    ),
    (
        "entry names its manifest only in a comment",
        lambda root: rewrite_entry(
            root,
            lambda t: t.replace(
                "import extensionManifest from './astrid-extension.json';",
                "// import extensionManifest from './astrid-extension.json';",
            ).replace("extensionManifest as unknown as ExtensionManifest", "{} as ExtensionManifest"),
        ),
        "must import its manifest from 'astrid-extension.json'",
    ),
    (
        "entry repeats the manifest instead of importing it",
        lambda root: rewrite_entry(
            root,
            lambda t: t.replace("import extensionManifest from './astrid-extension.json';\n", "").replace(
                "extensionManifest as unknown as ExtensionManifest", "{} as ExtensionManifest"
            ),
        ),
        "must import its manifest from 'astrid-extension.json'",
    ),
]


@pytest.mark.parametrize("name,change,expected", REFUSALS, ids=[case[0] for case in REFUSALS])
def test_every_refusal_names_the_same_reason_to_both_callers(
    panel: Path, name: str, change: Callable[[Path], None], expected: str
) -> None:
    change(panel)

    entry, problems = rules(panel)
    assert entry is None
    assert len(problems) == 1, problems
    assert expected in problems[0]

    # `packs add` refuses it with the same words, before anything is staged.
    with pytest.raises(PackInstallError) as refused:
        _editor_build(panel)
    assert refused.value.code == "invalid_request"
    assert problems[0] in str(refused.value)

    # `packs validate` refuses the same pack. Where canonical admission has nothing
    # to say, it is these exact words (see the verbatim test above); where the file
    # it names is already a missing declared resource, admission refuses it first.
    errors, _warnings = validate_pack(panel)
    assert errors
