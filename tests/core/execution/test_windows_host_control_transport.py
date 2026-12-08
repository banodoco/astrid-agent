"""38-10W: Agent adoption keeps the original Windows Runtime authority."""
from __future__ import annotations

from contextlib import contextmanager
import os
import socket
import threading

import pytest

from astrid.core.execution import custody_broker as custody, generic_host as host
from runtime_protocol import platform, windows_handoff as windows
from runtime_protocol.errors import ConflictError


pytestmark = pytest.mark.windows_native


@contextmanager
def _inherited_control(monkeypatch, *, edge=None):
    bootstrap_left, bootstrap_right = socket.socketpair(socket.AF_INET)
    bootstrap_right = windows._bound_socket(bootstrap_right)
    owner = windows.identity(platform.process_identity(os.getpid()))
    windows.pin_peer(bootstrap_right, owner)
    original = windows.retain_peer(bootstrap_right)
    bootstrap_right.close()
    bootstrap_left.close()
    parent, child = socket.socketpair(socket.AF_INET)
    descriptor = child.fileno()
    endpoints = child.getsockname(), child.getpeername()
    monkeypatch.setattr(windows, "_inherited_peer", None if edge == "unbound" else original)
    monkeypatch.setattr(windows, "_inherited_owner", owner)
    monkeypatch.setattr(windows, "_inherited_sockets", {
        descriptor: () if edge == "endpoint" else endpoints,
    })
    try:
        yield parent, child, owner
    finally:
        parent.close()
        child.close()
        original.close()


def _no_new_process_reference(*_args, **_kwargs):
    raise AssertionError("original Runtime authority was replaced by a fresh PID lookup")


def test_windows_private_actor_retains_original_peer_after_channel_close(monkeypatch):
    with _inherited_control(monkeypatch) as (_parent, child, owner):
        monkeypatch.setattr(windows, "_open_process", _no_new_process_reference)
        monkeypatch.setattr(platform, "process_identity", _no_new_process_reference)
        channel = platform.handoff_adopt_socket(child.detach())
        actor = None
        try:
            actor = custody.AuthenticatedCleanupActor.private_peer(channel)
            assert {k: actor.verify()[k] for k in windows.IDENTITY_FIELDS} == owner
            channel.close()
            assert actor.verify()["birth_id"] == owner["birth_id"]
            actor.close()
            with pytest.raises(custody.CustodyError, match="closed"):
                actor.verify()
        finally:
            if actor is not None:
                actor.close()
            channel.close()


def test_windows_private_actor_refuses_reobserved_other_birth(monkeypatch):
    with _inherited_control(monkeypatch) as (_parent, child, owner):
        channel = platform.handoff_adopt_socket(child.detach())
        try:
            with pytest.raises(custody.CustodyError, match="incarnation"):
                custody.AuthenticatedCleanupActor.private_peer(
                    channel, identity_provider=lambda _pid: {**owner, "birth_id": "windows-creation:1"},
                )
        finally:
            channel.close()


@pytest.mark.parametrize("edge", ["unbound", "endpoint"])
def test_windows_host_control_records_native_adoption_refusal(monkeypatch, edge):
    with _inherited_control(monkeypatch, edge=edge) as (_parent, child, _owner):
        preparation = host.LocalExecutionPreparation(operation_id="op", channel_id="channel")
        dispatched = []
        monkeypatch.setattr(preparation, "dispatch", lambda frame: dispatched.append(frame))
        thread = preparation.serve_control(child.detach())
        thread.join(10)
        assert not thread.is_alive()
        assert isinstance(preparation.control_error, ConflictError)
        assert not dispatched and preparation._retained_relay_actor is None


@pytest.mark.parametrize("wrong_owner", [False, True])
def test_windows_host_control_checks_original_peer_before_dispatch(monkeypatch, wrong_owner):
    with _inherited_control(monkeypatch) as (parent, child, owner):
        preparation = host.LocalExecutionPreparation(operation_id="op", channel_id="channel")
        dispatched = []
        def dispatch(frame):
            dispatched.append(frame)
            return {"status": "observed"}
        monkeypatch.setattr(preparation, "dispatch", dispatch)
        monkeypatch.setattr(windows, "_open_process", _no_new_process_reference)
        monkeypatch.setattr(platform, "process_identity", _no_new_process_reference)
        thread = preparation.serve_control(child.detach())
        frame = {"command": "prepare_local_execution", "runtime_owner": dict(owner)}
        if wrong_owner:
            frame["runtime_owner"]["birth_id"] = "windows-creation:1"
        parent.settimeout(10)
        host._send_activation_frame(parent, frame)
        if wrong_owner:
            assert parent.recv(1) == b""
            assert not dispatched
        else:
            assert host._read_activation_frame(parent) == {"status": "observed"}
            assert dispatched == [frame]
        parent.close()
        thread.join(10)
        assert not thread.is_alive()
        actor = preparation._retained_relay_actor
        assert actor is not None
        with pytest.raises(custody.CustodyError, match="closed"):
            actor.verify()
        if wrong_owner:
            assert "original Runtime peer" in str(preparation.control_error)


@pytest.mark.parametrize("edge", [None, "channel", "birth", "unbound", "endpoint"])
def test_windows_activation_adopts_original_socket_and_preserves_grant_denials(tmp_path, monkeypatch, edge):
    with _inherited_control(monkeypatch, edge=edge) as (parent, child, _owner):
        credential = str((tmp_path / "credential").absolute())
        grant = {"version": host._ACTIVATION_VERSION, "operation_id": "op", "channel_id": "channel",
                 "credential_file": credential, "executor_incarnation": "incarnation",
                 "evidence_digest": "sha256:" + "a" * 64,
                 "host": {"pid": os.getpid(), "birth_id": host.process_birth_identity()}}
        if edge == "channel":
            grant["channel_id"] = "other"
        elif edge == "birth":
            grant["host"]["birth_id"] = "windows-creation:1"
        results, errors = [], []
        descriptor = child.detach()
        def receive():
            try:
                results.append(host._await_worker_activation(
                    descriptor, operation_id="op", channel_id="channel",
                    credential_file=credential, timeout_seconds=10,
                ))
            except BaseException as error:
                errors.append(error)
        thread = threading.Thread(target=receive)
        thread.start()
        parent.settimeout(10)
        if edge not in {"unbound", "endpoint"}:
            host._send_activation_frame(parent, grant)
        if edge is None:
            accepted = host._read_activation_frame(parent)
            assert accepted["version"] == host._ACTIVATION_ACCEPTED_VERSION
            assert accepted["host"] == grant["host"]
        else:
            assert parent.recv(1) == b""
        thread.join(10)
        assert not thread.is_alive()
        if edge is None:
            assert results == [grant] and errors == []
        else:
            assert not results and len(errors) == 1
            assert isinstance(errors[0], (host.HostError, ConflictError))
        assert windows._inherited_peer is None and not windows._inherited_sockets
