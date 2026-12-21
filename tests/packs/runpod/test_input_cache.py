"""CT-11 slice: content-named RunPod inputs on the existing rented machine handoff (CPU).

Plan 132 CT-10, re-derived on Release 19's per-file ``in/<name><suffix>`` handoff
and ``worker_document()``/``admission`` architecture (R17's single CT-4 archive does
not exist here). These focus the shared input-cache command and its pod-side script.
"""

from __future__ import annotations

import hashlib
import json
import subprocess

import pytest

from astrid.packs.runpod import remote_placement as rp


def _cache_command(mode, root, cache, rows):
    return subprocess.run(["bash", "-c", rp.input_cache_command(
        mode, str(root), str(cache), rows)], capture_output=True, text=True)


def test_cached_inputs_are_verified_private_copies(tmp_path):
    data = b"the still's exact bytes"
    digest = hashlib.sha256(data).hexdigest()
    cache, first, second = (tmp_path / name for name in ("cache", "first", "second"))
    source = first / "in/image.png"
    source.parent.mkdir(parents=True)
    source.write_bytes(data)
    rows = [{"path": "in/image.png", "sha256": digest, "size": len(data)}]
    published = _cache_command("store", first, cache, rows)
    assert published.returncode == 0, published.stderr
    assert (cache / digest).read_bytes() == data
    source.write_bytes(b"job changed its private input")
    assert (cache / digest).read_bytes() == data
    reused = _cache_command("reuse", second, cache, rows)
    assert reused.returncode == 0, reused.stderr
    assert json.loads(reused.stdout) == ["in/image.png"]
    landing = second / "in/image.png"
    assert landing.read_bytes() == data
    assert landing.stat().st_ino != (cache / digest).stat().st_ino
    landing.write_bytes(b"another private edit")
    assert (cache / digest).read_bytes() == data


@pytest.mark.parametrize("invalid", ["missing", "size", "digest", "symlink", "directory"])
def test_invalid_cached_bytes_are_a_miss_with_no_partial_input(tmp_path, invalid):
    data = b"the still's exact bytes"
    digest = hashlib.sha256(data).hexdigest()
    cache, root = tmp_path / "cache", tmp_path / "run"
    cache.mkdir()
    cached = cache / digest
    if invalid == "size":
        cached.write_bytes(data + b"X")
    elif invalid == "digest":
        cached.write_bytes(b"X" + data[1:])
    elif invalid == "symlink":
        outside = tmp_path / "outside.png"
        outside.write_bytes(data)
        cached.symlink_to(outside)
    elif invalid == "directory":
        cached.mkdir()
    rows = [{"path": "in/image.png", "sha256": digest, "size": len(data)}]
    result = _cache_command("reuse", root, cache, rows)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == []
    assert not (root / "in/image.png").exists()
    assert not list(root.rglob(".input-*"))


def test_input_changed_after_hashing_is_refused_before_cache_publication(tmp_path):
    data = b"the original still"
    cache, root = tmp_path / "cache", tmp_path / "run"
    source = root / "in/image.png"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"X" + data[1:])
    rows = [{"path": "in/image.png", "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}]
    result = _cache_command("store", root, cache, rows)
    assert result.returncode != 0
    assert "input digest or size mismatch" in result.stderr
    assert not (cache / rows[0]["sha256"]).exists()
    assert not list(cache.rglob(".input-*"))


def test_unsafe_or_malformed_identities_are_refused(tmp_path):
    cache, root = tmp_path / "cache", tmp_path / "run"
    for bad in (
        {"path": "../escape.png", "sha256": "0" * 64, "size": 1},
        {"path": "/abs.png", "sha256": "0" * 64, "size": 1},
        {"path": "entry-0.png", "sha256": "0" * 64, "size": 1},
        {"path": "in/x.png", "sha256": "not-a-digest", "size": 1},
        {"path": "in/x.png", "sha256": "0" * 64, "size": -1},
    ):
        result = _cache_command("store", root, cache, [bad])
        assert result.returncode != 0, bad
        assert "invalid cached input identity" in result.stderr, bad
