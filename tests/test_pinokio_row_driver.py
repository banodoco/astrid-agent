"""Unit tests for the pinokio-row-v1 driver: receipt shape, stage ordering and busy stop."""

import json
from pathlib import Path

import pytest

from scripts import ci_journey
from scripts import make_standin_release
from scripts import pinokio_row_driver as driver

BUSY = "Astrid is busy (2 tasks running). Try again when they finish."


class FakeRow:
    """Stands in for Row: every stage method succeeds unless told to fail."""

    def __init__(self, fail_at=None):
        self.fail_at = fail_at
        self.calls = []

    def _call(self, name):
        self.calls.append(name)
        if name == self.fail_at:
            raise driver.RowError(f"{name} went wrong")

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *args, **kwargs: self._call(name)


def test_all_stages_pass_writes_six_named_steps():
    steps = driver.run_row(FakeRow())
    assert [step["name"] for step in steps] == list(driver.STEP_NAMES)
    assert all(step["status"] == "pass" for step in steps)
    assert all(set(step) == {"name", "status", "detail"} for step in steps)


def test_failing_stage_stops_later_stages_and_records_them_as_not_run():
    steps = driver.run_row(FakeRow(fail_at="start"))
    by_name = {step["name"]: step for step in steps}
    assert by_name["install"]["status"] == "pass"
    assert by_name["start_task"]["status"] == "fail"
    assert "start went wrong" in by_name["start_task"]["detail"]
    for later in ("stop_start", "busy_stop_data", "update_ready_task", "uninstall_data"):
        assert by_name[later]["status"] == "fail"
        assert by_name[later]["detail"] == "not run: start_task failed"


def test_receipt_carries_schema_job_os_sha_and_steps(tmp_path):
    sha = "a" * 40
    value = driver.receipt("pinokio-linux", "linux", sha, driver.run_row(FakeRow()))
    assert set(value) == {"schema", "job_id", "os", "pinokio_sha", "steps"}
    assert value["schema"] == "pinokio-row-v1"
    assert (value["job_id"], value["os"], value["pinokio_sha"]) == ("pinokio-linux", "linux", sha)


def test_step_detail_is_single_line_and_bounded():
    step = driver._step("install", "fail", "line one\nline two " + "x" * 2000)
    assert "\n" not in step["detail"] and len(step["detail"]) <= 500


def _busy_row(monkeypatch, stop_request):
    """A Row with the busy-stop collaborators replaced by recorders."""
    base = Path("/nonexistent-pinokio-row")
    row = driver.Row(job_id="pinokio-linux", os_name="linux", run_root=base / "run", pinokio=base / "p",
                     agent=base / "a", app_checkout=base / "app", candidate_sha="a" * 40)
    events = []
    monkeypatch.setattr(ci_journey, "submit_task", lambda *a, **k: events.append(("submit", k["duration_s"])) or "task-1")
    monkeypatch.setattr(row, "write_marker", lambda: events.append("marker"))
    monkeypatch.setattr(row, "wait_for_state", lambda task_id, wanted, timeout: events.append(("wait", task_id, sorted(wanted))) or "running")
    monkeypatch.setattr(row, "stop_request", stop_request(events))
    monkeypatch.setattr(row, "assert_same_runtime", lambda: events.append("same-runtime"))
    monkeypatch.setattr(row, "finish_stop", lambda: events.append("finish-stop"))
    monkeypatch.setattr(row, "stop", lambda: events.append("retry-stop"))
    monkeypatch.setattr(row, "start", lambda: events.append("start"))
    monkeypatch.setattr(row, "verify_marker", lambda: events.append("verify-marker"))
    return row, events


def test_busy_refusal_waits_for_terminal_then_retried_stop_succeeds(monkeypatch):
    def stop_request(events):
        def refuse():
            events.append("refused")
            raise driver.RowError(f"command failed (exit 1): node: {BUSY}")
        return refuse

    row, events = _busy_row(monkeypatch, stop_request)
    outcome = row.busy_stop()
    assert "refused once" in outcome
    assert events.index("same-runtime") > events.index("refused")
    assert ("wait", "task-1", sorted(ci_journey.TERMINAL)) in events
    assert events.index(("wait", "task-1", sorted(ci_journey.TERMINAL))) < events.index("retry-stop")
    assert events.index("retry-stop") < events.index("start") < events.index("verify-marker")
    assert events[0] == "marker" and ("submit", driver.BUSY_DURATIONS_S[0]) in events


def test_clean_stop_while_busy_is_accepted_and_task_checked_after_restart(monkeypatch):
    def stop_request(events):
        return lambda: events.append("stopped")

    row, events = _busy_row(monkeypatch, stop_request)
    outcome = row.busy_stop()
    assert outcome.startswith("busy stop completed cleanly (") and "task seen running" in outcome
    assert events.index("finish-stop") < events.index("start")
    assert events[-1] == "verify-marker"
    assert events.count(("wait", "task-1", sorted(ci_journey.TERMINAL))) == 1


def test_stop_failure_other_than_busy_refusal_fails_closed(monkeypatch):
    def stop_request(events):
        def fail():
            raise driver.RowError("command failed (exit 1): node: lock timeout")
        return fail

    row, events = _busy_row(monkeypatch, stop_request)
    with pytest.raises(driver.RowError, match="lock timeout"):
        row.busy_stop()
    assert "retry-stop" not in events and "start" not in events


def test_main_writes_receipt_and_exits_nonzero_when_a_step_fails(tmp_path, monkeypatch):
    candidate = tmp_path / "candidate.json"
    candidate.write_text(json.dumps({"pinokio": "b" * 40}), encoding="utf-8")
    receipt = tmp_path / "out" / "journey-result.json"
    failing = [dict(name=name, status="fail", detail="boom") if name == "install" else
               dict(name=name, status="pass", detail="ok") for name in driver.STEP_NAMES]
    monkeypatch.setattr(driver, "run_row", lambda row: failing)
    argv = ["--job-id", "pinokio-linux", "--os", "linux", "--candidate", str(candidate),
            "--pinokio-checkout", str(tmp_path / "p"), "--agent-checkout", str(tmp_path / "a"),
            "--app-checkout", str(tmp_path / "app"), "--run-root", str(tmp_path / "run"),
            "--receipt", str(receipt)]
    assert driver.main(argv) == 1
    value = json.loads(receipt.read_text(encoding="utf-8"))
    assert value["pinokio_sha"] == "b" * 40 and value["steps"] == failing


def test_main_rejects_non_sha_candidate(tmp_path):
    candidate = tmp_path / "candidate.json"
    candidate.write_text(json.dumps({"pinokio": "main"}), encoding="utf-8")
    argv = ["--job-id", "pinokio-linux", "--os", "linux", "--candidate", str(candidate),
            "--pinokio-checkout", str(tmp_path), "--agent-checkout", str(tmp_path),
            "--app-checkout", str(tmp_path), "--run-root", str(tmp_path / "run"),
            "--receipt", str(tmp_path / "r.json")]
    with pytest.raises(SystemExit, match="full commit SHA"):
        driver.main(argv)


def test_job_os_map_matches_the_three_hosted_rows():
    assert driver.JOB_OS == {"pinokio-linux": "linux", "pinokio-macos": "macos", "pinokio-windows": "windows"}
    assert driver.STEP_NAMES == ("install", "start_task", "stop_start", "busy_stop_data",
                                 "update_ready_task", "uninstall_data")
    assert driver.SCHEMA == "pinokio-row-v1"


def test_fresh_v2_has_only_install_start_open_and_stop_stages():
    row = FakeRow()
    stages = driver.run_fresh_row(row)
    assert [stage["name"] for stage in stages] == ["install", "start", "open_app", "stop"]
    assert all(stage["status"] == "pass" for stage in stages)


def test_fresh_v2_attempts_real_stop_after_failed_open():
    row = FakeRow(fail_at="open_app")
    stages = driver.run_fresh_row(row)
    assert [stage["name"] for stage in stages] == ["install", "start", "open_app", "stop"]
    assert [stage["status"] for stage in stages] == ["pass", "pass", "fail", "pass"]


def test_fresh_v2_install_requires_frozen_manifest_and_app_pins(tmp_path, monkeypatch):
    import hashlib
    row = driver.Row(job_id="pinokio-linux", os_name="linux", run_root=tmp_path / "run",
                     pinokio=tmp_path / "pinokio", agent=tmp_path / "agent", app_checkout=tmp_path / "app",
                     candidate_sha="a" * 40)
    manifest = row.manifest
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"agent": {"sha": "b" * 40}, "runtime": {"sha": "c" * 40}}))
    candidate = {"app": "d" * 40, "agent": "b" * 40, "runtime": "c" * 40,
                 "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest()}
    row.candidate_path = tmp_path / "candidate.json"
    row.candidate_path.write_text(json.dumps(candidate))
    monkeypatch.setattr(driver.subprocess, "check_output", lambda *_a, **_k: "d" * 40)
    installs = []
    monkeypatch.setattr(row, "launcher_install_action", lambda app_sha: installs.append(app_sha))
    row.data = tmp_path / "data"
    installed_manifest = tmp_path / "version" / "manifest.json"
    installed_manifest.parent.mkdir(parents=True)
    installed_manifest.write_bytes(driver.verify_installed.installer_manifest_bytes(json.loads(manifest.read_text())))
    monkeypatch.setattr(row, "record", lambda: (tmp_path / "data", installed_manifest.parent,
                                                 {"identity": {"release": 14, "managed_by": "pinokio"}}))
    monkeypatch.setattr(driver.verify_installed, "_version_provenance_problems", lambda *_a, **_k: [])
    monkeypatch.setattr(ci_journey, "pack_host_ready_path",
                        lambda **_kwargs: tmp_path / "data" / "runtime" / ci_journey.PACK_HOST_READY)
    row.install_fresh()
    assert installs == [candidate["app"]]
    candidate["runtime"] = "e" * 40
    row.candidate_path.write_text(json.dumps(candidate))
    with pytest.raises(driver.RowError, match="runtime pin"):
        row.install_fresh()


def test_pinokio_pack_host_selection_uses_isolated_owned_roots(tmp_path, monkeypatch):
    home = tmp_path / "home"
    program = tmp_path / "pinokio-home" / "api" / "astrid-row" / "app" / "astrid"
    data = home / ".local" / "share" / "astrid"
    program.mkdir(parents=True)
    data.mkdir(parents=True)
    (program / "install.json").write_text(json.dumps({"owner": "haus.astrid.runtime", "managed_by": "pinokio",
                                                       "data_root": str(data)}), encoding="utf-8")
    selection = data.parent / "astrid-install.json"
    selection.parent.mkdir(parents=True, exist_ok=True)
    selection.write_text(json.dumps({"owner": "haus.astrid.runtime", "program_root": str(program),
                                     "data_root": str(data)}), encoding="utf-8")
    monkeypatch.setattr(ci_journey.sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    selected = ci_journey.pack_host_ready_path(pinokio_row={"home": str(home), "program_root": str(program),
                                                            "data_root": str(data)})
    assert selected == data / "runtime" / ci_journey.PACK_HOST_READY


def test_pinokio_pack_host_selection_rejects_a_different_selected_program(tmp_path, monkeypatch):
    home = tmp_path / "home"
    program = home / "pinokio-home" / "api" / "astrid-row" / "app" / "astrid"
    data = home / ".local" / "share" / "astrid"
    program.mkdir(parents=True)
    data.mkdir(parents=True)
    (program / "install.json").write_text(json.dumps({"owner": "haus.astrid.runtime", "managed_by": "pinokio",
                                                       "data_root": str(data)}), encoding="utf-8")
    selection = data.parent / "astrid-install.json"
    selection.parent.mkdir(parents=True, exist_ok=True)
    selection.write_text(json.dumps({"owner": "haus.astrid.runtime", "program_root": str(home / "other"),
                                     "data_root": str(data)}), encoding="utf-8")
    monkeypatch.setattr(ci_journey.sys, "platform", "linux")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    with pytest.raises(RuntimeError, match="Pinokio selection"):
        ci_journey.pack_host_ready_path(pinokio_row={"home": str(home), "program_root": str(program),
                                                     "data_root": str(data)})


def test_sdk_result_tolerates_only_leading_diagnostic_lines():
    import pytest
    from scripts import ci_journey
    diag = '{"diagnostic": "astrid.remotion_validation_phase", "phase": "owned_probe"}'
    assert ci_journey._sdk_result('{"ok": true}') == {"ok": True}
    assert ci_journey._sdk_result(f'{diag}\n{diag}\n{{"ok": true}}\n') == {"ok": True}
    with pytest.raises(RuntimeError):
        ci_journey._sdk_result('warning: something\n{"ok": true}')
    with pytest.raises(RuntimeError):
        ci_journey._sdk_result('{"other": 1}\n{"ok": true}')


def test_busy_stop_escalates_length_then_stops_right_after_admission(monkeypatch):
    row, events = _busy_row(monkeypatch, lambda events: lambda: events.append("stopped"))
    monkeypatch.setattr(row, "wait_for_state", lambda task_id, wanted, timeout: "succeeded")
    outcome = row.busy_stop()
    submits = [e[1] for e in events if isinstance(e, tuple) and e[0] == "submit"]
    assert submits == list(driver.BUSY_DURATIONS_S) + [driver.BUSY_DURATIONS_S[-1]]
    assert "stopped" in events and "Stop sent right after admission" in outcome


@pytest.mark.parametrize("os_name", ["linux", "macos", "windows"])
def test_uninstall_runs_the_installed_candidate_manifest_never_the_published_one(tmp_path, monkeypatch, os_name):
    """pinokio-windows run 42394700185: a manifest-less uninstall ran production pins.

    The install line fetches astrid.haus/install-manifest.json when no manifest
    is given, so the row's uninstall ran the published Agent and Runtime against
    the candidate's installation instead of the candidate under test.
    """
    app = tmp_path / "app"
    row = driver.Row(job_id=f"pinokio-{os_name}", os_name=os_name, run_root=tmp_path / "run",
                     pinokio=tmp_path / "pinokio", agent=tmp_path / "agent", app_checkout=app,
                     candidate_sha="a" * 40)
    commands = []
    def fake_command(argv, **_kwargs):
        commands.append([str(part) for part in argv])
        return _launcher_update_receipt(version, row.standin) if str(argv[-1]).endswith("update.js") else ""
    version = tmp_path / "version"
    version.mkdir()
    monkeypatch.setattr(row, "record", lambda: (tmp_path / "data", version, {"identity": {"managed_by": "pinokio"}}))
    monkeypatch.setattr(row, "command", fake_command)

    with pytest.raises(driver.RowError, match="installed candidate release"):
        row.uninstall()
    assert not commands
    row.manifest.parent.mkdir(parents=True, exist_ok=True)
    row.manifest.write_text(json.dumps({"release": 1}), encoding="utf-8")
    row.standin.parent.mkdir(parents=True, exist_ok=True)
    row.standin.write_text(json.dumps({"release": 2}), encoding="utf-8")
    (version / "manifest.json").write_text(row.manifest.read_text(encoding="utf-8"), encoding="utf-8")
    row.install_initial()
    (version / "manifest.json").write_text(row.standin.read_text(encoding="utf-8"), encoding="utf-8")
    row.update_install()
    row.uninstall()

    uninstall = commands[-1]
    assert "--uninstall" in uninstall
    assert uninstall[uninstall.index("--manifest") + 1] == str(row.standin)
    assert uninstall[uninstall.index("--root") + 1] == str(row.root)
    # The fresh install has no terminal for setup consent, so it accepts the
    # recommended choices (main run 42420524996). The update is the launcher's
    # own Update action, never a rerun of the installer: no driver-run command
    # names the stand-in manifest.
    first_install, update, uninstall = commands[0], commands[1], commands[-1]
    assert first_install.count("--yes") == 1 and "--uninstall" not in first_install
    assert update[1] == "-e" and update[-1].endswith("update.js")
    assert "--yes" not in uninstall
    standin_installs = [argv for argv in commands if str(row.standin) in argv and "--uninstall" not in argv]
    assert standin_installs == []


def _launcher_update_receipt(version, standin):
    """What the launcher's own Update leaves behind: its installer step installs the stand-in.

    It returns the three-step backend Update receipt the driver validates, so a
    fake command stands in for the launcher's action rather than the installer.
    """
    (version / "manifest.json").write_bytes(Path(standin).read_bytes())
    return json.dumps({"steps": [
        {"kind": "custom", "name": "preflightStop"},
        {"kind": "shell.run", "message": "git pull", "pinokio_environment": True},
        {"kind": "shell.run", "message": "sh install", "pinokio_environment": False}]})


def _release_row(tmp_path, monkeypatch, release):
    """A Row whose App checkout ships a candidate manifest at ``release``.

    The installer and the Pinokio environment are faked; the stand-in is built
    by the real make_standin_release generator, and the fake installer leaves the
    manifest it was given as the installed version's manifest.
    """
    app = tmp_path / "app"
    (app / "public").mkdir(parents=True)
    (app / "public" / "install").write_text("#!/bin/sh\n", encoding="utf-8")
    (app / "public" / "install-manifest.json").write_text(
        json.dumps({"release": release, "pinokio": {"sha": "c" * 40}}), encoding="utf-8")
    pinokio = tmp_path / "pinokio"
    pinokio.mkdir()
    (pinokio / "environment.js").write_text("", encoding="utf-8")
    row = driver.Row(job_id="pinokio-linux", os_name="linux", run_root=tmp_path / "run", pinokio=pinokio,
                     agent=tmp_path / "agent", app_checkout=app, candidate_sha="a" * 40)
    version = tmp_path / "version"
    version.mkdir()
    commands = []

    def fake_command(argv, **_kwargs):
        argv = [str(part) for part in argv]
        commands.append(argv)
        if argv[-1].endswith("update.js"):
            return _launcher_update_receipt(version, row.standin)
        if argv[0] == "node":
            return json.dumps({"HOME": str(row.home)})
        if argv[1].endswith("make_standin_release.py"):
            candidate = json.loads(Path(argv[2]).read_text(encoding="utf-8"))
            out = Path(argv[argv.index("--output") + 1])
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(make_standin_release.canonical_manifest_bytes(
                make_standin_release.make_standin_release(candidate)))
            return ""
        manifest = Path(argv[argv.index("--manifest") + 1])
        (version / "manifest.json").write_bytes(manifest.read_bytes())
        return ""

    monkeypatch.setattr(driver.sys, "platform", "linux")
    monkeypatch.setattr(driver.subprocess, "check_output", lambda *a, **k: "a" * 40 + "\n")
    monkeypatch.setattr(row, "command", fake_command)
    monkeypatch.setattr(row, "record", lambda: (tmp_path / "data", version, {"identity": {"managed_by": "pinokio"}}))
    return row, version, commands


def test_candidate_release_nine_installs_and_standin_is_release_ten(tmp_path, monkeypatch):
    row, version, commands = _release_row(tmp_path, monkeypatch, release=9)
    row.prepare()
    row.install_initial()
    assert read_manifest_release(version) == 9
    assert row.standin.parent.name == "release10"
    row.update_install()
    assert read_manifest_release(version) == 10
    assert json.loads(row.standin.read_text(encoding="utf-8"))["release"] == 10
    # The first install names the candidate manifest; the update is the
    # launcher's own Update action, so no driver-run command names the stand-in.
    installs = [argv[argv.index("--manifest") + 1] for argv in commands if "--manifest" in argv]
    assert installs == [str(row.manifest)]

@pytest.mark.parametrize("bad", [0, "9", True, None])
def test_candidate_release_must_be_an_integer_at_least_one(tmp_path, monkeypatch, bad):
    row, _version, _commands = _release_row(tmp_path, monkeypatch, release=1)
    row.manifest.write_text(json.dumps({"release": bad}), encoding="utf-8")
    with pytest.raises(driver.RowError, match="integer release"):
        row.prepare()


def read_manifest_release(version):
    return json.loads((version / "manifest.json").read_text(encoding="utf-8"))["release"]


REAL_UPDATE_JS = """'use strict';
const app = require('./lib');
module.exports = async () => {
  // A pending transaction is recovered before launcher/editor inputs change.
  // The installed CLI exits after recovery, so the user can retry Update.
  if (app.hasPendingUpdate()) return { run: [app.customStep(app.recoverPendingUpdate)] };
  const mode = app.readInstallMode();
  if (!mode) throw new Error("Astrid isn't fully installed. Choose Reset, then install again.");
  if (mode === 'local') {
    if (!app.validateExistingEditorCheckout()) throw new Error("Astrid's editor files are missing. Choose Reset, then install again.");
    return { run: [
      app.customStep(app.updateLocal),
      { method: 'script.start', params: { uri: 'start.js' } },
    ] };
  }
  // Backend C2 stages its candidate before invoking the final C1 stop fence.
  return { run: [app.customStep(app.preflightStop), app.gitShellStep(app.launcherPullMessage()),
    app.shellStep(app.bootstrapScript('install', undefined, false, true))] };
};
"""


def _launcher_update_row(tmp_path, monkeypatch, *, update_js=None):
    """A real Row whose installation is already the stand-in release and whose launcher is fake.

    The fake launcher is driven by real node: ``pinokio/lib.js`` journals what the
    launcher's own Update action did, and ``pinokio/update.js`` is the pinned
    launcher text unless a malformed action is supplied.
    """
    import os
    import shutil

    if shutil.which("node") is None:
        pytest.skip("node is required to run the launcher's own update.js action")
    app = tmp_path / "app"
    (app / "public").mkdir(parents=True)
    (app / "public" / "install").write_text("#!/bin/sh\n", encoding="utf-8")
    (app / "public" / "install-manifest.json").write_text(
        json.dumps({"release": 9, "pinokio": {"sha": "c" * 40}}), encoding="utf-8")
    row = driver.Row(job_id="pinokio-linux", os_name="linux", run_root=tmp_path / "run",
                     pinokio=tmp_path / "pinokio", agent=tmp_path / "agent", app_checkout=app,
                     candidate_sha="a" * 40)
    row.scratch.mkdir(parents=True)
    row.home.mkdir(parents=True)
    row.standin.parent.mkdir(parents=True, exist_ok=True)
    row.standin.write_text(json.dumps({"release": 10, "pinokio": {"sha": "c" * 40}}), encoding="utf-8")
    launcher = tmp_path / "launcher"
    (launcher / "pinokio").mkdir(parents=True)
    row.launcher = launcher
    row.app_dir = launcher
    # The installation the launcher's installer leaves behind: Release 10 is the
    # current version, selected by a Pinokio-owned record under the isolated HOME.
    data = row.home / ".local" / "share" / "astrid"
    data.mkdir(parents=True)
    row.root.mkdir(parents=True)
    (row.root / "install.json").write_text(json.dumps(
        {"owner": "haus.astrid.runtime", "managed_by": "pinokio", "data_root": str(data)}), encoding="utf-8")
    (row.root / "current").write_text("release10\n", encoding="utf-8")
    version = row.root / "versions" / "release10"
    version.mkdir(parents=True)
    (version / "version.json").write_text(json.dumps(
        {"root": str(version), "identity": {"release": 10, "managed_by": "pinokio"}}), encoding="utf-8")
    (version / "manifest.json").write_bytes(row.standin.read_bytes())
    journal = tmp_path / "launcher-journal.jsonl"
    journal.write_text("", encoding="utf-8")
    (launcher / "pinokio" / "lib.js").write_text("""
'use strict';
const fs = require('node:fs');
const append = (line) => fs.appendFileSync(process.env.UR18A_JOURNAL, JSON.stringify(line) + '\\n');
const quoted = (text) => "'" + text.replace(/'/g, "'\\\\''") + "'";
const echo = (line) => 'echo ' + quoted(JSON.stringify(line)) + ' >> "$UR18A_JOURNAL"';
const STANDIN = %s;
const INSTALL_ARGV = (yes) => ['sh', %s, '--root', %s, '--managed-by', 'pinokio',
  ...(yes ? ['--yes'] : []), '--manifest', STANDIN];
append({lib: 'loaded'});
module.exports = {
  hasPendingUpdate: () => false,
  readInstallMode: () => 'backend',
  customStep: (method) => ({method}),
  preflightStop: async () => { append({step: 'preflight'}); return {safe: true}; },
  launcherPullMessage: () => echo({step: 'pull'}),
  gitShellStep: (message) => ({method: 'shell.run', params: {shell: 'bash', path: __dirname, message,
    env: {ASTRID_PINOKIO_ENVIRONMENT: '1'}}}),
  shellStep: (message) => ({method: 'shell.run', params: {shell: 'bash', path: __dirname, message}}),
  bootstrapScript: (action, _manifest, _deleteData, yes) => echo({step: 'installer', action,
    argv: INSTALL_ARGV(yes), yes: Boolean(yes), manifest: STANDIN}),
  createApp: () => ({})
};
""" % (json.dumps(str(row.standin)), json.dumps(str(app / "public" / "install")), json.dumps(str(row.root))),
        encoding="utf-8")
    (launcher / "pinokio" / "update.js").write_text(
        REAL_UPDATE_JS if update_js is None else "'use strict';\nconst app = require('./lib');\n" + update_js,
        encoding="utf-8")
    row.env.update(os.environ, UR18A_JOURNAL=str(journal))

    def read_journal():
        return [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines() if line.strip()]

    return row, journal, read_journal


def test_update_runs_the_launcher_update_action_not_the_installer(tmp_path, monkeypatch):
    row, journal, read_journal = _launcher_update_row(tmp_path, monkeypatch)
    proof = row.update_install()
    lines = read_journal()
    assert lines[0] == {"lib": "loaded"}
    assert [line["step"] for line in lines[1:]] == ["preflight", "pull", "installer"]
    installer = lines[-1]
    assert installer["yes"] is True and installer["manifest"] == str(row.standin)
    assert "--yes" in installer["argv"] and installer["argv"][-2:] == ["--manifest", str(row.standin)]
    # The proof names the launcher's installer step; it carries the launcher's
    # own consent and the stand-in, not a driver-run installer argv.
    assert proof["action"] == "pinokio/update.js"
    assert proof["steps"] == ["custom", "shell.run", "shell.run"]
    assert "--yes" in proof["installer_message"] and str(row.standin) in proof["installer_message"]
    assert row.published == row.standin
    assert row.data == row.record()[0]


def test_update_fails_closed_if_the_driver_reruns_the_installer_directly(tmp_path, monkeypatch):
    """UR-18a: the update is the launcher's own Update, never a rerun of the installer."""
    row, _journal, read_journal = _launcher_update_row(tmp_path, monkeypatch)

    def boom(*_args, **_kwargs):
        raise AssertionError("the update reran the installer directly")

    monkeypatch.setattr(driver.Row, "install", boom)
    monkeypatch.setattr(driver.Row, "installer_argv", boom)
    row.update_install()
    assert [line["step"] for line in read_journal()[1:]] == ["preflight", "pull", "installer"]


@pytest.mark.parametrize("update_js", [
    "module.exports = async () => ({ run: [app.customStep(app.preflightStop)] });",
    "module.exports = async () => ({ run: [app.customStep(app.preflightStop), "
    "app.shellStep(app.bootstrapScript('install', undefined, false, true))] });",
    "module.exports = async () => ({ run: [app.customStep(app.preflightStop), "
    "app.gitShellStep(app.launcherPullMessage()), "
    "{ method: 'script.start', params: { uri: 'start.js' } }] });",
])
def test_update_rejects_a_launcher_update_action_that_is_not_the_backend_update_composition(
        tmp_path, monkeypatch, update_js):
    row, _journal, _read_journal = _launcher_update_row(tmp_path, monkeypatch, update_js=update_js)
    with pytest.raises(driver.RowError, match="unsupported Pinokio update action"):
        row.update_install()

