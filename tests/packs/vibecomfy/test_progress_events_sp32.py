"""ComfyUI's progress and preview events reach the caller as the job runs.

The attempt subscribes to the engine's event stream before it submits, so every
event the engine pushes — each ``progress`` step and each latent preview — is
read while the job runs. ``write_event`` publishes them into the progress file
the caller names (``ASTRID_PROGRESS_PATH``), which is the same channel the host
forwards to the Runtime task the command line, the SDK and the App follow. The
clock in these tests fails on any sleep, and the socket records the progress the
caller could already read before each frame, so a step that only appeared after
a poll cannot pass them.
"""

from __future__ import annotations

import asyncio
import json
import queue
import struct
import time
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from astrid.core.generation.backends.comfy_target import (
    ComfyTarget,
    ComfyTargetClient,
    decode_frame,
)
from astrid.core.generation.backends.vibecomfy_local_server import TargetRuntimeClient
from astrid.core.generation.progress import PROGRESS_PATH_ENV, PREVIEW_STEM, write_event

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
    """Fail on any sleep or poll in the code under test."""

    def boom(*_args, **_kwargs):
        raise AssertionError("engine events must not be polled for")

    monkeypatch.setattr(time, "sleep", boom)
    monkeypatch.setattr(asyncio, "sleep", boom)
    return boom


@pytest.fixture
def progress_path(tmp_path, monkeypatch):
    path = tmp_path / ".astrid-progress.json"
    monkeypatch.setenv(PROGRESS_PATH_ENV, str(path))
    return path


def _preview_frame(image: bytes, image_type: int = 2, metadata: dict | None = None) -> bytes:
    """One binary frame exactly as ComfyUI's ``server.send_bytes`` builds it."""
    if metadata is None:
        return struct.pack(">I", 1) + struct.pack(">I", image_type) + image
    blob = json.dumps(metadata).encode("utf-8")
    return struct.pack(">I", 4) + struct.pack(">I", len(blob)) + blob + image


def _read(path: Path) -> dict:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


class _PushedSocket:
    """The engine's socket, driven by the test rather than by a server.

    Every read is bounded by the caller's deadline and records what the caller
    could already read in its progress file: the frames the engine pushed are
    what moved the job forward, never a poll.
    """

    def __init__(self, url: str, progress_path: Path) -> None:
        self.url = url
        self.progress_path = progress_path
        self.reads: list[float] = []
        self.seen: list[dict] = []
        self.frames: queue.Queue[object] = queue.Queue()
        self.closed = False

    def push(self, frame: object) -> None:
        self.frames.put(frame)

    def recv(self, *, timeout: float | None = None):
        assert timeout is not None, "an event read must be bounded by the deadline"
        assert timeout > 0, "an event read must be given a live deadline"
        self.reads.append(timeout)
        self.seen.append(_read(self.progress_path))
        try:
            frame = self.frames.get_nowait()
        except queue.Empty:  # pragma: no cover - the tests push every frame they read
            raise AssertionError("the client read past the frames this test pushed") from None
        return frame if isinstance(frame, bytes) else json.dumps(frame)

    def close(self) -> None:
        self.closed = True


class _FakeEngine:
    """The engine's HTTP surface; every accepted prompt is this attempt's."""

    def __init__(self) -> None:
        self.history_reads = 0

    def open(self, request, *, timeout):
        path = urlsplit(request.full_url).path
        if path == "/prompt":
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


def _attempt(progress_path: Path, sockets: list[_PushedSocket]) -> tuple[TargetRuntimeClient, _FakeEngine]:
    """The attempt ``local_server`` builds: one subscription, one observer."""
    engine = _FakeEngine()

    def transport(url: str, *, timeout: float):
        socket = _PushedSocket(url, progress_path)
        sockets.append(socket)
        return socket

    client = ComfyTargetClient(ComfyTarget(ORIGIN, "attached"), opener=engine.open, event_transport=transport)
    return TargetRuntimeClient(client, on_event=write_event), engine


def _steps(count: int) -> list[dict]:
    return [
        {"type": "progress", "data": {"value": step, "max": count, "node": "7", "prompt_id": PROMPT_ID}}
        for step in range(1, count + 1)
    ]


def test_each_step_reaches_the_callers_progress_file_as_the_engine_pushes_it(no_sleep, progress_path):
    sockets: list[_PushedSocket] = []
    runtime, engine = _attempt(progress_path, sockets)

    async def drive():
        await runtime._post_prompt({"1": {"class_type": "Example", "inputs": {}}})
        socket = sockets[0]
        assert _read(progress_path) == {}
        for step in _steps(4):
            socket.push(step)
        socket.push(_preview_frame(
            b"\x89PNG\r\n\x1a\nthumb",
            metadata={"prompt_id": PROMPT_ID, "image_type": "image/png"},
        ))
        socket.push({"type": "execution_success", "data": {"prompt_id": PROMPT_ID, "timestamp": 2}})
        await runtime.await_prompt_completion(PROMPT_ID, deadline=time.monotonic() + 30)
        return socket

    socket = asyncio.run(drive())

    # Every step the engine pushed was already readable by the caller before the
    # next frame was read — a poll would have shown only the last one.
    observed = socket.seen[1:6]
    assert [(row.get("current"), row.get("total")) for row in observed[:4]] == [(1, 4), (2, 4), (3, 4), (4, 4)]
    assert [row.get("percent") for row in observed[:4]] == [25.0, 50.0, 75.0, 100.0]
    assert all(row.get("phase") == "run" for row in observed)
    # The preview the engine was showing is readable too, then the prompt ends.
    assert observed[4]["preview"] == str(progress_path.with_name(PREVIEW_STEM + ".png"))
    assert Path(observed[4]["preview"]).read_bytes() == b"\x89PNG\r\n\x1a\nthumb"

    assert all(timeout > 0 for timeout in socket.reads)  # every read was bounded and live
    assert len(socket.reads) == 6 and socket.closed
    assert engine.history_reads == 0  # nothing was polled for


def test_the_caller_reads_the_last_step_and_the_preview_from_one_file(no_sleep, progress_path):
    sockets: list[_PushedSocket] = []
    runtime, _engine = _attempt(progress_path, sockets)

    async def drive():
        await runtime._post_prompt({"1": {"class_type": "Example", "inputs": {}}})
        socket = sockets[0]
        for event in ({"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 1}}}},
                      {"type": "executing", "data": {"node": "7", "prompt_id": PROMPT_ID}},
                      *_steps(3),
                      _preview_frame(b"jpeg-bytes", image_type=1),
                      {"type": "execution_success", "data": {"prompt_id": PROMPT_ID}}):
            socket.push(event)
        await runtime.await_prompt_completion(PROMPT_ID, deadline=time.monotonic() + 30)

    asyncio.run(drive())

    payload = _read(progress_path)
    assert payload["phase"] == "run" and payload["current"] == 3 and payload["total"] == 3
    assert payload["percent"] == 100.0
    assert Path(payload["preview"]).read_bytes() == b"jpeg-bytes"
    assert Path(payload["preview"]).suffix == ".jpg"  # the format the frame declared


def test_a_client_without_an_observer_still_ends_on_the_pushed_event(no_sleep, progress_path):
    """The subscription, not the observer, is what completes the attempt."""
    sockets: list[_PushedSocket] = []
    engine = _FakeEngine()

    def transport(url: str, *, timeout: float):
        socket = _PushedSocket(url, progress_path)
        sockets.append(socket)
        return socket

    client = ComfyTargetClient(ComfyTarget(ORIGIN, "attached"), opener=engine.open, event_transport=transport)
    runtime = TargetRuntimeClient(client)

    async def drive():
        await runtime._post_prompt({"1": {"class_type": "Example", "inputs": {}}})
        sockets[0].push({"type": "progress", "data": {"value": 1, "max": 2, "prompt_id": PROMPT_ID}})
        sockets[0].push({"type": "execution_success", "data": {"prompt_id": PROMPT_ID}})
        await runtime.await_prompt_completion(PROMPT_ID, deadline=time.monotonic() + 30)

    asyncio.run(drive())

    assert _read(progress_path) == {}
    assert sockets[0].closed


def test_a_preview_frame_is_an_event_not_a_malformed_frame():
    event = decode_frame(_preview_frame(b"png-bytes", metadata={"prompt_id": PROMPT_ID, "image_type": "image/png"}))

    assert event == {"type": "preview", "data": {"prompt_id": PROMPT_ID, "image_type": "image/png",
                                                 "image": b"png-bytes"}}
    with pytest.raises(ValueError, match="unsupported Comfy binary event type"):
        decode_frame(struct.pack(">I", 9) + b"payload")
    with pytest.raises(ValueError, match="truncated"):
        decode_frame(b"\x00")


def test_progress_and_preview_share_one_file_without_erasing_each_other(progress_path):
    assert write_event({"type": "progress", "data": {"value": 2, "max": 8}}) is True
    assert write_event({"type": "preview", "data": {"image": b"bytes", "image_type": "image/png"}}) is True
    assert write_event({"type": "status", "data": {"status": {"exec_info": {"queue_remaining": 0}}}}) is False

    payload = _read(progress_path)
    assert payload["current"] == 2 and payload["total"] == 8 and payload["percent"] == 25.0
    assert Path(payload["preview"]).read_bytes() == b"bytes"
    # A step still advances after a preview: neither event erases the other.
    assert write_event({"type": "progress", "data": {"value": 4, "max": 8}}) is True
    payload = _read(progress_path)
    assert payload["percent"] == 50.0 and Path(payload["preview"]).read_bytes() == b"bytes"
