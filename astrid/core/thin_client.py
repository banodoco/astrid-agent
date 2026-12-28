"""The thin client: send the request as asked and print the result.

The command line is a client of the resident side.  It carries the request —
which family, which verb, the values the caller gave and where it was asked —
and prints whatever comes back.  Working out what the request *means* (which
workflow, which target, which catalogue) happens on the resident side, where
those answers are already in memory, not in a fresh interpreter.

Importing this module is cheap on purpose: it pulls in nothing beyond the
standard library, so ``astrid.console`` can start, ask and print without
loading the resolution machinery (Plan 55 ``SP-27``).

A client and a resident side that disagree on the protocol version, or on the
version of the installation that started the resident, never guess: the client
stands aside, says so once, and the caller runs today's full path.
"""

from __future__ import annotations

import json
import os
import socket
import sys
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator, Mapping

PROTOCOL_VERSION = "astrid-thin.v1"
"""The wire version of the thin request.

A client and a resident side that disagree fall back to today's full path.
"""
ENDPOINT_ENV = "ASTRID_THIN_CLIENT_ENDPOINT"
"""The local socket the resident side publishes for this client."""

_MAX_FRAME = 16 * 1024 * 1024
_CONNECT_TIMEOUT = 30.0
_IO_TIMEOUT = 24 * 3600.0

_SERVING: ContextVar[bool] = ContextVar("astrid_thin_serving", default=False)
_disagreement: str | None = None


@dataclass(frozen=True)
class Reply:
    """One answered request: the command's status and the streams it wrote."""

    status: int
    stdout: str
    stderr: str


@contextmanager
def serving() -> Iterator[None]:
    """Mark this context as *being* the resident side, so it never calls itself."""
    token = _SERVING.set(True)
    try:
        yield
    finally:
        _SERVING.reset(token)


def is_serving() -> bool:
    return _SERVING.get()


def installation_version(environ: Mapping[str, str] | None = None) -> str:
    """The version identity this client (or its resident peer) speaks for.

    The distribution version alone has stayed ``0.1.0`` across releases, so the
    managed install release recorded by the launcher is carried with it: a
    resident side started by a newer or older install is a different peer.
    """
    from astrid.version import ASTRID_VERSION

    env = os.environ if environ is None else environ
    release = str(env.get("ASTRID_INSTALL_RELEASE") or "").strip()
    return f"{ASTRID_VERSION}+release{release}" if release else ASTRID_VERSION


def endpoint(environ: Mapping[str, str] | None = None) -> str | None:
    """The resident side's local socket, or ``None`` when none is published."""
    env = os.environ if environ is None else environ
    value = str(env.get(ENDPOINT_ENV) or "").strip()
    return value or None


def request(argv: Any, *, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """The request as asked: no resolution, just what the caller said."""
    return {
        "protocol": PROTOCOL_VERSION,
        "version": installation_version(environ),
        "cwd": os.getcwd(),
        "argv": [str(argument) for argument in argv],
    }


def disagreement() -> str | None:
    """The one message a version disagreement last produced, if any."""
    return _disagreement


def disagreement_message(asked: Any, answered: Any) -> str:
    return (
        "astrid: the running resident side speaks a different version "
        f"(client {asked}, resident {answered}); running this command the usual way"
    )


def _send_frame(connection: socket.socket, value: Mapping[str, Any]) -> None:
    payload = json.dumps(dict(value), sort_keys=True).encode("utf-8")
    connection.sendall(payload + b"\n")


def _read_frame(stream: Any) -> dict[str, Any]:
    line = stream.readline(_MAX_FRAME + 1)
    if not line or len(line) > _MAX_FRAME:
        raise ValueError("the resident side sent no complete reply")
    value = json.loads(line)
    if not isinstance(value, dict):
        raise ValueError("the resident side sent a malformed reply")
    return value


def _connect(path: str) -> socket.socket:
    if not hasattr(socket, "AF_UNIX"):
        raise OSError("local sockets are unavailable on this platform")
    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        connection.settimeout(_CONNECT_TIMEOUT)
        connection.connect(path)
        connection.settimeout(_IO_TIMEOUT)
    except OSError:
        connection.close()
        raise
    return connection


def call(argv: Any, *, environ: Mapping[str, str] | None = None) -> Reply | None:
    """Hand one request to the resident side.

    ``None`` means "run today's full path": no resident side is published, the
    published one cannot be reached, or it speaks a different version.  Nothing
    is printed here; :func:`handoff` owns the one clear message.
    """
    global _disagreement
    _disagreement = None
    if is_serving():
        return None
    path = endpoint(environ)
    if path is None:
        return None
    sent = request(argv, environ=environ)
    try:
        connection = _connect(path)
    except OSError:
        return None
    try:
        _send_frame(connection, sent)
        with connection.makefile("rb") as stream:
            reply = _read_frame(stream)
    except (OSError, ValueError):
        return None
    finally:
        connection.close()
    answered = f"{reply.get('version')} ({reply.get('protocol')})"
    if reply.get("protocol") != PROTOCOL_VERSION or reply.get("version") != sent["version"]:
        _disagreement = disagreement_message(f"{sent['version']} ({sent['protocol']})", answered)
        return None
    status = reply.get("status")
    if isinstance(status, bool) or not isinstance(status, int):
        return None
    return Reply(status=status, stdout=str(reply.get("stdout") or ""),
                 stderr=str(reply.get("stderr") or ""))


def handoff(argv: Any, *, environ: Mapping[str, str] | None = None) -> int | None:
    """Send the request and print the result; ``None`` means today's full path."""
    reply = call(argv, environ=environ)
    if reply is None:
        if _disagreement is not None:
            print(_disagreement, file=sys.stderr, flush=True)
        return None
    if reply.stdout:
        sys.stdout.write(reply.stdout)
    if reply.stderr:
        sys.stderr.write(reply.stderr)
    sys.stdout.flush()
    sys.stderr.flush()
    return reply.status
