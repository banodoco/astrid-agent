"""CC-12: one canonical home for timeline edits, not a detached writer."""

from pathlib import Path
import re

import pytest

ROOT = Path(__file__).resolve().parents[1]
TIMELINE = ROOT / "astrid/packs/timeline/docs/SKILL.md"
HEADING = "## Editing a timeline"
ANCHOR = "#editing-a-timeline"
LINK_SOURCES = (
    "astrid/packs/rendering/docs/SKILL.md",
    "astrid/packs/rendering/docs/references/document-checkout.md",
    "astrid/packs/rendering/docs/references/render-inspect-transfer.md",
    "docs/timeline-editing-guide.md",
)


def test_one_home_covers_accepted_route_and_outcomes():
    text = TIMELINE.read_text(encoding="utf-8")
    assert text.count(HEADING + "\n") == 1
    section = text.split(HEADING + "\n\n", 1)[1].split("\n## ", 1)[0].strip()
    assert "\n\n" not in section, "keep the editing guidance in one paragraph"
    for phrase in (
        "edit only the timeline the person named",
        "Timeline.commit",
        "a function for an intent",
        "a reviewed list for an exact decision",
        "one idempotency key per change",
        "DS-4 and CC-4b",
        "ASTRID_SESSION",
        "same key and writer",
        "exact saved request and fence",
        "do not build a new request",
        "tell the person if it stays unavailable",
        "sandbox or duplicate, never to the timeline the owner is viewing",
        "do not assume deferred precise-read tracking",
    ):
        assert phrase in section, phrase
    for outcome in ("accepted", "moved", "refused", "unavailable"):
        assert section.count("**" + chr(96) + outcome + chr(96) + "**") == 1
    for path in _skill_files():
        if path != TIMELINE:
            assert section not in path.read_text(encoding="utf-8"), path


def _skill_files():
    for directory in ("astrid", "docs", "examples", "tests/fixtures"):
        yield from sorted((ROOT / directory).rglob("SKILL.md"))


@pytest.mark.parametrize("relative", LINK_SOURCES)
def test_rendering_and_guides_link_to_home(relative):
    path = ROOT / relative
    links = re.findall(r"\[[^\]]+\]\(([^)]+)\)", path.read_text(encoding="utf-8"))
    destinations = [
        (path.parent / link.removesuffix(ANCHOR)).resolve()
        for link in links
        if link.endswith(ANCHOR) and "://" not in link
    ]
    assert TIMELINE.resolve() in destinations, relative


def test_no_skill_teaches_checkout_and_publish_as_write_path():
    # Inspect all repository skill source directories, including subskills.
    # No grandfathered paths: an obsolete route must be corrected, not skipped.
    forbidden = (
        r"\btimelines\s+checkout\b",
        r"\bcheckout.and.publish\b",
        r"\bedits\s+are\s+published\s+through\s+the\s+detached\s+authoring\s+bundle\b",
        r"\bdetached\s+(?:timeline\s+)?candidate\s*,?\s+then\s+publish\b",
    )
    findings = []
    for path in _skill_files():
        text = path.read_text(encoding="utf-8")
        for pattern in forbidden:
            match = re.search(pattern, text, flags=re.IGNORECASE)
            if match:
                line = text.count("\n", 0, match.start()) + 1
                findings.append(f"{path.relative_to(ROOT)}:{line}: {match.group()}")
    assert not findings, "\n".join(findings)


def test_checkout_reference_is_not_a_second_writer():
    text = (ROOT / LINK_SOURCES[1]).read_text(encoding="utf-8")
    assert "Do not execute detached publication." in text
    assert "publication boundary remains" not in text
