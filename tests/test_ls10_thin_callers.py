"""Plan 55 ``LS-10`` — thin callers.

The command line sends the request as asked and prints the result; resolution
happens on the resident side; the agent tool server calls in-process instead of
starting the command line per call; and a client and a resident side that
disagree on version fall back to today's path with one clear message.

These tests pin the observable behaviour, never a source-text match:

* the set of modules the command-line client actually loads, measured in a real
  interpreter;
* the record and the typed refusals one request produces through the command
  line, the SDK and the tool-server entry point, compared to each other;
* that a tool-server call spawns no command-line child process;
* that a version disagreement reaches today's path and says so once.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from astrid import console, mcp_server
from astrid.core import thin_client as client
from astrid.core.gateway import resident
from astrid.core.thin_client import _read_frame, _send_frame

REPO_ROOT = Path(__file__).resolve().parents[1]

# What a thin start-up must not pull in: resolution, entry discovery, the model
# catalogue, pack discovery, and the SDK they are reached through.
RESOLUTION_MACHINERY = (
    "astrid.core.gateway",
    "astrid.core.generation",
    "astrid.core.model_catalog",
    "astrid.core.pack",
    "astrid.sdk",
)


def _short_socket(name: str) -> str:
    """A socket path short enough for ``AF_UNIX`` on every platform we run on."""
    return str(Path(tempfile.mkdtemp(prefix="astrid-ls10-")) / name)


@pytest.fixture
def endpoint(monkeypatch):
    """A resident side, published for the tests that need one.

    ``answered`` records every request it was asked, so a test can tell "the
    resident side resolved this" from "this process quietly did the work".
    """
    directory = tempfile.mkdtemp(prefix="astrid-ls10-")
    path = str(Path(directory) / "serve.sock")
    answered: list[dict] = []
    resolve = resident.answer
    monkeypatch.setattr(resident, "answer",
                        lambda request: answered.append(dict(request)) or resolve(request))
    server = resident.serve(path)
    try:
        yield path, answered
    finally:
        server.stop()
        shutil.rmtree(directory, ignore_errors=True)


class _FakeResident:
    """A resident side that answers with a version this client did not ask for."""

    def __init__(self, path: str, *, protocol: str, version: str) -> None:
        self.path = path
        self.protocol = protocol
        self.version = version
        self._listener: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "_FakeResident":
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(self.path)
        listener.listen(4)
        listener.settimeout(0.2)
        self._listener = listener
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return self

    def _serve(self) -> None:
        assert self._listener is not None
        while True:
            try:
                connection, _ = self._listener.accept()
            except (TimeoutError, socket.timeout):
                if self._listener is None:
                    return
                continue
            except OSError:
                return
            with connection:
                with connection.makefile("rb") as stream:
                    _read_frame(stream)
                _send_frame(connection, {"protocol": self.protocol, "version": self.version,
                                         "status": 0, "stdout": "", "stderr": ""})

    def stop(self) -> None:
        listener, self._listener = self._listener, None
        if listener is not None:
            listener.close()
        if self._thread is not None:
            self._thread.join(timeout=5)


def _console_argv(argv, *, endpoint: str | None = None, environ=None):
    """Run one command line in this process; return (status, stdout, stderr)."""
    env = dict(os.environ if environ is None else environ)
    if endpoint is None:
        env.pop(client.ENDPOINT_ENV, None)
    else:
        env[client.ENDPOINT_ENV] = endpoint
    out, err = io.StringIO(), io.StringIO()
    previous = dict(os.environ)
    try:
        os.environ.clear()
        os.environ.update(env)
        with redirect_stdout(out), redirect_stderr(err):
            status = console.main([str(argument) for argument in argv])
    finally:
        os.environ.clear()
        os.environ.update(previous)
    return status, out.getvalue(), err.getvalue()


def test_the_command_line_client_loads_no_resolution_machinery(tmp_path, endpoint):
    """Starting the client must not import what only the resident side needs."""
    endpoint, _answered = endpoint
    marker = tmp_path / "modules.json"
    script = textwrap.dedent(f"""
        import json, sys
        import astrid.console as console

        code = console.main(["generate", "image", "--json"])
        loaded = sorted(name for name in sys.modules if name.startswith({RESOLUTION_MACHINERY!r}))
        with open({str(marker)!r}, "w", encoding="utf-8") as handle:
            json.dump({{"code": code, "loaded": loaded}}, handle)
    """)
    env = dict(os.environ, **{client.ENDPOINT_ENV: endpoint})
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                          cwd=REPO_ROOT, env=env, timeout=300)
    assert done.returncode == 0, done.stderr
    observed = json.loads(marker.read_text(encoding="utf-8"))
    assert observed["loaded"] == []
    # It really was the resident side that answered, and its refusal is the one
    # today's command line produces.
    assert observed["code"] == 2
    assert json.loads(done.stdout)["issues"][0]["code"] == "input_rejected"


def test_one_request_agrees_across_the_command_line_the_sdk_and_the_tool_server(endpoint):
    endpoint, answered = endpoint
    tool = mcp_server._generation_tools()["generate_image"]
    arguments = {"prompt": "hi", "model": "nope-xyz"}
    argv = mcp_server.argv_for(tool, arguments)

    direct = _console_argv(argv)
    served = _console_argv(argv, endpoint=endpoint)
    assert direct[0] == served[0] == 2
    assert served[1] == direct[1]
    # It is the resident side that resolved it, not this process answering itself.
    assert [seen["argv"] for seen in answered] == [argv]
    assert answered[0]["protocol"] == client.PROTOCOL_VERSION
    refused = json.loads(direct[1])

    called = mcp_server.call_tool(tool, arguments)
    assert called["isError"] is True
    assert json.loads(called["content"][0]["text"]) == refused

    from astrid.core.generation.preflight import generation_error
    from astrid.sdk.generation import generate

    with pytest.raises(Exception) as caught:
        generate.image(model="nope-xyz", prompt="hi", dry_run=True)
    sdk_refusal = json.loads(json.dumps(generation_error(caught.value).to_envelope()))
    assert sdk_refusal["issues"] == refused["issues"]


def test_a_tool_server_call_starts_no_command_line_child(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("the tool server started a child process")

    monkeypatch.setattr(mcp_server.subprocess, "run", forbidden)
    monkeypatch.setattr(mcp_server.subprocess, "Popen", forbidden)
    tool = mcp_server._generation_tools()["generate_image"]
    result = mcp_server.call_tool(tool, {})
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"])["issues"][0]["code"] == "input_rejected"


@pytest.mark.parametrize("protocol, version", [
    ("astrid-thin.v99", None),
    (None, "9.9.9+release7"),
])
def test_a_version_disagreement_falls_back_with_one_clear_message(monkeypatch, tmp_path, capsys,
                                                                  protocol, version):
    asked = client.installation_version()
    fake = _FakeResident(_short_socket("disagree.sock"),
                         protocol=protocol or client.PROTOCOL_VERSION,
                         version=version or asked).start()
    try:
        monkeypatch.setenv(client.ENDPOINT_ENV, fake.path)
        ran: list[list[str]] = []
        monkeypatch.setattr("astrid.core.gateway.main",
                            lambda argv, **kw: ran.append(list(argv)) or 0)
        status = console.main(["generate", "list", "--json"])
    finally:
        fake.stop()
    assert status == 0
    assert ran == [["generate", "list", "--json"]], "the disagreement did not run today's path"
    lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert len(lines) == 1
    assert "resident side" in lines[0] and "different version" in lines[0]


def test_no_resident_published_leaves_today_path_alone(monkeypatch):
    """With nothing published the client says nothing and imports nothing extra."""
    monkeypatch.delenv(client.ENDPOINT_ENV, raising=False)
    assert client.handoff(["generate", "image", "--json"]) is None
    assert client.disagreement() is None
