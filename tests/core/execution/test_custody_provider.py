"""Linux Agent adoption of Runtime's original native process binding."""
from __future__ import annotations

import errno
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading

import pytest

from astrid.core.execution import custody_broker as custody
from runtime_protocol import platform, process_binding

pytestmark = pytest.mark.linux_native


def _reap(child):
    if child is not None:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=10)


def test_agent_and_runtime_birth_ids_agree():
    child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(30)"])
    try:
        for pid in (os.getpid(), child.pid):
            expected = process_binding.identity(pid)
            assert expected is not None
            assert custody.default_process_identity(pid) == expected
            token = custody.current_process_audit_token(pid)
            assert token == process_binding.token(pid)
            assert custody.audit_token_details(token["words"]) == process_binding.details(token["words"])
        assert custody.AuthenticatedCleanupActor.current().verify()["birth_id"] == process_binding.identity(os.getpid())["birth_id"]
    finally:
        _reap(child)


def test_private_peer_verifies_on_linux():
    parent, inherited = socket.socketpair()
    try:
        expected = process_binding.identity(os.getpid())
        assert expected is not None
        with custody.AuthenticatedCleanupActor.private_peer(inherited) as actor:
            observed = actor.verify()
            assert {k: observed[k] for k in ("pid", "uid", "birth_id")} == {
                k: expected[k] for k in ("pid", "uid", "birth_id")}
            assert custody._peer_token(inherited) == process_binding.token(os.getpid())
            inherited.close()
            assert actor.verify() == observed
        with pytest.raises(custody.CustodyError, match="closed"):
            actor.verify()
    finally:
        parent.close()
        inherited.close()


def test_child_originated_peer_and_signal_require_original_native_authority():
    child = None
    with tempfile.TemporaryDirectory(prefix="a38-peer-", dir="/tmp") as root:
        path = root + "/s"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(path)
            os.chmod(path, 0o600)
            listener.listen(1)
            listener.settimeout(10)
            try:
                child = subprocess.Popen([sys.executable, "-I", "-c",
                    "import socket,sys; s=socket.socket(socket.AF_UNIX); "
                    "s.connect(sys.argv[1]); s.sendall(b'R'); s.recv(1)", path])
                with process_binding.retain_child(child, reap_guard=threading.RLock()) as target:
                    channel, _ = listener.accept()
                    with channel:
                        channel.settimeout(10)
                        assert channel.recv(1) == b"R"
                        with custody.AuthenticatedCleanupActor.private_peer(channel) as actor:
                            pinned = actor.verify()
                            assert {k: pinned[k] for k in ("pid", "uid", "birth_id")} == target.identity
                            words = target.verify()["words"]
                            with pytest.raises(custody.CustodyError, match="retained native authority"):
                                custody.signal_audit_token(words, platform.TERM)
                            with pytest.raises(custody.CustodyError, match="outside the admitted set"):
                                custody.signal_audit_token(words, 0, authority=target)
                            assert child.poll() is None
                            custody.signal_audit_token(words, platform.TERM, authority=target)
                            assert child.wait(timeout=10) == -platform.TERM
                            with pytest.raises(custody.CustodyError):
                                actor.verify()
                        with pytest.raises(custody.CustodyError, match="closed"):
                            actor.verify()
            finally:
                _reap(child)


def test_peercred_observation_cannot_become_agent_custody(monkeypatch):
    from runtime_protocol import linux_process_binding as linux

    left, right = socket.socketpair()
    try:
        class DiagnosticSocket:
            def getsockopt(self, level, option, size):
                if option == linux.SO_PEERPIDFD:
                    raise OSError(errno.ENOPROTOOPT, "scripted older-kernel peer-pidfd refusal")
                return right.getsockopt(level, option, size)

        monkeypatch.setattr(platform, "pidfd_open", lambda *_: pytest.fail("cached PID was reopened"))
        channel = DiagnosticSocket()
        assert custody._peer_token(channel)["pid"] == os.getpid()
        with pytest.raises(custody.CustodyError, match="no retained native authority"):
            custody.AuthenticatedCleanupActor.private_peer(channel)
    finally:
        left.close()
        right.close()


_HOST_CONTROL_CHILD = r"""
import json, sys
from astrid.core.execution.generic_host import LocalExecutionPreparation
s = LocalExecutionPreparation(operation_id="op", channel_id="channel")
thread = s.serve_control(int(sys.argv[1]))
thread.join(25)
assert not thread.is_alive(), "control receiver remained live"
assert s._retained_relay_actor is not None, s.control_error
assert s.graph is None and s._request is None and s._intent is None
assert s.control_error is not None
print(json.dumps({"error": str(s.control_error), "peer": s._retained_relay_actor._pinned,
                  "closed": not s._retained_relay_actor._native_close.alive}), flush=True)
"""


def test_actual_host_control_authenticates_original_runtime_socketpair_creator():
    from astrid.core.execution.generic_host import _read_activation_frame, _send_activation_frame

    parent, inherited = socket.socketpair()
    child = None
    expected = process_binding.identity(os.getpid())
    assert expected is not None
    owner = {key: expected[key] for key in ("pid", "uid", "birth_id")}
    owner.update(runtime_instance_id="epoch", coordinator_epoch="epoch")
    try:
        child = subprocess.Popen([sys.executable, "-u", "-c", _HOST_CONTROL_CHILD, str(inherited.fileno())],
                                 pass_fds=(inherited.fileno(),), stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True)
        inherited.close()
        parent.settimeout(15)
        # Genuine original owner reaches the actual prepare dispatch; deliberately
        # malformed profile refuses before work. Then a forged child PID cannot
        # claim the inherited parent's authenticated channel.
        frame = {"version": "runtime.local-execution-host/v1",
                 "command": "prepare_local_execution", "operation_id": "op",
                 "channel_id": "channel", "owner_epoch": "epoch", "runtime_owner": owner,
                 "profile": "deliberately-invalid", "custody_scope": "not-reached"}
        _send_activation_frame(parent, frame)
        reply = _read_activation_frame(parent)
        assert reply["status"] == "unresolved"
        assert reply["error_code"] == "preparation_unresolved"
        _send_activation_frame(parent, {**frame, "runtime_owner": {**owner, "pid": child.pid}})
        assert parent.recv(1) == b""
        stdout, stderr = child.communicate(timeout=15)
        assert child.returncode == 0, (stdout, stderr)
        receipt = json.loads(stdout)
        assert receipt["error"] == "local preparation is not from original Runtime peer"
        assert receipt["closed"] is True
        assert {key: receipt["peer"][key] for key in ("pid", "uid", "birth_id")} == {
            key: owner[key] for key in ("pid", "uid", "birth_id")}
    finally:
        parent.close()
        inherited.close()
        _reap(child)
