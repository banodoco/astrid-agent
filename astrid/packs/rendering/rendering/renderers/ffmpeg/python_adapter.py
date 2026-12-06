"""Python element adapter: render a window of ``runtime.adapter: python`` element clips.

Contract v1 (shared with the pack's elements).  For every clip the pack's
entry runs in its own subprocess (``python -I``, the pack root importable,
cwd a temporary directory, a JSON job on stdin) and writes raw RGBA frames
to stdout.  The host reads the frames, alpha-composites clips that overlap in
time, and pipes the window into FFmpeg, which writes the same ProRes 4444
(``yuva444p10le``) ``.mov`` the Remotion element pass produces, so the
element-window cache and the compositor treat both identically.
"""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, BinaryIO

from astrid.core.element.schema import ElementDefinition, element_pack_root, python_entry_path
from astrid.core.rendering.contracts import RenderRequest
from astrid.core.timeline.duration import clip_end_frame, clip_start_frame
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import _canvas

ADAPTER_ID = "python"
CONTRACT_VERSION = "1"
TIMEOUT_ENV = "ASTRID_PYTHON_ADAPTER_TIMEOUT"
DEFAULT_TIMEOUT_SECONDS = 600.0
_HOST_PARAM_KEYS = ("__astridAssets", "__astridMedia")
_MEDIA_SLOT = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_CHILD = Path(__file__).with_name("_python_adapter_child.py")
_STDERR_TAIL = 4000


class PythonAdapterError(RuntimeError):
    """A Python element failed; the message names the clip and the element."""


def runtime_problem() -> str | None:
    """Why the Python adapter cannot run here; ``None`` when it can."""

    if not sys.executable or not Path(sys.executable).exists():
        return "no Python interpreter is available to run element entries"
    if not _CHILD.is_file():
        return "the Python adapter child runner is missing"
    return None


def timeout_seconds() -> float:
    raw = os.environ.get(TIMEOUT_ENV)
    if raw:
        try:
            value = float(raw)
        except ValueError:
            raise PythonAdapterError(f"{TIMEOUT_ENV} must be a number of seconds, got {raw!r}") from None
        if value > 0:
            return value
        raise PythonAdapterError(f"{TIMEOUT_ENV} must be positive, got {raw!r}")
    return DEFAULT_TIMEOUT_SECONDS


def renderer_digest() -> str:
    """Adapter-level cache identity (element sources are keyed separately)."""

    import hashlib

    from astrid.packs.rendering.rendering.renderers.ffmpeg.elements import ELEMENT_PASS_VERSION

    child = hashlib.sha256(_CHILD.read_bytes()).hexdigest()
    return hashlib.sha256(
        "\0".join((ELEMENT_PASS_VERSION, ADAPTER_ID, CONTRACT_VERSION, child)).encode("utf-8")
    ).hexdigest()


def python_source_digest(element: ElementDefinition) -> str:
    """Digest of everything that can change a Python element's frames.

    The element's own directory (its ``assets:``), every ``.py`` file of its
    pack (the entry and anything it imports) and the ``sourceClosureSha256``
    its manifest declares.
    """

    import hashlib

    from astrid.packs.rendering.rendering.renderers.ffmpeg import elements as element_pass

    root = Path(element.root).resolve()
    pack_root = element_pack_root(root)
    parts = [element_pass._tree_digest(root)]
    if pack_root is not None:
        parts.append(element_pass._tree_digest(pack_root.resolve(), suffixes=frozenset({".py"})))
    parts.append(_declared_closure(root) or "")
    parts.append(json.dumps(dict(element.runtime), sort_keys=True))
    return hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()


def _declared_closure(element_root: Path) -> str | None:
    import yaml

    from astrid.core.element.schema import ELEMENT_MANIFEST_NAMES

    for name in ELEMENT_MANIFEST_NAMES:
        manifest = element_root / name
        if manifest.is_file():
            try:
                payload = yaml.safe_load(manifest.read_text(encoding="utf-8"))
            except (OSError, yaml.YAMLError):
                return None
            if isinstance(payload, Mapping):
                value = payload.get("sourceClosureSha256")
                metadata = payload.get("metadata")
                if value is None and isinstance(metadata, Mapping):
                    value = metadata.get("sourceClosureSha256")
                return str(value) if value else None
    return None


# -- job inputs ---------------------------------------------------------------


def stage_element_assets(element: ElementDefinition) -> dict[str, str]:
    """Absolute local paths of an element's ``assets:`` files."""

    root = Path(element.root).resolve()
    staged: dict[str, str] = {}
    for asset in element.assets:
        target = (root / asset.path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise PythonAdapterError(f"element {element.id!r} asset {asset.name!r} is not a file inside the element")
        staged[asset.name] = str(target)
    return staged


def resolve_media_bindings(
    clip: Mapping[str, Any],
    registry: Mapping[str, Any] | None,
    *,
    registry_dir: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """``params.mediaBindings`` -> ``{slot: {path, kind, duration}}`` (managed, materialized assets only)."""

    from astrid.core.rendering.assets import managed_asset_digest

    params = clip.get("params")
    bindings = params.get("mediaBindings") if isinstance(params, Mapping) else None
    if bindings is None:
        return {}
    where = f"clip {clip.get('id')!r}"
    if not isinstance(bindings, Mapping):
        raise PythonAdapterError(f"{where} mediaBindings must be an object of slot name to asset registry key")
    table = (registry or {}).get("assets", {})
    resolved: dict[str, dict[str, Any]] = {}
    for name, key in bindings.items():
        label = f"{where} media binding {name!r}"
        if not isinstance(name, str) or not _MEDIA_SLOT.fullmatch(name):
            raise PythonAdapterError(f"{label} has an invalid slot name")
        if not isinstance(key, str) or not key.strip():
            raise PythonAdapterError(f"{label} must name an asset registry key")
        entry = table.get(key) if isinstance(table, Mapping) else None
        if not isinstance(entry, Mapping):
            raise PythonAdapterError(f"{label} references missing asset {key!r}")
        object_id = entry.get("object_id") or entry.get("media_id")
        try:
            digest = managed_asset_digest(entry)
        except ValueError:
            digest = None
        if not (isinstance(object_id, str) and object_id.strip() and isinstance(digest, str) and digest.strip()):
            raise PythonAdapterError(f"{label} references unmanaged asset {key!r} (no managed object id and digest)")
        file_value = entry.get("file")
        if not isinstance(file_value, str) or not file_value.strip():
            raise PythonAdapterError(f"{label} references asset {key!r} that was not materialized for this render")
        path = Path(file_value).expanduser()
        if not path.is_absolute() and registry_dir is not None:
            path = registry_dir / path
        declared = next(
            (entry[field] for field in ("mime_type", "media_type", "content_type", "type")
             if isinstance(entry.get(field), str)),
            "",
        )
        kind = declared.split(";", 1)[0].strip().lower().split("/", 1)[0]
        if kind not in {"image", "video"}:
            raise PythonAdapterError(
                f"{label} references asset {key!r} of type {declared or 'unknown'!r}; "
                "only image or video media can be bound"
            )
        duration: float | None = None
        if kind == "video":
            raw = entry.get("duration")
            if (isinstance(raw, bool) or not isinstance(raw, (int, float))
                    or not math.isfinite(raw) or raw <= 0):
                raise PythonAdapterError(f"{label} references video asset {key!r} without a verified duration")
            duration = float(raw)
        resolved[name] = {"path": str(path.resolve()), "kind": kind, "duration": duration}
    return resolved


def _clean_params(clip: Mapping[str, Any]) -> dict[str, Any]:
    params = clip.get("params")
    return {key: value for key, value in (params.items() if isinstance(params, Mapping) else ())
            if key not in _HOST_PARAM_KEYS}


# -- window render ------------------------------------------------------------


def _read_exact(stream: BinaryIO, size: int) -> bytes:
    chunks: list[bytes] = []
    remaining = size
    while remaining:
        block = stream.read(remaining)
        if not block:
            break
        chunks.append(block)
        remaining -= len(block)
    return b"".join(chunks)


def _tail(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[-_STDERR_TAIL:]


def render_window(
    request: RenderRequest,
    sub_timeline: Mapping[str, Any],
    *,
    workspace: Path,
    config: Mapping[str, Any],
    elements: Sequence[ElementDefinition],
    assets: Mapping[str, Any] | None = None,
    assets_dir: Path | None = None,
    timeout: float | None = None,
) -> Path:
    """Render one window's clips with their Python entries; return its ProRes 4444 file."""

    del request, config
    clips = [clip for clip in sub_timeline.get("clips", []) if isinstance(clip, Mapping)]
    if len(clips) != len(elements):
        raise PythonAdapterError("Python adapter needs one resolved element per clip")
    width, height, fps = _canvas(sub_timeline)
    frame_size = width * height * 4
    spans = [(clip_start_frame(clip, fps), clip_end_frame(clip, fps)) for clip in clips]
    total = max(end for _, end in spans)
    limit = timeout if timeout is not None else timeout_seconds()
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise PythonAdapterError("ffmpeg is required to encode Python element windows")

    workspace.mkdir(parents=True, exist_ok=True)
    output = workspace / "element-window.mov"
    jobs = []
    for clip, element, (start, end) in zip(clips, elements, spans):
        pack_root = element_pack_root(Path(element.root))
        if pack_root is None:
            raise PythonAdapterError(f"element {element.id!r} (clip {clip.get('id')!r}) is not inside a pack")
        entry = python_entry_path(element).relative_to(pack_root.resolve()).as_posix()
        jobs.append({
            "pack_root": str(pack_root.resolve()),
            "entry": entry,
            "function": str(element.runtime["function"]),
            "mode": str(element.runtime.get("mode", "sequence")),
            "params": _clean_params(clip),
            "width": width, "height": height, "fps": fps, "frames": end - start,
            "assets": stage_element_assets(element),
            "media": resolve_media_bindings(clip, assets, registry_dir=assets_dir),
        })
        json.dumps(jobs[-1])  # fail early, naming nothing opaque

    procs: list[subprocess.Popen[bytes]] = []
    stderr_files: list[Path] = []
    state = {"timed_out": False}
    encoder: subprocess.Popen[bytes] | None = None

    def kill_all() -> None:
        state["timed_out"] = True
        for proc in [*procs, *([encoder] if encoder else [])]:
            if proc.poll() is None:
                proc.kill()

    def who(index: int) -> str:
        return f"Python element {elements[index].id!r} (clip {clips[index].get('id')!r})"

    with tempfile.TemporaryDirectory(prefix="astrid-python-element-") as cwd:
        timer = threading.Timer(limit, kill_all)
        timer.daemon = True
        encoder_log = workspace / "ffmpeg.stderr.txt"
        try:
            for index, job in enumerate(jobs):
                log = workspace / f"element-{index}.stderr.txt"
                stderr_files.append(log)
                with log.open("wb") as stderr:
                    proc = subprocess.Popen(
                        [sys.executable, "-I", str(_CHILD)], stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=stderr, cwd=cwd,
                    )
                procs.append(proc)
                assert proc.stdin is not None
                proc.stdin.write(json.dumps(job).encode("utf-8"))
                proc.stdin.close()
            with encoder_log.open("wb") as encoder_stderr:
                encoder = subprocess.Popen(
                    [ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgba",
                     "-s", f"{width}x{height}", "-r", f"{fps:g}", "-i", "pipe:0", "-an",
                     "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le",
                     str(output)],
                    stdin=subprocess.PIPE, stderr=encoder_stderr,
                )
            timer.start()
            assert encoder.stdin is not None
            blank = bytes(frame_size)
            for position in range(total):
                layers: list[bytes] = []
                for index, (start, end) in enumerate(spans):
                    if start <= position < end:
                        stdout = procs[index].stdout
                        assert stdout is not None
                        data = _read_exact(stdout, frame_size)
                        if len(data) != frame_size:
                            procs[index].wait()
                            raise PythonAdapterError(_failure(
                                who(index), state["timed_out"], limit, procs[index].returncode,
                                _tail(stderr_files[index]),
                                f"stopped after {position - start} of {end - start} frames",
                            ))
                        layers.append(data)
                try:
                    encoder.stdin.write(_composite(layers, width, height) if len(layers) > 1
                                        else (layers[0] if layers else blank))
                except BrokenPipeError:
                    break
            for index, proc in enumerate(procs):
                assert proc.stdout is not None
                extra = proc.stdout.read(1)
                code = proc.wait()
                if extra or code != 0:
                    raise PythonAdapterError(_failure(
                        who(index), state["timed_out"], limit, code, _tail(stderr_files[index]),
                        "produced more frames than requested" if extra else "exited with an error",
                    ))
            encoder.stdin.close()
            code = encoder.wait()
            if state["timed_out"]:
                raise PythonAdapterError(f"Python element window timed out after {limit:g}s")
            if code != 0 or not output.is_file():
                raise PythonAdapterError(
                    f"ffmpeg failed to encode the Python element window for "
                    f"{', '.join(who(i) for i in range(len(clips)))}: {_tail(encoder_log)}"
                )
        finally:
            timer.cancel()
            for proc in [*procs, *([encoder] if encoder else [])]:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                for stream in (proc.stdout, proc.stdin):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
    return output


def _failure(who: str, timed_out: bool, limit: float, code: int | None, stderr: str, what: str) -> str:
    if timed_out:
        return f"{who} timed out after {limit:g}s"
    detail = f": {stderr}" if stderr else ""
    return f"{who} failed ({what}, exit code {code}){detail}"


def _composite(layers: Sequence[bytes], width: int, height: int) -> bytes:
    from PIL import Image

    canvas = Image.frombytes("RGBA", (width, height), layers[0])
    for layer in layers[1:]:
        canvas = Image.alpha_composite(canvas, Image.frombytes("RGBA", (width, height), layer))
    return canvas.tobytes()


__all__ = [
    "ADAPTER_ID",
    "CONTRACT_VERSION",
    "PythonAdapterError",
    "python_source_digest",
    "render_window",
    "renderer_digest",
    "resolve_media_bindings",
    "runtime_problem",
    "stage_element_assets",
]
