"""The same HTTP client, with target-specific checked output custody.

Reuse the real local TLS agent/proxy fixture: pod transfers exercise the
existing attested EngineEndpointTransport, not a mock /view replacement.
"""
from __future__ import annotations

import hashlib
import json
import urllib.error
from types import SimpleNamespace
import pytest
from aiohttp import web

from astrid.core.generation.backends.comfy_target import ComfyTarget, ComfyTargetClient
from astrid.core.generation.backends import comfy_target
from astrid.core.generation.engine_transport import EngineEndpointTransport
from astrid.core.generation.engine_contracts import TransportError
from tests.core.generation.test_engine_endpoint_transport import (
    assert_only_claimed_egress, endpoint, local_tls, network,  # noqa: F401
)


PROMPT = {"prompt": {"1": {"class_type": "Example", "inputs": {}}}}
DESCRIPTOR = {"filename": "result.png", "subfolder": "renders", "type": "output"}


def test_schema_refresh_reuses_only_successful_stats_for_this_client_and_capture(monkeypatch):
    from astrid.core.generation.engine_readiness import ComfyProvenance

    calls = []
    def request(self, path, **kwargs):
        calls.append((self.target.url, path))
        if path == '/system_stats':
            if sum(call[1] == path for call in calls) == 1:
                raise OSError('temporary failure')
            return {'system': {'comfyui_version': self.target.url}}
        return {}
    monkeypatch.setattr(ComfyTargetClient, 'request_json', request)
    first = ComfyTargetClient(ComfyTarget('http://127.0.0.1:8188', 'attached'))
    second = ComfyTargetClient(ComfyTarget('http://127.0.0.1:8189', 'attached'))
    provenance = ComfyProvenance()
    with provenance.capture():
        first.object_info()  # Failed stats stay retryable.
        first.object_info()
        first.object_info()  # Schema refresh does not repeat successful stats.
        second.object_info()
    assert [path for _, path in calls].count('/object_info') == 4
    assert [path for _, path in calls].count('/system_stats') == 3
    assert provenance.observed['engine'] == second.target.url
    with provenance.capture():
        first.object_info()  # Returning to another target needs fresh evidence.
    assert provenance.observed['engine'] == first.target.url
    with ComfyProvenance().capture():
        first.object_info()
    assert [path for _, path in calls].count('/system_stats') == 5


@pytest.fixture
def engine_configuration(tmp_path):
    root = tmp_path / "pod-input" / "astrid" / "task-1"
    root.mkdir(parents=True)
    return {"input_files": [str(root / "source.png")],
            "output_roots": [str(tmp_path / "pod-output")]}


@pytest.fixture
def observation_configuration():
    return None


@pytest.fixture
def comfy(network):
    state = {"prompts": [], "mode": "success", "upload": None, "controls": [], "running": "unrelated"}

    async def handler(request):
        if request.path == "/upload/image":
            state["upload"] = await request.read()
            return web.json_response({"name": "source.png", "subfolder": "astrid/task-1", "type": "input"})
        if request.path == "/prompt":
            state["prompts"].append(await request.json())
            if state["mode"] == "lost-reply":
                request.transport.close()
                return web.Response()
            if state["mode"] == "bad-acceptance":
                return web.json_response({"number": 1})
            return web.json_response({"prompt_id": "ours"})
        if request.path.startswith("/history/"):
            return web.json_response({"ours": {"outputs": {"1": {"images": [DESCRIPTOR]}}}})
        if request.path == "/queue":
            if request.method == "POST":
                state["controls"].append((request.path, await request.json()))
                return web.json_response({})
            return web.json_response({"queue_running": [[0, state["running"]]], "queue_pending": []})
        if comfy_target.JOB_CANCEL_ROUTE.fullmatch(request.path) is not None:
            # This engine is the pinned ComfyUI: it has the targeted per-job
            # cancellation, whose handler interrupts only the named job.
            state["controls"].append((request.path, await request.json()))
            return web.json_response({})
        return None

    network["handler"] = handler
    return state


def attached(network):
    # No output-directory fact or shared filesystem accessor is supplied.
    return ComfyTargetClient(ComfyTarget(f"http://127.0.0.1:{network['port']}", "attached"))


def pod_client(transport, tmp_path):
    return ComfyTargetClient(ComfyTarget(transport.endpoint.url, "pod", {
        "input_directory": str(tmp_path / "pod-input"),
        "output_directory": str(tmp_path / "pod-output"),
    }), endpoint_transport=transport)


def exercise(client, source, destination, expected):
    reference = client.upload_media(source, task_id="task-1", expected_sha256=hashlib.sha256(source.read_bytes()).hexdigest())
    assert reference == "astrid/task-1/source.png"
    acceptance = client.submit_prompt(PROMPT)
    assert acceptance["prompt_id"] == "ours"
    history = client.history(acceptance["prompt_id"])
    descriptor = history["ours"]["outputs"]["1"]["images"][0]
    client.download_output(descriptor, destination)
    assert destination.read_bytes() == expected
    client.cancel_prompt("ours")


@pytest.mark.parametrize("kind", ["attached", "pod"])
def test_same_client_upload_prompt_history_and_custody(kind, comfy, endpoint, local_tls, network, tmp_path):
    source = tmp_path / "source.png"
    source.write_bytes(b"synthetic image input")
    destination = tmp_path / "custody.png"
    if kind == "attached":
        client = attached(network)
        assert "output_directory" not in client.target.facts
        exercise(client, source, destination, network["image"])
        assert source.read_bytes() in comfy["upload"]
        assert any(path.startswith("/view?") for _, path, _ in network["upstream"])
    else:
        output = tmp_path / "pod-output" / "renders" / "result.png"
        output.parent.mkdir(parents=True)
        output.write_bytes(network["image"])
        with EngineEndpointTransport(endpoint, pod_id="pod123", agent_port=8000) as transport:
            client = pod_client(transport, tmp_path)
            exercise(client, source, destination, network["image"])
        assert (tmp_path / "pod-input" / "astrid" / "task-1" / "source.png").read_bytes() == source.read_bytes()
        paths = [path for _, path, _ in network["exchanges"]]
        assert "/uploads" in paths and paths.count("/download-chunk") >= 2
        assert not any("/view" in path or "/upload/image" in path for path in paths)
        assert_only_claimed_egress(network)
    assert comfy["prompts"] == [PROMPT]
    posts = [(path, headers) for method, path, headers in network["upstream"] if method == "POST"]
    assert all(path in {"/upload/image", "/prompt", "/queue"} for path, _ in posts)
    assert comfy["controls"] == [("/queue", {"delete": ["ours"]})]
    assert not list(tmp_path.glob(".checkout-download-*"))


@pytest.mark.parametrize("path,payload", [
    ("/api/free", {}), ("/interrupt", {}), ("/queue", {"clear": True}),
    ("/queue", {"delete": ["unrelated"]}),
    ("/prompt/../api/free", {}), ("//example.test/prompt", {}),
])
def test_attached_client_denies_server_lifecycle_and_unscoped_controls(path, payload, comfy, network):
    client = attached(network)
    with pytest.raises(ValueError):
        client.request_json(path, payload)
    with pytest.raises(ValueError):
        client.cancel_prompt("unrelated")
    assert network["upstream"] == []


def test_attached_running_cancel_is_refused_when_the_engine_has_no_per_job_route(comfy, network, monkeypatch):
    """An older ComfyUI has no targeted cancel: refuse, never interrupt globally."""
    client = attached(network)
    client.submit_prompt(PROMPT)
    comfy["running"] = "ours"
    original = client._json_response

    def missing_route(path, payload=None, **kwargs):
        if comfy_target.JOB_CANCEL_ROUTE.fullmatch(path) is not None:
            return 404, b""
        return original(path, payload, **kwargs)

    monkeypatch.setattr(client, "_json_response", missing_route)
    with pytest.raises(comfy_target.ComfyCancellationRefused) as refused:
        client.cancel_prompt("ours")
    assert refused.value.code == "running_cancellation_unsupported"
    assert refused.value.prompt_id == "ours"
    assert comfy["controls"] == [("/queue", {"delete": ["ours"]})]
    assert not any(path == "/interrupt" for _, path, _ in network["upstream"])


@pytest.mark.parametrize("kind", ["attached", "pod"])
@pytest.mark.parametrize("mode", ["lost-reply", "bad-acceptance"])
def test_uncertain_prompt_acceptance_is_not_replayed(kind, mode, comfy, endpoint, local_tls, network, tmp_path):
    comfy["mode"] = mode
    with EngineEndpointTransport(endpoint, pod_id="pod123", agent_port=8000) as transport:
        client = attached(network) if kind == "attached" else pod_client(transport, tmp_path)
        with pytest.raises(TransportError) as error:
            client.submit_prompt(PROMPT)
        assert getattr(error.value, "acceptance_known", None) is False
        with pytest.raises(TransportError):
            client.submit_prompt(PROMPT)
        with pytest.raises(ValueError):
            client.cancel_prompt("guessed-prompt")
    assert comfy["prompts"] == [PROMPT]
    assert not any(path == "/interrupt" for _, path, _ in network["upstream"])


def test_attached_running_cancel_uses_the_engines_own_per_job_route(comfy, network):
    client = attached(network)
    client.submit_prompt(PROMPT)
    comfy["running"] = "ours"
    client.cancel_prompt("ours")
    assert comfy["controls"] == [
        ("/queue", {"delete": ["ours"]}), ("/api/jobs/ours/cancel", {}),
    ]
    assert not any(path == "/interrupt" for _, path, _ in network["upstream"])


@pytest.mark.parametrize("queue", [{}, {"queue_running": {}}, {"queue_running": [[0, None]]}])
def test_invalid_queue_cannot_silently_skip_scoped_interrupt(queue, comfy, network, monkeypatch):
    client = attached(network)
    client.submit_prompt(PROMPT)
    original = client.request_json
    monkeypatch.setattr(client, "request_json", lambda path, payload=None, **kw:
                        queue if path == "/queue" and payload is None else original(path, payload, **kw))
    with pytest.raises(ValueError, match="running prompt identities"):
        client.cancel_prompt("ours")
    assert comfy["controls"] == [("/queue", {"delete": ["ours"]})]


def test_local_request_compatibility_uses_guarded_prompt_submission(comfy, network):
    from astrid.core.generation.backends.vibecomfy_local_server import _request

    url = f"http://127.0.0.1:{network['port']}"
    assert _request(url, "/prompt", PROMPT)["prompt_id"] == "ours"
    assert _request(url, "/history/ours")["ours"]["outputs"]
    assert comfy["prompts"] == [PROMPT]
    assert comfy["controls"] == []


def test_json_response_limit_is_enforced(comfy, network):
    with pytest.raises(ValueError, match="too large"):
        attached(network).request_json("/queue", response_limit=8)


def test_json_timeout_cannot_exceed_the_relay_deadline(comfy, network):
    client = attached(network)
    client._opener = lambda *_args, **_kwargs: pytest.fail("over-deadline request reached upstream")
    with pytest.raises(ValueError, match="at most 15 seconds"):
        client.request_json("/queue", timeout=comfy_target.HTTP_TRANSFER_SECONDS + 0.1)
    assert network["upstream"] == []


def test_multipart_upload_overhead_must_fit_agent_request_limit(tmp_path, network, monkeypatch):
    source = tmp_path / "source.png"
    source.write_bytes(b"image")
    monkeypatch.setattr(comfy_target, "MAX_ENGINE_BODY_BYTES", 128)
    client = attached(network)
    client._opener = lambda *_args, **_kwargs: pytest.fail("oversized multipart reached upstream")
    with pytest.raises(ValueError, match="multipart media upload exceeds"):
        client.upload_media(source, task_id="x" * 200)
    assert network["upstream"] == []


def test_upload_and_output_use_the_shared_relay_deadline(tmp_path, network):
    import io

    source = tmp_path / "source.png"
    source.write_bytes(b"image")
    output = tmp_path / "result.png"
    client = attached(network)
    timeouts = []
    requests = []

    content_name = hashlib.sha256(source.read_bytes()).hexdigest() + ".png"

    def opener(request, timeout):
        timeouts.append(timeout)
        requests.append(request)
        if request.get_method() == "HEAD":
            # A content-named input probes the engine first, under the same relay
            # deadline as the upload it may trigger. This engine holds no copy
            # yet, so the upload below still crosses the wire.
            raise urllib.error.HTTPError(request.full_url, 404, "absent", None, None)
        response = (json.dumps({"name": content_name, "subfolder": "astrid", "type": "input"}).encode()
                    if request.full_url.endswith("/upload/image") else b"output")
        return io.BytesIO(response)

    client._opener = opener
    assert client.upload_media(source, task_id="task-1") == f"astrid/{content_name}"
    client.download_output(DESCRIPTOR, output)
    assert timeouts == [comfy_target.HTTP_TRANSFER_SECONDS,
                        comfy_target.HTTP_TRANSFER_SECONDS,
                        comfy_target.LOCAL_HTTP_SECONDS]
    assert timeouts == [15, 15, 30]
    upload = next(request for request in requests if request.full_url.endswith("/upload/image"))
    assert len(upload.data) <= comfy_target.MAX_ENGINE_BODY_BYTES
    assert output.read_bytes() == b"output"


def test_local_object_info_and_output_keep_30_second_deadline(tmp_path, network):
    import io

    output = tmp_path / "result.png"
    client = attached(network)
    timeouts = []

    def opener(request, timeout):
        timeouts.append(timeout)
        return io.BytesIO(b"{}" if request.full_url.endswith("/object_info") else b"output")

    client._opener = opener
    client.object_info()
    client.download_output(DESCRIPTOR, output)

    assert timeouts == [30, 30]
    assert output.read_bytes() == b"output"


def test_response_reads_use_remaining_transfer_deadline(monkeypatch):
    class Socket:
        timeouts = []

        def settimeout(self, timeout):
            self.timeouts.append(timeout)

    class Response:
        def __init__(self):
            self.fp = SimpleNamespace(raw=SimpleNamespace(_sock=Socket()))
            self.reads = 0

        def read(self, _size):
            self.reads += 1
            return b"x"

    response = Response()
    times = iter((0.0, 0.5, 1.1))
    monkeypatch.setattr(comfy_target.time, "monotonic", lambda: next(times))
    with pytest.raises(TimeoutError, match="response deadline"):
        ComfyTargetClient._read_bounded(response, 10, 1.0)
    assert response.fp.raw._sock.timeouts == [1.0, 0.5]
    assert response.reads == 2


def test_malformed_get_response_is_not_a_control_acknowledgement(comfy, network):
    import io

    client = attached(network)
    client._opener = lambda request, timeout: io.BytesIO(b"not json")
    with pytest.raises(ValueError, match="not JSON"):
        client.request_json("/queue")


def test_output_response_limit_does_not_publish(comfy, network, tmp_path, monkeypatch):
    monkeypatch.setattr("astrid.core.generation.backends.comfy_target.MAX_OUTPUT_BYTES", 16)
    destination = tmp_path / "result.png"
    with pytest.raises(ValueError, match="too large"):
        attached(network).download_output(DESCRIPTOR, destination)
    assert not destination.exists()
    assert not list(tmp_path.glob(".checkout-download-*"))


@pytest.mark.parametrize("path", ["/prompt/../prompt", "/api/prompt", "/other", "/free"])
def test_managed_raw_controls_cannot_bypass_prompt_guard(path, comfy, network):
    client = ComfyTargetClient(ComfyTarget(f"http://127.0.0.1:{network['port']}", "managed"))
    with pytest.raises(ValueError):
        client.request_json(path, PROMPT)
    assert network["upstream"] == []


def test_attached_custody_digest_mismatch_does_not_publish(comfy, network, tmp_path):
    destination = tmp_path / "result.png"
    destination.write_bytes(b"prior custody")
    with pytest.raises(ValueError):
        attached(network).download_output(DESCRIPTOR, destination, expected_sha256="0" * 64)
    assert destination.read_bytes() == b"prior custody"
    assert not list(tmp_path.glob(".checkout-download-*"))


def test_pod_corrupt_chunks_do_not_publish(comfy, endpoint, local_tls, network, tmp_path):
    from runpod_lifecycle.https import PodTransportError

    output = tmp_path / "pod-output" / "renders" / "result.png"
    output.parent.mkdir(parents=True)
    output.write_bytes(network["image"])
    network["corrupt_digest"] = True
    destination = tmp_path / "result.png"
    with EngineEndpointTransport(endpoint, pod_id="pod123", agent_port=8000) as transport:
        with pytest.raises(PodTransportError, match="invalid download chunk"):
            pod_client(transport, tmp_path).download_output(DESCRIPTOR, destination)
    assert not destination.exists()
    assert not any("/view" in path for _, path, _ in network["exchanges"])


@pytest.mark.parametrize("descriptor", [
    {**DESCRIPTOR, "filename": "../result.png"},
    {**DESCRIPTOR, "subfolder": "../input"},
    {**DESCRIPTOR, "type": "input"},
    {**DESCRIPTOR, "filename": "C:\\result.png"},
    {**DESCRIPTOR, "metadata": {"bad": float("nan")}},
    {**DESCRIPTOR, "future": "x" * 65536},
    {**DESCRIPTOR, "future": {1: "not a JSON key"}},
])
def test_unsafe_output_descriptor_is_rejected_before_http(descriptor, comfy, network, tmp_path):
    with pytest.raises(ValueError):
        attached(network).download_output(descriptor, tmp_path / "result.png")
    assert network["upstream"] == []


def test_live_save_image_descriptor_downloads_with_informational_fields(comfy, network, tmp_path):
    descriptor = {"filename": "Qwen_image_2.1_astrid_600d5a93f03747788ff193e8b4370ab3_00001_.png",
                  "subfolder": "", "type": "output",
                  "metadata": {"kind": "image", "width": 512, "height": 512},
                  "future": {"fullpath": "../../ignored", "labels": ["image"]}}
    destination = tmp_path / "result.png"
    attached(network).download_output(descriptor, destination)
    assert destination.read_bytes() == network["image"]
    assert network["upstream"][-1][1].startswith("/view?filename=Qwen_image_")
    assert "metadata" not in network["upstream"][-1][1]


def test_attached_redirect_is_not_followed(comfy, network):
    network["redirect"] = f"http://127.0.0.1:{network['port']}/recipient"
    with pytest.raises(ValueError, match="redirect"):
        attached(network).history("ours")
    assert network["recipient"] == []
    assert len(network["upstream"]) == 1


@pytest.mark.parametrize("url", ["http://192.168.1.1:8188", "https://127.0.0.1:8188", "http://127.0.0.1:8188/path"])
def test_attached_target_rejects_non_loopback_origins(url):
    with pytest.raises(ValueError):
        ComfyTargetClient(ComfyTarget(url, "attached"))


def test_pod_target_requires_attested_transport(endpoint, network, tmp_path):
    with pytest.raises(ValueError):
        ComfyTargetClient(ComfyTarget(endpoint.url, "pod"))
    with EngineEndpointTransport(endpoint, pod_id="pod123", agent_port=8000) as transport:
        with pytest.raises(ValueError):
            ComfyTargetClient(ComfyTarget(endpoint.url.replace("/single", "/other"), "pod"), endpoint_transport=transport)
    assert network["upstream"] == []


def test_managed_audio_rejects_remote_inputs_and_restricts_probe(tmp_path, monkeypatch):
    from astrid.core.media import MediaProbeError, ffprobe_metadata_strict

    calls = []
    monkeypatch.setattr('astrid.core.media.shutil.which', lambda _: '/usr/bin/ffprobe')
    def run(argv, **kwargs):
        calls.append(argv)
        return SimpleNamespace(returncode=0, stdout='{"streams": [{"codec_type": "audio"}]}', stderr='')
    monkeypatch.setattr('astrid.core.media.subprocess.run', run)
    for remote in ('https://example.invalid/a.mp4', 'tcp://example.invalid/a.mp4'):
        with pytest.raises((ValueError, MediaProbeError), match='local'):
            comfy_target.managed_media_type(remote, 'audio')
        with pytest.raises(MediaProbeError, match='local'):
            ffprobe_metadata_strict(remote, local_only=True)
    assert not calls
    local = tmp_path / 'clip.mp4'
    local.write_bytes(b'video')
    assert comfy_target.managed_media_type(local, 'audio') == 'video/mp4'
    assert calls[0][calls[0].index('-protocol_whitelist') + 1] == 'file,pipe'
    assert calls[0][-1] == str(local.resolve())


def test_upload_bounds_and_freezes_bytes_before_probe(tmp_path, monkeypatch):
    source = tmp_path / 'clip.mp4'
    source.write_bytes(b'original')
    content_name = hashlib.sha256(b'original').hexdigest() + '.mp4'
    client = ComfyTargetClient(ComfyTarget('http://127.0.0.1:8188', 'attached'))
    monkeypatch.setattr(comfy_target, 'MAX_UPLOAD_BYTES', 7)
    monkeypatch.setattr(comfy_target, 'managed_media_type', lambda *a: pytest.fail('oversized media was probed'))
    with pytest.raises(ValueError, match='too large'):
        client.upload_media(source, task_id='task-1', kind='audio', expected_sha256=hashlib.sha256(b'original').hexdigest())
    monkeypatch.setattr(comfy_target, 'MAX_UPLOAD_BYTES', 100)
    def inspect(frozen, kind):
        assert frozen != source
        assert frozen.read_bytes() == b'original'
        source.write_bytes(b'changed')
        return 'video/mp4'
    monkeypatch.setattr(comfy_target, 'managed_media_type', inspect)
    class Response:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def read(self, size):
            if getattr(self, 'done', False): return b''
            self.done = True
            return json.dumps({"name": content_name, "subfolder": "astrid", "type": "input"}).encode()
    def opener(request, **kwargs):
        if request.get_method() == "HEAD":
            # The content probe reaches the engine before the upload; these bytes
            # are not held yet, so the upload below still carries the frozen data
            # the hash was taken over.
            raise urllib.error.HTTPError(request.full_url, 404, "absent", None, None)
        assert b'original' in request.data
        assert b'changed' not in request.data
        return Response()
    client._opener = opener
    assert client.upload_media(source, task_id='task-1', kind='audio', expected_sha256=hashlib.sha256(b'original').hexdigest()) == f'astrid/{content_name}'


def test_local_playlist_cannot_open_remote_protocol(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from astrid.core.media import MediaProbeError, ffprobe_metadata_strict

    requests = []
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            self.send_response(200)
            self.end_headers()
        def log_message(self, *args): pass
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        playlist = tmp_path / 'remote.m3u8'
        playlist.write_text(f'#EXTM3U\n#EXT-X-TARGETDURATION:1\n#EXTINF:1,\nhttp://127.0.0.1:{server.server_port}/segment.ts\n#EXT-X-ENDLIST\n')
        with pytest.raises(MediaProbeError, match='ffprobe failed'):
            ffprobe_metadata_strict(playlist, local_only=True)
        assert requests == []
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


@pytest.mark.parametrize('remote', [r'\\server\share\clip.mp4', r'\\?\UNC\server\share\clip.mp4'], ids=['unc', 'extended-unc'])
def test_network_share_refused_before_filesystem_access(remote, monkeypatch):
    from pathlib import Path
    from astrid.core.media import MediaProbeError, ffprobe_metadata_strict
    from astrid.packs.vibecomfy.asset_manifest import AssetManifestError, build_asset_manifest

    def forbidden(*args, **kwargs):
        pytest.fail('network share reached filesystem or probe')
    for method in ('is_symlink', 'is_file', 'resolve', 'open', 'stat'):
        monkeypatch.setattr(Path, method, forbidden)
    monkeypatch.setattr('astrid.core.media.subprocess.run', forbidden)
    with pytest.raises(ValueError, match='network share'):
        comfy_target.managed_media_type(remote, 'audio')
    with pytest.raises(MediaProbeError, match='network share'):
        ffprobe_metadata_strict(remote, local_only=True)
    with pytest.raises(AssetManifestError, match='network share'):
        build_asset_manifest({'audio': remote})
    client = ComfyTargetClient(ComfyTarget('http://127.0.0.1:8188', 'attached'))
    with pytest.raises(ValueError, match='network share'):
        client.upload_media(remote, task_id='task-1', kind='audio')


class _ComfyInputStore:
    """A fake ComfyUI input store that answers the client's own probe for real.

    An upload is named by its content digest, so the client asks the engine
    (HEAD /view) whether it already holds that name before deciding to send the
    bytes. Only a real HTTP answer exercises that decision, so this is a server
    rather than an injected opener. ComfyUI keeps whatever name it already
    holds, so a second write of one name lands under a copy name instead.
    """

    def __init__(self) -> None:
        import json as _json
        import threading
        from email.parser import BytesParser
        from email.policy import default
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from urllib.parse import parse_qs, urlsplit

        store = self
        self.files: dict[tuple[str, str], bytes] = {}
        self.uploads: list[tuple[str, str]] = []
        self.requests: list[tuple[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args) -> None:
                pass

            def _send(self, status: int, payload: bytes = b"", length: int | None = None) -> None:
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload) if length is None else length))
                self.end_headers()
                if payload:
                    self.wfile.write(payload)

            def do_HEAD(self) -> None:
                parsed = urlsplit(self.path)
                store.requests.append(("HEAD", parsed.path))
                query = parse_qs(parsed.query)
                key = (query.get("subfolder", [""])[0], query.get("filename", [""])[0])
                if parsed.path != "/view" or key not in store.files:
                    self._send(404)
                    return
                self._send(200, length=len(store.files[key]))

            def do_POST(self) -> None:
                store.requests.append(("POST", urlsplit(self.path).path))
                if self.path != "/upload/image":
                    self._send(404)
                    return
                raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                message = BytesParser(policy=default).parsebytes(
                    b"Content-Type: " + self.headers["Content-Type"].encode()
                    + b"\r\nMIME-Version: 1.0\r\n\r\n" + raw)
                parts = {part.get_param("name", header="content-disposition"): part
                         for part in message.iter_parts()}
                subfolder = parts["subfolder"].get_content()
                filename = parts["image"].get_filename()
                data = parts["image"].get_payload(decode=True)
                name = filename
                if (subfolder, name) in store.files:
                    stem, dot, suffix = filename.rpartition(".")
                    name = f"{stem} (1){dot}{suffix}"
                store.files[(subfolder, name)] = data
                store.uploads.append((subfolder, name))
                self._send(200, _json.dumps({"name": name, "subfolder": subfolder,
                                             "type": "input"}).encode())

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def client(self) -> ComfyTargetClient:
        return ComfyTargetClient(ComfyTarget(self.url, "attached"))

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


@pytest.fixture
def comfy_inputs():
    store = _ComfyInputStore()
    try:
        yield store
    finally:
        store.close()


def test_a_repeated_input_uploads_nothing_and_keeps_one_engine_name(comfy_inputs, tmp_path):
    """The same bytes under a new local name and a new job send nothing again."""
    payload = b"synthetic image input"
    digest = hashlib.sha256(payload).hexdigest()
    expected = f"astrid/{digest}.png"
    first = tmp_path / "first.png"
    second = tmp_path / "another-name.png"
    first.write_bytes(payload)
    second.write_bytes(payload)
    assert comfy_inputs.client().upload_media(first, task_id="task-1") == expected
    assert comfy_inputs.uploads == [("astrid", f"{digest}.png")]
    assert comfy_inputs.client().upload_media(second, task_id="task-2") == expected
    assert comfy_inputs.uploads == [("astrid", f"{digest}.png")]


def test_the_unchanged_upload_branch_is_not_re_executed_against_a_fake_comfyui(comfy_inputs, tmp_path):
    """A second job on the same content writes nothing: its only request is the probe."""
    source = tmp_path / "source.png"
    source.write_bytes(b"synthetic image input")
    binding = comfy_inputs.client().upload_media(source, task_id="task-1")
    comfy_inputs.requests.clear()
    assert comfy_inputs.client().upload_media(source, task_id="task-2") == binding
    assert comfy_inputs.requests == [("HEAD", "/view")]
    assert comfy_inputs.uploads == [("astrid", binding.removeprefix("astrid/"))]


def test_a_changed_input_crosses_the_wire_again(comfy_inputs, tmp_path):
    """A changed input must not reuse the name the engine holds for other bytes."""
    source = tmp_path / "source.png"
    source.write_bytes(b"one")
    first = comfy_inputs.client().upload_media(source, task_id="task-1")
    source.write_bytes(b"two")
    second = comfy_inputs.client().upload_media(source, task_id="task-2")
    assert first != second
    assert comfy_inputs.uploads == [
        ("astrid", f"{hashlib.sha256(b'one').hexdigest()}.png"),
        ("astrid", f"{hashlib.sha256(b'two').hexdigest()}.png"),
    ]


def test_a_wrong_size_shared_file_is_never_repaired_or_reused(comfy_inputs, tmp_path):
    """Bytes the engine holds under the content name must not be trusted or fixed."""
    payload = b"synthetic image input"
    digest = hashlib.sha256(payload).hexdigest()
    comfy_inputs.files[("astrid", f"{digest}.png")] = b"wrong size"
    source = tmp_path / "source.png"
    source.write_bytes(payload)
    assert comfy_inputs.client().upload_media(source, task_id="task-1") == "astrid/task-1/source.png"
    assert comfy_inputs.files[("astrid", f"{digest}.png")] == b"wrong size"
    assert comfy_inputs.uploads == [("astrid/task-1", "source.png")]
