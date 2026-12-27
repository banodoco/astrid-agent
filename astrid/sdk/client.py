"""Public Astrid SDK client backed exclusively by the workspace runtime.

The client is deliberately only a transport composition root. It does not
open a database, acquire a store lock, load repositories, or construct a
local application. Runtime discovery and credentials are resolved by
``workspace_client`` and product families are exposed by ``remote``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Self

from astrid_runtime_client.contract_metadata import (
    COMPONENT_MANIFEST_SHA256,
    PROTOCOL,
    SCHEMA_DIGEST,
)

__all__ = ["AstridClient"]


_REQUIRED_SCOPES = frozenset(
    {
        "projects:read",
        "projects:write",
        "objects:read",
        "objects:write",
        "tasks:read",
        "tasks:write",
    }
)
_HEALTH_KEYS = frozenset(
    {
        "status",
        "protocol",
        "runtime_epoch",
        "runtime_instance_id",
        "runtime_session_id",
        "schema_digest",
        "identity",
    }
)
_HEALTH_SERVICE_KEYS = frozenset({"name", "state", "last_exit", "restart_count"})
_HANDSHAKE_KEYS = frozenset(
    {
        "protocol",
        "schema_digest",
        "session_id",
        "actor_id",
        "realm_id",
        "scopes",
        "capabilities",
    }
)
_TARGETED_EXECUTION_BINDING_CAPABILITY = "execution_binding.targeted.v1"
# Pairing is owned by the Runtime lifecycle.  This deliberately does not tell
# a caller to check out a historical tree or kill a process by PID.
RUNTIME_PAIRING_FIX = (
    "run the Astrid install line again to restore the installed workspace contract"
)


def _protocol_error(field: str, message: str, *, actual_digest: str | None = None) -> Any:
    from astrid.sdk.workspace_client import WorkspaceClientError

    details: dict[str, Any] = {
        "field": field,
        "expected_schema_digest": SCHEMA_DIGEST,
        "expected_component_manifest": COMPONENT_MANIFEST_SHA256,
        "next_action": "run the Astrid install line again",
    }
    if actual_digest is not None:
        details["actual_schema_digest"] = actual_digest
    return WorkspaceClientError(
        0,
        "protocol_error",
        message,
        details,
    )


def _identity_error(field: str, message: str) -> Any:
    from astrid.sdk.workspace_client import WorkspaceClientError

    return WorkspaceClientError(
        0,
        "identity_mismatch",
        message,
        {
            "field": field,
            "next_action": "run the Astrid install line again",
        },
    )


def _safe_failure_text(value: object) -> str:
    from astrid.sdk.exceptions import _redact_message

    return _redact_message(str(value))


def _digest_mismatch(field: str, actual: object, expected: str) -> Any:
    observed = actual if isinstance(actual, str) and actual else None
    return _protocol_error(
        f"{field}.schema_digest",
        f"runtime {field} schema digest {observed or 'is missing'} does not match this Astrid "
        f"client's expected {expected}",
        actual_digest=observed,
    )


def _require_mapping(value: Any, *, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _protocol_error(field, f"runtime {field} response must be an object")
    return value


def _validate_health(value: Any, *, expected_protocol: str, expected_digest: str) -> None:
    health = _require_mapping(value, field="health")
    keys = frozenset(health)
    if not _HEALTH_KEYS <= keys or keys - _HEALTH_KEYS - {"services"}:
        raise _protocol_error("health", "runtime health response has an unexpected schema")
    if health.get("status") != "ok":
        raise _protocol_error("health.status", "runtime health status is not ok")
    if health.get("protocol") != expected_protocol:
        raise _protocol_error("health.protocol", "runtime health protocol does not match workspace.v1")
    if health.get("schema_digest") != expected_digest:
        raise _digest_mismatch("health", health.get("schema_digest"), expected_digest)
    epoch = health.get("runtime_epoch")
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
        raise _protocol_error("health.runtime_epoch", "runtime health runtime_epoch is invalid")
    for field in ("runtime_instance_id", "runtime_session_id"):
        identity = health.get(field)
        if not isinstance(identity, str) or not identity.strip():
            raise _protocol_error(f"health.{field}", f"runtime health {field} is invalid")
    _validate_startup_identity(health["identity"])
    if "services" in health:
        services = health["services"]
        if not isinstance(services, list):
            raise _protocol_error("health.services", "runtime health services must be an array")
        for index, value in enumerate(services):
            field = f"health.services[{index}]"
            service = _require_mapping(value, field=field)
            keys = frozenset(service)
            if not _HEALTH_SERVICE_KEYS <= keys or keys - _HEALTH_SERVICE_KEYS - {"reason"}:
                raise _protocol_error(field, "runtime health service has an unexpected schema")
            name = service["name"]
            if not isinstance(name, str) or not name:
                raise _protocol_error(f"{field}.name", "runtime health service name is invalid")
            if service["state"] not in ("starting", "running", "restarting", "failed"):
                raise _protocol_error(f"{field}.state", "runtime health service state is invalid")
            last_exit = service["last_exit"]
            if last_exit is not None and (isinstance(last_exit, bool) or not isinstance(last_exit, int)):
                raise _protocol_error(f"{field}.last_exit", "runtime health service last_exit is invalid")
            restart_count = service["restart_count"]
            if isinstance(restart_count, bool) or not isinstance(restart_count, int) or restart_count < 0:
                raise _protocol_error(f"{field}.restart_count", "runtime health service restart_count is invalid")
            reason = service.get("reason")
            if reason is not None and not isinstance(reason, str):
                raise _protocol_error(f"{field}.reason", "runtime health service reason is invalid")


def _validate_startup_identity(value: Any) -> None:
    """Validate the Runtime-owned startup identity included in health."""
    if value is None:
        return
    if not isinstance(value, Mapping):
        raise _protocol_error("health.identity", "runtime health identity must be an object or null")

    managed_by = value.get("managed_by")
    if managed_by == "source":
        expected = {"release", "managed_by", "runtime_head", "agent_head", "dirty", "dirty_hash"}
        if set(value) != expected:
            raise _protocol_error("health.identity", "runtime health identity has an unexpected schema")
        if type(value.get("release")) is not int or value["release"] != 0:
            raise _protocol_error("health.identity.release", "runtime health identity release is invalid")
        for field in ("runtime_head", "agent_head"):
            head = value.get(field)
            if not isinstance(head, str) or len(head) not in (40, 64) or not _is_lower_hex(head):
                raise _protocol_error(f"health.identity.{field}", f"runtime health identity {field} is invalid")
        if type(value.get("dirty")) is not bool:
            raise _protocol_error("health.identity.dirty", "runtime health identity dirty flag is invalid")
        dirty_hash = value.get("dirty_hash")
        if not isinstance(dirty_hash, str) or len(dirty_hash) != 64 or not _is_lower_hex(dirty_hash):
            raise _protocol_error("health.identity.dirty_hash", "runtime health identity dirty hash is invalid")
        return

    if set(value) != {"release", "managed_by"}:
        raise _protocol_error("health.identity", "runtime health identity has an unexpected schema")
    release = value.get("release")
    if type(release) is not int or release < 0:
        raise _protocol_error("health.identity.release", "runtime health identity release is invalid")
    if managed_by not in (None, "pinokio"):
        raise _protocol_error("health.identity.managed_by", "runtime health identity management mode is invalid")


def _is_lower_hex(value: str) -> bool:
    return all(character in "0123456789abcdef" for character in value)


def _validate_handshake(
    value: Any,
    *,
    expected_protocol: str,
    expected_digest: str,
    expected_realm: str,
    expected_actor: str,
) -> None:
    handshake = _require_mapping(value, field="handshake")
    if frozenset(handshake) != _HANDSHAKE_KEYS:
        raise _protocol_error("handshake", "runtime handshake response has an unexpected schema")
    if handshake.get("protocol") != expected_protocol:
        raise _protocol_error("handshake.protocol", "runtime handshake protocol does not match workspace.v1")
    if handshake.get("schema_digest") != expected_digest:
        raise _digest_mismatch("handshake", handshake.get("schema_digest"), expected_digest)
    session_id = handshake.get("session_id")
    if not isinstance(session_id, str) or not session_id.strip():
        raise _protocol_error("handshake.session_id", "runtime handshake session_id is missing")
    if handshake.get("realm_id") != expected_realm:
        raise _identity_error("handshake.realm_id", "runtime handshake realm_id does not match the explicit client context")
    if handshake.get("actor_id") != expected_actor:
        raise _identity_error("handshake.actor_id", "runtime handshake actor_id does not match the explicit client context")
    scopes = handshake.get("scopes")
    if not isinstance(scopes, (list, tuple)) or any(
        not isinstance(scope, str) or not scope.strip() for scope in scopes
    ):
        raise _protocol_error("handshake.scopes", "runtime handshake scopes must be non-empty strings")
    if len(set(scopes)) != len(scopes) or frozenset(scopes) != _REQUIRED_SCOPES:
        raise _protocol_error("handshake.scopes", "runtime handshake did not grant exactly the required scopes")
    capabilities = handshake.get("capabilities")
    if not isinstance(capabilities, (list, tuple)) or any(
        not isinstance(capability, str) or not capability.strip()
        for capability in capabilities
    ):
        raise _protocol_error(
            "handshake.capabilities",
            "runtime handshake capabilities must be non-empty strings",
        )
    if _TARGETED_EXECUTION_BINDING_CAPABILITY not in capabilities:
        raise _protocol_error(
            "handshake.capabilities",
            "runtime handshake did not advertise targeted execution binding support",
        )


_RELEASE_TIMEOUT_SECONDS = 10.0


class AstridClient:
    """Context-managed client for the remote workspace product contract."""

    def __init__(self, *, remote: Any) -> None:
        self._remote = remote

    @classmethod
    def open(
        cls,
        *,
        endpoint: str | None = None,
        credential: str | Path | None = None,
        realm_id: str | None = None,
        actor_id: str | None = None,
        client_name: str | None = None,
        client_version: str | None = None,
        protocol_version: str | None = None,
    ) -> Self:
        """Connect using a fully explicit, validated runtime context.

        Cold launch belongs to the explicit Astrid launcher boundary. An
        ordinary SDK construction never retries by invoking a process.
        """
        from astrid.sdk.exceptions import ServiceUnavailableError
        from astrid.sdk.remote import RemoteAstridClient
        from astrid.sdk.workspace_client import (
            WorkspaceClient,
            resolve_runtime_connection,
        )

        if protocol_version != PROTOCOL:
            raise ServiceUnavailableError(
                "unsupported runtime protocol; run the Astrid install line again",
                details={"next_action": "run the Astrid install line again"},
            )
        if not all(isinstance(value, str) and value.strip() for value in (endpoint, realm_id, actor_id, client_name, client_version)) or not isinstance(credential, (str, Path)) or (isinstance(credential, str) and not credential.strip()):
            raise ServiceUnavailableError(
                "runtime realm, actor, and client identity are required; run the Astrid install line again",
                details={"next_action": "run the Astrid install line again"},
            )
        # The aggregate validation above establishes these invariants, but
        # mypy cannot narrow optional values through ``all``.
        assert realm_id is not None
        assert actor_id is not None
        assert client_name is not None
        assert client_version is not None

        def unavailable(exc: Exception, *, operation: str | None = None) -> ServiceUnavailableError:
            from astrid.core.audit.util import redact

            raw_fields = getattr(exc, "details", {})
            fields = redact(dict(raw_fields)) if isinstance(raw_fields, Mapping) else {}
            cause = exc.__cause__ if exc.__cause__ is not None else exc
            reason = str(getattr(exc, "code", "") or "unavailable")
            cause_code = str(getattr(cause, "code", "") or "")
            cause_name = type(cause).__name__
            if (
                operation in {"health", "handshake"}
                and (reason == "invalid_response" or cause_code == "invalid_response" or cause_name in {"AttributeError", "IndexError", "KeyError", "TypeError", "ValueError"})
            ):
                reason = "protocol_error"
            original = _safe_failure_text(getattr(exc, "message", "") or exc)
            cause_message = _safe_failure_text(getattr(cause, "message", "") or cause)
            details: dict[str, Any] = {
                **(fields if isinstance(fields, Mapping) else {}),
                "reason": reason,
                "cause_class": cause_name,
                "cause_message": cause_message,
            }
            if operation is not None:
                details["operation"] = operation
            message = (
                f"runtime request failed ({reason}: {original}); "
                "run the Astrid install line again"
            )
            if reason == "protocol_error":
                details.setdefault("expected_schema_digest", SCHEMA_DIGEST)
                details.setdefault("expected_component_manifest", COMPONENT_MANIFEST_SHA256)
                observed = details.get("actual_schema_digest")
                if not isinstance(observed, str) or not observed:
                    observed = "not reported"
                details["pairing_hint"] = RUNTIME_PAIRING_FIX
                subject = operation or "runtime"
                message = (
                    f"runtime {subject} response does not match this Astrid client contract ({original}); "
                    f"expected schema digest {SCHEMA_DIGEST} and component manifest "
                    f"{COMPONENT_MANIFEST_SHA256}, runtime reports {observed}."
                )
            elif reason == "identity_mismatch":
                message = (
                    f"runtime rejected the explicit client context ({original}); "
                    "run the Astrid install line again"
                )
            details["next_action"] = "run the Astrid install line again"
            return ServiceUnavailableError(
                message,
                details=details,
            )

        def connect(endpoint_value: str, token: str) -> Any:
            workspace = WorkspaceClient(endpoint_value, token)
            try:
                _validate_health(workspace.health(), expected_protocol=PROTOCOL, expected_digest=SCHEMA_DIGEST)
            except Exception as exc:
                raise unavailable(exc, operation="health") from exc
            try:
                handshake = workspace.handshake(
                    client_name,
                    client_version,
                    [
                        "projects:read",
                        "projects:write",
                        "objects:read",
                        "objects:write",
                        "tasks:read",
                        "tasks:write",
                    ],
                )
                _validate_handshake(
                    handshake,
                    expected_protocol=PROTOCOL,
                    expected_digest=SCHEMA_DIGEST,
                    expected_realm=realm_id,
                    expected_actor=actor_id,
                )
            except Exception as exc:
                raise unavailable(exc, operation="handshake") from exc
            workspace.actor_id = actor_id
            return workspace

        try:
            endpoint_value, token = resolve_runtime_connection(endpoint, credential)
            workspace = connect(endpoint_value, token)
            return cls(remote=RemoteAstridClient(workspace))
        except ServiceUnavailableError:
            raise
        except Exception as exc:
            raise unavailable(exc) from exc

    @classmethod
    def open_from_launcher(
        cls,
        *,
        credential: str | Path | None = None,
        client_name: str = "astrid",
        client_version: str = "stage1",
        protocol_version: str = "workspace.v1",
        start_pack_host: bool = True,
    ) -> Self:
        """Launch the neutral runtime at Astrid's explicit CLI boundary.

        The credential is still explicit: the launcher may supply it as a
        path/token, or the caller may opt into the documented
        ``ASTRID_RUNTIME_CREDENTIAL`` setting.  No SDK operation invokes
        this method implicitly.
        """
        import os

        from astrid.sdk.autobootstrap import AutoBootstrapError, ensure_runtime
        from astrid.sdk.exceptions import ServiceUnavailableError

        # The timeline evaluation loop supplies an explicit, case-local
        # Runtime connection to the worker.  Prefer that connection over the
        # normal launcher path so `python -m astrid timelines ...` exercises
        # the same public SDK surface against the disposable case realm.  It
        # is deliberately all-or-nothing: a partial override must never fall
        # through to an ambient canonical Runtime.
        eval_endpoint = os.environ.get("ASTRID_TIMELINE_EVAL_ENDPOINT", "").strip()
        eval_credential = os.environ.get("ASTRID_TIMELINE_EVAL_CREDENTIAL", "").strip()
        eval_realm = os.environ.get("ASTRID_TIMELINE_EVAL_REALM_ID", "").strip()
        eval_actor = os.environ.get("ASTRID_TIMELINE_EVAL_ACTOR_ID", "").strip()
        if any((eval_endpoint, eval_credential, eval_realm, eval_actor)):
            if not all((eval_endpoint, eval_credential, eval_realm, eval_actor)):
                raise ServiceUnavailableError(
                    "case-local Runtime connection is incomplete",
                    details={"next_action": "prepare a complete timeline evaluation Runtime context"},
                )
            return cls.open(
                endpoint=eval_endpoint,
                credential=Path(eval_credential),
                realm_id=eval_realm,
                actor_id=eval_actor,
                client_name=client_name,
                client_version=client_version,
                protocol_version=protocol_version,
            )

        # A warm RunPod machine (Plan 32 T5f) resets its one Runtime after each
        # job and writes a prepared connection; the next job opens exactly that,
        # with no launcher up/connect. Fail closed: never fall back to starting one.
        prepared = os.environ.get("ASTRID_PREPARED_CONNECTION", "").strip()
        if prepared:
            import json as _json
            from pathlib import Path as _Path

            try:
                value = _json.loads(_Path(prepared).read_text(encoding="utf-8"))
                fields = {key: value[key] for key in ("endpoint", "credential_file", "realm_id", "actor_id")}
                if not all(isinstance(item, str) and item for item in fields.values()):
                    raise ValueError("incomplete")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                raise ServiceUnavailableError(
                    "the prepared Runtime connection is unavailable; the machine must reset before the next job",
                    details={"next_action": "release the machine", "reason": "prepared_connection_unavailable"},
                ) from exc
            return cls.open(
                endpoint=fields["endpoint"],
                credential=_Path(fields["credential_file"]),
                realm_id=fields["realm_id"],
                actor_id=fields["actor_id"],
                client_name=client_name,
                client_version=client_version,
                protocol_version=protocol_version,
            )

        try:
            result = (
                ensure_runtime()
                if start_pack_host
                else ensure_runtime(start_pack_host=False)
            )
        except AutoBootstrapError as exc:
            lifecycle_details = dict(getattr(exc, "details", {}) or {})
            lifecycle_details.setdefault("lifecycle_code", exc.code)
            message = str(exc)
            if "no workspace is configured" in message.lower():
                message = "No workspace is configured; run the Astrid install line again."
                lifecycle_details.pop("recovery_action", None)
                lifecycle_details.pop("cause_message", None)
                lifecycle_details["next_action"] = "run the Astrid install line again"
            else:
                lifecycle_details.setdefault("next_action", exc.next_action)
            raise ServiceUnavailableError(
                message, details=lifecycle_details
            ) from exc
        if credential is not None:
            credential_value: str | Path = credential
        else:
            # The environment variable is a launcher-issued path, not an
            # ambient bearer token. Keep it typed as a Path so the explicit
            # credential boundary rejects symlinks before reading it.
            credential_env = os.environ.get("ASTRID_RUNTIME_CREDENTIAL", "").strip()
            credential_value = Path(credential_env) if credential_env else ""
        if not credential_value:
            # `up --json` deliberately hands off a file path, not the secret.
            # Let the explicit client boundary read that owner-only file.
            credential_file = result.get("credential_file", "")
            credential_value = Path(str(credential_file)) if credential_file else ""
        if not credential_value:
            raise ServiceUnavailableError(
                "runtime credential is required; run the Astrid install line again",
                details={"next_action": "run the Astrid install line again"},
            )
        return cls.open(
            endpoint=str(result.get("endpoint", "")),
            credential=credential_value,
            realm_id=str(result.get("realm_id", "")),
            actor_id=str(result.get("actor_id", "")),
            client_name=client_name,
            client_version=client_version,
            protocol_version=protocol_version,
        )

    @classmethod
    def open_existing_from_launcher(
        cls,
        *,
        client_name: str = "astrid",
        client_version: str = "stage1",
        protocol_version: str = "workspace.v1",
    ) -> Self:
        """Connect to the selected, already-running Runtime without starting it.

        This route is for the pure ``tasks list`` observer.  It only asks the
        installed Runtime CLI to inspect the selected workspace and observe
        status, then opens the normal explicit SDK boundary.  In particular,
        it does not call the acquisition/bootstrap path or create its lock.
        """
        import json
        import os
        import stat

        from astrid.runtime_cli import RuntimeCLI, RuntimeCLIError, validate_selected_workspace
        from astrid.sdk.exceptions import ServiceUnavailableError
        from astrid.sdk.storage_root import resolve_runtime_data_root

        next_action = "run the Astrid install line again"

        def unavailable(message: str, *, reason: str = "runtime_unavailable") -> ServiceUnavailableError:
            return ServiceUnavailableError(
                message,
                details={"reason": reason, "next_action": next_action},
            )

        # Preserve the explicit, case-local connection used by the timeline
        # evaluation loop.  Partial overrides remain fail-closed and this path
        # never falls through to an ambient/default Runtime.
        eval_endpoint = os.environ.get("ASTRID_TIMELINE_EVAL_ENDPOINT", "").strip()
        eval_credential = os.environ.get("ASTRID_TIMELINE_EVAL_CREDENTIAL", "").strip()
        eval_realm = os.environ.get("ASTRID_TIMELINE_EVAL_REALM_ID", "").strip()
        eval_actor = os.environ.get("ASTRID_TIMELINE_EVAL_ACTOR_ID", "").strip()
        if any((eval_endpoint, eval_credential, eval_realm, eval_actor)):
            if not all((eval_endpoint, eval_credential, eval_realm, eval_actor)):
                raise unavailable(
                    "case-local Runtime connection is incomplete",
                    reason="runtime_context_incomplete",
                )
            return cls.open(
                endpoint=eval_endpoint,
                credential=Path(eval_credential),
                realm_id=eval_realm,
                actor_id=eval_actor,
                client_name=client_name,
                client_version=client_version,
                protocol_version=protocol_version,
            )

        try:
            support_root = resolve_runtime_data_root()
            runtime = RuntimeCLI()
            selected = runtime.inspect(support_root=support_root, timeout=5.0)
            if not selected.ok:
                raise unavailable(
                    "the selected workspace is not configured or is unavailable",
                    reason=str(selected.data.get("problem_code") or "workspace_missing"),
                )

            selected_data = selected.data
            realm_id = str(selected_data.get("realm_id") or "")
            realm_root = selected_data.get("realm_root")
            if not realm_id or not isinstance(realm_root, str) or not realm_root:
                raise unavailable(
                    "Runtime workspace inspection did not identify one selected workspace",
                    reason="workspace_ambiguous",
                )
            validate_selected_workspace(
                selected_data,
                expected_realm_id=realm_id,
                expected_realm_root=realm_root,
                expected_support_root=support_root,
            )

            observed = runtime.observe("status", support_root=support_root, timeout=5.0)
            if not observed.ok:
                raise unavailable(
                    "the selected Runtime is not healthy and available",
                    reason=str(observed.data.get("problem_code") or "runtime_unavailable"),
                )
            discovery = observed.data.get("discovery")
            support = observed.data.get("support")
            health = observed.data.get("health")
            if not isinstance(discovery, Mapping) or not isinstance(support, Mapping) or not isinstance(health, Mapping):
                raise unavailable("Runtime status did not return a complete live identity")
            if support.get("healthy") is not True:
                raise unavailable("the selected Runtime is not healthy")

            instance_id = str(discovery.get("runtime_instance_id") or "")
            endpoint = str(discovery.get("endpoint") or "")
            discovered_root = str(discovery.get("realm_root") or "")
            if (
                str(discovery.get("active_realm") or "") != realm_id
                or not discovered_root
                or Path(discovered_root).absolute() != Path(realm_root).absolute()
                or not instance_id
                or str(health.get("runtime_instance_id") or "") != instance_id
                or health.get("status") != "ok"
                or health.get("protocol") != PROTOCOL
                or health.get("schema_digest") != SCHEMA_DIGEST
            ):
                raise unavailable(
                    "Runtime status does not match the selected workspace and installed contract",
                    reason="workspace_identity_mismatch",
                )

            credential_file = support_root / "credentials" / "astrid.json"
            if str(discovery.get("credential_file") or "") != str(credential_file):
                raise unavailable(
                    "Runtime did not advertise the selected Astrid credential",
                    reason="credential_identity_mismatch",
                )
            credential_path = credential_file.absolute()
            if ".." in credential_path.parts:
                raise unavailable("Runtime credential path is invalid", reason="credential_identity_mismatch")

            # Read only the non-secret profile identity.  The SDK's normal
            # WorkspaceClient boundary separately opens the same file with
            # no-follow checks to obtain the token and performs health plus
            # handshake validation before returning a client.
            descriptor = os.open(credential_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise unavailable("Runtime Astrid credential is not a regular file", reason="credential_invalid")
                if os.name == "posix" and Path("/proc/self/fd").is_dir():
                    opened_path = os.readlink(f"/proc/self/fd/{handle.fileno()}")
                else:
                    opened_path = str(credential_path.resolve(strict=True))
                    if not os.path.samestat(os.fstat(handle.fileno()), credential_path.stat()):
                        opened_path = ""
                if opened_path != str(credential_path):
                    raise unavailable("Runtime Astrid credential path is unsafe", reason="credential_invalid")
                metadata = json.load(handle)
            if (
                not isinstance(metadata, Mapping)
                or metadata.get("version") != 1
                or metadata.get("scope") != "astrid"
                or not isinstance(metadata.get("actor_id"), str)
                or not metadata.get("actor_id", "").strip()
                or not isinstance(metadata.get("token"), str)
                or not metadata.get("token", "").strip()
            ):
                raise unavailable("Runtime Astrid credential metadata is invalid", reason="credential_invalid")
            actor_id = str(metadata["actor_id"])
        except ServiceUnavailableError:
            raise
        except (RuntimeCLIError, OSError, ValueError, json.JSONDecodeError) as exc:
            raise unavailable(
                "the selected Runtime is unavailable; run the Astrid install line again",
                reason=getattr(exc, "code", "runtime_unavailable"),
            ) from exc

        return cls.open(
            endpoint=endpoint,
            credential=credential_path,
            realm_id=realm_id,
            actor_id=actor_id,
            client_name=client_name,
            client_version=client_version,
            protocol_version=protocol_version,
        )

    def reconnect(self) -> bool:
        """Rebind this connection to the selected Runtime after it restarted.

        A restart may bind a different port, so the launcher's own bounded
        discovery is re-run (astrid-dev#5289) instead of reusing a cached
        endpoint; the realm, actor and contract identity are revalidated before
        the new transport is adopted. Starting a pack host is deliberately not
        part of a repair: only the Runtime connection is followed. Returns
        whether this connection now points at a live, identified Runtime.
        """
        replacement = type(self).open_from_launcher(start_pack_host=False)
        self._remote = replacement._remote
        return True

    def invoke_result(self, capability_id: str, *, kind: str, **kwargs: Any) -> Any:
        """Invoke through this explicit runtime-bound client as a result.

        The module-level helper owns the typed preflight/result conversion;
        this method supplies the already-authenticated client so admission
        cannot silently compose a second local authority.
        """
        from astrid.sdk.invocation import invoke_result

        kwargs.setdefault("client", self)
        return invoke_result(capability_id, kind=kind, **kwargs)

    def open_authoring_target(self, target: Any) -> Any:
        """Open the existing detached authoring seam on this bound connection."""
        from astrid.sdk.authoring_remote import TargetBoundAuthoringBundle

        return TargetBoundAuthoringBundle(self._remote._transport, target)

    def release_generation(self, *, engine: str, target: str, wait: bool = False) -> dict[str, Any]:
        """Release the managed ComfyUI engine's loaded state; claim only what is proven.

        Attached or unmanaged targets are refused. The managed engine must be
        registered and its queue idle. The custody supervisor verifies the live
        child and performs the unload through its own connected transport. Only
        proven facts are claimed: queue state, the explicit free
        completion, and VRAM before and after. ``models_unloaded`` reports the
        free result; ``released`` also requires a completed release. Process
        exit is never claimed.
        """
        from astrid.core.generation.preflight import _registered_managed_engine, generation_error

        if engine != "comfyui":
            raise generation_error(ValueError("release supports only comfyui"),
                                   details={"field": "engine"}, code="unsupported_engine")
        if target != "managed":
            raise generation_error(
                ValueError("release refuses attached or unmanaged targets; only the managed engine can be released"),
                code="release_refused", details={"field": "target"},
                fixes=[{"argv": ["astrid", "generate", "targets", "--placement", target],
                        "scope": "read_only", "details": {}}],
            )
        registered = _registered_managed_engine()
        if registered is None:
            raise generation_error(
                ValueError("no managed ComfyUI engine is installed or registered"),
                code="missing_dependency", details={"field": "target"},
                fixes=[{"argv": ["astrid", "generate", "targets", "--placement", "managed"],
                        "scope": "read_only", "details": {}}],
            )
        from urllib.parse import urlsplit
        from astrid.core.generation.engine_contracts import EngineError
        from astrid.core.generation.engine_custody import LinuxEngineServiceClient
        from astrid.core.generation.engine_local_endpoint import DEFAULT_PLATFORM
        from astrid.core.generation.engine_recipe import load_recipe
        import time

        endpoint = registered["endpoint"]
        try:
            parts = urlsplit(endpoint)
            if parts.scheme != "http" or parts.hostname != "127.0.0.1" or parts.path not in ("", "/"):
                raise ValueError("managed release endpoint must be the loopback ComfyUI origin")
            recipe = load_recipe("comfyui", DEFAULT_PLATFORM)
            if parts.port != recipe.start.port:
                raise ValueError("registered endpoint does not match engine recipe")
            client = LinuxEngineServiceClient.for_recipe(root=registered["root"], recipe=recipe,
                                                         platform=DEFAULT_PLATFORM)
            outcome = client.release_owned(deadline=time.monotonic() + _RELEASE_TIMEOUT_SECONDS)
        except (EngineError, OSError, ValueError) as exc:
            raise generation_error(ValueError("managed engine release could not be proven"),
                                   code="release_not_proven", details={"field": "target"}) from exc
        if not isinstance(outcome, dict) or outcome.get("status") not in {"busy", "completed", "failed"}:
            raise generation_error(ValueError("managed engine release could not be proven"),
                                   code="release_not_proven", details={"field": "target"})
        if outcome["status"] == "busy":
            raise generation_error(ValueError("managed engine is busy; release is refused until its queue is idle"),
                                   code="release_pending", details={"field": "target"})
        total, before, after = (outcome.get(key) for key in
                                ("vram_total_bytes", "vram_free_before_bytes", "vram_free_after_bytes"))
        if any(type(value) is not int for value in (total, before, after)):
            raise generation_error(ValueError("managed engine release could not be proven"),
                                   code="release_not_proven", details={"field": "target"})
        models_unloaded = outcome.get("models_unloaded") is True
        released = outcome["status"] == "completed" and models_unloaded
        return {
            "ok": released, "released": released, "release_requested": True,
            "engine": "comfyui", "target": "managed", "owner": registered["owner"],
            "endpoint": endpoint, "queue_idle": True, "models_unloaded": models_unloaded,
            "process_exited": False, "memory_observed_returned": after > before,
            "vram_total_bytes": total, "vram_free_before_bytes": before,
            "vram_free_after_bytes": after,
            "reason": "" if released else "release did not prove model unload",
        }

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        return None

    def session_identity(self) -> dict[str, str]:
        """The realm, actor and session the opening handshake verified.

        ``open`` validated this handshake before returning the client: a
        non-empty session id, the realm and actor equal to the explicit
        context, and exactly the required scopes. Only those three identifiers
        are exposed; the credential stays private to the connection. The
        values are the Runtime's statement over this connection, not a signed
        token, and grant nothing on their own.
        """
        handshake = getattr(getattr(self._remote, "_transport", None), "_last_handshake", None)
        if not isinstance(handshake, Mapping):
            raise ValueError("this connection has no verified runtime handshake")
        identity = {key: handshake.get(key) for key in ("realm_id", "actor_id", "session_id")}
        if any(not isinstance(value, str) or not value.strip() for value in identity.values()):
            raise ValueError("the runtime handshake identity is incomplete")
        return identity

    @property
    def endpoint(self) -> str:
        """Connected Runtime URL for a same-connection authoring target.

        Credentials remain private to the connection; this exposes only the
        identity already required by the target-bound authoring seam.
        """
        endpoint = self._remote._transport.endpoint
        return str(getattr(endpoint, "url", endpoint))

    @property
    def documents(self) -> Any:
        return self._remote.documents

    @property
    def preferences(self) -> Any:
        return self._remote.preferences

    @property
    def projects(self) -> Any:
        return self._remote.projects

    @property
    def timelines(self) -> Any:
        return self._remote.timelines

    @property
    def media(self) -> Any:
        return self._remote.media

    @property
    def tasks(self) -> Any:
        return self._remote.tasks

    @property
    def runs(self) -> Any:
        return self._remote.runs

    @property
    def references(self) -> Any:
        return self._remote.references

    @property
    def shots(self) -> Any:
        return self._remote.shots

    @property
    def generations(self) -> Any:
        return self._remote.generations

    def handshake(self, client_name: str, client_version: str, requested_scopes: list[str]) -> Any:
        return self._remote.handshake(client_name, client_version, requested_scopes)

    def doctor(self) -> Any:
        return self._remote.doctor()

    def create_backup(self, destination: str) -> Any:
        return self._remote.create_backup(destination)

    def restore_backup(self, backup: str, destination: str) -> Any:
        return self._remote.restore_backup(backup, destination)

    def export_realm(self) -> Any:
        return self._remote.export_realm()

    def tombstone_realm(self, *, reason: str | None = None, expected_version: int | None = None) -> Any:
        return self._remote.tombstone_realm(reason=reason, expected_version=expected_version)

    def recover_realm(self, *, expected_realm_id: str, expected_version: int, confirmation: str | None = None, noninteractive: bool = False) -> Any:
        return self._remote.recover_realm(expected_realm_id=expected_realm_id, expected_version=expected_version, confirmation=confirmation, noninteractive=noninteractive)

    def purge_realm(self, confirmation: str) -> Any:
        return self._remote.purge_realm(confirmation)

    def health(self) -> Any:
        from astrid.sdk.exceptions import ServiceUnavailableError
        from astrid.sdk.workspace_client import WorkspaceClientError

        try:
            return self._remote.health()
        except WorkspaceClientError as exc:
            raise ServiceUnavailableError(
                "runtime unavailable; run the Astrid install line again",
                details={
                    "next_action": "run the Astrid install line again",
                    "reason": exc.code,
                },
            ) from exc

    def invoke(self, *args: Any, **kwargs: Any) -> Any:
        return self._remote.invoke(*args, **kwargs)
