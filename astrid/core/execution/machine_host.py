"""Plan 32 R18-5.1. Run a generation job with the host's admitted owner and machine.

The generic host keeps the discovery scope, output harvest and terminal publication.
A retained machine can leave one deferred finalizer for the host to run after publication.
"""
from __future__ import annotations

from types import SimpleNamespace

from runtime_protocol.dirfd import filesystem

from .host_errors import HostError


def prepare_machine_inputs(terminal, inputs, build_context, baseline):
    """Carry the host's immutable input witness across the machine dispatch boundary."""
    if "build_execution_context" in inputs and build_context is None:
        raise HostError("machine build requires an admitted commitment")
    terminal["machine_input_baseline"] = baseline


def _admit_machine_job(owner, selected, task_data, policy, inputs, *, root, task_id, attempt_id, fence, terminal):
    """Bind the job to the same provider account before any machine work."""
    from . import phase_timing
    from .generic_host import _machine_align_mode, _task_generation_intent
    from .machine_attempts import admit_job
    from .machine_run import WORKFLOW_FILE_ENTRY, MachineJob

    if selected.paid:
        # A manifest declaration and code approval grant no spending authority.
        raise HostError("machine requires approved paid execution before submission")
    metadata = (_task_generation_intent(task_data) or {}).get("metadata") or {}
    entry = metadata.get("model")
    if not isinstance(entry, str) or not entry or entry == WORKFLOW_FILE_ENTRY:
        entry = None
    legacy = selected.lifecycle is None
    timing = phase_timing.PhaseTiming() if legacy and policy.get("kind") == "runpod" else None
    job = MachineJob(
        entry=entry,
        mode=metadata.get("mode"),
        policy=policy,
        inputs={name: value for name, value in inputs.items() if value is not None},
        invocation_id=f"{task_id}:{attempt_id}:{fence}",
        task_id=str(task_id),
        attempt_id=str(attempt_id),
        scratch=root,
        progress_path=root / ".astrid-progress.json",
        align=_machine_align_mode(task_data),
        timing=timing,
        code_approvals=metadata.get("code_approvals", []),
    )

    # The admitted binding fixes the opaque account reference. Recheck it
    # after get(job=True), including the adapter's reference when supplied.
    if not legacy:
        account = getattr(owner, "provider_account_ref", None)
        if not isinstance(account, str) or not account.strip():
            raise HostError("machine binding has no admitted provider account")
    provider = owner.get(
        kind=policy["kind"], engine=policy.get("engine"),
        preferences=policy.get("preferences"), job=True,
    )
    if not legacy and (owner.provider_account_ref != account
                       or getattr(provider, "provider_account_ref", account) != account):
        raise HostError("machine binding changed its admitted provider account")

    baseline = terminal.pop("machine_input_baseline", None)
    if not legacy or (baseline is not None and task_data.get("project_id")):
        if legacy:
            account = provider.lease_owner.selection.preferences.provider_account_ref
        contribution = selected.contribution
        binding = (str(contribution.path.parents[2]), contribution.ref, policy.get("pack_digest"))
        job = admit_job(
            job, account_id=account, project_id=task_data.get("project_id"),
            binding=binding, fence=fence, baseline=baseline or {},
            requirements=metadata.get("requirements"),
        )
    return provider, job


def run_machine_job_in_scope(host, record, task_data, policy, target_context, inputs, *, root, output_root,
                             cancelled, cancel_signal, task_id, attempt_id, fence, terminal):
    """Bind the driver selected alongside its owner and return the fetched outputs for harvest."""
    from astrid.core.foundation.paths import REPO_ROOT

    from . import phase_timing
    from .machine_attempts import SQLiteMachineAttemptJournal
    from .machine_run import run_on_machine

    if record.id != "vibecomfy.run":
        raise HostError("only generation runs on a rented machine")
    owner, selected = target_context
    provider, job = _admit_machine_job(
        owner, selected, task_data, policy, inputs,
        root=root, task_id=task_id, attempt_id=attempt_id, fence=fence, terminal=terminal,
    )
    journal = None
    if selected.lifecycle == "per_call":
        journal = SQLiteMachineAttemptJournal(
            job.require_attempt(), excluded_roots=(root, REPO_ROOT, *host.pack_roots),
        )
        machine = selected.for_host(provider, attempt=job.attempt)
    else:
        machine = selected.for_host(
            provider, begin=lambda lease: owner.begin(lease, cancel_signal), done=owner.done,
        )
        defer_cleanup = getattr(machine, "defer_cleanup", None)
        if callable(defer_cleanup):
            # The host publishes the terminal result before the sole reset.
            defer_cleanup(lambda finalize: terminal.update(machine_finalizer=finalize))

    def claimed(handle):
        description = dict(machine.describe(handle))
        if selected.lifecycle == "per_call" and description.get("id") != handle:
            raise HostError("machine description differs from the admitted call")
        terminal["machine"] = description

    # The registered machine owns its optional failure receipt.
    recorder = getattr(machine, "failure_recorder", None)
    failed = recorder(job, lambda: terminal.get("machine"), job.timing) if callable(recorder) else None

    try:
        fetched = run_on_machine(
            machine, job, destination=output_root, cancelled=cancelled,
            poll_seconds=float(filesystem.environ.get("ASTRID_MACHINE_POLL_SECONDS") or 5.0),
            on_claim=claimed, on_failure=failed, journal=journal,
        )
    finally:
        # Deferred cleanup may still hold the lease active at publication.
        phase_timing.attach(terminal.get("machine"), job.timing)
    terminal["machine"] = {
        **terminal.get("machine", {}),
        "manifest_sha256": fetched.get("manifest_sha256"),
        "files": sorted(fetched.get("files", {})),
        "process_id": fetched.get("process_id"),
    }
    if fetched.get("logs_unavailable"):
        terminal["machine"]["logs_unavailable"] = fetched["logs_unavailable"]
    return SimpleNamespace(
        payload={}, output_root=output_root,
        process_id=fetched.get("process_id"), returncode=fetched.get("returncode"),
    )
