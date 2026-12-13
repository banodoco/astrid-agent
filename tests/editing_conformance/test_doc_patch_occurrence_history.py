"""Occurrence history replays exact rows at each sequential effect boundary."""
from __future__ import annotations

import copy

import pytest

from astrid.sdk.timeline._command_state import CommandError, present
from astrid.sdk.timeline._commit_patch import _managed_boundaries
from astrid.sdk.timeline._doc_patch import Closure
from astrid.sdk.timeline.commit import _digest, _manifest, bundle_from_document
from tests.editing_conformance.test_doc_patch_occurrence_reorder import move, snapshot
from tests.editing_conformance.test_doc_patch_v2 import change, patch, submit
from tests.sdk.test_timeline_commit_provider import CommitRejected, DetachedRealm, inverse
from tests.sdk.test_timeline_commit_provider import runtime_abi as runtime_abi
from tests.sdk.test_timeline_commit_provider_document import document_fixture


@pytest.mark.parametrize('ordered', [False, True])
def test_occurrence_membership_read_ignores_move_but_order_read_conflicts(ordered):
    document = document_fixture()
    realm = DetachedRealm(document)
    base = copy.deepcopy(realm.head)
    submit(realm, patch(move(document)), reads=[])
    read = {'kind': 'collection', 'ref': 'parent', 'path': ['occurrences'],
            'members': ['occ-a', 'occ-b'], 'order': ['occ-a', 'occ-b'] if ordered else None}
    command = patch(change(['name'], present('Renamed Film'), 'Ordered Film'))
    before = snapshot(realm)
    if ordered:
        with pytest.raises(CommitRejected) as error:
            submit(realm, command, reads=[read], base=base)
        assert error.value.failure['details']['reason'] == 'selection_changed'
        assert snapshot(realm) == before
    else:
        result = submit(realm, command, reads=[read], base=base)
        assert result['data']['status'] == 'rebased'
        assert result['data']['canonical_document']['parent_revision']['payload']['occurrences'] == (
            list(reversed(document['parent_revision']['payload']['occurrences'])))


def test_history_replays_move_timing_and_move_at_their_sequential_boundaries():
    document = document_fixture()
    realm = DetachedRealm(document)
    base = copy.deepcopy(realm.head)
    staged = copy.deepcopy(document)
    rows = staged['parent_revision']['payload']['occurrences']
    rows.reverse()
    rows[0]['placement']['start_ms'] = 0
    submit(realm, patch(move(document), change(
        ['occurrences', 'occurrence_id:occ-b', 'placement', 'start_ms'], present(10000), 0),
        move(staged, 'occ-a')), reads=[])
    result = submit(realm, patch(change(['name'], present('Renamed Film'), 'Ordered Film')),
                    reads=[], base=base)
    assert result['data']['status'] == 'rebased'
    expected = document['parent_revision']['payload']['occurrences']
    expected[1]['placement']['start_ms'] = 0
    assert result['data']['canonical_document']['parent_revision']['payload']['occurrences'] == expected


@pytest.mark.parametrize('aba', [False, True])
def test_native_row_write_after_history_move_still_guards_stale_reorder(aba):
    realm = DetachedRealm()
    document = realm.documents[realm.head['revision_id']]
    submit(realm, patch(move(document)), reads=[])
    base = copy.deepcopy(realm.head)
    document = copy.deepcopy(realm.documents[base['revision_id']])
    path = ['occurrences', 'occurrence_id:occ-b', 'unknown', 'literal']
    submit(realm, patch(change(path, present('chapter-shot'), 'peer')), reads=[])
    write = realm.entries[-1]['records']['commands'][0]['writes'][0]
    assert write['ref'] == 'occurrence:occ-b' and write['path'] == ['unknown', 'literal']
    if aba:
        submit(realm, patch(change(path, present('peer'), 'chapter-shot')), reads=[])
    before = snapshot(realm)
    with pytest.raises(CommitRejected) as error:
        submit(realm, patch(move(document, after='occ-a')), reads=[], base=base)
    assert error.value.failure['details']['reason'] == 'value_conflict'
    assert snapshot(realm) == before


@pytest.mark.parametrize('damage', ['owner', 'pin', 'opaque', 'order', 'membership', 'anchor', 'output'])
def test_history_move_requires_exact_physical_row_order_and_output(damage):
    document = document_fixture()
    realm = DetachedRealm(document)
    submit(realm, patch(move(document)), reads=[])
    entry = copy.deepcopy(realm.entries[-1])
    effect = entry['records']['steps'][0]['patch'][0]
    if damage in ('owner', 'pin'):
        effect['before']['value'][{'owner': 'shot_id', 'pin': 'shot_revision_id'}[damage]] = 'foreign'
    elif damage == 'opaque':
        effect['before']['value']['unknown']['literal'] = 'forged'
    elif damage == 'order':
        effect['order_before'].reverse()
    elif damage == 'membership':
        effect['order_before'].pop()
    else:
        effect['after_id'] = 'foreign' if damage == 'anchor' else 'occ-a'
    before = Closure(bundle_from_document(document))
    after = Closure(bundle_from_document(realm.documents[realm.head['revision_id']]))
    original = copy.deepcopy((before.document, after.document))
    with pytest.raises(CommandError) as error:
        list(_managed_boundaries(entry, before, after))
    assert error.value.kind == 'history_unavailable'
    assert (before.document, after.document) == original


def _cut(occurrence_id, duration_ms, before_ms=10000):
    return patch(change(['occurrences', f'occurrence_id:{occurrence_id}', 'duration_ms'],
                        present(before_ms), duration_ms))


def _rows(document):
    return {row['occurrence_id']: row
            for row in document['parent_revision']['payload']['occurrences']}


def _assert_cut_landed(realm, result, document, occurrence_id, duration_ms):
    assert result['data']['status'] == 'accepted'
    landed = result['data']['canonical_document']
    original = _rows(document)
    rows = _rows(landed)
    other = 'occ-a' if occurrence_id == 'occ-b' else 'occ-b'
    assert rows[other] == original[other]
    assert rows[occurrence_id] == {**original[occurrence_id], 'duration_ms': duration_ms}
    for key in ('shot_revisions', 'internal_timeline_revisions', 'dependency_manifest'):
        assert landed[key] == document[key]
    assert realm.head['revision_id'] == landed['parent_revision']['revision_id']


# SWN-1 recorded the boundary; SWN-3 saves the chosen window: both uses place
# the same shot whose retained child ends at 7s, and cutting the second use to
# exactly 7000 ms, 1 ms short of it, or 500 ms below it all land with the first
# use and the shared child intact, because only the placement window changed.
# A window ending at the retained clip's start (5000 ms) or before it
# (4000 ms) is accepted too: both projections drop that clip there.
@pytest.mark.parametrize(('duration_ms', 'accepted'),
                         [(7000, True), (6999, True), (6500, True), (5000, True), (4000, True)])
def test_second_use_cut_records_child_end_boundary_and_refusal_history(duration_ms, accepted):
    document = document_fixture()
    realm = DetachedRealm(document)
    before = snapshot(realm)
    if accepted:
        result = submit(realm, _cut('occ-b', duration_ms), reads=[])
        _assert_cut_landed(realm, result, document, 'occ-b', duration_ms)
    else:
        with pytest.raises(CommitRejected) as error:
            submit(realm, _cut('occ-b', duration_ms), reads=[])
        assert error.value.failure['details']['reason'] == 'invalid_document'
        assert snapshot(realm) == before


def _document_child_ending_at_6500():
    document = document_fixture()
    internal = document['internal_timeline_revisions'][0]
    for clip in internal['payload']['clips']:
        if clip['id'] == 'clip-b':
            clip['hold'] = 1.5
    internal['content_digest'] = _digest(internal['payload'])
    document['dependency_manifest'] = _manifest(
        document['shot_revisions'], document['internal_timeline_revisions'],
        document['dependency_manifest']['media'], [])
    return document


@pytest.mark.parametrize(('duration_ms', 'accepted'), [(6500, True), (6499, True)])
def test_second_use_cut_boundary_tracks_retained_child_end(duration_ms, accepted):
    # Fixed-shape cut at the retained child end (6500 ms here): accepted at the
    # end and one ms short of it alike, because the child itself is retained.
    document = _document_child_ending_at_6500()
    realm = DetachedRealm(document)
    before = snapshot(realm)
    if accepted:
        result = submit(realm, _cut('occ-b', duration_ms), reads=[])
        _assert_cut_landed(realm, result, document, 'occ-b', duration_ms)
    else:
        with pytest.raises(CommitRejected) as error:
            submit(realm, _cut('occ-b', duration_ms), reads=[])
        assert error.value.failure['details']['reason'] == 'invalid_document'
        assert snapshot(realm) == before


@pytest.mark.parametrize(('duration_ms', 'accepted'), [(7000, True), (6500, True)])
def test_first_use_cut_is_the_wrong_use_control(duration_ms, accepted):
    # Wrong-use control: cutting the first use instead obeys the same retained
    # child, and an accepted first-use cut leaves the second use and the
    # shared child untouched.
    document = document_fixture()
    realm = DetachedRealm(document)
    before = snapshot(realm)
    if accepted:
        result = submit(realm, _cut('occ-a', duration_ms), reads=[])
        _assert_cut_landed(realm, result, document, 'occ-a', duration_ms)
    else:
        with pytest.raises(CommitRejected) as error:
            submit(realm, _cut('occ-a', duration_ms), reads=[])
        assert error.value.failure['details']['reason'] == 'invalid_document'
        assert snapshot(realm) == before


def test_second_use_cut_with_stale_target_refuses_without_history_change():
    document = document_fixture()
    realm = DetachedRealm(document)
    before = snapshot(realm)
    with pytest.raises(CommitRejected) as error:
        submit(realm, _cut('occ-b', 6500, before_ms=9999), reads=[])
    assert error.value.failure['details']['reason'] == 'previous_value_mismatch'
    assert snapshot(realm) == before


def test_fractional_duration_ms_is_refused_before_writing():
    document = document_fixture()
    realm = DetachedRealm(document)
    before = snapshot(realm)
    with pytest.raises(CommitRejected) as error:
        submit(realm, _cut('occ-b', 2500.5), reads=[])
    assert error.value.failure['details']['reason'] == 'invalid_document'
    assert 'must be an integer' in error.value.failure['message']
    assert snapshot(realm) == before


def test_window_cut_survives_unrelated_parent_patch_and_reload():
    document = document_fixture()
    realm = DetachedRealm(document)
    result = submit(realm, _cut('occ-b', 6500), reads=[])
    _assert_cut_landed(realm, result, document, 'occ-b', 6500)
    renamed = submit(realm, patch(change(['name'], present('Renamed Film'), 'Window Film')), reads=[])
    assert renamed['data']['status'] == 'accepted'
    reloaded = realm.documents[realm.head['revision_id']]
    rows = _rows(reloaded)
    assert rows['occ-b']['duration_ms'] == 6500
    assert rows['occ-a'] == _rows(document)['occ-a']
    for key in ('shot_revisions', 'internal_timeline_revisions', 'dependency_manifest'):
        assert reloaded[key] == document[key]
    bundle = bundle_from_document(reloaded)
    placement = next(row for row in bundle['placements'] if row['occurrence_id'] == 'occ-b')
    assert placement['duration_ms'] == 6500


def test_window_cut_undo_restores_only_that_use():
    document = document_fixture()
    realm = DetachedRealm(document)
    result = submit(realm, _cut('occ-b', 6500), reads=[])
    undone = realm.call([inverse([result['receipt']['receipt_id']])])
    landed = undone['data']['canonical_document']
    rows = _rows(landed)
    assert rows['occ-b']['duration_ms'] == 10000
    assert rows['occ-a'] == _rows(document)['occ-a']
    assert landed['parent_revision']['payload'] == document['parent_revision']['payload']
    for key in ('shot_revisions', 'internal_timeline_revisions', 'dependency_manifest'):
        assert landed[key] == document[key]


def test_window_cut_undo_is_refused_after_a_later_write_to_the_same_row():
    document = document_fixture()
    realm = DetachedRealm(document)
    result = submit(realm, _cut('occ-b', 6500), reads=[])
    submit(realm, _cut('occ-b', 6000, before_ms=6500), reads=[])
    before = snapshot(realm)
    with pytest.raises(CommitRejected) as error:
        realm.call([inverse([result['receipt']['receipt_id']])])
    assert error.value.failure['details']['reason'] == 'intervening_write'
    assert snapshot(realm) == before
    assert _rows(realm.documents[realm.head['revision_id']])['occ-b']['duration_ms'] == 6000
