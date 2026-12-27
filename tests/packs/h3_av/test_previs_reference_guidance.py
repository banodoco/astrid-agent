"""#3472: the previs-as-reference guidance is re-homed into the base retake docs.

`release/17/shot-planning-docs@9d6c0e10` added it to a `retake/generate/SKILL.md`
that the base no longer has; the base carries the same guidance in
`retake/takes/SKILL.md` and the top-level `SKILL.md` recipe list.
"""
from __future__ import annotations

from pathlib import Path

PACK = Path(__file__).resolve().parents[3] / "astrid/packs/h3_av"


def _prose(relative: str) -> str:
    return " ".join((PACK / relative).read_text(encoding="utf-8").split())


def test_takes_skill_adds_the_previs_as_a_video_reference():
    prose = _prose("docs/retake/takes/SKILL.md")
    assert "previs or blocking video" in prose
    assert "`role: reference`, `modality: video`, `range: [0, duration]`" in prose
    assert "camera move and timing of `<Video 1>`" in prose
    assert "write the camera move out in words" in prose
    assert "without a cut" in prose


def test_top_skill_names_the_previs_video_reference_for_the_references_recipe():
    prose = _prose("docs/SKILL.md")
    assert (
        "a previs or blocking video as a `<Video 1>` reference for camera move and timing"
        in prose
    )
    assert "pushes in continuously, no cut" in prose
