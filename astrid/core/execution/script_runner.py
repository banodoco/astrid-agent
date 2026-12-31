"""Run one untrusted ``generate(job, post, out)`` script under OS confinement.

The script is data: its bytes are pinned by SHA-256, copied into a private
staging directory and executed by a stripped-down Python child inside a
macOS Seatbelt profile that denies network, process creation and filesystem
access outside the interpreter runtime and the staging directory.  The child
holds no credentials: it talks to the trusted parent over two anonymous pipes,
and every ``post(...)`` is executed by the parent's ``post_handler``.  The only
artifact the child can hand back is image bytes, which the parent validates
before copying them to ``output_dir``.

There is deliberately no unconfined fallback.  When OS confinement is not
available the runner raises :class:`ScriptIsolationUnavailableError`.

The wall-clock budget (``ScriptResourceLimits.timeout_s``) bounds the script;
time the parent spends inside ``post_handler`` (a trusted, possibly slow
provider call during which the child is blocked) is not charged to it.
"""

from __future__ import annotations

import ast
import functools
import hashlib
import json
import os
import select
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Mapping

from astrid.core.execution import task_scope
from astrid.core.execution.host_errors import HostCancelled, HostError

__all__ = [
    "ScriptExecutionError",
    "ScriptIntegrityError",
    "ScriptIsolationUnavailableError",
    "ScriptOutputValidationError",
    "ScriptPostLimitError",
    "ScriptResourceLimits",
    "ScriptRunResult",
    "ScriptRunnerError",
    "ValidatedImageOutput",
    "build_script_sandbox_argv",
    "run_isolated_script",
    "validate_image_bytes",
]

SANDBOX_BACKEND_MACOS = "macos-sandbox-exec"
_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_POLL_SECONDS = 0.25
_WATCHDOG_POLL_SECONDS = 0.2
_STDERR_TAIL_BYTES = 2048
_PIPE_BUFFER_BYTES = 1 << 20
#: Slack over ``max_output_bytes`` for everything else a script may stage.
_STAGING_SLACK_BYTES = 16 * 1024 * 1024
#: Entry-count ceiling for ``staging/out`` and ``staging/tmp`` together.
_MAX_STAGED_ENTRIES = 4096
#: Decoded-pixel ceiling for every accepted image, whatever the width/height limits.
_MAX_IMAGE_PIXELS = 67_108_864
#: Inflated PNG scanline bytes are never allowed to exceed this.
_MAX_DECODED_BYTES = 128 * 1024 * 1024


class ScriptRunnerError(HostError):
    """Base class for every script-runner failure."""


class ScriptIsolationUnavailableError(ScriptRunnerError):
    """OS confinement is unavailable; the script was not started."""


class ScriptIntegrityError(ScriptRunnerError):
    """The script bytes do not match the pinned digest or are not a script."""


class ScriptExecutionError(ScriptRunnerError):
    """The child failed, timed out, crashed or broke the IPC protocol."""


class ScriptPostLimitError(ScriptRunnerError):
    """The script called ``post(...)`` more often than allowed."""


class ScriptOutputValidationError(ScriptRunnerError):
    """The staged output is not an acceptable image."""


@dataclass(frozen=True)
class ScriptResourceLimits:
    timeout_s: float = 120.0
    max_memory_mb: int = 512
    max_output_bytes: int = 67_108_864
    max_calls: int = 1
    max_width: int = 8192
    max_height: int = 8192
    max_ipc_payload_bytes: int = 4_194_304
    max_ipc_response_bytes: int = 33_554_432


@dataclass(frozen=True)
class ValidatedImageOutput:
    path: Path
    mime_type: str
    extension: str
    width: int
    height: int
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class ScriptRunResult:
    script_sha256: str
    output: ValidatedImageOutput
    calls_made: int
    duration_ms: int
    sandbox_backend: str
    child_pid: int
    returncode: int


# --------------------------------------------------------------------------
# Image validation
# --------------------------------------------------------------------------

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# colour type -> (allowed bit depths, samples per pixel)
_PNG_COLOR_TYPES: dict[int, tuple[frozenset[int], int]] = {
    0: (frozenset({1, 2, 4, 8, 16}), 1),
    2: (frozenset({8, 16}), 3),
    3: (frozenset({1, 2, 4, 8}), 1),
    4: (frozenset({8, 16}), 2),
    6: (frozenset({8, 16}), 4),
}
_JPEG_SOF_MARKERS = frozenset({0xC0, 0xC1, 0xC2})
_JPEG_STANDALONE = frozenset({0x01, *range(0xD0, 0xD8)})


def _invalid(reason: str) -> ScriptOutputValidationError:
    return ScriptOutputValidationError(f"script output is not a valid image: {reason}")


def _check_dimensions(width: int, height: int, max_width: int, max_height: int) -> None:
    """Reject out-of-range dimensions straight from a header, before any decoding."""
    if not (1 <= width <= max_width and 1 <= height <= max_height):
        raise _invalid(f"dimensions {width}x{height} outside 1..{max_width}x1..{max_height}")
    if width * height > _MAX_IMAGE_PIXELS:
        raise _invalid(f"{width}x{height} exceeds {_MAX_IMAGE_PIXELS} pixels")


def _png_rows_bytes(width: int, height: int, bits_per_pixel: int, interlace: int) -> int:
    def pass_bytes(w: int, h: int) -> int:
        return h * (1 + (w * bits_per_pixel + 7) // 8) if w and h else 0

    if interlace == 0:
        return pass_bytes(width, height)
    # Adam7: (x origin, y origin, x step, y step)
    total = 0
    for x0, y0, dx, dy in ((0, 0, 8, 8), (4, 0, 8, 8), (0, 4, 4, 8), (2, 0, 4, 4), (0, 2, 2, 4), (1, 0, 2, 2), (0, 1, 1, 2)):
        total += pass_bytes((width - x0 + dx - 1) // dx, (height - y0 + dy - 1) // dy)
    return total


def _parse_png(data: bytes, max_width: int, max_height: int) -> tuple[int, int]:
    pos = len(_PNG_SIGNATURE)
    size = len(data)
    width = height = bits_per_pixel = interlace = -1
    expected = 0
    color_type = -1
    idat: list[bytes] = []
    seen_plte = False
    first = True
    ended = False
    while pos < size:
        if ended:
            raise _invalid("data after PNG IEND")
        if pos + 8 > size:
            raise _invalid("truncated PNG chunk header")
        length = struct.unpack(">I", data[pos : pos + 4])[0]
        ctype = data[pos + 4 : pos + 8]
        end = pos + 8 + length + 4
        if length > 0x7FFFFFFF or end > size:
            raise _invalid("truncated PNG chunk")
        body = data[pos + 8 : pos + 8 + length]
        if zlib.crc32(ctype + body) & 0xFFFFFFFF != struct.unpack(">I", data[end - 4 : end])[0]:
            raise _invalid("PNG chunk CRC mismatch")
        if first:
            if ctype != b"IHDR" or length != 13:
                raise _invalid("PNG does not start with IHDR")
            width, height, depth, color_type, compression, flt, interlace = struct.unpack(">IIBBBBB", body)
            allowed = _PNG_COLOR_TYPES.get(color_type)
            if allowed is None or depth not in allowed[0] or compression != 0 or flt != 0 or interlace not in (0, 1):
                raise _invalid("unsupported PNG header")
            bits_per_pixel = depth * allowed[1]
            # Dimensions are judged from IHDR alone, before any IDAT is inflated.
            _check_dimensions(width, height, max_width, max_height)
            expected = _png_rows_bytes(width, height, bits_per_pixel, interlace)
            ceiling = min(max_width * max_height * 8 + 8 * max_height, _MAX_DECODED_BYTES)
            if expected > ceiling:
                raise _invalid(f"PNG would inflate to {expected} bytes, above the {ceiling} byte ceiling")
            first = False
        elif ctype == b"IHDR":
            raise _invalid("duplicate PNG IHDR")
        elif ctype == b"PLTE":
            seen_plte = True
        elif ctype == b"IDAT":
            idat.append(body)
        elif ctype == b"IEND":
            if length != 0:
                raise _invalid("PNG IEND carries data")
            ended = True
        pos = end
    if first or not ended:
        raise _invalid("PNG has no IEND")
    if color_type == 3 and not seen_plte:
        raise _invalid("indexed PNG has no palette")
    inflater = zlib.decompressobj()
    try:
        # Never inflate more than one byte past the size the header promises.
        raw = inflater.decompress(b"".join(idat), expected + 1)
    except zlib.error as exc:
        raise _invalid(f"PNG pixel stream is corrupt ({exc})") from exc
    if len(raw) != expected or not inflater.eof or inflater.unconsumed_tail or inflater.unused_data:
        raise _invalid("PNG pixel stream does not match its dimensions")
    return width, height


def _parse_jpeg(data: bytes, max_width: int, max_height: int) -> tuple[int, int]:
    size = len(data)
    if size < 4 or data[-2:] != b"\xff\xd9":
        raise _invalid("JPEG has no EOI marker")
    pos = 2
    dims: tuple[int, int] | None = None
    scans = 0
    while True:
        if pos + 2 > size or data[pos] != 0xFF:
            raise _invalid("malformed JPEG marker stream")
        marker = data[pos + 1]
        if marker == 0xFF:  # fill byte
            pos += 1
            continue
        pos += 2
        if marker == 0xD9:
            if pos != size:
                raise _invalid("data after JPEG EOI")
            break
        if marker in _JPEG_STANDALONE:
            continue
        if pos + 2 > size:
            raise _invalid("truncated JPEG segment")
        seglen = struct.unpack(">H", data[pos : pos + 2])[0]
        if seglen < 2 or pos + seglen > size:
            raise _invalid("truncated JPEG segment")
        if marker in _JPEG_SOF_MARKERS:
            if dims is not None or seglen < 8:
                raise _invalid("malformed JPEG frame header")
            precision, height, width = struct.unpack(">BHH", data[pos + 2 : pos + 7])
            if precision != 8 or not data[pos + 7]:
                raise _invalid("unsupported JPEG frame header")
            _check_dimensions(width, height, max_width, max_height)
            dims = (width, height)
        elif 0xC3 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            raise _invalid("unsupported JPEG coding process")
        pos += seglen
        if marker == 0xDA:
            if dims is None:
                raise _invalid("JPEG scan before frame header")
            scans += 1
            # Skip entropy-coded data up to the next real marker.
            while True:
                nxt = data.find(b"\xff", pos)
                if nxt < 0 or nxt + 1 >= size:
                    raise _invalid("JPEG scan data is truncated")
                code = data[nxt + 1]
                if code == 0x00 or 0xD0 <= code <= 0xD7 or code == 0xFF:
                    pos = nxt + 1 if code == 0xFF else nxt + 2
                    continue
                pos = nxt
                break
    if dims is None or not scans:
        raise _invalid("JPEG has no image data")
    return dims


def _parse_webp(data: bytes, max_width: int, max_height: int) -> tuple[int, int]:
    size = len(data)
    if size < 20 or struct.unpack("<I", data[4:8])[0] + 8 != size:
        raise _invalid("WebP RIFF size does not match the file")
    pos = 12
    dims: tuple[int, int] | None = None
    canvas: tuple[int, int] | None = None
    has_image = False
    while pos < size:
        if pos + 8 > size:
            raise _invalid("truncated WebP chunk header")
        fourcc = data[pos : pos + 4]
        length = struct.unpack("<I", data[pos + 4 : pos + 8])[0]
        body_end = pos + 8 + length
        if body_end > size:
            raise _invalid("truncated WebP chunk")
        body = data[pos + 8 : body_end]
        if fourcc == b"VP8X":
            if pos != 12 or length < 10:
                raise _invalid("malformed WebP VP8X chunk")
            canvas = (
                int.from_bytes(body[4:7], "little") + 1,
                int.from_bytes(body[7:10], "little") + 1,
            )
            _check_dimensions(*canvas, max_width, max_height)
        elif fourcc == b"VP8 ":
            if length < 10 or body[3:6] != b"\x9d\x01\x2a" or body[0] & 1:
                raise _invalid("malformed WebP VP8 chunk")
            dims = (struct.unpack("<H", body[6:8])[0] & 0x3FFF, struct.unpack("<H", body[8:10])[0] & 0x3FFF)
            _check_dimensions(*dims, max_width, max_height)
            has_image = True
        elif fourcc == b"VP8L":
            if length < 5 or body[0] != 0x2F:
                raise _invalid("malformed WebP VP8L chunk")
            bits = int.from_bytes(body[1:5], "little")
            dims = ((bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1)
            _check_dimensions(*dims, max_width, max_height)
            has_image = True
        elif fourcc == b"ANMF":
            has_image = True
        pos = body_end + (length & 1)
        if pos > size:
            raise _invalid("truncated WebP chunk padding")
    if not has_image:
        raise _invalid("WebP has no image data")
    result = canvas or dims
    if result is None or (canvas and dims and canvas != dims):
        raise _invalid("WebP canvas and bitstream dimensions disagree")
    return result


# PIL format name -> (mime type, extension, strict header/structure parser)
_FORMATS: dict[str, tuple[str, str, Callable[[bytes, int, int], tuple[int, int]]]] = {
    "PNG": ("image/png", ".png", _parse_png),
    "JPEG": ("image/jpeg", ".jpg", _parse_jpeg),
    "WEBP": ("image/webp", ".webp", _parse_webp),
}


def _sniff(data: bytes) -> str:
    if data.startswith(_PNG_SIGNATURE):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "WEBP"
    raise _invalid("unsupported or unrecognised image format")


def _pil_decode(data: bytes, fmt: str, width: int, height: int) -> None:
    """Fully decode with Pillow when it is installed; the parsers above stay authoritative."""
    try:
        from PIL import Image
    except ImportError:
        return
    previous_limit = Image.MAX_IMAGE_PIXELS
    # Pillow warns at the limit and refuses at twice it: never trust a laxer ambient value.
    Image.MAX_IMAGE_PIXELS = min(previous_limit or _MAX_IMAGE_PIXELS, _MAX_IMAGE_PIXELS)
    try:
        with Image.open(BytesIO(data), formats=[fmt]) as image:
            if image.format != fmt or image.size != (width, height):
                raise _invalid("decoded image disagrees with its header")
            image.load()
    except ScriptOutputValidationError:
        raise
    except Exception as exc:  # PIL raises many unrelated types for corrupt input
        raise _invalid(f"image failed to decode ({type(exc).__name__})") from exc
    finally:
        Image.MAX_IMAGE_PIXELS = previous_limit


def validate_image_bytes(
    data: bytes,
    *,
    max_bytes: int = 67_108_864,
    max_width: int = 8192,
    max_height: int = 8192,
) -> tuple[str, str, int, int]:
    """Strictly validate PNG/JPEG/WebP bytes; return ``(mime, extension, width, height)``."""
    if not data:
        raise _invalid("output is empty")
    if len(data) > max_bytes:
        raise _invalid(f"output exceeds {max_bytes} bytes")
    fmt = _sniff(data)
    mime, extension, parser = _FORMATS[fmt]
    # Each parser judges dimensions from the header before it inflates or decodes anything.
    width, height = parser(data, max_width, max_height)
    _pil_decode(data, fmt, width, height)
    return mime, extension, width, height


# --------------------------------------------------------------------------
# OS confinement
# --------------------------------------------------------------------------

# macOS system runtime every interpreter needs; nothing else is read wholesale.
_RUNTIME_READ_PATHS = (
    "/usr/lib",
    "/System/Library",
    "/private/var/db/dyld",
)
# Directories that are never a plausible interpreter library: granting one would
# expose unrelated software, other users' data or the owner's home.
_BROAD_ROOTS = frozenset(
    Path(p)
    for p in (
        "/", "/usr", "/usr/local", "/opt", "/opt/homebrew", "/Library", "/Users", "/Applications",
        "/System", "/private", "/private/var", "/private/tmp", "/var", "/tmp", "/home", "/Volumes",
    )
)
_RUNTIME_READ_LITERALS = ("/dev/null", "/dev/urandom", "/dev/random")
# Asked of the target interpreter itself (``-I -S``), so the profile names what
# it will really open instead of guessing from the directory layout.
_RUNTIME_PROBE = (
    "import json, sys, sysconfig\n"
    "var = sysconfig.get_config_var\n"
    "print(json.dumps({'stdlib': sysconfig.get_path('stdlib'), 'platstdlib': sysconfig.get_path('platstdlib'),"
    " 'libdir': var('LIBDIR'), 'ldlibrary': var('LDLIBRARY'),"
    " 'framework_prefix': var('PYTHONFRAMEWORKPREFIX')}))\n"
)


def _sbpl(path: str | Path) -> str:
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _is_broad_root(root: Path) -> bool:
    home = Path(os.path.realpath(Path.home()))
    return (
        root in _BROAD_ROOTS
        or len(root.parts) <= 2
        or root.parent in _BROAD_ROOTS
        or root.parent == home
        or home.is_relative_to(root)
    )


@functools.lru_cache(maxsize=16)
def _interpreter_read_roots(real_python: Path) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
    """Return ``(subpaths, literals)`` the interpreter needs to read, verified.

    Only the standard-library directory (and a platform stdlib that holds
    ``lib-dynload``) is granted as a subtree, and the shared ``libpython`` /
    framework image as a literal. No parent or prefix of the executable is ever
    granted: siblings such as ``share/`` or ``etc/`` stay unreadable.
    """
    try:
        completed = subprocess.run(
            [str(real_python), "-I", "-S", "-c", _RUNTIME_PROBE],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10, env={}, check=False,
        )
        facts = json.loads(completed.stdout) if completed.returncode == 0 else None
    except (OSError, ValueError, subprocess.SubprocessError):
        facts = None
    if not isinstance(facts, dict):
        raise ScriptIsolationUnavailableError(
            "the interpreter did not report its runtime layout; refusing to guess its read roots"
        )

    def resolve(value: Any) -> Path | None:
        return Path(os.path.realpath(value)) if isinstance(value, str) and value else None

    subpaths: list[Path] = []
    stdlib = resolve(facts.get("stdlib"))
    if stdlib is None or not (stdlib / "os.py").is_file() or _is_broad_root(stdlib):
        raise ScriptIsolationUnavailableError("the interpreter's standard library could not be verified")
    subpaths.append(stdlib)
    platstdlib = resolve(facts.get("platstdlib"))
    if (platstdlib is not None and platstdlib not in subpaths and (platstdlib / "lib-dynload").is_dir()
            and not _is_broad_root(platstdlib)):
        subpaths.append(platstdlib)

    literals: list[Path] = []
    library = facts.get("ldlibrary")
    if isinstance(library, str) and library:
        for base in (facts.get("libdir"), facts.get("framework_prefix")):
            candidate = resolve(os.path.join(base, library)) if isinstance(base, str) and base else None
            if candidate is not None and candidate.is_file() and candidate not in literals:
                literals.append(candidate)
    return tuple(subpaths), tuple(literals)


def build_script_sandbox_argv(
    argv: list[str],
    *,
    staging_dir: Path,
    python_executable: str,
    platform: str | None = None,
    sandbox_exec_path: str | None = None,
) -> tuple[list[str], str]:
    """Wrap ``argv`` in a deny-by-default Seatbelt profile; return ``(argv, backend)``.

    Fails closed: any host that cannot confine the child raises
    :class:`ScriptIsolationUnavailableError`.
    """
    if (platform or sys.platform) != "darwin":
        raise ScriptIsolationUnavailableError(
            "OS-level script confinement requires macOS sandbox-exec on this host; "
            "refusing unconfined Python execution"
        )
    # Only the system binary is trusted: never resolve ``sandbox-exec`` from PATH.
    # ``sandbox_exec_path`` is a test seam and must name an existing executable.
    sandbox = _SANDBOX_EXEC if sandbox_exec_path is None else sandbox_exec_path
    if not sandbox or not os.path.isfile(sandbox) or not os.access(sandbox, os.X_OK):
        raise ScriptIsolationUnavailableError(
            "OS-level script confinement requires macOS sandbox-exec, which is not available; "
            "refusing unconfined Python execution"
        )
    staging = Path(os.path.realpath(staging_dir))
    given_python = Path(python_executable)
    real_python = Path(os.path.realpath(python_executable))
    runtime_subpaths, runtime_literals = _interpreter_read_roots(real_python)
    writable = (staging / "out", staging / "tmp")

    readable = [Path(p) for p in _RUNTIME_READ_PATHS] + list(runtime_subpaths) + [staging]
    exec_paths = dict.fromkeys((str(real_python), str(given_python)))
    read_literals = [*_RUNTIME_READ_LITERALS, *exec_paths, *map(str, runtime_literals)]
    # Path resolution needs metadata on every ancestor, but not their contents.
    ancestors: list[str] = []
    for path in [*readable, *map(Path, read_literals), *writable]:
        for parent in reversed(path.parents):
            text = str(parent)
            if text not in ancestors:
                ancestors.append(text)

    lines = [
        "(version 1)",
        "(deny default)",
        "(allow sysctl-read)",
        "(allow process-exec " + " ".join(f"(literal {_sbpl(p)})" for p in exec_paths) + ")",
        "(allow file-read* " + " ".join(f"(subpath {_sbpl(p)})" for p in readable) + ")",
        "(allow file-read* " + " ".join(f"(literal {_sbpl(p)})" for p in read_literals) + ")",
        "(allow file-read-metadata " + " ".join(f"(literal {_sbpl(p)})" for p in ancestors) + ")",
        # The interpreter aborts at startup without being able to open "/" itself.
        '(allow file-read-data (literal "/"))',
        "(allow file-write* " + " ".join(f"(subpath {_sbpl(p)})" for p in writable) + " (literal \"/dev/null\"))",
        # Explicit, last-match-wins denials for the capabilities that matter most.
        "(deny network*)",
        "(deny process-fork)",
    ]
    return [sandbox, "-p", "\n".join(lines) + "\n", *argv], SANDBOX_BACKEND_MACOS


# --------------------------------------------------------------------------
# Child harness
# --------------------------------------------------------------------------

_HARNESS_SOURCE = r'''
import os, sys, json, struct, threading, time, types
from types import MappingProxyType

sys.dont_write_bytecode = True
REQ_FD = int(os.environ["ASTRID_SCRIPT_IPC_REQ_FD"])
RESP_FD = int(os.environ["ASTRID_SCRIPT_IPC_RESP_FD"])
OUT_PATH = os.environ["ASTRID_SCRIPT_OUTPUT_PATH"]
MAX_OUT = int(os.environ["ASTRID_SCRIPT_MAX_OUTPUT_BYTES"])
SCRIPT_PATH = os.environ["ASTRID_SCRIPT_PATH"]
JOB_PATH = os.environ["ASTRID_SCRIPT_JOB_PATH"]
PARENT_PID = int(sys.argv[1])
CPU_SECONDS = @@CPU_SECONDS@@
MEMORY_BYTES = @@MEMORY_BYTES@@


def _apply_limits(out_fd):
    # CPU, file size and descriptor count are mandatory: a limit that cannot be
    # applied aborts the script before any user code runs. An already stricter
    # hard limit is kept (it still enforces). RLIMIT_DATA is advisory on macOS;
    # the parent's RSS watchdog is the memory ceiling and fails closed itself.
    import resource
    nofile = max(64, REQ_FD + 1, RESP_FD + 1, out_fd + 1)
    for name, value, mandatory in (
        ("RLIMIT_CPU", CPU_SECONDS, True),
        ("RLIMIT_FSIZE", MAX_OUT + 4096, True),
        ("RLIMIT_NOFILE", nofile, True),
        ("RLIMIT_DATA", MEMORY_BYTES, False),
    ):
        try:
            limit = getattr(resource, name)
            _soft, hard = resource.getrlimit(limit)
            if hard != resource.RLIM_INFINITY and value > hard:
                value = hard
            resource.setrlimit(limit, (value, value))
        except (ValueError, OSError) as exc:
            if mandatory:
                raise RuntimeError("cannot apply mandatory sandbox limit %s: %s" % (name, exc))


def _exit_with_parent():
    # The child runs in its own session, so a killed runner cannot signal its
    # group. This watcher runs beside the script, even while it sleeps.
    while True:
        if os.getppid() != PARENT_PID:
            os._exit(75)
        time.sleep(0.1)


def _freeze(value):
    if isinstance(value, dict):
        return MappingProxyType({k: _freeze(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze(v) for v in value)
    return value


def _thaw(value):
    if isinstance(value, (MappingProxyType, dict)):
        return {k: _thaw(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_thaw(v) for v in value]
    return value


def _write_all(fd, data):
    view = memoryview(data)
    while view:
        view = view[os.write(fd, view):]


def _read_exact(fd, count):
    chunks = []
    while count:
        chunk = os.read(fd, min(count, 1 << 20))
        if not chunk:
            raise RuntimeError("host closed the IPC channel")
        chunks.append(chunk)
        count -= len(chunk)
    return b"".join(chunks)


def post(payload):
    data = json.dumps({"op": "post", "payload": _thaw(payload)}, allow_nan=False).encode("utf-8")
    _write_all(REQ_FD, struct.pack(">I", len(data)) + data)
    (length,) = struct.unpack(">I", _read_exact(RESP_FD, 4))
    reply = json.loads(_read_exact(RESP_FD, length))
    if reply.get("ok") is True:
        return reply.get("response")
    raise RuntimeError("%s: %s" % (reply.get("code"), reply.get("error")))


class _Out:
    def __init__(self, fd):
        self._fd = fd
        self._written = 0

    def write(self, data):
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TypeError("out.write requires bytes")
        view = memoryview(data).cast("B")
        if self._written + len(view) > MAX_OUT:
            raise ValueError("script output exceeds the allowed size")
        _write_all(self._fd, view)
        self._written += len(view)
        return len(view)


def main():
    threading.Thread(target=_exit_with_parent, daemon=True).start()
    with open(JOB_PATH, "rb") as handle:
        job = _freeze(json.loads(handle.read()))
    with open(SCRIPT_PATH, "rb") as handle:
        source = handle.read()
    out_fd = os.open(OUT_PATH, os.O_WRONLY | os.O_NOFOLLOW)
    _apply_limits(out_fd)
    module = types.ModuleType("astrid_generate_script")
    module.__file__ = SCRIPT_PATH
    exec(compile(source, SCRIPT_PATH, "exec"), module.__dict__)
    generate = getattr(module, "generate", None)
    if not callable(generate):
        raise RuntimeError("script does not define a callable generate")
    generate(job, post, _Out(out_fd))
    os.close(out_fd)


main()
'''


def _harness_source(limits: ScriptResourceLimits) -> bytes:
    cpu = max(1, int(limits.timeout_s) + 1)
    memory = max(1, int(limits.max_memory_mb)) * 1024 * 1024
    return (
        _HARNESS_SOURCE.replace("@@CPU_SECONDS@@", str(cpu)).replace("@@MEMORY_BYTES@@", str(memory))
    ).encode("utf-8")


# --------------------------------------------------------------------------
# Parent
# --------------------------------------------------------------------------


def _verify_script(script_bytes: bytes, expected_sha256: str) -> None:
    if hashlib.sha256(script_bytes).hexdigest() != str(expected_sha256).lower():
        raise ScriptIntegrityError("script bytes do not match the expected SHA-256")
    try:
        tree = ast.parse(script_bytes.decode("utf-8"), filename="script.py")
    except (UnicodeDecodeError, SyntaxError, ValueError) as exc:
        raise ScriptIntegrityError(f"script cannot be parsed ({type(exc).__name__})") from exc
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "generate":
            return
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == "generate" for t in targets):
                return
        if isinstance(node, (ast.Import, ast.ImportFrom)) and any(
            (a.asname or a.name.split(".")[0]) == "generate" for a in node.names
        ):
            return
    raise ScriptIntegrityError("script does not define generate(job, post, out)")


def _terminate(process: subprocess.Popen[bytes]) -> None:
    """Settle the child's task scope (TERM, KILL, reap); an unsettled scope is a failure."""
    report = task_scope.stop(process, grace=0.2)
    if report.status != "settled":
        raise ScriptExecutionError("script process cleanup was not settled: " + report.describe())


def _rss_mb(pid: int) -> float | None:
    """Resident set size in MiB, or ``None`` when it could not be measured."""
    try:
        completed = subprocess.run(
            ["/bin/ps", "-o", "rss=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            env={},
            check=False,
        )
        return int(completed.stdout.strip()) / 1024.0
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def _staged_usage(roots: tuple[Path, ...], files: tuple[Path, ...]) -> tuple[int, int]:
    """Return ``(bytes, entries)`` under the staging roots without following links.

    Only an entry the child deleted underneath the scan is skipped; any other
    ``OSError`` means the area cannot be measured and propagates.
    """
    total = entries = 0
    pending = [str(root) for root in roots]
    while pending:
        try:
            with os.scandir(pending.pop()) as scan:
                for entry in scan:
                    entries += 1
                    if entries > _MAX_STAGED_ENTRIES:
                        return total, entries
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            pending.append(entry.path)
                        else:
                            total += entry.stat(follow_symlinks=False).st_size
                    except FileNotFoundError:
                        continue
        except FileNotFoundError:
            continue
    for path in files:
        try:
            total += os.lstat(path).st_size
        except FileNotFoundError:
            continue
    return total, entries


# What one monitor sample can fail with: the process and staging filesystem refuse it
# (``OSError``), the foreground wait loses its custody (``RuntimeError``), or the limits and
# records it was handed do not describe a measurement (``TypeError``, ``ValueError``). A
# monitor that cannot run must never leave the child unobserved, so each one is a breach.
_MONITOR_FAILURES: tuple[type[BaseException], ...] = (OSError, RuntimeError, TypeError, ValueError)


class _Watchdog:
    """Polls the child's memory and the staging area independently of ``post_handler``.

    The IPC loop can sit inside a slow provider call, so resource ceilings are
    enforced on their own thread: on a breach the child is killed at once and
    ``failure`` names why. Monitoring that cannot run fails closed: the child
    is killed rather than left unobserved.
    """

    def __init__(
        self,
        process: subprocess.Popen[bytes],
        staging: Path,
        limits: ScriptResourceLimits,
        cancelled: Callable[[], bool] | None = None,
    ) -> None:
        self._process = process
        self._limits = limits
        self._cancelled = cancelled
        self._roots = (staging / "out", staging / "tmp")
        self._files = (staging / "stderr.log",)
        self._cap = limits.max_output_bytes + _STAGING_SLACK_BYTES
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="astrid-script-watchdog", daemon=True)
        self.failure: HostError | None = None
        self.rss_failures = 0
        self.staging_failures = 0

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=2)

    def _run(self) -> None:
        while not self._stop.wait(_WATCHDOG_POLL_SECONDS):
            if task_scope.poll(self._process) is not None or self.check(sample_memory=True):
                return

    def check(self, *, sample_memory: bool) -> bool:
        """Evaluate every ceiling once; kill the child and record ``failure`` on a breach."""
        if self.failure is not None:
            return True
        try:
            breach = self._evaluate(sample_memory)
        except _MONITOR_FAILURES:  # a monitor that cannot run must never leave the child unobserved
            breach = ScriptExecutionError("sandbox monitoring failed; failing closed")
        if breach is None:
            return False
        self.failure = breach  # recorded before the kill so the reader never sees a bare -9
        try:
            self._process.kill()
        except ProcessLookupError:
            pass
        return True

    def _evaluate(self, sample_memory: bool) -> HostError | None:
        if self._cancelled is not None and self._cancelled():
            return HostCancelled("script execution cancelled")
        if sample_memory:
            rss = _rss_mb(self._process.pid)
            if rss is not None:
                self.rss_failures = 0
                if rss > self._limits.max_memory_mb:
                    return ScriptExecutionError("script exceeded its memory limit")
            elif task_scope.poll(self._process) is None:
                # A child that just exited cannot be sampled; a live one that
                # repeatedly cannot be sampled has no memory ceiling at all.
                self.rss_failures += 1
                if self.rss_failures >= 2:
                    return ScriptExecutionError("sandbox memory monitoring unavailable; failing closed")
        try:
            used, entries = _staged_usage(self._roots, self._files)
        except OSError as exc:
            self.staging_failures += 1
            if isinstance(exc, PermissionError) or self.staging_failures >= 2 or not sample_memory:
                return ScriptExecutionError("sandbox staging monitoring unavailable; failing closed")
            return None
        self.staging_failures = 0
        if used > self._cap or entries > _MAX_STAGED_ENTRIES:
            return ScriptOutputValidationError(
                f"script staged more than its allowance ({used} bytes in {entries} entries)"
            )
        return None


def _write_frame(fd: int, payload: bytes, deadline: float) -> bool:
    """Write one frame without letting a non-reading child block the parent."""
    view = memoryview(struct.pack(">I", len(payload)) + payload)
    while view:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise ScriptExecutionError("script execution timed out")
        _, writable, _ = select.select([], [fd], [], min(remaining, _POLL_SECONDS))
        if not writable:
            continue
        try:
            view = view[os.write(fd, view) :]
        except BlockingIOError:
            continue
        except BrokenPipeError:
            return False
    return True


def _error_frame(code: str, message: str) -> bytes:
    return json.dumps({"ok": False, "code": code, "error": message}).encode("utf-8")


def _stderr_tail(fd: int) -> str:
    try:
        size = os.fstat(fd).st_size
        raw = os.pread(fd, _STDERR_TAIL_BYTES, max(0, size - _STDERR_TAIL_BYTES))
    except OSError:
        return ""
    return raw.decode("utf-8", "replace").strip()


def _serve(
    process: subprocess.Popen[bytes],
    *,
    req_r: int,
    resp_w: int,
    limits: ScriptResourceLimits,
    watchdog: _Watchdog,
    post_handler: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    cancelled: Callable[[], bool] | None = None,
) -> int:
    """Service child IPC until it exits; return the number of ``post`` calls made."""

    def check_cancelled() -> None:
        if cancelled is not None and cancelled():
            raise HostCancelled("script execution cancelled")

    deadline = time.monotonic() + limits.timeout_s
    buffer = bytearray()
    calls = 0
    eof = False
    while True:
        if watchdog.failure is not None:
            raise watchdog.failure
        check_cancelled()
        now = time.monotonic()
        if now >= deadline:
            raise ScriptExecutionError("script execution timed out")
        if eof:
            try:
                task_scope.wait(process, min(deadline - now, _POLL_SECONDS))
                return calls
            except subprocess.TimeoutExpired:
                continue
        readable, _, _ = select.select([req_r], [], [], min(deadline - now, _POLL_SECONDS))
        if readable:
            try:
                chunk = os.read(req_r, _PIPE_BUFFER_BYTES)
            except BlockingIOError:
                chunk = None
            if chunk == b"":
                if buffer:
                    raise ScriptExecutionError("script closed the IPC channel mid-message")
                eof = True
                continue
            if chunk:
                buffer += chunk
        while True:
            if len(buffer) < 4:
                break
            length = struct.unpack(">I", buffer[:4])[0]
            if length > limits.max_ipc_payload_bytes:
                raise ScriptExecutionError("script IPC message exceeds the payload limit")
            if len(buffer) < 4 + length:
                break
            frame = bytes(buffer[4 : 4 + length])
            del buffer[: 4 + length]
            try:
                message = json.loads(frame)
            except (UnicodeDecodeError, ValueError) as exc:
                raise ScriptExecutionError("script sent a malformed IPC message") from exc
            payload = message.get("payload") if isinstance(message, dict) else None
            if not isinstance(message, dict) or message.get("op") != "post" or not isinstance(payload, dict):
                raise ScriptExecutionError("script sent an unsupported IPC message")
            if calls >= limits.max_calls:
                _write_frame(
                    resp_w,
                    _error_frame("post_limit_exceeded", f"post may be called at most {limits.max_calls} time(s)"),
                    deadline,
                )
                raise ScriptPostLimitError(f"script called post more than {limits.max_calls} time(s)")
            calls += 1  # counted on entry: an uncertain or failed call still spends the budget
            check_cancelled()  # never start a provider call for a cancelled run
            handler_started = time.monotonic()
            response = post_handler(payload)
            deadline += time.monotonic() - handler_started
            check_cancelled()
            try:
                encoded = json.dumps({"ok": True, "response": response}, allow_nan=False).encode("utf-8")
            except (TypeError, ValueError) as exc:
                raise ScriptExecutionError("post handler returned a non-JSON response") from exc
            if len(encoded) > limits.max_ipc_response_bytes:
                encoded = _error_frame("response_too_large", "post response exceeds the IPC response limit")
            _write_frame(resp_w, encoded, deadline)


def _read_output(fd: int, limits: ScriptResourceLimits) -> bytes:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise ScriptOutputValidationError("script output is not a regular file")
    if info.st_size == 0:
        raise ScriptOutputValidationError("script produced no output")
    if info.st_size > limits.max_output_bytes:
        raise ScriptOutputValidationError(f"script output exceeds {limits.max_output_bytes} bytes")
    chunks: list[bytes] = []
    offset = 0
    while offset < info.st_size:
        chunk = os.pread(fd, min(1 << 20, info.st_size - offset), offset)
        if not chunk:
            break
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def _publish_output(data: bytes, extension: str, output_dir: Path) -> Path:
    output_dir.mkdir(parents=True, exist_ok=True)
    destination = output_dir / f"output{extension}"
    descriptor, temporary = tempfile.mkstemp(prefix=".output-", suffix=".tmp", dir=output_dir)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    return destination


def run_isolated_script(
    *,
    script_bytes: bytes,
    expected_script_sha256: str,
    job: Mapping[str, Any],
    post_handler: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    output_dir: Path,
    limits: ScriptResourceLimits | None = None,
    python_executable: str | None = None,
    cancelled: Callable[[], bool] | None = None,
    on_spawn: Callable[[subprocess.Popen[bytes]], None] | None = None,
    on_exit: Callable[[subprocess.Popen[bytes]], None] | None = None,
) -> ScriptRunResult:
    """Run ``generate(job, post, out)`` confined; return the validated image it wrote.

    Exceptions raised by ``post_handler`` terminate the child and propagate
    unchanged so the trusted caller sees its own error types. ``cancelled`` is
    polled before launch, before every ``post_handler`` call and by the
    watchdog; once true the child is terminated and the run raises
    :class:`HostCancelled`. The child is launched and settled as a
    :mod:`task_scope` so it cannot outlive the run; ``on_spawn`` hands the live
    child to the host's custody at once and ``on_exit`` releases it once its scope settled.
    """
    limits = limits or ScriptResourceLimits()
    started = time.monotonic()
    _verify_script(script_bytes, expected_script_sha256)
    script_sha256 = hashlib.sha256(script_bytes).hexdigest()
    try:
        job_bytes = json.dumps(job, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ScriptRunnerError("script job must be JSON serializable") from exc
    python = python_executable or sys.executable

    staging = Path(os.path.realpath(tempfile.mkdtemp(prefix="astrid-script-")))
    fds: list[int] = []
    process: subprocess.Popen[bytes] | None = None
    watchdog: _Watchdog | None = None
    try:
        os.chmod(staging, 0o700)
        out_dir, tmp_dir = staging / "out", staging / "tmp"
        out_dir.mkdir(mode=0o700)
        tmp_dir.mkdir(mode=0o700)
        script_path, harness_path = staging / "script.py", staging / "harness.py"
        job_path, output_path = staging / "job.json", out_dir / "output.bin"
        for path, content, mode in (
            (script_path, script_bytes, 0o400),
            (harness_path, _harness_source(limits), 0o400),
            (job_path, job_bytes, 0o400),
        ):
            with open(path, "xb") as handle:
                handle.write(content)
            os.chmod(path, mode)
        if hashlib.sha256(script_path.read_bytes()).hexdigest() != script_sha256:
            raise ScriptIntegrityError("staged script changed before launch")

        # The parent keeps its own descriptor on the output inode, so the child
        # cannot redirect what the parent later reads by swapping the path.
        output_fd = os.open(output_path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        fds.append(output_fd)
        stderr_fd = os.open(staging / "stderr.log", os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        fds.append(stderr_fd)
        req_r, req_w = os.pipe()
        resp_r, resp_w = os.pipe()
        fds.extend((req_r, req_w, resp_r, resp_w))

        env = {
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(tmp_dir),
            "ASTRID_SCRIPT_IPC_REQ_FD": str(req_w),
            "ASTRID_SCRIPT_IPC_RESP_FD": str(resp_r),
            "ASTRID_SCRIPT_OUTPUT_PATH": str(output_path),
            "ASTRID_SCRIPT_MAX_OUTPUT_BYTES": str(limits.max_output_bytes),
            "ASTRID_SCRIPT_PATH": str(script_path),
            "ASTRID_SCRIPT_JOB_PATH": str(job_path),
        }
        # Run the real interpreter, not a venv shim: the child then needs only
        # the base runtime, never the venv's site-packages.
        real_python = os.path.realpath(python)
        argv, backend = build_script_sandbox_argv(
            [real_python, "-I", str(harness_path), str(os.getpid())],
            staging_dir=staging,
            python_executable=real_python,
        )
        if cancelled is not None and cancelled():
            raise HostCancelled("script execution cancelled")
        process = task_scope.spawn_for_host(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=stderr_fd,
            env=env,
            cwd=str(tmp_dir),
            close_fds=True,
            pass_fds=(req_w, resp_r),
        )
        if on_spawn is not None:
            on_spawn(process)
        watchdog = _Watchdog(process, staging, limits, cancelled)
        watchdog.start()
        os.close(req_w)
        os.close(resp_r)
        fds.remove(req_w)
        fds.remove(resp_r)
        os.set_blocking(req_r, False)
        os.set_blocking(resp_w, False)

        calls = _serve(
            process, req_r=req_r, resp_w=resp_w, limits=limits, watchdog=watchdog, post_handler=post_handler,
            cancelled=cancelled,
        )
        # A last staging check covers writes made between the final poll and exit.
        watchdog.check(sample_memory=False)
        if watchdog.failure is not None:
            raise watchdog.failure
        if process.returncode != 0:
            tail = _stderr_tail(stderr_fd)
            raise ScriptExecutionError(
                f"script exited with status {process.returncode}" + (f": {tail}" if tail else ""),
                safe_message=f"script exited with status {process.returncode}",
            )
        data = _read_output(output_fd, limits)
        mime, extension, width, height = validate_image_bytes(
            data,
            max_bytes=limits.max_output_bytes,
            max_width=limits.max_width,
            max_height=limits.max_height,
        )
        destination = _publish_output(data, extension, Path(output_dir))
        return ScriptRunResult(
            script_sha256=script_sha256,
            output=ValidatedImageOutput(
                path=destination,
                mime_type=mime,
                extension=extension,
                width=width,
                height=height,
                size_bytes=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
            ),
            calls_made=calls,
            duration_ms=int((time.monotonic() - started) * 1000),
            sandbox_backend=backend,
            child_pid=process.pid,
            returncode=process.returncode,
        )
    finally:
        try:
            if process is not None:
                _terminate(process)
                if on_exit is not None:
                    on_exit(process)
        finally:
            if watchdog is not None:
                watchdog.stop()
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            shutil.rmtree(staging, ignore_errors=True)
