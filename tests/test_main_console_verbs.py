"""`python -m astrid` must reach the console-routed verbs, as the installed `astrid` script does."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("verb, expected", [("packs", "Manage and validate Astrid packs")])
def test_python_dash_m_astrid_routes_console_verbs(verb, expected):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(filter(None, [str(ROOT), os.environ.get("PYTHONPATH")])))
    result = subprocess.run([sys.executable, "-m", "astrid", verb, "--help"], cwd=ROOT, env=env,
                            capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    assert expected in result.stdout
    assert "unknown command" not in result.stdout + result.stderr
