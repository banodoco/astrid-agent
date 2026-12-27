"""A completed job keeps its verified outputs when optional log collection fails."""

import hashlib
import json
import shlex
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution.machine_run import run_on_machine
from astrid.packs.runpod import machine as rm
from tests.packs.runpod.test_generation_preparation import retained as retained  # noqa: F401
from tests.packs.runpod.test_machine import _claim_machine  # noqa: F401
from tests.packs.runpod.test_machine import machine_case as machine_case
from tests.packs.runpod.test_remote_placement import sources as sources  # noqa: F401
from tests.packs.runpod.test_target_selection import case as case  # noqa: F401
from tests.packs.runpod.test_warm_session import (  # noqa: F401
    lease_selection_case as lease_selection_case,
)
from tests.packs.runpod.test_warm_session import (
    small_lease as small_lease,
)


@pytest.fixture
def completed_case(machine_case, monkeypatch):
    c = machine_case
    original_start, original_get = c.pod.job_start, c.pod.get
    c.per_file_reads = []
    c.archive_reads = []
    c.log_fault = None
    c.output_fault = None

    def start(command, **kwargs):
        result = original_start(command, **kwargs)
        # SP-4: the pod builds the job's whole return as ONE archive at the end of
        # its run, so the logs it kept and the digest it reports are put in place
        # and the archive is (re)built afterwards — never fetched per file.
        if " generate " in command:
            line = next(row for row in command.splitlines() if "--placement local" in row)
            argv = shlex.split(line.split(" > ")[0])
            root = argv[argv.index("--job") + 1].rsplit("/", 1)[0]
            manifest_path = f"{root}/out/{rm.MANIFEST_NAME}"
            manifest = json.loads(c.pod.files[manifest_path])
            for name in ("engine.log", "stdout.log"):
                data = b"verified log\n"
                manifest["files"][f"logs/{name}"] = {
                    "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
                if c.log_fault == "missing" and name == "engine.log":
                    # A log the pod never wrote is simply absent from its archive.
                    continue
                c.pod.files[f"{root}/out/logs/{name}"] = data
            if c.output_fault == "missing":
                c.pod.files.pop(f"{root}/out/artifacts/cpu.png", None)
            # A declared digest or size that disagrees with the archived bytes must
            # fail exactly as the old per-file transport did.
            if c.log_fault == "digest":
                manifest["files"]["logs/engine.log"]["sha256"] = "0" * 64
            if c.log_fault == "size":
                manifest["files"]["logs/engine.log"]["size"] += 1
            if c.output_fault == "digest":
                manifest["files"]["artifacts/cpu.png"]["sha256"] = "0" * 64
            if c.output_fault == "size":
                manifest["files"]["artifacts/cpu.png"]["size"] += 1
            data = json.dumps(manifest).encode()
            c.pod.files[manifest_path] = data
            report = (f'{rm.RESULT_MARK}{{"status": "succeeded"}}\n'
                      f"{rm.MANIFEST_MARK}{hashlib.sha256(data).hexdigest()}\n")
            c.pod.publish_return_archive(root, report)
        return result

    def get(remote, local):
        if remote.endswith("/" + rm.RETURN_ARCHIVE_NAME):
            c.archive_reads.append(remote)
        elif "/out/" in remote:
            c.per_file_reads.append(remote.split("/out/", 1)[1])
        return original_get(remote, local)

    monkeypatch.setattr(c.pod, "job_start", start)
    monkeypatch.setattr(c.pod, "get", get)
    _claim_machine(c)
    return c


@pytest.mark.parametrize("fault", ["missing", "digest", "size", None])
def test_completed_job_log_fetch_budget(completed_case, fault):
    c = completed_case
    c.log_fault = fault
    job = c.job()
    destination = job.scratch / "outputs"
    fetched = run_on_machine(c.machine, job, destination=destination,
                             cancelled=lambda: False, sleep=lambda _: None)
    assert fetched["returncode"] == 0 and fetched["result"]["status"] == "succeeded"
    assert (destination / "artifacts/cpu.png").read_bytes() == b"png-bytes"
    assert "manifest.json" in fetched["files"]
    # Budget (SP-4): the completed job costs ONE archive exchange and no per-file read.
    assert c.per_file_reads == [] and len(c.archive_reads) == 1
    assert (destination / "logs/stdout.log").read_bytes() == b"verified log\n"
    if fault:
        # An optional log that is absent (a member the pod never wrote) or whose
        # declared digest/size disagrees with the archived bytes is recorded as
        # unavailable and never installed.
        reason = "MachineError" if fault == "missing" else "DigestMismatch"
        assert fetched["logs_unavailable"] == {"logs/engine.log": reason}
        assert "logs/engine.log" not in fetched["files"]
        assert not (destination / "logs/engine.log").exists()
    else:
        assert not fetched.get("logs_unavailable")
        assert Path(fetched["files"]["logs/engine.log"]).read_bytes() == b"verified log\n"
    assert c.read()["lease"]["state"] == "idle"
    c.host.release()


@pytest.mark.parametrize("fault", ["missing", "digest", "size"])
def test_completed_job_output_failure_still_fails(completed_case, fault):
    c = completed_case
    c.output_fault = fault
    job = c.job()
    # A required output the archive does not carry (missing) or whose declared
    # digest/size disagrees with its bytes fails the whole collection.
    error = rm.MachineError if fault == "missing" else rm.DigestMismatch
    with pytest.raises(error):
        run_on_machine(c.machine, job, destination=job.scratch / "outputs",
                       cancelled=lambda: False, sleep=lambda _: None)
    assert "logs/engine.log" not in c.per_file_reads
    assert not (job.scratch / "outputs" / "artifacts" / "cpu.png").exists()
    c.host.release()


def test_host_records_successful_job_logs_unavailable(tmp_path, monkeypatch):
    from astrid.core.execution import generic_host, machine_run

    unavailable = {"logs/engine.log": "TimeoutError"}
    machine = SimpleNamespace()
    # The host runs the selected driver beside its owner: the target context is the
    # ``(owner, driver)`` pair the admission unpacks, and the driver's ``for_host``
    # binds the machine the run reports through. The fetched inventory names a real
    # file, because the machine's execution receipt digests the bytes it reports.
    verified = tmp_path / "verified.png"
    verified.write_bytes(b"png-bytes")
    selected = SimpleNamespace(lifecycle=None, paid=False, for_host=lambda *a, **k: machine)
    monkeypatch.setattr(machine_run, "run_on_machine", lambda *a, **k: {
        "files": {"artifacts/cpu.png": str(verified)}, "returncode": 0,
        "logs_unavailable": unavailable})
    context = SimpleNamespace(get=lambda **k: None, begin=lambda *a: None, done=lambda *a: None)
    terminal = {}
    result = generic_host.GenericPackHost._run_machine_job_in_scope(
        object(), SimpleNamespace(id="vibecomfy.run"), {}, {"kind": "runpod"}, (context, selected), {},
        root=tmp_path, output_root=tmp_path / "outputs", cancelled=lambda: False,
        cancel_signal=None, task_id="task", attempt_id="attempt", fence=1, terminal=terminal)
    assert result.returncode == 0
    assert terminal["machine"]["logs_unavailable"] == unavailable
