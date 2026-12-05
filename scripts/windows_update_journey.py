"""Same-label Windows fresh-install update qualification."""
from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if __package__:
    from . import ci_windows_journey as windows
    from . import journey_hosted_update as hosted
    from . import windows_update_process_capture as process_capture
else:
    import ci_windows_journey as windows
    import journey_hosted_update as hosted
    import windows_update_process_capture as process_capture
from astrid.core.generation.vibecomfy_dependency import VIBECOMFY_ENGINE_REVISION

MARKER = "M-RT UPDATE TEST STAND-IN"
SCHEDULER_EVENTS = "windows-update-scheduler-events.json"
STOP_TASK_STATE = "windows-update-stop-task-state.json"


_JOB_NAME = re.compile(r"astrid-update-[0-9a-f]{32}")
WAIT_LOG_LIMIT = 256 * 1024


def _scheduled_task_state(job_name):
    """The update's scheduled task: state and last result. Diagnostics only."""
    script = (f"$t = Get-ScheduledTask -TaskName '{job_name}' -ErrorAction SilentlyContinue; "
              "if ($t) { $i = $t | Get-ScheduledTaskInfo; ConvertTo-Json -InputObject @{state=[string]$t.State; "
              "last_result=$i.LastTaskResult; last_run=[string]$i.LastRunTime} -Compress } else { '{\"state\":\"absent\"}' }")
    completed = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                               capture_output=True, text=True, timeout=30, check=False)
    return json.loads(completed.stdout) if completed.returncode == 0 and completed.stdout.strip() else {"state": "unavailable"}


def make_wait_observer(evidence, root):
    """Observe the Windows update each tick of the wait: status, process tree and scheduled task.

    At the end of a failed wait the update job's own log is kept, since that is where the worker's error goes.
    Every observation is best effort: diagnostics must never change the update result.
    """
    samples = Path(evidence) / "windows-update-wait.jsonl"
    seen = {"job": None}

    def tick(body, final=False):
        entry = {"at": datetime.now(timezone.utc).isoformat(), "final": final,
                 "status": None if body is None else {key: body.get(key) for key in (
                     "state", "outcome", "reason", "launch_status", "result", "job_name", "target_release", "self_update")}}
        try:
            entry["tree"] = process_capture.tree_snapshot()
        except Exception:
            entry["tree"] = {"status": "unavailable"}
        job = (body or {}).get("job_name") if isinstance(body, dict) else None
        if isinstance(job, str) and _JOB_NAME.fullmatch(job):
            seen["job"] = job
        job = seen["job"]
        if job is not None:
            try:
                entry["scheduled_task"] = _scheduled_task_state(job)
            except Exception:
                entry["scheduled_task"] = {"state": "unavailable"}
            if final:
                _keep_job_log(Path(evidence), Path(root), job)
        with samples.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(entry, sort_keys=True, default=str) + "\n")

    return tick


def _keep_job_log(evidence, root, job):
    """Keep the update job's own log and the wrapper's log: a failure before the worker starts lives in the wrapper log."""
    for source, name in ((root / "logs" / f"{job}.log", "windows-update-job.log"),
                         (root / "logs" / f"{job}.wrapper.log", "windows-update-wrapper.log")):
        try:
            if source.is_symlink() or not source.is_file():
                continue
            with source.open("rb") as stream:
                stream.seek(max(0, source.stat().st_size - WAIT_LOG_LIMIT))
                (evidence / name).write_bytes(stream.read(WAIT_LOG_LIMIT))
        except OSError:
            pass  # Keep what can be kept; the failure stands either way.


def capture_update_scheduler_events(evidence, started):
    """Keep only structured events for the owned task since update began.

    Task history may be disabled or inaccessible. Never retain event messages,
    action paths, user names, or command output from the machine-wide log.
    """
    stamp = started.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    script = r'''$ErrorActionPreference = 'Stop'
$log = 'Microsoft-Windows-TaskScheduler/Operational'
try {
  if (-not (Get-WinEvent -ListLog $log).IsEnabled) {
    @{status='disabled'; events=@()} | ConvertTo-Json -Depth 4 -Compress; exit 0
  }
  $query = "*[System[TimeCreated[@SystemTime >= 'START_TIME']] and EventData[Data[@Name='TaskName']='\Astrid Runtime']]"
  try { $events = @(Get-WinEvent -LogName $log -FilterXPath $query -MaxEvents 64 -ErrorAction Stop) }
  catch {
    if ($_.FullyQualifiedErrorId -like 'NoMatchingEventsFound*') { $events = @() }
    else { throw }
  }
  $rows = @($events | ForEach-Object {
    $e = $_; [xml]$xml = $e.ToXml()
    $result = @($xml.Event.EventData.Data | Where-Object { $_.Name -eq 'ResultCode' })
    $instance = @($xml.Event.EventData.Data | Where-Object { $_.Name -in @('TaskInstanceId', 'InstanceId') })
    [pscustomobject]@{id=$e.Id; time=$e.TimeCreated.ToUniversalTime().ToString('o');
      result=if ($result.Count -eq 1) { $result[0].'#text' } else { $null };
      instance=if ($instance.Count -eq 1) { $instance[0].'#text' } else { $null }}
  })
  ConvertTo-Json -InputObject @{status='observed'; events=$rows} -Depth 4 -Compress
} catch { @{status='unavailable'; events=@()} | ConvertTo-Json -Depth 4 -Compress }
'''.replace("START_TIME", stamp)
    record = {"schema_version": 1, "status": "unavailable", "started_at_utc": stamp,
              "event_limit_reached": False, "events": [],
              "limitation": "Task history may be disabled, incomplete, or overwritten; absence is inconclusive."}
    try:
        completed = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                                   capture_output=True, text=True, timeout=30, check=False)
        value = json.loads(completed.stdout) if completed.returncode == 0 else {}
        if isinstance(value, dict) and value.get("status") in {"disabled", "unavailable", "observed"}:
            record["status"] = value["status"]
            if value["status"] == "observed" and isinstance(value.get("events"), list):
                record["event_limit_reached"] = len(value["events"]) >= 64
                for row in value["events"][:64]:
                    if not isinstance(row, dict) or type(row.get("id")) is not int or not 0 <= row["id"] <= 65535:
                        continue
                    when = row.get("time")
                    if not isinstance(when, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{1,7}Z", when):
                        continue
                    result = row.get("result")
                    result = int(result) if isinstance(result, str) and re.fullmatch(r"\d{1,10}", result) and int(result) <= 0xffffffff else None
                    try:
                        instance = str(uuid.UUID(row.get("instance")))
                    except (ValueError, TypeError, AttributeError):
                        instance = None
                    record["events"].append({"id": row["id"], "time": when, "result_code": result, "instance_id": instance})
    except (OSError, subprocess.SubprocessError, ValueError, TypeError):
        pass
    (evidence / SCHEDULER_EVENTS).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def make_standin_release(candidate, *, marker=MARKER):
    """Piece A's make_standin_release interface, pending integration."""
    if not isinstance(candidate, Mapping):
        raise TypeError("candidate manifest must be a mapping")
    release = candidate.get("release")
    if isinstance(release, bool) or not isinstance(release, int) or release < 0:
        raise ValueError("candidate release must be a non-negative integer")
    if not isinstance(marker, str) or not marker.strip():
        raise ValueError("marker must be a non-empty string")
    value = deepcopy(dict(candidate))
    value.update(release=release + 1, qualification_marker=marker)
    value["vibecomfy"] = candidate.get("vibecomfy", {"sha": VIBECOMFY_ENGINE_REVISION})
    return value


def canonical_manifest_bytes(manifest):
    return (json.dumps(dict(manifest), indent=2, sort_keys=True) + "\n").encode("utf-8")


def task_labels():
    output = windows.powershell(
        "ConvertTo-Json -Compress -InputObject @(@(Get-ScheduledTask | Where-Object { $_.TaskName -like '*Astrid*' }) | "
        "ForEach-Object { [pscustomobject]@{name=$_.TaskName; path=$_.TaskPath} })",
        "update-task-labels.log", show=False, timeout=30)
    value = json.loads(output)
    if not isinstance(value, list):
        raise RuntimeError("Scheduled task label enumeration is malformed")
    return sorted((item["path"], item["name"]) for item in value)


def service_names():
    output = windows.powershell(
        "ConvertTo-Json -Compress -InputObject @(@(Get-Service | Where-Object { "
        "$_.Name -like '*Astrid*' -or $_.DisplayName -like '*Astrid*' }) | "
        "ForEach-Object { $_.Name })", "update-service-labels.log", show=False, timeout=30)
    value = json.loads(output)
    if not isinstance(value, list) or any(not isinstance(name, str) for name in value):
        raise RuntimeError("Windows service label enumeration is malformed")
    return sorted(value)


def assert_running_task():
    state = windows.powershell(
        "(Get-ScheduledTask -TaskName 'Astrid Runtime' -TaskPath '\\' -ErrorAction Stop).State.ToString()",
        "update-task-state.log", show=False, timeout=30).strip()
    if state != "Running":
        raise RuntimeError("Astrid Runtime scheduled task is not running")
    return state


def capture_stop_task_state(evidence, phase, state=None):
    """Record observed task state around update without changing update outcome."""
    path = evidence / STOP_TASK_STATE
    record = {"schema_version": 1, "stop_outcome": {"status": "not_observed", "value": None},
              "task_states": {}}
    try:
        prior = json.loads(path.read_text(encoding="utf-8"))
        if (isinstance(prior, dict) and prior.get("schema_version") == 1 and
                isinstance(prior.get("task_states"), dict)):
            record = prior
    except (OSError, ValueError, TypeError):
        pass
    observation = {"status": "unavailable"}
    if state is None:
        try:
            output = windows.powershell(
                "(Get-ScheduledTask -TaskName 'Astrid Runtime' -TaskPath '\\' -ErrorAction Stop).State.ToString()",
                "update-task-state.log", show=False, timeout=30,
            ).strip()
            if output in {"Unknown", "Disabled", "Queued", "Ready", "Running"}:
                state = output
            else:
                observation = {"status": "malformed"}
        except Exception as exc:
            observation = {"status": "error", "error": type(exc).__name__}
    if state is not None:
        observation = {"status": "observed", "state": state}
    record["task_states"][phase] = observation
    try:
        path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    except OSError:
        pass


def assert_no_boundary(journey, root, data, boundary):
    selection = journey.read_json(journey.selection_path())
    marker = journey.read_json(root / "install.json")
    if (any(os.path.lexists(p) for p in boundary) or marker.get("r1_data_root")
            or selection.get("r1_data_root") or os.path.lexists(Path(str(data) + "-r1"))):
        raise RuntimeError("Unexpected R0 boundary handoff state")


def wait_for_labels(labels, services, timeout=120, interval=2):
    """The update worker's own transient task is removed shortly after the result is recorded."""
    deadline = time.monotonic() + timeout
    while task_labels() != labels or service_names() != services:
        if time.monotonic() > deadline:
            raise RuntimeError("Update changed Astrid task or service labels")
        time.sleep(interval)


@contextmanager
def hold_current_pointer(path):
    """Hold the actual selected pointer open with no Windows sharing rights.

    The second native open must report ERROR_SHARING_VIOLATION, not a
    permission error, missing file, or simulated installer exception.
    Neither handle requests write or delete access.
    """
    import ctypes
    from ctypes import wintypes

    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        raise RuntimeError("The selected pointer is not a private regular file")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                       ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    invalid = wintypes.HANDLE(-1).value

    def open_read(share):
        # GENERIC_READ, OPEN_EXISTING, FILE_FLAG_OPEN_REPARSE_POINT.
        return create(str(path), 0x80000000, share, None, 3, 0x00200000, None)

    handle = open_read(0)
    if handle == invalid:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        probe = open_read(7)  # FILE_SHARE_READ | WRITE | DELETE
        if probe != invalid:
            close(probe)
            raise RuntimeError("The selected pointer did not exclude a second reader")
        error = ctypes.get_last_error()
        if error != 32:  # ERROR_SHARING_VIOLATION
            raise ctypes.WinError(error)
        yield error
    finally:
        if not close(handle):
            raise ctypes.WinError(ctypes.get_last_error())


def refusal_snapshot(journey, root, data, old_path, marker):
    """Compare selected durable authority and the lived-in marker, not volatile logs."""
    files = {
        "selection": journey.selection_path(), "install": root / "install.json",
        "pointer": root / "current", "version": old_path,
        "manifest": old_path.parent / "manifest.json",
        "catalog": data / "runtime" / "catalog.json", "workspace_marker": marker,
        "transaction": root / "update-transaction.json",
    }
    hashes = {}
    for name, path in files.items():
        if name == "transaction" and not os.path.lexists(path):
            hashes[name] = None
            continue
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"Missing or linked locked-file witness: {name}")
        hashes[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    return {"sha256": hashes, "versions": sorted(p.name for p in (root / "versions").iterdir())}


def record_update_case(evidence, name, value):
    """Use the existing staged receipt; do not promote task-state samples to stop outcomes."""
    path = evidence / STOP_TASK_STATE
    record = json.loads(path.read_text(encoding="utf-8"))
    if record.get("schema_version") != 1 or not isinstance(record.get("task_states"), dict):
        raise RuntimeError("Windows update task-state receipt is unavailable")
    record[name] = value
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")


def run_locked_file_refusal(journey, app, raw, root, data, evidence, old_path, old,
                            before_health, labels_before, services_before, boundary,
                            sentinel, birth, project, marker, digest):
    """A distinct negative leg before the normal update; never accept an arbitrary failure."""
    pointer = root / "current"
    before = refusal_snapshot(journey, root, data, old_path, marker)
    pointer_mtime = pointer.stat().st_mtime_ns
    receipt = {"status": "not_proven", "file": "current",
               "before": before, "pointer_write_mtime_ns": pointer_mtime}
    record_update_case(evidence, "locked_file", receipt)
    standin = hosted.Intercept(hosted.release_routes(app, raw), python=old["python"])
    with standin:
        def available():
            status, body = hosted.door_request(journey.HEALTH_URL, "GET", hosted.STATUS_PATH, timeout=30)
            return status == 200 and isinstance(body, dict) and body.get("available") is True

        if not available():
            raise RuntimeError("Locked-file control: update was not available before the lock")
        mark = len(standin.hits())
        with hold_current_pointer(pointer) as sharing_error:
            status, body = hosted.door_request(journey.HEALTH_URL, "POST", hosted.UPDATE_PATH, timeout=400)
        details = body.get("details") if isinstance(body, dict) else None
        reason = details.get("reason") if isinstance(details, dict) else None
        receipt.update(sharing_error=sharing_error, http_status=status, reason=reason)
        record_update_case(evidence, "locked_file", receipt)
        if (sharing_error != 32 or status != 409 or not isinstance(body, dict)
                or body.get("code") != "conflict" or reason != "selection-or-inputs-invalid"
                or body.get("accepted") is True or body.get("operation_id") is not None
                or details.get("operation_id") is not None):
            raise RuntimeError("Locked selected file did not produce the expected pre-admission refusal")
        if not available():
            raise RuntimeError("Locked-file control: update was not available after releasing the lock")
        if any(hit.get("path") in {"/install-manifest.json", "/install.ps1", "/install"}
               for hit in standin.hits()[mark:]):
            raise RuntimeError("Locked-file refusal fetched update inputs")
    if standin.reverted.get("clean") is not True:
        raise RuntimeError("Locked-file refusal did not restore the intercepted host")
    after = refusal_snapshot(journey, root, data, old_path, marker)
    receipt["after"] = after
    record_update_case(evidence, "locked_file", receipt)
    if after != before or pointer.stat().st_mtime_ns != pointer_mtime:
        raise RuntimeError("Locked-file refusal mutated the selected installation or workspace")
    selected_path, selected_data, selected = journey.installation(root, data)
    health = journey.healthy(data)
    if (selected_path != old_path or selected_data != data or selected.get("identity") != old["identity"]
            or health.get("identity") != before_health["identity"]
            or health.get("runtime_instance_id") != before_health["runtime_instance_id"]):
        raise RuntimeError("Locked-file refusal did not preserve the old working Runtime")
    if (assert_running_task() != "Running" or task_labels() != labels_before
            or service_names() != services_before):
        raise RuntimeError("Locked-file refusal changed the owned task or service")
    assert_no_boundary(journey, root, data, boundary)
    journey.assert_direct_service_ownership(root, data, release=0)
    journey.assert_content(selected, evidence, project, marker, digest)
    if not journey.sentinel_observation(sentinel, birth)["alive"]:
        raise RuntimeError("Unrelated sentinel did not survive locked-file refusal")
    receipt.update(status="pass", runtime_instance_id=health["runtime_instance_id"],
                   same_labels=True, same_selection=True, workspace=True, sentinel=True,
                   no_update_inputs=True, intercept_reverted=True)
    record_update_case(evidence, "locked_file", receipt)
    return receipt


def _utc_ns(stamp):
    """Windows event XML has up to seven fractional digits; retain its 100 ns precision."""
    if not isinstance(stamp, str) or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{1,7}Z", stamp):
        raise ValueError("Invalid event timestamp")
    parsed = datetime.fromisoformat(stamp)
    delta = parsed - datetime(1970, 1, 1, tzinfo=timezone.utc)
    fraction = stamp.split(".")[1][:-1].ljust(7, "0")
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000 + int(fraction) * 100


def service_stop_order(record, before_mtime, after_mtime):
    """Record only an unambiguous owned-task stop / pointer-write / new-start order.

    This is native Task Scheduler evidence, not an inference from Running
    before and after. The pointer's mtime is the write of current.tmp, which
    the installer flushes before replacing current; it is not the rename time.
    """
    result = {"status": "inconclusive", "pointer_before_mtime_ns": before_mtime,
              "pointer_write_mtime_ns": after_mtime}
    if (record.get("status") != "observed" or record.get("event_limit_reached") is not False
            or not isinstance(record.get("events"), list) or before_mtime >= after_mtime):
        return dict(result, reason="scheduler evidence or pointer write unavailable")
    try:
        started = _utc_ns(record["started_at_utc"])
        starts, stops = [], []
        for event in record["events"]:
            if event["id"] not in {100, 102, 111}:
                continue
            stamp = _utc_ns(event["time"])
            instance = str(uuid.UUID(event["instance_id"]))
            if stamp < started:
                return dict(result, reason="event predates this update")
            (starts if event["id"] == 100 else stops).append((stamp, instance, event))
    except (KeyError, TypeError, ValueError, AttributeError):
        return dict(result, reason="malformed scheduler lifecycle event")
    if (len(starts) != 1 or not stops or len({row[1] for row in stops}) != 1
            or starts[0][1] == stops[0][1]):
        return dict(result, reason="missing or ambiguous task incarnations")
    last_stop = max(stops, key=lambda row: row[0])
    new_start = starts[0]
    if not last_stop[0] < after_mtime < new_start[0]:
        return dict(result, reason="stop/write/start order not established")
    return dict(result, status="observed", stop=last_stop[2], start=new_start[2])


def record_service_stop_order(evidence, started, root, old_path, version_path,
                              before_mtime, hosted_record):
    """Bind the native ordering witness to the successful, exact hosted transaction."""
    capture_update_scheduler_events(evidence, started)
    record = json.loads((evidence / SCHEDULER_EVENTS).read_text(encoding="utf-8"))
    result = service_stop_order(record, before_mtime, (root / "current").stat().st_mtime_ns)
    journal = json.loads((root / "update-transaction.json").read_text(encoding="utf-8"))
    operation = hosted_record["request"]["operation_id"]
    binding = journal.get("update_job")
    if (journal.get("format") != "astrid-install-update/v1" or journal.get("step") != "complete"
            or not isinstance(binding, dict) or binding.get("operation_id") != operation
            or journal.get("old", {}).get("root") != str(old_path.parent)
            or journal.get("candidate", {}).get("root") != str(version_path.parent)):
        result.update(status="inconclusive", reason="scheduler evidence is not bound to the completed update")
    result["operation_id"] = operation
    record_update_case(evidence, "service_stop_order", result)
    if result["status"] != "observed":
        raise RuntimeError("Windows service-stop ordering was not proven: " + result["reason"])
    return result


def run_update(journey, args, app, manifest, root, data, evidence, sentinel, birth, project, marker, digest):
    baseline = manifest.get("release")
    if isinstance(baseline, bool) or not isinstance(baseline, int) or baseline < 0:
        raise RuntimeError("Windows update requires a candidate with an integer release")
    old_path, _, old = journey.installation(root, data)
    if old.get("identity") != {"release": baseline, "managed_by": None}:
        raise RuntimeError(f"Windows update baseline is not direct release {baseline}")
    old_id = old_path.parent.name
    before_versions = {p.name for p in (root / "versions").iterdir()}
    before_health = journey.healthy(data)
    before_runtime_instance_id = before_health["runtime_instance_id"]
    journey.assert_direct_service_ownership(root, data, release=0)
    task_state_before = assert_running_task()
    capture_stop_task_state(evidence, "before", task_state_before)
    labels_before = task_labels()
    services_before = service_names()
    if ("\\", "Astrid Runtime") not in labels_before:
        raise RuntimeError("Owned Astrid Runtime task is absent")
    state_dir = Path(os.environ["LOCALAPPDATA"]) / "Astrid Installer"
    boundary = [state_dir / name for name in ("astrid-r0-upgrade-in-progress.json", "astrid-r1-handoff.json", "astrid-r1-registration.json")]
    assert_no_boundary(journey, root, data, boundary)
    journey.verify("observe", old_path, data, evidence)
    standin = make_standin_release(manifest)
    raw = canonical_manifest_bytes(standin)
    manifest_path = evidence / "windows-update-manifest.json"
    manifest_path.write_bytes(raw)
    sha = hashlib.sha256(raw).hexdigest()
    (evidence / "windows-update-SHA256SUMS").write_text(f"{sha}  {manifest_path.name}\n", encoding="utf-8")
    locked_record = run_locked_file_refusal(
        journey, app, raw, root, data, evidence, old_path, old, before_health,
        labels_before, services_before, boundary, sentinel, birth, project, marker, digest)
    try:
        capture_pid = process_capture.host_pid(data)
        capture_before = process_capture.observe()
    except Exception:
        capture_pid, capture_before = None, None
    started = datetime.now(timezone.utc)
    # The direct Windows update path has its own lifecycle helper; keep the
    # bounded #277 pack-host snapshots around this actual update as well.
    # These are diagnostics only and must never affect the update guard/result.
    try:
        journey._capture_windows_pack_host_update_state(evidence, data, "before")
    except Exception:
        pass
    try:
        # The hosted page's own request: POST through the Runtime door, with the stand-in
        # release served from the intercepted astrid.haus. No bootstrap is run by the journey.
        hosted_record = hosted.run_hosted_update(
            python=old["python"], app=app, manifest=raw, door_base=journey.HEALTH_URL,
            root=root, evidence=evidence, tick=make_wait_observer(evidence, root))
    except Exception:
        try:
            if capture_before is not None:
                process_capture.capture_failure(evidence, capture_pid, capture_before, process_capture.observe())
        except Exception:
            pass  # Diagnostics must never replace the update failure.
        try:
            capture_update_scheduler_events(evidence, started)
        except Exception:
            pass  # Diagnostics must never replace the update failure.
        raise
    finally:
        try:
            journey._capture_windows_pack_host_update_state(evidence, data, "after")
        except Exception:
            pass  # Diagnostics must never replace the update result.
        capture_stop_task_state(evidence, "after")
    code = 0
    version_path, selected_data, version = journey.installation(root, data)
    new_id = version_path.parent.name
    if selected_data != data or not old_path.is_file():
        raise RuntimeError("Update changed the data root or discarded the prior version")
    if new_id == old_id or new_id in before_versions:
        raise RuntimeError("Update did not select a new version")
    installed_raw = (version_path.parent / "manifest.json").read_bytes()
    if installed_raw != raw:
        raise RuntimeError("Installed stand-in manifest differs from canonical candidate")
    if version.get("identity") != {"release": baseline + 1, "managed_by": None}:
        raise RuntimeError("Update selected the wrong release identity")
    wait_for_labels(labels_before, services_before)
    assert_no_boundary(journey, root, data, boundary)
    journey.assert_direct_service_ownership(root, data, release=0)
    journey.wait_ready(data, timeout=int(os.environ.get("ASTRID_CI_WAIT_READY_TIMEOUT", "900")))
    health = journey.healthy(data)
    if health["runtime_instance_id"] == before_runtime_instance_id:
        raise RuntimeError("Update did not restart the Runtime")
    if health["identity"]["release"] != baseline + 1:
        raise RuntimeError(f"Post-update Runtime health is not release {baseline + 1}")
    assert_running_task()
    journey.assert_content(version, evidence, project, marker, digest)
    if not journey.sentinel_observation(sentinel, birth)["alive"]:
        raise RuntimeError("Unrelated sentinel did not survive update")
    checks = {key: "pass" for key in ("running_before", "owned_task", "healthy", "same_labels", "no_r0_handoff", "workspace", "sentinel", "prior_version")}
    receipt = journey.verify("update", version_path, data, evidence, before=evidence / "verify-observe.json")
    if journey.read_json(receipt).get("passed") is not True:
        raise RuntimeError("verify-update did not pass")
    windows.wait_for("updated pack host ready", windows.host_ready)
    task_id = windows.task(project, create_project=False)
    if not journey.sentinel_observation(sentinel, birth)["alive"]:
        raise RuntimeError("Unrelated sentinel did not survive the updated task")
    checks.update(verify_update="pass", task_settled="pass")
    stop_order = record_service_stop_order(evidence, started, root, old_path, version_path,
                                           locked_record["pointer_write_mtime_ns"], hosted_record)
    return {"outcome": "updated", "locked_file": locked_record, "service_stop_order": stop_order, "from_release": baseline, "to_release": baseline + 1, "hosted": hosted_record,
            "marker": MARKER, "manifest_sha256": sha, "old_version": old_id, "current_version": new_id,
            "task_labels": [{"path": path, "name": name} for path, name in labels_before],
            "service_names": services_before,
            "exit_code": code, "refusal": None, "task_id": task_id, "checks": checks}
