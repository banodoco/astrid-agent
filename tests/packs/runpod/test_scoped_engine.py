"""Local credential-scope controls. No provider or executable job requests."""
from contextlib import contextmanager
import hashlib
import hmac
import http.client
import http.server
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

import pytest

from astrid.packs.runpod import scoped_engine
from runpod_lifecycle.https import HttpsPodTransport
from runpod_lifecycle.pod_agent import AgentServer

pytestmark = pytest.mark.linux_native


def _request(port, key, method, path, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request(method, path, body=body, headers={"Authorization": "Bearer " + key})
        response = conn.getresponse()
        return response.status, response.read()
    finally:
        conn.close()


def _pod(port, key):
    return SimpleNamespace(https_transport=lambda: HttpsPodTransport(
        "testpod", key, base_url=f"http://127.0.0.1:{port}"))


def test_legacy_listener_cannot_qualify_before_staging_or_launch(tmp_path):
    import asyncio
    from astrid.packs.runpod.worker_owner import RunPodRemoteWorkerPreparer
    from astrid.packs.runpod.worker_process import RunPodWorkerProcessTransport

    key = "worker-control-v1." + secrets.token_hex(32)
    with AgentServer(("127.0.0.1", 0), key, tmp_path / "legacy") as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            pod = _pod(server.server_port, key)
            reference = SimpleNamespace(readiness_profile_path=scoped_engine.STATE / "engine-readiness.json")
            with pytest.raises(RuntimeError, match="unverified"):
                RunPodRemoteWorkerPreparer._stage(SimpleNamespace(pod=pod), reference)
            transport = RunPodWorkerProcessTransport(pod, account_ref="fixture",
                                                     source_root="/fixture", python_executable=sys.executable)
            with pytest.raises(RuntimeError, match="unverified"):
                asyncio.run(transport.call("launch", {}))
            assert not server.jobs
        finally:
            server.shutdown()
            thread.join(5)


@contextmanager
def nonroot_service():
    # A separate child exercises the kernel UID/capability checks, including
    # when pytest itself is already running as an unprivileged user.
    code = """
import ctypes, hashlib, json, os, sys
from pathlib import Path
from astrid.packs.runpod import scoped_engine as s
root, uid, gid, forbidden_path, forbidden_dev, forbidden_ino, canary_hash = sys.argv[1:]
uid, gid = int(uid), int(gid)
if os.geteuid() == 0:
    os.setgroups([])
    os.setgid(gid)
    os.setuid(uid)
assert ctypes.CDLL(None).prctl(38, 1, 0, 0, 0) == 0
s.WORKER_UID, s.WORKER_GID = uid, gid
state = Path(root) / "engine"
s.STATE = state
serve = s.serve
def inspect_then_serve(address, key, state):
    try:
        Path(forbidden_path).read_bytes()
    except PermissionError:
        pass
    else:
        raise AssertionError("supervisor file accessible")
    for fd in os.listdir("/proc/self/fd"):
        try:
            info = os.fstat(int(fd))
        except OSError:
            continue
        assert (info.st_dev, info.st_ino) != (int(forbidden_dev), int(forbidden_ino))
    for field in (*Path("/proc/self/cmdline").read_bytes().split(bytes([0])),
                  *(name.encode() + b"=" + value.encode() for name, value in os.environ.items())):
        assert hashlib.sha256(field.split(b"=", 1)[-1]).hexdigest() != canary_hash
    server = serve(("127.0.0.1", 0), key, state)
    (Path(root) / "port").write_text(str(server.server_port))
    return server
s.serve = inspect_then_serve
os.environ.pop("PYTHONPATH", None)
sys.argv = ["scoped_engine"]
try:
    s.main()
except BaseException:
    import traceback
    (Path(root) / "fixture-error").write_text(traceback.format_exc())
    raise
"""
    control = "worker-control-v1." + secrets.token_hex(32)
    privileged = secrets.token_hex(32)
    uid = os.getuid() or 65534
    gid = os.getgid() or 65534
    with tempfile.TemporaryDirectory() as root, tempfile.TemporaryDirectory() as supervisor:
        directory = Path(root)
        private = Path(supervisor) / "supervisor-only"
        private.write_text(privileged)
        if os.getuid() == 0:
            os.chown(directory, uid, gid)
        with private.open("rb") as source:
            private.chmod(0o400 if os.getuid() == 0 else 0)
            origin = os.fstat(source.fileno())
            argv = [sys.executable, "-c", code, root, str(uid), str(gid), str(private),
                    str(origin.st_dev), str(origin.st_ino), hashlib.sha256(privileged.encode()).hexdigest()]
            env = {"PATH": "/usr/bin:/bin", "HOME": scoped_engine.POD_ROOT,
                   "PYTHONPATH": os.pathsep.join(sys.path)}
            child = subprocess.Popen(argv, stdin=subprocess.PIPE, env=env, pass_fds=[source.fileno()],
                                     stdout=source, stderr=subprocess.PIPE, text=True)
        try:
            child.stdin.write(control + "\n")
            child.stdin.close()
            expires = time.monotonic() + 8
            while not (directory / "port").exists() and child.poll() is None and time.monotonic() < expires:
                time.sleep(0.02)
            assert (directory / "port").exists(), ((directory / "fixture-error").read_text()
                                                   if (directory / "fixture-error").exists() else child.stderr.read())
            port = int((directory / "port").read_text())
            yield directory, Path(supervisor), port, control, privileged, uid, gid
        finally:
            child.terminate()
            child.wait(timeout=5)
            child.stderr.close()


def test_scoped_nonroot_service_only_authorizes_engine_operations(monkeypatch):
    with nonroot_service() as (directory, supervisor, port, control, privileged, _uid, _gid):
        engine = "worker-engine-v1." + hmac.new(control.encode(), b"astrid/worker-engine/v1",
                                                hashlib.sha256).hexdigest()
        token_file = directory / "engine" / "engine-bearer.token"
        assert token_file.read_text() == engine
        assert token_file.stat().st_mode & 0o777 == 0o600
        assert all(control.encode() not in f.read_bytes() for f in directory.rglob("*") if f.is_file())
        assert privileged not in token_file.read_text()
        pod = _pod(port, control)
        monkeypatch.setattr(scoped_engine, "TOKEN_FILE", token_file)
        scoped_engine.require_scope(pod, token_file=token_file)
        with pytest.raises(RuntimeError, match="location"):
            scoped_engine.require_scope(pod, token_file=token_file.parent / "other")
        for route in ("/jobs", "/files", "/uploads", "/engine-proxy", "/health",
                      "/astrid/worker-engine-scope/" + "f" * 64):
            status, _ = _request(port, engine, "POST", route, b"{}")
            assert status == 403
        assert _request(port, secrets.token_hex(32), "GET", "/health")[0] == 401

        # An independently keyed controller rejects the credential that the
        # worker actually read. No executable request is submitted.
        with AgentServer(("127.0.0.1", 0), privileged, Path(supervisor) / "controller") as controller:
            once = threading.Thread(target=controller.handle_request, daemon=True)
            once.start()
            assert _request(controller.server_port, token_file.read_text(), "POST", "/jobs", b"{}")[0] == 401
            once.join(3)
            assert not controller.jobs

        class Engine(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                assert self.path == "/system_stats"
                assert self.headers.get("Authorization") is None
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

        with http.server.HTTPServer(("127.0.0.1", 0), Engine) as upstream:
            thread = threading.Thread(target=upstream.handle_request, daemon=True)
            thread.start()
            body = json.dumps({"endpoint_id": "comfyui", "port": upstream.server_port})
            assert _request(port, control, "POST", "/engine-proxy", body)[0] == 200
            assert _request(port, engine, "GET", "/engines/comfyui/system_stats") == (200, b"{}")
            assert _request(port, engine, "POST", "/engines/comfyui/jobs", b"{}")[0] == 403
            thread.join(5)
        token_file.write_text("wrong-scoped-fixture-key")
        with pytest.raises(RuntimeError, match="unverified"):
            scoped_engine.require_scope(pod)
        token_file.unlink()
        with pytest.raises(RuntimeError, match="unverified"):
            scoped_engine.require_scope(pod)
        assert not token_file.exists()


def test_privileged_key_refused_without_sending_request():
    from unittest.mock import Mock
    import httpx

    client = Mock()
    client.http.headers = httpx.Headers({"Authorization": "Bearer " + secrets.token_hex(32)})
    with pytest.raises(RuntimeError, match="unverified"):
        scoped_engine.require_scope(SimpleNamespace(https_transport=lambda: client))
    client.http.get.assert_not_called()
    client.disconnect.assert_called_once()



def test_unpaid_readiness_refuses_legacy_key_without_contact(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    import httpx
    from astrid.packs.runpod.remote_placement import _HttpsOps
    from astrid.packs.runpod.worker_preparation import _wait_provider_ready

    client = Mock()
    key = secrets.token_hex(32)
    client.http.headers = httpx.Headers({"Authorization": "Bearer " + key})
    monkeypatch.setattr(_HttpsOps, "_transport", lambda self: client)
    pod = SimpleNamespace(id="fixture", wait_ready=AsyncMock())
    with pytest.raises(RuntimeError, match="unverified"):
        asyncio.run(_wait_provider_ready(SimpleNamespace(transport="https", https_token=key), pod, 2))
    client.http.get.assert_not_called()
    pod.wait_ready.assert_not_awaited()
