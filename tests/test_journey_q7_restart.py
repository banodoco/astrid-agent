"""Offline replay for Plan 124 Q7-B. No daemon, shell, render or network."""
import hashlib
import json
from copy import deepcopy

import pytest

from scripts import journey_q7_restart as restart


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def launch(n):
    return dict(pid=100 + n, process_start=f"tick-{n}", executor_id=f"host-{n}",
                runtime_session_id=f"session-{n}", runtime_instance_id=f"instance-{n}",
                runtime_epoch=n)


def context(scope, boot):
    return dict(scope=deepcopy(scope), launch=deepcopy(boot), tasks_read=True, other_owners=[],
                discovery=dict(active_realm="realm", realm_root="/isolated/realm",
                               runtime_instance_id=boot["runtime_instance_id"]),
                health=dict(status="ok", runtime_instance_id=boot["runtime_instance_id"],
                            runtime_epoch=boot["runtime_epoch"],
                            runtime_session_id=boot["runtime_session_id"]))


def event(seq, role, kind, **payload):
    return dict(sequence=seq, event_id=str(seq), cursor=str(seq), aggregate_type="task",
                aggregate_id=f"task-{role}", event_type=f"task.{kind}", payload=payload,
                occurred_at="2026-12-17T00:00:00Z")


def admitted(role, seq):
    spec = dict(spec=dict(inputs=dict(selector="rendering.remotion", output_name=f"{role}.mp4")),
                input_object_ids=["source"])
    return dict(task_id=f"task-{role}", run_id=f"run-{role}", project_id="project",
                idempotency_key=f"request-{role}", spec=spec, capability_digest=digest(b"render"),
                admission_event=str(seq), disposition=restart.DISPOSITIONS[role])


def task(job, state, epoch, ordinal=0):
    row = {k: deepcopy(v) for k, v in job.items() if k not in ("admission_event", "disposition")}
    row.update(state=state, capability_id="rendering.render", version=ordinal + 1,
               runtime_epoch=epoch, input_object_ids=["source"], attempt_id=None)
    if ordinal:
        row.update(attempt_id=f"{job['task_id']}-{ordinal}", lease_fence=ordinal)
    if state == "cancelled":
        row["result"] = dict(attempted=False, attempt_id=None, input_object_ids=["source"],
                             cancel=dict(requested=True, stop_observed=False))
    return row


class Replay:
    def __init__(self):
        scope = dict(installed=dict(restart.FROZEN), owner="journey", service="isolated.service",
                     store_id="device:inode", realm_id="realm", realm_root="/isolated/realm",
                     realm_created_at="2026-12-17T00:00:00Z", project_id="project",
                     exclusive_service=True, disposable_service=True, exclusive_store=True,
                     disposable_store=True, global_read_authorized=True, interruption_authorized=True)
        old, new = launch(7), launch(8)
        seqs = {"C": 11, "A": 21, "B": 31, "D": 110}
        jobs = {r: admitted(r, seq) for r, seq in seqs.items()}
        self.pre = dict(A=task(jobs["A"], "queued", 7), B=task(jobs["B"], "cancelled", 7),
                        C=task(jobs["C"], "running", 7, 1))
        self.final = dict(A=task(jobs["A"], "succeeded", 8, 1), B=task(jobs["B"], "cancelled", 8),
                          C=task(jobs["C"], "succeeded", 8, 2), D=task(jobs["D"], "succeeded", 8, 1))
        self.expected = deepcopy(dict(
            scope=scope, before=old, after=new, intent=jobs, running_attempt="task-C-1",
            cancel_key="cancel-B", cancel_receipt=dict(receipt_id="txn", command_kind="task.cancel",
                idempotency_key="cancel-B", project_id="project", event_ids=["41"], result=self.pre["B"])))
        self.contexts = [context(scope, boot) for boot in (old, old, new, new, new, new)]
        producer = dict(owner="journey", task_id="task-C", attempt_id="task-C-1", pid=99,
                        process_start="child-start", running=True, scratch="/private/work")
        self.held = dict(scope=scope, launch=old, unaccounted_processes=[], producers=[producer],
                         active_attempts=["task-C-1"], scratch=[dict(attempt_id="task-C-1", path="/private/work")])
        self.clear = dict(scope=scope, launch=new, unaccounted_processes=[], producers=[],
                          active_attempts=[], scratch=[], stopped=[dict(producer, running=False)],
                          cleared_attempts=["task-C-1", "task-A-1", "task-C-2", "task-D-1"])
        self.audit = dict(scope=scope, stops=[dict(target=deepcopy(old), signal="SIGKILL",
                          exit_signal="SIGKILL", authorized_by="journey", graceful=False)],
                          starts=[new], unaccounted_processes=[])
        self.registrations = {"B": []}
        self.raw = {}
        for role in "ACD":
            row = self.final[role]
            data = f"synthetic video {role}".encode()
            self.raw[digest(data)] = data
            video = dict(output_port="video", digest=digest(data), size=len(data), kind="object")
            row["result"] = dict(outputs=[dict(video)])
            provenance = dict(task_id=row["task_id"], attempt_id=row["attempt_id"], executor_id="host-8",
                              runtime_epoch=8, fence=row["lease_fence"])
            self.registrations[role] = [dict(video, object_id=digest(data), association_id=f"assoc-{role}",
                task_id=row["task_id"], attempt_id=row["attempt_id"], project_id="project",
                run_id=row["run_id"], provenance=provenance)]
        self.rows = [event(seq, r, "admitted", capability="rendering.render") for r, seq in seqs.items()]
        self.rows += [
            event(14, "C", "claimed", attempt=1, executor_id="host-7", fence=1, resource_keys=[]),
            event(41, "B", "cancelled", result=deepcopy(self.pre["B"]["result"])),
            event(47, "C", "runtime_recovered", previous_boot_id="session-7", boot_id="session-8",
                  previous_runtime_epoch=7, runtime_epoch=8, attempt=1, attempt_id="task-C-1",
                  stale_fence=1, recovery="requeued", recovery_disposition="runtime_owned_attempt_reconciled"),
        ]
        for role, start, end in (("C", 48, 49), ("A", 51, 100), ("D", 120, 125)):
            ordinal = self.final[role]["version"] - 1
            result = deepcopy(self.final[role]["result"])
            self.rows.extend([
                event(start, role, "claimed", attempt=ordinal, executor_id="host-8", fence=ordinal,
                      resource_keys=[]),
                event(end, role, "completed", result=result, objects=deepcopy(result["outputs"])),
            ])
        self.rows.sort(key=lambda e: e["sequence"])
        self.page = dict(items=self.rows, next_cursor=None)
        self.after = False
        self.reads = 0
        self.change = lambda: None

    def context(self):
        return self.contexts.pop(0)

    def get_task(self, task_id):
        return (self.final if self.after else self.pre)[task_id[-1]]

    def interruption(self):
        self.after = True
        return self.audit

    def custody(self):
        return self.clear if self.after else self.held

    def list_events(self, *, limit):
        assert limit == 200 and self.after
        self.reads += 1
        if self.reads == 2:
            self.change()  # Mutate the very same container, including nested payloads.
        return self.page

    def outputs(self, task_id):
        return dict(items=self.registrations[task_id[-1]], next_cursor=None)

    def object_bytes(self, object_id):
        return self.raw[object_id]

    def at(self, number):
        return next(row for row in self.rows if row["sequence"] == number)

    def check(self):
        return restart.observe(self, self.expected)


def test_recovery_and_distinct_success():
    replay = Replay()
    proof = replay.check()
    assert replay.reads == 2 and not replay.contexts
    assert proof["recovery_sequence"] == 47
    assert proof["boots"] == ["session-7", "session-8"]
    assert proof["tasks"]["C"]["attempt_id"] == "task-C-2"
    assert proof["tasks"]["B"]["attempt_id"] is None
    video = proof["videos"]["D"]
    assert video["association_id"] == "assoc-D"
    assert video["digest"] == digest(b"synthetic video D")
    assert video["size"] == len(b"synthetic video D")
    assert "/private" not in json.dumps(proof)


def test_full_page_numeric_order():
    replay = Replay()
    # Keep exactly 200 events, including 99 -> 100 and gaps in global sequence.
    extra = 200 - len(replay.rows)
    for row in replay.rows:
        if row["sequence"] >= 100:
            n = row["sequence"] + extra
            row.update(sequence=n, event_id=str(n), cursor=str(n))
    replay.expected["intent"]["D"]["admission_event"] = str(110 + extra)
    replay.rows.extend(event(n, "A", "progress", current=n) for n in range(99, 99 + extra))
    replay.rows.sort(key=lambda e: e["sequence"])
    assert replay.check()["event_count"] == 200


@pytest.mark.parametrize("field", [
    "exclusive_service", "exclusive_store", "disposable_service", "disposable_store",
    "global_read_authorized", "interruption_authorized",
])
def test_denied_scope_never_reads_global_history(field):
    replay = Replay()
    replay.expected["scope"][field] = False
    with pytest.raises(ValueError):
        replay.check()
    assert replay.reads == 0 and not replay.after


def refused(mutate):
    replay = Replay()
    mutate(replay)
    with pytest.raises(ValueError):
        replay.check()


def test_service_and_realm_binding():
    for key in ("service", "owner", "store_id", "realm_id", "realm_root", "realm_created_at"):
        refused(lambda r: r.contexts[2]["scope"].update({key: "other"}))
    refused(lambda r: r.expected["scope"]["installed"].update(runtime="moved"))
    refused(lambda r: r.contexts[1]["discovery"].update(active_realm="other"))
    refused(lambda r: r.contexts[3].update(tasks_read=False))
    refused(lambda r: r.contexts[-1].update(other_owners=["another"]))
    refused(lambda r: r.contexts[-1]["health"].update(status="degraded"))


def test_distinct_daemon_boot():
    for key in ("runtime_epoch", "runtime_session_id", "runtime_instance_id", "process_start"):
        refused(lambda r: r.expected["after"].update({key: r.expected["before"][key]}))
    refused(lambda r: r.contexts[3]["health"].update(runtime_epoch=7))


def test_controlled_interruption():
    refused(lambda r: r.audit["stops"][0].update(graceful=True, signal="SIGTERM"))
    refused(lambda r: r.audit["stops"][0].update(exit_signal=None))
    refused(lambda r: r.audit["stops"][0]["target"].update(pid=10))
    refused(lambda r: r.audit["stops"][0].update(authorized_by="other"))
    refused(lambda r: r.audit["stops"].append(dict(target="foreign")))


def test_retained_intent():
    refused(lambda r: r.expected["intent"].pop("B"))
    refused(lambda r: r.expected["intent"]["A"].update(disposition="cancel"))
    refused(lambda r: r.expected["intent"]["B"].update(disposition="keep"))
    refused(lambda r: r.expected["intent"]["C"].update(run_id="run-A"))
    refused(lambda r: r.expected["intent"]["D"].update(idempotency_key="request-A"))
    refused(lambda r: r.pre["A"].update(attempt_id="prior"))
    refused(lambda r: r.final["A"].update(idempotency_key="changed"))
    refused(lambda r: r.final["B"]["spec"]["spec"]["inputs"].update(output_name="other"))
    refused(lambda r: r.final["C"].update(run_id="unrelated"))


def test_explicit_pre_start_cancel():
    refused(lambda r: r.pre["B"].update(state="queued"))
    refused(lambda r: r.expected["cancel_receipt"].update(event_ids=["42"]))
    refused(lambda r: r.expected["cancel_receipt"].update(idempotency_key="other"))
    refused(lambda r: r.final["B"]["result"].update(attempted=True))
    refused(lambda r: r.final["B"].update(lease_fence=1))
    refused(lambda r: r.registrations["B"].append({"output_port": "video"}))


def test_no_b_claim_even_if_cancelled():
    def inject(r):
        r.rows.append(event(32, "B", "claimed", attempt=1, executor_id="host-7", fence=1))
        r.rows.sort(key=lambda e: e["sequence"])
    refused(inject)


def test_one_authorized_a_claim():
    def duplicate(r):
        r.rows.append(event(52, "A", "claimed", attempt=1, executor_id="host-8", fence=1))
        r.rows.sort(key=lambda e: e["sequence"])
    refused(duplicate)
    for key, value in (("attempt", 2), ("fence", True), ("executor_id", "other"), ("run_id", "run-B")):
        refused(lambda r: r.at(51)["payload"].update({key: value}))
    refused(lambda r: r.at(51)["payload"].update(authorized=False))
    refused(lambda r: r.final["A"].update(version=3))
    refused(lambda r: r.final["A"].update(runtime_epoch=7))


def test_last_read_claim_race():
    def early(r):
        r.at(51).update(sequence=45, cursor="45", event_id="45")
        r.rows.sort(key=lambda e: e["sequence"])
    refused(early)


def test_recovery_bridge():
    refused(lambda r: r.pre["C"].update(state="queued"))
    refused(lambda r: r.rows.remove(r.at(47)))
    for field in ("previous_boot_id", "boot_id", "attempt_id", "recovery", "recovery_disposition",
                  "previous_runtime_epoch", "runtime_epoch", "stale_fence", "attempt"):
        refused(lambda r: r.at(47)["payload"].update({field: None}))
    refused(lambda r: r.at(48)["payload"].update(attempt=1))
    refused(lambda r: r.final["C"].update(attempt_id="task-C-1"))


def test_complete_raw_global_history():
    refused(lambda r: r.page.pop("next_cursor"))
    refused(lambda r: r.page.update(next_cursor="more"))
    refused(lambda r: r.rows.extend([r.rows[-1]] * 201))
    refused(lambda r: r.rows.remove(r.at(21)))
    refused(lambda r: r.rows.remove(r.at(100)))
    refused(lambda r: r.at(51).update(sequence="51"))
    refused(lambda r: r.at(51).update(aggregate_id="other"))
    refused(lambda r: r.at(51).pop("payload"))
    refused(lambda r: r.at(51).update(sequence=49, event_id="49", cursor="49"))
    refused(lambda r: r.at(51).update(event_type="task.retried"))


@pytest.mark.parametrize("change", ["late_claim", "same_length", "typed_coercion", "cursor"])
def test_second_raw_read(change):
    replay = Replay()
    replay.change = {
        "late_claim": lambda: replay.rows.append(event(130, "B", "claimed", attempt=1)),
        "same_length": lambda: replay.at(51)["payload"].update(executor_id="host-X"),
        "typed_coercion": lambda: replay.at(51)["payload"].update(attempt=True),
        "cursor": lambda: replay.page.update(next_cursor="continued"),
    }[change]
    with pytest.raises(ValueError, match="unstable history"):
        replay.check()
    assert replay.reads == 2


def test_bracketed_final_task_version():
    replay = Replay()
    original = replay.get_task

    def drift(task_id):
        row = original(task_id)
        if replay.reads and task_id == "task-B":
            row["version"] = 2
        return row

    replay.get_task = drift
    with pytest.raises(ValueError):
        replay.check()
    assert replay.reads == 1


def test_scratch_and_custody():
    refused(lambda r: r.held.update(scratch=[]))
    refused(lambda r: r.held["producers"][0].update(owner="foreign"))
    refused(lambda r: r.clear.update(stopped=[]))
    refused(lambda r: r.clear["stopped"][0].update(running=True))
    refused(lambda r: r.clear.update(scratch=["leftover"]))
    refused(lambda r: r.clear.update(unaccounted_processes=[99]))
    refused(lambda r: r.clear.update(active_attempts=["task-C-1"]))
    refused(lambda r: r.clear["cleared_attempts"].pop())


def test_fresh_subsequent_work():
    def concurrent(r):
        r.at(110).update(sequence=90, cursor="90", event_id="90")
        r.expected["intent"]["D"]["admission_event"] = "90"
        r.rows.sort(key=lambda e: e["sequence"])
    refused(concurrent)
    refused(lambda r: r.final["D"].update(attempt_id="task-A-1"))
    refused(lambda r: r.final["D"].update(state="failed"))
    refused(lambda r: r.registrations["D"][0].update(association_id="assoc-A"))
    refused(lambda r: r.registrations["D"][0]["provenance"].update(fence=2))


def test_verified_output_identity_size_digest():
    def replayed_video(r):
        old = r.registrations["A"][0]["digest"]
        r.registrations["D"][0].update(digest=old, object_id=old)
        r.final["D"]["result"]["outputs"][0].update(digest=old)
        r.at(125)["payload"]["objects"][0].update(digest=old)
        r.at(125)["payload"]["result"]["outputs"][0].update(digest=old)
    refused(replayed_video)
    refused(lambda r: r.registrations["D"].clear())
    refused(lambda r: r.registrations["D"][0].update(task_id="task-A"))
    refused(lambda r: r.registrations["D"][0].update(size=1))
    refused(lambda r: r.registrations["D"][0].update(digest=digest(b"wrong")))
    refused(lambda r: r.raw.update({digest(b"synthetic video D"): b"synthetic video X"}))
