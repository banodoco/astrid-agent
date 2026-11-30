from __future__ import annotations

import os
import subprocess
import sys


def test_importing_worker_does_not_import_generic_host():
    env = os.environ.copy()
    repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    env["PYTHONPATH"] = os.pathsep.join(
        path for path in (repo_root, env.get("PYTHONPATH", "")) if path
    )
    result = subprocess.run(
        [sys.executable, "-c", (
            "import sys; import astrid.core.execution.generic_host_worker; "
            "assert 'astrid.core.execution.generic_host' not in sys.modules"
        )],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
