"""Measured builtin-hivemind custody exemption, kept beside ``generic_host``.

The retained ``host_only_cpu`` profile pins the installed source closure; the
installed core hivemind is then a builtin launch root that the private Runtime
launcher never grants as an external source. Holding that measured-root logic
here keeps ``astrid/core/execution/generic_host.py`` within its execution-size
budget (banodoco/astrid-dev#2324) while restoring the R324.1 pin-regression fix
(banodoco/astrid-agent#991 @ ``6109684812``). No assertion is weakened.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from astrid.core.source_identity import source_checkout_closure


def root_for(profile: Mapping[str, Any]) -> Path | None:
    """Return the installed core hivemind root only for the retained host profile."""

    # The retained host-only profile pins the installed source closure.
    # Editable/source workers keep their existing builtin root rules.
    if profile.get("execution_mode") != "host_only_cpu":
        return None
    checkout = Path(__file__).absolute().parents[3]
    launch = profile["host_launch"]
    if (launch["source_checkout"] != str(checkout)
            or launch["pack_root"] != str(checkout / "astrid" / "packs")):
        return None
    try:
        closure = source_checkout_closure(checkout)
    except (OSError, ValueError):
        return None
    if closure["digest"] != profile["host_protocol"]["source_closure_digest"]:
        return None
    components = {row["component"]: row["path"] for row in closure["components"]}
    if (components.get("core") == "astrid/core"
            and components.get("runtime_protocol") == "runtime_protocol"
            and components.get("astrid_runtime") == "astrid_runtime"):
        return checkout / "astrid" / "core" / "hivemind"
    return None


def exempts(builtin_root: Any, hivemind_root: Path | None, capability_kind: str, record: Any) -> bool:
    """True when ``record`` is a builtin launch root or the measured hivemind executor."""

    if builtin_root and record.source_root.is_relative_to(builtin_root):
        return True
    return (hivemind_root is not None and capability_kind == "executor"
            and record.source_root == hivemind_root
            and record.manifest_path == hivemind_root / "pack.yaml"
            and record.id.startswith("hivemind."))


class MeasuredHivemindCustody:
    """``_RuntimeSourceCustody`` surface for the measured builtin-hivemind exemption."""

    _measured_hivemind_root = staticmethod(root_for)
    # Declared here so mypy sees the host attributes this mixin reads; the concrete
    # ``_RuntimeSourceCustody.bind`` sets both before ``select`` calls ``_is_builtin_source``.
    _launch_roots: list[Any]
    _builtin_hivemind_root: Path | None = None

    def _retain_measured_hivemind(self, profile: Mapping[str, Any]) -> None:
        self._builtin_hivemind_root = self._measured_hivemind_root(profile)

    def _is_builtin_source(self, capability_kind: str, record: Any) -> bool:
        return exempts(self._launch_roots[0], self._builtin_hivemind_root, capability_kind, record)
