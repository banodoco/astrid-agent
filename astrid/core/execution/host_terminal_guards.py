"""Terminal-request persistence and runtime guards used by the execution host.

These helpers live beside :mod:`astrid.core.execution.generic_host` so the host
module keeps to its line budget; their behaviour is unchanged.
"""
from __future__ import annotations

import json
import secrets as secrets_module
from pathlib import Path
from typing import Any, Callable, Mapping, MutableMapping

from runtime_protocol.dirfd import filesystem as filesystem


def persist_terminal_request(path: Path, request: Mapping[str, Any]) -> None:
    """Keep the exact fenced wire request before sending any terminal mutation."""
    # The lease pump and the executing thread may both persist the same
    # terminal request; each needs its own temporary so neither can replace
    # the other's file out from under it.
    temporary = path.with_suffix(f".{secrets_module.token_hex(8)}.tmp")
    from runtime_protocol.platform import owner_only

    try:
        with temporary.open("w", encoding="utf-8") as stream:
            owner_only(stream.fileno())  # 0600 on POSIX; owner-only DACL on Windows
            json.dump(request, stream, separators=(",", ":"), allow_nan=False)
            stream.flush()
            filesystem.fsync(stream.fileno())
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def runtime_cancelled(task_snapshot: Callable[[], Mapping[str, Any]]) -> bool:
    """A Runtime cancellation outranks the loss of authority that comes with it."""
    try:
        return task_snapshot()["status"] in {"cancel_requested", "cancelled"}
    except Exception:  # noqa: BLE001 - an unreadable task proves no cancellation
        return False


def observation_masking(
    observation_conditions: MutableMapping[str, tuple],
    condition: str,
    category: str,
    diagnostic: Mapping[str, Any],
) -> bool:
    """Report whether one condition recovering would mask a fault another reports."""
    if category != "observing":
        return False
    if not any(
            other != condition and signature[0] != "observing"
            and signature[0] == diagnostic.get("category")
            for other, signature in observation_conditions.items()):
        return False
    # Its own observation is settled without disturbing the fault the other
    # condition still reports.
    observation_conditions[condition] = ("observing", None, None)
    return True
