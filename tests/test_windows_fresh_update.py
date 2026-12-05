from contextlib import contextmanager
import copy
import ctypes
from datetime import datetime, timezone
import hashlib
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import check_journey_evidence as gate
from scripts import windows_update_journey as update
from scripts import ci_journey


HOSTED = {"route": "hosted-button", "request": {"method": "POST", "path": "/api/runtime/v1/update",
          "origin": "https://astrid.haus", "content_length": 0, "authorization": False, "cookie": False,
          "status": 202, "operation_id": "a" * 32},
          "served": {"/install-manifest.json": 1, "/install": 1, "/install.ps1": 0},
          "final": {"state": "terminal", "outcome": "updated", "target_release": 2}, "intercept_reverted": True}


def test_update_scheduler_capture_filters_scope_and_projects_fields(tmp_path, monkeypatch):
    seen = []
    row = {"id": 201, "time": "2026-11-05T03:10:01.1234567Z", "result": "2147942401",
           "instance": "{6b3040e8-a34e-43d9-b42b-96e4be464612}",
           "action": "private path", "message": "private message"}
    def run(argv, **kwargs):
        seen.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=json.dumps({"status": "observed", "events": [row] * 70}))
    monkeypatch.setattr(update.subprocess, "run", run)
    update.capture_update_scheduler_events(tmp_path, datetime(2026, 11, 5, 3, 10, tzinfo=timezone.utc))
    record = json.loads((tmp_path / update.SCHEDULER_EVENTS).read_text())
    assert record["status"] == "observed" and len(record["events"]) == 64
    assert record["started_at_utc"] == "2026-11-05T03:10:00.000000Z" and record["event_limit_reached"]
    assert record["events"][0] == {"id": 201, "time": row["time"], "result_code": 2147942401,
                                   "instance_id": "6b3040e8-a34e-43d9-b42b-96e4be464612"}
    assert "private" not in json.dumps(record)
    command = seen[0][0][-1]
    assert "2026-11-05T03:10:00.000000Z" in command
    assert "Data[@Name='TaskName']='\\Astrid Runtime'" in command
    assert "-MaxEvents 64" in command and seen[0][1]["timeout"] == 30
    assert update.SCHEDULER_EVENTS in (Path(__file__).resolve().parents[1] / ".github/workflows/journey.yml").read_text()


@pytest.mark.parametrize("value,expected", [
    ({"status": "disabled", "events": []}, "disabled"),
    ({"status": "unavailable", "events": []}, "unavailable"),
    ({"status": "observed", "events": []}, "observed"),
    ({"status": "observed", "events": [{"id": 201, "time": "private"}]}, "observed"),
])
def test_update_scheduler_capture_reports_absence_without_exposing_details(tmp_path, monkeypatch, value, expected):
    monkeypatch.setattr(update.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=json.dumps(value)))
    update.capture_update_scheduler_events(tmp_path, datetime.now(timezone.utc))
    record = json.loads((tmp_path / update.SCHEDULER_EVENTS).read_text())
    assert record["status"] == expected and record["events"] == []
    assert "absence is inconclusive" in record["limitation"]


def test_update_scheduler_capture_timeout_is_unavailable_and_staged(tmp_path, monkeypatch):
    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("private command", 30, output="private output")
    monkeypatch.setattr(update.subprocess, "run", timeout)
    evidence = tmp_path / "run" / "evidence" / "fresh-install"
    evidence.mkdir(parents=True)
    update.capture_update_scheduler_events(evidence, datetime.now(timezone.utc))
    ci_journey.retain_named_evidence(evidence, "before-cleanup")
    staged = tmp_path / "run" / "evidence-upload" / "before-cleanup" / update.SCHEDULER_EVENTS
    record = json.loads(staged.read_text())
    assert record["status"] == "unavailable" and record["events"] == []
    assert "private" not in staged.read_text()


def receipt():
    return {"outcome": "updated", "from_release": 1, "to_release": 2, "hosted": HOSTED,
            "marker": update.MARKER, "manifest_sha256": "a" * 64,
            "old_version": "old", "current_version": "new", "exit_code": 0, "refusal": None, "task_id": "task-1",
            "task_labels": [{"name": "Astrid Runtime", "path": "\\"}], "service_names": [],
            "checks": {key: "pass" for key in ("running_before", "owned_task", "healthy", "same_labels",
                       "no_r0_handoff", "workspace", "sentinel", "prior_version", "verify_update", "task_settled")}}


def test_standin_preserves_pins_and_canonical_hash():
    source = {"release": 1, "agent": {"sha": "a" * 40}, "runtime": {"sha": "b" * 40},
              "tools": {"python": {"version": "3.12"}}, "vibecomfy": {"sha": "c" * 40}}
    prior = copy.deepcopy(source)
    standin = update.make_standin_release(source)
    assert source == prior
    assert {k: standin[k] for k in ("agent", "runtime", "tools", "vibecomfy")} == {k: source[k] for k in ("agent", "runtime", "tools", "vibecomfy")}
    assert standin["release"] == 2 and standin["qualification_marker"] == update.MARKER
    raw = update.canonical_manifest_bytes(standin)
    assert raw == (json.dumps(standin, indent=2, sort_keys=True) + "\n").encode()
    assert len(hashlib.sha256(raw).hexdigest()) == 64


def test_gate_requires_successful_update():
    assert gate._windows_fresh_update_errors(None, "direct-windows")
    good = receipt()
    assert not gate._windows_fresh_update_errors(good, "direct-windows")
    refused = copy.deepcopy(good)
    refused.update(outcome="refused", exit_code=1, current_version="old", refusal="File is locked.")
    refused["checks"].pop("verify_update")
    refused["checks"].pop("task_settled")
    assert gate._windows_fresh_update_errors(refused, "direct-windows")
    assert gate._windows_fresh_update_errors(dict(good, outcome="refused"), "direct-windows")
    for field in ("verify_update", "task_settled", "same_labels", "no_r0_handoff", "workspace", "sentinel"):
        bad = copy.deepcopy(good)
        bad["checks"].pop(field)
        assert gate._windows_fresh_update_errors(bad, "direct-windows")


def test_update_success_and_failure_exercise_assertions(tmp_path, monkeypatch):
    root = tmp_path / "program"
    data = tmp_path / "data"
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    old = root / "versions" / "old" / "version.json"
    old.parent.mkdir(parents=True)
    old.write_text("{}")
    new = root / "versions" / "new" / "version.json"
    marker = tmp_path / "marker"
    candidate = {"release": 1, "agent": {"sha": "a" * 40}, "runtime": {"sha": "b" * 40}, "tools": {}}
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr(update, "task_labels", lambda: [("\\", "Astrid Runtime")])
    monkeypatch.setattr(update, "service_names", lambda: [])
    monkeypatch.setattr(update, "assert_running_task", lambda: None)
    monkeypatch.setattr(update, "assert_no_boundary", lambda *args: None)
    monkeypatch.setattr(update.windows, "wait_for", lambda *a, **kw: None)
    calls = []
    monkeypatch.setattr(update, "run_locked_file_refusal",
                        lambda *a: (calls.append("locked-refusal") or {"status": "pass", "pointer_write_mtime_ns": 1}))
    monkeypatch.setattr(update, "record_service_stop_order",
                        lambda *a: (calls.append("stop-order") or {"status": "observed"}))
    monkeypatch.setattr(update.process_capture, "host_pid", lambda data: 42)
    monkeypatch.setattr(update.process_capture, "observe", lambda: (calls.append("observe-processes") or {}))
    def process_failure(*args):
        calls.append("capture-processes")
        raise OSError("private diagnostic failure")
    monkeypatch.setattr(update.process_capture, "capture_failure", process_failure)
    def capture(*args):
        calls.append("capture")
        raise OSError("capture failure")
    monkeypatch.setattr(update, "capture_update_scheduler_events", capture)
    monkeypatch.setattr(update.windows, "task", lambda *a, **kw: (calls.append("task") or "task-1"))
    current = [old]
    def verify(mode, *args, **kwargs):
        calls.append("verify-" + mode)
        path = evidence / f"verify-{mode}.json"
        path.write_text('{"passed": true}')
        return path
    posts = []
    journey = SimpleNamespace(HEALTH_URL="http://127.0.0.1:17340/api/runtime/v1/health",
        bootstrap=lambda *a: pytest.fail("the journey must not run the bootstrap itself"),
        installation=lambda *a: (current[0], data, {"root": str(current[0].parent), "python": "C:/installed/python.exe",
        "identity": {"release": 1 if current[0] == old else 2, "managed_by": None}}),
        healthy=lambda *a: (calls.append("healthy") or {"runtime_instance_id": "runtime-old" if current[0] == old else "runtime-new",
            "identity": {"release": 1 if current[0] == old else 2}}),
        assert_direct_service_ownership=lambda *a, **kw: calls.append("owner"),
        verify=verify, wait_ready=lambda *a, **kw: calls.append("ready"), assert_content=lambda *a: calls.append("content"),
        sentinel_observation=lambda *a: {"alive": True}, read_json=lambda p: json.loads(p.read_text()))
    def hosted_update(**kwargs):
        calls.append("hosted-update")
        posts.append(kwargs)
        new.parent.mkdir()
        new.write_text("{}")
        (new.parent / "manifest.json").write_bytes(kwargs["manifest"])
        current[0] = new
        return HOSTED
    monkeypatch.setattr(update.hosted, "run_hosted_update", hosted_update)
    args = SimpleNamespace(shell="powershell.exe")
    result = update.run_update(journey, args, tmp_path, candidate, root, data, evidence, None, "birth", "project", marker, "digest")
    assert result["outcome"] == "updated" and not gate._windows_fresh_update_errors(result, "direct-windows")
    assert {"verify-observe", "verify-update", "task", "content", "ready"} <= set(calls)
    assert result["hosted"] == HOSTED
    assert result["locked_file"]["status"] == "pass" and result["service_stop_order"]["status"] == "observed"
    assert calls.index("locked-refusal") < calls.index("hosted-update") < calls.index("stop-order")
    assert len(posts) == 1
    assert "capture" not in calls and "capture-processes" not in calls
    post = posts[0]
    assert post["app"] == tmp_path and post["python"] == "C:/installed/python.exe"
    assert post["door_base"] == journey.HEALTH_URL and (post["root"], post["evidence"]) == (root, evidence)
    assert (evidence / "windows-update-manifest.json").read_bytes() == post["manifest"]
    assert post["manifest"] == update.canonical_manifest_bytes(update.make_standin_release(candidate))
    current[0] = old
    calls.clear()
    for output in ("File is locked.", "Access denied."):
        calls.clear()
        monkeypatch.setattr(update.hosted, "run_hosted_update",
                            lambda *, _output=output, **kw: (_ for _ in ()).throw(RuntimeError(_output)))
        with pytest.raises(RuntimeError, match=output):
            update.run_update(journey, args, tmp_path, candidate, root, data, evidence, None, "birth", "project", marker, "digest")
        assert "verify-update" not in calls and "task" not in calls
        assert calls.count("observe-processes") == 2
        assert calls.index("capture-processes") < calls.index("capture")


def test_update_follows_the_candidate_release_and_waits_for_the_worker_task_to_go(monkeypatch):
    with pytest.raises(RuntimeError, match="integer release"):
        update.run_update(SimpleNamespace(), None, None, {"release": True}, None, None, None, None, None, None, None, None)
    with pytest.raises(RuntimeError, match="not direct release 7"):
        journey = SimpleNamespace(installation=lambda *a: (Path("/v/old/version.json"), None,
                                                          {"identity": {"release": 1, "managed_by": None}}))
        update.run_update(journey, None, None, {"release": 7}, None, None, None, None, None, None, None, None)
    # The worker's transient task is listed until its own cleanup finishes.
    seen = iter([[("\\", "Astrid Runtime"), ("\\", "astrid-update-1")], [("\\", "Astrid Runtime")]])
    monkeypatch.setattr(update, "task_labels", lambda: next(seen))
    monkeypatch.setattr(update, "service_names", lambda: [])
    monkeypatch.setattr(update.time, "sleep", lambda *_: None)
    update.wait_for_labels([("\\", "Astrid Runtime")], [])
    clock = iter([0, 1, 1000])
    monkeypatch.setattr(update.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(update, "task_labels", lambda: [("\\", "Astrid Runtime"), ("\\", "other")])
    with pytest.raises(RuntimeError, match="changed Astrid task or service labels"):
        update.wait_for_labels([("\\", "Astrid Runtime")], [])


@pytest.mark.parametrize("probe_succeeds", [False, True])
def test_locked_current_pointer_native_handle_lifetime(tmp_path, monkeypatch, probe_succeeds):
    pointer = tmp_path / "current"
    pointer.write_bytes(b"old\n")
    opened, closed = [], []
    invalid = ctypes.c_void_p(-1).value

    def create(*args):
        opened.append(args)
        return 17 if len(opened) == 1 else (18 if probe_succeeds else invalid)

    def close(handle):
        closed.append(handle)
        return True

    monkeypatch.setattr(ctypes, "WinDLL", lambda *a, **kw: SimpleNamespace(CreateFileW=create, CloseHandle=close),
                        raising=False)
    monkeypatch.setattr(ctypes, "get_last_error", lambda: 32, raising=False)
    if probe_succeeds:
        with pytest.raises(RuntimeError, match="did not exclude"):
            with update.hold_current_pointer(pointer):
                pytest.fail("A shared handle is not proof of a lock")
        assert closed == [18, 17]
    else:
        with pytest.raises(RuntimeError, match="request failed"):
            with update.hold_current_pointer(pointer) as error:
                assert error == 32 and not closed
                raise RuntimeError("request failed")
        assert closed == [17]
    assert [row[2] for row in opened] == [0, 7]
    assert all(row[1] == 0x80000000 and row[4] == 3 and row[5] == 0x00200000 for row in opened)
    assert pointer.read_bytes() == b"old\n"


@pytest.mark.parametrize("defect", [None, "accepted", "untyped", "changed-pointer",
                                    "changed-data", "new-version", "restarted", "download", "label",
                                    "unavailable-before", "unavailable-after", "not-reverted"])
def test_locked_file_refusal_requires_preserved_working_selection(tmp_path, monkeypatch, defect):
    root, data, evidence = (tmp_path / name for name in ("program", "data", "evidence"))
    old_path = root / "versions" / "old" / "version.json"
    old_path.parent.mkdir(parents=True)
    (data / "runtime").mkdir(parents=True)
    evidence.mkdir()
    selection = tmp_path / "astrid-install.json"
    marker = data / "workspace-marker.txt"
    for path in (old_path, old_path.parent / "manifest.json", root / "install.json",
                 selection, data / "runtime" / "catalog.json"):
        path.write_text("{}", encoding="utf-8")
    (root / "current").write_bytes(b"old\n")
    marker.write_bytes(b"workspace")
    digest = hashlib.sha256(marker.read_bytes()).hexdigest()
    old = {"identity": {"release": 1, "managed_by": None}, "python": "installed.exe"}
    before_health = {"identity": old["identity"], "runtime_instance_id": "old-runtime"}
    labels, services = [("\\", "Astrid Runtime")], []
    calls, held, hits = [], [], []
    update.capture_stop_task_state(evidence, "before", "Running")

    @contextmanager
    def lock(path):
        assert path == root / "current"
        held.append(True)
        try:
            yield 32
        finally:
            held.pop()
            calls.append("released")

    class Intercept:
        def __init__(self, routes, *, python):
            assert routes == {"/install-manifest.json": b"next"} and python == old["python"]
            self.reverted = {}

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.reverted = {"clean": defect != "not-reverted"}

        def hits(self):
            return hits

    def request(url, method, path, *, timeout):
        assert url == "http://127.0.0.1:17340"
        calls.append(method)
        if method == "GET":
            assert not held and path == update.hosted.STATUS_PATH
            unavailable = (defect == "unavailable-before" and calls.count("GET") == 1
                           or defect == "unavailable-after" and calls.count("GET") == 2)
            return 200, {"available": not unavailable}
        assert held and path == update.hosted.UPDATE_PATH
        if defect == "accepted":
            return 202, {"accepted": True, "operation_id": "a" * 32}
        if defect == "changed-pointer":
            (root / "current").write_bytes(b"new\n")
        if defect == "changed-data":
            marker.write_bytes(b"mutated")
        if defect == "new-version":
            (root / "versions" / "unexpected").mkdir()
        if defect == "download":
            hits.append({"path": "/install-manifest.json"})
        return 409, {"code": "conflict", "details": {
            "reason": "busy" if defect == "untyped" else "selection-or-inputs-invalid"}}

    def assert_content(version, evidence_path, project, marker_path, expected_digest):
        assert version == old and evidence_path == evidence and project == "project"
        assert hashlib.sha256(marker_path.read_bytes()).hexdigest() == expected_digest
        calls.append("content")

    journey = SimpleNamespace(HEALTH_URL="http://127.0.0.1:17340", selection_path=lambda: selection,
        installation=lambda *a: (old_path, data, old),
        healthy=lambda *a: dict(before_health, runtime_instance_id="new-runtime" if defect == "restarted" else "old-runtime"),
        assert_direct_service_ownership=lambda *a, **kw: calls.append("owner"),
        assert_content=assert_content, sentinel_observation=lambda *a: {"alive": True})
    monkeypatch.setattr(update, "hold_current_pointer", lock)
    monkeypatch.setattr(update.hosted, "Intercept", Intercept)
    monkeypatch.setattr(update.hosted, "release_routes", lambda app, raw: {"/install-manifest.json": raw})
    monkeypatch.setattr(update.hosted, "door_request", request)
    monkeypatch.setattr(update, "assert_running_task", lambda: "Running")
    monkeypatch.setattr(update, "task_labels", lambda: [] if defect == "label" else labels)
    monkeypatch.setattr(update, "service_names", lambda: services)
    monkeypatch.setattr(update, "assert_no_boundary", lambda *a: calls.append("boundary"))
    args = (journey, tmp_path, b"next", root, data, evidence, old_path, old, before_health,
            labels, services, [], None, "birth", "project", marker, digest)
    if defect:
        with pytest.raises(RuntimeError):
            update.run_locked_file_refusal(*args)
        assert not held
        assert json.loads((evidence / update.STOP_TASK_STATE).read_text())["locked_file"]["status"] == "not_proven"
    else:
        result = update.run_locked_file_refusal(*args)
        assert result["status"] == "pass" and result["before"] == result["after"]
        assert result["http_status"] == 409 and result["sharing_error"] == 32
        assert result["runtime_instance_id"] == "old-runtime" and result["no_update_inputs"]
        assert calls == ["GET", "POST", "released", "GET", "boundary", "owner", "content"]
        record = json.loads((evidence / update.STOP_TASK_STATE).read_text())
        assert record["locked_file"] == result
        assert record["stop_outcome"] == {"status": "not_observed", "value": None}


def _scheduler_order_fixture():
    started = "2026-11-05T03:10:00.0000000Z"
    old_id = "6b3040e8-a34e-43d9-b42b-96e4be464612"
    new_id = "2ae01e86-86cd-47ab-8f46-81b75453e584"
    stop = {"id": 102, "time": "2026-11-05T03:10:01.1234567Z", "instance_id": old_id}
    start = {"id": 100, "time": "2026-11-05T03:10:03.1234567Z", "instance_id": new_id}
    return {"status": "observed", "started_at_utc": started, "event_limit_reached": False,
            "events": [start, stop]}, update._utc_ns(started) - 1, update._utc_ns("2026-11-05T03:10:02.0000000Z")


@pytest.mark.parametrize("defect", [None, "disabled", "truncated", "no-stop", "late-stop",
                                    "same-instance", "extra-start", "stale-event", "no-write"])
def test_service_stop_order_requires_distinct_incarnations_and_pointer_write(defect):
    record, before, after = _scheduler_order_fixture()
    start, stop = record["events"]
    if defect == "disabled":
        record["status"] = "disabled"
    elif defect == "truncated":
        record["event_limit_reached"] = True
    elif defect == "no-stop":
        record["events"] = [start]
    elif defect == "late-stop":
        stop["time"] = "2026-11-05T03:10:02.1234567Z"
    elif defect == "same-instance":
        start["instance_id"] = stop["instance_id"]
    elif defect == "extra-start":
        record["events"].append(copy.deepcopy(start))
    elif defect == "stale-event":
        stop["time"] = "2026-11-05T03:09:59.1234567Z"
    elif defect == "no-write":
        after = before
    result = update.service_stop_order(record, before, after)
    if defect:
        assert result["status"] == "inconclusive" and result["reason"]
    else:
        assert result["status"] == "observed"
        assert result["stop"] == stop and result["start"] == start
        assert update._utc_ns(stop["time"]) % 1_000_000_000 == 123456700


@pytest.mark.parametrize("wrong_operation", [False, True])
def test_service_stop_order_is_bound_to_the_completed_hosted_transaction(tmp_path, monkeypatch, wrong_operation):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    root = tmp_path / "program"
    root.mkdir()
    pointer = root / "current"
    pointer.write_bytes(b"new\n")
    old, new = root / "versions/old/version.json", root / "versions/new/version.json"
    record, before, after = _scheduler_order_fixture()
    os.utime(pointer, ns=(after, after))
    update.capture_stop_task_state(evidence, "before", "Running")
    operation = HOSTED["request"]["operation_id"]
    journal = {"format": "astrid-install-update/v1", "step": "complete",
               "old": {"root": str(old.parent)}, "candidate": {"root": str(new.parent)},
               "update_job": {"operation_id": "b" * 32 if wrong_operation else operation}}
    (root / "update-transaction.json").write_text(json.dumps(journal), encoding="utf-8")

    def capture(evidence, started):
        (evidence / update.SCHEDULER_EVENTS).write_text(json.dumps(record), encoding="utf-8")

    monkeypatch.setattr(update, "capture_update_scheduler_events", capture)
    args = (evidence, datetime.now(timezone.utc), root, old, new, before, HOSTED)
    if wrong_operation:
        with pytest.raises(RuntimeError, match="not bound"):
            update.record_service_stop_order(*args)
    else:
        assert update.record_service_stop_order(*args)["status"] == "observed"
    saved = json.loads((evidence / update.STOP_TASK_STATE).read_text())
    assert saved["service_stop_order"]["operation_id"] == operation
    assert saved["service_stop_order"]["status"] == ("inconclusive" if wrong_operation else "observed")
    assert saved["stop_outcome"] == {"status": "not_observed", "value": None}
