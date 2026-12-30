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
import time
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, BinaryIO, Callable, Iterator

from astrid.core.element.schema import ElementDefinition, element_pack_root, python_entry_path
from astrid.core.execution.process_group import (
    observe_tree,
    popen_owned_process,
    terminate_group,
    terminate_tree,
    verify_tree_absent,
)
from astrid.core.pack.identity import pack_digest
from astrid.core.pack.imports import (
    RendererSource,
    _require_digest_covered_path,
    admit_renderer_source,
    capture_renderer_source,
    verify_renderer_source,
)
from astrid.core.pack.loader import load_pack_manifest
from astrid.core.pack.validate import read_clip_renderer
from astrid.core.rendering.contracts import RenderRequest
from astrid.core.timeline.duration import clip_end_frame, clip_start_frame
from astrid.packs.rendering.rendering.renderers.ffmpeg.support import (
    _canvas,
    pack_renderer_clip_reasons,
)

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
    """Digest of the admitted source and runtime inputs for a Python element.

    The verified pack-tree-v1 identity covers all digest-covered regular
    files, including non-asset ``.py``, ``.mjs``, ``.js`` and ``.json`` code.
    Retain the element-directory and Python-source hashes, declared closure
    string and runtime block as well; the closure string is not verification.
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
        source = admit_renderer_source(pack_root)
    except (OSError, ValueError) as exc:
        raise PythonAdapterError(f"Python element {element.id!r}: {exc}") from exc
    parts = [source.source_digest, element_pass._tree_digest(root)]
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


def _owned_process(argv: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
    # The outer host's cancellation custody includes inherited render children.
    # Direct callers own a fresh group; neither path signals the containing group.
    return popen_owned_process(
        argv, start_new_session=os.environ.get("ASTRID_RENDER_INHERIT_PROCESS_GROUP") != "1",
        **kwargs,
    )


def _stop_owned(proc: subprocess.Popen[bytes]) -> None:
    terminate_tree(proc, grace_seconds=0.2)
    if hasattr(proc, "_astrid_process_group_id"):
        terminate_group(proc, grace_seconds=0.2)
    verify_tree_absent(proc)


def _fixed_child_environment(ffmpeg: str) -> dict[str, str]:
    """Tool locations and fixed locale, with no ambient renderer configuration.

    The child imports captured pack code and installed Python dependencies.
    Keep ffprobe and renderer tool subprocesses available,
    without inheriting the caller's PATH, home, secrets or task settings.
    """
    paths = [str(Path(sys.executable).absolute().parent), str(Path(ffmpeg).absolute().parent)]
    paths.extend(part for part in os.defpath.split(os.pathsep) if Path(part).is_absolute())
    environment = {
        "PATH": os.pathsep.join(dict.fromkeys(paths)),
        "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TZ": "UTC",
    }
    # Required OS launch context is captured and keyed too. Process-custody
    # registration remains owned by popen_owned_process, not by the renderer.
    required = (("SYSTEMROOT", "SystemRoot") if sys.platform == "win32" else
                ("__CF_USER_TEXT_ENCODING",) if sys.platform == "darwin" else ())
    environment.update({key: os.environ[key] for key in required if key in os.environ})
    return environment


def _communicate_owned(
    argv: list[str], *, cwd: str, payload: bytes, timeout: float,
    stdout: Any, stderr: Any, environment: Mapping[str, str],
    progress: Callable[[], None] | None = None,
) -> tuple[int, bytes | None, bytes | None]:
    """A bounded launch, including cleanup of descendants on every exit path."""
    proc = _owned_process(
        argv, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, cwd=cwd,
        env=dict(environment),
    )
    deadline = time.monotonic() + timeout
    first = True
    try:
        while True:
            observe_tree(proc)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(argv, timeout)
            try:
                out, err = proc.communicate(input=payload if first else None,
                                            timeout=min(0.1, remaining))
                if progress is not None:
                    progress()
                return proc.returncode, out, err
            except subprocess.TimeoutExpired:
                first = False
                if progress is not None:
                    progress()
    finally:
        _stop_owned(proc)


def _preflight(
    job: Mapping[str, Any], *, timeout: float, who: str, environment: Mapping[str, str],
) -> str | None:
    """Run optional check() in the same child protocol, before any render."""
    try:
        code, stdout, stderr = _communicate_owned(
            [sys.executable, "-I", str(_CHILD)],
            payload=json.dumps({**job, "operation": "check"}).encode("utf-8"),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=job["scratch"],
            timeout=timeout, environment=environment,
        )
    except subprocess.TimeoutExpired as exc:
        raise PythonAdapterError(f"{who} check timed out after {timeout:g}s") from exc
    if code:
        reason = (stderr or b"").decode("utf-8", errors="replace").strip()
        raise PythonAdapterError(f"{who} check failed: {reason[-_STDERR_TAIL:]}")
    try:
        version = json.loads(stdout or b"")
    except ValueError as exc:
        raise PythonAdapterError(f"{who} check returned invalid version evidence") from exc
    if version is not None and (not isinstance(version, str) or not version.strip()):
        raise PythonAdapterError(f"{who} check must return a non-blank version string")
    return version


@dataclass
class PreparedWindow:
    """Captured, preflighted inputs used both for the cache identity and launch."""

    private: Path
    jobs: list[dict[str, Any]]
    sources: list[RendererSource]
    limits: list[float]
    labels: list[str]
    spans: list[tuple[int, int]]
    width: int
    height: int
    fps: int
    ffmpeg: str
    versions: list[str | None]
    environment: dict[str, str]

    @property
    def identity(self) -> dict[str, Any]:
        return {
            "sources": [(source.source_digest, version)
                        for source, version in zip(self.sources, self.versions)],
            "environment": dict(self.environment),
        }

    def verify(self, index: int | None = None) -> None:
        for i in range(len(self.jobs)) if index is None else (index,):
            try:
                verify_renderer_source(self.sources[i])
                if pack_digest(self.jobs[i]["pack_root"]) != self.sources[i].source_digest:
                    raise ValueError("admitted renderer capture digest changed")
            except (OSError, ValueError) as exc:
                raise PythonAdapterError(f"{self.labels[i]}: {exc}") from exc


@contextmanager
def prepare_window(
    sub_timeline: Mapping[str, Any],
    *,
    elements: Sequence[ElementDefinition],
    assets: Mapping[str, Any] | None = None,
    assets_dir: Path | None = None,
    timeout: float | None = None,
    admissions: Sequence[RendererSource] | None = None,
) -> Iterator[PreparedWindow]:
    """Admit and capture every clip once, then run all checks before rendering.

    A cache hit still checks the exact admitted digest and external version.
    The same captured bytes and checked versions are retained until launch.
    """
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
    spans = [(clip_start_frame(clip, fps), clip_end_frame(clip, fps)) for clip in clips]
    default_limit = timeout if timeout is not None else timeout_seconds()
    if not math.isfinite(default_limit) or default_limit <= 0:
        raise PythonAdapterError("renderer timeout must be positive and finite")
    ffmpeg = shutil.which("ffmpeg")
    if ffmpeg is None:
        raise PythonAdapterError("ffmpeg is required to encode Python element windows")
    environment = _fixed_child_environment(ffmpeg)

    sources: list[RendererSource] = []
    jobs: list[dict[str, Any]] = []
    limits: list[float] = []
    labels = []
    for element, clip in zip(elements, clips):
        adapter = element.runtime.get("adapter")
        label = "Python element" if adapter == ADAPTER_ID else f"Renderer {adapter!r} element"
        labels.append(f"{label} {element.id!r} (clip {clip.get('id')!r})")
    for index, element in enumerate(elements):
        root = element_pack_root(Path(element.root))
        if root is None:
            raise PythonAdapterError(f"{labels[index]} is not inside a pack")
        try:
            root = root.resolve(strict=True)
            source = admissions[index] if admissions is not None else admit_renderer_source(root)
            if source.root != root:
                raise ValueError("renderer source differs from the element owner")
            verify_renderer_source(source)
        except (OSError, ValueError) as exc:
            raise PythonAdapterError(f"{labels[index]}: {exc}") from exc
        sources.append(source)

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
                raise PythonAdapterError(f"{labels[index]}: {exc}") from exc
        prepared = PreparedWindow(private, jobs, sources, limits, labels, spans,
                                  width, height, fps, ffmpeg, [], environment)
        for index, job in enumerate(jobs):
            prepared.verify(index)
            prepared.versions.append(_preflight(
                job, timeout=limits[index], who=labels[index], environment=prepared.environment,
            ))
        prepared.verify()
        yield prepared


def _publish_progress(done: int, total: int) -> None:
    raw = os.environ.get("ASTRID_PROGRESS_PATH")
    if not raw or total <= 0:
        return
    path = Path(raw)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.pack-renderer.tmp")
    try:
        temporary.write_text(json.dumps({
            "phase": f"rendered {done}/{total} frames",
            "percent": 10 + 75 * done // total,
            "current": done, "total": total,
        }), encoding="utf-8")
        os.replace(temporary, path)
    except OSError:
        # The host heartbeat consumes advisory progress, never render custody.
        pass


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
    prepared: PreparedWindow | None = None,
) -> Path:
    """Render a same-renderer window, returning an exact ProRes 4444 intermediate."""
    del request, config
    if prepared is not None:
        return _render_prepared(prepared, workspace)
    with prepare_window(sub_timeline, elements=elements, assets=assets, assets_dir=assets_dir,
                        timeout=timeout, admissions=admissions) as prepared:
        return _render_prepared(prepared, workspace)


def _render_prepared(prepared: PreparedWindow, workspace: Path) -> Path:
    width, height, fps = prepared.width, prepared.height, prepared.fps
    frame_size = width * height * 4
    total_frames = sum(job["frames"] for job in prepared.jobs)
    completed = 0
    workspace.mkdir(parents=True, exist_ok=True)
    output = workspace / "element-window.mov"
    output.unlink(missing_ok=True)
    raw_paths = []
    _publish_progress(0, total_frames)
    # Spool each clip independently: a slow renderer cannot consume the time
    # allowance of another clip while its pipe is blocked by compositing.
    # Progress is derived from bytes actually delivered or PNG files written.
    for index, job in enumerate(prepared.jobs):
        prepared.verify(index)
        raw = prepared.private / f"clip-{index}.rgba"
        raw_paths.append(raw)
        log = workspace / f"element-{index}.stderr.txt"
        limit = prepared.limits[index]
        who = prepared.labels[index]
        last = 0

        def progress() -> None:
            nonlocal last
            streamed = raw.stat().st_size // frame_size
            counted = sum(1 for path in Path(job["scratch"]).glob("frame_*.png")
                          if path.is_file() and not path.is_symlink())
            done = min(job["frames"], max(streamed, counted))
            if done > last:
                last = done
                _publish_progress(completed + done, total_frames)

        try:
            with raw.open("wb") as stream, log.open("wb") as stderr:
                code, _, _ = _communicate_owned(
                    [sys.executable, "-I", str(_CHILD)],
                    payload=json.dumps({**job, "operation": "render"}).encode("utf-8"),
                    stdout=stream, stderr=stderr, cwd=job["scratch"],
                    timeout=limit, environment=prepared.environment, progress=progress,
                )
        except subprocess.TimeoutExpired as exc:
            raise PythonAdapterError(_failure(who, True, limit, None, _tail(log), "timed out")) from exc
        size = raw.stat().st_size
        expected = job["frames"] * frame_size
        if code != 0 or size != expected:
            what = ("produced more frames than requested" if size > expected else
                    f"stopped after {size // frame_size} of {job['frames']} frames")
            raise PythonAdapterError(_failure(who, False, limit, code, _tail(log), what))
        completed += job["frames"]
        _publish_progress(completed, total_frames)

    encoder_log = workspace / "ffmpeg.stderr.txt"
    with ExitStack() as stack:
        streams = [stack.enter_context(raw.open("rb")) for raw in raw_paths]
        encoder_stderr = stack.enter_context(encoder_log.open("wb"))
        encoder = _owned_process(
            [prepared.ffmpeg, "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgba",
             "-s", f"{width}x{height}", "-r", f"{fps:g}", "-i", "pipe:0", "-an",
             "-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le", str(output)],
            stdin=subprocess.PIPE, stderr=encoder_stderr, env=dict(prepared.environment),
        )
        try:
            assert encoder.stdin is not None
            blank = bytes(frame_size)
            for position in range(max(end for _, end in prepared.spans)):
                layers = [_read_exact(stream, frame_size)
                          for stream, (start, end) in zip(streams, prepared.spans)
                          if start <= position < end]
                if any(len(layer) != frame_size for layer in layers):
                    raise PythonAdapterError("verified clip frame spool ended prematurely")
                try:
                    encoder.stdin.write(_composite(layers, width, height) if len(layers) > 1
                                        else (layers[0] if layers else blank))
                except BrokenPipeError:
                    break
            try:
                encoder.stdin.close()
            except BrokenPipeError:
                pass
            code = encoder.wait()
            if code != 0 or not output.is_file():
                raise PythonAdapterError(
                    f"ffmpeg failed to encode the Python element window for "
                    f"{', '.join(prepared.labels)} (exit code {code}): {_tail(encoder_log)}"
                )
        except BaseException:
            output.unlink(missing_ok=True)
            raise
        finally:
            _stop_owned(encoder)
            if encoder.stdin is not None and not encoder.stdin.closed:
                try:
                    encoder.stdin.close()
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
    "prepare_window",
    "render_window",
    "renderer_digest",
    "resolve_media_bindings",
    "runtime_problem",
    "stage_element_assets",
]
