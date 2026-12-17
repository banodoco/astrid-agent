"""Offline Q7-A replays. No runtime, renderer, shell or network."""
import hashlib
import json
from copy import deepcopy

import pytest

from scripts import journey_q7_cancel as q7


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


PROFILE = dict(width=640, height=360, fps_rational=[24, 1], time_base=[1, 90000],
               container="mp4", video_codec="h264", pixel_format="yuv420p", video_profile=None,
               video_level=None, duration_tolerance=1)
PINS = dict(installed=q7.FROZEN, owner="journey-42", exclusive=True, pid=42, process_start="tick-123",
            active_realm="realm", store_id="store", runtime_instance_id="boot", runtime_epoch=7,
            project_id="project", timeline_id="timeline", config_version=3, head_revision_id="rev",
            head_content_digest=digest(b"saved"), snapshot_digest=digest(b"snapshot"),
            frame_count=48, canvas=dict(width=640, height=360, fps_rational=[24, 1]), profile=PROFILE,
            renderer="rendering.remotion", renderer_version="1.0.0", executor_id="host",
            capability_digest=digest(b"capability"), trusted=True, eligible=True, supported=True,
            dependencies_ready=True)
TASKS = ("1" * 32, "2" * 32)
RAW = b"synthetic output"


def envelope(data, receipt=None, key=""):
    return dict(ok=True, data=deepcopy(data), error=None, receipt=deepcopy(receipt), idempotency_key=key)


def event(seq, kind, task=0, **payload):
    return dict(sequence=seq, event_id=str(seq), cursor=str(seq), aggregate_type="task",
                aggregate_id=TASKS[task], event_type="task." + kind, payload=payload,
                occurred_at="2026-12-17T00:00:00Z")


def history(i, bound):
    start = 100 if i else 10
    rows = [event(start, "admitted", i, capability="rendering.render"),
            event(start + 2, "claimed", i, attempt=1, fence=1, executor_id="host")]
    if bound:
        rows.append(event(start + 3, "execution_bound", i, attempt_id=f"A{i}", fence=1,
                          runtime_epoch=7, lease_id="never copy lease"))
    return rows


def task(i):
    ids = dict(project_id="project", timeline_id="timeline")
    authority = dict(**ids, authority="kernel", config_version=3, head_event_id="rev",
                     parent_revision_id="rev", parent_content_digest=digest(b"saved"))
    ref = dict(**ids, source_kind="revision", revision_id="rev", revision_digest=digest(b"saved"),
               digest=digest(b"snapshot"))
    inputs = dict(timeline_authority=authority, timeline_snapshot_ref=ref, selector="rendering.remotion",
                  profile=deepcopy(PROFILE))
    return dict(task_id=TASKS[i], run_id=f"R{i}", project_id="project", attempt_id=f"A{i}",
                capability_id="rendering.render", capability_digest=digest(b"capability"),
                state="running", version=2, runtime_epoch=7, lease_fence=1,
                spec={"spec": {"inputs": inputs}}, result=None)


class Replay:
    def __init__(self, bound=True):
        self.pins = deepcopy(PINS)
        self.calls = []
        self.shows = 0
        self.running = task(0)
        self.requested = dict(deepcopy(self.running), state="cancel_requested",
                              result=dict(attempted=True, attempt_id="A0",
                                          cancel=dict(requested=True, stop_observed=False)))
        self.cancelled = dict(deepcopy(self.running), state="cancelled", attempt_id=None,
                              result=dict(attempted=True, attempt_id="A0",
                                          cancel=dict(requested=True, stop_observed=True)))
        output = dict(digest=digest(RAW), size=len(RAW), output_port="video")
        self.success = dict(task(1), state="succeeded", result={"outputs": [output]})
        self.video = dict(output, task_id=TASKS[1], run_id="R1", attempt_id="A1", project_id="project",
                          association_id="association", object_id="object")
        self.raw = RAW
        self.rows = history(0, bound) + [event(15, "progress", phase="rendered 5/48 frames · ETA 2s",
                                               current=5, total=48)]
        self.tail = [event(18, "cancel_requested", attempt_id="A0", cancellation_acknowledged=True),
                     event(19, "cancelled", result=deepcopy(self.cancelled["result"]))]
        self.completed = history(1, bound) + [
            event(108, "completed", 1, result=deepcopy(self.success["result"]), objects=[dict(output)])]
        self.after_cancel = False
        self.cursor = None
        self.clear = {}
        self.mutate = lambda verb, data: None

    def context(self):
        return self.pins

    def cli(self, argv):
        self.calls.append(argv)
        family, verb, target = argv[:3]
        assert argv[-3:] == ["--project", "project", "--json"]
        if family == "timelines":
            assert verb == "render" and target == "timeline"
            assert argv[argv.index("--expected-version") + 1] == "3"
            assert argv[argv.index("--backend") + 1] == "rendering.remotion"
            assert json.loads(argv[argv.index("--profile") + 1]) == PROFILE
            follow = argv[3] == "--wait"
            assert follow == self.after_cancel
            key = argv[argv.index("--idempotency-key") + 1]
            for row in ([self.success] if follow else [self.running, self.requested, self.cancelled]):
                row["idempotency_key"] = key
                row["spec"]["spec"]["inputs"]["output_name"] = argv[argv.index("--output-name") + 1]
            data = dict(kernel_task_id=TASKS[int(follow)], kernel_run_id=f"R{int(follow)}",
                        run_id=f"R{int(follow)}", capability_id="rendering.render", working_copy=None,
                        kernel_attempt_id="A1" if follow else "", state="completed" if follow else "queued")
            self.mutate(argv[3], data)
            return envelope(data)
        assert family == "tasks" and target in TASKS
        if verb == "show":
            data = self.success if target == TASKS[1] else self.cancelled if self.after_cancel else self.running
            self.shows += 1
            result = envelope(data)
        elif verb == "events":
            assert len(argv) == 6
            rows = self.completed if target == TASKS[1] else self.rows + (self.tail if self.after_cancel else [])
            result = envelope([rows, self.cursor])
        else:
            assert verb == "cancel" and target == TASKS[0] and not self.after_cancel
            self.after_cancel = True
            key = argv[argv.index("--idempotency-key") + 1]
            receipt = dict(receipt_id="txn", command_kind="task.cancel", idempotency_key=key,
                           request_hash=digest(b"request"), project_id="project", project_seq=[3, 3],
                           event_ids=["18"], result=self.requested, created_at="2026-12-17T00:00:00Z")
            result = envelope(self.requested, receipt, key)
        self.mutate(verb, result["data"])
        return result

    def clearance(self, task_id, attempt_id):
        i = TASKS.index(task_id)
        assert attempt_id == f"A{i}"
        proof = dict(runtime_instance_id="boot", task_id=task_id, attempt_id=attempt_id,
                     terminal_event_id="108" if i else "19", renderer="rendering.remotion",
                     renderer_version="1.0.0", profile=PROFILE, producer_stopped=True,
                     scratch_empty=True, custody_clear=True, unaccounted_processes=[])
        return {**proof, **self.clear}

    def outputs(self, task_id):
        assert task_id == TASKS[1]
        return [self.video]

    def object_bytes(self, object_id):
        assert object_id == "object"
        return self.raw


@pytest.mark.parametrize("bound", [False, True], ids=["claim", "binding"])
def test_cancel_then_render(bound):
    source = Replay(bound)
    proof = q7.observe(source, PINS)
    assert [c[1] for c in source.calls] == [
        "render", "show", "events", "show", "show", "cancel", "show", "events", "render", "show", "events"]
    assert proof["cancelled"]["frame"] == {"current": 5, "total": 48, "event_id": "15"}
    assert proof["cancelled"]["key"] != proof["completed"]["key"]
    assert proof["completed"]["video"]["digest"] == digest(RAW)
    assert proof["completed"]["video"]["size"] == len(RAW)
    assert "never copy lease" not in json.dumps(proof)


@pytest.mark.parametrize("field,value", [
    ("exclusive", False), ("runtime_instance_id", ""), ("supported", False), ("dependencies_ready", False),
    ("trusted", False), ("eligible", False), ("renderer", "rendering.ffmpeg"), ("renderer_version", ""),
    ("installed", {}), ("canvas", dict(width=640, height=360, fps_rational=[30, 1])),
], ids=["owner", "boot", "support", "dependencies", "trust", "eligibility", "backend", "version", "tuple", "rate"])
def test_ineligible_fixture(field, value):
    source = Replay()
    source.pins[field] = value
    with pytest.raises(ValueError):
        q7.observe(source, source.pins)
    assert not source.calls


@pytest.mark.parametrize("field,value", [
    ("attempt_id", "B"), ("lease_fence", 2), ("runtime_epoch", 8), ("version", 3),
    ("run_id", "other"), ("project_id", "other"), ("state", "succeeded"),
], ids=["attempt", "fence", "epoch", "retry", "run", "project", "race"])
def test_running_recheck(field, value):
    source = Replay()

    def change(verb, data):
        if verb == "show" and source.shows == 3:
            data[field] = value

    source.mutate = change
    with pytest.raises(ValueError):
        q7.observe(source, PINS)
    assert not source.after_cancel


@pytest.mark.parametrize("case", ["cursor", "truncated", "foreign", "order", "sequence-type", "binding",
                                  "claim", "retry", "stale", "projected", "prior-completion"])
def test_history(case):
    source = Replay()
    rows = source.rows
    if case == "cursor":
        source.cursor = "more"
    elif case == "truncated":
        rows.pop(0)
    elif case == "foreign":
        rows[-1]["aggregate_id"] = TASKS[1]
    elif case == "order":
        rows[1], rows[2] = rows[2], rows[1]
    elif case == "sequence-type":
        rows[0]["sequence"] = True
    elif case == "binding":
        rows[2]["payload"]["runtime_epoch"] = 8
    elif case == "claim":
        rows[1]["payload"]["fence"] = 9
    elif case == "retry":
        rows.insert(-1, event(14, "claimed", attempt=2, fence=2))
    elif case == "stale":
        rows.insert(-1, event(14, "progress", phase="rendered 8/48 frames", current=8, total=48))
    elif case == "projected":
        source.running["progress"] = rows.pop()["payload"]
    else:
        rows.append(event(16, "completed"))
    with pytest.raises(ValueError):
        q7.observe(source, PINS, polls=2)
    assert not source.after_cancel


@pytest.mark.parametrize("current,total,phase", [
    (True, 48, "rendered 1/48 frames"), (1.0, 48, "rendered 1/48 frames"), (5, "48", "rendered 5/48 frames"),
    (0, 48, "rendered 0/48 frames"), (48, 48, "rendered 48/48 frames"), (1, 48, "encoded 1/48 frames"),
    (1, 48, "rendered 2/48 frames"), (1, 30, "rendered 1/30 frames"),
], ids=["bool", "float", "string", "zero", "terminal", "encoded", "text", "total"])
def test_intermediate_frame(current, total, phase):
    source = Replay()
    source.rows[-1]["payload"] = dict(current=current, total=total, phase=phase)
    with pytest.raises(ValueError):
        q7.observe(source, PINS, polls=1)
    assert not source.after_cancel


@pytest.mark.parametrize("case", ["authority", "snapshot", "profile", "selector", "key", "digest"])
def test_same_revision(case):
    source = Replay()
    inputs = source.success["spec"]["spec"]["inputs"]
    if case == "authority":
        inputs["timeline_authority"]["parent_revision_id"] = "elsewhere"
    elif case == "snapshot":
        inputs["timeline_snapshot_ref"]["timeline_id"] = "elsewhere"
    elif case == "digest":
        inputs["timeline_snapshot_ref"]["revision_digest"] = digest(b"wrong")
    elif case == "profile":
        inputs["profile"]["width"] = 1280
    elif case == "selector":
        inputs["selector"] = "rendering.ffmpeg"
    else:
        def change(verb, data):
            if verb == "--wait":
                source.success["idempotency_key"] = source.running["idempotency_key"]
        source.mutate = change
    with pytest.raises(ValueError):
        q7.observe(source, PINS)
    assert source.after_cancel


@pytest.mark.parametrize("case", ["ack-only", "stop", "attempt", "completion", "retry", "receipt", "history",
                                  "restart", "custody", "scratch", "producer", "unknown", "stale-proof"])
def test_no_second_render_on_uncertainty(case):
    source = Replay()
    if case == "ack-only":
        source.cancelled = source.requested
    elif case == "stop":
        source.cancelled["result"]["cancel"]["stop_observed"] = False
    elif case == "attempt":
        source.cancelled["result"]["attempt_id"] = "B"
    elif case == "completion":
        source.cancelled["state"] = "succeeded"
    elif case == "retry":
        source.tail.insert(0, event(16, "claimed", attempt=2, fence=2))
    elif case == "receipt":
        source.tail[0] = event(17, "cancel_requested", attempt_id="A0", cancellation_acknowledged=True)
    elif case in ("history", "restart"):
        def change(verb, data):
            if verb == "cancel":
                if case == "history":
                    source.rows.pop()
                else:
                    source.pins["runtime_instance_id"] = "restarted"
        source.mutate = change
    else:
        source.clear = {"custody": {"custody_clear": None}, "scratch": {"scratch_empty": False},
                        "producer": {"producer_stopped": False}, "unknown": {"unaccounted_processes": [23]},
                        "stale-proof": {"terminal_event_id": "old"}}[case]
    with pytest.raises(ValueError):
        q7.observe(source, PINS, polls=2)
    assert source.after_cancel
    assert not any("--wait" in argv for argv in source.calls)


@pytest.mark.parametrize("case", ["task", "attempt", "completion", "duplicate", "registration",
                                  "absent", "size", "digest", "bytes", "empty"])
def test_fresh_output(case):
    source = Replay()
    if case == "task":
        source.mutate = lambda verb, data: data.update(kernel_task_id=TASKS[0]) if verb == "--wait" else None
    elif case == "attempt":
        source.video["attempt_id"] = "A0"
    elif case == "completion":
        source.completed[-1]["payload"]["result"] = {}
    elif case == "duplicate":
        source.completed.append(event(110, "completed", 1))
    elif case == "registration":
        source.outputs = lambda task_id: [source.video, source.video]
    elif case == "absent":
        source.outputs = lambda task_id: []
    elif case in ("size", "digest"):
        field = len(RAW) + 1 if case == "size" else digest(b"other")
        source.video[case] = field
        source.success["result"]["outputs"][0][case] = field
        source.completed[-1]["payload"]["result"]["outputs"][0][case] = field
        source.completed[-1]["payload"]["objects"][0][case] = field
    else:
        source.raw = b"X" * len(RAW) if case == "bytes" else b""
    with pytest.raises(ValueError):
        q7.observe(source, PINS)


def test_polls_only_before_valid_frame():
    source = Replay()
    frame = source.rows.pop()
    source.rows.append(event(14, "progress", phase="render"))

    def advance(verb, data):
        if verb == "show" and source.shows == 1:
            data.update(state="queued", version=1, attempt_id=None, lease_fence=None)
        if verb == "events" and not source.after_cancel and source.rows[-1]["sequence"] == 14:
            source.rows.append(frame)

    source.mutate = advance
    proof = q7.observe(source, PINS, polls=3)
    assert proof["cancelled"]["frame"]["current"] == 5
    assert proof["cancelled"]["stop_observed"] is True
    assert proof["cancelled"]["clearance"]["scratch_empty"] is True


def test_fresh_key_required_before_dispatch(monkeypatch):
    source = Replay()
    same = q7.uuid4()
    monkeypatch.setattr(q7, "uuid4", lambda: same)
    with pytest.raises(ValueError, match="reused command key"):
        q7.observe(source, PINS)
    assert not source.after_cancel


def test_owner_cancel_without_stop_is_not_proof():
    source = Replay()
    source.requested = deepcopy(source.cancelled)
    source.requested["result"]["cancel"]["stop_observed"] = False
    with pytest.raises(ValueError, match="stop_observed"):
        q7.observe(source, PINS)
    assert source.after_cancel
    assert not any("--wait" in argv for argv in source.calls)


def test_no_unsanitized_discovery_fields():
    source = Replay()
    source.pins["credential_file"] = "private-path"
    with pytest.raises(ValueError, match="unexpected context fields"):
        q7.observe(source, source.pins)
    assert not source.calls
