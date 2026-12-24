"""Plan 54 SP-3 RS1.6: the rented transport admits the job to the warm child.

The machine's controller-side ``start`` ships one pod command per job. On the
cold route that command runs ``astrid generate <entry> --placement local`` in the
job's own process; on the retained route it is one thin admission client that
opens the prepared connection and calls ``admit_task`` once with the job's own
stored idempotency key, so the pod host's Runtime admits the job and hands it to
the retained generation child. The machine, lease owner, fake pod and reset lock
are the ones the other runpod tests already run.
"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from astrid.packs.runpod import admitted_job, machine as rm
from tests.packs.runpod.test_generation_preparation import retained as retained  # noqa: F401
from tests.packs.runpod.test_machine import _claim_machine, machine_case as machine_case  # noqa: F401
from tests.packs.runpod.test_remote_placement import sources as sources  # noqa: F401
from tests.packs.runpod.test_target_selection import case as case  # noqa: F401
from tests.packs.runpod.test_warm_session import (  # noqa: F401
    lease_selection_case as lease_selection_case, small_lease as small_lease,
)

SESSION = {
    "root": "/root/astrid/packs/sp3warm",
    "python": "/root/astrid/venv/bin/python",
    "owner_dir": "/root/astrid/generation-owner",
    "source_digest": "source-1",
    "config_digest": "config-1",
    "readiness_timeout": 30.0,
    "release_timeout": 45.0,
    "capability_id": "sp3warm.render",
    "capability_digest": "c" * 64,
    "input_object_ids": ["object-1"],
    "project_id": "demo",
}
STORED_KEY = "machine-call-sp3-admitted"


# ---------------------------------------------------------------- the policy tuple


def test_an_absent_session_keeps_the_cold_route_and_a_complete_one_is_normalized():
    assert rm.retained_generation_session({"kind": "runpod"}) is None
    session = rm.retained_generation_session({"kind": "runpod", rm.GENERATION_SESSION_KEY: SESSION})
    assert session == {**SESSION, "readiness_timeout": 30.0, "release_timeout": 45.0}


@pytest.mark.parametrize("missing", ["python", "owner_dir", "capability_digest", "release_timeout"])
def test_an_incomplete_session_fails_closed_instead_of_running_cold(missing):
    raw = {key: value for key, value in SESSION.items() if key != missing}
    with pytest.raises(rm.MachineError, match="incomplete"):
        rm.retained_generation_session({"kind": "runpod", rm.GENERATION_SESSION_KEY: raw})
    with pytest.raises(rm.MachineError, match="must be an object"):
        rm.retained_generation_session({"kind": "runpod", rm.GENERATION_SESSION_KEY: "sp3warm"})


# ---------------------------------------------------------------- the pod command


def test_the_rented_command_admits_the_job_instead_of_running_it():
    command = rm.generation_admission_command("/root/astrid/runs/abc", active_job={"run_id": "abc"})
    # The one admission client, over the prepared connection, under the reset lock.
    assert "astrid.packs.runpod.admitted_job" in command
    assert "--job /root/astrid/runs/abc/job.json --out /root/astrid/runs/abc/result.json" in command
    assert "flock -s 9" in command
    assert "export ASTRID_PREPARED_CONNECTION=/root/astrid/prepared-connection.json" in command
    assert "ASTRID_RUNTIME_DOOR_PORT=0" in command
    # None of the cold route's per-job work is here: no local run, no re-audit,
    # no catalogue listing.
    assert "--placement local" not in command
    assert "generate list --json" not in command
    assert "attestation entry" not in command
    # Custody is unchanged: the same active-job record, result marker and manifest.
    assert "result.json" in command and rm.RESULT_MARK in command
    assert "manifest.json" in command.replace("\n", " ") or "base64 -d" in command


def _start(c, monkeypatch, job):
    """Claim the machine and ship one job; return the run, its command and its document.

    The pod's launcher is replaced here because the shared ``retained`` fixture
    files the machine's job by the cold route's own `` generate `` text; RS1.6
    changes that text, not the pre-launch checkpoint this keeps.
    """
    _claim_machine(c)
    monkeypatch.setattr(rm, "RUNS_ROOT", str(c.job().scratch / "pod-runs"))
    shipped: list[tuple[str, str]] = []
    original = c.pod.job_start

    def job_start(command, *, job_id):
        # Bootstrap, preparation and reset jobs keep the fixture's own pod; the
        # machine's job is the one the controller pins a worker digest for.
        if "ASTRID_MACHINE_JOB_SHA256" not in command:
            return original(command, job_id=job_id)
        # The exact detached identity is still checkpointed before launch.
        assert c.read()["lease"]["job"] == {"id": job_id, "state": "starting"}
        shipped.append((job_id, command))
        return {"id": job_id, "dir": f"/workspace/.astrid-jobs/{job_id}"}

    monkeypatch.setattr(c.pod, "job_start", job_start)
    run = c.machine.start(c.machine.claim(job), job)
    job_id, command = shipped[-1]
    assert job_id == run.job_id
    return run, command, _shipped_job(c, run.remote_root)


def _shipped_job(c, remote_root: str) -> dict:
    """The job document as the pod receives it, out of the one handoff archive."""
    import io
    import tarfile

    raw = c.pod.files[f"{remote_root}/job-inputs.tar"]
    with tarfile.open(fileobj=io.BytesIO(raw)) as payload:
        return json.loads(payload.extractfile(rm.JOB_NAME).read())


def test_start_keeps_the_cold_route_for_a_job_that_names_no_session(machine_case, monkeypatch):
    c = machine_case
    _run, command, body = _start(c, monkeypatch, c.job())
    assert " generate cpu-image " in command and "--placement local" in command
    assert "generate list --json" in command and "attestation entry" in command
    assert rm.GENERATION_SESSION_KEY not in body


def test_start_ships_the_admission_command_for_a_job_that_names_a_session(machine_case, monkeypatch):
    c = machine_case
    original = c.job()
    warm = replace(original, policy={**original.policy, rm.GENERATION_SESSION_KEY: dict(SESSION)})
    _run, command, body = _start(c, monkeypatch, warm)
    # The job is handed to the pod host's warm child: no local run, no re-audit
    # and no catalogue listing, and the job's own document names the session.
    assert " generate cpu-image " not in command and "--placement local" not in command
    assert "generate list --json" not in command and "attestation entry" not in command
    assert "astrid.packs.runpod.admitted_job" in command
    assert "flock -s 9" in command and "ASTRID_PREPARED_CONNECTION" in command
    assert body[rm.GENERATION_SESSION_KEY] == {**SESSION, "readiness_timeout": 30.0, "release_timeout": 45.0}


# ---------------------------------------------------------------- the admission client


class _AdmittedRuntime:
    """The generated client's surface, with the one call this job may make."""

    def __init__(self, terminal: dict | None = None) -> None:
        self.calls: list[tuple[str, object]] = []
        self.terminal = terminal or {"task_id": "task-1", "status": "completed",
                                     "result": {"value": "one"}, "outputs": [{"name": "answer"}]}

    def admit_task(self, **kwargs):
        self.calls.append(("admit_task", kwargs))
        return {"data": {"task_id": self.terminal["task_id"]}}

    def get_task(self, task_id):
        self.calls.append(("get_task", task_id))
        return dict(self.terminal)

    def claim_next(self, **kwargs):  # pragma: no cover - the transport must never claim
        raise AssertionError("the rented transport admits the job; claiming queued work is not it")


def _job_file(tmp_path, **overrides):
    body = {"schema": admitted_job.SCHEMA, "entry": "cpu-image", "mode": "t2i",
            "idempotency_key": STORED_KEY, admitted_job.SESSION_KEY: dict(SESSION)}
    body.update(overrides)
    path = tmp_path / "job.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def test_the_transport_calls_admit_task_once_with_the_jobs_stored_key(tmp_path):
    runtime = _AdmittedRuntime()
    result = admitted_job.admit_generation_job(_job_file(tmp_path), tmp_path / "result.json",
                                              opener=lambda: runtime)
    assert [name for name, _ in runtime.calls] == ["admit_task", "get_task"]
    name, arguments = runtime.calls[0]
    # The job's stored key is the admission key, never a host-made one.
    assert arguments["idempotency_key"] == STORED_KEY
    assert arguments["capability_id"] == SESSION["capability_id"]
    assert arguments["capability_digest"] == SESSION["capability_digest"]
    assert arguments["input_object_ids"] == ["object-1"]
    assert arguments["project_id"] == "demo"
    # The admitted spec names the retained session, so the host serves this job
    # from its warm child rather than running it.
    assert arguments["spec"]["generation_session"] == SESSION
    assert result["ok"] is True and result["task_id"] == "task-1"
    assert json.loads((tmp_path / "result.json").read_text()) == result


def test_the_transport_never_runs_the_job_and_reports_a_settled_failure(tmp_path):
    runtime = _AdmittedRuntime({"task_id": "task-9", "status": "failed", "error": {"message": "engine"}})
    result = admitted_job.admit_generation_job(_job_file(tmp_path), tmp_path / "result.json",
                                              opener=lambda: runtime)
    assert result["ok"] is False and result["status"] == "failed"
    assert [name for name, _ in runtime.calls] == ["admit_task", "get_task"]


def test_the_transport_refuses_a_job_that_proves_no_session_or_no_key(tmp_path):
    with pytest.raises(admitted_job.AdmissionError, match="retained generation session"):
        admitted_job.read_generation_job(_job_file(tmp_path, **{admitted_job.SESSION_KEY: None}))
    with pytest.raises(admitted_job.AdmissionError, match="idempotency key"):
        admitted_job.read_generation_job(_job_file(tmp_path, idempotency_key=""))
    with pytest.raises(admitted_job.AdmissionError, match="missing"):
        admitted_job.read_generation_job(_job_file(tmp_path, **{
            admitted_job.SESSION_KEY: {k: v for k, v in SESSION.items() if k != "capability_digest"}}))


# ------------------------------------------------- the frame the retained child serves


def test_the_admitted_session_is_the_one_the_host_prepares_the_child_from(tmp_path):
    """One tuple, two readers: the pod command admits it, the host resolves it."""
    from astrid.core.execution import generic_host

    session = {"root": str(Path(generic_host.__file__).resolve().parents[3]),
               "python": sys.executable, "owner_dir": str(tmp_path / "generation-owner"),
               **{k: v for k, v in SESSION.items() if k not in {"root", "python", "owner_dir"}}}
    spec = admitted_job.admission_arguments(
        admitted_job.read_generation_job(_job_file(tmp_path, **{admitted_job.SESSION_KEY: session})))["spec"]
    host = object.__new__(generic_host.GenericPackHost)
    context = host._generation_session_context({"spec": spec})
    assert context == {
        "owner_dir": tmp_path / "generation-owner",
        "root": Path(generic_host.__file__).resolve().parents[3],
        "python": Path(sys.executable),
        "source_digest": "source-1",
        "config_digest": "config-1",
        "readiness_timeout": 30.0,
        "release_timeout": 45.0,
    }


def test_the_child_frame_is_the_admitted_job_the_per_job_command(tmp_path):
    from astrid.core.execution import generic_host

    record = type("Record", (), {"id": "sp3warm.render",
                                 "definition": type("Definition", (), {"to_dict": lambda self: {"kind": "python"}})()})()
    attempt = tmp_path / "attempt"
    frame = generic_host._generation_job_frame(
        record=record, task_data={"project_id": "demo", "run_id": "run-1"},
        inputs={"value": "one"}, output_root=tmp_path / "out", attempt=attempt,
        admission={"a": 1},
    )
    assert frame["capability_id"] == "sp3warm.render" and frame["capability_kind"] == "executor"
    assert frame["definition"] == {"kind": "python"} and frame["admission"] == {"a": 1}
    assert frame["result_path"] == str(attempt / ".astrid-capability-result.json")
    assert frame["log_dir"] == str(attempt)
    assert frame["request"]["run_root"] == str(attempt) and frame["request"]["inputs"] == {"value": "one"}
