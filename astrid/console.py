"""Installed console dispatch, with a lightweight engine route."""
from __future__ import annotations

import os
import sys
import time
from contextvars import ContextVar

_STARTUP_MARKS: ContextVar[tuple | None] = ContextVar("astrid_startup_marks", default=None)


def startup_marks():
    return _STARTUP_MARKS.get()


_CLI_STARTED_AT: ContextVar[float | None] = ContextVar("astrid_cli_started_at", default=None)


def cli_started_at() -> float | None:
    """Start of this console invocation, when dispatching through OMP."""
    return _CLI_STARTED_AT.get()


def capture_module_start() -> None:
    """Capture the installer module's start before its remaining imports."""
    started_at = time.monotonic()
    _CLI_STARTED_AT.set(process_started_at(started_at))


def process_started_at(fallback: float) -> float:
    """Return this process's monotonic start time, or the command-entry fallback."""
    try:
        if sys.platform.startswith("linux"):
            with open("/proc/self/stat", encoding="ascii") as stream:
                stat = stream.read()
            command_end = stat.rsplit(")", 1)[1]
            fields = command_end.split()
            # The remainder starts at field 3 (state); starttime is field 22.
            start_ticks = int(fields[19])
            ticks_per_second = os.sysconf("SC_CLK_TCK")
            if ticks_per_second <= 0:
                return fallback
            boot_age = start_ticks / ticks_per_second
            mono_before = time.monotonic()
            boot_now = time.clock_gettime(time.CLOCK_BOOTTIME)
            mono_after = time.monotonic()
            monotonic_now = (mono_before + mono_after) / 2
            if boot_age < 0 or boot_age > boot_now:
                return fallback
            started_at = monotonic_now - (boot_now - boot_age)
        elif sys.platform == "darwin" or os.name == "nt":
            try:
                import psutil
            except ImportError:
                return fallback
            try:
                real_before = time.time()
                mono_before = time.monotonic()
                created_at = psutil.Process().create_time()
                mono_after = time.monotonic()
                real_after = time.time()
            except (psutil.Error, OSError, OverflowError, TypeError, ValueError):
                return fallback
            real_now = (real_before + real_after) / 2
            monotonic_now = (mono_before + mono_after) / 2
            started_at = monotonic_now - (real_now - created_at)
        else:
            return fallback
        return started_at if started_at <= fallback else fallback
    except (
        AttributeError,
        IndexError,
        OSError,
        OverflowError,
        TypeError,
        ValueError,
        ZeroDivisionError,
    ):
        return fallback


def entrypoint() -> int:
    """Start a fresh installed or module process invocation."""
    return _run_console(start_provenance="process start")


def main(argv: list[str] | None = None) -> int:
    """Dispatch the installed script or an embedded command invocation."""
    # Packaging-generated scripts call main directly from their __main__ module.
    # Explicit arguments and other callers are embedded invocations, whose
    # timing starts at this call even in a long-lived process.
    caller = sys._getframe(1)
    script_path = caller.f_code.co_filename.lower().replace("\\", "/")
    script = os.path.basename(script_path)
    launcher = sys.argv[0].lower().replace("\\", "/")
    installed_script = (
        argv is None
        and caller.f_globals.get("__name__") == "__main__"
        and os.path.basename(launcher) in {"astrid", "astrid.exe"}
        and (
            script in {"astrid", "astrid-script.py", "astrid.exe"}
            or script_path == launcher + "/__main__.py"  # Windows launcher zip
        )
    )
    provenance = "process start" if installed_script else "command entry"
    return _run_console(argv, start_provenance=provenance)


def _run_console(
    argv: list[str] | None = None,
    *,
    start_provenance: str,
) -> int:
    started_at = time.monotonic()
    rest = list(sys.argv[1:] if argv is None else argv)
    # The command line is a client: send the request as asked and print what
    # comes back. Importing the client loads no resolution machinery, and with
    # no resident side published this returns at once and today's path runs.
    from .core import thin_client

    handoff = thin_client.handoff(rest)
    if handoff is not None:
        return handoff
    if argv is None and rest and rest[0] == "timelines":
        started_at = process_started_at(started_at)
    if rest and rest[0] == "generate":
        process_start = (
            process_started_at(started_at)
            if start_provenance == "process start"
            else started_at
        )
        provenance = (
            "process start"
            if start_provenance == "process start" and process_start < started_at
            else "command entry"
        )
        import_start = time.monotonic()
        from .core.gateway import main as gateway_main
        import_end = time.monotonic()
        token = _STARTUP_MARKS.set((process_start, provenance, import_start, import_end))
        try:
            return gateway_main(rest)
        finally:
            _STARTUP_MARKS.reset(token)
    if rest and rest[0] == "engines":
        from .core.engine_cli import main as engines_main

        return engines_main(rest[1:])
    if rest and rest[0] == "machines":
        from .core.machines_cli import main as machines_main

        return machines_main(rest[1:])
    if rest and rest[0] == "packs":
        from .core.pack.cli import main as packs_main

        return packs_main(rest[1:])
    if rest and rest[0] in {"project-pack", "elements"}:
        from .core.element.cli import main as element_main, route_argv

        _element_argv = route_argv(rest)
        if _element_argv is not None:
            return element_main(_element_argv)
    if rest and rest[0] == "action":
        from .core.action_cli import main as action_main

        return action_main(rest[1:])
    token = _CLI_STARTED_AT.set(started_at)
    try:
        from .omp_agent import main as omp_main

        return omp_main(rest)
    finally:
        _CLI_STARTED_AT.reset(token)
