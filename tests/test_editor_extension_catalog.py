from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from astrid.core.pack import (
    PackValidationError,
    discover_packs,
    load_pack_manifest,
    pack_editor_entry_paths,
)
from scripts import artifact_manifest
from scripts import gen_editor_extension_catalog as generator
from scripts.gen_editor_extension_catalog import DEFAULT_OUTPUT, _editor_entries, generate

PACK_ROOT = Path(__file__).resolve().parents[1] / "astrid" / "packs" / "rendering"
WORLDS_PACK_ROOT = (
    Path(__file__).resolve().parents[1] / "astrid" / "packs" / "threejs_worlds"
)


def test_rendering_and_worlds_packs_declare_resolvable_v3_editor_entries() -> None:
    pack = load_pack_manifest(PACK_ROOT / "pack.yaml")
    worlds = load_pack_manifest(WORLDS_PACK_ROOT / "pack.yaml")

    assert pack.schema_version == "3"
    # video-editor is the core Tool surface the App host requires (M-64); it is a
    # whole Tool declaration, not an editor entry, so the editor set is unchanged.
    assert set(pack.ui) == {"transcript", "video-editor"}
    entries = _editor_entries(pack)
    assert set(entries) == {PACK_ROOT / "ui/transcript/extension.tsx"}
    assert all(entry.is_file() for entry in entries)
    assert pack.ui["transcript"]["target"] == "video-editor"
    assert pack.ui["transcript"]["compatibility"] == {"sdk": "1"}

    # The Three.js Live Editor is owned by the removable threejs_worlds pack.
    assert worlds.schema_version == "3"
    assert set(worlds.ui) == {"threejs-live-editor"}
    worlds_entries = _editor_entries(worlds)
    assert set(worlds_entries) == {
        WORLDS_PACK_ROOT / "ui/threejs-live-editor/extension.tsx"
    }
    assert all(entry.is_file() for entry in worlds_entries)
    assert worlds.ui["threejs-live-editor"]["target"] == "video-editor"
    assert worlds.ui["threejs-live-editor"]["compatibility"] == {"sdk": "1"}


def test_generated_catalog_is_current_and_pack_derived() -> None:
    generated = generate(DEFAULT_OUTPUT)
    actual = DEFAULT_OUTPUT.read_text(encoding="utf-8")

    assert actual == generated
    assert (
        "@astrid/packs/threejs_worlds/ui/threejs-live-editor/extension" in actual
    )
    assert "../ui/transcript/extension" in actual
    assert "packId: 'rendering', entryPath: 'ui/transcript/extension.tsx'" in actual
    assert (
        "packId: 'threejs_worlds', entryPath: 'ui/threejs-live-editor/extension.tsx'"
        in actual
    )
    assert actual.count("import editorExtension") == 2


def test_editor_entry_discovery_rejects_paths_outside_pack() -> None:
    pack = load_pack_manifest(PACK_ROOT / "pack.yaml")
    escaped = replace(
        pack,
        extensions={"editor": {"entries": ["../outside/extension.tsx"]}},
    )

    with pytest.raises(PackValidationError, match="must stay within the pack root"):
        pack_editor_entry_paths(escaped)


def _editor_pack(root: Path, pack_id: str, key: str, entry: str) -> None:
    pack_root = root / "astrid" / "packs" / pack_id
    (pack_root / entry).parent.mkdir(parents=True, exist_ok=True)
    (pack_root / entry).write_text("export default { activate() {} };\n", encoding="utf-8")
    (pack_root / "pack.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 3,
                "pack_api": "2.3",
                "id": pack_id,
                "name": pack_id,
                "version": "1.0.0",
                "ui": {key: {"type": "editor", "entry": entry}},
            }
        ),
        encoding="utf-8",
    )


@pytest.mark.parametrize("worlds_present", [False, True])
def test_catalog_and_artifact_manifest_regenerate_with_worlds_omitted_or_present(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, worlds_present: bool
) -> None:
    # Generated from sources alone: removing the pack directory is the only
    # difference, and neither generator needs a hand edit to cope with it.
    _editor_pack(tmp_path, "rendering", "transcript", "ui/transcript/extension.tsx")
    if worlds_present:
        _editor_pack(
            tmp_path,
            "threejs_worlds",
            "threejs-live-editor",
            "ui/threejs-live-editor/extension.tsx",
        )
    monkeypatch.setattr(
        generator, "discover_packs", lambda: discover_packs(tmp_path / "astrid/packs")
    )

    catalog = generator.generate(tmp_path / "astrid/packs/rendering/editor/catalog.ts")
    manifest = artifact_manifest.build(
        tmp_path, ["astrid/packs/threejs_worlds/ui/**/*.tsx", "astrid/packs/threejs_worlds/pack.yaml"]
    )["artifacts"]

    assert "../ui/transcript/extension" in catalog
    assert ("threejs_worlds" in catalog) is worlds_present
    assert catalog.count("import editorExtension") == (2 if worlds_present else 1)
    assert (
        "astrid/packs/threejs_worlds/ui/threejs-live-editor/extension.tsx" in manifest
    ) is worlds_present
    assert ("astrid/packs/threejs_worlds/pack.yaml" in manifest) is worlds_present


def test_committed_artifact_manifest_is_current() -> None:
    assert artifact_manifest.check() == []
