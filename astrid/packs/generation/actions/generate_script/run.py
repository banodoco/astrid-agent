#!/usr/bin/env python3
"""Entrypoint marker for ``generation.generate_script``.

A script run spends a paid approval and holds the host's provider credential, so
it is only ever authorised by a claimed Runtime task's host-owned identity
(project, task, attempt and fence), broker material and publication intent. That
authority exists solely inside ``GenericPackHost``'s claimed-task boundary
(:class:`astrid.core.execution.script_host.ScriptJobMixin`); this module
deliberately accepts no caller-supplied authority and refuses direct execution.
"""

from __future__ import annotations

import sys

from astrid.core.execution.host_errors import HostError
from astrid.core.pack.entrypoint import warn_if_unledgered
from astrid.pack_api import guard_canonical_entrypoint

guard_canonical_entrypoint("generation.generate_script")

REFUSAL = "generation.generate_script must execute through GenericPackHost's claimed-task boundary"


def run_sdk(argv: list[str] | None = None) -> dict[str, object]:
    """Refuse: there is no unhosted execution path for a paid script."""
    raise HostError(REFUSAL)


def main(argv: list[str] | None = None) -> int:
    warn_if_unledgered()
    try:
        run_sdk(argv)
    except HostError as exc:
        print(f"error: HostError: {exc}", file=sys.stderr)
        return 2
    return 0  # pragma: no cover - run_sdk always refuses


if __name__ == "__main__":
    raise SystemExit(main())
