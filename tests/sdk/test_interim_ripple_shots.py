import pytest

from astrid.sdk.timeline._common import TimelineEditError
from astrid.sdk.timeline.commit import _digest
from tests.editing_conformance.test_interim_ripple_public import _open_film
from tests.sdk.test_timeline_commit_provider_document import document_fixture
from tests.sdk.test_timeline_commit_provider import inverse


def test_shared_shot_partial_ripple_is_actionable(tmp_path, monkeypatch):
    timeline, _, calls = _open_film(tmp_path, monkeypatch, document_fixture(), None)
    with pytest.raises(TimelineEditError, match=r"occ-a.*Chapter One.*shared by 2 occurrences"):
        timeline.commit(lambda t: t.ripple_delete(0, 5), dry_run=True)
    assert not calls


def test_head_trim_captures_content_and_timing(tmp_path, monkeypatch):
    document = document_fixture(shared=False)
    internal = document['internal_timeline_revisions'][0]
    internal['payload']['clips'] = [dict(internal['payload']['clips'][0], at=0, hold=12, **{'from': 0, 'to': 12})]
    internal['content_digest'] = _digest(internal['payload'])
    document['dependency_manifest']['internal_timelines'][0]['content_digest'] = internal['content_digest']
    occurrence = document['parent_revision']['payload']['occurrences'][0]
    occurrence['duration_ms'] = 12000
    document['parent_revision']['content_digest'] = _digest(document['parent_revision']['payload'])
    timeline, _, calls = _open_film(tmp_path, monkeypatch, document, None)
    result = timeline.commit(lambda t: t.ripple_delete(0, 5), dry_run=True)
    assert result['data']['would_status'] == 'accepted'
    candidate = result['data']['canonical_document']
    row, = candidate['parent_revision']['payload']['occurrences']
    assert row['shot_id'] == occurrence['shot_id'] and row['duration_ms'] == 7000
    clip, = candidate['internal_timeline_revisions'][-1]['payload']['clips']
    assert clip['from'] == 5
    assert len(calls[0]['steps']) >= 2


def test_whole_occurrence_deleted(tmp_path, monkeypatch):
    document = document_fixture()
    parent = document['parent_revision']
    parent['payload']['clips'][1]['at'] = 15
    parent['payload']['config']['clips'][1]['at'] = 15
    parent['content_digest'] = _digest(parent['payload'])
    timeline, realm, calls = _open_film(tmp_path, monkeypatch, document, None)
    result = timeline.commit(lambda t: t.ripple_delete(0, 10))
    assert result['data']['status'] == 'accepted'
    rows = result['data']['canonical_document']['parent_revision']['payload']['occurrences']
    assert [(row['occurrence_id'], row['placement']['start_ms']) for row in rows] == [('occ-b', 0)]
    assert calls[0]['commands'][0]['op'] == 'occurrence.delete'
    assert result['data']['canonical_document']['parent_revision']['payload']['clips'][1]['at'] == 5
    undone = realm.call([inverse([result['receipt']['receipt_id']])])
    restored = undone['data']['canonical_document']
    assert restored['parent_revision']['payload'] == document['parent_revision']['payload']
    assert restored['shot_revisions'] == document['shot_revisions']
    assert restored['internal_timeline_revisions'] == document['internal_timeline_revisions']
