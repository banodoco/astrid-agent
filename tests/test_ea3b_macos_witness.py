"""EA-3b: real-Safari + genuine VideoToolbox HEVC-alpha witness (test-only).

Runs in the `darwin_native` lane -- the CI job that provides native macOS APIs
(`python -m pytest -m "darwin_native or ..."`) -- and is deselected by the default
`addopts` everywhere else. It writes an HEVC-with-alpha copy through Apple
VideoToolbox and then proves, in the real Safari over WebDriver, that the copy
moves and keeps its transparency over a solid underlay.

Every failure quotes the exact command output, so a virtualised runner that
refuses `safaridriver` or VideoToolbox alpha is reported rather than smoothed over.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PROOF_DIR = REPO_ROOT / "tools" / "proof" / "ea3b"
ENCODER = PROOF_DIR / "hevc-alpha.swift"
SAFARI_WITNESS = PROOF_DIR / "safari-ea3b.mjs"

pytestmark = [
    pytest.mark.darwin_native,
    pytest.mark.timeout(1800),
    pytest.mark.skipif(
        sys.platform != "darwin",
        reason="the EA-3b witness needs real Safari and VideoToolbox",
    ),
]


def _run(command: list[str]) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(command, cwd=REPO_ROOT, capture_output=True, text=True)
    print(f"$ {' '.join(command)}\n--- exit {result.returncode} ---\n{result.stdout}\n{result.stderr}")
    return result


def test_real_safari_shows_alpha_hevc(tmp_path: Path) -> None:
    for tool in ("swift", "node"):
        assert shutil.which(tool), f"{tool} is required for the EA-3b witness"

    artifacts = tmp_path / "artifacts"

    encoded = _run(["swift", "-swift-version", "5", str(ENCODER), "--out", str(artifacts)])
    assert encoded.returncode == 0, "the VideoToolbox HEVC-with-alpha encode failed"
    assert (artifacts / "clip-copy-alpha-hevc.mov").is_file(), "no clip-copy-alpha-hevc.mov"
    assert (artifacts / "clip-copy-alpha-still.png").is_file(), "no still fallback"

    witnessed = _run(["node", str(SAFARI_WITNESS), "--media", str(artifacts), "--out", str(artifacts)])
    assert witnessed.returncode == 0, "the real-Safari alpha witness failed"
