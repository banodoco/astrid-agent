"""Select the trusted preparation one machine attempt runs its engine under.

The kind is a launch fact of the host that admitted the attempt
(``ASTRID_ENGINE_PREPARATION``), never a job input, so a worker cannot choose how its engine is
prepared.  ``None``/``managed`` is the installed-engine path; ``baked`` is the sealed-image path;
any other value fails closed instead of silently falling back.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol, runtime_checkable

# Trusted launch facts of the host that starts the worker; read only by the worker's job path.
PREPARATION_ENV = "ASTRID_ENGINE_PREPARATION"
BAKED_MANIFEST_ENV = "ASTRID_BAKED_ENGINE_MANIFEST"
MANAGED = "managed"
BAKED = "baked"


@runtime_checkable
class EnginePreparation(Protocol):
    """One owned preparation of the engine an attempt runs against.

    ``report`` is the ``astrid.managed-engine-preparation.v1`` document the attempt reads back; it
    stays ``None`` until ``prepare`` returns, and both kinds emit the same contract so no run path
    needs a kind-specific branch.
    """

    report: dict[str, Any] | None
    # The owned engine root and its recipe.  The run path resolves both — the engine log path and
    # the evidence reader — so both kinds must expose them.
    root: Any
    recipe: Any
    # The attempt's evidence callbacks, registered before ``prepare``.  A managed install calls them
    # while it waits for capacity and starts installing; a sealed image installs nothing and never
    # does.
    evidence_start: Any
    evidence_waiting: Any

    def prepare(self, workflow: Path, *, execution_identity: str, inputs: Any,
                canonical_workflow: Any, input_digests: Any) -> dict[str, Any]:
        """Hand the prepared engine to the attempt, or raise without handing it over."""

    def close(self, *, execution_root: Path | None = None, worker_drained: bool = True) -> None:
        """Release everything this preparation owns; the attempt calls this once, in its finally."""


def engine_preparation_for(kind: str | None, *, task: str, attempt: str, mode: str, deadline: float,
                           cancelled: Any, scratch: Path, logs_root: Path | None = None,
                           on_phase: Any = None, code_approvals: Any = (),
                           placement_class: str = "local",
                           baked_manifest: str | None = None) -> EnginePreparation:
    """Build the preparation the trusted launch fact *kind* names; an unknown kind fails closed."""
    if kind is None or kind == MANAGED:
        from .managed_preparation import ManagedEnginePreparation

        return ManagedEnginePreparation(task=task, attempt=attempt, mode=mode, deadline=deadline,
                                        cancelled=cancelled, scratch=scratch, logs_root=logs_root,
                                        on_phase=on_phase, code_approvals=code_approvals,
                                        placement_class=placement_class)
    if kind == BAKED:
        from .baked_preparation import BakedEnginePreparation

        # A sealed image installs nothing, so node approvals and a managed log root have no
        # meaning for it: the manifest is the only fact a baked attempt is admitted against.
        return BakedEnginePreparation(task=task, attempt=attempt, mode=mode, deadline=deadline,
                                      cancelled=cancelled, scratch=scratch, on_phase=on_phase,
                                      manifest_path=baked_manifest)
    raise ValueError(f"unknown engine preparation kind: {kind!r}")
