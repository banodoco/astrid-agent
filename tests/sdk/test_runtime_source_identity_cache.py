"""The Runtime the Agent pins serves an unchanged checkout without starting Git.

``astrid/sdk/autobootstrap.py`` carries the launcher's Runtime identity through to
the SDK, and ``runtime.lock.json`` decides which Runtime the Agent installs, so
every connect publishes the identity this module computes from both checkouts.  A
pin that moves back to a Runtime without the unchanged-checkout cache is caught
here rather than by a warm connect that spends tens of Git processes.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from runtime_protocol import source_identity

_GIT = (
    "git", "-c", "user.email=worker@example.com", "-c", "user.name=Worker",
    "-c", "commit.gpgsign=false", "-c", "init.defaultBranch=main",
)


def _git(root: Path, *arguments: str) -> None:
    subprocess.run([*_GIT, "-C", str(root), *arguments], check=True, capture_output=True)


def _checkout(root: Path) -> Path:
    root.mkdir()
    _git(root, "init", "-q")
    (root / "tracked.txt").write_text("original\n", encoding="utf-8")
    _git(root, "add", "tracked.txt")
    _git(root, "commit", "-qm", "initial")
    return root


# A connect runs in its own process, so counting Git there - and only there - is
# the observation the Agent's warm path needs; the parent never patches subprocess.
_DRIVER = """
import json, subprocess, sys

calls = []
real_run = subprocess.run


def counted_run(argv, **kwargs):
    calls.append(argv[0] if isinstance(argv, (list, tuple)) and argv else str(argv))
    return real_run(argv, **kwargs)


subprocess.run = counted_run

from runtime_protocol.source_identity import capture_source_identity

with open(sys.argv[3], "w", encoding="utf-8") as handle:
    json.dump({"calls": calls, "identity": capture_source_identity(sys.argv[1], sys.argv[2])}, handle)
"""


def _connect_process(tmp_path: Path, runtime: Path, agent: Path) -> dict:
    """Capture the identity the way a fresh connect does: in its own process."""
    driver = tmp_path / "driver.py"
    report = tmp_path / "report.json"
    driver.write_text(_DRIVER.lstrip(), encoding="utf-8")
    completed = subprocess.run(
        [sys.executable, str(driver), str(runtime), str(agent), str(report)],
        env=dict(os.environ, PYTHONDONTWRITEBYTECODE="1"),
        capture_output=True, text=True, timeout=300,
    )
    assert completed.returncode == 0, completed.stderr
    return json.loads(report.read_text(encoding="utf-8"))


def test_the_pinned_runtime_serves_an_unchanged_checkout_without_git(tmp_path: Path) -> None:
    runtime = _checkout(tmp_path / "runtime")
    agent = _checkout(tmp_path / "agent")
    warm = source_identity.capture_source_identity(runtime, agent)
    assert warm["managed_by"] == "source"
    assert warm["dirty"] is False

    report = _connect_process(tmp_path, runtime, agent)
    assert report["calls"] == []
    assert report["identity"] == warm

    # The fast path is a cache, not a stub: a real edit still moves the identity.
    (runtime / "tracked.txt").write_text("edited\n", encoding="utf-8")
    changed = source_identity.capture_source_identity(runtime, agent)
    assert changed["dirty"] is True
    assert changed["dirty_hash"] != warm["dirty_hash"]
