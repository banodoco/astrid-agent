"""Native WAV import, publication, and inverse through the real Runtime store."""
from __future__ import annotations

import hashlib
import wave
from types import SimpleNamespace

import pytest

from astrid.sdk.contracts import DomainResult
from astrid.sdk.timeline._command_state import CommandError
from astrid.sdk.timeline._common import TimelineEditError
from astrid.sdk.timeline.commit import bundle_from_document
from astrid.sdk.timeline.sync import CommitOutcomeUnknown, TimelineSession
from tests.timeline.test_authoring_commit_media import realm  # noqa: F401


def session_for(service, writer, candidate, path):
    project, timeline = candidate['project_id'], candidate['timeline_id']

    class Transport:
        _last_handshake = {'realm_id': service.realm['id'], 'actor_id': 'author'}

        def list_generations(self, project_id, *, cursor=None, limit=50):
            page = service.list_generations(project_id, cursor=cursor, limit=limit)
            return page['items'], page.get('next_cursor')

        def list_variants(self, generation_id, *, cursor=None, limit=50):
            page = service.list_variants(generation_id, cursor=cursor, limit=limit)
            return page['items'], page.get('next_cursor')

        def import_project_media(self, project_id, payload, *, filename, size=None, **kwargs):
            if not callable(getattr(payload, 'read', None)):
                if size is not None:
                    raise TypeError("size is only supported for readable streams")
                return service.import_media(project_id, payload, original_name=filename,
                                            actor_id='author', **kwargs)

            # This in-process transport skips the HTTP socket, not Runtime's
            # Content-Length validation, bounded reads, or staged ingress.
            from runtime_protocol.server import RuntimeHandler

            handler = object.__new__(RuntimeHandler)
            handler.server = SimpleNamespace(runtime=service)
            handler.headers = {} if size is None else {'Content-Length': str(size)}
            handler.rfile = payload
            with service.stage_object(handler._binary_chunks(),
                                      expected_digest=kwargs.get('expected_digest')) as staged:
                return service.import_media(project_id, staged, original_name=filename,
                                            actor_id='author', **kwargs)

        def get_project_media_selection(self, project_id, selectors):
            return writer.get_project_media_selection(project_id, selectors)

        def get_project_verified_media(self, project_id, pin):
            return service.get_project_verified_media(project_id, pin, authorize=lambda: None)

    def opened(project_id, timeline_id, *, revision_id=None, publication_id=None):
        if revision_id is None or publication_id is None:
            head = writer.list_timeline_commits(project_id, timeline_id)['head']
            revision_id = revision_id or head['revision_id']
            publication_id = publication_id or head['publication_id']
        document = service._timeline_commits()[0].revision_closure(project_id, timeline_id, revision_id)
        bundle = bundle_from_document(document)
        bundle['base_parent']['publication_id'] = publication_id
        return DomainResult.success({'bundle': bundle})

    def committed(project_id, timeline_id, body, **kwargs):
        result = writer.commit_timeline(project_id, timeline_id, body, **kwargs)
        return SimpleNamespace(ok=True, as_dict=lambda: result)

    transport = Transport()
    timelines = SimpleNamespace(
        _client=transport,
        open_composition=lambda *args: DomainResult.success({
            'native_inspection': {'project_id': project, 'timeline_id': timeline},
            'summary': {'head_revision_id': writer.list_timeline_commits(project, timeline)['head']['revision_id']},
        }),
        history=lambda *args, **kwargs: DomainResult.success(writer.list_timeline_commits(*args, **kwargs)),
        open_bundle=opened,
        commit=committed,
    )
    client = SimpleNamespace(_remote=SimpleNamespace(_transport=transport), timelines=timelines)
    return TimelineSession.open(project, timeline, client=client, outbox_path=path)


def wav(path):
    with wave.open(str(path), 'wb') as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(8000)
        output.writeframes(b'\0\0' * 16000)
    return path


@pytest.mark.parametrize('track', [None, 'A2'])
def test_wav_import_one_receipt_exact_undo_retains_catalog(realm, tmp_path, track):  # noqa: F811
    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    project, timeline = candidate['project_id'], candidate['timeline_id']
    existing_tracks = {row['id'] for row in candidate['parent']['config']['tracks']}
    session.commit_many([
        {'schema_version': 1, 'op': 'track.create', 'version': '1', 'select': 'parent',
         'args': {'row': {'id': identity, 'kind': kind}}}
        for identity, kind in [('V1', 'visual'), ('A1', 'audio')]
        if identity not in existing_tracks
    ] + [
        {'schema_version': 1, 'op': 'clip.add', 'version': '1', 'select': 'parent',
         'args': {'row': {'id': identity, 'track': 'V1', 'clipType': 'text',
                          'at': index * 3, 'hold': 1, 'text': {'content': identity}}}}
        for index, identity in enumerate(['opening', 'closing'])
    ], idempotency_key='setup')
    history = writer.list_timeline_commits(project, timeline)
    before = service._timeline_commits()[0].revision_closure(project, timeline, history['head']['revision_id'])
    source = wav(tmp_path / 'voice.wav')
    digest = 'sha256:' + hashlib.sha256(source.read_bytes()).hexdigest()
    added = session.add_media(source, on=0.5, duration=1.5, track=track,
                              clip_id='voice', idempotency_key='add-voice')
    assert added['receipt']['receipt_id']
    assert len(writer.list_timeline_commits(project, timeline)['items']) == len(history['items']) + 1
    parent = added['data']['canonical_document']['parent_revision']['payload']
    clip = next(row for row in parent['clips'] if row['id'] == 'voice')
    assert {key: clip[key] for key in ('track', 'from', 'to', 'hold', 'speed')} == {
        'track': track or 'A1', 'from': 0, 'to': 1.5, 'hold': 1.5, 'speed': 1}
    binding = parent['registry']['assets'][clip['asset']]
    assert binding['type'] == 'audio' and binding['duration'] == 2
    assert binding['media_id'] == digest
    assert added['imports'][0]['object_id'] == digest
    assert added['imports'][0]['catalog_write'] is True
    assert added['imports'][0]['retained_on_undo'] is True
    pin = session.client._remote._transport.get_project_media_selection(project, {
        'asset': clip['asset'], 'generation_id': binding['generationId'],
        'variant_id': binding['variantId'],
    })
    if 'data' in pin:
        pin = pin['data']
    source.rename(tmp_path / 'removed.wav')
    assert session.add_media(source, on=0.5, duration=1.5, track=track,
                             clip_id='voice', idempotency_key='add-voice')['receipt'] == added['receipt']
    undone = session.undo([added['receipt']['receipt_id']], idempotency_key='undo-voice')
    assert undone['data']['canonical_document'] == before
    assert len(writer.list_timeline_commits(project, timeline)['items']) == len(history['items']) + 2
    verified = session.client._remote._transport.get_project_verified_media(project, pin)
    assert verified['selection']['object_id'] == digest
    assert verified['duration_seconds'] == 2


def test_wav_lost_ack_retry_keeps_original_import_and_disclosure(realm, tmp_path, monkeypatch):  # noqa: F811
    service, writer, candidate = realm
    path = tmp_path / 'outbox.json'
    session = session_for(service, writer, candidate, path)
    source = wav(tmp_path / 'voice.wav')
    send = writer.commit_timeline

    def lose_ack(*args, **kwargs):
        send(*args, **kwargs)
        raise ConnectionError('lost audio acknowledgement after acceptance')

    monkeypatch.setattr(writer, 'commit_timeline', lose_ack)
    with pytest.raises(CommitOutcomeUnknown, match='No reply could be verified'):
        session.add_media(source, on=0, duration=1, clip_id='voice', idempotency_key='lost-voice')
    flight = session.outbox.read()['flight']
    history = writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id'])
    source.rename(tmp_path / 'removed.wav')
    monkeypatch.setattr(writer, 'commit_timeline', send)
    session = session_for(service, writer, candidate, path)
    retried = session.add_media(source, on=0, duration=1, clip_id='voice', idempotency_key='lost-voice')
    assert retried['imports'] == flight['imports']
    assert retried['imports'][0]['catalog_write'] is True
    assert writer.requests[-1] == writer.requests[-2]
    assert writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id']) == history
    assert session.add_media(source, on=0, duration=1, clip_id='voice',
                             idempotency_key='lost-voice')['imports'] == retried['imports']


def test_wav_reimport_reuses_catalog_and_rejects_excess_source_window(realm, tmp_path):  # noqa: F811
    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    source = wav(tmp_path / 'voice.wav')
    first = session.add_media(source, on=0, duration=1, clip_id='voice-1', idempotency_key='voice-1')
    second = session.add_media(source, on=2, duration=1, clip_id='voice-2', idempotency_key='voice-2')
    assert first['imports'] == second['imports']
    parent = second['data']['canonical_document']['parent_revision']['payload']
    assert [clip['id'] for clip in parent['clips']] == ['voice-1', 'voice-2']
    assert len(parent['registry']['assets']) == 1
    history = writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id'])
    with pytest.raises(CommandError, match='exceeds media'):
        session.add_media(source, on=4, duration=3, idempotency_key='too-long')
    assert writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id']) == history


def test_corrupt_wav_is_refused_before_catalog_or_timeline_write(realm, tmp_path):  # noqa: F811
    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    source = tmp_path / 'broken.wav'
    source.write_bytes(b'not a wave file')
    history = writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id'])
    with pytest.raises(TimelineEditError, match='invalid local media.*broken.wav'):
        session.add_media(source, on=0, duration=1)
    assert writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id']) == history
    assert not writer.requests


def test_wav_hold_a_rounding_hair_over_media_is_accepted(realm, tmp_path):  # noqa: F811
    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    source = wav(tmp_path / 'voice.wav')  # exactly 2.0 s of audio
    # banodoco/astrid-dev#1727: a hold rounded up by a hair (1.7917 s asked on
    # a 1.791667 s file) was refused as exceeding the media, although the
    # excess is below the millisecond precision clips are stored at.
    added = session.add_media(source, on=0, duration=2.000033, clip_id='voice',
                              idempotency_key='hair-over')
    parent = added['data']['canonical_document']['parent_revision']['payload']
    clip = next(row for row in parent['clips'] if row['id'] == 'voice')
    assert clip['from'] == 0
    assert clip['to'] == 2.0
    assert clip['hold'] == 2.0
    assert clip['hold'] == clip['to'] - clip['from']
    history = writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id'])
    with pytest.raises(CommandError, match='exceeds media'):
        session.add_media(source, on=4, duration=2.0011, idempotency_key='hair-over-boundary')
    assert writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id']) == history
    with pytest.raises(CommandError, match='exceeds media'):
        session.add_media(source, on=6, duration=3, idempotency_key='too-long')
    assert writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id']) == history


def test_wav_hold_a_rounding_hair_over_media_is_accepted_in_commit(realm, tmp_path):  # noqa: F811
    # The batch path (timelines edit --operations) adds through Timeline.add
    # in a commit (astrid/packs/timeline/cli_operations.py: working.add).
    from astrid.sdk.timeline.commit_session import Timeline

    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    source = wav(tmp_path / 'voice.wav')  # exactly 2.0 s of audio
    tl = Timeline.open(session.project_id, session.timeline_id, client=session.client,
                       outbox_path=tmp_path / 'outbox.json')

    def place(t):
        t.add(source, at=0, hold=2.000033, id='voice')

    result = tl.commit(place, idempotency_key='hair-over-commit')
    parent = result['data']['canonical_document']['parent_revision']['payload']
    clip = next(row for row in parent['clips'] if row['id'] == 'voice')
    assert clip['from'] == 0
    assert clip['to'] == 2.0
    assert clip['hold'] == 2.0
    history = writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id'])
    boundary_tl = Timeline.open(session.project_id, session.timeline_id, client=session.client,
                                outbox_path=tmp_path / 'outbox.json')
    with pytest.raises((CommandError, TimelineEditError), match='exceeds media'):
        boundary_tl.commit(lambda t: t.add(source, at=4, hold=2.0011, id='over'),
                           idempotency_key='hair-over-commit-boundary')
    assert writer.list_timeline_commits(candidate['project_id'], candidate['timeline_id']) == history


def test_wav_hold_a_rounding_hair_over_media_is_accepted_in_shot(realm, tmp_path):  # noqa: F811
    # Shot media bypasses the parent placement builder, so only the
    # commit-session fit can accept this hold.
    from astrid.sdk.timeline.commit_session import Timeline

    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    source = wav(tmp_path / 'voice.wav')  # exactly 2.0 s of audio
    tl = Timeline.open(session.project_id, session.timeline_id, client=session.client,
                       outbox_path=tmp_path / 'outbox.json')

    def place(t):
        shot = t.add_shot('Hair', at=0, duration=3, id='hair-shot')
        shot.add(source, at=0, hold=2.000033, id='voice')

    result = tl.commit(place, idempotency_key='hair-over-shot')
    assert result['data']['status'] == 'accepted'
    bundle = Timeline.open(session.project_id, session.timeline_id, client=session.client,
                           outbox_path=tmp_path / 'outbox.json').bundle
    clip = bundle['shots']['hair-shot']['internal_timeline']['clips'][0]
    assert clip['id'] == 'voice'
    assert clip['from'] == 0
    assert clip['to'] == 2.0
    assert clip['hold'] == 2.0
