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

import base64
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
PROOF_DIR = REPO_ROOT / "tools" / "proof" / "ea3b"
ENCODER = PROOF_DIR / "hevc-alpha.swift"
SAFARI_WITNESS = PROOF_DIR / "safari-ea3b.mjs"
FIXTURES = ("clip-copy-alpha-hevc.mov", "clip-copy-alpha-still.png")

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


def _publish_fixture(path: Path) -> None:
    """Hand the arrived fixture to the App: its exact bytes and its digest.

    The darwin lane uploads no artifacts, so the base64 block is the byte channel
    that lets astrid-app commit the genuine VideoToolbox output as its CR-5 proxy
    fixture, and the sha256 is the identity that fixture's provenance comment
    cites. A Linux encoder cannot stand in: only Apple's encoder writes the
    auxiliary alpha layer HEVC-with-alpha needs.
    """
    data = path.read_bytes()
    print(f"EA3B-FIXTURE name={path.name} bytes={len(data)} sha256={hashlib.sha256(data).hexdigest()}")
    print("EA3B-FIXTURE-BASE64-BEGIN")
    for offset in range(0, len(data), 96):
        print(base64.b64encode(data[offset : offset + 96]).decode("ascii"))
    print("EA3B-FIXTURE-BASE64-END")


def test_real_safari_shows_alpha_hevc(tmp_path: Path) -> None:
    for tool in ("swift", "node"):
        assert shutil.which(tool), f"{tool} is required for the EA-3b witness"

    artifacts = tmp_path / "artifacts"

    encoded = _run(["swift", "-swift-version", "5", str(ENCODER), "--out", str(artifacts)])
    assert encoded.returncode == 0, "the VideoToolbox HEVC-with-alpha encode failed"
    for fixture in FIXTURES:
        assert (artifacts / fixture).is_file(), f"no {fixture}"
    for fixture in FIXTURES:
        _publish_fixture(artifacts / fixture)

    witnessed = _run(["node", str(SAFARI_WITNESS), "--media", str(artifacts), "--out", str(artifacts)])
    assert witnessed.returncode == 0, "the real-Safari alpha witness failed"
