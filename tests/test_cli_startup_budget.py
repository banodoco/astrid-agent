"""Start-up budget proof for the launcher help path (Plan 54 ``SP-27``).

``astrid --help`` is the top-level command contract, so it must stay cheap: it
must not run a full pack discovery (about 1.7 s: a 0.3 s import plus a 1.4 s
scan) just to print usage. This test runs the real launcher under
``python -X importtime`` and asserts the named heavy modules stay out of the
import trace, and — on CI — that the import work stays inside the card's plain
``--help`` budget. The ``generate --help`` half of the card (lazy ``filelock``,
``asyncio``, ``placement`` and ``urllib.request`` in ``astrid/core/generation/cli.py``)
is tracked separately and is not asserted here yet.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Heavy stacks the plain launcher help must not pull in (Plan 54 SP-27).
_FORBIDDEN_ON_HELP = ("astrid.core.pack", "jsonschema", "yaml")

_PLAIN_HELP = "import astrid.omp_agent as m; raise SystemExit(m.main(['--help']))"

# Card budget: plain `--help` under 300 ms on CI (import work, not interpreter start).
_PLAIN_HELP_SELF_US = 300_000


def _importtrace(script: str) -> tuple[list[str], int, str]:
    """Run ``script`` under ``python -X importtime``; return modules, self-us and stdout."""
    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", script],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert result.returncode == 0, result.stderr
    modules: list[str] = []
    self_us = 0
    for line in result.stderr.splitlines():
        if not line.startswith("import time:") or line.startswith("import time: self"):
            continue
        head, sep, name = line.rpartition("|")
        if not sep:
            continue
        modules.append(name.strip())
        try:
            self_us += int(head.split(":")[1].split("|")[0])
        except (IndexError, ValueError):
            pass
    return modules, self_us, result.stdout


def test_launcher_help_skips_pack_discovery() -> None:
    modules, self_us, stdout = _importtrace(_PLAIN_HELP)

    offenders = sorted({name for name in modules for bad in _FORBIDDEN_ON_HELP if name.startswith(bad)})
    assert offenders == [], f"launcher help imported heavy modules: {offenders}"

    # The help contract itself still renders (families, examples).
    assert "interactive Astrid agent" in stdout
    assert "Toolkit families:" in stdout
    for family in ("projects", "timelines", "media", "tasks", "runs", "doctor", "backup", "skills"):
        assert family in stdout, family

    if os.environ.get("CI"):
        assert self_us < _PLAIN_HELP_SELF_US, (
            f"plain --help import work {self_us / 1000:.0f} ms over {_PLAIN_HELP_SELF_US / 1000:.0f} ms"
        )
