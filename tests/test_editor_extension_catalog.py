from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from astrid.core.pack import (
    PackValidationError,
    load_pack_manifest,
    pack_editor_entry_paths,
)
from scripts.gen_editor_extension_catalog import (
    BUNDLED_PACKS_ROOT,
    DEFAULT_OUTPUT,
    _editor_entries,
    bundled_packs,
    generate,
)

PACK_ROOT = Path(__file__).resolve().parents[1] / "astrid" / "packs" / "rendering"
RECORDER_ROOT = PACK_ROOT.parent / "recorder"


def test_rendering_pack_declares_both_resolvable_v3_editor_entries() -> None:
    pack = load_pack_manifest(PACK_ROOT / "pack.yaml")

    assert pack.schema_version == "3"
    # video-editor is the core Tool surface the App host requires (M-64); it is a
    # whole Tool declaration, not an editor entry, so the editor set is unchanged.
    assert set(pack.ui) == {"threejs-live-editor", "transcript", "video-editor"}
    entries = _editor_entries(pack)
    assert set(entries) == {
        PACK_ROOT / "ui/threejs-live-editor/extension.tsx",
        PACK_ROOT / "ui/transcript/extension.tsx",
    }
    assert all(entry.is_file() for entry in entries)
    assert pack.ui["transcript"]["target"] == "video-editor"
    assert pack.ui["transcript"]["compatibility"] == {"sdk": "1"}


def test_generated_catalog_is_current_and_pack_derived() -> None:
    generated = generate(DEFAULT_OUTPUT)
    actual = DEFAULT_OUTPUT.read_text(encoding="utf-8")

    assert actual == generated
    assert "../ui/threejs-live-editor/extension" in actual
    assert "../ui/transcript/extension" in actual
    assert "../ui/recorder/extension" not in actual, "sibling packs are imported by alias, not relative path"
    assert "packId: 'rendering', entryPath: 'ui/transcript/extension.tsx'" in actual
    assert "'@astrid/packs/recorder/ui/recorder/extension'" in actual
    assert "packId: 'recorder', entryPath: 'ui/recorder/extension.tsx'" in actual
    assert actual.count("import editorExtension") == 3


def test_recorder_pack_declares_one_resolvable_v3_editor_entry() -> None:
    pack = load_pack_manifest(RECORDER_ROOT / "pack.yaml")

    assert pack.schema_version == "3"
    assert set(pack.ui) == {"recorder"}
    assert _editor_entries(pack) == (RECORDER_ROOT / "ui/recorder/extension.tsx",)
    assert pack.ui["recorder"]["target"] == "video-editor"
    assert pack.ui["recorder"]["compatibility"] == {"sdk": "1"}


def test_projection_reads_only_the_bundled_source_tree() -> None:
    """The catalog ships with the source, so every row must come from astrid/packs."""
    root = BUNDLED_PACKS_ROOT.resolve()
    packs = bundled_packs()

    assert all(pack.root.resolve().is_relative_to(root) for pack in packs)
    assert {"recorder", "rendering"} <= {pack.id for pack in packs}


def test_editor_entry_discovery_rejects_paths_outside_pack() -> None:
    pack = load_pack_manifest(PACK_ROOT / "pack.yaml")
    escaped = replace(
        pack,
        extensions={"editor": {"entries": ["../outside/extension.tsx"]}},
    )

    with pytest.raises(PackValidationError, match="must stay within the pack root"):
        pack_editor_entry_paths(escaped)
