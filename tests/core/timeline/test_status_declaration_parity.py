"""Plan 126 RS1.9: the Agent keeps the same clips as Runtime and App for one document.

The fixture is byte-identical in the three repositories (sha256 pinned below);
each repository's test reads the same cases and expects the same kept clip
ids or the same refusal.
"""

from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

import jsonschema
import pytest

from astrid.core.timeline.banodoco_composer import Timeline

# The same bytes are at astrid-runtime tests/fixtures/ and astrid-app
# tests/fixtures/timeline-status/.
FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "timeline-status" / "timeline_status_declaration_parity.json"
FIXTURE_SHA256 = "218f05d167c623d4899936e2fc99f03591140ed933934dc4bf1e0c7648b33ab3"


def _cases():
    raw = FIXTURE.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == FIXTURE_SHA256, "parity fixture drifted from the shared copy"
    for case in json.loads(raw)["cases"]:
        meta = None if case["declarations"] is None else {"astrid": {"statuses": copy.deepcopy(case["declarations"])}}
        yield meta, case


def _timeline(meta):
    timeline = copy.deepcopy(json.loads(FIXTURE.read_text(encoding="utf-8"))["document"])
    if meta is not None:
        timeline["meta"] = meta
    return timeline


@pytest.mark.parametrize("meta,case", list(_cases()), ids=[case["id"] for _, case in _cases()])
def test_agent_keeps_the_fixture_clips(meta, case):
    if case.get("refused"):
        with pytest.raises((ValueError, jsonschema.ValidationError)):
            Timeline(_timeline(meta)).for_render().to_json_data()
        return
    rendered = Timeline(_timeline(meta)).for_render().to_json_data()
    assert [clip["id"] for clip in rendered["clips"]] == case["kept"]
    # RS1.7 is unchanged: rendering permission comes only from the document.
    undeclared = Timeline(_timeline(None)).for_render().to_json_data()
    assert [clip["id"] for clip in undeclared["clips"]] == ["output-clip"]
