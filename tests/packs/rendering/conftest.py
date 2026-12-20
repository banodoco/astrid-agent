"""Shared native Remotion host fixtures for rendering tests."""

import pytest

from tests.packs.rendering.test_scene_host import host_project, native_host  # noqa: F401


@pytest.fixture(autouse=True)
def restore_layer_registry():
    """Put the process-wide layer registry back exactly as it was, so no probe pack leaks.

    ``base.discover(packs_root=..., refresh=True)`` registers pack layers and broken
    modules process-wide. A test that scans a temporary packs root must not leak that
    state into later tests in the same run: a leaked ``_BROKEN`` entry would otherwise
    print as the first line of an unrelated ``timelines lint`` run.
    """
    from astrid.packs.rendering.actions.timeline_visualize.layers import (
        base,
        builtin,  # noqa: F401  (imported before the snapshot: built-ins must survive restore)
        builtin_checks,  # noqa: F401
    )

    saved = (dict(base._CHECKS), dict(base._REGISTRY), dict(base._BROKEN), base._DISCOVERED)
    yield
    base._CHECKS.clear()
    base._CHECKS.update(saved[0])
    base._REGISTRY.clear()
    base._REGISTRY.update(saved[1])
    base._BROKEN.clear()
    base._BROKEN.update(saved[2])
    base._DISCOVERED = saved[3]
