"""Isolated child for the shared clip renderer contract (v2).

One JSON job on stdin; check writes a JSON version (or null); render writes
RGBA frames to original stdout, regardless of how the pack supplies them.
The existing Python element sequence/frame signatures use the same runner.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import traceback
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace


def _fail(message: str, code: int = 3) -> None:
    sys.stderr.write(message + "\n")
    sys.stderr.flush()
    raise SystemExit(code)


def _frame_bytes(value: object, index: int, width: int, height: int) -> bytes:
    expected = width * height * 4
    if isinstance(value, (bytes, bytearray, memoryview)):
        data = bytes(value)
        if len(data) != expected:
            _fail(f"frame {index} has {len(data)} bytes; expected {expected} for {width}x{height} RGBA")
        return data
    if hasattr(value, "convert") and hasattr(value, "size") and hasattr(value, "tobytes"):
        if tuple(value.size) != (width, height):
            _fail(f"frame {index} is {value.size[0]}x{value.size[1]}; expected {width}x{height}")
        return value.convert("RGBA").tobytes()
    _fail(f"frame {index} is a {type(value).__name__}; expected RGBA bytes or a PIL image")
    raise AssertionError  # unreachable


def _scratch_file(scratch: Path, path: str | Path) -> Path:
    candidate = scratch / path
    resolved = candidate.resolve(strict=True)
    if candidate.is_symlink() or not resolved.is_relative_to(scratch) or not resolved.is_file():
        _fail("renderer output must be a regular file inside its scratch folder")
    return resolved


def _file_frames(result: object, job: dict, out) -> None:
    """Normalize scratch-file results to the same RGBA stream as yielded frames."""
    scratch = Path(job["scratch"]).resolve()
    width, height, frames = job["width"], job["height"], job["frames"]
    if result is None:
        pngs = sorted(scratch.glob("frame_*.png"))
        if pngs:
            from PIL import Image

            names = [path.name for path in pngs]
            if names not in ([f"frame_{i:04d}.png" for i in range(frames)],
                             [f"frame_{i:04d}.png" for i in range(1, frames + 1)]):
                _fail(f"expected {frames} contiguous frame_%04d.png files")
            for index, path in enumerate(pngs):
                with Image.open(_scratch_file(scratch, path)) as image:
                    out.write(_frame_bytes(image, index, width, height))
                    out.flush()
            return
        files = [path for path in scratch.iterdir() if path.is_file()]
        if len(files) != 1:
            _fail("renderer must stream frames, write frame_%04d.png files, or identify one video file")
        result = files[0]
    if not isinstance(result, (str, Path)):
        _fail("renderer video result must name a file in its scratch folder")
    video = _scratch_file(scratch, result)
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height,avg_frame_rate,r_frame_rate", "-of", "json", str(video)],
        check=True, stdout=subprocess.PIPE,
    )
    streams = json.loads(probe.stdout).get("streams", [])
    if not streams or (streams[0].get("width"), streams[0].get("height")) != (width, height):
        _fail(f"renderer video must have canvas size {width}x{height}")
    for field in ("avg_frame_rate", "r_frame_rate"):
        try:
            rate = Fraction(streams[0][field])
        except (KeyError, ValueError, ZeroDivisionError, TypeError):
            _fail("renderer video has no valid source frame rate")
        if rate != job["fps"]:
            _fail(f"renderer video source frame rate {rate} differs from requested {job['fps']} fps")
    out.flush()
    subprocess.run(
        [job["ffmpeg"], "-nostdin", "-v", "error", "-i", str(video), "-map", "0:v:0",
         "-an", "-vsync", "0", "-threads", "1", "-f", "rawvideo", "-pix_fmt", "rgba", "pipe:1"],
        check=True, stdout=out,
    )


def main() -> None:
    job = json.loads(sys.stdin.read())
    out = os.fdopen(os.dup(1), "wb", buffering=1 << 20)
    os.dup2(2, 1)  # stray prints from the element must not corrupt the frame stream
    sys.stdout = sys.stderr

    pack_root = job["pack_root"]
    entry = job["entry"]
    sys.dont_write_bytecode = True
    sys.path.insert(0, pack_root)
    path = os.path.join(pack_root, entry)
    spec = importlib.util.spec_from_file_location("astrid_python_element_entry", path)
    if spec is None or spec.loader is None:
        _fail(f"cannot load entry {entry!r}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        # The host captured digest-covered source; never consult stale bytecode.
        exec(compile(Path(path).read_bytes(), path, "exec"), module.__dict__)
    except Exception:  # noqa: BLE001
        _fail(f"importing entry {entry!r} failed:\n{traceback.format_exc()}")
    function = getattr(module, job["function"], None)
    if not callable(function):
        _fail(f"entry {entry!r} has no callable {job['function']!r}")

    if job["operation"] == "check":
        check = getattr(module, "check", None)
        if check is not None and not callable(check):
            _fail("check must be callable")
        try:
            version = check() if check is not None else None
        except Exception as exc:  # noqa: BLE001 - author-facing refusal
            _fail(str(exc) or type(exc).__name__)
        if check is not None and (not isinstance(version, str) or not version.strip()):
            _fail("check must return a non-blank version string")
        out.write(json.dumps(version).encode("utf-8"))
        out.flush()
        return

    width, height, fps, frames = job["width"], job["height"], job["fps"], job["frames"]
    keywords = dict(width=width, height=height, fps=fps, frames=frames,
                    assets=job["assets"], media=job["media"])
    params = job["params"]
    try:
        if job["mode"] == "job":
            author_job = SimpleNamespace(params=params, width=width, height=height, fps=fps,
                                         frame_count=frames, assets=job["assets"], media=job["media"],
                                         scratch=Path(job["scratch"]))
            result = function(author_job)
            if result is None or isinstance(result, (str, Path)):
                _file_frames(result, job, out)
                out.flush()
                return
            sequence = iter(result)
        elif job["mode"] == "frame":
            def produced():
                for t in range(frames):
                    yield function(params, t, **keywords)
            sequence = produced()
        else:
            sequence = iter(function(params, **keywords))
        count = 0
        for value in sequence:
            if count >= frames:
                _fail(f"the element yielded more than the {frames} frames requested")
            out.write(_frame_bytes(value, count, width, height))
            out.flush()
            count += 1
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        _fail(f"{job['function']!r} failed:\n{traceback.format_exc()}")
    if count != frames:
        _fail(f"the element yielded {count} frames; expected {frames}")
    out.flush()


if __name__ == "__main__":
    main()
