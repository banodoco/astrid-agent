"""Managed-step backend selection, kept beside ``generic_host``.

A request that names a managed backend binds its own provider credential, its
own declared routes and its own managed service step. Holding that selection
logic here keeps ``astrid/core/execution/generic_host.py`` within its
execution-size budget (banodoco/astrid-dev#2324); ``generic_host`` re-exports
exactly these names and mixes in :class:`ManagedStepSupport`, so no caller,
signature or behaviour changes.
"""
from __future__ import annotations

from typing import Any, Mapping

from runtime_protocol.dirfd import filesystem as filesystem

from astrid.core.execution.host_errors import HostError


def selected_managed_backend(inputs: Mapping[str, Any] | None) -> str | None:
    """The managed backend one request selected, when it named one.

    ``execution`` is a manifest input, so a request that names a managed
    backend has already chosen its provider; a request that names none (or
    names a local or Codex route) keeps the capability's own declaration.
    """
    value = (inputs or {}).get("execution")
    if not isinstance(value, str) or not value:
        return None
    from astrid.core.generation.backends.registry import backend_operation_policy

    return value if backend_operation_policy(value) is not None else None


def unbound_backend_credentials(execution: str | None) -> frozenset[str]:
    """Every managed credential that belongs to a backend other than the selected one.

    A managed operation needs its own provider's credential and no other, so a
    request that selected ``execution`` never receives a sibling provider's key.
    """
    if execution is None:
        return frozenset()
    from astrid.core.generation.backends.registry import (
        backend_operation_policy,
        default_generation_backend_descriptors,
    )

    selected = backend_operation_policy(execution)
    if selected is None:
        return frozenset()
    return frozenset(
        descriptor.operations.credential
        for descriptor in default_generation_backend_descriptors().values()
        if descriptor.operations is not None and descriptor.operations.credential != selected.credential
    )


def bind_routes_to_backend(record: Any, policy: dict[str, Any], execution: str) -> dict[str, Any]:
    """Narrow one declared network policy to the selected backend's own routes.

    The declared policy is the action's union across the managed backends it
    serves. The selected backend may reach exactly its own submit, poll and
    media destinations, and an action that declares no route for it is refused
    rather than run against another provider's allowlist.
    """
    from astrid.core.generation.backends.registry import backend_operation_policy

    backend = backend_operation_policy(execution)
    if backend is None:
        return policy
    key = "allowed_routes" if policy.get("allowed_routes") is not None else "allowed_destinations"
    declared = [str(route) for route in (policy.get(key) or ())]
    bound = [route for route in declared if route in backend.destinations]
    if not bound:
        raise HostError(
            f"capability {record.id!r} declares no {backend.provider} route for execution "
            f"{execution!r}; declared routes: {', '.join(declared) or '(none)'}"
        )
    return {**policy, key: bound, "execution": execution, "provider": backend.provider}


def bound_secret_names(declared: tuple[str, ...], execution: str | None) -> tuple[str, ...]:
    """``declared`` minus every managed credential that belongs to another backend."""
    unbound = unbound_backend_credentials(execution)
    return tuple(name for name in declared if name not in unbound)


class ManagedStepSupport:
    """``GenericPackHost`` surface for one managed service step."""

    def _managed_step_environment(self, record: Any, inputs: Mapping[str, Any],
                                  identity: Mapping[str, Any] | None) -> dict[str, str]:
        """Issue one managed service step for this request and return its child env fragment.

        Only the host issues an approval, and only for a capability that runs one
        advertised managed operation. An unmanaged selection, another capability
        or a missing attempt identity issues nothing, so the action keeps its
        ordinary route. A request that names the managed operation but cannot be
        bound — an unknown price, or bytes the host has not hashed — is refused
        here, before any provider contact.
        """
        if record.id not in ("generation.generate_image", "generation.generate_audio"):
            return {}
        if not identity or not all(identity.get(name) for name in ("project_id", "task_id", "attempt_id", "fence")):
            return {}
        from astrid.core.execution import managed_service

        fragment = managed_service.issue_for_request(inputs=inputs, identity=identity)
        if not fragment:
            return {}
        # The child opens the same journal the host issued the approval into.
        from astrid.sdk.storage_root import DATA_ROOT_ENV

        root = filesystem.environ.get(DATA_ROOT_ENV)
        if root:
            fragment[DATA_ROOT_ENV] = root
        return fragment
