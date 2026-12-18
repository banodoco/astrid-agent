"""A submitted (``--no-wait``) generation must be followed, not polled.

The H3, Retake takes and generation skills each admit a job and then hand it on.
Each must name the follow command for an admitted task, so an agent that submits
a job watches it to completion instead of discovering a failure at the next
``tasks list`` poll (astrid-dev#3474).
"""
from __future__ import annotations

from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILLS = {
    "h3": ROOT / "astrid/packs/h3_av/docs/SKILL.md",
    "retake-takes": ROOT / "astrid/packs/h3_av/docs/retake/takes/SKILL.md",
    "generation": ROOT / "astrid/packs/generation/docs/SKILL.md",
}


@pytest.mark.parametrize("name", sorted(SKILLS))
def test_skill_names_the_follow_command_for_admitted_tasks(name: str) -> None:
    text = SKILLS[name].read_text(encoding="utf-8")
    assert "--no-wait" in text, f"{name} skill never mentions --no-wait"
    assert "tasks follow" in text, f"{name} skill does not tell the reader to follow admitted tasks"
