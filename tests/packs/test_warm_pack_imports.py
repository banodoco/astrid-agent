"""Re-scanning a pack after its hooks run must preserve the correct import owner."""
import importlib.util
import sys
from types import ModuleType

import pytest

from astrid.pack_imports import ImportContract, check_pack_imports


@pytest.mark.parametrize("origin", ["local", "elsewhere", "mixed", "unknown", "installed"])
def test_warm_private_package_is_allowed_only_for_the_same_exclusive_owner(tmp_path, monkeypatch, origin):
    name = "_owner_review_private"
    root, foreign = tmp_path / "demo", tmp_path / "host"
    for parent in (root, foreign):
        (parent / name).mkdir(parents=True)
        (parent / name / "__init__.py").write_text("value = 1\n", encoding="utf-8")
    (root / "entry.py").write_text(f"from {name} import value\n", encoding="utf-8")
    manifest = {"id": "demo", "dependencies": {"packs": [], "python_requirements": []}}
    monkeypatch.syspath_prepend(str(root))

    def findings():
        return [(v.module, v.code) for v in check_pack_imports(root, contract=ImportContract(), manifest=manifest)]

    assert findings() == []
    if origin == "unknown":
        monkeypatch.setitem(sys.modules, name, ModuleType(name))
    else:
        source = foreign if origin == "elsewhere" else root
        spec = importlib.util.spec_from_file_location(name, source / name / "__init__.py")
        loaded = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, name, loaded)
        spec.loader.exec_module(loaded)
        if origin == "mixed":
            loaded.__path__.append(str(foreign / name))
        if origin == "installed":
            monkeypatch.syspath_prepend(str(foreign))

    expected = [] if origin == "local" else [(name, "shadowed_dependency")]
    assert findings() == expected
