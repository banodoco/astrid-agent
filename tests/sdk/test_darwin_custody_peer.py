"""The Darwin pack-host custody peer: bind the Runtime's attempt, then serve teardown.

The Runtime (`runtime_protocol/services.py::_DarwinHost`) marks its pack-host service
`running` only when it reads `["bind", attempt, <registration sha256>]`, and gates
readiness on that phase. These tests drive the Agent half against a `socketpair`
exactly as the Runtime frames it, and prove the negative cases (missing transport,
wrong channel type, foreign freeze, out-of-order release).
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.sdk import host_bootstrap

ATTEMPT = "0123456789abcdef0123456789abcdef"
NONCE = "fedcba9876543210fedcba9876543210"


def _registration(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "generic-host.json"
    path.write_text(
        json.dumps({"version": 2, "runtime_service_launch_id": ATTEMPT}, sort_keys=True),
        encoding="utf-8",
    )
    return path, hashlib.sha256(path.read_bytes()).hexdigest()


class _RuntimeSide:
    """The Runtime's half of the exchange, framed exactly like services.py."""

    def __init__(self, channel: socket.socket) -> None:
        self.channel = channel
        self.channel.settimeout(5.0)
        self.pending = bytearray()

    def expect(self, message: object) -> None:
        while b"\n" not in self.pending:
            block = self.channel.recv(4096)
            assert block, "custody channel closed before the expectation was met"
            self.pending.extend(block)
        line, _, self.pending = self.pending.partition(b"\n")
        assert json.loads(line) == message

    def send(self, message: object) -> None:
        self.channel.sendall(json.dumps(message, separators=(",", ":")).encode() + b"\n")


def _drive(peer: host_bootstrap._DarwinCustodyPeer, admissions: tuple[tuple[int, int, int, int], ...] = ()):
    outcome: dict[str, object] = {}

    def run() -> None:
        try:
            peer.bind()
            for values in admissions:
                peer.admit(*values)
            outcome["status"] = peer.serve()
        except BaseException as exc:  # surfaced to the test thread, never swallowed
            outcome["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    return outcome, worker


def test_service_gate_requires_darwin_pack_host_with_one_handoff(monkeypatch):
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, "7")
    monkeypatch.setattr(sys, "platform", "darwin")
    assert host_bootstrap._darwin_pack_host_service() is True
    monkeypatch.setattr(sys, "platform", "linux")
    assert host_bootstrap._darwin_pack_host_service() is False
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD)
    assert host_bootstrap._darwin_pack_host_service() is False
    monkeypatch.setenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, "7")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "other")
    assert host_bootstrap._darwin_pack_host_service() is False


def test_custody_channel_requires_one_owner_handoff(monkeypatch):
    monkeypatch.delenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, raising=False)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="missing or malformed"):
        host_bootstrap._darwin_custody_channel()
    for raw in ("", "abc", "2", "-1", "3x", "9" * 11):
        monkeypatch.setenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, raw)
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="missing or malformed"):
            host_bootstrap._darwin_custody_channel()


def test_custody_channel_rejects_a_non_socket_descriptor(monkeypatch, tmp_path):
    descriptor = os.open(tmp_path / "not-a-socket", os.O_RDWR | os.O_CREAT)
    try:
        monkeypatch.setenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, str(descriptor))
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="not a socket"):
            host_bootstrap._darwin_custody_channel()
    finally:
        os.close(descriptor)


def test_custody_channel_rejects_a_non_stream_channel(monkeypatch):
    # Darwin does not support AF_UNIX/SOCK_SEQPACKET. Give the real custody
    # reader a valid Unix descriptor of the wrong type on both platforms.
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as client:
        monkeypatch.setenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, str(client.detach()))
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="private stream channel"):
            host_bootstrap._darwin_custody_channel()
        assert host_bootstrap._DARWIN_SERVICE_LAUNCH_FD not in os.environ


def test_custody_channel_adopts_the_inherited_stream(monkeypatch):
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        monkeypatch.setenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, str(client.detach()))
        channel = host_bootstrap._darwin_custody_channel()
        try:
            assert (channel.family, channel.type) == (socket.AF_UNIX, socket.SOCK_STREAM)
            assert host_bootstrap._DARWIN_SERVICE_LAUNCH_FD not in os.environ
        finally:
            channel.close()
    finally:
        server.close()


def test_peer_binds_freezes_settles_and_releases(tmp_path):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        outcome, worker = _drive(peer, admissions=((4242, os.getpid(), 17, 23),))
        runtime = _RuntimeSide(server)
        runtime.expect(["bind", ATTEMPT, digest])
        runtime.send(["ack", ATTEMPT, "bind"])
        runtime.expect(["admit", ATTEMPT, [4242, os.getpid(), 17, 23]])
        runtime.send(["ack", ATTEMPT, "admit"])
        runtime.send(["freeze", ATTEMPT, NONCE, digest])
        runtime.expect(["sealed", ATTEMPT, NONCE])
        runtime.expect(["wait", ATTEMPT, [4242, os.getpid(), 17, 23, 0]])
        runtime.send(["ack", ATTEMPT, "wait"])
        runtime.expect(["settled", ATTEMPT, NONCE, digest, True])
        assert not path.exists(), "settle must drop the attempt's registration"
        runtime.send(["exit", ATTEMPT, NONCE])
        worker.join(5)
        assert not worker.is_alive()
        assert outcome == {"status": 0}
    finally:
        server.close()
        client.close()


def test_peer_settles_with_no_admitted_helpers(tmp_path):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        outcome, worker = _drive(peer)
        runtime = _RuntimeSide(server)
        runtime.expect(["bind", ATTEMPT, digest])
        runtime.send(["ack", ATTEMPT, "bind"])
        runtime.send(["freeze", ATTEMPT, NONCE, digest])
        runtime.expect(["sealed", ATTEMPT, NONCE])
        runtime.expect(["settled", ATTEMPT, NONCE, digest, True])
        assert not path.exists()
        runtime.send(["exit", ATTEMPT, NONCE])
        worker.join(5)
        assert outcome == {"status": 0}
    finally:
        server.close()
        client.close()


def test_peer_refuses_an_admission_before_bind(tmp_path):
    path, digest = _registration(tmp_path)
    peer = host_bootstrap._DarwinCustodyPeer(
        object(), attempt=ATTEMPT, registration=path, digest=digest)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="outside the running phase"):
        peer.admit(4242, os.getpid(), 17, 23)


def test_peer_refuses_an_admission_that_is_not_its_own_child(tmp_path):
    path, digest = _registration(tmp_path)
    peer = host_bootstrap._DarwinCustodyPeer(
        object(), attempt=ATTEMPT, registration=path, digest=digest)
    peer.phase = "running"
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="own child"):
        peer.admit(4242, os.getpid() + 1, 17, 23)


def test_peer_refuses_a_foreign_freeze(tmp_path):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        outcome, worker = _drive(peer)
        runtime = _RuntimeSide(server)
        runtime.expect(["bind", ATTEMPT, digest])
        runtime.send(["ack", ATTEMPT, "bind"])
        runtime.send(["freeze", ATTEMPT, NONCE, "0" * 64])
        worker.join(5)
        assert isinstance(outcome.get("error"), host_bootstrap.PackHostBootstrapError)
        assert "another registration" in str(outcome["error"])
        assert path.exists()
    finally:
        server.close()
        client.close()


def test_peer_refuses_a_release_before_the_freeze(tmp_path):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        outcome, worker = _drive(peer)
        runtime = _RuntimeSide(server)
        runtime.expect(["bind", ATTEMPT, digest])
        runtime.send(["ack", ATTEMPT, "bind"])
        runtime.send(["exit", ATTEMPT, NONCE])
        worker.join(5)
        assert isinstance(outcome.get("error"), host_bootstrap.PackHostBootstrapError)
        assert "out of order" in str(outcome["error"])
    finally:
        server.close()
        client.close()


def test_start_binds_the_published_registration_and_defers_serving(monkeypatch, tmp_path):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    started: list[tuple] = []

    class _CapturedThread:
        def __init__(self, *, target, args, name, daemon):
            started.append((target, args, name, daemon))

        def start(self) -> None:  # pragma: no cover - the real thread never runs in this test
            pass

    monkeypatch.setattr(host_bootstrap, "threading", SimpleNamespace(Thread=_CapturedThread))
    monkeypatch.setenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, str(client.detach()))
    runner = threading.Thread(
        target=lambda: host_bootstrap._start_darwin_custody_peer(
            state_path=path, attempt=ATTEMPT),
        daemon=True,
    )
    try:
        runner.start()
        runtime = _RuntimeSide(server)
        runtime.expect(["bind", ATTEMPT, digest])
        runtime.send(["ack", ATTEMPT, "bind"])
        runner.join(5)
        assert not runner.is_alive()
        assert len(started) == 1
        target, args, name, daemon = started[0]
        assert target is host_bootstrap._serve_darwin_custody
        assert (name, daemon) == ("darwin-custody", True)
        peer, = args
        assert peer.phase == "running"
        peer.channel.close()
    finally:
        server.close()


def test_start_requires_a_pack_host_attempt(monkeypatch, tmp_path):
    path, _digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    server.settimeout(5.0)
    monkeypatch.setenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, str(client.detach()))
    try:
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="no pack host attempt"):
            host_bootstrap._start_darwin_custody_peer(state_path=path, attempt=None)
        assert server.recv(1) == b"", "a refused handoff must close without binding"
    finally:
        server.close()


def test_start_requires_the_published_registration(monkeypatch, tmp_path):
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    monkeypatch.setenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, str(client.detach()))
    try:
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="registration is unavailable"):
            host_bootstrap._start_darwin_custody_peer(
                state_path=tmp_path / "absent.json", attempt=ATTEMPT)
    finally:
        server.close()


def test_serve_maps_the_exchange_status_to_the_process_exit(monkeypatch, capsys):
    exits: list[int] = []
    monkeypatch.setattr(host_bootstrap.os, "_exit", exits.append)

    class _Peer:
        def __init__(self, outcome):
            self.outcome = outcome

        def serve(self) -> int:
            if isinstance(self.outcome, BaseException):
                raise self.outcome
            return self.outcome

    host_bootstrap._serve_darwin_custody(_Peer(0))
    assert exits == [0]
    exits.clear()
    host_bootstrap._serve_darwin_custody(_Peer(host_bootstrap.PackHostBootstrapError("broken")))
    assert exits == [1]
    assert "PackHostBootstrapError" in capsys.readouterr().err


def _child_start(pid: int) -> tuple[int, int]:
    """The child's real start (sec, usec), read from the running OS."""
    if sys.platform == "darwin":  # pragma: no cover - exercised on Darwin CI
        identity = host_bootstrap._capture_native_host_launch_identity(pid)
        assert identity is not None
        return identity["start_sec"], identity["start_usec"]
    stat = Path(f"/proc/{pid}/stat").read_text(encoding="ascii")
    ticks = int(stat.rsplit(")", 1)[1].split()[19])
    boot = float(Path("/proc/stat").read_text(encoding="ascii").split("\nbtime ")[1].split()[0])
    seconds = boot + ticks / os.sysconf("SC_CLK_TCK")
    # The peer admits only strictly positive start fields; keep the real value
    # but never let a whole-second tick round to an inadmissible zero.
    return int(seconds), max(1, int((seconds % 1) * 1_000_000))


def test_wired_helper_is_admitted_and_settles(monkeypatch, tmp_path):
    from astrid.core.execution.generic_host import GenericPackHost

    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    host = GenericPackHost(pack_roots=[])
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        start_sec, start_usec = _child_start(child.pid)
        monkeypatch.setattr(
            host_bootstrap, "_capture_native_host_launch_identity",
            lambda pid: {"pid": pid, "uid": os.getuid(), "pgid": pid,
                         "start_sec": start_sec, "start_usec": start_usec})
        monkeypatch.setattr(sys, "platform", "darwin")
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        monkeypatch.setattr(host_bootstrap, "_DARWIN_CUSTODY_PEER", peer)
        outcome: dict[str, object] = {}

        def run() -> None:
            try:
                peer.bind()
                host._track_process(child)
                outcome["status"] = peer.serve()
            except BaseException as exc:  # surfaced to the test thread, never swallowed
                outcome["error"] = exc

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        runtime = _RuntimeSide(server)
        runtime.expect(["bind", ATTEMPT, digest])
        runtime.send(["ack", ATTEMPT, "bind"])
        runtime.expect(["admit", ATTEMPT, [child.pid, os.getpid(), start_sec, start_usec]])
        runtime.send(["ack", ATTEMPT, "admit"])
        runtime.send(["freeze", ATTEMPT, NONCE, digest])
        runtime.expect(["sealed", ATTEMPT, NONCE])
        runtime.expect(["wait", ATTEMPT, [child.pid, os.getpid(), start_sec, start_usec, 0]])
        runtime.send(["ack", ATTEMPT, "wait"])
        runtime.expect(["settled", ATTEMPT, NONCE, digest, True])
        assert not path.exists(), "settle must drop the attempt's registration"
        runtime.send(["exit", ATTEMPT, NONCE])
        worker.join(5)
        assert not worker.is_alive()
        assert outcome == {"status": 0}
        assert child.pid in {process.pid for process in host._active_processes}
    finally:
        child.terminate()
        child.wait()
        server.close()
        client.close()


def test_peer_refuses_a_repeated_admission(tmp_path):
    path, digest = _registration(tmp_path)
    peer = host_bootstrap._DarwinCustodyPeer(
        object(), attempt=ATTEMPT, registration=path, digest=digest)
    peer.phase = "running"
    peer.admissions[4242] = [4242, os.getpid(), 17, 23]
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="own child"):
        peer.admit(4242, os.getpid(), 17, 23)


def test_peer_refuses_a_non_positive_admission(tmp_path):
    path, digest = _registration(tmp_path)
    peer = host_bootstrap._DarwinCustodyPeer(
        object(), attempt=ATTEMPT, registration=path, digest=digest)
    peer.phase = "running"
    for value in ((0, os.getpid(), 17, 23), (4242, os.getpid(), 0, 23), (4242, os.getpid(), 17, 0)):
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="own child"):
            peer.admit(*value)
    assert peer.admissions == {}


def test_refused_admission_leaves_nothing_tracked_and_settle_removes_registration(tmp_path):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    outcome: dict[str, object] = {}
    refusals: list[BaseException] = []
    try:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)

        def run() -> None:
            try:
                peer.bind()
                try:
                    peer.admit(4242, os.getpid() + 1, 17, 23)
                except host_bootstrap.PackHostBootstrapError as exc:
                    refusals.append(exc)
                outcome["status"] = peer.serve()
            except BaseException as exc:  # surfaced to the test thread, never swallowed
                outcome["error"] = exc

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        runtime = _RuntimeSide(server)
        runtime.expect(["bind", ATTEMPT, digest])
        runtime.send(["ack", ATTEMPT, "bind"])
        runtime.send(["freeze", ATTEMPT, NONCE, digest])
        runtime.expect(["sealed", ATTEMPT, NONCE])
        runtime.expect(["settled", ATTEMPT, NONCE, digest, True])
        runtime.send(["exit", ATTEMPT, NONCE])
        worker.join(5)
        assert not worker.is_alive()
        assert len(refusals) == 1 and isinstance(refusals[0], host_bootstrap.PackHostBootstrapError)
        assert peer.admissions == {}, "a refused admission must not be tracked"
        assert not path.exists(), "settle must drop the attempt's registration"
        assert outcome == {"status": 0}
    finally:
        server.close()
        client.close()


def test_admission_is_a_strict_no_op_off_darwin(monkeypatch):
    class _Recording:
        def admit(self, *args):  # pragma: no cover - must never run off Darwin
            raise AssertionError("admission must not reach the peer off Darwin")

    monkeypatch.setattr(host_bootstrap, "_DARWIN_CUSTODY_PEER", _Recording())
    monkeypatch.setattr(sys, "platform", "linux")
    host_bootstrap.admit_darwin_custody_helper(SimpleNamespace(pid=os.getpid()))


def test_admission_without_a_served_peer_is_a_no_op(monkeypatch):
    monkeypatch.setattr(host_bootstrap, "_DARWIN_CUSTODY_PEER", None)
    monkeypatch.setattr(sys, "platform", "darwin")
    host_bootstrap.admit_darwin_custody_helper(SimpleNamespace(pid=os.getpid()))
