from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from scripts import gen_editor_extension_catalog as generator


def _write_editor_pack(root: Path, pack_id: str, entry: str) -> Path:
    path = root / pack_id
    (path / entry).parent.mkdir(parents=True, exist_ok=True)
    (path / entry).write_text("export default { activate() {} };\n", encoding="utf-8")
    (path / "pack.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 3,
                "id": pack_id,
                "name": pack_id.title(),
                "version": "1.0.0",
                # Admissible on purpose: discovery would admit these packs, so the
                # exclusion must come from the projection's own root, not from refusal.
                "pack_api": "2.3",
                "ui": {
                    pack_id: {
                        "type": "editor",
                        "entry": entry,
                        "target": "video-editor",
                        "compatibility": {"sdk": "1"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    return path


def _fixture_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "source"
    root = repo / "astrid/packs/rendering"
    files = {
        "ui/threejs-live-editor/extension.tsx": "export default { activate() {} };\n",
        "ui/video-editor/entry.json": '{"schema_version":1,"tool_id":"video-editor","host_entry":"video-editor"}\n',
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    (root / "pack.yaml").write_text(
        yaml.safe_dump(
            {
                "schema_version": 3,
                "pack_api": "2.3",
                "id": "rendering",
                "name": "Rendering",
                "version": "1.0.0",
                "ui": {
                    "threejs-live-editor": {
                        "type": "editor",
                        "entry": "ui/threejs-live-editor/extension.tsx",
                    },
                    "video-editor": {
                        "type": "tool",
                        "entry": "ui/video-editor/entry.json",
                        "target": "astrid",
                        "compatibility": {"host": "1"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    return repo


def test_v3_editor_projection_excludes_whole_tool_declarations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _fixture_repo(tmp_path)
    monkeypatch.setattr(generator, "BUNDLED_PACKS_ROOT", repo / "astrid/packs")

    generated = generator.generate(repo / "astrid/packs/rendering/editor/catalog.ts")

    assert generated.count("import editorExtension") == 1
    assert "ui/threejs-live-editor/extension" in generated
    assert "video-editor" not in generated
    assert "ui/video-editor/entry.json" not in generated


def test_installed_and_personal_packs_never_enter_the_bundled_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An installation's own packs must not change a committed build input."""
    repo = _fixture_repo(tmp_path)
    _write_editor_pack(tmp_path / "installed", "installed_demo", "ui/installed_demo/extension.tsx")
    _write_editor_pack(tmp_path / "home" / "Astrid" / "packs", "personal_demo", "ui/personal_demo/extension.tsx")
    monkeypatch.setattr(generator, "BUNDLED_PACKS_ROOT", repo / "astrid/packs")
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(tmp_path / "installed"))
    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    generated = generator.generate(repo / "astrid/packs/rendering/editor/catalog.ts")

    assert "installed_demo" not in generated
    assert "personal_demo" not in generated
    assert "packId: 'rendering'" in generated
    assert generated.count("import editorExtension") == 1
