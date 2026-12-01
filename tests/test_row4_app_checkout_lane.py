import os
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
APP_TESTS = "tests/editing_conformance/test_agent_writes_open_in_app.py"
AGENT_TESTS = "tests/editing_conformance/test_fixture_loader.py"


def test_row4_requires_explicit_app_checkout_selection(tmp_path):
    app = tmp_path / "empty-app"
    app.mkdir()
    env = dict(os.environ, ASTRID_APP_ROOT=str(app))
    env.pop("ASTRID_APP_NODE", None)
    env.pop("PYTEST_ADDOPTS", None)
    pytest_args = [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"]

    default = subprocess.run(
        [*pytest_args, APP_TESTS, AGENT_TESTS],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert default.returncode == 0, default.stdout + default.stderr
    assert f"DESELECTED {APP_TESTS}::test_saved_refresh_parser_mutations" in default.stdout

    selected = subprocess.run(
        [*pytest_args, "-m", "app_checkout", f"{APP_TESTS}::test_saved_refresh_parser_mutations"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60,
    )
    assert selected.returncode == 1, selected.stdout + selected.stderr
    assert f"App node_modules missing: {app / 'node_modules'}" in selected.stdout
