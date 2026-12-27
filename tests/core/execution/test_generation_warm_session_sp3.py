"""Plan 54 SP-3: one retained child serves generation jobs, across a real reset.

The host, ManagedToolSession, the real worker process and the production
per-job reset all run. Only the Runtime's HTTP surface is doubled: backup,
restore and replace belong to the Runtime daemon, which is not on this CPU.
The reset itself is ``astrid.packs.runpod.pod_reset.reset`` — its lock, catalog
lookup, realm replacement, sweep and ready write — so the assertion "a second
job starts no Python process" is made around the real reset, not a stub.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest
import yaml

from astrid.core.execution import generic_host
from astrid.core.execution.generic_host import GenericPackHost
from astrid.packs.runpod import pod_reset

#: The generation action: writes its output file, prints to both streams, and
#: reports the interpreter that ran it so the test can see one retained child.
ACTION = (
    "import hashlib, os, sys\n"
    "from pathlib import Path\n"
    "def run(value='default', out=''):\n"
    "    print('job stdout ' + str(value))\n"
    "    sys.stderr.write('job stderr ' + str(value) + '\\n')\n"
    "    payload = ('answer:' + str(value)).encode()\n"
    "    target = Path(out) / 'answer.txt'\n"
    "    target.parent.mkdir(parents=True, exist_ok=True)\n"
    "    target.write_bytes(payload)\n"
    "    return {'value': value, 'sha256': hashlib.sha256(payload).hexdigest(), 'pid': os.getpid()}\n"
)


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("ASTRID_SOURCE_STATE", str(tmp_path / "absent-state.json"))
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)


def _pack(tmp_path: Path):
    root = tmp_path / "packs" / "sp3warm"
    source = root / "actions" / "render.py"
    source.parent.mkdir(parents=True)
    source.write_text(ACTION)
    declaration = {
        "description": "A generation action that writes one output file.",
        "invocation": {"kind": "python", "path": "actions/render.py", "function": "run"},
        "inputs": [
            {"name": "value", "type": "string", "required": False, "default": "default"},
            {"name": "out", "type": "string", "required": False, "default": ""},
        ],
        "outputs": {},
        "metadata": {"adapter_family": "cpu", "resource_keys": ["cpu"], "project_scope": "optional"},
    }
    (root / "pack.yaml").write_text(yaml.safe_dump({
        "schema_version": 3, "id": "sp3warm", "name": "Sp3 Warm", "version": "1.0.0",
        "pack_api": "2.0", "actions": {"render": declaration}}))
    host = GenericPackHost(pack_roots=[root], executor_id="sp3-owner")
    assert [record.id for record in host.discover()] == ["sp3warm.render"]
    definition, admission = host.admit(capability_kind="executor", capability_id="sp3warm.render")
    return root, host, definition, admission


#: The production action: a v3 python action writing its declared output
#: relative to the attempt directory, exactly as the per-job worker does.
PRODUCTION_ACTION = (
    "import hashlib, os, sys\n"
    "from pathlib import Path\n"
    "def run(value='default'):\n"
    "    print('job stdout ' + str(value))\n"
    "    sys.stderr.write('job stderr ' + str(value) + '\\n')\n"
    "    payload = ('answer:' + str(value)).encode()\n"
    "    target = Path('outputs') / 'answer.txt'\n"
    "    target.parent.mkdir(parents=True, exist_ok=True)\n"
    "    target.write_bytes(payload)\n"
    "    return {'value': value, 'sha256': hashlib.sha256(payload).hexdigest(), 'pid': os.getpid()}\n"
)


def _production_pack(tmp_path: Path):
    """One pack whose action a ``run_task`` job can reach on CPU."""
    root = tmp_path / "packs" / "sp3prod"
    source = root / "actions" / "render.py"
    source.parent.mkdir(parents=True)
    source.write_text(PRODUCTION_ACTION)
    declaration = {
        "description": "A generation action that writes one declared output file.",
        "invocation": {"kind": "python", "path": "actions/render.py", "function": "run"},
        "inputs": [{"name": "value", "type": "string", "required": False, "default": "default"}],
        "outputs": [{"name": "answer", "type": "file", "mode": "create",
                     "path_template": "{out}/answer.txt", "artifact_type": "text/plain"}],
        "metadata": {"adapter_family": "cpu", "resource_keys": ["cpu"], "project_scope": "optional"},
    }
    (root / "pack.yaml").write_text(yaml.safe_dump({
        "schema_version": 3, "id": "sp3prod", "name": "Sp3 Prod", "version": "1.0.0",
        "pack_api": "2.0", "actions": {"render": declaration}}))
    from tests.test_generic_host import FakeRuntime

    runtime = FakeRuntime()
    host = GenericPackHost(pack_roots=[root], client=runtime, executor_id="sp3-owner")
    assert host.discover()
    host.admit(capability_kind="executor", capability_id="sp3prod.render")
    return root, host, runtime


def _production_task(*, task_id: str, attempt_id: str, value: str,
                     generation_session: dict | None, capability: str = "sp3prod.render") -> dict:
    """One Runtime task envelope, as the pod host admits it."""
    outer = {"spec": {"inputs": {"value": value}}}
    if generation_session is not None:
        outer["generation_session"] = generation_session
    return {"task": {"id": task_id, "capability": capability, "project_id": "demo",
                     "attempt_id": attempt_id, "fence": 1, "spec": outer}}


def _job(definition, admission, attempt: Path, value: str) -> dict:
    """The per-invocation worker payload, as ``invoke_capability`` builds it."""
    return {
        "remotion_host_fd": None,
        "capability_kind": "executor",
        "capability_id": "sp3warm.render",
        "request": {"inputs": {"value": value, "out": str(attempt / "outputs")},
                    "out": str(attempt / "outputs"), "project": "demo",
                    "project_was_auto_resolved": True, "python_exec": sys.executable,
                    "verbose": True, "dry_run": False, "invocation": "runtime"},
        "definition": definition,
        "admission": admission,
        "result_path": str(attempt / ".astrid-capability-result.json"),
        "log_dir": str(attempt),
    }


def _run_job(host, definition, admission, attempt: Path, value: str, invocation_id: str):
    manager = host.managed_tool_session
    token = manager.admit(capability_id="vibecomfy.run", invocation_id=invocation_id)
    result = host.invoke_generation_session(token, _job(definition, admission, attempt, value), timeout=120)
    manager.settle(token, result_evidence={
        "generation": token.generation, "binding_identity": list(token.binding_identity),
        "token_id": token.token_id, "invocation_id": token.invocation_id})
    return result


def _real_reset(tmp_path: Path, monkeypatch, *, run_dir: Path, job_dir: Path) -> dict:
    """Run the production reset; only its Runtime HTTP calls are doubled."""
    data_root = tmp_path / "runtime-data"
    realm = data_root / "realm"
    realm.mkdir(parents=True)
    store = sqlite3.connect(realm / "realm.sqlite3")
    with store:
        for table in pod_reset.JOB_TABLES:
            store.execute(f'CREATE TABLE "{table}" (id TEXT PRIMARY KEY)')
    store.close()
    (data_root / "runtime").mkdir(parents=True, exist_ok=True)
    (data_root / "runtime" / "catalog.json").write_text(json.dumps(
        {"realms": [{"realm_id": "sp3-realm", "data_root": str(realm)}]}), encoding="utf-8")
    credentials = data_root / "runtime" / "credentials"
    credentials.mkdir(parents=True)
    (credentials / "owner.token").write_text("sp3-owner-token", encoding="utf-8")
    template = tmp_path / "realm-template"
    template.mkdir()
    (template / "realm.sqlite3").write_bytes(b"")

    calls: list[str] = []

    def post(endpoint, token, path, body, *, timeout=600):
        calls.append(path)
        if path == "/v1/restore":
            Path(body["destination"]).mkdir(parents=True)
            return {}
        assert path == "/v1/replace", path
        candidate = Path(body["candidate"])
        superseded = realm.parent / "superseded"
        shutil.rmtree(realm)
        candidate.rename(realm)
        return {"state": "complete", "superseded_root": str(superseded)}

    monkeypatch.setattr(pod_reset, "_post", post)
    connection = {"endpoint": "http://127.0.0.1:1", "realm_id": "sp3-realm",
                  "credential_file": str(credentials / "owner.token"), "actor_id": "owner"}
    steps = pod_reset.reset(
        run_dir=run_dir, job_dir=job_dir, ensure=lambda: connection, data_root=data_root,
        template=template, lock=tmp_path / "reset.lock", prepared=tmp_path / "prepared.json",
        ready=tmp_path / "ready.json", active=tmp_path / "active-job.json",
        runs_root=run_dir.parent)
    assert calls == ["/v1/restore", "/v1/replace"]
    return steps


def test_sp3_second_job_after_a_real_reset_starts_no_python_process(tmp_path, monkeypatch):
    root, host, definition, admission = _pack(tmp_path)
    starts: list[list[str]] = []
    launched = generic_host.popen_owned_group

    def counting_popen(argv, **kwargs):
        starts.append(list(argv))
        return launched(argv, **kwargs)

    monkeypatch.setattr(generic_host, "popen_owned_group", counting_popen)
    binding = host.prepare_generation_session(
        owner_dir=tmp_path / "owner", root=root, python=sys.executable,
        source_digest="source-1", config_digest="config-1",
        readiness_timeout=60.0, release_timeout=30.0)
    # Registered and resolved exactly as the Wan warm session is today.
    assert host._warm_session() == ("vibecomfy.run", "child process ended")
    try:
        first = _run_job(host, definition, admission, tmp_path / "attempts" / "one", "one", "job-1")
        assert first.payload["action_result"] == {
            "value": "one", "sha256": hashlib.sha256(b"answer:one").hexdigest(), "pid": first.process_id}
        assert (tmp_path / "attempts" / "one" / "outputs" / "answer.txt").read_bytes() == b"answer:one"

        run_dir = tmp_path / "runs" / "run-1"
        (run_dir / "out.bin").parent.mkdir(parents=True)
        (run_dir / "out.bin").write_bytes(b"stale")
        job_dir = tmp_path / "pod-jobs" / "job-1"
        job_dir.mkdir(parents=True)
        (job_dir / "command.sh").write_text("#!/bin/sh\n", encoding="utf-8")
        steps = _real_reset(tmp_path, monkeypatch, run_dir=run_dir, job_dir=job_dir)
        assert sorted(Path(removed).name for removed in steps["removed"]) == ["job-1", "run-1"]
        assert not run_dir.exists() and not job_dir.exists()
        assert host.managed_tool_session.current_binding == binding

        second = _run_job(host, definition, admission, tmp_path / "attempts" / "two", "two", "job-2")

        # No Python process started for the second job, and the same child ran both.
        assert len(starts) == 1
        assert starts[0][4:6] == ["astrid.core.execution.generic_host_worker", "--generation-session"]
        assert (first.process_id, first.session_birth) == (second.process_id, second.session_birth)
        assert first.session_birth == binding.process_birth_id
        assert first.jobs == 1 and second.jobs == 2
        assert second.payload["action_result"]["pid"] == first.process_id
        assert (tmp_path / "attempts" / "two" / "outputs" / "answer.txt").read_bytes() == b"answer:two"
        # Job output went to the job's own files, never into the control stream.
        assert (tmp_path / "attempts" / "two" / ".astrid-job-stdout.log").read_text(
            encoding="utf-8").strip() == "job stdout two"
        assert (tmp_path / "attempts" / "one" / ".astrid-job-stderr.log").read_text(
            encoding="utf-8").strip() == "job stderr one"

        # The same admitted tuple re-prepares to the retained child, not a new one.
        assert host.prepare_generation_session(
            owner_dir=tmp_path / "owner", root=root, python=sys.executable,
            source_digest="source-1", config_digest="config-1",
            readiness_timeout=60.0, release_timeout=30.0) == binding
        assert len(starts) == 1
    finally:
        host.shutdown()


def test_sp3_a_changed_requirement_replaces_the_retained_child(tmp_path, monkeypatch):
    root, host, definition, admission = _pack(tmp_path)
    starts = []
    launched = generic_host.popen_owned_group

    def counting_popen(argv, **kwargs):
        starts.append(list(argv))
        return launched(argv, **kwargs)

    monkeypatch.setattr(generic_host, "popen_owned_group", counting_popen)
    params = {"owner_dir": tmp_path / "owner", "root": root, "python": sys.executable,
              "source_digest": "source-1", "readiness_timeout": 60.0, "release_timeout": 30.0}
    try:
        first = host.prepare_generation_session(config_digest="config-1", **params)
        job = _run_job(host, definition, admission, tmp_path / "attempts" / "one", "one", "job-1")
        replacement = host.prepare_generation_session(config_digest="config-2", **params)
        assert replacement.execution_identity != first.execution_identity
        assert replacement.process_birth_id != first.process_birth_id
        assert host.managed_tool_session.current_binding == replacement
        assert len(starts) == 2

        second = _run_job(host, definition, admission, tmp_path / "attempts" / "two", "two", "job-2")
        assert second.process_id != job.process_id
        assert second.payload["action_result"]["pid"] == second.process_id
        assert (tmp_path / "attempts" / "two" / "outputs" / "answer.txt").read_bytes() == b"answer:two"
    finally:
        host.shutdown()


def test_sp3_run_task_serves_a_named_generation_session_without_a_second_python(tmp_path, monkeypatch):
    """The production task route itself selects the retained child.

    Two Runtime tasks whose admission names one generation session complete
    through ``run_task``; the first starts the retained interpreter (one
    ``popen_owned_group``) and the second reuses it — no per-job worker
    (``spawn_task_scope``) is launched for either. A third task that names no
    session keeps today's verified per-job route, so the selection is
    fail-closed rather than a global change of route.
    """
    root, host, runtime = _production_pack(tmp_path)
    child_launches: list[list[str]] = []
    job_launches: list[list[str]] = []
    launch_child = generic_host.popen_owned_group
    launch_job = generic_host.spawn_task_scope

    def counting_child(argv, **kwargs):
        child_launches.append(list(argv))
        return launch_child(argv, **kwargs)

    def counting_job(argv, **kwargs):
        job_launches.append(list(argv))
        return launch_job(argv, **kwargs)

    monkeypatch.setattr(generic_host, "popen_owned_group", counting_child)
    monkeypatch.setattr(generic_host, "spawn_task_scope", counting_job)
    session = {
        "root": str(Path(generic_host.__file__).resolve().parents[3]),
        "python": sys.executable,
        "owner_dir": str(tmp_path / "generation-owner"),
        "source_digest": "source-1",
        "config_digest": "config-1",
        "readiness_timeout": 60.0,
        "release_timeout": 30.0,
    }
    host.register()

    def run(ordinal: int, value: str, *, named: bool) -> dict:
        task = _production_task(task_id=f"sp3-task-{ordinal}", attempt_id=f"sp3-attempt-{ordinal}",
                                value=value, generation_session=session if named else None)
        runtime.tasks[task["task"]["id"]] = task
        assert host.run_task(task, lease_token="lease")["task"]["status"] == "completed"
        return runtime.settlements[-1][2]["result"]

    try:
        first = run(1, "one", named=True)
        second = run(2, "two", named=True)

        # One retained interpreter served both jobs; neither started a worker.
        assert len(child_launches) == 1, child_launches
        assert child_launches[0][4:6] == ["astrid.core.execution.generic_host_worker", "--generation-session"]
        assert job_launches == []
        birth = host.managed_tool_session.current_binding.process_birth_id
        assert first["process_evidence"]["process_id"] == second["process_evidence"]["process_id"]
        assert first["process_evidence"]["process_id"] == host.managed_tool_session.current_adapter.process.pid
        assert first["process_evidence"]["returncode"] == 0
        # The production job's own action ran in the retained child, not a new one.
        assert first["action_result"]["pid"] == first["process_evidence"]["process_id"]
        assert second["action_result"]["value"] == "two"
        assert first["action_result"]["sha256"] == hashlib.sha256(b"answer:one").hexdigest()
        # Each job's declared output was harvested and published.
        assert {row["data"] for row in runtime.uploaded_objects.values()} >= {b"answer:one", b"answer:two"}
        assert [row.get("name") for row in runtime.settlements[0][2]["outputs"]] == ["answer"]
        # The retained child is the warm session this host would keep warm.
        assert host._warm_session() == ("sp3prod.render", "child process ended")
        assert host.managed_tool_session.current_binding.process_birth_id == birth
        assert host.managed_tool_session.current_adapter.jobs == 2

        # A job that names no session keeps the verified per-job route.
        run(3, "three", named=False)
        assert len(child_launches) == 1
        assert len(job_launches) == 1
        assert "astrid.core.execution.generic_host_worker" in job_launches[0]
    finally:
        host.shutdown()


#: A command-declaring action: the definition launches its own argv for every
#: job (the shape ``vibecomfy.run`` carries). A per-job worker would start one
#: interpreter for the definition; the retained child runs it in-process, so
#: the definition's own argv is the only process the job adds. One line, because
#: a manifest ``argv`` item is a single line (the v3 schema's ``non_blank``).
COMMAND_ACTION = (
    "import hashlib, sys; from pathlib import Path; "
    "value = sys.argv[1]; payload = ('command:' + value).encode(); "
    "target = Path(sys.argv[2]); target.parent.mkdir(parents=True, exist_ok=True); "
    "target.write_bytes(payload); print('command stdout ' + value)"
)


def _command_pack(tmp_path: Path):
    """One pack whose action declares its own per-job ``command`` argv."""
    root = tmp_path / "packs" / "sp3cmd"
    declaration = {
        "description": "A command action that launches its own argv per job.",
        "invocation": {"kind": "command", "command": {"argv": [
            "{python_exec}", "-c", COMMAND_ACTION, "{value}", "{out}/answer.txt"]}},
        "inputs": [{"name": "value", "type": "string", "required": False, "default": "default"}],
        "outputs": [{"name": "answer", "type": "file", "mode": "create",
                     "path_template": "{out}/answer.txt", "artifact_type": "text/plain"}],
        "metadata": {"adapter_family": "cpu", "resource_keys": ["cpu"], "project_scope": "optional"},
    }
    root.mkdir(parents=True)
    (root / "pack.yaml").write_text(yaml.safe_dump({
        "schema_version": 3, "id": "sp3cmd", "name": "Sp3 Command", "version": "1.0.0",
        "pack_api": "2.0", "permissions": [{"id": "subprocess", "reason": "Runs its own argv."}],
        "actions": {"render": declaration}}))
    from tests.test_generic_host import FakeRuntime

    runtime = FakeRuntime()
    host = GenericPackHost(pack_roots=[root], client=runtime, executor_id="sp3-owner")
    assert host.discover()
    host.admit(capability_kind="executor", capability_id="sp3cmd.render")
    return root, host, runtime


def test_sp3_a_command_declaring_definition_is_served_by_the_retained_child(tmp_path, monkeypatch):
    """A definition with its own per-job ``command`` is admitted to the retained child.

    ``_open_generation_session`` used to refuse any definition whose manifest
    declared a ``command``. The retained child executes the admitted definition
    in-process, so the command describes the job's argv, not a second
    interpreter: two ``run_task`` jobs naming one session are served by that one
    child (one ``popen_owned_group``), and the command's declared output is
    custodied. A job whose admission names no session is refused nothing — it
    keeps today's verified cold route — and an incomplete tuple still fails closed.
    """
    root, host, runtime = _command_pack(tmp_path)
    record = host.capabilities["sp3cmd.render"]
    assert record.definition.command is not None
    session = {
        "root": str(Path(generic_host.__file__).resolve().parents[3]),
        "python": sys.executable,
        "owner_dir": str(tmp_path / "generation-owner"),
        "source_digest": "source-1",
        "config_digest": "config-1",
        "readiness_timeout": 60.0,
        "release_timeout": 30.0,
    }
    # A job whose admission names no session keeps today's verified cold route.
    assert host._open_generation_session(task_data={"id": "sp3-cold"}, record=record) is None
    # A tuple that is present but incomplete fails closed rather than running cold.
    with pytest.raises(generic_host.HostError, match="missing explicit fields"):
        host._open_generation_session(
            task_data={"generation_session": {**session, "root": ""}}, record=record)

    child_launches: list[list[str]] = []
    job_launches: list[list[str]] = []
    launch_child = generic_host.popen_owned_group
    launch_job = generic_host.spawn_task_scope

    def counting_child(argv, **kwargs):
        child_launches.append(list(argv))
        return launch_child(argv, **kwargs)

    def counting_job(argv, **kwargs):
        job_launches.append(list(argv))
        return launch_job(argv, **kwargs)

    monkeypatch.setattr(generic_host, "popen_owned_group", counting_child)
    monkeypatch.setattr(generic_host, "spawn_task_scope", counting_job)
    host.register()

    def run(ordinal: int, value: str, *, named: bool) -> dict:
        task = _production_task(task_id=f"sp3-cmd-{ordinal}", attempt_id=f"sp3-cmd-attempt-{ordinal}",
                                value=value, generation_session=session if named else None,
                                capability="sp3cmd.render")
        runtime.tasks[task["task"]["id"]] = task
        assert host.run_task(task, lease_token="lease")["task"]["status"] == "completed"
        return runtime.settlements[-1][2]["result"]

    try:
        first = run(1, "one", named=True)
        second = run(2, "two", named=True)

        # One retained interpreter served both jobs; neither started a worker.
        assert len(child_launches) == 1, child_launches
        assert child_launches[0][4:6] == ["astrid.core.execution.generic_host_worker", "--generation-session"]
        assert job_launches == []
        assert first["process_evidence"]["process_id"] == second["process_evidence"]["process_id"]
        assert first["process_evidence"]["process_id"] == host.managed_tool_session.current_adapter.process.pid
        assert host.managed_tool_session.current_adapter.jobs == 2
        # Each job's own command produced its declared output, and it was custodied.
        assert {row["data"] for row in runtime.uploaded_objects.values()} >= {b"command:one", b"command:two"}
        assert [row.get("name") for row in runtime.settlements[0][2]["outputs"]] == ["answer"]

        # A job that names no session keeps the verified per-job route: it starts
        # a worker, while the retained child stays the only session process.
        run(3, "three", named=False)
        assert len(child_launches) == 1
        assert len(job_launches) == 1
        assert any("astrid.core.execution.generic_host_worker" in part for part in job_launches[0])
        assert any(row["data"] == b"command:three" for row in runtime.uploaded_objects.values())
    finally:
        host.shutdown()
