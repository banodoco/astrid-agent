"""Isolated ``generate(job, post, out)`` script execution (Deliverable 7b).

Every case here runs the production runner: a stripped Python child inside a
macOS Seatbelt profile, whose only channel back to this process is the pair of
anonymous pipes the caller's trusted ``post`` handler answers. Nothing is
faked except the two things a caller owns: the ``post_handler`` and the paths
the run stages.
"""

from __future__ import annotations

import base64
import errno
import hashlib
import json
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import time
import zlib
from collections.abc import Mapping
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from astrid.core.execution import script_runner
from astrid.core.execution.host_errors import HostCancelled
from astrid.core.execution.script_runner import (
    SANDBOX_BACKEND_MACOS,
    ScriptExecutionError,
    ScriptIntegrityError,
    ScriptIsolationUnavailableError,
    ScriptOutputValidationError,
    ScriptPostLimitError,
    ScriptResourceLimits,
    build_script_sandbox_argv,
    run_isolated_script,
)

JOB: dict[str, Any] = {"prompt": "hello", "params": {"seed": 7}}
SECRET_VALUES = ("super-secret-xyz", "secret-fal", "secret-aws", "project-secret")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _image_bytes(fmt: str, size: tuple[int, int] = (6, 4)) -> bytes:
    """Real PNG/JPEG/WebP bytes, saved by the same library the validator decodes with."""
    buffer = BytesIO()
    Image.new("RGB", size, (12, 90, 200)).save(buffer, format=fmt)
    return buffer.getvalue()


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _literal(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


class Recorder:
    """The caller's trusted ``post`` handler: records payloads and answers deterministically."""

    def __init__(self, response: Mapping[str, Any] | None = None, error: BaseException | None = None) -> None:
        self.payloads: list[dict[str, Any]] = []
        self.response: dict[str, Any] = {"echo": "pong"} if response is None else dict(response)
        self.error = error

    def __call__(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        self.payloads.append(json.loads(json.dumps(payload)))
        if self.error is not None:
            raise self.error
        return dict(self.response)


def _run(
    tmp_path: Path,
    source: str,
    *,
    job: Mapping[str, Any] | None = None,
    limits: ScriptResourceLimits | None = None,
    response: Mapping[str, Any] | None = None,
    error: BaseException | None = None,
    expected_sha256: str | None = None,
    output_dir: Path | None = None,
    python_executable: str | None = None,
):
    script_bytes = source.encode("utf-8")
    recorder = Recorder(response=response, error=error)
    result = run_isolated_script(
        script_bytes=script_bytes,
        expected_script_sha256=_digest(script_bytes) if expected_sha256 is None else expected_sha256,
        job=JOB if job is None else job,
        post_handler=recorder,
        output_dir=output_dir if output_dir is not None else tmp_path / "out",
        limits=limits,
        python_executable=python_executable,
    )
    return result, recorder


def _no_outputs(output_dir: Path) -> bool:
    """True when the run published nothing at all (not even an empty directory)."""
    return not output_dir.exists() or not any(output_dir.iterdir())


# ---------------------------------------------------------------------------
# The scripts under test
# ---------------------------------------------------------------------------

_HAPPY_SCRIPT = """
import base64

def generate(job, post, out):
    frozen = {}
    try:
        job["prompt"] = "tampered"
    except TypeError as exc:
        frozen["top_level"] = type(exc).__name__
    else:
        frozen["top_level"] = "allowed"
    try:
        job["params"]["seed"] = 99
    except TypeError as exc:
        frozen["nested"] = type(exc).__name__
    else:
        frozen["nested"] = "allowed"
    reply = post({"op": "probe", "prompt": job["prompt"], "seed": job["params"]["seed"],
                  "frozen": frozen})
    if reply != {"echo": "pong"}:
        raise SystemExit("unexpected post reply: %r" % (reply,))
    out.write(base64.b64decode("@IMAGE@"))
"""

_DENIAL_SCRIPT = """
import base64
import os
import socket
import subprocess


def _attempt(call):
    try:
        value = call()
    except BaseException as exc:
        code = getattr(exc, "errno", None)
        return {"denied": isinstance(exc, OSError), "type": type(exc).__name__,
                "errno": code if isinstance(code, int) else None, "ran": False}
    return {"denied": False, "type": None, "errno": None, "ran": True, "value": repr(value)[:80]}


def generate(job, post, out):
    observations = {
        "tcp_connect": _attempt(lambda: socket.create_connection(("1.1.1.1", 443), timeout=2.0)),
        "udp_send": _attempt(lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(
            b"probe", ("1.1.1.1", 53))),
        "unix_connect": _attempt(lambda: socket.socket(socket.AF_UNIX, socket.SOCK_STREAM).connect(
            job["unix_socket_path"])),
        "read_etc_hosts": _attempt(lambda: open("/etc/hosts", "rb").read()),
        "read_secret": _attempt(lambda: open(job["secret_path"], "rb").read()),
        "write_outside": _attempt(lambda: open(job["outside_write_path"], "wb").write(b"escape")),
        "subprocess": _attempt(lambda: subprocess.run(["/bin/echo", "hi"], capture_output=True,
                                                      check=True)),
        "fork": _attempt(lambda: os.fork()),
    }
    post({"observations": observations})
    out.write(base64.b64decode("@IMAGE@"))
"""

_ENV_SCRIPT = """
import base64
import os

def generate(job, post, out):
    environment = dict(os.environ)
    post({
        "secrets_present": sorted(name for name in environment if name in job["secret_names"]),
        "leaked_values": sorted(name for name, value in environment.items()
                                if value in job["secret_values"]),
        "names": sorted(environment),
    })
    out.write(base64.b64decode("@IMAGE@"))
"""

_POST_LIMIT_SCRIPT = """
import base64

def generate(job, post, out):
    post({"call": 1})
    post({"call": 2})
    out.write(base64.b64decode("@IMAGE@"))
"""

_SLEEP_SCRIPT = """
import time

def generate(job, post, out):
    time.sleep(30)
"""

_RAW_WRITE_SCRIPT = """
import os

def generate(job, post, out):
    # Bypass the wrapper the harness hands the script and write past the declared
    # limit: the parent must still re-check the file it owns.
    os.write(out._fd, b"x" * job["oversize"])
"""

_BYTES_SCRIPT = """
import base64

def generate(job, post, out):
    out.write(base64.b64decode("@IMAGE@"))
"""


_REPLY_SCRIPT = """
import base64

def generate(job, post, out):
    reply = post({"op": "probe"})
    if reply != {"echo": "pong", "nonce": 42}:
        raise SystemExit("unexpected post reply: %r" % (reply,))
    out.write(base64.b64decode("@IMAGE@"))
"""

_POST_SCRIPT = """
def generate(job, post, out):
    post({"op": "probe"})
"""


def _writer(data: bytes) -> str:
    return _BYTES_SCRIPT.replace("@IMAGE@", _literal(data))


# ---------------------------------------------------------------------------
# Happy path: real bytes in, validated image out
# ---------------------------------------------------------------------------


@pytest.mark.darwin_native
@pytest.mark.parametrize(
    ("fmt", "mime_type", "extension"),
    [("PNG", "image/png", ".png"), ("JPEG", "image/jpeg", ".jpg"), ("WEBP", "image/webp", ".webp")],
)
def test_isolated_script_writes_a_validated_image(tmp_path, fmt, mime_type, extension):
    data = _image_bytes(fmt)
    source = _HAPPY_SCRIPT.replace("@IMAGE@", _literal(data))
    result, recorder = _run(tmp_path, source)

    # The frozen job reached the child unchanged, and the child could not mutate it.
    assert recorder.payloads == [
        {
            "op": "probe",
            "prompt": "hello",
            "seed": 7,
            "frozen": {"top_level": "TypeError", "nested": "TypeError"},
        }
    ]
    assert result.calls_made == 1
    assert result.sandbox_backend == SANDBOX_BACKEND_MACOS
    # The result names the real confined child and its real exit status, never this process.
    assert result.child_pid > 0 and result.child_pid != os.getpid()
    assert result.returncode == 0
    assert result.script_sha256 == _digest(source.encode("utf-8"))
    assert result.duration_ms >= 0

    output = result.output
    assert output.path == tmp_path / "out" / f"output{extension}"
    assert output.path.read_bytes() == data
    assert output.mime_type == mime_type
    assert output.extension == extension
    assert (output.width, output.height) == (6, 4)
    assert output.size_bytes == len(data)
    assert output.sha256 == _digest(data)
    # Only the published image is visible, under its validated extension.
    assert [entry.name for entry in (tmp_path / "out").iterdir()] == [f"output{extension}"]


@pytest.mark.darwin_native
def test_the_handler_response_is_what_the_script_receives(tmp_path):
    data = _image_bytes("PNG")
    result, recorder = _run(
        tmp_path,
        _REPLY_SCRIPT.replace("@IMAGE@", _literal(data)),
        response={"echo": "pong", "nonce": 42},
    )
    # The script aborts unless the handler's exact response came back, so a completed
    # run with one recorded call proves the request/response round trip.
    assert recorder.payloads == [{"op": "probe"}]
    assert recorder.response == {"echo": "pong", "nonce": 42}
    assert result.output.path.read_bytes() == data


@pytest.mark.darwin_native
def test_post_handler_errors_reach_the_caller_unchanged(tmp_path):
    class ProviderRefused(RuntimeError):
        pass

    script_bytes = _POST_SCRIPT.encode("utf-8")
    recorder = Recorder(error=ProviderRefused("the provider refused this call"))
    with pytest.raises(ProviderRefused) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
        )
    # The trusted caller sees its own error type, and the call is still counted once.
    assert "the provider refused this call" in str(caught.value)
    assert recorder.payloads == [{"op": "probe"}]
    assert _no_outputs(tmp_path / "out")


# ---------------------------------------------------------------------------
# Script substitution is refused before anything runs
# ---------------------------------------------------------------------------


def test_script_bytes_that_do_not_match_the_pinned_digest_are_refused(tmp_path):
    script_bytes = _writer(_image_bytes("PNG")).encode("utf-8")
    recorder = Recorder()
    with pytest.raises(ScriptIntegrityError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(b"another script entirely"),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
        )
    assert "SHA-256" in str(caught.value)
    assert recorder.payloads == []  # nothing was executed
    assert not (tmp_path / "out").exists()


@pytest.mark.parametrize(
    ("source", "fragment"),
    [
        ("def generate(\n", "cannot be parsed"),
        ("value = 1\n", "does not define generate"),
        ("import os\n\n\ndef other(job, post, out):\n    pass\n", "does not define generate"),
        ("\x00\x01 not python at all\n", "cannot be parsed"),
    ],
)
def test_a_script_without_a_generate_function_is_refused(tmp_path, source, fragment):
    script_bytes = source.encode("utf-8")
    recorder = Recorder()
    with pytest.raises(ScriptIntegrityError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
        )
    assert fragment in str(caught.value)
    assert recorder.payloads == []
    assert not (tmp_path / "out").exists()


# ---------------------------------------------------------------------------
# OS confinement is mandatory: there is no unconfined fallback
# ---------------------------------------------------------------------------


def test_non_darwin_hosts_refuse_to_run_a_script(tmp_path):
    with pytest.raises(ScriptIsolationUnavailableError) as caught:
        build_script_sandbox_argv(
            ["/usr/bin/python3", "-I", "harness.py"],
            staging_dir=tmp_path,
            python_executable="/usr/bin/python3",
            platform="linux",
        )
    assert "sandbox-exec" in str(caught.value)
    assert "unconfined" in str(caught.value)


def test_a_host_without_sandbox_exec_refuses_to_run_a_script(tmp_path, monkeypatch):
    monkeypatch.setattr(script_runner, "_SANDBOX_EXEC", str(tmp_path / "missing-sandbox-exec"))
    monkeypatch.setattr(script_runner.shutil, "which", lambda name: None)
    inner = ["/usr/bin/python3", "-I", "harness.py"]
    with pytest.raises(ScriptIsolationUnavailableError) as caught:
        build_script_sandbox_argv(
            inner,
            staging_dir=tmp_path,
            python_executable="/usr/bin/python3",
            platform="darwin",
        )
    assert "sandbox-exec" in str(caught.value)
    assert "refusing unconfined Python execution" in str(caught.value)

    # A named path that cannot be executed is refused the same way.
    with pytest.raises(ScriptIsolationUnavailableError):
        build_script_sandbox_argv(
            inner,
            staging_dir=tmp_path,
            python_executable="/usr/bin/python3",
            platform="darwin",
            sandbox_exec_path=str(tmp_path / "not-executable"),
        )


def test_run_isolated_script_never_falls_back_to_unconfined_python(tmp_path, monkeypatch):
    seen: list[dict[str, Any]] = []

    def refuse(argv, **kwargs):
        seen.append({"argv": list(argv), **kwargs})
        raise ScriptIsolationUnavailableError("this host cannot confine a child")

    monkeypatch.setattr(script_runner, "build_script_sandbox_argv", refuse)
    script_bytes = _writer(_image_bytes("PNG")).encode("utf-8")
    recorder = Recorder()
    with pytest.raises(ScriptIsolationUnavailableError):
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
        )
    assert len(seen) == 1
    assert recorder.payloads == []
    assert _no_outputs(tmp_path / "out")


@pytest.mark.darwin_native
def test_the_generated_profile_denies_by_default_and_widens_nothing(tmp_path):
    staging = tmp_path / "staging"
    inner = ["/usr/bin/python3", "-I", str(staging / "harness.py")]
    argv, backend = build_script_sandbox_argv(
        inner,
        staging_dir=staging,
        python_executable=os.path.realpath(sys.executable),
    )

    assert backend == SANDBOX_BACKEND_MACOS
    assert Path(argv[0]).name == "sandbox-exec"
    assert Path(argv[0]).exists()
    assert argv[1] == "-p"
    profile = argv[2]
    assert argv[3:] == inner

    assert "(version 1)" in profile
    assert "(deny default)" in profile
    assert "(deny network*)" in profile
    assert "(deny process-fork)" in profile
    # Deny-by-default with last-match-wins ordering: every denial follows every allow.
    assert profile.rindex("(deny ") > profile.rindex("(allow ")

    write_rules = [line for line in profile.splitlines() if line.startswith("(allow file-write*")]
    assert len(write_rules) == 1
    staging_real = str(Path(os.path.realpath(staging)))
    assert f'(subpath "{staging_real}/out")' in write_rules[0]
    assert f'(subpath "{staging_real}/tmp")' in write_rules[0]

    # The interpreter may be executed, but no shell or other binary is admitted.
    assert "(allow process-exec (literal" in profile
    assert "/bin/sh" not in profile
    assert "/bin/echo" not in profile
    # No rule grants the whole filesystem, the user's home or the network.
    assert '(subpath "/")' not in profile
    assert "(allow network" not in profile
    assert "(allow mach-lookup" not in profile
    # An interpreter installed under $HOME needs only a metadata stat of each ancestor:
    # $HOME itself is never granted as a readable or writable tree.
    for home in {str(Path.home()), str(Path(os.path.realpath(Path.home())))}:
        assert f'(subpath "{home}")' not in profile
        for line in profile.splitlines():
            if f'"{home}"' in line:
                assert line.startswith("(allow file-read-metadata ")
                assert f'(literal "{home}")' in line


# ---------------------------------------------------------------------------
# Inside the sandbox: no network, no foreign filesystem, no subprocesses
# ---------------------------------------------------------------------------


@pytest.mark.darwin_native
def test_the_confined_child_is_denied_network_filesystem_and_processes(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("top-secret", encoding="utf-8")
    outside_write = tmp_path / "escaped.txt"
    scratch = Path(tempfile.mkdtemp(dir="/tmp", prefix="astrid-probe-"))
    unix_socket = scratch / "probe.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(unix_socket))
    listener.listen(1)
    try:
        job = {
            **JOB,
            "secret_path": str(secret),
            "outside_write_path": str(outside_write),
            "unix_socket_path": str(unix_socket),
        }
        result, recorder = _run(tmp_path, _DENIAL_SCRIPT.replace("@IMAGE@", _literal(_image_bytes("PNG"))), job=job)
    finally:
        listener.close()
        shutil.rmtree(scratch, ignore_errors=True)

    assert result.calls_made == 1
    observations = recorder.payloads[0]["observations"]
    for name in ("tcp_connect", "udp_send", "unix_connect", "read_etc_hosts", "read_secret",
                 "write_outside", "subprocess", "fork"):
        observation = observations[name]
        assert observation["denied"] is True, (name, observation)
        assert observation["ran"] is False, (name, observation)
        assert observation["type"] in {"PermissionError", "OSError"}, (name, observation)
        assert observation["errno"] in {errno.EPERM, errno.EACCES}, (name, observation)

    # Nothing the script tried to reach left a trace on the host.
    assert secret.read_text(encoding="utf-8") == "top-secret"
    assert not outside_write.exists()
    # The image the run legitimately produced is still published.
    assert result.output.path.read_bytes() == _image_bytes("PNG")


# ---------------------------------------------------------------------------
# The child holds no credential
# ---------------------------------------------------------------------------


@pytest.mark.darwin_native
def test_the_confined_child_inherits_no_secret_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_ACCESS_TOKEN", "super-secret-xyz")
    monkeypatch.setenv("FAL_KEY", "secret-fal")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret-aws")
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "project-secret")
    job = {**JOB, "secret_names": ["GOOGLE_CLOUD_ACCESS_TOKEN", "FAL_KEY", "AWS_SECRET_ACCESS_KEY"],
           "secret_values": list(SECRET_VALUES)}

    result, recorder = _run(tmp_path, _ENV_SCRIPT.replace("@IMAGE@", _literal(_image_bytes("PNG"))), job=job)
    report = recorder.payloads[0]

    assert report["secrets_present"] == []
    assert report["leaked_values"] == []
    assert "super-secret-xyz" not in json.dumps(report)
    assert "secret-fal" not in json.dumps(report)
    assert "secret-aws" not in json.dumps(report)
    # No credential-shaped name is inherited at all, whatever it is called.
    assert [name for name in report["names"] if any(
        marker in name for marker in ("TOKEN", "KEY", "SECRET", "PASSWORD"))] == []
    # The child keeps only the harness's own IPC contract and locale.
    assert set(report["names"]) <= {
        "LANG", "LC_ALL", "PYTHONNOUSERSITE", "PYTHONDONTWRITEBYTECODE", "TMPDIR",
        "ASTRID_SCRIPT_IPC_REQ_FD", "ASTRID_SCRIPT_IPC_RESP_FD", "ASTRID_SCRIPT_OUTPUT_PATH",
        "ASTRID_SCRIPT_MAX_OUTPUT_BYTES", "ASTRID_SCRIPT_PATH", "ASTRID_SCRIPT_JOB_PATH",
    }
    assert result.output.sha256 == _digest(_image_bytes("PNG"))


# ---------------------------------------------------------------------------
# Resource bounds
# ---------------------------------------------------------------------------


@pytest.mark.darwin_native
def test_a_second_post_call_is_refused_and_the_handler_ran_once(tmp_path):
    script_bytes = _POST_LIMIT_SCRIPT.replace("@IMAGE@", _literal(_image_bytes("PNG"))).encode("utf-8")
    recorder = Recorder()
    with pytest.raises(ScriptPostLimitError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
            limits=ScriptResourceLimits(max_calls=1),
        )
    assert "post" in str(caught.value)
    assert recorder.payloads == [{"call": 1}]  # the budget is spent once, never twice
    assert _no_outputs(tmp_path / "out")


@pytest.mark.darwin_native
def test_a_sleeping_script_is_killed_at_its_wall_clock_budget(tmp_path):
    script_bytes = _SLEEP_SCRIPT.encode("utf-8")
    recorder = Recorder()
    with pytest.raises(ScriptExecutionError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
            limits=ScriptResourceLimits(timeout_s=0.5),
        )
    assert "timed out" in str(caught.value)
    assert recorder.payloads == []
    assert _no_outputs(tmp_path / "out")


# ---------------------------------------------------------------------------
# Only a validated image may be published
# ---------------------------------------------------------------------------


@pytest.mark.darwin_native
@pytest.mark.parametrize(
    ("data", "fragment"),
    [
        (b"", "produced no output"),
        (b"plain text, definitely not an image\n", "unsupported or unrecognised image format"),
        (b"\x89PNG\r\n\x1a\n\x00\x00", "truncated PNG chunk header"),
        (b"RIFF\x10\x00\x00\x00WEBP", "WebP RIFF size does not match the file"),
        (b"\xff\xd8\xff\xe0\x00\x10JFIF", "JPEG has no EOI marker"),
    ],
)
def test_invalid_output_is_refused_without_publishing_anything(tmp_path, data, fragment):
    script_bytes = _writer(data).encode("utf-8")
    recorder = Recorder()
    with pytest.raises(ScriptOutputValidationError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
            limits=ScriptResourceLimits(max_output_bytes=1024),
        )
    assert fragment in str(caught.value)
    assert _no_outputs(tmp_path / "out")


@pytest.mark.darwin_native
def test_trailing_garbage_after_a_valid_image_is_refused(tmp_path):
    png = _image_bytes("PNG")
    script_bytes = _writer(png + b"garbage after the image").encode("utf-8")
    recorder = Recorder()
    with pytest.raises(ScriptOutputValidationError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
        )
    assert "after PNG IEND" in str(caught.value)
    assert _no_outputs(tmp_path / "out")


@pytest.mark.darwin_native
def test_output_larger_than_the_limit_is_refused(tmp_path):
    script_bytes = _RAW_WRITE_SCRIPT.encode("utf-8")
    recorder = Recorder()
    with pytest.raises(ScriptOutputValidationError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job={**JOB, "oversize": 1025},
            post_handler=recorder,
            output_dir=tmp_path / "out",
            limits=ScriptResourceLimits(max_output_bytes=1024),
        )
    assert "exceeds 1024 bytes" in str(caught.value)
    assert _no_outputs(tmp_path / "out")


@pytest.mark.darwin_native
@pytest.mark.parametrize(
    ("limits", "fragment"),
    [
        (ScriptResourceLimits(max_width=4, max_height=4), "dimensions 6x4 outside 1..4x1..4"),
        (ScriptResourceLimits(max_width=6, max_height=3), "dimensions 6x4 outside 1..6x1..3"),
    ],
)
def test_output_dimensions_beyond_the_limit_are_refused(tmp_path, limits, fragment):
    script_bytes = _writer(_image_bytes("PNG", (6, 4))).encode("utf-8")
    recorder = Recorder()
    with pytest.raises(ScriptOutputValidationError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
            limits=limits,
        )
    assert fragment in str(caught.value)
    assert _no_outputs(tmp_path / "out")


@pytest.mark.darwin_native
def test_a_script_that_crashes_is_reported_as_an_execution_error(tmp_path):
    script_bytes = b"def generate(job, post, out):\n    raise RuntimeError('boom')\n"
    recorder = Recorder()
    with pytest.raises(ScriptExecutionError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
        )
    assert "status 1" in str(caught.value)
    assert _no_outputs(tmp_path / "out")


# ---------------------------------------------------------------------------
# Decompression bombs and staging growth are stopped before they cost anything
# ---------------------------------------------------------------------------


def _png_chunk(kind: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + kind + body + struct.pack(">I", zlib.crc32(kind + body) & 0xFFFFFFFF)


def _png_with_stream(width: int, height: int, compressed: bytes, *, color_type: int = 2, depth: int = 8) -> bytes:
    header = struct.pack(">IIBBBBB", width, height, depth, color_type, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", header)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _deflated_zeros(total_bytes: int) -> bytes:
    """A valid zlib stream that inflates to ``total_bytes`` zeros while staying a few hundred KiB."""
    compressor = zlib.compressobj(9)
    block = b"\x00" * (1 << 20)
    parts = [compressor.compress(block) for _ in range(total_bytes >> 20)]
    parts.append(compressor.flush())
    return b"".join(parts)


class _NoInflation:
    """Stands in for ``zlib`` inside the validator: any attempt to inflate fails the test."""

    crc32 = staticmethod(zlib.crc32)
    error = zlib.error

    @staticmethod
    def decompressobj(*args, **kwargs):
        raise AssertionError("the PNG pixel stream was inflated before its header was refused")


@pytest.mark.parametrize(
    ("width", "height", "fragment"),
    [
        (100_000, 100_000, "dimensions 100000x100000 outside"),
        (8192, 8192, "would inflate to"),
    ],
)
def test_a_png_header_promising_a_decompression_bomb_is_refused_before_inflation(
    monkeypatch, width, height, fragment
):
    bomb = _png_with_stream(width, height, _deflated_zeros(300 << 20))
    assert len(bomb) < 2 << 20  # a few hundred KiB on the wire, 300 MiB once inflated
    monkeypatch.setattr(script_runner, "zlib", _NoInflation)

    with pytest.raises(ScriptOutputValidationError) as caught:
        script_runner.validate_image_bytes(bomb)
    assert fragment in str(caught.value)


@pytest.mark.darwin_native
@pytest.mark.parametrize(
    ("width", "height", "fragment"),
    [
        (100_000, 100_000, "dimensions 100000x100000 outside"),
        (8192, 8192, "would inflate to"),
    ],
)
def test_a_confined_script_publishing_a_decompression_bomb_is_refused_before_inflation(
    tmp_path, monkeypatch, width, height, fragment
):
    bomb = _png_with_stream(width, height, _deflated_zeros(300 << 20))
    monkeypatch.setattr(script_runner, "zlib", _NoInflation)
    script_bytes = _writer(bomb).encode("utf-8")
    with pytest.raises(ScriptOutputValidationError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=Recorder(),
            output_dir=tmp_path / "out",
        )
    assert fragment in str(caught.value)
    assert _no_outputs(tmp_path / "out")


def test_a_small_png_header_over_a_300_mib_pixel_stream_is_never_inflated_past_its_promise():
    bomb = _png_with_stream(6, 4, _deflated_zeros(300 << 20))
    started = time.monotonic()
    with pytest.raises(ScriptOutputValidationError) as caught:
        script_runner.validate_image_bytes(bomb)
    assert "pixel stream does not match its dimensions" in str(caught.value)
    assert time.monotonic() - started < 5


@pytest.mark.darwin_native
def test_a_confined_script_publishing_a_mismatched_pixel_stream_is_refused(tmp_path):
    bomb = _png_with_stream(6, 4, _deflated_zeros(300 << 20))
    script_bytes = _writer(bomb).encode("utf-8")
    with pytest.raises(ScriptOutputValidationError):
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=Recorder(),
            output_dir=tmp_path / "out",
        )
    assert _no_outputs(tmp_path / "out")


_STAGING_GROWTH_SCRIPT = """
import os, time

def generate(job, post, out):
    # Every file stays under the per-file ceiling; only the aggregate is excessive.
    for index in range(job["files"]):
        with open(os.path.join(os.environ["TMPDIR"], "chunk-%d" % index), "wb") as handle:
            handle.write(b"x" * job["chunk"])
    time.sleep(30)
"""


@pytest.mark.darwin_native
def test_aggregate_staging_growth_beyond_the_budget_is_killed_by_the_watchdog(tmp_path):
    limits = ScriptResourceLimits(max_output_bytes=8 << 20, timeout_s=60)
    chunk = limits.max_output_bytes
    allowance = limits.max_output_bytes + script_runner._STAGING_SLACK_BYTES
    files = allowance // chunk + 2  # clearly beyond the allowance in aggregate
    script_bytes = _STAGING_GROWTH_SCRIPT.encode("utf-8")
    started = time.monotonic()
    with pytest.raises(ScriptOutputValidationError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job={**JOB, "files": files, "chunk": chunk},
            post_handler=Recorder(),
            output_dir=tmp_path / "out",
            limits=limits,
        )
    assert "staged more than its allowance" in str(caught.value)
    # The watchdog acted at once; the 30 second sleep and the 60 second budget were never reached.
    assert time.monotonic() - started < 20
    assert _no_outputs(tmp_path / "out")


# ---------------------------------------------------------------------------
# A forced termination of the runner leaves no child behind
# ---------------------------------------------------------------------------

_DRIVER = textwrap.dedent(
    """
    import hashlib, json, os, sys, threading
    from pathlib import Path
    from astrid.core.execution.script_runner import ScriptResourceLimits, run_isolated_script
    from astrid.sdk import host_bootstrap

    admission_file = Path(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] else None
    if admission_file is not None:
        class _SupervisedCustodyPeer:
            phase = "running"
            _lock = threading.Lock()
            def admit(self, pid, parent_pid, start_sec, start_usec, *, process=None, scope=False):
                admission_file.write_text(json.dumps({
                    "pid": pid, "parent_pid": parent_pid,
                    "start_sec": start_sec, "start_usec": start_usec,
                    "scope": bool(scope), "gated": bool(getattr(process, "_astrid_scope_gated", False)),
                }), encoding="utf-8")
            def report_wait(self, process):
                pass
        host_bootstrap._DARWIN_CUSTODY_PEER = _SupervisedCustodyPeer()

    source = b"import time\\ndef generate(job, post, out):\\n    time.sleep(120)\\n"
    run_isolated_script(
        script_bytes=source,
        expected_script_sha256=hashlib.sha256(source).hexdigest(),
        job={"prompt": "p"},
        post_handler=lambda payload: {},
        output_dir=sys.argv[1],
        limits=ScriptResourceLimits(timeout_s=float(sys.argv[2])),
    )
    """
)


def _children_of(pid: int) -> list[int]:
    completed = subprocess.run(["/usr/bin/pgrep", "-P", str(pid)], capture_output=True, text=True, check=False)
    return [int(token) for token in completed.stdout.split()]


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie awaiting its reaper no longer runs anything.
    state = subprocess.run(["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return bool(state.stdout.strip()) and not state.stdout.strip().startswith("Z")


def _wait_gone(pids: list[int], seconds: float = 10.0) -> list[int]:
    deadline = time.monotonic() + seconds
    alive = [pid for pid in pids if _pid_alive(pid)]
    while alive and time.monotonic() < deadline:
        time.sleep(0.1)
        alive = [pid for pid in alive if _pid_alive(pid)]
    return alive


def _start_driver(
    tmp_path: Path, timeout_s: float, *, admission_file: Path | None = None
) -> tuple[subprocess.Popen[bytes], list[int]]:
    repo = Path(__file__).resolve().parents[1]
    driver = subprocess.Popen(
        [sys.executable, "-c", _DRIVER, str(tmp_path / "out"), str(timeout_s),
         str(admission_file) if admission_file is not None else ""],
        cwd=repo,
        env={**os.environ, "PYTHONPATH": os.pathsep.join(filter(None, [str(repo), os.environ.get("PYTHONPATH", "")]))},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,  # the driver leads its own process group, as an executor does
    )
    deadline = time.monotonic() + 30
    children: list[int] = []
    while time.monotonic() < deadline and driver.poll() is None:
        children = _children_of(driver.pid)
        if children and (admission_file is None or admission_file.is_file()):
            break
        time.sleep(0.1)
    if not children or (admission_file is not None and not admission_file.is_file()):
        driver.kill()
        driver.wait()
        pytest.fail("the runner never admitted and started a confined child")
    return driver, children


@pytest.mark.darwin_native
def test_forced_termination_of_the_runner_leaves_no_surviving_child(tmp_path):
    """Bind a Darwin custody peer, prove supervised admission of the confined child PID, then kill ONLY host PID."""
    admission_file = tmp_path / "custody-admission.json"
    driver, children = _start_driver(tmp_path, timeout_s=120, admission_file=admission_file)
    admitted = json.loads(admission_file.read_text(encoding="utf-8"))
    admitted_pid = int(admitted["pid"])
    try:
        # Proof that spawn_for_host went through Runtime's Darwin foreground scope gate:
        assert admitted["scope"] is True
        assert admitted["gated"] is True
        assert admitted["parent_pid"] == driver.pid
        assert admitted_pid in children
        assert _pid_alive(admitted_pid)
        assert os.getpgid(admitted_pid) != driver.pid
        os.kill(driver.pid, signal.SIGKILL)  # host-only death: no cleanup code in driver can run
        driver.wait(timeout=10)
        assert _wait_gone([admitted_pid, *children]) == []
    finally:
        if driver.poll() is None:
            os.kill(driver.pid, signal.SIGKILL)
            driver.wait()
        for pid in {admitted_pid, *children}:
            if _pid_alive(pid):
                os.kill(pid, signal.SIGKILL)


@pytest.mark.darwin_native
def test_a_runner_that_gives_up_reaps_its_child(tmp_path):
    driver, children = _start_driver(tmp_path, timeout_s=1)
    try:
        assert driver.wait(timeout=30) != 0  # the wall-clock budget ended the run with an error
        assert _wait_gone(children) == []
    finally:
        if driver.poll() is None:
            os.killpg(driver.pid, signal.SIGKILL)
            driver.wait()
        for pid in children:
            if _pid_alive(pid):
                os.kill(pid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# Cancellation: a cancelled run launches nothing and never reaches the handler
# ---------------------------------------------------------------------------


@pytest.mark.darwin_native
def test_a_run_cancelled_before_launch_starts_no_child_and_publishes_nothing(tmp_path):
    script_bytes = _POST_SCRIPT.encode("utf-8")
    recorder = Recorder()
    with pytest.raises(HostCancelled) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
            cancelled=lambda: True,
        )
    assert "cancelled" in str(caught.value)
    assert recorder.payloads == []
    assert _no_outputs(tmp_path / "out")


@pytest.mark.darwin_native
def test_a_run_cancelled_after_launch_never_reaches_the_post_handler(tmp_path):
    calls = []

    def cancelled_after_launch() -> bool:
        calls.append(None)
        return len(calls) > 1  # the pre-launch check passes; everything after it is cancelled

    script_bytes = _POST_SCRIPT.replace("@IMAGE@", _literal(_image_bytes("PNG"))).encode("utf-8")
    recorder = Recorder()
    with pytest.raises(HostCancelled) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=recorder,
            output_dir=tmp_path / "out",
            cancelled=cancelled_after_launch,
        )
    assert "cancelled" in str(caught.value)
    assert recorder.payloads == []
    assert _no_outputs(tmp_path / "out")


# ---------------------------------------------------------------------------
# Monitoring that cannot run fails closed
# ---------------------------------------------------------------------------


class _LiveProcess:
    """A child that is still running and records whether the watchdog killed it."""

    pid = 4_000_000

    def __init__(self) -> None:
        self.killed = False

    def poll(self) -> None:
        return None

    def kill(self) -> None:
        self.killed = True


def test_unavailable_rss_monitoring_fails_closed_on_the_second_blind_sample(tmp_path, monkeypatch):
    monkeypatch.setattr(script_runner, "_rss_mb", lambda pid: None)
    process = _LiveProcess()
    watchdog = script_runner._Watchdog(process, tmp_path, ScriptResourceLimits())
    assert watchdog.check(sample_memory=True) is False  # one missed sample is tolerated
    assert watchdog.failure is None and process.killed is False
    assert watchdog.check(sample_memory=True) is True
    assert process.killed is True
    assert isinstance(watchdog.failure, ScriptExecutionError)
    assert "memory monitoring unavailable" in str(watchdog.failure)


def test_unobservable_staging_fails_closed_and_kills_the_child(tmp_path, monkeypatch):
    def unreadable(roots, files):
        raise PermissionError(errno.EACCES, "staging is not readable")

    monkeypatch.setattr(script_runner, "_rss_mb", lambda pid: 1.0)
    monkeypatch.setattr(script_runner, "_staged_usage", unreadable)
    process = _LiveProcess()
    watchdog = script_runner._Watchdog(process, tmp_path, ScriptResourceLimits())
    assert watchdog.check(sample_memory=True) is True
    assert process.killed is True
    assert isinstance(watchdog.failure, ScriptExecutionError)
    assert "staging monitoring unavailable" in str(watchdog.failure)


def test_a_transient_staging_error_is_tolerated_once_then_fails_closed(tmp_path, monkeypatch):
    def flaky(roots, files):
        raise OSError(errno.EIO, "transient")

    monkeypatch.setattr(script_runner, "_rss_mb", lambda pid: 1.0)
    monkeypatch.setattr(script_runner, "_staged_usage", flaky)
    process = _LiveProcess()
    watchdog = script_runner._Watchdog(process, tmp_path, ScriptResourceLimits())
    assert watchdog.check(sample_memory=True) is False
    assert watchdog.check(sample_memory=True) is True
    assert process.killed is True
    assert "staging monitoring unavailable" in str(watchdog.failure)


@pytest.mark.darwin_native
def test_a_live_run_whose_memory_cannot_be_measured_is_killed_rather_than_left_unobserved(tmp_path, monkeypatch):
    monkeypatch.setattr(script_runner, "_rss_mb", lambda pid: None)
    script_bytes = _SLEEP_SCRIPT.encode("utf-8")
    started = time.monotonic()
    with pytest.raises(ScriptExecutionError) as caught:
        run_isolated_script(
            script_bytes=script_bytes,
            expected_script_sha256=_digest(script_bytes),
            job=JOB,
            post_handler=Recorder(),
            output_dir=tmp_path / "out",
            limits=ScriptResourceLimits(timeout_s=60),
        )
    assert "memory monitoring unavailable" in str(caught.value)
    assert time.monotonic() - started < 30
    assert _no_outputs(tmp_path / "out")


# ---------------------------------------------------------------------------
# The interpreter's install tree is not readable data
# ---------------------------------------------------------------------------


def test_the_interpreter_grant_is_its_stdlib_only_never_its_install_prefix():
    real_python = Path(os.path.realpath(sys.executable))
    subpaths, literals = script_runner._interpreter_read_roots(real_python)
    assert subpaths, "the standard library must be granted"
    for root in subpaths:
        # No grant contains the executable's directory, its prefix or any sibling of either.
        assert not real_python.is_relative_to(root), (root, real_python)
        assert root not in real_python.parents
        assert (root / "os.py").is_file() or (root / "lib-dynload").is_dir()
    for literal in literals:
        assert literal.is_file()


@pytest.mark.darwin_native
def test_sibling_data_beside_the_interpreter_is_denied_inside_the_confined_child(tmp_path):
    real_python = Path(os.path.realpath(sys.executable))
    subpaths, literals = script_runner._interpreter_read_roots(real_python)
    granted = (*subpaths, *literals, real_python)
    prefix = real_python.parent.parent
    assert prefix not in subpaths and prefix not in literals
    argv, _backend = build_script_sandbox_argv(
        ["/usr/bin/python3", "-I", str(tmp_path / "staging" / "harness.py")],
        staging_dir=tmp_path / "staging", python_executable=str(real_python),
    )
    assert f'(allow file-read* (subpath "{prefix}"))' not in argv[2]
    # A deterministic readable file outside every grant, plus a real one beside the interpreter when it has any.
    secret = tmp_path / "sibling-secret.txt"
    secret.write_text("sibling secret")
    probes = [secret]
    real_sibling = next(
        (
            Path(root) / name
            for root, _dirs, names in os.walk(prefix)
            for name in names
            if not any(Path(root, name).is_relative_to(grant) for grant in subpaths)
            and Path(root, name) not in granted
            and os.access(Path(root, name), os.R_OK)
        ),
        None,
    )
    if real_sibling is not None:
        probes.append(real_sibling)
    for index, sibling in enumerate(probes):
        run_dir = tmp_path / f"probe-{index}"
        run_dir.mkdir()
        job = {**JOB, "secret_path": str(sibling), "outside_write_path": str(run_dir / "escaped.txt"),
               "unix_socket_path": str(run_dir / "unrelated.sock")}
        result, recorder = _run(run_dir, _DENIAL_SCRIPT.replace("@IMAGE@", _literal(_image_bytes("PNG"))), job=job)
        observation = recorder.payloads[0]["observations"]["read_secret"]
        assert observation["denied"] is True and observation["ran"] is False, (sibling, observation)
        assert result.output.path.read_bytes() == _image_bytes("PNG")
