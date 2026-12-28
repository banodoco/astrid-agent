"""HTTP operations and artifact custody for an already-selected Comfy target.

This client owns neither a server nor a pod. Target discovery, attestation and
lifecycle remain with their existing owners; a pod's injected transport retains
the claimed HTTPS route and chunk-integrity boundary.
"""

from __future__ import annotations

import hashlib
import json
import math
import mimetypes
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any, Literal
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from astrid.core.generation.engine_contracts import TransportError
from astrid.core.media import MediaProbeError, ffprobe_metadata_strict
from astrid.core.path_utils import has_url_scheme, is_native_absolute_path, is_network_share_path
from astrid.core.util.http import os_trust_ssl_context, request_error_host

MAX_JSON_BYTES = 32 * 1024 * 1024
MAX_DESCRIPTOR_INFO_BYTES = 64 * 1024
MAX_UPLOAD_BYTES = 512 * 1024 * 1024
MAX_OUTPUT_BYTES = 2 * 1024 * 1024 * 1024
MAX_ENGINE_BODY_BYTES = 1024 * 1024 * 1024
HTTP_TRANSFER_SECONDS = 15
LOCAL_HTTP_SECONDS = 30
_CHUNK_BYTES = 1024 * 1024
# One node class per scoped read: ComfyUI addresses a class in its object-info
# path, and an engine's own pod agent already allows exactly this segment shape.
SCOPED_CLASS_SEGMENT = re.compile(r"[A-Za-z0-9_-]+\Z")
# ComfyUI's one event route, beside the HTTP operations this client permits.
# Completion is pushed on it: an attempt subscribes here, its own client id in
# the query, before it submits, and reads the events that decide how its prompt
# ended. A socket is not a JSON operation, so it is addressed by its own method
# and never through ``request_json``.
EVENT_STREAM_PATH = "/ws"
EVENT_STREAM_ROUTES = frozenset({EVENT_STREAM_PATH})
# ComfyUI's targeted per-job cancellation, added with its job API: the handler
# interrupts only the named job, under the queue's own lock. An engine whose
# version predates it answers 404/405, which reads as "no per-job cancel here"
# and never as licence to interrupt whatever is executing.
JOB_CANCEL_ROUTE = re.compile(r"/api/jobs/(?P<prompt_id>[A-Za-z0-9._:-]+)/cancel\Z")
EVENT_STREAM_TIMEOUT_SECONDS = 10.0
_MAX_EVENT_BYTES = 1024 * 1024
_TERMINAL_EVENT_TYPES = frozenset({"execution_success", "execution_error", "execution_interrupted"})
# ComfyUI's binary event frames (``protocol.py``): four bytes of event type,
# then what that type carries. A latent preview is one of these, so a reader
# that only parses text drops every preview — and mistakes it for corruption.
_PREVIEW_IMAGE = 1
_PREVIEW_IMAGE_WITH_METADATA = 4
_PREVIEW_MIME_TYPES = {1: "image/jpeg", 2: "image/png"}
_MAX_PREVIEW_BYTES = 8 * 1024 * 1024


def scoped_object_info_classes(classes: Iterable[str]) -> list[str] | None:
    """The classes a workflow-scoped read can ask for, or None for the full index.

    A class whose name is not one plain path segment (an authored label with a
    space, say) has no scoped address, and answering from a partial index would
    report it missing, so such a workflow keeps the full index read.
    """
    names = sorted(set(classes))
    if not all(isinstance(name, str) and SCOPED_CLASS_SEGMENT.fullmatch(name) for name in names):
        return None
    return names


def scoped_object_info_key(engine_identity: str, classes: Iterable[str]) -> tuple[str, str]:
    """Which engine answered, and which requirement the answer answers."""
    requirement = hashlib.sha256(
        json.dumps(sorted(set(classes)), separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return engine_identity, requirement


# Managed upload kinds: whether the caller must pin the file's SHA-256, and the
# refusal for a file whose media type does not match the kind (default text
# when absent).
_MANAGED_KIND_RULES: dict[str, dict[str, Any]] = {
    "image": {"hash_required": False, "media_error": "local_server managed assets must be images"},
    "video": {"hash_required": True},
    "audio": {"hash_required": True},
}
# Media suffixes whose engine input is named by its content digest. A job that
# sends the same bytes again then names the file the engine already holds, so
# nothing crosses the wire and ComfyUI's node cache keeps its key across jobs.
# A suffix outside this set keeps the per-task name.
_CONTENT_EXTENSIONS = frozenset({
    ".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff",
    ".mp4", ".webm", ".mov", ".avi", ".mkv", ".mp3", ".wav", ".flac", ".ogg", ".m4a",
})


def managed_media_type(source: Path, kind: str) -> str:
    """Validate a managed workflow input and retain its upload content type."""
    if is_network_share_path(source):
        raise ValueError(f"managed {kind} is not a local regular file: network share")
    source = Path(source)
    if source.is_symlink() or not source.is_file():
        raise ValueError(f"managed {kind} is not a local regular file: {source}")
    media_type = mimetypes.guess_type(source.name)[0] or ""
    if media_type.startswith(f"{kind}/"):
        return media_type
    if kind == "audio" and media_type.startswith("video/"):
        try:
            probe = ffprobe_metadata_strict(source, local_only=True)
        except MediaProbeError as exc:
            raise ValueError(f"could not inspect {source.name} for an audio stream: {exc}") from exc
        if probe.has_audio_stream:
            return media_type
        raise ValueError(f"video {source.name} has no audio stream for the audio input")
    raise ValueError(_MANAGED_KIND_RULES[kind].get("media_error")
                     or f"local_server managed {kind} asset must have a {kind}/* media type")


def validate_attached_url(value: str) -> str:
    match = re.fullmatch(r"http://(?:127\.0\.0\.1|localhost):([0-9]+)/?", value)
    if match is None or not 1 <= int(match[1]) <= 65535:
        raise ValueError("comfy_url must be http://127.0.0.1:<port> or http://localhost:<port>")
    return f"http://127.0.0.1:{int(match[1])}"


def validate_identity(value: str) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[A-Za-z0-9._:-]+", value) is None or value.strip("-") != value:
        raise ValueError("local_server requires an identity preserved by VibeComfy normalization")
    if value in {".", ".."}:
        raise ValueError("local_server requires a safe task identity")
    return value


class _NoRedirectHandler(urllib_request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise ValueError("comfy target remote request redirected unexpectedly")


def open_comfy_http(request: urllib_request.Request, *, timeout: float) -> Any:
    """Refuse redirects; bypass proxies only on the local HTTP leg."""
    handlers: list[Any] = [_NoRedirectHandler]
    parsed = urllib_parse.urlsplit(request.full_url)
    if parsed.scheme == "https":
        handlers.append(urllib_request.HTTPSHandler(context=os_trust_ssl_context()))
    host = parsed.hostname or ""
    if host == "localhost" or host.startswith("127.") or host == "::1":
        handlers.append(urllib_request.ProxyHandler({}))
    with request_error_host(request.full_url):
        return urllib_request.build_opener(*handlers).open(request, timeout=timeout)


def _safe_identity(value: object, *, what: str) -> str:
    """One identity this client can carry into a path, a query or a comparison."""
    if (not isinstance(value, str) or not value
            or re.fullmatch(r"[A-Za-z0-9._:-]+", value) is None or value in {".", ".."}):
        raise ValueError(f"Comfy {what} is unsafe")
    return value


def event_stream_url(origin: str, client_id: str, *, route: str = EVENT_STREAM_PATH) -> str:
    """The socket URL for one attempt's subscription on ``origin``.

    ``route`` is read against the engine route allowlist: the engine has one
    event socket, and no caller addresses another one through this client.
    """
    if route not in EVENT_STREAM_ROUTES:
        raise ValueError("unsupported Comfy socket operation")
    parsed = urllib_parse.urlsplit(origin)
    scheme = {"http": "ws", "https": "wss"}.get(parsed.scheme)
    if scheme is None or not parsed.hostname:
        raise ValueError("Comfy event stream requires an HTTP(S) origin")
    identity = _safe_identity(client_id, what="event client identity")
    return f"{scheme}://{parsed.netloc}{route}?clientId={identity}"


def _event_stream_timeout(value: object) -> float:
    timeout = float(value)
    if not math.isfinite(timeout) or not 0 < timeout <= LOCAL_HTTP_SECONDS:
        raise ValueError("Comfy event stream timeout must be finite and at most 30 seconds")
    return timeout


def _decode_event(raw: object) -> dict[str, Any]:
    """One Comfy event frame as an object; a malformed frame is a refusal."""
    if isinstance(raw, (bytes, bytearray)):
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("Comfy event frame is not UTF-8") from None
    if not isinstance(raw, str) or len(raw.encode("utf-8")) > _MAX_EVENT_BYTES:
        raise ValueError("Comfy event frame is not a bounded text frame")
    try:
        event = json.loads(raw)
    except json.JSONDecodeError:
        raise ValueError("Comfy event frame is not JSON") from None
    if not isinstance(event, dict):
        raise ValueError("Comfy event frame is not an object")
    return event


def _decode_preview_frame(raw: bytes) -> dict[str, Any]:
    """One ComfyUI binary frame as the preview event it carries.

    ``PREVIEW_IMAGE`` is an image format then the encoded image;
    ``PREVIEW_IMAGE_WITH_METADATA`` is a JSON metadata blob (which names the
    prompt when the engine knows it) then the encoded image.
    """
    if len(raw) < 4:
        raise ValueError("Comfy binary event frame is truncated")
    event_type = int.from_bytes(raw[:4], "big")
    if event_type == _PREVIEW_IMAGE:
        if len(raw) < 8:
            raise ValueError("Comfy preview frame is truncated")
        image_type = int.from_bytes(raw[4:8], "big")
        return {"type": "preview", "data": {
            "image": raw[8:], "image_type": _PREVIEW_MIME_TYPES.get(image_type, "application/octet-stream"),
        }}
    if event_type == _PREVIEW_IMAGE_WITH_METADATA:
        if len(raw) < 8:
            raise ValueError("Comfy preview frame is truncated")
        length = int.from_bytes(raw[4:8], "big")
        if len(raw) < 8 + length:
            raise ValueError("Comfy preview frame metadata is truncated")
        try:
            metadata = json.loads(raw[8:8 + length].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ValueError("Comfy preview frame metadata is not JSON") from None
        if not isinstance(metadata, dict):
            raise ValueError("Comfy preview frame metadata is not an object")
        return {"type": "preview", "data": {**metadata, "image": raw[8 + length:]}}
    raise ValueError(f"unsupported Comfy binary event type {event_type}")


def decode_frame(raw: object) -> dict[str, Any]:
    """One engine frame as an event: JSON text, or the preview a binary frame carries.

    Every frame the engine sends is one of these two, so a reader that decodes
    through here neither mistakes a preview for a malformed frame nor drops it.
    """
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > _MAX_PREVIEW_BYTES:
            raise ValueError("Comfy preview frame is too large")
        return _decode_preview_frame(bytes(raw))
    return _decode_event(raw)


def _is_terminal_event(event: Mapping[str, Any], prompt_id: str) -> bool:
    """Whether this event says the attempt's prompt reached its end.

    ComfyUI announces the end as ``execution_success``, ``execution_error`` or
    ``execution_interrupted``; an ``executing`` event with no node is the legacy
    end-of-queue marker for the same prompt.
    """
    data = event.get("data")
    if not isinstance(data, Mapping) or data.get("prompt_id") != prompt_id:
        return False
    kind = event.get("type")
    if kind in _TERMINAL_EVENT_TYPES:
        return True
    return kind == "executing" and data.get("node") is None


def _connect_event_socket(url: str, *, timeout: float) -> Any:
    """Open the engine's socket route with a bounded handshake."""
    import websockets.sync.client

    return websockets.sync.client.connect(
        url, open_timeout=timeout, close_timeout=timeout, max_size=_MAX_EVENT_BYTES,
    )


class ComfyEventStream:
    """One attempt's subscription to ComfyUI's event stream.

    ``subscribe`` runs before the attempt submits its prompt: ComfyUI
    broadcasts every event to every subscriber, so a subscription taken after
    the prompt would miss the events that decide how it ended. Every read is
    bounded by the caller's deadline, so an engine that stops answering is a
    transport failure, never a hang.
    """

    def __init__(self, url: str, *, client_id: str, transport: Any = None, on_event: Any = None) -> None:
        self.url = url
        self.client_id = client_id
        self._transport = transport or _connect_event_socket
        # Every event read on this subscription is handed to the observer as it
        # arrives, so the caller follows the prompt while it runs.
        self.on_event = on_event
        self._socket: Any = None

    @property
    def subscribed(self) -> bool:
        return self._socket is not None

    def subscribe(self, *, timeout: float = EVENT_STREAM_TIMEOUT_SECONDS) -> None:
        """Open the socket once; a later call is a no-op."""
        if self._socket is not None:
            return
        socket = self._transport(self.url, timeout=_event_stream_timeout(timeout))
        if not callable(getattr(socket, "recv", None)):
            raise ValueError("Comfy event transport returned no event reader")
        self._socket = socket

    def wait_for_prompt(self, prompt_id: str, *, deadline: float, on_event: Any = None) -> None:
        """Return once the engine announces this prompt's terminal event.

        Every event read on the way — this prompt's progress steps, the preview
        frames it is showing, another prompt's events — is handed to the
        observer as it arrives, so the caller follows the run instead of
        hearing only that it ended. Only this attempt's own terminal event ends
        the wait.
        """
        prompt_id = _safe_identity(prompt_id, what="prompt identity")
        if self._socket is None:
            raise ValueError("Comfy event stream is not subscribed")
        observer = on_event if on_event is not None else self.on_event
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Comfy event stream deadline exceeded")
            event = decode_frame(self._socket.recv(timeout=remaining))
            if observer is not None:
                observer(event)
            if _is_terminal_event(event, prompt_id):
                # The subscription lives exactly as long as the prompt it was
                # opened for: nothing waits on this socket again.
                self.close()
                return

    def close(self) -> None:
        socket, self._socket = self._socket, None
        if socket is None:
            return
        try:
            socket.close()
        except Exception:  # noqa: BLE001 -- closing a socket is best effort
            pass


@dataclass(frozen=True)
class ComfyTarget:
    url: str
    kind: Literal["managed", "attached", "pod"]
    facts: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.kind not in {"managed", "attached", "pod"}:
            raise ValueError("unknown Comfy target kind")
        if not isinstance(self.facts, Mapping):
            raise ValueError("Comfy target facts must be an object")
        # Pod URLs include /engines/<id> and are validated against the injected
        # attested transport before its gateway is started.
        if self.kind == "attached":
            object.__setattr__(self, "url", validate_attached_url(self.url))
        elif self.kind == "managed":
            object.__setattr__(self, "url", validate_managed_url(self.url))
        elif not isinstance(self.url, str) or not self.url:
            raise ValueError("pod Comfy target requires its attested endpoint URL")
        object.__setattr__(self, "facts", MappingProxyType(dict(self.facts)))


class ComfyCancellationRefused(ValueError):
    """A running job cannot be cancelled here without reaching someone else's work.

    ComfyUI's ``/interrupt`` checks the queue and then interrupts whatever is
    executing, so another client's prompt can start between the two steps and be
    stopped instead. Astrid cancels a running job only through the engine's own
    per-job route; an engine that does not have it leaves the job running and
    reads this refusal, which keeps ``ValueError`` compatibility for callers that
    already treat an unusable cancellation as a refusal.
    """

    code = "running_cancellation_unsupported"

    def __init__(self, prompt_id: str) -> None:
        self.prompt_id = prompt_id
        super().__init__(
            "Comfy running-job cancellation is unsupported here; refusing the global interrupt; "
            "leave the job running and wait for its terminal result"
        )


class ComfyRequestNotStarted(TransportError):
    """The selected generation refused a request before writing any bytes.

    A prompt caller may prepare a fresh client after this result. It must not
    reuse this client's target facts, witnesses or one-submit attempt latch.
    """

    code = "comfy_request_not_started"
    request_started = False
    acceptance_known = True
    prompt_id = None
    prompt_not_started = False

    def __init__(self, message: str, *, prompt_not_started: bool = False):
        super().__init__(message)
        self.prompt_not_started = prompt_not_started


class ComfyTargetClient:
    """Bounded HTTP and custody for one attempt, with no lifecycle ownership.

    A client submits at most one prompt, regardless of whether its acceptance
    reply arrives. Reconciliation or a new attempt belongs to the caller.
    """

    def __init__(self, target: ComfyTarget, *, endpoint_transport=None, opener=None,
                 event_transport=None, generation=None, held_session=None):
        if not isinstance(target, ComfyTarget):
            raise TypeError("ComfyTargetClient requires a ComfyTarget")
        if target.kind == "pod":
            from astrid.core.generation.engine_transport import EngineEndpointTransport

            if (not isinstance(endpoint_transport, EngineEndpointTransport)
                    or target.url != endpoint_transport.endpoint.url):
                raise ValueError("pod Comfy target requires its exact attested EngineEndpointTransport")
        elif endpoint_transport is not None:
            raise ValueError("only a pod Comfy target accepts an endpoint transport")
        self.target = target
        self.endpoint_transport = endpoint_transport
        self._opener = opener or open_comfy_http
        # The engine's socket route, opened by ``open_event_stream``. Injected
        # only by a caller that supplies its own socket (tests, or a future
        # transport); the default is the engine's own event route.
        self._event_transport = event_transport or _connect_event_socket
        self._prompt_lock = threading.Lock()
        self._prompt_attempted = False
        self._witnessed_prompts: set[str] = set()
        self._folder_paths_read = False
        self._folder_paths: Any = None
        # Workflow-scoped schema answers for this engine, keyed by the engine
        # and the requirement answered. One attempt reuses its own answer.
        self._scoped_object_info: dict[tuple[str, str], dict[str, Any]] = {}
        # One held transport generation, shared by every client of one session.
        # ``None`` keeps today's per-attempt transport, which owns no latch.
        self.generation = generation
        self.held_session = held_session

    @contextmanager
    def _generation_guard(self, *, request_not_started=False):
        """Fence one operation against the retirement of its held generation."""
        if self.generation is None:
            yield
            return
        with self.generation.lock:
            if self.generation.retired:
                with self._prompt_lock:
                    if not self._prompt_attempted:
                        raise ComfyRequestNotStarted(
                            "Comfy target generation retired before prompt; prepare a fresh target client",
                            prompt_not_started=True)
            with self.generation.guard(request_not_started=request_not_started):
                yield

    def _open(self, request, *, timeout):
        try:
            return self._opener(request, timeout=timeout)
        except ComfyRequestNotStarted as exc:
            # Preparation can restart only before this client reserves a POST.
            # A POST's own pre-wire refusal is classified by its submit path.
            with self._prompt_lock:
                exc.prompt_not_started = not self._prompt_attempted
            raise

    def _current(self, value):
        with self._generation_guard():
            return value

    @property
    def http_origin(self) -> str:
        return self.target.url if self.endpoint_transport is None else self.endpoint_transport.server_url

    @staticmethod
    def _prompt_id(value: object) -> str:
        return _safe_identity(value, what="prompt identity")

    def witness_prompt(self, prompt_id: str) -> None:
        """Import acceptance witnessed in this attempt's private journal only."""
        self._witnessed_prompts.add(self._prompt_id(prompt_id))

    def owns_prompt(self, prompt_id: str) -> bool:
        """Check this attempt's prompt witness without sharing its set."""
        prompt_id = self._prompt_id(prompt_id)
        with self._prompt_lock:
            return prompt_id in self._witnessed_prompts

    def open_event_stream(self, *, client_id: str | None = None,
                          timeout: float = EVENT_STREAM_TIMEOUT_SECONDS,
                          transport: Any = None,
                          on_event: Any = None) -> ComfyEventStream:
        """Subscribe to this engine's events, before the attempt submits.

        The subscription is the completion path: the engine pushes the event
        that ends this prompt, and the history is read once afterwards. Every
        event read on the way — each progress step, each preview — reaches
        ``on_event`` as it arrives. A caller whose route has no socket keeps
        the history poll instead.
        """
        identity = _safe_identity(client_id or uuid.uuid4().hex, what="event client identity")
        stream = ComfyEventStream(
            event_stream_url(self.http_origin, identity),
            client_id=identity,
            transport=transport or self._event_transport,
            on_event=on_event,
        )
        stream.subscribe(timeout=timeout)
        return stream

    @staticmethod
    def _read_bounded(response, limit: int, deadline: float) -> bytes:
        blocks, size = [], 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Comfy response deadline exceeded")
            _set_response_read_timeout(response, remaining)
            block = response.read(min(64 * 1024, limit + 1 - size))
            if not block:
                return b"".join(blocks)
            size += len(block)
            if size > limit:
                raise ValueError("comfy target response is too large")
            blocks.append(block)

    def _json(self, path, payload=None, *, timeout=10.0, response_limit=64 * 1024,
              acknowledge_empty=True):
        status, raw = self._json_response(path, payload, timeout=timeout, response_limit=response_limit)
        if not 200 <= status < 300:
            raise ValueError(f"comfy target {path} returned a non-2xx status")
        if not raw and acknowledge_empty:
            return {"acknowledged": True}
        try:
            return json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            if acknowledge_empty:
                return {"acknowledged": True}
            raise ValueError("Comfy response is not JSON") from None

    def _json_response(self, path, payload=None, *, timeout=10.0, response_limit=64 * 1024):
        """One JSON operation's raw status and body, for a caller that reads the status.

        Every other operation treats a non-2xx answer as one refusal; a caller
        that must tell "the engine has no such route" from "the engine refused
        this request" needs the status itself, so this is the single place the
        request is written and the response read.
        """
        with self._generation_guard(request_not_started=True):
            pass
        timeout = float(timeout)
        if not math.isfinite(timeout) or not 0 < timeout <= LOCAL_HTTP_SECONDS:
            raise ValueError("Comfy request timeout must be finite and at most 30 seconds")
        if not isinstance(response_limit, int) or not 0 < response_limit <= MAX_JSON_BYTES:
            raise ValueError("invalid Comfy response bound")
        body = None if payload is None else json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        if body is not None and len(body) > MAX_JSON_BYTES:
            raise ValueError("Comfy request is too large")
        request = urllib_request.Request(
            self.http_origin + path, data=body,
            headers={"Accept-Encoding": "identity", **({"Content-Type": "application/json"} if body is not None else {})},
            method="GET" if body is None else "POST",
        )
        deadline = time.monotonic() + timeout
        with self._open(request, timeout=timeout) as response:
            status = getattr(response, "status", 200)
            # A bounded error body must also be consumed before reusing a
            # held connection (for example an optional endpoint's 404).
            raw = self._read_bounded(response, response_limit, deadline)
        return status, raw

    def request_json(self, path: str, payload: Any = None, *, timeout: float = 10.0,
                     response_limit: int = 64 * 1024) -> Any:
        """Owner control seam; attached targets permit only scoped cancellation."""
        if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
                or "?" in path or "#" in path or "\\" in path
                or "%" in path or any(part in {".", ".."} for part in path.split("/"))
                or any(char.isspace() or ord(char) < 32 for char in path)):
            raise ValueError("unsafe Comfy request path")
        if payload is not None and path in {"/prompt", "/api/prompt"}:
            raise ValueError("use submit_prompt to preserve prompt acceptance")
        scoped_object_info = (path.startswith("/object_info/")
                              and SCOPED_CLASS_SEGMENT.fullmatch(path.removeprefix("/object_info/")) is not None)
        if payload is None:
            allowed = (path in {"/queue", "/history", "/system_stats", "/object_info", "/internal/folder_paths"}
                       or scoped_object_info)
            if path.startswith("/history/"):
                self._prompt_id(path.removeprefix("/history/"))
                allowed = True
        else:
            cancel = JOB_CANCEL_ROUTE.fullmatch(path)
            allowed = path in {"/queue", "/api/free"} or (
                cancel is not None and cancel.group("prompt_id") in self._witnessed_prompts)
        if not allowed:
            raise ValueError("unsupported Comfy HTTP operation")
        if timeout > HTTP_TRANSFER_SECONDS and path != "/object_info" and not scoped_object_info:
            raise ValueError("Comfy request timeout must be at most 15 seconds")
        if self.target.kind == "attached" and payload is not None:
            scoped_delete = (path == "/queue" and isinstance(payload, dict)
                             and set(payload) == {"delete"} and isinstance(payload["delete"], list)
                             and bool(payload["delete"])
                             and all(isinstance(item, str) and item in self._witnessed_prompts
                                     for item in payload["delete"]))
            if not (scoped_delete or cancel is not None):
                raise ValueError("attached Comfy target refuses unowned control operations")
        try:
            return self._current(self._json(path, payload, timeout=timeout, response_limit=response_limit,
                                           acknowledge_empty=payload is not None))
        except (OSError, urllib_error.URLError) as exc:
            raise ValueError(f"comfy target {path} request failed") from exc

    def folder_paths(self) -> Any:
        """The server's model folder paths, read at most once per client (one attempt); None if unavailable."""
        self._current(None)
        if not self._folder_paths_read:
            self._folder_paths_read = True
            try:
                self._folder_paths = self.request_json("/internal/folder_paths", timeout=5, response_limit=64 * 1024)
            except ComfyRequestNotStarted:
                raise
            except (ValueError, OSError, TransportError):
                self._folder_paths = None
        return self._current(self._folder_paths)

    def object_info(self) -> dict[str, Any]:
        """The whole index, through this target's existing attested transport.

        Dry run, readiness, listings and download planning ask for the index:
        they have no workflow that bounds the question. A job's own check reads
        `object_info_for` instead.
        """
        if self.endpoint_transport is not None:
            payload = self.endpoint_transport.object_info(deadline=time.monotonic() + HTTP_TRANSFER_SECONDS)
        else:
            payload = self.request_json("/object_info", timeout=LOCAL_HTTP_SECONDS, response_limit=MAX_JSON_BYTES)
        return self._observed(payload)

    def object_info_for(self, classes: Iterable[str]) -> dict[str, Any]:
        """Ask only for this workflow's node classes.

        ComfyUI answers one class per read and regenerates that class's picker
        choices from the model folders that class loads, so this sees a model
        added to or removed from one of those folders without listing any other
        folder in the installation. The answer is reused, keyed by this engine
        and the requirement it answers, so a job's capture and its final
        reconciliation refresh cost one scoped read; a first job, and every job
        after Astrid installs, downloads or is refused, asks the server again.
        A target that refuses the scoped read, or answers with nothing this
        workflow runs, still gets the job: the whole index answers instead.
        """
        names = scoped_object_info_classes(classes)
        if names is None:
            raise ValueError("a workflow node class has no scoped Comfy object_info address")
        key = scoped_object_info_key(self.http_origin, names)
        cached = self._scoped_object_info.get(key)
        if cached is not None:
            return cached
        payload: dict[str, Any] | None = {}
        try:
            for name in names:
                row = self.request_json(f"/object_info/{name}", timeout=LOCAL_HTTP_SECONDS,
                                        response_limit=MAX_JSON_BYTES)
                if not isinstance(row, Mapping):
                    raise ValueError(f"Comfy object_info response for {name} is not an object")
                if name in row:
                    payload[name] = row[name]
        except (OSError, TimeoutError, TransportError, ValueError):
            payload = None
        if not payload:
            return self.object_info()
        observed = self._observed(payload)
        self._scoped_object_info[key] = observed
        return observed

    def _observed(self, payload: Any) -> dict[str, Any]:
        """Retain one object-info body as this attempt's observation of the target."""
        if not isinstance(payload, dict):
            raise ValueError("Comfy object_info response is not an object")
        from astrid.core.generation.engine_readiness import current_comfy_provenance

        provenance = current_comfy_provenance()
        if provenance is not None:
            provenance.object_info(payload)
            # Optional version observations cannot turn a reachable, capable
            # human target into a blocker. Never infer ownership from stats.
            if getattr(provenance, '_system_stats_source', None) is not self:
                try:
                    provenance.system_stats(self.system_stats())
                    provenance._system_stats_source = self
                except (ValueError, OSError):
                    provenance.system_stats({})
        return self._current(payload)

    def system_stats(self, *, timeout: float = 5.0) -> dict[str, Any]:
        payload = self.request_json("/system_stats", timeout=timeout, response_limit=64 * 1024)
        if not isinstance(payload, dict):
            raise ValueError("Comfy system_stats response is not an object")
        return payload

    def _begin_prompt(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Freeze and bound one prompt, marking this attempt before any wire write.

        A held session posts through its own transport, so it needs the same
        one-attempt latch and frozen body the direct ``submit_prompt`` path
        builds; both go through here so a caller cannot post twice.
        """
        self._current(None)
        if not isinstance(payload, Mapping):
            raise ValueError("Comfy prompt payload must be an object")
        # Freeze and bound before marking the attempt; there is no retry after
        # the first wire request, including a lost acceptance acknowledgement.
        body = json.loads(json.dumps(dict(payload)))
        if len(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()) > MAX_JSON_BYTES:
            raise ValueError("Comfy prompt request is too large")
        with self._prompt_lock:
            if self._prompt_attempted:
                raise TransportError("prompt already attempted; do not resubmit; reconcile the original attempt")
            self._prompt_attempted = True
        return body

    def submit_prompt(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        body = self._begin_prompt(payload)
        try:
            result = self._json("/prompt", body, timeout=HTTP_TRANSFER_SECONDS, acknowledge_empty=False)
            if not isinstance(result, dict):
                raise ValueError("Comfy prompt acceptance is not an object")
            self.witness_prompt(result.get("prompt_id"))
            return result
        except ComfyRequestNotStarted as exc:
            exc.prompt_not_started = True
            raise
        except urllib_error.HTTPError as exc:
            if exc.code in {400, 401, 403, 404, 422}:
                raise
            raise self._unknown_acceptance() from exc
        except Exception as exc:
            raise self._unknown_acceptance() from exc

    @staticmethod
    def _unknown_acceptance():
        error = TransportError("prompt acceptance unknown; do not resubmit; reconcile the original attempt")
        error.acceptance_known = False
        error.prompt_id = None
        return error

    def history(self, prompt_id: str) -> dict[str, Any]:
        prompt_id = self._prompt_id(prompt_id)
        result = self._json("/history/" + urllib_parse.quote(prompt_id, safe=""), timeout=HTTP_TRANSFER_SECONDS,
                            response_limit=MAX_JSON_BYTES, acknowledge_empty=False)
        if not isinstance(result, dict):
            raise ValueError("Comfy history response is not an object")
        return self._current(result)

    def cancel_prompt(self, prompt_id: str) -> None:
        """Cancel exactly this attempt's prompt, by identity, and nothing else.

        A prompt still queued is removed by its own id, an operation that cannot
        reach another job. A prompt already running is cancelled through the
        engine's own per-job route where this version has it; where it does not,
        the caller is refused (:class:`ComfyCancellationRefused`) rather than
        Astrid posting the global interrupt, which can stop work it never
        submitted.
        """
        self._current(None)
        prompt_id = self._prompt_id(prompt_id)
        if prompt_id not in self._witnessed_prompts:
            raise ValueError("Comfy cancellation requires witnessed prompt acceptance")
        self.request_json("/queue", {"delete": [prompt_id]})
        queue = self.request_json("/queue")
        running = queue.get("queue_running") if isinstance(queue, dict) else None
        if (not isinstance(running, list) or any(
                not isinstance(item, list) or len(item) < 2 or not isinstance(item[1], str)
                for item in running)):
            raise ValueError("Comfy queue response has invalid running prompt identities")
        if any(item[1] == prompt_id for item in running):
            self.cancel_running(prompt_id)

    def cancel_running(self, prompt_id: str) -> None:
        """Interrupt one running prompt through the engine's own per-job route.

        This is the only cancellation ComfyUI offers that names its job: the
        route's handler interrupts that job under the queue's lock, so nothing
        else can be stopped. An engine whose version has no such route answers it
        with a missing-route status, and the caller is then refused rather than
        the prompt being interrupted globally.
        """
        prompt_id = self._prompt_id(prompt_id)
        if prompt_id not in self._witnessed_prompts:
            raise ValueError("Comfy cancellation requires witnessed prompt acceptance")
        path = f"/api/jobs/{prompt_id}/cancel"
        try:
            status, _body = self._json_response(path, {}, timeout=HTTP_TRANSFER_SECONDS)
        except urllib_error.HTTPError as exc:
            # The direct opener raises for a non-2xx answer while a held transport
            # returns it; the status is what tells this engine's per-job route
            # apart from a refusal, and the body answers nothing on either path.
            status = exc.code
            exc.close()
        self._current(None)
        if status in {404, 405}:
            raise ComfyCancellationRefused(prompt_id)
        if not 200 <= status < 300:
            raise ValueError(f"comfy target {path} returned a non-2xx status")

    def upload_media(self, source: Path, *, task_id: str, kind: str = "image",
                     expected_sha256: str | None = None) -> str:
        self._current(None)
        if kind not in _MANAGED_KIND_RULES:
            raise ValueError(f"unsupported local_server managed asset kind: {kind}")
        rule = _MANAGED_KIND_RULES[kind]
        if is_network_share_path(source):
            raise ValueError(f"managed {kind} is not a local regular file: network share")
        source = Path(source)
        subfolder = f"astrid/{validate_identity(task_id)}"
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"managed {kind} is not a regular file: {source}")
        with source.open("rb") as handle:
            data = handle.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ValueError("managed media upload is too large")
        digest = hashlib.sha256(data).hexdigest()
        if (rule["hash_required"] or expected_sha256 is not None) and (
                expected_sha256 is None or digest != _digest_hex(expected_sha256)):
            raise ValueError(f"managed {kind} failed hash verification: {source.name}")
        # Inspect the same bounded bytes that passed custody verification and will be uploaded.
        with tempfile.TemporaryDirectory(prefix="astrid-media-probe-") as staging:
            frozen = Path(staging) / source.name
            frozen.write_bytes(data)
            media_type = managed_media_type(frozen, kind)
        filename = source.name.replace('"', "_").replace("\r", "_").replace("\n", "_")
        if self.endpoint_transport is not None:
            root = self._pod_directory("input_directory")
            # Only chunk put can enforce the claimed agent's exact input-file
            # permission. Freeze the verified bytes so a source race cannot
            # change the upload after hashing.
            with tempfile.TemporaryDirectory(prefix="astrid-comfy-upload-") as staging:
                frozen = Path(staging) / filename
                frozen.write_bytes(data)
                self.endpoint_transport.put(frozen, str(root / subfolder / filename))
            return self._current(f"{subfolder}/{filename}")
        # Refuse an oversized request before any HTTP call, including the probe
        # below that decides whether this input needs to cross the wire at all.
        self._multipart_parts(data, media_type, subfolder, filename)
        suffix = source.suffix.lower()
        content_name = digest + suffix if suffix in _CONTENT_EXTENSIONS else None
        if content_name is not None:
            held = self._input_size(content_name)
            if held == len(data):
                # The engine already holds these exact bytes under the name this
                # content deserves: send nothing and never touch the shared file.
                return self._current(f"astrid/{content_name}")
            if held == -1:
                stored = self._upload_http(data, media_type, "astrid", content_name)
                if stored == content_name:
                    return self._current(f"astrid/{content_name}")
                if self._input_size(stored) == len(data):
                    # The engine renamed the file but kept the bytes; that name
                    # is still content-stable, so reuse it rather than re-upload.
                    return self._current(f"astrid/{stored}")
        return self._current(f"{subfolder}/{self._upload_http(data, media_type, subfolder, filename)}")

    def _input_size(self, filename: str) -> int | None:
        """How many bytes the engine holds under one shared input name.

        ``-1`` means the engine answered that the name is absent and ``None``
        means the probe could not decide (no answer, no usable length, or an
        engine that refuses the read). Only a decided answer may change where an
        upload lands; an undecided probe keeps the per-task name.
        """
        self._current(None)
        query = urllib_parse.urlencode({"filename": filename, "subfolder": "astrid", "type": "input"})
        request = urllib_request.Request(self.http_origin + "/view?" + query,
                                         headers={"Accept-Encoding": "identity"}, method="HEAD")
        try:
            with self._open(request, timeout=HTTP_TRANSFER_SECONDS) as response:
                if not 200 <= getattr(response, "status", 200) < 300:
                    return None
                value = response.headers.get("Content-Length", "")
                return int(value) if value.isdigit() else None
        except urllib_error.HTTPError as exc:
            return -1 if exc.code == 404 else None
        except (OSError, ValueError, AttributeError):
            return None

    @staticmethod
    def _multipart_parts(data: bytes, media_type: str, subfolder: str, filename: str):
        boundary = uuid.uuid4().hex
        fields = []
        for name, value in (("subfolder", subfolder), ("type", "input")):
            fields.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode())
        fields.append(f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{filename}"\r\nContent-Type: {media_type}\r\n\r\n'.encode())
        ending = f"\r\n--{boundary}--\r\n".encode()
        body_size = sum(map(len, fields)) + len(data) + len(ending)
        if body_size > MAX_ENGINE_BODY_BYTES:
            raise ValueError("multipart media upload exceeds the engine request body limit")
        return boundary, fields, ending

    def _upload_http(self, data: bytes, media_type: str, subfolder: str, filename: str) -> str:
        boundary, fields, ending = self._multipart_parts(data, media_type, subfolder, filename)
        body = b"".join((*fields, data, ending))
        request = urllib_request.Request(self.http_origin + "/upload/image", data=body,
                                        headers={"Content-Type": f"multipart/form-data; boundary={boundary}",
                                                 "Accept-Encoding": "identity"})
        deadline = time.monotonic() + HTTP_TRANSFER_SECONDS
        with self._open(request, timeout=HTTP_TRANSFER_SECONDS) as response:
            if not 200 <= getattr(response, "status", 200) < 300:
                raise ValueError("Comfy upload returned a non-2xx status")
            result = json.loads(self._read_bounded(response, 64 * 1024, deadline))
        name = result.get("name") if isinstance(result, dict) else None
        if (not isinstance(name, str) or PurePosixPath(name).name != name
                or name in {"", ".", ".."} or "\\" in name
                or result.get("subfolder") != subfolder or result.get("type") != "input"):
            raise ValueError("ComfyUI returned an unsafe uploaded image reference")
        return self._current(name)

    def _pod_directory(self, name: str) -> Path:
        from runpod_lifecycle.pod_agent import observation_path

        value = self.target.facts.get(name)
        observation_path(value)
        return Path(value)

    def download_output(self, descriptor: object, destination: Path, *,
                        expected_sha256: str | None = None) -> Path:
        self._current(None)
        filename, subfolder, output_type = validate_output_descriptor(descriptor)
        expected = None if expected_sha256 is None else _digest_hex(expected_sha256)
        destination = Path(destination)
        if destination.is_symlink():
            raise ValueError("Comfy custody destination must not be a symlink")
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            fd, name = tempfile.mkstemp(dir=destination.parent, prefix=".checkout-download-")
            os.close(fd)
            temporary_path = Path(name)
            digest = hashlib.sha256()
            size = 0
            if self.endpoint_transport is not None:
                if output_type != "output":
                    raise ValueError("remote final artifact must belong to the configured output root")
                remote = self._pod_directory("output_directory") / subfolder / filename
                # Existing chunk custody verifies the transfer; its own atomic
                # replacement may change the inode, so fsync the retrieved file.
                self.endpoint_transport.get(str(remote), temporary_path)
                with temporary_path.open("r+b") as retrieved:
                    for block in iter(lambda: retrieved.read(_CHUNK_BYTES), b""):
                        size += len(block)
                        if size > MAX_OUTPUT_BYTES:
                            raise ValueError("Comfy output is too large")
                        digest.update(block)
                    os.fsync(retrieved.fileno())
            else:
                query = urllib_parse.urlencode({"filename": filename, "subfolder": subfolder, "type": output_type})
                request = urllib_request.Request(self.http_origin + "/view?" + query,
                                                 headers={"Accept-Encoding": "identity"}, method="GET")
                deadline = time.monotonic() + LOCAL_HTTP_SECONDS
                with self._open(request, timeout=LOCAL_HTTP_SECONDS) as response, temporary_path.open("wb") as temporary:
                    if getattr(response, "status", 200) != 200:
                        raise ValueError("comfy target /view returned a non-200 status")
                    headers = getattr(response, "headers", {})
                    encoding = headers.get("Content-Encoding", "identity")
                    if encoding.lower() != "identity":
                        raise ValueError("Comfy output encoding is unsupported")
                    declared_length = headers.get("Content-Length")
                    if declared_length is not None:
                        if not declared_length.isdecimal() or int(declared_length) > MAX_OUTPUT_BYTES:
                            raise ValueError("Comfy output length is invalid or too large")
                        declared_length = int(declared_length)
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("Comfy output deadline exceeded")
                        _set_response_read_timeout(response, remaining)
                        block = response.read(_CHUNK_BYTES)
                        if not block:
                            break
                        size += len(block)
                        if size > MAX_OUTPUT_BYTES:
                            raise ValueError("Comfy output is too large")
                        digest.update(block)
                        temporary.write(block)
                    if declared_length is not None and size != declared_length:
                        raise ValueError("Comfy output length differs from response framing")
                    temporary.flush()
                    os.fsync(temporary.fileno())
            if expected is not None and digest.hexdigest() != expected:
                raise ValueError(f"comfy target downloaded output {filename!r} changed during custody")
            with self._generation_guard():
                os.replace(temporary_path, destination)
                temporary_path = None
                return destination
        except (OSError, urllib_error.URLError) as exc:
            raise ValueError(f"comfy target could not download output {filename!r}") from exc
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)


def _set_response_read_timeout(response: Any, timeout: float) -> None:
    """Make each blocking urllib read respect the operation's remaining time."""
    stream = response
    for _ in range(4):
        sock = getattr(getattr(stream, "raw", None), "_sock", None)
        if sock is not None:
            sock.settimeout(timeout)
            return
        stream = getattr(stream, "fp", None)
        if stream is None:
            return


def _digest_hex(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid Comfy artifact SHA-256")
    value = value.removeprefix("sha256:")
    if re.fullmatch(r"[0-9a-fA-F]{64}", value) is None:
        raise ValueError("invalid Comfy artifact SHA-256")
    return value.lower()


def validate_managed_url(server_url: str) -> str:
    """Return a canonical, origin-only HTTP(S) endpoint."""
    if not isinstance(server_url, str) or not server_url:
        raise ValueError("comfy target requires an explicit server_url")
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in server_url):
        raise ValueError("comfy target server_url must not contain whitespace or control characters")
    if "\\" in server_url:
        raise ValueError("comfy target server_url must not contain backslashes")
    if "?" in server_url or "#" in server_url:
        raise ValueError("comfy target server_url must not contain query or fragment")
    parsed = urllib_parse.urlsplit(server_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("comfy target server_url must be an HTTP(S) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("comfy target server_url must not contain credentials")
    if parsed.netloc.endswith(":"):
        raise ValueError("comfy target server_url has an invalid port")
    if parsed.query or parsed.fragment:
        raise ValueError("comfy target server_url must not contain query or fragment")
    if parsed.path not in {"", "/"}:
        raise ValueError("comfy target server_url must contain only an origin")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("comfy target server_url has an invalid port") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("comfy target server_url has an invalid port")

    host = parsed.hostname
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in host):
        raise ValueError("comfy target server_url has an invalid host")
    if ":" in host:
        # IPv6 literals must use the bracketed URL spelling.
        try:
            import ipaddress

            ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise ValueError("comfy target server_url has an invalid host") from exc
        host_part = f"[{host.lower()}]"
    else:
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host):
            raise ValueError("comfy target server_url has an invalid host")
        if ".." in host or any(
            not label or label.startswith("-") or label.endswith("-")
            for label in host.split(".")
        ):
            raise ValueError("comfy target server_url has an invalid host")
        host_part = host.lower()
    return f"{parsed.scheme}://{host_part}{f':{port}' if port is not None else ''}"


def validate_output_field(
    value: object,
    *,
    field: str,
    allow_empty: bool = False,
    reject_slash: bool = False,
) -> str:
    if not isinstance(value, str) or (not value and not allow_empty):
        raise ValueError(f"comfy target output descriptor has invalid {field}")
    if any(
        char.isspace() or ord(char) < 32 or ord(char) == 127 or char == "\\"
        for char in value
    ):
        raise ValueError(f"comfy target output descriptor has unsafe {field}")
    if is_native_absolute_path(value) or value.startswith("~") or has_url_scheme(value):
        raise ValueError(f"comfy target output descriptor has unsafe {field}")
    if ".." in value or (reject_slash and "/" in value):
        raise ValueError(f"comfy target output descriptor has unsafe {field}")
    if not allow_empty and not value:
        raise ValueError(f"comfy target output descriptor has invalid {field}")
    return value


def validate_output_descriptor(descriptor: object) -> tuple[str, str, str]:
    if not isinstance(descriptor, dict):
        raise ValueError("comfy target output descriptor must be an object")
    if not {"filename", "subfolder", "type"}.issubset(descriptor):
        raise ValueError("comfy target output descriptor has an invalid schema")
    # All other fields are provenance only: never use them for routing.
    # Bound and validate even descriptors supplied outside the JSON transport.
    info = {key: value for key, value in descriptor.items()
            if key not in {"filename", "subfolder", "type"}}
    def plain_json(value: object, depth: int = 0) -> bool:
        if depth > 32:
            return False
        if value is None or type(value) in (str, bool, int):
            return True
        if type(value) is float:
            return math.isfinite(value)
        if type(value) is list:
            return all(plain_json(item, depth + 1) for item in value)
        if type(value) is dict:
            return all(type(key) is str and plain_json(item, depth + 1)
                       for key, item in value.items())
        return False
    try:
        valid_info = plain_json(info) and len(json.dumps(info, ensure_ascii=True, allow_nan=False).encode()) <= MAX_DESCRIPTOR_INFO_BYTES
    except (ValueError, TypeError, RecursionError):
        valid_info = False
    if not valid_info:
        raise ValueError("comfy target output descriptor has invalid informational fields")
    filename = validate_output_field(
        descriptor.get("filename"), field="filename", reject_slash=True
    )
    subfolder = validate_output_field(
        descriptor.get("subfolder"), field="subfolder", allow_empty=True
    )
    output_type = validate_output_field(descriptor.get("type"), field="type")
    if output_type not in {"output", "temp"}:
        raise ValueError("comfy target output descriptor has invalid type")
    return filename, subfolder, output_type


def extract_output_descriptors(value: object) -> list[object]:
    "Find Comfy output descriptors nested in node/output containers."
    if isinstance(value, list):
        descriptors: list[object] = []
        for item in value:
            descriptors.extend(extract_output_descriptors(item))
        return descriptors
    if isinstance(value, dict):
        # Comfy's output descriptors include the required routing fields plus
        # optional metadata (format, frame rate, workflow, fullpath, ...).
        # Treat the required subset as a descriptor instead of requiring an
        # exact three-key shape, otherwise valid VHS video outputs disappear
        # at settlement time.
        if {"filename", "subfolder", "type"}.issubset(value):
            return [value]
        descriptors = []
        for item in value.values():
            descriptors.extend(extract_output_descriptors(item))
        return descriptors
    return []


class ComfyModelMissing(ValueError):
    """Required roles have zero or multiple exact target filename matches."""

    code = "missing_model"
    engine_code = "COMFY_MODEL_MISSING"

    def __init__(self, model: str, mode: str, failures: dict[str, list[str]],
                 alternatives: list[str], expected_names: dict[str, list[str]] | None = None,
                 placements: list[dict[str, Any]] | None = None):
        self.model = model
        self.mode = mode
        self.failures = failures
        self.alternatives = alternatives
        self.expected_names = expected_names or {}
        import shlex
        from astrid.core.generation.asset_gaps import asset_readiness, align_argv
        if placements is not None:
            # Attached target: the user places the file in their own ComfyUI; Astrid installs nothing there.
            self.readiness = asset_readiness(model, placements=placements)
            tail = "; ".join(fix["details"]["action"] for fix in self.readiness["fixes"])
        else:
            names = [f"{', '.join(values)} (role {role})" for role, values in self.expected_names.items()]
            self.readiness = asset_readiness(model, models=names or [f'{model}/{mode}: unresolved roles {failures}'])
            tail = f"run: {shlex.join(align_argv(model))}"
        super().__init__(
            f"{self.code}: {model}/{mode}: unresolved roles {failures}; "
            f"expected filenames: {self.expected_names}; "
            f"compatible catalog entries: {', '.join(alternatives) or 'none'}; "
            f"{tail}"
        )

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "engine_code": self.engine_code,
                "model": self.model, "mode": self.mode,
                "roles": self.failures, "alternatives": self.alternatives,
                "expected_names": self.expected_names,
                "readiness": self.readiness}


def _resolve_roles(spec: Any, object_info: dict[str, Any]) -> tuple[dict[str, str], dict[str, list[str]]]:
    resolved, failures = {}, {}
    for role, declaration in spec.model_roles.items():
        node = object_info.get(declaration.node_class, {})
        inputs = node.get("input", {}) if isinstance(node, dict) else {}
        choices = None
        for group in ("required", "optional"):
            fields = inputs.get(group, {}) if isinstance(inputs, dict) else {}
            if isinstance(fields, dict) and declaration.input in fields:
                field = fields[declaration.input]
                choices = field[0] if isinstance(field, (tuple, list)) and field else None
                break
        names = choices if isinstance(choices, (tuple, list)) else ()
        matches = [name for name in declaration.names if name in names]
        if len(matches) == 1:
            resolved[role] = matches[0]
        else:
            failures[role] = matches
    return resolved, failures


# ComfyUI loader input -> the folder key its file list is read from on the server.
_COMFY_MODEL_FOLDERS = {
    ("UNETLoader", "unet_name"): "diffusion_models",
    ("CLIPLoader", "clip_name"): "text_encoders",
    ("VAELoader", "vae_name"): "vae",
}


def _attached_model_placements(client: ComfyTargetClient, spec: Any,
                               failures: dict[str, list[str]]) -> list[dict[str, Any]]:
    """Name each missing file and its folder from the attached server's own folder paths."""
    listed = client.folder_paths()
    folders = listed if isinstance(listed, dict) else {}
    placements = []
    for role in failures:
        declaration = spec.model_roles.get(role) if spec and spec.model_roles else None
        if declaration is None:
            continue
        key = _COMFY_MODEL_FOLDERS.get((declaration.node_class, declaration.input))
        paths = folders.get(key) if key else None
        if isinstance(paths, str):
            paths = [paths]
        from astrid.core.generation.asset_gaps import canonical_folder
        folder = canonical_folder(paths, key)
        matches = list(failures[role] or ())
        if len(matches) > 1:
            # Ambiguous: the matching files are present; the user keeps exactly one of them.
            placements.append({"role": role, "file": " or ".join(matches), "folder": folder, "matches": matches})
        else:
            placements.append({"role": role, "file": " or ".join(declaration.names), "folder": folder})
    return placements or [{"role": None, "file": "the required model files", "folder": None}]


def _capture_model_resolution(client: ComfyTargetClient, registry: Any,
                              model_id: str, mode: str, *, align: str = "check") -> tuple[dict[str, Any], dict[str, Any]]:
    """Keep the observed inventory internal; a returned plan grants no authority."""
    entry, mode_spec = registry.get_by_mode(model_id, mode)
    spec = mode_spec.backends.get("local")
    object_info = client.object_info()
    resolved, failures = (_resolve_roles(spec, object_info) if spec and spec.model_roles
                          else ({}, {"catalog_roles": []}))
    if align == "trust" and spec is not None:
        # A declaration with alternatives still needs an observed, unambiguous choice.
        # Trust can supply a missing exact name; it never picks the first alternative.
        for role in list(failures):
            declaration = spec.model_roles.get(role)
            names = tuple(dict.fromkeys(declaration.names)) if declaration is not None else ()
            if (not failures[role] and len(names) == 1
                    and declaration.node_class in object_info):
                resolved[role] = names[0]
                del failures[role]
    if failures:
        missing_nodes = sorted({spec.model_roles[role].node_class for role in failures
                                if spec and role in spec.model_roles
                                and spec.model_roles[role].node_class not in object_info})
        if missing_nodes:
            from astrid.core.generation.asset_gaps import asset_readiness, attached_asset_readiness
            from astrid.core.generation.preflight import GenerationReadinessError
            if client.target.kind == 'attached':
                raise GenerationReadinessError(attached_asset_readiness(model_id, nodes=missing_nodes))
            raise GenerationReadinessError(asset_readiness(model_id, nodes=missing_nodes))
        alternatives = []
        for candidate in registry.list_all():
            candidate_mode = candidate.modes.get(mode)
            candidate_spec = candidate_mode.backends.get("local") if candidate_mode else None
            if (candidate.id != model_id and candidate.modality == entry.modality
                    and candidate_spec and candidate_spec.model_roles
                    and set(mode_spec.requires).issubset(candidate_mode.supports)
                    and set(candidate_mode.requires).issubset(mode_spec.requires)
                    and not _resolve_roles(candidate_spec, object_info)[1]):
                from .vibecomfy import _catalog_alternative_is_executable

                candidate_roles = _resolve_roles(candidate_spec, object_info)[0]
                if _catalog_alternative_is_executable(
                    candidate_spec, candidate_roles, object_info, client.http_origin,
                ):
                    alternatives.append(candidate.id)
        attached = client.target.kind == "attached"
        raise ComfyModelMissing(model_id, mode, failures, sorted(alternatives),
            {role: list(spec.model_roles[role].names) for role in failures if spec and role in spec.model_roles},
            placements=_attached_model_placements(client, spec, failures) if attached else None)
    plan = {"model": model_id, "mode": mode, "template": spec.template,
            "target": {"url": client.target.url, "kind": client.target.kind},
            "roles": resolved, "model_bytes": "unverified_declaration" if align == "trust" else "unverified_target_inventory"}
    return plan, object_info


def resolve_comfy_models(client: ComfyTargetClient, registry: Any,
                         model_id: str, mode: str) -> dict[str, Any]:
    """Resolve exact declared roles without submitting or approving a prompt."""
    return _capture_model_resolution(client, registry, model_id, mode)[0]


def _main(argv: list[str] | None = None) -> int:
    import argparse
    import sys
    from astrid.core.model_catalog.registry import ModelRegistry

    parser = argparse.ArgumentParser(description="Resolve catalog roles on an attached Comfy target")
    parser.add_argument("model")
    parser.add_argument("mode")
    parser.add_argument("--comfy-url", required=True)
    parser.add_argument("--dry-run", action="store_true", required=True)
    args = parser.parse_args(argv)
    try:
        from .vibecomfy import VibeComfyBackend

        plan = VibeComfyBackend(target_client=ComfyTargetClient(
            ComfyTarget(args.comfy_url, "attached"),
        )).generate(
            ModelRegistry.load_default().get(args.model), args.mode, {}, Path("."), dry_run=True,
        )
    except ComfyModelMissing as exc:
        print(json.dumps(exc.as_dict(), ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 1
    print(json.dumps(plan, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
