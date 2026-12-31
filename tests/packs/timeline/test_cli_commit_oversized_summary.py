"""One accepted commit, one envelope: the canonical output cap never fails a commit."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from astrid.core.cli.domain_output import render_envelope_json
from astrid.core.receipts.canonical import MAX_CANONICAL_OUTPUT_BYTES, CanonicalizationError
from astrid.packs.timeline.cli_native import _commit_envelope, _print_commit_result

PARSED = SimpleNamespace(json=True, ref="film", project="project-1")


def _raw(data, *, key="key-1"):
    """One authenticated Runtime v2 result whose receipt seals the same data."""
    return {"data": data, "receipt": {
        "receipt_id": "txn-1", "command_kind": "timeline.commit", "idempotency_key": key,
        "request_hash": "a" * 64, "project_id": "project-1", "project_seq": [1, 1],
        "event_ids": ["event-1"], "result": data, "created_at": "2026-01-01T00:00:00+00:00"}}


def _small_data():
    return {"status": "accepted", "accepted_revision_id": "rev-1", "accepted_publication_id": "txn-1",
            "previous_revision_id": "rev-0", "previous_publication_id": "txn-0",
            "document_digest": "sha256:" + "b" * 64, "label": "Small", "merge_mode": "fields",
            "commands": [{"op": "clip.add"}], "steps": [{"id": "one"}],
            "canonical_document": {"schema_version": 1}, "summary": 'Committed "Small".',
            "show_command": "astrid timelines show film --project project-1 --published"}


def _oversized_data():
    data = _small_data()
    data["commands"] = [{"op": "clip.add", "created": [{"ref": "parent/clip:world"}]},
                        {"op": "track.create", "created": [{"ref": "parent/track:V2"}]}]
    data["undo"] = {"publications": ["txn-1"]}
    data["canonical_document"] = {"blob": "y" * (MAX_CANONICAL_OUTPUT_BYTES + 1)}
    return data


def test_small_commit_prints_exactly_the_unchanged_canonical_envelope(capsys):
    """Under the cap nothing about the emitted envelope changes."""
    shown = _commit_envelope(_raw(_small_data()), "key-1")

    assert _print_commit_result(shown, PARSED) == 0

    assert capsys.readouterr().out == render_envelope_json(shown) + "\n"
    envelope = json.loads(render_envelope_json(shown))
    assert envelope["data"]["canonical_document"] == {"schema_version": 1}
    assert envelope["receipt"]["result"] == envelope["data"]
    assert "summary_truncated" not in envelope["data"]


def test_oversized_commit_is_summarized_instead_of_failing(capsys):
    """An accepted result above the cap is identified, never reported as a failure."""
    shown = _commit_envelope(_raw(_oversized_data()), "key-1")
    with pytest.raises(CanonicalizationError):
        render_envelope_json(shown)

    assert _print_commit_result(shown, PARSED) == 0

    text = capsys.readouterr().out
    assert len(text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    envelope = json.loads(text)
    assert envelope["ok"] is True and envelope["error"] is None
    data = envelope["data"]
    assert data["summary_truncated"] is True
    assert data["truncation_reason"] == "canonical_json_output_limit"
    assert data["revision"] == data["accepted_revision_id"] == "rev-1"
    assert data["publication"] == data["accepted_publication_id"] == "txn-1"
    assert data["digest"] == "sha256:" + "b" * 64
    assert data["idempotency_key"] == "key-1"
    assert data["affected_ids"] == ["parent/clip:world", "parent/track:V2"]
    assert data["affected_ids_truncated"] is False
    assert data["command_count"] == 2 and data["step_count"] == 1
    assert data["undo"] == {"publications": ["txn-1"]}
    assert data["show_command"].startswith("astrid timelines show")
    assert data["history_command"].endswith("--json") and "history" in data["history_command"]
    assert "blob" not in json.dumps(data)
    assert envelope["receipt"]["receipt_id"] == "txn-1"
    assert envelope["receipt"]["result"] == data


def test_bounded_summary_bounds_a_very_large_identity_list(capsys):
    """Affected identities are listed up to a fixed bound and the rest are counted."""
    data = _oversized_data()
    data["commands"] = [{"op": "clip.add", "created": [{"ref": f"parent/clip:c{index}"}
                                                       for index in range(200)]}]

    assert _print_commit_result(_commit_envelope(_raw(data), "key-1"), PARSED) == 0

    summary = json.loads(capsys.readouterr().out)["data"]
    assert len(summary["affected_ids"]) == 64
    assert summary["affected_ids_truncated"] is True
    assert summary["affected_ids"][0] == "parent/clip:c0"
