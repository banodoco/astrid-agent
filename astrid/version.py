"""Astrid's distribution version.

The project metadata in ``pyproject.toml`` is the canonical source.  Installed
packages use their distribution metadata; a source checkout falls back to the
local metadata file so the launcher remains usable before installation.

The distribution version alone does not identify a build (it has stayed
``0.1.0`` across releases), so :func:`version_line` also reports a build
identity when one is available: the managed install release recorded by the
installer launcher, and/or the short git commit of the checkout that
provides this code.  When neither is available the line is exactly
``astrid/<version>`` as before.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tomllib
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def _source_version() -> str:
    metadata_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    with metadata_path.open("rb") as stream:
        metadata = tomllib.load(stream)
    project = metadata.get("project", {})
    value = project.get("version")
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"Astrid project metadata has no valid version: {metadata_path}")
    return value.strip()


try:
    __version__ = version("astrid")
except PackageNotFoundError:
    __version__ = _source_version()


ASTRID_VERSION: str = __version__


def _installed_release() -> int | None:
    """Return the managed install release recorded by the installer launcher.

    The installer stamps ``ASTRID_INSTALL_RELEASE`` into the environment of
    every managed launch (see ``astrid.installer.core.Version``); a
    release-less manifest records ``0``, which names no particular build.
    """
    value = os.environ.get("ASTRID_INSTALL_RELEASE", "").strip()
    if not re.fullmatch(r"[0-9]+", value):
        return None
    release = int(value)
    return release if release > 0 else None


def _git_commit() -> str | None:
    """Return the short git commit of this checkout, or ``None``.

    Cheap and safe: only a checkout (a ``.git`` entry beside this package's
    parent directory) is probed, git is looked up on ``PATH``, and every
    failure (git missing, not a repository, timeout, dubious ownership,
    malformed output) yields ``None`` instead of raising.
    """
    root = Path(__file__).resolve().parents[1]
    if not (root / ".git").exists():
        return None
    git = shutil.which("git")
    if git is None:
        return None
    try:
        result = subprocess.run(
            [git, "-C", str(root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    commit = result.stdout.strip()
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", commit):
        return None
    return commit.lower()


def build_identity() -> str | None:
    """Return build-identifying suffix parts, or ``None`` when unknown."""
    parts: list[str] = []
    release = _installed_release()
    if release is not None:
        parts.append(f"release {release}")
    commit = _git_commit()
    if commit:
        parts.append(f"commit {commit}")
    return " ".join(parts) or None


def version_line(product_version: str | None = None) -> str:
    """Return the ``--version`` line, keeping the ``astrid/<version>`` prefix."""
    base = f"astrid/{ASTRID_VERSION if product_version is None else product_version}"
    identity = build_identity()
    return f"{base} {identity}" if identity else base


__all__ = ["ASTRID_VERSION", "__version__", "build_identity", "version_line"]
