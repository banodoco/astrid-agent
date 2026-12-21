"""Plan 32/133 · Bug #4: only a call past the host's paid boundary can be uncertain.

``run_per_call`` records the one possible paid call inside ``before_paid_call``, the host's
boundary between the driver's own preflight and its provider call. ``cancelled`` stays a
read-only stop flag, so a refusal before that boundary is the driver's own error, never an
uncertain submission, and only a failure after it is recovered or reported as uncertain.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution import machine_run
from astrid.core.execution.host_errors import HostError
from astrid.core.execution.machine_attempts import (
    SQLiteMachineAttemptJournal,
    SubmissionUncertain,
    _mark_paid_transport,
    paid_submission_pending,
)
from astrid.core.execution.machine_run import (
    MachineAttempt,
    MachineJob,
    MachineRunError,
    run_on_machine,
)
from astrid.core.extensions import registry as reg
from astrid.core.extensions.registry import ExtensionRegistry
from astrid.packs.generation.extensions.points.machine_protocol import MAX_LIFETIME_S
from tests.core.generation.test_placement_refused import OfflineApprover

PAID = "lifecycle: per_call\npaid: true\n"


class _Owner:
    """The admitted provider owner, with the host's exact ``get`` and ``close`` calls."""

    def get(self, *, kind, engine, preferences, job):
        return self

    def close(self):
        ...


class _SteerableCall:
    """One paid per-call driver whose every step this test can steer."""

    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.plan: dict[str, object] = {"refuse": None, "fail_after": None, "call_id": "call-1"}
        self.job: MachineJob | None = None

    def validate_policy(self, policy):
        policy["kind"]  # The host's preflight runs before any boundary or transport.

    def binding(self, *, pack_roots, holds, credentials, environ):
        return _Owner()

    def for_host(self, adapter):
        return self

    def submit(self, job, *, cancelled, before_paid_call=None):
        self.job = job
        self.events.append(("read", cancelled()))
        if self.plan["refuse"] is not None:
            raise self.plan["refuse"]
        if callable(before_paid_call):
            # The host's one boundary, crossed immediately before transport.
            before_paid_call()
        self.events.append(("transport", job.attempt.idempotency_key))
        if self.plan["fail_after"] is not None:
            raise self.plan["fail_after"]
        return self.plan["call_id"]

    def recover(self, attempt):
        self.events.append(("recover", attempt.idempotency_key))
        return self.plan["call_id"]

    def describe(self, call_id):
        self.events.append(("describe", call_id))
        return {"id": call_id}

    def poll(self, call_id):
        self.events.append(("poll", call_id))
        return {"id": call_id, "state": "exited", "exit_code": 0}

    def cancel(self, call_id):
        self.events.append(("cancel", call_id))
        return True

    def fetch(self, call_id, destination):
        from astrid.core.foundation.hash import sha256_file

        self.events.append(("fetch", call_id))
        media = destination / "clip.mp4"
        media.write_bytes(b"offline")
        manifest = destination / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 2, "kind": "vibecomfy.run", "created": "now", "inputs": {}, "warnings": [],
            "task_id": self.job.task_id, "attempt_id": self.job.attempt_id, "fence": self.job.attempt.fence,
            "outputs": [{"path": media.name, "content_hash": "sha256:" + sha256_file(media), "bytes": 7}],
        }))
        return {"manifest_sha256": sha256_file(manifest), "files": {p.name: str(p) for p in (media, manifest)},
                "process_id": 7913, "returncode": 0}


def _admitted_request(job: MachineJob) -> str:
    """The host's own admitted-request digest (Plan 32 R18-5), rebuilt from the same evidence."""
    return MachineJob.worker_digest({
        "entry": job.entry, "mode": job.mode, "align": job.align, "policy": job.policy,
        "requirements": job.requirements, "files": job.input_identity, "code_approvals": job.code_approvals,
        "execution": {k: v for k, v in job.inputs.items() if k not in job.files},
    })


def _marked_transports(custody) -> list[str]:
    """The attempts the host journal records as possibly crossing the paid boundary."""
    path = custody.approver.directory / "attempts.sqlite3"
    if not path.is_file():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        try:
            return [row[0] for row in db.execute("SELECT identity FROM paid_transport")]
        except sqlite3.OperationalError:  # The boundary was never crossed.
            return []


@pytest.fixture
def custody(tmp_path, monkeypatch):
    """One paid per-call machine, resolved through the real protocol adapter."""
    folder = tmp_path / "cloud_tools" / "extensions" / machine_run.POINT
    folder.mkdir(parents=True)
    pack = Path(__file__).resolve().parents[3] / "astrid/packs/generation"
    records = [SimpleNamespace(id="generation", pack_dir=pack),
               SimpleNamespace(id="cloud_tools", pack_dir=folder.parents[1])]
    monkeypatch.setattr(reg, "disabled_ids", lambda: frozenset())
    provider = _SteerableCall()
    attribute = f"fixture_{id(provider)}"
    monkeypatch.setattr(sys.modules[__name__], attribute, provider, raising=False)
    (folder / "burst.yaml").write_text(
        f"api: 2\nsummary: Run one call\nexample: test\neffects: edit\n"
        f"entry: {__name__}:{attribute}\n{PAID}\n", encoding="utf-8")
    entry = machine_run.resolve_machine("burst", ExtensionRegistry(
        roots=(), sdk_root=tmp_path / "no-sdk", discover=lambda **kwargs: records).load())

    approver = OfflineApprover(tmp_path, monkeypatch)
    reference = approver.issue()
    scratch = tmp_path / "attempt"
    scratch.mkdir()
    output = scratch / "outputs"
    output.mkdir()
    policy = {"kind": "burst", "engine": "comfyui", "lifecycle": "per_call", "paid": True,
              "machine_ref": entry.contribution.ref, "pack_digest": "1" * 64, "approval_ref": reference}
    job = MachineJob(entry="cpu-image", mode="t2i", policy=policy, inputs={}, invocation_id="t:a:1",
                     task_id="t", attempt_id="a", scratch=scratch,
                     progress_path=scratch / ".astrid-progress.json", input_identity={}, requirements={})
    # The approval record names the admitted account, project and provider binding; the
    # request digest is the host's own expression over the job it admitted.
    attempt = MachineAttempt("account", "project", "a" * 64, "t", "a", _admitted_request(job), 1)
    job = replace(job, attempt=attempt)
    owner = entry.binding(pack_roots=(), holds=None, credentials=lambda name: None, environ={})

    def machine():
        return entry.for_host(owner, attempt=attempt)

    def run(*, policy=job.policy, reference=reference, cancelled=lambda: False, submit=True, **kwargs):
        from astrid.core.execution.machine_host import _PaidCallJournal

        journal = _PaidCallJournal(attempt, approval_ref=reference,
                                   excluded_roots=(scratch, folder.parents[1]))
        if not submit:
            return machine().submit(replace(job, policy=policy), cancelled=cancelled)
        return run_on_machine(machine(), replace(job, policy=policy), destination=output,
                              cancelled=cancelled, journal=journal, poll_seconds=0.01,
                              sleep=lambda seconds: None, **kwargs)

    return SimpleNamespace(entry=entry, provider=provider, events=provider.events, plan=provider.plan,
                           job=job, attempt=attempt, output=output, reference=reference,
                           approver=approver, machine=machine, run=run)


def test_a_paid_refusal_before_the_boundary_is_the_drivers_own_error(custody):
    c = custody
    refusal = MachineRunError("provider refused the call before transport")
    c.plan["refuse"] = refusal
    with pytest.raises(MachineRunError) as raised:
        c.run()
    assert raised.value is refusal
    assert not isinstance(raised.value, SubmissionUncertain)
    # The driver read the stop flag and refused: no transport, no recovery, nothing recorded.
    assert c.events == [("read", False)]
    assert paid_submission_pending(c.reference) is False
    assert _marked_transports(c) == []


def test_a_paid_failure_after_the_boundary_is_an_outstanding_call(custody):
    c = custody
    c.plan["fail_after"] = RuntimeError("connection reset after the provider accepted the call")
    c.plan["call_id"] = None
    with pytest.raises(SubmissionUncertain, match="lost acknowledgement and no authenticated recovery"):
        c.run()
    assert [event[0] for event in c.events] == ["read", "transport", "recover"]
    # The failed call was already past the host's boundary, so it stays an outstanding paid call.
    assert paid_submission_pending(c.reference) is True
    assert _marked_transports(c) == [c.attempt.idempotency_key]


def test_a_paid_call_that_settles_publishes_once(custody):
    c = custody
    result = c.run()
    assert [event[0] for event in c.events] == ["read", "transport", "poll", "fetch"]
    assert set(result["files"]) == {"clip.mp4", "manifest.json"}
    assert result["returncode"] == 0
    assert (c.output / "clip.mp4").read_bytes() == b"offline"
    # The boundary recorded exactly one possible paid call, and its durable ID settled it.
    assert _marked_transports(c) == [c.attempt.idempotency_key]
    assert paid_submission_pending(c.reference) is False


def test_a_cancellation_read_never_marks_a_paid_transport(custody):
    c = custody
    reads = []

    def cancelled():
        reads.append(len(_marked_transports(c)))
        return False

    c.run(cancelled=cancelled)
    # The adapter's own pre-check and the driver's read both run before the boundary.
    assert reads[:2] == [0, 0]
    # Only the boundary itself records the possible paid call, and only once.
    assert reads[2:] and set(reads[2:]) == {1}
    assert len([event for event in c.events if event[0] == "transport"]) == 1


def test_a_boundary_refusal_before_transport_is_not_a_provider_call(custody):
    c = custody
    # The approval stays readable, but the request is no longer the one the host admitted.
    with pytest.raises(HostError, match="differs from the approved"):
        c.run(policy={**c.job.policy, "engine": "other-engine"})
    assert c.events == [("read", False)]
    assert paid_submission_pending(c.reference) is False
    assert _marked_transports(c) == []


def test_a_paid_submission_requires_the_hosts_boundary(custody):
    with pytest.raises(MachineRunError, match="before_paid_call"):
        custody.run(submit=False)
    assert custody.events == []


def test_a_paid_policy_must_declare_an_usable_lifetime(custody):
    c = custody
    for unusable in (True, 0, -1, float("nan"), float("inf"), "600"):
        with pytest.raises(MachineRunError, match=MAX_LIFETIME_S):
            c.run(policy={**c.job.policy, MAX_LIFETIME_S: unusable})
    assert c.events == []
    # An omitted bound takes the machine default, and a declared one is accepted unchanged.
    assert c.machine().validate_policy(c.job.policy) is None
    assert c.machine().validate_policy({**c.job.policy, MAX_LIFETIME_S: 30.0}) is None


def test_marking_a_paid_transport_is_idempotent_per_attempt(custody):
    c = custody
    journal = SQLiteMachineAttemptJournal(c.attempt, excluded_roots=(c.output.parent,))
    assert journal.reserve_submit(c.attempt)
    _mark_paid_transport(journal, c.attempt)
    _mark_paid_transport(journal, c.attempt)
    with journal._transaction(c.attempt) as db:
        assert db.execute("SELECT count(*) FROM paid_transport").fetchone()[0] == 1
