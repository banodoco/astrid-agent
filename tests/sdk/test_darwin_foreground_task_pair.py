"""Run Agent's real foreground task protocol against the pinned Runtime on macOS."""
from __future__ import annotations

import json
import select
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.darwin_native


# The fixture supplies registration and task work. Both sides use their
# real custody protocol, native census and consuming waits. The CLI case
# exercises the actual service entry point and managed stdin watcher.
_HOST = r"""
import json, os, sys, time
from pathlib import Path
source_paths, root, instance, mode = sys.argv[1:]
sys.path[:0] = json.loads(source_paths)
root = Path(root)
from runtime_protocol import platform, process_binding
from astrid.core.execution import generic_host, task_scope
from astrid.sdk import host_bootstrap
attempt = os.environ["ASTRID_RUNTIME_SERVICE_LAUNCH_ID"]
boot_hash = "b" * 64
if mode == "cli":
    from astrid.core.gateway.dispatch import compose_profile_handoff
    boot = root / "astrid-host" / "boot-manifest.json"
    boot_hash = compose_profile_handoff(boot, support_root=root)["sha256"]
record = dict(version=2, support_root=str(root), runtime_instance_id=instance,
    runtime_service_launch_id=attempt, pid=os.getpid(), boot_manifest_hash=boot_hash,
    process_birth_id=process_binding.identity(os.getpid())["birth_id"])
marker = root / "generic-host.json"
with platform.file_lock(root / "generic-host.lock"):
    marker.write_text(json.dumps(record))
    marker.chmod(0o600)
host_bootstrap._start_darwin_custody_peer(state_path=marker, attempt=attempt)
def run_tasks(host, **kwargs):
    for i in range(2 if mode == "early" else 1):
        output = root / ("started-" + str(i))
        script = ("import os, sys, time; open(sys.argv[1], 'w').write(str(os.getpid())); "
                  "time.sleep(float(sys.argv[2])); sys.exit(int(sys.argv[3]))")
        process = generic_host.spawn_task_scope(
            [sys.executable, "-I", "-c", script, str(output), "20" if mode == "active" else "0", str(7*i)])
        host._track_process(process)
        try:
            assert os.getpgid(process.pid) == os.getsid(process.pid) == process.pid
            if mode == "active":
                while not output.exists():
                    assert task_scope.poll(process) is None
                    time.sleep(0.01)
                (root / "ready").touch()
                assert sys.stdin.buffer.read() == b""
            else:
                assert task_scope.wait(process, timeout=5) == 7*i
        finally:
            generic_host._terminate_process_group(process, grace_seconds=0.5)
            if mode == "crossed":
                # The child has been reaped. Queue its real wait only after
                # the supervisor has left the ordinary event loop.
                (root / "ready").touch()
                deadline = time.monotonic() + 8
                while not (root / "report").exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert (root / "report").exists()
            host._untrack_process(process)
        assert output.read_text() == str(process.pid)
    if mode not in ("active", "crossed"):
        (root / "ready").touch()
    if mode == "cli":
        assert host._shutdown.wait(10)
        return {}

if mode == "cli":
    packs = root / "packs"
    packs.mkdir()
    token = root / "worker.token"
    token.write_text("test-only")
    token.chmod(0o600)
    def launch(*args, **kwargs):
        argv = [sys.executable, "-m", "astrid.core.execution.generic_host", "run",
                "--pack-root", str(packs), "--support-root", str(root),
                "--boot-manifest-path", str(boot), "--runtime-endpoint", "http://127.0.0.1:8765",
                "--credential-file", str(token)]
        env = {"HOME": str(root), "TMPDIR": str(root), "PATH": os.environ.get("PATH", "")}
        raise host_bootstrap._ForegroundHost(argv, env, root)

    cli = generic_host._cli
    def observed_cli():
        status = cli()
        assert status == 0
        (root / "cli-returned").touch()
        return status

    # Service registration and task acquisition have no HTTP dependencies
    # here. Keep the actual CLI, EOF cleanup, and foreground release path.
    host_bootstrap.ensure_pack_host = launch
    generic_host.GenericPackHost.register = lambda self: {}
    generic_host.GenericPackHost.run = run_tasks
    generic_host._cli = observed_cli
    status = host_bootstrap.run_pack_host_foreground({})
    assert host_bootstrap._DARWIN_CUSTODY_PEER.phase == "released"
    sys.exit(status)

run_tasks(generic_host.GenericPackHost(pack_roots=[]))
time.sleep(30)
raise TimeoutError("Runtime did not release its foreground host")
"""


@pytest.mark.parametrize("mode, codes", [("early", [0, 7]), ("active", [-15]), ("cli", [0]), ("crossed", [0])])
def test_native_foreground_tasks_are_reaped_by_the_original_host(tmp_path, mode, codes):
    from runtime_protocol import services

    root = tmp_path.resolve()
    # Framework launchers can re-exec after Runtime captures the task port.
    binary = Path(sys.base_prefix) / "Resources/Python.app/Contents/MacOS/Python"
    interpreter = str(binary) if binary.exists() else sys.executable
    paths = json.dumps([str(Path(p).resolve()) for p in sys.path if p])
    instance = "a" * 32
    spec = services.ServiceSpec("pack-host", (interpreter, "-I", "-c", _HOST, paths,
        str(root), instance, mode), "always", ready_file="ready", ready_timeout=20)
    config = services.ServiceConfiguration((spec,), sys.executable, Path.cwd())
    supervisor = services.ServiceSupervisor(config, support_root=root, realm_root=root, realm_id="test",
        runtime_endpoint="http://localhost", log_directory=root, grace=5)
    supervisor.runtime_instance_id = instance
    supervisor.start()
    try:
        deadline = time.monotonic() + 21
        while supervisor.snapshot()[0]["state"] == "starting" and time.monotonic() < deadline:
            time.sleep(0.02)
        assert supervisor.snapshot()[0]["state"] == "running", (root / "service-pack-host.log").read_text()
        owner = supervisor._services[0].darwin_host
        if mode == "crossed":
            send = owner.send

            def send_after_wait_queued(message):
                if message[0] == "freeze":
                    (root / "report").touch()
                    assert select.select([owner.channel], [], [], 3)[0]
                send(message)

            owner.send = send_after_wait_queued
        if mode == "cli":
            send = owner.send

            def send_after_cli(message):
                if message == ["ack", owner.attempt, "sealed"]:
                    # Close stdin first and force the CLI to return before
                    # the peer can acknowledge settlement. No synthetic ACK.
                    deadline = time.monotonic() + 3
                    while not (root / "cli-returned").exists() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    assert (root / "cli-returned").exists()
                send(message)

            owner.send = send_after_cli
    finally:
        supervisor.stop()
    assert owner.phase == "complete" and owner.exit_code == 0
    if mode == "cli":
        assert (root / "cli-returned").exists()
    assert [values[-1] for values in owner.waits.values()] == codes
    assert owner.task_scopes == owner.waits.keys() == owner.admissions.keys()
    assert not (root / "generic-host.json").exists()
    assert not (root / "ready").exists()
