"""Machine-attempt custody checks shared by the generic host's execution paths."""

from collections.abc import Mapping


def observed_owner(value, state, attempt, fence, epoch, error_type):
    """Validate an observation and identify the first replaced owner field."""
    fields = (("attempt_id", value("attempt_id", attempt)),
              ("fence", value("fence", value("lease_fence", fence))),
              ("runtime_epoch", value("runtime_epoch", epoch)))
    for key, observed in fields:
        expected_type = str if key == "attempt_id" else int
        cleared = key == "attempt_id" and observed is None and state not in {None, "running"}
        if type(observed) is not expected_type and not cleared and not (key == "runtime_epoch" and epoch is None):
            raise error_type(f"malformed task observation {key}")
    actual_attempt = value("attempt_id", attempt)
    actual_fence = value("fence", value("lease_fence", fence))
    actual_epoch = value("runtime_epoch", epoch)
    changed = ("attempt_changed" if actual_attempt is not None and actual_attempt != attempt
               else "fence_changed" if actual_fence != fence
               else "runtime_epoch_changed" if type(actual_epoch) is int and actual_epoch != epoch else None)
    return actual_attempt, actual_fence, actual_epoch, changed


def allocate_claimed_root(allocate, task_id, attempt_id, error_type):
    """Use a sibling spool only for an already-existing claimed attempt."""
    try:
        return allocate(str(task_id), str(attempt_id))
    except error_type as exc:
        if not str(exc).startswith("attempt-base allocation already exists"):
            raise
        return allocate(str(task_id), str(attempt_id), retry=True)


def refuse_changed_owner(observed, terminal, error_type):
    """Stop a stale machine owner before submission or publication."""
    changed = observed.get("owner_changed")
    if changed:
        reason = f"Runtime task owner changed ({changed}) under this machine attempt"
        terminal["record_lease_diagnostic"](changed, current=observed, verdict="lease_lost")
        with terminal["completion_lock"]:
            terminal.update(recorded=True, status="failed", settled=False, retain_spool=True,
                            error=error_type(reason), disposition="authority_refused")
        raise error_type(reason)


def current_task_state(terminal, owner=False):
    snapshot = terminal["task_snapshot"]()
    return snapshot if owner else snapshot["status"]


def validate_machine_lifecycle(machine, policy, execution_contract, error_type):
    """Refuse an unsupported lifecycle before a machine is acquired."""
    from astrid.core.execution.machine_run import MachineRunError
    from astrid.packs.generation.extensions.points.machine_protocol import lease_requested

    lifecycle = (execution_contract or {}).get("lifecycle")
    if machine.lifecycle is not None and lease_requested(lifecycle):
        try:
            machine.validate_policy(policy, lifecycle=lifecycle)
        except MachineRunError as exc:
            raise error_type(f"admitted machine refused the execution lifecycle: {exc}") from exc


def recover_recorded_cancellation(terminal, machine_policy, attempt_id, claim_field):
    """Accept only a Runtime cancellation for this exact attempt as settlement."""
    snapshot = terminal["task_snapshot"]()
    resource = snapshot["resource"]
    held = claim_field(resource, "result")
    if (machine_policy is None or snapshot["status"] != "cancelled"
            or not isinstance(held, Mapping) or held.get("attempt_id") != attempt_id):
        return False
    terminal.pop("evidence_pending", None)
    with terminal["completion_lock"]:
        terminal.update(recorded=True, completion={"task": resource}, settled=False,
                        settlement={"task": resource}, retain_spool=True)
    return True
