"""Host-owned inputs handed to a command run.

``generic_host.py`` is held to a fixed line budget and a 200-line function cap
(``scripts/reshape/compare_execution_size.py``), so preparing the inputs a
command child receives lives here: the captured relocation root its environment
is pinned to, and the oversized or structured host-owned values written into
an attempt's ``inputs`` directory. Nothing changes about which values are
written, where, or in which order.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any


def captured_command_env(record, env: dict[str, Any]) -> None:
    """Pin a captured command's relocation to the host's private capture area.

    The check is the host's own for every captured command, with or without an
    ``action_invocation``.
    """
    if getattr(record, "captured_from", None) is None:
        return
    from astrid.sdk.storage_root import resolve_runtime_data_root

    env["ASTRID_RUNTIME_DATA_ROOT"] = str(resolve_runtime_data_root())


def spill_host_values(values: dict[str, Any], attempt: Path) -> None:
    """Serialize the final host-owned mapping after binding.

    The binder may derive materialized objects from managed registries, and
    authority values may be structured or too large to pass inline, so each is
    written under the attempt's ``inputs`` directory and the child receives
    its path instead.
    """
    materialized_objects = values.get("materialized_objects")
    if isinstance(materialized_objects, Mapping):
        materialized_path = (attempt / "inputs" / "materialized-objects.json").resolve()
        materialized_path.parent.mkdir(parents=True, exist_ok=True)
        materialized_path.write_text(
            json.dumps(materialized_objects, sort_keys=True, separators=(",", ":")),
            encoding="utf-8",
        )
        values["materialized_objects"] = str(materialized_path)
    filmstrip_authority = values.get("filmstrip_authority")
    if isinstance(filmstrip_authority, str) and len(filmstrip_authority) > 8192:
        authority_path = (attempt / "inputs" / "filmstrip-authority.json").resolve()
        authority_path.parent.mkdir(parents=True, exist_ok=True)
        authority_path.write_text(filmstrip_authority, encoding="utf-8")
        values["filmstrip_authority"] = str(authority_path)
    timeline_authority = values.get("timeline_authority")
    if isinstance(timeline_authority, Mapping) or (
        isinstance(timeline_authority, str) and len(timeline_authority) > 8192
    ):
        authority_path = (attempt / "inputs" / "timeline-authority.json").resolve()
        authority_path.parent.mkdir(parents=True, exist_ok=True)
        authority_path.write_text(
            json.dumps(timeline_authority, sort_keys=True, separators=(",", ":"))
            if isinstance(timeline_authority, Mapping)
            else timeline_authority,
            encoding="utf-8",
        )
        values["timeline_authority"] = str(authority_path)
