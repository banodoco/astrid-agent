"""Shared pack clip renderer contract and the built-in Python adapter.

One isolated child runs a renderer for one clip. Qualified pack renderers
implement render(job) and optional check(); the existing Python sequence/frame
API is bridged to the same job and RGBA stream. The window compositor consumes
that stream without knowing whether the pack streamed frames or wrote files.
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
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO

from astrid.core.element.schema import ElementDefinition, element_pack_root, python_entry_path
from astrid.core.pack.identity import pack_digest
from astrid.core.pack.imports import (
    RendererSource, admit_renderer_source, capture_renderer_source, verify_renderer_source,
    _require_digest_covered_path,
)
from astrid.core.pack.loader import load_pack_manifest
from astrid.core.pack.validate import read_clip_renderer
from astrid.core.rendering.contracts import RenderRequest
from astrid.core.timeline.duration import clip_end_frame, clip_start_frame
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import _canvas, pack_renderer_clip_reasons

ADAPTER_ID = "python"
CONTRACT_VERSION = "2"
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
        if math.isfinite(value) and value > 0:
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
    if pack_root is None:
        raise PythonAdapterError(f"element {element.id!r} is not inside a pack")
    try:
        # Even a cached Python window must not let an inspect-only pack run
        # through the built-in adapter's identity.
        admit_renderer_source(pack_root)
    except (OSError, ValueError) as exc:
        raise PythonAdapterError(f"Python element {element.id!r}: {exc}") from exc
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


def _renderer_entry(element: ElementDefinition, pack_root: Path) -> tuple[str, str, str, float | None]:
    """Resolve the authored contract from admitted bytes, without importing code."""
    adapter = element.runtime.get("adapter")
    if adapter == ADAPTER_ID:
        entry = python_entry_path(element)
        _require_digest_covered_path(entry, pack_root)
        return (entry.relative_to(pack_root).as_posix(), str(element.runtime["function"]),
                str(element.runtime.get("mode", "sequence")), None)
    if not isinstance(adapter, str) or "." not in adapter:
        raise ValueError(f"unknown clip renderer {adapter!r}")
    owner, name = adapter.split(".", 1)
    pack = load_pack_manifest(pack_root / "pack.yaml")
    if owner != pack.id or name not in pack.rendering:
        raise ValueError(f"clip renderer {adapter!r} is not declared by owning pack {pack.id!r}")
    spec = read_clip_renderer(pack_root, owner, name, pack.rendering[name])
    return spec.entry, "render", "job", spec.timeout_seconds


def _preflight(job: Mapping[str, Any], *, timeout: float, who: str) -> str | None:
    """Run optional check() in the same child protocol, before any render."""
    try:
        result = subprocess.run(
            [sys.executable, "-I", str(_CHILD)],
            input=json.dumps({**job, "operation": "check"}).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=job["scratch"],
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise PythonAdapterError(f"{who} check timed out after {timeout:g}s") from exc
    if result.returncode:
        reason = result.stderr.decode("utf-8", errors="replace").strip()
        raise PythonAdapterError(f"{who} check failed: {reason[-_STDERR_TAIL:]}")
    try:
        version = json.loads(result.stdout)
    except ValueError as exc:
        raise PythonAdapterError(f"{who} check returned invalid version evidence") from exc
    if version is not None and (not isinstance(version, str) or not version.strip()):
        raise PythonAdapterError(f"{who} check must return a non-blank version string")
    return version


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
    admissions: Sequence[RendererSource] | None = None,
) -> Path:
    """Render one window using the shared clip contract; return ProRes 4444.

    Direct contract callers may carry an already-admitted source into launch.
    Otherwise admit once per request. CR-2 owns the general dispatch and cache.
    """

    del request, config
    clips = [clip for clip in sub_timeline.get("clips", []) if isinstance(clip, Mapping)]
    if not clips or len(clips) != len(elements):
        raise PythonAdapterError("Python adapter needs one resolved element per clip")
    if admissions is not None and len(admissions) != len(elements):
        raise PythonAdapterError("renderer needs one admitted source per clip")
    for clip in clips:
        problems = pack_renderer_clip_reasons(clip)
        if problems:
            raise PythonAdapterError("; ".join(problems))
    width, height, fps = _canvas(sub_timeline)
    frame_size = width * height * 4
    spans = [(clip_start_frame(clip, fps), clip_end_frame(clip, fps)) for clip in clips]
    total = max(end for _, end in spans)
    default_limit = timeout if timeout is not None else timeout_seconds()
    if not math.isfinite(default_limit) or default_limit <= 0:
        raise PythonAdapterError("renderer timeout must be positive and finite")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise PythonAdapterError("ffmpeg is required to encode Python element windows")

    output = workspace / "element-window.mov"
    sources = []
    jobs = []
    limits = []

    def who(index: int) -> str:
        element, clip = elements[index], clips[index]
        adapter = element.runtime.get("adapter")
        label = "Python element" if adapter == ADAPTER_ID else f"Renderer {adapter!r} element"
        return f"{label} {element.id!r} (clip {clip.get('id')!r})"

    # Admit every owner before loading any executable entry, and bind the
    # manifest/asset reads to its captured source rather than live pack files.
    for index, element in enumerate(elements):
        root = element_pack_root(Path(element.root))
        if root is None:
            raise PythonAdapterError(f"{who(index)} is not inside a pack")
        try:
            root = root.resolve(strict=True)
            source = admissions[index] if admissions is not None else admit_renderer_source(root)
            if source.root != root:
                raise ValueError("renderer source differs from the element owner")
            verify_renderer_source(source)
        except (OSError, ValueError) as exc:
            raise PythonAdapterError(f"{who(index)}: {exc}") from exc
        sources.append(source)

    procs: list[subprocess.Popen[bytes]] = []
    stderr_files: list[Path] = []
    state = {"timed_out": False}
    encoder: subprocess.Popen[bytes] | None = None

    def kill_all() -> None:
        state["timed_out"] = True
        for proc in [*procs, *([encoder] if encoder else [])]:
            if proc.poll() is None:
                proc.kill()

    with tempfile.TemporaryDirectory(prefix="astrid-python-element-") as cwd:
        private = Path(cwd)
        captures = {}
        for index, (clip, element, (start, end), source) in enumerate(zip(clips, elements, spans, sources)):
            try:
                key = (source.root, source.source_digest)
                if key not in captures:
                    capture_dir = private / f"source-{len(captures)}"
                    capture_dir.mkdir()
                    captures[key] = capture_renderer_source(source, capture_dir / source.pack_id)
                captured = captures[key]
                definition = replace(element, root=captured / Path(element.root).resolve().relative_to(source.root))
                entry, function, mode, declared_timeout = _renderer_entry(definition, captured)
                scratch = private / f"clip-{index}"
                scratch.mkdir()
                jobs.append({
                    "pack_root": str(captured),
                    "entry": entry, "function": function, "mode": mode,
                    "params": _clean_params(clip),
                    "width": width, "height": height, "fps": fps, "frames": end - start,
                    "assets": stage_element_assets(definition),
                    "media": resolve_media_bindings(clip, assets, registry_dir=assets_dir),
                    "scratch": str(scratch), "ffmpeg": ffmpeg,
                })
                json.dumps(jobs[-1])
                limits.append(timeout if timeout is not None else
                              declared_timeout if declared_timeout is not None else default_limit)
            except (OSError, ValueError) as exc:
                raise PythonAdapterError(f"{who(index)}: {exc}") from exc
        # All checks finish successfully before starting any render/encoder.
        # CR-2 will consume their versions when constructing its cache key.
        for index, job in enumerate(jobs):
            try:
                verify_renderer_source(sources[index])
                if pack_digest(job["pack_root"]) != sources[index].source_digest:
                    raise ValueError("admitted renderer capture digest changed")
            except (OSError, ValueError) as exc:
                raise PythonAdapterError(f"{who(index)}: {exc}") from exc
            _preflight(job, timeout=limits[index], who=who(index))

        workspace.mkdir(parents=True, exist_ok=True)
        limit = min(limits)
        timer = threading.Timer(limit, kill_all)
        timer.daemon = True
        encoder_log = workspace / "ffmpeg.stderr.txt"
        try:
            for index, job in enumerate(jobs):
                try:
                    verify_renderer_source(sources[index])
                    if pack_digest(job["pack_root"]) != sources[index].source_digest:
                        raise ValueError("admitted renderer capture digest changed")
                except (OSError, ValueError) as exc:
                    raise PythonAdapterError(f"{who(index)}: {exc}") from exc
                log = workspace / f"element-{index}.stderr.txt"
                stderr_files.append(log)
                with log.open("wb") as stderr:
                    proc = subprocess.Popen(
                        [sys.executable, "-I", str(_CHILD)], stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE, stderr=stderr, cwd=job["scratch"],
                    )
                procs.append(proc)
                assert proc.stdin is not None
                proc.stdin.write(json.dumps({**job, "operation": "render"}).encode("utf-8"))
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
    "RendererSource",
    "admit_renderer_source",
    "PythonAdapterError",
    "python_source_digest",
    "render_window",
    "renderer_digest",
    "resolve_media_bindings",
    "runtime_problem",
    "stage_element_assets",
]
