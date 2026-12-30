"""The install recipe a newcomer or an agent is given, followed as written.

Every recipe uses the interactive review: declining it installs and builds nothing,
accepting it installs exactly the group that was shown, and changing the source while
the review is open refuses the install. ``--yes`` appears only in prose that restricts
it to automation the owner has approved, never in a command.

Everything runs under an isolated HOME and packs root, from a folder that is not the
pack's, with the pack named by its full path.
"""

from __future__ import annotations

import contextlib
import io
import re
from pathlib import Path

import pytest

from astrid.core.pack import loader
from astrid.core.pack.cli import main as packs_cli_main
from astrid.core.pack.cli_basic import cmd_new
from astrid.core.pack.transaction import read_group

ROOT = Path(__file__).resolve().parents[3]
RECIPES = (
    "docs/packs/creating-packs.md",
    "docs/guides/create-a-pack.md",
    "astrid/core/resources/skills/pack-builder/SKILL.md",
    "astrid/packs/_core/docs/pack-builder/SKILL.md",
)
PACK_ID = "review_demo"


def commands(text: str) -> list[str]:
    """Every line inside a fenced block, with backslash continuations joined."""
    inside = False
    lines: list[str] = []
    for line in text.replace("\\\n", " ").splitlines():
        if line.startswith("```"):
            inside = not inside
        elif inside and line.strip():
            lines.append(line.strip())
    return lines


def installs(command: str) -> bool:
    return bool(re.search(r"\bpack\.cli add\b|\bpacks add\b", command)) and "--pack-id" in command


@pytest.mark.parametrize("recipe", RECIPES)
def test_no_recipe_command_skips_the_review(recipe: str) -> None:
    text = (ROOT / recipe).read_text(encoding="utf-8")
    adds = [line for line in commands(text) if installs(line)]

    assert adds, f"{recipe} shows no install command"
    assert not [line for line in adds if "--yes" in line]
    # The install command names the pack's folder in full; the server is never started in the same shell line.
    assert not [line for line in commands(text) if "npm run dev:local" in line and "&&" in line]
    prose = " ".join(text.split())
    assert "its own terminal" in prose or "separate terminal" in prose
    assert "--yes" in prose, f"{recipe} should say who may use --yes"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An isolated HOME and packs root, with the process somewhere other than the pack."""
    home = tmp_path / "home"
    elsewhere = tmp_path / "elsewhere"
    for folder in (home, elsewhere):
        folder.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    monkeypatch.setattr(loader, "packs_root", lambda: elsewhere)  # no bundled packs: nothing outside the test is read
    monkeypatch.chdir(elsewhere)
    source = tmp_path / "authoring" / PACK_ID
    source.parent.mkdir()
    with contextlib.redirect_stdout(io.StringIO()):
        assert cmd_new([PACK_ID, "--destination", str(source)]) == 0
    return source


def tree(root: Path) -> dict[str, bytes | None]:
    return {str(path.relative_to(root)): path.read_bytes() if path.is_file() else None for path in sorted(root.rglob("*"))}


def add(source: Path, root: Path, *extra: str) -> int:
    return packs_cli_main(["add", str(source), "--pack-id", PACK_ID, "--packs-root", str(root), *extra])


def test_declining_the_review_installs_nothing(world: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    root = tmp_path / "home" / "Astrid" / "packs"
    source_before = tree(world)
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "n")

    assert add(world, root) == 1

    assert len(prompts) == 1
    assert f"Pack: {PACK_ID}" in capsys.readouterr().out
    assert not root.exists() or not list(root.iterdir())
    # Only the transaction's own (empty) lock file may exist: no pack, no build, no record.
    assert [path.name for path in (tmp_path / "home").rglob("*") if path.is_file()] in ([], [".packs.transaction.lock"])
    assert tree(world) == source_before


def test_accepting_the_review_installs_the_pack_that_was_shown(world: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    root = tmp_path / "home" / "Astrid" / "packs"
    monkeypatch.setattr("builtins.input", lambda prompt: "y")

    assert add(world, root) == 0

    assert read_group(root).paths.keys() == {PACK_ID}
    assert f"Installed {PACK_ID}" in capsys.readouterr().out


def test_changing_the_source_during_the_review_refuses_the_install(world: Path, tmp_path: Path, monkeypatch, capsys) -> None:
    root = tmp_path / "home" / "Astrid" / "packs"

    def answer_after_an_edit(prompt: str) -> str:
        (world / "docs" / "SKILL.md").write_text("changed after it was reviewed\n", encoding="utf-8")
        return "y"

    monkeypatch.setattr("builtins.input", answer_after_an_edit)

    assert add(world, root) == 1

    assert "changed" in capsys.readouterr().err
    assert not root.exists() or not list(root.iterdir())

    # Reviewing the edited pack again installs it, and only then.
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert add(world, root) == 0
    assert (read_group(root).paths[PACK_ID] / "docs" / "SKILL.md").read_text(encoding="utf-8") == "changed after it was reviewed\n"


def test_the_generated_readme_names_the_pack_by_its_full_path_and_asks_for_the_review(tmp_path: Path) -> None:
    source = tmp_path / "my notes" / PACK_ID
    source.parent.mkdir()
    with contextlib.redirect_stdout(io.StringIO()):
        assert cmd_new([PACK_ID, "--destination", str(source), "--role", "ui"]) == 0
    readme = (source / "README.md").read_text(encoding="utf-8")
    assert "its own terminal" in " ".join(readme.split())
    adds = [line for line in commands(readme) if installs(line)]

    assert len(adds) == 1
    assert f"'{source.resolve()}'" in adds[0]
    assert "--yes" not in adds[0]


@pytest.mark.pack_build_tools
def test_declining_the_review_of_a_panel_pack_builds_and_installs_nothing(tmp_path: Path, monkeypatch, capsys) -> None:
    """The documented panel recipe, with the real pinned toolchain: the build waits for the answer."""
    import hashlib
    import json
    import os

    from astrid import pack_build
    from astrid.core.pack import transaction

    def sha(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    node, esbuild = Path(os.environ["ASTRID_BUILD_TEST_NODE"]), Path(os.environ["ASTRID_BUILD_TEST_ESBUILD"])
    shared = tmp_path / "shared-modules.json"
    shared.write_text(json.dumps({"shared_modules": {name: {} for name in sorted(pack_build._SINGLETONS)}}), encoding="utf-8")
    lock = tmp_path / "toolchain.json"
    lock.write_text(json.dumps({
        "version": 1, "node_path": str(node), "node_version": os.environ["ASTRID_BUILD_TEST_NODE_VERSION"], "node_sha256": sha(node),
        "esbuild_path": str(esbuild), "esbuild_version": "0.27.7", "esbuild_sha256": sha(esbuild), "shared_modules_lock": str(shared),
    }), encoding="utf-8")
    home, elsewhere = tmp_path / "home", tmp_path / "elsewhere"
    for folder in (home, elsewhere):
        folder.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    monkeypatch.setattr(loader, "packs_root", lambda: elsewhere)
    monkeypatch.chdir(elsewhere)
    source = tmp_path / "authoring" / PACK_ID
    source.parent.mkdir()
    with contextlib.redirect_stdout(io.StringIO()):
        assert cmd_new([PACK_ID, "--destination", str(source), "--role", "ui"]) == 0
    before = tree(source)
    root = home / "Astrid" / "packs"
    built: list[object] = []
    monkeypatch.setattr(transaction, "build_pack_assets", lambda request: built.append(request))
    monkeypatch.setattr("builtins.input", lambda prompt: "n")

    assert add(source, root, "--toolchain", str(lock)) == 1

    assert "Pack: " + PACK_ID in capsys.readouterr().out
    assert built == []
    assert not root.exists() or not list(root.iterdir())
    assert tree(source) == before
