"""Trusted host execution of one ad hoc generation script.

The script is data. This module is the single fail-closed implementation that
admits it, spends the paid approval exactly once and runs it: the immutable
source is hashed, code consent and a host-held ``PaidCallApproval`` independently
admit it, and the confined child (``run_isolated_script``) can reach a provider
only through the host's own ``post`` handler. That handler posts through the
host-owned broker with the host's own Vertex credential; the child holds none.

Both ``GenericPackHost`` (a claimed Runtime task) and the pack's ``run.py`` call
:func:`execute_host_script_job`; ``generic_host`` keeps only the thin
:class:`ScriptJobMixin` dispatch so its execution-size budget is untouched.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from astrid.core.execution.host_errors import HostCancelled, HostError
from astrid.core.execution.script_runner import (
    ScriptIntegrityError,
    ScriptResourceLimits,
    ScriptRunResult,
    run_isolated_script,
)

__all__ = ["ScriptJobMixin", "bind_script_destination", "execute_host_script_job", "script_vertex_destination"]

SCRIPT_CAPABILITY_ID = "generation.generate_script"
MANIFEST_NAME = "manifest.json"
_OUTPUT_PORT = "generated_images"
_PROVENANCE_SOURCE = "ad_hoc_script"


def _script_location(inputs: Mapping[str, Any] | None) -> str:
    from astrid.core.generation.backends.vertex import resolve_vertex_location

    location = (inputs or {}).get("location")
    if location is not None and not isinstance(location, str):
        raise HostError("script location must be a string")
    return resolve_vertex_location(explicit=location or None)


def script_vertex_destination(inputs: Mapping[str, Any] | None) -> str:
    """The one regional Vertex ``host:443`` destination these inputs may reach."""
    from astrid.core.generation.backends.vertex import vertex_destination_for_location

    try:
        return vertex_destination_for_location(_script_location(inputs))
    except ValueError as exc:
        raise HostError(str(exc)) from exc


def bind_script_destination(record: Any, policy: dict[str, Any], inputs: Mapping[str, Any] | None) -> dict[str, Any]:
    """Narrow a script capability's declared network policy to its exact regional destination."""
    if record.id != SCRIPT_CAPABILITY_ID:
        return policy
    bound = {name: value for name, value in policy.items() if name != "allowed_routes"}
    bound["allowed_destinations"] = [script_vertex_destination(inputs)]
    return bound


def _text(inputs: Mapping[str, Any], name: str) -> str:
    value = inputs.get(name)
    if not isinstance(value, str) or not value.strip():
        raise HostError(f"script execution requires a non-empty {name}")
    return value


def _consent(value: Any) -> tuple[str, ...]:
    items = (value,) if isinstance(value, str) else value
    if not isinstance(items, (list, tuple)) or not items or not all(isinstance(item, str) and item for item in items):
        raise HostError("script execution requires explicit code consent")
    return tuple(items)


def _params(inputs: Mapping[str, Any]) -> dict[str, Any]:
    raw = inputs.get("params_json", "{}")
    try:
        params = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError as exc:
        raise HostError("script params_json must be a JSON object") from exc
    if not isinstance(params, dict):
        raise HostError("script params_json must be a JSON object")
    return params


def _require_provenance(
    script_sha256: str, project_id: str, intents: Iterable[Any], effects: Iterable[Any] = (),
) -> None:
    """The task must carry the settlement's own ``expected_effect``, and every witness must name exactly this script.

    Settlement settles the predeclared ``generation.publish_v1`` ``expected_effect``,
    so it is required; a ``generation_intent`` alone would let the run publish an
    unattributed image and is refused before paid admission. Any supplied intent
    must name this script too.
    """
    expected = {"source": _PROVENANCE_SOURCE, "script_sha256": script_sha256}
    intents = [intent for intent in intents if intent is not None]
    effects = [effect for item in effects if item is not None for effect in (item if isinstance(item, list) else [item])]
    if not effects:
        raise HostError("script execution requires the admitted generation.publish_v1 expected_effect matching script_sha256")
    for intent in intents:
        metadata = intent.get("metadata") if isinstance(intent, Mapping) else None
        if not isinstance(metadata, Mapping) or metadata.get("provenance") != expected:
            raise HostError("script publication provenance does not match admitted script_sha256")
    for effect in effects:
        effect = effect if isinstance(effect, Mapping) else {}
        payload = effect.get("payload")
        payload = payload if isinstance(payload, Mapping) else {}
        metadata = payload.get("metadata")
        if (effect.get("effect_type") != "generation.publish_v1" or effect.get("target_id") != project_id
                or payload.get("generation_type") != SCRIPT_CAPABILITY_ID
                or not isinstance(metadata, Mapping) or metadata.get("provenance") != expected):
            raise HostError("script expected_effect does not publish this admitted script into the claimed project")


def _write_manifest(
    output_root: Path, result: ScriptRunResult, *, script_sha256: str, inputs: Mapping[str, Any],
    destination: str,
) -> None:
    from astrid.core._shared.result_manifest import write_json_atomic

    output = result.output
    write_json_atomic(output_root / MANIFEST_NAME, {
        "schema_version": 1,
        "kind": SCRIPT_CAPABILITY_ID,
        "modality": "image",
        "created": datetime.now(timezone.utc).isoformat(),
        "warnings": [],
        "inputs": dict(inputs),
        "provenance": {"source": _PROVENANCE_SOURCE, "script_sha256": script_sha256},
        "destination": destination,
        "calls_made": result.calls_made,
        "sandbox_backend": result.sandbox_backend,
        "duration_ms": result.duration_ms,
        "outputs": [{
            "name": _OUTPUT_PORT,
            "path": output.path.name,
            "content_hash": f"sha256:{output.sha256}",
            "bytes": output.size_bytes,
            "ordinal": 0,
            "role": "result",
            "is_primary": True,
            "media_type": output.mime_type,
            "width": output.width,
            "height": output.height,
        }],
    })


def execute_host_script_job(
    *,
    project_id: Any,
    task_id: Any,
    attempt_id: Any,
    fence: Any,
    inputs: Mapping[str, Any],
    output_root: Path,
    broker_endpoint: str,
    broker_auth_token: str,
    admission_digest: str,
    nonce: str,
    generation_intents: Iterable[Any] = (),
    expected_effects: Iterable[Any] = (),
    attempt_root: Path | None = None,
    token_provider: Callable[[], Any] | None = None,
    http_client_factory: Callable[..., Any] | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_spawn: Callable[[Any], None] | None = None,
    on_exit: Callable[[Any], None] | None = None,
) -> ScriptRunResult:
    """Admit, run and publish one script; every check fails closed before the provider is reachable.

    ``project_id``, ``task_id``, ``attempt_id`` and ``fence`` are the host's
    authoritative claim identity, never request data. The returned result's image
    and the canonical ``manifest.json`` are already in ``output_root``.
    """
    from astrid.core.execution.machine_attempts import SQLiteMachineAttemptJournal
    from astrid.core.execution.machine_host import (
        AdmittedScriptCall,
        PaidScriptCallGuard,
        admit_paid_script_call,
    )
    from astrid.core.execution.machine_run import MachineAttempt
    from astrid.core.foundation.hash import validate_digest
    from astrid.core.generation.backends.vertex import (
        VERTEX_GENERATE_CONTENT_OPERATION,
        VertexScriptTransport,
        vertex_generate_content_url,
        vertex_script_price_ceiling_usd_micros,
    )
    from astrid.core.generation.script import (
        MAX_SCRIPT_BYTES,
        SUPPORTED_SCRIPT_PROVIDERS,
        script_provider_binding,
    )

    for name, value in (("project", project_id), ("task", task_id), ("attempt", attempt_id)):
        if not isinstance(value, str) or not value.strip():
            raise HostError(f"script execution requires the claimed {name} identity")
    if type(fence) is not int or fence < 1:
        raise HostError("script execution requires the claimed positive fence")
    claimed_project = inputs.get("project")
    if claimed_project is not None and claimed_project != project_id:
        raise HostError("script project input conflicts with claimed task project")

    source = inputs.get("script_source")
    if not isinstance(source, str) or not source:
        raise HostError("script execution requires immutable script_source")
    try:
        script_bytes = source.encode("utf-8")
        expected_sha256 = validate_digest(inputs.get("script_sha256"))
    except (TypeError, ValueError) as exc:
        raise HostError(f"script execution requires a valid script_sha256 ({exc})") from exc
    if len(script_bytes) > MAX_SCRIPT_BYTES:
        raise ScriptIntegrityError(f"script exceeds {MAX_SCRIPT_BYTES} bytes")
    if hashlib.sha256(script_bytes).hexdigest() != expected_sha256:
        raise ScriptIntegrityError("script_source does not match the pinned SHA-256")
    _require_provenance(expected_sha256, project_id, generation_intents, expected_effects)

    provider = _text(inputs, "provider")
    if provider not in SUPPORTED_SCRIPT_PROVIDERS:
        raise HostError(f"unsupported script provider {provider!r}; supported: {', '.join(SUPPORTED_SCRIPT_PROVIDERS)}")
    model = _text(inputs, "model")
    vertex_project = _text(inputs, "vertex_project")
    consent = _consent(inputs.get("consent"))
    max_calls = inputs.get("max_calls", 1)
    if type(max_calls) is not int or max_calls != 1:
        raise HostError("script execution funds exactly one provider call (max_calls=1)")
    prompt = inputs.get("prompt", "")
    placement = inputs.get("placement", "machine")
    if not isinstance(prompt, str) or not isinstance(placement, str) or not placement.strip():
        raise HostError("script prompt and placement must be strings")
    params = _params(inputs)
    try:
        approval_ref = validate_digest(inputs.get("approval_ref"))
    except (TypeError, ValueError) as exc:
        raise HostError(f"script execution requires a paid approval_ref ({exc})") from exc

    destination = script_vertex_destination(inputs)
    location = _script_location(inputs)
    try:
        url = vertex_generate_content_url(project=vertex_project, model=model, location=location)
        operation = VERTEX_GENERATE_CONTENT_OPERATION
        estimated = vertex_script_price_ceiling_usd_micros(model=model, operation=operation, max_calls=max_calls)
    except ValueError as exc:  # PaidCallUnpriced is a ValueError
        raise HostError(str(exc)) from exc

    output_root = Path(output_root)
    excluded = tuple(root for root in (output_root, attempt_root) if root is not None)
    binding = script_provider_binding(provider, destination)
    fields = dict(
        approval_ref=approval_ref, project_id=project_id, provider_binding=binding, script_sha256=expected_sha256,
        provider=provider, model=model, destination=destination, vertex_project=vertex_project, location=location,
        operation=operation, estimated_cost_usd_micros=estimated, max_calls=max_calls, prompt=prompt,
        params=params, placement=placement, modality="image")
    if cancelled is not None and cancelled():
        raise HostCancelled("script execution cancelled")
    approval = admit_paid_script_call(**fields, consent=consent, excluded_roots=excluded)

    transport = VertexScriptTransport(
        url=url, expected_destination=destination, broker_endpoint=broker_endpoint,
        broker_auth_token=broker_auth_token, admission_digest=admission_digest, nonce=nonce,
        token_provider=token_provider, _http_client_factory=http_client_factory)
    attempt = MachineAttempt(
        account_id=approval.account_id, project_id=project_id, provider_binding=binding, task_id=task_id,
        attempt_id=attempt_id, approval_sha256=approval_ref, fence=fence)
    guard = PaidScriptCallGuard(
        transport.post, journal=SQLiteMachineAttemptJournal(attempt, excluded_roots=excluded), attempt=attempt,
        call=AdmittedScriptCall(**fields), excluded_roots=excluded, cancelled=cancelled)
    output_root.mkdir(parents=True, exist_ok=True)
    # The frozen job is request data only: never a token, a credential or an endpoint.
    job = {"prompt": prompt, "model": model, "provider": provider, "params": params,
           "max_calls": max_calls, "script_sha256": expected_sha256}
    result = run_isolated_script(
        script_bytes=script_bytes, expected_script_sha256=expected_sha256, job=job, post_handler=guard,
        output_dir=output_root, limits=ScriptResourceLimits(max_calls=max_calls), cancelled=cancelled,
        on_spawn=on_spawn, on_exit=on_exit)
    _write_manifest(
        output_root, result, script_sha256=expected_sha256, destination=destination,
        inputs={"provider": provider, "model": model, "prompt": prompt, "params": params,
                "max_calls": max_calls, "placement": placement, "vertex_project": vertex_project,
                "location": location, "script_sha256": expected_sha256})
    return result


class ScriptJobMixin:
    """``GenericPackHost`` surface for the trusted in-host script job.

    ``_script_http_client_factory`` and ``_script_token_provider`` are test-only
    seams; production leaves both ``None`` (real HTTPS tunnel through the broker
    and real host token acquisition; an explicit host ``credential_source`` token
    always outranks the ambient process environment).
    """

    _script_http_client_factory: Callable[..., Any] | None = None
    _script_token_provider: Callable[[], Any] | None = None
    # Supplied by the host this mixin is mixed into (``GenericPackHost``): the envelope it
    # resolves pack credentials from, and the registry hooks that own every helper process
    # this job spawns, so nothing it starts outlives the host.
    credential_source: Mapping[str, str]
    _track_process: Callable[[Any], None]
    _untrack_process: Callable[[Any], None]

    def _run_script_job(
        self, record: Any, inputs: Mapping[str, Any], output_root: Path, attempt: Path, *,
        network_broker: Any, managed_identity: Mapping[str, Any] | None,
        cancelled: Callable[[], bool] | None = None, **_command_dispatch: Any,
    ) -> Any:
        """Run ``generation.generate_script`` in this trusted process, outside any child sandbox.

        Takes the keyword set of command dispatch; ``managed_identity`` carries the
        authoritative claim identity and publication intent. The confined child is the only
        untrusted party and holds neither credential nor endpoint.
        """
        identity = managed_identity or {}
        if network_broker is None or not network_broker.policy.get("proxy"):
            raise HostError("script execution requires the host-owned network broker")
        broker = network_broker.broker
        destination = script_vertex_destination(inputs)
        if tuple(broker.allowed_routes) != (destination,) or not broker.require_route_auth:
            raise HostError("script broker must admit exactly its regional destination with route auth")
        token_provider = self._script_token_provider
        if token_provider is None:
            from astrid.core.execution.generic_host import _resolve_credential_value
            from astrid.core.generation.backends.vertex import VertexAccessToken

            credential = _resolve_credential_value(
                self.credential_source, "GOOGLE_CLOUD_ACCESS_TOKEN",
                explicit=getattr(self, "_credential_source_is_explicit", False))
            if credential:
                def token_provider() -> VertexAccessToken:
                    return VertexAccessToken(token=credential, source="host_credential_source")
        result = execute_host_script_job(
            project_id=identity.get("project_id"), task_id=identity.get("task_id"),
            attempt_id=identity.get("attempt_id"), fence=identity.get("fence"), inputs=inputs,
            output_root=output_root, attempt_root=attempt, broker_endpoint=network_broker.policy["proxy"],
            broker_auth_token=network_broker.auth_token, admission_digest=broker.expected_admission_digest,
            nonce=broker.expected_nonce, generation_intents=(identity.get("generation_intent"),),
            expected_effects=(identity.get("expected_effect"),), token_provider=token_provider,
            http_client_factory=self._script_http_client_factory, cancelled=cancelled,
            on_spawn=self._track_process, on_exit=self._untrack_process)
        # The confined child is the process of record, with its own real exit status.
        return SimpleNamespace(
            payload={"script_sha256": result.script_sha256, "calls_made": result.calls_made,
                     "sandbox_backend": result.sandbox_backend},
            output_root=output_root, process_id=result.child_pid, returncode=result.returncode)
