"""Plan 124 Q7-B (#4906). Read-only verifier for an isolated local render fixture.

The separately authorized adapter retains raw evidence and command transcripts.
No adapter, service control, task submission or qualification hook lives here.
The observation ends at the second complete global read. Offline replays cannot
establish physical ownership, a real interruption or an installed timing pass.
"""
from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from typing import Protocol

FROZEN = {
    "agent": "4bb39aa88ff51e25ed661cd4f963d134e6874b79",
    "runtime": "759fa41ed83e8004abd610966379a6e942902c29",
    "app": "7ca231ebc348ee0a6ffa24c05fffb2e2876bd4d7",
    "vibecomfy": "ebce92abb03a5f669ccbaf33cb96c39528bd800d",
}
DISPOSITIONS = {"A": "keep", "B": "cancel", "C": "requeue_once", "D": "subsequent"}
CAPABILITY = "rendering.render"


class Evidence(Protocol):
    """Reads in capture order. Never repeat an action when replaying a receipt.

    context projects discovery, daemon health, service/process and store custody.
    interruption reads the complete supervisor audit between the two boots.
    custody inventories all producers, scratch and active attempt custody in scope.
    get_task, outputs and list_events return raw decoded Runtime response bodies,
    before client projection. Each list_events is a fresh GET /v1/events?limit=200
    on this exact store with tasks:read, no aggregate, from or cursor.
    """
    def context(self) -> dict: ...
    def get_task(self, task_id: str) -> dict: ...
    def custody(self) -> dict: ...
    def interruption(self) -> dict: ...
    def list_events(self, *, limit: int) -> dict: ...
    def outputs(self, task_id: str) -> dict: ...
    def object_bytes(self, object_id: str) -> bytes: ...


def _require(ok, reason):
    if not ok:
        raise ValueError(reason)


def _id(value):
    _require(isinstance(value, str) and value.strip() and value.strip() == value, "invalid identity")
    return value


def _positive(value):
    return type(value) is int and value > 0


def _json(value):
    # Raw JSON value equality distinguishes true, 1 and 1.0. Never compare
    # generated Event objects, which coerce sequence and default payload.
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _match(row, **fields):
    for name, expected in fields.items():
        _require(_json(row[name]) == _json(expected), f"mismatched {name}")


def _check_scope(scope, old, new):
    _match(scope, installed=FROZEN, exclusive_service=True, disposable_service=True,
           exclusive_store=True, disposable_store=True, global_read_authorized=True,
           interruption_authorized=True)
    for field in ("owner", "service", "store_id", "realm_id", "realm_root", "realm_created_at",
                  "project_id"):
        _id(scope[field])
    for boot in (old, new):
        for field in ("runtime_instance_id", "runtime_session_id", "process_start", "executor_id"):
            _id(boot[field])
        _require(_positive(boot["pid"]) and _positive(boot["runtime_epoch"]), "invalid boot")
    for field in ("runtime_instance_id", "runtime_session_id", "process_start"):
        _require(old[field] != new[field], f"unchanged {field}")
    _require(old["runtime_epoch"] < new["runtime_epoch"], "epoch did not advance")


def _guard(source, scope, boot):
    context = deepcopy(source.context())
    _match(context, scope=scope, launch=boot, tasks_read=True, other_owners=[])
    _match(context["discovery"], active_realm=scope["realm_id"], realm_root=scope["realm_root"],
           runtime_instance_id=boot["runtime_instance_id"])
    _match(context["health"], status="ok", runtime_instance_id=boot["runtime_instance_id"],
           runtime_session_id=boot["runtime_session_id"], runtime_epoch=boot["runtime_epoch"])
    return _json(context)


def _unclaimed(task):
    _match(task, version=1, attempt_id=None)
    _require(task.get("lease_fence") is None and task.get("lease_expires_at") is None,
             "unexpected prior claim")


def _intent(pins):
    jobs = pins["intent"]
    _require(jobs.keys() == DISPOSITIONS.keys(), "missing or extra intent")
    for role, job in jobs.items():
        _match(job, disposition=DISPOSITIONS[role], project_id=pins["scope"]["project_id"])
        _id(job["capability_digest"])
        inputs = job["spec"]["spec"]["inputs"]
        _require(isinstance(inputs, dict) and inputs, "missing authored inputs")
        _require(isinstance(job["spec"]["input_object_ids"], list), "missing input references")
    for field in ("task_id", "run_id", "idempotency_key", "admission_event"):
        _require(len({_id(j[field]) for j in jobs.values()}) == 4, f"reused {field}")
    _require(_id(pins["cancel_key"]) not in {j["idempotency_key"] for j in jobs.values()},
             "reused cancellation key")
    _id(pins["running_attempt"])
    return jobs


def _tasks(source, jobs, boot, *, before):
    result = {}
    for role in ("ABC" if before else "ABCD"):
        job = jobs[role]
        task = deepcopy(source.get_task(job["task_id"]))
        result[role] = task
        # The public spec excludes the private claim-time toolchain stamp.
        # This fixture uses local executors, never an external placement.
        _match(task, task_id=job["task_id"], run_id=job["run_id"], project_id=job["project_id"],
               idempotency_key=job["idempotency_key"], capability_id=CAPABILITY,
               capability_digest=job["capability_digest"], spec=job["spec"],
               input_object_ids=job["spec"]["input_object_ids"])
        _require(_positive(task["runtime_epoch"]), "invalid task epoch")
        _require(task.get("execution_request") is None and task.get("execution_binding") is None,
                 "unexpected placement")
        if role == "B":
            _unclaimed(task)
            _match(task, state="cancelled")
            _match(task["result"], attempt_id=None, attempted=False,
                   input_object_ids=task["input_object_ids"])
            _match(task["result"]["cancel"], requested=True, stop_observed=False)
            _require(task["result"].get("outputs", []) == [], "cancelled output")
        elif before and role == "A":
            _unclaimed(task)
            _match(task, state="queued")
        else:
            # Runtime version is one plus claim ordinal. Only C may be
            # reclaimed, once, after reconciliation of its old fence.
            ordinal = 2 if role == "C" and not before else 1
            _match(task, state="running" if before else "succeeded", version=ordinal + 1,
                   runtime_epoch=boot["runtime_epoch"], lease_fence=ordinal)
            _id(task["attempt_id"])
            if not before:
                _require(isinstance(task["result"], dict), "missing terminal result")
                _require("cancel" not in task["result"] and task["result"].get("attempted", True) is True,
                         "contradictory success")
                if "attempt_id" in task["result"]:
                    _match(task["result"], attempt_id=task["attempt_id"])
        if before and role != "B":
            _require(task.get("result") is None, "premature terminal result")
    return result


def _history(page, jobs):
    _require(set(page) == {"items", "next_cursor"}, "unexpected global page shape")
    _match(page, next_cursor=None)
    rows = page["items"]
    _require(isinstance(rows, list) and 0 < len(rows) <= 200, "incomplete history")
    by_id = {job["task_id"]: role for role, job in jobs.items()}
    history = {role: [] for role in jobs}
    last = 0
    for event in rows:
        _require(set(event) == {"event_id", "sequence", "cursor", "aggregate_type", "aggregate_id",
                                "event_type", "payload", "occurred_at"}, "unexpected event shape")
        number = event["sequence"]
        _require(_positive(number) and number > last, "invalid global event order")
        last = number
        _match(event, aggregate_type="task", cursor=str(number), event_id=str(number))
        _id(event["occurred_at"])
        role = by_id[event["aggregate_id"]]
        payload = event["payload"]
        _require(isinstance(payload, dict), "missing event payload")
        for key in ("task_id", "run_id", "project_id", "idempotency_key"):
            if key in payload:
                _match(payload, **{key: jobs[role][key]})
        history[role].append(event)
    for role, events in history.items():
        _match(events[0], event_type="task.admitted", event_id=jobs[role]["admission_event"])
        _match(events[0]["payload"], capability=CAPABILITY)
    return history


def _claim(events, task, boot):
    _match(events[0], event_type="task.claimed")
    # The wire claim carries no attempt ID or boot. Its order relative to
    # recovery and its ordinal/fence join it to the bracketed task instead.
    payload = events[0]["payload"]
    _require(set(payload) == {"attempt", "fence", "executor_id", "resource_keys"}
             and isinstance(payload["resource_keys"], list), "unexpected claim fields")
    _match(payload, attempt=task["version"] - 1, fence=task["lease_fence"],
           executor_id=boot["executor_id"])
    for event in events[1:]:
        _match(event, event_type="task.progress")
        _require(event["payload"] and set(event["payload"]) <= {"phase", "percent", "current", "total"},
                 "invalid progress")


def _reconcile(history, receipt, running, final, old, new):
    a, b, c, d = (history[r] for r in "ABCD")
    _require(len(b) == 2, "B replay or missing cancellation")
    _match(b[1], event_type="task.cancelled")
    _match(b[1]["payload"], result=final["B"]["result"])
    _match(receipt, event_ids=[b[1]["event_id"]])
    bridges = [i for i, e in enumerate(c) if e["event_type"] == "task.runtime_recovered"]
    _require(len(bridges) == 1, "missing or repeated recovery")
    index = bridges[0]
    bridge = c[index]
    _claim(c[1:index], running, old)
    _match(bridge["payload"], previous_boot_id=old["runtime_session_id"],
           boot_id=new["runtime_session_id"], previous_runtime_epoch=old["runtime_epoch"],
           runtime_epoch=new["runtime_epoch"], stale_fence=running["lease_fence"],
           attempt=1, attempt_id=running["attempt_id"], recovery="requeued",
           recovery_disposition="runtime_owned_attempt_reconciled")
    for role, events in (("A", a[1:]), ("C", c[index + 1:]), ("D", d[1:])):
        task = final[role]
        _claim(events[:-1], task, new)
        _match(events[-1], event_type="task.completed")
        _match(events[-1]["payload"], result=task["result"], objects=task["result"]["outputs"])
    _require(max(a[0]["sequence"], b[1]["sequence"], c[1]["sequence"])
             < bridge["sequence"] < a[1]["sequence"], "claim outside boot boundary")
    _require(d[0]["sequence"] > max(a[-1]["sequence"], c[-1]["sequence"]),
             "subsequent work already admitted")
    return bridge["sequence"]


def _outputs(source, final, boot):
    videos = {}
    for role, task in final.items():
        page = source.outputs(task["task_id"])
        _match(page, next_cursor=None)
        rows = page["items"]
        _require(isinstance(rows, list), "incomplete output inventory")
        if role == "B":
            _require(not rows, "B published output")
            continue
        for row in rows:
            _match(row, project_id=task["project_id"], task_id=task["task_id"],
                   run_id=task["run_id"], attempt_id=task["attempt_id"])
        (video,) = [row for row in rows if row["output_port"] == "video"]
        _match(video["provenance"], task_id=task["task_id"], attempt_id=task["attempt_id"],
               executor_id=boot["executor_id"], runtime_epoch=boot["runtime_epoch"],
               fence=task["lease_fence"])
        _match(video, object_id=video["digest"])
        _require(_positive(video["size"]), "invalid video size")
        (output,) = [o for o in task["result"]["outputs"] if o.get("output_port") == "video"]
        _match(output, kind="object", digest=video["digest"], size=video["size"])
        if "object_id" in output:
            _match(output, object_id=video["object_id"])
        raw = source.object_bytes(_id(video["object_id"]))
        _require(isinstance(raw, bytes) and _digest(raw) == video["digest"]
                 and len(raw) == video["size"], "video bytes differ")
        videos[role] = dict(association_id=_id(video["association_id"]),
                            object_id=video["object_id"], digest=video["digest"], size=video["size"])
    _require(len({v["association_id"] for v in videos.values()}) == 3, "reused output registration")
    _require(videos["D"]["object_id"] not in {videos[r]["object_id"] for r in "AC"},
             "subsequent output reused earlier bytes")
    return videos


def observe(source: Evidence, expected: dict) -> dict:
    """Check one replay against independently retained pins and request intent.

    A/B/C intent, the B cancellation receipt and running attempt predate the
    interruption. D is retained at its own later admission. The adapter pins
    both launches and each authorized local executor independently of events.
    """
    try:
        return _observe(source, deepcopy(expected))
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError("missing or malformed Q7-B evidence") from exc


def _observe(source, pins):
    scope, old, new = pins["scope"], pins["before"], pins["after"]
    _check_scope(scope, old, new)
    jobs = _intent(pins)
    opening = _guard(source, scope, old)
    before = _tasks(source, jobs, old, before=True)
    _match(before["C"], attempt_id=pins["running_attempt"])
    cancel = pins["cancel_receipt"]
    _match(cancel, command_kind="task.cancel", project_id=scope["project_id"],
           idempotency_key=pins["cancel_key"], result=before["B"])
    _id(cancel["receipt_id"])
    held = deepcopy(source.custody())
    _match(held, scope=scope, launch=old, unaccounted_processes=[],
           active_attempts=[pins["running_attempt"]])
    (producer,) = held["producers"]
    _match(producer, owner=scope["owner"], task_id=jobs["C"]["task_id"],
           attempt_id=pins["running_attempt"], running=True)
    _id(producer["process_start"])
    _require(_positive(producer["pid"]) and producer["pid"] != old["pid"], "ambiguous producer")
    _match(held, scratch=[dict(attempt_id=pins["running_attempt"], path=_id(producer["scratch"]))])
    _require(_guard(source, scope, old) == opening, "unstable pre-interruption service")

    audit = deepcopy(source.interruption())
    _match(audit, scope=scope, stops=[dict(target=old, signal="SIGKILL", exit_signal="SIGKILL",
                                          authorized_by=scope["owner"], graceful=False)],
           starts=[new], unaccounted_processes=[])
    stable = _guard(source, scope, new)
    final = _tasks(source, jobs, new, before=False)
    # Unclaimed tasks can report the current epoch. Do not use B as a boot marker.
    _match(final["B"], result=before["B"]["result"])
    attempts = [pins["running_attempt"], *(final[r]["attempt_id"] for r in "ACD")]
    _require(len(set(attempts)) == 4, "reused attempt")
    _require(_guard(source, scope, new) == stable, "changed global read authority")
    page = deepcopy(source.list_events(limit=200))
    history = _history(page, jobs)
    bridge = _reconcile(history, cancel, before["C"], final, old, new)
    videos = _outputs(source, final, new)
    clear = deepcopy(source.custody())
    _match(clear, scope=scope, launch=new, active_attempts=[], producers=[], scratch=[],
           unaccounted_processes=[], stopped=[dict(producer, running=False)], cleared_attempts=attempts)
    _require(_json(_tasks(source, jobs, new, before=False)) == _json(final), "task drift")
    _require(_guard(source, scope, new) == stable, "changed global read authority")
    _require(_json(source.list_events(limit=200)) == _json(page), "unstable history")
    _require(_guard(source, scope, new) == stable, "unstable final service")

    # Only export selected identifiers and hashes. Keep raw pages, launch
    # records, scratch paths, command bodies and credentials in adapter custody.
    return {
        "installed": dict(FROZEN), "realm_id": scope["realm_id"], "store_id": scope["store_id"],
        "boots": [boot["runtime_session_id"] for boot in (old, new)],
        "recovery_sequence": bridge, "cancel_receipt_id": cancel["receipt_id"],
        "history_digest": _digest(_json(page).encode()), "event_count": len(page["items"]),
        "custody_digest": _digest(_json([held, audit, clear]).encode()),
        "tasks": {r: dict(task_id=t["task_id"], run_id=t["run_id"], attempt_id=t["attempt_id"],
                          state=t["state"], intent_digest=_digest(_json(jobs[r]).encode()))
                  for r, t in final.items()},
        "videos": videos,
    }
