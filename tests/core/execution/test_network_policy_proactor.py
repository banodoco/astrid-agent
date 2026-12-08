"""asyncio's Proactor connects must obey the TCP allowlist (banodoco/astrid-dev#682).

On Windows, ``ProactorEventLoop`` connects through ``IocpProactor.connect`` and
so skipped the ``socket.socket.connect`` patch.  The guard now checks that path
too.  The fake-proactor test exercises the new code on every platform; the
event-loop test uses a real loop (Proactor on Windows, selector elsewhere).
"""
import asyncio
import socket

import pytest

from astrid.core.execution import network_policy


@pytest.fixture
def recording(monkeypatch):
    events = []
    monkeypatch.setattr(network_policy, "_record", lambda kind, **fields: events.append((kind, fields)))
    monkeypatch.setattr(network_policy, "_protocol_allowed", lambda kind: True)
    return events


class FakeProactor:
    def __init__(self):
        self.calls = []

    def connect(self, conn, address):
        self.calls.append(address)
        return "connected"


def test_proactor_connect_refuses_a_non_allowed_loopback_port_before_connecting(recording, monkeypatch):
    allowed = ("127.0.0.1", 49001)
    monkeypatch.setattr(network_policy, "_allowed_destination", lambda host, port: (host, port) == allowed)
    originals = {}
    network_policy._patch_proactor(originals, FakeProactor)
    try:
        proactor = FakeProactor()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            with pytest.raises(network_policy.NetworkPolicyError):
                proactor.connect(sock, ("127.0.0.1", 49002))
            assert proactor.calls == []
            assert recording[-1] == ("tcp", {"host": "127.0.0.1", "port": 49002, "allowed": False})

            assert FakeProactor.connect is not originals[(FakeProactor, "connect")]
            assert proactor.connect(sock, allowed) == "connected"
            assert proactor.calls == [allowed]
            assert recording[-1][1]["allowed"] is True
    finally:
        for (owner, name), value in originals.items():
            setattr(owner, name, value)


def test_asyncio_connection_to_a_non_allowed_loopback_port_is_refused(recording, monkeypatch):
    monkeypatch.setattr(network_policy, "_allowed_destination", lambda host, port: False)
    listener = socket.create_server(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    # Create the loop before patching: the guard replaces socket.socketpair.
    loop = asyncio.new_event_loop()
    originals = {}
    try:
        network_policy._patch_socket(originals)
        network_policy._patch_proactor(originals)
        with pytest.raises(network_policy.NetworkPolicyError):
            loop.run_until_complete(loop.create_connection(asyncio.Protocol, "127.0.0.1", port))
        assert ("tcp", {"host": "127.0.0.1", "port": port, "allowed": False}) in [
            (kind, {key: fields[key] for key in ("host", "port", "allowed")}) for kind, fields in recording
        ]
    finally:
        for (owner, name), value in originals.items():
            setattr(owner, name, value)
        loop.close()
        listener.close()
