"""Pack import policy, exercised through the one checker both pack callers use.

Restored from the Plan 06 audit archive and retargeted from the deleted
``astrid.core.pack.check_pack_imports`` to ``astrid.pack_imports.check_pack_imports``.
Dropped (they belonged solely to the deleted duplicate, which also validated
``pack.yaml`` and host versions): missing-local-module, incompatible-version and
malformed-declaration cases; manifest and version validation now live in the loader.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from astrid import pack_imports
from astrid.core.pack import install, loader
from astrid.pack_imports import ImportContract, check_pack_imports

MANIFEST = {"id": "example", "dependencies": {}}


def _pack(root: Path, source: str) -> Path:
    root.mkdir(parents=True)
    (root / "entry.py").write_text(source, encoding="utf-8")
    (root / "helpers.py").write_text("value = 1\n", encoding="utf-8")
    return root


def test_both_pack_callers_use_the_one_checker() -> None:
    assert install.check_pack_imports is pack_imports.check_pack_imports
    assert loader.check_pack_imports is pack_imports.check_pack_imports


def test_check_pack_imports_accepts_local_modules(tmp_path: Path) -> None:
    root = _pack(tmp_path / "example", "from .helpers import value\n")
    assert check_pack_imports(root, contract=ImportContract(), manifest=MANIFEST) == []


@pytest.mark.parametrize(
    "statement",
    ["from astrid.sdk._private import value\n", "from astrid.sdk import _private\n"],
)
def test_check_pack_imports_rejects_private_sdk_imports(tmp_path: Path, statement: str) -> None:
    root = _pack(tmp_path / "example", statement)
    contract = ImportContract(sdk_names=frozenset({"dto"}))
    violations = check_pack_imports(root, contract=contract, manifest=MANIFEST)
    assert violations and {v.code for v in violations} == {"deep_import"}


def test_check_pack_imports_checks_public_sdk_inventory(tmp_path: Path) -> None:
    root = _pack(tmp_path / "example", "from astrid.sdk.missing import value\n")
    contract = ImportContract(sdk_names=frozenset({"dto"}))
    violations = check_pack_imports(root, contract=contract, manifest=MANIFEST)
    assert [v.code for v in violations] == ["deep_import"]
    assert check_pack_imports(
        _pack(tmp_path / "ok", "from astrid.sdk.dto import value\n"),
        contract=contract, manifest=MANIFEST) == []


@pytest.mark.parametrize("revision,compatible", [
    ("2379ab54aca522019ff4f869cfdf9375bdb56dfc", False),
    ("81dcf0b499217532140b3392b723b28575e6f7af", True),
], ids=["escaping-contract", "published-contract"])
def test_motion_pack_rendering_import_selector(tmp_path, revision, compatible):
    from astrid.core.element.project_packs import _check_imports

    # Exact shared helper from each immutable poms_packs revision. This is
    # the same rendering import gate used by installer default-pack prepare.
    fixture = Path(__file__).parent / "fixtures/installer" / f"motion-{revision}.tsx"
    root = tmp_path / "astrid_motion"
    relative = "rendering/elements/_shared/am.tsx"
    path = root / relative
    path.parent.mkdir(parents=True)
    path.write_bytes(fixture.read_bytes())
    outside = tmp_path / "rendering/shared/element_contracts.ts"
    outside.parent.mkdir(parents=True)
    outside.write_text("export const narrowParams = () => {};")
    if compatible:
        _check_imports(root, {relative: None})
    else:
        with pytest.raises(ValueError, match="Undeclared or escaping dependency"):
            _check_imports(root, {relative: None})
