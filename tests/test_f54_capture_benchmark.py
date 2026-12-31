"""The F54 capture benchmark's browser-free checks.

The benchmark itself (`remotion/tests/f54-capture-benchmark.mjs`) is opt-in and
hosted: it renders with real Chromium on a Linux CPU machine or hosted macOS, and
its own docstring carries the exact command. What runs here needs no browser and
no render — the real frame worker loaded and exercised over its stdio protocol
through the harness's driver, the generated project's shape, and the record rules
that make a comparison between lifecycle modes valid or fail the run. The
protocol checks cover the worker's stdout wire: its reply frames and Remotion's
echo of every in-page console log share one stream.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HARNESS = "remotion/tests/f54-capture-benchmark.mjs"
# One node process per file, in this order: `node --test` runs the files it is
# given concurrently, and these drive real worker processes over real stdio.
CHECKS = ("remotion/tests/f54-capture-benchmark.test.mjs",
          "remotion/tests/f54-capture-benchmark-protocol.test.mjs")


def run_node(*arguments: str, timeout: int = 100) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["node", *arguments], cwd=REPO, capture_output=True, text=True,
                          timeout=timeout, check=False)


@pytest.mark.node
def test_the_frame_worker_protocol_and_the_record_rules_hold_without_chromium() -> None:
    for checks in CHECKS:
        result = run_node("--test", checks)
        assert result.returncode == 0, f"{checks}\n{result.stdout}{result.stderr}"


@pytest.mark.node
@pytest.mark.remotion
def test_the_generated_project_bundles_with_the_pinned_remotion_cli_and_no_browser() -> None:
    result = run_node(HARNESS, "check-project")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "no browser, no render" in result.stdout


@pytest.mark.node
def test_the_benchmark_renders_nothing_without_an_explicit_opt_in() -> None:
    # The real entry point, with the opt-in both absent as a flag and removed from
    # the environment, must stop before it resolves a browser or spawns a worker.
    environment = {name: value for name, value in os.environ.items()
                   if name != "F54_CAPTURE_BENCHMARK_OPT_IN"}
    result = subprocess.run(["node", HARNESS, "run", "--venue-label", "not-opted-in"], cwd=REPO,
                            capture_output=True, text=True, timeout=60, check=False, env=environment)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "opt_in_required" in result.stderr
