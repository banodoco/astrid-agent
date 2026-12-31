"""A declared ``format_version`` and the version marker in its schema must agree.

``documents.<format>.format_version`` in ``pack.yaml`` names the version of the data the
pack writes; the schema's marker constant (``<pack_id>.<format>/v<N>``) is what stored
documents carry. When both exist and differ, a document passes the schema while the
pack's manifest says another version, so ``packs validate`` refuses the pack.
"""

from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path

import pytest
import yaml

from astrid.core.pack import loader
from astrid.core.pack.cli_basic import cmd_new
from astrid.core.pack.validate import validate_pack

PACK_ID = "versioned_demo"


@pytest.fixture
def pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("ASTRID_PACKS_PATH", "")
    monkeypatch.setattr(loader, "packs_root", lambda: tmp_path / "bundled")
    destination = tmp_path / "work" / PACK_ID
    destination.parent.mkdir(parents=True)
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        assert cmd_new([PACK_ID, "--destination", str(destination), "--role", "ui"]) == 0
    return destination


def set_format_version(root: Path, value: object) -> None:
    path = root / "pack.yaml"
    manifest = yaml.safe_load(path.read_text(encoding="utf-8"))
    manifest["documents"]["note"]["format_version"] = value
    path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")


def set_marker(root: Path, marker: str | None) -> None:
    path = root / "schemas" / "note.schema.json"
    schema = json.loads(path.read_text(encoding="utf-8"))
    if marker is None:
        del schema["properties"]["schema"]["const"]
    else:
        schema["properties"]["schema"]["const"] = marker
    path.write_text(json.dumps(schema, indent=2), encoding="utf-8")


def test_the_generated_declaration_agrees_with_its_marker(pack: Path) -> None:
    assert validate_pack(pack)[0] == []


def test_a_declared_version_that_differs_from_the_marker_is_refused(pack: Path) -> None:
    set_format_version(pack, 2)

    errors, _ = validate_pack(pack)

    assert len(errors) == 1
    assert f"documents.note" in errors[0]
    assert "format_version 2" in errors[0] and f"'{PACK_ID}.note/v1'" in errors[0]
    assert "change format_version to 1" in errors[0] and "or the marker to v2" in errors[0]


def test_a_marker_that_differs_from_the_declared_version_is_refused(pack: Path) -> None:
    set_marker(pack, f"{PACK_ID}.note/v3")

    errors, _ = validate_pack(pack)

    assert len(errors) == 1 and "format_version 1" in errors[0] and "v3" in errors[0]


def test_a_schema_without_a_versioned_marker_is_not_held_to_one(pack: Path) -> None:
    set_marker(pack, None)
    set_format_version(pack, 7)

    assert validate_pack(pack)[0] == []


def test_a_constant_that_names_another_kind_is_not_this_kinds_marker(pack: Path) -> None:
    set_marker(pack, "other.note/v9")

    assert validate_pack(pack)[0] == []
