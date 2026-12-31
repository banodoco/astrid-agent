"""Vertex AI generation: URL policy, host-owned token and brokered REST transport.

A generated script never holds a Google credential and never opens its own
socket. The host resolves the one admitted ``generateContent`` URL, acquires a
short-lived access token itself, and sends a single ``POST`` through the live
loopback network broker, which only routes the admitted Vertex destination.
Redirects are never followed and the token is redacted from every message.
"""

from __future__ import annotations

import json
import math
import os
import re
import shlex
import socket
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from astrid.core.contracts.errors import AstridError
from astrid.core.generation.backends.base import BackendAdapter, GenerationResult
from astrid.core.generation.placement import PaidCallUnpriced
from astrid.core.util.http import trusted_httpx_client

if TYPE_CHECKING:
    import httpx

VERTEX_DEFAULT_LOCATION = "global"
VERTEX_DEFAULT_API_VERSION = "v1beta1"
VERTEX_GENERATE_CONTENT_OPERATION = "v1beta1:generateContent"

#: Trusted, conservative per-call USD-micros upper bounds for known Vertex image
#: models. A model absent here is unpriced and refuses paid execution.
VERTEX_SCRIPT_PRICE_CEILINGS_USD_MICROS: Mapping[str, int] = MappingProxyType({
    "gemini-nano-banana-3": 150_000,
    "gemini-2.5-flash-image": 60_000,
    "gemini-2.5-flash-image-preview": 60_000,
    "gemini-3-pro-image-preview": 200_000,
    "imagen-3.0-generate-002": 100_000,
    "imagen-4.0-generate-001": 100_000,
})

# The price table above bounds one *small text* request. Everything that makes a
# request cost more (media parts, large images, many candidates, long output) is
# refused here, so the envelope below is the billing contract.
_MAX_PAYLOAD_BYTES = 64 * 1024
_MAX_OUTPUT_TOKENS = 2048
_MAX_CONTENTS = 4
_MAX_PARTS = 4
_MAX_PART_CHARS = 16_384
_MAX_SYSTEM_PARTS = 2
_MAX_SYSTEM_CHARS = 4_096
_MAX_SAFETY_SETTINGS = 8
_MAX_SAFETY_VALUE_CHARS = 64
_PAYLOAD_KEYS = frozenset({"contents", "generationConfig", "systemInstruction", "safetySettings"})
_CONTENT_KEYS = frozenset({"role", "parts"})
_SAFETY_KEYS = frozenset({"category", "threshold", "method"})
_MODALITIES = frozenset({"TEXT", "IMAGE"})
_ASPECT_RATIOS = frozenset({"1:1", "3:4", "4:3", "9:16", "16:9", "2:3", "3:2", "4:5", "5:4"})
_IMAGE_SIZES = frozenset({"1K"})
_IMAGE_CONFIG_KEYS = frozenset({"aspectRatio", "aspect_ratio", "imageSize", "image_size"})
_GENERATION_CONFIG_KEYS = frozenset({
    "responseModalities", "response_modalities", "candidateCount", "candidate_count",
    "maxOutputTokens", "max_output_tokens", "temperature", "topP", "top_p", "topK", "top_k", "seed",
    "aspectRatio", "aspect_ratio", "imageConfig", "image_config",
})

_GLOBAL_HOST = "aiplatform.googleapis.com"
_LOCATION_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_PROJECT_RE = re.compile(r"^[a-zA-Z0-9._:-]+$")
_MODEL_RE = re.compile(r"^[a-zA-Z0-9._-]+$")
_API_VERSION_RE = re.compile(r"^v[0-9a-zA-Z]+$")
_DESTINATION_RE = re.compile(r"^(?:(?P<location>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)-)?aiplatform\.googleapis\.com:443$")
_PATH_RE = re.compile(
    rf"^/{re.escape(VERTEX_DEFAULT_API_VERSION)}/projects/(?P<project>[a-zA-Z0-9._:-]+)"
    r"/locations/(?P<location>[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)"
    r"/publishers/google/models/(?P<model>[a-zA-Z0-9._-]+):generateContent$"
)
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost"})
_CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"
_PROJECT_ENV = ("GOOGLE_CLOUD_PROJECT", "VERTEX_PROJECT", "GCLOUD_PROJECT")
_LOCATION_ENV = ("GOOGLE_VERTEX_LOCATION", "GOOGLE_CLOUD_LOCATION")
_TOKEN_COMMAND_ENV = "ASTRID_VERTEX_TOKEN_COMMAND"
_TOKEN_COMMAND_TIMEOUT_S = 30
_MAX_RESPONSE_BYTES = 64 * 1024 * 1024
_ERROR_BODY_CHARS = 500


class VertexAuthError(AstridError):
    """No Vertex access token could be acquired. Never carries the token."""


class VertexTransportError(AstridError):
    """The brokered Vertex request was refused or failed. Never carries the token."""


@dataclass(frozen=True)
class VertexAccessToken:
    """A short-lived access token. The value never appears in a repr."""

    token: str = field(repr=False)
    source: str


def redact_token(text: str, token: str | None) -> str:
    """Replace every occurrence of *token* in *text* with ``[REDACTED]``."""
    if not token:
        return text
    return text.replace(token, "[REDACTED]")


# ---------------------------------------------------------------------------
# Destination and URL policy
# ---------------------------------------------------------------------------


def _check_location(location: str) -> str:
    if not isinstance(location, str) or not _LOCATION_RE.fullmatch(location):
        raise ValueError(f"invalid Vertex location: {location!r}")
    return location


def _check_component(value: str, pattern: re.Pattern[str], what: str) -> str:
    if (not isinstance(value, str) or not pattern.fullmatch(value) or ".." in value):
        raise ValueError(f"invalid Vertex {what}: {value!r}")
    return value


def _vertex_host(location: str) -> str:
    return _GLOBAL_HOST if location == VERTEX_DEFAULT_LOCATION else f"{location}-{_GLOBAL_HOST}"


def vertex_destination_for_location(location: str = VERTEX_DEFAULT_LOCATION) -> str:
    """The one ``host:443`` destination a Vertex request for *location* may reach."""
    return f"{_vertex_host(_check_location(location))}:443"


def vertex_generate_content_url(
    *,
    project: str,
    model: str,
    location: str = VERTEX_DEFAULT_LOCATION,
    api_version: str = VERTEX_DEFAULT_API_VERSION,
) -> str:
    """The exact ``generateContent`` URL for one Google publisher model.

    Every component is validated so none can change the host, path or query.
    The scheme is always ``https``; there is no way to point it elsewhere.
    """
    _check_component(project, _PROJECT_RE, "project")
    _check_component(model, _MODEL_RE, "model")
    _check_component(api_version, _API_VERSION_RE, "API version")
    _check_location(location)
    return (f"https://{_vertex_host(location)}/{api_version}/projects/{project}/locations/{location}"
            f"/publishers/google/models/{model}:generateContent")


def vertex_script_price_ceiling_usd_micros(
    *,
    model: str,
    operation: str = VERTEX_GENERATE_CONTENT_OPERATION,
    max_calls: int = 1,
    price_table: Mapping[str, int] | None = None,
) -> int:
    """The trusted conservative USD-micros ceiling for *max_calls* of *model*; unpriced fails closed."""
    table = VERTEX_SCRIPT_PRICE_CEILINGS_USD_MICROS if price_table is None else price_table
    if operation != VERTEX_GENERATE_CONTENT_OPERATION:
        raise PaidCallUnpriced(f"unpriced Vertex operation: {operation!r}")
    if type(max_calls) is not int or max_calls != 1:
        raise PaidCallUnpriced("a single PaidCallApproval bounds exactly max_calls=1")
    unit = table.get(model) if isinstance(model, str) else None
    if type(unit) is not int or unit <= 0:
        raise PaidCallUnpriced(
            f"Vertex model {model!r} has no trusted conservative price ceiling; refusing unpriced paid execution"
        )
    return unit * max_calls


def _refuse(message: str) -> VertexTransportError:
    return VertexTransportError(message, code="vertex_payload_refused")


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _check_keys(value: Any, allowed: frozenset[str], what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _refuse(f"Vertex {what} must be an object")
    extra = sorted(str(key) for key in value if key not in allowed)
    if extra:
        raise _refuse(f"Vertex {what} has unsupported keys: {', '.join(extra)}")
    return value


def _check_text_parts(parts: Any, what: str, max_parts: int, max_chars: int) -> int:
    """Require ``1..max_parts`` text-only parts; return their total character count."""
    if not isinstance(parts, list) or not 1 <= len(parts) <= max_parts:
        raise _refuse(f"Vertex {what} needs 1 to {max_parts} parts")
    total = 0
    for part in parts:
        _check_keys(part, frozenset({"text"}), f"{what} part")
        text = part.get("text")
        if not isinstance(text, str) or not 1 <= len(text) <= max_chars:
            raise _refuse(f"Vertex {what} part text must be 1 to {max_chars} characters")
        total += len(text)
    return total


def _check_generation_config(config: Any) -> None:
    config = _check_keys(config, _GENERATION_CONFIG_KEYS, "generationConfig")
    # Proto JSON accepts camelCase and snake_case, so both spellings are bounded.
    for name in ("responseModalities", "response_modalities"):
        if name in config:
            modalities = config[name]
            if (not isinstance(modalities, list) or not 1 <= len(modalities) <= len(_MODALITIES)
                    or not all(isinstance(item, str) and item in _MODALITIES for item in modalities)):
                raise _refuse("Vertex responseModalities must be a list drawn from TEXT and IMAGE")
    for name in ("candidateCount", "candidate_count"):
        if name in config and (not _is_int(config[name]) or config[name] != 1):
            raise _refuse("Vertex candidateCount must be exactly 1")
    for name in ("maxOutputTokens", "max_output_tokens"):
        if name in config and (not _is_int(config[name]) or not 0 < config[name] <= _MAX_OUTPUT_TOKENS):
            raise _refuse(f"Vertex maxOutputTokens must be a positive integer of at most {_MAX_OUTPUT_TOKENS}")
    if "temperature" in config and (not _is_number(config["temperature"]) or not 0 <= config["temperature"] <= 2):
        raise _refuse("Vertex temperature must be a number from 0 to 2")
    for name in ("topP", "top_p"):
        if name in config and (not _is_number(config[name]) or not 0 <= config[name] <= 1):
            raise _refuse("Vertex topP must be a number from 0 to 1")
    for name in ("topK", "top_k"):
        if name in config and (not _is_int(config[name]) or not 1 <= config[name] <= 1000):
            raise _refuse("Vertex topK must be an integer from 1 to 1000")
    if "seed" in config and (not _is_int(config["seed"]) or not 0 <= config["seed"] < 2**31):
        raise _refuse("Vertex seed must be a non-negative 31-bit integer")
    for name in ("aspectRatio", "aspect_ratio"):
        if name in config and config[name] not in _ASPECT_RATIOS:
            raise _refuse("Vertex aspectRatio is not an admitted ratio")
    for name in ("imageConfig", "image_config"):
        if name in config:
            image = _check_keys(config[name], _IMAGE_CONFIG_KEYS, "imageConfig")
            for size in ("imageSize", "image_size"):
                if size in image and image[size] not in _IMAGE_SIZES:
                    raise _refuse("Vertex imageSize must be 1K")
            for ratio in ("aspectRatio", "aspect_ratio"):
                if ratio in image and image[ratio] not in _ASPECT_RATIOS:
                    raise _refuse("Vertex aspectRatio is not an admitted ratio")


def validate_vertex_generate_content_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Refuse any billable envelope beyond one bounded text ``generateContent`` call; return a clean copy.

    The accepted request is a few short text parts, one candidate, a 1K image
    tier and at most ``_MAX_OUTPUT_TOKENS`` output tokens, so the fixed price
    table in :data:`VERTEX_SCRIPT_PRICE_CEILINGS_USD_MICROS` bounds its cost.
    Media parts (``inlineData``, ``fileData``) and unknown keys are refused.
    """
    if not isinstance(payload, Mapping):
        raise _refuse("Vertex payload must be a JSON object")
    try:
        body = json.dumps(payload, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise _refuse(f"Vertex payload is not JSON serializable ({type(exc).__name__})") from None
    if len(body) > _MAX_PAYLOAD_BYTES:
        raise _refuse(f"Vertex payload exceeds {_MAX_PAYLOAD_BYTES} bytes")
    _check_keys(payload, _PAYLOAD_KEYS, "payload")
    contents = payload.get("contents")
    if not isinstance(contents, list) or not 1 <= len(contents) <= _MAX_CONTENTS:
        raise _refuse(f"Vertex payload requires 1 to {_MAX_CONTENTS} contents")
    for item in contents:
        _check_keys(item, _CONTENT_KEYS, "content")
        if "role" in item and item["role"] != "user":
            raise _refuse("Vertex content role must be user")
        _check_text_parts(item.get("parts"), "content", _MAX_PARTS, _MAX_PART_CHARS)
    if "systemInstruction" in payload:
        instruction = _check_keys(payload["systemInstruction"], _CONTENT_KEYS, "systemInstruction")
        if _check_text_parts(instruction.get("parts"), "systemInstruction", _MAX_SYSTEM_PARTS,
                             _MAX_SYSTEM_CHARS) > _MAX_SYSTEM_CHARS:
            raise _refuse(f"Vertex systemInstruction exceeds {_MAX_SYSTEM_CHARS} characters")
    if "safetySettings" in payload:
        settings = payload["safetySettings"]
        if not isinstance(settings, list) or len(settings) > _MAX_SAFETY_SETTINGS:
            raise _refuse(f"Vertex safetySettings must be a list of at most {_MAX_SAFETY_SETTINGS}")
        for setting in settings:
            _check_keys(setting, _SAFETY_KEYS, "safety setting")
            if not all(isinstance(v, str) and 0 < len(v) <= _MAX_SAFETY_VALUE_CHARS for v in setting.values()):
                raise _refuse("Vertex safety setting values must be short strings")
    clean = json.loads(body)
    config = clean.setdefault("generationConfig", {})
    _check_generation_config(config)
    # An omitted bound is not an unbounded request: the host states it.
    if "candidateCount" not in config and "candidate_count" not in config:
        config["candidateCount"] = 1
    if "maxOutputTokens" not in config and "max_output_tokens" not in config:
        config["maxOutputTokens"] = _MAX_OUTPUT_TOKENS
    return clean


def _first_value(environ: Mapping[str, str], names: Sequence[str]) -> str | None:
    for name in names:
        value = environ.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def resolve_vertex_project(*, explicit: str | None = None, environ: Mapping[str, str] | None = None) -> str:
    """The Google Cloud project: explicit value, then the environment."""
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    project = _first_value(os.environ if environ is None else environ, _PROJECT_ENV)
    if project is None:
        raise AstridError(
            "Vertex project is not configured",
            code="vertex_project_missing",
            field="project",
            fix=f"Set one of {', '.join(_PROJECT_ENV)} or pass the project explicitly.",
        )
    return project


def resolve_vertex_location(*, explicit: str | None = None, environ: Mapping[str, str] | None = None) -> str:
    """The Vertex location: explicit value, then the environment, then ``global``."""
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    return _first_value(os.environ if environ is None else environ, _LOCATION_ENV) or VERTEX_DEFAULT_LOCATION


# ---------------------------------------------------------------------------
# Host-owned token acquisition
# ---------------------------------------------------------------------------


def _token_from_application_credentials(path: str) -> VertexAccessToken | None:
    credentials_path = Path(path).expanduser()
    if not credentials_path.is_file():
        return None
    try:
        import google.auth
        from google.auth.exceptions import GoogleAuthError
        from google.auth.transport.requests import Request
    except ImportError as exc:
        raise VertexAuthError(
            f"Vertex application credentials could not be read ({type(exc).__name__})",
            code="vertex_auth_failed",
            fix="Install google-auth, or provide GOOGLE_CLOUD_ACCESS_TOKEN.",
        ) from None
    try:
        credentials, _project = google.auth.load_credentials_from_file(
            str(credentials_path), scopes=[_CLOUD_PLATFORM_SCOPE]
        )
        credentials.refresh(Request())
        token = credentials.token
    except (GoogleAuthError, OSError, TypeError, ValueError) as exc:
        # google-auth reports every failure of the credential file, its scopes and the refresh
        # transport under its own error family, alongside the file and JSON errors it reads.
        raise VertexAuthError(
            f"Vertex application credentials could not mint an access token ({type(exc).__name__})",
            code="vertex_auth_failed",
            fix="Check GOOGLE_APPLICATION_CREDENTIALS, or provide GOOGLE_CLOUD_ACCESS_TOKEN.",
        ) from None
    if not isinstance(token, str) or not token.strip():
        return None
    return VertexAccessToken(token.strip(), "application_credentials")


def _token_from_command(command: Sequence[str]) -> VertexAccessToken:
    argv = [str(part) for part in command]
    if not argv or not argv[0]:
        raise VertexAuthError("Vertex token command is empty", code="vertex_auth_failed")
    argv[0] = str(Path(argv[0]).expanduser())
    try:
        completed = subprocess.run(
            argv, capture_output=True, text=True, timeout=_TOKEN_COMMAND_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise VertexAuthError(
            f"Vertex token command could not run ({type(exc).__name__})",
            code="vertex_auth_failed",
            fix=f"Check {_TOKEN_COMMAND_ENV}.",
        ) from None
    token = completed.stdout.strip()
    if completed.returncode != 0 or not token:
        # The helper's stderr is its own diagnostic; it is never copied here.
        raise VertexAuthError(
            f"Vertex token command failed (exit {completed.returncode})",
            code="vertex_auth_failed",
            fix=f"Check {_TOKEN_COMMAND_ENV}.",
        )
    return VertexAccessToken(token, "token_command")


def acquire_vertex_access_token(
    *,
    environ: Mapping[str, str] | None = None,
    explicit_token: str | None = None,
    token_command: Sequence[str] | None = None,
) -> VertexAccessToken:
    """Acquire a Vertex access token on the host, in a fixed order.

    1. ``explicit_token``; 2. ``GOOGLE_CLOUD_ACCESS_TOKEN`` (the shared Astrid
    credential store when *environ* is not given); 3. the service-account or
    external-account file named by ``GOOGLE_APPLICATION_CREDENTIALS``;
    4. a host token helper (*token_command* or ``ASTRID_VERTEX_TOKEN_COMMAND``).
    """
    if isinstance(explicit_token, str) and explicit_token.strip():
        return VertexAccessToken(explicit_token.strip(), "explicit")

    env = os.environ if environ is None else environ
    if environ is None:
        from astrid.core.util.credentials_scope import CredentialsScope

        try:
            stored = CredentialsScope.get_local("vertex")
        except AstridError:
            stored = ""
    else:
        stored = env.get("GOOGLE_CLOUD_ACCESS_TOKEN", "")
    if isinstance(stored, str) and stored.strip():
        return VertexAccessToken(stored.strip(), "environment")

    credentials_file = env.get("GOOGLE_APPLICATION_CREDENTIALS")
    if isinstance(credentials_file, str) and credentials_file.strip():
        minted = _token_from_application_credentials(credentials_file.strip())
        if minted is not None:
            return minted

    command = token_command
    if command is None:
        raw = env.get(_TOKEN_COMMAND_ENV, "")
        command = shlex.split(raw) if isinstance(raw, str) and raw.strip() else None
    if command:
        return _token_from_command(command)

    raise VertexAuthError(
        "No Vertex access token is available",
        code="vertex_auth_missing",
        fix=(f"Set GOOGLE_CLOUD_ACCESS_TOKEN, point GOOGLE_APPLICATION_CREDENTIALS at a credentials file, "
             f"or set {_TOKEN_COMMAND_ENV} to a host token helper."),
    )


# ---------------------------------------------------------------------------
# Brokered REST transport
# ---------------------------------------------------------------------------


class VertexScriptTransport:
    """Send one ``generateContent`` POST through the admitted loopback broker.

    The URL, its destination and the broker are fixed at construction by the
    host. The URL must be the ``https`` Vertex endpoint for the admitted
    destination. The request never leaves the process except through the broker
    after its admission handshake, never follows a redirect, and the token
    exists only inside :meth:`post`.

    The request goes out as an HTTPS ``CONNECT`` tunnel through the broker
    (``httpx.Proxy`` carrying the broker credential), with certificate
    verification from :func:`astrid.core.util.http.trusted_httpx_client`.

    ``_http_client_factory`` is test-only: called as ``factory(proxy=<httpx.Proxy>,
    follow_redirects=False, trust_env=False, timeout=<seconds>)`` it returns the
    ``httpx.Client`` used for the one POST (default :func:`trusted_httpx_client`).
    The URL, destination, payload, handshake and broker-auth checks still run
    unchanged.
    """

    def __init__(
        self,
        *,
        url: str,
        expected_destination: str,
        broker_endpoint: str,
        broker_auth_token: str = "",
        admission_digest: str = "",
        nonce: str = "",
        token_provider: Callable[[], VertexAccessToken] | None = None,
        timeout_s: float = 120.0,
        environ: Mapping[str, str] | None = None,
        _http_client_factory: Callable[..., "httpx.Client"] | None = None,
    ) -> None:
        self.url = url
        self.expected_destination = expected_destination
        self.broker_endpoint = broker_endpoint
        self.broker_auth_token = broker_auth_token
        self.admission_digest = admission_digest
        self.nonce = nonce
        self.token_provider = token_provider
        self.timeout_s = timeout_s
        self.environ = environ
        self._http_client_factory = _http_client_factory or trusted_httpx_client

    def __repr__(self) -> str:
        return f"VertexScriptTransport(destination={self.expected_destination!r})"

    # -- validation ---------------------------------------------------------

    def _check_target(self) -> tuple[Any, str, int]:
        """Return the parsed URL, its host and port after proving it is the admitted one."""
        try:
            parsed = urlsplit(self.url)
            port = parsed.port
        except ValueError as exc:
            raise VertexTransportError("Vertex URL is malformed", code="vertex_url_refused") from exc
        host = (parsed.hostname or "").lower()
        path = _PATH_RE.fullmatch(parsed.path)
        if (parsed.scheme != "https" or not host or parsed.username is not None
                or parsed.password is not None or parsed.query or parsed.fragment
                or "?" in self.url or "#" in self.url or path is None):
            raise VertexTransportError(
                "Vertex request must target one https generateContent URL", code="vertex_url_refused"
            )
        port = port or 443
        destination = _DESTINATION_RE.fullmatch(str(self.expected_destination))
        if (destination is None or f"{host}:{port}" != self.expected_destination
                or (destination.group("location") or VERTEX_DEFAULT_LOCATION) != path.group("location")):
            raise VertexTransportError(
                "Vertex request destination is not the admitted destination", code="vertex_destination_refused"
            )
        return parsed, host, port

    def _broker_address(self) -> tuple[str, int]:
        try:
            broker = urlsplit(self.broker_endpoint or "")
            port = broker.port
        except ValueError:
            broker, port = None, None
        if (broker is None or broker.scheme != "http" or broker.hostname not in _LOOPBACK_HOSTS
                or port is None):
            raise VertexTransportError(
                "Vertex requests require the admitted loopback network broker", code="vertex_broker_missing"
            )
        return broker.hostname, port

    def _handshake(self, broker_host: str, broker_port: int) -> None:
        hello = f"ASTRID-BROKER/1 HELLO {self.admission_digest} {self.nonce} {self.broker_auth_token}\n"
        try:
            with socket.create_connection((broker_host, broker_port), timeout=min(self.timeout_s, 10.0)) as sock:
                sock.sendall(hello.encode("ascii"))
                reply = sock.recv(64).decode("ascii", "replace").strip()
        except (OSError, UnicodeEncodeError) as exc:
            raise VertexTransportError(
                f"network broker handshake failed ({type(exc).__name__})", code="vertex_broker_handshake"
            ) from None
        if reply != "ASTRID-BROKER/1 OK":
            raise VertexTransportError("network broker rejected admission", code="vertex_broker_handshake")

    def _require_broker_material(self) -> None:
        if not all(isinstance(value, str) and value.strip() and not any(c.isspace() for c in value)
                   for value in (self.admission_digest, self.nonce, self.broker_auth_token)):
            raise VertexTransportError(
                "Vertex requests require the broker admission digest, nonce and auth token",
                code="vertex_broker_auth_missing",
            )

    def _acquire_token(self) -> VertexAccessToken:
        issued = self.token_provider() if self.token_provider is not None else acquire_vertex_access_token(
            environ=self.environ
        )
        if not isinstance(issued, VertexAccessToken) or not issued.token:
            raise VertexAuthError("Vertex token provider returned no token", code="vertex_auth_failed")
        return issued

    # -- request ------------------------------------------------------------

    def post(self, payload: Mapping[str, Any], *, before_post: Callable[[], None] | None = None) -> dict[str, Any]:
        """POST *payload* as JSON and return the decoded JSON object response.

        ``before_post`` runs after the handshake and token acquisition, immediately before
        the request leaves the host; anything it raises propagates with nothing sent.
        """
        validated = validate_vertex_generate_content_payload(payload)
        body = json.dumps(validated, allow_nan=False, separators=(",", ":")).encode("utf-8")
        self._check_target()
        self._require_broker_material()
        broker_host, broker_port = self._broker_address()
        self._handshake(broker_host, broker_port)
        issued = self._acquire_token()
        token = issued.token

        import httpx

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        proxy = httpx.Proxy(
            url=f"http://{broker_host}:{broker_port}",
            headers={"Proxy-Authorization": f"Bearer {self.broker_auth_token}"},
        )
        try:
            with self._http_client_factory(
                proxy=proxy, follow_redirects=False, trust_env=False, timeout=self.timeout_s
            ) as client:
                if before_post is not None:
                    before_post()
                with client.stream("POST", self.url, content=body, headers=headers) as response:
                    status = response.status_code
                    chunks: list[bytes] = []
                    received = 0
                    for chunk in response.iter_bytes():
                        received += len(chunk)
                        if received > _MAX_RESPONSE_BYTES:
                            break
                        chunks.append(chunk)
            raw = b"".join(chunks)
            too_large = received > _MAX_RESPONSE_BYTES
        except (OSError, httpx.HTTPError) as exc:
            raise VertexTransportError(
                redact_token(f"Vertex request failed ({type(exc).__name__}: {exc})", token),
                code="vertex_transport_failed",
            ) from None

        if 300 <= status < 400:
            raise VertexTransportError(
                f"Vertex response redirect ({status}) was refused", code="vertex_redirect_refused"
            )
        if too_large:
            raise VertexTransportError("Vertex response is too large", code="vertex_response_invalid")
        text = redact_token(raw.decode("utf-8", "replace"), token)
        if not 200 <= status < 300:
            raise VertexTransportError(
                f"Vertex request failed with HTTP {status}: {text[:_ERROR_BODY_CHARS]}",
                code="vertex_http_error",
            )
        try:
            decoded = json.loads(text)
        except ValueError:
            decoded = None
        if not isinstance(decoded, dict):
            raise VertexTransportError("Vertex response was not a JSON object", code="vertex_response_invalid")
        return decoded


# ---------------------------------------------------------------------------
# Backend adapter
# ---------------------------------------------------------------------------


class VertexBackend(BackendAdapter):
    """Registry presence for the managed ``vertex`` provider.

    Vertex runs only through a generated script and the brokered, host-credentialed
    :class:`VertexScriptTransport`; the catalog has no Vertex model entries to dispatch.
    """

    def __init__(self, env_file: Path | None = None) -> None:
        self._env_file = env_file

    def generate(self, entry: Any, mode: str, params: dict[str, Any], out_dir: Path) -> GenerationResult:
        raise AstridError(
            "The vertex backend runs only through a generated script",
            code="vertex_script_only",
            fix="Use `astrid generate script` with a Vertex provider.",
        )


__all__ = [
    "VERTEX_DEFAULT_API_VERSION",
    "VERTEX_DEFAULT_LOCATION",
    "VERTEX_GENERATE_CONTENT_OPERATION",
    "VERTEX_SCRIPT_PRICE_CEILINGS_USD_MICROS",
    "VertexAccessToken",
    "VertexAuthError",
    "VertexBackend",
    "VertexScriptTransport",
    "VertexTransportError",
    "acquire_vertex_access_token",
    "redact_token",
    "resolve_vertex_location",
    "resolve_vertex_project",
    "vertex_destination_for_location",
    "validate_vertex_generate_content_payload",
    "vertex_generate_content_url",
    "vertex_script_price_ceiling_usd_micros",
]
