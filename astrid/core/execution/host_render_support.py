"""Support for host renderer selection and deferred readiness."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from runtime_protocol.dirfd import filesystem


def _prepare_action_environment(record, declared, explicit):
    if record.definition.metadata.get("action_invocation"):
        explicit["ASTRID_ACTION_ID"] = record.id
        explicit["ASTRID_ACTION_ENV_ALLOWLIST"] = json.dumps(
            list(declared), separators=(",", ":")
        )
    explicit.pop("ASTRID_VIBECOMFY_EXECUTION_REQUEST_JSON", None)


def _network_admission(self, task_id, attempt_id, fence, record, captured_record,
                       execution_source_digest, run_source_digest, captured_pack_map,
                       verified_pack_relocations):
    from astrid.core.execution.generic_host import (
        _admitted_source_roots, _network_policy, _capability_digest, secrets_module,
    )

    return {
        "task_id": task_id,
        "attempt_id": attempt_id,
        "fence": fence,
        "capability_digest": (_capability_digest(record.definition.to_dict())
                              if captured_record is not None else record.capability_digest),
        "source_digest": execution_source_digest or run_source_digest,
        "dependency_digest": record.dependency_digest,
        "selected_pack_map": (captured_pack_map if captured_pack_map is not None
                              else self._selected_pack_map(record)),
        "verified_pack_relocations": verified_pack_relocations,
        "version": record.definition.version,
        "source_root": str(record.source_root),
        "source_roots": [str(root) for root in _admitted_source_roots(record.source_root, record.definition)],
        "network_nonce": secrets_module.token_urlsafe(24),
        "allowed_routes": list((_network_policy(record) or {}).get("allowed_routes", (_network_policy(record) or {}).get("allowed_destinations", ()))),
    }


def _route_omitted_selector(selection: dict[str, Any], timeline: Any) -> bool:
    """Refine a host-chosen selection and report whether availability must be checked.

    Admission only knows whether this host can run Remotion; the config arrives
    with the materialized inputs. FFmpeg when its structural check accepts the
    timeline, Remotion (when runnable) otherwise. An unreadable timeline keeps
    the availability default.
    """
    if selection.get("chosen_by") != "host":
        return False
    if not isinstance(timeline, (str, filesystem.PathLike)):
        return True
    try:
        config = json.loads(Path(timeline).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True
    if not isinstance(config, Mapping):
        return True
    from astrid.core.rendering.routing import choose_renderer, remotion_routing_reasons

    reasons = remotion_routing_reasons(config)
    selector, reason = choose_renderer(config, remotion_ok=bool(selection.get("remotion_ok")))
    selection["selector"] = selector
    selection["chosen_by"] = "content" if reason else "host"
    if reason:
        selection["selector_reason"] = reason
    return bool(reasons)


def _defer_readiness(self, record, attempt, deferred_readiness, local_values):
    # Rebuild the same admitted worker projection only when the child
    # requests a renderer.  Preparation can publish the launch reference.
    arguments = dict(local_values)
    for key in ("self", "record", "attempt", "deferred_readiness", "defer"):
        arguments.pop(key, None)
    def prepare_readiness():
        ready_env, ready_secrets = self._child_environment(record, attempt, **arguments)
        ready_secrets.clear()
        return ready_env
    deferred_readiness.append(prepare_readiness)


def _published_validation(env):
    from .remotion_host_session import PUBLISHED_VALIDATION_KEYS

    # The worker was spawned with ``env``; acquisition below adds the launch
    # reference once the host's deferred validation has completed.
    return lambda: {key: env[key] for key in PUBLISHED_VALIDATION_KEYS if env.get(key)}


def _command_visualize_lease(self, env, attempt, prepared_inputs, deferred_readiness):
    from .remotion_host_session import DeferredRemotionLease

    def acquire_visualize_lease():
        ready_env = deferred_readiness[0]()
        env.update({k: v for k, v in ready_env.items() if k.startswith("ASTRID_REMOTION_VALIDATION_")})
        return self._renderer_task_lease(env, attempt, source=getattr(prepared_inputs, "timeline_source", None))
    return DeferredRemotionLease(acquire_visualize_lease, _published_validation(env))


def _invoke_visualize_lease(self, env, attempt_path, deferred_readiness):
    from .remotion_host_session import DeferredRemotionLease

    def acquire_visualize_lease():
        if deferred_readiness:
            ready_env = deferred_readiness[0]()
            env.update({k: v for k, v in ready_env.items() if k.startswith("ASTRID_REMOTION_VALIDATION_")})
        return self._renderer_task_lease(env, attempt_path)
    return DeferredRemotionLease(acquire_visualize_lease, _published_validation(env))


def _render_preflight(self, capability_id, record, task_data, _task_selector):
    # A default or explicit FFmpeg render does not depend on the
    # Remotion toolchain. Default routing checks the hydrated timeline
    # below and performs the full check only if content needs Remotion.
    selected_renderer = getattr(record.adapter, "remotion", "never") == "selected"
    requested_selector = _task_selector(task_data) if selected_renderer else None
    self.preflight(
        capability_id,
        full_remotion=not (
            selected_renderer
            and requested_selector is None
        ),
    )


def _remotion_selected(record, inputs):
    if getattr(getattr(record, "adapter", None), "remotion", "never") != "selected":
        return None
    if inputs.get("selector") == "rendering.remotion":
        return True
    # FFmpeg renders element clips through Remotion (its element pass), so
    # such a timeline needs the validated Remotion runtime as well.
    return inputs.get("selector") == "rendering.ffmpeg" and _has_element_clips(inputs.get("timeline"))


def _has_element_clips(timeline: Any) -> bool:
    if not isinstance(timeline, (str, filesystem.PathLike)):
        return False
    try:
        config = json.loads(Path(timeline).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(config, Mapping):
        return False
    from astrid.packs.rendering.rendering.renderers.ffmpeg import element_clips

    return bool(element_clips(config))


def _refresh_render_record(self, capability_id):
    self.preflight(capability_id, full_remotion=True)
    return self.capabilities[capability_id]


def _recompute_render_selection(record, task_data, _renderer_selection):
    return _renderer_selection(record, task_data)
