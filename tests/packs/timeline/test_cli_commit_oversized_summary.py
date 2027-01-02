"""One commit result, one envelope: the canonical output cap never invents or loses an outcome."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from astrid.core.cli.domain_output import render_envelope_json
from astrid.core.receipts.canonical import MAX_CANONICAL_OUTPUT_BYTES, CanonicalizationError
from astrid.packs.timeline.cli_native import _commit_envelope, _print_commit_result
from astrid.sdk.contracts import DomainResult, ErrorObject

PARSED = SimpleNamespace(json=True, ref="film", project="project-1", dry_run=False)


def _raw(data, *, key="key-1"):
    """One Runtime v2 result whose receipt seals the same data."""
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


def _oversized_data(**overrides):
    data = _small_data()
    data["commands"] = [{"op": "clip.add", "created": [{"ref": "parent/clip:world"}]},
                        {"op": "track.create", "created": [{"ref": "parent/track:V2"}]}]
    data["undo"] = {"publications": ["txn-1"]}
    data["canonical_document"] = {"blob": "y" * (MAX_CANONICAL_OUTPUT_BYTES + 1)}
    data.update(overrides)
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


def test_oversized_accepted_commit_is_summarized_with_its_whole_identity(capsys):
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
    assert "durable" in data["notice"] and "blob" not in json.dumps(data)
    assert envelope["receipt"]["receipt_id"] == "txn-1"
    assert envelope["receipt"]["result"] == data


def test_oversized_preview_is_summarized_as_a_preview(capsys):
    """A preview above the cap stays a preview: nothing is claimed to be published."""
    preview = {"status": "preview", "label": "Add media", "summary": "would add 1 media clip",
               "commands": [{"op": "track.create"}, {"op": "clip.add-media"}], "steps": [{"id": "one"}],
               "show_command": "astrid timelines show film --project project-1",
               "canonical_document": {"blob": "y" * (MAX_CANONICAL_OUTPUT_BYTES + 1)}}
    shown = _commit_envelope({"data": preview, "receipt": None}, "key-1")
    parsed = SimpleNamespace(json=True, ref="film", project="project-1", dry_run=True)
    with pytest.raises(CanonicalizationError):
        render_envelope_json(shown)

    assert _print_commit_result(shown, parsed) == 0

    envelope = json.loads(capsys.readouterr().out)
    assert envelope["ok"] is True and envelope["error"] is None
    assert envelope["receipt"] is None
    data = envelope["data"]
    assert data["status"] == "preview" and data["dry_run"] is True
    assert data["preview_truncated"] is True and data["command_count"] == 2
    assert "nothing was committed" in data["notice"].lower()
    assert not {"accepted_publication_id", "publication", "accepted_revision_id", "undo"} & set(data)
    assert "durable" not in json.dumps(data)


def test_oversized_refusal_keeps_its_own_outcome(capsys):
    """A refusal above the cap keeps ``ok: false``, its code and its exit status."""
    details = {"status": "conflict", "current": {"revision_id": "rev-9"},
               "diff": "d" * (MAX_CANONICAL_OUTPUT_BYTES // 2)}
    error = ErrorObject("conflict", "The timeline changed since this list was made.\n" + "detail " * 800_000,
                        details)
    shown = DomainResult.failure(error, idempotency_key="key-1")
    with pytest.raises(CanonicalizationError):
        render_envelope_json(shown)

    assert _print_commit_result(shown, PARSED) == 1

    text = capsys.readouterr().out
    assert len(text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    envelope = json.loads(text)
    assert envelope["ok"] is False and envelope["data"] is None
    assert envelope["error"]["code"] == "conflict"
    assert "The timeline changed since this list was made." in envelope["error"]["message"]
    assert len(envelope["error"]["message"]) <= 4096
    assert envelope["error"]["details"]["status"] == "conflict"
    assert envelope["error"]["details"]["current"] == {"revision_id": "rev-9"}
    assert "refusal" in envelope["error"]["details"]["notice"].lower()
    assert "durable" not in json.dumps(envelope)


def test_oversized_refusal_bounds_a_near_cap_mapping_key_and_message(capsys):
    """A key too long to write out cannot push a bounded refusal past the cap."""
    details = {"k" * (MAX_CANONICAL_OUTPUT_BYTES - 512): "v"}
    error = ErrorObject("validation_error", "the field is wrong. " * 100_000, details)
    shown = DomainResult.failure(error, idempotency_key="key-1")
    with pytest.raises(CanonicalizationError):
        render_envelope_json(shown)

    assert _print_commit_result(shown, PARSED) == 1

    text = capsys.readouterr().out
    assert 0 < len(text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    envelope = json.loads(text)
    assert envelope["ok"] is False and envelope["data"] is None
    assert envelope["error"]["code"] == "validation_error"
    assert envelope["error"]["message"].startswith("the field is wrong.")
    assert len(envelope["error"]["message"]) <= 4096
    assert all(len(key) <= 4096 for key in envelope["error"]["details"])
    assert "v" in envelope["error"]["details"].values()


def test_oversized_refusal_bounds_a_richly_populated_numeric_container(capsys):
    """Numbers are charged like texts, so a refusal full of wide integers still prints.

    This is a guard rather than a red case: ``ErrorObject`` itself refuses details
    whose canonical form exceeds the cap, so a refusal can only reach the encoder
    through its key and message overhead — proven by the key case above — while the
    numbers it may carry are bounded here and by ``_renders_within_cap``.
    """
    wide = 10 ** 4_000
    details = {f"n{index}": [wide] * 8 for index in range(48)}
    error = ErrorObject("conflict", "these numbers belong to another timeline. " * 20_000, details)
    shown = DomainResult.failure(error, idempotency_key="key-1")

    assert _print_commit_result(shown, PARSED) == 1

    text = capsys.readouterr().out
    assert 0 < len(text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    envelope = json.loads(text)
    assert envelope["ok"] is False and envelope["data"] is None
    assert envelope["error"]["code"] == "conflict"
    assert "these numbers belong to another timeline." in envelope["error"]["message"]
    assert envelope["error"]["details"]["n0"][0] == wide
    assert len(envelope["error"]["details"]["n0"]) == 8
    assert "durable" not in json.dumps(envelope)


def test_oversized_accepted_summary_bounds_a_richly_populated_numeric_undo(capsys):
    """Numbers, keys and container structure are charged too, not only texts.

    The accepted summary is the one bounded stand-in that copies a container it
    cannot predict — ``undo`` — so a grid of wide integers there has to be
    bounded by the same budget that bounds a long label.
    """
    wide = 10 ** 4_000
    grid = {f"row{index}": [wide] * 64 for index in range(64)}
    shown = _commit_envelope(_raw(_oversized_data(undo={"publications": grid, "steps": grid})), "key-1")
    with pytest.raises(CanonicalizationError):
        render_envelope_json(shown)

    assert _print_commit_result(shown, PARSED) == 0

    text = capsys.readouterr().out
    assert 0 < len(text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    envelope = json.loads(text)
    assert envelope["ok"] is True and envelope["error"] is None
    data = envelope["data"]
    assert data["revision"] == "rev-1" and data["publication"] == "txn-1"
    assert data["history_command"].endswith("--json")
    # The budget runs out inside the first row: what it kept is exact, what it
    # dropped is counted in place.
    publications = data["undo"]["publications"]
    assert set(publications) == {"row0", "..."}
    assert publications["row0"][0] == wide
    assert publications["row0"][-1].endswith("more)")
    assert envelope["receipt"]["result"] == data


def test_a_bounded_receipt_keeps_every_event_id_exactly_as_runtime_sealed_it(capsys):
    """A receipt short enough to print keeps all seventy of its event ids, verbatim.

    The bounded stand-in may drop the copy of the result, which is what made the
    envelope too large. It may not touch the event ids: they are the receipt's own
    evidence, and a summary that printed ``event-000``..``event-063`` plus a
    ``(+6 more)`` entry would be reporting ids that Runtime never sealed.
    """
    events = [f"event-{index:03d}" for index in range(70)]
    raw = _raw(_oversized_data())
    raw["receipt"]["event_ids"] = events
    shown = _commit_envelope(raw, "key-1")
    with pytest.raises(CanonicalizationError):
        render_envelope_json(shown)

    assert _print_commit_result(shown, PARSED) == 0

    text = capsys.readouterr().out
    assert len(text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    envelope = json.loads(text)
    assert envelope["ok"] is True and envelope["error"] is None
    assert envelope["receipt"]["event_ids"] == events
    assert len(envelope["receipt"]["event_ids"]) == 70
    assert not [event for event in envelope["receipt"]["event_ids"] if "more)" in event]
    assert envelope["receipt"]["receipt_id"] == "txn-1"
    assert envelope["receipt"]["result"] == envelope["data"]


def test_a_receipt_whose_event_ids_exceed_the_cap_is_omitted_never_truncated(capsys):
    """Event ids too long to print whole lose the receipt, never an id.

    Printing part of the list — or a ``(+N more)`` placeholder — would put ids in
    the operator's hands that no receipt ever carried. The identity is what the
    operator needs, and it is preserved exactly; the receipt itself is dropped,
    and the data says why.
    """
    events = [f"event-{index:03d}-" + "e" * 65_500 for index in range(70)]
    raw = _raw(_oversized_data())
    raw["receipt"]["event_ids"] = events
    shown = _commit_envelope(raw, "key-1")
    with pytest.raises(CanonicalizationError):
        render_envelope_json(shown)

    assert _print_commit_result(shown, PARSED) == 0

    text = capsys.readouterr().out
    assert len(text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    envelope = json.loads(text)
    assert envelope["ok"] is True and envelope["error"] is None
    assert envelope["receipt"] is None
    data = envelope["data"]
    assert data["receipt_omitted_due_to_size"] is True
    assert data["revision"] == data["accepted_revision_id"] == "rev-1"
    assert data["publication"] == data["accepted_publication_id"] == "txn-1"
    assert data["truncation_reason"] == "canonical_json_output_limit"
    # Not one id survived, whole or clipped, and none was invented in their place.
    assert "event-" not in text
    assert "more)" not in text


def test_bounded_summary_stays_below_the_cap_for_any_pathological_result(capsys):
    """Every text, list and mapping a summary keeps is bounded, whatever the result holds."""
    data = _oversized_data(label="L" * 6_000_000, summary="S" * 6_000_000,
                           show_command="C" * 6_000_000,
                           undo={"publications": [f"txn-{index}" for index in range(20_000)]},
                           commands=[{"op": "clip.add",
                                      "created": [{"ref": f"parent/clip:c{index}"} for index in range(20_000)]}])
    shown = _commit_envelope(_raw(data), "key-1")

    assert _print_commit_result(shown, PARSED) == 0

    text = capsys.readouterr().out
    assert 0 < len(text.encode("utf-8")) < MAX_CANONICAL_OUTPUT_BYTES
    summary = json.loads(text)["data"]
    assert len(summary["affected_ids"]) == 64 and summary["affected_ids_truncated"] is True
    assert summary["affected_ids"][0] == "parent/clip:c0"
    assert len(summary["label"]) <= 4096 and len(summary["summary"]) <= 4096
    assert len(summary["show_command"]) <= 4096
    # A bounded list keeps its first items and counts the rest in place.
    assert summary["undo"]["publications"][:64] == [f"txn-{index}" for index in range(64)]
    assert summary["undo"]["publications"][-1] == "(+19936 more)"
