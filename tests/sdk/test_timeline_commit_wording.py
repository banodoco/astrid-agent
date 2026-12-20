from __future__ import annotations

import pytest

from astrid.sdk.timeline._commit_wording import present_failure
from astrid.sdk.timeline._common import TimelineSelectionError


@pytest.mark.parametrize("status, reason", [
    ("invalid", "unsupported_operation"),
    ("conflict", "selection_changed"),
    ("refused", "stale_head"),
])
def test_structured_commit_failures_preserve_cause_and_machine_fields(status, reason):
    failure = {
        "code": "conflict",
        "message": "provider message",
        "details": {"status": status, "reason": reason, "base": {"revision_id": "r1"},
                    "current": {"revision_id": "r2"}, "conflicts": [{"ref": "clip:a"}],
                    "path": ["clips", "a"], "hint": "raw hint", "suggested_command": "raw command"},
    }
    presented = present_failure(failure)
    assert presented["headline"] and presented["detail"] and presented["fix"]
    assert presented["outcome"] == "not_applied"
    assert presented["cause"] == failure
    assert presented["cause"]["details"]["reason"] == reason
    if reason == "stale_head":
        assert presented["headline"] == "The edit was made from an older timeline; nothing was committed"
        assert presented["fix"] == "Reopen with Timeline.open(...) and make the edit again."
        assert presented["detail"] == "provider message"


def test_unknown_failure_wording_never_claims_failure_or_nonapplication():
    presented = present_failure({"code": "transport", "message": "socket closed", "details": {"status": "unknown"}},
                                unknown=True)
    assert presented["outcome"] == "unknown"
    assert presented["headline"] and presented["detail"] and presented["fix"]
    assert all(word not in presented["headline"].lower()
               for word in ("fail", "error", "lost", "not committed"))


@pytest.mark.parametrize("status, reason", [
    ("invalid", "unsupported_operation"),
    ("conflict", "selection_changed"),
    ("refused", "stale_head"),
    ("conflict", "head_busy"),
    ("refused", "idempotency_mismatch"),
    ("refused", "not_pristine"),
    ("conflict", "capture_mismatch"),
    ("conflict", "previous_value_mismatch"),
    ("conflict", "dependency_changed"),
    ("conflict", "atomic_scope_changed"),
    ("conflict", "binding_changed"),
    ("refused", "unreadable_result"),
])
def test_cli_wording_names_cli_command_and_never_sdk_calls(status, reason):
    failure = {"code": "conflict", "message": "provider message",
               "details": {"status": status, "reason": reason}}
    presented = present_failure(failure, via="cli")
    assert "astrid timelines" in presented["fix"]
    assert "tl.commit(" not in presented["fix"]
    assert "Timeline.open(" not in presented["fix"]
    assert presented["outcome"] == "not_applied"


def test_unknown_wording_depends_on_caller():
    failure = {"code": "transport", "message": "socket closed",
               "details": {"status": "unknown"}}
    sdk = present_failure(failure, unknown=True)
    cli = present_failure(failure, unknown=True, via="cli")
    assert "tl.commit(" in sdk["fix"]
    assert "astrid timelines" in cli["fix"]
    assert "tl.commit(" not in cli["fix"]
    assert sdk["headline"] == cli["headline"] and sdk["detail"] == cli["detail"]
    assert sdk["outcome"] == cli["outcome"] == "unknown"


def test_outcome_unknown_exception_wording_depends_on_caller():
    from astrid.sdk.timeline.sync import CommitOutcomeUnknown

    sdk = CommitOutcomeUnknown(ConnectionError("response connection closed"), key="edit-1")
    cli = CommitOutcomeUnknown(ConnectionError("response connection closed"), key="edit-1", via="cli")
    assert 'tl.commit(key="edit-1")' in sdk.fix
    assert "astrid timelines" in cli.fix and "edit-1" in cli.fix
    assert "tl.commit(" not in cli.fix
    assert cli.details["fix"] == cli.fix
    assert cli.code == "timeline_outcome_unknown"


def _pending_failure(status):
    return {"code": status, "message": "provider message",
            "details": {"status": status, "reason": "stale_head"}}


def test_pending_refused_wording_depends_on_caller():
    from astrid.sdk.timeline.sync import CommitRefused

    sdk = CommitRefused(_pending_failure("refused"), timeline_id="film",
                        project_id="p", pending_id="pc-1")
    cli = CommitRefused(_pending_failure("refused"), timeline_id="film",
                        project_id="p", pending_id="pc-1", via="cli")
    assert 'tl.pending_show("pc-1")' in sdk.fix
    assert "astrid timelines pending show film pc-1 --project p" in cli.fix
    assert "astrid timelines retry film pc-1 --project p" in cli.fix
    assert "tl." not in cli.fix


def test_pending_conflict_wording_depends_on_caller():
    from astrid.sdk.timeline.sync import CommitConflict

    sdk = CommitConflict(_pending_failure("conflict"), label="Recut",
                         timeline_id="film", project_id="p", pending_id="pc-1")
    cli = CommitConflict(_pending_failure("conflict"), label="Recut",
                         timeline_id="film", project_id="p", pending_id="pc-1", via="cli")
    assert 'tl.retry("pc-1")' in sdk.fix
    assert "astrid timelines retry film pc-1 --project p" in cli.fix
    assert "tl." not in cli.fix


def test_exhausted_attempts_and_fixed_list_wording_depends_on_caller():
    from astrid.sdk.timeline.sync import CommitConflict

    sdk = CommitConflict(_pending_failure("conflict"), attempts=3, label="Recut",
                         timeline_id="film", project_id="p")
    cli = CommitConflict(_pending_failure("conflict"), attempts=3, label="Recut",
                         timeline_id="film", project_id="p", via="cli")
    assert "tl.commit(fn, ...)" in sdk.fix
    assert "astrid timelines discard film --project p" in cli.fix
    assert "tl.commit(" not in cli.fix

    sdk_fixed = CommitConflict(_pending_failure("conflict"), label="Recut", fixed_list=True,
                               timeline_id="film", project_id="p")
    cli_fixed = CommitConflict(_pending_failure("conflict"), label="Recut", fixed_list=True,
                               timeline_id="film", project_id="p", via="cli")
    assert "dry_run=True" in sdk_fixed.fix
    assert "astrid timelines discard film --project p" in cli_fixed.fix
    assert "astrid timelines commit --dry-run" in cli_fixed.fix
    assert "tl." not in cli_fixed.fix


def test_ambiguous_selection_has_bounded_structured_candidates():
    rows = [{"id": f"clip-{index}", "track": "V1", "start": index, "end": index + 1}
            for index in range(14)]
    error = TimelineSelectionError("intro", rows, total=14)
    assert error.outcome == "not_applied"
    assert error.headline == '"intro" matches 14 clips; nothing was committed'
    assert len(error.candidates) == 12 and error.details["more"] == 2
