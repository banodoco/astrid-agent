"""Image-installed RunPod transport for a dedicated nonroot worker account."""
from __future__ import annotations

import argparse
import errno
import hashlib
import hmac
import os
from pathlib import Path
import re
import secrets
import stat
import sys
import time
from types import SimpleNamespace

from .pod_account import POD_ROOT, WORKER_GID, WORKER_UID

SCOPE_ROUTE = "/astrid/worker-engine-scope/"
STATE = Path(POD_ROOT) / "engine"
TOKEN_FILE = STATE / "engine-bearer.token"


_CONTROL = re.compile(r"worker-control-v1\.[0-9a-f]{64}")


def _engine_key(control):
    return "worker-engine-v1." + hmac.new(control.encode(), b"astrid/worker-engine/v1",
                                          hashlib.sha256).hexdigest()


def _challenge(control, nonce):
    value = hmac.new(control.encode(), b"astrid/scope/request/v1\0" + nonce.encode(),
                     hashlib.sha256).hexdigest()
    return "Astrid-Scope " + value


def _scope_evidence(control, nonce, token_file):
    path = str(token_file)
    message = b"astrid/scope/response/v1\0" + nonce.encode() + b"\0" + path.encode() + b"\0" + _engine_key(control).encode()
    return {"schema": "astrid.worker-engine-only.v1", "nonce": nonce, "token_file": path,
            "proof": hmac.new(control.encode(), message, hashlib.sha256).hexdigest()}


def require_scope(pod, *, token_file=None, timeout=10):
    """A legacy listener cannot qualify a bearer by serving health or a file."""
    if token_file is not None and Path(token_file) != TOKEN_FILE:
        raise RuntimeError("worker engine token location is unqualified")
    try:
        client = pod.https_transport()
    except Exception:
        raise RuntimeError("RunPod scoped worker engine transport is unverified") from None
    try:
        require_client_scope(client, timeout=timeout)
    finally:
        client.disconnect()


def require_client_scope(client, *, timeout=10):
    try:
        nonce = secrets.token_hex(32)
        headers = client.http.headers.get_list("Authorization")
        if len(headers) != 1 or not headers[0].startswith("Bearer "):
            raise ValueError()
        control = headers[0].removeprefix("Bearer ")
        if not _CONTROL.fullmatch(control):
            raise ValueError()
        response = client.http.get(SCOPE_ROUTE + nonce, timeout=min(timeout, 10),
                                   headers={"Authorization": _challenge(control, nonce)})
        response.raise_for_status()
        if response.json() != _scope_evidence(control, nonce, TOKEN_FILE):
            raise ValueError()
    except Exception:
        raise RuntimeError("RunPod scoped worker engine transport is unverified") from None


def _require_worker():
    from runtime_protocol.custody_setup import verify_workload_privilege

    if (os.getresgid() != (WORKER_GID,) * 3
            or set(os.getgroups()) - {WORKER_GID}):
        raise RuntimeError("worker transport has an unqualified group")
    verify_workload_privilege(WORKER_UID, [os.getpid()])


def serve(address, control, state):
    """Both dispatchers run unprivileged. The worker key has no job dispatcher."""
    from runpod_lifecycle import pod_agent
    from astrid.core.generation.engine_endpoint import read_private_endpoint_file
    from astrid.core.generation.engine_contracts import EngineError

    _require_worker()
    if not _CONTROL.fullmatch(control):
        raise ValueError("dedicated worker transport credential required")

    class ScopedHandler(pod_agent.Handler):
        def dispatch(self):
            authorization = self.headers.get_all("Authorization", [])
            if len(authorization) != 1:
                self.close_connection = True
                return self.reply(401, {"error": "unauthorized"})
            supplied = authorization[0].encode()
            if hmac.compare_digest(supplied, engine_auth):
                slot = self.server.engine_proxy
                prefix = "/engines/comfyui"
                if (slot is None or slot.prefix != prefix or not self.path.startswith(prefix + "/")
                        or not pod_agent.engine_operation(self.command, self.path[len(prefix):],
                                                          session_bridge=slot.session_bridge)):
                    self.close_connection = True
                    return self.reply(403, {"error": "engine operation denied"})
                # Limit the inherited engine relay to the credential and slot for
                # this request. The view has no job, command or file service.
                server = self.server
                self.server = SimpleNamespace(token=engine, engine_proxy=slot, observation_policy=None)
                try:
                    return super().dispatch()
                finally:
                    self.server = server
            if self.path.startswith(SCOPE_ROUTE):
                nonce = self.path.removeprefix(SCOPE_ROUTE)
                if (self.command != "GET" or not re.fullmatch(r"[0-9a-f]{64}", nonce)
                        or not hmac.compare_digest(supplied, _challenge(control, nonce).encode())):
                    self.close_connection = True
                    return self.reply(403, {"error": "forbidden"})
                # Recheck the actual projected file at each check. Never project
                # the command credential, including at startup or after restart.
                try:
                    current = read_private_endpoint_file(str(token_file), deadline=time.monotonic() + 2,
                                                         private_directory=True)
                except (EngineError, OSError):
                    return self.reply(403, {"error": "engine credential unavailable"})
                if not hmac.compare_digest(current, engine.encode()):
                    return self.reply(403, {"error": "engine credential changed"})
                return self.reply(200, _scope_evidence(control, nonce, token_file))
            return super().dispatch()

    # Domain separation permits restart with the same allocation key. A prior
    # file containing a legacy controller bearer fails the pinned writer's
    # content and ownership check before the listener is opened.
    engine = _engine_key(control)
    token_file = pod_agent._write_engine_bearer_file(state, engine)
    engine_auth = ("Bearer " + engine).encode()
    server = pod_agent.AgentServer(address, control, state.parent / "transport-jobs")
    server.RequestHandlerClass = ScopedHandler
    return server


def main():
    from runpod_lifecycle.https import PORT

    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    _require_worker()
    # The boot supervisor delivers only the allocation's worker-control key
    # through stdin. In particular no stock ASTRID_POD_TOKEN env is accepted.
    if (os.environ.get("PATH") != "/usr/bin:/bin" or os.environ.get("HOME") != POD_ROOT
            or os.environ.keys() - {"PATH", "HOME", "LC_CTYPE"}
            or os.environ.get("LC_CTYPE", "C.UTF-8") not in {"C", "C.UTF-8"}):
        raise RuntimeError("worker transport requires a clean startup environment")
    if not stat.S_ISFIFO(os.fstat(0).st_mode):
        raise RuntimeError("worker control credential requires a private startup pipe")
    # Standard output and error get fresh descriptors too. A mistaken supervisor
    # redirection must not retain an open handle to a credential or control socket.
    null = os.open("/dev/null", os.O_WRONLY | os.O_CLOEXEC)
    try:
        os.dup2(null, 1)
        os.dup2(null, 2)
    finally:
        if null > 2:
            os.close(null)
    data = sys.stdin.buffer.read(257)
    if len(data) > 256:
        raise ValueError("invalid worker transport credential")
    sys.stdin.close()
    # An image supervisor may have inherited a control socket or open secret.
    # Only the standard output streams are needed to run the transport.
    for name in os.listdir("/proc/self/fd"):
        if int(name) > 2:
            try:
                os.close(int(name))
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    raise
    with serve(("0.0.0.0", PORT), data.decode("ascii").strip(), STATE) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
