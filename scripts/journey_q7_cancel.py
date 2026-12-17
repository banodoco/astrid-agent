"""Plan 124 Q7-A (#4905) observer. No service control, hook or installed runner.

The caller supplies independent pins and a bounded source of fresh observations.
An offline replay exercises the same checks but cannot qualify an installation.
"""
from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from typing import Protocol
from uuid import uuid4

from astrid.core.rendering.contracts import RenderProfile
from astrid.sdk.contracts import DomainResult

FROZEN = {
    "agent": "4bb39aa88ff51e25ed661cd4f963d134e6874b79",
    "runtime": "759fa41ed83e8004abd610966379a6e942902c29",
    "app": "7ca231ebc348ee0a6ffa24c05fffb2e2876bd4d7",
    "vibecomfy": "ebce92abb03a5f669ccbaf33cb96c39528bd800d",
}
CAPABILITY = "rendering.render"
RENDERER = "rendering.remotion"


class Evidence(Protocol):
    """The future installed adapter owns the venue, pacing, timeouts and raw evidence.

    context reads the selected installation, exclusive owner, boot, saved head,
    resolved profile and installed renderer support. cli returns the exact JSON
    envelope on exit zero and raises otherwise. Never follow a continuation.
    clearance checks the specific producer and scratch after terminal settlement.
    outputs reads all registrations for one task. object_bytes reads the object
    itself, independently of the registration and command result.
    """
    def context(self) -> dict: ...
    def cli(self, argv: list[str]) -> dict: ...
    def clearance(self, task_id: str, attempt_id: str) -> dict: ...
    def outputs(self, task_id: str) -> list[dict]: ...
    def object_bytes(self, object_id: str) -> bytes: ...


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _id(value):
    _require(isinstance(value, str) and value.strip(), "missing identity")
    return value


def _positive(value):
    return type(value) is int and value > 0


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _match(row, **expected):
    # JSON comparison keeps booleans and floats distinct from integer evidence.
    for key, value in expected.items():
        _require(key in row and _json(row[key]) == _json(value), f"missing or mismatched {key}")


def _check_pins(p):
    _match(p, installed=FROZEN, exclusive=True, renderer=RENDERER, renderer_version="1.0.0",
           trusted=True, supported=True, dependencies_ready=True, eligible=True)
    for field in ("owner", "runtime_instance_id", "process_start", "active_realm", "store_id",
                  "executor_id", "project_id", "timeline_id", "head_revision_id"):
        _id(p[field])
    for field in ("pid", "runtime_epoch", "config_version", "frame_count"):
        _require(_positive(p[field]), f"invalid {field}")
    _require(p["frame_count"] > 1, "no intermediate frame possible")
    for field in ("head_content_digest", "snapshot_digest", "capability_digest"):
        _require(re.fullmatch(r"sha256:[0-9a-f]{64}", p[field]), f"invalid {field}")
    profile = RenderProfile.from_dict(p["profile"])
    _match(p["canvas"], width=profile.width, height=profile.height, fps_rational=list(profile.fps_rational))
    _require(profile.container == "mp4", "expected MP4 profile")
    # Never copy arbitrary discovery fields (e.g. credential_file) into receipts.
    _require(set(p) == {
        "installed", "exclusive", "renderer", "renderer_version", "trusted", "supported",
        "dependencies_ready", "eligible", "owner", "runtime_instance_id", "process_start",
        "active_realm", "store_id", "executor_id", "project_id", "timeline_id", "head_revision_id",
        "pid", "runtime_epoch", "config_version", "frame_count", "head_content_digest",
        "snapshot_digest", "capability_digest", "canvas", "profile",
    } and set(p["canvas"]) == {"width", "height", "fps_rational"}, "unexpected context fields")


def _task(task, p, job):
    _match(task, task_id=job["task_id"], run_id=job["run_id"], project_id=p["project_id"],
           capability_id=CAPABILITY, capability_digest=p["capability_digest"],
           idempotency_key=job["key"], runtime_epoch=p["runtime_epoch"])
    inputs = task["spec"]["spec"]["inputs"]
    _match(inputs, selector=RENDERER, profile=p["profile"], output_name=job["output_name"])
    _require(not {"render_window", "range", "authoring_preview"}.intersection(inputs),
             "expected full saved timeline")
    identity = {"project_id": p["project_id"], "timeline_id": p["timeline_id"]}
    authority = inputs["timeline_authority"]
    _match(authority, **identity, authority="kernel", config_version=p["config_version"],
           head_event_id=p["head_revision_id"], parent_revision_id=p["head_revision_id"],
           parent_content_digest=p["head_content_digest"])
    _require("authoring_preview" not in authority, "unpublished timeline")
    _match(inputs["timeline_snapshot_ref"], **identity, source_kind="revision",
           revision_id=p["head_revision_id"], revision_digest=p["head_content_digest"],
           digest=p["snapshot_digest"])
    inputs_digest = _digest(_json(inputs).encode())
    _require(job.setdefault("inputs_digest", inputs_digest) == inputs_digest, "admitted inputs changed")
    if task["state"] == "queued":
        _match(task, version=1, attempt_id=None)
        _require("lease_fence" not in job and not job.get("attempt_id"), "requeued render")
        return
    _require(_positive(task["lease_fence"]), "missing fence")
    job.setdefault("lease_fence", task["lease_fence"])
    _match(task, version=2, lease_fence=job["lease_fence"])
    if task["state"] in ("cancel_requested", "cancelled"):
        # Runtime clears the top-level attempt on final cancellation.
        _match(task["result"], attempted=True, attempt_id=job["attempt_id"])
        _match(task["result"]["cancel"], requested=True, stop_observed=task["state"] == "cancelled")
        _match(task, attempt_id=None if task["state"] == "cancelled" else job["attempt_id"])
        _require(not any(o.get("output_port") == "video" for o in task["result"].get("outputs", [])),
                 "cancelled render published video")
    else:
        job.setdefault("attempt_id", _id(task["attempt_id"]))
        _match(task, attempt_id=job["attempt_id"])
    if task["state"] == "running":
        _require(task.get("result") is None, "running task has terminal result")


def _page(data, p, job, previous, *, terminal=None):
    _require(isinstance(data, list) and len(data) == 2 and data[1] is None, "incomplete events page")
    rows = data[0]
    _require(isinstance(rows, list) and 2 <= len(rows) <= 50, "missing first claim")
    _require(_json(rows[:len(previous)]) == _json(previous), "event history changed")
    seq = 0
    for row in rows:
        number = row["sequence"]
        _require(_positive(number) and number > seq, "invalid event order")
        seq = number
        _match(row, aggregate_type="task", aggregate_id=job["task_id"],
               event_id=str(number), cursor=str(number))
        payload = row["payload"]
        _require(isinstance(payload, dict), "invalid event payload")
        for key, value in (("attempt_id", job["attempt_id"]), ("fence", job["lease_fence"]),
                           ("runtime_epoch", p["runtime_epoch"]), ("run_id", job["run_id"])):
            if key in payload:
                _match(payload, **{key: value})
    _match(rows[0], event_type="task.admitted")
    _match(rows[0]["payload"], capability=CAPABILITY)
    _match(rows[1], event_type="task.claimed")
    _match(rows[1]["payload"], attempt=1, fence=job["lease_fence"], executor_id=p["executor_id"])
    middle = rows[2:]
    if middle and middle[0]["event_type"] == "task.execution_bound":
        _match(middle[0]["payload"], attempt_id=job["attempt_id"], fence=job["lease_fence"],
               runtime_epoch=p["runtime_epoch"])
        middle = middle[1:]
    if terminal is not None:
        cancelled = terminal["state"] == "cancelled"
        _require(middle, "missing terminal event")
        _match(middle[-1], event_type="task.cancelled" if cancelled else "task.completed")
        _require(isinstance(terminal["result"], dict), "missing terminal result")
        _match(middle[-1]["payload"], result=terminal["result"])
        if "attempt_id" in terminal["result"]:
            _match(terminal["result"], attempt_id=job["attempt_id"])
        middle = middle[:-1]
        if cancelled:
            if job["ack"] == "cancel_requested":
                _require(middle, "missing cancellation request")
                _match(middle[-1], event_type="task.cancel_requested")
                _match(middle[-1]["payload"], attempt_id=job["attempt_id"], cancellation_acknowledged=True)
                middle = middle[:-1]
            committed = rows[-2] if job["ack"] == "cancel_requested" else rows[-1]
            _match(committed, event_id=job["cancel_event"])
    _require(all(e["event_type"] == "task.progress" for e in middle), "retry or unexpected event")
    return rows, middle


def _frame(progress, total):
    """Only an uninterrupted first attempt can own these unlabelled heartbeats."""
    last = None
    for event in progress:
        payload = event["payload"]
        phase = payload["phase"]
        if phase.startswith("rendered "):
            n = payload["current"]
            _require(type(n) is int and 0 <= n < total and (last is None or n >= last),
                     "stale or terminal frame")
            _match(payload, total=total)
            _require(re.fullmatch(rf"rendered {n}/{total} frames(?: · ETA [0-9hms ]+)?", phase),
                     "frame text disagrees with counts")
            last = n
        else:
            _require(last is None and not phase.startswith("encoded "), "not rendering frames")
    return last


def _video(source, p, job, completed):
    """Plan 87 render_parity.check_completion / check_output, using object bytes."""
    videos = [o for o in source.outputs(job["task_id"]) if o["output_port"] == "video"]
    _require(len(videos) == 1, "missing unique registered video")
    video = videos[0]
    _match(video, project_id=p["project_id"], task_id=job["task_id"], run_id=job["run_id"],
           attempt_id=job["attempt_id"])
    _id(video["association_id"])
    _require(_positive(video["size"]), "invalid video size")
    payload = completed["payload"]
    _match(payload, objects=payload["result"]["outputs"])
    _require(any(o.get("digest") == video["digest"] and type(o.get("size")) is int
                 and o["size"] == video["size"] for o in payload["objects"]), "unbound video")
    raw = source.object_bytes(_id(video["object_id"]))
    _require(isinstance(raw, bytes) and len(raw) == video["size"] and _digest(raw) == video["digest"],
             "registered output bytes differ")
    return {k: video[k] for k in ("association_id", "object_id", "size", "digest")}


def observe(source: Evidence, expected: dict, *, polls: int = 30) -> dict:
    """Check a cancellation and a fresh render in order. No retry of either command."""
    try:
        return _observe(source, deepcopy(expected), polls)
    except (KeyError, AttributeError, TypeError, IndexError) as exc:
        raise ValueError("missing or malformed Q7-A evidence") from exc


def _observe(source, p, polls):
    _check_pins(p)
    commands = []

    def guard():
        _require(_json(source.context()) == _json(p), "service, ownership or saved inputs changed")

    def cli(*args):
        guard()
        argv = [*args, "--project", p["project_id"], "--json"]
        raw = deepcopy(source.cli(argv.copy()))
        result = DomainResult.from_dict(raw)
        _require(result.ok, "installed command failed")
        commands.append({"argv": argv, "envelope_digest": _digest(_json(raw).encode())})
        return result

    keys = set()

    def fresh_key():
        key = uuid4().hex
        _require(key not in keys, "reused command key")
        keys.add(key)
        return key

    def render(mode):
        key = fresh_key()
        name = f"q7-{key}.mp4"
        data = cli("timelines", "render", p["timeline_id"], mode, "--expected-version",
                   str(p["config_version"]), "--backend", RENDERER, "--profile", _json(p["profile"]),
                   "--output-name", name, "--idempotency-key", key).data
        _match(data, capability_id=CAPABILITY, run_id=_id(data["kernel_run_id"]), working_copy=None)
        job = dict(task_id=_id(data["kernel_task_id"]), run_id=data["kernel_run_id"],
                   key=key, output_name=name)
        if mode == "--wait":
            _match(data, state="completed")
            job["attempt_id"] = _id(data["kernel_attempt_id"])
        else:
            _require(data["state"] in ("queued", "admitted", "running"), "not a fresh admission")
            if data["kernel_attempt_id"] not in (None, ""):
                job["attempt_id"] = _id(data["kernel_attempt_id"])
        return job

    def show(job, *states):
        task = cli("tasks", "show", job["task_id"]).data
        _require(task["state"] in states, "unexpected task state or terminal race")
        _task(task, p, job)
        return task

    def events(job, previous, terminal=None):
        data = cli("tasks", "events", job["task_id"]).data
        return _page(data, p, job, previous, terminal=terminal)

    def cleared(job, rows):
        guard()
        proof = source.clearance(job["task_id"], job["attempt_id"])
        _match(proof, task_id=job["task_id"], attempt_id=job["attempt_id"],
               runtime_instance_id=p["runtime_instance_id"], terminal_event_id=rows[-1]["event_id"],
               renderer=RENDERER, renderer_version=p["renderer_version"], profile=p["profile"],
               producer_stopped=True, scratch_empty=True, custody_clear=True, unaccounted_processes=[])
        job["clearance"] = {key: proof[key] for key in (
            "terminal_event_id", "producer_stopped", "scratch_empty", "custody_clear", "unaccounted_processes"
        )}
        job["clearance_digest"] = _digest(_json(proof).encode())
        job["history_digest"] = _digest(_json(rows).encode())
        job["events"] = [[e["sequence"], e["event_type"]] for e in rows]

    first = render("--detach")
    history = []
    for _ in range(polls):
        if show(first, "queued", "running")["state"] == "queued":
            continue
        history, progress = events(first, history)
        show(first, "running")
        count = _frame(progress, p["frame_count"])
        if count:
            first["frame"] = {"current": count, "total": p["frame_count"],
                              "event_id": history[-1]["event_id"]}
            break
    else:
        raise ValueError("no intermediate frame")

    # Cancellation has no atomic attempt precondition. Recheck immediately and
    # join the mutation receipt to the full terminal history afterwards.
    show(first, "running")
    cancel_key = fresh_key()
    ack = cli("tasks", "cancel", first["task_id"], "--idempotency-key", cancel_key)
    _require(ack.idempotency_key == cancel_key and ack.receipt is not None, "missing cancel receipt")
    receipt = ack.receipt.as_dict()
    _match(receipt, command_kind="task.cancel", project_id=p["project_id"], idempotency_key=cancel_key,
           result=ack.data)
    _require(len(receipt["event_ids"]) == 1, "cancel did not commit one event")
    first.update(cancel_event=receipt["event_ids"][0], receipt_id=receipt["receipt_id"], ack=ack.data["state"])
    _require(first["ack"] in ("cancel_requested", "cancelled"), "cancellation race")
    _task(ack.data, p, first)
    for _ in range(polls):
        terminal = show(first, first["ack"], "cancelled")
        if first["ack"] == "cancelled":
            _match(terminal, result=ack.data["result"])
        if terminal["state"] == "cancelled":
            break
    else:
        raise ValueError("cancellation never settled")
    cancelled, _ = events(first, history, terminal)
    first["stop_observed"] = terminal["result"]["cancel"]["stop_observed"]
    cleared(first, cancelled)

    second = render("--wait")
    for key in ("task_id", "run_id", "attempt_id", "key"):
        _require(first[key] != second[key], f"reused {key}")
    completed = show(second, "succeeded")
    success, _ = events(second, [], completed)
    _require(success[0]["sequence"] > cancelled[-1]["sequence"], "stale second render")
    second["video"] = _video(source, p, second, success[-1])
    cleared(second, success)
    guard()
    return {"pins": p, "commands": commands, "cancelled": first, "completed": second}
