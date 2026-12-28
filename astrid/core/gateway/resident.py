"""The resident side of the thin-client seam.

A thin client sends the request as asked; this module answers it where the
answers already are.  It is one local socket, one request at a time, and the
answer is exactly what today's command line would have printed: the request is
dispatched in this process through :mod:`astrid.console`, with the caller's
working directory and Astrid environment in force while it runs.

Nothing here resolves a request itself.  Serving only moves *where* today's
path runs, so a caller, a resident side and today's process all produce the
same record and the same typed refusals.
"""

from __future__ import annotations

import os
import socket
import sys
import threading
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from typing import Any, Mapping

from astrid.core.thin_client import (
    PROTOCOL_VERSION,
    _read_frame,
    _send_frame,
    installation_version,
    serving,
)

_BACKLOG = 8
_POLL_SECONDS = 0.2


def dispatch(argv: list[str], cwd: str | None = None, *,
             environ: Mapping[str, str] | None = None) -> tuple[int, str, str]:
    """Answer one request in this process: today's command line, captured.

    ``cwd`` is the caller's directory, so relative paths mean what the caller
    meant.  The environment is restored byte-for-byte afterwards: a resident
    side must not leak one caller's settings into the next.
    """
    from astrid.console import main as console_main

    arguments = [str(argument) for argument in argv]
    previous_cwd = os.getcwd()
    previous_environ = dict(os.environ)
    out, err = StringIO(), StringIO()
    status: int | None = None
    if environ is not None:
        os.environ.update({str(key): str(value) for key, value in environ.items()})
    try:
        if cwd:
            os.chdir(cwd)
        with serving(), redirect_stdout(out), redirect_stderr(err):
            status = console_main(arguments)
    except SystemExit as exit_request:  # a command may end its own process
        code = exit_request.code
        status = code if isinstance(code, int) and not isinstance(code, bool) else 0
    finally:
        os.chdir(previous_cwd)
        os.environ.clear()
        os.environ.update(previous_environ)
    return int(status or 0), out.getvalue(), err.getvalue()


def answer(request: Mapping[str, Any]) -> dict[str, Any]:
    """The reply to one thin request, in the client/resident wire shape."""
    reply: dict[str, Any] = {
        "protocol": PROTOCOL_VERSION,
        "version": installation_version(),
        "status": 0,
        "stdout": "",
        "stderr": "",
    }
    if request.get("protocol") != PROTOCOL_VERSION:
        # A client this resident cannot understand is told so by the version it
        # reads back; nothing is run on its behalf.
        reply["status"] = 2
        return reply
    argv = request.get("argv")
    if not isinstance(argv, (list, tuple)) or not all(
            isinstance(argument, str) for argument in argv):
        reply["status"] = 2
        reply["stderr"] = "astrid: the request carried no command line\n"
        return reply
    cwd = request.get("cwd")
    status, stdout, stderr = dispatch(list(argv), cwd if isinstance(cwd, str) else None)
    reply.update({"status": status, "stdout": stdout, "stderr": stderr})
    return reply


class Resident:
    """The serving side: one local socket, answered from this process."""

    def __init__(self, endpoint: str) -> None:
        self.endpoint = endpoint
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stopping = threading.Event()

    def start(self) -> "Resident":
        path = Path(self.endpoint)
        if path.parent and not path.parent.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(self.endpoint)
            os.chmod(self.endpoint, 0o600)
            listener.listen(_BACKLOG)
            listener.settimeout(_POLL_SECONDS)
        except OSError:
            listener.close()
            raise
        self._listener = listener
        self._thread = threading.Thread(target=self._serve, name="astrid-thin-resident",
                                       daemon=True)
        self._thread.start()
        return self

    def _serve(self) -> None:
        assert self._listener is not None
        while not self._stopping.is_set():
            try:
                connection, _ = self._listener.accept()
            except (TimeoutError, socket.timeout):
                continue
            except OSError:
                break
            with connection:
                try:
                    with connection.makefile("rb") as stream:
                        request = _read_frame(stream)
                    _send_frame(connection, answer(request))
                except (OSError, ValueError):
                    continue

    def stop(self) -> None:
        self._stopping.set()
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=5)
        try:
            os.unlink(self.endpoint)
        except OSError:
            pass

    def __enter__(self) -> "Resident":
        return self.start()

    def __exit__(self, *exc_info: object) -> None:
        self.stop()


def serve(endpoint: str) -> Resident:
    """Start answering thin requests on ``endpoint``."""
    return Resident(endpoint).start()


def serve_published(environ: Mapping[str, str] | None = None) -> Resident | None:
    """Serve on the published endpoint, when one is published.

    A resident side is only the resident side for callers that know where to
    find it, so an unpublished endpoint means this process serves nothing.
    """
    from astrid.core.thin_client import endpoint as published

    path = published(environ)
    if path is None:
        return None
    try:
        return serve(path)
    except OSError as exc:
        print(f"astrid: no thin-client channel on {path}: {exc}", file=sys.stderr, flush=True)
        return None
