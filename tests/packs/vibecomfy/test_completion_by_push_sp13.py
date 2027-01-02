"""Completion by push: the engine's event stream, not a history poll.

The subscription is opened before the prompt is submitted, the events are
filtered by the accepted prompt id, and the terminal history entry is read
once. The clock in these tests fails on any sleep, poll or untimed event wait,
so only a completion that arrives on the subscription can pass them.
"""
from __future__ import annotations

import asyncio
import json
import queue
import time
from urllib.parse import urlsplit

import pytest

from astrid.core.generation.backends.comfy_target import (
    ComfyEventStream,
    ComfyTarget,
    ComfyTargetClient,
    event_stream_url,
)
from astrid.core.generation.backends.vibecomfy_local_server import TargetRuntimeClient

pytestmark = pytest.mark.integration  # pinned VibeComfy checkout

PROMPT_ID = "ours"
ORIGIN = "http://127.0.0.1:8188"
TERMINAL_ENTRY = {
    "prompt_id": PROMPT_ID,
    "outputs": {"2": {"images": [{"filename": "result.png", "subfolder": "", "type": "output"}]}},
    "status": {"status_str": "success", "completed": True, "messages": []},
}


@pytest.fixture
def no_sleep(monkeypatch):
    """Fail on any sleep, poll or untimed event wait in the code under test."""
    def boom(*_args, **_kwargs):
        raise AssertionError("completion by push must not sleep or poll")

    monkeypatch.setattr(time, "sleep", boom)
    monkeypatch.setattr(asyncio, "sleep", boom)
    return boom


class _PushedSocket:
    """The engine's socket, driven by the test rather than by a server.

    Every read must be bounded by the caller's deadline, and the client must
    never read past the events the test pushed: a completion that needed a poll
    or an untimed wait cannot pass these two assertions.
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self.reads: list[float] = []
        self.frames: queue.Queue[dict] = queue.Queue()
        self.closed = False
        self.raise_when_empty: Exception | None = None

    def push(self, event: dict) -> None:
        self.frames.put(event)

    def recv(self, *, timeout: float | None = None):
        assert timeout is not None, "an event read must be bounded by the deadline"
        assert timeout > 0, "an event read must be given a live deadline"
        self.reads.append(timeout)
        try:
            return json.dumps(self.frames.get_nowait())
        except queue.Empty:
            if self.raise_when_empty is not None:
                raise self.raise_when_empty from None
            raise AssertionError("the client read past the events this test pushed") from None

    def close(self) -> None:
        self.closed = True


class _FakeEngine:
    """The engine's HTTP surface, with the order of every call retained."""

    def __init__(self, log: list[tuple[str, str]]) -> None:
        self.log = log
        self.history_reads = 0
        # The exact body the attempt submitted to /prompt.
        self.prompt_body: dict | None = None

    def open(self, request, *, timeout):
        path = urlsplit(request.full_url).path
        self.log.append(("http", path))
        if path == "/prompt":
            self.prompt_body = json.loads(request.data)
            return _Response(json.dumps({"prompt_id": PROMPT_ID}).encode())
        if path.startswith("/history/"):
            self.history_reads += 1
            return _Response(json.dumps({PROMPT_ID: TERMINAL_ENTRY}).encode())
        raise AssertionError(f"unexpected engine request: {path}")


class _Response:
    def __init__(self, payload: bytes, status: int = 200) -> None:
        self.status = status
        self._payload = payload
        self._offset = 0

    def read(self, size: int = -1) -> bytes:
        end = len(self._payload) if size is None or size < 0 else self._offset + size
        block = self._payload[self._offset:end]
        self._offset += len(block)
        return block

    def __enter__(self):
        return self

    def __exit__(self, *_exc) -> bool:
        return False


def _attached_attempt(engine: _FakeEngine, sockets: list[_PushedSocket]) -> TargetRuntimeClient:
    def transport(url: str, *, timeout: float):
        engine.log.append(("socket", url))
        socket = _PushedSocket(url)
        sockets.append(socket)
        return socket

    client = ComfyTargetClient(
        ComfyTarget(ORIGIN, "attached"), opener=engine.open, event_transport=transport,
    )
    return TargetRuntimeClient(client)


def test_completion_by_push_subscribes_before_submit_and_reads_history_once(no_sleep):
    log: list[tuple[str, str]] = []
    engine = _FakeEngine(log)
    sockets: list[_PushedSocket] = []
    runtime = _attached_attempt(engine, sockets)
    prompt = {"1": {"class_type": "Example", "inputs": {}}}

    async def drive():
        acceptance = await runtime._post_prompt(prompt)
        assert acceptance["prompt_id"] == PROMPT_ID
        socket = sockets[0]
        # Events that are not this prompt's end: status chatter, another
        # prompt's node and terminal events, and this prompt's own progress.
        socket.push({"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 4}}}})
        socket.push({"type": "executing", "data": {"node": "1", "prompt_id": "someone-else"}})
        socket.push({"type": "execution_success", "data": {"prompt_id": "someone-else", "timestamp": 1}})
        socket.push({"type": "progress", "data": {"value": 1, "max": 4, "prompt_id": PROMPT_ID}})
        socket.push({"type": "execution_success", "data": {"prompt_id": PROMPT_ID, "timestamp": 2}})
        # Pushed after the end: a client that keeps reading is not completion-driven.
        socket.push({"type": "progress", "data": {"value": 4, "max": 4, "prompt_id": PROMPT_ID}})
        await runtime.await_prompt_completion(PROMPT_ID, deadline=time.monotonic() + 30)
        history = await runtime.history(PROMPT_ID)
        assert history == {PROMPT_ID: TERMINAL_ENTRY}
        return socket

    socket = asyncio.run(drive())

    assert socket.url == f"ws://127.0.0.1:8188/ws?clientId={runtime.events.client_id}"
    # The engine routes a prompt's events to the client id the POST names: the
    # submitted body must carry this attempt's own subscribed identity.
    assert engine.prompt_body == {"prompt": prompt, "client_id": runtime.events.client_id}
    assert log.index(("socket", socket.url)) < log.index(("http", "/prompt"))
    assert len(socket.reads) == 5  # stops on this prompt's terminal event
    assert socket.closed  # the subscription ends with the prompt it was opened for
    assert engine.history_reads == 1


def test_a_route_with_no_socket_submits_without_a_client_id_and_stays_on_the_poll(no_sleep):
    from vibecomfy.runtime.client import PushUnavailable

    log: list[tuple[str, str]] = []
    engine = _FakeEngine(log)
    prompt = {"1": {"class_type": "Example", "inputs": {}}}

    def refused_transport(url: str, *, timeout: float):
        raise OSError("no event socket on this route")

    client = ComfyTargetClient(
        ComfyTarget(ORIGIN, "attached"), opener=engine.open, event_transport=refused_transport,
    )
    runtime = TargetRuntimeClient(client)

    async def drive():
        await runtime._post_prompt(prompt)
        with pytest.raises(PushUnavailable):
            await runtime.await_prompt_completion(PROMPT_ID, deadline=time.monotonic() + 30)

    asyncio.run(drive())

    assert runtime.events is None
    # No subscription, so no identity to route events to: the body is the prompt alone.
    assert engine.prompt_body == {"prompt": prompt}
    assert engine.history_reads == 0


def test_history_wait_reads_the_pushed_event_and_the_final_history_once(no_sleep):
    from vibecomfy.runtime.session import SessionConfig, _wait_for_server_history

    log: list[tuple[str, str]] = []
    engine = _FakeEngine(log)
    sockets: list[_PushedSocket] = []
    runtime = _attached_attempt(engine, sockets)
    config = SessionConfig.from_dict({"prompt_timeout_sec": 30})

    async def drive():
        await runtime._post_prompt({"1": {"class_type": "Example", "inputs": {}}})
        socket = sockets[0]
        socket.push({"type": "executing", "data": {"node": "1", "prompt_id": PROMPT_ID}})
        socket.push({"type": "execution_success", "data": {"prompt_id": PROMPT_ID, "timestamp": 2}})
        return await _wait_for_server_history(ORIGIN, PROMPT_ID, config=config, client=runtime)

    history = asyncio.run(drive())

    assert history == {PROMPT_ID: TERMINAL_ENTRY}
    assert engine.history_reads == 1
    assert len(sockets[0].reads) == 2


def test_a_silent_engine_times_out_instead_of_waiting_without_a_deadline(no_sleep):
    from vibecomfy.runtime.session import SessionConfig, _wait_for_server_history

    log: list[tuple[str, str]] = []
    engine = _FakeEngine(log)
    sockets: list[_PushedSocket] = []
    runtime = _attached_attempt(engine, sockets)
    config = SessionConfig.from_dict({"prompt_timeout_sec": 30})

    async def drive():
        await runtime._post_prompt({"1": {"class_type": "Example", "inputs": {}}})
        # The engine answers no event for this prompt until the deadline.
        sockets[0].raise_when_empty = TimeoutError("Comfy event stream deadline exceeded")
        with pytest.raises(TimeoutError):
            await runtime.await_prompt_completion(PROMPT_ID, deadline=time.monotonic() + 0.25)
        with pytest.raises(TimeoutError, match="did not complete"):
            await _wait_for_server_history(ORIGIN, PROMPT_ID, config=config, client=runtime)

    asyncio.run(drive())

    assert engine.history_reads == 0


def test_history_wait_polls_only_when_the_client_has_no_subscription(monkeypatch):
    from vibecomfy.runtime.session import SessionConfig, _wait_for_server_history

    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)
    reads = {"count": 0}

    class _PollingClient:
        server_url = ORIGIN

        async def history(self, prompt_id: str):
            reads["count"] += 1
            if reads["count"] == 1:
                return {prompt_id: {"status": {"status_str": "running", "completed": False}}}
            return {prompt_id: TERMINAL_ENTRY}

    config = SessionConfig.from_dict({"prompt_timeout_sec": 30})
    history = asyncio.run(
        _wait_for_server_history(ORIGIN, PROMPT_ID, config=config, client=_PollingClient())
    )

    assert history == {PROMPT_ID: TERMINAL_ENTRY}
    assert reads["count"] == 2
    assert len(sleeps) == 1  # the documented fallback is the only path that waits


def test_the_socket_route_is_the_only_socket_and_never_a_json_operation(no_sleep):
    sockets: list[_PushedSocket] = []

    def transport(url: str, *, timeout: float):
        socket = _PushedSocket(url)
        sockets.append(socket)
        return socket

    client = ComfyTargetClient(ComfyTarget(ORIGIN, "attached"), event_transport=transport)

    stream = client.open_event_stream(client_id="attempt-1")

    assert stream.url == "ws://127.0.0.1:8188/ws?clientId=attempt-1"
    assert stream.subscribed and [socket.url for socket in sockets] == [stream.url]
    assert event_stream_url(ORIGIN, "attempt-1") == stream.url
    with pytest.raises(ValueError, match="unsupported Comfy socket operation"):
        event_stream_url(ORIGIN, "attempt-1", route="/queue")
    with pytest.raises(ValueError, match="unsafe"):
        event_stream_url(ORIGIN, "attempt/1")
    with pytest.raises(ValueError, match="unsupported Comfy HTTP operation"):
        client.request_json("/ws")
    assert ComfyEventStream(stream.url, client_id="attempt-1").subscribed is False
