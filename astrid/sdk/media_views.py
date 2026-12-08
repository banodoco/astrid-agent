"""Copy-on-write views of authenticated Runtime CAS objects."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Mapping


def verified_cas_path(client: Any, project: str, digest: str, *, size: int | None = None) -> Path | None:
    """Resolve the existing Runtime location seam and independently verify it."""
    resolver = getattr(client, "get_project_object_location", None)
    if not callable(resolver):
        return None
    try:
        result = resolver(project, digest if digest.startswith("sha256:") else "sha256:" + digest)
        location = result.data if hasattr(result, "data") else result
        if isinstance(location, Mapping) and isinstance(location.get("data"), Mapping):
            location = location["data"]
        if not isinstance(location, Mapping) or location.get("storage") != "runtime_cas" or location.get("verified") is not True:
            return None
        raw_path = location.get("local_path")
        actual_digest = str(location.get("digest") or "").removeprefix("sha256:").lower()
        expected_digest = digest.removeprefix("sha256:").lower()
        if actual_digest != expected_digest or not isinstance(raw_path, str):
            return None
        source = Path(raw_path)
        if not source.is_absolute() or source.is_symlink() or not source.is_file():
            return None
        current = source
        while current != current.parent:
            if current.is_symlink():
                return None
            current = current.parent
        if (
            source.name != expected_digest[2:]
            or source.parent.name != expected_digest[:2]
            or source.parent.parent.name != "sha256"
            or source.parent.parent.parent.name != "cas"
        ):
            return None
        actual_size = source.stat().st_size
        if size is not None and actual_size != size:
            return None
        if hashlib.sha256(source.read_bytes()).hexdigest() != expected_digest:
            return None
        return source
    except (OSError, ValueError, TypeError):
        return None


def clone_or_copy(source: Path, destination: Path, *, digest: str) -> str:
    """Atomically create an independent view; never expose the CAS inode."""
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, raw = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    os.close(fd)
    temporary = Path(raw)
    strategy = "copy"
    try:
        if sys.platform == "darwin":
            libc = ctypes.CDLL(None, use_errno=True)
            clonefile = getattr(libc, "clonefile", None)
            if clonefile is None:
                raise OSError(errno.ENOTSUP, "APFS clonefile is unavailable")
            clonefile.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int)
            clonefile.restype = ctypes.c_int
            temporary.unlink()
            if clonefile(os.fsencode(source), os.fsencode(temporary), 0) != 0:
                code = ctypes.get_errno()
                if code != errno.EXDEV:
                    raise OSError(code, os.strerror(code), str(source))
                shutil.copyfile(source, temporary)
            else:
                strategy = "apfs-clone"
        else:
            shutil.copyfile(source, temporary)
        if hashlib.sha256(temporary.read_bytes()).hexdigest() != digest.removeprefix("sha256:"):
            raise ValueError("view bytes do not match the Runtime CAS digest")
        os.replace(temporary, destination)
        return strategy
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


DEFAULT_VIEW_CACHE_MB = 1024
VIEW_CACHE_MB_ENV = "ASTRID_MEDIA_VIEW_CACHE_MB"
OPEN_CACHE_MB_ENV = "ASTRID_MEDIA_OPEN_CACHE_MB"
# Files touched this recently may still be mid-write or just handed to a caller.
_PRUNE_GUARD_SECONDS = 60.0


def view_cache_cap_bytes(env_var: str, env: Mapping[str, str] | None = None) -> int:
    """Byte cap for a regenerable view cache; 0 disables the cap, junk falls back to the default."""
    raw = (os.environ if env is None else env).get(env_var, "").strip()
    try:
        megabytes = float(raw) if raw else float(DEFAULT_VIEW_CACHE_MB)
    except ValueError:
        megabytes = float(DEFAULT_VIEW_CACHE_MB)
    return int(max(megabytes, 0.0) * 1024 * 1024)


def prune_view_cache(root: Path, *, max_bytes: int, keep: Path | None = None, now: float | None = None) -> int:
    """Evict least-recently-used regular files until ``root`` fits ``max_bytes``.

    These caches only hold regenerable copies of Runtime CAS objects, so only
    plain files directly under ``root`` are candidates; dot-files (in-progress
    writes), symlinks, ``keep`` and anything touched within the guard window
    are never evicted. Returns the bytes freed. Never raises.
    """
    import time

    if max_bytes <= 0:
        return 0
    clock = time.time() if now is None else now
    entries: list[tuple[float, int, Path]] = []
    total = 0
    try:
        with os.scandir(root) as scan:
            for entry in scan:
                try:
                    if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                        continue
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                total += info.st_size
                if entry.name.startswith("."):
                    continue
                entries.append((info.st_mtime, info.st_size, Path(entry.path)))
    except OSError:
        return 0
    freed = 0
    for mtime, size, path in sorted(entries):
        if total - freed <= max_bytes:
            break
        if clock - mtime < _PRUNE_GUARD_SECONDS or (keep is not None and path == keep):
            continue
        try:
            path.unlink()
        except OSError:
            continue
        freed += size
    return freed


__all__ = ["clone_or_copy", "prune_view_cache", "verified_cas_path", "view_cache_cap_bytes"]
