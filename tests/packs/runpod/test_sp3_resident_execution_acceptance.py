"""Plan 54 SP-3 acceptance: a warm job after a real per-job reset on the machine.

The row asks for one full job that attests the claim, then a **real per-job
reset**, then a second job with the same requirements: "it starts no Python
process, runs no audit, returns valid outputs, and the warm child keeps the same
pid and ``process_birth_id`` as the first job".

Everything here is production except the Runtime's HTTP surface. ``machine_case``
ships each job the way the controller does — the real ``Machine.start``, the
command it builds and the job document it ships. That command runs for real under
``bash`` on a sandbox pod; the pod's resident pack host is the real
``GenericPackHost``, fed by its own inbox worker (``_serve_job_inbox``) and served
by its retained generation child. The reset between the jobs is
``astrid.packs.runpod.pod_reset.reset`` itself. Only the daemon the frame's
prepared connection would open is doubled: backup, restore and replace are
admin calls, and the object store is the Runtime's, so neither is on this CPU.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from astrid.core.execution import generic_host, machine_host
from astrid.packs.runpod import admitted_job, machine as rm, pod_reset
from tests.core.execution.test_generation_warm_session_sp3 import _production_pack
from tests.packs.runpod.test_generation_admission_transport_sp3 import (  # noqa: F401
    _finish_command, _manifest_command, _pod_venv,
)
from tests.packs.runpod.test_generation_preparation import retained as retained  # noqa: F401
from tests.packs.runpod.test_machine import (  # noqa: F401
    _claim_machine, machine_case as machine_case,
)
from tests.packs.runpod.test_remote_placement import sources as sources  # noqa: F401
from tests.packs.runpod.test_target_selection import case as case  # noqa: F401
from tests.packs.runpod.test_warm_session import (  # noqa: F401
    lease_selection_case as lease_selection_case, small_lease as small_lease,
)
from tests.test_generic_host import FakeRuntime

#: The Runtime object ids this pod's object store holds, one per job's `value` input.
OBJECTS = {"value-one": "one", "value-two": "two"}


class _ResidentRuntime(FakeRuntime):
    """The pod's Runtime as both halves of the hand-off see it.

    ``admit_task`` is the job's one admission; it resolves the admitted input
    objects into the task envelope the host then serves, exactly as the Runtime's
    own object store would. ``get_task`` reports the task terminal once the host
    settled it, which is what the job's command waits for. Every other call is the
    shared client double's.
    """

    def __init__(self, objects):
        super().__init__()
        self.objects = dict(objects)
        self.admissions = []
        self.terminals = {}

    def admit_task(self, **kwargs):
        self.admissions.append(kwargs)
        task_id = f"task-{len(self.admissions)}"
        session = dict(kwargs["spec"][admitted_job.SPEC_KEY])
        # The Runtime resolves the job's declared inputs from the admitted object
        # ids; here each object *is* the job's `value` input.
        inputs = {"value": self.objects[object_id] for object_id in session["input_object_ids"]}
        self.tasks[task_id] = {"task": {
            "id": task_id, "capability": kwargs["capability_id"], "project_id": kwargs.get("project_id"),
            "attempt_id": f"attempt-{task_id}", "fence": 1,
            "spec": {"inputs": inputs, admitted_job.SPEC_KEY: session}}}
        return {"data": {"task_id": task_id}}

    def get_task(self, task_id):
        terminal = self.terminals.get(task_id)
        if terminal is None:
            return {"task_id": task_id, "status": "running"}
        return {"task_id": task_id, "status": "completed", "result": terminal["result"],
                "outputs": terminal["outputs"]}

    def settle(self, task_id, lease_token, **payload):
        self.terminals[task_id] = {"result": payload.get("result"),
                                   "outputs": payload.get("outputs") or []}
        return super().settle(task_id, lease_token, **payload)


def _pod_sandbox(tmp_path: Path, monkeypatch) -> tuple[dict, Path]:
    """One sandbox pod: its paths, its interpreter wrapper, and the one ready record.

    The interpreter wrapper is a real interpreter that records every start, so
    "this job started no Python process" is read off the run, not asserted about it.
    """
    pod = tmp_path / "pod"
    paths = {
        "root": str(pod), "data_root": str(pod / "data"),
        "source_manifest": str(pod / "source-manifest.json"),
        "ready": str(tmp_path / "ready.json"), "prepared": str(tmp_path / "prepared.json"),
        "active": str(tmp_path / "active-job.json"), "lock": str(tmp_path / "reset.lock"),
        "prepared_env": "ASTRID_PREPARED_CONNECTION",
    }
    venv, starts = _pod_venv(tmp_path)
    interpreter = str(venv / "bin" / "python")
    monkeypatch.setattr(rm, "pod_paths", lambda: dict(paths))
    monkeypatch.setattr(rm, "POD_VENV", str(venv))
    # The two evidence helpers keep starting the pod interpreter; only its path is
    # this sandbox's, so the run is real without a pod's /opt/astrid.
    monkeypatch.setattr(rm, "finish_command", lambda root: _finish_command(root, python=interpreter))
    monkeypatch.setattr(rm, "manifest_command", lambda out: _manifest_command(out, python=interpreter))
    # A ready pod: the reset's own records exist before the first job and are
    # rewritten by the real reset between jobs.
    for name in ("ready.json", "prepared.json"):
        (tmp_path / name).write_text("{}", encoding="utf-8")
    return paths, starts


def _runtime_data(tmp_path: Path, paths: dict) -> Path:
    """The pod's Runtime data root: catalog, owner credential and an empty realm template."""
    data_root = Path(paths["data_root"])
    realm = data_root / "realm"
    realm.mkdir(parents=True)
    store = sqlite3.connect(realm / "realm.sqlite3")
    with store:
        for table in pod_reset.JOB_TABLES:
            store.execute(f'CREATE TABLE "{table}" (id TEXT PRIMARY KEY)')
    store.close()
    (data_root / "runtime" / "credentials").mkdir(parents=True)
    (data_root / "runtime" / "catalog.json").write_text(json.dumps(
        {"realms": [{"realm_id": "sp3-realm", "data_root": str(realm)}]}), encoding="utf-8")
    (data_root / "runtime" / "credentials" / "owner.token").write_text(
        "sp3-owner-token", encoding="utf-8")
    template = tmp_path / "realm-template"
    template.mkdir()
    (template / "realm.sqlite3").write_bytes(b"")
    return template


def _real_reset(tmp_path: Path, monkeypatch, *, paths: dict, template: Path,
                run_dir: Path, job_dir: Path) -> dict:
    """Run the production per-job reset over this sandbox pod; only its HTTP calls are doubled."""
    data_root = Path(paths["data_root"])
    realm = data_root / "realm"
    calls: list[str] = []

    def post(endpoint, token, path, body, *, timeout=600):
        calls.append(path)
        if path == "/v1/restore":
            Path(body["destination"]).mkdir(parents=True)
            return {}
        assert path == "/v1/replace", path
        candidate = Path(body["candidate"])
        shutil.rmtree(realm)
        candidate.rename(realm)
        return {"state": "complete", "superseded_root": str(realm.parent / "superseded")}

    monkeypatch.setattr(pod_reset, "_post", post)
    connection = {"endpoint": "http://127.0.0.1:1", "realm_id": "sp3-realm",
                  "credential_file": str(data_root / "runtime" / "credentials" / "owner.token"),
                  "actor_id": "owner"}
    steps = pod_reset.reset(
        run_dir=run_dir, job_dir=job_dir, ensure=lambda: connection, data_root=data_root,
        template=template, lock=Path(paths["lock"]), prepared=Path(paths["prepared"]),
        ready=Path(paths["ready"]), active=Path(paths["active"]), runs_root=Path(run_dir).parent)
    assert calls == ["/v1/restore", "/v1/replace"]
    return steps


def _session(tmp_path: Path, *, value: str) -> dict:
    """One job's admitted tuple: the same launch fields, its own input object."""
    return {
        "root": str(Path(generic_host.__file__).resolve().parents[3]), "python": sys.executable,
        "owner_dir": str(tmp_path / "generation-owner"), "source_digest": "source-1",
        "config_digest": "config-1", "readiness_timeout": 60.0, "release_timeout": 30.0,
        "capability_id": "sp3prod.render", "capability_digest": "c" * 64,
        "input_object_ids": [f"value-{value}"], "project_id": "demo",
    }


def _drive(host, runtime, served: set, stop: threading.Event, errors: list) -> None:
    """The host's own worker: admit one published frame, then serve the task it admitted."""
    while not stop.is_set():
        try:
            host._serve_job_inbox()
            for task_id, task in list(runtime.tasks.items()):
                if task_id in served:
                    continue
                served.add(task_id)
                host.run_task(task, lease_token="lease")
        except Exception as exc:  # noqa: BLE001 - the test reports it; nothing is swallowed
            errors.append(exc)
            return
        time.sleep(0.02)


class _Ran:
    """One job as the machine shipped it and as the pod served it."""

    def __init__(self, run, run_root: Path, script: Path, completed, result: dict) -> None:
        self.run, self.run_root, self.script = run, run_root, script
        self.completed, self.result = completed, result
        self.claim = None


def _command(ran: _Ran) -> str:
    """The command the machine shipped for this job."""
    return ran.script.read_text(encoding="utf-8")


def _run_one(c, tmp_path: Path, monkeypatch, paths: dict, *, ordinal: int, value: str) -> _Ran:
    """Ship job ``ordinal`` with the real machine, then run its own command on the sandbox pod.

    The pod's launcher is replaced because the shared ``machine_case`` fixture files
    each job by the cold route's own `` generate `` text; this job's command is the
    one the controller pins a worker digest for.
    """
    _claim_machine(c)
    base = c.job(ordinal)
    # The Runtime task this job is admitted from: its own generation intent, its
    # resolved inputs, and the generation session its admission names.
    task_data = {"project_id": "demo",
                 "generation_intent": {"metadata": {"model": "cpu-image", "mode": "t2i"}},
                 "spec": {"generation_session": _session(tmp_path, value=value),
                          "inputs": dict(base.inputs)}}
    provider = SimpleNamespace(provider_account_ref="acct")
    owner = SimpleNamespace(provider_account_ref="acct", get=lambda **kwargs: provider)
    selected = SimpleNamespace(paid=False, lifecycle=None, contribution=None)
    _provider, warm = machine_host._admit_machine_job(
        owner, selected, task_data, {"kind": "runpod", "engine": "comfyui"}, dict(base.inputs),
        root=base.scratch, task_id="task", attempt_id=f"attempt-{ordinal}", fence=1, terminal={})
    # The machine job the host admitted names the session this job is served by.
    assert warm.policy[rm.GENERATION_SESSION_KEY]["capability_id"] == "sp3prod.render"
    monkeypatch.setattr(rm, "RUNS_ROOT", str(base.scratch / "pod-runs"))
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
    claim = c.machine.claim(warm)
    run = c.machine.start(claim, warm)
    _job_id, command = shipped[-1]
    run_root = Path(run.remote_root)
    run_root.mkdir(parents=True, exist_ok=True)
    # The controller's one handoff archive, at the path its command extracts it from.
    (run_root / "job-inputs.tar").write_bytes(c.pod.files[f"{run.remote_root}/job-inputs.tar"])
    script = Path(paths["root"]) / "pod-jobs" / run.job_id / "command.sh"
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(command, encoding="utf-8")
    completed = subprocess.run(["bash", str(script)], cwd=str(script.parent),
                              capture_output=True, text=True, timeout=600)
    assert completed.returncode == 0, (completed.returncode, completed.stdout, completed.stderr)
    assert (run_root / "result.json").is_file(), (completed.stdout, completed.stderr)
    result = json.loads((run_root / "result.json").read_text(encoding="utf-8"))
    ran = _Ran(run, run_root, script, completed, result)
    ran.claim = claim
    return ran


def test_sp3_a_warm_job_after_a_real_reset_starts_no_python_and_runs_no_audit(
        machine_case, tmp_path, monkeypatch):
    c = machine_case
    paths, starts = _pod_sandbox(tmp_path, monkeypatch)
    _root, host, _fixture_runtime = _production_pack(tmp_path)
    runtime = _ResidentRuntime(OBJECTS)
    host.client = runtime
    host.register()
    # The pod host the reset may sweep, and the inbox its job frames are published to.
    data_root = Path(paths["data_root"])
    host.attempt_base = data_root / "runtime" / "host-output" / "attempts"
    host.job_inbox_support_root = data_root / admitted_job.SUPPORT_DIRNAME
    template = _runtime_data(tmp_path, paths)
    # The frame's prepared connection is the Runtime's; on CPU it is this double.
    monkeypatch.setattr(admitted_job, "_open_prepared", lambda path: runtime)

    launches: list[list[str]] = []
    launched = generic_host.popen_owned_group

    def counting_popen(argv, **kwargs):
        launches.append(list(argv))
        return launched(argv, **kwargs)

    monkeypatch.setattr(generic_host, "popen_owned_group", counting_popen)
    stop, errors, served = threading.Event(), [], set()
    worker = threading.Thread(target=_drive, args=(host, runtime, served, stop, errors), daemon=True)
    worker.start()
    try:
        # ---- Job one: a full job, served by the retained child the machine hands it to.
        first = _run_one(c, tmp_path, monkeypatch, paths, ordinal=1, value="one")
        assert first.completed.returncode == 0, first.completed.stderr
        before = starts.read_text(encoding="utf-8").splitlines()
        # The job's own command is one admission: no local run, no re-audit and no
        # catalogue listing anywhere on this route.
        assert "--placement local" not in _command(first) and "generate cpu-image" not in _command(first)
        assert "generate list --json" not in _command(first) and "attestation entry" not in _command(first)
        assert "bin/astrid" not in _command(first)  # no per-job executor starts on this route
        # Nothing but the pod's two log/manifest evidence helpers started: the job's
        # own generation ran in the retained child, not in a process of its own.
        assert before == ["-c", "-"], before
        assert len(launches) == 1, launches
        assert launches[0][4:6] == ["astrid.core.execution.generic_host_worker", "--generation-session"]
        binding = host.managed_tool_session.current_binding
        child_birth = binding.process_birth_id
        assert first.result["ok"] is True and first.result["status"] == "completed"
        assert first.result["result"]["action_result"] == {
            "value": "one", "sha256": hashlib.sha256(b"answer:one").hexdigest(),
            "pid": host.managed_tool_session.current_adapter.process.pid}
        assert first.result["result"]["process_evidence"]["returncode"] == 0
        assert first.result["result"]["process_evidence"]["process_id"] == \
            host.managed_tool_session.current_adapter.process.pid
        assert runtime.uploaded_objects and any(
            row["data"] == b"answer:one" for row in runtime.uploaded_objects.values())
        assert json.loads(Path(paths["active"]).read_text(encoding="utf-8"))["run_dir"] == str(first.run_root)

        # The job's own invocation settles on the machine, then the per-job reset runs.
        c.host.settle(first.claim.lease)
        assert c.read()["lease"]["state"] == "idle"

        # ---- The real per-job reset: both of the job's folders and the host's own
        # attempt scratch are swept; the resident host and its child are not.
        job_dir = first.script.parent
        steps = _real_reset(tmp_path, monkeypatch, paths=paths, template=template,
                            run_dir=first.run_root, job_dir=job_dir)
        assert str(first.run_root) in steps["removed"] and str(job_dir) in steps["removed"]
        assert not first.run_root.exists() and not job_dir.exists()
        assert not Path(paths["active"]).exists()
        assert host.managed_tool_session.current_binding == binding
        assert len(launches) == 1

        # ---- Job two: the same requirements, after the reset.
        second = _run_one(c, tmp_path, monkeypatch, paths, ordinal=2, value="two")
        assert second.completed.returncode == 0, second.completed.stderr
        after = starts.read_text(encoding="utf-8").splitlines()
        # One admission again, and the same evidence helpers — no audit, no catalogue
        # listing and no per-job interpreter on this job either.
        assert after[len(before):] == ["-c", "-"], after
        assert "--placement local" not in _command(second) and "generate cpu-image" not in _command(second)
        assert "generate list --json" not in _command(second) and "attestation entry" not in _command(second)
        assert "bin/astrid" not in _command(second)  # no per-job executor starts on this route
        # No Python process started for the second job, and the same child served both.
        assert len(launches) == 1, launches
        assert second.result["ok"] is True
        assert second.result["result"]["action_result"]["value"] == "two"
        assert second.result["result"]["action_result"]["sha256"] == hashlib.sha256(b"answer:two").hexdigest()
        assert second.result["result"]["process_evidence"]["process_id"] == \
            first.result["result"]["process_evidence"]["process_id"]
        assert host.managed_tool_session.current_binding == binding
        assert host.managed_tool_session.current_binding.process_birth_id == child_birth
        assert host.managed_tool_session.current_adapter.jobs == 2
        assert runtime.uploaded_objects and any(
            row["data"] == b"answer:two" for row in runtime.uploaded_objects.values())
        # One admission per job, each under its own job's stored key, one set of requirements.
        assert [row["idempotency_key"] for row in runtime.admissions] == \
            ["remote:task:attempt-1", "remote:task:attempt-2"]
        assert [row["spec"][admitted_job.SPEC_KEY]["config_digest"] for row in runtime.admissions] == \
            ["config-1", "config-1"]
        assert errors == []
    finally:
        stop.set()
        worker.join(timeout=30)
        host.shutdown()
