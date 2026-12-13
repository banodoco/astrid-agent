"""Unit-lane stand-ins for the pack-local loader tests."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

LOADER_TESTS = Path(__file__).with_name("test_dial_loader.py")
ENGINE = "ASTRID_H3_TESTKIT_ENGINE"


@pytest.fixture(autouse=True)
def unit_lane_folder_paths(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Stand in for ComfyUI's ``folder_paths`` where no engine checkout is configured.

    The loader fixture is part of the pinned source receipt in ``fixtures/source.json``
    (``test_dial_library_binding.py`` asserts its git blob), so the stand-in lives here and
    not in that file. With ``ASTRID_H3_TESTKIT_ENGINE`` set, the engine lane imports the
    real module unchanged.
    """

    if Path(request.module.__file__) != LOADER_TESTS or os.environ.get(ENGINE):
        return
    stub = types.ModuleType("folder_paths")
    monkeypatch.setattr(stub, "get_input_directory", lambda: pytest.fail("engine input directory is unset"),
                        raising=False)
    monkeypatch.setitem(sys.modules, "folder_paths", stub)
