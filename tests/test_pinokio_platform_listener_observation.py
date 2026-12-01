"""Linux listener ownership must survive unrelated FD churn, never missing evidence."""

import os
import select
import socket
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from scripts import pinokio_platform_adapter as adapter

pytestmark = pytest.mark.linux_native


@contextmanager
def _owned_sockets(*, listening=True):
    """A disposable child owns real sockets and closes selected FDs on command."""
    with socket.socket() as listener, socket.socket() as transient:
        listener.bind(("127.0.0.1", 0))
        if listening:
            listener.listen()
        port = listener.getsockname()[1]
        listener_fd, transient_fd = listener.fileno(), transient.fileno()
        child = subprocess.Popen(
            [sys.executable, "-u", "-c",
             "import os, sys\nprint('ready')\nfor line in sys.stdin:\n os.close(int(line))\n print('closed')"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            pass_fds=(listener_fd, transient_fd),
        )
        try:
            listener.close()
            transient.close()
            assert select.select([child.stdout], [], [], 5)[0], "child did not become ready"
            assert child.stdout.readline().strip() == "ready"
            yield child, port, listener_fd, transient_fd
        finally:
            if child.poll() is None:
                child.kill()
            child.communicate(timeout=5)


def _close_child_fd(child, fd):
    child.stdin.write(f"{fd}\n")
    child.stdin.flush()
    assert select.select([child.stdout], [], [], 5)[0], "child did not acknowledge FD close"
    assert child.stdout.readline().strip() == "closed"


def _close_during_readlink(monkeypatch, child, fd):
    target = Path(f"/proc/{child.pid}/fd/{fd}")
    readlink = os.readlink
    disappeared = []

    def observe(path, *args, **kwargs):
        if Path(path) == target and not disappeared:
            _close_child_fd(child, fd)
            try:
                return readlink(path, *args, **kwargs)
            except FileNotFoundError:
                disappeared.append(path)
                raise
        return readlink(path, *args, **kwargs)

    monkeypatch.setattr(adapter.os, "readlink", observe)
    return disappeared


def test_unrelated_fd_disappearance_preserves_live_listener_proof(monkeypatch):
    with _owned_sockets() as (child, port, listener_fd, transient_fd):
        assert adapter._linux_listener_owned_by(child.pid, port) is True
        listener_path = Path(f"/proc/{child.pid}/fd/{listener_fd}")
        inode = os.readlink(listener_path)
        disappeared = _close_during_readlink(monkeypatch, child, transient_fd)
        owned = adapter._linux_listener_owned_by(child.pid, port)
        assert disappeared
        assert os.readlink(listener_path) == inode
        assert child.poll() is None
        assert owned is True


def test_unrelated_fd_disappearance_cannot_prove_foreign_listener(monkeypatch):
    with _owned_sockets() as (owner, port, _, _), _owned_sockets() as (
        other, other_port, _, transient_fd
    ):
        assert adapter._linux_listener_owned_by(owner.pid, port) is True
        assert adapter._linux_listener_owned_by(other.pid, other_port) is True
        disappeared = _close_during_readlink(monkeypatch, other, transient_fd)
        assert adapter._linux_listener_owned_by(other.pid, port) is False
        assert disappeared
        assert adapter._linux_listener_owned_by(owner.pid, port) is True
        assert adapter._linux_listener_owned_by(other.pid, other_port) is True


def test_disappearing_listener_is_not_owned(monkeypatch):
    with _owned_sockets() as (child, port, listener_fd, _):
        assert adapter._linux_listener_owned_by(child.pid, port) is True
        disappeared = _close_during_readlink(monkeypatch, child, listener_fd)
        assert adapter._linux_listener_owned_by(child.pid, port) is False
        assert disappeared


def test_listener_closed_after_table_observation_is_not_owned(monkeypatch):
    with _owned_sockets() as (child, port, listener_fd, _):
        assert adapter._linux_listener_owned_by(child.pid, port) is True
        read_text = Path.read_text
        closed = []

        def observe(path, *args, **kwargs):
            raw = read_text(path, *args, **kwargs)
            if path == Path("/proc/net/tcp6"):
                _close_child_fd(child, listener_fd)
                closed.append(True)
            return raw

        monkeypatch.setattr(adapter.Path, "read_text", observe)
        assert adapter._linux_listener_owned_by(child.pid, port) is False
        assert closed


def test_bound_but_not_listening_socket_is_not_owned():
    with _owned_sockets(listening=False) as (child, port, _, _):
        assert adapter._linux_listener_owned_by(child.pid, port) is False


@pytest.mark.parametrize("error", [FileNotFoundError, PermissionError])
def test_failed_table_observation_refuses(monkeypatch, error):
    with _owned_sockets() as (child, port, _, _):
        assert adapter._linux_listener_owned_by(child.pid, port) is True
        read_text = Path.read_text
        failed = []

        def observe(path, *args, **kwargs):
            if path == Path("/proc/net/tcp6"):
                failed.append(True)
                raise error("table unavailable")
            return read_text(path, *args, **kwargs)

        monkeypatch.setattr(adapter.Path, "read_text", observe)
        if error is FileNotFoundError:
            assert adapter._linux_listener_owned_by(child.pid, port) is False
        else:
            with pytest.raises(adapter.AdapterError, match="cannot observe Linux listener ownership"):
                adapter._linux_listener_owned_by(child.pid, port)
        assert failed


def test_missing_process_fd_directory_refuses(monkeypatch):
    iterdir = Path.iterdir
    target = Path(f"/proc/{os.getpid()}/fd")

    def observe(path):
        if path == target:
            raise FileNotFoundError("process disappeared")
        return iterdir(path)

    monkeypatch.setattr(adapter.Path, "iterdir", observe)
    assert adapter._linux_listener_owned_by(os.getpid(), 1) is False


def test_unreadable_fd_refuses_even_with_real_listener(monkeypatch):
    with _owned_sockets() as (child, port, _, transient_fd):
        assert adapter._linux_listener_owned_by(child.pid, port) is True
        readlink = os.readlink
        target = Path(f"/proc/{child.pid}/fd/{transient_fd}")

        def observe(path, *args, **kwargs):
            if Path(path) == target:
                raise PermissionError("FD unavailable")
            return readlink(path, *args, **kwargs)

        monkeypatch.setattr(adapter.os, "readlink", observe)
        with pytest.raises(adapter.AdapterError, match="cannot observe Linux listener ownership"):
            adapter._linux_listener_owned_by(child.pid, port)
