"""The staged Retake pack as a flat test snapshot (Plan 143 / RT-3a).

``tests/fixtures/retake/retake`` is poms_packs ``retake/`` at the RT-1 draft, with no tests of its
own. ``strip_embedded_retake`` turns a copy of the ``steerable_motion`` snapshot, which still embeds
the Retake skills, into the host a release publishes once Retake is its own pack.
"""
from __future__ import annotations

import re
import shutil
from pathlib import Path

#: The poms_packs commit the snapshot was taken from.
SNAPSHOT = {"repository": "banodoco/poms_packs", "commit": "6acd920966d6b3f93bbbd61ae50f705ad867885d"}
FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "retake"
RETAKE = "retake"
WORKSTREAMS = ("setup", "story", "previs", "shots", "materials", "voice", "takes", "finish")
#: The nine skill ids of the installed pack.
SKILL_IDS = (RETAKE, *(f"{RETAKE}-{name}" for name in WORKSTREAMS))


def strip_embedded_retake(host: Path) -> None:
    """The host as the Retake switch publishes it: no Retake skills, documents or links."""
    shutil.rmtree(host / "docs" / "retake")
    manifest = host / "pack.yaml"
    text = re.sub(r"- kind: \w+\n  path: docs/retake/[^\n]+\n", "", manifest.read_text(encoding="utf-8"))
    manifest.write_text(text, encoding="utf-8")
    skill = host / "docs" / "SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8").replace(
        "start with [Retake](retake/SKILL.md) and its\n[scene checklist](retake/checklist.md), which tracks progress and\n",
        "start with the separately installed Retake pack, which tracks progress and\n"), encoding="utf-8")
