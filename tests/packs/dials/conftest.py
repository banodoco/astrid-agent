"""Lane routing for the pack-local loader tests."""

from __future__ import annotations

from pathlib import Path

import pytest

LOADER_TESTS = Path(__file__).with_name("test_dial_loader.py")


def pytest_itemcollected(item: pytest.Item) -> None:
    """Keep ``test_dial_loader.py`` in the ``engine_deps`` lane on every run.

    The file is pinned by git blob in ``fixtures/source.json`` and marks itself ``engine_deps`` only
    when ``ASTRID_H3_TESTKIT_ENGINE`` is set. Its loader fixture imports torch, safetensors and
    ComfyUI's ``folder_paths``, which the default unit lane does not install. The mark is added
    here unconditionally while the items are collected: the default lane's ``-m`` expression then
    deselects the ids, and a run that selects ``engine_deps`` still collects them.
    """

    if item.path == LOADER_TESTS:
        item.add_marker(pytest.mark.engine_deps)
