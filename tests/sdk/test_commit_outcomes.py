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
    details = {'status': 'refused', 'reason': 'policy', 'outcome': 'refused'}
    generated.refusal = ApiError(409, 'conflict', 'not allowed', details=details)
    with pytest.raises(CommitRefused) as caught:
        session.flush(idempotency_key='same-key')
    assert caught.value.details['outcome'] == 'refused'
    assert caught.value.failure['details'] == details
    record = next(iter(json.loads(path.read_bytes())['pending_changes'].values()))
    assert record['failure']['details'] == details


def test_original_legacy_terminal_reply_keeps_exact_flight_until_retry(connected, monkeypatch):
    from astrid.sdk.timeline import capture
    session = open_session(connected)
    _, generated, path = connected
    original = session.queue_move('parent/clip:a', 5)
    monkeypatch.setattr(capture, 'capture_move', lambda *args, **kwargs: pytest.fail('reauthored original intent'))
    before = json.loads(path.read_bytes())
    details = {'status': 'refused', 'reason': 'policy'}
    generated.refusal = ApiError(409, 'conflict', 'not allowed', details=details)
    send, flights = generated.commit_timeline, []
    def observe(*args, **kwargs):
        flights.append(json.loads(path.read_bytes())['flight'])
        return send(*args, **kwargs)
    monkeypatch.setattr(generated, 'commit_timeline', observe)
    with pytest.raises(CommitOutcomeUnknown) as caught:
        session.flush(idempotency_key='same-key')
    state = json.loads(path.read_bytes())
    first = generated.calls[-1]
    assert caught.value.failure['details'] == details
    assert state['flight']['key'] == first[1] == 'same-key'
    assert state['flight']['body'].encode() == first[0]
    assert state['flight'] == flights[0]
    assert state['pending'] == before['pending'] == [original]
    assert state['base'] == before['base']
    assert not state.get('pending_changes') and len(generated.calls) == 1
    generated.refusal = None
    open_session(connected).flush(idempotency_key='same-key')
    assert generated.calls[-1] == first
    assert flights[1] == flights[0]
    final = json.loads(path.read_bytes())
    assert final['flight'] is None and final['pending'] == []
    assert not final.get('pending_changes') and len(generated.accepted) == 1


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


@pytest.mark.parametrize('case', [c for c in json.loads(FIXTURE.read_text()) if c['expected'] == 'unknown'], ids=lambda case: case['id'])
def test_unattributable_preview_keeps_exact_request_until_retry(connected, case):
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    generated.refusal = ApiError(case['http_status'], case['code'], case['message'], details=case['details'])
    with pytest.raises(CommitOutcomeUnknown):
        session.flush(idempotency_key='same-key', dry_run=True)
    state = json.loads(path.read_bytes())
    original = generated.calls[-1]
    assert state['flight']['key'] == 'same-key'
    assert state['flight']['body'].encode() == original[0]
    assert not state.get('pending_changes')
    generated.refusal = None
    open_session(connected).flush(idempotency_key='same-key', dry_run=True)
    assert generated.calls[-1] == original
    assert json.loads(path.read_bytes())['flight'] is None
    assert not generated.accepted


def test_untyped_stored_conflict_does_not_reevaluate(connected):
    from tests.sdk.test_timeline_open_commit_v2 import opened
    tl = opened(connected)
    _, generated, path = connected
    evaluations = []
    def edit(working):
        evaluations.append(1)
        working.move('parent/clip:a', 6)
    details = {'status': 'conflict', 'current': {'revision_id': 'r0', 'publication_id': 'pub0'}}
    generated.refusal = ApiError(409, 'conflict', 'unchanged', details=details)
    with pytest.raises(CommitOutcomeUnknown):
        tl.commit(edit)
    with tl.session.outbox.locked():
        state = tl.session._state()
        state['conflict'] = {'code': 'conflict', 'message': 'unchanged', 'details': details}
        tl.session.outbox.write(state)
    frozen = path.read_bytes()
    with pytest.raises(CommitOutcomeUnknown):
        opened(connected).commit(edit)
    assert evaluations == [1]
    assert path.read_bytes() == frozen


def test_legacy_same_head_dependency_conflict_keeps_function_flight(connected):
    import copy
    from tests.sdk.test_timeline_open_commit_v2 import opened
    tl = opened(connected)
    _, generated, path = connected
    evaluations = []
    def edit(working):
        evaluations.append(1)
        working.move('parent/clip:a', 1)
    details = {'status': 'conflict', 'code': 'dependency_changed', 'reason': 'dependency_changed',
               'current': copy.deepcopy(generated.head)}
    generated.refusal = ApiError(409, 'conflict', 'admission refused', details=details)
    with pytest.raises(CommitOutcomeUnknown) as caught:
        tl.commit(edit, idempotency_key='same-key')
    state = json.loads(path.read_bytes())
    first = generated.calls[-1]
    assert caught.value.failure['details'] == details
    assert state['flight']['key'] == first[1] == 'same-key'
    assert state['flight']['body'].encode() == first[0]
    assert not state.get('pending_changes') and evaluations == [1]
    generated.refusal = None
    opened(connected).commit(edit, idempotency_key='same-key')
    assert generated.calls[-1] == first
    assert evaluations == [1]


@pytest.mark.parametrize('outcome', [None, 'refused'], ids=['untyped', 'forged-refused'])
@pytest.mark.parametrize('status', ['conflict', 'refused', 'invalid'])
def test_same_head_dependency_fails_closed_for_any_provider(connected, outcome, status):
    import copy
    session = open_session(connected)
    _, generated, path = connected
    original = session.queue_move('parent/clip:a', 5)
    base = {'revision_id': 'r0', 'publication_id': 'pub0'}
    details = {'status': status, 'reason': 'dependency_changed', 'code': 'dependency_changed',
               'base': copy.deepcopy(base), 'current': copy.deepcopy(base),
               'conflicts': [{'kind': 'dependency_changed', 'ref': 'parent/clip:a', 'path': ['at'],
                              'base': {'state': 'present', 'value': 99},
                              'theirs': {'state': 'present', 'value': 0},
                              'ours': {'state': 'absent'}, 'choices': []}]}
    if outcome is not None:
        details['outcome'] = outcome
    generated.refusal = ApiError(409, 'conflict', 'original authored guard changed', details=details)
    with pytest.raises(CommitOutcomeUnknown) as caught:
        session.flush(idempotency_key='same-key')
    state = json.loads(path.read_bytes())
    first = generated.calls[-1]
    assert caught.value.failure['details'] == details
    assert state['flight']['key'] == first[1] == 'same-key'
    assert state['flight']['body'].encode() == first[0]
    assert state['pending'] == [original] and not state.get('pending_changes')
    generated.refusal = None
    open_session(connected).flush(idempotency_key='same-key')
    assert generated.calls[-1] == first
    assert json.loads(path.read_bytes())['flight'] is None


def test_typed_same_head_guard_refuses_fixed_list_and_preserves_raw_details(connected):
    import copy
    from astrid.sdk.timeline.sync import CommitRefused
    session = open_session(connected)
    _, generated, path = connected
    command = session.queue_move('parent/clip:a', 5)
    base = {'revision_id': 'r0', 'publication_id': 'pub0'}
    details = {'status': 'conflict', 'outcome': 'refused', 'reason': 'dependency_changed',
               'code': 'dependency_changed', 'base': copy.deepcopy(base), 'current': copy.deepcopy(base),
               'conflicts': [{'kind': 'dependency_changed', 'ref': 'parent/clip:a', 'path': ['at'],
                              'base': {'state': 'present', 'value': 99},
                              'theirs': {'state': 'present', 'value': 0},
                              'ours': {'state': 'absent'}, 'choices': []}]}
    generated.refusal = ApiError(409, 'conflict', 'original authored guard changed', details=details)
    with pytest.raises(CommitRefused) as caught:
        session.flush(idempotency_key='same-key')
    state = json.loads(path.read_bytes())
    assert caught.value.failure['details'] == details
    assert state['flight'] is None and state['pending'] == []
    assert len(state['pending_changes']) == 1
    record = state['pending_changes'][caught.value.pending_id]
    assert record['failure']['details'] == details and record['parts'][0]['commands'] == [command]
    assert 'pending_show' in caught.value.fix
    assert 'original dependency' in caught.value.headline


def test_original_guard_provenance_is_private_and_narrow():
    from astrid.sdk.timeline._command_state import CommandError
    from astrid.sdk.timeline._recording import guard
    class Changed:
        def get(self, ref, path):
            return {'state': 'present', 'value': 2}
        def matches(self, ref, path, expected):
            return False
    expected = {'state': 'present', 'value': 1}
    with pytest.raises(CommandError) as caught:
        guard(Changed(), 'parent/clip:a', ['at'], expected)
    assert caught.value._original_authored_guard is True
    assert caught.value.to_json() == {
        'kind': 'dependency_changed', 'ref': 'parent/clip:a', 'path': ['at'],
        'base': expected, 'theirs': {'state': 'present', 'value': 2},
        'ours': {'state': 'absent'}, 'choices': [],
    }
    assert '_original_authored_guard' not in caught.value.to_json()
    with pytest.raises(CommandError) as other:
        guard(Changed(), 'parent/clip:a', ['at'], expected, kind='value_conflict')
    assert not hasattr(other.value, '_original_authored_guard')
    assert not hasattr(CommandError('other', kind='dependency_changed'), '_original_authored_guard')


@pytest.mark.parametrize('change', [
    'no_outcome', 'wrong_outcome', 'wrong_reason', 'wrong_code', 'missing_base',
    'incomplete_base', 'foreign_base', 'missing_current', 'incomplete_current',
    'moved_current', 'missing_conflicts', 'malformed_conflicts', 'wrong_guard_kind',
    'missing_guard_ref', 'malformed_guard_path', 'multiple_guards', 'wrong_error_code',
    'missing_guard_state', 'malformed_guard_state', 'missing_guard_value', 'missing_choices',
])
def test_ambiguous_same_head_dependency_refusal_retains_flight(connected, change):
    import copy
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    base = {'revision_id': 'r0', 'publication_id': 'pub0'}
    details = {'status': 'conflict', 'outcome': 'refused', 'reason': 'dependency_changed',
               'code': 'dependency_changed', 'base': copy.deepcopy(base), 'current': copy.deepcopy(base),
               'conflicts': [{'kind': 'dependency_changed', 'ref': 'parent/clip:a', 'path': ['at'],
                              'base': {'state': 'present', 'value': 99},
                              'theirs': {'state': 'present', 'value': 0},
                              'ours': {'state': 'absent'}, 'choices': []}]}
    if change == 'no_outcome': details.pop('outcome')
    elif change == 'wrong_outcome': details['outcome'] = 'moved'
    elif change == 'wrong_reason': details['reason'] = 'value_conflict'
    elif change == 'wrong_code': details['code'] = 'other'
    elif change == 'missing_base': details.pop('base')
    elif change == 'incomplete_base': details['base'] = {'revision_id': 'r0'}
    elif change == 'foreign_base': details['base']['revision_id'] = 'foreign'
    elif change == 'missing_current': details.pop('current')
    elif change == 'incomplete_current': details['current'] = {'revision_id': 'r0'}
    elif change == 'moved_current': details['current']['revision_id'] = 'r1'
    elif change == 'missing_conflicts': details.pop('conflicts')
    elif change == 'malformed_conflicts': details['conflicts'] = 'bad'
    elif change == 'wrong_guard_kind': details['conflicts'][0]['kind'] = 'value_conflict'
    elif change == 'missing_guard_ref': details['conflicts'][0].pop('ref')
    elif change == 'malformed_guard_path': details['conflicts'][0]['path'] = 'at'
    elif change == 'multiple_guards': details['conflicts'].append(copy.deepcopy(details['conflicts'][0]))
    elif change == 'missing_guard_state': details['conflicts'][0].pop('base')
    elif change == 'malformed_guard_state': details['conflicts'][0]['base']['state'] = []
    elif change == 'missing_guard_value': details['conflicts'][0]['base'].pop('value')
    elif change == 'missing_choices': details['conflicts'][0].pop('choices')
    generated.refusal = ApiError(409, 'head_busy' if change == 'wrong_error_code' else 'conflict',
                                 'admission refused', details=details)
    with pytest.raises(CommitOutcomeUnknown) as caught:
        session.flush(idempotency_key='same-key')
    state = json.loads(path.read_bytes())
    assert caught.value.failure['details'] == details
    assert state['flight']['key'] == 'same-key' and not state.get('pending_changes')


def test_typed_distinct_movement_reevaluates_once(connected, monkeypatch):
    import copy
    from astrid.sdk.timeline import commit_session
    from tests.sdk.test_timeline_open_commit_v2 import advance, opened
    tl = opened(connected)
    _, generated, _ = connected
    original = generated.commit_timeline
    sent, evaluations = [], []
    monkeypatch.setattr(commit_session, '_function_rerun_conflict', lambda *args: None)
    def reply(*args, **kwargs):
        sent.append((copy.deepcopy(args[2]), kwargs['idempotency_key']))
        if len(sent) == 1:
            advance(generated, 10)
            raise ApiError(409, 'conflict', 'moved', details={
                'status': 'conflict', 'outcome': 'moved', 'current': copy.deepcopy(generated.head)})
        return original(*args, **kwargs)
    monkeypatch.setattr(generated, 'commit_timeline', reply)
    def edit(working):
        evaluations.append(working.head['revision_id'])
        working.move('parent/clip:a', 6)
    result = tl.commit(edit, idempotency_key='same-key')
    assert evaluations == ['r0', 'other-10']
    assert sent[0][1] == 'same-key' and sent[1][1] != sent[0][1]
    assert result['data']['status'] in {'accepted', 'merged', 'rebased'}


def test_unanswered_preview_transport_retains_original_flight(connected):
    session = open_session(connected)
    _, generated, path = connected
    session.queue_move('parent/clip:a', 5)
    generated.refusal = TimeoutError('no reply')
    with pytest.raises(CommitOutcomeUnknown):
        session.flush(idempotency_key='same-key', dry_run=True)
    state = json.loads(path.read_bytes())
    assert state['flight']['key'] == 'same-key'
    original = generated.calls[-1]
    assert state['flight']['body'].encode() == original[0]
    assert not state.get('pending_changes')
    generated.refusal = None
    open_session(connected).flush(idempotency_key='same-key', dry_run=True)
    assert generated.calls[-1] == original
    assert not generated.accepted


def test_duplicate_terminal_preview_refusals_do_not_create_two_pending_records(connected, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from astrid.sdk.timeline.sync import CommitRefused
    from tests.sdk.test_timeline_open_commit_v2 import opened
    tl = opened(connected)
    _, generated, path = connected
    entered, release = Event(), Event()
    calls = []
    def refuse(*args, **kwargs):
        calls.append(kwargs['idempotency_key'])
        if len(calls) == 1:
            entered.set()
            assert release.wait(10)
        raise ApiError(409, 'conflict', 'refused', details={'status': 'refused', 'outcome': 'refused'})
    monkeypatch.setattr(generated, 'commit_timeline', refuse)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(tl.commit, lambda working: working.move('parent/clip:a', 6), dry_run=True)
        try:
            assert entered.wait(10)
            with pytest.raises(CommitRefused) as other:
                tl.session.flush(dry_run=True, idempotency_key=calls[0])
        finally:
            release.set()
        with pytest.raises(CommitRefused) as late:
            first.result(timeout=10)
    state = json.loads(path.read_bytes())
    assert calls == [calls[0], calls[0]]
    assert other.value.pending_id in state['pending_changes']
    assert len(state['pending_changes']) == 1
    # The late caller does not acquire a second independently retryable record.
    assert late.value.pending_id is None
