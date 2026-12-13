"""Shared Pinokio start guidance for bootstrap and runtime-CLI hints."""

from __future__ import annotations

import os
import shlex
from typing import Any, Mapping


def _safe_root(value: object) -> str:
    """Return the configured program root, or "" when absent or unsafe.

    Control characters (newline, NUL, ESC, ...) and backticks would corrupt
    the backticked hint text, so such a value falls back to the generic
    ``program/run`` wording instead of being echoed.
    """
    root = str(value or "").strip().rstrip("/\\")
    if any(ch == "`" or ord(ch) < 32 or ord(ch) == 127 for ch in root):
        return ""
    return root


def pinokio_start_action(env: Mapping[str, Any] | None = None) -> str:
    """Start guidance for a Pinokio-owned install, whose Runtime is started
    by its own ``program/run`` launcher rather than the install line."""
    target = os.environ if env is None else env
    root = _safe_root(target.get("ASTRID_INSTALL_PROGRAM_ROOT", ""))
    if root:
        launcher = shlex.quote(f"{root}/{'run.cmd' if os.name == 'nt' else 'run'}")
    else:
        launcher = "program/run"
    return f"start it with the install's `program/run` launcher: `{launcher} --door-port <port>`"


def is_pinokio_owned(error: str = "", env: Mapping[str, Any] | None = None) -> bool:
    target = os.environ if env is None else env
    managed = str(target.get("ASTRID_INSTALL_MANAGED_BY", "") or "").strip()
    return managed == "pinokio" or "pinokio owns" in error.lower()
