"""Pod billing deadlines, with fake clocks, provider and transport only."""
from __future__ import annotations

import ast
import base64
import importlib
import io
import json
import os
import shlex
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest

from tests.packs.runpod.test_generation_preparation import retained as retained  # noqa: F401
from tests.packs.runpod.test_remote_placement import sources as sources  # noqa: F401
from tests.packs.runpod.test_warm_session import (  # noqa: F401
    lease_selection_case as lease_selection_case, small_lease as small_lease,
)


class ProviderResponse(io.BytesIO):
    status: int


def provider_response(body: bytes, status: int = 200):
    response = ProviderResponse(body)
    response.status = status
    return response


def watchdog_module():
    return importlib.import_module("astrid.packs.runpod.pod_watchdog")


def write(path: Path, deadline: float, generation: int):
    path.write_text(json.dumps({"deadline": deadline, "generation": generation}))


def test_no_renewal_terminates_directly_at_deadline(tmp_path):
    module = watchdog_module()
    calls = []
    watch = module.Watchdog(tmp_path / "deadline", 100, terminate=lambda: calls.append("terminate"))
    assert not watch.tick(99)
    assert calls == []
    assert watch.tick(100)
    assert calls == ["terminate"]


def test_renewal_moves_deadline_and_older_generation_cannot_move_it_back(tmp_path):
    module = watchdog_module()
    path = tmp_path / "deadline"
    calls = []
    watch = module.Watchdog(path, 100, terminate=lambda: calls.append("terminate"))
    write(path, 120, 2)
    assert not watch.tick(99)
    write(path, 80, 1)
    assert not watch.tick(100)
    write(path, 500, 2)
    assert watch.tick(120)
    assert calls == ["terminate"]


@pytest.mark.parametrize("contents", [None, "invalid", '{"deadline": true, "generation": 4}'])
def test_missing_or_unreadable_file_keeps_last_deadline(tmp_path, contents):
    module = watchdog_module()
    path = tmp_path / "deadline"
    watch = module.Watchdog(path, 100, terminate=lambda: None)
    write(path, 110, 1)
    assert not watch.tick(90)
    if contents is None:
        path.unlink()
    else:
        path.write_text(contents)
    assert watch.tick(110)


@pytest.mark.parametrize("missing", ["RUNPOD_POD_ID", "RUNPOD_API_KEY"])
def test_missing_pod_identity_refuses_without_starting_process(tmp_path, monkeypatch, missing):
    module = watchdog_module()
    monkeypatch.setenv("RUNPOD_POD_ID", "fake-pod")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-pod-key")
    monkeypatch.delenv(missing)
    with pytest.raises(module.PodWatchdogError, match=missing):
        module.ensure_running(tmp_path / "deadline", 100)


def test_termination_retries_with_bounded_backoff_until_accepted(tmp_path, monkeypatch):
    module = watchdog_module()
    monkeypatch.setenv("RUNPOD_POD_ID", "fake-pod")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-pod-key")
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", tmp_path / "engine.log")
    monkeypatch.setattr(module.time, "time", lambda: 100)
    sleeps, methods = [], []
    monkeypatch.setattr(module.time, "sleep", sleeps.append)

    def request(req, timeout):
        methods.append(req.get_method())
        assert req.full_url == "https://api.runpod.io/v2/pods/fake-pod"
        assert req.data is None
        if req.get_method() == "GET":
            return provider_response(b'{"actions":["terminate"]}')
        assert timeout == 10
        if methods.count("DELETE") <= 8:
            raise URLError("unavailable")
        return provider_response(b"")

    monkeypatch.setattr(module, "urlopen", request)
    module.run(tmp_path / "deadline", 100)
    assert methods == ["GET"] + ["DELETE"] * 9
    assert sleeps == [1, 2, 4, 8, 16, 30, 30, 30]
    assert len((tmp_path / "engine.log").read_text().splitlines()) == 2


@pytest.mark.parametrize(("result", "access"), [
    ({"actions": ["terminate"]}, "reachable"),
    ({"actions": ["start"]}, "reachable"),
    ({}, "reachable"),
    (401, "denied"),
    (403, "denied"),
    (503, "unreachable"),
])
def test_identity_report_contains_names_only_and_read_only_authorisation(
        tmp_path, monkeypatch, result, access):
    module = watchdog_module()
    monkeypatch.setenv("RUNPOD_POD_ID", "fake-pod")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-pod-key")
    log = tmp_path / "engine.log"
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", log)

    def request(req, timeout):
        assert req.get_method() == "GET"
        assert req.full_url == "https://api.runpod.io/v2/pods/fake-pod"
        assert timeout == 2
        if isinstance(result, int):
            raise HTTPError(req.full_url, result, "fake-pod-key", {}, None)
        return provider_response(json.dumps({**result, "env": {"RUNPOD_API_KEY": "fake-pod-key"}}).encode())

    monkeypatch.setattr(module, "urlopen", request)
    assert module._report_identity() == access
    assert log.read_text() == (
        "pod_watchdog: identity=RUNPOD_POD_ID,RUNPOD_API_KEY "
        f"probe=GET-own-pod probe_status={result if isinstance(result, int) else 200} "
        f"access={access} delete_permission=unproven_until_used\n")
    assert "fake-pod" not in log.read_text()
    assert "fake-pod-key" not in log.read_text()



@pytest.mark.parametrize(("failure", "status"), [
    ("malformed-json", 200), ("transport", 0), ("missing-identity", 0),
])
def test_identity_probe_records_observed_status_when_unavailable(tmp_path, monkeypatch, failure, status):
    module = watchdog_module()
    monkeypatch.setenv("RUNPOD_POD_ID", "fake-pod")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-pod-key")
    log = tmp_path / "engine.log"
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", log)

    def request(*args, **kwargs):
        if failure == "transport":
            raise URLError("private transport detail")
        assert failure == "malformed-json"
        return provider_response(b"private malformed JSON", status=200)

    if failure == "missing-identity":
        monkeypatch.delenv("RUNPOD_API_KEY")
    monkeypatch.setattr(module, "urlopen", request)
    expected = "denied" if failure == "missing-identity" else "unreachable"
    assert module._report_identity() == expected
    line = log.read_text()
    assert f"probe_status={status}" in line
    assert "private" not in line
    assert "delete_permission=unproven_until_used" in line


def test_identity_probe_does_not_infer_status_from_mocked_body(tmp_path, monkeypatch):
    module = watchdog_module()
    monkeypatch.setenv("RUNPOD_POD_ID", "fake-pod")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-pod-key")
    log = tmp_path / "engine.log"
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", log)
    monkeypatch.setattr(module, "_request", lambda *args, **kwargs: {"actions": ["terminate"]})
    assert module._report_identity() == "unreachable"
    assert "probe_status=0" in log.read_text()


def test_first_start_identity_line_is_collected_by_host(retained, tmp_path, monkeypatch):
    from tests.packs.runpod.test_generation_preparation import _claim, _request_for_job

    module = watchdog_module()
    remote_log = module.IDENTITY_LOG_PATH
    log = tmp_path / "engine.log"
    monkeypatch.setenv("RUNPOD_POD_ID", "fake-pod")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-pod-key")
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", log)
    monkeypatch.setattr(module, "urlopen", lambda *a, **kw: provider_response(b'{"actions":["terminate"]}'))
    # The real first-start path writes its line before acknowledging readiness.
    with monkeypatch.context() as clock:
        clock.setattr(module.time, "time", lambda: 100)
        module.run(tmp_path / "deadline", 100)
    lines = log.read_text().splitlines(keepends=True)
    line = lines[0]
    assert lines[1] == "pod_watchdog: watchdog=armed delete_permission=unproven_until_used\n"
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", remote_log)
    c = retained
    original = c.pod.exec

    def execute(command, timeout=600):
        if command == f"grep '^{module.IDENTITY_MARK}' {remote_log} | tail -n 1":
            return 0, line, ""
        return original(command, timeout)

    monkeypatch.setattr(c.pod, "exec", execute)
    _claim(c)
    request, consent = _request_for_job(c)
    prepared = c.adapter.prepare(request, consent)
    collected = prepared.state.local_out / "logs" / "engine.log"
    c.pod.files.clear()  # The host copy survives loss of the pod.
    assert collected.read_text() == line
    assert "RUNPOD_POD_ID,RUNPOD_API_KEY" in collected.read_text()
    assert "fake-pod" not in collected.read_text()
    assert "fake-pod-key" not in collected.read_text()


@pytest.mark.parametrize("writer", ["claim", "keep", "settle"])
def test_host_writes_deadline_at_each_transition(retained, monkeypatch, writer):
    module = watchdog_module()
    c = retained
    writes = []
    original = module.write_deadline

    def capture(ops, deadline, generation):
        writes.append((deadline, generation))
        return original(ops, deadline, generation)

    monkeypatch.setattr(module, "write_deadline", capture)
    invocation = c.host.acquire(c.grant, requested_idle_seconds=10)
    if writer != "claim":
        writes.clear()
        if writer == "settle":
            c.host.settle(invocation)
        else:
            c.host.keep("pod-1", replace(c.grant, invocation_id="keep-watchdog"))
    saved = c.read()
    lease = saved["lease"]
    deadline = lease["idle_expires_at"] if lease["state"] == "idle" else lease["paid_expires_at"]
    assert len(writes) == 1
    assert writes[0][0] == deadline
    assert saved["self_stop"] == {"deadline": deadline, "generation": writes[0][1],
                                  "acknowledged": True}


def test_claim_releases_pod_when_watchdog_reports_missing_identity(retained, monkeypatch):
    module = watchdog_module()
    c = retained

    def refuse(ops, deadline, generation):
        raise module.PodWatchdogError("RunPod claim refused: pod watchdog missing RUNPOD_API_KEY; use a template with pod identity and claim again")

    monkeypatch.setattr(module, "write_deadline", refuse)
    with pytest.raises(module.PodWatchdogError, match="missing RUNPOD_API_KEY;.*claim again"):
        c.host.acquire(c.grant, requested_idle_seconds=10)
    assert c.deletes == ["pod-1"]
    assert c.read()["state"] == "cleanup_complete"
    assert c.creates == 1


def test_unacknowledged_watchdog_update_releases_paid_claim(retained, monkeypatch):
    module = watchdog_module()
    c = retained
    invocation = c.host.acquire(c.grant, requested_idle_seconds=10)
    monkeypatch.setattr(module, "write_deadline", lambda *args: False)
    with pytest.raises(module.PodWatchdogError, match="not acknowledged"):
        c.host.settle(invocation)
    assert c.deletes == ["pod-1"] and c.read()["state"] == "cleanup_complete"


@pytest.mark.parametrize("provider_state", ["gone", "stopped"])
def test_restart_after_self_stop_settles_released_without_replacement(retained, monkeypatch, provider_state):
    watchdog_module()
    from astrid.packs.runpod import worker_owner
    c = retained
    invocation = c.host.acquire(c.grant, requested_idle_seconds=10)
    c.host.settle(invocation)
    deadline = c.read()["self_stop"]["deadline"]
    c.host.close()
    c.clock.now = deadline + 1
    if provider_state == "gone":
        c.pods.clear()
    else:
        c.pods[0].update(desiredStatus="EXITED", actualStatus="EXITED")
    monkeypatch.setattr(worker_owner, "provider_pod_state", lambda *args: provider_state)
    owner = c.fresh()
    owner.recover()
    saved = c.read()
    assert saved["state"] == "cleanup_complete"
    assert saved["lease"]["ended"] == "self_stop"
    assert c.creates == 1


def test_transported_terminate_template_equals_exact_release_template(monkeypatch):
    from astrid.packs.runpod import h3_release

    module = watchdog_module()
    requests, release_calls = [], []
    provider = h3_release.RunPodProvider.__new__(h3_release.RunPodProvider)
    monkeypatch.setattr(provider, "request", lambda *a: release_calls.append(a))

    def execute(command, timeout):
        loader = ast.parse(shlex.split(command)[2])
        encoded = next(node.args[0].value for node in ast.walk(loader)
                       if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                       and node.func.attr == "b64decode")
        scope = {"__name__": "__pod_watchdog__"}
        exec(compile(base64.b64decode(encoded), "pod-watchdog.py", "exec"), scope)
        assert scope["POD_URL_TEMPLATE"] == h3_release.POD_URL_TEMPLATE
        assert scope["POD_TERMINATE_METHOD"] == h3_release.POD_TERMINATE_METHOD
        scope["urlopen"] = lambda req, **kw: requests.append(req) or io.BytesIO(b"")
        scope["_request"]("own/id", "fake-only")
        return 0, "", ""

    module.write_deadline(SimpleNamespace(exec=execute), 100, 1)
    provider.delete("own/id")
    assert release_calls == [("DELETE", "https://api.runpod.io/v2/pods/own%2Fid")]
    assert (requests[0].get_method(), requests[0].full_url) == release_calls[0]


def test_publication_writes_valid_new_bound_before_replacement_starts(tmp_path, monkeypatch):
    module = watchdog_module()
    path = tmp_path / "deadline"
    write(path, 100, 1)
    starts, deletes = [], []

    def start(path, deadline):
        starts.append(deadline)
        assert module._deadline(json.loads(path.read_text())) == (200, 2)
        replacement = module.Watchdog(path, deadline, terminate=lambda: deletes.append(True))
        assert not replacement.tick(100)

    monkeypatch.setattr(module, "ensure_running", start)
    module.publish(path, 200, 2)
    assert starts == [200] and deletes == []


def test_renewal_wins_between_initial_read_and_locked_expiry_decision(tmp_path, monkeypatch):
    module = watchdog_module()
    path = tmp_path / "deadline"
    write(path, 100, 1)
    deletes = []
    watch = module.Watchdog(path, 100, terminate=lambda: deletes.append(True))
    monkeypatch.setattr(module, "ensure_running", lambda *args: None)
    refresh = watch._refresh
    reads = []

    def interleave():
        refresh()
        reads.append(watch.generation)
        if len(reads) == 1:
            module.publish(path, 200, 2)

    monkeypatch.setattr(watch, "_refresh", interleave)
    assert not watch.tick(100)
    assert reads == [1, 2]
    assert not deletes and not path.with_suffix(".terminating").exists()


def test_termination_commitment_wins_and_refuses_later_publication(tmp_path, monkeypatch):
    import threading

    module = watchdog_module()
    path = tmp_path / "deadline"
    write(path, 100, 1)
    attempted, finished = threading.Event(), threading.Event()
    causes, starts = [], []
    monkeypatch.setattr(module, "ensure_running", lambda *a: starts.append(True))
    flock = module.fcntl.flock

    def lock(fd, operation):
        if threading.current_thread() is publisher:
            attempted.set()
        flock(fd, operation)

    def renew():
        try:
            module.publish(path, 200, 2)
        except module.PodWatchdogError as exc:
            causes.append(str(exc))
        finally:
            finished.set()

    publisher = threading.Thread(target=renew)
    monkeypatch.setattr(module.fcntl, "flock", lock)

    def delete():
        assert path.with_suffix(".terminating").exists()
        publisher.start()
        assert attempted.wait(2)
        assert not finished.is_set()  # DELETE still owns the publication lock.

    watch = module.Watchdog(path, 100, terminate=delete)
    assert watch.tick(100)
    publisher.join(timeout=2)
    assert not publisher.is_alive()
    assert causes == ["termination_committed"] and not starts
    assert json.loads(path.read_text()) == {"deadline": 100, "generation": 1}


@pytest.mark.parametrize("probe", [401, 403, 503, "RUNPOD_POD_ID", "RUNPOD_API_KEY"])
def test_startup_authorisation_controls_claim_and_exact_release(
        request, tmp_path, monkeypatch, capsys, probe):
    module = watchdog_module()
    c = request.getfixturevalue("retained")
    path = tmp_path / "deadline"
    log = tmp_path / "engine.log"
    monkeypatch.setattr(module, "DEADLINE_PATH", path)
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", log)
    monkeypatch.setenv("RUNPOD_POD_ID", "fake-pod")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-pod-key")
    if isinstance(probe, str):
        monkeypatch.delenv(probe)
    monkeypatch.setattr(module, "Watchdog", lambda *args, **kwargs:
                        pytest.fail("read-only evidence must not start a watchdog"))

    def probe_request(req, **kwargs):
        if req.get_method() != "GET":
            pytest.fail("the read-only authorization probe attempted a mutation")
        assert req.get_method() == "GET"
        assert req.full_url == "https://api.runpod.io/v2/pods/fake-pod"
        if isinstance(probe, int):
            raise HTTPError(req.full_url, probe, "fake-pod-key", {}, None)
        return provider_response(json.dumps(probe).encode())

    original_popen = module.subprocess.Popen

    def spawn(command, *args, **kwargs):
        if command[:2] != [module.sys.executable, str(module.PROGRAM_PATH)]:
            return original_popen(command, *args, **kwargs)
        deadline = c.read()["self_stop"]["deadline"]
        try:
            with monkeypatch.context() as clock:
                clock.setattr(module.time, "time", lambda: deadline)
                module.run(path, deadline)
        except module.PodWatchdogError:
            pass  # Simulate the child exiting after writing its fixed cause.
        return SimpleNamespace(poll=lambda: 1, wait=lambda **kw: 1, kill=lambda: None)

    original = c.pod.exec

    def execute(command, timeout=600):
        if command.startswith("python3 -c "):
            saved = c.read()["self_stop"]
            output = io.StringIO()
            with redirect_stdout(output):
                try:
                    module.main(["publish", saved["deadline"], saved["generation"]])
                except SystemExit as exc:
                    return exc.code, output.getvalue(), ""
            return 0, output.getvalue(), ""
        return original(command, timeout)

    monkeypatch.setattr(module, "urlopen", probe_request)
    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(c.pod, "exec", execute)
    # Paid claims require the independently running pod watchdog.
    with pytest.raises(module.PodWatchdogError, match="missing " + probe if isinstance(probe, str) else "not acknowledged"):
        c.host.acquire(c.grant, requested_idle_seconds=10)
    assert c.read()["self_stop"]["acknowledged"] is False
    assert c.read()["state"] == "cleanup_complete" and c.deletes == ["pod-1"]
    err = capsys.readouterr().err
    if not isinstance(probe, str):
        assert "can't stop itself" in err
        assert "delete_permission=unproven_until_used" in log.read_text()
    assert c.creates == 1 and not c.pod.job_log
    if log.exists():
        assert "fake-pod" not in log.read_text()
        assert "fake-pod-key" not in log.read_text()


def test_real_watchdog_startup_acknowledges_successful_paid_claim(retained, tmp_path, monkeypatch):
    import threading

    module = watchdog_module()
    c = retained
    path, log = tmp_path / "deadline", tmp_path / "engine.log"
    monkeypatch.setattr(module, "DEADLINE_PATH", path)
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", log)
    monkeypatch.setenv("RUNPOD_POD_ID", "fake-pod")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-pod-key")
    methods = []

    def request(req, timeout):
        methods.append(req.get_method())
        assert req.get_method() == "GET"
        return provider_response(b'{"actions":["terminate"]}')

    monkeypatch.setattr(module, "urlopen", request)
    stop, armed = threading.Event(), threading.Event()
    def tick(self, now):
        armed.set()
        return stop.wait(10)
    monkeypatch.setattr(module.Watchdog, "tick", tick)
    threads, errors = [], []

    class Child:
        def __init__(self, deadline):
            def run():
                try:
                    module.run(path, deadline)
                except BaseException as exc:
                    errors.append(exc)
            self.thread = threading.Thread(target=run, daemon=True)
            threads.append(self.thread)
            self.thread.start()
        def poll(self):
            return None if self.thread.is_alive() else 1
        def wait(self, timeout=None):
            self.thread.join(timeout)
            return 1
        def kill(self):
            stop.set()

    monkeypatch.setattr(module.subprocess, "Popen", lambda command, **kwargs: Child(float(command[-1])))
    original = c.pod.exec

    def execute(command, timeout=600):
        if command.startswith("python3 -c "):
            saved = c.read()["self_stop"]
            output = io.StringIO()
            with redirect_stdout(output):
                try:
                    module.main(["publish", saved["deadline"], saved["generation"]])
                except SystemExit as exc:
                    return exc.code, output.getvalue(), ""
            return 0, output.getvalue(), ""
        return original(command, timeout)

    monkeypatch.setattr(c.pod, "exec", execute)
    try:
        c.host.acquire(c.grant, requested_idle_seconds=10)
        assert armed.wait(2)
        assert c.read()["state"] == "claimed" and c.read()["self_stop"]["acknowledged"] is True
        assert methods == ["GET"] and not c.deletes
        assert "watchdog=armed delete_permission=unproven_until_used" in log.read_text()
        assert "fake-pod" not in log.read_text() and "fake-pod-key" not in log.read_text()
        assert c.read()["allocation_terminate_after"]
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=2)
    assert not errors and all(not thread.is_alive() for thread in threads)


def test_initial_watchdog_precedes_readiness_and_provider_verification(request, monkeypatch):
    from astrid.packs.runpod import worker_preparation

    module = watchdog_module()
    c = request.getfixturevalue("retained")
    events = []
    publish, ready, verify = module.write_deadline, worker_preparation._wait_provider_ready, worker_preparation.observe_and_confirm_acquired_target

    def write_initial(ops, deadline, generation):
        assert c.read()["state"] == "allocated_unverified"
        assert c.read().get("target_identity_verified") is not True
        assert deadline == c.read()["self_stop"]["deadline"]
        events.append("watchdog")
        return publish(ops, deadline, generation)

    async def wait(*args):
        assert c.read()["self_stop"]["acknowledged"] is True
        events.append("readiness")
        return await ready(*args)

    async def confirm(*args, **kwargs):
        assert events == ["watchdog", "readiness"]
        events.append("verification")
        return await verify(*args, **kwargs)

    monkeypatch.setattr(module, "write_deadline", write_initial)
    monkeypatch.setattr(worker_preparation, "_wait_provider_ready", wait)
    monkeypatch.setattr(worker_preparation, "observe_and_confirm_acquired_target", confirm)
    c.host.acquire(c.grant, requested_idle_seconds=10)
    assert events == ["watchdog", "readiness", "verification"]


def test_host_releases_when_renewal_finds_termination_committed(request, monkeypatch):
    module = watchdog_module()
    c = request.getfixturevalue("retained")
    c.host.acquire(c.grant, requested_idle_seconds=10)
    monkeypatch.setattr(c.pod, "exec", lambda *a: (1, "pod_watchdog:termination_committed", ""))
    with pytest.raises(module.PodWatchdogError, match="termination_committed"):
        c.host.keep("pod-1", replace(c.grant, invocation_id="late-keep"))
    assert c.deletes == ["pod-1"]
    assert c.read()["lease"]["state"] == "releasing"
    assert c.read()["state"] == "cleanup_complete"


@pytest.mark.parametrize("acknowledged", [False, True])
def test_active_restart_retires_jobs_on_exact_absence_even_with_lost_ack(
        request, monkeypatch, acknowledged):
    from astrid.packs.runpod import worker_preparation
    from tests.packs.runpod.test_generation_preparation import _claim, _request_for_job

    c = request.getfixturevalue("retained")
    _claim(c)
    request, consent = _request_for_job(c)
    c.adapter.prepare(request, consent)
    record = c.read()
    assert record["lease"]["state"] == "active"
    record["lease"]["job"] = {"id": "a" * 32, "state": "running"}
    record["lease"]["preparation"].update(state="unresolved", job={"id": "b" * 32, "state": "running"})
    record["self_stop"]["acknowledged"] = acknowledged
    worker_preparation.replace_target_record(c.owner.path, record, operation_id=record["operation_id"])
    c.host.close()
    c.clock.now = record["self_stop"]["deadline"] + 1
    c.pods.clear()

    def dead_transport(*args, **kwargs):
        pytest.fail("dead pod must not require transport or job_cancel")

    monkeypatch.setattr(c.pod, "job_cancel", dead_transport)
    monkeypatch.setattr("astrid.packs.runpod.remote_placement.connect_claimed_for_preparation", dead_transport)
    owner = c.fresh()
    owner.recover()
    saved = c.read()
    assert saved["state"] == "cleanup_complete"
    assert saved["lease"]["job"]["state"] == "cancelled"
    assert saved["lease"]["preparation"]["job"]["state"] == "cancelled"
    assert saved["lease"]["ended"] == ("self_stop" if acknowledged else "provider_terminated")
    assert c.creates == 1 and not c.deletes


class FakeScopedPodDelete:
    """An in-memory stand-in for the pod-scoped credential the Owner will place."""

    def __init__(self, pod_id):
        self.pod_id, self.deleted = pod_id, []

    def delete(self):
        self.deleted.append(self.pod_id)


def test_scoped_delete_credential_deletes_only_its_own_pod(monkeypatch):
    module = watchdog_module()
    requests = []
    monkeypatch.setattr(module, "urlopen",
                        lambda request, *, timeout: requests.append(request) or provider_response(b""))
    authority = module.TerminationAuthority(module.PodDeleteCredential("pod-1", "fake-only"), pod_id="pod-1")
    authority.terminate()
    assert [(request.get_method(), request.full_url, request.data) for request in requests] == [
        ("DELETE", "https://api.runpod.io/v2/pods/pod-1", None)]


def test_termination_authority_uses_any_scoped_credential_interface():
    module = watchdog_module()
    credential = FakeScopedPodDelete("pod-1")
    module.TerminationAuthority(credential, pod_id="pod-1").terminate()
    assert credential.deleted == ["pod-1"]


@pytest.mark.parametrize("scope", [
    pytest.param("pod-2", id="other_pod"),
    pytest.param("", id="no_scope"),
    pytest.param("pod-1/../pod-2", id="not_a_pod_id"),
])
def test_termination_authority_refuses_a_credential_for_another_pod(monkeypatch, scope):
    module = watchdog_module()
    credential = FakeScopedPodDelete(scope)
    monkeypatch.setattr(module, "urlopen",
                        lambda *args, **kwargs: pytest.fail("a refused credential must not reach the provider"))
    with pytest.raises(module.PodWatchdogError, match="termination_denied") as refused:
        module.TerminationAuthority(credential, pod_id="pod-1")
    assert refused.value.reason == "credential_scope_mismatch"
    assert credential.deleted == []


@pytest.mark.parametrize(("pod_id", "secret", "reason"), [
    pytest.param("", "fake-only", "no_pod_id", id="blank_pod_id"),
    pytest.param("   ", "fake-only", "no_pod_id", id="whitespace_pod_id"),
    pytest.param("pod-1", "", "no_delete_secret", id="blank_secret"),
    pytest.param("pod-1", "   ", "no_delete_secret", id="whitespace_secret"),
])
def test_pod_delete_credential_refuses_an_absent_scope_or_secret(pod_id, secret, reason):
    module = watchdog_module()
    with pytest.raises(module.PodWatchdogError, match="termination_denied") as refused:
        module.PodDeleteCredential(pod_id, secret)
    assert refused.value.reason == reason


@pytest.mark.parametrize("status", [401, 403])
def test_scoped_delete_credential_fails_closed_when_the_provider_refuses(monkeypatch, status):
    module = watchdog_module()

    def refuse(request, *, timeout):
        raise HTTPError(request.full_url, status, "fake-only", {}, None)

    monkeypatch.setattr(module, "urlopen", refuse)
    authority = module.TerminationAuthority(module.PodDeleteCredential("pod-1", "fake-only"), pod_id="pod-1")
    with pytest.raises(module.PodWatchdogError, match="termination_denied") as refused:
        authority.terminate()
    assert refused.value.reason == "provider_refused"


def test_run_refuses_a_credential_scoped_to_another_pod(tmp_path, monkeypatch):
    module = watchdog_module()
    monkeypatch.setenv("RUNPOD_POD_ID", "pod-1")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-only")
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", tmp_path / "engine.log")
    monkeypatch.setattr(module, "scoped_delete_credential",
                        lambda pod_id, secret: FakeScopedPodDelete("pod-2"))
    monkeypatch.setattr(module, "urlopen",
                        lambda *args, **kwargs: pytest.fail("a refused credential must not reach the provider"))
    path = tmp_path / "deadline"
    with pytest.raises(module.PodWatchdogError, match="termination_denied") as refused:
        module.run(path, 100)
    assert refused.value.reason == "credential_scope_mismatch"
    assert json.loads(path.with_suffix(".ready").read_text()) == {
        "pid": os.getpid(), "cause": "termination_denied"}


def test_run_fails_closed_when_the_provider_refuses_its_own_delete(tmp_path, monkeypatch):
    module = watchdog_module()
    monkeypatch.setenv("RUNPOD_POD_ID", "pod-1")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-only")
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", tmp_path / "engine.log")
    methods = []

    def provider(request, *, timeout):
        methods.append(request.get_method())
        if request.get_method() == "GET":
            return provider_response(b'{"actions":["terminate"]}')
        raise HTTPError(request.full_url, 403, "fake-only", {}, None)

    monkeypatch.setattr(module, "urlopen", provider)
    path = tmp_path / "deadline"
    with pytest.raises(module.PodWatchdogError, match="termination_denied") as refused:
        module.run(path, 0.001)  # any finite bound is already in the past
    assert refused.value.reason == "provider_refused"
    assert methods == ["GET", "DELETE"]
    assert json.loads(path.with_suffix(".ready").read_text()) == {
        "pid": os.getpid(), "cause": "termination_denied"}
    assert json.loads(path.with_suffix(".terminating").read_text())["deadline"] == 0.001


def test_pod_deletes_exactly_its_own_pod_with_the_host_timer_disabled(request, tmp_path, monkeypatch):
    """Plan 54 SP-34, CPU half: no host timer, and the pod still ends itself."""
    import threading

    module = watchdog_module()
    c = request.getfixturevalue("retained")
    pod_id = "pod-1"
    path, log = tmp_path / "deadline", tmp_path / "engine.log"
    monkeypatch.setattr(module, "DEADLINE_PATH", path)
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", log)
    monkeypatch.setenv("RUNPOD_POD_ID", pod_id)
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-only")
    deleted = []

    class PodScopedDeleteCredential:
        """In memory only: no live credential is placed anywhere (Owner pending)."""

        def __init__(self):
            self.pod_id = pod_id

        def delete(self):
            deleted.append(self.pod_id)

    monkeypatch.setattr(module, "scoped_delete_credential", lambda pod_id, secret: PodScopedDeleteCredential())
    methods = []

    def provider(request, *, timeout):
        methods.append(request.get_method())
        assert request.get_method() == "GET", "only the arming probe may reach the provider"
        return provider_response(b'{"actions":["terminate"]}')

    monkeypatch.setattr(module, "urlopen", provider)

    class PodClock:
        """The pod's own wall clock: parked until the test reaches the deadline."""

        def __init__(self, now):
            self.now, self.pod_thread = now, None
            self.parked, self.reached = threading.Event(), threading.Event()

        def time(self):
            return self.now

        def monotonic(self):
            return self.now

        def sleep(self, seconds):
            if threading.current_thread() is self.pod_thread:
                self.parked.set()
                self.reached.wait(5)

    clock = PodClock(c.clock())
    monkeypatch.setattr(module, "time", clock)
    threads, errors = [], []

    class Child:
        def __init__(self, command):
            self.thread = threading.Thread(target=self._run, args=(float(command[-1]),), daemon=True)
            clock.pod_thread = self.thread  # set before start: the pod's sleeps park
            threads.append(self.thread)
            self.thread.start()

        def _run(self, deadline):
            try:
                module.run(path, deadline)
            except BaseException as exc:  # noqa: BLE001 - surface, never hide, a child failure
                errors.append(exc)

        def poll(self):
            return None if self.thread.is_alive() else 1

        def wait(self, timeout=None):
            self.thread.join(timeout)
            return 1

        def kill(self):
            pass

    monkeypatch.setattr(module.subprocess, "Popen", lambda command, *args, **kwargs: Child(command))
    original_exec = c.pod.exec

    def execute(command, timeout=600):
        if command.startswith("python3 -c "):
            saved = c.read()["self_stop"]
            output = io.StringIO()
            with redirect_stdout(output):
                try:
                    module.main(["publish", saved["deadline"], saved["generation"]])
                except SystemExit as exc:
                    return exc.code, output.getvalue(), ""
            return 0, output.getvalue(), ""
        return original_exec(command, timeout)

    monkeypatch.setattr(c.pod, "exec", execute)
    # The host's own deadline timer is off: nothing but the pod can end it.
    c.host.timer = lambda seconds, callback: None
    c.host.acquire(c.grant, requested_idle_seconds=10)
    assert c.host.deadline_timer is None
    assert c.read()["pod_id"] == pod_id and c.read()["state"] == "claimed"
    assert c.read()["self_stop"]["acknowledged"] is True
    assert clock.parked.wait(5)  # the pod's watchdog is running, short of its deadline
    assert deleted == [] and c.deletes == [] and methods == ["GET"]
    clock.now = c.read()["self_stop"]["deadline"]
    clock.reached.set()
    threads[0].join(5)
    assert not threads[0].is_alive() and errors == []
    assert deleted == [pod_id]  # the pod deleted exactly itself, and only once
    assert c.deletes == []  # the host deleted nothing
    assert json.loads(path.with_suffix(".terminating").read_text())["deadline"] == clock.now
    assert "watchdog=armed delete_permission=unproven_until_used" in log.read_text()


def test_claim_releases_a_pod_whose_scoped_credential_is_refused(request, tmp_path, monkeypatch, capsys):
    module = watchdog_module()
    c = request.getfixturevalue("retained")
    monkeypatch.setattr(module, "DEADLINE_PATH", tmp_path / "deadline")
    monkeypatch.setattr(module, "IDENTITY_LOG_PATH", tmp_path / "engine.log")
    monkeypatch.setenv("RUNPOD_POD_ID", "pod-1")
    monkeypatch.setenv("RUNPOD_API_KEY", "fake-only")
    monkeypatch.setattr(module, "scoped_delete_credential",
                        lambda pod_id, secret: module.PodDeleteCredential("pod-2", "fake-only"))
    monkeypatch.setattr(module, "urlopen",
                        lambda *args, **kwargs: pytest.fail("a refused credential must not reach the provider"))
    original_popen = module.subprocess.Popen
    path = tmp_path / "deadline"

    def spawn(command, *args, **kwargs):
        if command[:2] != [module.sys.executable, str(module.PROGRAM_PATH)]:
            return original_popen(command, *args, **kwargs)
        deadline = c.read()["self_stop"]["deadline"]
        try:
            module.run(path, deadline)
        except module.PodWatchdogError:
            pass  # the child exits after writing its fixed cause
        return SimpleNamespace(poll=lambda: 1, wait=lambda **kw: 1, kill=lambda: None)

    original_exec = c.pod.exec

    def execute(command, timeout=600):
        if command.startswith("python3 -c "):
            saved = c.read()["self_stop"]
            output = io.StringIO()
            with redirect_stdout(output):
                try:
                    module.main(["publish", saved["deadline"], saved["generation"]])
                except SystemExit as exc:
                    return exc.code, output.getvalue(), ""
            return 0, output.getvalue(), ""
        return original_exec(command, timeout)

    monkeypatch.setattr(module.subprocess, "Popen", spawn)
    monkeypatch.setattr(c.pod, "exec", execute)
    with pytest.raises(module.PodWatchdogError, match="not acknowledged"):
        c.host.acquire(c.grant, requested_idle_seconds=10)
    assert c.read()["self_stop"]["acknowledged"] is False
    assert c.read()["state"] == "cleanup_complete" and c.deletes == ["pod-1"]
    assert "can't stop itself" in capsys.readouterr().err
