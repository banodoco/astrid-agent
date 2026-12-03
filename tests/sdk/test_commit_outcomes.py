"""The commit outbox must retain retry custody for unavailable outcomes."""
import json
from pathlib import Path

import pytest
from astrid_runtime_client import ApiError
from tests.sdk.test_timeline_sync import connected, open_session
from astrid.sdk.timeline.sync import CommitOutcomeUnknown

FIXTURE = Path(__file__).parents[1] / 'fixtures/runtime-responses/commit_outcomes.json'


@pytest.mark.parametrize('case', [c for c in json.loads(FIXTURE.read_text()) if c['expected'] == 'unavailable'], ids=lambda case: case['id'])
def test_unavailable_keeps_exact_flight_across_restart_and_retry(connected, case):
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    generated.refusal = ApiError(case['http_status'], case['code'], case['message'], details=case['details'])
    with pytest.raises(CommitOutcomeUnknown) as caught:
        session.flush(idempotency_key='same-key')
    first = json.loads(path.read_bytes())
    assert first['flight']['key'] == 'same-key'
    assert not first.get('pending_changes')
    assert caught.value.failure['details']['outcome'] == 'unavailable'
    assert caught.value.presentation['outcome'] == 'unknown'
    first_call = generated.calls[-1]
    generated.refusal = None
    open_session(connected).flush(idempotency_key='same-key')
    assert generated.calls[-1] == first_call
    assert len(generated.accepted) == 1
    assert json.loads(path.read_bytes())['flight'] is None


@pytest.mark.parametrize('case', [c for c in json.loads(FIXTURE.read_text()) if c['expected'] == 'unknown'], ids=lambda case: case['id'])
def test_ambiguous_replies_retain_flight_without_claiming_unavailable(connected, case):
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    generated.refusal = ApiError(case['http_status'], case['code'], case['message'], details=case['details'])
    with pytest.raises(CommitOutcomeUnknown) as caught:
        session.flush(idempotency_key='same-key')
    state = json.loads(path.read_bytes())
    assert state['flight']['key'] == 'same-key'
    assert not state.get('pending_changes')
    assert caught.value.presentation['outcome'] == 'unknown'
    assert caught.value.failure['details'] == case['details']


def test_typed_refusal_keeps_existing_terminal_behavior(connected):
    from astrid.sdk.timeline.sync import CommitRefused
    case = next(c for c in json.loads(FIXTURE.read_text()) if c['id'] == 'terminal-invalid')
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    generated.refusal = ApiError(case['http_status'], case['code'], case['message'], details=case['details'])
    with pytest.raises(CommitRefused) as caught:
        session.flush(idempotency_key='same-key')
    state = json.loads(path.read_bytes())
    assert state['flight'] is None
    assert len(state['pending_changes']) == 1
    assert caught.value.failure['details']['outcome'] == 'refused'


def test_wire_protocol_refusal_without_status_releases_flight(connected):
    from astrid.sdk.timeline.sync import CommitRefused
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    details = {'outcome': 'refused'}
    generated.refusal = ApiError(400, 'protocol_error', 'Malformed JSON', details=details)
    with pytest.raises(CommitRefused) as caught:
        session.flush(idempotency_key='same-key')
    state = json.loads(path.read_bytes())
    assert state['flight'] is None
    assert len(state['pending_changes']) == 1
    assert caught.value.failure['details'] == details


@pytest.mark.parametrize('details', [
    {'outcome': 'refused', 'status': 'conflict'},
    {'outcome': 'refused', 'status': None},
    {'outcome': 'refused', 'reason': 'head_busy'},
    {'outcome': 'refused', 'reason': None},
    {'outcome': None},
])
def test_malformed_or_contradictory_wire_refusal_retains_flight(connected, details):
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    generated.refusal = ApiError(400, 'protocol_error', 'Malformed JSON', details=details)
    with pytest.raises(CommitOutcomeUnknown):
        session.flush(idempotency_key='same-key')
    state = json.loads(path.read_bytes())
    assert state['flight']['key'] == 'same-key'
    assert not state.get('pending_changes')


def test_refused_outcome_with_unavailable_code_retains_flight(connected):
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    generated.refusal = ApiError(400, 'head_busy', 'busy', details={'outcome': 'refused'})
    with pytest.raises(CommitOutcomeUnknown):
        session.flush(idempotency_key='same-key')
    assert json.loads(path.read_bytes())['flight']['key'] == 'same-key'


def test_typed_movement_requires_distinct_complete_head_pair():
    from astrid.sdk.timeline.sync import _uncertain_wire_failure
    from astrid.sdk.workspace_client import WorkspaceClientError
    body = {'base_revision_id': 'r0', 'base_publication_id': 'p0'}
    def failure(current):
        return WorkspaceClientError(409, 'conflict', 'moved',
                                    {'status': 'conflict', 'outcome': 'moved', 'current': current})
    assert _uncertain_wire_failure(failure({'revision_id': 'r0', 'publication_id': 'p0', 'extra': 1}), body) == 'unknown'
    assert _uncertain_wire_failure(failure({'revision_id': 'r1'}), body) == 'unknown'
    assert _uncertain_wire_failure(failure({'revision_id': 'r1', 'publication_id': 'p1'}), body) is None


def test_function_head_busy_replays_without_reevaluation(connected):
    from tests.sdk.test_timeline_open_commit_v2 import opened
    tl = opened(connected)
    _, generated, path = connected
    calls = []
    def edit(working):
        calls.append('evaluated')
        working.move('parent/clip:a', 7)
    generated.refusal = ApiError(409, 'conflict', 'busy', details={'status': 'refused', 'reason': 'head_busy'})
    with pytest.raises(CommitOutcomeUnknown):
        tl.commit(edit, idempotency_key='same-key')
    first_call = generated.calls[-1]
    flight = json.loads(path.read_bytes())['flight']
    assert flight['key'] == 'same-key'
    generated.refusal = None
    opened(connected).commit(edit)
    assert calls == ['evaluated']
    assert generated.calls[-1] == first_call
    assert len(generated.accepted) == 1


def test_legacy_terminal_refusal_exposes_outcome_without_rewriting_raw_record(connected):
    from astrid.sdk.timeline.sync import CommitRefused
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    details = {'status': 'refused', 'reason': 'policy'}
    generated.refusal = ApiError(409, 'conflict', 'not allowed', details=details)
    with pytest.raises(CommitRefused) as caught:
        session.flush(idempotency_key='same-key')
    assert caught.value.details['outcome'] == 'refused'
    assert caught.value.failure['details'] == details
    record = next(iter(json.loads(path.read_bytes())['pending_changes'].values()))
    assert record['failure']['details'] == details


def test_contradictory_preview_remains_in_flight(connected):
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    generated.refusal = ApiError(409, 'conflict', 'ambiguous', details={
        'status': 'conflict', 'reason': 'head_busy', 'outcome': 'unavailable'})
    with pytest.raises(CommitOutcomeUnknown) as caught:
        session.flush(idempotency_key='same-key', dry_run=True)
    assert 'dry_run=True' in caught.value.fix
    assert json.loads(path.read_bytes())['flight']['key'] == 'same-key'


def test_legacy_conflict_exposes_movement_only_for_distinct_complete_pairs():
    from astrid.sdk.timeline.sync import CommitConflict
    base = {'revision_id': 'r0', 'publication_id': 'p0'}
    def failure(current):
        return {'code': 'conflict', 'message': 'changed', 'details': {
            'status': 'conflict', 'base': base, 'current': current}}
    moved = CommitConflict(failure({'revision_id': 'r1', 'publication_id': 'p1'}))
    assert moved.details['outcome'] == 'moved'
    assert 'outcome' not in moved.failure['details']
    for current in (base, {'revision_id': 'r1'}, None):
        assert 'outcome' not in CommitConflict(failure(current)).details


# Exercise the real CLI parser and JSON error envelope, not a second serializer.
from tests.packs.timeline.test_cli_commit_move import command  # noqa: E402,F401
from tests.sdk.test_timeline_sync import connected as sync_connection  # noqa: E402,F401


def test_cli_json_unavailable_preserves_envelope_and_retries_original(command, capsys):
    run, generated = command
    generated.refusal = ApiError(409, 'conflict', 'busy', details={
        'status': 'refused', 'reason': 'head_busy', 'outcome': 'unavailable'})
    args = ('edit', 't', '--clip', 'a', '--on', '5', '--json', '--idempotency-key', 'same-key')
    assert run(*args) == 1
    error = json.loads(capsys.readouterr().out)
    assert set(error) == {'ok', 'data', 'error', 'receipt', 'idempotency_key'}
    assert error['ok'] is False
    assert error['error']['details']['outcome'] == 'unknown'
    assert error['error']['details']['cause']['details']['outcome'] == 'unavailable'
    original = generated.calls[-1]
    generated.refusal = None
    assert run(*args) == 0
    accepted = json.loads(capsys.readouterr().out)
    assert set(accepted) == set(error)
    assert generated.calls[-1] == original
    assert len(generated.accepted) == 1


@pytest.mark.parametrize('case', [c for c in json.loads(FIXTURE.read_text()) if c['expected'] == 'unavailable'], ids=lambda case: case['id'])
def test_unavailable_preview_keeps_original_request_until_exact_retry(connected, case):
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    generated.refusal = ApiError(case['http_status'], case['code'], case['message'], details=case['details'])
    with pytest.raises(CommitOutcomeUnknown) as caught:
        session.flush(idempotency_key='same-key', dry_run=True)
    assert 'dry_run=True' in caught.value.fix
    assert 'nothing was committed' in caught.value.headline
    state = json.loads(path.read_bytes())
    assert state['flight']['key'] == 'same-key'
    assert not state.get('pending_changes')
    original = generated.calls[-1]
    generated.refusal = None
    open_session(connected).flush(idempotency_key='same-key', dry_run=True)
    assert generated.calls[-1] == original
    assert json.loads(path.read_bytes())['flight'] is None
    assert not generated.accepted


def test_function_preview_unavailable_retries_without_reevaluation(connected):
    from tests.sdk.test_timeline_open_commit_v2 import opened
    tl = opened(connected)
    _, generated, path = connected
    evaluations = []
    def edit(working):
        evaluations.append(1)
        working.move('parent/clip:a', 7)
    generated.refusal = ApiError(409, 'conflict', 'busy', details={
        'status': 'refused', 'reason': 'head_busy', 'outcome': 'unavailable'})
    with pytest.raises(CommitOutcomeUnknown) as caught:
        tl.commit(edit, dry_run=True)
    assert 'tl.commit(dry_run=True)' in caught.value.fix
    original = generated.calls[-1]
    assert json.loads(path.read_bytes())['flight'] is not None
    generated.refusal = None
    result = opened(connected).commit(dry_run=True)
    assert result['data']['status'] == 'preview'
    assert evaluations == [1]
    assert generated.calls[-1] == original
    assert json.loads(path.read_bytes())['flight'] is None
    assert not generated.accepted
