"""Tiny observable loopback broker used by provider boundary tests.

This is deliberately a test-sized protocol rather than a general-purpose
proxy.  A child first performs an admission-bound ``ASTRID-BROKER/1``
handshake, then sends ordinary absolute-form HTTP requests through the
loopback listener.  The broker records both events so a successful route is
evidence of a live owner, not a manifest boolean.
"""

from __future__ import annotations

import json
import hashlib
import hmac
import re
import socketserver
import select
import socket
import threading
import time
from pathlib import Path
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, Mapping
from urllib.parse import urlsplit


#: Upper bound for one forwarded absolute-form request body.
_MAX_FORWARDED_BODY_BYTES = 16 * 1024 * 1024
#: Request head bounds: header count and total header bytes.
_MAX_HEADER_COUNT = 64
_MAX_HEADER_BYTES = 32_768
_HEADER_LINE_LIMIT = 8192
_TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
#: Headers that must appear at most once: duplicates are a framing-smuggling vector.
_SINGLETON_HEADERS = frozenset({"content-length", "transfer-encoding", "host", "proxy-authorization"})
#: Never forwarded upstream: hop-by-hop framing/upgrade headers and the proxy credential.
_UNFORWARDED_HEADERS = frozenset(
    {"proxy-connection", "proxy-authorization", "connection", "host", "keep-alive", "upgrade", "te", "trailer"}
)


@dataclass
class BrokerEvent:
    kind: str
    detail: str = ""


class _BrokerHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        broker: "ObservableNetworkBroker" = self.server.broker  # type: ignore[attr-defined]
        first = self.rfile.readline(_HEADER_LINE_LIMIT)
        if first.startswith(b"ASTRID-BROKER/1 HELLO "):
            parts = first.decode("utf-8", "replace").strip().split()
            digest = parts[2] if len(parts) > 2 else ""
            nonce = parts[3] if len(parts) > 3 else ""
            auth_token = parts[4] if len(parts) > 4 else ""
            allowed = len(parts) == 5 and broker._admission_allowed(digest, nonce, auth_token)
            if allowed:
                broker._handshake_verified = True
            broker._record("handshake", f"{digest}:{nonce}", allowed=allowed)
            self.wfile.write(("ASTRID-BROKER/1 OK\n" if allowed else "ASTRID-BROKER/1 REJECT\n").encode("ascii"))
            self.wfile.flush()
            return
        if not first:
            return
        # urllib's proxy request is absolute-form: ``GET http://host/path``.
        if not first.endswith(b"\n") or any(b < 32 and b not in (9, 13, 10) or b == 127 for b in first):
            self._reject("malformed-request-line")
            return
        line = first.decode("iso-8859-1", "replace").strip()
        headers = self._read_headers()
        if headers is None:
            return
        if broker._strict and broker.require_route_auth:
            # Every CONNECT and HTTP request must carry the per-route credential.
            presented = headers.get("proxy-authorization")
            if presented is None or not broker._proxy_authorized(presented):
                broker.events.append(BrokerEvent("rejected", "missing-proxy-auth"))
                self._response(
                    HTTPStatus.PROXY_AUTHENTICATION_REQUIRED, b"broker proxy credential was not accepted"
                )
                return
        elif "proxy-authorization" in headers and not broker._proxy_authorized(headers["proxy-authorization"]):
            broker.events.append(BrokerEvent("rejected", "proxy-authorization"))
            self._response(
                HTTPStatus.PROXY_AUTHENTICATION_REQUIRED, b"broker proxy credential was not accepted"
            )
            return
        if not self._framing_ok(headers):
            return
        if line.startswith("CONNECT "):
            if int(headers.get("content-length", "0")):  # a tunnel request carries no body
                self._reject("connect-body")
                return
            target = line.split(" ", 2)[1] if len(line.split(" ", 2)) > 1 else ""
            # CONNECT is an explicit raw TCP route.  Keep that distinction in
            # evidence instead of disguising SSH as an HTTPS request.
            route = f"tcp://{target}"
            allowed = broker._route_allowed(route)
            broker._record("route", route, allowed=allowed)
            if not allowed:
                self._response(HTTPStatus.FORBIDDEN, b"broker route was not admitted")
                return
            try:
                host, raw_port = target.rsplit(":", 1)
                upstream = socket.create_connection((host.strip("[]"), int(raw_port)), timeout=10)
            except (OSError, ValueError):
                self._response(HTTPStatus.BAD_GATEWAY, b"broker could not connect upstream")
                return
            try:
                self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                self.wfile.flush()
                self._tunnel(upstream)
            finally:
                upstream.close()
            return
        if not line.startswith(("GET ", "POST ", "HEAD ")):
            broker.events.append(BrokerEvent("rejected", line[:120]))
            self._response(HTTPStatus.BAD_REQUEST, b"broker requires absolute-form HTTP")
            return
        target = line.split(" ", 2)[1]
        allowed = broker._route_allowed(target)
        broker._record("route", target, allowed=allowed)
        if not allowed:
            self._response(HTTPStatus.FORBIDDEN, b"broker route was not admitted")
            return
        if broker.response_body is not None:
            self._response(HTTPStatus.OK, broker.response_body)
            return
        try:
            self._forward_http(line, headers)
        except (OSError, ValueError):
            self._response(HTTPStatus.BAD_GATEWAY, b"broker could not connect upstream")

    def _reject(self, detail: str, status: HTTPStatus = HTTPStatus.BAD_REQUEST) -> None:
        self.server.broker.events.append(BrokerEvent("rejected", detail))  # type: ignore[attr-defined]
        self._response(status, b"broker rejected the request")

    def _read_headers(self) -> dict[str, str] | None:
        """Read a bounded, unambiguous header block; answer and return ``None`` on a violation."""
        headers: dict[str, str] = {}
        count = total = 0
        while True:
            raw = self.rfile.readline(_HEADER_LINE_LIMIT)
            if not raw:
                self._reject("truncated-headers")
                return None
            if raw in {b"\r\n", b"\n"}:
                return headers
            count += 1
            total += len(raw)
            if count > _MAX_HEADER_COUNT or total > _MAX_HEADER_BYTES or not raw.endswith(b"\n"):
                self._reject("headers-too-large", HTTPStatus.REQUEST_HEADER_FIELDS_TOO_LARGE)
                return None
            if any(b < 32 and b != 9 and b not in (10, 13) or b == 127 for b in raw) or raw.rstrip(b"\r\n").count(b"\r"):
                self._reject("malformed-header")
                return None
            name, separator, value = raw.decode("iso-8859-1").partition(":")
            if not separator or not _TOKEN.fullmatch(name):
                # Also refuses obs-fold continuations and ``Name : value`` spellings
                # that a lenient upstream might read as a smuggled header.
                self._reject("malformed-header")
                return None
            key = name.lower()
            if key in headers and key in _SINGLETON_HEADERS:
                self._reject("duplicate-header")
                return None
            headers[key] = value.strip()

    def _framing_ok(self, headers: Mapping[str, str]) -> bool:
        """Accept only a bodyless request or one with a single valid ``Content-Length``."""
        if "transfer-encoding" in headers:
            self._reject("transfer-encoding")
            return False
        raw_length = headers.get("content-length", "0")
        if not (raw_length.isascii() and raw_length.isdigit()):
            self._reject("invalid-content-length")
            return False
        if int(raw_length) > _MAX_FORWARDED_BODY_BYTES:
            self._reject("request-body-too-large", HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
            return False
        return True

    def _forward_http(self, line: str, headers: Mapping[str, str]) -> None:
        """Forward an absolute-form HTTP request when no fixture body exists."""
        parts = line.split(" ", 2)
        if len(parts) != 3:
            raise ValueError("malformed proxy request")
        method, target, _version = parts
        parsed = urlsplit(target)
        if parsed.scheme != "http" or not parsed.hostname:
            raise ValueError("absolute HTTP target required")
        port = parsed.port or 80
        body = self._read_body(headers)
        upstream = socket.create_connection((parsed.hostname, port), timeout=10)
        try:
            path = parsed.path or "/"
            if parsed.query:
                path += "?" + parsed.query
            request = f"{method} {path} HTTP/1.1\r\n"
            for name, value in headers.items():
                if name not in _UNFORWARDED_HEADERS:
                    request += f"{name}: {value}\r\n"
            request += f"Host: {parsed.hostname}:{port}\r\nConnection: close\r\n\r\n"
            upstream.sendall(request.encode("iso-8859-1") + body)
            self._relay_response(upstream)
        finally:
            upstream.close()

    def _relay_response(self, upstream: socket.socket) -> None:
        """Copy upstream -> client until upstream EOF.

        Deliberately one-way: once the request has been sent, nothing the
        client writes is relayed, so an ordinary HTTP request can never turn
        into a raw tunnel to the upstream.
        """
        broker = self.server.broker  # type: ignore[attr-defined]
        client = self.connection
        idle = min(600.0, broker.tunnel_idle_seconds)
        deadline = time.monotonic() + idle
        upstream.settimeout(0.25)
        while not broker._stopping.is_set() and time.monotonic() < deadline:
            try:
                chunk = upstream.recv(65536)
            except socket.timeout:
                continue
            except OSError:
                return
            if not chunk:
                return
            try:
                client.sendall(chunk)
            except OSError:
                return
            deadline = time.monotonic() + idle

    def _read_body(self, headers: Mapping[str, str]) -> bytes:
        """Read exactly the declared request body from the buffered client stream.

        ``rfile`` already holds any body bytes that arrived with the headers, so
        the raw connection must not be relayed before they are consumed.
        """
        length = int(headers.get("content-length", "0"))  # validated by ``_framing_ok``
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("truncated request body")
        return body

    def _tunnel(self, upstream: socket.socket) -> None:
        """Relay a CONNECT stream until either side closes it."""
        client = self.connection
        broker = self.server.broker
        deadline = time.monotonic() + min(600.0, broker.tunnel_idle_seconds)
        while not broker._stopping.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            readable, _, _ = select.select((client, upstream), (), (), min(0.25, remaining))
            if not readable:
                continue
            for source in readable:
                try:
                    data = source.recv(65536)
                    if data:
                        (upstream if source is client else client).sendall(data)
                except OSError:
                    return
                if not data:
                    return
                deadline = time.monotonic() + min(600.0, broker.tunnel_idle_seconds)

    def _response(self, status: HTTPStatus, body: bytes) -> None:
        self.wfile.write(
            f"HTTP/1.1 {status.value} {status.phrase}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Connection: close\r\n\r\n".encode("ascii") + body
        )
        self.wfile.flush()


class _BrokerServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, address: tuple[str, int], broker: "ObservableNetworkBroker") -> None:
        self.broker = broker
        super().__init__(address, _BrokerHandler)


@dataclass
class ObservableNetworkBroker:
    """Live loopback broker with admission-fenced route evidence.

    A broker created without an admission remains permissive for compatibility
    with the small legacy fixture. Production/provider journeys must call
    :meth:`register_admission` before starting traffic; then both the handshake
    and every absolute-form route are checked against the exact admission.
    """

    response_body: bytes | None = b"broker-response"
    events: list[BrokerEvent] = field(default_factory=list)
    expected_admission_digest: str = ""
    expected_nonce: str = ""
    allowed_routes: tuple[str, ...] = ()
    evidence_path: Path | None = None
    evidence_key: str = ""
    auth_token: str = ""
    require_route_auth: bool = False
    defer_evidence: bool = False
    tunnel_idle_seconds: float = 15.0
    _stopping: threading.Event = field(default_factory=threading.Event, init=False, repr=False)
    _strict: bool = field(default=False, init=False, repr=False)
    _handshake_verified: bool = field(default=False, init=False, repr=False)
    _admission: dict[str, Any] = field(default_factory=dict, init=False, repr=False)
    _server: _BrokerServer | None = field(default=None, init=False, repr=False)
    _thread: threading.Thread | None = field(default=None, init=False, repr=False)

    def register_admission(
        self,
        admission: Mapping[str, Any],
        *,
        allowed_routes: list[str] | tuple[str, ...] = (),
        evidence_path: str | Path | None = None,
        evidence_key: str = "",
        auth_token: str = "",
        require_route_auth: bool = False,
    ) -> "ObservableNetworkBroker":
        """Pre-register the host's immutable admission and route allowlist.

        ``require_route_auth`` additionally demands the per-route
        ``Proxy-Authorization: Bearer`` credential on every CONNECT and HTTP request.
        """
        if require_route_auth and not auth_token:
            raise ValueError("require_route_auth needs a broker auth token")
        self._admission = dict(admission)
        self.expected_admission_digest = hashlib.sha256(
            json.dumps(self._admission, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        ).hexdigest()
        self.expected_nonce = str(self._admission.get("network_nonce") or self._admission.get("nonce") or "")
        self.allowed_routes = tuple(str(item) for item in allowed_routes)
        self.evidence_path = Path(evidence_path) if evidence_path is not None else None
        self.evidence_key = str(evidence_key)
        self.auth_token = str(auth_token)
        self.require_route_auth = bool(require_route_auth)
        self._strict = True
        return self

    def _record(self, kind: str, detail: str, *, allowed: bool = True) -> None:
        self.events.append(BrokerEvent(kind, f"{detail}|allowed={str(allowed).lower()}"))
        if not self.defer_evidence:
            self._write_evidence()

    def _admission_allowed(self, digest: str, nonce: str, auth_token: str) -> bool:
        if not self._strict:
            return bool(digest)
        if not all(isinstance(value, str) and value.isascii() and value and len(value) <= 256
                   and not any(c.isspace() for c in value) for value in (digest, nonce, auth_token)):
            return False
        return bool(
            self.expected_admission_digest
            and hmac.compare_digest(digest, self.expected_admission_digest)
            and self.expected_nonce
            and hmac.compare_digest(nonce, self.expected_nonce)
            and self.auth_token
            and hmac.compare_digest(auth_token, self.auth_token)
        )

    def _proxy_authorized(self, presented: str) -> bool:
        """Verify an optional ``Proxy-Authorization: Bearer <token>`` credential."""
        if not (self._strict and self.auth_token):
            return True
        scheme, _, token = presented.partition(" ")
        return scheme.lower() == "bearer" and hmac.compare_digest(token.strip().encode(), self.auth_token.encode())

    def _route_allowed(self, target: str) -> bool:
        if not self._strict:
            return True
        try:
            parsed = urlsplit(target)
            parsed_port = parsed.port
        except ValueError:
            return False
        if (parsed.scheme not in {"http", "https", "tcp"} or not parsed.hostname
                or parsed.username is not None or parsed.password is not None):
            return False
        default_port = 443 if parsed.scheme == "https" else 80
        if parsed.scheme == "tcp":
            default_port = None
        actual_port = parsed_port or default_port
        for route in self.allowed_routes:
            candidate = str(route).strip()
            has_scheme = "://" in candidate
            try:
                declared = urlsplit(candidate if has_scheme else f"https://{candidate}")
                declared_port = declared.port
            except ValueError:
                continue
            if not declared.hostname or declared.hostname.lower() != parsed.hostname.lower():
                continue
            authority_only = declared.path in ("", "/") and not declared.query
            if parsed.scheme == "tcp" and not authority_only:
                # CONNECT exposes only an authority; reject any declaration carrying
                # a path or query restriction across every scheme/bare form.
                continue
            if has_scheme:
                # An explicit URL is exact: scheme, host, effective port and, for
                # HTTP(S) requests, path and query. It never widens to the host.
                https_tunnel = parsed.scheme == "tcp" and declared.scheme == "https" and authority_only
                if declared.scheme != parsed.scheme and not https_tunnel:
                    continue
                if declared_port is None:
                    declared_port = {"https": 443, "http": 80}.get(declared.scheme)
                if declared_port is None or declared_port != actual_port:
                    continue
                if parsed.scheme != "tcp" and (
                    (parsed.path or "/") != (declared.path or "/") or parsed.query != declared.query
                ):
                    continue
                return True
            # A bare ``host`` covers its resolved HTTP/HTTPS ports; a bare
            # ``host:port`` keeps its port fence.
            if declared_port is None or declared_port == actual_port:
                return True
        return False

    def _write_evidence(self) -> None:
        if not self.evidence_path or not self.evidence_key:
            return
        unsigned = {
            "schema_version": 1,
            "admission": dict(self._admission),
            "events": [{"kind": event.kind, "detail": event.detail} for event in self.events],
        }
        canonical = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
        payload = {
            **unsigned,
            "signature_algorithm": "hmac-sha256",
            "signature": hmac.new(self.evidence_key.encode(), canonical, hashlib.sha256).hexdigest(),
        }
        self.evidence_path.parent.mkdir(parents=True, exist_ok=True)
        self.evidence_path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")

    def start(self) -> "ObservableNetworkBroker":
        if self._server is not None:
            return self
        self._stopping.clear()
        self._server = _BrokerServer(("127.0.0.1", 0), self)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    @property
    def endpoint(self) -> str:
        if self._server is None:
            raise RuntimeError("broker is not started")
        host, port = self._server.server_address
        return f"http://{host}:{port}"

    def stop(self) -> None:
        self._stopping.set()
        if self._server is None:
            return
        self._server.shutdown()
        self._server.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2)
        self._server = None
        self._thread = None

    def finalize_evidence(self) -> None:
        """Rewrite signed evidence from broker-owned events after child exit."""
        self._write_evidence()

    def evidence(self) -> list[dict[str, Any]]:
        return [{"kind": event.kind, "detail": event.detail} for event in self.events]


__all__ = ["BrokerEvent", "ObservableNetworkBroker"]
