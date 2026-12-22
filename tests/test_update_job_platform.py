import base64
import hashlib
import json
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest
from runtime_protocol import platform as runtime_platform

from astrid.installer import update_job
from astrid.installer import update_job_platform as platform
from astrid.installer.core import Version, write_json


@pytest.fixture(autouse=True)
def simulated_posix_user(monkeypatch):
    # Linux/macOS command captures also run on Windows, which has no getuid.
    monkeypatch.setattr(platform.os, "getuid", getattr(platform.os, "getuid", lambda: 501), raising=False)


OPERATION = "0123456789abcdef0123456789abcdef"


def job(tmp_path):
    root = tmp_path / "Astrid user's 安装"
    root.mkdir()
    return {"job_name": "astrid-update-" + OPERATION, "operation_id": OPERATION,
            "program_root": str(root), "log_path": str(root / "logs" / "update.log"),
            "home": str(tmp_path / "install-home")}


def completed(args, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args, returncode, stdout, stderr)


def test_describe_is_durable_and_does_not_register(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(platform, "_run", lambda args: calls.append(args) or completed(args))
    record = job(tmp_path)
    command = ["/opt/Astrid's app/astrid", "apply", "--title", "über 雪"]

    linux = platform.describe(record, command, system="linux")
    mac = platform.describe(record, command, system="darwin")

    assert calls == []
    assert linux["kind"] == "systemd-user-transient"
    assert linux["user"] == str(platform.os.getuid())
    assert linux["unit"] == "astrid-update-" + OPERATION + ".service"
    assert mac["kind"] == "launchd-gui-one-shot"
    assert mac["name"] == "astrid-update-" + OPERATION
    assert mac["domain"] == f"gui/{platform.os.getuid()}"
    assert Path(mac["plist_path"]).name.endswith(".plist")
    assert linux["command"] == command


def test_linux_launch_exact_transient_argv_and_log_redirection(tmp_path, monkeypatch):
    # UR-15: no --expand-environment=no (systemd 249 rejects it); an argv without $ passes through unescaped
    # (a $ is escaped as $$: see the escaping tests below).
    record = job(tmp_path)
    record["log_path"] = str(Path(record["program_root"]) / "logs 50% 李's" / "update.log")
    command = ["/path with spaces/%h worker", "--arg", "it's 雪 %% \"quoted\""]
    descriptor = platform.describe(record, command, system="linux")
    calls = []
    monkeypatch.setattr(platform, "_run", lambda args: calls.append(args) or completed(args))

    platform.launch(descriptor, command, record["log_path"], system="linux")

    escaped_log = record["log_path"].replace("%", "%%")
    assert calls == [["systemd-run", "--user", "--no-block",
                      "--unit=" + descriptor["name"], "--collect",
                      "--property=Type=oneshot", "--property=Restart=no",
                      "--setenv=HOME=" + record["home"],
                      "--property=StandardOutput=append:" + escaped_log,
                      "--property=StandardError=append:" + escaped_log,
                      "--", *command]]


def systemd_expand(native, env):
    """systemd.service(5) ExecStart expansion at exec time: the path is literal; in each argument "$$" is a
    literal "$", "${NAME}" is replaced inside a word, and an argument that is exactly "$NAME" becomes the
    variable's whitespace-split words. Anything else stays as written. Returns (path, argv)."""
    import re as regex
    argv = []
    for arg in native:
        whole = regex.fullmatch(r"\$([A-Za-z_][A-Za-z0-9_]*)", arg)
        if whole:
            argv.extend(env.get(whole.group(1), "").split())
            continue
        argv.append(regex.sub(r"\$\$|\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
                              lambda m: "$" if m.group(0) == "$$" else env.get(m.group(1), ""), arg))
    return native[0], argv


def effective_command(native, env):
    """What actually runs: systemd's expansion, then (for the /bin/sh form) sh's exec "$0" "$@"."""
    path, argv = systemd_expand(native, env)
    if path == "/bin/sh":
        assert argv[1:3] == ["-c", 'exec "$0" "$@"']
        return argv[3:]
    assert path == argv[0]
    return argv


ODD_PATHS = [
    "/opt/Astrid $HOME/python",
    "/opt/${HOME} and $$ and $/python",
    "/opt/50% %h %% O'Brien \"雪\" spaced/python",
    "/opt/plain/python",
]


@pytest.mark.parametrize("interpreter", ODD_PATHS)
@pytest.mark.parametrize("job_file", ["/data/in $HOME ${HOME} $$ %h 'q\" s/worker.py", "/data/plain/worker.py"])
def test_linux_launch_escapes_dollar_so_systemd_runs_the_exact_paths(tmp_path, monkeypatch, interpreter, job_file):
    # Without --expand-environment=no (absent before 254, and off by default after), systemd expands
    # $NAME, ${NAME} and $$ in ExecStart arguments (probe on 249); every $ is passed as $$ instead.
    record = job(tmp_path)
    command = [interpreter, "-B", "-X", "utf8", "-I", job_file]
    descriptor = platform.describe(record, command, system="linux")
    assert descriptor["command"] == command  # descriptors (and digests) keep the logical argv
    calls = []
    monkeypatch.setattr(platform, "_run", lambda args: calls.append(args) or completed(args))
    platform.launch(descriptor, command, record["log_path"], system="linux")
    native = calls[-1][calls[-1].index("--") + 1:]
    assert "--expand-environment=no" not in calls[-1]
    assert native == platform.systemd_exec_argv(command)
    env = {"HOME": "/home/runner", "PATH": "/usr/bin:/bin"}
    assert effective_command(native, env) == command
    if "$" not in interpreter and "$" not in job_file:
        assert native == command

    # The registered unit stores the native argv unexpanded; it is recognised as this command.
    exec_start = " ".join(shlex.quote(item) for item in [
        "a(sasbttttuii)", "1", native[0], str(len(native)), *native,
        "false", "0", "0", "0", "0", "0", "0", "0"]) + "\n"
    monkeypatch.setattr(platform, "_run", lambda args: completed(
        args, stdout="loaded\n" if "--property=LoadState" in args else exec_start))
    assert platform.is_registered(descriptor, command, system="linux") is True
    if "$" in interpreter or "$" in job_file:
        literal = " ".join(shlex.quote(item) for item in [
            "a(sasbttttuii)", "1", command[0], str(len(command)), *command,
            "false", "0", "0", "0", "0", "0", "0", "0"]) + "\n"
        monkeypatch.setattr(platform, "_run", lambda args: completed(
            args, stdout="loaded\n" if "--property=LoadState" in args else literal))
        with pytest.raises(RuntimeError, match="does not match"):  # an unescaped unit would run another path
            platform.is_registered(descriptor, command, system="linux")


@pytest.mark.skipif(sys.platform == "win32", reason="runs /bin/sh as systemd would")
def test_linux_escaped_argv_really_runs_an_interpreter_whose_path_has_dollar(tmp_path):
    odd = tmp_path / "py $HOME ${HOME} $$ %h 'q\" s"
    odd.mkdir()
    interpreter = odd / "python"
    interpreter.symlink_to(sys.executable)
    worker = tmp_path / "job $HOME %h" / "worker.py"
    worker.parent.mkdir()
    worker.write_text("import json, sys\nprint(json.dumps(sys.argv))\n", encoding="utf-8")
    command = [str(interpreter), "-B", "-X", "utf8", "-I", str(worker)]
    native = platform.systemd_exec_argv(command)
    assert native[0] == "/bin/sh"
    path, argv = systemd_expand(native, {"HOME": "/home/runner"})
    ran = subprocess.run(argv, executable=path, capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr
    assert json.loads(ran.stdout) == [str(worker)]


@pytest.mark.parametrize("bad", ["/opt/line\nbreak/python", "/opt/carriage\rreturn/python"])
def test_linux_launch_refuses_a_line_break_with_a_typed_error(tmp_path, monkeypatch, bad):
    record = job(tmp_path)
    command = [bad, "-B", "-X", "utf8", "-I", "/data/worker.py"]
    descriptor = platform.describe(record, command, system="linux")
    monkeypatch.setattr(platform, "_run", lambda args: pytest.fail("must not reach systemd-run"))
    with pytest.raises(platform.UpdateJobPathUnsupported, match="line break"):
        platform.launch(descriptor, command, record["log_path"], system="linux")


def test_linux_query_distinguishes_active_inactive_unknown_and_cleanup(tmp_path, monkeypatch):
    descriptor = platform.describe(job(tmp_path), ["worker"], system="linux")
    responses = [completed([], stdout="active\n"), completed([], stdout="inactive\n"),
                 completed([], returncode=4, stderr="Unit not found")]
    monkeypatch.setattr(platform, "_run", lambda args: responses.pop(0))
    assert platform.is_active(descriptor)
    assert not platform.is_active(descriptor)
    assert not platform.is_active(descriptor)

    monkeypatch.setattr(platform, "_run", lambda args: completed(args, stdout="active\n"))
    assert platform.cleanup(descriptor) is None  # --collect owns post-exit removal

    monkeypatch.setattr(platform, "_run", lambda args: completed(args, returncode=1, stderr="dbus failed"))
    with pytest.raises(RuntimeError, match="Could not query"):
        platform.is_active(descriptor)


def test_linux_cleanup_accepts_already_collected_unit(tmp_path, monkeypatch):
    descriptor = platform.describe(job(tmp_path), ["worker"], system="linux")
    calls = []

    def run(args):
        calls.append(args)
        if args[0] == "systemctl" and "show" in args:
            return completed(args, stdout="inactive\n")
        return completed(args, returncode=1, stderr=f"Unit {descriptor['name']} not loaded.")

    monkeypatch.setattr(platform, "_run", run)
    assert platform.cleanup(descriptor) is None
    assert calls[-1] == ["systemctl", "--user", "reset-failed", descriptor["name"]]


def test_mac_launch_writes_private_one_shot_plist_with_literal_argv(tmp_path, monkeypatch):
    record = job(tmp_path)
    command = ["/Applications/Astrid's app/bin/worker", "--name", "雪 ' hello"]
    descriptor = platform.describe(record, command, system="darwin")
    calls = []
    monkeypatch.setattr(platform, "_run", lambda args: calls.append(args) or completed(args))

    platform.launch(descriptor, command, record["log_path"], system="darwin")

    plist = Path(descriptor["plist_path"])
    assert plist.exists()
    assert plist.stat().st_mode & 0o777 == 0o600
    tree = ET.parse(plist)
    values = tree.getroot().find("dict")
    items = list(values)
    decoded = {items[index].text: items[index + 1] for index in range(0, len(items), 2)}
    assert [x.text for x in decoded["ProgramArguments"]] == command
    assert decoded["RunAtLoad"].tag == "true"
    assert "KeepAlive" not in decoded
    assert "StartCalendarInterval" not in decoded
    assert calls == [["launchctl", "bootstrap", descriptor["domain"], str(plist)]]


def test_mac_update_job_plist_pins_the_home_the_install_record_is_found_through(tmp_path, monkeypatch):
    record = job(tmp_path)
    command = ["worker"]
    install_home = tmp_path / "install-home"
    monkeypatch.setattr(platform.Path, "home", classmethod(lambda cls: install_home))
    descriptor = platform.describe(record, command, system="darwin")
    assert descriptor["home"] == str(install_home)
    calls = []
    monkeypatch.setattr(platform, "_run", lambda args: calls.append(args) or completed(args))

    platform.launch(descriptor, command, record["log_path"], system="darwin")

    items = list(ET.parse(descriptor["plist_path"]).getroot().find("dict"))
    decoded = {items[index].text: items[index + 1] for index in range(0, len(items), 2)}
    assert [child.text for child in decoded["EnvironmentVariables"]] == ["HOME", str(install_home)]


def test_every_platform_descriptor_records_the_accepted_home(tmp_path, monkeypatch):
    record = job(tmp_path)
    monkeypatch.setattr(platform, "_windows_sid", lambda: "S-1-5-21-12345")
    monkeypatch.setattr(platform, "_run", lambda args: completed(args))
    for system in ("linux", "darwin", "win32"):
        descriptor = platform.describe(record, ["worker"], system=system)
        assert descriptor["home"] == record["home"], system


def test_a_legacy_job_without_a_recorded_home_stays_checkable_but_is_never_launched(tmp_path, monkeypatch):
    record = job(tmp_path)
    del record["home"]
    monkeypatch.setattr(platform, "_windows_sid", lambda: "S-1-5-21-12345")
    monkeypatch.setattr(platform, "_run", lambda args: completed(args))
    for system in ("linux", "darwin", "win32"):
        descriptor = platform.describe(record, ["worker"], system=system)
        assert "home" not in descriptor, system
        assert platform._validate(descriptor, system)[1] == descriptor["name"], system
        with pytest.raises(ValueError, match="installation home"):
            platform.launch(descriptor, ["worker"], record["log_path"], system=system)


def test_worker_wrapper_keeps_the_whole_error_and_exits_with_the_worker_code(tmp_path):
    script = platform._worker_script(["C:\\py\\python.exe", "-c", "print(1)"], tmp_path / "job.log")
    call = script.index("& $exe @workerArgs")
    # Errors continue only around the worker call, so its first stderr line cannot end the wrapper.
    assert script.index("$ErrorActionPreference = 'Continue'") < call < script.index("$ErrorActionPreference = 'Stop'", call)
    # One writer per file: the wrapper writes only its own wrapper log, never the job log.
    assert platform.wrapper_log_path(tmp_path / "astrid-update-x.log") == tmp_path / "astrid-update-x.wrapper.log"
    assert "*>> $wrapperLog" in script and "$log" not in script
    assert "exit $code" in script and "if ($null -eq $code) { $code = 1 }" in script
    assert script.count("Add-Content -LiteralPath $wrapperLog") == 1 and "exit 1 }" in script


@pytest.mark.windows_native
def test_worker_wrapper_keeps_a_multiline_traceback_and_exits_one(tmp_path):
    worker = [sys.executable, "-c", "import sys\n"
              "sys.stderr.write('Traceback (most recent call last):\\n  File \\\"x.py\\\", line 3\\n'\n"
              "                 'ValueError: the real cause\\n')\n"
              "sys.exit(1)"]
    log = tmp_path / "job.log"
    completed = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
                                platform._worker_script(worker, log)], capture_output=True, text=True, timeout=120)
    assert completed.returncode == 1
    text = log.with_name("job.wrapper.log").read_text(encoding="utf-8", errors="replace")
    assert "Traceback (most recent call last):" in text
    assert "the real cause" in text
    assert not log.exists()  # the wrapper never writes the job log


def test_mac_cleanup_retains_active_and_removes_inactive_plist_before_bootout(tmp_path, monkeypatch):
    record = job(tmp_path)
    descriptor = platform.describe(record, ["worker"], system="darwin")
    plist = Path(descriptor["plist_path"])
    plist.parent.mkdir(parents=True)
    plist.write_text("owned")
    responses = [completed([], stdout="state = running\npid = 123\n"),
                 completed([], returncode=113, stderr="Could not find service")]
    calls = []

    def run(args):
        calls.append((args, plist.exists()))
        return responses.pop(0)

    monkeypatch.setattr(platform, "_run", run)
    with pytest.raises(RuntimeError, match="still active"):
        platform.cleanup(descriptor)
    assert plist.exists()

    monkeypatch.setattr(platform, "_run", lambda args: completed(args, returncode=113,
                                                                      stderr="Could not find service"))
    assert platform.cleanup(descriptor) is None
    assert not plist.exists()

    plist.write_text("owned")
    calls = []
    monkeypatch.setattr(platform, "_run", lambda args: calls.append((args, plist.exists())) or completed(args))
    assert platform.cleanup(descriptor, finishing=True) is None
    assert calls == [(["launchctl", "bootout", f"{descriptor['domain']}/{descriptor['name']}"], False)]
    assert not plist.exists()


def test_mac_cleanup_accepts_already_absent_service(tmp_path, monkeypatch):
    descriptor = platform.describe(job(tmp_path), ["worker"], system="darwin")
    calls = []

    def run(args):
        calls.append(args)
        if args[1] == "print":
            return completed(args, returncode=113, stderr="Could not find specified service.")
        return completed(args, returncode=3, stderr="No such process")

    monkeypatch.setattr(platform, "_run", run)
    assert platform.cleanup(descriptor) is None
    assert calls == [["launchctl", "print", f"{descriptor['domain']}/{descriptor['name']}"],
                     ["launchctl", "bootout", f"{descriptor['domain']}/{descriptor['name']}"]]


def test_windows_uses_current_sid_on_demand_and_safely_encoded_arguments(tmp_path, monkeypatch):
    record = job(tmp_path)
    calls = []

    def run(args):
        calls.append(args)
        script = base64.b64decode(args[-1]).decode("utf-16le") if "-EncodedCommand" in args else ""
        if "WindowsIdentity" in script:
            return completed(args, stdout="S-1-5-21-12345\n")
        return completed(args)

    monkeypatch.setattr(platform, "_run", run)
    command = [r"C:\Program Files\Astrid\worker.exe", "--label", "雪 O'Brien"]
    descriptor = platform.describe(record, command, system="win32")
    assert descriptor["user"] == "S-1-5-21-12345"
    assert "WindowsIdentity" in base64.b64decode(calls[0][-1]).decode("utf-16le")

    platform.launch(descriptor, command, record["log_path"], system="win32")
    task_script = base64.b64decode(calls[-1][-1]).decode("utf-16le")
    assert descriptor["name"] == "astrid-update-" + OPERATION
    assert "New-ScheduledTaskPrincipal -UserId 'S-1-5-21-12345' -LogonType Interactive -RunLevel Limited" in task_script
    assert "Register-ScheduledTask" in task_script
    assert "Start-ScheduledTask" in task_script
    assert "-TaskPath '\\'" in task_script
    worker_encoded = __import__("re").search(r"-EncodedCommand ([A-Za-z0-9+/=]+)", task_script).group(1)
    worker_script = base64.b64decode(worker_encoded).decode("utf-16le")
    assert "O''Brien" in worker_script
    assert "雪" in worker_script
    assert "*>> $wrapperLog" in worker_script and "$log" not in worker_script
    assert "-Trigger" not in task_script
    assert "-Repetition" not in task_script
    assert "Restart" not in task_script
    assert "-Settings $s" in task_script
    assert "-MultipleInstances IgnoreNew" in task_script
    assert "-ExecutionTimeLimit ([TimeSpan]::Zero)" in task_script
    assert "-AllowStartIfOnBatteries" in task_script
    assert "-DontStopIfGoingOnBatteries" in task_script
    assert "-StartWhenAvailable" not in task_script
    assert "-Force" not in task_script
    assert "-EncodedCommand" in calls[1]


def test_windows_powershell_is_absolute_without_stubbing_sid(tmp_path, monkeypatch):
    monkeypatch.setenv("SystemRoot", str(tmp_path / "winroot"))
    expected = str(tmp_path / "winroot" / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
    assert Path(platform._encoded_ps("1")[0]).is_absolute()
    assert platform._encoded_ps("1")[0] == expected
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        return completed(args, stdout="S-1-5-21-12345\n")

    # _windows_sid is deliberately real; only the process boundary is faked.
    monkeypatch.setattr(subprocess, "run", fake_run)
    assert platform._windows_sid() == "S-1-5-21-12345"
    assert calls[0][0] == expected and Path(calls[0][0]).is_absolute()


def _linux_worker_fixture(tmp_path, run_job_body, *, odd=" $HOME ${HOME} $$ %h %% O'Brien \"雪\""):
    operation = "abcdef0123456789abcdef0123456789"
    program_root = tmp_path / "Astrid program"
    private = program_root / "inputs"
    private.mkdir(parents=True)
    runtime_platform.private_directory(private)
    manifest, bootstrap = private / "manifest", private / "bootstrap"
    manifest.write_text("manifest", encoding="utf-8")
    bootstrap.write_text("bootstrap", encoding="utf-8")
    runtime_platform.owner_only(manifest)
    runtime_platform.owner_only(bootstrap)
    # User data with $, %, spaces and quotes lives only inside the job file.
    source = tmp_path / f"source{odd}"
    package = source / "astrid" / "installer"
    package.mkdir(parents=True)
    (source / "astrid" / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "update_job.py").write_text(
        "import os, sys\n"
        "def run_job(root, operation, epoch, nonce):\n" + run_job_body, encoding="utf-8")
    old_root = tmp_path / "old version"
    old_root.mkdir()
    profile = old_root / "profile.json"
    write_json(profile, {"runtime_checkout": str(source)})
    log = program_root / f"logs{odd}" / "update.log"
    log.parent.mkdir(parents=True)
    runtime_platform.private_directory(log.parent)
    job = {
        "operation_id": operation, "job_name": "astrid-update-" + operation,
        "program_root": str(program_root), "log_path": str(log),
        "home": str(tmp_path / "install-home"),
        "metadata": {
            "manifest_path": str(manifest), "bootstrap_path": str(bootstrap),
            "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "bootstrap_sha256": hashlib.sha256(bootstrap.read_bytes()).hexdigest(),
        },
        "attempt": {"epoch": 2, "nonce": "b" * 32, "phase": "reserved",
                    "submit": "not-issued", "wrapper_sha256": None,
                    "descriptor_sha256": None, "claim": None, "retirement": None},
    }
    old = Version(old_root, Path(sys.executable), profile, {"ASTRID_TEST_VALUE": odd}, release=7)
    return job, old, private, log


@pytest.mark.skipif(sys.platform == "win32", reason="the systemd job file runs under a POSIX owner")
def test_linux_worker_runs_from_owner_only_job_file_and_dollar_percent_are_inert(tmp_path, monkeypatch):
    monkeypatch.setattr(update_job, "sys", SimpleNamespace(platform="linux"))
    odd = " $HOME ${HOME} $$ %h %% O'Brien \"雪\""
    job, old, private, log = _linux_worker_fixture(
        tmp_path, "    print('ran', flush=True)\n"
                  "    return {'root': root, 'operation': operation, 'epoch': epoch, 'nonce': nonce,\n"
                  "            'env': os.environ.get('ASTRID_TEST_VALUE')}\n", odd=odd)

    command = update_job._worker_command(old, job)

    worker = private / f"worker-{job['operation_id']}-2-{'b' * 32}.py"
    assert command == [sys.executable, "-B", "-X", "utf8", "-I", str(worker)]
    assert command == update_job._expected_worker_command(old, job)
    assert "-c" not in command and not any("$" in part for part in command)
    assert worker.stat().st_mode & 0o777 == 0o600 and private.stat().st_mode & 0o777 == 0o700
    text = worker.read_text(encoding="utf-8")
    assert repr(odd) in text and repr(str(log)) in text  # all user data is inside the file

    # The adapter's systemd-run argv carries no user data and no expand flag.
    calls = []
    monkeypatch.setattr(platform, "_run", lambda args: calls.append(args) or completed(args))
    descriptor = platform.describe(job, command, system="linux")
    platform.launch(descriptor, command, str(log), system="linux")
    assert "--expand-environment=no" not in calls[-1]
    assert calls[-1][calls[-1].index("--") + 1:] == command

    # Run the job file as systemd would (literal argv, no shell): data comes back byte-exact.
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path / "install-home")}
    ran = subprocess.run(command, env=env, capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr
    lines = log.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "ran"
    assert json.loads(lines[-1]) == {"root": job["program_root"], "operation": job["operation_id"],
                                     "epoch": 2, "nonce": "b" * 32, "env": odd}
    record_path = platform.worker_exit_record_path(log, job["operation_id"])
    assert record_path.stat().st_mode & 0o777 == 0o600
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert {key: record[key] for key in ("format", "operation_id", "epoch", "nonce", "exit_code")} == {
        "format": "astrid-update-worker-exit/v1", "operation_id": job["operation_id"],
        "epoch": 2, "nonce": "b" * 32, "exit_code": 0}
    assert type(record["started_at"]) is int

    # The binding digest covers the file's exact text.
    assert update_job._worker_binding_digest(old, job) == update_job._worker_command_digest(
        [*command, text.removesuffix("\n")])


@pytest.mark.skipif(sys.platform == "win32", reason="the systemd job file runs under a POSIX owner")
def test_linux_worker_exit_record_reports_a_failed_worker_for_its_attempt(tmp_path, monkeypatch):
    monkeypatch.setattr(update_job, "sys", SimpleNamespace(platform="linux"))
    job, old, _, log = _linux_worker_fixture(tmp_path, "    raise RuntimeError('worker broke')\n")
    command = update_job._worker_command(old, job)
    ran = subprocess.run(command, env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60)
    assert ran.returncode == 1
    assert "worker broke" in log.read_text(encoding="utf-8")
    descriptor = platform.describe(job, command, system="linux")
    monkeypatch.setattr(platform, "_run", lambda args: completed(args, 4, ""))  # unloaded, as on 249
    result = platform.finished_result(descriptor)
    assert (result["exit_code"], result["epoch"], result["nonce"]) == (1, 2, "b" * 32)
    acknowledged = {**job, "platform": descriptor,
                    "attempt": {**job["attempt"], "submitted_at": result["started_at"]}}
    assert update_job._dead_worker_exit(acknowledged, platform) is None  # descriptor digest unbound
    acknowledged["attempt"]["descriptor_sha256"] = update_job._attempt_digest(descriptor)
    assert update_job._dead_worker_exit(acknowledged, platform) == 1
    other = {**acknowledged, "attempt": {**acknowledged["attempt"], "epoch": 3}}
    assert update_job._dead_worker_exit(other, platform) is None  # another attempt's record


@pytest.mark.skipif(sys.platform == "win32", reason="the systemd job file runs under a POSIX owner")
def test_linux_worker_runs_from_a_dollar_path_and_refuses_only_a_line_break(tmp_path, monkeypatch):
    monkeypatch.setattr(update_job, "sys", SimpleNamespace(platform="linux"))
    job, old, private, _ = _linux_worker_fixture(tmp_path / "with $HOME $$ ${HOME}", "    return {}\n")
    command = update_job._worker_command(old, job)
    assert command == [sys.executable, "-B", "-X", "utf8", "-I",
                       str(private / f"worker-{job['operation_id']}-2-{'b' * 32}.py")]
    assert effective_command(platform.systemd_exec_argv(command), {"HOME": "/home/runner"}) == command

    job, old, _, _ = _linux_worker_fixture(tmp_path / "with\nbreak", "    return {}\n")
    with pytest.raises(platform.UpdateJobPathUnsupported, match="line break"):
        update_job._worker_command(old, job)


@pytest.mark.skipif(sys.platform == "win32", reason="the systemd job file runs under a POSIX owner")
def test_linux_worker_exit_record_write_failure_never_changes_a_successful_exit(tmp_path, monkeypatch):
    monkeypatch.setattr(update_job, "sys", SimpleNamespace(platform="linux"))
    job, old, _, log = _linux_worker_fixture(tmp_path, "    return {'ok': True}\n")
    command = update_job._worker_command(old, job)
    # A directory where the record belongs makes the final replace fail with an OSError.
    platform.worker_exit_record_path(log, job["operation_id"]).mkdir()
    ran = subprocess.run(command, env={"PATH": "/usr/bin:/bin"}, capture_output=True, text=True, timeout=60)
    assert ran.returncode == 0, ran.stderr
    text = log.read_text(encoding="utf-8")
    assert '{"ok": true}' in text
    assert "Could not write the update worker exit record" in text


def test_windows_worker_command_runs_private_utf8_script_with_complex_values(tmp_path, monkeypatch):
    monkeypatch.setattr(update_job, "sys", SimpleNamespace(platform="win32"))
    operation = "abcdef0123456789abcdef0123456789"
    private = tmp_path / f"astrid-update-{operation} O'Brien 雪 inputs"
    private.mkdir()
    runtime_platform.private_directory(private)
    manifest, bootstrap = private / "manifest", private / "bootstrap"
    manifest.write_text("manifest", encoding="utf-8")
    bootstrap.write_text("bootstrap", encoding="utf-8")
    runtime_platform.owner_only(manifest)
    runtime_platform.owner_only(bootstrap)

    source = tmp_path / "source O'Brien 雪 checkout"
    package = source / "astrid" / "installer"
    package.mkdir(parents=True)
    (source / "astrid" / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "update_job.py").write_text(
        "import os\n"
        "def run_job(root, operation, epoch, nonce):\n"
        "    return {'root': root, 'operation': operation, 'env': os.environ.get('ASTRID_TEST_VALUE')}\n",
        encoding="utf-8")
    old_root = tmp_path / "old O'Brien 雪 version"
    old_root.mkdir()
    profile = old_root / "profile.json"
    write_json(profile, {"runtime_checkout": str(source)})
    log = tmp_path / "Astrid O'Brien 雪" / "logs O'Brien 雪" / "update.log"
    program_root = tmp_path / "Astrid O'Brien 雪"
    program_root.mkdir()
    log.parent.mkdir(parents=True)
    job = {
        "operation_id": operation,
        "program_root": str(program_root),
        "log_path": str(log),
        "home": str(tmp_path / "install-home"),
        "metadata": {
            "manifest_path": str(manifest), "bootstrap_path": str(bootstrap),
            "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            "bootstrap_sha256": hashlib.sha256(bootstrap.read_bytes()).hexdigest(),
        },
        "attempt": {"epoch": 1, "nonce": "b" * 32, "phase": "reserved",
                    "submit": "not-issued", "wrapper_sha256": None,
                    "descriptor_sha256": None, "claim": None, "retirement": None},
    }
    old = Version(old_root, Path(sys.executable), profile,
                  {"ASTRID_TEST_VALUE": "O'Brien with spaces 雪"}, release=7)

    worker = private / f"worker-{operation}-1-{'b' * 32}.py"
    worker.write_text("unrelated pre-existing content", encoding="utf-8")
    runtime_platform.owner_only(worker)
    with pytest.raises(ValueError, match="already exists"):
        update_job._worker_command(old, job)
    assert worker.read_text(encoding="utf-8") == "unrelated pre-existing content"
    worker.unlink()
    target = private / "unrelated target"
    target.write_text("leave this alone", encoding="utf-8")
    try:
        worker.symlink_to(target)
    except (OSError, NotImplementedError):
        pass
    else:
        with pytest.raises(ValueError, match="already exists"):
            update_job._worker_command(old, job)
        assert target.read_text(encoding="utf-8") == "leave this alone"
        worker.unlink()

    command = update_job._worker_command(old, job)

    assert command == [sys.executable, "-B", "-X", "utf8", "-I",
                       str(private / f"worker-{operation}-1-{'b' * 32}.py")]
    worker = Path(command[-1])
    assert worker.exists() and runtime_platform.is_owner_only(worker)

    # Capture the actual Windows adapter wrapper generated around this argv.
    record = {"job_name": "astrid-update-" + operation, "operation_id": operation,
              "program_root": str(program_root), "log_path": str(log),
              "home": str(tmp_path / "install-home")}
    calls = []

    def capture(args):
        calls.append(args)
        script = base64.b64decode(args[-1]).decode("utf-16le") if "-EncodedCommand" in args else ""
        if "WindowsIdentity" in script:
            return completed(args, stdout="S-1-5-21-98765")
        return completed(args)

    monkeypatch.setattr(platform, "_run", capture)
    descriptor = platform.describe(record, command, system="win32")
    platform.launch(descriptor, command, str(log), system="win32")
    task_script = base64.b64decode(calls[-1][-1]).decode("utf-16le")
    worker_encoded = __import__("re").search(r"-EncodedCommand ([A-Za-z0-9+/=]+)", task_script).group(1)
    wrapper = base64.b64decode(worker_encoded).decode("utf-16le")
    assert "'-c'" not in wrapper
    assert str(worker).replace("'", "''") in wrapper
    assert "O''Brien with spaces 雪" not in wrapper
    assert str(program_root) not in wrapper

    result = subprocess.run(command, check=True, capture_output=True, text=True)
    assert result.stdout == ""
    output = json.loads(log.read_text(encoding="utf-8").strip())
    assert output == {"root": str(program_root), "operation": operation,
                      "env": "O'Brien with spaces 雪"}

    job["metadata"].update({
        "manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest(),
        "bootstrap_sha256": hashlib.sha256(bootstrap.read_bytes()).hexdigest(),
    })
    update_job._cleanup_private_inputs(job, "clean")
    assert not worker.exists()
    assert target.read_text(encoding="utf-8") == "leave this alone"


def test_windows_query_cleanup_and_failure(tmp_path, monkeypatch):
    record = job(tmp_path)
    calls = []

    def run(args):
        calls.append(args)
        script = base64.b64decode(args[-1]).decode("utf-16le") if "-EncodedCommand" in args else ""
        if "WindowsIdentity" in script:
            return completed(args, stdout="S-1-5-21-2")
        if "Get-ScheduledTask" in script:
            return completed(args, stdout="Running")
        return completed(args)

    monkeypatch.setattr(platform, "_run", run)
    descriptor = platform.describe(record, ["worker"], system="win32")
    with pytest.raises(RuntimeError, match="still active"):
        platform.cleanup(descriptor)
    query_script = next(base64.b64decode(call[-1]).decode("utf-16le") for call in calls
                        if "-EncodedCommand" in call
                        and "Get-ScheduledTask" in base64.b64decode(call[-1]).decode("utf-16le"))
    assert "Get-ScheduledTask -TaskPath '\\'" in query_script
    assert "Where-Object { $_.TaskName -eq 'astrid-update-" in query_script
    assert not any("Unregister-ScheduledTask" in base64.b64decode(call[-1]).decode("utf-16le")
                   for call in calls if "-EncodedCommand" in call)

    def finishing_run(args):
        calls.append(args)
        script = base64.b64decode(args[-1]).decode("utf-16le")
        return completed(args, stdout="S-1-5-21-2" if "WindowsIdentity" in script else "")

    monkeypatch.setattr(platform, "_run", finishing_run)
    assert platform.cleanup(descriptor, finishing=True) is None
    cleanup_script = base64.b64decode(calls[-1][-1]).decode("utf-16le")
    assert "Unregister-ScheduledTask" in cleanup_script
    assert "-TaskPath '\\'" in cleanup_script
    assert descriptor["name"] in cleanup_script

    def query_failure(args):
        script = base64.b64decode(args[-1]).decode("utf-16le")
        if "WindowsIdentity" in script:
            return completed(args, stdout="S-1-5-21-2")
        return completed(args, returncode=1, stderr="task query denied")

    monkeypatch.setattr(platform, "_run", query_failure)
    with pytest.raises(RuntimeError, match="Could not query"):
        platform.is_active(descriptor)


def test_windows_cleanup_reports_access_denied_instead_of_suppressing_it(tmp_path, monkeypatch):
    descriptor = None

    def run(args):
        script = base64.b64decode(args[-1]).decode("utf-16le")
        if "WindowsIdentity" in script:
            return completed(args, stdout="S-1-5-21-3")
        assert "Get-ScheduledTask -TaskPath '\\'" in script
        assert "Unregister-ScheduledTask" in script
        assert "-ErrorAction Stop" in script
        assert "SilentlyContinue" not in script
        return completed(args, returncode=1, stderr="Access denied")

    monkeypatch.setattr(platform, "_run", run)
    descriptor = platform.describe(job(tmp_path), ["worker"], system="win32")
    with pytest.raises(RuntimeError, match="Could not clean up update job: Access denied"):
        platform.cleanup(descriptor, finishing=True)


def test_launch_failure_is_reported_without_detached_process_fallback(tmp_path, monkeypatch):
    record = job(tmp_path)
    descriptor = platform.describe(record, ["worker"], system="linux")
    calls = []
    monkeypatch.setattr(platform, "_run", lambda args: calls.append(args)
                        or completed(args, returncode=1, stderr="systemd unavailable"))
    with pytest.raises(RuntimeError, match="systemd unavailable"):
        platform.launch(descriptor, ["worker"], record["log_path"], system="linux")
    assert calls[0][0] == "systemd-run"
    assert all(arg not in {"Popen", "start_new_session"} for arg in calls[0])


def test_descriptor_rejects_unowned_names_and_platform_mismatch(tmp_path):
    descriptor = platform.describe(job(tmp_path), ["worker"], system="linux")
    descriptor["name"] = "unrelated.service"
    with pytest.raises(ValueError, match="does not own"):
        platform.is_active(descriptor)
    descriptor["name"] = descriptor["unit"]
    with pytest.raises(ValueError, match="another system"):
        platform.is_active(descriptor, system="darwin")



FIXTURES = Path(__file__).parent / "fixtures" / "installer"


def _captured_task_rows():
    """Real Task Scheduler values from the Windows update wait of run 42495154518."""
    rows = [json.loads(line) for line in
            (FIXTURES / "windows-update-wait-run-42495154518.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows and all(row["scheduled_task"] for row in rows)
    return rows


def test_captured_task_scheduler_wait_parses_as_the_exit_1_it_was():
    # 30 polls while the status route said "active": the task was Ready with LastTaskResult 1 throughout.
    from datetime import datetime
    started = int(datetime(2026, 11, 8, 15, 35, 35).timestamp())  # [string] LastRunTime is local time.
    for row in _captured_task_rows():
        task = row["scheduled_task"]
        observed = {"State": task["state"], "LastTaskResult": task["last_result"],
                    "LastRunTime": task["last_run"]}
        assert platform.parse_scheduled_task_result(observed) == {
            "exit_code": 1, "evidence": "Scheduled Task State=Ready LastTaskResult",
            "started_at": started, "bound": "start-time"}
        if row["status"] is not None:
            assert row["status"]["state"] == "active" and row["status"]["launch_status"] == "acknowledged"


@pytest.mark.parametrize("change", [
    {"State": "Running", "LastTaskResult": 0x41301},
    {"LastTaskResult": 0x41303, "LastRunTime": "11/30/1999 00:00:00"},
    {"State": "Queued"},
    {"State": "Disabled"},
    {"LastRunTime": ""},
    {"LastRunTime": "not a time"},
    {"LastTaskResult": "1"},
], ids=["running", "never-run", "queued", "disabled", "no-run-time", "unparsable-time", "non-integer"])
def test_captured_task_values_without_positive_evidence_are_none(change):
    task = _captured_task_rows()[0]["scheduled_task"]
    observed = {"State": task["state"], "LastTaskResult": task["last_result"], "LastRunTime": task["last_run"]}
    observed.update(change)
    assert platform.parse_scheduled_task_result(observed) is None


def test_task_result_reports_hresult_unsigned():
    observed = {"State": "Ready", "LastTaskResult": -2147024894, "LastRunTime": "11/08/2026 15:35:35"}
    assert platform.parse_scheduled_task_result(observed)["exit_code"] == 0x80070002


def _windows_result(tmp_path, monkeypatch, output, returncode=0):
    tmp_path.mkdir(parents=True, exist_ok=True)
    calls = []

    def run(args):
        script = base64.b64decode(args[-1]).decode("utf-16le") if "-EncodedCommand" in args else ""
        if "WindowsIdentity" in script:
            return completed(args, stdout="S-1-5-21-2")
        calls.append(script)
        return completed(args, returncode=returncode, stdout=output, stderr="denied" if returncode else "")

    monkeypatch.setattr(platform, "_run", run)
    descriptor = platform.describe(job(tmp_path), ["worker"], system="win32")
    return descriptor, calls


def test_windows_finished_result_queries_only_the_recorded_task(tmp_path, monkeypatch):
    task = _captured_task_rows()[0]["scheduled_task"]
    output = json.dumps({"State": task["state"], "LastTaskResult": task["last_result"],
                         "LastRunTime": task["last_run"]})
    descriptor, calls = _windows_result(tmp_path, monkeypatch, output)
    assert platform.finished_result(descriptor)["exit_code"] == 1
    assert "Get-ScheduledTaskInfo -TaskName 'astrid-update-" in calls[-1]
    assert "-TaskPath '\\'" in calls[-1]
    assert "LastRunTime=[string]$i.LastRunTime" in calls[-1]


def test_windows_finished_result_absent_task_and_query_failure(tmp_path, monkeypatch):
    descriptor, _ = _windows_result(tmp_path / "absent", monkeypatch, "ASTRID_NOT_FOUND")
    assert platform.finished_result(descriptor) is None
    descriptor, _ = _windows_result(tmp_path / "denied", monkeypatch, "", returncode=1)
    with pytest.raises(RuntimeError, match="Could not query"):
        platform.finished_result(descriptor)
    descriptor, _ = _windows_result(tmp_path / "garbled", monkeypatch, "not json")
    with pytest.raises(RuntimeError, match="unreadable"):
        platform.finished_result(descriptor)


@pytest.mark.parametrize("stdout,returncode,expected", [
    ("ActiveState=failed\nResult=exit-code\nExecMainStatus=1\nExecMainStartTimestamp=@1794152135\n", 0, (1, 1794152135)),
    ("ActiveState=inactive\nResult=success\nExecMainStatus=0\nExecMainStartTimestamp=@1794152135\n", 0, (0, 1794152135)),
    ("ActiveState=failed\nResult=exit-code\nExecMainStatus=1\nExecMainStartTimestamp=\n", 0, None),
    ("ActiveState=active\nResult=success\nExecMainStatus=0\nExecMainStartTimestamp=@1794152135\n", 0, None),
    ("ActiveState=activating\nResult=success\nExecMainStatus=0\nExecMainStartTimestamp=@1794152135\n", 0, None),
    ("", 4, None),
], ids=["failed", "succeeded", "never-started", "active", "activating", "collected"])
def test_linux_finished_result_mirrors_unit_state(tmp_path, monkeypatch, stdout, returncode, expected):
    calls = []
    monkeypatch.setattr(platform, "_run", lambda args: calls.append(args) or completed(args, returncode, stdout))
    descriptor = platform.describe(job(tmp_path), ["worker"], system="linux")
    result = platform.finished_result(descriptor)
    assert (None if result is None else (result["exit_code"], result["started_at"])) == expected
    # UR-15: --timestamp=unix needs systemd 251; utc exists on 249.
    assert calls[-1][:5] == ["systemctl", "--user", "show", descriptor["name"], "--timestamp=utc"]


def _systemd_249(responses):
    """A systemctl that parses arguments the way 249 does: no --timestamp=unix, no --expand-environment."""
    calls = []

    def run(args):
        calls.append(args)
        if "--timestamp=unix" in args:
            return completed(args, 1, "", "Invalid value: unix")
        if any(part.startswith("--expand-environment") for part in args):
            return completed(args, 1, "", "systemd-run: unrecognized option '--expand-environment=no'")
        return responses.pop(0)
    return run, calls


def test_linux_finished_result_reads_systemd_249_utc_timestamps(tmp_path, monkeypatch):
    descriptor = platform.describe(job(tmp_path), ["worker"], system="linux")
    shown = ("ActiveState=failed\nResult=exit-code\nExecMainStatus=3\n"
             "ExecMainStartTimestamp=Sun 2026-12-13 12:14:39 UTC\n")
    run, calls = _systemd_249([completed([], stdout=shown)])
    monkeypatch.setattr(platform, "_run", run)
    result = platform.finished_result(descriptor)
    assert result["exit_code"] == 3 and result["started_at"] == 1797164079
    assert all("--timestamp=unix" not in call for call in calls)


def _write_exit_record(descriptor, **overrides):
    path = platform.worker_exit_record_path(descriptor["log_path"], descriptor["operation_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"format": "astrid-update-worker-exit/v1", "operation_id": descriptor["operation_id"],
              "epoch": 2, "nonce": "c" * 32, "exit_code": 3, "started_at": 1797164079, **overrides}
    path.write_text(json.dumps(record), encoding="utf-8")
    runtime_platform.owner_only(path)
    return path


@pytest.mark.parametrize("shown,returncode", [
    # What 249 reports once a finished transient unit is unloaded (probe run 49108220274).
    ("ActiveState=inactive\nResult=success\nExecMainStatus=0\nExecMainStartTimestamp=\n", 0),
    ("", 4),
], ids=["unloaded-defaults", "not-found"])
def test_linux_finished_result_on_249_uses_the_workers_own_exit_record(tmp_path, monkeypatch, shown, returncode):
    descriptor = platform.describe(job(tmp_path), ["worker"], system="linux")
    run, _ = _systemd_249([completed([], returncode, shown)])
    monkeypatch.setattr(platform, "_run", run)
    assert platform.finished_result(descriptor) is None  # no record: no evidence, and no query error

    _write_exit_record(descriptor)
    run, _ = _systemd_249([completed([], returncode, shown)])
    monkeypatch.setattr(platform, "_run", run)
    assert platform.finished_result(descriptor) == {
        "exit_code": 3, "evidence": "worker exit record", "started_at": 1797164079,
        "bound": "start-time", "epoch": 2, "nonce": "c" * 32}


def test_linux_exit_record_is_ignored_while_active_or_when_not_owner_only_or_foreign(tmp_path, monkeypatch):
    descriptor = platform.describe(job(tmp_path), ["worker"], system="linux")
    path = _write_exit_record(descriptor)
    monkeypatch.setattr(platform, "_run", lambda args: completed(args, stdout="ActiveState=active\n"))
    assert platform.finished_result(descriptor) is None
    monkeypatch.setattr(platform, "_run", lambda args: completed(args, 4, ""))
    if sys.platform != "win32":
        path.chmod(0o644)
        assert platform.finished_result(descriptor) is None
    path.unlink()
    _write_exit_record(descriptor, operation_id="f" * 32)
    assert platform.finished_result(descriptor) is None


def _launchd_capture(name):
    return (FIXTURES / f"launchctl-print-{name}-run-42491171373.txt").read_text(encoding="utf-8")


def test_captured_launchd_print_parses_state_and_last_exit():
    # Real launchctl print output (Runtime LaunchAgent, macOS fresh run 42491171373).
    assert platform.parse_launchd_result(_launchd_capture("running")) is None  # pid, (never exited)
    finished = platform.parse_launchd_result(_launchd_capture("not-running-exit-0"))
    assert finished == {"exit_code": 0, "evidence": "launchd state=not running last exit code",
                        "started_at": None, "bound": "command"}
    # The same output after a non-zero exit (launchd prints the decimal status).
    failed = _launchd_capture("not-running-exit-0").replace("last exit code = 0", "last exit code = 1")
    assert platform.parse_launchd_result(failed)["exit_code"] == 1
    never_ran = _launchd_capture("not-running-exit-0").replace("runs = 1", "runs = 0").replace(
        "last exit code = 0", "last exit code = (never exited)")
    assert platform.parse_launchd_result(never_ran) is None
    signalled = _launchd_capture("not-running-exit-0").replace(
        "last exit code = 0", "last terminating signal = Killed: 9")
    assert platform.parse_launchd_result(signalled) is None


def test_mac_finished_result_requires_the_exact_loaded_command(tmp_path, monkeypatch):
    descriptor = platform.describe(job(tmp_path), ["worker"], system="darwin")
    printed = _launchd_capture("not-running-exit-0").replace("last exit code = 0", "last exit code = 1")
    calls = []
    monkeypatch.setattr(platform, "_run", lambda args: calls.append(args) or completed(args, stdout=printed))
    monkeypatch.setattr(platform, "is_registered", lambda d, command, system=None: command == ["worker"])
    assert platform.finished_result(descriptor)["exit_code"] == 1
    assert calls[-1] == ["launchctl", "print", f"{descriptor['domain']}/{descriptor['name']}"]

    def foreign(*_args, **_kwargs):
        raise RuntimeError("The launchd update service command does not match its accepted operation.")

    monkeypatch.setattr(platform, "is_registered", foreign)
    with pytest.raises(RuntimeError, match="does not match"):
        platform.finished_result(descriptor)
    monkeypatch.setattr(platform, "is_registered", lambda *_args, **_kwargs: False)
    assert platform.finished_result(descriptor) is None
