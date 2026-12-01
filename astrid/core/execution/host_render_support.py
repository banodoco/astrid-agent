"""Support for host renderer selection and deferred readiness."""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from runtime_protocol.dirfd import filesystem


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


def _command_visualize_lease(self, env, attempt, prepared_inputs, deferred_readiness):
    from .remotion_host_session import DeferredRemotionLease

    def acquire_visualize_lease():
        ready_env = deferred_readiness[0]()
        env.update({k: v for k, v in ready_env.items() if k.startswith("ASTRID_REMOTION_VALIDATION_")})
        return self._renderer_task_lease(env, attempt, source=getattr(prepared_inputs, "timeline_source", None))
    return DeferredRemotionLease(acquire_visualize_lease)


def _invoke_visualize_lease(self, env, attempt_path, deferred_readiness):
    from .remotion_host_session import DeferredRemotionLease

    def acquire_visualize_lease():
        if deferred_readiness:
            ready_env = deferred_readiness[0]()
            env.update({k: v for k, v in ready_env.items() if k.startswith("ASTRID_REMOTION_VALIDATION_")})
        return self._renderer_task_lease(env, attempt_path)
    return DeferredRemotionLease(acquire_visualize_lease)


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
    return (
        inputs.get("selector") == "rendering.remotion"
        if getattr(getattr(record, "adapter", None), "remotion", "never") == "selected"
        else None
    )


def _refresh_render_record(self, capability_id):
    self.preflight(capability_id, full_remotion=True)
    return self.capabilities[capability_id]


def _recompute_render_selection(record, task_data, _renderer_selection):
    return _renderer_selection(record, task_data)
