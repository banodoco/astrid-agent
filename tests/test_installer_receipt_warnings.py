"""The receipt's warnings: a success keeps its exit code and says what did not finish."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from astrid.installer.outcome import Outcome, Request, receipt_warnings, settle

SKILLS_NEXT = ("Next: to refresh Astrid's skills, rerun the install line with --skills on "
               "(replace this flag in the Way back line).")


def test_updated_with_skill_warning_names_both_releases_and_next_line():
    outcome = Outcome("updated", 12, 11, 12, warnings=("skills-not-refreshed",))
    assert outcome.headline() == [
        "Astrid updated: Release 11 → Release 12, but its skills couldn't be refreshed.",
        SKILLS_NEXT,
    ]
    assert outcome.exit_code == 0


def test_installed_already_current_and_repaired_carry_the_same_phrase():
    installed = Outcome("updated", 12, None, 12, warnings=("skills-not-refreshed",))
    current = Outcome("already-current", 12, 12, 12, warnings=("skills-not-refreshed",))
    repaired = Outcome("repaired", 12, 12, 12, warnings=("skills-not-refreshed",))
    assert installed.headline()[0] == "Astrid installed: Release 12, but its skills couldn't be refreshed."
    assert current.headline()[0] == ("Astrid is already up to date (Release 12), but its skills "
                                     "couldn't be refreshed. Nothing was changed.")
    assert repaired.headline()[0] == "Astrid is installed and running (Release 12), but its skills couldn't be refreshed."
    for outcome in (installed, current, repaired):
        assert outcome.headline()[-1] == SKILLS_NEXT
        assert outcome.exit_code == 0


def test_warning_never_applies_to_a_failed_or_not_updated_receipt():
    failed = Outcome("failed", 11, 11, 12, reason="error", warnings=("skills-not-refreshed",))
    refused = Outcome("not-updated", 11, 11, 12, reason="busy", warnings=("skills-not-refreshed",))
    assert all("skills" not in line for line in failed.headline() + refused.headline())
    assert failed.exit_code == 1 and refused.exit_code == 3


def test_record_carries_the_same_headline_and_warning_for_the_app():
    outcome = Outcome("updated", 12, 11, 12, warnings=("skills-not-refreshed",))
    record = json.loads(json.dumps(outcome.record()))
    assert record["headline"] == outcome.headline()[0]
    assert record["warnings"] == ["skills-not-refreshed"]
    assert record["exit_code"] == 0


def test_clean_success_has_no_warning_or_next_line():
    outcome = Outcome("updated", 12, 11, 12)
    assert outcome.headline() == ["Astrid updated: Release 11 → Release 12."]
    assert json.loads(json.dumps(outcome.record()))["warnings"] == []


def test_receipt_warnings_reads_only_the_skill_sync_result():
    assert receipt_warnings({"skills": {"ok": False, "destinations": []}}) == ("skills-not-refreshed",)
    assert receipt_warnings({"skills": {"ok": True, "destinations": []}}) == ()
    assert receipt_warnings({"skills": None}) == ()
    assert receipt_warnings({}) == ()
    assert receipt_warnings(None) == ()


def test_already_current_says_nothing_was_changed_only_when_no_step_wrote_anything():
    from astrid.installer.outcome import receipt_refreshed

    untouched = Outcome("already-current", 12, 12, 12)
    assert untouched.headline() == ["Astrid is already up to date (Release 12). Nothing was changed."]
    refreshed = Outcome("already-current", 12, 12, 12, refreshed=receipt_refreshed(
        {"skills": {"ok": True, "destinations": ["/home/me/.claude/skills/astrid"]}}))
    assert refreshed.headline() == [
        "Astrid is already up to date (Release 12). Astrid's skills for your agents were refreshed; "
        "nothing else was changed."]
    assert "Nothing was changed" not in refreshed.record()["headline"]
    removed = Outcome("already-current", 12, 12, 12, refreshed=receipt_refreshed(
        {"skills": {"ok": True, "destinations": [], "removed": ["/home/me/.claude/skills/astrid"]}}))
    assert removed.headline()[0] == ("Astrid is already up to date (Release 12). Astrid's skills were "
                                     "removed from your agents; nothing else was changed.")


def test_receipt_refreshed_reads_only_a_skill_sync_that_wrote_something():
    from astrid.installer.outcome import receipt_refreshed

    assert receipt_refreshed({"skills": {"ok": True, "destinations": ["/a"]}}) == ("skills",)
    assert receipt_refreshed({"skills": {"ok": True, "destinations": [], "removed": ["/a"]}}) == ("skills-removed",)
    assert receipt_refreshed({"skills": {"ok": True, "destinations": []}}) == ()
    assert receipt_refreshed({"skills": {"ok": False, "destinations": []}}) == ()
    assert receipt_refreshed({"skills": None}) == ()
    assert receipt_refreshed(None) == ()


def test_settle_carries_what_an_already_current_run_refreshed(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    _write_source_pins(old)
    _write_source_pins(new)
    out = settle(Request("update", 12), _versioned_state(12, "old", old),
                 lambda: _versioned_state(12, "new", new), refreshed=("skills",))
    assert out.kind == "already-current" and out.refreshed == ("skills",)
    assert "Nothing was changed" not in out.headline()[0]
    failed = settle(Request("update", 12), _state("runtime", 11), lambda: _state("runtime", 11),
                    failure=RuntimeError("boom"), refreshed=("skills",))
    assert failed.refreshed == ()


def _state(kind, release):
    return SimpleNamespace(kind=kind, live_release=release, selected_release=release, live_runtimes=())


def _versioned_state(release, version_id, root=None):
    return SimpleNamespace(kind="runtime", live_release=release, selected_release=release,
                           selected_version=SimpleNamespace(root=Path(root or version_id)),
                           live_runtimes=())


def _write_source_pins(root, agent="a" * 40, runtime="b" * 40):
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(json.dumps({
        "agent": {"sha": agent}, "runtime": {"sha": runtime},
    }))


def test_same_release_with_different_source_pins_is_an_update(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    _write_source_pins(old)
    _write_source_pins(new, agent="c" * 40)
    out = settle(Request("update", 12), _versioned_state(12, "old", old),
                 lambda: _versioned_state(12, "new", new))
    assert out.kind == "updated"


def test_same_release_and_source_pins_in_different_folders_is_already_current(tmp_path):
    old, new = tmp_path / "old", tmp_path / "new"
    _write_source_pins(old)
    _write_source_pins(new)
    out = settle(Request("update", 12), _versioned_state(12, "old", old),
                 lambda: _versioned_state(12, "new", new))
    assert out.kind == "already-current"


def test_unreadable_source_identity_preserves_release_only_classification(tmp_path):
    out = settle(Request("update", 12), _versioned_state(12, "missing-old", tmp_path / "old"),
                 lambda: _versioned_state(12, "missing-new", tmp_path / "new"))
    assert out.kind == "already-current"
    advanced = settle(Request("update", 12), _versioned_state(11, "missing-old", tmp_path / "old"),
                      lambda: _versioned_state(12, "missing-new", tmp_path / "new"))
    assert advanced.kind == "updated"


def test_settle_passes_warnings_through_only_on_success():
    before = _state("runtime", 11)
    after = _state("runtime", 12)
    success = settle(Request("update", 12), before, lambda: after, warnings=("skills-not-refreshed",))
    assert success.kind == "updated" and success.exit_code == 0
    assert success.warnings == ("skills-not-refreshed",)

    failed = settle(Request("update", 12), before, lambda: after, failure=RuntimeError("boom"),
                    warnings=("skills-not-refreshed",))
    assert failed.kind == "failed" and failed.warnings == ()


def test_update_target_must_be_the_release_that_was_activated():
    # The receipt compares the live release with the target. A target of 0 (a
    # missing manifest release) against a live 12 is a wrong receipt, not an update.
    before = _state("runtime", 11)
    after = _state("runtime", 12)
    assert settle(Request("update", 0), before, lambda: after).kind == "not-updated"
    assert settle(Request("update", 12), before, lambda: after).kind == "updated"


# --- Target rule: the manifest's release when it names one, else the activated release.

def test_manifest_names_release_and_activates_it_is_updated_from_manifest():
    out = settle(Request("update", 12, target_source="manifest"), _state("runtime", 11),
                 lambda: _state("runtime", 12))
    assert out.kind == "updated" and out.exit_code == 0
    assert out.target_source == "manifest"
    assert out.record()["target_source"] == "manifest"


def test_manifest_names_none_activates_release_is_updated_with_activated_source():
    out = settle(Request("update", 12, target_source="activated"), _state("runtime", 11),
                 lambda: _state("runtime", 12))
    assert out.kind == "updated" and out.exit_code == 0
    assert out.target == 12 and out.target_source == "activated"
    assert out.headline() == ["Astrid updated: Release 11 → Release 12."]


def test_manifest_names_release_but_another_is_activated_is_not_updated():
    out = settle(Request("update", 13, target_source="manifest"), _state("runtime", 11),
                 lambda: _state("runtime", 12))
    assert out.kind == "not-updated" and out.exit_code == 3
    assert out.target == 13 and out.target_source == "manifest"


# --- Second warning: another copy of Astrid is still running after a success.

def _with_runtimes(state, *runtimes):
    return SimpleNamespace(**{**vars(state), "live_runtimes": runtimes})


OTHER_COPY = SimpleNamespace(alive=True, selected=False)
SELECTED = SimpleNamespace(alive=True, selected=True)
REPAIR_NEXT = "Next: run the repair command to stop it: curl -fsSL https://astrid.haus/install | sh"
DETAILS = "Details: /logs/install.log"


def test_other_copy_warning_is_updated_with_repair_next_line_and_details_last():
    outcome = Outcome("updated", 12, 11, 12, warnings=("other-copy-running",), details="/logs/install.log")
    assert outcome.headline() == [
        "Astrid updated: Release 11 → Release 12, but another copy of Astrid is still running.",
        REPAIR_NEXT,
        DETAILS,
    ]
    assert outcome.exit_code == 0
    assert json.loads(json.dumps(outcome.record()))["warnings"] == ["other-copy-running"]


def test_repair_next_line_uses_the_windows_install_line_on_win32(monkeypatch):
    from astrid.installer import outcome as outcome_module

    monkeypatch.setattr(outcome_module.sys, "platform", "win32")
    lines = Outcome("updated", 12, 11, 12, warnings=("other-copy-running",)).headline()
    assert lines[1] == ("Next: run the repair command to stop it: "
                        "& ([scriptblock]::Create((irm https://astrid.haus/install.ps1)))")


def test_settle_marks_a_successful_update_with_another_live_copy():
    after = _with_runtimes(_state("runtime", 12), SELECTED, OTHER_COPY)
    out = settle(Request("update", 12, target_source="manifest"), _state("runtime", 11), lambda: after)
    assert out.kind == "updated" and out.exit_code == 0
    assert out.warnings == ("other-copy-running",)


def test_another_live_copy_without_a_reached_target_stays_not_updated():
    after = _with_runtimes(_state("runtime", 11), SELECTED, OTHER_COPY)
    out = settle(Request("update", 12, target_source="manifest"), _state("runtime", 11), lambda: after)
    assert out.kind == "not-updated" and out.exit_code == 3
    assert out.reason == "other-runtime-running"
    assert out.warnings == ()


def test_skill_and_other_copy_warnings_stand_together():
    after = _with_runtimes(_state("runtime", 12), SELECTED, OTHER_COPY)
    out = settle(Request("update", 12, target_source="manifest"), _state("runtime", 11),
                 lambda: after, warnings=("skills-not-refreshed",), details="/logs/install.log")
    assert out.warnings == ("skills-not-refreshed", "other-copy-running")
    assert out.headline() == [
        "Astrid updated: Release 11 → Release 12, but its skills couldn't be refreshed and "
        "another copy of Astrid is still running.",
        SKILLS_NEXT,
        REPAIR_NEXT,
        DETAILS,
    ]
    assert out.exit_code == 0


# --- A plain recovery that ends healthy is a repair, never an update, even when it restores an older release.

def test_plain_recovery_restoring_an_older_release_is_repaired_and_keeps_its_reason():
    # An interrupted update stopped the Runtime and moved the pointer to 12; the recovery restored 11.
    stopped = SimpleNamespace(kind="runtime", live_release=None, selected_release=12, live_runtimes=())
    out = settle(Request("install", reason="recovered-previous-version"), stopped, lambda: _state("runtime", 11))
    assert out.kind == "repaired" and out.exit_code == 0
    assert out.reason == "recovered-previous-version"
    assert out.start is None
    assert "An earlier update was interrupted" in " ".join(out.headline())


# --- The Windows upgrade refusal stops before any change: it is a refusal (exit 3), not a failure.

def test_windows_upgrade_refusal_settles_as_not_updated_with_exit_3():
    from astrid.installer.boundary_handoff import WINDOWS_UPGRADE_REFUSAL

    r0 = _state("runtime", 0)
    out = settle(Request("install"), r0, lambda: r0, failure=ValueError(WINDOWS_UPGRADE_REFUSAL))
    assert out.kind == "not-updated" and out.exit_code == 3
    assert out.reason == "windows-upgrade-unsupported"


# --- autostart-off is one reason in the enum: a --update refusal, exit 3, with its own copy.

def test_autostart_off_refusal_of_an_update_settles_not_updated_exit_3_with_why_next_and_details():
    from astrid.installer.update_job import _AutostartOff

    before = _state("runtime", 11)
    refusal = _AutostartOff("This update cannot run because saved autostart is off and the installer "
                            "cannot preserve that choice yet.")
    out = settle(Request("update", 12, target_source="manifest"), before, lambda: before, failure=refusal)
    assert out.kind == "not-updated" and out.exit_code == 3
    assert out.reason == "autostart-off"
    lines = replace(out, log="/logs/install.log").headline()
    assert lines[0] == "Astrid did NOT update. It is still Release 11; Release 12 is available."
    assert lines[1] == "Why: start at sign-in is off, so this update has to run from a terminal."
    assert lines[-2] == ("Next: run the update command from a terminal. It updates Astrid and starts it, "
                         "and your choice stays off.")
    assert lines[-1] == "Details: /logs/install.log"


def test_a_malformed_saved_choice_settles_with_the_repair_next_line():
    before = _state("runtime", 11)
    refusal = ValueError("The saved autostart choice is not valid; run the install command "
                                      "without --update to repair this installation, then update again.")
    out = settle(Request("install"), before, lambda: before, failure=refusal)
    assert out.reason == "needs-repair"
    lines = replace(out, log="/logs/install.log").headline()
    assert lines[-2] == ("Next: run the install command without --update to repair this installation, "
                         "then update again.")


# --- A malformed saved choice found at admission refuses the --update, exit 3, with its repair copy.

def test_malformed_choice_at_admission_settles_not_updated_exit_3_with_needs_repair():
    from astrid.installer.update_job import _InvalidAutostartChoice

    before = _state("runtime", 11)
    refusal = _InvalidAutostartChoice("The saved autostart choice is not valid; run the install command "
                                      "without --update to repair this installation, then update again.")
    out = settle(Request("update", 12, target_source="manifest"), before, lambda: before, failure=refusal)
    assert out.kind == "not-updated" and out.exit_code == 3
    assert out.reason == "needs-repair"
    lines = replace(out, log="/logs/install.log").headline()
    assert lines[-2] == ("Next: run the install command without --update to repair this installation, "
                         "then update again.")
    assert lines[-1] == "Details: /logs/install.log"


# --- A safe --update refusal keeps the Runtime's own reason (busy): it is never relabelled.

BUSY_NEXT = ("Next: quit the other Astrid window (or let the other installer finish), "
             "then run the same command again.")
BUSY_REFUSAL = {"safe": False, "kind": "busy"}


def test_update_safe_refusal_with_an_unselected_live_runtime_keeps_busy_and_names_no_second_copy():
    from astrid.installer.core import RuntimeOperationError

    before = _state("runtime", 11)
    after = _with_runtimes(_state("runtime", 11), SELECTED, OTHER_COPY)
    refusal = RuntimeOperationError("Astrid is busy (1 tasks running).", details=BUSY_REFUSAL)
    out = settle(Request("update", 12, target_source="manifest"), before, lambda: after, failure=refusal)
    assert out.kind == "not-updated" and out.exit_code == 3
    assert out.reason == "busy"
    lines = replace(out, log="/logs/install.log").headline()
    assert lines[-2] == BUSY_NEXT
    assert lines[-1] == "Details: /logs/install.log"
    assert "two copies" not in " ".join(lines)


def test_update_safe_refusal_with_no_other_runtime_stays_busy_exit_3():
    from astrid.installer.core import RuntimeOperationError

    before = _state("runtime", 11)
    after = _state("runtime", 11)
    refusal = RuntimeOperationError("Astrid is busy (1 tasks running).", details=BUSY_REFUSAL)
    out = settle(Request("update", 12, target_source="manifest"), before, lambda: after, failure=refusal)
    assert out.kind == "not-updated" and out.exit_code == 3
    assert out.reason == "busy"
    lines = replace(out, log="/logs/install.log").headline()
    assert lines[-2] == BUSY_NEXT
    assert lines[-1] == "Details: /logs/install.log"


def test_plain_install_safe_refusal_is_unchanged_failed_busy_exit_1():
    from astrid.installer.core import RuntimeOperationError

    before = _state("runtime", 11)
    after = _with_runtimes(_state("runtime", 11), SELECTED, OTHER_COPY)
    refusal = RuntimeOperationError("Astrid is busy (1 tasks running).", details=BUSY_REFUSAL)
    out = settle(Request("install"), before, lambda: after, failure=refusal)
    assert out.kind == "failed" and out.exit_code == 1
    assert out.reason == "busy"


def test_unsafe_or_downstream_stop_failure_stays_failed_exit_1():
    from astrid.installer.core import RuntimeOperationError

    after = _with_runtimes(_state("runtime", 11), SELECTED, OTHER_COPY)
    unsafe = RuntimeOperationError("the stop failed unsafely", details={"safe": None})
    downstream = RuntimeOperationError("a later step failed", details={"cause_details": {"safe": False}})
    for refusal in (unsafe, downstream):
        out = settle(Request("update", 12, target_source="manifest"), _state("runtime", 11), lambda: after,
                     failure=refusal)
        assert out.kind == "failed" and out.exit_code == 1, refusal
        assert out.reason == "error", refusal
