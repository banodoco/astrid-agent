"""The Steerable Motion generator as a pinned, flat test snapshot (Plan 141 / EX-4).

Astrid ships no H3 generator. The stock generator is the separately maintained
``steerable_motion`` pack, installed with its ``nkd`` and ``dials`` defaults.
Tests that need it use ``tests/fixtures/steerable_motion``: one flat snapshot
per pack, with no embedded child content, taken from ``SNAPSHOT`` and carrying
no tests of its own.

``host`` makes the host pack the only discoverable pack beside the built-ins
and puts its root on ``sys.path`` so its modules (``generation``, ``h3`` and
``providers``) import as the pack's hooks import them. One copy serves a whole
session, so a module is never loaded from two roots.
"""
from __future__ import annotations

import importlib
import shutil
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

#: The Steerable-Motion commit the snapshot was taken from.
SNAPSHOT = {"repository": "banodoco/Steerable-Motion", "branch": "release/18/main",
            "commit": "eb478967fc9dc7b07663528009fccac3b03641da"}
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "steerable_motion"
HOST = "steerable_motion"
CHILDREN = ("nkd", "dials")
#: Distributions the stock host declares; a group install checks them against this interpreter.
HOST_REQUIREMENTS = ("vibecomfy", "pillow", "jsonschema", "referencing", "pyyaml")


def host_packages() -> dict[str, str]:
    """The installed versions of the host's declared distributions."""
    return {name: _distribution_version(name) for name in HOST_REQUIREMENTS}


def _distribution_version(name: str) -> str:
    """The version of *name*, from its installed metadata or its importable checkout.

    The engine-deps lane puts the VibeComfy checkout on ``sys.path`` without
    installing its dist-info, so ``importlib.metadata`` cannot see it. Fall back
    to the importable package's own checkout so the host's declared requirement
    is checked against the code that will actually run.
    """
    import importlib.metadata

    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return _checkout_version(name)


def _checkout_version(name: str) -> str:
    """Read ``[project].version`` from a package present only as an importable checkout."""
    import importlib.metadata
    import importlib.util
    import tomllib

    spec = importlib.util.find_spec(name)
    origin = getattr(spec, "origin", None)
    if origin is None:
        raise importlib.metadata.PackageNotFoundError(name)
    root = Path(origin).resolve().parent.parent
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8")).get("project") or {}
    canonical = name.lower().replace("_", "-").replace(".", "-")
    distribution = str(project.get("name") or "").lower().replace("_", "-").replace(".", "-")
    if distribution != canonical:
        raise importlib.metadata.PackageNotFoundError(name)
    return str(project["version"])


def host_dependency(collection: Path) -> dict[str, Any]:
    """Group-install options for a pack that depends on the host snapshot.

    The host is a selected root there, not an installed pack: the candidate is
    admitted beside the collection the test made discoverable, and its declared
    requirements are checked against this interpreter's distributions.
    """
    return {"selected_roots": (collection,), "python_packages": host_packages()}


def host_root(collection: Path) -> Path:
    return collection / HOST


def import_module(collection: Path, name: str) -> ModuleType:
    """A module of the snapshot host, refused if it was loaded from another root."""
    root = host_root(collection)
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    module = importlib.import_module(name)
    if not Path(module.__file__).resolve().is_relative_to(root.resolve()):
        raise AssertionError(f"{name} was loaded from {module.__file__}, not the snapshot host")
    return module


def install_engine_facts(collection: Path) -> None:
    """The host installs the engine facts the pack imports nothing for (production: each run action)."""
    from astrid.core.generation.engine_facts import comfyui_facts

    import_module(collection, "h3.engine_facts").install(comfyui_facts())


@pytest.fixture(scope="session")
def steerable_motion_collection(tmp_path_factory) -> Path:
    """A packs directory holding only the host snapshot."""
    collection = tmp_path_factory.mktemp("steerable-motion-collection")
    shutil.copytree(FIXTURE / HOST, collection / HOST, ignore=shutil.ignore_patterns("__pycache__"))
    return collection


@pytest.fixture
def steerable_motion_host(steerable_motion_collection, monkeypatch) -> Path:
    """The host snapshot is discoverable and importable, with engine facts installed.

    Returns the collection; ``import_module(collection, "generation.stages")``
    reaches the pack's own modules.
    """
    from astrid.core.element.registry import clear_default_registry_cache

    monkeypatch.setenv("ASTRID_PACKS_PATH", str(steerable_motion_collection))
    clear_default_registry_cache()
    install_engine_facts(steerable_motion_collection)
    yield steerable_motion_collection
    clear_default_registry_cache()
