"""CT-11 slice: content-named RunPod inputs on the existing rented machine handoff (CPU).

Plan 132 CT-10, re-derived on Release 19's per-file ``in/<name><suffix>`` handoff
and ``worker_document()``/``admission`` architecture (R17's single CT-4 archive does
not exist here). These focus the shared input-cache command and its pod-side script,
and Plan 54 SP-39's machine proof: the stills a job's entry envelope carries are named
by content too, so a warm second job uploads no still it already has.
"""

from __future__ import annotations

import hashlib
import io
import json
import shlex
import subprocess
import tarfile
from dataclasses import replace
from pathlib import Path

import pytest

from astrid.core.execution.machine_run import run_on_machine
from astrid.core.generation.job_inputs import write_archive
from astrid.packs.runpod import remote_placement as rp
from tests.packs.runpod.test_generation_preparation import retained as retained  # noqa: F401
from tests.packs.runpod.test_machine import (  # noqa: F401
    _claim_machine,
    machine_case as machine_case,
)
from tests.packs.runpod.test_remote_placement import sources as sources  # noqa: F401
from tests.packs.runpod.test_target_selection import case as case  # noqa: F401
from tests.packs.runpod.test_warm_session import (  # noqa: F401
    lease_selection_case as lease_selection_case,
    small_lease as small_lease,
)


@pytest.fixture
def still_case(machine_case, tmp_path, monkeypatch):
    """One warm claim whose job carries a still through its entry envelope."""
    c = machine_case
    _claim_machine(c)
    c.handoffs = []
    c.still = tmp_path / "still.png"
    c.still.write_bytes(b"the still" + bytes(range(256)))
    put, generate = c.pod.put, c.pod._generate

    def upload(local, remote):
        if remote.endswith("/job-inputs.tar"):
            with tarfile.open(fileobj=io.BytesIO(Path(local).read_bytes())) as payload:
                c.handoffs.append({"upload": remote, "members": {
                    member.name: payload.extractfile(member).read()
                    for member in payload.getmembers() if member.isfile()
                }})
        put(local, remote)

    def consume(command):
        line = next(row for row in command.splitlines() if "--placement local" in row)
        argv = shlex.split(line.split(" > ")[0])
        body = json.loads(c.pod.files[argv[argv.index("--job") + 1]])
        # Read through the very path the job envelope names, after the real handoff
        # extraction and before its per-job reset removes the run directory.
        c.handoffs[-1].update(body=body, read=c.pod.files[body["inputs"]["image"]])
        return generate(command)

    monkeypatch.setattr(c.pod, "put", upload)
    monkeypatch.setattr(c.pod, "_generate", consume)

    def run_still(n):
        original = c.job(n)
        envelope = write_archive(original.scratch / "entry-inputs.zip",
                                 {"image": str(c.still)}, [{"name": "image", "type": "file"}])
        job = replace(original, inputs={**original.inputs, "entry_inputs": str(envelope)})
        result = run_on_machine(c.machine, job, destination=job.scratch / "outputs",
                                cancelled=lambda: False, sleep=lambda _seconds: None)
        assert result["returncode"] == 0
        assert (job.scratch / "outputs/artifacts/cpu.png").read_bytes() == b"png-bytes"
        assert c.read()["lease"]["state"] == "idle"
        return c.handoffs[-1]

    c.run_still = run_still
    return c


def test_a_still_already_on_the_pod_is_not_uploaded_again_and_the_job_reads_its_bytes(still_case):
    c = still_case
    expected = c.still.read_bytes()
    first = c.run_still(1)
    assert first["members"]["in/entry-0.png"] == expected
    # A new local name still identifies the same content: a filename or mtime hint
    # would not prove the pod matched the bytes it already holds.
    c.still = c.still.with_name("renamed.png")
    c.still.write_bytes(expected)
    second = c.run_still(2)
    assert "in/entry-0.png" not in second["members"]
    assert not any(name.startswith("in/") for name in second["members"])
    assert first["read"] == second["read"] == expected
    assert first["body"]["inputs"]["image"] != second["body"]["inputs"]["image"]
    assert len(c.handoffs) == 2  # each job's envelope and selection still cross once
    assert c.creates == 1 and c.deletes == []
    assert all(row["ok"] for row in c.pod.resets)


@pytest.mark.parametrize("change", ["changed", "reset"])
def test_a_changed_still_or_a_pod_that_needs_a_reset_uploads_again(still_case, change):
    c = still_case
    original = c.still.read_bytes()
    first = c.run_still(1)
    assert first["members"]["in/entry-0.png"] == original
    digest = hashlib.sha256(original).hexdigest()
    cached = [path for path in c.pod.files if path.endswith("/" + digest)]
    assert len(cached) == 1
    if change == "changed":
        # Same pathname and byte count; only the content changes.
        c.still.write_bytes(b"X" + original[1:])
    else:
        # A pod whose readiness is gone must upload even where old cache bytes remain.
        c.pod.pod_state = "absent"
    second = c.run_still(2)
    assert second["members"]["in/entry-0.png"] == c.still.read_bytes()
    assert second["read"] == c.still.read_bytes()
    assert len(c.handoffs) == 2 and c.creates == 1 and c.deletes == []
    assert all(row["ok"] for row in c.pod.resets)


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
