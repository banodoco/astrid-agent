"""Plan 55 LS-9: a cancel names one job, by identity, and never another's work.

Astrid cancels a queued prompt by removing exactly that id, and a running prompt
only through ComfyUI's own per-job route, whose handler interrupts that job under
the queue's own lock. An engine whose version has no such route is refused rather
than interrupted globally, because the global interrupt stops whatever is
executing — which can be work Astrid never submitted. Every case here runs the
real client against a private loopback stand-in, attached and managed.
"""
from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from astrid.core.generation.backends.comfy_target import (
    ComfyCancellationRefused,
    ComfyTarget,
    ComfyTargetClient,
)

#: One stand-in engine's queue and the calls it received, guarded by one lock.
KINDS = ["attached", "managed"]


class ComfyStandIn:
    """A private ComfyUI: a queue of prompt ids and the per-job cancel route.

    ``job_cancel_route`` is what a ComfyUI version either has (the pinned one) or
    does not (an older person's server, which then answers 404).
    """

    def __init__(self, *, job_cancel_route: bool = True) -> None:
        self.running: list[str] = []
        self.pending: list[str] = []
        self.calls: list[tuple[str, str, object]] = []
        self.job_cancel_route = job_cancel_route
        self.lock = threading.Lock()
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args) -> None:
                pass

            def _reply(self, payload: object, status: int = 200) -> None:
                raw = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                with fixture.lock:
                    fixture.calls.append(("GET", self.path, None))
                    if self.path != "/queue":
                        self._reply({}, status=404)
                        return
                    self._reply({
                        "queue_running": [[index, prompt] for index, prompt in enumerate(fixture.running)],
                        "queue_pending": [[index, prompt] for index, prompt in enumerate(fixture.pending)],
                    })

            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                payload = json.loads(body) if body else None
                with fixture.lock:
                    fixture.calls.append(("POST", self.path, payload))
                    if self.path == "/queue":
                        removed = set(payload.get("delete", ()) if isinstance(payload, dict) else ())
                        fixture.pending = [prompt for prompt in fixture.pending if prompt not in removed]
                        self._reply({})
                        return
                    if self.path.startswith("/api/jobs/"):
                        if not fixture.job_cancel_route:
                            self._reply({}, status=404)
                            return
                        prompt = self.path.split("/")[3]
                        fixture.running = [value for value in fixture.running if value != prompt]
                        fixture.pending = [value for value in fixture.pending if value != prompt]
                        self._reply({})
                        return
                    self._reply({}, status=404)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def client(self, kind: str, *prompt_ids: str) -> ComfyTargetClient:
        client = ComfyTargetClient(ComfyTarget(self.url, kind))
        for prompt_id in prompt_ids:
            client.witness_prompt(prompt_id)
        return client

    def posts(self, path: str) -> list[object]:
        return [payload for method, called, payload in self.calls if (method, called) == ("POST", path)]

    def global_control(self) -> list[tuple[str, object]]:
        """Every call that could stop work Astrid did not name."""
        return [(path, payload) for _method, path, payload in self.calls
                if path == "/interrupt" or path == "/api/free"
                or (path == "/queue" and isinstance(payload, dict) and "clear" in payload)]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)
        assert not self.thread.is_alive()


@pytest.fixture
def stand_in():
    comfy = ComfyStandIn()
    try:
        yield comfy
    finally:
        comfy.close()


@pytest.fixture
def old_stand_in():
    comfy = ComfyStandIn(job_cancel_route=False)
    try:
        yield comfy
    finally:
        comfy.close()


@pytest.mark.parametrize("kind", KINDS)
def test_a_queued_job_is_cancelled_by_its_own_identity(kind, stand_in):
    stand_in.running = ["someone-elses"]
    stand_in.pending = ["ours", "other"]

    stand_in.client(kind, "ours").cancel_prompt("ours")

    assert stand_in.posts("/queue") == [{"delete": ["ours"]}]
    assert stand_in.pending == ["other"], "only this job's id may leave the queue"
    assert stand_in.running == ["someone-elses"]
    assert not stand_in.posts("/api/jobs/ours/cancel"), "a queued job needs no interrupt at all"
    assert stand_in.global_control() == []


@pytest.mark.parametrize("kind", KINDS)
def test_a_running_job_is_cancelled_through_the_engines_own_per_job_route(kind, stand_in):
    stand_in.running = ["ours", "other"]

    stand_in.client(kind, "ours").cancel_prompt("ours")

    assert stand_in.posts("/api/jobs/ours/cancel") == [{}]
    assert stand_in.running == ["other"], "only the named job is interrupted"
    assert stand_in.pending == []
    assert stand_in.global_control() == []


@pytest.mark.parametrize("kind", KINDS)
def test_a_running_job_without_a_per_job_route_is_refused_not_interrupted(kind, old_stand_in):
    old_stand_in.running = ["ours"]

    with pytest.raises(ComfyCancellationRefused) as refused:
        old_stand_in.client(kind, "ours").cancel_prompt("ours")

    assert refused.value.code == "running_cancellation_unsupported"
    assert refused.value.prompt_id == "ours"
    assert isinstance(refused.value, ValueError)
    assert old_stand_in.running == ["ours"], "the job is left running rather than stopped globally"
    assert old_stand_in.global_control() == []


@pytest.mark.parametrize("kind", KINDS)
def test_a_cancel_never_stops_a_prompt_astrid_did_not_submit(kind, stand_in):
    """An unowned id is refused before any request; another client's job is untouched."""
    stand_in.running = ["someone-elses"]
    stand_in.pending = ["someone-elses-pending"]
    client = stand_in.client(kind, "ours")

    with pytest.raises(ValueError, match="witnessed prompt acceptance"):
        client.cancel_prompt("someone-elses")

    assert stand_in.calls == [], "an unowned cancel writes nothing at all"
    # Ours is not in this engine's queue, so nothing of ours may be interrupted —
    # and the other client's running job is left exactly as it was.
    client.cancel_prompt("ours")
    assert stand_in.running == ["someone-elses"] and stand_in.pending == ["someone-elses-pending"]
    assert not stand_in.posts("/api/jobs/someone-elses/cancel")
    assert stand_in.global_control() == []


@pytest.mark.parametrize("kind", KINDS)
def test_two_clients_cancel_only_their_own_jobs(kind, stand_in):
    """RS1.2's two-job case: concurrent cancels each name one job and stop nothing else."""
    stand_in.running = ["one", "two"]
    first, second = stand_in.client(kind, "one"), stand_in.client(kind, "two")

    with pytest.raises(ValueError, match="witnessed prompt acceptance"):
        first.cancel_prompt("two")
    with pytest.raises(ValueError, match="witnessed prompt acceptance"):
        second.cancel_prompt("one")
    assert stand_in.global_control() == []

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda job: job[0].cancel_prompt(job[1]), [(first, "one"), (second, "two")]))

    assert stand_in.posts("/api/jobs/one/cancel") == [{}]
    assert stand_in.posts("/api/jobs/two/cancel") == [{}]
    assert stand_in.running == []
    assert stand_in.global_control() == []
