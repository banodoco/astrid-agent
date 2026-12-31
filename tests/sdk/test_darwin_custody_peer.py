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
import logging
import os
import socket
import subprocess
import sys
import threading
import time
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
                helper = SimpleNamespace(pid=values[0], returncode=0)
                peer.admit(*values, process=helper)
                peer.report_wait(helper)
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
        runtime.expect(["wait", ATTEMPT, [4242, os.getpid(), 17, 23, 0]])
        runtime.send(["ack", ATTEMPT, "wait"])
        runtime.send(["freeze", ATTEMPT, NONCE, digest])
        runtime.expect(["sealed", ATTEMPT, NONCE, "ack"])
        runtime.send(["ack", ATTEMPT, "sealed"])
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
        runtime.expect(["sealed", ATTEMPT, NONCE, "ack"])
        runtime.send(["ack", ATTEMPT, "sealed"])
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

    monkeypatch.setattr(
        host_bootstrap, "threading",
        SimpleNamespace(Thread=_CapturedThread, RLock=threading.RLock, Condition=threading.Condition))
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


def test_admit_while_serve_is_parked_keeps_its_own_ack(tmp_path):
    """A host-loop admit must not lose its ack to the parked serve-thread read.

    The serve thread blocks in receive() awaiting the Runtime's freeze while the
    host loop admits helpers on the same channel. Only the admitting exchange may
    consume its own ack; a zero start_usec is legitimate and must be admitted.
    """
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        served: dict[str, object] = {}

        def serve() -> None:
            try:
                peer.bind()
                served["status"] = peer.serve()
            except BaseException as exc:  # surfaced to the test, never swallowed
                served["error"] = exc

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        runtime = _RuntimeSide(server)
        runtime.expect(["bind", ATTEMPT, digest])
        runtime.send(["ack", ATTEMPT, "bind"])
        # Let the serve thread park in receive() with no exchange in flight.
        time.sleep(0.2)

        admitted: dict[str, object] = {}

        def admit() -> None:
            try:
                helper = SimpleNamespace(pid=4242, returncode=0)
                admitted["value"] = peer.admit(4242, os.getpid(), 17, 0, process=helper)
                peer.report_wait(helper)
            except BaseException as exc:
                admitted["error"] = exc

        admitter = threading.Thread(target=admit, daemon=True)
        admitter.start()
        runtime.expect(["admit", ATTEMPT, [4242, os.getpid(), 17, 0]])
        runtime.send(["ack", ATTEMPT, "admit"])
        runtime.expect(["wait", ATTEMPT, [4242, os.getpid(), 17, 0, 0]])
        runtime.send(["ack", ATTEMPT, "wait"])
        admitter.join(5)
        assert not admitter.is_alive()
        assert admitted == {"value": [4242, os.getpid(), 17, 0]}, admitted

        runtime.send(["freeze", ATTEMPT, NONCE, digest])
        runtime.expect(["sealed", ATTEMPT, NONCE, "ack"])
        runtime.send(["ack", ATTEMPT, "sealed"])
        runtime.expect(["settled", ATTEMPT, NONCE, digest, True])
        runtime.send(["exit", ATTEMPT, NONCE])
        worker.join(5)
        assert not worker.is_alive()
        assert served == {"status": 0}, served
    finally:
        server.close()
        client.close()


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
        phase = "running"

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
    # A real start_usec may legitimately be zero; the peer admits it.
    return int(seconds), int((seconds % 1) * 1_000_000)


def test_wired_helper_is_admitted_and_settles(monkeypatch, tmp_path):
    from astrid.core.execution.generic_host import GenericPackHost

    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    host = GenericPackHost(pack_roots=[])
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read(); sys.exit(7)"],
                             stdin=subprocess.PIPE)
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
                child.stdin.close()
                assert child.wait(timeout=5) == 7
                host._untrack_process(child)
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
        runtime.expect(["wait", ATTEMPT, [child.pid, os.getpid(), start_sec, start_usec, 7]])
        runtime.send(["ack", ATTEMPT, "wait"])
        runtime.send(["freeze", ATTEMPT, NONCE, digest])
        runtime.expect(["sealed", ATTEMPT, NONCE, "ack"])
        runtime.send(["ack", ATTEMPT, "sealed"])
        runtime.expect(["settled", ATTEMPT, NONCE, digest, True])
        assert not path.exists(), "settle must drop the attempt's registration"
        runtime.send(["exit", ATTEMPT, NONCE])
        worker.join(5)
        assert not worker.is_alive()
        assert outcome == {"status": 0}
        assert child not in host._active_processes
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
    for value in ((0, os.getpid(), 17, 23), (4242, os.getpid(), 0, 23)):
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="own child"):
            peer.admit(*value)
    assert peer.admissions == {}


def test_peer_admits_a_zero_start_usec(tmp_path):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        outcome, worker = _drive(peer, admissions=((4242, os.getpid(), 17, 0),))
        runtime = _RuntimeSide(server)
        runtime.expect(["bind", ATTEMPT, digest])
        runtime.send(["ack", ATTEMPT, "bind"])
        runtime.expect(["admit", ATTEMPT, [4242, os.getpid(), 17, 0]])
        runtime.send(["ack", ATTEMPT, "admit"])
        runtime.expect(["wait", ATTEMPT, [4242, os.getpid(), 17, 0, 0]])
        runtime.send(["ack", ATTEMPT, "wait"])
        runtime.send(["freeze", ATTEMPT, NONCE, digest])
        runtime.expect(["sealed", ATTEMPT, NONCE, "ack"])
        runtime.send(["ack", ATTEMPT, "sealed"])
        runtime.expect(["settled", ATTEMPT, NONCE, digest, True])
        runtime.send(["exit", ATTEMPT, NONCE])
        worker.join(5)
        assert not worker.is_alive()
        assert outcome == {"status": 0}
        assert peer.admissions == {4242: [4242, os.getpid(), 17, 0]}
    finally:
        server.close()
        client.close()


def test_admission_failure_does_not_abort_process_tracking(monkeypatch, tmp_path):
    from astrid.core.execution.generic_host import GenericPackHost

    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    host = GenericPackHost(pack_roots=[])
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        monkeypatch.setattr(sys, "platform", "darwin")
        # A peer that has not bound yet refuses every admission; the child must
        # still be tracked.
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        monkeypatch.setattr(host_bootstrap, "_DARWIN_CUSTODY_PEER", peer)
        monkeypatch.setattr(
            host_bootstrap, "_capture_native_host_launch_identity",
            lambda pid: {"pid": pid, "uid": os.getuid(), "pgid": pid,
                         "start_sec": 17, "start_usec": 23})
        host._track_process(child)
        assert child.pid in {process.pid for process in host._active_processes}
    finally:
        child.terminate()
        child.wait()
        server.close()
        client.close()


def test_serve_thread_and_host_loop_share_the_channel_without_racing(monkeypatch, tmp_path):
    from astrid.core.execution.generic_host import GenericPackHost

    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    host = GenericPackHost(pack_roots=[])
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.buffer.read(); sys.exit(7)"],
                             stdin=subprocess.PIPE)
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

        runtime = _RuntimeSide(server)
        sealed = threading.Event()
        runtime_failure: list[BaseException] = []

        def drive_runtime() -> None:
            try:
                runtime.expect(["bind", ATTEMPT, digest])
                runtime.send(["ack", ATTEMPT, "bind"])
                runtime.expect(["admit", ATTEMPT, [child.pid, os.getpid(), start_sec, start_usec]])
                runtime.send(["ack", ATTEMPT, "admit"])
                runtime.send(["freeze", ATTEMPT, NONCE, digest])
                runtime.expect(["sealed", ATTEMPT, NONCE, "ack"])
                runtime.send(["ack", ATTEMPT, "sealed"])
                sealed.set()
                runtime.expect(["wait", ATTEMPT, [child.pid, os.getpid(), start_sec, start_usec, 7]])
                runtime.send(["ack", ATTEMPT, "wait"])
                runtime.expect(["settled", ATTEMPT, NONCE, digest, True])
                runtime.send(["exit", ATTEMPT, NONCE])
            except BaseException as exc:
                runtime_failure.append(exc)
                # Unblock a main-thread admit still parked on this channel.
                server.close()

        driver = threading.Thread(target=drive_runtime, daemon=True)
        driver.start()

        # Bind on the main thread exactly as _start_darwin_custody_peer does, then
        # park a serve thread in receive() while the main thread admits a helper.
        peer.bind()
        outcome: dict[str, object] = {}

        def serve() -> None:
            try:
                outcome["status"] = peer.serve()
            except BaseException as exc:
                outcome["error"] = exc

        worker = threading.Thread(target=serve, daemon=True)
        worker.start()
        host._track_process(child)
        assert sealed.wait(5)
        child.stdin.close()
        assert child.wait(timeout=5) == 7
        host._untrack_process(child)

        driver.join(5)
        worker.join(5)
        assert not driver.is_alive()
        assert not worker.is_alive()
        assert runtime_failure == []
        assert outcome == {"status": 0}
        assert child not in host._active_processes
    finally:
        child.terminate()
        child.wait()
        server.close()
        client.close()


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
        runtime.expect(["sealed", ATTEMPT, NONCE, "ack"])
        runtime.send(["ack", ATTEMPT, "sealed"])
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


def test_ack_leaves_a_coalesced_freeze_readable_to_the_parked_server(tmp_path):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair()
    with server, client:
        client.settimeout(1.0)
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        ack = ["ack", ATTEMPT, "admit"]
        freeze = ["freeze", ATTEMPT, NONCE, digest]
        server.sendall((json.dumps(ack) + "\n" + json.dumps(freeze) + "\n").encode())
        peer._await_ack("admit")
        # A serve thread asleep in select cannot see a user-space buffer.
        assert client.recv(1, socket.MSG_PEEK) == b"["
        assert peer.receive() == freeze


@pytest.mark.parametrize("usec", [-1, 1_000_000])
def test_bad_start_fraction_never_reaches_peer(tmp_path, usec):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair()
    with server, client:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        peer.phase = "running"
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="own child"):
            peer.admit(4242, os.getpid(), 17, usec)
        assert not peer.admissions
        server.setblocking(False)
        with pytest.raises(BlockingIOError):
            server.recv(1)


def test_timed_out_admission_cannot_reuse_a_late_ack(monkeypatch, tmp_path, capsys):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair()
    with server, client:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        runtime = _RuntimeSide(server)
        runtime.send(["ack", ATTEMPT, "bind"])
        peer.bind()
        runtime.expect(["bind", ATTEMPT, digest])
        monkeypatch.setattr(host_bootstrap, "_CUSTODY_EXCHANGE_TIMEOUT_SECONDS", 0.1)
        # Bound the test even on an earlier implementation with no select timeout.
        timer = threading.Timer(3.0, server.close)
        timer.start()
        try:
            with pytest.raises(host_bootstrap.PackHostBootstrapError, match="timed out"):
                peer.admit(4242, os.getpid(), 17, 0)
        finally:
            timer.cancel()
            timer.join(4)
        runtime.expect(["admit", ATTEMPT, [4242, os.getpid(), 17, 0]])
        runtime.send(["ack", ATTEMPT, "admit"])
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="outside the running phase"):
            peer.admit(4243, os.getpid(), 17, 23)
        assert peer.phase == "failed"
        assert not peer.admissions
        assert capsys.readouterr().out == ""


@pytest.mark.parametrize("lifetime", [False, True])
def test_ownership_tracked_despite_admission_error(monkeypatch, lifetime):
    from astrid.core.execution.generic_host import GenericPackHost

    host = GenericPackHost(pack_roots=[])
    attempted = []

    def refuse(process):
        attempted.append(process)
        raise host_bootstrap.PackHostBootstrapError("not bound")

    monkeypatch.setattr(host_bootstrap, "admit_darwin_custody_helper", refuse)
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        if lifetime:
            host._track_host_lifetime_process(child)
            assert child in host._host_lifetime_processes
            host._untrack_host_lifetime_process(child)
        else:
            host._track_process(child)
            assert child in host._active_processes
            host._untrack_process(child)
        assert attempted == [child]
        assert child not in host._active_processes
        assert child not in host._host_lifetime_processes
    finally:
        child.kill()
        child.wait(timeout=10)


def test_foreground_registration_is_unlocked_before_runtime_bind(tmp_path, monkeypatch):
    """Runtime uses a second nonblocking lock before sending its first ACK."""
    from tests.sdk.test_host_recovery import Harness

    harness = Harness(tmp_path, monkeypatch)
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", ATTEMPT)
    monkeypatch.setattr(host_bootstrap, "_darwin_pack_host_service", lambda: True)
    bound = []

    def runtime_bind(*, state_path, attempt, published_digest=None):
        with host_bootstrap.platform.file_lock(state_path.with_name("generic-host.lock"), blocking=False):
            raw = state_path.read_bytes()
            state = json.loads(raw)
            assert state["pid"] == os.getpid()
            assert state["runtime_service_launch_id"] == attempt == ATTEMPT
            assert Path(state["support_root"]) == harness.support.resolve()
            assert published_digest == hashlib.sha256(raw).hexdigest()
            bound.append(attempt)

    monkeypatch.setattr(host_bootstrap, "_start_darwin_custody_peer", runtime_bind)
    try:
        with pytest.raises(host_bootstrap._ForegroundHost):
            host_bootstrap.ensure_pack_host(harness.value, reconfigure_action="reconfigure", _foreground=True)
        assert bound == [ATTEMPT]
    finally:
        harness.cleanup()


def test_registration_changed_after_publish_cannot_bind(tmp_path, monkeypatch):
    path, digest = _registration(tmp_path)
    path.write_text('{"replaced":true}')
    server, client = socket.socketpair()
    with server, client:
        monkeypatch.setenv(host_bootstrap._DARWIN_SERVICE_LAUNCH_FD, str(client.detach()))
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="changed before binding"):
            host_bootstrap._start_darwin_custody_peer(
                state_path=path, attempt=ATTEMPT, published_digest=digest)
        server.settimeout(1.0)
        assert server.recv(1) == b""


@pytest.mark.parametrize("authorized", [True, False])
def test_foreground_task_retains_its_group_and_executes_only_after_ack(tmp_path, monkeypatch, authorized):
    from concurrent.futures import ThreadPoolExecutor

    from astrid.core.execution import generic_host, task_scope

    path, digest = _registration(tmp_path)
    marker = tmp_path / "ran"
    host = generic_host.GenericPackHost(pack_roots=[])
    server, client = socket.socketpair()
    with server, client, ThreadPoolExecutor(max_workers=1) as loop:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        peer.phase = "running"
        runtime = _RuntimeSide(server)
        monkeypatch.setattr(host_bootstrap, "_DARWIN_CUSTODY_PEER", peer)
        # Keep the actual platform for task_scope and the subprocess module.
        darwin = SimpleNamespace(platform="darwin", executable=sys.executable)
        monkeypatch.setattr(host_bootstrap, "sys", darwin)
        monkeypatch.setattr(task_scope, "sys", darwin)
        captured = []
        launched = threading.Event()

        def capture(pid):
            captured.append(pid)
            launched.set()
            return dict(pid=pid, uid=os.getuid(), pgid=os.getpgid(pid), start_sec=17, start_usec=23)

        monkeypatch.setattr(host_bootstrap, "_capture_native_host_launch_identity", capture)
        command = [sys.executable, "-I", "-c",
                   "import os,sys; open(sys.argv[1], 'w').write(str(os.getpid())); sys.exit(7)", str(marker)]
        future = loop.submit(generic_host.spawn_task_scope, command, cwd=tmp_path)
        assert launched.wait(5)
        pid, = captured
        identity = [pid, os.getpid(), 17, 23]
        runtime.expect(["admit_scope", ATTEMPT, identity])
        assert os.getpgid(pid) == os.getsid(pid) == pid
        assert not marker.exists() and not future.done()
        runtime.send(["ack", ATTEMPT, "admit_scope" if authorized else "admit"])
        process = future.result(timeout=5)
        host._track_process(process)
        assert process in host._active_processes
        assert task_scope.wait(process, timeout=5) == (7 if authorized else 125)
        if authorized:
            with pytest.raises(host_bootstrap.PackHostBootstrapError, match="settled original task wait"):
                peer.report_wait(process)
        generic_host._terminate_process_group(process, grace_seconds=0.1)
        assert marker.exists() == authorized
        finished = loop.submit(host._untrack_process, process)
        if authorized:
            assert marker.read_text() == str(pid)
            runtime.expect(["wait", ATTEMPT, [*identity, 7]])
            runtime.send(["ack", ATTEMPT, "wait"])
        else:
            assert peer.phase == "failed"
            assert not peer.admissions
        finished.result(timeout=5)
        assert process not in host._active_processes
        assert not peer._children


def test_freeze_cannot_invent_a_child_wait(monkeypatch, tmp_path):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair()
    with server, client:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        peer.phase = "running"
        child = SimpleNamespace(pid=4242, returncode=None)
        runtime = _RuntimeSide(server)
        runtime.send(["ack", ATTEMPT, "admit"])
        peer.admit(4242, os.getpid(), 17, 23, process=child)
        runtime.expect(["admit", ATTEMPT, [4242, os.getpid(), 17, 23]])
        for invalid in (child, SimpleNamespace(pid=4242, returncode=0)):
            with pytest.raises(host_bootstrap.PackHostBootstrapError, match="original child"):
                peer.report_wait(invalid)
        monkeypatch.setattr(host_bootstrap, "_CUSTODY_EXCHANGE_TIMEOUT_SECONDS", 0.01)
        runtime.send(["ack", ATTEMPT, "sealed"])
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="incomplete child waits"):
            peer._freeze(NONCE, digest)
        runtime.expect(["sealed", ATTEMPT, NONCE, "ack"])
        assert path.exists() and not peer._waited


@pytest.mark.parametrize("kind", ["crossed", "foreign", "changed", "bad-nonce", "repeat", "wrong-ack", "no-ack"])
def test_real_wait_crossing_freeze_still_needs_its_own_ack(tmp_path, monkeypatch, kind):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair()
    with server, client:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        peer.phase = "running"
        child = SimpleNamespace(pid=4242, returncode=7)
        runtime = _RuntimeSide(server)
        key = [child.pid, os.getpid(), 17, 23]
        runtime.send(["ack", ATTEMPT, "admit"])
        peer.admit(*key, process=child)
        runtime.expect(["admit", ATTEMPT, key])
        freeze = ["freeze", ATTEMPT, NONCE, digest]
        if kind == "foreign":
            freeze[1] = "b" * 32
        elif kind == "changed":
            freeze[3] = "f" * 64
        elif kind == "bad-nonce":
            freeze[2] = ""
        runtime.send(freeze)
        if kind == "repeat":
            runtime.send(freeze)
        if kind == "no-ack":
            monkeypatch.setattr(host_bootstrap, "_CUSTODY_EXCHANGE_TIMEOUT_SECONDS", 0.02)
        else:
            runtime.send(["ack", ATTEMPT, "admit" if kind == "wrong-ack" else "wait"])
        if kind != "crossed":
            with pytest.raises(host_bootstrap.PackHostBootstrapError):
                peer.report_wait(child)
            assert peer.phase == "failed" and path.exists() and not peer._waited
            assert peer._children[child.pid] is child
            return
        runtime.send(["ack", ATTEMPT, "sealed"])
        peer.report_wait(child)
        runtime.expect(["wait", ATTEMPT, [*key, 7]])
        runtime.expect(["sealed", ATTEMPT, NONCE, "ack"])
        runtime.expect(["settled", ATTEMPT, NONCE, digest, True])
        runtime.send(["exit", ATTEMPT, NONCE])
        assert peer.serve() == 0 and not path.exists()


def test_seal_handshake_cannot_drop_registration_before_runtime_checks(tmp_path, monkeypatch):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair()
    with server, client:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        peer.phase = "running"
        monkeypatch.setattr(host_bootstrap, "_CUSTODY_EXCHANGE_TIMEOUT_SECONDS", 0.02)
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="timed out"):
            peer._freeze(NONCE, digest)
        assert path.exists() and peer.phase == "failed"


def test_foreground_main_waits_for_release_after_stdin_eof(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    from astrid.core.execution import generic_host

    path, digest = _registration(tmp_path)
    server, client = socket.socketpair()
    with server, client, ThreadPoolExecutor(max_workers=2) as pool:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        peer.phase = "running"
        monkeypatch.setattr(host_bootstrap, "_DARWIN_CUSTODY_PEER", peer)
        monkeypatch.setattr(host_bootstrap, "_CUSTODY_EXCHANGE_TIMEOUT_SECONDS", 3)
        # Keep the simulated foreground command's process setup local.
        local_os = SimpleNamespace(**vars(os))
        local_os.environ, local_os.chdir = {}, lambda cwd: None
        local_sys = SimpleNamespace(**vars(sys))
        local_sys.path = list(sys.path)
        monkeypatch.setattr(host_bootstrap, "os", local_os)
        monkeypatch.setattr(host_bootstrap, "sys", local_sys)
        cli_returning = threading.Event()

        def foreground(*args, **kwargs):
            raise host_bootstrap._ForegroundHost(["astrid.core.execution.generic_host"], {}, tmp_path)

        def finish():
            cli_returning.set()
            return 0

        monkeypatch.setattr(host_bootstrap, "ensure_pack_host", foreground)
        monkeypatch.setattr(generic_host, "_cli", finish)
        served = pool.submit(peer.serve)
        runtime = _RuntimeSide(server)
        runtime.send(["freeze", ATTEMPT, NONCE, digest])
        runtime.expect(["sealed", ATTEMPT, NONCE, "ack"])
        # Runtime closes stdin here. Fully cleaned-up CLI work can now
        # return before the daemon has read even the seal acknowledgement.
        main = pool.submit(host_bootstrap.run_pack_host_foreground, {})
        assert cli_returning.wait(2)
        with pytest.raises(TimeoutError):
            main.result(timeout=0.05)
        runtime.send(["ack", ATTEMPT, "sealed"])
        runtime.expect(["settled", ATTEMPT, NONCE, digest, True])
        with pytest.raises(TimeoutError):
            main.result(timeout=0.05)
        runtime.send(["exit", ATTEMPT, NONCE])
        assert main.result(timeout=2) == served.result(timeout=2) == 0
        assert peer.phase == "released"


def test_foreground_drain_only_waits_during_settlement_and_is_bounded(tmp_path, monkeypatch):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair()
    with server, client:
        peer = host_bootstrap._DarwinCustodyPeer(
            client, attempt=ATTEMPT, registration=path, digest=digest)
        monkeypatch.setattr(host_bootstrap, "_CUSTODY_EXCHANGE_TIMEOUT_SECONDS", 0.02)
        peer.phase = "running"
        peer.finish_foreground_drain()
        peer.phase = "settled"
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="did not release"):
            peer.finish_foreground_drain()


# --- Frames, EOF, deadlines and refusal diagnostics over a real socketpair ---------------

LIMIT = host_bootstrap._CUSTODY_MAX_FRAME_BYTES


def _frame_of(size: int, *, fill: str = "x") -> bytes:
    """One JSON frame whose payload (without the newline) is exactly ``size`` bytes."""
    overhead = len(json.dumps(["a", ""], separators=(",", ":")))
    frame = json.dumps(["a", fill * (size - overhead)], separators=(",", ":")).encode()
    assert len(frame) == size
    return frame


def _feed(sock: socket.socket, data: bytes) -> threading.Thread:
    """Send without blocking the reader: a socketpair buffers far less than a frame."""
    def run() -> None:
        try:
            sock.sendall(data)
        except OSError:
            pass  # The pair was closed after the peer refused the stream.

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    return worker


def _soon() -> float:
    return time.monotonic() + 3


@pytest.fixture
def wire(tmp_path):
    path, digest = _registration(tmp_path)
    server, client = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    peer = host_bootstrap._DarwinCustodyPeer(client, attempt=ATTEMPT, registration=path, digest=digest)
    yield peer, server
    server.close()
    client.close()


def _reasons(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if "custody refused" in record.getMessage()]


def _nothing_sent(server: socket.socket) -> None:
    server.setblocking(False)
    with pytest.raises(BlockingIOError):
        server.recv(1)


def test_cap_is_judged_per_frame_over_coalesced_frames(wire):
    peer, server = wire
    first, second = _frame_of(LIMIT), _frame_of(LIMIT, fill="y")
    _feed(server, first + b"\n" + second + b"\n")
    assert peer.receive(deadline=_soon()) == json.loads(first)
    # One frame consumed; the next is still unread on the wire, not in a buffer.
    assert not peer.pending
    assert peer.receive(deadline=_soon()) == json.loads(second)


def test_fragmented_frame_is_reassembled_with_one_frame_consumed(wire):
    peer, server = wire
    frame = _frame_of(20000)

    def trickle() -> None:
        for start in range(0, len(frame), 5000):
            server.sendall(frame[start:start + 5000])
            time.sleep(0.01)
        server.sendall(b"\n" + json.dumps(["next"]).encode() + b"\n")

    sender = threading.Thread(target=trickle)
    sender.start()
    assert peer.receive(deadline=_soon()) == json.loads(frame)
    sender.join(5)
    assert peer.receive(deadline=_soon()) == ["next"]


def test_frame_one_byte_over_the_cap_is_refused_before_any_ack(wire, caplog):
    peer, server = wire
    caplog.set_level(logging.WARNING)
    _feed(server, _frame_of(LIMIT + 1) + b"\n")
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer.receive(deadline=_soon())
    assert caught.value.reason == "oversize"
    assert _reasons(caplog) == ["Darwin custody refused: side=agent reason=oversize phase=starting buffered=%d" % (LIMIT + 1)]
    # The reader never answered a refused stream.
    server.settimeout(0.05)
    with pytest.raises(socket.timeout):
        server.recv(1)


def test_unterminated_oversized_stream_is_refused_before_a_newline(wire):
    peer, server = wire
    _feed(server, b"[" + b"1," * LIMIT)
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer.receive(deadline=_soon())
    assert caught.value.reason == "oversize"


@pytest.mark.parametrize("tail,reason", [(b"", "eof"), (b'["ack","', "partial_eof")])
def test_clean_and_truncated_eof_are_distinguished(wire, caplog, tail, reason):
    peer, server = wire
    caplog.set_level(logging.WARNING)
    server.sendall(tail)
    server.shutdown(socket.SHUT_WR)
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer.receive(deadline=_soon())
    assert caught.value.reason == reason
    assert f"reason={reason} " in _reasons(caplog)[0]


def test_malformed_json_is_reported_without_echoing_it(wire, caplog):
    peer, server = wire
    caplog.set_level(logging.WARNING)
    server.sendall(b'{"token": "tok-secret-123"\n' + json.dumps(["ok"]).encode() + b"\n")
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer.receive(deadline=_soon())
    assert caught.value.reason == "malformed_json"
    assert "tok-secret-123" not in caplog.text and "tok-secret-123" not in str(caught.value)
    assert peer.receive(deadline=_soon()) == ["ok"]


def test_exchange_deadline_is_bounded_and_keeps_the_partial_frame(wire, caplog):
    peer, server = wire
    caplog.set_level(logging.WARNING)
    server.sendall(b'["a",')
    started = time.monotonic()
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer.receive(deadline=started + 0.1)
    assert caught.value.reason == "timeout" and time.monotonic() - started < 2
    assert bytes(peer.pending) == b'["a",'
    assert "reason=timeout phase=starting buffered=5" in _reasons(caplog)[0]


def test_wrong_ack_is_reported_ends_the_exchange_and_sends_nothing_more(wire, caplog):
    peer, server = wire
    caplog.set_level(logging.WARNING)
    peer.phase = "running"
    server.sendall(json.dumps(["ack", ATTEMPT, "wait"]).encode() + b"\n")
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer._await_ack("admit")
    assert caught.value.reason == "wrong_ack" and peer.phase == "failed"
    assert "reason=wrong_ack phase=running" in _reasons(caplog)[0]
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as late:
        peer.admit(4242, os.getpid(), 17, 0)
    assert late.value.reason == "admission_refused"
    _nothing_sent(server)


@pytest.mark.parametrize("ack", [["ack", "f" * 32, "admit"], ["nack", ATTEMPT, "admit"], {"ack": 1}, "ack"])
def test_foreign_or_misshapen_ack_never_settles_an_admission(wire, ack):
    peer, server = wire
    peer.phase = "running"
    server.sendall(json.dumps(ack).encode() + b"\n")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="refused the custody admit|is not a message"):
        peer._await_ack("admit")
    assert not peer.admissions


def test_admission_and_wait_refusals_are_classified(wire, caplog):
    peer, server = wire
    caplog.set_level(logging.WARNING)
    peer.phase = "running"
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as foreign:
        peer.admit(4242, os.getpid() + 1, 17, 0)
    assert foreign.value.reason == "admission_refused"
    stray = SimpleNamespace(pid=4242, returncode=0)
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as unknown:
        peer.report_wait(stray)
    assert unknown.value.reason == "wait_refused"
    assert [line.split("reason=")[1].split()[0] for line in _reasons(caplog)] == [
        "admission_refused", "wait_refused"]
    _nothing_sent(server)


def test_serve_reports_an_out_of_order_frame_and_never_acks(wire, caplog):
    peer, server = wire
    caplog.set_level(logging.WARNING)
    peer.phase = "running"
    server.sendall(json.dumps(["exit", ATTEMPT, NONCE]).encode() + b"\n")
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer.serve()
    assert caught.value.reason == "out_of_order"
    assert "reason=out_of_order phase=running" in _reasons(caplog)[0]
    _nothing_sent(server)


def test_serve_thread_names_a_non_custody_failure_once(monkeypatch, caplog, capsys):
    caplog.set_level(logging.WARNING)
    exits: list[int] = []
    monkeypatch.setattr(host_bootstrap.os, "_exit", exits.append)

    class _Peer:
        phase = "running"

        def serve(self) -> int:
            raise BrokenPipeError("peer went away")

    host_bootstrap._serve_darwin_custody(_Peer())
    assert exits == [1]
    assert _reasons(caplog) == ["Darwin custody refused: side=agent reason=io_error phase=running"]

    caplog.clear()
    refusal = host_bootstrap._CustodyRefusal("already reported", reason="eof")
    _Peer.serve = lambda self: (_ for _ in ()).throw(refusal)
    host_bootstrap._serve_darwin_custody(_Peer())
    assert not _reasons(caplog)  # It was reported where it arose.


def test_track_owned_helper_names_the_refusal_reason_and_still_tracks(monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=10)

    def refuse(_process):
        raise host_bootstrap._CustodyRefusal("secret detail", reason="wrong_ack")

    monkeypatch.setattr(host_bootstrap, "admit_darwin_custody_helper", refuse)
    tracked: set = set()
    host_bootstrap.track_owned_helper(process, tracked, threading.Lock())
    assert process in tracked
    message = next(r.getMessage() for r in caplog.records if "admission refused" in r.getMessage())
    assert message.endswith("(reason=wrong_ack)") and "secret detail" not in message


@pytest.mark.parametrize("junk", [b"null", b"0", b'"text"', b"{}", b"true"])
def test_a_complete_non_message_frame_is_refused_not_skipped_to_a_valid_ack(wire, junk):
    peer, server = wire
    peer.phase = "running"
    ack = json.dumps(["ack", ATTEMPT, "admit"]).encode()
    server.sendall(junk + b"\n" + ack + b"\n")
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer._await_ack("admit")
    assert caught.value.reason == "invalid_frame"
    # The exchange ended; the valid ACK behind the invalid frame settled nothing.
    assert peer.phase == "failed" and not peer.admissions
    assert peer.receive(deadline=_soon()) == json.loads(ack)
    _nothing_sent(server)


def test_admission_is_not_settled_by_a_valid_ack_behind_a_null_frame(wire):
    peer, server = wire
    peer.phase = "running"
    server.sendall(b"null\n" + json.dumps(["ack", ATTEMPT, "admit"]).encode() + b"\n")
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer.admit(4242, os.getpid(), 17, 0, process=SimpleNamespace(pid=4242, returncode=None))
    assert caught.value.reason == "invalid_frame"
    assert not peer.admissions and not peer._children and peer.phase == "failed"


def test_serve_refuses_a_null_frame_before_a_valid_freeze(wire):
    peer, server = wire
    peer.phase = "running"
    server.sendall(b"null\n" + json.dumps(["freeze", ATTEMPT, NONCE, peer.digest]).encode() + b"\n")
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer.serve()
    assert caught.value.reason == "invalid_frame"
    assert peer.phase == "running" and peer.nonce is None
    _nothing_sent(server)


class _ExplodingHandler(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        raise RuntimeError("sink exploded")


@pytest.fixture
def failing_log_sink():
    logger = logging.getLogger(host_bootstrap.__name__)
    handler = _ExplodingHandler(level=logging.DEBUG)
    logger.addHandler(handler)
    previous, logger.level = logger.level, logging.DEBUG
    yield
    logger.removeHandler(handler)
    logger.level = previous


def test_a_failing_log_sink_cannot_prevent_a_refusal(wire, failing_log_sink):
    peer, server = wire
    server.sendall(b"null\n")
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        peer.receive(deadline=_soon())
    assert caught.value.reason == "invalid_frame"
    server.sendall(json.dumps(["ack", ATTEMPT, "bind"]).encode() + b"\n")
    peer.phase = "running"
    with pytest.raises(host_bootstrap.PackHostBootstrapError) as late:
        peer._await_ack("admit")
    assert late.value.reason == "wrong_ack" and peer.phase == "failed"
    _nothing_sent(server)


def test_a_failing_log_sink_still_tracks_the_helper_and_ends_the_serve_thread(monkeypatch, failing_log_sink):
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=10)

    def refuse(_process):
        raise host_bootstrap._CustodyRefusal("refused", reason="wrong_ack")

    monkeypatch.setattr(host_bootstrap, "admit_darwin_custody_helper", refuse)
    tracked: set = set()
    host_bootstrap.track_owned_helper(process, tracked, threading.Lock())
    assert process in tracked

    exits: list[int] = []
    monkeypatch.setattr(host_bootstrap.os, "_exit", exits.append)

    class _Peer:
        phase = "running"

        def serve(self) -> int:
            raise BrokenPipeError("gone")

    host_bootstrap._serve_darwin_custody(_Peer())
    assert exits == [1]
