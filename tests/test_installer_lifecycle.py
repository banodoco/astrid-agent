"""Lifecycle coverage for reinstalling a kept workspace and installed doctor."""

import importlib
import json
import os
import runpy
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.installer.core import (
    Installer,
    RuntimeOperationError,
    VerificationError,
    Version,
    current,
    is_lifecycle_refusal,
    read_json,
    switch,
    write_json,
)
from astrid.installer.service import LABEL, install_selection
from astrid.installer.support import FAILURE_MESSAGE, HELP_MESSAGE
from astrid.sdk import storage_root


def test_runtime_commands_do_not_inject_rejected_render_startup_overrides(tmp_path, monkeypatch):
    from astrid.installer.backend import Backend

    monkeypatch.delenv("PYTHONUTF8", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    backend = Backend(tmp_path, tmp_path / "install.log", Path(sys.executable))
    environment = json.loads(backend.run([
        sys.executable, "-I", "-c",
        "import json,os; print(json.dumps({key: os.environ[key] for key in "
        "('HOME','PYTHONUTF8','PYTHONIOENCODING') if key in os.environ}))",
    ]))

    assert environment["PYTHONIOENCODING"] == "utf-8"
    assert environment["HOME"] == str(tmp_path)


class LifecycleBackend:
    def __init__(self, root: Path, data: Path, *, reinstallable: bool = True):
        self.root, self.data = root, data
        self.service = SimpleNamespace(system="linux", home=root / "fake-home",
                                       path=root / "fake-service" / "astrid.service",
                                       selection=root / "fake-service" / "selection.json")
        self.old = None
        self.reinstallable_value = reinstallable
        self.calls: list[tuple] = []
        self.candidate = None
        self.staged_manifest = None
        self.sync_failure = False
        self.restart_required_value = False

    def source_checkout_ownership(self, _data, _version):
        return False

    def existing(self, _data):
        return self.old

    def has_workspace(self, data):
        return (data / "runtime" / "catalog.json").is_file()

    def reinstallable(self, data):
        self.calls.append(("reinstallable", data))
        return self.reinstallable_value

    def stage(self, manifest, root, _data):
        self.calls.append(("stage",))
        self.staged_manifest = manifest
        folder = root / "versions" / "candidate"
        folder.mkdir(parents=True)
        self.candidate = Version(folder, folder / "py/bin/python", folder / "profile.json", {},
                                release=manifest.get("release", 1))
        self.candidate.python.parent.mkdir(parents=True)
        self.candidate.python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        write_json(folder / "version.json", self.candidate.document())
        return self.candidate

    def run(self, argv, **_kwargs):
        assert "inspect_canonical_schema" in argv[5]
        return __import__("json").dumps({"identity": {"version": 29}, "target": 33})

    def validate_candidate(self, version, _data, _realm):
        self.calls.append(("validate_candidate", version))

    def attach_existing(self, version, data):
        self.calls.append(("attach", version, data))
        return {"realm_id": "kept-realm", "realm_root": str(data / "runtime/realms/kept-realm")}

    def workspace(self, *_args):
        return {"realm_id": "kept-realm", "realm_root": str(self.data / "runtime/realms/kept-realm")}

    def backup(self, *_args):
        self.calls.append(("backup",))
        return {"root": str(self.root / "backups" / "kept")}

    def upgrade(self, version, data):
        self.calls.append(("upgrade", version, data))

    def create(self, *_args):
        self.calls.append(("create",))
        return {"realm_id": "new-realm"}

    def register(self, version, data):
        self.calls.append(("register", version, data))

    def start(self, version, data):
        self.calls.append(("start", version, data))

    def verify(self, version, data, realm_id, *, timeout=90):
        self.calls.append(("verify", version, data, realm_id))

    def restart_required(self):
        self.calls.append(("restart_required",))
        return self.restart_required_value

    def sync_skills(self, version):
        self.calls.append(("sync_skills", version))
        if self.sync_failure:
            raise RuntimeError("sync failed")

    def finish(self, old, new, backup):
        self.calls.append(("finish", old, new, backup))

    def open(self):
        self.calls.append(("open",))

    def doctor(self, version, data, bundle):
        self.calls.append(("doctor", version, data, bundle))
        return bundle

    def stop(self, version, data):
        self.calls.append(("stop", version, data))

    def preflight_stop(self, data):
        self.calls.append(("preflight_stop", data))

    def unregister(self):
        self.calls.append(("unregister",))

    def remove(self, root, data, *, delete_data):
        self.calls.append(("remove", root, data, delete_data))
        return []

def test_reinstall_attaches_kept_realm_without_creating_another(tmp_path):
    root, data = tmp_path / "program", tmp_path / "data"
    catalog = data / "runtime" / "catalog.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text(json.dumps({"selected_realm_id": "kept-realm"}), encoding="utf-8")
    realm = data / "runtime" / "realms" / "kept-realm"
    realm.mkdir(parents=True)
    sentinel = realm / "kept.bin"
    sentinel.write_bytes(b"keep")
    backend = LifecycleBackend(root, data)

    Installer(root, data, backend, say=lambda _line: None).run("install", {})

    assert [call[0] for call in backend.calls] == [
        "reinstallable", "stage", "attach", "register", "start", "verify", "sync_skills", "finish", "open"
    ]
    assert not any(call[0] == "create" for call in backend.calls)
    assert backend.calls[5][3] == "kept-realm"
    assert sentinel.read_bytes() == b"keep"


def test_fresh_install_runs_skills_sync_after_verify(tmp_path):
    root, data = tmp_path / "program", tmp_path / "data"
    backend = LifecycleBackend(root, data)

    Installer(root, data, backend, say=lambda _line: None).run("install", {})

    names = [call[0] for call in backend.calls]
    assert names.index("verify") < names.index("sync_skills") < names.index("finish")


def test_reinstall_without_sandbox_rewrites_setting_after_sandbox_install(tmp_path):
    from runtime_protocol import process_control

    from astrid.installer.backend import Backend

    root, data = tmp_path / "program", tmp_path / "data"
    support = data / "runtime"
    support.mkdir(parents=True)
    realm = {"realm_id": "kept-realm", "realm_root": str(data / "runtime/realms/kept-realm")}

    for expected in ("sandbox", "strict"):
        backend = Backend.__new__(Backend)
        backend.service = SimpleNamespace(system="linux", home=root / "fake-home",
                                          path=root / "fake-service" / "astrid.service",
                                          selection=root / "fake-service" / "selection.json")
        backend.process_control = expected
        calls = []
        version_root = root / "versions" / "candidate"

        def stage(_manifest, _root, _data):
            version_root.mkdir(parents=True)
            version = Version(version_root, version_root / "py/bin/python", version_root / "profile.json", {})
            version.python.parent.mkdir(parents=True)
            version.python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            write_json(version_root / "version.json", version.document())
            return version

        def runtime(_version, _data, *args, **_kwargs):
            calls.append(args)
            if args[:2] == ("workspace", "inspect"):
                return realm
            assert args[:2] == ("workspace", "attach")
            setting = args[args.index("--process-control") + 1]
            process_control.write_setting(support, setting)
            return realm

        backend.existing = lambda _data: None
        backend.has_workspace = lambda _data: True
        backend.reinstallable = lambda _data: True
        backend.stage = stage
        backend.runtime = runtime
        backend.register = lambda *_args: None
        backend.start = lambda *_args: None
        backend.verify = lambda *_args, **_kwargs: None
        backend.sync_skills = lambda *_args: None
        backend.finish = lambda *_args: None
        backend.open = lambda: None

        Installer(root, data, backend, say=lambda _line: None).run("install", {})

        assert calls[-1][-2:] == ("--process-control", expected)
        assert process_control.read_setting(support) == expected
        (root / "current").unlink()
        shutil.rmtree(version_root)


def test_upgrade_runs_skills_sync_after_verify(tmp_path):
    root, data = tmp_path / "program", tmp_path / "data"
    old_root = root / "versions" / "old"
    old_root.mkdir(parents=True)
    old = Version(old_root, old_root / "py/bin/python", old_root / "profile.json", {}, release=1)
    old.python.parent.mkdir(parents=True)
    old.python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    write_json(old_root / "version.json", old.document())
    backend = LifecycleBackend(root, data)
    backend.old = old

    Installer(root, data, backend, say=lambda _line: None).run("update", {})

    names = [call[0] for call in backend.calls]
    assert names.index("stage") < names.index("validate_candidate") < names.index("stop")
    assert names.index("stop") < names.index("backup") < names.index("upgrade")
    assert names.index("upgrade") < names.index("verify") < names.index("sync_skills") < names.index("finish")


@pytest.mark.parametrize("operation", ["fresh", "update", "repair-restart"])
def test_starting_a_version_waits_as_long_as_runtime_up_for_readiness(tmp_path, operation):
    from astrid.installer.core import RUNTIME_READY_TIMEOUT

    if operation == "fresh":
        root, data = tmp_path / "program", tmp_path / "data"
        backend = LifecycleBackend(root, data)
    else:
        root, data, _old, backend = _installed_lifecycle_backend(tmp_path, release=10)
    timeouts = []

    def verify(version, workspace, realm_id, *, timeout=90, **_kwargs):
        backend.calls.append(("verify", version, workspace, realm_id))
        timeouts.append(timeout)
        if operation == "repair-restart" and len(timeouts) == 1:
            raise VerificationError("restart required")

    backend.verify = verify
    if operation == "update":
        Installer(root, data, backend, say=lambda _line: None).run("update", {"release": 11})
    else:
        Installer(root, data, backend, say=lambda _line: None).run("install", {"release": 10})

    assert RUNTIME_READY_TIMEOUT == 180
    # A repair first probes the running version briefly; every verify after a
    # start waits as long as `astrid-runtime up/restart` does.
    started = timeouts[1:] if operation == "repair-restart" else timeouts
    assert started and set(started) == {RUNTIME_READY_TIMEOUT}


def test_staged_journal_publication_failure_keeps_old_owner_running(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    installer = Installer(root, data, backend, say=lambda _line: None)
    save_update = installer._save_update

    def fail_staged(transaction, step, **details):
        if step == "staged":
            raise OSError("staged journal write failed")
        save_update(transaction, step, **details)

    installer._save_update = fail_staged
    with pytest.raises(OSError, match="staged journal write failed"):
        installer.run("update", {})

    assert [call[0] for call in backend.calls] == ["stage", "validate_candidate"]
    assert current(root) == old
    assert read_json(root / "update-transaction.json") == {}


def test_service_admission_publication_precedes_first_transaction_stop(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    backend.publish_launch_admission = lambda version, _data: backend.calls.append(
        ("publish_launch_admission", version)
    )

    Installer(root, data, backend, say=lambda _line: None).run("update", {})

    names = [call[0] for call in backend.calls]
    assert names.index("publish_launch_admission") < names.index("stop")
    assert backend.calls[names.index("publish_launch_admission")][1] == old


def test_service_admission_publication_failure_aborts_before_first_stop(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    calls = []

    def fail_publication(version, _data):
        calls.append(("publish_launch_admission", version))
        raise OSError("service admission publication failed")

    backend.publish_launch_admission = fail_publication
    with pytest.raises(OSError, match="service admission publication failed"):
        Installer(root, data, backend, say=lambda _line: None).run("update", {})

    transaction = read_json(root / "update-transaction.json")
    assert transaction["step"] == "staged"
    assert transaction["old"] == old.document()
    assert current(root) == old
    assert calls == [("publish_launch_admission", old)]
    assert [call[0] for call in backend.calls] == ["stage", "validate_candidate"]


def test_recovery_admission_publication_failure_leaves_pending_journal_and_backup(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    candidate = backend.stage({}, root, data)
    realm = backend.workspace(old, data)
    backup = {"root": str(root / "backups" / "retained")}
    journal = {
        "format": "astrid-install-update/v1", "operation_id": "1" * 32,
        "transaction_kind": "migration", "step": "backed_up", "data_root": str(data),
        "old": old.document(), "candidate": candidate.document(), "realm": realm,
        "backup": backup,
    }
    write_json(root / "update-transaction.json", journal)
    before = (root / "update-transaction.json").read_bytes()
    calls = []

    def fail_publication(version, _data):
        calls.append(("publish_launch_admission", version))
        raise OSError("service admission publication failed")

    backend.publish_launch_admission = fail_publication
    with pytest.raises(OSError, match="service admission publication failed"):
        Installer(root, data, backend, say=lambda _line: None)._recover_update()

    assert (root / "update-transaction.json").read_bytes() == before
    assert read_json(root / "update-transaction.json")["backup"] == backup
    assert current(root) == old
    assert calls == [("publish_launch_admission", old)]
    assert not any(call[0] in {"stop", "restore", "register", "start"} for call in backend.calls)


def test_switched_journal_publication_failure_rolls_back_selected_candidate(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    backend.backup = lambda *_args: backend.calls.append(("backup",)) or {
        "root": str(root / "backups" / "retained")
    }
    backend.restore = lambda *_args: backend.calls.append(("restore",))
    installer = Installer(root, data, backend, say=lambda _line: None)
    save_update = installer._save_update

    def fail_switched(transaction, step, **details):
        if step == "switched":
            assert current(root) == backend.candidate
            raise OSError("switched journal write failed")
        save_update(transaction, step, **details)

    installer._save_update = fail_switched
    with pytest.raises(OSError, match="switched journal write failed"):
        installer.run("update", {})

    assert current(root) == old
    assert [call[0] for call in backend.calls] == [
        "stage", "validate_candidate", "stop", "backup", "upgrade", "stop",
        "stop", "restore", "register", "start", "verify",
    ]
    assert read_json(root / "update-transaction.json")["step"] == "rolled_back"


@pytest.mark.parametrize("category", ["busy", "timeout", "identity"])
def test_runtime_stop_report_preserves_details_and_only_lifecycle_refusal_skips_rollback(tmp_path, category):
    root, data = tmp_path / "program", tmp_path / "data"
    folder = root / "versions" / "old"
    folder.mkdir(parents=True)
    old = Version(folder, folder / "py/bin/python", folder / "profile.json", {}, release=1)
    old.python.parent.mkdir(parents=True)
    old.python.write_text("python")
    write_json(folder / "version.json", old.document())
    switch(root, old)
    backend = LifecycleBackend(root, data)
    backend.old = old
    details = {"kind": category, "blockers": [{"task_id": "task-1", "state": "running"}]}

    if category == "busy":
        details["safe"] = False

    def refuse(*_):
        transaction = read_json(root / "update-transaction.json")
        assert transaction["step"] == "stopping"
        assert transaction["candidate"]["root"] == str(root / "versions" / "candidate")
        backend.calls.append(("stop", old, data))
        raise RuntimeOperationError("Astrid is busy (1 tasks running). Try again when they finish.",
                                    details=details)

    backend.stop = refuse
    installer = Installer(root, data, backend, say=lambda _line: None)
    published_steps = []
    save_update = installer._save_update

    def observe_save(transaction, step, **details):
        published_steps.append(step)
        save_update(transaction, step, **details)

    installer._save_update = observe_save

    original_refuse = backend.stop

    def assert_staged_then_refuse(*args):
        assert published_steps[:2] == ["staged", "stopping"]
        return original_refuse(*args)

    backend.stop = assert_staged_then_refuse
    with pytest.raises(RuntimeError) as raised:
        installer.run("update", {})

    if category != "busy":
        assert raised.value.__cause__.details == details
        assert current(root) == old
        assert [call[0] for call in backend.calls] == ["stage", "validate_candidate", "stop", "stop"]
        assert read_json(root / "update-transaction.json")["step"] == "stopping"
        return
    assert raised.value.details == details
    assert current(root) == old
    assert [call[0] for call in backend.calls] == ["stage", "validate_candidate", "stop"]
    transaction = read_json(root / "update-transaction.json")
    assert transaction["step"] == "complete"
    assert transaction["outcome"] == "stop_refused"


@pytest.mark.parametrize("operation", ["update", "restart-repair", "recovery"])
def test_legacy_terminal_survives_public_install_final_stop_refusal(tmp_path, monkeypatch, operation):
    from astrid.installer import launcher

    root, data = tmp_path / "program", tmp_path / "data"
    folder = root / "versions" / "old"
    legacy = {"root": str(folder), "python": sys.executable,
              "profile": str(folder / "profile.json"), "env": {}}
    write_json(folder / "version.json", legacy)
    write_json(folder / "manifest.json", {"release": 0})
    marker = {"owner": LABEL, "data_root": str(data), "preferences": {"open": False}}
    write_json(root / "install.json", marker)
    (root / "current").write_text("old\n", encoding="utf-8")
    # Generate the retained pre-X6 command, rather than pre-stamping the legacy
    # record to make the new runner accept it. Production has no such fallback.
    with monkeypatch.context() as retained:
        retained.setattr(launcher, "_RUNNER", (
            Path(__file__).parent / "fixtures" / "installer_legacy_runner.py"
        ).read_text(encoding="utf-8"))
        terminal, runner = launcher.install(root)
    retained_command = {path: path.read_bytes() for path in (terminal, runner)}
    (root / "run_runtime.py").write_text("# stale Runtime gate\n", encoding="utf-8")
    backend = LifecycleBackend(root, data)
    backend.restart_required_value = True
    release = 1 if operation == "update" else 0
    pending = {"format": "astrid-install-update/v1", "operation_id": "a" * 32,
               "transaction_kind": "migration", "data_root": str(data),
               "old": legacy, "candidate": None, "backup": None,
               "realm": backend.workspace(), "step": "stopping"}
    if operation == "recovery":
        write_json(root / "update-transaction.json", pending)
    admission = []
    stops = []

    def publish(version, workspace):
        admission.append((version, workspace))
        assert "launch_admission" in (root / "run_runtime.py").read_text(encoding="utf-8")

    def refuse(version, workspace):
        stops.append((version, workspace))
        assert admission == [(version, workspace)]
        assert read_json(folder / "version.json") == legacy
        assert read_json(root / "install.json") == marker
        if operation in {"update", "recovery"}:
            assert read_json(root / "update-transaction.json")["step"] == "stopping"
        raise RuntimeOperationError("Astrid is busy",
                                    details={"safe": False, "kind": "busy"})

    backend.publish_launch_admission = publish
    backend.stop = refuse
    handoffs = []

    class SelectedCLI(Exception):
        pass

    def execvpe(python, argv, env):
        handoffs.append((python, argv, env))
        raise SelectedCLI

    monkeypatch.setattr(os, "execvpe", execvpe)
    monkeypatch.setattr(sys, "argv", [str(runner), "projects", "list"])

    def invoke_terminal():
        with pytest.raises(SelectedCLI):
            runpy.run_path(str(runner), run_name="__main__")
        assert handoffs[-1][0] == sys.executable
        assert handoffs[-1][1] == [sys.executable, "-X", "utf8", "-I", "-m",
                                   "astrid.omp_agent", "projects", "list"]
        assert handoffs[-1][2]["ASTRID_INSTALL_PROGRAM_ROOT"] == str(root)

    invoke_terminal()
    # R0 is refused before the legacy prelude, stop or journal writer.
    with pytest.raises(ValueError, match="copy-only upgrade boundary"):
        Installer(root, data, backend, say=lambda _line: None).run("install", {"release": release})
    assert admission == [] and stops == []
    assert (root / "current").read_text(encoding="utf-8") == "old\n"
    assert read_json(folder / "version.json") == legacy
    assert read_json(root / "install.json") == marker
    if operation == "recovery":
        assert read_json(root / "update-transaction.json") == pending
    else:
        assert not (root / "update-transaction.json").exists()
    invoke_terminal()
    assert len(handoffs) == 2
    assert all(path.read_bytes() == content for path, content in retained_command.items())


def test_post_stop_failure_runs_update_recovery(tmp_path):
    root, data = tmp_path / "program", tmp_path / "data"
    folder = root / "versions" / "old"
    folder.mkdir(parents=True)
    old = Version(folder, folder / "py/bin/python", folder / "profile.json", {}, release=1)
    old.python.parent.mkdir(parents=True)
    old.python.write_text("python")
    write_json(folder / "version.json", old.document())
    switch(root, old)
    backend = LifecycleBackend(root, data)
    backend.old = old

    def partial_stop(*_):
        backend.calls.append(("stop", old, data))
        if len([call for call in backend.calls if call[0] == "stop"]) == 1:
            raise RuntimeOperationError("service manager failed after Runtime stopped",
                                        details={"cause_details": {"safe": False}})

    backend.stop = partial_stop
    with pytest.raises(RuntimeOperationError):
        Installer(root, data, backend, say=lambda _line: None).run("update", {})

    assert [call[0] for call in backend.calls] == [
        "stage", "validate_candidate", "stop", "stop", "register", "start", "verify"
    ]
    assert current(root) == old


# The legacy transaction tests below now describe R1-to-R1 updates. R0
# entry, manager stop and recovery are covered by test_installer_r0_entry.
def _installed_lifecycle_backend(tmp_path, *, release=1):
    root, data = tmp_path / "program", tmp_path / "data"
    folder = root / "versions" / "old"
    folder.mkdir(parents=True)
    old = Version(folder, folder / "py/bin/python", folder / "profile.json", {}, release=release)
    old.python.parent.mkdir(parents=True)
    old.python.write_text("python")
    write_json(folder / "version.json", old.document())
    switch(root, old)
    backend = LifecycleBackend(root, data)
    backend.old = old
    return root, data, old, backend


@pytest.mark.parametrize(
    ("installed", "candidate", "agent_sha", "runtime_sha", "updates"),
    [
        (0, None, "a", "b", False),       # absent candidate release means zero
        (0, 0, "c", "d", False),          # equal release, SHAs differ from installed pins
        (9, 10, "a", "b", True),           # numeric 9 -> 10, same SHAs as installed
        (10, 9, "b", "c", False),          # refuse a served release older than this installation
        (10, 10, "c", "d", False),         # same release never switches by SHA
    ],
)
def test_install_dispatches_by_numeric_release(installed, candidate, agent_sha, runtime_sha, updates,
                                               tmp_path):
    root, data, _old, backend = _installed_lifecycle_backend(tmp_path, release=installed)
    write_json(root / "versions/old/manifest.json", {
        "release": installed, "agent": {"sha": "a"}, "runtime": {"sha": "b"},
    })
    backend.workspace = lambda *_args: {"realm_id": "kept-realm", "realm_root": str(data / "realm")}
    manifest = {"agent": {"sha": agent_sha}, "runtime": {"sha": runtime_sha}}
    if candidate is not None:
        manifest["release"] = candidate

    if installed == 0:
        with pytest.raises(ValueError, match="copy-only upgrade boundary"):
            Installer(root, data, backend).run("install", manifest)
        assert backend.calls == []
        assert current(root).release == 0
        return

    if candidate is not None and candidate < installed:
        with pytest.raises(ValueError, match="This Astrid is newer than astrid.haus offers"):
            Installer(root, data, backend, say=lambda _line: None).run("install", manifest)
        assert backend.calls == []
        assert current(root).release == installed
        return

    Installer(root, data, backend, say=lambda _line: None).run("install", manifest)

    names = [call[0] for call in backend.calls]
    assert ("stage" in names) is updates
    if updates:
        assert names.index("stage") < names.index("validate_candidate") < names.index("stop")
        assert current(root).release == candidate
    else:
        assert "verify" in names and "restart_required" in names
        assert not {"stage", "stop", "backup", "upgrade", "register", "start"}.intersection(names)
        assert current(root).release == installed


@pytest.mark.parametrize("installed", [None, 0, 9, 10])
@pytest.mark.parametrize("candidate", [None, 0, 9, 10])
def test_legacy_version_record_release_dispatch_matrix(tmp_path, installed, candidate):
    effective_installed = installed or 0
    root, data, old, backend = _installed_lifecycle_backend(tmp_path, release=effective_installed)
    legacy_record = old.document()
    legacy_record.pop("identity")
    write_json(old.root / "version.json", legacy_record)
    write_json(old.root / "manifest.json", {} if installed is None else {"release": installed})
    manifest = {} if candidate is None else {"release": candidate}

    if effective_installed == 0:
        with pytest.raises(ValueError, match="copy-only upgrade boundary"):
            Installer(root, data, backend).run("install", manifest)
        assert backend.calls == []
        assert read_json(old.root / "version.json") == legacy_record
        return

    effective_candidate = candidate or 0
    if effective_candidate < effective_installed:
        with pytest.raises(ValueError, match="This Astrid is newer than astrid.haus offers"):
            Installer(root, data, backend, say=lambda _line: None).run("install", manifest)
        assert backend.calls == []
        assert current(root).release == effective_installed
        return

    Installer(root, data, backend, say=lambda _line: None).run("install", manifest)

    assert ("stage" in [call[0] for call in backend.calls]) is (effective_candidate > effective_installed)
    assert current(root).release == max(effective_candidate, effective_installed)


@pytest.mark.parametrize("health", ["healthy", "unhealthy", "restart-required"])
def test_same_release_repair_keeps_installed_version_and_never_stages(tmp_path, health):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path, release=10)
    backend.restart_required_value = health == "restart-required"
    backend.workspace = lambda *_args: {"realm_id": "kept-realm", "realm_root": str(data / "realm")}
    if health == "unhealthy":
        verification_attempts = []

        def unhealthy(version, workspace, realm_id, **_kwargs):
            backend.calls.append(("verify", version, workspace, realm_id))
            verification_attempts.append(True)
            if len(verification_attempts) == 1:
                raise VerificationError("restart required")

        backend.verify = unhealthy

    Installer(root, data, backend, say=lambda _line: None).run("install", {"release": 10})

    names = [call[0] for call in backend.calls]
    assert current(root) == old
    assert not {"stage", "backup", "upgrade", "finish"}.intersection(names)
    if health != "healthy":
        assert names.count("stop") == 1 and names.count("start") == 1
        assert names.count("register") == 1 and names.count("verify") == 2
    else:
        assert "verify" in names and "restart_required" in names
        assert not {"stop", "start", "register"}.intersection(names)


def test_same_release_repair_applies_changed_skill_policy_without_staging(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path, release=10)
    backend.service = SimpleNamespace(choices={"skills": False, "skill_copies": False},
                                      skill_policy_changed=True, home=tmp_path, system="linux",
                                      path=tmp_path / "astrid.service", selection=tmp_path / "selection.json")
    backend.workspace = lambda *_args: {"realm_id": "kept-realm", "realm_root": str(data / "realm")}
    Installer(root, data, backend, say=lambda _line: None).run("install", {"release": 10})
    names = [call[0] for call in backend.calls]
    assert names.count("sync_skills") == 1
    assert current(root) == old
    assert "stage" not in names


def test_explicit_update_rejects_malformed_candidate_release_before_staging(tmp_path):
    root, data, _old, backend = _installed_lifecycle_backend(tmp_path, release=10)

    with pytest.raises(ValueError, match="nonnegative integer"):
        Installer(root, data, backend, say=lambda _line: None).run("update", {"release": True})

    assert backend.calls == []


@pytest.mark.parametrize("candidate", [9, 10])
def test_explicit_update_forces_same_or_older_release_restage(tmp_path, candidate):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path, release=10)
    manifest = {"release": candidate, "agent": {"sha": "a"}, "runtime": {"sha": "b"}}

    Installer(root, data, backend, say=lambda _line: None).run("update", manifest)

    assert any(call[0] == "stage" for call in backend.calls)
    assert any(call[0] == "stop" for call in backend.calls)
    assert current(root).release == candidate


@pytest.mark.parametrize("failure", ["preparation", "busy", "rollback"])
def test_newer_release_keeps_shared_transaction_safety(tmp_path, failure):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path, release=1)
    manifest = {"release": 2}
    backend.backup = lambda *_args: {"root": str(root / "backups" / "kept")}
    backend.upgrade = lambda *_args: None

    if failure == "preparation":
        def reject_candidate(*_args):
            backend.calls.append(("validate_candidate",))
            raise ValueError("invalid candidate")

        backend.validate_candidate = reject_candidate
        expected = ValueError
        message = "invalid candidate"
    elif failure == "busy":
        def refuse_stop(*_args):
            backend.calls.append(("stop",))
            raise RuntimeOperationError("owner busy", details={"safe": False, "task_count": 1})

        backend.stop = refuse_stop
        expected = RuntimeOperationError
        message = "owner busy"
    else:
        verification_attempts = []

        def fail_candidate_once(_version, _data, _realm_id, **_kwargs):
            verification_attempts.append(True)
            if len(verification_attempts) == 1:
                raise VerificationError("candidate did not become ready")

        backend.verify = fail_candidate_once
        backend.restore = lambda *_args: backend.calls.append(("restore",))
        expected = VerificationError
        message = "candidate did not become ready"

    with pytest.raises(expected, match=message):
        Installer(root, data, backend, say=lambda _line: None).run("install", manifest)

    assert current(root) == old
    if failure == "preparation":
        assert [call[0] for call in backend.calls] == ["stage", "validate_candidate"]
    elif failure == "busy":
        assert [call[0] for call in backend.calls] == ["stage", "validate_candidate", "stop"]
    else:
        assert read_json(root / "update-transaction.json")["step"] == "rolled_back"
        assert "restore" in [call[0] for call in backend.calls]


def test_release_comparison_reads_version_after_journal_recovery(tmp_path, monkeypatch):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path, release=3)
    recovery_calls = []

    def recover_first():
        recovery_calls.append("recovered")
        # Model recovery selecting and restoring the old owner's version record.
        restored = Version(old.root, old.python, old.profile, old.env, release=9)
        write_json(old.root / "version.json", restored.document())

    monkeypatch.setattr(Installer, "_recover_update", lambda self: recover_first())
    backend.backup = lambda *_args: {"root": str(root / "backups" / "kept")}
    backend.upgrade = lambda *_args: None
    manifest = {"release": 10}

    Installer(root, data, backend, say=lambda _line: None).run("install", manifest)

    assert recovery_calls == ["recovered"]
    stopped = next(call[1] for call in backend.calls if call[0] == "stop")
    assert stopped.release == 9
    assert current(root).release == 10


def test_non_stop_runtime_error_still_runs_update_recovery(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    backend.backup = lambda *_args: {"root": str(root / "backups" / "kept")}
    backend.restore = lambda *_args: backend.calls.append(("restore",))

    def fail_upgrade(*_args):
        raise RuntimeOperationError("Runtime upgrade failed", details={"kind": "migration"})

    backend.upgrade = fail_upgrade
    with pytest.raises(RuntimeOperationError, match="Runtime upgrade failed") as raised:
        Installer(root, data, backend, say=lambda _line: None).run("update", {})

    assert not is_lifecycle_refusal(raised.value)
    assert current(root) == old
    assert [call[0] for call in backend.calls].count("stop") == 2
    assert any(call[0] == "restore" for call in backend.calls)
    assert any(call[0] == "register" for call in backend.calls)


def test_fresh_install_runtime_refusal_does_not_retry_stop(tmp_path):
    root, data = tmp_path / "program", tmp_path / "data"
    backend = LifecycleBackend(root, data)
    failure = RuntimeOperationError("Runtime refused", details={"safe": False})

    def create(*_args):
        backend.calls.append(("create",))
        raise failure

    backend.create = create
    with pytest.raises(RuntimeOperationError) as raised:
        Installer(root, data, backend, say=lambda _line: None).run("install", {})

    assert raised.value is failure
    assert [call[0] for call in backend.calls] == ["stage", "create"]


def test_repair_stop_refusal_does_not_persist_identity(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    persisted = []
    backend.persist_identity = lambda version: persisted.append(version)
    backend.workspace = lambda *_args: {"realm_id": "kept-realm", "realm_root": str(data / "realm")}
    backend.verify = lambda *_args, **_kwargs: (_ for _ in ()).throw(VerificationError("restart required"))
    backend.restart_required = lambda: True

    def refuse(*_args):
        raise RuntimeOperationError("Astrid is busy (1 tasks running). Try again when they finish.",
                                    details={"safe": False, "task_count": 1})

    backend.stop = refuse
    with pytest.raises(RuntimeOperationError, match="Astrid is busy"):
        Installer(root, data, backend, say=lambda _line: None).run("install", {"release": old.release})

    assert persisted == []


def test_candidate_stop_refusal_retries_fenced_stop_before_any_restore(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    backend.backup = lambda *_args: {"root": str(root / "backups" / "kept")}
    backend.upgrade = lambda *_args: None
    stops = []
    original_stop = backend.stop

    def stop(version, stopped_data):
        stops.append(version)
        if version != old:
            raise RuntimeOperationError("Astrid is busy during candidate teardown",
                                        details={"safe": False, "task_count": 1})
        original_stop(version, stopped_data)

    backend.stop = stop
    backend.register = lambda *_args: pytest.fail("refusal must skip activation")
    backend.start = lambda *_args: pytest.fail("refusal must skip relaunch")
    backend.restore = lambda *_args: pytest.fail("refusal must skip restore")

    with pytest.raises(RuntimeOperationError, match="busy during candidate teardown"):
        Installer(root, data, backend, say=lambda _line: None).run("update", {})

    assert len(stops) == 3
    assert stops[0] == old and stops[1] != old and stops[2] == stops[1]
    transaction = read_json(root / "update-transaction.json")
    assert transaction["step"] == "backed_up"
    assert "outcome" not in transaction
    assert current(root) == old


def test_recovery_stop_refusal_is_rethrown_without_activation(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    stops = []

    def stop(version, _data):
        stops.append(version)
        if len(stops) == 2:
            raise RuntimeOperationError("Astrid is busy during recovery",
                                        details={"safe": False, "task_count": 2})

    backend.stop = stop
    backend.backup = lambda *_args: (_ for _ in ()).throw(RuntimeError("backup failed"))
    backend.register = lambda *_args: pytest.fail("refusal must skip activation")
    backend.start = lambda *_args: pytest.fail("refusal must skip relaunch")

    with pytest.raises(RuntimeOperationError, match="busy during recovery") as raised:
        Installer(root, data, backend, say=lambda _line: None).run("update", {})

    assert raised.value.details == {"safe": False, "task_count": 2}
    assert stops == [old, old]
    assert current(root) == old


def test_migration_stopping_recovery_fences_the_still_selected_old_version(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    candidate = backend.stage({}, root, data)
    realm = backend.workspace(old, data)
    write_json(root / "update-transaction.json", {
        "format": "astrid-install-update/v1", "operation_id": "d" * 32,
        "transaction_kind": "migration", "step": "stopping", "data_root": str(data),
        "old": old.document(), "candidate": candidate.document(), "realm": realm,
        "backup": None,
    })

    Installer(root, data, backend, say=lambda _line: None)._recover_update()

    stopped = [call[1] for call in backend.calls if call[0] == "stop"]
    assert stopped == [old]
    assert current(root) == old


def test_skills_sync_failure_is_logged_as_one_line_and_install_succeeds(tmp_path, capsys):
    root, data = tmp_path / "program", tmp_path / "data"
    catalog = data / "runtime" / "catalog.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text(json.dumps({"selected_realm_id": "kept-realm"}), encoding="utf-8")
    (data / "runtime" / "realms" / "kept-realm").mkdir(parents=True)
    backend = LifecycleBackend(root, data)
    backend.sync_failure = True

    Installer(root, data, backend).run("install", {})

    assert [call[0] for call in backend.calls][-3:] == ["sync_skills", "finish", "open"]
    assert capsys.readouterr().out.splitlines().count(
        "Couldn't add Astrid's skill to your agents; see the log."
    ) == 1


def test_backend_skill_sync_logs_output_and_failure_result(tmp_path, monkeypatch):
    from astrid.installer.backend import Backend

    log = tmp_path / "install.log"
    messages = []
    backend = Backend(tmp_path / "program", log, Path(sys.executable), say=messages.append)
    calls = []

    def fail(argv, *, extra_env, timeout, separate_stderr=False):
        calls.append((argv, extra_env, timeout, separate_stderr))
        log.write_text("sync diagnostic output\n", encoding="utf-8")
        raise subprocess.CalledProcessError(1, argv, output="sync diagnostic output")

    monkeypatch.setattr(backend, "run", fail)
    version = Version(tmp_path / "version", Path(sys.executable), tmp_path / "profile.json", {})
    backend.sync_skills(version)

    assert calls[0][0] == [Path(sys.executable), "-X", "utf8", "-I", "-m", "astrid.skills", "sync", "--json",
                           "--skills", "on", "--skill-copies", "off"]
    assert calls[0][2] == 60
    assert calls[0][3] is True  # warnings on stderr must not corrupt the JSON result
    assert "sync diagnostic output" in log.read_text(encoding="utf-8")
    assert "Astrid skills sync failed (CalledProcessError)." in log.read_text(encoding="utf-8")
    assert messages == ["Couldn't add Astrid's skill to your agents; see the log."]


def test_backend_skill_sync_names_the_program_root_so_views_advertise_run_astrid(tmp_path, monkeypatch):
    from astrid.installer.backend import Backend

    backend = Backend(tmp_path / "program", tmp_path / "install.log", Path(sys.executable))
    calls = []

    def run(argv, *, extra_env, timeout, separate_stderr=False):
        calls.append(extra_env)
        return json.dumps({"actions": []})

    monkeypatch.setattr(backend, "run", run)
    version = Version(tmp_path / "version", Path(sys.executable), tmp_path / "profile.json",
                      {"ASTRID_RUNTIME_DATA_ROOT": str(tmp_path / "data")})
    assert backend.sync_skills(version)["ok"] is True

    # astrid.skills.view writes "Run SDK scripts with `run-astrid python`" only when this is set.
    assert calls[0]["ASTRID_INSTALL_PROGRAM_ROOT"] == str(tmp_path / "program")
    assert calls[0]["ASTRID_RUNTIME_DATA_ROOT"] == str(tmp_path / "data")


@pytest.mark.parametrize("failure", [RuntimeError("Runtime realm creation failed"), KeyboardInterrupt()])
@pytest.mark.parametrize("cleanup", [None, RuntimeError("Task Scheduler unavailable"), KeyboardInterrupt()])
def test_fresh_install_cleanup_preserves_primary_failure(tmp_path, monkeypatch, failure, cleanup):
    root, data = tmp_path / "program", tmp_path / "data"
    backend = LifecycleBackend(root, data)

    def create(*_args):
        raise failure

    def stop(version, stopped_data):
        backend.calls.append(("stop", version, stopped_data))
        if cleanup is not None:
            raise cleanup

    monkeypatch.setattr(backend, "create", create)
    monkeypatch.setattr(backend, "stop", stop)
    with pytest.raises(type(failure)) as raised:
        Installer(root, data, backend, say=lambda _line: None).run("install", {})

    assert raised.value is failure
    assert backend.calls[-1] == ("stop", backend.candidate, data)
    assert not (root / "current").exists()
    if cleanup is not None:
        assert repr(cleanup) in raised.value.__notes__[-1]


def test_reinstall_ignores_current_pointer_to_removed_interpreter(tmp_path):
    root, data = tmp_path / "program", tmp_path / "data"
    stale = root / "versions" / "removed"
    stale.mkdir(parents=True)
    old = Version(stale, stale / "py/bin/python", stale / "profile.json", {}, release=1)
    write_json(stale / "version.json", old.document())
    switch(root, old)
    catalog = data / "runtime" / "catalog.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"selected_realm_id":"kept-realm"}', encoding="utf-8")
    backend = LifecycleBackend(root, data)

    Installer(root, data, backend, say=lambda _line: None).run("install", {})

    assert [call[0] for call in backend.calls] == [
        "reinstallable", "stage", "attach", "register", "start", "verify", "sync_skills", "finish", "open"
    ]
    assert backend.calls[5][3] == "kept-realm"


def test_unowned_existing_workspace_still_refuses_first_install(tmp_path):
    root, data = tmp_path / "program", tmp_path / "data"
    catalog = data / "runtime" / "catalog.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"selected_realm_id":"kept-realm"}', encoding="utf-8")
    backend = LifecycleBackend(root, data, reinstallable=False)

    with pytest.raises(ValueError, match="existing workspace"):
        Installer(root, data, backend).run("install", {})
    assert [call[0] for call in backend.calls] == ["reinstallable"]
    assert not root.exists()


def test_doctor_uses_installed_version_and_prints_bundle_path(tmp_path):
    root, data = tmp_path / "program", tmp_path / "data"
    folder = root / "versions" / "installed"
    folder.mkdir(parents=True)
    old = Version(folder, folder / "py/bin/python", folder / "profile.json", {})
    old.python.parent.mkdir(parents=True)
    old.python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    write_json(folder / "version.json", old.document())
    switch(root, old)
    bundle = tmp_path / "doctor.zip"
    backend = LifecycleBackend(root, data)
    lines = []

    Installer(root, data, backend, say=lines.append).run("doctor", {}, bundle=bundle)

    assert backend.calls == [("doctor", old, data, bundle)]
    assert lines == [f"Astrid doctor bundle: {bundle}", HELP_MESSAGE]


def test_successful_update_prints_retained_backup_location(tmp_path):
    root, data = tmp_path / "program", tmp_path / "workspace"
    folder = root / "versions" / "installed"
    old = Version(folder, folder / "py/bin/python", folder / "profile.json", {}, release=1)
    old.python.parent.mkdir(parents=True)
    old.python.write_text("python")
    write_json(folder / "version.json", old.document())
    switch(root, old)
    backup = root / "backups" / "kept-workspace"

    class UpdatingBackend(LifecycleBackend):
        def workspace(self, *_args):
            return {"realm_id": "kept-realm", "realm_root": str(data / "realm")}

        def backup(self, *_args):
            backup.mkdir(parents=True)
            return {"root": str(backup), "kind": "runtime"}

        def upgrade(self, *_args):
            pass

    lines = []
    backend = UpdatingBackend(root, data)

    Installer(root, data, backend, say=lines.append).run("update", {})

    assert backup.is_dir()
    assert f"A backup of your workspace is kept at {backup}." in lines
    assert lines.index(f"A backup of your workspace is kept at {backup}.") < lines.index("Open https://astrid.haus")
    # A manifest without a release names the new version plainly.
    assert lines == [
        "Downloading Astrid", "Checking it", "Stopping Release 1", "Backing up your workspace",
        "Updating your workspace", "Starting Astrid", "Checking Astrid started",
        f"A backup of your workspace is kept at {backup}.", "Open https://astrid.haus",
    ]


def _release_one(tmp_path):
    root, data = tmp_path / "program", tmp_path / "workspace"
    folder = root / "versions" / "installed"
    old = Version(folder, folder / "py/bin/python", folder / "profile.json", {}, release=1)
    old.python.parent.mkdir(parents=True)
    old.python.write_text("python")
    write_json(folder / "version.json", old.document())
    switch(root, old)
    return root, data, old


def test_update_names_each_phase_a_person_waits_for(tmp_path):
    root, data, _old = _release_one(tmp_path)

    class SameSchemaBackend(LifecycleBackend):
        def run(self, argv, **_kwargs):
            return json.dumps({"identity": {"version": 33}, "target": 33})

    lines = []
    Installer(root, data, SameSchemaBackend(root, data), say=lines.append).run("install", {"release": 12})

    assert lines == [
        "Downloading Release 12", "Checking it", "Stopping Release 1", "Starting Release 12",
        "Checking Release 12 started", "Open https://astrid.haus",
    ]


def test_failed_update_names_the_rollback_phases(tmp_path):
    root, data, old = _release_one(tmp_path)

    class FailingStartBackend(LifecycleBackend):
        def run(self, argv, **_kwargs):
            return json.dumps({"identity": {"version": 33}, "target": 33})

        def start(self, version, data):
            super().start(version, data)
            if version != old:
                raise RuntimeError("the new release did not start")

    lines = []
    with pytest.raises(RuntimeError, match="did not start"):
        Installer(root, data, FailingStartBackend(root, data), say=lines.append).run("update", {"release": 12})

    assert lines == [
        "Downloading Release 12", "Checking it", "Stopping Release 1", "Starting Release 12",
        "Stopping Release 12", "Starting Release 1", "Checking Release 1 started",
    ]
    assert current(root) == old


def test_update_on_a_terminal_leaves_one_checked_line_per_phase(tmp_path):
    import io

    from astrid.installer.progress import Progress

    class Terminal(io.StringIO):
        encoding = "utf-8"

        def isatty(self):
            return True

    root, data, _old = _release_one(tmp_path)

    class SameSchemaBackend(LifecycleBackend):
        def run(self, argv, **_kwargs):
            return json.dumps({"identity": {"version": 33}, "target": 33})

    terminal = Terminal()
    Installer(root, data, SameSchemaBackend(root, data),
              say=Progress(terminal, interval=0.001, columns=lambda: 80)).run("install", {"release": 12})

    shown = []
    for line in terminal.getvalue().split("\n"):
        cells = []
        cursor = 0
        for char in line:
            if char == "\b":
                cursor -= 1
            elif char == "\r":
                cursor = 0
            else:
                cells[cursor:cursor + 1] = [char]
                cursor += 1
        shown.append("".join(cells).rstrip())
    assert shown == [
        "Downloading Release 12 ✓", "Checking it ✓", "Stopping Release 1 ✓", "Starting Release 12 ✓",
        "Checking Release 12 started ✓", "Open https://astrid.haus", "",
    ]


def _flaky_terminal(survives):
    import io

    class Terminal(io.StringIO):
        encoding = "utf-8"

        def isatty(self):
            return True

        def write(self, text):
            nonlocal survives
            if survives <= 0:
                raise OSError(5, "Input/output error")
            survives -= 1
            return super().write(text)

    return Terminal()


def _update_with(tmp_path, say, *, fail_start: bool):
    from astrid.installer.progress import Progress

    root, data, old = _release_one(tmp_path)

    class Backend(LifecycleBackend):
        def run(self, argv, **_kwargs):
            return json.dumps({"identity": {"version": 33}, "target": 33})

        def start(self, version, data):
            super().start(version, data)
            if fail_start and version != old:
                raise RuntimeError("the new release did not start")

    backend = Backend(root, data)
    if not callable(say):
        say = Progress(say, interval=0.001, columns=lambda: 80)
    failure = None
    try:
        Installer(root, data, backend, say=say).run("update", {"release": 12})
    except RuntimeError as exc:
        failure = exc
    calls = [(call[0], *(getattr(arg, "release", arg) for arg in call[1:2])) for call in backend.calls]
    return calls, failure, current(root).release, read_json(root / "update-transaction.json")["step"]


@pytest.mark.parametrize("fail_start", [False, True])
def test_a_terminal_that_goes_away_never_changes_the_update_or_its_rollback(tmp_path, fail_start):
    expected_calls, expected_failure, expected_release, expected_step = _update_with(
        tmp_path / "plain", [].append, fail_start=fail_start)
    assert (expected_release, expected_step) == ((1, "rolled_back") if fail_start else (12, "complete"))
    if fail_start:
        assert ("stop", 12) in expected_calls and expected_calls[-2:] == [("start", 1), ("verify", 1)]
    # Break the terminal at every write of the run: opening, drawing and closing each phase line.
    for survives in range(16):
        calls, failure, release, step = _update_with(
            tmp_path / f"broken-{survives}", _flaky_terminal(survives), fail_start=fail_start)
        assert calls == expected_calls, survives
        assert (release, step) == (expected_release, expected_step), survives
        assert type(failure) is type(expected_failure) and str(failure) == str(expected_failure), survives


def test_fresh_install_names_its_own_phases(tmp_path):
    root, data = tmp_path / "program", tmp_path / "data"
    lines = []

    Installer(root, data, LifecycleBackend(root, data), say=lines.append).run("install", {"release": 12})

    assert lines == [
        "Downloading Release 12", "Creating your workspace", "Starting Release 12",
        "Checking Release 12 started", "Open https://astrid.haus",
    ]


def test_storage_root_uses_install_selection_before_persisted_fallback(monkeypatch, tmp_path):
    monkeypatch.delenv("ASTRID_RUNTIME_DATA_ROOT", raising=False)
    monkeypatch.setattr(storage_root, "_read_persisted_support_root", lambda: tmp_path / "persisted")
    monkeypatch.setattr(storage_root, "_read_install_config_root", lambda: tmp_path / "config")
    selection = install_selection(tmp_path / "home", "linux")
    selected_data = tmp_path / "selected-install-data"
    write_json(selection, {"owner": LABEL, "data_root": str(selected_data), "program_root": str(tmp_path / "program")})
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr("astrid.installer.service.install_selection", lambda *_args: selection)

    assert storage_root.resolve_runtime_data_root() == selected_data


def test_explicit_runtime_data_root_still_overrides_install_selection(monkeypatch, tmp_path):
    explicit = tmp_path / "explicit"
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(explicit))
    monkeypatch.setattr(storage_root, "_read_installed_support_root", lambda: tmp_path / "installed")

    assert storage_root.resolve_runtime_data_root() == explicit


def test_cli_exposes_doctor_as_an_exclusive_mode_with_optional_bundle_path():
    from astrid.installer.cli import parser

    default = parser().parse_args(["--doctor"])
    chosen = parser().parse_args(["--doctor", "/tmp/astrid-support.zip"])

    assert default.doctor == "__default__"
    assert chosen.doctor == "/tmp/astrid-support.zip"


@pytest.mark.parametrize("operation", ["install", "repair", "update", "uninstall"])
def test_cli_rejects_positional_operations(operation):
    from astrid.installer.cli import parser

    with pytest.raises(SystemExit) as failure:
        parser().parse_args([operation])

    assert failure.value.code == 2


@pytest.mark.parametrize("operation", ["update", "uninstall", "doctor"])
def test_cli_accepts_operation_flags(operation):
    from astrid.installer.cli import parser

    args = parser().parse_args(["--" + operation])

    assert getattr(args, operation)
    assert not hasattr(args, "operation")


def test_cli_explains_backup_space_failure_with_one_sentence(tmp_path, monkeypatch, capsys):
    from runtime_protocol import platform

    from astrid.installer import cli
    from astrid.installer.core import BackupSpaceError

    message = "There is not enough free disk space to back up your workspace."
    monkeypatch.setattr(platform, "log_dir", lambda: tmp_path / "logs")

    def no_space(*_args, **_kwargs):
        raise BackupSpaceError(message)

    monkeypatch.setattr(cli, "Backend", no_space)

    assert cli.main(["--root", str(tmp_path / "program")]) == 1
    output = capsys.readouterr()
    lines = output.out.splitlines()
    assert lines[:2] == [FAILURE_MESSAGE, message]
    # No install.log was used, so the summary is shown above the receipt in this window,
    # and the receipt's Details line, last, says so.
    assert "Astrid setup summary:" in lines
    assert lines.index("Astrid setup summary:") < lines.index("Setup did not finish; some downloaded files may remain.")
    assert lines[-1] == "Details: see the error in this window."
    assert message in output.err
    assert not (tmp_path / "logs").exists()  # selection was never resolved


def test_cli_shows_safe_verification_context_but_not_raw_diagnostics(tmp_path, monkeypatch, capsys):
    from runtime_protocol import platform

    from astrid.installer import cli
    from astrid.installer.core import VerificationError

    monkeypatch.setattr(platform, "log_dir", lambda: tmp_path / "logs")
    safe = f"pack-host state=restarting reason=worker exited during startup last_exit=7; log={tmp_path / 'service-pack-host.log'}"

    def verification_failed(*_args, **_kwargs):
        raise VerificationError(
            "raw private-token-should-not-appear",
            safe_message=safe,
        )

    monkeypatch.setattr(cli, "Backend", verification_failed)

    assert cli.main(["--root", str(tmp_path / "program")]) == 1
    output = capsys.readouterr().out
    assert safe in output
    assert "private-token-should-not-appear" not in output


@pytest.mark.parametrize("failure_type", [subprocess.SubprocessError, RuntimeError])
def test_cli_prints_generic_subprocess_and_runtime_errors(
    tmp_path, monkeypatch, capsys, failure_type
):
    from runtime_protocol import platform

    from astrid.installer import cli

    monkeypatch.setattr(platform, "log_dir", lambda: tmp_path / "logs")
    raw = f"Permission denied at {tmp_path / 'service.log'}"

    def verification_failed(*_args, **_kwargs):
        raise failure_type(raw)

    monkeypatch.setattr(cli, "Backend", verification_failed)

    assert cli.main(["--root", str(tmp_path / "program")]) == 1
    output = capsys.readouterr().out
    assert f"Failure: {failure_type.__name__}" in output
    assert raw in output
    # Backend construction fails before any installer log is selected; pre-main
    # then keeps diagnostics on the console and prints no Details path.
    assert not any(line.startswith("Details: /") for line in output.splitlines())
    assert "Details: see the error in this window." in output


@pytest.mark.parametrize(("sandbox_flag", "expected_control"), [(None, "strict"), ("--sandbox", "sandbox")])
def test_cli_loads_manifest_when_current_pointer_targets_missing_interpreter(
    monkeypatch, tmp_path, sandbox_flag, expected_control
):
    from runtime_protocol import platform

    from astrid.installer import cli

    home, root, data = tmp_path / "home", tmp_path / "program", tmp_path / "data"
    home.mkdir(exist_ok=True)
    root.mkdir()
    data.mkdir()
    (root / "install.json").write_text(
        json.dumps({"owner": LABEL, "data_root": str(data)}), encoding="utf-8"
    )
    stale = root / "versions" / "removed"
    stale.mkdir(parents=True)
    old = Version(stale, stale / "py/bin/python", stale / "profile.json", {}, release=1)
    write_json(stale / "version.json", old.document())
    switch(root, old)
    catalog = data / "runtime" / "catalog.json"
    catalog.parent.mkdir(parents=True)
    catalog.write_text('{"selected_realm_id":"kept-realm"}', encoding="utf-8")
    manifest_path, uv = tmp_path / "manifest.json", tmp_path / "uv"
    manifest_path.write_text("{}", encoding="utf-8")
    uv.write_text("", encoding="utf-8")
    record = {"owner": LABEL, "program_root": str(root), "data_root": str(data)}
    backend = LifecycleBackend(root, data)
    process_controls = []

    class CliBackend(LifecycleBackend):
        def __new__(cls, *_args, **kwargs):
            process_controls.append(kwargs["process_control"])
            backend.service = SimpleNamespace(recorded=lambda: record, home=home, system=sys.platform,
                                              path=tmp_path / "service", selection=tmp_path / "selection.json")
            return backend

    monkeypatch.setattr(platform, "private_directory", lambda path: Path(path).mkdir(parents=True, exist_ok=True))
    monkeypatch.setattr(platform, "lock_file", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(platform, "unlock_file", lambda *_args: None)
    monkeypatch.setattr(platform, "log_dir", lambda: tmp_path / "logs")
    monkeypatch.setattr(platform, "data_root", lambda: data)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setattr(cli, "Backend", CliBackend)
    monkeypatch.setattr(cli, "validate_manifest", lambda _value: {"pinned": True, "release": 1})
    monkeypatch.setattr(cli, "download", lambda *_args: pytest.fail("manifest should be read from disk"))

    arguments = ["--root", str(root), "--data-root", str(data),
                 "--manifest", str(manifest_path), "--uv", str(uv)]
    if sandbox_flag:
        arguments.append(sandbox_flag)
    result = cli.main(arguments)

    assert result == 0
    assert backend.staged_manifest == {"pinned": True, "release": 1}
    assert any(call[0] == "attach" for call in backend.calls)
    assert process_controls == [expected_control, expected_control]


def test_repeat_uninstall_removes_bootstrap_recreated_program_root(tmp_path, monkeypatch):
    from astrid.installer.backend import Backend

    home, root, data = tmp_path / "home", tmp_path / "program", tmp_path / "data"
    home.mkdir(exist_ok=True)
    data.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    backend = Backend(root, tmp_path / "install.log", tmp_path / "uv")
    write_json(backend.service.selection, {
        "owner": LABEL, "program_root": str(root), "data_root": str(data), "uninstalled": True
    })

    for _ in range(2):
        (root / "bootstrap").mkdir(parents=True, exist_ok=True)
        (root / "bootstrap" / "uv").write_text("bootstrap residue", encoding="utf-8")
        assert backend.remove(root, data, delete_data=False) == []
        assert not root.exists()


def _installer_runtime(tmp_path, monkeypatch, *, foreground=None):
    from astrid.installer.backend import Backend
    bootstrap = importlib.import_module("astrid_runtime.bootstrap")
    runtime_boundary = importlib.import_module("astrid_runtime.runtime_boundary")
    from astrid_runtime.paths import RuntimePaths
    from runtime_protocol.store import RealmStore

    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    root, data = tmp_path / "program", tmp_path / "data"
    backend = Backend(root, tmp_path / "install.log", tmp_path / "uv")
    backend.service.systemd = lambda: False
    paths = RuntimePaths.current(data_root=data)
    paths.ensure_support_dirs()
    realm_root = paths.realms_dir / "realm-1"
    RealmStore.initialize(realm_root, realm_id="realm-1").close()
    import astrid_runtime
    from astrid_runtime.bootstrap import SourceProfile
    write_json(paths.source_profiles_dir / "astrid.json", SourceProfile(
        profile="astrid",
        runtime_checkout=str(Path(astrid_runtime.__file__).resolve().parents[1]),
        source_checkout=str(Path(__file__).resolve().parents[1]),
    ).as_dict())
    paths.catalog_path.write_text(json.dumps({
        "version": 1,
        "selected_realm_id": "realm-1",
        "realms": [{"realm_id": "realm-1", "display_name": "Astrid Workspace",
                    "data_root": str(realm_root)}],
        "source_profiles": {},
    }), encoding="utf-8")
    record = {"owner": LABEL, "program_root": str(root), "data_root": str(data)}
    if foreground is not None:
        record["foreground"] = foreground
    backend.service.recorded = lambda: record.copy()
    backend.service.login_service_exists = lambda: False
    manager_calls = []
    backend.service.disable = lambda: manager_calls.append("disable")
    backend.service.stop = lambda: manager_calls.append("stop")

    class Boundary:
        live = True
        identity_error = None
        stop_calls = 0

        def prepare_restart(self, **_kwargs):
            pass

        def is_pid_alive(self, _pid):
            return self.live

        def process_birth_identity(self, _pid):
            return "birth-1" if self.live else None

        def validate_owner(self, **_kwargs):
            if self.identity_error is not None:
                raise self.identity_error
            return _kwargs.get("process_birth_id") == self.process_birth_identity(_kwargs.get("pid"))

        def endpoint_metadata(self, **_kwargs):
            return {"runtime_instance_id": "test-instance", "realm_id": "realm-1"}

        def stop_owner(self, **_kwargs):
            self.stop_calls += 1
            return {"status": "stopped"}

    boundary = Boundary()
    monkeypatch.setattr(runtime_boundary, "LocalRuntimeBoundary", lambda: boundary)
    monkeypatch.setattr(bootstrap.BootstrapConfig, "resolve_source_profile", lambda *_args: object())
    return backend, data, paths, realm_root, boundary, manager_calls


def _publish_owner(paths, *, pid=777, birth="birth-1"):
    identity = {
        "pid": pid, "process_birth_id": birth, "runtime_instance_id": "test-instance",
        "endpoint": "http://127.0.0.1:7777", "active_realm": "realm-1",
        "realm_root": str(paths.realms_dir / "realm-1"),
    }
    write_json(paths.discovery_path, identity)
    write_json(paths.instance_lock_path, {**identity, "realm_id": "realm-1"})
    return identity


def test_backend_stop_uses_runtime_fence_before_service_manager(tmp_path, monkeypatch):
    backend, data, paths, _realm, boundary, manager_calls = _installer_runtime(tmp_path, monkeypatch)
    _publish_owner(paths)
    backend.stop(None, data)

    assert boundary.stop_calls == 1
    assert manager_calls == ["disable", "stop"]
    assert not paths.discovery_path.exists()
    assert not paths.instance_lock_path.exists()


@pytest.mark.parametrize("transaction_kind", ["migration", "app"])
def test_backend_stop_authority_survives_new_controller_and_real_c1_replay(tmp_path, monkeypatch, transaction_kind):
    """The historical authority premise is removed; C1 must still admit a fresh retry."""
    from astrid.installer.backend import Backend

    backend, data, paths, realm, boundary, manager_calls = _installer_runtime(tmp_path, monkeypatch)
    _publish_owner(paths)
    backend.stop(None, data)
    assert boundary.stop_calls == 1
    assert manager_calls == ["disable", "stop"]

    # A newly constructed Backend has no receipt. With no Runtime publication,
    # C1 still admits the selected readable realm and manager teardown retry.
    new_backend = Backend(backend.root, backend.log, backend.uv)
    new_backend.service.systemd = lambda: False
    new_backend.service.recorded = lambda: {"owner": LABEL, "program_root": str(backend.root),
                                             "data_root": str(data)}
    new_backend.service.login_service_exists = lambda: False
    new_backend.service.disable = lambda: manager_calls.append("disable-recovery")
    new_backend.service.stop = lambda: manager_calls.append("stop-recovery")
    fresh_boundary = type(boundary)()
    fresh_boundary.live = False
    from astrid_runtime import runtime_boundary
    monkeypatch.setattr(runtime_boundary, "LocalRuntimeBoundary", lambda: fresh_boundary)
    new_backend.stop(None, data)

    assert fresh_boundary.stop_calls == 0
    assert manager_calls[-2:] == ["disable-recovery", "stop-recovery"]
    assert not paths.discovery_path.exists()
    assert not paths.instance_lock_path.exists()


def test_real_runtime_migration_bootstrap_follows_backend_c1_stop(tmp_path, monkeypatch):
    from astrid_runtime import operator_upgrade, runtime_boundary
    from astrid_runtime.bootstrap import BootstrapConfig, SourceProfile
    from astrid_runtime.identity import requested_startup_identity
    from runtime_protocol.store import SCHEMA_VERSION
    from runtime_protocol.upgrade import inspect_canonical_schema

    # Match a staged install's identity inputs. Reading the manager's working
    # checkout while other tests edit files is neither an installed identity
    # nor a stable source capture.
    monkeypatch.setenv("ASTRID_INSTALL_RELEASE", "18")
    monkeypatch.setenv("ASTRID_INSTALL_MANAGED_BY", "")
    backend, data, paths, realm, boundary, manager_calls = _installer_runtime(tmp_path, monkeypatch)
    source = SourceProfile(
        profile="astrid", runtime_checkout=str(Path(runtime_boundary.__file__).resolve().parents[1]),
        source_checkout=str(Path(__file__).resolve().parents[1]), capability_digest="test-caps",
    )
    monkeypatch.setattr(BootstrapConfig, "resolve_source_profile", lambda _self, _paths: source)
    (paths.runtime_support / "credentials").mkdir(parents=True, exist_ok=True)
    (paths.runtime_support / "credentials" / "owner.token").write_text("test-owner", encoding="utf-8")
    with sqlite3.connect(realm / "realm.sqlite3") as connection:
        from tests.installer_schema_fixtures import remove_round1b_schema_objects
        remove_round1b_schema_objects(connection)
        connection.execute("ALTER TABLE timelines DROP COLUMN name")
        connection.execute("DROP TABLE user_app_state")
        connection.execute("UPDATE runtime_schema SET version=29 WHERE id=1")

    _publish_owner(paths)
    backend.stop(None, data)

    # Exercise the actual Runtime migration and bootstrap implementation. Only
    # the daemon boundary is modeled; `_bootstrap_locked` remains real.
    boundary.live = False
    boundary.current_pid = 777
    boundary.current_instance = "test-instance"
    boundary.current_birth = "birth-1"

    def start(**_kwargs):
        from tests.installer_schema_fixtures import register_timeline_provider
        register_timeline_provider(realm)
        boundary.live = True
        boundary.current_pid = 778
        boundary.current_instance = "migrated-instance"
        boundary.current_birth = "birth-2"
        return {
            "endpoint": "http://127.0.0.1:7777", "pid": 778,
            "runtime_instance_id": "migrated-instance", "process_birth_id": "birth-2",
            "protocol_version": source.protocol_version, "schema_version": source.schema_version,
            "capability_digest": source.capability_digest,
        }

    boundary.start = start
    boundary.health = lambda **_kwargs: boundary.live
    boundary.is_pid_alive = lambda pid: boundary.live and pid == boundary.current_pid
    boundary.process_birth_identity = lambda pid: boundary.current_birth if boundary.live and pid == boundary.current_pid else None
    boundary.validate_owner = lambda **kwargs: (
        boundary.live and kwargs.get("pid") == boundary.current_pid
        and kwargs.get("process_birth_id") == boundary.current_birth
    )
    boundary.endpoint_metadata = lambda **_kwargs: {
        "runtime_instance_id": boundary.current_instance, "realm_id": "realm-1",
    }
    boundary.owner_startup_identity = lambda **_kwargs: {
        "runtime_instance_id": boundary.current_instance,
        "identity": requested_startup_identity(source),
    }
    boundary.connect = lambda **_kwargs: SimpleNamespace(doctor=lambda: {"ok": True})
    result = operator_upgrade.upgrade_workspace(paths, boundary, BootstrapConfig(source_profile=source))

    assert result["ok"] is True
    assert result["schema_before"] == "v29"
    assert inspect_canonical_schema(realm, expected_realm_id="realm-1")["version"] == SCHEMA_VERSION
    discovery = read_json(paths.discovery_path)
    assert discovery["runtime_instance_id"] == "migrated-instance"
    assert read_json(paths.instance_lock_path)["process_birth_id"] == "birth-2"
    assert manager_calls == ["disable", "stop"]


@pytest.mark.integration
@pytest.mark.linux_native
# Slow on purpose: measured about 100 s on hosted Lanes; the suite default is 120 s.
@pytest.mark.timeout(300)
def test_real_backend_upgrade_binding_survives_fresh_controller_recovery(tmp_path, monkeypatch):
    """Run real migration and rollback activation using selected version identity."""
    import importlib
    import socket
    import sysconfig
    import time
    from contextlib import contextmanager

    from runtime_protocol import platform
    from astrid_runtime.bootstrap import SourceProfile
    from astrid_runtime.paths import RuntimePaths

    from astrid.installer import core
    from astrid.installer.backend import Backend
    from astrid.installer.core import Version, write_json
    from astrid.installer.service import installer_lock_path
    runtime_root = Path(importlib.import_module("astrid_runtime").__file__).resolve().parents[1]
    agent_root = Path(__file__).resolve().parents[1]
    home = tmp_path / "home"
    for variable, folder in {
        "HOME": home, "XDG_STATE_HOME": tmp_path / "state",
        "XDG_CONFIG_HOME": tmp_path / "config", "XDG_DATA_HOME": tmp_path / "local-data",
    }.items():
        monkeypatch.setenv(variable, str(folder))
        folder.mkdir(parents=True, exist_ok=True)

    root, data = tmp_path / "program", tmp_path / "data"
    root.mkdir()
    (root / "versions").mkdir()
    def installed_version(name, release):
        folder = root / "versions" / name
        folder.mkdir()
        # A selected managed install names a provenance checkout inside its own version directory
        # (as the installer's profile does); the Runtime refuses any other path for an installed
        # home. Code still loads from the source tree through the .pth below.
        provenance = folder / "astrid"
        provenance.mkdir()
        source = SourceProfile(profile="astrid", runtime_checkout=str(runtime_root),
                               source_checkout=str(provenance))
        environment = folder / "runtime-env"
        subprocess.run([sys.executable, "-m", "venv", "--system-site-packages", str(environment)], check=True)
        python = environment / "bin" / "python"
        site = python.parent.parent / "lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
        # --system-site-packages reaches only the base interpreter, not the virtualenv this test runs in, so a
        # virtualenv-run suite (the worker venv) would start a Runtime with none of its dependencies. Append the
        # running interpreter's own site-packages, the same dependency set the hosted system Python provides.
        outer_site = sysconfig.get_paths()["purelib"]
        (site / "astrid-f2-sources.pth").write_text(
            "import sys; sys.path[:0]="
            f"[{str(runtime_root)!r},{str(runtime_root / 'packages/python')!r},{str(agent_root)!r}]; "
            f"sys.path.append({outer_site!r})\n",
            encoding="utf-8",
        )
        profile = folder / "profile.json"
        profile.write_text(json.dumps(source.as_dict()), encoding="utf-8")
        return Version(folder, python, profile,
                       {**common_env, "ASTRID_INSTALL_RELEASE": str(release)}, release=release)

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    door_port = probe.getsockname()[1]
    probe.close()
    common_env = {"ASTRID_RUNTIME_DATA_ROOT": str(data), "ASTRID_INSTALL_MANAGED_BY": "",
                 "ASTRID_RUNTIME_DOOR_PORT": str(door_port)}
    old = installed_version("old", 17)
    candidate = installed_version("candidate", 18)
    write_json(old.root / "version.json", old.document())
    write_json(candidate.root / "version.json", candidate.document())
    backend = Backend(root, tmp_path / "install.log", tmp_path / "uv")
    backend.service.systemd = lambda: False
    backend.runtime(candidate, data, "workspace", "create", "--realm-root", str(data / "realm"),
                    "--realm-id", "realm-bound", profile=True, timeout=90)
    with sqlite3.connect(data / "realm" / "realm.sqlite3") as connection:
        from tests.installer_schema_fixtures import remove_round1b_schema_objects
        remove_round1b_schema_objects(connection)
        connection.execute("ALTER TABLE timelines DROP COLUMN name")
        connection.execute("DROP TABLE user_app_state")
        connection.execute("UPDATE runtime_schema SET version=29 WHERE id=1")

    transaction = {
        "format": "astrid-install-update/v1", "operation_id": "8" * 32,
        "transaction_kind": "migration", "step": "backed_up", "data_root": str(data),
        "old": old.document(), "candidate": candidate.document(),
        "realm": {"realm_id": "realm-bound", "realm_root": str(data / "realm")},
    }
    journal = root / "update-transaction.json"
    write_json(journal, transaction)
    # The real journal writer records the held activation lock at the switched
    # step; launch admission requires it before admitting the selected version
    # while the update is unfinished.
    journal_writer = Installer(root, data, backend, say=lambda _line: None)
    def save(step, **details):
        journal_writer._save_update(transaction, step, **details)

    @contextmanager
    def installer_scope():
        # Public CLI calls hold this lock while the selected managed version
        # starts. Release it at each simulated controller death, then let the
        # next controller acquire its own admission for recovery.
        lock_path = installer_lock_path(home, sys.platform)
        platform.private_directory(lock_path.parent)
        with lock_path.open("a+b") as held:
            platform.lock_file(held.fileno(), blocking=False)
            try:
                yield
            finally:
                platform.unlock_file(held.fileno())

    try:
        with installer_scope(), core.update_context(backend, transaction):
            backend.upgrade(candidate, data)
            paths = RuntimePaths.current(data_root=data)
            first = read_json(paths.discovery_path)
            first_lock = read_json(paths.instance_lock_path)
            from astrid_runtime.identity import validate_live_owner_identity
            from astrid_runtime.runtime_boundary import LocalRuntimeBoundary

            boundary = LocalRuntimeBoundary()
            first_health = boundary.owner_startup_identity(
                endpoint=first["endpoint"], instance_id=first["runtime_instance_id"],
            )
            assert validate_live_owner_identity(first_health, instance_id=first["runtime_instance_id"]) == {
                "release": 18, "managed_by": None,
            }
            assert first_lock["runtime_instance_id"] == first["runtime_instance_id"]
            assert first_lock["realm_id"] == "realm-bound"

            # Stop the temporary migration daemon through C1, then activate only
            # the exact candidate selected by the journal phase and pointer.
            backend.stop(candidate, data)
            core.switch(root, candidate)
            save("switched")
            backend.register(candidate, data)
            backend.start(candidate, data)

            def assert_selected_live_owner(expected):
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline:
                    discovery = read_json(paths.discovery_path)
                    lock = read_json(paths.instance_lock_path)
                    if (discovery.get("active_realm") == "realm-bound"
                            and discovery.get("runtime_instance_id") == lock.get("runtime_instance_id")
                            and lock.get("realm_id") == "realm-bound"):
                        break
                    time.sleep(0.1)
                else:
                    raise AssertionError(f"{expected.release}-version Runtime did not publish the selected realm")
                health = LocalRuntimeBoundary().owner_startup_identity(
                    endpoint=discovery["endpoint"], instance_id=discovery["runtime_instance_id"],
                )
                assert validate_live_owner_identity(health, instance_id=discovery["runtime_instance_id"]) == {
                    "release": expected.release, "managed_by": None,
                }
                assert lock["runtime_instance_id"] == discovery["runtime_instance_id"]
                return discovery

            assert_selected_live_owner(candidate)
            second = read_json(paths.discovery_path)
            second_lock = read_json(paths.instance_lock_path)
            assert second["runtime_instance_id"] != first["runtime_instance_id"]
            assert second_lock["runtime_instance_id"] == second["runtime_instance_id"]
            assert second["active_realm"] == second_lock["realm_id"] == "realm-bound"
            foreground = backend.service.recorded()["foreground"]
            assert foreground["pid"] == second["pid"]

            # Model a crash after the switched candidate became ready but before
            # the transaction reached a terminal phase.

        fresh = Backend(root, tmp_path / "install.log", tmp_path / "uv")
        fresh.service.systemd = lambda: False

        # Recover through the real C1 admission and old-version register/start route.
        # The Runtime and C1 boundaries remain real; only pack-host readiness
        # is narrowed because this fixture has no production pack-host build.

        def verify_old(previous, workspace, realm_id, *, timeout=90):
            assert previous == old
            assert workspace == data
            assert realm_id == "realm-bound"
            discovery = assert_selected_live_owner(old)
            record = fresh.service.recorded()
            assert record["foreground"]["pid"] == discovery["pid"]

        fresh.verify = verify_old
        class ControllerDied(BaseException):
            pass

        first_recovery = Installer(root, data, fresh, say=lambda _line: None)
        original_save = first_recovery._save_update

        def crash_before_terminal(tx, step, **details):
            if step == "rolled_back":
                raise ControllerDied("old Runtime published before terminal journal save")
            original_save(tx, step, **details)

        first_recovery._save_update = crash_before_terminal
        with installer_scope():
            with pytest.raises(ControllerDied):
                first_recovery._recover_update()
        pending = read_json(journal)
        assert pending["step"] == "rollback_selected"
        assert current(root) == old
        published_old = read_json(paths.discovery_path)
        assert published_old["runtime_instance_id"]
        assert published_old["active_realm"] == "realm-bound"
        foreground = fresh.service.recorded()["foreground"]
        assert foreground["pid"] == published_old["pid"]

        # A separate Backend admits and stops the published old Runtime using
        # its canonical selected realm identity, then repeats rollback.
        repeated = Backend(root, tmp_path / "install.log", tmp_path / "uv")
        repeated.service.systemd = lambda: False
        repeated.verify = verify_old
        with installer_scope():
            try:
                Installer(root, data, repeated, say=lambda _line: None)._recover_update()
            finally:
                fresh.stop(old, data)
        assert read_json(journal)["step"] == "rolled_back"
        assert current(root) == old
        assert read_json(old.root / "version.json")["identity"] == {
            "release": 17, "managed_by": None,
        }
    finally:
        # The final C1 stop above normally removes the process; this retries
        # only if an assertion failed before fresh-controller recovery.
        try:
            cleanup = locals().get("repeated", locals().get("fresh", backend))
            selected = current(root) or candidate
            cleanup.stop(selected, data)
        except (RuntimeOperationError, OSError, ValueError):
            pass
        finally:
            # These detached foreground children belong to this fixture even
            # if an assertion prevents their normal C1 shutdown. Reap each
            # retained handle; never fall back to signaling a numeric PID.
            for controller in (locals().get("repeated"), locals().get("fresh"), backend):
                child = getattr(getattr(controller, "service", None), "_foreground_process", None)
                if child is not None:
                    if child.poll() is None:
                        platform.stop_tree(child, grace=1)
                    child.wait(timeout=5)


@pytest.mark.parametrize("restore_gap", ["realm_removed", "catalog_removed", "support_catalog_removed"])
def test_installer_cli_recovers_realm_restore_gap_through_real_c1(tmp_path, monkeypatch, restore_gap):
    from astrid.installer import cli
    from astrid.installer.backend import Backend

    backend, data, paths, realm, boundary, manager_calls = _installer_runtime(tmp_path, monkeypatch)
    _publish_owner(paths)
    backend.stop(None, data)
    journal = backend.root / "update-transaction.json"

    old_root = backend.root / "versions" / "old"
    candidate_root = backend.root / "versions" / "candidate"
    old_root.mkdir(parents=True)
    candidate_root.mkdir()
    old = Version(old_root, Path(sys.executable), old_root / "profile.json", {}, 17)
    candidate = Version(candidate_root, Path(sys.executable), candidate_root / "profile.json", {}, 18)
    write_json(old_root / "version.json", old.document())
    write_json(candidate_root / "version.json", candidate.document())
    switch(backend.root, candidate)

    backup_root = backend.root / "backups" / "recovery-image"
    backup_root.mkdir(parents=True)
    backend._copy(realm, backup_root / "realm")
    backend._copy(data, backup_root / "support", support=True)
    backup = {"root": str(backup_root), "kind": "clone"}
    write_json(backup_root / "backup.json", backup)
    if restore_gap != "support_catalog_removed":
        with sqlite3.connect(realm / "realm.sqlite3") as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS restore_probe(value TEXT)")
            connection.execute("DELETE FROM restore_probe")
            connection.execute("INSERT INTO restore_probe(value) VALUES ('damaged')")

    if restore_gap == "realm_removed":
        parked = realm.with_name(realm.name + ".restore-pending")
        realm.rename(parked)
    elif restore_gap == "catalog_removed":
        realm.rename(realm.with_name(realm.name + ".restore-pending"))
        paths.catalog_path.unlink()
    else:
        paths.catalog_path.unlink()

    # The new process has no C1 receipt and cannot retain the original child.
    fresh_backend = Backend(backend.root, backend.log, backend.uv)
    fresh_backend.service.systemd = lambda: False
    write_json(fresh_backend.service.selection, {
        "owner": LABEL, "program_root": str(backend.root), "data_root": str(data),
        "realm_id": "realm-1", "realm_root": str(realm),
    })
    fresh_backend.service.recorded = lambda: read_json(fresh_backend.service.selection)
    fresh_backend.service.login_service_exists = lambda: False
    fresh_backend.service.validate_stop_target = lambda *_args, **_kwargs: None
    fresh_backend.service.disable = lambda: manager_calls.append("recovery-disable")
    fresh_backend.service.stop = lambda: manager_calls.append("recovery-stop")
    fresh_boundary = type(boundary)()
    fresh_boundary.live = False
    monkeypatch.setattr("astrid_runtime.runtime_boundary.LocalRuntimeBoundary", lambda: fresh_boundary)
    ready = []
    fresh_backend.register = lambda version, _data: ready.append(("register", version.root.name))
    fresh_backend.start = lambda version, _data: ready.append(("start", version.root.name))
    fresh_backend.verify = lambda version, _data, realm_id, **_kwargs: ready.append(("verify", realm_id))
    pending = {
        "format": "astrid-install-update/v1", "operation_id": "a" * 32,
        "transaction_kind": "migration", "step": "recovering", "data_root": str(data),
        "old": old.document(), "candidate": candidate.document(),
        "realm": {"realm_id": "realm-1", "realm_root": str(realm)},
        "backup": backup,
    }
    write_json(journal, pending)
    write_json(backend.root / "install.json", {"owner": LABEL, "data_root": str(data)})
    monkeypatch.setattr(cli, "Backend", lambda *_args, **_kwargs: fresh_backend)
    result = cli.main([
        "--root", str(backend.root), "--manifest", str(tmp_path / "unavailable-manifest.json"),
        "--uv", str(tmp_path / "unavailable-uv"),
    ])

    assert result == 0  # plain install whose recovery ends healthy: repaired (exit 0)
    assert read_json(journal)["step"] == "rolled_back"
    assert current(backend.root).root == old_root
    assert read_json(paths.catalog_path)["selected_realm_id"] == "realm-1"
    with sqlite3.connect(realm / "realm.sqlite3") as connection:
        assert connection.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='restore_probe'").fetchone() is None
    assert ready == [("register", "old"), ("start", "old"), ("verify", "realm-1")]
    assert manager_calls[-2:] == ["recovery-disable", "recovery-stop"]
    assert fresh_boundary.stop_calls == 0


def test_backend_stop_preserves_runtime_busy_details_and_owner(tmp_path, monkeypatch):
    from astrid.installer.core import RuntimeOperationError

    backend, data, paths, realm, boundary, manager_calls = _installer_runtime(tmp_path, monkeypatch)
    _publish_owner(paths)
    with sqlite3.connect(realm / "realm.sqlite3") as connection:
        connection.execute(
            "INSERT INTO tasks (id, run_id, capability, status, created_at, updated_at) "
            "VALUES ('task-busy', 'run-busy', 'test-capability', 'running', ?, ?)",
            ("2026-10-27T00:00:00Z", "2026-10-27T00:00:00Z"),
        )

    with pytest.raises(RuntimeOperationError) as raised:
        backend.stop(None, data)

    assert raised.value.details["headline"] == "Astrid is busy (1 tasks running). Try again when they finish."
    assert raised.value.details["blockers"][0]["task_id"] == "task-busy"
    assert is_lifecycle_refusal(raised.value)
    assert boundary.stop_calls == 0
    assert manager_calls == []
    assert paths.discovery_path.is_file()
    assert paths.instance_lock_path.is_file()


@pytest.mark.parametrize("failure", ["changed_birth", "identity_error", "incomplete_discovery", "malformed_discovery"])
def test_backend_stop_fails_closed_without_manager_action(tmp_path, monkeypatch, failure):
    backend, data, paths, _realm, boundary, manager_calls = _installer_runtime(tmp_path, monkeypatch)
    _publish_owner(paths)
    if failure == "changed_birth":
        boundary.process_birth_identity = lambda _pid: "changed-birth"
        # A matching pair is proven stale on PID reuse in the pinned Runtime.
        # Keep this refusal case uncertain by retaining an inconsistent lock.
        marker = read_json(paths.instance_lock_path)
        marker["process_birth_id"] = "another-recorded-birth"
        write_json(paths.instance_lock_path, marker)
    elif failure == "identity_error":
        boundary.identity_error = OSError("identity observation unavailable")
    elif failure == "incomplete_discovery":
        write_json(paths.discovery_path, {"pid": 777, "runtime_instance_id": "test-instance"})
    elif failure == "malformed_discovery":
        paths.discovery_path.write_text("{", encoding="utf-8")

    with pytest.raises(RuntimeError):
        backend.stop(None, data)

    assert boundary.stop_calls == 0
    assert manager_calls == []
    assert paths.instance_lock_path.is_file()


def test_backend_stop_cleans_proven_stale_owner_under_runtime_fence(tmp_path, monkeypatch):
    backend, data, paths, _realm, boundary, manager_calls = _installer_runtime(tmp_path, monkeypatch)
    _publish_owner(paths)
    boundary.live = False
    backend.stop(None, data)

    assert boundary.stop_calls == 0
    assert manager_calls == ["disable", "stop"]
    assert not paths.discovery_path.exists()
    assert not paths.instance_lock_path.exists()


def test_cli_rejects_removed_repair_flag():
    from astrid.installer.cli import parser

    with pytest.raises(SystemExit) as failure:
        parser().parse_args(["--repair"])

    assert failure.value.code == 2


@pytest.mark.parametrize("details", [None, {}, [], "unsafe", {"safe": None},
                                     {"safe": 0}, {"safe": "false"}, {"safe": True},
                                     {"task_count": 1}, {"cause_details": {"safe": False}}])
def test_initial_stop_without_explicit_lifecycle_report_rolls_back(tmp_path, details):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    failure = RuntimeOperationError("stop failed", details=details)
    stops = []

    def stop(version, workspace):
        stops.append((version, workspace))
        if len(stops) == 1:
            raise failure

    backend.stop = stop
    with pytest.raises(RuntimeOperationError) as raised:
        Installer(root, data, backend, say=lambda _: None).run("update", {})

    assert raised.value is failure
    assert stops == [(old, data), (old, data)]
    assert current(root) == old
    assert read_json(root / "update-transaction.json")["step"] == "rolled_back"
    assert [call[0] for call in backend.calls] == [
        "stage", "validate_candidate", "register", "start", "verify"]


@pytest.mark.parametrize("exception_type", [ValueError, KeyboardInterrupt])
def test_initial_non_runtime_stop_exception_retries_before_rollback(tmp_path, exception_type):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    failure = exception_type("stop failed")
    # An arbitrary exception carrying lookalike details is not a Runtime report.
    failure.details = {"safe": False}
    stops = []

    def stop(version, workspace):
        stops.append(version)
        if len(stops) == 1:
            raise failure

    backend.stop = stop
    with pytest.raises(exception_type) as raised:
        Installer(root, data, backend, say=lambda _: None).run("update", {})

    assert raised.value is failure
    assert stops == [old, old]
    assert current(root) == old
    assert read_json(root / "update-transaction.json")["step"] == "rolled_back"


def test_uncertain_stop_then_refused_rollback_leaves_journal_for_repeated_recovery(tmp_path):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    refused = RuntimeOperationError("busy on retry", details={"safe": False, "task_count": 1})
    stops = []

    def stop(version, workspace):
        stops.append(version)
        if len(stops) == 1:
            raise RuntimeOperationError("stop result lost")
        raise refused

    backend.stop = stop
    installer = Installer(root, data, backend, say=lambda _: None)
    with pytest.raises(RuntimeOperationError) as raised:
        installer.run("update", {})
    assert raised.value is refused
    journal = root / "update-transaction.json"
    before = journal.read_bytes()
    assert read_json(journal)["step"] == "stopping"
    for _ in range(3):
        with pytest.raises(RuntimeOperationError) as retry:
            Installer(root, data, backend, say=lambda _: None)._recover_update()
        assert retry.value is refused
        assert journal.read_bytes() == before
        assert current(root) == old
    assert [call[0] for call in backend.calls] == ["stage", "validate_candidate"]
    backend.stop = lambda *_: None
    Installer(root, data, backend, say=lambda _: None)._recover_update()
    assert read_json(journal)["step"] == "rolled_back"
    assert current(root) == old
    assert [call[0] for call in backend.calls][-3:] == ["register", "start", "verify"]


@pytest.mark.parametrize("phase", ["backup", "upgrade", "verify"])
def test_later_lifecycle_report_runs_rollback_without_terminal_refusal(tmp_path, phase):
    root, data, old, backend = _installed_lifecycle_backend(tmp_path)
    failure = RuntimeOperationError("later refusal", details={"safe": False})
    calls = []
    original = getattr(backend, phase)

    def fail_once(*args, **kwargs):
        calls.append(phase)
        if len(calls) == 1:
            raise failure
        return original(*args, **kwargs)

    setattr(backend, phase, fail_once)
    backend.restore = lambda *_: backend.calls.append(("restore",))
    with pytest.raises(RuntimeOperationError) as raised:
        Installer(root, data, backend, say=lambda _: None).run("update", {})
    assert raised.value is failure
    journal = read_json(root / "update-transaction.json")
    assert journal["step"] == "rolled_back"
    assert "outcome" not in journal
    assert current(root) == old
    assert [call[0] for call in backend.calls].count("stop") >= 2


def test_real_c1_post_stop_failure_retries_fence_before_old_activation(tmp_path, monkeypatch):
    backend, data, paths, realm, boundary, manager_calls = _installer_runtime(tmp_path, monkeypatch)
    root = backend.root
    folder = root / "versions" / "old"
    folder.mkdir(parents=True)
    # An R1-to-R1 update, like the legacy transaction tests above: an R0
    # selection is refused before the fence (core.Installer.run, "R0 requires
    # the copy-only upgrade boundary"; test_installer_r0_entry).
    old = Version(folder, Path(sys.executable), folder / "profile.json", {}, release=1)
    write_json(folder / "version.json", old.document())
    switch(root, old)
    candidate = Version(root / "versions" / "new", Path(sys.executable), folder / "profile.json", {}, release=1)
    record = {"owner": LABEL, "program_root": str(root), "data_root": str(data)}
    write_json(backend.service.selection, record)
    backend.service.validate_stop_target = lambda *_args, **_kwargs: None
    backend.publish_launch_admission = lambda *_: None
    _publish_owner(paths)
    admissions = []
    from contextlib import contextmanager
    from runtime_protocol.lifecycle import interruption_fence
    bootstrap = importlib.import_module("astrid_runtime.bootstrap")

    @contextmanager
    def fence(selected_realm, **kwargs):
        admissions.append(selected_realm)
        with interruption_fence(selected_realm, **kwargs) as report:
            yield report

    monkeypatch.setattr(bootstrap, "interruption_fence", fence)
    failure = RuntimeOperationError("manager failed after stop", details={"safe": False, "task_count": 1})

    def manager_stop():
        manager_calls.append("stop")
        if manager_calls.count("stop") == 1:
            raise failure

    backend.service.stop = manager_stop
    activated = []
    backend.stage = lambda *_: candidate
    backend.validate_candidate = lambda *_: None
    backend.has_workspace = lambda *_: True
    backend.workspace = lambda *_: {"realm_id": "realm-1", "realm_root": str(realm)}
    backend.backup = lambda *_: pytest.fail("failed stop cannot start backup")
    backend.register = lambda previous, _: activated.append(("register", previous))
    backend.start = lambda previous, _: activated.append(("start", previous))
    backend.verify = lambda previous, *_, **_kwargs: activated.append(("verify", previous))
    backend.finish = lambda *_: pytest.fail("failed update cannot finish")
    with pytest.raises(RuntimeOperationError) as raised:
        Installer(root, data, backend, say=lambda _: None).run("update", {})

    assert raised.value.details == {"cause_details": failure.details}
    assert len(admissions) == 2
    assert boundary.stop_calls == 2
    assert manager_calls == ["disable", "stop", "disable", "stop"]
    assert activated == [("register", old), ("start", old), ("verify", old)]
    assert read_json(root / "update-transaction.json")["step"] == "rolled_back"
    assert current(root) == old


def test_repair_restarts_healthy_service_after_fixing_stale_chat_command(tmp_path, monkeypatch):
    from astrid.installer.backend import Backend

    root, data = tmp_path / 'program', tmp_path / 'data'
    folder = root / 'versions' / 'selected'
    python = folder / 'py' / 'bin' / 'python'
    python.parent.mkdir(parents=True)
    python.write_text('python')
    services, profile = folder / 'services.json', folder / 'profile.json'
    write_json(services, {'services': [{'name': 'chat', 'env': {'ASTRID_ACP_COMMAND': str(root / 'versions' / 'pruned' / 'astrid')}}]})
    write_json(profile, {'service_declaration': str(services)})
    version = Version(folder, python, profile, {})
    write_json(folder / 'version.json', version.document())
    switch(root, version)
    backend = Backend(root, tmp_path / 'log', tmp_path / 'uv', say=lambda _: None)
    monkeypatch.setattr(backend, 'workspace', lambda *_: {'realm_id': 'realm'})
    calls = []
    monkeypatch.setattr(backend, 'verify', lambda *args, **kwargs: calls.append('verify'))
    monkeypatch.setattr(backend, 'restart_required', lambda: False)
    for name in ('stop', 'register', 'start', 'open'):
        monkeypatch.setattr(backend, name, lambda *args, name=name: calls.append(name))
    Installer(root, data, backend, say=lambda _: None).run('repair', {})
    default = str(python.with_name('astrid.exe')) if sys.platform == 'win32' else 'astrid'
    assert json.loads(services.read_text())['services'][0]['env']['ASTRID_ACP_COMMAND'] == default
    assert calls == ['verify', 'stop', 'register', 'start', 'verify', 'open']


def test_pinokio_repair_chat_command_before_registration(tmp_path, monkeypatch):
    from astrid.installer.backend import Backend

    root, data = tmp_path / 'program', tmp_path / 'data'
    folder = root / 'versions' / 'selected'
    python = folder / 'py' / 'bin' / 'python'
    python.parent.mkdir(parents=True)
    python.write_text('python')
    services, profile = folder / 'services.json', folder / 'profile.json'
    write_json(services, {'services': [{'name': 'chat', 'env': {'ASTRID_ACP_COMMAND': str(root / 'versions' / 'pruned' / 'astrid')}}]})
    write_json(profile, {'service_declaration': str(services)})
    version = Version(folder, python, profile, {})
    write_json(folder / 'version.json', version.document())
    switch(root, version)
    backend = Backend(root, tmp_path / 'log', tmp_path / 'uv', say=lambda _: None, managed_by='pinokio')
    monkeypatch.setattr(backend, 'workspace', lambda *_: {'realm_id': 'realm'})
    default = str(python.with_name('astrid.exe')) if sys.platform == 'win32' else 'astrid'
    calls = []
    def register(*_args):
        assert json.loads(services.read_text())['services'][0]['env']['ASTRID_ACP_COMMAND'] == default
        calls.append('register')
    monkeypatch.setattr(backend, 'register', register)
    monkeypatch.setattr(backend, 'sync_skills', lambda *_: calls.append('sync'))
    Installer(root, data, backend, say=lambda _: None, managed_by='pinokio').run('repair', {})
    assert calls == ['register', 'sync']


def _runtime_with_discovery(tmp_path, monkeypatch, pid, birth, *, foreground=False):
    from runtime_protocol import platform
    backend, data, paths, realm, boundary, _calls = _installer_runtime(tmp_path, monkeypatch)
    # Historical Timeline tests gain the canonical realm and paired publication
    # required by the R1 C1 interface, while identity observation stays real.
    _publish_owner(paths, pid=pid, birth=birth)
    boundary.is_pid_alive = lambda owner: platform.process_identity(owner) is not None
    boundary.process_birth_identity = lambda owner: (platform.process_identity(owner) or {}).get('birth_id')
    backend._test_boundary = boundary
    if foreground:
        record = backend.service.recorded()
        record['foreground'] = {'pid': pid, 'birth_id': birth, 'realm_id': 'realm-1', 'realm_root': str(realm)}
        backend.service.recorded = lambda: record.copy()
        from astrid.installer.service import Service
        backend.service.stop_foreground = lambda **kwargs: Service.stop_foreground(backend.service, **kwargs)
    return backend, data, paths.discovery_path


def test_repair_skips_down_for_proven_dead_runtime_and_keeps_discovery(tmp_path, monkeypatch):
    from runtime_protocol import platform

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        identity = platform.process_identity(child.pid)
        assert identity and identity["birth_id"]
        child.kill()
        child.wait(timeout=5)
        backend, data, discovery = _runtime_with_discovery(
            tmp_path, monkeypatch, child.pid, identity["birth_id"], foreground=True
        )
        folder = backend.root / "versions" / "installed"
        folder.mkdir(parents=True)
        # Repair of a release-1 installation: an R0 selection is refused before the
        # repair runs (core.Installer.run, "R0 requires the copy-only upgrade
        # boundary"; test_installer_r0_entry).
        old = Version(folder, folder / "py/bin/python", folder / "profile.json", {}, release=1)
        old.python.parent.mkdir(parents=True)
        old.python.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        write_json(folder / "version.json", old.document())
        switch(backend.root, old)
        backend.runtime = lambda *_args, **_kwargs: pytest.fail("must not call down for a proven dead owner")
        backend.workspace = lambda *_args: {"realm_id": "kept-realm", "realm_root": str(data / "realm")}
        calls = []
        backend.register = lambda *_args: calls.append("register")
        backend.start = lambda *_args: calls.append("start")
        def verify(*_args, timeout=90):
            if timeout == 3:
                calls.append("verify-unhealthy")
                raise VerificationError("the recorded Runtime is dead")
            calls.append("verify")
        backend.verify = verify
        backend.open = lambda: calls.append("open")

        Installer(backend.root, data, backend, say=lambda _line: None).run("install", {"release": 1})

        assert calls == ["verify-unhealthy", "register", "start", "verify", "open"]
        assert not discovery.exists(), "C1 removes the proven stale publication after its fenced stop"
        assert backend._test_boundary.stop_calls == 0
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_stop_uses_runtime_down_for_matching_live_owner(tmp_path, monkeypatch):
    from runtime_protocol import platform

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        identity = platform.process_identity(child.pid)
        assert identity and identity["birth_id"]
        backend, data, discovery = _runtime_with_discovery(
            tmp_path, monkeypatch, child.pid, identity["birth_id"]
        )
        calls = []

        def stop_owner(**kwargs):
            calls.append((kwargs["pid"], kwargs["process_birth_id"]))
            return {"status": "stopped"}

        backend._test_boundary.stop_owner = stop_owner
        backend.runtime = lambda *_args, **_kwargs: pytest.fail("C1 must own the down handoff")
        backend.stop(None, data)

        assert calls == [(child.pid, identity["birth_id"])]
        assert not discovery.exists()
    finally:
        child.terminate()
        child.wait(timeout=5)


@pytest.mark.parametrize("observation", ["changed_birth", "error"])
def test_stop_fails_closed_when_runtime_owner_identity_is_uncertain(tmp_path, monkeypatch, observation):
    from runtime_protocol import platform

    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        observed = platform.process_identity(child.pid)
        assert observed and observed["birth_id"]
        backend, data, discovery = _runtime_with_discovery(
            tmp_path, monkeypatch, child.pid, observed["birth_id"]
        )
        if observation == "changed_birth":
            monkeypatch.setattr(platform, "process_identity", lambda pid: {
                "pid": pid, "birth_id": "a-different-process-incarnation"
            })
            # An unpaired birth is uncertain; a complete matched pair is
            # positively stale and has its own no-signal cleanup coverage.
            marker_path = discovery.with_name("instance.lock")
            marker = read_json(marker_path)
            marker["process_birth_id"] = "inconsistent-lock-birth"
            write_json(marker_path, marker)
        else:
            def fail_observation(_pid):
                raise OSError("identity observation unavailable")
            monkeypatch.setattr(platform, "process_identity", fail_observation)
        backend.runtime = lambda *_args, **_kwargs: pytest.fail("must not signal an uncertain owner")
        stopped = []
        backend.service.stop = lambda: stopped.append(True)

        with pytest.raises(RuntimeError):
            backend.stop(None, data)

        assert discovery.is_file()
        assert stopped == []
        assert backend._test_boundary.stop_calls == 0
    finally:
        child.terminate()
        child.wait(timeout=5)


@pytest.mark.parametrize(("pid", "birth", "missing_birth"), [
    (True, "birth-1", False), (0, "birth-1", False), ("7", "birth-1", False),
    (7, "", False), (7, None, True),
])
def test_stop_fails_closed_for_incomplete_discovery_identity(
    tmp_path, monkeypatch, pid, birth, missing_birth
):
    backend, data, discovery = _runtime_with_discovery(tmp_path, monkeypatch, pid, birth)
    if missing_birth:
        value = json.loads(discovery.read_text(encoding="utf-8"))
        del value["process_birth_id"]
        write_json(discovery, value)
    backend.runtime = lambda *_args, **_kwargs: pytest.fail("must not signal an incomplete owner record")
    stopped = []
    backend.service.stop = lambda: stopped.append(True)

    with pytest.raises(RuntimeError):
        backend.stop(None, data)

    assert discovery.is_file()
    assert stopped == []
    assert backend._test_boundary.stop_calls == 0


@pytest.mark.parametrize("contents", ["{}", "[]", "{"])
def test_stop_does_not_treat_malformed_or_empty_discovery_as_removed(tmp_path, monkeypatch, contents):
    backend, data, discovery = _runtime_with_discovery(tmp_path, monkeypatch, 7, "birth-1")
    discovery.write_text(contents, encoding="utf-8")
    backend.runtime = lambda *_args, **_kwargs: pytest.fail("must not signal an unverified owner")
    stopped = []
    backend.service.stop = lambda: stopped.append(True)

    with pytest.raises(RuntimeError):
        backend.stop(None, data)

    assert discovery.is_file()
    assert stopped == []
    assert backend._test_boundary.stop_calls == 0


def test_stop_treats_discovery_removed_during_read_as_stopped(tmp_path, monkeypatch):
    backend, data, discovery = _runtime_with_discovery(tmp_path, monkeypatch, 7, "birth-1")
    original_open = os.open
    service_stopped = []

    def remove_before_read(path, *args, **kwargs):
        # Runtime's fenced stop reads the discovery itself (os.open, no symlink follow).
        if Path(path) == discovery:
            discovery.unlink()
            discovery.with_name("instance.lock").unlink()
            raise FileNotFoundError(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", remove_before_read)
    backend.runtime = lambda *_args, **_kwargs: pytest.fail("removed discovery needs no Runtime down")
    backend.service.stop = lambda: service_stopped.append(True)

    backend.stop(None, data)

    assert service_stopped == [True]
    assert not discovery.exists()



def test_backend_stop_reused_pid_with_matching_publications_never_signals_new_owner(tmp_path, monkeypatch):
    from runtime_protocol import platform
    from unittest.mock import Mock

    backend, data, paths, _realm, boundary, manager_calls = _installer_runtime(tmp_path, monkeypatch)
    _publish_owner(paths)
    boundary.process_birth_identity = lambda _pid: 'new-owner-birth'
    signal = Mock(side_effect=AssertionError('reused PID belongs to another process'))
    monkeypatch.setattr(platform, 'signal_process', signal)

    backend.stop(None, data)

    signal.assert_not_called()
    assert boundary.stop_calls == 0
    assert boundary.live is True
    assert boundary.process_birth_identity(777) == 'new-owner-birth'
    assert manager_calls == ['disable', 'stop']
    assert not paths.discovery_path.exists()
    assert not paths.instance_lock_path.exists()


@pytest.mark.parametrize("manager", [None, "pinokio"])
@pytest.mark.parametrize("delete_data", [False, True])
def test_uninstall_composes_owned_skill_cleanup_before_program_removal(
        tmp_path, monkeypatch, manager, delete_data, capsys):
    from astrid.installer import cli
    from tests.installer_skill_fixtures import edit_and_foreign, skill_installation

    env = skill_installation(tmp_path, monkeypatch, manager=manager)
    edited, edit_bytes, foreign, foreign_file = edit_and_foreign(env)
    owned_copy = env.targets["codex"]
    # Include an owned descriptor-backed link as well as owned marked copies.
    from astrid.skills import list_skills
    declared = next(d for d in list_skills() if d.pack_id == "_core")
    owned_link = env.targets["codex"].parent / "astrid-owned"
    owned_link.symlink_to(declared.skill_dir, target_is_directory=True)
    # Codex fence edits must preserve all surrounding user bytes.
    agents_md = owned_copy.parent.parent / "AGENTS.md"
    outside = b"user before  \r\n\r\n"
    agents_md.write_bytes(outside + agents_md.read_bytes() + b"\r\nuser after  \r\n")
    policy = env.backend.service.recorded()["choices"]
    events = []
    remove = env.backend.remove

    def stop(version, _data):
        assert version == env.old
        assert owned_copy.exists() and owned_link.is_symlink()
        events.append("stop")

    def remove_programs(*args, **kwargs):
        assert events == ["stop", "unregister"]
        assert env.old.python.is_file()
        assert not owned_copy.exists() and not owned_link.is_symlink()
        assert edited.read_bytes() == edit_bytes and foreign.is_symlink()
        assert agents_md.read_bytes() == outside + b"\n\r\nuser after  \r\n"
        events.append("remove")
        return remove(*args, **kwargs)

    unregister = env.backend.unregister

    def unregister_after_cleanup():
        assert not owned_copy.exists() and not owned_link.is_symlink()
        events.append("unregister")
        return unregister()

    monkeypatch.setattr(env.backend, "stop", stop)
    monkeypatch.setattr(env.backend, "unregister", unregister_after_cleanup)
    monkeypatch.setattr(env.backend, "remove", remove_programs)
    monkeypatch.setattr(env.backend.service, "unregister", lambda: events.append("service-unregister"))
    # Keep service event outside the lifecycle ordering assertion.
    if manager is None:
        monkeypatch.setattr(env.backend.service, "unregister", lambda: None)
    monkeypatch.setattr(cli, "Backend", lambda *_args, **_kwargs: env.backend)
    args = ["--uninstall", "--root", str(env.root)] + (["--delete-data"] if delete_data else [])
    assert cli.main(args) == 0
    output = capsys.readouterr().out
    assert "Astrid skill target removed:" in output
    assert f"Skill target preserved: {edited.parent}" in output
    assert f"Skill target preserved: {foreign}" in output
    assert "edited Astrid managed copy preserved" in output
    assert events == ["stop", "unregister", "remove"]
    assert not env.root.exists() and not env.old.python.exists()
    assert edited.read_bytes() == edit_bytes and foreign.is_symlink()
    assert foreign_file.read_bytes() == b"foreign bytes\n"
    assert env.sentinel.exists() is (not delete_data)
    assert env.data.exists() is (not delete_data)
    if not delete_data:
        assert env.sentinel.read_bytes() == b"workspace bytes\r\n"
        assert "Workspace kept" in output
    record = env.backend.service.recorded()
    assert record["choices"] == policy and record["uninstalled"] is True
    if manager:
        assert "managed_by" not in record and "program_root" not in record


@pytest.mark.parametrize("failure", ["process", "invalid-json"])
def test_uninstall_skill_cleanup_failure_retains_selected_source(tmp_path, monkeypatch, failure):
    from tests.installer_skill_fixtures import skill_installation

    env = skill_installation(tmp_path, monkeypatch)
    before = env.backend.service.selection.read_bytes()
    monkeypatch.setattr(env.backend, "stop", lambda *_args: None)

    def fail(*_args, **_kwargs):
        if failure == "process":
            raise subprocess.CalledProcessError(1, [str(env.old.python)], output="cleanup failed")
        return "invalid json"

    monkeypatch.setattr(env.backend, "run", fail)
    with pytest.raises(RuntimeError, match="skill cleanup failed; program files were kept"):
        Installer(env.root, env.data, env.backend, say=lambda _: None).run("uninstall", {})
    assert env.old.python.is_file() and env.root.exists()
    assert env.backend.service.selection.read_bytes() == before
    assert all(target.exists() for target in env.targets.values())
    assert env.sentinel.read_bytes() == b"workspace bytes\r\n"


@pytest.mark.parametrize("requested", [
    {"skills": False, "skill_copies": True},
    {"skills": True, "skill_copies": False},
])
def test_ordinary_update_applies_saved_skill_policy(tmp_path, monkeypatch, requested):
    from astrid.installer.choices import resolve_choices
    from tests.installer_skill_fixtures import skill_installation

    env = skill_installation(tmp_path, monkeypatch)
    candidate = env.version("new", 12)
    policy = resolve_choices(saved=requested, existing_install=True)
    record = env.backend.service.recorded()
    write_json(env.backend.service.selection, {**record, "choices": policy})
    env.backend.service.choices = policy
    execute = env.backend.run

    def run(argv, **kwargs):
        if "-c" in argv and "inspect_canonical_schema" in str(argv[argv.index("-c") + 1]):
            return json.dumps({"identity": {"version": 31}, "target": 31})
        return execute(argv, **kwargs)

    monkeypatch.setattr(env.backend, "run", run)
    monkeypatch.setattr(env.backend, "stage", lambda *_: candidate)
    monkeypatch.setattr(env.backend, "validate_candidate", lambda *_: None)
    monkeypatch.setattr(env.backend, "stop", lambda *_: None)
    monkeypatch.setattr(env.backend, "register", lambda version, _data: env.backend.persist_identity(version))
    monkeypatch.setattr(env.backend, "start", lambda *_: None)
    monkeypatch.setattr(env.backend, "verify", lambda *_, **_kwargs: None)
    monkeypatch.setattr(env.backend, "open", lambda: None)
    installer = Installer(env.root, env.data, env.backend, say=lambda _: None)
    installer.run("update", {"release": 12})
    assert current(env.root) == candidate
    assert installer.outcomes["skills"]["ok"]
    assert env.backend.service.recorded()["choices"] == policy
    assert env.sentinel.read_bytes() == b"workspace bytes\r\n"
    for target in env.targets.values():
        if requested["skills"]:
            assert target.is_symlink()
        else:
            assert not target.exists() and not target.is_symlink()
