"""Absolute RSS for a real 300 MiB local file in a fresh importing process."""
from __future__ import annotations

import hashlib
import subprocess
import sys
import wave
from pathlib import Path

import pytest

SIZE = 300 * 1024 * 1024
CHUNK = 1024 * 1024
RSS_SAMPLE = r"""
def sample_rss(label):
    import resource
    with open("/proc/self/status", encoding="ascii") as status:
        fields = dict(line.split(":", 1) for line in status
                      if line.startswith(("VmRSS:", "VmHWM:")))
    print(f"LM2_RSS {label}: ru_maxrss={resource.getrusage(resource.RUSAGE_SELF).ru_maxrss} KiB "
          f"VmRSS={fields['VmRSS'].strip()} VmHWM={fields['VmHWM'].strip()}", flush=True)
"""
CHILD = RSS_SAMPLE + r"""
sample_rss("importer startup before Agent imports")
import hashlib
import resource
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, sys.argv[1])
from astrid.sdk.timeline.media_add import _selection
from astrid.sdk.workspace_client import WorkspaceClient

path = Path(sys.argv[2])
expected = sys.argv[3]
size = int(sys.argv[4])
client = WorkspaceClient("http://127.0.0.1:8123", "test-token")
seen = []

def wire(method, route, headers, stream):
    import json
    assert method == "POST" and route.endswith("/media-imports")
    assert int(headers["Content-Length"]) == size
    assert headers["X-Expected-Digest"] == expected
    assert callable(stream.read)
    digest = hashlib.sha256()
    total = 0
    while chunk := stream.read(64 * 1024):
        digest.update(chunk)
        total += len(chunk)
    assert total == size
    assert "sha256:" + digest.hexdigest() == expected
    seen.append(total)
    return 201, {}, json.dumps({"data": {"status": "completed", "asset_id": expected,
        "generation_id": "g", "variant_id": "v"}, "receipt": {}}).encode()

client._generated._transport = wire

class Transport:
    import_project_media = client.import_project_media

    def get_project_media_selection(self, project, selectors):
        return {**selectors, "object_id": expected, "catalog_digest": "sha256:" + "c" * 64}

    def get_project_verified_media(self, project, selection):
        return {"selection": selection, "media_type": "audio/wav", "size": size}

session = SimpleNamespace(project_id="p", client=SimpleNamespace(
    _remote=SimpleNamespace(_transport=Transport())))
sample_rss("importer before transfer")
pin, verified = _selection(session, {}, path)
sample_rss("importer after transfer")
assert pin["object_id"] == expected and verified["size"] == size
assert seen == [size]
print("LM2_PEAK_RSS_KIB=" + str(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss))
"""

# Linux getrusage(RUSAGE_SELF) can retain the parent's pre-exec high-water
# accounting in a directly spawned interpreter, even though its new address
# space's VmHWM is small. A stdlib-only intermediary has a fresh small address
# space and starts a distinct measured importer. It never imports Agent or
# reads media. Do not subtract any baseline or measure the intermediary.
LAUNCHER = RSS_SAMPLE + r"""
sample_rss("launcher startup")
import subprocess
import sys

process = subprocess.run(
    [sys.executable, "-I", "-c", *sys.argv[1:]], timeout=300, check=False,
)
raise SystemExit(process.returncode)
"""


@pytest.mark.skipif(sys.platform != "linux", reason="Linux ru_maxrss is measured in KiB")
def test_300_mib_local_media_absolute_peak_rss(tmp_path):
    # A real PCM WAV, written sequentially rather than a sparse or spoof-sized file.
    path = tmp_path / "large.wav"
    remaining = SIZE - 44
    block = b"\x01\x02" * (CHUNK // 2)
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(48000)
        while remaining:
            count = min(remaining, len(block))
            audio.writeframesraw(block[:count])
            remaining -= count
    assert path.stat().st_size == SIZE
    modified = path.stat().st_mtime_ns
    with path.open("rb") as stream:
        digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
    root = Path(__file__).resolve().parents[2]
    with Path("/proc/self/status").open(encoding="ascii") as status:
        fields = dict(line.split(":", 1) for line in status
                      if line.startswith(("VmRSS:", "VmHWM:")))
    print(f"LM2_RSS parent before launch: VmRSS={fields['VmRSS'].strip()} "
          f"VmHWM={fields['VmHWM'].strip()}")
    process = subprocess.run(
        [sys.executable, "-I", "-S", "-c", LAUNCHER, CHILD, str(root), str(path), digest, str(SIZE)],
        cwd=root, capture_output=True, text=True, timeout=310, check=False,
    )
    # The inner launch retains the original 300 s timeout, killing/reaping
    # the importer before the outer timeout can normally terminate the relay.
    print(process.stdout, end="")
    assert process.returncode == 0, process.stdout + process.stderr
    evidence = [line for line in process.stdout.splitlines() if line.startswith("LM2_PEAK_RSS_KIB=")]
    assert len(evidence) == 1, process.stdout
    peak_kib = int(evidence[0].split("=")[1])
    print(f"LM-2 actual {SIZE} bytes, absolute peak RSS {peak_kib} KiB")
    assert 0 < peak_kib < 262144, f"absolute peak RSS {peak_kib} KiB must be strictly below 262144"
    assert path.stat().st_mtime_ns == modified
    assert path.stat().st_size == SIZE
    with path.open("rb") as stream:
        assert "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest() == digest
