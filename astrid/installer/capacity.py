"""Revision-bound capacity admission for a fresh installer candidate.

The App producer emits measured peak plus margin for each destination class.
Check those bytes before creating a candidate or starting its downloads.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import stat
from pathlib import Path
from urllib.parse import urlsplit

from .core import BackupSpaceError

DESTINATIONS = ("program", "python", "uv_cache", "npm_cache", "browser_cache", "temp", "packs")
TARGETS = frozenset(("linux-arm64", "linux-x64", "macos-arm64", "macos-x64", "windows-x64"))
_MAX_SAFE_INTEGER = 2**53 - 1


def _canonical(value):
    """Match pin.mjs's sorted JSON for the manifest's integer/string inputs."""
    if isinstance(value, dict):
        def order(key):
            # JSON.stringify enumerates array-index keys first, in numeric order,
            # then the remaining keys sorted by JavaScript's UTF-16 ordering.
            if re.fullmatch(r"0|[1-9][0-9]{0,9}", key) and int(key) < 2**32 - 1:
                return (0, int(key))
            return (1, key.encode("utf-16-be"))

        return {key: _canonical(value[key]) for key in sorted(value, key=order)}
    if isinstance(value, list):
        return [_canonical(item) for item in value]
    if value is None or isinstance(value, (str, bool)):
        return value
    if type(value) is int and abs(value) <= _MAX_SAFE_INTEGER:
        return value
    # Current manifest numeric inputs are integers. Do not silently hash a
    # value whose representation could differ from the producer's JSON.
    raise ValueError("Unsupported numeric or non-JSON input in capacity revision.")


def capacity_revision(manifest: dict) -> str:
    inputs = {key: value for key, value in manifest.items() if key != "capacity"}
    runtime = inputs.get("runtime")
    if isinstance(runtime, dict):
        digest = runtime.get("schema_digest")
        if isinstance(digest, str) and re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest):
            inputs["runtime"] = {**runtime, "schema_digest": digest.lower()}
    payload = json.dumps(_canonical(inputs), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _fields(value, expected, label):
    if not isinstance(value, dict) or set(value) != set(expected):
        raise ValueError(f"Invalid or missing install capacity {label}.")
    return value


def capacity_peaks(manifest: dict, target: str) -> dict[str, int]:
    """Accept only the producer's emitted, complete, revision-bound record."""
    capacity = _fields(manifest.get("capacity"), ("schema_version", "revision", "targets"), "receipt")
    if type(capacity["schema_version"]) is not int or capacity["schema_version"] != 1:
        raise ValueError("Unsupported install capacity schema.")
    if capacity["revision"] != capacity_revision(manifest):
        raise ValueError("Install capacity revision does not match the pinned manifest.")
    targets = _fields(capacity["targets"], TARGETS, "targets")
    if target not in TARGETS:
        raise ValueError(f"No qualified install capacity for {target}.")
    selected = None
    for name, entry in targets.items():
        if entry == {"status": "unmeasured"}:
            continue
        entry = _fields(entry, ("evidence", "destinations"), f"{name} entry")
        evidence = _fields(entry["evidence"], ("url", "sha256", "method"), f"{name} evidence")
        try:
            url = urlsplit(evidence["url"]) if isinstance(evidence["url"], str) else None
            if (url is None or url.scheme != "https" or not url.hostname
                    or url.username is not None or url.password is not None):
                raise ValueError
        except ValueError:
            raise ValueError(f"Invalid install capacity {name} evidence URL.") from None
        if (not isinstance(evidence["sha256"], str)
                or not re.fullmatch(r"[0-9a-f]{64}", evidence["sha256"])
                or evidence["sha256"] == "0" * 64
                or not isinstance(evidence["method"], str) or not evidence["method"].strip()):
            raise ValueError(f"Invalid install capacity {name} measurement evidence.")
        destinations = _fields(entry["destinations"], DESTINATIONS, f"{name} destinations")
        peaks = {}
        for destination, values in destinations.items():
            label = f"{name}/{destination}"
            values = _fields(values, ("measured_peak_bytes", "margin_bytes", "peak_bytes"), label)
            if any(type(n) is not int or not 0 <= n <= _MAX_SAFE_INTEGER for n in values.values()):
                raise ValueError(f"Invalid install capacity bytes for {label}.")
            measured, margin, peak = (values[key] for key in
                                      ("measured_peak_bytes", "margin_bytes", "peak_bytes"))
            if ((destination == "program" and measured == 0)
                    or (measured > 0 and margin == 0) or peak != measured + margin):
                raise ValueError(f"Invalid install capacity peak bytes for {label}.")
            peaks[destination] = peak
        if sum(peaks.values()) > _MAX_SAFE_INTEGER:
            raise ValueError(f"Invalid combined install capacity bytes for {name}.")
        if name == target:
            selected = peaks
    if selected is None:
        raise ValueError(f"Install capacity for {target} is unmeasured; use a measured release manifest.")
    return selected


def _existing_directory(destination: Path) -> tuple[Path, int]:
    # The nearest existing ancestor, not the program root or cwd, identifies
    # the actual volume for a missing leaf. Cache paths may traverse links.
    path = destination.resolve()
    while True:
        try:
            info = path.stat()
        except FileNotFoundError:
            if path == path.parent:
                raise
            path = path.parent
            continue
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"Install capacity destination is not a directory: {path}")
        return path, info.st_dev


def require_capacity(peaks: dict[str, int], destinations: dict[str, tuple[Path, ...]]) -> None:
    """Sum co-resident classes; charge a split class in full on each volume.

    Distinct paths on a shared filesystem may have different quota visibility,
    so take the minimum free count reported at their actual ancestors. Do not
    subtract existing bytes or assume that a warm cache can be reused.
    """
    _fields(destinations, DESTINATIONS, "destination paths")
    volumes: dict[int, dict[str, int]] = {}
    free: dict[int, int] = {}
    paths: dict[int, Path] = {}
    for kind in DESTINATIONS:
        if not destinations[kind]:
            raise ValueError(f"Missing install capacity destination path for {kind}.")
        for destination in destinations[kind]:
            path, device = _existing_directory(destination)
            volumes.setdefault(device, {})[kind] = peaks[kind]
            available = shutil.disk_usage(path).free
            if device not in free or available < free[device]:
                free[device], paths[device] = available, path
    for device, requirements in volumes.items():
        needed = sum(requirements.values())
        if free[device] < needed:
            raise BackupSpaceError(
                f"There is not enough free disk space to stage the next version on {paths[device]}: "
                f"{needed} bytes required, {free[device]} bytes available "
                f"({', '.join(requirements)}). Free space on that volume and retry."
            )
