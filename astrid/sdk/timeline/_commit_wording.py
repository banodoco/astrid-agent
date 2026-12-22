"""User-facing wording for structured timeline commit failures."""
from __future__ import annotations

import copy

_STATUS = {
    "invalid": ("This edit is not valid; nothing was committed", "Fix the edit and commit again; the timeline is unchanged."),
    "conflict": ("The timeline changed since this edit was made; nothing was committed", "Read the current timeline, preview the edit again, then commit the reviewed list."),
    "refused": ("The Runtime declined this edit; nothing was committed", "Read the detail, correct the request, then submit a new edit."),
}

_REASONS = {
    "stale_head": ("The edit was made from an older timeline; nothing was committed", "Reopen with Timeline.open(...) and make the edit again."),
    "head_busy": ("The timeline is busy; nothing was committed", "Make the same call again shortly; it sends a new request."),
    "idempotency_mismatch": ("This key was already used for a different edit; nothing was committed", "Use a new key for a new edit."),
    "not_pristine": ("The timeline is not empty; nothing was created", "Open the existing timeline and commit the content as an edit."),
    "capture_mismatch": ("The edit no longer matches the timeline it was made from; nothing was committed", "Reopen with Timeline.open(...) and make the edit again."),
    "previous_value_mismatch": ("The edit expected a different current value; nothing was committed", "Read the timeline and write the edit again from the current value."),
    "selection_changed": ("The timeline changed since this list was made; nothing was committed", "Read the current timeline, preview again, review the new list, then commit it."),
    "dependency_changed": ("The timeline changed since this list was made; nothing was committed", "Read the current timeline, preview again, review the new list, then commit it."),
    "atomic_scope_changed": ("The timeline changed since this list was made; nothing was committed", "Read the current timeline, preview again, review the new list, then commit it."),
    "binding_changed": ("The timeline changed since this list was made; nothing was committed", "Read the current timeline, preview again, review the new list, then commit it."),
    "unreadable_result": ("Render and visualize could not open the timeline after this edit; nothing was committed", "Select clip media through a registry asset (clip.asset), then commit again."),
}

_STATUS_CLI_FIX = {
    "invalid": "Fix the edit and re-run the same `astrid timelines` command; the timeline is unchanged.",
    "conflict": "Read the current timeline with `astrid timelines show`, preview the edit again, then commit the reviewed list.",
    "refused": "Read the detail, correct the request, then submit a new edit with `astrid timelines commit`.",
}

_REASONS_CLI_FIX = {
    "stale_head": "Check out the current timeline again with `astrid timelines checkout`, and make the edit again.",
    "head_busy": "Re-run the same `astrid timelines` command shortly; it sends a new request.",
    "idempotency_mismatch": "Re-run the same `astrid timelines` command with a new --idempotency-key for the new edit.",
    "not_pristine": "Show the existing timeline with `astrid timelines show`, then commit the content as an edit.",
    "capture_mismatch": "Check out the current timeline again with `astrid timelines checkout`, and make the edit again.",
    "previous_value_mismatch": "Read the timeline with `astrid timelines show` and write the edit again from the current value.",
    "selection_changed": "Read the current timeline with `astrid timelines show`, preview again, review the new list, then commit it.",
    "dependency_changed": "Read the current timeline with `astrid timelines show`, preview again, review the new list, then commit it.",
    "atomic_scope_changed": "Read the current timeline with `astrid timelines show`, preview again, review the new list, then commit it.",
    "binding_changed": "Read the current timeline with `astrid timelines show`, preview again, review the new list, then commit it.",
    "unreadable_result": "Select clip media through a registry asset (clip.asset), then re-run the same `astrid timelines` command.",
}

_UNKNOWN_CLI_FIX = ("Re-run the same `astrid timelines` command that sent this edit, with the same "
                    "--idempotency-key, to confirm the saved request; the edit is not re-run blindly.")

_DETAILS = {
    "selection_changed": "The clips this edit selected have changed.",
    "dependency_changed": "Something this edit depends on has changed.",
    "atomic_scope_changed": "This edit needs the whole timeline unchanged, and it changed.",
    "binding_changed": "A text or media binding this edit uses has changed.",
    "head_busy": "Another commit was being applied at the same moment.",
    "idempotency_mismatch": "A key names one edit. This request differs from the request first sent with it.",
    "not_pristine": "Creating with content needs a timeline with no edits yet.",
    "capture_mismatch": "The commands were captured from a different copy of the timeline.",
    "previous_value_mismatch": "The current value differs from the value this edit was written against.",
}


def present_failure(failure: dict, *, unknown: bool = False, via: str = "python") -> dict:
    """Add readable fields while preserving the original failure envelope.

    ``via`` is the caller's surface, as recorded on the commit request:
    ``"cli"`` callers get `astrid timelines` commands; every other caller
    keeps the SDK wording.
    """
    cli = via == "cli"
    cause = copy.deepcopy(failure)
    details = cause.get("details") if isinstance(cause.get("details"), dict) else {}
    reason = details.get("reason")
    status = details.get("status")
    outcome = "unknown" if unknown else "not_applied"
    if unknown:
        headline = "No reply could be verified; this edit may or may not have been committed"
        detail = "The exact request is saved. No new request will be sent until it is confirmed."
        fix = (_UNKNOWN_CLI_FIX if cli else
               "Call tl.commit() again with no arguments to confirm the saved request; the edit is not re-run blindly.")
    else:
        headline, fix = _REASONS.get(reason, _STATUS.get(status, _STATUS["invalid"]))
        if cli:
            fix = _REASONS_CLI_FIX.get(reason, _STATUS_CLI_FIX.get(status, _STATUS_CLI_FIX["invalid"]))
        message = cause.get("message")
        detail = _DETAILS.get(reason) or (
            message if isinstance(message, str) and message else f"Runtime reason: {reason or status or 'unknown'}."
        )
    return {"headline": headline, "detail": detail, "fix": fix,
            "outcome": outcome, "cause": cause}
