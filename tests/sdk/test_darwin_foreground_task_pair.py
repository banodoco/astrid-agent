"""Run Agent's real foreground task protocol against the pinned Runtime on macOS."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import time

import pytest

pytestmark = pytest.mark.darwin_native


# The fixture supplies registration and the ordinary task loop only. Neither
# side substitutes the wire protocol, OS process census, or consuming waiter.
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
record = dict(version=2, support_root=str(root), runtime_instance_id=instance,
    runtime_service_launch_id=attempt, pid=os.getpid(), boot_manifest_hash="b" * 64,
    process_birth_id=process_binding.identity(os.getpid())["birth_id"])
marker = root / "generic-host.json"
with platform.file_lock(root / "generic-host.lock"):
    marker.write_text(json.dumps(record))
    marker.chmod(0o600)
host_bootstrap._start_darwin_custody_peer(state_path=marker, attempt=attempt)
host = generic_host.GenericPackHost(pack_roots=[])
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
        host._untrack_process(process)
    assert output.read_text() == str(process.pid)
if mode == "early":
    (root / "ready").touch()
time.sleep(30)
raise TimeoutError("Runtime did not release its foreground host")
"""


@pytest.mark.parametrize("mode, codes", [("early", [0, 7]), ("active", [-15])])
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
    finally:
        supervisor.stop()
    assert owner.phase == "complete" and owner.exit_code == 0
    assert [values[-1] for values in owner.waits.values()] == codes
    assert owner.task_scopes == owner.waits.keys() == owner.admissions.keys()
    assert not (root / "generic-host.json").exists()
    assert not (root / "ready").exists()
