"""Offline native connect probes and fake systemd/transaction transitions.

These are NOT product health or rollback tests. No systemd unit is started.
"""
from __future__ import annotations

import errno
import json
import os
from pathlib import Path
import socket
import subprocess
import time

import pytest

from scripts.journey_update_fault import DROPIN, WorkerDoorFault, build_library


OPERATION = "a" * 32


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(value), encoding="ascii")
    temporary.replace(path)


@pytest.fixture
def native(tmp_path):
    config = {"current": str(tmp_path / "current"), "journal": str(tmp_path / "journal.json"),
              "old": "old-original", "cgroup": str(tmp_path / "fake-cgroup"),
              "armed": str(tmp_path / "armed"), "log": str(tmp_path / "reject.log"),
              "port": 17340, "expires": int(time.clock_gettime(time.CLOCK_BOOTTIME)) + 300}
    Path(config["current"]).write_text("update-candidate\n")
    Path(config["armed"]).touch()
    Path(config["cgroup"]).write_text(f"0::/user.slice/user-1001.slice/astrid-update-{OPERATION}.service\n")
    write_json(Path(config["journal"]), {"step": "switched"})
    library = build_library(tmp_path, config)
    source = tmp_path / "probe.c"
    source.write_text('''
#include <arpa/inet.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <sys/socket.h>
int main(int argc, char **argv) {
    if (argc != 3) return 2;
    struct sockaddr_in addr = {.sin_family=AF_INET, .sin_port=htons(atoi(argv[2]))};
    if (inet_pton(AF_INET, argv[1], &addr.sin_addr) != 1) return 3;
    char input[32];
    while (fgets(input, sizeof(input), stdin)) {
        errno = 0;
        int result = connect(-1, (struct sockaddr *)&addr, sizeof(addr));
        printf("%d %d\\n", result, errno);
        fflush(stdout);
    }
    return 0;
}
''')
    probe = tmp_path / "probe"
    subprocess.run(["gcc", "-Wall", "-Wextra", "-Werror", str(source), "-o", str(probe)], check=True,
                   capture_output=True)

    def launch(host="127.0.0.1", port=17340):
        return subprocess.Popen([str(probe), host, str(port)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, env={**os.environ, "LD_PRELOAD": str(library)})

    def once(host="127.0.0.1", port=17340):
        process = launch(host, port)
        output, error = process.communicate("connect\n", timeout=5)
        assert process.returncode == 0 and not error
        return int(output.split()[1])

    return config, once, launch


def test_native_barrier_without_harness_cleanup_or_polling(native):
    config, _, launch = native
    process = launch()
    try:
        def connect():
            process.stdin.write("connect\n")
            process.stdin.flush()
            return int(process.stdout.readline().split()[1])

        assert connect() == errno.ECONNREFUSED
        # Exact core.py order: recovering precedes workspace restore; no
        # watcher, unlink, reload, or environment change occurs in this test.
        write_json(Path(config["journal"]), {"step": "recovering"})
        assert connect() == errno.EBADF
        Path(config["current"]).write_text("old-original\n")
        for step in ("rollback_selected", "rolled_back"):
            write_json(Path(config["journal"]), {"step": step})
            assert connect() == errno.EBADF
        assert Path(config["armed"]).exists()
        witness = Path(config["log"]).read_text()
        assert witness.count("reject ") == 1
        assert f"operation={OPERATION}" in witness and "current=update-candidate" in witness
    finally:
        process.communicate(timeout=5)


@pytest.mark.parametrize("step", ["staged", "stopping", "stopped", "backed_up", "migrated",
                                 "verified", "complete", "recovering", "rollback_selected", "rolled_back"])
def test_all_other_product_phases_pass_through(native, step):
    config, once, _ = native
    write_json(Path(config["journal"]), {"step": step, "nested": {"step": "switched"}})
    assert once() == errno.EBADF
    assert not Path(config["log"]).exists()


@pytest.mark.parametrize("change", ["old-current", "other-worker", "harness", "disarmed", "expired",
                                    "missing-journal", "bad-journal", "duplicate-step", "nested-step",
                                    "trailing-garbage", "truncated", "log-unwritable"])
def test_native_fault_fails_open_outside_its_scope(native, change, tmp_path):
    config, once, _ = native
    journal = Path(config["journal"])
    if change == "old-current":
        Path(config["current"]).write_text(config["old"] + "\n")
    elif change in {"other-worker", "harness"}:
        Path(config["cgroup"]).write_text("0::/astrid.service\n" if change == "other-worker" else "0::/runner.scope\n")
    elif change == "disarmed":
        Path(config["armed"]).unlink()
    elif change == "expired":
        config["expires"] = 0
        build_library(tmp_path, config)
    elif change == "missing-journal":
        journal.unlink()
    elif change == "bad-journal":
        journal.write_text('{"step": "switched",')
    elif change == "duplicate-step":
        journal.write_text('{"step":"switched", "step":"switched"}')
    elif change == "nested-step":
        write_json(journal, {"candidate": {"step": "switched"}})
    elif change == "trailing-garbage":
        journal.write_text('{"step":"switched"}oops')
    elif change == "truncated":
        journal.write_text('{"step":"switched", "large":"' + 'x' * (1024 * 1024))
    elif change == "log-unwritable":
        Path(config["log"]).mkdir()
    assert once() == errno.EBADF


def test_only_the_configured_door_address_is_rejected(native):
    config, once, _ = native
    assert once("127.0.0.1", config["port"] + 1) == errno.EBADF
    assert once("127.0.0.2") == errno.EBADF
    assert once() == errno.ECONNREFUSED


def test_python_socket_connect_uses_interposer_and_recovers_in_same_process(native, tmp_path):
    config, _, _ = native
    # A local listening socket only: no health endpoint or installer is faked.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        config["port"] = listener.getsockname()[1]
        library = build_library(tmp_path, config)
        source = '''
import socket, sys
for line in sys.stdin:
    try:
        with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=1):
            print("connected", flush=True)
    except OSError as exc:
        print(exc.errno, flush=True)
'''
        import sys
        process = subprocess.Popen([sys.executable, "-I", "-c", source, str(config["port"])],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   text=True, env={**os.environ, "LD_PRELOAD": str(library)})
        try:
            process.stdin.write("connect\n")
            process.stdin.flush()
            assert process.stdout.readline().strip() == str(errno.ECONNREFUSED)
            write_json(Path(config["journal"]), {"step": "recovering"})
            process.stdin.write("connect\n")
            process.stdin.flush()
            assert process.stdout.readline().strip() == "connected"
        finally:
            _, error = process.communicate(timeout=5)
        assert process.returncode == 0 and not error


@pytest.mark.parametrize("change", ["current", "lease"])
def test_cannot_arm_after_baseline_change_or_expiry(controller, change):
    fault, _, root, _, _ = controller
    if change == "current":
        (root / "current").write_text("update-candidate\n")
    else:
        fault.plan["config"]["expires"] = 0
    with pytest.raises(RuntimeError, match="Baseline changed"):
        fault.arm()
    assert not Path(fault.plan["dropin"]).exists()


@pytest.fixture
def controller(tmp_path):
    root, units, artifacts = tmp_path / "install", tmp_path / "units", tmp_path / "artifacts"
    units.mkdir()
    root.mkdir()
    (root / "current").write_text("old-original\n")
    version = {"root": str(root / "versions/old-original"),
               "identity": {"release": 31, "managed_by": None},
               "env": {"ASTRID_RUNTIME_DOOR_PORT": "17340"}}
    write_json(root / "versions/old-original/version.json", version)
    write_json(root / "install.json", {})
    commands = []

    def run(argv):
        commands.append(argv)
        # Fake only gcc and systemd, never a product check or response.

    fault = WorkerDoorFault.prepare(root, units, artifacts, served_release=31, run=run)
    return fault, commands, root, units, artifacts


@pytest.mark.parametrize("failure", [None, RuntimeError, KeyboardInterrupt, SystemExit])
def test_context_cleans_on_every_python_exit(controller, failure):
    fault, commands, _, _, _ = controller
    try:
        with fault:
            assert Path(fault.plan["dropin"]).is_file()
            assert fault.plan["config"]["cgroup"] == "/proc/self/cgroup"
            if failure:
                raise failure("injected harness exit")
    except BaseException as exc:
        assert failure and isinstance(exc, failure)
    assert fault.state == "clean"
    assert not Path(fault.plan["dropin"]).exists()
    assert not Path(fault.plan["config"]["armed"]).exists()
    assert commands[-1] == ["systemctl", "--user", "daemon-reload"]
    fault.cleanup()  # workflow always cleanup can repeat


def test_arm_reload_failure_disables_native_fault(controller):
    fault, _, _, _, _ = controller
    def fail(_):
        raise RuntimeError("manager unavailable")
    fault.run = fail
    with pytest.raises(RuntimeError):
        fault.arm()
    assert fault.state == "inert"
    assert not Path(fault.plan["config"]["armed"]).exists()
    assert not Path(fault.plan["dropin"]).exists()


def test_cleanup_failure_stays_inert_and_can_be_retried(controller):
    fault, _, _, _, _ = controller
    fault.arm()
    fault.run = lambda _: (_ for _ in ()).throw(RuntimeError("reload failed"))
    with pytest.raises(RuntimeError):
        fault.cleanup()
    assert fault.state == "inert"
    assert not Path(fault.plan["config"]["armed"]).exists()
    fault.run = lambda _: None
    fault.cleanup()
    assert fault.state == "clean"


def test_replaced_dropin_is_preserved_but_fault_is_disabled(controller):
    fault, _, _, _, _ = controller
    fault.arm()
    Path(fault.plan["dropin"]).write_text("somebody else's changes")
    with pytest.raises(RuntimeError, match="changed"):
        fault.cleanup()
    assert fault.state == "inert"
    assert not Path(fault.plan["config"]["armed"]).exists()


@pytest.mark.parametrize("bad", ["port-zero", "saved-preload", "active", "wrong-release", "dropin-exists"])
def test_prepare_refuses_ambiguous_baseline(controller, bad):
    _, _, root, units, artifacts = controller
    path = root / "versions/old-original/version.json"
    version = json.loads(path.read_text())
    if bad == "port-zero":
        version["env"]["ASTRID_RUNTIME_DOOR_PORT"] = "0"
    elif bad == "saved-preload":
        version["env"]["LD_PRELOAD"] = "other.so"
    elif bad == "wrong-release":
        version["identity"]["release"] = 32
    elif bad == "active":
        write_json(root / "install.json", {"update_job": {"state": "active"}})
    elif bad == "dropin-exists":
        (units / DROPIN).parent.mkdir()
    write_json(path, version)
    with pytest.raises((ValueError, FileExistsError)):
        WorkerDoorFault.prepare(root, units, artifacts.with_name("refused"), served_release=31, run=lambda _: None)


def test_sigterm_unwinds_and_restores_handler():
    import signal
    from scripts.journey_update_fault import unwind_on_sigterm
    before = signal.getsignal(signal.SIGTERM)
    events = []
    with pytest.raises(SystemExit) as exc:
        with unwind_on_sigterm():
            try:
                os.kill(os.getpid(), signal.SIGTERM)
            finally:
                events.append('unwound')
    assert exc.value.code == 128 + signal.SIGTERM
    assert events == ['unwound']
    assert signal.getsignal(signal.SIGTERM) == before


def test_persisted_cleanup_absent_or_incomplete_plan(tmp_path):
    from scripts.journey_update_fault import cleanup_persisted
    path = tmp_path / 'fault'
    assert cleanup_persisted(path) is False
    path.mkdir()
    with pytest.raises(RuntimeError, match='without a persisted plan'):
        cleanup_persisted(path)


def test_workflow_cleanup_uses_persisted_plan(controller):
    from scripts.journey_update_fault import cleanup_persisted
    fault, commands, _, _, artifacts = controller
    fault.arm()
    assert cleanup_persisted(artifacts, run=lambda argv: commands.append(argv)) is True
    assert not Path(fault.plan['config']['armed']).exists()
    assert not Path(fault.plan['dropin']).exists()
    assert commands[-1] == ['systemctl', '--user', 'daemon-reload']
