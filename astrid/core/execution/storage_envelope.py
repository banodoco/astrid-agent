"""Storage-envelope guards split out of the execution host (issue #2324).

``generic_host.py`` is held to a fixed line budget, so the remote-placement
probe and the free-space floor check live here. Each helper takes the host
function it needs as a callable, so this module never imports the host back.
"""

from __future__ import annotations

import json
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from runtime_protocol.storage import free_disk_floor_bytes

from astrid.core.execution.host_errors import HostError


class StorageEnvelopeError(HostError):
    """A live attempt exceeded its admitted scratch/output envelope."""

    def __init__(self, message: str, *, diagnostic: Mapping[str, Any]) -> None:
        super().__init__(message)
        self.diagnostic = dict(diagnostic)


def task_executed_remotely(
    task_data: Mapping[str, Any],
    *,
    admitted_task_spec: Callable[[Mapping[str, Any]], Mapping[str, Any]],
) -> bool:
    """Whether the admitted spec placed execution on a rented machine.

    Settlement re-derives placement from the immutable task spec (the same
    ``placement_policy`` run_task dispatches on), so a finished remote job is
    not re-judged against this host's free-space reserve. Only the
    materialized ``spec["inputs"]["placement_policy"]`` counts; unreadable
    or absent placement stays local and keeps the guard.
    """
    try:
        spec = admitted_task_spec(task_data)
    except Exception:  # noqa: BLE001 - guard must fail closed to local
        return False
    inputs = spec.get("inputs") if isinstance(spec, Mapping) else None
    if not isinstance(inputs, Mapping):
        return False
    policy = inputs.get("placement_policy")
    if isinstance(policy, str):
        try:
            policy = json.loads(policy)
        except ValueError:
            return False
    if not isinstance(policy, Mapping):
        return False
    kind = policy.get("kind")
    return isinstance(kind, str) and kind not in {"", "local", "attached"}


def assert_free_disk_floor(
    root: Path,
    output_root: Path,
    *,
    measure: Callable[[Path, Path], Mapping[str, Any]],
) -> None:
    """Raise when a local attempt sits under the host free-space reserve."""
    floor = free_disk_floor_bytes()
    for volume_path in dict.fromkeys((root, output_root)):
        if not volume_path.exists():
            volume_path = root
        available = int(shutil.disk_usage(volume_path).free)
        if available < floor:
            raise StorageEnvelopeError(
                f"task storage exhausted: {available / 1e9:.2f} GB free, "
                f"below the {floor / 1e9:.2f} GB free-space reserve. Free disk space and try again.",
                diagnostic={
                    "guard": "free_disk_space",
                    "category": "insufficient_storage",
                    "available_bytes": available,
                    "floor_bytes": floor,
                    **measure(root, output_root),
                },
            )
