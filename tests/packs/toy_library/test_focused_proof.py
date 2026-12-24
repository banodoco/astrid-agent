"""The hosted router reads declarations, not pack names or arbitrary commands."""
import json
import runpy
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
ROUTER = runpy.run_path(str(ROOT / ".github/focused-proof.py"))


def test_real_declarations_route_each_declared_file_and_node_only():
    declared = ROUTER["engine_deps_files"](ROOT)
    uses = ROUTER["uses_engine_deps"]
    toy = "tests/packs/toy_library/test_engine_deps.py"
    dials = "tests/packs/dials/test_dial_library_binding.py"
    for selector in (toy, toy + "::test_toy_pack_runs_with_cpu_engine_dependencies", dials):
        assert uses(selector, declared)
    # An undeclared file of a pack that declares another one stays in the ordinary lane.
    assert not uses("tests/packs/toy_library/test_library_intent.py", declared)
    assert not uses("tests/packs/toy_library/test_focused_proof.py", declared)


@pytest.mark.parametrize("value", [
    {"engine_deps": ["../dials/test_dial_loader.py"]},
    {"engine_deps": ["/tmp/test.py"]},
    {"engine_deps": ["test_engine.py::test_one"]},
    {"engine_deps": ["missing.py"]},
    {"engine_deps": ["test_engine.py --help"]},
    {"engine_deps": ["test_engine.py"], "command": ["anything"]},
    {"engine_deps": "test_engine.py"},
])
def test_bad_declaration_refuses_instead_of_falling_back(tmp_path, value):
    pack = tmp_path / "tests/packs/another_pack"
    pack.mkdir(parents=True)
    (pack / "test_engine.py").touch()
    (pack / "focused-proof.json").write_text(json.dumps(value))
    with pytest.raises(ValueError):
        ROUTER["engine_deps_files"](tmp_path)


def test_another_pack_needs_only_a_data_declaration(tmp_path):
    pack = tmp_path / "tests/packs/another_pack"
    pack.mkdir(parents=True)
    (pack / "test_engine.py").touch()
    (pack / "focused-proof.json").write_text('{"engine_deps": ["test_engine.py"]}')
    declared = ROUTER["engine_deps_files"](tmp_path)
    assert declared == {"tests/packs/another_pack/test_engine.py"}
    assert ROUTER["uses_engine_deps"]("tests/packs/another_pack/test_engine.py::test_one", declared)
