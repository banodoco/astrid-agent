"""Issue 1430: restore a removed word-anchored shot clip exactly.

Structural checks only: success is the landed clip row and the refusal is the
failure reason code with the head left unchanged.
"""
from __future__ import annotations

import copy

import pytest

from astrid.sdk.timeline.commit import _digest, bundle_from_document, create_runtime_commit_service
from astrid.sdk.timeline.compiler import TimingCompileError
from astrid.sdk.timeline.emitter import emit_document_commands
from astrid.sdk.timeline._commit_timing_validation import validate_candidate_timing
from astrid.sdk.timeline.capture import capture_track_create
from tests.sdk.test_timeline_commit_provider import (
    CommitRejected,
    DetachedPort,
    DetachedRealm,
)
from tests.sdk.test_timeline_commit_provider import runtime_abi  # noqa: F401
from tests.sdk.test_timeline_retained_nudge_guidance import _canonical_nudge_inputs


def _realm():
    bundle, capture = _canonical_nudge_inputs("stop")
    document = copy.deepcopy(bundle["source_mapping"]["_runtime_document"])
    realm = DetachedRealm(document)
    realm.retained_sources[_digest(capture["pin"])] = copy.deepcopy(capture)
    realm.live_sources[_digest(capture["pin"])] = copy.deepcopy(capture)
    return realm, capture


def _head_bundle(realm):
    return bundle_from_document(realm.documents[realm.head["revision_id"]])


def _shot_clips(bundle):
    shot_id = bundle["placements"][0]["shot_id"]
    return bundle["shots"][shot_id]["internal_timeline"]["clips"]


def _call(realm, commands):
    context = realm.context(commands)
    return create_runtime_commit_service().commit(context, DetachedPort(realm, context))


def _remove_card(realm):
    bundle = _head_bundle(realm)
    working = copy.deepcopy(bundle)
    clips = _shot_clips(working)
    removed = next(c for c in clips if c["id"] == "card")
    clips[:] = [c for c in clips if c["id"] != "card"]
    result = _call(realm, emit_document_commands(bundle, working))
    assert result["data"]["status"] == "accepted"
    return result["receipt"]["receipt_id"], removed


def _inverse(*publications):
    return {"schema_version": 1, "op": "timeline.inverse", "version": "1",
            "select": None, "args": {"publications": list(publications)}}


def test_inverse_restores_removed_word_anchored_shot_clip_exactly():
    realm, _ = _realm()
    publication, removed = _remove_card(realm)
    assert [c["id"] for c in _shot_clips(_head_bundle(realm))] == ["voice"]

    result = _call(realm, [_inverse(publication)])

    assert result["data"]["status"] == "accepted"
    restored = next(c for c in _shot_clips(_head_bundle(realm)) if c["id"] == "card")
    assert restored == removed


def test_inverse_restore_commits_atomically_with_ordinary_edit_elsewhere():
    realm, _ = _realm()
    removal_pub, removed = _remove_card(realm)

    track = capture_track_create(_head_bundle(realm), "parent",
                                 {"id": "later-track", "kind": "audio"})
    result = _call(realm, [_inverse(removal_pub), track])

    assert result["data"]["status"] == "accepted"
    landed = _head_bundle(realm)
    by_id = {c["id"]: c for c in _shot_clips(landed)}
    assert by_id["card"] == removed
    parent_tracks = landed["parent"]["config"]["tracks"]
    assert "later-track" in {row["id"] for row in parent_tracks}


def test_timeline_restore_to_revision_with_clip_restores_word_anchor():
    realm, capture = _realm()
    source_document = copy.deepcopy(realm.documents[realm.head["revision_id"]])
    _publication, removed = _remove_card(realm)
    pin = {key: source_document["parent_revision"][key]
           for key in ("revision_id", "content_digest")}
    call = {"schema_version": 1, "op": "timeline.restore", "version": "1",
            "select": None, "args": pin}

    result = _call(realm, [call])

    assert result["data"]["status"] == "accepted"
    restored = next(c for c in _shot_clips(_head_bundle(realm)) if c["id"] == "card")
    assert restored == removed


def test_ordinary_restore_of_reserved_id_still_refuses_and_keeps_head():
    realm, _ = _realm()
    _, removed = _remove_card(realm)
    head_before = copy.deepcopy(realm.head)

    bundle = _head_bundle(realm)
    working = copy.deepcopy(bundle)
    _shot_clips(working).append(copy.deepcopy(removed))
    with pytest.raises(CommitRejected) as error:
        _call(realm, emit_document_commands(bundle, working))

    assert error.value.failure["details"]["reason"] == "identity_collision"
    assert realm.head == head_before


def test_ordinary_restore_under_fresh_id_still_refuses_and_keeps_head():
    realm, _ = _realm()
    _, removed = _remove_card(realm)
    head_before = copy.deepcopy(realm.head)

    bundle = _head_bundle(realm)
    working = copy.deepcopy(bundle)
    fresh = copy.deepcopy(removed)
    fresh["id"] = "card-restored"
    _shot_clips(working).append(fresh)
    with pytest.raises(CommitRejected) as error:
        _call(realm, emit_document_commands(bundle, working))

    assert error.value.failure["details"]["reason"] == "invalid_document"
    assert realm.head == head_before


def test_inverse_restore_refuses_when_narration_moved_after_removal():
    realm, _ = _realm()
    publication, _removed = _remove_card(realm)

    bundle = _head_bundle(realm)
    working = copy.deepcopy(bundle)
    voice = next(c for c in _shot_clips(working) if c["id"] == "voice")
    voice["at"] += 0.5
    moved = _call(realm, emit_document_commands(bundle, working))
    assert moved["data"]["status"] == "accepted"
    head_before = copy.deepcopy(realm.head)

    with pytest.raises(CommitRejected):
        _call(realm, [_inverse(publication)])

    assert realm.head == head_before
    assert "card" not in {c["id"] for c in _shot_clips(_head_bundle(realm))}


def _unit_bundles():
    source, capture = _canonical_nudge_inputs("stop")
    source["source_mapping"]["pinned_documents"] = [copy.deepcopy(capture)]
    baseline = copy.deepcopy(source)
    clips = _shot_clips(baseline)
    clips[:] = [c for c in clips if c["id"] != "card"]
    return source, baseline


def _card_row(bundle):
    return next(c for c in _shot_clips(bundle) if c["id"] == "card")


def test_validation_accepts_only_authenticated_exact_restoration():
    source, baseline = _unit_bundles()
    candidate = copy.deepcopy(source)
    row = _card_row(source)
    occ = candidate["placements"][0]["occurrence_id"]
    site_ref = f"occurrence:{occ}/clip:card"
    inverse_record = {
        "command": {"op": "timeline.inverse"},
        "writes": [{
            "ref": site_ref, "path": [],
            "before": {"state": "absent"},
            "after": {"state": "present", "value": copy.deepcopy(row)},
        }],
    }

    # No restoration authority: an exact authored copy is not authenticated.
    with pytest.raises(TimingCompileError):
        validate_candidate_timing(
            candidate, baseline=baseline, source_bundles=[source], restoration_records=())

    # The authenticated inverse write restores the exact row and binding.
    validate_candidate_timing(
        candidate, baseline=baseline, source_bundles=[source],
        restoration_records=[inverse_record])

    # An ordinary authored write to the same clip disqualifies the restore.
    authored_record = {
        "command": {"op": "doc.patch"},
        "writes": [{
            "ref": site_ref, "path": ["at"],
            "before": {"state": "present", "value": row["at"]},
            "after": {"state": "present", "value": row["at"]},
        }],
    }
    with pytest.raises(TimingCompileError):
        validate_candidate_timing(
            candidate, baseline=baseline, source_bundles=[source],
            restoration_records=[inverse_record, authored_record])

    # A changed narration position in the candidate breaks the exact proof.
    drifted = copy.deepcopy(candidate)
    next(c for c in _shot_clips(drifted) if c["id"] == "voice")["at"] += 0.5
    with pytest.raises(TimingCompileError):
        validate_candidate_timing(
            drifted, baseline=baseline, source_bundles=[source],
            restoration_records=[inverse_record])
