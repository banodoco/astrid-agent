"""Split custody cases out after pytest-split has selected its ordinary shard."""

import json
import os
from pathlib import Path

import pytest

SELECTORS = Path(__file__).with_name("custody-selectors.txt").read_text().splitlines()


def is_custody(nodeid):
    return any(
        nodeid == selector or nodeid.startswith((selector + "::", selector + "["))
        for selector in SELECTORS
    )


@pytest.hookimpl(hookwrapper=True, tryfirst=True)
def pytest_collection_modifyitems(config, items):
    yield
    selected = [item for item in items if is_custody(item.nodeid)]
    selected_ids = [item.nodeid for item in selected]
    partition = {"custody": selected_ids, "ordinary": len(items) - len(selected_ids)}
    Path(os.environ["ASTRID_CUSTODY_SHARD"]).write_text(json.dumps(partition))
    if selected:
        selected_items = set(selected)
        items[:] = [item for item in items if item not in selected_items]
        config.hook.pytest_deselected(items=selected)
