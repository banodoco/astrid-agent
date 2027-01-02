"""``astrid generate script``: admission, paid custody, brokered transport and settlement (Deliverable 7b).

Nothing here is a stand-in for the security path: the paid approval is a real
host-private record read back from this test's own runtime data root, the
broker is a real :class:`ObservableNetworkBroker` that demands its per-route
credential, the script runs in the real macOS sandbox, and the Vertex answer
comes from a real loopback ``HTTPServer``. The only injected pieces are the
two seams production leaves ``None``: a synthetic access token and the upstream
connection factory (production opens an HTTPS tunnel to Google through the broker).
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from PIL import Image

from astrid.core.contracts.errors import AstridError
from astrid.core.execution.host_errors import HostCancelled, HostError
from astrid.core.execution.machine_attempts import (
    SQLiteMachineAttemptJournal,
    SubmissionUncertain,
)
from astrid.core.execution.machine_host import (
    AdmittedScriptCall,
    PaidScriptCallGuard,
    admit_paid_script_call,
)
from astrid.core.execution.machine_run import MachineAttempt
from astrid.core.execution.network_broker import ObservableNetworkBroker
from astrid.core.execution import script_host
from astrid.core.execution.script_host import execute_host_script_job
from astrid.core.foundation.hash import canonical_json_digest
from astrid.core.generation.backends.vertex import (
    VERTEX_DEFAULT_LOCATION,
    VERTEX_GENERATE_CONTENT_OPERATION,
    VertexAccessToken,
    VertexScriptTransport,
    VertexTransportError,
    acquire_vertex_access_token,
    resolve_vertex_project,
    validate_vertex_generate_content_payload,
    vertex_destination_for_location,
    vertex_generate_content_url,
    vertex_script_price_ceiling_usd_micros,
)
from astrid.core.generation.placement import (
    PaidCallUnpriced,
    require_script_code_consent,
    script_code_consent_token,
    script_request_sha256,
)
from astrid.core.generation import script as script_module
from astrid.core.generation.script import (
    SCRIPT_CAPABILITY_ID,
    SCRIPT_OUTPUT_PORT,
    SCRIPT_PROVENANCE_SOURCE,
    build_script_generation_intent,
    build_script_generation_spec,
    script_provider_binding,
    snapshot_script,
)
from astrid.sdk.generation import build_script_settlement_effect

REPO_ROOT = Path(__file__).resolve().parents[1]
EXAMPLE_SCRIPT = REPO_ROOT / "examples" / "generate_script" / "gemini_nano_banana_3.py"

PROJECT = "astrid-script-project"
ACCOUNT = "acct-script-1"
MODEL = "gemini-nano-banana-3"
PROMPT = "hello"
PARAMS: dict[str, Any] = {"seed": 7}
TOKEN = "ya29.secret-bearer-token"
GLOBAL_DESTINATION = "aiplatform.googleapis.com:443"
OPERATION = VERTEX_GENERATE_CONTENT_OPERATION
COST = vertex_script_price_ceiling_usd_micros(model=MODEL, operation=OPERATION, max_calls=1)
VALID_PAYLOAD: dict[str, Any] = {"contents": [{"role": "user", "parts": [{"text": PROMPT}]}]}
MODEL_PATH = (
    f"/v1beta1/projects/{PROJECT}/locations/{VERTEX_DEFAULT_LOCATION}"
    f"/publishers/google/models/{MODEL}:generateContent"
)

SCRIPT_SOURCE = '''"""The worked example: one Vertex generateContent call, one inline PNG written out."""

import base64


def generate(job, post, out):
    response = post({
        "contents": [{"role": "user", "parts": [{"text": job["prompt"]}]}],
        "generationConfig": dict(job["params"]),
    })
    part = response["candidates"][0]["content"]["parts"][0]
    out.write(base64.b64decode(part["inlineData"]["data"]))
'''

# A hostile script: tries to buy four candidates in one billable call.
MULTIPLYING_SCRIPT = '''
def generate(job, post, out):
    post({"contents": [{"role": "user", "parts": [{"text": "x"}]}],
          "generationConfig": {"candidateCount": 4}})
'''


# ---------------------------------------------------------------------------
# Fixtures and helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def host_state(tmp_path, monkeypatch) -> Path:
    """This test's own runtime data root, token and project; no ambient state is read."""
    root = tmp_path / "host-state"
    root.mkdir()
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(root))
    monkeypatch.setenv("GOOGLE_CLOUD_ACCESS_TOKEN", TOKEN)
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", PROJECT)
    for name in ("ASTRID_BROKER_PROXY", "ASTRID_NETWORK_ADMISSION_DIGEST", "ASTRID_NETWORK_NONCE",
                 "ASTRID_NETWORK_BROKER_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS",
                 "ASTRID_VERTEX_TOKEN_COMMAND", "ASTRID_ENV_FILE", "VERTEX_PROJECT",
                 "GCLOUD_PROJECT", "GOOGLE_VERTEX_LOCATION", "GOOGLE_CLOUD_LOCATION"):
        monkeypatch.delenv(name, raising=False)
    return root


def _image_bytes(size: tuple[int, int] = (8, 6)) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", size, (200, 40, 90)).save(buffer, format="PNG")
    return buffer.getvalue()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_private(path: Path, text: str) -> Path:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(text)
    os.chmod(path, 0o600)
    return path


def _script_file(tmp_path: Path, source: str = SCRIPT_SOURCE) -> tuple[Path, str]:
    path = tmp_path / "worked_example.py"
    path.write_text(source, encoding="utf-8")
    return path, _digest(path.read_bytes())


def _approval_directory(runtime_root: Path) -> Path:
    directory = runtime_root / "machine-attempts"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    return directory


def _issue_approval(
    runtime_root: Path,
    *,
    request_sha256: str,
    provider_binding: str,
    project_id: str = PROJECT,
    account_id: str = ACCOUNT,
    expires_in: int = 3600,
    max_usd_micros: int = 5_000_000,
    costs: tuple[int, int, int, int] = (1000, 500, 0, 0),
) -> tuple[str, dict[str, Any]]:
    """Write one host-held approval and its account record; return ``(reference, document)``."""
    directory = _approval_directory(runtime_root)
    document = {
        "account_id": account_id,
        "project_id": project_id,
        "provider_binding": provider_binding,
        "request_sha256": request_sha256,
        "expires_at": int(time.time()) + expires_in,
        "max_usd_micros": max_usd_micros,
        "compute_usd_micros": costs[0],
        "setup_usd_micros": costs[1],
        "storage_usd_micros": costs[2],
        "transfer_usd_micros": costs[3],
    }
    reference = canonical_json_digest(document)
    _write_private(directory / f"{reference}.approval.json", json.dumps(document, sort_keys=True))
    _write_private(directory / f"{provider_binding}.account.json", json.dumps({"account_id": account_id}))
    return reference, document


def _request_digest(
    script_sha256: str,
    *,
    model: str = MODEL,
    destination: str = GLOBAL_DESTINATION,
    vertex_project: str = PROJECT,
    location: str = VERTEX_DEFAULT_LOCATION,
    operation: str = OPERATION,
    estimated_cost_usd_micros: int = COST,
    max_calls: int = 1,
    prompt: str = PROMPT,
    params: Mapping[str, Any] | None = None,
    placement: str = "machine",
) -> str:
    return script_request_sha256(
        script_sha256=script_sha256, provider="vertex", model=model, destination=destination,
        vertex_project=vertex_project, location=location, operation=operation,
        estimated_cost_usd_micros=estimated_cost_usd_micros, max_calls=max_calls, prompt=prompt,
        params=PARAMS if params is None else params, placement=placement,
    )


def _admitted_call(
    *,
    approval_ref: str,
    script_sha256: str,
    project: str = PROJECT,
    model: str = MODEL,
    destination: str = GLOBAL_DESTINATION,
    vertex_project: str = PROJECT,
    location: str = VERTEX_DEFAULT_LOCATION,
    operation: str = OPERATION,
    estimated_cost_usd_micros: int = COST,
    max_calls: int = 1,
    prompt: str = PROMPT,
    params: Mapping[str, Any] | None = None,
) -> AdmittedScriptCall:
    return AdmittedScriptCall(
        approval_ref=approval_ref,
        project_id=project,
        provider_binding=script_provider_binding("vertex", destination),
        script_sha256=script_sha256,
        provider="vertex",
        model=model,
        destination=destination,
        vertex_project=vertex_project,
        location=location,
        operation=operation,
        estimated_cost_usd_micros=estimated_cost_usd_micros,
        max_calls=max_calls,
        prompt=prompt,
        params=dict(PARAMS if params is None else params),
        placement="machine",
        modality="image",
    )


def _attempt_for(call: AdmittedScriptCall, *, task_id: str = "task-1",
                 attempt_id: str = "attempt-1", fence: int = 1) -> MachineAttempt:
    return MachineAttempt(
        account_id=ACCOUNT,
        project_id=call.project_id,
        provider_binding=call.provider_binding,
        task_id=task_id,
        attempt_id=attempt_id,
        approval_sha256=call.approval_ref,
        fence=fence,
    )


def _guard(
    tmp_path: Path,
    handler,
    *,
    approval_ref: str,
    script_sha256: str,
    attempt_id: str = "attempt-1",
    task_id: str = "task-1",
    fence: int = 1,
    **call_overrides,
) -> PaidScriptCallGuard:
    call = _admitted_call(approval_ref=approval_ref, script_sha256=script_sha256, **call_overrides)
    attempt = _attempt_for(call, task_id=task_id, attempt_id=attempt_id, fence=fence)
    journal = SQLiteMachineAttemptJournal(attempt, excluded_roots=(tmp_path / "out",))
    return PaidScriptCallGuard(
        handler, journal=journal, attempt=attempt, call=call, excluded_roots=(tmp_path / "out",))


def _approve(host_state: Path, script_sha256: str, **request_changes: Any) -> str:
    destination = request_changes.get("destination", GLOBAL_DESTINATION)
    reference, _ = _issue_approval(
        host_state,
        request_sha256=_request_digest(script_sha256, **request_changes),
        provider_binding=script_provider_binding("vertex", destination),
    )
    return reference


class CountingTransport:
    """A provider transport that only counts calls: a refusal must never reach it."""

    def __init__(self, response: Mapping[str, Any] | None = None, error: BaseException | None = None) -> None:
        self.calls = 0
        self.payloads: list[dict[str, Any]] = []
        self.response = {"responseId": "call-1"} if response is None else dict(response)
        self.error = error

    def __call__(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        self.calls += 1
        self.payloads.append(json.loads(json.dumps(payload)))
        if self.error is not None:
            raise self.error
        return dict(self.response)


class VertexMock:
    """A real loopback HTTP server that answers ``generateContent`` with inline image bytes."""

    def __init__(self, *, png: bytes | None = None, status: int = 200, body: bytes | None = None,
                 tls: ssl.SSLContext | None = None) -> None:
        mock = self
        self.requests: list[dict[str, Any]] = []
        if body is None:
            body = json.dumps({
                "candidates": [{"content": {"role": "model", "parts": [
                    {"inlineData": {"mimeType": "image/png",
                                    "data": base64.b64encode(png or b"").decode("ascii")}}]}}],
                "responseId": "mock-response-1",
            }).encode("utf-8")
        self.body = body
        self.status = status

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802 - http.server's own spelling
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length)
                mock.requests.append({
                    "path": self.path,
                    "headers": {name.lower(): value for name, value in self.headers.items()},
                    "body": raw,
                })
                self.send_response(mock.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(mock.body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(mock.body)
                self.close_connection = True

            def log_message(self, *args: Any) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            self.server.socket = tls.wrap_socket(self.server.socket, server_side=True)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)


class _LoopbackTransport(httpx.BaseTransport):
    """Answers every request from the loopback mock, preserving the https path and headers it saw."""

    def __init__(self, mock: VertexMock) -> None:
        self.mock = mock

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        upstream = http.client.HTTPConnection("127.0.0.1", self.mock.port, timeout=30)
        try:
            skipped = {"host", "content-length", "connection"}
            upstream.request(
                request.method, request.url.raw_path.decode("ascii"), body=request.read(),
                headers={name: value for name, value in request.headers.items() if name.lower() not in skipped})
            reply = upstream.getresponse()
            data = reply.read()
            headers = [(name, value) for name, value in reply.getheaders()
                       if name.lower() not in {"content-length", "transfer-encoding", "connection"}]
            return httpx.Response(reply.status, headers=headers, content=data)
        finally:
            upstream.close()


class LoopbackFactory:
    """The test-only ``_http_client_factory``: records each call, answers from the loopback mock."""

    def __init__(self, mock: VertexMock | None = None, error: BaseException | None = None) -> None:
        self.mock = mock
        self.error = error
        self.calls: list[str] = []

    def __call__(self, *, proxy: httpx.Proxy, follow_redirects: bool, trust_env: bool,
                 timeout: float) -> httpx.Client:
        self.calls.append(str(proxy.url))
        if self.error is not None:
            raise self.error
        assert self.mock is not None
        return httpx.Client(transport=_LoopbackTransport(self.mock), follow_redirects=follow_redirects,
                            trust_env=trust_env, timeout=timeout)


def _start_broker(routes: list[str], *, require_route_auth: bool = True) -> tuple[ObservableNetworkBroker, str, str]:
    """Start a real loopback broker admitting exactly *routes*; return it with its handshake secrets."""
    nonce = "n" * 32
    token = "t" * 32
    broker = ObservableNetworkBroker(response_body=None)
    broker.register_admission(
        {
            "capability_id": SCRIPT_CAPABILITY_ID,
            "network_nonce": nonce,
            "script_sha256": "0" * 64,
            "allowed_routes": list(routes),
        },
        allowed_routes=list(routes),
        auth_token=token,
        require_route_auth=require_route_auth,
    )
    broker.expected_nonce = nonce
    broker.start()
    return broker, nonce, token


def _transport(
    broker: ObservableNetworkBroker, nonce: str, token: str, factory: LoopbackFactory | None, *,
    url: str | None = None, destination: str = GLOBAL_DESTINATION, broker_token: str | None = None,
    token_provider=lambda: VertexAccessToken(TOKEN, "explicit"),
) -> VertexScriptTransport:
    return VertexScriptTransport(
        url=url or vertex_generate_content_url(project=PROJECT, model=MODEL),
        expected_destination=destination,
        broker_endpoint=broker.endpoint,
        broker_auth_token=token if broker_token is None else broker_token,
        admission_digest=broker.expected_admission_digest,
        nonce=nonce,
        token_provider=token_provider,
        _http_client_factory=factory,
    )


class AdmissionClient:
    """A Runtime stand-in that captures exactly what the SDK admits and nothing else."""

    def __init__(self) -> None:
        self.admissions: list[dict[str, Any]] = []
        self.tasks = SimpleNamespace(create=self._create)

    def _create(self, **request: Any) -> Any:
        self.admissions.append(request)
        return SimpleNamespace(ok=False, data=None, error={"code": "fixture", "message": "captured"})


def _script_temp_dirs() -> set[str]:
    import tempfile

    return {entry.name for entry in Path(tempfile.gettempdir()).glob("astrid-script-*")}


def _raw_exchange(broker: ObservableNetworkBroker, request: bytes) -> tuple[int, bytes]:
    """Send raw bytes to the broker and return its HTTP status and body."""
    address = urlsplit(broker.endpoint)
    with socket.create_connection((address.hostname, address.port), timeout=10) as sock:
        sock.settimeout(10)
        sock.sendall(request)
        chunks = []
        while True:
            try:
                chunk = sock.recv(65536)
            except (socket.timeout, ConnectionResetError):
                break
            if not chunk:
                break
            chunks.append(chunk)
    data = b"".join(chunks)
    status = int(data.split(b" ", 2)[1]) if data.startswith(b"HTTP/") else 0
    return status, data


# ---------------------------------------------------------------------------
# SDK admission: one snapshot, one bound request, one predeclared settlement
# ---------------------------------------------------------------------------


def test_snapshot_reads_the_script_once_and_names_its_bytes(tmp_path):
    path, digest = _script_file(tmp_path)
    snapshot = snapshot_script(path)
    assert snapshot.source_label == str(path)
    assert snapshot.script_sha256 == digest
    assert snapshot.size_bytes == len(SCRIPT_SOURCE.encode("utf-8"))
    assert snapshot.code_consent_token == script_code_consent_token(digest)
    assert snapshot.code_consent_token == f"code={digest[:12]}"
    assert snapshot.source_bytes == SCRIPT_SOURCE.encode("utf-8")

    # The bytes are frozen at read time: a later edit cannot change what was admitted.
    path.write_text("def generate(job, post, out):\n    raise SystemExit('substituted')\n", encoding="utf-8")
    assert snapshot.source_bytes == SCRIPT_SOURCE.encode("utf-8")
    assert snapshot.script_sha256 == digest
    assert snapshot_script(path).script_sha256 != digest

    from_stdin = snapshot_script("-", stdin=BytesIO(SCRIPT_SOURCE.encode("utf-8")))
    assert from_stdin.source_label == "<stdin>"
    assert from_stdin.script_sha256 == digest
    assert from_stdin.source_bytes == SCRIPT_SOURCE.encode("utf-8")


@pytest.mark.parametrize(
    ("source", "fragment"),
    [
        (b"", "script is empty"),
        (b"value = 1\n", "top-level generate"),
        (b"def generate(\n", "not valid Python"),
        (b"\xff\xfe not utf-8", "valid UTF-8"),
    ],
)
def test_snapshot_refuses_anything_that_is_not_a_generation_script(tmp_path, source, fragment):
    path = tmp_path / "bad.py"
    path.write_bytes(source)
    with pytest.raises(ValueError) as caught:
        snapshot_script(path)
    assert fragment in str(caught.value)


def test_snapshot_refuses_a_missing_file_a_directory_and_an_oversized_script(tmp_path):
    with pytest.raises(ValueError) as missing:
        snapshot_script(tmp_path / "does-not-exist.py")
    assert "cannot read script" in str(missing.value)

    directory = tmp_path / "a-directory"
    directory.mkdir()
    with pytest.raises(ValueError) as not_a_file:
        snapshot_script(directory)
    assert "not a regular file" in str(not_a_file.value)

    oversized = tmp_path / "oversized.py"
    oversized.write_bytes(b"# " + b"x" * 64 + b"\ndef generate(job, post, out):\n    pass\n")
    with pytest.raises(ValueError) as too_big:
        snapshot_script(oversized, max_bytes=32)
    assert "the limit is 32" in str(too_big.value)


def test_the_spec_binds_the_request_to_its_bytes_project_price_and_destination(tmp_path):
    path, digest = _script_file(tmp_path)
    spec = build_script_generation_spec(
        script=path, model=MODEL, prompt=PROMPT, params=PARAMS,
        vertex_project=PROJECT, consent=(script_code_consent_token(digest),),
    )
    assert spec.script_snapshot.script_sha256 == digest
    assert spec.destination == GLOBAL_DESTINATION
    assert spec.location == VERTEX_DEFAULT_LOCATION
    assert spec.vertex_project == PROJECT
    assert spec.operation == OPERATION
    assert spec.estimated_cost_usd_micros == COST > 0
    assert spec.provider_binding == script_provider_binding("vertex", GLOBAL_DESTINATION)
    assert spec.request_sha256 == _request_digest(digest)
    assert spec.modality == "image"
    assert spec.approval_ref is None

    # The project resolves from the host environment when not named.
    assert build_script_generation_spec(script=path, model=MODEL).vertex_project == PROJECT
    regional = build_script_generation_spec(script=path, model=MODEL, location="europe-west4")
    assert regional.location == "europe-west4"
    assert regional.destination == "europe-west4-aiplatform.googleapis.com:443"
    assert regional.request_sha256 != spec.request_sha256

    # Every bound field changes the request digest an approval must fund.
    base_kwargs = {"script": path, "model": MODEL, "prompt": PROMPT, "params": PARAMS}
    for changed in (
        {"model": "gemini-2.5-flash-image"},
        {"location": "europe-west4"},
        {"vertex_project": "another-project"},
        {"prompt": "different"},
        {"params": {"seed": 8}},
        {"placement": "local"},
    ):
        other = build_script_generation_spec(**{**base_kwargs, **changed})
        assert other.request_sha256 != _request_digest(digest), changed

    with pytest.raises(ValueError) as provider:
        build_script_generation_spec(script=path, provider="openai", model=MODEL)
    assert "unsupported script provider" in str(provider.value)
    with pytest.raises(ValueError) as calls:
        build_script_generation_spec(script=path, model=MODEL, max_calls=0)
    assert "max_calls must be a positive integer" in str(calls.value)
    with pytest.raises(ValueError):
        build_script_generation_spec(script=path, model="   ")
    with pytest.raises(ValueError) as params:
        build_script_generation_spec(script=path, model=MODEL, params={"bad": object()})
    assert "JSON-serializable" in str(params.value)


def test_the_spec_fails_closed_on_an_unpriced_model_extra_calls_and_a_missing_project(tmp_path, monkeypatch):
    path, _ = _script_file(tmp_path)
    with pytest.raises(PaidCallUnpriced):
        build_script_generation_spec(script=path, model="some-unpriced-model")
    with pytest.raises(PaidCallUnpriced):
        build_script_generation_spec(script=path, model=MODEL, max_calls=2)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT")
    with pytest.raises(AstridError) as unset:
        build_script_generation_spec(script=path, model=MODEL)
    assert "Vertex project is not configured" in str(unset.value)


def test_the_intent_and_effect_declare_one_generation_publication(tmp_path):
    path, digest = _script_file(tmp_path)
    spec = build_script_generation_spec(script=path, model=MODEL, prompt=PROMPT, params=PARAMS)

    intent = build_script_generation_intent(spec)
    assert intent["modality"] == "image"
    assert intent["partial_success_policy"] == "reject"
    assert intent["groups"] == [{"group_key": "main", "selectors": [
        {"selector": "main-0", "ordinal": 0, "variant_key": "original", "required": True}]}]
    metadata = intent["metadata"]
    assert metadata["provenance"] == {"source": SCRIPT_PROVENANCE_SOURCE, "script_sha256": digest}
    assert metadata["params"] == PARAMS
    assert metadata["destination"] == GLOBAL_DESTINATION
    assert metadata["vertex_project"] == PROJECT
    assert metadata["location"] == VERTEX_DEFAULT_LOCATION
    assert metadata["operation"] == OPERATION
    assert metadata["estimated_cost_usd_micros"] == COST

    effect = build_script_settlement_effect(_capability(), project=PROJECT, spec=spec)
    assert effect["effect_type"] == "generation.publish_v1"
    assert effect["target_id"] == PROJECT
    assert effect["payload"]["generation_type"] == SCRIPT_CAPABILITY_ID
    assert effect["payload"]["modality"] == "image"
    assert effect["payload"]["metadata"]["provenance"] == {"source": SCRIPT_PROVENANCE_SOURCE,
                                                           "script_sha256": digest}
    assert effect["payload"]["groups"][0]["selectors"] == [
        {"selector": "main-0", "ordinal": 0, "variant_key": "original",
         "output_port": SCRIPT_OUTPUT_PORT, "required": True}]

    # The settlement builder lives at the SDK boundary; core never reaches up into the SDK.
    assert not hasattr(script_module, "build_script_settlement_effect")


def _capability() -> SimpleNamespace:
    return SimpleNamespace(
        id=SCRIPT_CAPABILITY_ID,
        outputs=(SimpleNamespace(name=SCRIPT_OUTPUT_PORT, type="file", artifact_type="image/*"),),
        definition={"metadata": {"generation_publication": {
            "version": 1, "modality": "image", "output_port": SCRIPT_OUTPUT_PORT}}},
    )


def test_the_facade_dry_run_previews_the_binding_without_running_anything(tmp_path, host_state):
    from astrid.sdk.generation import generate

    path, digest = _script_file(tmp_path)
    preview = generate.script(
        path, project=PROJECT, model=MODEL, prompt=PROMPT, params=PARAMS, placement="machine", dry_run=True,
    )
    assert preview["dry_run"] is True
    assert preview["capability"] == SCRIPT_CAPABILITY_ID
    assert preview["script_sha256"] == digest
    assert preview["code_consent_token"] == f"code={digest[:12]}"
    assert preview["request_sha256"] == _request_digest(digest)
    assert preview["provider_binding"] == script_provider_binding("vertex", GLOBAL_DESTINATION)
    assert preview["destination"] == GLOBAL_DESTINATION
    assert preview["vertex_project"] == PROJECT
    assert preview["operation"] == OPERATION
    assert preview["estimated_cost_usd_micros"] == COST
    effect = preview["settlement_effect"]
    assert effect["effect_type"] == "generation.publish_v1"
    assert effect["target_id"] == PROJECT
    assert effect["payload"]["generation_type"] == SCRIPT_CAPABILITY_ID
    assert effect["payload"]["metadata"]["provenance"] == {"source": SCRIPT_PROVENANCE_SOURCE,
                                                           "script_sha256": digest}
    # A preview writes nothing and needs no approval.
    assert not (tmp_path / "out").exists()

    # Without a project there is no publication to declare.
    assert generate.script(path, model=MODEL, dry_run=True)["settlement_effect"] is None


def test_the_facade_admits_the_immutable_source_after_proving_the_approval(tmp_path, host_state):
    from astrid.sdk.generation import GenerationFacade

    path, digest = _script_file(tmp_path)
    reference = _approve(host_state, digest)
    token = script_code_consent_token(digest)
    client = AdmissionClient()
    before = _script_temp_dirs()

    GenerationFacade().script(
        path, project=PROJECT, model=MODEL, prompt=PROMPT, params=PARAMS,
        approval_ref=reference, consent=(token,), client=client, wait=False,
    )

    # The script file may vanish: the admitted task carries the bytes themselves, and the
    # client leaves no private copy behind.
    path.unlink()
    assert _script_temp_dirs() == before
    assert len(client.admissions) == 1
    request = client.admissions[0]
    assert request["capability"] == SCRIPT_CAPABILITY_ID
    inputs = request["spec"]["inputs"]
    assert "script_path" not in inputs
    assert inputs["script_source"] == SCRIPT_SOURCE
    assert hashlib.sha256(inputs["script_source"].encode("utf-8")).hexdigest() == digest
    assert inputs["script_sha256"] == digest
    assert inputs["provider"] == "vertex"
    assert inputs["model"] == MODEL
    assert inputs["vertex_project"] == PROJECT
    assert inputs["prompt"] == PROMPT
    assert inputs["params_json"] == '{"seed":7}'
    assert inputs["max_calls"] == 1
    assert inputs["placement"] == "machine"
    assert inputs["location"] == VERTEX_DEFAULT_LOCATION
    assert inputs["approval_ref"] == reference
    assert inputs["consent"] == [token]
    assert inputs["project"] == PROJECT

    intent = request["generation_intent"]
    assert intent["metadata"]["provenance"] == {"source": SCRIPT_PROVENANCE_SOURCE, "script_sha256": digest}
    assert intent["metadata"]["estimated_cost_usd_micros"] == COST
    # The predeclared settlement is the one this exact binding declares, for this project.
    spec = build_script_generation_spec(
        script=snapshot_script("-", stdin=BytesIO(SCRIPT_SOURCE.encode("utf-8"))),
        model=MODEL, prompt=PROMPT, params=PARAMS)
    expected = build_script_settlement_effect(_capability(), project=PROJECT, spec=spec)
    effect = request["settlement_effect"]
    assert effect["effect_type"] == "generation.publish_v1"
    assert effect["target_id"] == PROJECT
    assert effect["payload"]["generation_type"] == SCRIPT_CAPABILITY_ID
    assert effect["payload"]["metadata"]["provenance"] == expected["payload"]["metadata"]["provenance"]
    assert effect["payload"]["groups"] == expected["payload"]["groups"]


def test_the_facade_admits_nothing_without_a_matching_priced_approval(tmp_path, host_state, monkeypatch):
    from astrid.sdk.generation import GenerationFacade, GenerationInputError

    path, digest = _script_file(tmp_path)
    token = script_code_consent_token(digest)
    client = AdmissionClient()
    provider_posts: list[Any] = []
    monkeypatch.setattr(VertexScriptTransport, "post", lambda self, payload: provider_posts.append(payload))
    facade = GenerationFacade()
    common = {"project": PROJECT, "model": MODEL, "prompt": PROMPT, "params": PARAMS,
              "consent": (token,), "client": client, "wait": False}

    # No approval at all: refused before any Runtime task exists.
    with pytest.raises(GenerationInputError) as unapproved:
        facade.script(path, **common)
    assert "approval_ref" in str(unapproved.value)

    reference = _approve(host_state, digest)
    # Code consent is separate from the approval: the approval alone admits nothing.
    with pytest.raises(GenerationInputError):
        facade.script(path, **{**common, "consent": ()}, approval_ref=reference)
    # An approval funding another project, location, prompt or model does not admit this request.
    for change in ({"vertex_project": "another-project"}, {"location": "europe-west4"},
                   {"prompt": "something else"}, {"params": {"seed": 8}}):
        with pytest.raises(GenerationInputError):
            facade.script(path, **{**common, **change}, approval_ref=reference)
    # An unpriced model and more than one call fail closed before any approval is even read.
    with pytest.raises(GenerationInputError):
        facade.script(path, **{**common, "model": "some-unpriced-model"}, approval_ref=reference)
    with pytest.raises(GenerationInputError):
        facade.script(path, **{**common, "max_calls": 2}, approval_ref=reference)

    assert client.admissions == []
    assert provider_posts == []


def _script_inputs(path: Path, **overrides: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """The inputs and publication intent a correct admission would carry."""
    spec = build_script_generation_spec(script=path, model=MODEL, prompt=PROMPT, params=PARAMS)
    intent = build_script_generation_intent(spec)
    digest = spec.script_snapshot.script_sha256
    inputs = {
        "script_source": spec.script_snapshot.source_bytes.decode("utf-8"),
        "script_sha256": digest, "provider": "vertex", "model": MODEL, "vertex_project": PROJECT,
        "prompt": PROMPT, "params_json": '{"seed":7}', "max_calls": 1, "placement": "machine",
        "location": VERTEX_DEFAULT_LOCATION, "approval_ref": "a" * 64,
        "consent": [script_code_consent_token(digest)], "project": PROJECT,
        "generation_intent": intent,
    }
    inputs.update(overrides)
    return inputs, intent


def test_invocation_admits_only_the_provenance_of_the_script_it_was_given(tmp_path):
    from astrid.sdk import invocation
    from astrid.sdk.exceptions import CapabilityValidationError

    path, digest = _script_file(tmp_path)
    client = AdmissionClient()

    def invoke(inputs):
        return invocation.invoke(SCRIPT_CAPABILITY_ID, kind="executor", project=PROJECT, client=client,
                                 inputs=inputs, wait=False)

    good, intent = _script_inputs(path)
    invoke(good)
    assert len(client.admissions) == 1  # control: the correct pairing is admitted

    forged_digest = "f" * 64
    forged = json.loads(json.dumps(intent))
    forged["metadata"]["provenance"]["script_sha256"] = forged_digest
    missing_provenance = json.loads(json.dumps(intent))
    del missing_provenance["metadata"]["provenance"]
    foreign_source = json.loads(json.dumps(intent))
    foreign_source["metadata"]["provenance"]["source"] = "managed_output"
    substituted_source = {**good, "script_source": SCRIPT_SOURCE + "# swapped after admission\n"}
    for label, inputs in {
        "forged provenance digest": {**good, "generation_intent": forged},
        "missing provenance": {**good, "generation_intent": missing_provenance},
        "foreign provenance source": {**good, "generation_intent": foreign_source},
        "source not hashing to its digest": substituted_source,
        "no source": {key: value for key, value in good.items() if key != "script_source"},
        "digest not naming the source": {**good, "script_sha256": forged_digest, "generation_intent": forged},
    }.items():
        with pytest.raises(CapabilityValidationError):
            invoke(inputs)
        assert len(client.admissions) == 1, label


# ---------------------------------------------------------------------------
# Code consent and the host approval, both fail-closed
# ---------------------------------------------------------------------------


def test_code_consent_must_name_exactly_these_bytes(tmp_path):
    _, digest = _script_file(tmp_path)
    required = script_code_consent_token(digest)
    assert require_script_code_consent((required,), digest) == required
    assert require_script_code_consent([required, "user_env"], digest) == required

    for given in ((), ("code",), ("user_env",), ("code=000000000000",),
                  (f"code={'f' * 12}",), (script_code_consent_token("0" * 64),)):
        with pytest.raises(ValueError) as caught:
            require_script_code_consent(given, digest)
        assert required in str(caught.value)


def _admit_fields(digest: str, reference: str, **overrides: Any) -> dict[str, Any]:
    fields = {
        "approval_ref": reference,
        "project_id": PROJECT,
        "provider_binding": script_provider_binding("vertex", GLOBAL_DESTINATION),
        "script_sha256": digest,
        "provider": "vertex",
        "model": MODEL,
        "destination": GLOBAL_DESTINATION,
        "vertex_project": PROJECT,
        "location": VERTEX_DEFAULT_LOCATION,
        "operation": OPERATION,
        "estimated_cost_usd_micros": COST,
        "max_calls": 1,
        "prompt": PROMPT,
        "params": PARAMS,
    }
    fields.update(overrides)
    return fields


def test_paid_admission_requires_both_consent_and_a_matching_approval(tmp_path, host_state):
    _, digest = _script_file(tmp_path)
    reference = _approve(host_state, digest)
    common = _admit_fields(digest, reference)
    transport = CountingTransport()
    # Consent names the bytes; the approval funds the request. Neither implies the other.
    for consent in ((), ("code",), ("code=000000000000",), ("user_env",)):
        with pytest.raises(HostError) as caught:
            admit_paid_script_call(consent=consent, **common)
        assert script_code_consent_token(digest) in str(caught.value)
    approved = admit_paid_script_call(consent=(script_code_consent_token(digest),), **common)
    assert (approved.account_id, approved.project_id) == (ACCOUNT, PROJECT)
    assert approved.request_sha256 == _request_digest(digest)
    assert transport.calls == 0

    # Consent alone never admits: a request the approval does not fund is refused.
    for label, change in {
        "model": {"model": "gemini-2.5-flash-image"},
        "vertex project": {"vertex_project": "another-project"},
        "location": {"location": "europe-west4"},
        "operation": {"operation": "v1beta1:streamGenerateContent"},
        "price": {"estimated_cost_usd_micros": COST - 1},
    }.items():
        with pytest.raises(HostError) as caught:
            admit_paid_script_call(consent=(script_code_consent_token(digest),), **{**common, **change})
        assert "differs from the approved" in str(caught.value), label

    # One approval funds one call, priced: neither a second call nor a missing price is admitted.
    for label, change, fragment in (
        ("two calls", {"max_calls": 2}, "exactly one call"),
        ("no price", {"estimated_cost_usd_micros": 0}, "positive estimated cost"),
    ):
        with pytest.raises(HostError) as caught:
            admit_paid_script_call(consent=(script_code_consent_token(digest),), **{**common, **change})
        assert fragment in str(caught.value), label
    assert transport.calls == 0


def test_missing_expired_tampered_or_overpriced_approvals_are_refused(tmp_path, host_state):
    _, digest = _script_file(tmp_path)
    binding = script_provider_binding("vertex", GLOBAL_DESTINATION)
    request = _request_digest(digest)
    transport = CountingTransport()

    # No such approval reference at all.
    with pytest.raises(HostError) as missing:
        _guard(tmp_path, transport, approval_ref="0" * 64, script_sha256=digest).call(VALID_PAYLOAD)
    assert "machine requires approved paid execution from the host" in str(missing.value)

    # Expired.
    expired_ref, _ = _issue_approval(
        host_state, request_sha256=request, provider_binding=binding, expires_in=-10)
    with pytest.raises(HostError) as expired:
        _guard(tmp_path, transport, approval_ref=expired_ref, script_sha256=digest).call(VALID_PAYLOAD)
    assert "expired" in str(expired.value)

    # Tampered: the record no longer hashes to the reference the host issued.
    tampered_ref, tampered = _issue_approval(
        host_state, request_sha256=request, provider_binding=binding)
    _write_private(_approval_directory(host_state) / f"{tampered_ref}.approval.json",
                   json.dumps({**tampered, "project_id": "someone-elses-project"}, sort_keys=True))
    with pytest.raises(HostError) as tampered_error:
        _guard(tmp_path, transport, approval_ref=tampered_ref, script_sha256=digest).call(VALID_PAYLOAD)
    assert "machine requires approved paid execution from the host" in str(tampered_error.value)

    # Over the approved ceiling in the record itself.
    over_ref, _ = _issue_approval(
        host_state, request_sha256=request, provider_binding=binding,
        max_usd_micros=100, costs=(1000, 0, 0, 0))
    with pytest.raises(HostError) as over:
        _guard(tmp_path, transport, approval_ref=over_ref, script_sha256=digest).call(VALID_PAYLOAD)
    assert "ceiling" in str(over.value)

    # A call whose own price ceiling is above the approved maximum.
    ceiling_ref, _ = _issue_approval(
        host_state, request_sha256=request, provider_binding=binding, max_usd_micros=COST - 1,
        costs=(100, 0, 0, 0))
    with pytest.raises(HostError) as estimated:
        _guard(tmp_path, transport, approval_ref=ceiling_ref, script_sha256=digest).call(VALID_PAYLOAD)
    assert "ceiling" in str(estimated.value)

    # Every one of those refusals happened before the provider boundary.
    assert transport.calls == 0


def test_a_paid_call_is_refused_for_any_other_project_model_destination_vertex_project_or_script(
    tmp_path, host_state
):
    path, digest = _script_file(tmp_path)
    reference = _approve(host_state, digest)

    refused = {
        "another project": {"project": "another-project"},
        "another model": {"model": "gemini-2.5-flash-image"},
        "another destination": {"destination": "europe-west4-aiplatform.googleapis.com:443"},
        "another vertex project": {"vertex_project": "someone-elses-vertex-project"},
        "another location": {"location": "europe-west4"},
        "another operation": {"operation": "v1beta1:streamGenerateContent"},
        "another price": {"estimated_cost_usd_micros": COST + 1},
        "another prompt": {"prompt": "something else"},
        "other params": {"params": {"seed": 8}},
    }
    for label, change in refused.items():
        transport = CountingTransport()
        with pytest.raises(HostError) as caught:
            _guard(tmp_path, transport, approval_ref=reference, script_sha256=digest, **change).call(
                VALID_PAYLOAD)
        assert "differs from the approved" in str(caught.value), label
        assert transport.calls == 0, label

    # A longer call bound is not a fundable request at all.
    transport = CountingTransport()
    with pytest.raises(HostError):
        _guard(tmp_path, transport, approval_ref=reference, script_sha256=digest, max_calls=3).call(
            VALID_PAYLOAD)
    assert transport.calls == 0

    # Substituted script bytes: consent for the new bytes is granted, the approval still refuses.
    substituted = SCRIPT_SOURCE.replace('job["prompt"]', '"constant"').encode("utf-8")
    path.write_bytes(substituted)
    new_digest = _digest(substituted)
    assert new_digest != digest
    transport = CountingTransport()
    with pytest.raises(HostError) as caught:
        _guard(tmp_path, transport, approval_ref=reference, script_sha256=new_digest).call(VALID_PAYLOAD)
    assert "differs from the approved" in str(caught.value)
    assert transport.calls == 0


def test_a_payload_that_multiplies_the_bill_is_refused_before_it_takes_the_submit_slot(tmp_path, host_state):
    _, digest = _script_file(tmp_path)
    reference = _approve(host_state, digest)
    transport = CountingTransport()
    guard = _guard(tmp_path, transport, approval_ref=reference, script_sha256=digest)

    multiplied = {"contents": [{"role": "user", "parts": [{"text": "x"}]}],
                  "generationConfig": {"candidateCount": 4}}
    with pytest.raises(HostError) as caught:
        guard.call(multiplied)
    assert "candidateCount must be exactly 1" in str(caught.value)
    with pytest.raises(HostError):
        guard.call({**VALID_PAYLOAD, "tools": [{"googleSearch": {}}]})
    assert transport.calls == 0

    # Neither refusal spent the approval: the same attempt can still make its one honest call,
    # and the validator injects the mandatory candidateCount/maxOutputTokens bounds.
    assert guard.call(VALID_PAYLOAD) == {"responseId": "call-1"}
    assert transport.calls == 1
    assert transport.payloads == [
        {**VALID_PAYLOAD, "generationConfig": {"candidateCount": 1, "maxOutputTokens": 2048}}
    ]


def test_one_approval_funds_exactly_one_paid_call(tmp_path, host_state):
    data = _image_bytes()
    _, digest = _script_file(tmp_path)
    reference = _approve(host_state, digest)
    mock = VertexMock(png=data)
    factory = LoopbackFactory(mock)
    broker, nonce, broker_token = _start_broker([GLOBAL_DESTINATION])
    transport = _transport(broker, nonce, broker_token, factory)
    try:
        guard = _guard(tmp_path, transport.post, approval_ref=reference, script_sha256=digest)
        response = guard.call(VALID_PAYLOAD)
        assert response["candidates"][0]["content"]["parts"][0]["inlineData"]["mimeType"] == "image/png"
        assert len(mock.requests) == 1

        # Replaying the same attempt, even through a fresh journal handle, never spends twice.
        replay = _guard(tmp_path, transport.post, approval_ref=reference, script_sha256=digest)
        with pytest.raises(HostError) as duplicate:
            replay.call(VALID_PAYLOAD)
        assert "refusing duplicate spend" in str(duplicate.value)
        assert len(mock.requests) == 1

        # Another attempt reusing the same approval is refused as already bound.
        second = _guard(tmp_path, transport.post, approval_ref=reference, script_sha256=digest,
                        task_id="task-2", attempt_id="attempt-2")
        with pytest.raises(HostError) as bound:
            second.call(VALID_PAYLOAD)
        assert "already bound" in str(bound.value)
        assert len(mock.requests) == 1

        # A second budget for the same attempt cannot buy a second submission either.
        other_reference, _ = _issue_approval(
            host_state, request_sha256=_request_digest(digest),
            provider_binding=script_provider_binding("vertex", GLOBAL_DESTINATION), expires_in=7200)
        assert other_reference != reference
        with pytest.raises(HostError):
            _guard(tmp_path, transport.post, approval_ref=other_reference, script_sha256=digest).call(
                VALID_PAYLOAD)
        assert len(mock.requests) == 1
        assert len(factory.calls) == 1
    finally:
        broker.stop()
        mock.stop()


def test_a_transport_failure_after_the_boundary_is_never_retried(tmp_path, host_state):
    _, digest = _script_file(tmp_path)
    reference = _approve(host_state, digest)
    factory = LoopbackFactory(error=ConnectionResetError(f"reset while sending {TOKEN}"))
    broker, nonce, broker_token = _start_broker([GLOBAL_DESTINATION])
    dead = _transport(broker, nonce, broker_token, factory)
    try:
        guard = _guard(tmp_path, dead.post, approval_ref=reference, script_sha256=digest)
        with pytest.raises(SubmissionUncertain) as uncertain:
            guard.call(VALID_PAYLOAD)
        assert "VertexTransportError" in str(uncertain.value)
        assert TOKEN not in str(uncertain.value)

        # The attempt stays uncertain forever: nothing here can prove the provider did not accept it.
        replay = _guard(tmp_path, dead.post, approval_ref=reference, script_sha256=digest)
        with pytest.raises(SubmissionUncertain) as uncertain_again:
            replay.call(VALID_PAYLOAD)
        assert "no durable completion" in str(uncertain_again.value)
        assert len(factory.calls) == 1  # no retry, no second attempt at the wire
    finally:
        broker.stop()


# ---------------------------------------------------------------------------
# Brokered transport policy and redaction
# ---------------------------------------------------------------------------


def _broker_request(
    method_line: str, headers: list[str], *, body: bytes = b"",
) -> bytes:
    return (method_line + "\r\n" + "".join(f"{header}\r\n" for header in headers) + "\r\n").encode("ascii") + body


def test_the_broker_enforces_route_credentials_framing_and_exact_paths(tmp_path, host_state):
    mock = VertexMock(png=_image_bytes())
    route = f"http://127.0.0.1:{mock.port}{MODEL_PATH}"
    broker, nonce, token = _start_broker([route])
    url = route
    auth = f"Proxy-Authorization: Bearer {token}"
    body = json.dumps(VALID_PAYLOAD).encode("utf-8")
    length = f"Content-Length: {len(body)}"
    try:
        # Control: the exact admitted path with the right credential and a single Content-Length passes.
        status, _ = _raw_exchange(broker, _broker_request(f"POST {url} HTTP/1.1", [auth, length], body=body))
        assert status == 200
        assert len(mock.requests) == 1
        assert mock.requests[0]["body"] == body
        # The proxy credential is the broker's: it is never forwarded upstream.
        assert "proxy-authorization" not in mock.requests[0]["headers"]

        forwarded = len(mock.requests)
        refusals = {
            "missing proxy credential": (407, _broker_request(f"POST {url} HTTP/1.1", [length], body=body)),
            "wrong proxy credential": (407, _broker_request(
                f"POST {url} HTTP/1.1", ["Proxy-Authorization: Bearer wrong", length], body=body)),
            "wrong proxy scheme": (407, _broker_request(
                f"POST {url} HTTP/1.1", [f"Proxy-Authorization: Basic {token}", length], body=body)),
            "duplicate Content-Length": (400, _broker_request(
                f"POST {url} HTTP/1.1", [auth, length, "Content-Length: 0"], body=body)),
            "Transfer-Encoding": (400, _broker_request(
                f"POST {url} HTTP/1.1", [auth, "Transfer-Encoding: chunked"], body=b"0\r\n\r\n")),
            "Transfer-Encoding with Content-Length": (400, _broker_request(
                f"POST {url} HTTP/1.1", [auth, length, "Transfer-Encoding: chunked"], body=body)),
            "non-numeric Content-Length": (400, _broker_request(
                f"POST {url} HTTP/1.1", [auth, "Content-Length: 1e3"], body=body)),
            "wrong path": (403, _broker_request(
                f"POST http://127.0.0.1:{mock.port}/v1beta1/projects/other/locations/global/publishers/google"
                f"/models/{MODEL}:generateContent HTTP/1.1", [auth, length], body=body)),
            "wrong query": (403, _broker_request(
                f"POST {url}?alt=sse HTTP/1.1", [auth, length], body=body)),
            "wrong host": (403, _broker_request(
                f"POST http://127.0.0.2:{mock.port}{MODEL_PATH} HTTP/1.1", [auth, length], body=body)),
            "CONNECT without credential": (407, _broker_request(
                "CONNECT aiplatform.googleapis.com:443 HTTP/1.1", [])),
            "CONNECT to a foreign destination": (403, _broker_request(
                "CONNECT evil.example.com:443 HTTP/1.1", [auth])),
        }
        for label, (expected, request) in refusals.items():
            status, _ = _raw_exchange(broker, request)
            assert status == expected, (label, status)
        # Nothing refused above ever reached the provider.
        assert len(mock.requests) == forwarded

        details = " ".join(event["detail"] for event in broker.evidence())
        for marker in ("missing-proxy-auth", "duplicate-header", "transfer-encoding", "invalid-content-length"):
            assert marker in details, marker
        assert "allowed=false" in details
    finally:
        broker.stop()
        mock.stop()


def test_the_broker_refuses_a_handshake_it_did_not_issue(tmp_path, host_state):
    mock = VertexMock(png=_image_bytes())
    factory = LoopbackFactory(mock)
    broker, nonce, token = _start_broker([GLOBAL_DESTINATION])
    transport = _transport(broker, nonce, token, factory, broker_token="not-the-broker-token")
    try:
        with pytest.raises(VertexTransportError) as caught:
            transport.post(VALID_PAYLOAD)
        assert caught.value.code == "vertex_broker_handshake"
        assert mock.requests == []
        assert factory.calls == []
    finally:
        broker.stop()
        mock.stop()


def test_the_production_tunnel_presents_the_route_credential_and_only_reaches_the_admitted_destination(
    tmp_path, host_state
):
    # No connection factory: this is the real HTTPS-through-the-broker path. The broker admits
    # the global destination only, so a regional request is refused at CONNECT, offline.
    broker, nonce, token = _start_broker([GLOBAL_DESTINATION])
    regional_url = vertex_generate_content_url(project=PROJECT, model=MODEL, location="europe-west4")
    transport = _transport(
        broker, nonce, token, None, url=regional_url,
        destination=vertex_destination_for_location("europe-west4"))
    try:
        with pytest.raises(VertexTransportError) as caught:
            transport.post(VALID_PAYLOAD)
        assert caught.value.code == "vertex_transport_failed"
        events = broker.evidence()
        # The credential was accepted (no proxy-auth rejection) and the route itself was refused.
        assert not [event for event in events if event["kind"] == "rejected"]
        assert [event["detail"] for event in events if event["kind"] == "route"] == [
            "tcp://europe-west4-aiplatform.googleapis.com:443|allowed=false"]
        assert TOKEN not in str(caught.value)
    finally:
        broker.stop()


def test_the_transport_refuses_plaintext_redirects_and_foreign_destinations(tmp_path, host_state):
    mock = VertexMock(png=_image_bytes(), status=302, body=b"")
    factory = LoopbackFactory(mock)
    broker, nonce, token = _start_broker([GLOBAL_DESTINATION])
    try:
        redirecting = _transport(broker, nonce, token, factory)
        with pytest.raises(VertexTransportError) as redirect:
            redirecting.post(VALID_PAYLOAD)
        assert redirect.value.code == "vertex_redirect_refused"
        assert "302" in str(redirect.value)
        assert len(factory.calls) == 1

        https_url = vertex_generate_content_url(project=PROJECT, model=MODEL)
        assert https_url.startswith("https://aiplatform.googleapis.com/")
        for url, destination, code in (
            (https_url, vertex_destination_for_location("europe-west4"), "vertex_destination_refused"),
            (f"http://aiplatform.googleapis.com{MODEL_PATH}", GLOBAL_DESTINATION, "vertex_url_refused"),
            (f"http://127.0.0.1:{mock.port}{MODEL_PATH}", f"127.0.0.1:{mock.port}", "vertex_url_refused"),
            ("https://aiplatform.googleapis.com/v1beta1/generate", GLOBAL_DESTINATION, "vertex_url_refused"),
            (f"{https_url}?alt=json", GLOBAL_DESTINATION, "vertex_url_refused"),
            (f"https://evil.example.com{MODEL_PATH}", GLOBAL_DESTINATION, "vertex_destination_refused"),
        ):
            refusing = _transport(broker, nonce, token, factory, url=url, destination=destination)
            with pytest.raises(VertexTransportError) as caught:
                refusing.post(VALID_PAYLOAD)
            assert caught.value.code == code, (url, caught.value.code)

        # A broker that is not the admitted loopback one is refused before any socket.
        unbrokered = VertexScriptTransport(
            url=https_url, expected_destination=GLOBAL_DESTINATION,
            broker_endpoint="https://broker.example.com",
            broker_auth_token=token, admission_digest="d" * 64, nonce=nonce,
            token_provider=lambda: VertexAccessToken(TOKEN, "explicit"), _http_client_factory=factory)
        with pytest.raises(VertexTransportError) as broker_err:
            unbrokered.post(VALID_PAYLOAD)
        assert broker_err.value.code == "vertex_broker_missing"
        # No handshake material, no request.
        incomplete = VertexScriptTransport(
            url=https_url, expected_destination=GLOBAL_DESTINATION, broker_endpoint=broker.endpoint,
            token_provider=lambda: VertexAccessToken(TOKEN, "explicit"), _http_client_factory=factory)
        with pytest.raises(VertexTransportError) as unauthenticated:
            incomplete.post(VALID_PAYLOAD)
        assert unauthenticated.value.code == "vertex_broker_auth_missing"
        # Only the redirecting control request ever left through the factory.
        assert len(factory.calls) == 1
    finally:
        broker.stop()
        mock.stop()


def test_the_transport_redacts_the_token_from_every_message(tmp_path, host_state):
    echo = json.dumps({"error": {"code": 401, "message": f"invalid credential {TOKEN} for this project"}}).encode()
    mock = VertexMock(status=500, body=echo)
    factory = LoopbackFactory(mock)
    broker, nonce, token = _start_broker([GLOBAL_DESTINATION])
    # No token provider: the host acquires its own credential from the environment.
    transport = _transport(broker, nonce, token, factory, token_provider=None)
    try:
        with pytest.raises(VertexTransportError) as caught:
            transport.post(VALID_PAYLOAD)
    finally:
        broker.stop()
        mock.stop()

    error = caught.value
    assert error.code == "vertex_http_error"
    assert TOKEN not in str(error)
    assert TOKEN not in repr(error)
    assert TOKEN not in json.dumps(error.to_envelope())
    assert TOKEN not in str(error.state_snapshot)
    assert "[REDACTED]" in str(error)
    assert len(mock.requests) == 1
    assert mock.requests[0]["headers"]["authorization"] == f"Bearer {TOKEN}"


def test_vertex_credentials_and_the_backend_descriptor_are_wired(tmp_path, host_state, monkeypatch):
    from astrid.core.contracts.scoped_config import SCOPE_REGISTRY, ScopeRequest
    from astrid.core.generation.backends.registry import load_default_generation_backend_registry
    from astrid.core.util.credentials_scope import CredentialsScope

    assert CredentialsScope.get_local("vertex") == TOKEN
    assert SCOPE_REGISTRY.is_registered("credentials.vertex")
    resolved = SCOPE_REGISTRY.resolve("credentials.vertex", ScopeRequest(env={"GOOGLE_CLOUD_ACCESS_TOKEN": TOKEN}))
    assert resolved is not None and resolved.value == TOKEN

    acquired = acquire_vertex_access_token()
    assert acquired.token == TOKEN
    assert TOKEN not in repr(acquired)  # the value is never rendered

    monkeypatch.delenv("GOOGLE_CLOUD_ACCESS_TOKEN", raising=False)
    with pytest.raises(AstridError):
        CredentialsScope.get_local("vertex")
    with pytest.raises(AstridError) as missing:
        acquire_vertex_access_token()
    assert "No Vertex access token is available" in str(missing.value)

    monkeypatch.setenv("GOOGLE_CLOUD_ACCESS_TOKEN", TOKEN)
    assert resolve_vertex_project() == PROJECT
    assert resolve_vertex_project(explicit="explicit-project") == "explicit-project"
    for name in ("GOOGLE_CLOUD_PROJECT", "VERTEX_PROJECT", "GCLOUD_PROJECT"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(AstridError) as unset:
        resolve_vertex_project()
    assert "Vertex project is not configured" in str(unset.value)

    descriptor = load_default_generation_backend_registry().get_descriptor("vertex")
    assert descriptor.backend_id == "vertex"
    assert descriptor.managed is True  # a managed operation, not a catalog backend
    assert descriptor.operations is not None
    assert descriptor.operations.provider == "vertex"
    assert descriptor.operations.credential == "GOOGLE_CLOUD_ACCESS_TOKEN"
    assert descriptor.operations.destinations == (GLOBAL_DESTINATION,)
    assert descriptor.placement.schema == "astrid.generation-placement.v1"
    assert descriptor.placement.default in descriptor.placement.supported
    backend = descriptor.create()
    with pytest.raises(AstridError) as script_only:
        backend.generate(None, "image", {}, tmp_path)
    assert "runs only through a generated script" in str(script_only.value)

    assert vertex_destination_for_location() == GLOBAL_DESTINATION
    assert vertex_destination_for_location("europe-west4") == "europe-west4-aiplatform.googleapis.com:443"
    with pytest.raises(ValueError):
        vertex_destination_for_location("not a location")

    # The manifest declares the same binding, destination policy and single output port.
    from astrid.core.pack.manifest import load_manifest_mapping

    manifest = load_manifest_mapping(REPO_ROOT / "astrid" / "packs" / "generation" / "pack.yaml")
    action = manifest["actions"]["generate_script"]
    assert "credentials.vertex" in action["scoped_configs"]
    assert action["metadata"]["api_provider"] == "vertex"
    assert action["metadata"]["generation_publication"]["output_port"] == SCRIPT_OUTPUT_PORT
    assert action["metadata"]["network_policy"]["allowed_destinations"] == [GLOBAL_DESTINATION]
    assert action["metadata"]["network_policy"]["allow_redirects"] is False
    assert [output["name"] for output in action["outputs"]] == [SCRIPT_OUTPUT_PORT, "image_manifest"]
    inputs = {port["name"]: port for port in action["inputs"]}
    assert "script_path" not in inputs
    for required in ("script_source", "script_sha256", "provider", "model", "vertex_project",
                     "approval_ref", "consent"):
        assert inputs[required]["required"] is True, required


# ---------------------------------------------------------------------------
# CLI wiring
# ---------------------------------------------------------------------------


def test_cli_dry_run_prints_the_exact_binding_as_json_and_never_opens_a_runtime(
    tmp_path, host_state, capsys, monkeypatch
):
    from astrid.core.generation import cli

    def forbidden():
        raise AssertionError("a preview must stay offline")

    monkeypatch.setattr(cli, "_open_client", forbidden)
    path, digest = _script_file(tmp_path)
    code = cli.main([
        "script", str(path),
        "--project", PROJECT,
        "--provider", "vertex",
        "--model", MODEL,
        "--prompt", PROMPT,
        "--params", json.dumps(PARAMS),
        "--max-calls", "1",
        "--placement", "machine",
        "--dry-run",
        "--json",
    ])
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["dry_run"] is True
    assert payload["script_sha256"] == digest
    assert payload["code_consent_token"] == f"code={digest[:12]}"
    assert payload["request_sha256"] == _request_digest(digest)
    assert payload["provider_binding"] == script_provider_binding("vertex", GLOBAL_DESTINATION)
    assert payload["destination"] == GLOBAL_DESTINATION
    assert payload["vertex_project"] == PROJECT
    assert payload["operation"] == OPERATION
    assert payload["estimated_cost_usd_micros"] == COST
    effect = payload["settlement_effect"]
    assert effect["effect_type"] == "generation.publish_v1"
    assert effect["target_id"] == PROJECT
    assert effect["payload"]["generation_type"] == SCRIPT_CAPABILITY_ID
    assert effect["payload"]["metadata"]["provenance"] == {"source": SCRIPT_PROVENANCE_SOURCE,
                                                           "script_sha256": digest}
    # Nothing ran: no output directory, no provider request.
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize("no_wait", [False, True])
def test_cli_run_opens_one_runtime_client_and_delivers_only_when_it_waits(
    tmp_path, host_state, capsys, monkeypatch, no_wait
):
    from astrid.core.generation import cli, delivery

    path, digest = _script_file(tmp_path)
    events: list[tuple[str, Any]] = []
    client = SimpleNamespace(name="runtime-client")

    class Opened:
        def __enter__(self):
            events.append(("open", None))
            return client

        def __exit__(self, *exc):
            events.append(("close", None))
            return False

    class Facade:
        def script(self, script, **kwargs):
            events.append(("script", kwargs))
            return {"task_id": "task-1", "script_sha256": digest}

    def deliver(result, *, client, out, project=None, output=None):
        events.append(("deliver", (result, client, out, project)))
        return {**result, "image_paths": [str(tmp_path / "out" / "output.png")]}

    monkeypatch.setattr(cli, "_open_client", lambda: Opened())
    monkeypatch.setattr(cli, "_generate_facade", lambda: Facade())
    monkeypatch.setattr(delivery, "deliver_generation", deliver)

    argv = ["script", str(path), "--project", PROJECT, "--model", MODEL, "--out", str(tmp_path / "out"),
            "--approval-ref", "a" * 64, "--consent", script_code_consent_token(digest), "--json"]
    assert cli.main(argv + (["--no-wait"] if no_wait else [])) == 0
    payload = json.loads(capsys.readouterr().out)

    names = [name for name, _ in events]
    assert names[0] == "open" and names[-1] == "close" and names.count("open") == 1
    kwargs = next(value for name, value in events if name == "script")
    assert kwargs["client"] is client
    assert kwargs["wait"] is (not no_wait)
    assert kwargs["dry_run"] is False
    if no_wait:
        assert "deliver" not in names
        assert "image_paths" not in payload
    else:
        delivered = next(value for name, value in events if name == "deliver")
        assert delivered[1] is client and delivered[2] == str(tmp_path / "out") and delivered[3] == PROJECT
        assert payload["image_paths"] == [str(tmp_path / "out" / "output.png")]


def test_cli_refuses_bad_input_before_anything_runs(tmp_path, host_state, capsys, monkeypatch):
    from astrid.core.generation import cli

    path, digest = _script_file(tmp_path)
    runtime = AdmissionClient()

    class Opened:
        def __enter__(self):
            return runtime

        def __exit__(self, *exc):
            return False

    monkeypatch.setattr(cli, "_open_client", lambda: Opened())

    # Malformed parameters and a call bound below one are usage errors.
    with pytest.raises(SystemExit) as params:
        cli.main(["script", str(path), "--model", MODEL, "--params", "not-json"])
    assert params.value.code == 2
    with pytest.raises(SystemExit) as calls:
        cli.main(["script", str(path), "--model", MODEL, "--max-calls", "0"])
    assert calls.value.code == 2
    capsys.readouterr()

    # A refusal reported as JSON keeps the exit code non-zero and names the way out.
    code = cli.main([
        "script", str(path), "--project", PROJECT, "--model", MODEL, "--json",
    ])
    assert code == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "blocked"
    assert payload["issues"], payload
    messages = " ".join(str(issue.get("message", "")) for issue in payload["issues"])
    assert "code consent" in messages
    assert payload["fixes"], payload

    # Without --json the same refusal is a raised, typed error rather than a silent success.
    with pytest.raises(AstridError) as raised:
        cli.main(["script", str(path), "--project", PROJECT, "--model", MODEL])
    assert "code consent" in str(raised.value)
    assert script_code_consent_token(digest) in json.dumps(raised.value.readiness, default=str)

    # An unpriced model is refused before any approval is read or task admitted.
    capsys.readouterr()
    with pytest.raises(AstridError):
        cli.main(["script", str(path), "--project", PROJECT, "--model", "some-unpriced-model",
                  "--consent", script_code_consent_token(digest), "--approval-ref", "a" * 64])
    assert runtime.admissions == []


# ---------------------------------------------------------------------------
# Host execution: trusted process, host-owned custody
# ---------------------------------------------------------------------------


def _admitted_job(path: Path, host_state: Path, *, approve: bool = True, **overrides: Any):
    """Admit through the real facade and return the captured request, its inputs and the approval."""
    from astrid.sdk.generation import GenerationFacade

    digest = _digest(path.read_bytes())
    request_changes = {key: overrides[key] for key in ("prompt", "params") if key in overrides}
    reference = _approve(host_state, digest, **request_changes) if approve else None
    client = AdmissionClient()
    kwargs: dict[str, Any] = {"project": PROJECT, "model": MODEL, "prompt": PROMPT, "params": PARAMS}
    kwargs.update(overrides)
    if reference is not None:
        kwargs["approval_ref"] = reference
    GenerationFacade().script(
        path, consent=(script_code_consent_token(digest),), client=client, wait=False, **kwargs)
    assert len(client.admissions) == 1
    request = client.admissions[0]
    return request, dict(request["spec"]["inputs"]), reference


def _host_broker(inputs: Mapping[str, Any]):
    from astrid.core.execution.script_host import script_vertex_destination

    broker, nonce, token = _start_broker([script_vertex_destination(inputs)])
    context = SimpleNamespace(broker=broker, policy={"proxy": broker.endpoint}, auth_token=token)
    return broker, context


@pytest.mark.darwin_native
def test_production_shaped_generic_host_script_execution_and_settlement(tmp_path, host_state):
    from astrid.core._shared.result_manifest import harvest_staged_outputs, validate_result_manifest
    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.core.execution.script_runner import SANDBOX_BACKEND_MACOS

    # 1. The default registry, beta matrix and census admit generate_script as an executable, ready action.
    host = GenericPackHost(pack_roots=[REPO_ROOT / "astrid" / "packs"], attempt_root=tmp_path / "attempts")
    host.discover()
    host.preflight()
    record = host.capabilities[SCRIPT_CAPABILITY_ID]
    assert record.matrix["disposition"] in {"required", "optional"}
    assert record.ready, getattr(record, "readiness", None)
    assert host.stale_matrix_entries == ()

    # 2. Admit the example script through the real SDK boundary; capture exactly what Runtime would hold.
    data = _image_bytes((16, 12))
    sha = _digest(EXAMPLE_SCRIPT.read_bytes())
    request, inputs, reference = _admitted_job(
        EXAMPLE_SCRIPT, host_state, prompt="A greenhouse floating above Lisbon", params={})
    assert request["capability"] == SCRIPT_CAPABILITY_ID
    assert "script_path" not in inputs and inputs["script_sha256"] == sha
    assert request["generation_intent"]["metadata"]["provenance"] == {
        "source": SCRIPT_PROVENANCE_SOURCE, "script_sha256": sha}
    effect = request["settlement_effect"]
    assert effect["effect_type"] == "generation.publish_v1" and effect["target_id"] == PROJECT
    assert effect["payload"]["metadata"]["provenance"] == {"source": SCRIPT_PROVENANCE_SOURCE,
                                                           "script_sha256": sha}
    identity = {"project_id": PROJECT, "task_id": "task-e2e-1", "attempt_id": "attempt-e2e-1", "fence": 3,
                "generation_intent": request["generation_intent"], "expected_effect": effect}

    # 3. Execute the admitted task in the trusted host process: real broker, journal, approval, sandbox.
    mock = VertexMock(png=data)
    factory = LoopbackFactory(mock)
    host._script_http_client_factory = factory
    host._script_token_provider = lambda: VertexAccessToken(TOKEN, "synthetic")
    custody: list[tuple[str, int, bool]] = []
    track, untrack = host._track_process, host._untrack_process
    host._track_process = lambda process: (custody.append(("track", process.pid, process.returncode is None)), track(process))[1]
    host._untrack_process = lambda process: (custody.append(("untrack", process.pid, process.returncode is None)), untrack(process))[1]
    broker, context = _host_broker(inputs)
    output_root = tmp_path / "out"
    try:
        outcome = host._run_script_job(
            record, inputs, output_root, tmp_path / "attempts", network_broker=context,
            managed_identity=identity)
        # The host held the real confined child while it ran and released it only once it had exited.
        assert custody == [("track", outcome.process_id, True), ("untrack", outcome.process_id, False)]
        assert outcome.returncode == 0 and outcome.process_id > 0 and outcome.process_id != os.getpid()
        assert outcome.output_root == output_root
        assert outcome.payload["sandbox_backend"] == SANDBOX_BACKEND_MACOS
        assert outcome.payload["calls_made"] == 1
        assert outcome.payload["script_sha256"] == sha

        # The provider saw exactly one authenticated, bounded generateContent request.
        assert len(mock.requests) == 1 and len(factory.calls) == 1
        sent = mock.requests[0]
        assert sent["path"] == MODEL_PATH
        assert sent["headers"]["authorization"] == f"Bearer {TOKEN}"
        assert json.loads(sent["body"])["contents"][0]["parts"][0]["text"] == "A greenhouse floating above Lisbon"
        handshakes = [event for event in broker.evidence() if event["kind"] == "handshake"]
        assert handshakes and all("allowed=true" in event["detail"] for event in handshakes)

        # 4. The canonical manifest is harvestable by the real harvester and names the verified PNG.
        manifest_path = output_root / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        image_files = [entry.name for entry in output_root.iterdir() if entry.name != "manifest.json"]
        assert image_files == ["output.png"]
        assert (output_root / "output.png").read_bytes() == data
        assert manifest["outputs"] == [{
            "name": "generated_images", "path": "output.png", "content_hash": f"sha256:{_digest(data)}",
            "bytes": len(data), "ordinal": 0, "role": "result", "is_primary": True,
            "media_type": "image/png", "width": 16, "height": 12}]
        assert manifest["provenance"] == {"source": SCRIPT_PROVENANCE_SOURCE, "script_sha256": sha}
        assert TOKEN not in manifest_path.read_text(encoding="utf-8")
        validate_result_manifest(manifest, staging_root=output_root)
        harvested = harvest_staged_outputs(output_root, definition=record.definition, require=True)
        assert len(harvested) == 1
        output = harvested[0]
        assert output["name"] == "generated_images"
        assert Path(output["path"]).read_bytes() == data
        assert output["content_hash"] == f"sha256:{_digest(data)}"
        assert output["ordinal"] == 0 and output["role"] == "result" and output["is_primary"] is True
        assert output["media_type"] == "image/png"

        # 5. Replaying the same approval spends nothing: the host refuses and the provider hears nothing.
        replay_root = tmp_path / "replay-out"
        with pytest.raises(HostError) as duplicate:
            host._run_script_job(
                record, inputs, replay_root, tmp_path / "attempts", network_broker=context,
                managed_identity=identity)
        assert "refusing duplicate spend" in str(duplicate.value)
        assert len(mock.requests) == 1 and len(factory.calls) == 1
        assert not (replay_root / "manifest.json").exists()

        # An ambiguous transport failure on a fresh, separately approved request is never retried.
        _, flaky_inputs, _ = _admitted_job(
            EXAMPLE_SCRIPT, host_state, prompt="a second, separately approved request", params={})
        flaky_identity = {**identity, "task_id": "task-e2e-2", "attempt_id": "attempt-e2e-2"}
        flaky = LoopbackFactory(error=ConnectionResetError("reset after the request left"))
        host._script_http_client_factory = flaky
        for _ in range(2):
            with pytest.raises(SubmissionUncertain):
                host._run_script_job(
                    record, flaky_inputs, tmp_path / "flaky-out", tmp_path / "attempts",
                    network_broker=context, managed_identity=flaky_identity)
        assert len(flaky.calls) == 1  # the second run found the uncertain submission and went nowhere
        assert len(mock.requests) == 1
        assert not (tmp_path / "flaky-out" / "manifest.json").exists()
    finally:
        broker.stop()
        mock.stop()


def test_the_host_refuses_forged_or_unapproved_work_before_any_provider_contact(tmp_path, host_state):
    path, digest = _script_file(tmp_path)
    request, inputs, reference = _admitted_job(path, host_state)
    intent = request["generation_intent"]
    identity = {"project_id": PROJECT, "task_id": "task-1", "attempt_id": "attempt-1", "fence": 1,
                "generation_intent": intent, "expected_effect": request["settlement_effect"]}
    mock = VertexMock(png=_image_bytes())
    factory = LoopbackFactory(mock)
    broker, context = _host_broker(inputs)

    def run(job_inputs=inputs, job_identity=identity, root="out"):
        return execute_host_script_job(
            project_id=job_identity["project_id"], task_id=job_identity["task_id"],
            attempt_id=job_identity["attempt_id"], fence=job_identity["fence"], inputs=job_inputs,
            output_root=tmp_path / root, broker_endpoint=context.policy["proxy"],
            broker_auth_token=context.auth_token, admission_digest=broker.expected_admission_digest,
            nonce=broker.expected_nonce, generation_intents=(job_identity["generation_intent"],),
            expected_effects=(job_identity["expected_effect"],), attempt_root=tmp_path / "attempts", token_provider=lambda: VertexAccessToken(TOKEN, "synthetic"),
            http_client_factory=factory)

    forged_intent = json.loads(json.dumps(intent))
    forged_intent["metadata"]["provenance"]["script_sha256"] = "f" * 64
    try:
        refusals = {
            "no approval": {k: v for k, v in inputs.items() if k != "approval_ref"},
            "malformed approval": {**inputs, "approval_ref": "not-a-digest"},
            "unknown approval": {**inputs, "approval_ref": "0" * 64},
            "no consent": {**inputs, "consent": []},
            "another vertex project": {**inputs, "vertex_project": "someone-elses-project"},
            "another location": {**inputs, "location": "europe-west4"},
            "another model": {**inputs, "model": "gemini-2.5-flash-image"},
            "two calls": {**inputs, "max_calls": 2},
            "an unpriced model": {**inputs, "model": "some-unpriced-model"},
            "substituted source": {**inputs, "script_source": inputs["script_source"] + "\n# changed\n"},
            "another project": {**inputs, "project": "another-project"},
        }
        for label, changed in refusals.items():
            with pytest.raises((HostError, ValueError)):
                run(changed)
            assert mock.requests == [] and factory.calls == [], label
        with pytest.raises(HostError) as provenance:
            run(job_identity={**identity, "generation_intent": forged_intent})
        assert "provenance" in str(provenance.value)
        with pytest.raises(HostError):
            run(job_identity={**identity, "fence": 0})
        assert mock.requests == [] and factory.calls == []
        assert not (tmp_path / "out" / "manifest.json").exists()
    finally:
        broker.stop()
        mock.stop()


@pytest.mark.darwin_native
def test_a_script_that_tries_to_multiply_the_bill_never_takes_the_submit_slot(tmp_path, host_state):
    path, digest = _script_file(tmp_path, MULTIPLYING_SCRIPT)
    request, inputs, reference = _admitted_job(path, host_state)
    identity = {"project_id": PROJECT, "task_id": "task-1", "attempt_id": "attempt-1", "fence": 1,
                "generation_intent": request["generation_intent"], "expected_effect": request["settlement_effect"]}
    mock = VertexMock(png=_image_bytes())
    factory = LoopbackFactory(mock)
    broker, context = _host_broker(inputs)
    try:
        with pytest.raises(HostError) as caught:
            execute_host_script_job(
                project_id=PROJECT, task_id="task-1", attempt_id="attempt-1", fence=1, inputs=inputs,
                output_root=tmp_path / "out", broker_endpoint=context.policy["proxy"],
                broker_auth_token=context.auth_token, admission_digest=broker.expected_admission_digest,
                nonce=broker.expected_nonce, generation_intents=(identity["generation_intent"],),
                expected_effects=(identity["expected_effect"],), attempt_root=tmp_path / "attempts", token_provider=lambda: VertexAccessToken(TOKEN, "synthetic"),
                http_client_factory=factory)
        assert "candidateCount" in str(caught.value)
        assert mock.requests == [] and factory.calls == []
        assert not (tmp_path / "out" / "manifest.json").exists()
    finally:
        broker.stop()
        mock.stop()


# ---------------------------------------------------------------------------
# Out-of-envelope requests never reserve, spend or reach a provider
# ---------------------------------------------------------------------------


def _journal_rows() -> int:
    """Total durable rows the machine-attempt journal holds (zero when it was never written)."""
    import sqlite3

    from astrid.core.execution.machine_attempts import journal_directory

    path = journal_directory() / "attempts.sqlite3"
    if not path.exists():
        return 0
    database = sqlite3.connect(path)
    try:
        tables = [row[0] for row in database.execute("select name from sqlite_master where type = 'table'")]
        return sum(database.execute(f'select count(*) from "{table}"').fetchone()[0] for table in tables)
    finally:
        database.close()


@pytest.mark.parametrize("label, payload", [
    ("4K image", {**VALID_PAYLOAD, "generationConfig": {"imageConfig": {"imageSize": "4K"}}}),
    ("inline blob", {"contents": [{"role": "user", "parts": [
        {"inlineData": {"mimeType": "image/png", "data": "AAAA"}}]}]}),
    ("four candidates", {**VALID_PAYLOAD, "generationConfig": {"candidateCount": 4}}),
    ("unbounded output tokens", {**VALID_PAYLOAD, "generationConfig": {"maxOutputTokens": 100_000}}),
    ("unknown top-level key", {**VALID_PAYLOAD, "tools": [{"googleSearch": {}}]}),
])
def test_an_out_of_envelope_payload_is_refused_before_any_reservation(tmp_path, host_state, label, payload):
    _, digest = _script_file(tmp_path)
    reference = _approve(host_state, digest)
    transport = CountingTransport()
    guard = _guard(tmp_path, transport, approval_ref=reference, script_sha256=digest)

    with pytest.raises(HostError):
        guard.call(payload)
    assert transport.calls == 0, label
    assert _journal_rows() == 0, label  # no slot was taken: the approval is still whole

    inside = {**VALID_PAYLOAD, "generationConfig": {
        "imageConfig": {"imageSize": "1K"}, "candidateCount": 1, "maxOutputTokens": 2048}}
    assert guard.call(inside) == {"responseId": "call-1"}
    assert transport.calls == 1


# ---------------------------------------------------------------------------
# Canonical project identity
# ---------------------------------------------------------------------------

SLUG = "film-slug"
CANONICAL = "01JSCRIPTCANONICALPROJECT"


class ProjectClient(AdmissionClient):
    """An admission client whose Runtime also resolves project references."""

    def __init__(self, rows: Mapping[str, Mapping[str, Any]]) -> None:
        super().__init__()
        self.rows = dict(rows)
        self.lookups: list[str] = []
        self.projects = SimpleNamespace(show=self._show)

    def _show(self, ref: str) -> Any:
        self.lookups.append(ref)
        row = self.rows.get(ref)
        if row is None:
            return SimpleNamespace(ok=False, data=None, error=SimpleNamespace(code="not_found", message="no such project"))
        return SimpleNamespace(ok=True, data=dict(row), error=None)


def test_a_project_slug_resolves_to_its_canonical_id_for_admission_approval_and_the_host(tmp_path, host_state, monkeypatch):
    from astrid.core.execution import machine_host
    from astrid.sdk.generation import GenerationFacade

    path, digest = _script_file(tmp_path)
    token = script_code_consent_token(digest)
    client = ProjectClient({SLUG: {"project_id": CANONICAL, "slug": SLUG}})
    common = dict(model=MODEL, prompt=PROMPT, params=PARAMS, consent=(token,), client=client, wait=False)

    # An approval bound to the slug funds nothing: paid admission is judged on the canonical id.
    slug_reference, _ = _issue_approval(
        host_state, request_sha256=_request_digest(digest), project_id=SLUG,
        provider_binding=script_provider_binding("vertex", GLOBAL_DESTINATION))
    from astrid.sdk.generation import GenerationInputError

    with pytest.raises(GenerationInputError):
        GenerationFacade().script(path, project=SLUG, approval_ref=slug_reference, **common)
    assert client.admissions == []

    reference, _ = _issue_approval(
        host_state, request_sha256=_request_digest(digest), project_id=CANONICAL,
        provider_binding=script_provider_binding("vertex", GLOBAL_DESTINATION), expires_in=7200)
    GenerationFacade().script(path, project=SLUG, approval_ref=reference, **common)
    assert client.lookups[-1] == SLUG
    request = client.admissions[0]
    inputs = dict(request["spec"]["inputs"])
    assert inputs["project"] == CANONICAL
    assert request["settlement_effect"]["target_id"] == CANONICAL

    # The host, keyed by the claimed canonical project, accepts the same admitted inputs: it reaches the run stage.
    class Reached(Exception):
        pass

    def stop_at_run(**kwargs):
        raise Reached

    monkeypatch.setattr(script_host, "run_isolated_script", stop_at_run)
    broker, context = _host_broker(inputs)
    try:
        with pytest.raises(Reached):
            execute_host_script_job(
                project_id=CANONICAL, task_id="task-1", attempt_id="attempt-1", fence=1, inputs=inputs,
                output_root=tmp_path / "out", broker_endpoint=context.policy["proxy"],
                broker_auth_token=context.auth_token, admission_digest=broker.expected_admission_digest,
                nonce=broker.expected_nonce, generation_intents=(request["generation_intent"],),
                expected_effects=(request["settlement_effect"],), attempt_root=tmp_path / "attempts", token_provider=lambda: VertexAccessToken(TOKEN, "synthetic"))
        # The slug is not the claimed identity: the same inputs name another project.
        with pytest.raises(HostError, match="conflicts with claimed task project"):
            execute_host_script_job(
                project_id=SLUG, task_id="task-2", attempt_id="attempt-2", fence=1, inputs=inputs,
                output_root=tmp_path / "out2", broker_endpoint=context.policy["proxy"],
                broker_auth_token=context.auth_token, admission_digest=broker.expected_admission_digest,
                nonce=broker.expected_nonce, generation_intents=(request["generation_intent"],),
                expected_effects=(request["settlement_effect"],))
    finally:
        broker.stop()


def test_an_unresolvable_project_is_refused_before_paid_admission(tmp_path, host_state, monkeypatch):
    from astrid.core.execution import machine_host
    from astrid.sdk.generation import GenerationFacade, GenerationInputError

    path, digest = _script_file(tmp_path)
    reference = _approve(host_state, digest)
    client = ProjectClient({})
    admitted: list[Any] = []
    monkeypatch.setattr(machine_host, "admit_paid_script_call", lambda **kwargs: admitted.append(kwargs))
    with pytest.raises(GenerationInputError) as refused:
        GenerationFacade().script(
            path, project="ghost", model=MODEL, prompt=PROMPT, params=PARAMS, approval_ref=reference,
            consent=(script_code_consent_token(digest),), client=client, wait=False)
    assert "ghost" in str(refused.value)
    assert client.lookups == ["ghost"]
    assert admitted == [] and client.admissions == []


# ---------------------------------------------------------------------------
# One authority: the pack entrypoint accepts none of its own
# ---------------------------------------------------------------------------


def test_the_pack_entrypoint_refuses_caller_supplied_authority(tmp_path, monkeypatch, capsys):
    import importlib

    from astrid.core.pack.entrypoint import ASTRID_INTERNAL_INVOCATION

    monkeypatch.setenv(ASTRID_INTERNAL_INVOCATION, "1")
    run = importlib.import_module("astrid.packs.generation.actions.generate_script.run")
    path, digest = _script_file(tmp_path)
    forged = [
        "--script-source", path.read_text(), "--script-sha256", digest, "--provider", "vertex",
        "--model", MODEL, "--vertex-project", PROJECT, "--approval-ref", "a" * 64,
        "--consent", script_code_consent_token(digest), "--project", PROJECT, "--out", str(tmp_path / "out"),
        "--task-id", "forged-task", "--attempt-id", "forged-attempt", "--fence", "9",
    ]
    monkeypatch.setenv("ASTRID_BROKER_PROXY", "http://127.0.0.1:1")
    with pytest.raises(HostError, match="claimed-task boundary"):
        run.run_sdk(forged)
    assert run.main(forged) != 0
    assert "claimed-task boundary" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()
    assert _journal_rows() == 0


# ---------------------------------------------------------------------------
# Host custody: cancellation and a mandatory publication witness
# ---------------------------------------------------------------------------


def _host_job(tmp_path: Path, inputs: Mapping[str, Any], broker, context, factory, **overrides: Any):
    arguments: dict[str, Any] = dict(
        project_id=PROJECT, task_id="task-1", attempt_id="attempt-1", fence=1, inputs=inputs,
        output_root=tmp_path / "out", broker_endpoint=context.policy["proxy"],
        broker_auth_token=context.auth_token, admission_digest=broker.expected_admission_digest,
        nonce=broker.expected_nonce, attempt_root=tmp_path / "attempts",
        token_provider=lambda: VertexAccessToken(TOKEN, "synthetic"), http_client_factory=factory)
    arguments.update(overrides)
    return execute_host_script_job(**arguments)


def test_a_cancelled_task_is_refused_before_paid_admission(tmp_path, host_state):
    path, _ = _script_file(tmp_path)
    request, inputs, _ = _admitted_job(path, host_state)
    mock = VertexMock(png=_image_bytes())
    factory = LoopbackFactory(mock)
    broker, context = _host_broker(inputs)
    try:
        with pytest.raises(HostError, match="cancelled"):
            _host_job(tmp_path, inputs, broker, context, factory,
                      generation_intents=(request["generation_intent"],),
                      expected_effects=(request["settlement_effect"],), cancelled=lambda: True)
        assert mock.requests == [] and factory.calls == []
        assert _journal_rows() == 0
        assert not (tmp_path / "out").exists()
    finally:
        broker.stop()
        mock.stop()


def test_a_task_cancelled_before_its_post_takes_no_paid_slot_and_makes_no_submission(
    tmp_path, host_state, monkeypatch
):
    path, _ = _script_file(tmp_path)
    request, inputs, _ = _admitted_job(path, host_state)
    mock = VertexMock(png=_image_bytes())
    factory = LoopbackFactory(mock)
    broker, context = _host_broker(inputs)
    state = {"cancelled": False}

    def child_posts_after_cancellation(*, post_handler, **kwargs):
        state["cancelled"] = True  # the claim is lost while the confined child is running
        return post_handler(VALID_PAYLOAD)

    monkeypatch.setattr(script_host, "run_isolated_script", child_posts_after_cancellation)
    try:
        with pytest.raises(HostError, match="cancelled before paid submission"):
            _host_job(tmp_path, inputs, broker, context, factory,
                      generation_intents=(request["generation_intent"],),
                      expected_effects=(request["settlement_effect"],), cancelled=lambda: state["cancelled"])
        assert mock.requests == [] and factory.calls == []
        assert _journal_rows() == 0  # no slot was reserved, so the approval was not spent
    finally:
        broker.stop()
        mock.stop()


def _effect_with(request: Mapping[str, Any], **changes: Any) -> dict[str, Any]:
    effect = json.loads(json.dumps(request["settlement_effect"]))
    payload_changes = changes.pop("payload", {})
    effect.update(changes)
    effect["payload"].update(payload_changes)
    return effect


def test_the_host_requires_the_settled_expected_effect_naming_this_script(tmp_path, host_state, monkeypatch):
    path, digest = _script_file(tmp_path)
    request, inputs, _ = _admitted_job(path, host_state)
    mock = VertexMock(png=_image_bytes())
    factory = LoopbackFactory(mock)
    broker, context = _host_broker(inputs)
    intent = request["generation_intent"]
    effect = request["settlement_effect"]
    forged = {"source": SCRIPT_PROVENANCE_SOURCE, "script_sha256": "f" * 64}

    class Reached(Exception):
        pass

    def stop_at_run(**kwargs):
        raise Reached

    try:
        # Each fault stands alone: the claim, fence, approval and consent below are all valid.
        refusals = {
            "no witness at all": dict(generation_intents=(None,), expected_effects=(None,)),
            "no witness arguments": dict(),
            "intent alone without the settled expected_effect": dict(generation_intents=(intent,)),
            "forged intent provenance": dict(generation_intents=(
                {**intent, "metadata": {**intent["metadata"], "provenance": forged}},)),
            "effect for another project": dict(expected_effects=(_effect_with(request, target_id="other-project"),)),
            "effect of another type": dict(expected_effects=(_effect_with(request, effect_type="generation.create_with_variant"),)),
            "effect for another generation type": dict(expected_effects=(
                _effect_with(request, payload={"generation_type": "image"}),)),
            "effect naming another script": dict(expected_effects=(_effect_with(request, payload={
                "metadata": {**effect["payload"]["metadata"], "provenance": forged}}),)),
            "effect without provenance": dict(expected_effects=(_effect_with(request, payload={"metadata": {}}),)),
        }
        for label, witness in refusals.items():
            with pytest.raises(HostError):
                _host_job(tmp_path, inputs, broker, context, factory, **witness)
            assert mock.requests == [] and factory.calls == [], label
            assert _journal_rows() == 0, label

        # The settled expected_effect, correctly naming this script, reaches the run stage.
        monkeypatch.setattr(script_host, "run_isolated_script", stop_at_run)
        for witness in (dict(expected_effects=(effect,)), dict(expected_effects=([effect],)),
                        dict(generation_intents=(intent,), expected_effects=(effect,))):
            with pytest.raises(Reached):
                _host_job(tmp_path, inputs, broker, context, factory, **witness)
    finally:
        broker.stop()
        mock.stop()


def test_the_host_task_carries_the_admitted_effect_into_the_job(tmp_path, host_state, monkeypatch):
    from astrid.core.execution.generic_host import GenericPackHost

    path, _ = _script_file(tmp_path)
    request, inputs, _ = _admitted_job(path, host_state)
    seen: dict[str, Any] = {}

    def capture(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(script_sha256="0" * 64, calls_made=1, sandbox_backend="fake", child_pid=4242, returncode=0)

    monkeypatch.setattr(script_host, "execute_host_script_job", capture)
    broker, context = _host_broker(inputs)
    host = GenericPackHost(pack_roots=[])
    identity = {"project_id": PROJECT, "task_id": "t", "attempt_id": "a", "fence": 1,
                "generation_intent": None, "expected_effect": request["settlement_effect"]}
    try:
        outcome = host._run_script_job(
            SimpleNamespace(id=SCRIPT_CAPABILITY_ID), inputs, tmp_path / "out", tmp_path / "attempts",
            network_broker=context, managed_identity=identity, cancelled=lambda: False)
    finally:
        broker.stop()
    assert seen["expected_effects"] == (request["settlement_effect"],)
    assert seen["generation_intents"] == (None,)
    assert callable(seen["cancelled"])
    # The child is the process of record, with its own exit status.
    assert (outcome.process_id, outcome.returncode) == (4242, 0)


def test_an_explicit_host_credential_source_outranks_the_ambient_environment(tmp_path, host_state, monkeypatch):
    from astrid.core.execution.generic_host import GenericPackHost

    path, _ = _script_file(tmp_path)
    request, inputs, _ = _admitted_job(path, host_state)
    providers: list[Any] = []

    def capture(**kwargs):
        providers.append(kwargs["token_provider"])
        return SimpleNamespace(script_sha256="0" * 64, calls_made=1, sandbox_backend="fake", child_pid=1, returncode=0)

    monkeypatch.setattr(script_host, "execute_host_script_job", capture)
    broker, context = _host_broker(inputs)
    identity = {"project_id": PROJECT, "task_id": "t", "attempt_id": "a", "fence": 1,
                "generation_intent": request["generation_intent"]}
    try:
        for host in (
            GenericPackHost(pack_roots=[], credential_source={"GOOGLE_CLOUD_ACCESS_TOKEN": "host-explicit-token"}),
            GenericPackHost(pack_roots=[]),
        ):
            host._run_script_job(
                SimpleNamespace(id=SCRIPT_CAPABILITY_ID), inputs, tmp_path / "out", tmp_path / "attempts",
                network_broker=context, managed_identity=identity)
    finally:
        broker.stop()
    explicit, ambient = (provider() for provider in providers)
    assert explicit.token == "host-explicit-token" and explicit.source == "host_credential_source"
    assert ambient.token == TOKEN  # the fixture's process environment, only when nothing explicit exists
    assert "host-explicit-token" not in repr(explicit)


# ---------------------------------------------------------------------------
# The broker is exact: no root-path widening, no ambiguous framing
# ---------------------------------------------------------------------------


def test_the_broker_never_widens_an_explicit_url_route_to_its_host_or_ambiguous_framing(tmp_path, host_state):
    mock = VertexMock(png=_image_bytes())
    root = f"http://127.0.0.1:{mock.port}/"
    broker, nonce, token = _start_broker([root])
    auth = f"Proxy-Authorization: Bearer {token}"
    body = json.dumps(VALID_PAYLOAD).encode("utf-8")
    length = f"Content-Length: {len(body)}"
    try:
        status, _ = _raw_exchange(broker, _broker_request(f"POST {root} HTTP/1.1", [auth, length], body=body))
        assert status == 200
        assert len(mock.requests) == 1

        forwarded = len(mock.requests)
        for label, status_expected, request in (
            ("another path on the same host", 403, _broker_request(
                f"POST {root}other HTTP/1.1", [auth, length], body=body)),
            ("a query on the root", 403, _broker_request(f"POST {root}?x=1 HTTP/1.1", [auth, length], body=body)),
            ("duplicate Proxy-Authorization", 400, _broker_request(
                f"POST {root} HTTP/1.1", [auth, auth, length], body=body)),
            ("CONNECT with Transfer-Encoding", 400, _broker_request(
                f"CONNECT 127.0.0.1:{mock.port} HTTP/1.1", [auth, "Transfer-Encoding: chunked"])),
            ("CONNECT with a body", 400, _broker_request(
                f"CONNECT 127.0.0.1:{mock.port} HTTP/1.1", [auth, "Content-Length: 4"], body=b"data")),
        ):
            status, _ = _raw_exchange(broker, request)
            assert status == status_expected, (label, status)
        assert len(mock.requests) == forwarded
        details = " ".join(event["detail"] for event in broker.evidence())
        assert "duplicate-header" in details and "transfer-encoding" in details

        # The explicit root route is not a bare host: its https tunnel peer is judged by exact authority.
        assert broker._route_allowed(f"http://127.0.0.1:{mock.port}/") is True
        assert broker._route_allowed(f"http://127.0.0.1:{mock.port}/other") is False
        assert broker._route_allowed(f"http://127.0.0.1:{mock.port + 1}/") is False
    finally:
        broker.stop()
        mock.stop()


# ---------------------------------------------------------------------------
# End to end: real Runtime, real host claim, real broker tunnel, real settlement
# ---------------------------------------------------------------------------


def _self_signed_vertex_certificate(directory: Path) -> tuple[Path, Path]:
    """A one-day certificate for ``aiplatform.googleapis.com`` (and loopback), signed by itself."""
    certificate, key = directory / "vertex-cert.pem", directory / "vertex-key.pem"
    subprocess.run(
        ["/usr/bin/openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
         "-keyout", str(key), "-out", str(certificate), "-subj", "/CN=aiplatform.googleapis.com",
         "-addext", "subjectAltName=DNS:aiplatform.googleapis.com,IP:127.0.0.1"],
        check=True, capture_output=True)
    return certificate, key


@pytest.mark.integration
@pytest.mark.darwin_native
def test_a_script_runs_end_to_end_through_a_real_runtime_host_claim_broker_tunnel_and_delivery(
    tmp_path, monkeypatch, real_runtime, host_state
):
    from concurrent.futures import ThreadPoolExecutor

    from astrid.core.execution import network_broker
    from astrid.core.execution.generic_host import GenericPackHost, RuntimeProtocolClient
    from astrid.core.generation.delivery import deliver_generation
    from astrid.sdk.client import AstridClient
    from astrid.sdk.generation import GenerationFacade

    # A TLS Vertex that only speaks for aiplatform.googleapis.com, trusted by the real client's store.
    certificate, key = _self_signed_vertex_certificate(tmp_path)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, key)
    data = _image_bytes((16, 12))
    mock = VertexMock(png=data, tls=context)
    monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
    monkeypatch.setenv("GOOGLE_CLOUD_ACCESS_TOKEN", "ambient-token-that-must-lose")

    # The only seam: where the broker's own upstream dial for the admitted authority lands.
    # Everything else (handshake, CONNECT, route auth, TLS, signed evidence) is production code.
    dialed: list[tuple[Any, ...]] = []

    class Resolver:
        def __getattr__(self, name: str) -> Any:
            return getattr(socket, name)

        @staticmethod
        def create_connection(address, *args, **kwargs):
            dialed.append(tuple(address))
            assert tuple(address) == ("aiplatform.googleapis.com", 443)
            return socket.create_connection(("127.0.0.1", mock.port), *args, **kwargs)

    monkeypatch.setattr(network_broker, "socket", Resolver())

    daemon = real_runtime()
    client = AstridClient.open(
        endpoint=daemon.endpoint, credential=daemon.credential_path, realm_id=daemon.service.realm["id"],
        actor_id="owner", client_name="generate-script-e2e", client_version="test",
        protocol_version="workspace.v1")
    created = client.projects.create(slug="script-e2e", name="Script E2E", idempotency_key="script-e2e-project")
    assert created.ok
    canonical = created.data["project_id"]
    assert canonical != "script-e2e"

    sha = _digest(EXAMPLE_SCRIPT.read_bytes())
    prompt = "A greenhouse floating above Lisbon"
    reference, _ = _issue_approval(
        host_state, request_sha256=_request_digest(sha, prompt=prompt, params={}), project_id=canonical,
        provider_binding=script_provider_binding("vertex", GLOBAL_DESTINATION))

    attempts = tmp_path / "attempts"
    host = GenericPackHost(
        pack_roots=[REPO_ROOT / "astrid" / "packs" / "generation"], attempt_root=attempts,
        client=RuntimeProtocolClient(daemon.endpoint, daemon.worker_token),
        credential_source={"GOOGLE_CLOUD_ACCESS_TOKEN": TOKEN})
    host.discover()
    host.register()
    try:
        with ThreadPoolExecutor(max_workers=1) as worker:
            settled = worker.submit(host.run, poll_seconds=0.02, max_tasks=1)
            try:
                result = GenerationFacade().script(
                    EXAMPLE_SCRIPT, project="script-e2e", model=MODEL, prompt=prompt, params={},
                    approval_ref=reference, consent=(script_code_consent_token(sha),), client=client)
            finally:
                host.shutdown()
            outcomes = settled.result(timeout=30)
        assert len(outcomes) == 1 and outcomes[0].state == "succeeded"

        # 1. The Runtime task settled through the typed generation.publish_v1 publication.
        receipt = json.loads((attempts / "result.json").read_text())
        assert receipt["status"] == "succeeded" and receipt["ok"] is True
        assert receipt["capability_id"] == SCRIPT_CAPABILITY_ID
        assert receipt["publication"]["status"] == "settled"
        assert receipt["publication"]["effect"]["effect_type"] == "generation.publish_v1"
        assert receipt["publication"]["effect"]["target_id"] == canonical
        task = client.tasks.show(result.task_id)
        assert task.ok and task.data["state"] == "succeeded"

        # 2. The one provider request crossed the real broker as an authenticated CONNECT tunnel to the
        #    admitted authority, signed into the evidence; the explicit host credential beat the ambient one.
        assert dialed == [("aiplatform.googleapis.com", 443)]
        assert [request["path"] for request in mock.requests] == [MODEL_PATH]
        assert mock.requests[0]["headers"]["authorization"] == f"Bearer {TOKEN}"
        signed = json.loads((attempts / "broker-evidence.json").read_text())
        assert signed["signature_algorithm"] == "hmac-sha256" and signed["signature"]
        events = [(event["kind"], event["detail"]) for event in signed["events"]]
        assert any(kind == "handshake" and detail.endswith("|allowed=true") for kind, detail in events), events
        assert ("route", "tcp://aiplatform.googleapis.com:443|allowed=true") in events, events
        assert not [event for event in signed["events"] if "allowed=false" in event["detail"]]
        assert receipt["raw_result"]["network_evidence"]["events"], "the receipt carries the broker's evidence"

        # 3. Runtime readback: the PNG bytes, managed-output provenance without the script digest,
        #    and generation metadata that does carry it.
        outputs = {row["output_port"]: row for row in result.manifest["outputs"]}
        primary = outputs["generated_images"]
        assert primary["project_id"] == canonical and primary["role"] == "result"
        assert client.media.read_bytes(primary["digest"]) == data
        assert Image.open(BytesIO(client.media.read_bytes(primary["digest"]))).format == "PNG"
        assert "script_sha256" not in json.dumps(primary["provenance"])
        generation = daemon.service.get_generation(primary["generation_id"])
        assert generation["type"] == SCRIPT_CAPABILITY_ID and generation["status"] == "completed"
        assert generation["project_id"] == canonical
        assert generation["metadata"]["provenance"] == {"source": SCRIPT_PROVENANCE_SOURCE, "script_sha256": sha}
        variant = daemon.service.list_variants(primary["generation_id"])["items"][0]
        assert "script_sha256" not in json.dumps(variant["metadata"]["provenance"])

        # 4. The CLI's delivery boundary exports the verified PNG into --out.
        delivered = deliver_generation(result, client=client, out=tmp_path / "delivered", project=canonical)
        paths = [Path(path) for path in delivered["image_paths"]]
        assert paths and all(path.is_relative_to(tmp_path / "delivered") for path in paths)
        assert paths[0].read_bytes() == data

        # 5. The process of record is the confined child, not this host process.
        process = receipt["raw_result"]["process_evidence"]
        assert process["child_boundary"] == "subprocess" and process["returncode"] == 0
        assert process["process_id"] > 0 and process["process_id"] != os.getpid()
        assert receipt["raw_result"]["sandbox_backend"] == "macos-sandbox-exec"
        assert receipt["raw_result"]["script_sha256"] == sha
    finally:
        host.shutdown()
        mock.stop()


def test_a_task_cancelled_during_token_acquisition_reaches_no_http_post(tmp_path, host_state, monkeypatch):
    path, _ = _script_file(tmp_path)
    request, inputs, _ = _admitted_job(path, host_state)
    mock = VertexMock(png=_image_bytes())
    factory = LoopbackFactory(mock)
    broker, context = _host_broker(inputs)
    state = {"cancelled": False}

    def token_acquired_after_cancellation() -> VertexAccessToken:
        state["cancelled"] = True  # the claim is lost after the slot was reserved, before the POST
        return VertexAccessToken(TOKEN, "synthetic")

    def child_posts(*, post_handler, **kwargs):
        return post_handler(VALID_PAYLOAD)

    monkeypatch.setattr(script_host, "run_isolated_script", child_posts)
    try:
        with pytest.raises(HostCancelled, match="immediately before paid POST"):
            _host_job(tmp_path, inputs, broker, context, factory, token_provider=token_acquired_after_cancellation,
                      expected_effects=(request["settlement_effect"],), cancelled=lambda: state["cancelled"])
        assert mock.requests == []
        assert not (tmp_path / "out" / "manifest.json").exists()
    finally:
        broker.stop()
        mock.stop()


def test_cancellation_during_http_client_init_or_journal_mark_sends_zero_posts(tmp_path, host_state, monkeypatch):
    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal

    for stage in ("client_init", "journal_mark"):
        sub = tmp_path / stage
        sub.mkdir()
        path, _ = _script_file(sub)
        request, inputs, _ = _admitted_job(path, host_state, prompt=f"{PROMPT}-{stage}")
        mock = VertexMock(png=_image_bytes())
        inner_factory = LoopbackFactory(mock)
        broker, context = _host_broker(inputs)
        state = {"cancelled": False}

        def cancelling_factory(**kwargs):
            if stage == "client_init":
                state["cancelled"] = True
            return inner_factory(**kwargs)

        real_mark = SQLiteMachineAttemptJournal.mark_paid_script_transport

        def cancelling_mark(self, attempt):
            real_mark(self, attempt)
            if stage == "journal_mark":
                state["cancelled"] = True

        monkeypatch.setattr(SQLiteMachineAttemptJournal, "mark_paid_script_transport", cancelling_mark)
        monkeypatch.setattr(script_host, "run_isolated_script", lambda *, post_handler, **kw: post_handler(VALID_PAYLOAD))
        try:
            with pytest.raises(HostCancelled, match="immediately before paid POST"):
                _host_job(sub, inputs, broker, context, cancelling_factory, attempt_id=f"attempt-{stage}",
                          expected_effects=(request["settlement_effect"],), cancelled=lambda: state["cancelled"])
            assert mock.requests == [], f"{stage} leaked a provider POST"
        finally:
            monkeypatch.setattr(SQLiteMachineAttemptJournal, "mark_paid_script_transport", real_mark)
            broker.stop()
            mock.stop()


def test_changed_runtime_owner_refuses_script_execution_with_zero_posts(tmp_path, host_state, monkeypatch):
    from astrid.core.execution import machine_host_custody as _machine_host_custody
    from astrid.core.execution.generic_host import HostLeaseLost

    for label, row in (
        ("attempt_changed", {"attempt_id": "attempt-2", "fence": 1, "runtime_epoch": 1}),
        ("fence_changed", {"attempt_id": "attempt-1", "fence": 2, "runtime_epoch": 1}),
        ("runtime_epoch_changed", {"attempt_id": "attempt-1", "fence": 1, "runtime_epoch": 2}),
    ):
        _, _, _, changed = _machine_host_custody.observed_owner(
            lambda key, default=None: row.get(key, default), "running", "attempt-1", 1, 1, HostLeaseLost
        )
        assert changed == label
        terminal = {
            "completion_lock": threading.Lock(),
            "record_lease_diagnostic": lambda *a, **k: None,
        }
        # Proves a cancelled() callback backed by the host's changed-owner check aborts before POST with 0 calls.
        sub = tmp_path / label
        sub.mkdir()
        path, _ = _script_file(sub)
        request, inputs, _ = _admitted_job(path, host_state, prompt=f"{PROMPT}-{label}")
        mock = VertexMock(png=_image_bytes())
        factory = LoopbackFactory(mock)
        broker, context = _host_broker(inputs)
        monkeypatch.setattr(script_host, "run_isolated_script", lambda *, post_handler, **kw: post_handler(VALID_PAYLOAD))

        def check_owner_cancelled() -> bool:
            _machine_host_custody.refuse_changed_owner({"owner_changed": changed}, terminal, HostLeaseLost)
            return False

        try:
            with pytest.raises(HostLeaseLost, match=label):
                _host_job(sub, inputs, broker, context, factory, attempt_id=f"attempt-{label}",
                          expected_effects=(request["settlement_effect"],), cancelled=check_owner_cancelled)
            assert mock.requests == []
        finally:
            broker.stop()
            mock.stop()


def test_the_vertex_payload_always_carries_its_candidate_and_output_token_bounds():
    bounded = validate_vertex_generate_content_payload(VALID_PAYLOAD)
    assert bounded["generationConfig"] == {"candidateCount": 1, "maxOutputTokens": 2048}
    assert "generationConfig" not in VALID_PAYLOAD  # the caller's payload is never mutated
    explicit = validate_vertex_generate_content_payload(
        {**VALID_PAYLOAD, "generationConfig": {"candidate_count": 1, "max_output_tokens": 64,
                                               "responseModalities": ["IMAGE"]}})
    assert explicit["generationConfig"] == {"candidate_count": 1, "max_output_tokens": 64,
                                            "responseModalities": ["IMAGE"]}
    for config in ({"candidateCount": 2}, {"maxOutputTokens": 2049}, {"imageConfig": {"imageSize": "2K"}}):
        with pytest.raises(VertexTransportError) as refused:
            validate_vertex_generate_content_payload({**VALID_PAYLOAD, "generationConfig": config})
        assert refused.value.code == "vertex_payload_refused"


def test_raw_connect_is_admitted_only_by_an_authority_only_declaration(host_state):
    path_broker, _, token = _start_broker([
        "https://example.com/v1/only",
        "https://example.com:8443/?k=v",
        "tcp://example.com:443/only",
        "example.com:443/only",
        "example.com:8443/only",
    ])
    open_broker, _, _ = _start_broker(["aiplatform.googleapis.com:443", "https://example.com:443"])
    try:
        auth = f"Proxy-Authorization: Bearer {token}"
        status, _ = _raw_exchange(path_broker, _broker_request("CONNECT example.com:443 HTTP/1.1", [auth]))
        assert status == 403
        status, _ = _raw_exchange(path_broker, _broker_request("CONNECT example.com:8443 HTTP/1.1", [auth]))
        assert status == 403
        assert not path_broker._route_allowed("tcp://example.com:443")
        assert not path_broker._route_allowed("tcp://example.com:8443")
        assert path_broker._route_allowed("https://example.com/v1/only")
        assert open_broker._route_allowed("tcp://aiplatform.googleapis.com:443")
        assert open_broker._route_allowed("tcp://example.com:443")
        assert not open_broker._route_allowed("tcp://example.com:8443")
    finally:
        path_broker.stop()
        open_broker.stop()
