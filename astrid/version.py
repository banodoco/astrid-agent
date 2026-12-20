"""Astrid's distribution version.

The project metadata in ``pyproject.toml`` is the canonical source, so a
source checkout reads it directly and never imports ``importlib.metadata``
(about 30 ms of start-up, Plan 54 ``SP-27``).  Only an installed distribution
-- one with no project metadata beside the package -- asks the distribution
metadata for the version.
"""

from __future__ import annotations

from pathlib import Path
import tomllib


def _project_metadata_path() -> Path:
    return Path(__file__).resolve().parents[1] / "pyproject.toml"


def _source_version() -> str:
    metadata_path = _project_metadata_path()
    with metadata_path.open("rb") as stream:
        metadata = tomllib.load(stream)
    project = metadata.get("project", {})
    value = project.get("version")
    if not isinstance(value, str) or not value.strip():
        raise RuntimeError(f"Astrid project metadata has no valid version: {metadata_path}")
    return value.strip()


def _installed_version() -> str:
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("astrid")
    except PackageNotFoundError:
        return _source_version()


def _resolve() -> str:
    """The canonical version: project metadata from a checkout, else the installed one."""
    if _project_metadata_path().is_file():
        return _source_version()
    return _installed_version()


__version__ = _resolve()

ASTRID_VERSION: str = __version__

__all__ = ["ASTRID_VERSION", "__version__"]
