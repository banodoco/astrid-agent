"""``packs validate`` of an authoring folder whose earlier copy is installed.

An author installs a pack from their own folder, edits it and validates again.
The folder and the installed copy share one id; the check must read the folder
as the pack being checked, while a copy that came from somewhere else still
clashes with it.
"""

from __future__ import annotations

import contextlib
import io
import shutil
from pathlib import Path

import pytest

from astrid.core.pack import loader
from astrid.core.pack.cli import main as packs_cli_main
from astrid.core.pack.cli_basic import cmd_new

PACK_ID = "notes_demo"


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """A configured personal collection and an authoring folder, all inside the test."""
    home = tmp_path / "home"
    bundled = tmp_path / "bundled"
    work = tmp_path / "work"
    for folder in (home / "Astrid" / "packs", bundled, work):
        folder.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    monkeypatch.setattr(loader, "packs_root", lambda: bundled)
    author = work / PACK_ID
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cmd_new([PACK_ID, "--destination", str(author)]) == 0
    return {"home": home, "collection": home / "Astrid" / "packs", "author": author, "work": work}


def run(*argv: str) -> tuple[int, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            status = packs_cli_main(list(argv))
        except Exception as exc:  # noqa: BLE001 - the refusal text is what a person reads
            return 1, f"{exc}"
    return status, out.getvalue() + err.getvalue()


def bump(author: Path) -> None:
    manifest = author / "pack.yaml"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace("version: 0.1.0", "version: 0.2.0"),
                        encoding="utf-8")


def test_author_loop_new_validate_add_edit_validate_add(world: dict[str, Path]) -> None:
    author, collection = world["author"], world["collection"]
    assert run("validate", str(author))[0] == 0
    assert run("add", str(author), "--pack-id", PACK_ID, "--yes")[0] == 0
    assert (collection / PACK_ID / "pack.yaml").is_file()

    bump(author)
    status, out = run("validate", str(author))
    assert status == 0, out
    status, out = run("add", str(author), "--pack-id", PACK_ID, "--yes")
    assert status == 0, out
    assert "version: 0.2.0" in (collection / PACK_ID / "pack.yaml").read_text(encoding="utf-8")


def test_a_copy_installed_from_elsewhere_still_clashes(world: dict[str, Path]) -> None:
    author, collection, work = world["author"], world["collection"], world["work"]
    other = work / "other" / PACK_ID
    other.parent.mkdir()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cmd_new([PACK_ID, "--destination", str(other)]) == 0
    assert run("add", str(other), "--pack-id", PACK_ID, "--yes")[0] == 0

    status, out = run("validate", str(author))
    assert status != 0
    assert f"duplicate pack id '{PACK_ID}'" in out
    # A second, different copy never hides behind the first.
    assert run("validate", str(other))[0] == 0


def test_a_third_copy_in_another_configured_root_still_clashes(
    world: dict[str, Path], monkeypatch: pytest.MonkeyPatch,
) -> None:
    author, work = world["author"], world["work"]
    assert run("add", str(author), "--pack-id", PACK_ID, "--yes")[0] == 0
    extra = work / "shared-root"
    shutil.copytree(author, extra / PACK_ID)
    monkeypatch.setenv("ASTRID_PACKS_PATH", str(extra))

    status, out = run("validate", str(author))
    assert status != 0
    assert f"duplicate pack id '{PACK_ID}'" in out
