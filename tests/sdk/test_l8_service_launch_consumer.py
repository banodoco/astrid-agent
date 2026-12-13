"""38-L8: the Agent consumes the landed Linux service-launch packet.

The Runtime's packet is authority only when it names this live process, this
support root, this Runtime instance and one fresh attempt, and when the kernel
authenticated the sender.  Everything else is transport and is refused.
"""
from __future__ import annotations

import errno
import json
import os
import select
import socket
import struct
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from astrid.core._shared.boot_manifest import load_boot_manifest_hash
from astrid.sdk import host_bootstrap
from tests.sdk.test_host_recovery import Harness

ATTEMPT = "a" * 32
INSTANCE = "b" * 32


def _real_clock():
    from runtime_protocol import process_binding

    return dict(process_binding.observation_clock())


def _leader_identity():
    return {"pid": os.getpid(), "uid": os.geteuid(), "parent_pid": os.getppid(),
            "birth_id": host_bootstrap._host_birth_identity(os.getpid()),
            "process_group": os.getpid(), "session_id": os.getpid()}


def _packet(root, **changes):
    packet = {
        "version": 1, "service_name": "pack-host", "support_root": str(root),
        "runtime_instance_id": INSTANCE, "runtime_service_launch_id": ATTEMPT,
        "pid": os.getpid(), "process_birth_id": host_bootstrap._host_birth_identity(os.getpid()),
        "clock": _real_clock(), "pgid": os.getpid(), "sid": os.getpid(),
    }
    packet.update(changes)
    return packet


def _canonical(packet):
    return json.dumps(packet, sort_keys=True, separators=(",", ":")).encode("ascii")


@pytest.fixture
def leader(monkeypatch):
    """This process observed as the private session leader the packet must name."""
    from runtime_protocol import process_binding

    identity = _leader_identity()
    monkeypatch.setattr(process_binding, "identity", lambda _pid: dict(identity))
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", ATTEMPT)
    return identity


class _Channel:
    family = socket.AF_UNIX
    type = socket.SOCK_SEQPACKET

    def __init__(self, packet, *, peer=None, credentials=None, extra=b"", flags=0,
                 peer_unavailable=False):
        self.peer = peer or (os.getppid(), os.geteuid(), os.getegid())
        self.credentials = credentials if credentials is not None else self.peer
        self.reads = [(_canonical(packet), self.credentials, flags, None), (extra, [], 0, None)]
        self.peer_unavailable = peer_unavailable

    def setsockopt(self, *_args):
        return None

    def getsockopt(self, level, option, _length):
        assert (level, option) == (socket.SOL_SOCKET, socket.SO_PEERCRED)
        if self.peer_unavailable:
            raise OSError("peer credentials unavailable")
        return struct.pack("3i", *self.peer)

    def settimeout(self, _value):
        return None

    def recvmsg(self, _size, _ancillary):
        data, credentials, flags, address = self.reads.pop(0)
        return data, [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS,
                       struct.pack("3i", *credentials))] if credentials else [], flags, address

    def close(self):
        return None


@pytest.fixture(autouse=True)
def _no_carried_receipt(monkeypatch):
    """No test inherits a launch receipt consumed by an earlier test."""
    monkeypatch.setattr(host_bootstrap, "_SERVICE_LAUNCH", None)


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    instance = Harness(tmp_path, monkeypatch)
    yield instance
    instance.cleanup()


def test_valid_packet_names_this_live_attempt(fresh, leader):
    receipt = host_bootstrap._validate_service_launch_packet(
        _packet(fresh.support), support_root=fresh.support, runtime_instance_id=INSTANCE)

    assert receipt["pid"] == os.getpid()
    assert receipt["process_birth_id"] == leader["birth_id"]
    assert receipt["runtime_service_launch_id"] == ATTEMPT
    assert receipt["runtime_instance_id"] == INSTANCE
    assert receipt["support_root"] == str(fresh.support)
    assert receipt["clock"] == _real_clock()


@pytest.mark.parametrize(("field", "value"), [
    ("version", True), ("version", 2), ("service_name", "chat"),
    ("runtime_instance_id", "c" * 32), ("runtime_service_launch_id", "short"),
    ("support_root", "/other/support"), ("pid", os.getpid() + 1),
    ("pgid", os.getpid() + 1), ("sid", os.getpid() + 1),
    ("process_birth_id", "proc-start-ticks:1;boot:other;pidns:1"),
    ("clock", None),
])
def test_packet_substitution_is_refused(fresh, leader, field, value):
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        host_bootstrap._validate_service_launch_packet(
            _packet(fresh.support, **{field: value}),
            support_root=fresh.support, runtime_instance_id=INSTANCE)


@pytest.mark.parametrize("damage", ["extra-key", "missing-key", "stale-clock"])
def test_malformed_or_stale_packet_is_refused(fresh, leader, damage):
    packet = _packet(fresh.support)
    if damage == "extra-key":
        packet["parent_pid"] = os.getppid()
    elif damage == "missing-key":
        del packet["sid"]
    else:
        packet["clock"] = {**packet["clock"], "boot_id": "00000000-0000-0000-0000-000000000000"}
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        host_bootstrap._validate_service_launch_packet(
            packet, support_root=fresh.support, runtime_instance_id=INSTANCE)


def test_packet_for_another_attempt_than_the_transport_is_refused(fresh, leader, monkeypatch):
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", "c" * 32)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="differs from its transport"):
        host_bootstrap._validate_service_launch_packet(
            _packet(fresh.support), support_root=fresh.support, runtime_instance_id=INSTANCE)


@pytest.mark.parametrize("damage", ["peer", "no-peer", "credentials", "extra-packet", "non-canonical"])
def test_channel_framing_is_authenticated_and_single_use(fresh, leader, damage):
    packet = _packet(fresh.support)
    options = {}
    if damage == "peer":
        options["peer"] = (os.getppid() + 1, os.geteuid(), os.getegid())
    elif damage == "no-peer":
        options["peer_unavailable"] = True
    elif damage == "credentials":
        options["credentials"] = (os.getppid() + 1, os.geteuid(), os.getegid())
    elif damage == "extra-packet":
        options["extra"] = _canonical(packet)
    channel = _Channel(packet, **options)
    if damage == "non-canonical":
        channel.reads[0] = (b" " + _canonical(packet), channel.credentials, 0, None)
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        host_bootstrap._read_service_launch_packet(
            channel, support_root=fresh.support, runtime_instance_id=INSTANCE)


def test_missing_or_malformed_channel_is_refused(monkeypatch):
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    for raw in (None, "", "abc", "0", "2"):
        if raw is None:
            monkeypatch.delenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", raising=False)
        else:
            monkeypatch.setenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", raw)
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="missing or malformed"):
            host_bootstrap._consume_linux_service_launch(
                support_root=Path("."), runtime_instance_id=INSTANCE)


def test_fresh_registration_binds_the_receipt_to_the_attempt_and_manifest(fresh, leader, monkeypatch):
    """A valid packet registers this attempt and the boot manifest it was launched for."""
    monkeypatch.setenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", "9")
    monkeypatch.setattr(host_bootstrap, "_open_service_launch_channel",
                        lambda _descriptor: _Channel(_packet(fresh.support)))
    value = dict(fresh.value)
    value["runtime_instance_id"] = INSTANCE

    with pytest.raises(host_bootstrap._ForegroundHost):
        host_bootstrap.ensure_pack_host(value, reconfigure_action="restart Astrid", _foreground=True)

    state = fresh.marker()
    assert state["pid"] == os.getpid()
    assert state["process_birth_id"] == leader["birth_id"]
    assert state["runtime_service_launch_id"] == ATTEMPT
    assert state["runtime_instance_id"] == INSTANCE
    assert state["support_root"] == str(fresh.support)
    assert state["boot_manifest_hash"] == load_boot_manifest_hash(
        Path(state["boot_manifest_path"]), support_root=fresh.support)


def test_valid_receipt_cannot_replay_a_registered_attempt(fresh, leader, monkeypatch):
    """The same attempt is single-use even when its packet is authentic."""
    state_path = fresh.support / "generic-host.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        "pid": 4321, "process_birth_id": "proc-start-ticks:1;boot:x;pidns:1",
        "support_root": str(fresh.support), "runtime_instance_id": INSTANCE,
        "runtime_service_launch_id": ATTEMPT,
    }), encoding="utf-8")
    monkeypatch.setenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", "9")
    monkeypatch.setattr(host_bootstrap, "_open_service_launch_channel",
                        lambda _descriptor: _Channel(_packet(fresh.support)))
    value = dict(fresh.value)
    value["runtime_instance_id"] = INSTANCE

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="already registered"):
        host_bootstrap.ensure_pack_host(value, reconfigure_action="restart Astrid", _foreground=True)

    assert json.loads(state_path.read_text(encoding="utf-8"))["runtime_service_launch_id"] == ATTEMPT


def test_the_landed_producer_packet_is_accepted_by_the_consumer(fresh, leader, monkeypatch):
    """The frozen producer's own deliver_launch payload validates here, byte for byte."""
    from runtime_protocol import platform, process_binding, services

    clock = _real_clock()
    pid = os.getpid()
    ticks = host_bootstrap._host_birth_identity(pid).split(";")[0].split(":", 1)[1]
    # The real producer runs in the child's parent, so its own pid is the
    # child's parent pid. This process plays both roles.
    runtime_os = SimpleNamespace(**{**vars(os), "getpid": os.getppid})
    monkeypatch.setattr(services, "os", runtime_os)
    leader_row = {"pid": pid, "parent_pid": os.getppid(), "process_group": pid, "session_id": pid}
    expected = {**leader_row, "birth_id": leader["birth_id"], "uid": os.geteuid()}
    sample = SimpleNamespace(status="complete", unknown={}, unverified_parents=(), exited={},
        live={pid: dict(expected)},
        topology_scope={"boot_id": clock["boot_id"], "pidns_inode": clock["pidns_inode"]},
        topology_clock=dict(clock), topology={pid: dict(leader_row, kind="live", start_ticks=ticks)})
    held = MagicMock()
    held.__enter__.return_value = held
    spec = services.parse_services({"version": 1, "services": [
        {"name": "pack-host", "argv": ["host"], "restart": "on-failure", "env": {}}]})
    config = services.ServiceConfiguration(spec, sys.executable, fresh.source)
    supervisor = services.ServiceSupervisor(config, support_root=fresh.support, realm_root=fresh.support,
        realm_id="realm", runtime_endpoint="http://localhost", log_directory=fresh.support, grace=0.01)
    item = supervisor._services[0]
    item.process = SimpleNamespace(pid=pid)
    item.launch_binding = (fresh.support, INSTANCE, ATTEMPT, item.process)
    monkeypatch.setattr(process_binding, "observation_clock", lambda: dict(clock))
    monkeypatch.setattr(process_binding, "identity", lambda _pid: dict(expected))
    monkeypatch.setattr(process_binding, "retain_child", lambda *_args, **_kwargs: held)
    monkeypatch.setattr(process_binding, "census",
                        lambda *, include_topology: sample if include_topology else None)
    monkeypatch.setattr(platform, "tree_exited", lambda _process: False)
    sent = []
    channel = SimpleNamespace(send=lambda payload: sent.append(payload) or len(payload))

    item.deliver_launch(channel, support=fresh.support, instance=INSTANCE,
                        attempt=ATTEMPT, reap_guard=threading.Lock())

    receipt = host_bootstrap._validate_service_launch_packet(
        json.loads(sent[0]), support_root=fresh.support, runtime_instance_id=INSTANCE)
    assert receipt["runtime_service_launch_id"] == ATTEMPT
    assert receipt["process_birth_id"] == leader["birth_id"]
    assert sent[0] == _canonical(json.loads(sent[0]))


SCOPED_BIRTH = "proc-start-ticks:1000;boot:12345678-1234-4234-8234-123456789abc;pidns:5"


def _registered(fresh, attempt, **changes):
    state = {"pid": 4321, "process_birth_id": SCOPED_BIRTH, "support_root": str(fresh.support),
             "runtime_instance_id": INSTANCE, "runtime_service_launch_id": attempt, **changes}
    (fresh.support / "generic-host.json").write_text(json.dumps(state), encoding="utf-8")
    (fresh.support / "generic-host.ready.json").write_text("{}", encoding="utf-8")
    return state


def _receipt(**changes):
    receipt = {"pid": os.getpid(), "process_birth_id": host_bootstrap._host_birth_identity(os.getpid()),
               "runtime_service_launch_id": ATTEMPT, "runtime_instance_id": INSTANCE,
               "support_root": "/support", "pgid": os.getpid(), "sid": os.getpid(),
               "clock": _real_clock()}
    receipt.update(changes)
    return receipt


def _read(channel, fresh):
    return host_bootstrap._read_service_launch_packet(
        channel, support_root=fresh.support, runtime_instance_id=INSTANCE)


def test_supervised_restart_retires_the_old_attempt_and_registers_the_new(fresh, leader, monkeypatch):
    """A new valid packet retires the old attempt's registration and registers this attempt."""
    _registered(fresh, "e" * 32)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: True)
    monkeypatch.setattr(host_bootstrap, "_stop_group", lambda *_args, **_kwargs: False)
    monkeypatch.setenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", "9")
    monkeypatch.setattr(host_bootstrap, "_open_service_launch_channel",
                        lambda _descriptor: _Channel(_packet(fresh.support)))
    value = dict(fresh.value)
    value["runtime_instance_id"] = INSTANCE

    with pytest.raises(host_bootstrap._ForegroundHost):
        host_bootstrap.ensure_pack_host(value, reconfigure_action="restart Astrid", _foreground=True)

    state = fresh.marker()
    assert state["pid"] == os.getpid()
    assert state["runtime_service_launch_id"] == ATTEMPT
    assert state["runtime_instance_id"] == INSTANCE


def test_foreground_retirement_requires_the_receipt_without_the_service_env(tmp_path, monkeypatch):
    """The registration's attempt, not the caller's environment, requires the receipt."""
    monkeypatch.delenv("ASTRID_RUNTIME_SERVICE_NAME", raising=False)
    monkeypatch.delenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", raising=False)
    state = {"pid": 4321, "process_birth_id": SCOPED_BIRTH, "support_root": str(tmp_path),
             "runtime_instance_id": INSTANCE, "runtime_service_launch_id": ATTEMPT}
    state_path = tmp_path / "generic-host.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    ready = tmp_path / "generic-host.ready.json"
    ready.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    monkeypatch.setattr(host_bootstrap, "_stop_group",
                        lambda *_args, **_kwargs: pytest.fail("signalled a supervised host"))

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="current launch receipt"):
        host_bootstrap._retire_host_locked(state, tmp_path, foreground=True)

    assert state_path.exists() and ready.exists()


def test_foreground_caller_without_the_service_env_cannot_retire_a_supervised_host(fresh, monkeypatch):
    """A hand-run Linux foreground caller is refused before it signals or deletes."""
    monkeypatch.delenv("ASTRID_RUNTIME_SERVICE_NAME", raising=False)
    monkeypatch.delenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", raising=False)
    monkeypatch.delenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", raising=False)
    _registered(fresh, ATTEMPT)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: True)
    monkeypatch.setattr(host_bootstrap, "_stop_group",
                        lambda *_args, **_kwargs: pytest.fail("signalled a supervised host"))
    value = dict(fresh.value)
    value["runtime_instance_id"] = INSTANCE

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="current launch receipt"):
        host_bootstrap.ensure_pack_host(value, reconfigure_action="restart Astrid", _foreground=True)

    assert fresh.marker()["runtime_service_launch_id"] == ATTEMPT


@pytest.mark.parametrize(("field", "value"), [
    ("process_group", os.getpid() + 1), ("session_id", os.getpid() + 1),
    ("parent_pid", os.getppid() + 1), ("uid", os.geteuid() + 1),
])
def test_packet_whose_live_identity_is_not_this_process_is_refused(fresh, leader, monkeypatch, field, value):
    from runtime_protocol import process_binding

    identity = {**_leader_identity(), field: value}
    monkeypatch.setattr(process_binding, "identity", lambda _pid: dict(identity))

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="live private session"):
        host_bootstrap._validate_service_launch_packet(
            _packet(fresh.support), support_root=fresh.support, runtime_instance_id=INSTANCE)


def test_kernel_peer_uid_must_be_this_processes_owner(fresh, leader):
    channel = _Channel(_packet(fresh.support),
                       peer=(os.getppid(), os.geteuid() + 1, os.getegid()))

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="peer is not"):
        _read(channel, fresh)


def test_kernel_packet_credentials_must_be_this_processes_owner(fresh, leader):
    channel = _Channel(_packet(fresh.support),
                       credentials=(os.getppid(), os.geteuid() + 1, os.getegid()))

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="not sent by"):
        _read(channel, fresh)


def test_kernel_peer_pid_is_checked_even_when_the_packet_credentials_match(fresh, leader):
    channel = _Channel(_packet(fresh.support),
                       peer=(os.getppid() + 1, os.geteuid(), os.getegid()))

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="peer is not"):
        _read(channel, fresh)


@pytest.mark.parametrize("damage", ["missing-scm", "msg_trunc", "msg_ctrunc"])
def test_packet_without_one_complete_kernel_credential_record_is_refused(fresh, leader, damage):
    if damage == "missing-scm":
        channel = _Channel(_packet(fresh.support), credentials=[])
    elif damage == "msg_trunc":
        channel = _Channel(_packet(fresh.support), flags=socket.MSG_TRUNC)
    else:
        channel = _Channel(_packet(fresh.support), flags=socket.MSG_CTRUNC)

    with pytest.raises(host_bootstrap.PackHostBootstrapError,
                       match="truncated or lacks kernel credentials"):
        _read(channel, fresh)


@pytest.mark.parametrize(("family", "kind"), [
    (socket.AF_UNIX, socket.SOCK_STREAM), (socket.AF_UNIX, socket.SOCK_DGRAM),
    (socket.AF_INET, socket.SOCK_STREAM),
])
def test_launch_channel_that_is_not_a_unix_sequence_packet_socket_is_refused(monkeypatch, family, kind):
    adopted = SimpleNamespace(family=family, type=kind, close=lambda: None)
    monkeypatch.setattr(host_bootstrap.socket, "socket", lambda **_kwargs: adopted)

    with pytest.raises(host_bootstrap.PackHostBootstrapError,
                       match="not a private sequence-packet channel"):
        host_bootstrap._open_service_launch_channel(9)


def test_launch_channel_descriptor_that_is_not_a_socket_is_refused():
    read_end, write_end = os.pipe()
    try:
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="is not a socket"):
            host_bootstrap._open_service_launch_channel(read_end)
    finally:
        os.close(read_end)
        os.close(write_end)


@pytest.mark.parametrize("damage", ["extra-key", "missing-key"])
def test_launch_clock_must_have_the_exact_key_set(fresh, leader, damage):
    packet = _packet(fresh.support)
    clock = dict(packet["clock"])
    if damage == "extra-key":
        clock["stale_key"] = 0
    else:
        del clock["boottime_offset_ns"]
    packet["clock"] = clock

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="clock is malformed"):
        host_bootstrap._validate_service_launch_packet(
            packet, support_root=fresh.support, runtime_instance_id=INSTANCE)


def test_current_receipt_names_this_live_process(monkeypatch):
    receipt = _receipt()
    monkeypatch.setattr(host_bootstrap, "_SERVICE_LAUNCH", dict(receipt))

    assert host_bootstrap._current_service_launch_receipt() == receipt


@pytest.mark.parametrize("change", [
    {"pid": os.getpid() + 1},
    {"process_birth_id": "proc-start-ticks:1;boot:other;pidns:1"},
])
def test_current_receipt_refuses_another_pid_or_birth(monkeypatch, change):
    monkeypatch.setattr(host_bootstrap, "_SERVICE_LAUNCH", _receipt(**change))

    assert host_bootstrap._current_service_launch_receipt() is None


def test_retirement_requires_a_receipt_for_this_support_root(tmp_path, monkeypatch):
    state = {"pid": 4321, "process_birth_id": SCOPED_BIRTH, "support_root": str(tmp_path),
             "runtime_instance_id": INSTANCE, "runtime_service_launch_id": "f" * 32}
    state_path = tmp_path / "generic-host.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    (tmp_path / "generic-host.ready.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(host_bootstrap, "_SERVICE_LAUNCH",
                        _receipt(support_root=str(tmp_path / "other-support")))
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    monkeypatch.setattr(host_bootstrap, "_stop_group", lambda *_args, **_kwargs: False)

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="current launch receipt"):
        host_bootstrap._retire_host_locked(state, tmp_path, foreground=True)

    assert state_path.exists()


class _KernelFramedChannel:
    """Real SEQPACKET framing; only the credential layer is shimmed.

    Message boundaries and bytes are real.  The credential layer itself is
    measured by ``test_real_parent_child_kernel_credentials``, which asks the
    kernel for SO_PASSCRED and SO_PEERCRED and skips only when the sandbox
    refuses those options with EPERM.  This shim keeps the framing test
    independent of that permission.
    """

    def __init__(self, channel):
        self._channel = channel

    def setsockopt(self, *_args):
        return None

    def settimeout(self, value):
        self._channel.settimeout(value)

    def recvmsg(self, size, ancillary):
        data, _credentials, flags, address = self._channel.recvmsg(size, ancillary)
        credentials = [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS,
                        struct.pack("3i", os.getppid(), os.geteuid(), os.getegid()))]
        return data, credentials, flags, address

    def close(self):
        self._channel.close()


def test_real_socketpair_frames_one_whole_canonical_packet(fresh, leader, monkeypatch):
    """A real AF_UNIX SOCK_SEQPACKET pair carries the packet as one whole message."""
    from runtime_protocol import platform

    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    try:
        monkeypatch.setattr(platform, "handoff_peer_pid", lambda _channel: os.getppid())
        monkeypatch.setattr(platform, "handoff_peer_uid", lambda _channel: os.geteuid())
        packet = _packet(fresh.support)
        payload = _canonical(packet)
        assert sender.sendmsg([payload]) == len(payload)

        receipt = host_bootstrap._read_service_launch_packet(
            _KernelFramedChannel(receiver), support_root=fresh.support, runtime_instance_id=INSTANCE)

        assert receipt["runtime_service_launch_id"] == ATTEMPT
        assert receipt["process_birth_id"] == leader["birth_id"]
    finally:
        sender.close()
        receiver.close()


def _read_exact(descriptor, size):
    chunks = bytearray()
    while len(chunks) < size:
        ready, _, _ = select.select([descriptor], [], [], 10.0)
        assert ready, "child produced no credential proof within 10 seconds"
        chunk = os.read(descriptor, size - len(chunks))
        assert chunk, "child closed the pipe before the credential proof"
        chunks.extend(chunk)
    return bytes(chunks)


def _read_to_close(descriptor):
    chunks = bytearray()
    while True:
        ready, _, _ = select.select([descriptor], [], [], 10.0)
        assert ready, "child produced no credential proof within 10 seconds"
        chunk = os.read(descriptor, 65536)
        if not chunk:
            return bytes(chunks)
        chunks.extend(chunk)


@pytest.mark.linux_native
@pytest.mark.kernel_credentials
def test_real_parent_child_kernel_credentials(fresh, leader):
    """A real parent/child SEQPACKET pair carries kernel credentials.

    The forked child adopts its inherited end with ``socket.socket(fileno=
    os.dup(fd))`` and reads the packet through the production consumer.  The
    kernel attaches one SCM_CREDENTIALS record because SO_PASSCRED is set, and
    SO_PEERCRED names the parent that created the pair.  The test skips only
    when the kernel refuses those socket options with EPERM; the declared
    ``kernel_credentials`` lane names that sandbox refusal.
    """
    import traceback

    sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    ready_read, ready_write = os.pipe()
    result_read, result_write = os.pipe()
    try:
        receiver.setsockopt(socket.SOL_SOCKET, socket.SO_PASSCRED, 1)

        child = os.fork()
        if child == 0:
            status = 1
            try:
                os.close(sender.fileno())
                os.close(ready_read)
                os.close(result_read)
                from runtime_protocol import process_binding

                identity = _leader_identity()
                process_binding.identity = lambda _pid: dict(identity)
                adopted = socket.socket(fileno=os.dup(receiver.fileno()))
                payload = _canonical(_packet(fresh.support))
                os.write(ready_write, struct.pack("!I", len(payload)) + payload)
                receipt = host_bootstrap._read_service_launch_packet(
                    adopted, support_root=fresh.support, runtime_instance_id=INSTANCE)
                adopted.close()
                os.write(result_write, b"ok" + json.dumps(receipt).encode("ascii"))
                status = 0
            except BaseException:
                os.write(result_write,
                         b"err" + traceback.format_exc().encode("ascii", "replace"))
            finally:
                os._exit(status)

        receiver.close()
        os.close(ready_write)
        os.close(result_write)
        size = struct.unpack("!I", _read_exact(ready_read, 4))[0]
        payload = _read_exact(ready_read, size)
        assert sender.sendmsg([payload]) == len(payload)
        _, child_status = os.waitpid(child, 0)
        result = _read_to_close(result_read)
        assert result.startswith(b"ok"), result[3:].decode("ascii", "replace")
        assert child_status == 0
        receipt = json.loads(result[2:])
        assert receipt["runtime_service_launch_id"] == ATTEMPT
        assert receipt["pid"] == child
        assert receipt["support_root"] == str(fresh.support)
    finally:
        sender.close()
        for descriptor in (ready_read, ready_write, result_read, result_write):
            try:
                os.close(descriptor)
            except OSError:
                pass


def test_two_kernel_credential_records_are_refused(fresh, leader):
    """Exactly one SCM_CREDENTIALS record is authority; two are not."""
    channel = _Channel(_packet(fresh.support))
    shimmed = channel.recvmsg

    def recvmsg(size, ancillary):
        data, _credentials, flags, address = shimmed(size, ancillary)
        record = (socket.SOL_SOCKET, socket.SCM_CREDENTIALS,
                  struct.pack("3i", os.getppid(), os.geteuid(), os.getegid()))
        return data, [record, record], flags, address

    channel.recvmsg = recvmsg

    with pytest.raises(host_bootstrap.PackHostBootstrapError,
                       match="truncated or lacks kernel credentials"):
        _read(channel, fresh)


def test_clock_with_a_boottime_offset_is_refused(fresh, leader, monkeypatch):
    """A non-zero boottime offset is not a zero-offset clock, even when observed."""
    from runtime_protocol import process_binding

    observed = {**_real_clock(), "boottime_offset_ns": 1}
    monkeypatch.setattr(process_binding, "observation_clock", lambda: dict(observed))
    packet = _packet(fresh.support)
    assert packet["clock"]["boottime_offset_ns"] == 1

    with pytest.raises(host_bootstrap.PackHostBootstrapError,
                       match="not a zero-offset clock"):
        host_bootstrap._validate_service_launch_packet(
            packet, support_root=fresh.support, runtime_instance_id=INSTANCE)


def test_passcred_oserror_is_a_pack_host_bootstrap_error(fresh, leader):
    """A refused SO_PASSCRED is a refused launch, not an escaped OSError."""
    channel = _Channel(_packet(fresh.support))

    def setsockopt(*_args):
        raise OSError(errno.EPERM, "passcred refused")

    channel.setsockopt = setsockopt

    with pytest.raises(host_bootstrap.PackHostBootstrapError,
                       match="no kernel peer credentials"):
        _read(channel, fresh)


def test_supervised_retirement_refusal_names_the_recovery_path(tmp_path, monkeypatch):
    """The refusal says how to recover a dead supervised registration."""
    state = {"pid": 4321, "process_birth_id": SCOPED_BIRTH, "support_root": str(tmp_path),
             "runtime_instance_id": INSTANCE, "runtime_service_launch_id": ATTEMPT}
    state_path = tmp_path / "generic-host.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    (tmp_path / "generic-host.ready.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    monkeypatch.setattr(host_bootstrap, "_stop_group", lambda *_args, **_kwargs: False)

    with pytest.raises(host_bootstrap.PackHostBootstrapError) as caught:
        host_bootstrap._retire_host_locked(state, tmp_path, foreground=True)

    message = str(caught.value)
    assert "restart the Runtime pack-host service" in message
    assert "remove generic-host.json" in message
    assert state_path.exists()
