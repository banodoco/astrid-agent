"""Pack-local per-call transport interface (Plan 133, M1).

A provider transports one approved job as one remote call. Unlike the
retained-machine (lease) shape, there is nothing to claim or release:
``submit`` returns the provider's call ID immediately, and that ID is
the durable identity a caller keeps to reattach after a restart.

Lifecycle::

    accepted -> queued -> running -> succeeded | failed | cancelled | expired

``accepted`` means the provider took the submission and returned an
ID. ``expired`` means the provider deadline passed before completion;
no result will arrive, and it is distinct from ``cancelled`` (the
caller asked and the provider confirmed) and from ``failed`` (the
function ran and reported an error). Terminal states are absorbing:
once reached, a call never changes state again. Cancelling a call
that is already terminal is a no-op that returns its current status,
so cancellation racing completion is safe to issue.

``fetch`` returns a result only for a ``succeeded`` call. Status,
cancel and fetch on an unknown call ID raise ``UnknownCallError``;
a transport must never fabricate a state for an ID it does not hold.

A durable call ID is the only way back to a call after a restart
(Plan 133, M4). ``status`` on that ID reattaches; a call the provider
no longer holds, or whose result expired before it was fetched, is
reported, never replaced by another submission. A lost response is not
a call state: it is raised, and the caller reattaches to learn the
real one. ``cancel`` reports ``cancelled`` only after the provider
acknowledged the stop. A call that completed while the stop was in
flight keeps its own terminal state, so it is never reported as
cancelled. The provider keeps reporting a call this transport
stopped as cancelled, however it words the report; the same report
about a call nobody here stopped is a ``failed`` call.

One transport holds one client for one attempt. A result the
provider already delivered is kept for ``fetch``, so a call is
downloaded once; ``close`` releases the client after use.

``ModalTransport`` at the bottom of this module is the ``CallTransport``
over the pinned Modal SDK (Plan 133).
"""

from __future__ import annotations

import hashlib
import os
import re
import tomllib
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from astrid.core.contracts.errors import AstridError
from astrid.core.util.secrets import load_local_api_key_with_source


class CallState(StrEnum):
    ACCEPTED = "accepted"
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    EXPIRED = "expired"

    @property
    def is_terminal(self) -> bool:
        return self in TERMINAL_STATES


TERMINAL_STATES = frozenset(
    {CallState.SUCCEEDED, CallState.FAILED, CallState.CANCELLED, CallState.EXPIRED}
)
NON_TERMINAL_STATES = frozenset(
    {CallState.ACCEPTED, CallState.QUEUED, CallState.RUNNING}
)


@dataclass(frozen=True)
class CallRequest:
    """One approved job handed to the provider.

    ``payload`` is opaque to the transport. ``timeout_seconds`` is
    the provider-side deadline after which an unfinished call expires.
    """

    job_id: str
    target: str
    payload: bytes = b""
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class CallHandle:
    """Return value of ``submit``: the durable remote identity."""

    call_id: str
    state: CallState
    job_id: str


@dataclass(frozen=True)
class CallStatus:
    call_id: str
    state: CallState
    error: str | None = None

    @property
    def is_terminal(self) -> bool:
        return self.state.is_terminal


@dataclass(frozen=True)
class CallResult:
    call_id: str
    payload: bytes
    sha256: str

    @classmethod
    def of(cls, call_id: str, payload: bytes) -> "CallResult":
        return cls(call_id=call_id, payload=payload, sha256=hashlib.sha256(payload).hexdigest())


class TransportError(RuntimeError):
    """Base class for transport refusals."""


class UnknownCallError(TransportError, LookupError):
    """The transport holds no call with this ID."""

    def __init__(self, call_id: str):
        super().__init__(f"unknown call id: {call_id}")
        self.call_id = call_id


class CallNotReadyError(TransportError):
    """Fetch was asked for a result before the call reached a terminal state."""

    def __init__(self, call_id: str, state: CallState):
        super().__init__(f"call {call_id} has no result while {state.value}")
        self.call_id = call_id
        self.state = state


class CallNotSucceededError(TransportError):
    """Fetch was asked for a result from a call that ended without one."""

    def __init__(self, call_id: str, state: CallState, error: str | None = None):
        super().__init__(f"call {call_id} ended {state.value} without a result")
        self.call_id = call_id
        self.state = state
        self.error = error


@runtime_checkable
class CallTransport(Protocol):
    """The per-call surface a provider adapter implements."""

    def submit(self, request: CallRequest) -> CallHandle: ...

    def status(self, call_id: str) -> CallStatus: ...

    def cancel(self, call_id: str) -> CallStatus: ...

    def fetch(self, call_id: str) -> CallResult: ...


def wait_for_terminal(
    transport: CallTransport, call_id: str, *, max_polls: int = 100
) -> CallStatus:
    """Poll ``status`` until the call is terminal; raise ``TimeoutError`` otherwise."""
    for _ in range(max_polls):
        status = transport.status(call_id)
        if status.is_terminal:
            return status
    raise TimeoutError(f"call {call_id} not terminal after {max_polls} polls")


# --- Modal SDK adapter (Plan 133, M3) ---------------------------------------#
#
# ``ModalTransport`` is the ``CallTransport`` over the pinned Modal SDK. It
# calls only public SDK surfaces: ``Client.from_credentials``,
# ``Function.from_name(...).info(refresh=True)``, ``Function.spawn``,
# ``Volume.from_name(...).hydrate()``, ``FunctionCall.from_id(...).get`` and
# ``FunctionCall.cancel``. The deployment it resolves is operator-deployed
# and pinned; this adapter never deploys, builds an image or substitutes a
# provider.

DEPLOYMENT_FIELDS = frozenset({
    "app", "environment", "function", "image_id", "cache_volume", "gpu",
    "max_run_seconds", "usd_micros_per_second", "setup_usd_micros",
    "storage_usd_micros", "transfer_usd_micros",
    # Plan 146 DP-1: the sealed facts a call is bound to. ``build_identity`` carries
    # ``gpu`` too, so a build that only changes the GPU is a different pin.
    "baked_manifest_sha256", "object_info_sha256", "build_identity",
})
#: One pinned digest: ``sha256:<64 lower hex>``.
_SEAL = re.compile(r"^sha256:[0-9a-f]{64}$")
#: The four image fields a ``build_identity`` names.
_BUILD_IDENTITY_FIELDS = ("base_engine_revision", "recipe", "overlay_code_digest", "gpu")
SKILL = "astrid/packs/cloud_tools/docs/SKILL.md"


def provider_account_ref(token_id: str) -> str:
    """The provider binding one paid-call approval names, as a 64-character hex digest.

    ``sha256(b"modal\\x00" + token_id)``: only the token *id* enters the digest, never the
    secret, and the token itself never leaves the caller. This is the single home of the
    value the machine binding stamps and the operator CLI reports.
    """
    return hashlib.sha256(b"modal\x00" + token_id.strip().encode("utf-8")).hexdigest()


#: The release the SDK is pinned to. This is the one line every SDK-missing refusal hands the
#: caller, so a machine without the ``dev`` extra is told exactly what to run rather than what to
#: read. It mirrors ``pyproject.toml``'s ``dev`` extra, which a test keeps equal to it.
MODAL_REQUIREMENT = "modal[api-proxy-support]==1.7.0"
#: The two variables one Modal token pair is read from, in the shared file and the environment.
TOKEN_ID_ENV = "MODAL_TOKEN_ID"
TOKEN_SECRET_ENV = "MODAL_TOKEN_SECRET"
#: The variable that names which ``.modal.toml`` profile to read, as Modal's own CLI reads it.
MODAL_PROFILE_ENV = "MODAL_PROFILE"
#: The variable that points at the Modal config file itself, as Modal's own CLI reads it.
MODAL_CONFIG_ENV = "MODAL_CONFIG_PATH"
#: Modal's own fallback profile name when a config file marks no profile active.
DEFAULT_PROFILE = "default"
#: The two spellings one ``.modal.toml`` profile section may hold its pair under: Modal's own
#: (``token_id``/``token_secret``, what its CLI and ``modal token set`` write) and the short forms.
_PROFILE_KEYS = (("token_id", "id"), ("token_secret", "secret"))


def install_hint() -> str:
    """The one actionable line an interpreter without the pinned SDK is told to run."""
    return f"pip install '{MODAL_REQUIREMENT}' (see {SKILL})"


def modal_config_path(environ: Mapping[str, str] | None = None) -> Path:
    """The Modal configuration file to read, as Modal's own CLI resolves it."""
    env = os.environ if environ is None else environ
    override = env.get(MODAL_CONFIG_ENV, "").strip()
    return Path(override).expanduser() if override else Path.home() / ".modal.toml"


class CredentialRefusal(TransportError):
    """The Modal token pair cannot be resolved, and the reason is the caller's to fix.

    ``code`` is the stable name the operator CLI reports it under. No refusal ever carries a
    credential value: a token id or secret is only ever handed to an SDK client.
    """

    def __init__(self, message: str, *, code: str = "credentials_missing") -> None:
        super().__init__(message)
        self.code = code


def resolve_credentials(environ: Mapping[str, str] | None = None) -> tuple[str, str]:
    """The one Modal token pair this pack uses: ``astrid.env``, the environment, then a profile.

    Precedence is the shared file first, then the process environment, exactly as every other
    Astrid credential resolves (``secrets.load_local_api_key_with_source``); a machine that holds
    its tokens only in a Modal configuration file is served by its own explicitly selected profile.

    A token is one pair, and the pair is read from *one* source: the two halves are never mixed
    across sources, because half a pair from here and half from there silently targets an account
    neither source names. A source that holds one half and not the other is refused rather than
    completed from another source — including from a ``.modal.toml`` profile — and the refusal
    names the half that is missing. Nothing here logs, echoes or returns a value to any caller but
    the SDK client.
    """
    env = os.environ if environ is None else environ
    held = {name: _shared_credential(name, env) for name in (TOKEN_ID_ENV, TOKEN_SECRET_ENV)}
    present = {name: found for name, found in held.items() if found[0]}
    if present:
        missing = [name for name in (TOKEN_ID_ENV, TOKEN_SECRET_ENV) if name not in present]
        sources = {found[1] for found in present.values()}
        if missing or len(sources) > 1:
            raise CredentialRefusal(_mixed_pair_message(present, missing), code="credentials_partial")
        return held[TOKEN_ID_ENV][0], held[TOKEN_SECRET_ENV][0]
    return _profile_pair(env)


def _mixed_pair_message(present: Mapping[str, tuple[str, str]],
                        missing: Sequence[str]) -> str:
    """Why this pair was refused, naming only the variable names and never a value."""
    configured = ", ".join(f"{name} in the {_source_name(source)}"
                           for name, (_value, source) in sorted(present.items()))
    if missing:
        reason = f"only {configured} is set, and {' and '.join(missing)} is set nowhere"
    else:
        reason = f"{configured} come from different sources"
    return (f"{reason}; a Modal token is one pair and its two halves are never taken from different "
            f"sources. Set both in the shared astrid.env or the environment, or name a complete "
            f"profile with {MODAL_PROFILE_ENV}")


def _source_name(source: str) -> str:
    """One credential source, in the words an operator can act on."""
    return {"astrid_env_file": "shared astrid.env", "environment": "environment",
            "explicit": "explicit value", "env_file": "named env file"}.get(source, source or "unknown source")


def profile_name(environ: Mapping[str, str] | None = None) -> str | None:
    """The ``.modal.toml`` profile this machine would read, or ``None`` when it has no such file."""
    env = os.environ if environ is None else environ
    path = modal_config_path(env)
    if not path.is_file():
        return None
    named = env.get(MODAL_PROFILE_ENV, "").strip()
    sections = _profile_sections(path)
    if named:
        return named if named in sections else None
    return _active_profile(sections)


def _shared_credential(name: str, environ: Mapping[str, str]) -> tuple[str, str]:
    """One credential and the source holding it: the shared ``astrid.env``, then the environment."""
    try:
        value, source = load_local_api_key_with_source(name, environ=environ)
    except AstridError:
        return "", ""
    stripped = value.strip()
    return (stripped, source if stripped else "")


def _profile_sections(path: Path) -> dict[str, Any]:
    try:
        sections = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CredentialRefusal(
            f"the Modal configuration {path} is unreadable: {exc}", code="credentials_config") from exc
    return sections if isinstance(sections, dict) else {}


def _active_profile(sections: Mapping[str, Any]) -> str | None:
    """Modal's own resolution: the section marked active, else ``default``, else a lone section."""
    for name, values in sections.items():
        if isinstance(values, Mapping) and values.get("active", False) is True:
            return name
    if DEFAULT_PROFILE in sections:
        return DEFAULT_PROFILE
    return next(iter(sections)) if len(sections) == 1 else None


def _profile_pair(environ: Mapping[str, str]) -> tuple[str, str]:
    """The pair one ``.modal.toml`` profile holds, or a refusal naming what to configure instead."""
    path = modal_config_path(environ)
    hint = (f"set {TOKEN_ID_ENV} and {TOKEN_SECRET_ENV} in the shared astrid.env or the environment, "
            f"or name a complete profile in {path} with {MODAL_PROFILE_ENV}")
    if not path.is_file():
        raise CredentialRefusal(f"no Modal credential is configured: {hint}")
    sections = _profile_sections(path)
    profile = environ.get(MODAL_PROFILE_ENV, "").strip() or _active_profile(sections)
    if profile is None:
        raise CredentialRefusal(
            f"{path} marks no active profile: {hint}", code="credentials_config")
    section = sections.get(profile)
    if not isinstance(section, Mapping):
        raise CredentialRefusal(
            f"no profile {profile!r} in {path}: {hint}", code="credentials_config")
    pair = tuple(str(_section_value(section, keys)).strip() for keys in _PROFILE_KEYS)
    if not all(pair):
        raise CredentialRefusal(
            f"the Modal profile {profile!r} in {path} does not hold a complete token pair: {hint}",
            code="credentials_config")
    return pair  # type: ignore[return-value]


def _section_value(section: Mapping[str, Any], keys: tuple[str, ...]) -> str:
    for key in keys:
        value = section.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def credential_report(environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """What can be said about the token pair without ever stating a value.

    ``provider_account_ref`` is the digest a paid call approval names, so it is safe to report; the
    token id and the token secret are not, and only their presence is ever stated.
    """
    try:
        pair = resolve_credentials(environ)
    except CredentialRefusal:
        return {"token_id": "missing", "token_secret": "missing", "provider_account_ref": None}
    return {"token_id": "present", "token_secret": "present",
            "provider_account_ref": provider_account_ref(pair[0])}


class SdkUnavailableError(TransportError):
    """The pinned Modal SDK is not importable in this interpreter."""

    def __init__(self) -> None:
        super().__init__(f"the Modal SDK is not installed; run {install_hint()}")


class DeploymentRefused(TransportError):
    """The pinned deployment is absent or differs from its approval.

    ``fix`` carries the setup instruction the caller receives before any
    upload or spawn. Nothing has been sent to the provider.
    """

    def __init__(self, reason: str, fix: str) -> None:
        super().__init__(f"{reason}. {fix}")
        self.fix = fix


class DeploymentMissingError(DeploymentRefused):
    pass


class ImageMismatchError(DeploymentRefused):
    pass


class CacheMissingError(DeploymentRefused):
    pass


class ResultFormatError(TransportError):
    """The worker returned something other than the agreed result document."""


class CancelUnconfirmedError(TransportError):
    """The provider did not acknowledge the stop; the call's state is unknown."""

    def __init__(self, call_id: str, cause: BaseException):
        super().__init__(
            f"call {call_id} was not confirmed cancelled ({type(cause).__name__}: {cause})")
        self.call_id = call_id


def _sdk():
    try:
        import modal
    except ImportError as exc:  # pragma: no cover - depends on the interpreter
        raise SdkUnavailableError() from exc
    return modal


@dataclass(frozen=True)
class Deployment:
    """One resolved, image-checked worker function on the pinned cache volume."""

    app: str
    environment: str
    function: Any  # modal.Function


def check_deployment(deployment: Mapping[str, Any]) -> None:
    """Refuse a pin record that does not name one complete worker deployment."""
    if set(deployment) != DEPLOYMENT_FIELDS:
        raise ValueError("the modal deployment pin must declare exactly " + ", ".join(sorted(DEPLOYMENT_FIELDS)))
    for name in ("app", "environment", "function", "cache_volume", "gpu"):
        if not isinstance(deployment[name], str) or not deployment[name].strip():
            raise ValueError(f"the modal deployment pin lacks {name}")
    if (isinstance(deployment["max_run_seconds"], bool)
            or not isinstance(deployment["max_run_seconds"], (int, float))
            or deployment["max_run_seconds"] <= 0):
        raise ValueError("the modal deployment pin needs a positive max_run_seconds")
    # The sealed facts are absent on the shipped unpinned record; a recorded pin states
    # them, and the worker attests them before any GPU work (Plan 146 DP-1).
    for name in ("baked_manifest_sha256", "object_info_sha256"):
        value = deployment[name]
        if value is not None and (not isinstance(value, str) or _SEAL.match(value) is None):
            raise ValueError(f"the modal deployment pin's {name} must be 'sha256:<64 hex>' or null")
    identity = deployment["build_identity"]
    if identity is None:
        return
    if (not isinstance(identity, Mapping) or set(identity) != set(_BUILD_IDENTITY_FIELDS)
            or any(not isinstance(identity[name], str) or not identity[name].strip()
                   for name in _BUILD_IDENTITY_FIELDS)
            or _SEAL.match(identity["overlay_code_digest"]) is None):
        raise ValueError("the modal deployment pin's build_identity must name "
                         + ", ".join(_BUILD_IDENTITY_FIELDS))
    if identity["gpu"] != deployment["gpu"]:
        raise ValueError("the modal deployment pin's build_identity.gpu must equal its pinned gpu")


class ModalTransport:
    """``CallTransport`` over the pinned Modal SDK.

    ``deployment`` is the pack's pinned worker record. ``resolve`` looks the
    deployment up with the given token credentials and refuses, before any
    upload or spawn, when the function, its approved image or the approved
    model cache volume is absent.
    """

    def __init__(self, deployment: Mapping[str, Any], *, token_id: str, token_secret: str):
        check_deployment(deployment)
        self.deployment = dict(deployment)
        self._credentials = (token_id, token_secret)
        self._client = None
        self._results: dict[str, Any] = {}  # call ID -> result the provider already delivered
        self._stopped: set[str] = set()  # call IDs whose stop the provider acknowledged

    def _connect(self):
        if self._client is None:
            self._client = _sdk().Client.from_credentials(*self._credentials)
        return self._client

    def resolve(self) -> Deployment:
        """Look up the pinned function and refuse an unapproved image or cache."""
        sdk = _sdk()
        errors = sdk.exception
        client = self._connect()
        try:
            function = sdk.Function.from_name(
                self.deployment["app"], self.deployment["function"],
                environment_name=self.deployment["environment"], client=client)
            image_id = function.info(refresh=True).image_info.image_id
        except errors.NotFoundError as exc:
            raise DeploymentMissingError(
                f"Modal has no function {self.deployment['function']!r} in app "
                f"{self.deployment['app']!r} (environment {self.deployment['environment']!r})",
                f"deploy the pinned worker first; see {SKILL}") from exc
        approved = self.deployment["image_id"]
        if approved is None:
            raise DeploymentMissingError(
                "no approved worker image is pinned for the modal machine",
                f"record the deployed worker's image in its pin first; see {SKILL}")
        if image_id != approved:
            raise ImageMismatchError(
                f"deployed worker image {image_id!r} is not the approved image {approved!r}",
                f"redeploy the approved worker, or approve the new image in the pin; see {SKILL}")
        try:
            sdk.Volume.from_name(
                self.deployment["cache_volume"],
                environment_name=self.deployment["environment"], client=client).hydrate()
        except errors.NotFoundError as exc:
            raise CacheMissingError(
                f"Modal has no approved model cache volume {self.deployment['cache_volume']!r}",
                f"create the approved cache volume first; see {SKILL}") from exc
        return Deployment(self.deployment["app"], self.deployment["environment"], function)

    def submit(self, request: CallRequest, *, deployment: Deployment | None = None) -> CallHandle:
        """Spawn one call carrying ``request.payload`` and return its durable ID."""
        deployment = deployment or self.resolve()
        call_id = deployment.function.spawn(request.payload).object_id
        if not isinstance(call_id, str) or not call_id.strip():
            raise TransportError("Modal returned a spawn without a call ID")
        return CallHandle(call_id=call_id, state=CallState.ACCEPTED, job_id=request.job_id)

    def _handle(self, call_id: str):
        return _sdk().FunctionCall.from_id(call_id, client=self._connect())

    def close(self) -> None:
        """Release the client after use; a later use opens a fresh one."""
        client, self._client = self._client, None
        if client is not None:
            client.close()

    def _outcome(self, call_id: str, timeout: float | None) -> tuple[CallStatus, Any]:
        """Poll once (``timeout`` 0) or wait (``timeout`` seconds); map SDK errors to states.

        Only what the provider reported about this call becomes a state. A lost
        response or any other SDK failure is raised unchanged: the call is not
        ``failed`` and the caller reattaches by call ID to learn its real state.
        A worker's deadline (``FunctionTimeoutError``) is ``expired``, and so is
        a result the provider dropped. The SDK raises a plain ``TimeoutError``
        for a call still running; any other exception is the worker's own and
        makes the call ``failed``. A result already delivered is not polled
        or downloaded again.
        """
        if call_id in self._results:
            return CallStatus(call_id, CallState.SUCCEEDED), self._results[call_id]
        errors = _sdk().exception
        try:
            payload = self._handle(call_id).get(timeout=timeout)
        except errors.OutputExpiredError:
            return CallStatus(call_id, CallState.EXPIRED, "expired before its result was fetched"), None
        except errors.FunctionTimeoutError as exc:  # the worker's own deadline passed
            return CallStatus(call_id, CallState.EXPIRED, str(exc)), None
        except (errors.TimeoutError, TimeoutError):  # the SDK raises the builtin for "still running"
            return CallStatus(call_id, CallState.RUNNING), None
        except errors.NotFoundError as exc:
            raise UnknownCallError(call_id) from exc
        except (errors.RemoteError, errors.InternalFailure) as exc:  # outcomes the provider reported
            if call_id in self._stopped and "cancel" in str(exc).lower():
                return CallStatus(call_id, CallState.CANCELLED, str(exc)), None
            return CallStatus(call_id, CallState.FAILED, str(exc)), None
        except errors.Error:
            raise  # a transport failure, such as a lost response: no state was reported
        except Exception as exc:  # noqa: BLE001 - the worker's own pickled exception can be any class
            return CallStatus(call_id, CallState.FAILED, str(exc)), None
        self._results[call_id] = payload
        return CallStatus(call_id, CallState.SUCCEEDED), payload

    def status(self, call_id: str) -> CallStatus:
        """Reattach to a durable call ID and report the provider's current state."""
        return self._outcome(call_id, 0)[0]

    def cancel(self, call_id: str) -> CallStatus:
        """Cancel the call, or report its state untouched when it already ended.

        A call is ``cancelled`` only once the provider acknowledged the stop. A
        lost acknowledgement raises ``CancelUnconfirmedError``. The call can
        complete while the stop is in flight, so its state is read once more:
        a result that arrived, or a deadline that passed, is reported as such.
        The stop also terminates the container, so the call does not keep
        running after it.
        """
        errors = _sdk().exception
        try:
            status, _ = self._outcome(call_id, 0)
            if status.is_terminal:
                return status
            self._handle(call_id).cancel(terminate_containers=True)
            self._stopped.add(call_id)
            after, _ = self._outcome(call_id, 0)
        except errors.NotFoundError as exc:
            raise UnknownCallError(call_id) from exc
        except errors.Error as exc:
            raise CancelUnconfirmedError(call_id, exc) from exc
        if after.state in (CallState.SUCCEEDED, CallState.EXPIRED):
            return after
        return CallStatus(call_id=call_id, state=CallState.CANCELLED)

    def fetch(self, call_id: str, *, timeout_seconds: float | None = None) -> CallResult:
        status, payload = self._outcome(call_id, timeout_seconds)
        if status.state is CallState.RUNNING:
            raise CallNotReadyError(call_id, CallState.RUNNING)
        if status.state is not CallState.SUCCEEDED:
            raise CallNotSucceededError(call_id, status.state, status.error)
        if not isinstance(payload, bytes):
            raise ResultFormatError(f"call {call_id} returned {type(payload).__name__}, not result bytes")
        return CallResult.of(call_id, payload)
