"""Bounded, digest-checked bundle transfer for cloud_tools jobs.

A transfer is admitted only against a declared manifest: every file has a
relative path, a byte size and a SHA-256 digest. Admission verifies the
source tree against the manifest, copies into a staging sibling of the
destination, re-verifies the staged tree, then renames it into place. Any
failure removes the staging tree, so partial output never reaches the
destination. Job files are never admitted into the model cache tree.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import uuid
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Mapping, Sequence

MANIFEST_SCHEMA = "astrid.cloud_tools.transfer/v1"

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CHUNK = 1024 * 1024


class TransferError(ValueError):
    """Base error for transfer admission failures."""


class ManifestError(TransferError):
    """The declared manifest is malformed."""


class TraversalError(TransferError):
    """A path escapes its declared root, or links outside it."""


class DriftError(TransferError):
    """The tree on disk no longer matches the declared manifest."""


class LimitError(TransferError):
    """The bundle exceeds a declared transfer bound."""


def validate_relative_path(path: Any) -> str:
    """Return `path` as a safe POSIX relative path, or raise TraversalError."""
    if not isinstance(path, str) or not path:
        raise TraversalError(f"empty transfer path: {path!r}")
    if "\x00" in path or "\\" in path:
        raise TraversalError(f"unsafe transfer path: {path!r}")
    if path.startswith("/") or PureWindowsPath(path).drive:
        raise TraversalError(f"absolute transfer path rejected: {path!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise TraversalError(f"transfer path escapes its root: {path!r}")
    return "/".join(parts)


@dataclass(frozen=True)
class FileEntry:
    path: str
    sha256: str
    size: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", validate_relative_path(self.path))
        if not isinstance(self.sha256, str) or not _SHA256_RE.match(self.sha256):
            raise ManifestError(f"bad sha256 for {self.path!r}: {self.sha256!r}")
        if isinstance(self.size, bool) or not isinstance(self.size, int) or self.size < 0:
            raise ManifestError(f"bad size for {self.path!r}: {self.size!r}")

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "sha256": self.sha256, "size": self.size}

    @classmethod
    def from_dict(cls, data: Any) -> "FileEntry":
        if not isinstance(data, Mapping) or set(data) != {"path", "sha256", "size"}:
            raise ManifestError(f"malformed file entry: {data!r}")
        return cls(path=data["path"], sha256=data["sha256"], size=data["size"])


@dataclass(frozen=True)
class TransferLimits:
    """Hard bounds on one admitted bundle. Nothing here is unlimited."""

    max_files: int = 512
    max_file_bytes: int = 512 * 1024 * 1024
    max_total_bytes: int = 2 * 1024 * 1024 * 1024

    def __post_init__(self) -> None:
        for name in ("max_files", "max_file_bytes", "max_total_bytes"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise LimitError(f"{name} must be a positive int, got {value!r}")

    def check_entry(self, entry: FileEntry) -> None:
        if entry.size > self.max_file_bytes:
            raise LimitError(
                f"{entry.path!r} is {entry.size} bytes, over the "
                f"{self.max_file_bytes}-byte per-file bound"
            )

    def check_manifest(self, entries: Sequence[FileEntry]) -> None:
        if len(entries) > self.max_files:
            raise LimitError(
                f"{len(entries)} files exceeds the {self.max_files}-file bound"
            )
        total = 0
        for entry in entries:
            self.check_entry(entry)
            total += entry.size
            if total > self.max_total_bytes:
                raise LimitError(
                    f"bundle exceeds the {self.max_total_bytes}-byte total bound"
                )


DEFAULT_LIMITS = TransferLimits()


@dataclass(frozen=True)
class TransferManifest:
    entries: tuple[FileEntry, ...] = ()

    def __post_init__(self) -> None:
        seen: set[str] = set()
        for entry in self.entries:
            if entry.path in seen:
                raise ManifestError(f"duplicate declared path: {entry.path!r}")
            seen.add(entry.path)
        object.__setattr__(
            self, "entries", tuple(sorted(self.entries, key=lambda e: e.path))
        )

    @property
    def total_bytes(self) -> int:
        return sum(entry.size for entry in self.entries)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": MANIFEST_SCHEMA,
            "files": [entry.to_dict() for entry in self.entries],
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n"

    @classmethod
    def from_dict(cls, data: Any) -> "TransferManifest":
        if not isinstance(data, Mapping) or set(data) != {"schema", "files"}:
            raise ManifestError(f"malformed transfer manifest: {data!r}")
        if data["schema"] != MANIFEST_SCHEMA:
            raise ManifestError(f"unsupported transfer schema: {data['schema']!r}")
        if not isinstance(data["files"], list):
            raise ManifestError("transfer manifest files must be a list")
        return cls(entries=tuple(FileEntry.from_dict(item) for item in data["files"]))

    @classmethod
    def from_json(cls, text: str) -> "TransferManifest":
        try:
            data = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise ManifestError(f"transfer manifest is not JSON: {exc}") from exc
        return cls.from_dict(data)


def safe_join(root: Path, relative: str) -> Path:
    """Join a validated relative path under `root`, rejecting escapes."""
    base = Path(root).resolve()
    target = (base / validate_relative_path(relative)).resolve()
    if not target.is_relative_to(base):
        raise TraversalError(f"transfer path escapes its root: {relative!r}")
    return target


def assert_separate_trees(first: Path, second: Path) -> None:
    """Reject overlapping trees, in either direction, and equal roots."""
    a = Path(first).resolve()
    b = Path(second).resolve()
    if a == b or a.is_relative_to(b) or b.is_relative_to(a):
        raise TraversalError(
            f"job tree {a} and model cache {b} must be separate trees"
        )


def _hash_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(_CHUNK), b""):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def _check_regular_file(path: Path, relative: str) -> None:
    if path.is_symlink():
        raise TraversalError(f"symlink rejected in transfer tree: {relative!r}")
    if not path.is_file():
        raise DriftError(f"declared file missing or not regular: {relative!r}")


def _walk_regular_files(root: Path) -> list[tuple[str, Path]]:
    """List (posix-relative, path) for every regular file under root, sorted."""
    found: list[tuple[str, Path]] = []
    stack: list[Path] = [Path(root)]
    while stack:
        current = stack.pop()
        with os.scandir(current) as it:
            children = sorted(it, key=lambda entry: entry.name)
        for child in children:
            path = Path(child.path)
            relative = path.relative_to(root).as_posix()
            if child.is_symlink():
                raise TraversalError(f"symlink rejected in transfer tree: {relative!r}")
            if child.is_dir(follow_symlinks=False):
                stack.append(path)
            elif child.is_file(follow_symlinks=False):
                found.append((relative, path))
            else:
                raise DriftError(f"non-regular file in transfer tree: {relative!r}")
    found.sort(key=lambda item: item[0])
    return found


def build_manifest(root: Path, limits: TransferLimits = DEFAULT_LIMITS) -> TransferManifest:
    """Declare every regular file under `root`, enforcing limits while walking."""
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise DriftError(f"transfer root is not a directory: {root}")
    entries: list[FileEntry] = []
    total = 0
    for relative, path in _walk_regular_files(root):
        if len(entries) >= limits.max_files:
            raise LimitError(f"bundle exceeds the {limits.max_files}-file bound")
        digest, size = _hash_file(path)
        entry = FileEntry(path=relative, sha256=digest, size=size)
        limits.check_entry(entry)
        total += size
        if total > limits.max_total_bytes:
            raise LimitError(
                f"bundle exceeds the {limits.max_total_bytes}-byte total bound"
            )
        entries.append(entry)
    return TransferManifest(entries=tuple(entries))


def verify_manifest(
    root: Path,
    manifest: TransferManifest,
    limits: TransferLimits = DEFAULT_LIMITS,
    *,
    allow_extra: bool = False,
) -> TransferManifest:
    """Check every declared digest and size against the tree at `root`.

    Drift of any kind (size, digest, missing, symlink, or undeclared extra
    files when `allow_extra` is false) rejects the whole bundle.
    """
    root = Path(root)
    if not root.is_dir() or root.is_symlink():
        raise DriftError(f"transfer root is not a directory: {root}")
    limits.check_manifest(manifest.entries)
    declared = {entry.path: entry for entry in manifest.entries}
    for entry in manifest.entries:
        path = safe_join(root, entry.path)
        _check_regular_file(path, entry.path)
        digest, size = _hash_file(path)
        if size != entry.size:
            raise DriftError(
                f"size drift for {entry.path!r}: declared {entry.size}, found {size}"
            )
        if digest != entry.sha256:
            raise DriftError(f"digest drift for {entry.path!r}: declared {entry.sha256}")
    if not allow_extra:
        actual = {relative for relative, _ in _walk_regular_files(root)}
        extra = sorted(actual - set(declared))
        if extra:
            raise DriftError(f"undeclared files in transfer tree: {extra}")
    return manifest


def _copy_file(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


@dataclass(frozen=True)
class Admission:
    destination: Path
    manifest: TransferManifest

    @property
    def total_bytes(self) -> int:
        return self.manifest.total_bytes


def admit_bundle(
    source_root: Path,
    destination: Path,
    manifest: TransferManifest,
    limits: TransferLimits = DEFAULT_LIMITS,
    *,
    model_cache: Path | None = None,
) -> Admission:
    """Verify, stage, re-verify and atomically place one admitted bundle.

    The destination must be absent or an empty directory and is never
    clobbered. On any failure the staging sibling is removed, so no partial
    output is left at or beside the destination.
    """
    source_root = Path(source_root)
    destination = Path(destination)
    if model_cache is not None:
        assert_separate_trees(destination, Path(model_cache))
    verify_manifest(source_root, manifest, limits)
    if destination.exists() and (not destination.is_dir() or any(destination.iterdir())):
        raise DriftError(f"destination exists and is not empty: {destination}")
    parent = destination.parent
    parent.mkdir(parents=True, exist_ok=True)
    staging = parent / f".{destination.name}.partial-{uuid.uuid4().hex}"
    try:
        staging.mkdir()
        for entry in manifest.entries:
            _copy_file(safe_join(source_root, entry.path), staging / entry.path)
        verify_manifest(staging, manifest, limits)
        if destination.exists():
            destination.rmdir()
        os.replace(staging, destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return Admission(destination=destination, manifest=manifest)
