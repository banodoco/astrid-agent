"""Run Astrid as an executable package."""

from __future__ import annotations

import os
import sys
import time

os.environ.setdefault("ASTRID_INTERNAL_INVOCATION", "1")

# `packs`, `engines`, `machines` and `action` are routed by the console script, not the
# gateway; send them there so `python -m astrid` matches the installed `astrid` command.
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] in {"packs", "engines", "machines", "action"}:
    from .console import main as _console_main

    raise SystemExit(_console_main(sys.argv[1:]))

# `project-pack` (and `elements <subcommand>`) route to the element CLI the same way.
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] in {"project-pack", "elements"}:
    from .core.element.cli import route_argv as _element_route

    if _element_route(sys.argv[1:]) is not None:
        from .console import main as _console_main

        raise SystemExit(_console_main(sys.argv[1:]))

# Capture the launch before importing the gateway, but keep the public module
# callable identical to the gateway callable for embedded users.
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "generate":
    from .console import _STARTUP_MARKS, process_started_at

    _entry = time.monotonic()
    _start = process_started_at(_entry)
    _import_start = time.monotonic()

from .core.gateway import main

if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "generate":
        _import_end = time.monotonic()
        _provenance = "process start" if _start < _entry else "command entry"
        _token = _STARTUP_MARKS.set((_start, _provenance, _import_start, _import_end))
        try:
            raise SystemExit(main())
        finally:
            _STARTUP_MARKS.reset(_token)
    raise SystemExit(main())
