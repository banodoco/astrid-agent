"""Child process of the Python element adapter (contract v1).

Run as ``python -I _python_adapter_child.py``.  Reads one JSON job from stdin,
imports the element's entry file from its pack, and writes exactly
``frames`` raw RGBA frames (``width * height * 4`` bytes each) to the
process's original stdout.  Anything the element prints goes to stderr.

This file must stay free of imports from the Astrid package: it runs isolated
with only the standard library, the pack root and the installed Python
dependencies (Pillow, numpy) importable.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import traceback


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


def main() -> None:
    job = json.loads(sys.stdin.read())
    out = os.fdopen(os.dup(1), "wb", buffering=1 << 20)
    os.dup2(2, 1)  # stray prints from the element must not corrupt the frame stream
    sys.stdout = sys.stderr

    pack_root = job["pack_root"]
    entry = job["entry"]
    sys.path.insert(0, pack_root)
    path = os.path.join(pack_root, entry)
    spec = importlib.util.spec_from_file_location("astrid_python_element_entry", path)
    if spec is None or spec.loader is None:
        _fail(f"cannot load entry {entry!r}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception:  # noqa: BLE001
        _fail(f"importing entry {entry!r} failed:\n{traceback.format_exc()}")
    function = getattr(module, job["function"], None)
    if not callable(function):
        _fail(f"entry {entry!r} has no callable {job['function']!r}")

    width, height, fps, frames = job["width"], job["height"], job["fps"], job["frames"]
    keywords = dict(width=width, height=height, fps=fps, frames=frames,
                    assets=job["assets"], media=job["media"])
    params = job["params"]
    try:
        if job["mode"] == "frame":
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
