"""Generation progress for ``ASTRID_PROGRESS_PATH`` (Plan 32 T4g).

A local generation run writes ``{"phase", "percent"}`` to the file the caller
names; on a rented machine that file is the one ``machine.poll`` copies back to
the controller. Without the variable (direct CLI use) every call is a no-op.

A generation engine's own events (ComfyUI's ``progress`` steps and preview
frames) reach the same file through :func:`write_event`, so a caller sees the
engine's steps while the job runs instead of only the run's phases.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Mapping

PROGRESS_PATH_ENV = "ASTRID_PROGRESS_PATH"
#: The phases a local generation run reports, in order.
PHASES = (("prepare", 5), ("align", 15), ("start_engine", 30), ("run", 50), ("finalize", 90), ("done", 100))
_PERCENT = dict(PHASES)
#: The newest preview frame an engine pushed, beside the progress file. The
#: extension is the frame's own, so a caller renders the bytes it actually got.
PREVIEW_STEM = ".astrid-preview"
_PREVIEW_EXTENSIONS = {"image/jpeg": ".jpg", "image/png": ".png"}
#: A preview frame is bounded: it is a thumbnail, never a rendered output.
MAX_PREVIEW_BYTES = 8 * 1024 * 1024


def write_progress(phase: str, percent: int | None = None, **extra: int) -> bool:
    """Atomically publish the newest phase; never lets a progress failure fail the run."""
    raw = os.environ.get(PROGRESS_PATH_ENV)
    if not raw:
        return False
    payload = {"phase": phase, "percent": _PERCENT.get(phase) if percent is None else percent, **extra}
    return _publish(Path(raw), payload)


def write_event(event: Mapping[str, Any]) -> bool:
    """Publish one engine event into the file the caller reads; never raises.

    A ``progress`` event becomes the step counters the caller renders, merged
    into whatever phase the run has already published so a step never erases
    it. A ``preview`` event writes its image beside the progress file and names
    that file, so the caller has both the step count and the picture. Anything
    else is not this caller's progress and is left alone.
    """
    raw = os.environ.get(PROGRESS_PATH_ENV)
    if not raw:
        return False
    if not isinstance(event, Mapping):
        return False
    data = event.get("data")
    data = data if isinstance(data, Mapping) else {}
    path = Path(raw)
    payload = _read_payload(path)
    kind = event.get("type")
    if kind == "progress":
        value = _number(data.get("value"))
        maximum = _number(data.get("max"))
        payload["phase"] = "run"
        if value is not None:
            payload["current"] = value
        if value is not None and maximum:
            payload["total"] = maximum
            payload["percent"] = round(min(100.0, 100.0 * value / maximum), 2)
    elif kind == "preview":
        preview = _write_preview(path, data)
        if preview is None:
            return False
        payload["preview"] = str(preview)
    else:
        return False
    return _publish(path, payload)


def _read_payload(path: Path) -> dict[str, Any]:
    """The progress already published, so one event never erases another."""
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return dict(current) if isinstance(current, Mapping) else {}


def _write_preview(path: Path, data: Mapping[str, Any]) -> Path | None:
    """Write one preview frame beside the progress file; a bad frame is skipped."""
    image = data.get("image")
    if not isinstance(image, (bytes, bytearray)) or not image or len(image) > MAX_PREVIEW_BYTES:
        return None
    mime = str(data.get("image_type") or "")
    target = path.with_name(PREVIEW_STEM + _PREVIEW_EXTENSIONS.get(mime, ".bin"))
    try:
        partial = target.with_name(target.name + ".partial")
        partial.write_bytes(bytes(image))
        os.replace(partial, target)
    except OSError:
        return None
    return target


def _publish(path: Path, payload: Mapping[str, Any]) -> bool:
    try:
        partial = path.with_name(path.name + ".partial")
        partial.write_text(json.dumps({k: v for k, v in payload.items() if v is not None}, sort_keys=True),
                           encoding="utf-8")
        os.replace(partial, path)
    except OSError:
        return False
    return True


def _number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value
