import hashlib
import json

import pytest

from scripts import journey_fresh_update as update
from scripts import check_journey_evidence as gate


HOSTED = {"route": "hosted-button", "request": {"method": "POST", "path": "/api/runtime/v1/update",
          "origin": "https://astrid.haus", "content_length": 0, "authorization": False, "cookie": False,
          "status": 202, "operation_id": "a" * 32},
          "served": {"/install-manifest.json": 1, "/install": 1, "/install.ps1": 0},
          "final": {"state": "terminal", "outcome": "updated", "target_release": 2}, "intercept_reverted": True}
# The fresh Linux row's receipt also says the page's own Update now was clicked.
BUTTON = {**HOSTED, "driver": "app-button",
          "request": {**HOSTED["request"], "headers": ["accept", "content-length", "host", "origin", "user-agent"]},
          "page": {"entry": "/tools/video-editor?settings=updates", "offered": True, "clicked": True,
                   "progress_shown": True, "build_sha256": "b" * 64, "served_manifest": 1,
                   "live_result": {"text": "Astrid updated: Release 1 → Release 2", "seconds_after_terminal": 1,
                                   "journey_reloads": 0, "page_navigations": 1}}}


def test_standin_preserves_pins_and_canonical_bytes(tmp_path):
    candidate = {"release": 1, "agent": {"sha": "a"}, "runtime": {"sha": "b"},
                 "tools": {"uv": {"version": "1"}}}
    path, manifest = update.standin(candidate, {"vibecomfy": {"sha": "v"}}, tmp_path)
    assert manifest["release"] == 2
    assert all(manifest[key] == candidate[key] for key in ("agent", "runtime", "tools"))
    assert manifest["vibecomfy"] == {"sha": "v"}
    assert path.read_bytes() == (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()
    assert (tmp_path / "SHA256SUMS").read_text() == f"{hashlib.sha256(path.read_bytes()).hexdigest()}  install-manifest.json\n"


def transition(tmp_path):
    root = tmp_path / "program"
    old = root / "versions/old/version.json"
    new = root / "versions/new/version.json"
    for path in (old, new):
        path.parent.mkdir(parents=True)
        path.write_text("{}")
    (root / "current").write_text("new\n")
    service = {"manager": "systemd-user", "service_path": "/service/astrid.service", "foreground_fallback": False}
    boundary = {"journals": [], "r1_data_root": None, "selection_r1_data_root": None, "r1_data_exists": False}
    return [root, old, new, {"old"}, service, service.copy(), ["astrid.service"],
            ["astrid.service"], boundary, boundary.copy()]


def test_transition_requires_new_current_old_retained_same_label_and_no_boundary(tmp_path):
    args = transition(tmp_path)
    assert update.assert_transition(*args)["new_version"] == "new"
    for index, value in ((3, {"old", "new"}), (5, {"service_path": "other"}),
                         (7, ["astrid.service", "astrid-r1.service"]),
                         (9, {"journals": ["astrid-r1-handoff.json"], "r1_data_root": None, "selection_r1_data_root": None, "r1_data_exists": False})):
        changed = args.copy()
        changed[index] = value
        with pytest.raises(RuntimeError):
            update.assert_transition(*changed)
    (args[0] / "current").write_text("old")
    with pytest.raises(RuntimeError):
        update.assert_transition(*args)
    (args[0] / "current").write_text("new")
    args[1].unlink()
    with pytest.raises(RuntimeError):
        update.assert_transition(*args)


def test_gate_requires_update_and_every_assertion():
    checks = {name: "pass" for name in update.CHECKS}
    receipt = {"status": "pass", "release_from": 1, "release_to": 2, "hosted": BUTTON, "old_version": "old",
               "new_version": "new", "manifest_sha256": "a" * 64, "checks": checks,
               "service": {"service_path": "/service/astrid.service", "foreground_fallback": False},
               "service_names": ["astrid.service"]}
    assert gate.fresh_update_errors("direct-linux-fresh", None)
    assert not gate.fresh_update_errors("direct-linux-fresh", receipt)
    for key in checks:
        checks[key] = "not-run"
        assert gate.fresh_update_errors("direct-linux-fresh", receipt)
        checks[key] = "pass"
    receipt["new_version"] = "old"
    assert gate.fresh_update_errors("direct-linux-fresh", receipt)


def test_standin_follows_the_candidate_release_not_a_fixed_one(tmp_path):
    candidate = {"release": 7, "agent": {"sha": "a"}, "runtime": {"sha": "b"}, "tools": {}}
    _, manifest = update.standin(candidate, {"vibecomfy": {"sha": "v"}}, tmp_path)
    assert manifest["release"] == 8
    for bad in ({}, {"release": True}, {"release": -1}, {"release": "1"}):
        with pytest.raises(RuntimeError, match="integer release"):
            update.standin(bad, {"vibecomfy": {"sha": "v"}}, tmp_path)


def setup_fresh_update(monkeypatch, tmp_path, baseline, hosted_record):
    root, old_path, new_path, versions, service, _, names, _, boundary, _ = transition(tmp_path)
    data = tmp_path / "data"
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    installed = {"release": baseline, "agent": {"sha": "a"}, "runtime": {"sha": "b"},
                 "tools": {}, "vibecomfy": {"sha": "v"}}
    (old_path.parent / "manifest.json").write_text(json.dumps(installed))
    old = {"root": str(old_path.parent), "python": "/installed/python",
           "identity": {"release": baseline, "managed_by": None}}
    new = {"root": str(new_path.parent), "identity": {"release": baseline + 1, "managed_by": None}}
    # Model a new version being created by the update worker, not before it.
    import shutil
    shutil.rmtree(new_path.parent)
    calls = []
    def hosted_update(**kwargs):
        calls.append(("hosted", kwargs))
        new_path.parent.mkdir()
        new_path.write_text("{}")
        (new_path.parent / "manifest.json").write_bytes(kwargs["manifest"])
        return hosted_record
    monkeypatch.setattr(update.hosted, "run_hosted_update", hosted_update)
    monkeypatch.setattr(update.journey, "bootstrap", lambda *a: pytest.fail("the journey must not run the bootstrap itself"))
    monkeypatch.setattr(update.journey, "verify", lambda mode, *a, **kw: calls.append(("verify", mode)) or evidence / "observe.json")
    monkeypatch.setattr(update.journey, "wait_ready", lambda *a, **kw: calls.append(("ready",)))
    monkeypatch.setattr(update.journey, "installation", lambda *a: (new_path, data, new))
    monkeypatch.setattr(update.journey, "selected_tuple", lambda *a: None)
    health = iter(({"runtime_instance_id": "runtime-before", "identity": {"release": baseline}},
                   {"runtime_instance_id": "runtime-after", "identity": {"release": baseline + 1}}))
    monkeypatch.setattr(update.journey, "healthy", lambda *a: next(health))
    monkeypatch.setattr(update.journey, "assert_content", lambda *a: calls.append(("content",)))
    monkeypatch.setattr(update.journey, "sentinel_alive", lambda *a: True)
    monkeypatch.setattr(update.journey, "task", lambda *a, **kw: calls.append(("task", kw["create_project"])))
    monkeypatch.setattr(update, "active_service", lambda *a: service)
    monkeypatch.setattr(update, "service_names", lambda *a: names)
    monkeypatch.setattr(update, "boundary_state", lambda *a: boundary)
    return calls, (root, data, evidence, tmp_path, installed, old_path, old, "project",
                   tmp_path / "marker", "digest", object(), "birth", {})


@pytest.mark.parametrize("baseline", [1, 7])
def test_execute_posts_the_hosted_update_and_checks_post_update(monkeypatch, tmp_path, baseline):
    from types import SimpleNamespace

    calls, args = setup_fresh_update(monkeypatch, tmp_path, baseline, {"route": "hosted-button"})
    root, data, evidence, *_, result = args
    update.execute(SimpleNamespace(shell="sh", job_id="direct-macos-fresh"), *args)
    assert result["update"]["status"] == "pass"
    assert (result["update"]["release_from"], result["update"]["release_to"]) == (baseline, baseline + 1)
    assert result["update"]["hosted"] == {"route": "hosted-button"}
    assert all(value == "pass" for value in result["update"]["checks"].values())
    names = [call[0] for call in calls]
    assert names.count("hosted") == 1
    request = calls[names.index("hosted")][1]
    assert request["python"] == "/installed/python" and request["app"] == tmp_path
    assert request["door_base"] == update.journey.HEALTH_URL and request["root"] == root
    assert request["dist"] is None  # macOS sends the page's request itself
    assert json.loads(request["manifest"])["release"] == baseline + 1
    assert request["manifest"] == (evidence / "fresh-update-standin" / "install-manifest.json").read_bytes()
    assert names.index("verify") < names.index("hosted")
    assert calls.index(("verify", "update")) < calls.index(("task", False))


def test_execute_rejects_a_baseline_that_is_not_the_candidate_release(monkeypatch, tmp_path):
    from types import SimpleNamespace

    root, old_path, new_path, _, service, _, names, _, boundary, _ = transition(tmp_path)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    (old_path.parent / "manifest.json").write_text(json.dumps({"release": 7}))
    old = {"root": str(old_path.parent), "python": "/p", "identity": {"release": 6, "managed_by": None}}
    monkeypatch.setattr(update.hosted, "run_hosted_update", lambda **kw: pytest.fail("must not post"))
    result = {}
    with pytest.raises(RuntimeError, match="not direct release 7"):
        update.execute(SimpleNamespace(shell="sh"), root, tmp_path / "data", evidence, tmp_path, {"release": 7},
                       old_path, old, "project", tmp_path / "marker", "digest", object(), "birth", result)
    assert result["update"]["status"] == "fail"


@pytest.mark.parametrize("published", [0, 1, 7])
def test_gate_reads_the_published_release_from_the_row_and_expects_exactly_one_more(published):
    hosted = {**BUTTON, "final": {**HOSTED["final"], "target_release": published + 1}}
    checks = {name: "pass" for name in update.CHECKS}
    receipt = {"status": "pass", "release_from": published, "release_to": published + 1, "hosted": hosted,
               "old_version": "old", "new_version": "new", "manifest_sha256": "a" * 64, "checks": checks,
               "service": {"service_path": "/service/astrid.service", "foreground_fallback": False},
               "service_names": ["astrid.service"]}
    assert not gate.fresh_update_errors("direct-linux-fresh", receipt)
    for bad in (published, published + 2, True):
        assert gate.fresh_update_errors("direct-linux-fresh", {**receipt, "release_to": bad})
    # The Runtime's own status must agree, the request must be the credential-free POST, and the intercept reverted.
    for change in ({"final": {**hosted["final"], "target_release": published + 2}},
                   {"request": {**hosted["request"], "authorization": True}},
                   {"served": {**hosted["served"], "/install-manifest.json": 0}},
                   {"intercept_reverted": False}):
        assert gate.fresh_update_errors("direct-linux-fresh", {**receipt, "hosted": {**hosted, **change}})
    assert gate.fresh_update_errors("direct-linux-fresh", {k: v for k, v in receipt.items() if k != "hosted"})


def fresh_receipt(hosted):
    checks = {name: "pass" for name in update.CHECKS}
    return {"status": "pass", "release_from": 1, "release_to": 2, "hosted": hosted, "old_version": "old",
            "new_version": "new", "manifest_sha256": "a" * 64, "checks": checks,
            "service": {"service_path": "/service/astrid.service", "foreground_fallback": False},
            "service_names": ["astrid.service"]}


def test_only_the_fresh_linux_row_must_be_the_clicked_button():
    assert update.HOSTED_BUTTON_JOB_IDS == {"direct-linux-fresh"}
    # The direct request still passes on macOS, and no longer on Linux.
    assert not gate.fresh_update_errors("direct-macos-fresh", fresh_receipt(HOSTED))
    assert any("clicked in a browser" in e for e in gate.fresh_update_errors("direct-linux-fresh", fresh_receipt(HOSTED)))
    assert not gate.fresh_update_errors("direct-linux-fresh", fresh_receipt(BUTTON))
    assert not gate.fresh_update_errors("direct-macos-fresh", fresh_receipt(BUTTON))


@pytest.mark.parametrize("change, message", [
    ({"driver": "door-request"}, "clicked in a browser"),
    ({"page": {**BUTTON["page"], "clicked": False}}, "clicked in a browser"),
    ({"page": {**BUTTON["page"], "served_manifest": 0}}, "did not read the stand-in"),
    ({"page": {**BUTTON["page"], "served_manifest": True}}, "did not read the stand-in"),
    ({"page": {**BUTTON["page"], "build_sha256": "x"}}, "build identity"),
    ({"request": {**BUTTON["request"], "headers": [*BUTTON["request"]["headers"], "cookie"]}}, "carry a credential"),
    ({"request": {**BUTTON["request"], "headers": None}}, "headers are absent"),
    ({"request": {**BUTTON["request"], "content_length": None}}, "credential-free POST"),
])
def test_the_button_receipt_needs_every_piece_of_the_click(change, message):
    errors = gate.fresh_update_errors("direct-linux-fresh", fresh_receipt({**BUTTON, **change}))
    assert any(message in error for error in errors), errors


@pytest.mark.parametrize("message", ["Astrid updated: Release 1 → Release 2", "Astrid updated. Reload to continue."])
def test_the_button_gate_accepts_the_versioned_and_release14_completion_messages(message):
    receipt = fresh_receipt({**BUTTON, "page": {**BUTTON["page"], "live_result": {
        "text": message, "seconds_after_terminal": 1, "journey_reloads": 0, "page_navigations": 1}}})
    assert not gate.fresh_update_errors("direct-linux-fresh", receipt)


def test_the_button_gate_rejects_unrecognized_completion_text():
    hosted = {**BUTTON, "page": {**BUTTON["page"], "live_result": {
        "text": "Update complete", "seconds_after_terminal": 1, "journey_reloads": 0, "page_navigations": 1}}}
    assert any("completion message" in error for error in
               gate.fresh_update_errors("direct-linux-fresh", fresh_receipt(hosted)))


def test_the_linux_row_needs_the_hosted_build_and_macos_does_not(tmp_path, monkeypatch):
    monkeypatch.delenv(update.DIST_ENV, raising=False)
    assert update.hosted_dist("direct-macos-fresh") is None
    with pytest.raises(RuntimeError, match="needs its build"):
        update.hosted_dist("direct-linux-fresh")
    monkeypatch.setenv(update.DIST_ENV, str(tmp_path))
    with pytest.raises(RuntimeError, match="needs its build"):
        update.hosted_dist("direct-linux-fresh")
    (tmp_path / "index.html").write_text("<!doctype html>")
    assert update.hosted_dist("direct-linux-fresh") == tmp_path


def test_execute_hands_the_linux_row_the_hosted_build_before_anything_runs(monkeypatch, tmp_path):
    from types import SimpleNamespace

    monkeypatch.delenv(update.DIST_ENV, raising=False)
    monkeypatch.setattr(update.hosted, "run_hosted_update", lambda **kw: pytest.fail("must not update"))
    monkeypatch.setattr(update.journey, "read_json", lambda *a: pytest.fail("must stop before reading the install"))
    result = {}
    with pytest.raises(RuntimeError, match="needs its build"):
        update.execute(SimpleNamespace(shell="sh", job_id="direct-linux-fresh"), tmp_path, tmp_path, tmp_path, tmp_path,
                       {"release": 1}, tmp_path / "v.json", {"root": str(tmp_path)}, "p", tmp_path, "d", object(), "b", result)
    assert result["update"]["status"] == "fail"


def updater_fixture(tmp_path, monkeypatch):
    import subprocess
    from tests.test_journey_update_receipts import updater_cleanup
    root, data, groups = tmp_path / "program", tmp_path / "data", tmp_path / "cgroup"
    root.mkdir(exist_ok=True)
    uid = "1001"
    monkeypatch.setattr(update.os, "getuid", lambda: int(uid), raising=False)
    proof = updater_cleanup(root=str(root), data=str(data), uid=uid)
    manager = proof["manager"]
    scope = groups / proof["process_scope"]["manager"].lstrip("/")
    scope.mkdir(parents=True)
    (scope / "cgroup.controllers").touch()
    proof["job"]["platform"]["command"] = ["private-worker-args"]
    (root / "install.json").write_text(json.dumps({"update_job": proof["job"]}))
    record = {"request": {"operation_id": "e" * 32, "status": 202},
              "final": {"operation_id": "e" * 32, "state": "terminal", "outcome": "updated",
                        "cleanup_status": "pending"},
              "terminal_observed_ns": 101_000_000_000}
    calls = []

    def show(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, manager["returncode"], manager["stdout"], manager["stderr"])

    monkeypatch.setattr(update.subprocess, "run", show)
    return record, root, data, groups, scope, manager, calls


def test_observe_final_updater_cleanup(tmp_path, monkeypatch):
    record, root, data, groups, scope, manager, calls = updater_fixture(tmp_path, monkeypatch)
    update.observe_final_updater_cleanup(record, root, data, first_operation="a" * 32, cgroups=groups)
    unit = "astrid-update-" + "e" * 32 + ".service"
    assert len(calls) == 1 and calls[0][:4] == ["systemctl", "--user", "show", unit]
    proof = json.loads(json.dumps(record))["updater_cleanup"]
    assert proof["manager"]["read_ns"] > record["terminal_observed_ns"]
    assert proof["manager"]["stdout"] == manager["stdout"]
    assert proof["manager"]["returncode"] == 1 and proof["manager"]["stderr"] == ""
    assert proof["job"]["cleanup_status"] == "deferred"
    assert proof["job"]["platform"]["unit"] == unit and "private-worker-args" not in json.dumps(record)
    assert proof["process_scope"]["groups"] == []


def test_final_updater_checks_descendants_even_without_main_pid(tmp_path, monkeypatch):
    record, root, data, groups, scope, manager, calls = updater_fixture(tmp_path, monkeypatch)
    group = scope / "app.slice" / manager["unit"]
    group.mkdir(parents=True)
    events = group / "cgroup.events"
    events.write_text("populated 1\nfrozen 0\n")
    with pytest.raises(ValueError, match="still populated"):
        update.observe_final_updater_cleanup(record, root, data, cgroups=groups)
    assert record["updater_cleanup"]["process_scope"]["groups"][0]["events"] == events.read_text()
    events.write_text("populated 0\nfrozen 0\n")
    manager["returncode"] = 0
    manager["stdout"] = manager["stdout"].replace("not-found", "loaded").replace(
        "ControlGroup=", "ControlGroup=/" + str(group.relative_to(groups)))
    with pytest.raises(ValueError, match="ambiguous"):
        update.observe_final_updater_cleanup(record, root, data, cgroups=groups)
    manager["stdout"] = manager["stdout"].replace("Transient=no", "Transient=yes")
    update.observe_final_updater_cleanup(record, root, data, cgroups=groups)
    other = scope / "other.slice" / manager["unit"]
    other.mkdir(parents=True)
    (other / "cgroup.events").write_text("populated 0\n")
    with pytest.raises(ValueError, match="ambiguous"):
        update.observe_final_updater_cleanup(record, root, data, cgroups=groups)


@pytest.mark.parametrize("field", ["first", "terminal", "job", "unit", "owner", "root", "log", "not-terminal"])
def test_final_updater_does_not_query_unowned_unit(tmp_path, monkeypatch, field):
    record, root, data, groups, scope, manager, calls = updater_fixture(tmp_path, monkeypatch)
    marker = root / "install.json"
    job = json.loads(marker.read_text())["update_job"]
    first = "a" * 32
    if field == "first":
        first = record["request"]["operation_id"]
    elif field == "terminal":
        record["final"]["operation_id"] = first
    elif field == "not-terminal":
        record["final"]["state"] = "active"
    elif field == "job":
        job["operation_id"] = first
    elif field == "unit":
        job["platform"]["unit"] = "astrid-update-" + first + ".service"
    elif field == "owner":
        job["platform"]["user"] = "1234"
    elif field == "root":
        job["program_root"] = "/foreign/program"
    elif field == "log":
        job["platform"]["log_path"] = "/foreign/log"
    marker.write_text(json.dumps({"update_job": job}))
    with pytest.raises(ValueError):
        update.observe_final_updater_cleanup(record, root, data, first_operation=first, cgroups=groups)
    assert not calls


def test_final_updater_refuses_unavailable_reads(tmp_path, monkeypatch):
    record, root, data, groups, scope, manager, calls = updater_fixture(tmp_path, monkeypatch)
    with pytest.raises(OSError):
        update.observe_final_updater_cleanup(record, root, data, cgroups=tmp_path / "missing")
    monkeypatch.setattr(update.subprocess, "run", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("bus unavailable")))
    with pytest.raises(OSError, match="bus unavailable"):
        update.observe_final_updater_cleanup(record, root, data, cgroups=groups)
    assert update.receipts.updater_cleanup_errors(record)


@pytest.mark.parametrize("lost", [False, True])
def test_linux_fresh_requires_retained_updater_observation(tmp_path, monkeypatch, lost):
    from types import SimpleNamespace

    record, root, data, groups, scope, manager, reads = updater_fixture(tmp_path, monkeypatch)
    del record["terminal_observed_ns"]
    calls, args = setup_fresh_update(monkeypatch, tmp_path, 7, record)
    (tmp_path / "index.html").touch()
    monkeypatch.setenv(update.DIST_ENV, str(tmp_path))
    observer = update.observe_final_updater_cleanup

    def observe(hosted_record, installed_root, installed_data):
        assert calls[-1] == ("task", False)
        observer(hosted_record, installed_root, installed_data, cgroups=groups)

    monkeypatch.setattr(update, "observe_final_updater_cleanup", observe)
    options = SimpleNamespace(shell="sh", job_id="direct-linux-fresh")
    result = args[-1]
    if lost:
        monkeypatch.setattr(update.journey, "write_json", lambda path, value: path.write_text("{}"))
        with pytest.raises(ValueError, match="lost or replaced"):
            update.execute(options, *args)
        assert result["update"]["status"] == "fail"
        return
    update.execute(options, *args)
    assert result["update"]["status"] == "pass" and len(reads) == 1
    saved = json.loads((args[2] / "update-job-record.json").read_text())
    assert saved["operation_id"] == record["request"]["operation_id"]
    assert saved["manager"]["read_ns"] > saved["terminal_observed_ns"]
    assert saved["process_scope"] == record["updater_cleanup"]["process_scope"]
    assert not update.receipts.updater_cleanup_errors(result["update"]["hosted"])
