"""Plan 54 SP-3 claim 1: the rented job is served by the pod's resident pack host.

The machine's controller-side ``start`` ships one pod command per job. On the
cold route that command runs ``astrid generate <entry> --placement local`` in the
job's own process; on the retained route it starts nothing at all: the job's
shell command publishes one frame (``astrid.host-inbox.v1``) into the inbox of
the pod's already-resident pack host and waits for ``result.json``. The host
makes the job's one admission, ``admit_task(..., idempotency_key=<the job's
stored key>)``, over the prepared connection the frame names, observes the task
and writes the result the job waits for. The machine, lease owner, fake pod and
reset lock are the ones the other runpod tests already run.
"""
from __future__ import annotations

import json
import shlex
import subprocess
import sys
import threading
import time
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
#: The evidence helpers the warm command still runs (see claims left on the card).
_finish_command, _manifest_command = rm.finish_command, rm.manifest_command


def _await_file(path: Path, *, timeout: float = 30.0) -> None:
    """Wait for the host's watching thread to publish what a job waits for."""
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} was never published"
        time.sleep(0.01)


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


# ---------------------------------------------------- the job's own admission


def _admitted_job(task_data, *, policy=None):
    """The machine job the host builds from one Runtime task envelope.

    ``machine_host._admit_machine_job`` is the one production site that both
    reads the admitted task and builds the document ``Machine.start`` ships; the
    owner and the machine selection are the smallest objects that site binds.
    """
    from types import SimpleNamespace

    from astrid.core.execution import machine_host

    provider = SimpleNamespace(provider_account_ref="acct")
    owner = SimpleNamespace(provider_account_ref="acct", get=lambda **kwargs: provider)
    selected = SimpleNamespace(paid=False, lifecycle=None, contribution=None)
    _provider, job = machine_host._admit_machine_job(
        owner, selected, task_data, policy or {"kind": "runpod", "engine": "comfyui"}, {},
        root=Path("/tmp/sp3-claim"), task_id="task", attempt_id="attempt", fence=1, terminal={})
    return job


def test_a_job_whose_own_admission_names_a_session_carries_it_into_its_policy():
    job = _admitted_job({"project_id": "demo", "spec": {"generation_session": dict(SESSION)}})
    # The tuple lands on the one policy ``Machine.start`` reads, so this job
    # ships the pod host's frame instead of running the generation itself.
    assert job.policy[rm.GENERATION_SESSION_KEY] == SESSION
    assert rm.retained_generation_session(job.policy) == {
        **SESSION, "readiness_timeout": 30.0, "release_timeout": 45.0}


def test_a_job_whose_admission_names_no_session_keeps_today_s_policy():
    job = _admitted_job({"project_id": "demo", "spec": {"inputs": {"value": "one"}}})
    assert job.policy == {"kind": "runpod", "engine": "comfyui"}
    assert rm.GENERATION_SESSION_KEY not in job.policy
    assert rm.retained_generation_session(job.policy) is None


def test_a_job_whose_admission_names_a_session_ships_the_frame_not_a_per_job_run(machine_case, monkeypatch):
    c = machine_case
    job = _admitted_job({"project_id": "demo", "spec": {"generation_session": dict(SESSION)}})
    run, command, body = _start(c, monkeypatch, replace(c.job(), policy=job.policy))
    # No cold run, no entry re-audit, no per-job interpreter: one frame.
    assert " generate cpu-image " not in command and "--placement local" not in command
    assert "generate list --json" not in command and "attestation entry" not in command
    assert f"{admitted_job.INBOX_DIRNAME}/{run.job_id}{admitted_job.FRAME_SUFFIX}" in command
    assert body[rm.GENERATION_SESSION_KEY] == {**SESSION, "readiness_timeout": 30.0, "release_timeout": 45.0}


# ---------------------------------------------------------------- the pod command


def test_the_rented_command_publishes_one_frame_and_starts_no_interpreter():
    command = rm.generation_admission_command("/root/astrid/runs/abc", active_job={"run_id": "abc"},
                                             job_id="deadbeef")
    # One frame, named for the job, published to the resident host's inbox — the
    # directory the host derives from the same data root (support root/job-inbox).
    inbox = admitted_job.inbox_dir(rm.pod_paths()["data_root"])
    assert f"mkdir -p {inbox}" in command
    assert f"{inbox}/deadbeef{admitted_job.FRAME_SUFFIX}" in command
    frame = json.loads(command.split(f"<<'{rm._FRAME_HEREDOC}'\n", 1)[1]
                       .split(f"\n{rm._FRAME_HEREDOC}\n", 1)[0])
    assert frame == admitted_job.job_frame(
        job="/root/astrid/runs/abc/job.json", run_root="/root/astrid/runs/abc",
        result_path="/root/astrid/runs/abc/result.json",
        prepared="/root/astrid/prepared-connection.json", timeout=rm.GENERATION_ADMISSION_SECONDS)
    # Nothing of the cold route's per-job work is here, and nothing starts a
    # process: no local run, no re-audit, no catalogue listing, no admission client.
    assert "--placement local" not in command
    assert "generate list --json" not in command
    assert "attestation entry" not in command
    assert "astrid.packs.runpod.admitted_job" not in command
    # The reset lock, the ready gate and the record a redone reset reads are unchanged.
    assert "flock -s 9" in command
    assert "[ ! -f /root/astrid/ready.json ]" in command
    assert "[ -e /root/astrid/active-job.json ]" in command
    assert 'job_dir=$(cd -- "$(dirname -- "$0")" && pwd -P)' in command
    assert "active-job.json.partial" in command
    # Custody is unchanged: the job waits for the host's result, then prints the
    # same result and manifest markers the controller reads.
    assert "while [ ! -s /root/astrid/runs/abc/result.json ]" in command
    assert rm.RESULT_MARK in command and "base64 -d" in command


def test_a_job_directory_json_cannot_carry_fails_closed_before_it_is_recorded():
    command = rm.generation_admission_command("/root/astrid/runs/abc")
    assert rm._JOB_DIR_GUARD in command
    assert "exit 75" in rm._JOB_DIR_GUARD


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
    assert admitted_job.INBOX_DIRNAME not in command


def test_start_ships_the_frame_command_for_a_job_that_names_a_session(machine_case, monkeypatch):
    c = machine_case
    original = c.job()
    warm = replace(original, policy={**original.policy, rm.GENERATION_SESSION_KEY: dict(SESSION)})
    run, command, body = _start(c, monkeypatch, warm)
    # The job is handed to the pod host's warm child: no local run, no re-audit,
    # no catalogue listing and no per-job process, and the job's own document
    # names the session the host resolves.
    assert " generate cpu-image " not in command and "--placement local" not in command
    assert "generate list --json" not in command and "attestation entry" not in command
    assert "astrid.packs.runpod.admitted_job" not in command
    assert f"{admitted_job.INBOX_DIRNAME}/{run.job_id}{admitted_job.FRAME_SUFFIX}" in command
    assert "flock -s 9" in command
    assert body[rm.GENERATION_SESSION_KEY] == {**SESSION, "readiness_timeout": 30.0, "release_timeout": 45.0}


# ------------------------------------------------------- the resident host's inbox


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


def _job_document(**overrides) -> dict:
    body = {"schema": admitted_job.SCHEMA, "entry": "cpu-image", "mode": "t2i",
            "idempotency_key": STORED_KEY, admitted_job.SESSION_KEY: dict(SESSION)}
    body.update(overrides)
    return body


def _run_folder(tmp_path: Path, name: str = "run") -> Path:
    """One run folder holding the job document the frame names."""
    run_root = tmp_path / name
    run_root.mkdir(parents=True, exist_ok=True)
    (run_root / rm.JOB_NAME).write_text(json.dumps(_job_document()), encoding="utf-8")
    return run_root


def _publish(tmp_path: Path, run_root: Path, *, name: str = "run") -> Path:
    """One frame, exactly as the job's own shell command publishes it."""
    inbox = tmp_path / "job-inbox"
    inbox.mkdir(exist_ok=True)
    path = inbox / f"{name}{admitted_job.FRAME_SUFFIX}"
    path.write_text(admitted_job.frame_text(admitted_job.job_frame(
        job=run_root / rm.JOB_NAME, run_root=run_root, result_path=run_root / "result.json",
        prepared=tmp_path / "prepared.json", timeout=30.0)), encoding="utf-8")
    return path


def test_the_resident_host_admits_the_published_frame_once_with_the_jobs_stored_key(tmp_path):
    runtime = _AdmittedRuntime()
    inbox = admitted_job.HostJobInbox(tmp_path / "job-inbox", opener=lambda path: runtime)
    frame = _publish(tmp_path, _run_folder(tmp_path))
    assert inbox.serve_once() is True
    _await_file(tmp_path / "run" / "result.json")

    calls = [name for name, _ in runtime.calls]
    assert calls[0] == "admit_task" and calls.count("admit_task") == 1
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
    # The frame is consumed exactly once and the job reads the host's result.
    assert not frame.exists() and list((tmp_path / "job-inbox").iterdir()) == []
    result = json.loads((tmp_path / "run" / "result.json").read_text(encoding="utf-8"))
    assert result == {"ok": True, "task_id": "task-1", "status": "completed",
                      "result": {"value": "one"}, "outputs": [{"name": "answer"}], "error": None}
    assert inbox.serve_once() is False


def test_a_refused_admission_is_reported_unsettled_and_never_retried(tmp_path):
    class Refusing(_AdmittedRuntime):
        def admit_task(self, **kwargs):
            self.calls.append(("admit_task", kwargs))
            raise RuntimeError("the Runtime refused the admission")

    runtime = Refusing()
    inbox = admitted_job.HostJobInbox(tmp_path / "job-inbox", opener=lambda path: runtime)
    _publish(tmp_path, _run_folder(tmp_path))
    with pytest.raises(RuntimeError):
        inbox.serve_once()
    result = json.loads((tmp_path / "run" / "result.json").read_text(encoding="utf-8"))
    # The submission may exist: the outcome is unknown, not a settled failure (SP-42).
    assert result["ok"] is False and result["status"] == "unknown"
    assert "refused" in result["error"]
    assert [name for name, _ in runtime.calls] == ["admit_task"]


def test_a_frame_a_reset_swept_is_never_admitted(tmp_path):
    runtime = _AdmittedRuntime()
    inbox = admitted_job.HostJobInbox(tmp_path / "job-inbox", opener=lambda path: runtime)
    run_root = _run_folder(tmp_path)
    frame = _publish(tmp_path, run_root)
    for path in sorted(run_root.iterdir()):
        path.unlink()  # the reset swept this job's run folder
    run_root.rmdir()
    assert inbox.serve_once() is True
    assert runtime.calls == [] and not (tmp_path / "run" / "result.json").exists()
    assert not frame.exists()


def test_a_frame_whose_result_is_already_published_is_never_admitted_twice(tmp_path):
    runtime = _AdmittedRuntime()
    inbox = admitted_job.HostJobInbox(tmp_path / "job-inbox", opener=lambda path: runtime)
    run_root = _run_folder(tmp_path)
    _publish(tmp_path, run_root)
    (run_root / "result.json").write_text("{}", encoding="utf-8")
    assert inbox.serve_once() is True
    assert runtime.calls == []
    assert (run_root / "result.json").read_text(encoding="utf-8") == "{}"


def test_the_transport_refuses_a_frame_that_proves_no_session_or_no_key(tmp_path):
    with pytest.raises(admitted_job.AdmissionError, match="retained generation session"):
        admitted_job.read_generation_job(_job_file(tmp_path, **{admitted_job.SESSION_KEY: None}))
    with pytest.raises(admitted_job.AdmissionError, match="idempotency key"):
        admitted_job.read_generation_job(_job_file(tmp_path, idempotency_key=""))
    with pytest.raises(admitted_job.AdmissionError, match="missing"):
        admitted_job.read_generation_job(_job_file(tmp_path, **{
            admitted_job.SESSION_KEY: {k: v for k, v in SESSION.items() if k != "capability_digest"}}))
    run_root = _run_folder(tmp_path)
    frame = json.loads(_publish(tmp_path, run_root).read_text(encoding="utf-8"))
    frame["result_path"] = "result.json"
    path = tmp_path / "job-inbox" / f"relative{admitted_job.FRAME_SUFFIX}"
    path.write_text(json.dumps(frame), encoding="utf-8")
    with pytest.raises(admitted_job.AdmissionError, match="absolute pod path"):
        admitted_job.read_frame(path)


def _job_file(tmp_path: Path, **overrides) -> Path:
    path = tmp_path / "job.json"
    path.write_text(json.dumps(_job_document(**overrides)), encoding="utf-8")
    return path


# ------------------------------------------------------- the job's own shell command


def _pod_venv(tmp_path: Path) -> tuple[Path, Path]:
    """A pod venv whose interpreter records every start and then runs for real."""
    python = tmp_path / "pod-venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    starts = tmp_path / "pod-interpreter-starts.log"
    # One line per start, naming what the interpreter was asked to run, then the
    # real interpreter: the run is genuine, and so is what it did or did not start.
    python.write_text("#!/bin/sh\n"
                      f"printf '%s\\n' \"$1\" >> {shlex.quote(str(starts))}\n"
                      f"exec {shlex.quote(sys.executable)} \"$@\"\n", encoding="utf-8")
    python.chmod(0o755)
    return python.parent.parent, starts


def _run_the_pod_command(tmp_path, monkeypatch):
    """Run one job's own command on a sandboxed pod, with the resident inbox beside it."""
    pod = tmp_path / "pod"
    paths = {"root": str(pod), "data_root": str(pod / "data"),
             "source_manifest": str(pod / "source-manifest.json"),
             "ready": str(pod / "ready.json"), "prepared": str(pod / "prepared.json"),
             "active": str(pod / "active-job.json"), "lock": str(pod / "reset.lock"),
             "prepared_env": "ASTRID_PREPARED_CONNECTION"}
    venv, starts = _pod_venv(tmp_path)
    run_root = pod / "runs" / "abc"
    run_root.mkdir(parents=True)
    (run_root / rm.JOB_NAME).write_text(json.dumps(_job_document()), encoding="utf-8")
    for name in ("ready.json", "prepared.json"):
        (pod / name).write_text("{}", encoding="utf-8")
    monkeypatch.setattr(rm, "pod_paths", lambda: dict(paths))
    monkeypatch.setattr(rm, "POD_VENV", str(venv))
    # The two evidence helpers keep starting the pod interpreter; only its path is
    # this sandbox's, so the run is real without a pod's /opt/astrid.
    interpreter = str(venv / "bin" / "python")
    monkeypatch.setattr(rm, "finish_command", lambda root: _finish_command(root, python=interpreter))
    monkeypatch.setattr(rm, "manifest_command", lambda out: _manifest_command(out, python=interpreter))
    command = rm.generation_admission_command(str(run_root), timeout=30.0, job_id="deadbeef")
    script = pod / "pod-jobs" / "abc" / "command.sh"
    script.parent.mkdir(parents=True)
    script.write_text(command, encoding="utf-8")

    runtime = _AdmittedRuntime()
    inbox = admitted_job.HostJobInbox(admitted_job.inbox_dir(paths["data_root"]),
                                      opener=lambda path: runtime, poll_seconds=0.01)
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            inbox.serve_once()
            time.sleep(0.02)

    watcher = threading.Thread(target=serve, daemon=True)
    watcher.start()
    try:
        completed = subprocess.run(["bash", str(script)], cwd=str(script.parent),
                                   capture_output=True, text=True, timeout=120)
    finally:
        stop.set()
        watcher.join()
    return completed, runtime, paths, run_root, script.parent, starts


def test_the_rented_command_serves_the_job_without_starting_an_interpreter(tmp_path, monkeypatch):
    """Claim 1: the job's one command publishes the frame and waits for the host.

    The admission runs in the pod's already-resident host — here, the same
    consumer the host's claim loop drives — so no interpreter starts for the job
    and the result the job reads is the one the host wrote.
    """
    completed, runtime, paths, run_root, job_dir, starts = _run_the_pod_command(tmp_path, monkeypatch)
    assert completed.returncode == 0, completed.stderr
    assert [name for name, _ in runtime.calls].count("admit_task") == 1
    assert runtime.calls[0][1]["idempotency_key"] == STORED_KEY
    result = json.loads((run_root / "result.json").read_text(encoding="utf-8"))
    assert result["ok"] is True and result["task_id"] == "task-1"
    assert f"{rm.RESULT_MARK}{json.dumps(result, sort_keys=True)}" in completed.stdout
    assert rm.MANIFEST_MARK in completed.stdout
    # The job's own record is the cold route's document, with the job's own folder.
    assert json.loads((Path(paths["root"]) / "active-job.json").read_text(encoding="utf-8")) == {
        "job_dir": str(job_dir), "run_dir": str(run_root), "run_id": "abc"}
    # No interpreter started for the job: the run-log helper (one ``-c`` program)
    # and the manifest helper (one program on stdin) are the only starts left.
    assert starts.read_text(encoding="utf-8").splitlines() == ["-c", "-"]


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


def test_two_published_jobs_across_a_real_reset_run_on_one_retained_child(tmp_path, monkeypatch):
    """Claim 1 and RS1.7 together: two admitted jobs, one retained child, one reset.

    The frames are the ones the job's own command publishes (``frame_text`` of the
    same ``job_frame``), and the consumer is the pod's resident host. The Runtime's
    own input resolution is not this card's subject: the double stands in for it,
    taking each job's declared inputs from the document its frame names and
    reporting the task terminal once the host settled it.
    """
    from astrid.core.execution import generic_host
    from tests.core.execution.test_generation_warm_session_sp3 import _production_pack, _real_reset

    root, host, _runtime = _production_pack(tmp_path)
    launches: list[list[str]] = []
    launched = generic_host.popen_owned_group

    def counting_popen(argv, **kwargs):
        launches.append(list(argv))
        return launched(argv, **kwargs)

    monkeypatch.setattr(generic_host, "popen_owned_group", counting_popen)
    session = {"root": str(Path(generic_host.__file__).resolve().parents[3]), "python": sys.executable,
               "owner_dir": str(tmp_path / "generation-owner"), "source_digest": "source-1",
               "config_digest": "config-1", "readiness_timeout": 60.0, "release_timeout": 30.0,
               "capability_id": "sp3prod.render", "capability_digest": "c" * 64,
               "input_object_ids": ["object-1"], "project_id": "demo"}
    runtime = _PodRuntime()
    host.client = runtime
    host.register()
    data_root = tmp_path / "pod" / "data"
    inbox = admitted_job.HostJobInbox(admitted_job.inbox_dir(data_root), opener=lambda path: runtime)
    try:
        first = _serve_one_job(inbox, host, runtime, tmp_path, session, value="one", run_id="run-1")
        assert first["ok"] is True
        assert len(launches) == 1, launches
        assert launches[0][4:6] == ["astrid.core.execution.generic_host_worker", "--generation-session"]
        binding = host.managed_tool_session.current_binding

        # A real per-job reset sweeps both of the job's folders and keeps the child.
        run_dir, job_dir = tmp_path / "runs" / "run-1", tmp_path / "pods" / "job-1"
        (run_dir / "out.bin").write_bytes(b"stale")
        job_dir.mkdir(parents=True)
        _real_reset(tmp_path, monkeypatch, run_dir=run_dir, job_dir=job_dir)
        assert not run_dir.exists() and not job_dir.exists()
        assert host.managed_tool_session.current_binding == binding

        second = _serve_one_job(inbox, host, runtime, tmp_path, session, value="two", run_id="run-2")
        assert second["ok"] is True
        # No interpreter started for either job, and both ran on the same child.
        assert len(launches) == 1, launches
        assert first["result"]["process_evidence"]["process_id"] == \
            second["result"]["process_evidence"]["process_id"]
        assert first["result"]["process_evidence"]["process_id"] == \
            host.managed_tool_session.current_adapter.process.pid
        assert host.managed_tool_session.current_binding.process_birth_id == binding.process_birth_id
        assert first["result"]["process_evidence"]["returncode"] == 0
        # Each job's own action ran in the retained child and its output was published.
        assert first["result"]["action_result"]["value"] == "one"
        assert second["result"]["action_result"]["value"] == "two"
        assert first["result"]["action_result"]["pid"] == second["result"]["action_result"]["pid"]
        assert host.managed_tool_session.current_adapter.jobs == 2
        # One admission per job, each under its own job's stored key, same requirements.
        assert [row["idempotency_key"] for row in runtime.admissions] == ["one-stored-key", "two-stored-key"]
        assert [{k: v for k, v in row["spec"][admitted_job.SPEC_KEY].items()
                 if k not in {"value", "document"}} for row in runtime.admissions] == [session, session]
    finally:
        host.shutdown()


class _PodRuntime:
    """The pod's Runtime as both sides of the hand-off see it.

    ``admit_task`` is the job's one admission and returns the task envelope the
    host then serves; ``get_task`` reports the task terminal once the host settled
    it, which is what the job's own command waits for. The client surface the host
    settles through is the shared double's.
    """

    def __init__(self) -> None:
        from tests.test_generic_host import FakeRuntime

        self._client = FakeRuntime()
        self.admissions: list[dict] = []
        self.tasks: dict[str, dict] = {}
        self.outcomes: dict[str, dict] = {}

    def __getattr__(self, name):
        return getattr(self._client, name)

    def admit_task(self, **kwargs):
        self.admissions.append(kwargs)
        task_id = f"task-{len(self.admissions)}"
        session = {k: v for k, v in kwargs["spec"][admitted_job.SPEC_KEY].items()
                   if k not in {"value", "document"}}
        inputs = sorted(json.loads(Path(kwargs["spec"][admitted_job.SPEC_KEY]["document"]).read_text(
            encoding="utf-8"))["inputs"].items())
        self.tasks[task_id] = {"task": {
            "id": task_id, "capability": kwargs["capability_id"],
            "project_id": kwargs.get("project_id"), "attempt_id": f"attempt-{task_id}", "fence": 1,
            "spec": {"inputs": dict(inputs), admitted_job.SPEC_KEY: session}}}
        return {"data": {"task_id": task_id}}

    def get_task(self, task_id):
        outcome = self.outcomes.get(task_id)
        if outcome is None:
            return {"task_id": task_id, "status": "running"}
        return {"task_id": task_id, "status": "completed", "result": outcome, "outputs": []}

    def settle(self, task_id, lease_token, **payload):
        self.outcomes[task_id] = payload["result"]
        return self._client.settle(task_id, lease_token, **payload)

    def claim_next(self, **payload):  # pragma: no cover - the transport must never claim
        raise AssertionError("the rented transport admits the job; claiming queued work is not it")


def _serve_one_job(inbox, host, runtime, tmp_path, session, *, value: str, run_id: str) -> dict:
    """Publish one job's frame, let the resident host admit and serve it, read the result."""
    run_root = tmp_path / "runs" / run_id
    run_root.mkdir(parents=True, exist_ok=True)
    inbox.root.mkdir(parents=True, exist_ok=True)
    job = run_root / rm.JOB_NAME
    document = _job_document(
        idempotency_key=f"{value}-stored-key", inputs={"value": value},
        **{admitted_job.SESSION_KEY: {**session, "value": value, "document": str(job)}})
    job.write_text(json.dumps(document), encoding="utf-8")
    frame = inbox.root / f"{run_id}{admitted_job.FRAME_SUFFIX}"
    frame.write_text(admitted_job.frame_text(admitted_job.job_frame(
        job=job, run_root=run_root, result_path=run_root / "result.json",
        prepared=tmp_path / "prepared.json", timeout=30.0)), encoding="utf-8")
    assert inbox.serve_once() is True
    task_id = f"task-{len(runtime.admissions)}"
    outcome = host.run_task(runtime.tasks[task_id], lease_token="lease")
    assert outcome["task"]["status"] == "completed"
    _await_file(run_root / "result.json")
    return json.loads((run_root / "result.json").read_text(encoding="utf-8"))
