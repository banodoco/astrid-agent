"""CS-16: a second pack selects the real pinned CPU dependency lane."""
import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.engine_deps


def test_toy_pack_runs_with_cpu_engine_dependencies():
    import torch

    assert os.environ["CUDA_VISIBLE_DEVICES"] == ""
    assert torch.version.cuda is None
    assert (Path(os.environ["ASTRID_H3_TESTKIT_ENGINE"]) / "comfy").is_dir()
    assert torch.tensor([2, 3], device="cpu").sum().item() == 5
