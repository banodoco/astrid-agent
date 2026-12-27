"""Plan 54 SP-5: fail closed and reconcile — never a second job.

Every case here drives the real production chain for a per-call machine:
``run_on_machine`` → ``run_per_call`` → ``SQLiteMachineAttemptJournal``. The machine
contribution is the repo's own steerable per-call double (the same shape
``tests/core/execution/test_per_call_custody.py`` uses), so the transport, the journal
reservation, the run's reconciliation and the publication are all the production code.

The owner's ruling of 22 Dec 2026 (BLOCKING item 2) is the contract under test: an
automatic fallback may proceed ONLY with positive evidence nothing was queued;
otherwise the existing submission is reconciled — never blindly retried. Plan 54 SP-42
recon found no automatic resubmit anywhere yet, so these tests pin the fail-closed
behaviour that must stay true: one transport per attempt, one task, one publication.
"""

from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution import machine_run
from astrid.core.execution.generic_host import GenericPackHost
from astrid.core.execution.host_errors import HostError
from astrid.core.execution.machine_attempts import (
    SQLiteMachineAttemptJournal,
    SubmissionUncertain,
)
from astrid.core.execution.machine_run import MachineAttempt, MachineJob, MachineRunError, run_on_machine
from astrid.core.extensions import registry as reg
from astrid.core.extensions.registry import ExtensionRegistry
from tests.core.generation.test_placement_refused import OfflineApprover

#: The per-call machine this file steers. Not paid: no approval is needed to reach the
#: transport boundary the fail-closed cases turn on.
PER_CALL = "lifecycle: per_call\npaid: false\n"


class _Owner:
    """The admitted provider owner: the host's exact ``get``/``close`` calls."""

    def get(self, *, kind, engine, preferences, job):
        return self

    def close(self):
        ...


class _SteerableCall:
    """One per-call driver whose every step this test can steer.

    ``events`` is the ground truth for "never a second job": one ``("transport", key)``
    entry per provider entry, nothing more.
    """

    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.job: MachineJob | None = None
        self.calls: list[str] = []
        self.plan: dict[str, object] = {
            "call_id": "call-1",
            "refuse": None,          # raised before the transport boundary
            "submit_error": None,    # raised after the transport boundary (lost acknowledgement)
            "recover_error": None,   # raised by the authenticated recovery lookup
            "poll_error": None,      # raised by one status read (engine restarted)
            "cancel_error": None,    # raised by the stop request (executor not answering)
            "manifest": "ok",        # ok | absent | corrupt | refenced
        }

    # -- the generated driver's own preflight
    def validate_policy(self, policy):
        policy["kind"]

    def binding(self, *, pack_roots, holds, credentials, environ):
        return _Owner()

    def for_host(self, adapter):
        return self

    # -- one call
    def submit(self, job, *, cancelled, before_paid_call=None):
        self.job = job
        self.events.append(("read", cancelled()))
        if self.plan["refuse"] is not None:
            raise self.plan["refuse"]
        if callable(before_paid_call):
            before_paid_call()
        self.events.append(("transport", job.attempt.idempotency_key))
        self.calls.append(str(self.plan["call_id"]))
        if self.plan["submit_error"] is not None:
            raise self.plan["submit_error"]
        return self.plan["call_id"]

    def recover(self, attempt):
        self.events.append(("recover", attempt.idempotency_key))
        if self.plan["recover_error"] is not None:
            raise self.plan["recover_error"]
        return self.plan["call_id"]

    def describe(self, call_id):
        return {"id": call_id}

    def poll(self, call_id):
        self.events.append(("poll", call_id))
        if self.plan["poll_error"] is not None:
            raise self.plan["poll_error"]
        return {"id": call_id, "state": "exited", "exit_code": 0}

    def cancel(self, call_id):
        self.events.append(("cancel", call_id))
        if self.plan["cancel_error"] is not None:
            raise self.plan["cancel_error"]
        return True

    def fetch(self, call_id, destination):
        from astrid.core.foundation.hash import sha256_file

        self.events.append(("fetch", call_id))
        media = destination / "clip.mp4"
        media.write_bytes(b"offline")
        mode = str(self.plan["manifest"])
        if mode == "absent":
            # No attestation at all: the bytes cannot be tied to the admitted call.
            return {"manifest_sha256": "0" * 64, "files": {media.name: str(media)},
                    "process_id": 7913, "returncode": 0}
        manifest = destination / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 2, "kind": "vibecomfy.run", "created": "now", "inputs": {}, "warnings": [],
            "task_id": self.job.task_id, "attempt_id": self.job.attempt_id,
            "fence": 2 if mode == "refenced" else self.job.attempt.fence,
            "outputs": [{"path": media.name, "content_hash": "sha256:" + sha256_file(media), "bytes": 7}],
        }))
        digest = sha256_file(manifest)
        if mode == "corrupt":
            digest = "f" * 64
        return {"manifest_sha256": digest, "files": {p.name: str(p) for p in (media, manifest)},
                "process_id": 7913, "returncode": 0}


def _admitted_request(job: MachineJob) -> str:
    """The host's own admitted-request digest, rebuilt from the same evidence."""
    return MachineJob.worker_digest({
        "entry": job.entry, "mode": job.mode, "align": job.align, "policy": job.policy,
        "requirements": job.requirements, "files": job.input_identity, "code_approvals": job.code_approvals,
        "execution": {k: v for k, v in job.inputs.items() if k not in job.files},
    })


@pytest.fixture
def chain(tmp_path, monkeypatch):
    """One per-call machine on the real journal, with the provider's every step steerable."""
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
        f"entry: {__name__}:{attribute}\n{PER_CALL}\n", encoding="utf-8")
    entry = machine_run.resolve_machine("burst", ExtensionRegistry(
        roots=(), sdk_root=tmp_path / "no-sdk", discover=lambda **kwargs: records).load())

    # The host-state directory must exist off the pack and attempt roots.
    approver = OfflineApprover(tmp_path, monkeypatch)
    scratch = tmp_path / "attempt"
    scratch.mkdir()
    output = scratch / "outputs"
    output.mkdir()
    policy = {"kind": "burst", "engine": "comfyui", "lifecycle": "per_call", "paid": False,
              "machine_ref": entry.contribution.ref, "pack_digest": "1" * 64}
    job = MachineJob(entry="cpu-image", mode="t2i", policy=policy, inputs={}, invocation_id="t:a:1",
                     task_id="t", attempt_id="a", scratch=scratch,
                     progress_path=scratch / ".astrid-progress.json", input_identity={}, requirements={})
    attempt = MachineAttempt("account", "project", "a" * 64, "t", "a", _admitted_request(job), 1)
    job = replace(job, attempt=attempt)
    owner = entry.binding(pack_roots=(), holds=None, credentials=lambda name: None, environ={})

    def journal():
        return SQLiteMachineAttemptJournal(attempt, excluded_roots=(scratch,))

    def run(*, cancelled=lambda: False, **kwargs):
        return run_on_machine(entry.for_host(owner, attempt=attempt), job, destination=output,
                              cancelled=cancelled, journal=journal(), poll_seconds=0.01,
                              sleep=lambda seconds: None, **kwargs)

    return SimpleNamespace(entry=entry, provider=provider, events=provider.events, plan=provider.plan,
                           job=job, attempt=attempt, output=output, approver=approver, run=run)


def _transports(chain) -> list[str]:
    return [key for event, key in chain.events if event == "transport"]


# ---------------------------------------------------------------------------
# (a)/(g) the admission acknowledgement is lost; the outcome is unknown
# ---------------------------------------------------------------------------


def test_a_lost_admission_acknowledgement_reconciles_the_one_admitted_call(chain):
    """The provider was entered once; recovery names the same call and publishes once."""
    chain.plan["submit_error"] = RuntimeError("connection reset after the call was accepted")
    fetched = chain.run()

    assert _transports(chain) == [chain.attempt.idempotency_key]
    assert [event for event, _ in chain.events].count("recover") == 1
    assert [event for event, _ in chain.events].count("fetch") == 1
    assert (chain.output / "clip.mp4").read_bytes() == b"offline"
    assert sorted(fetched["files"]) == ["clip.mp4", "manifest.json"]


def test_an_unknown_submission_outcome_is_reported_unknown_and_never_a_second_job(chain):
    """No authenticated recovery: report uncertainty. A retry reconciles, never resubmits."""
    chain.plan["submit_error"] = RuntimeError("connection reset after the call was accepted")
    chain.plan["recover_error"] = RuntimeError("provider lookup unavailable")

    with pytest.raises(SubmissionUncertain) as refusal:
        chain.run()
    assert "Do not resubmit" in str(refusal.value)

    # A second attempt at the same admitted job may not enter the provider again.
    with pytest.raises(SubmissionUncertain):
        chain.run()
    assert _transports(chain) == [chain.attempt.idempotency_key]
    assert not (chain.output / "manifest.json").exists()
    assert not any(event == "fetch" for event, _ in chain.events)


# ---------------------------------------------------------------------------
# (b)/(c) the fence expired / the engine restarted: reconcile exactly one task
# ---------------------------------------------------------------------------


def test_a_job_that_finished_under_an_expired_caller_fence_reconciles_exactly_one_task(chain):
    """The recorded publication is reconciled; the job is never started a second time."""
    first = chain.run()
    assert _transports(chain) == [chain.attempt.idempotency_key]
    assert (chain.output / "manifest.json").is_file()

    # The caller's fence has expired: a fresh host re-enters the same admitted attempt.
    second = chain.run()

    assert _transports(chain) == [chain.attempt.idempotency_key]
    assert [event for event, _ in chain.events].count("transport") == 1
    assert [event for event, _ in chain.events].count("fetch") == 1
    assert first["manifest_sha256"] == second["manifest_sha256"]
    assert sorted(second["files"]) == ["clip.mp4", "manifest.json"]


def test_a_restarted_engine_is_reconciled_by_the_recorded_call_id_and_never_resubmitted(chain):
    """The journal's call ID survives the restart; the same one call is polled and published."""
    chain.plan["poll_error"] = MachineRunError("engine restarted during the call")
    with pytest.raises(MachineRunError):
        chain.run()
    assert len(_transports(chain)) == 1

    chain.plan["poll_error"] = None
    fetched = chain.run()

    assert len(_transports(chain)) == 1
    assert chain.provider.calls == ["call-1"]
    assert sorted(fetched["files"]) == ["clip.mp4", "manifest.json"]


# ---------------------------------------------------------------------------
# (e) the executor is not answering: no restart until the stop is proven
# ---------------------------------------------------------------------------


def test_an_executor_that_never_answers_is_never_restarted_without_a_proven_stop(chain):
    """A cancellation whose stop cannot be confirmed stays uncertain and is never resubmitted."""
    cancelled = [False]
    chain.plan["cancel_error"] = RuntimeError("executor is not answering")

    def stop():
        return cancelled[0]

    result: list[BaseException] = []

    def note():
        cancelled[0] = True

    # Cancel as soon as the call is in flight.
    original_poll = chain.provider.poll

    def poll(call_id):
        note()
        return original_poll(call_id)

    chain.provider.poll = poll
    try:
        chain.run(cancelled=stop)
    except BaseException as exc:  # noqa: BLE001 - the refusal is the point
        result.append(exc)
    assert result and "not answering" in str(result[0])
    assert len(_transports(chain)) == 1

    # A second caller sees the unconfirmed stop: it refuses, and never enters the provider.
    with pytest.raises(MachineRunError, match="cancellation"):
        chain.run(cancelled=lambda: True)
    assert len(_transports(chain)) == 1
    assert not (chain.output / "manifest.json").exists()


# ---------------------------------------------------------------------------
# (f) the attestation is absent or corrupt
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["absent", "corrupt"])
def test_an_absent_or_corrupt_attestation_fails_closed_and_publishes_nothing(chain, mode):
    """Without a verified manifest the destination is never installed and nothing is reserved."""
    chain.plan["manifest"] = mode
    with pytest.raises(MachineRunError, match="manifest"):
        chain.run()

    assert not (chain.output / "manifest.json").exists()
    assert not (chain.output / "clip.mp4").exists()
    assert list(chain.output.iterdir()) == []


# ---------------------------------------------------------------------------
# (d) a new requirement: a result that does not match the admitted call
# ---------------------------------------------------------------------------


def test_a_result_that_names_a_new_requirement_is_refused(chain):
    """A result fenced to another requirement is refused; nothing is published."""
    chain.plan["manifest"] = "refenced"
    with pytest.raises(MachineRunError, match="fenced"):
        chain.run()

    assert list(chain.output.iterdir()) == []


# ---------------------------------------------------------------------------
# (h) a running warm job is cancelled through the host's own cancel_task
# ---------------------------------------------------------------------------


class _Runtime:
    """The canonical Runtime client, recording every cancellation it was asked to make."""

    def __init__(self):
        self.calls: list[tuple] = []

    def cancel(self, task_id, **body):
        self.calls.append((task_id, body))
        return {"task": {"id": task_id, "status": "cancel_requested"}}


def test_a_running_warm_job_is_cancelled_through_the_hosts_cancel_task(tmp_path):
    """The host propagates the exact attempt fence for a running warm job."""
    runtime = _Runtime()
    host = GenericPackHost(pack_roots=[tmp_path], client=runtime)

    assert host.cancel_task("warm-task") == {"task": {"id": "warm-task", "status": "cancel_requested"}}
    assert runtime.calls == [("warm-task", {})]

    assert host.cancel_task("warm-task", attempt_id="attempt-1", fence=3, lease_id="lease-1",
                            runtime_epoch=2, require_fence=True) == {
        "task": {"id": "warm-task", "status": "cancel_requested"}}
    assert runtime.calls[1] == ("warm-task", {"attempt_id": "attempt-1", "fence": 3,
                                              "lease_id": "lease-1", "runtime_epoch": 2})


def test_cancellation_evidence_without_a_complete_fence_is_refused(tmp_path):
    """Stop evidence can never be reported for a job whose fence is incomplete."""
    runtime = _Runtime()
    host = GenericPackHost(pack_roots=[tmp_path], client=runtime)

    with pytest.raises(HostError, match="complete attempt fence"):
        host.cancel_task("warm-task", stop_observed=True, attempt_id="attempt-1", fence=3,
                         lease_id="lease-1")
    with pytest.raises(HostError, match="attempt fence"):
        host.cancel_task("warm-task", result={"status": "cancelled"})
    assert runtime.calls == []
