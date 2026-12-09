"""CT-2: result-receipt selection and one pod-built output archive (CPU only)."""

import hashlib
import io
import json
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core._shared.result_manifest import harvest_staged_outputs
from astrid.packs.runpod import machine as rm
from tests.packs.runpod.test_generation_preparation import retained as retained  # noqa: F401
from tests.packs.runpod.test_machine import _claim_machine, machine_case as machine_case  # noqa: F401
from tests.packs.runpod.test_remote_placement import sources as sources  # noqa: F401
from tests.packs.runpod.test_target_selection import case as case  # noqa: F401
from tests.packs.runpod.test_warm_session import (  # noqa: F401
    lease_selection_case as lease_selection_case,
    small_lease as small_lease,
)


def _entry(data):
    return {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


@pytest.fixture
def collection_case(machine_case, tmp_path, monkeypatch):
    """Use the real archive-building command against a local image of the fake pod."""
    c = machine_case
    c.count = 3
    c.downloads, c.archive_commands, c.archive_members = [], [], []
    c.archive_fault = None
    original_generate, original_exec, original_get = c.pod._generate, c.pod.exec, c.pod.get

    def publish():
        prefix = c.out + "/"
        c.pod.files[prefix + "manifest.json"] = json.dumps(c.receipt).encode()
        inventory = {name[len(prefix):]: _entry(data) for name, data in c.pod.files.items()
                     if name.startswith(prefix) and name != prefix + rm.MANIFEST_NAME}
        body = json.dumps({"schema_version": 1, "files": inventory}).encode()
        c.pod.files[prefix + rm.MANIFEST_NAME] = body
        c.inventory, c.manifest_digest = inventory, hashlib.sha256(body).hexdigest()
        return (f'{rm.RESULT_MARK}{{"status":"succeeded"}}\n'
                f"{rm.MANIFEST_MARK}{c.manifest_digest}\n")

    def generate(command):
        original_generate(command)
        line = next(row for row in command.splitlines() if "--placement local" in row)
        argv = shlex.split(line.split(" > ")[0])
        c.root = argv[argv.index("--job") + 1].rsplit("/", 1)[0]
        c.out = c.root + "/out"
        c.artifacts = {"artifacts/cpu.png": b"png-bytes", **{
            f"artifacts/take-{i}.bin": f"take-{i}".encode() for i in range(1, c.count)}}
        c.extras = {"staging/intermediate.bin": b"unlisted staging bytes",
                    "duplicate/cpu.png": b"png-bytes", "logs/unlisted.log": b"unlisted log"}
        for name, data in {**c.artifacts, **c.extras}.items():
            c.pod.files[c.out + "/" + name] = data
        c.receipt = {"outputs": [{"path": name, "name": "take", "role": "result",
                                 "ordinal": i, "is_primary": i == 0,
                                 "content_hash": "sha256:" + _entry(data)["sha256"],
                                 "bytes": len(data)}
                                for i, (name, data) in enumerate(c.artifacts.items())]}
        return publish()

    def execute(command, timeout=600):
        if "# astrid-result-archive" not in command:
            return original_exec(command, timeout)
        c.archive_commands.append(command)
        argv = shlex.split(command)
        script, remote_root, remote_archive, selection = argv[2:]
        pod_root = tmp_path / "pod-output"
        pod_root.mkdir(exist_ok=True)
        for name, data in c.pod.files.items():
            if name.startswith(remote_root + "/"):
                target = pod_root / name[len(remote_root) + 1:]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        archive = tmp_path / "pod-result.tar"
        completed = subprocess.run([sys.executable, "-c", script, str(pod_root), str(archive), selection],
                                   capture_output=True, text=True, timeout=10)
        if completed.returncode:
            return completed.returncode, completed.stdout, completed.stderr
        with tarfile.open(archive) as source:
            rows = [(member.name, source.extractfile(member).read()) for member in source]
        c.archive_members = [name for name, _ in rows]
        if c.archive_fault == "digest":
            rows[0] = (rows[0][0], b"x" * len(rows[0][1]))
        elif c.archive_fault == "size":
            rows[0] = (rows[0][0], rows[0][1] + b"x")
        elif c.archive_fault == "extra":
            rows.append(("staging/unrequested.bin", b"extra"))
        elif c.archive_fault == "missing":
            rows.pop()
        elif c.archive_fault == "duplicate":
            rows.append(rows[0])
        if c.archive_fault in {"digest", "size", "extra", "missing", "duplicate"}:
            with tarfile.open(archive, "w") as modified:
                for name, data in rows:
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    modified.addfile(info, io.BytesIO(data))
        c.remote_archive = remote_archive
        c.pod.files[remote_archive] = archive.read_bytes()
        return completed.returncode, completed.stdout, completed.stderr

    def get(remote, local):
        if getattr(c, "root", None) and remote.startswith(c.root + "/"):
            c.downloads.append(remote)
        if remote == getattr(c, "remote_archive", None) and c.archive_fault == "timeout":
            Path(local).write_bytes(b"partial archive")
            raise TimeoutError("simulated archive transfer interruption")
        return original_get(remote, local)

    monkeypatch.setattr(c.pod, "_generate", generate)
    monkeypatch.setattr(c.pod, "exec", execute)
    monkeypatch.setattr(c.pod, "get", get)
    c.publish = publish
    _claim_machine(c)
    return c


def _start(c):
    job = c.job()
    lease = c.machine.claim(job)
    run = c.machine.start(lease, job)
    c.downloads.clear()
    return run, job.scratch / "outputs"


@pytest.mark.parametrize("count", [1, 3, 12])
def test_result_collection_fetches_only_declared_files_in_one_archive(collection_case, count):
    c = collection_case
    c.count = count
    run, destination = _start(c)
    try:
        fetched = c.machine.fetch(run, destination)
        assert fetched["manifest_sha256"] == c.manifest_digest
        assert fetched["result"] == {"status": "succeeded"} and fetched["returncode"] == 0
        assert set(fetched["files"]) == {"manifest.json", *c.artifacts}
        assert {name: Path(fetched["files"][name]).read_bytes() for name in c.artifacts} == c.artifacts
        assert c.downloads == [c.out + "/" + rm.MANIFEST_NAME, c.out + "/manifest.json", c.remote_archive]
        assert len(c.archive_commands) == 1 and c.archive_members == sorted(c.artifacts)
        assert fetched["not_fetched"] == [
            {"path": name, "status": "not_fetched", **_entry(data)}
            for name, data in sorted(c.extras.items())]
        assert {path.relative_to(destination).as_posix() for path in destination.rglob("*") if path.is_file()} == set(fetched["files"])
        harvested = harvest_staged_outputs(destination, require=True)
        assert len(harvested) == count
        assert [row["content_hash"] for row in harvested] == [
            "sha256:" + _entry(data)["sha256"] for data in c.artifacts.values()]
    finally:
        c.machine.release(run.lease, True)
        c.host.release()


def test_result_collection_flattens_only_declared_directory_entries(collection_case):
    c = collection_case
    run, destination = _start(c)
    c.receipt["outputs"] = [{"path": "artifacts", "name": "take", "entries": [
        {**entry, "path": entry["path"].split("/", 1)[1]} for entry in c.receipt["outputs"]]}]
    c.pod.files[run.directory + "/stdout"] = c.publish().encode()
    try:
        fetched = c.machine.fetch(run, destination)
        assert set(fetched["files"]) == {"manifest.json", *c.artifacts}
        assert c.archive_members == sorted(c.artifacts)
        assert len(harvest_staged_outputs(destination, require=True)) == c.count
    finally:
        c.machine.release(run.lease, True)
        c.host.release()


@pytest.mark.parametrize("fault", ["digest", "size", "extra", "missing", "duplicate", "timeout"])
def test_result_collection_archive_failure_leaves_no_output_files(collection_case, fault):
    c = collection_case
    c.archive_fault = fault
    run, destination = _start(c)
    error = TimeoutError if fault == "timeout" else rm.DigestMismatch
    try:
        with pytest.raises(error):
            c.machine.fetch(run, destination)
        assert not [path for path in destination.rglob("*") if path.is_file()]
        assert not [path for path in run.scratch.rglob("*") if path.name == "result.tar"]
    finally:
        c.machine.release(run.lease, False)


@pytest.mark.parametrize("name", [rm.MANIFEST_NAME, "manifest.json"])
def test_result_collection_authenticates_manifests_before_archiving(collection_case, name):
    c = collection_case
    run, destination = _start(c)
    c.pod.corrupt_get = "/" + name
    try:
        with pytest.raises(rm.DigestMismatch):
            c.machine.fetch(run, destination)
        assert c.archive_commands == []
        assert not [path for path in destination.rglob("*") if path.is_file()]
    finally:
        c.machine.release(run.lease, False)


@pytest.mark.parametrize("path", ["../escape", "/absolute", "artifacts/missing.bin"])
def test_result_collection_refuses_unsafe_or_unrecorded_entries(collection_case, path):
    c = collection_case
    run, destination = _start(c)
    c.receipt["outputs"][0]["path"] = path
    c.pod.files[run.directory + "/stdout"] = c.publish().encode()
    try:
        with pytest.raises(rm.DigestMismatch):
            c.machine.fetch(run, destination)
        assert c.archive_commands == []
        assert not [item for item in destination.rglob("*") if item.is_file()]
    finally:
        c.machine.release(run.lease, False)


def test_host_keeps_not_fetched_rows_in_machine_terminal(tmp_path, monkeypatch):
    """The card's terminal requirement; the needed host edit awaits scope approval."""
    from astrid.core.execution import generic_host, machine_run

    rows = [{"path": "staging/unused.bin", "status": "not_fetched", **_entry(b"unused")}]
    monkeypatch.setattr(machine_run, "resolve_machine", lambda _: SimpleNamespace(for_host=lambda *a, **k: object()))
    monkeypatch.setattr(machine_run, "run_on_machine", lambda *a, **k: {
        "files": {"manifest.json": "receipt", "artifacts/take.bin": "take"}, "returncode": 0,
        "manifest_sha256": "a" * 64, "not_fetched": rows})
    context = SimpleNamespace(get=lambda **k: None, begin=lambda *a: None, done=lambda *a: None)
    terminal = {}
    result = generic_host.GenericPackHost._run_machine_job_in_scope(
        object(), SimpleNamespace(id="vibecomfy.run"), {}, {"kind": "runpod"}, context, {},
        root=tmp_path, output_root=tmp_path / "outputs", cancelled=lambda: False,
        cancel_signal=None, task_id="task", attempt_id="attempt", fence=1, terminal=terminal)
    assert result.returncode == 0
    assert terminal["machine"]["manifest_sha256"] == "a" * 64
    assert terminal["machine"]["files"] == ["artifacts/take.bin", "manifest.json"]
    assert terminal["machine"]["not_fetched"] == rows
