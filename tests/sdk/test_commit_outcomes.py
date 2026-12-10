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
                                    {'status': 'conflict', 'outcome': 'moved',
                                     'base': {'revision_id': 'r0', 'publication_id': 'p0'},
                                     'current': current})
    assert _uncertain_wire_failure(failure({'revision_id': 'r0', 'publication_id': 'p0', 'extra': 1}), body) == 'unknown'
    assert _uncertain_wire_failure(failure({'revision_id': 'r1'}), body) == 'unknown'
    assert _uncertain_wire_failure(failure({'revision_id': 'r1', 'publication_id': 'p1'}), body) is None
    missing = WorkspaceClientError(409, 'conflict', 'moved', {
        'status': 'conflict', 'outcome': 'moved',
        'current': {'revision_id': 'r1', 'publication_id': 'p1'}})
    assert _uncertain_wire_failure(missing, body) == 'unknown'
    for outcome in ('refused', 'moved'):
        details = {'outcome': 'refused'} if outcome == 'refused' else failure(
            {'revision_id': 'r1', 'publication_id': 'p1'}).details
        assert _uncertain_wire_failure(
            WorkspaceClientError(503, 'protocol_error', 'unavailable', details), body) == 'unknown'


@pytest.mark.parametrize("outcome", ["refused", "moved"])
def test_generated_503_terminal_claim_keeps_exact_flight(connected, monkeypatch, outcome):
    import copy
    from tests.sdk.test_timeline_open_commit_v2 import opened

    tl = opened(connected)
    _, generated, path = connected
    evaluations, snapshots = [], []
    original = generated.commit_timeline

    def send(*args, **kwargs):
        snapshots.append(path.read_bytes())
        return original(*args, **kwargs)

    monkeypatch.setattr(generated, 'commit_timeline', send)
    details = {'outcome': outcome}
    if outcome == 'moved':
        details.update(status='conflict', base=copy.deepcopy(generated.head),
                       current={'revision_id': 'other', 'publication_id': 'pub-other'})
    generated.refusal = ApiError(503, 'internal_error', 'unavailable', details=details)

    def edit(working):
        evaluations.append(1)
        working.move('parent/clip:a', 6)

    with pytest.raises(CommitOutcomeUnknown):
        tl.commit(edit, idempotency_key='same-key')
    first = generated.calls[-1]
    frozen = snapshots[0]
    state = json.loads(frozen)
    assert path.read_bytes() == frozen and evaluations == [1]
    assert state['flight']['body'].encode() == first[0]
    assert state['flight']['key'] == first[1] == 'same-key' and state['flight']['fence']
    assert not state.get('pending_changes') and not generated.accepted
    generated.refusal = None
    opened(connected).commit(edit, idempotency_key='same-key')
    assert generated.calls == [first, first] and evaluations == [1]
    assert len(generated.accepted) == 1


@pytest.mark.parametrize("claim", ["fabricated_current", "foreign_base", "missing_base",
                                  "same_head", "lookup_failed"])
def test_unverified_movement_keeps_exact_flight(connected, monkeypatch, claim):
    import copy
    from tests.sdk.test_timeline_open_commit_v2 import opened

    tl = opened(connected)
    _, generated, path = connected
    evaluations, snapshots = [], []
    original = generated.commit_timeline

    def send(*args, **kwargs):
        snapshots.append(path.read_bytes())
        return original(*args, **kwargs)

    monkeypatch.setattr(generated, 'commit_timeline', send)
    base = copy.deepcopy(generated.head)
    raw = {'outcome': 'moved', 'status': 'conflict', 'base': base,
           'current': {'revision_id': 'forged', 'publication_id': 'pub-forged'}}
    if claim == 'foreign_base':
        raw['base'] = {'revision_id': 'foreign', 'publication_id': 'pub-foreign'}
    elif claim == 'missing_base':
        raw.pop('base')
    elif claim == 'same_head':
        raw['current'] = copy.deepcopy(base)
    # This is the corrected producer's diagnostic shape; the actual producer
    # and consumer classification boundary is exercised in Runtime's HTTP test.
    details = {key: copy.deepcopy(value) for key, value in raw.items() if key != 'outcome'}
    details['provider_details'] = copy.deepcopy(raw)
    generated.refusal = ApiError(409, 'conflict', 'unverified movement', details=details)

    def edit(working):
        evaluations.append(1)
        working.move('parent/clip:a', 6)

    with pytest.raises(CommitOutcomeUnknown) as caught:
        tl.commit(edit, idempotency_key='same-key')
    first = generated.calls[-1]
    frozen = snapshots[0]
    state = json.loads(frozen)
    assert caught.value.failure['details'] == details
    assert path.read_bytes() == frozen and evaluations == [1]
    assert state['flight']['body'].encode() == first[0]
    assert state['flight']['key'] == first[1] == 'same-key' and state['flight']['fence']
    assert not state.get('pending_changes') and not generated.accepted
    generated.refusal = None
    opened(connected).commit(edit, idempotency_key='same-key')
    assert generated.calls == [first, first] and evaluations == [1]
    assert len(generated.accepted) == 1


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

    from astrid.sdk.timeline.capture import capture_move
    from astrid.sdk.timeline.commit_session import _list_steps
    from astrid.sdk.timeline._common import TimelineEditError
    first = generated.calls[-1]
    flight = json.loads(frozen)['flight']
    assert flight['key'] == first[1] and flight['fence']
    replacement = capture_move(tl.bundle, 'parent/clip:a', 8)

    def refuse_replacement():
        live = opened(connected)
        before = path.read_bytes()
        state = live.session._state()
        with pytest.raises(CommitOutcomeUnknown):
            live.session.submit([replacement], label='replacement',
                                steps=_list_steps([replacement], 'replacement'),
                                expected_state=state, base=state['base'])
        with pytest.raises(TimelineEditError):
            opened(connected).commit([replacement], label='replacement')
        assert path.read_bytes() == before
        assert generated.calls == [first]
        assert evaluations == [1]

    refuse_replacement()
    suffix = open_session(connected).queue_move('parent/clip:a', 7)
    state = json.loads(path.read_bytes())
    assert state['flight'] == flight
    assert state['pending'][-1] == suffix
    refuse_replacement()
    generated.refusal = None
    open_session(connected).flush()
    assert generated.calls[-1] == first
    state = json.loads(path.read_bytes())
    assert state['flight'] is None and state['pending'] == [suffix]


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
    with pytest.raises(CommitOutcomeUnknown) as caught:
        session.flush(idempotency_key='same-key')
    state = json.loads(path.read_bytes())
    first = generated.calls[-1]
    assert caught.value.failure['details'] == details
    assert state['flight']['key'] == first[1] == 'same-key'
    assert state['flight']['body'].encode() == first[0]
    assert state['pending'] == [command] and not state.get('pending_changes')
    assert len(generated.calls) == 1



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
    assert not hasattr(caught.value, '_original_authored_guard')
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
                'status': 'conflict', 'outcome': 'moved',
                'base': {'revision_id': args[2]['base_revision_id'],
                         'publication_id': args[2]['base_publication_id']},
                'current': copy.deepcopy(generated.head)})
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


def _saved_retry_case(connected, monkeypatch, tmp_path):
    """Real durable outboxes and Agent commands; the Runtime boundary is fake."""
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline.capture import capture_move

    client, generated, _ = connected
    monkeypatch.setenv('ASTRID_RUNTIME_DATA_ROOT', str(tmp_path / 'saved-retry-data'))
    timeline = Timeline.open('p', 't', client=client)
    generated.path = timeline.session.outbox.path
    command = capture_move(timeline.bundle, 'parent/clip:a', 5)
    interrupted = timeline.session.save_interrupted(
        [command], base=timeline.session._state()['base'], label='Saved lease',
        steps=[{'id': 'edit', 'label': 'Saved lease', 'intent': '', 'tags': [],
                'command_ordinals': [0], 'patch': []}],
        merge='fields', reads=[], key='saved-lease', evaluation={'kind': 'list'},
    )
    assert interrupted.pending_id
    record = timeline.session.outbox.read()['pending_changes'][interrupted.pending_id]
    assert record['state'] == 'pending' and record['parts'][0]['commands'] == [command]
    assert 'retry_probe' not in record
    return timeline, client, generated, interrupted.pending_id


def test_saved_retry_statusless_refusal_recovers_without_another_probe(connected, monkeypatch, tmp_path):
    import copy
    from astrid.sdk.timeline import Timeline

    timeline, client, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    path = timeline.session.outbox.path
    before = copy.deepcopy(timeline.session.outbox.read()['pending_changes'][pending_id])
    details = {'outcome': 'refused'}
    probes = []
    calls = list(generated.calls)

    def probe(method, route, *, body, headers):
        assert method == 'POST' and route == '/v1/projects/p/timelines/t/commit'
        request = json.loads(body)
        assert request['dry_run'] is True
        assert request['commands'] == before['parts'][0]['commands']
        assert headers['Idempotency-Key'].startswith('clash-probe-')
        assert timeline.session.outbox.read()['pending_changes'][pending_id]['retry_probe']['phase'] == 'probe'
        probes.append(request)
        raise ApiError(400, 'protocol_error', 'Malformed JSON', details=details)

    monkeypatch.setattr(generated, '_request', probe, raising=False)
    result = timeline.retry(pending_id)
    assert result['status'] == 'refused' and result['data'] == details
    assert 'Malformed JSON' in result['summary']
    saved = timeline.session.outbox.read()['pending_changes'][pending_id]
    marker = saved.pop('retry_probe')
    assert saved == before and marker['phase'] == 'completed'
    assert not {'key', 'body', 'probe_key', 'probe_body', 'request'} & set(marker)
    frozen = path.read_bytes()
    reopened = Timeline.open('p', 't', client=client)
    assert reopened.retry(pending_id) == result
    assert reopened.retry(pending_id) == result
    assert len(probes) == 1 and path.read_bytes() == frozen
    assert generated.calls == calls and not generated.accepted


def _saved_preview_reply(timeline):
    import copy

    return {'would_status': 'merged',
            'evaluated_head': copy.deepcopy(timeline.session._state()['base']),
            'canonical_document': {}}


class _SavedRetryCrash(BaseException):
    """A phase-boundary interruption that bypasses ordinary error cleanup."""


def test_saved_retry_crash_before_probe_keeps_unknown_and_refuses_drop(
    connected, monkeypatch, tmp_path,
):
    import copy
    from astrid.sdk.timeline import Timeline, retry as retry_module
    from astrid.sdk.timeline._common import TimelineEditError
    from tests.sdk.test_timeline_open_commit_v2 import advance

    timeline, client, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    path = timeline.session.outbox.path
    before = copy.deepcopy(timeline.session.outbox.read())
    observed = []

    def crash_before_send(*args):
        observed.append(json.loads(path.read_bytes()))
        raise _SavedRetryCrash('before probe')

    monkeypatch.setattr(retry_module, '_probe', crash_before_send)
    with pytest.raises(_SavedRetryCrash, match='before probe'):
        timeline.retry(pending_id)
    assert len(observed) == 1
    marked = observed[0]['pending_changes'][pending_id]
    assert isinstance(marked.get('retry_probe'), dict)
    unmarked = copy.deepcopy(marked)
    unmarked.pop('retry_probe')
    assert unmarked == before['pending_changes'][pending_id]
    frozen = path.read_bytes()

    advance(generated, 7, clip='b')
    reopened = Timeline.open('p', 't', client=client)
    assert path.read_bytes() == frozen
    assert reopened.session._state()['base'] == before['base']
    with pytest.raises(TimelineEditError) as unknown:
        reopened.retry(pending_id)
    assert unknown.value.outcome == 'unknown'
    with pytest.raises(TimelineEditError):
        reopened.retry(pending_id, lambda working: pytest.fail('reevaluated unknown saved intent'))
    with pytest.raises(TimelineEditError):
        reopened.pending_drop(pending_id, reason='cannot discard uncertain custody')
    assert len(observed) == 1 and path.read_bytes() == frozen
    assert reopened.session.outbox.read()['pending_changes'][pending_id]['state'] == 'pending'


def test_saved_retry_completed_preview_recovers_same_result_without_another_probe(
    connected, monkeypatch, tmp_path,
):
    import copy
    from astrid.sdk.timeline import Timeline, retry as retry_module

    timeline, client, _, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    path = timeline.session.outbox.path
    before = copy.deepcopy(timeline.session.outbox.read()['pending_changes'][pending_id])
    probes = []
    monkeypatch.setattr(retry_module, '_probe',
                        lambda *args: probes.append(1) or _saved_preview_reply(timeline))
    monkeypatch.setattr(retry_module, '_preview_diff', lambda *args: {'changes': []})
    preview = timeline.retry(pending_id)
    assert preview['status'] == 'preview'
    saved = timeline.session.outbox.read()['pending_changes'][pending_id]
    assert set(saved) - set(before) == {'retry_probe'}
    assert saved['retry_probe']['phase'] == 'completed'
    assert saved['state'] == 'pending' and saved['parts'] == before['parts']
    assert not {'key', 'body', 'probe_key', 'probe_body', 'request'} & set(saved['retry_probe'])
    frozen = path.read_bytes()

    reopened = Timeline.open('p', 't', client=client)
    assert reopened.retry(pending_id) == preview
    assert reopened.retry(pending_id) == preview
    reopened.pending_show(pending_id)
    assert probes == [1] and path.read_bytes() == frozen


def test_saved_retry_crash_after_definitive_result_recovers_before_acknowledgement(
    connected, monkeypatch, tmp_path,
):
    from astrid.sdk.timeline import Timeline, retry as retry_module

    timeline, client, _, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    outbox = timeline.session.outbox
    probes = []
    monkeypatch.setattr(retry_module, '_probe',
                        lambda *args: probes.append(1) or _saved_preview_reply(timeline))
    monkeypatch.setattr(retry_module, '_preview_diff', lambda *args: {'changes': []})
    write = outbox.write
    completed_writes = []

    def crash_after_record(state):
        write(state)
        marker = state['pending_changes'][pending_id].get('retry_probe')
        if isinstance(marker, dict) and marker.get('phase') == 'completed':
            completed_writes.append(outbox.path.read_bytes())
            raise _SavedRetryCrash('after definitive preview, before acknowledgement')

    monkeypatch.setattr(outbox, 'write', crash_after_record)
    with pytest.raises(_SavedRetryCrash, match='before acknowledgement'):
        timeline.retry(pending_id)
    assert len(completed_writes) == 1
    reopened = Timeline.open('p', 't', client=client)
    recovered = reopened.retry(pending_id)
    assert recovered['status'] == 'preview' and recovered['pending_id'] == pending_id
    assert recovered['data']['diff'] == {'changes': []}
    assert reopened.retry(pending_id) == recovered
    assert probes == [1] and outbox.path.read_bytes() == completed_writes[0]


def test_saved_retry_second_owner_is_refused_while_probe_is_outstanding(
    connected, monkeypatch, tmp_path,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from astrid.sdk.timeline import Timeline, retry as retry_module
    from astrid.sdk.timeline._common import TimelineEditError
    from tests.sdk.test_timeline_sync import Client

    timeline, _, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    peer_client = Client(generated)
    peer_client._remote._transport._last_handshake['actor_id'] = 'second-owner'
    peer = Timeline.open('p', 't', client=peer_client)
    peer_before = peer.session.outbox.path.read_bytes()
    entered, release = Event(), Event()
    probes = []

    def probe(*args):
        probes.append(1)
        entered.set()
        assert release.wait(10)
        return _saved_preview_reply(timeline)

    monkeypatch.setattr(retry_module, '_probe', probe)
    monkeypatch.setattr(retry_module, '_preview_diff', lambda *args: {'changes': []})
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(timeline.retry, pending_id)
        try:
            assert entered.wait(10)
            second = pool.submit(peer.retry, pending_id)
            # Returning before the probe is released also proves owner/caller
            # locks are not held across that callback/network boundary.
            with pytest.raises(TimelineEditError):
                second.result(timeout=3)
            assert peer.session.outbox.path.read_bytes() == peer_before
            assert probes == [1]
        finally:
            release.set()
        assert first.result(timeout=10)['status'] == 'preview'


def test_saved_retry_function_takes_lease_before_user_callback(
    connected, monkeypatch, tmp_path,
):
    from astrid.sdk.timeline import retry as retry_module

    timeline, _, _, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    callbacks = []
    monkeypatch.setattr(retry_module.clash, '_history',
                        lambda *args: (timeline.session._state()['base'], []))

    def stop_after_inspection(working):
        callbacks.append(timeline.session.outbox.read()['pending_changes'][pending_id])
        raise _SavedRetryCrash('before saved-function evaluation')

    with pytest.raises(_SavedRetryCrash, match='saved-function evaluation'):
        timeline.retry(pending_id, stop_after_inspection)
    assert len(callbacks) == 1
    assert isinstance(callbacks[0].get('retry_probe'), dict)
    assert callbacks[0]['state'] == 'pending'


@pytest.mark.parametrize('failure', ['dirty', 'noop'])
@pytest.mark.parametrize('resolution', ['drop', 'rerun'])
def test_saved_function_local_failure_keeps_intent_and_allows_exact_owner_resolution(
    connected, monkeypatch, tmp_path, failure, resolution,
):
    import copy
    from astrid.sdk.timeline import Timeline, retry as retry_module
    from astrid.sdk.timeline._common import TimelineEditError
    from tests.sdk.test_timeline_sync import Client

    owner, client, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    path = owner.session.outbox.path
    before = copy.deepcopy(owner.session.outbox.read()['pending_changes'][pending_id])
    head = copy.deepcopy(generated.head)
    publications = copy.deepcopy(generated.publications)
    calls = list(generated.calls)
    monkeypatch.setattr(retry_module.clash, '_history', lambda *args: (head, []))
    new_lease = retry_module._new_lease
    tokens = []

    def observe_lease(*args):
        marker = new_lease(*args)
        tokens.append(marker['token'])
        return marker

    monkeypatch.setattr(retry_module, '_new_lease', observe_lease)
    callbacks = []

    def noop(working):
        marker = owner.session.outbox.read()['pending_changes'][pending_id]['retry_probe']
        assert marker['phase'] == 'function' and marker['token'] == tokens[0]
        callbacks.append(1)

    message = 'no pending timeline edits'
    if failure == 'dirty':
        owner.move('parent/clip:b', 6)
        message = 'requires a clean local session'
    with pytest.raises(TimelineEditError, match=message):
        owner.retry(pending_id, noop)
    assert callbacks == ([] if failure == 'dirty' else [1])
    saved = owner.session.outbox.read()['pending_changes'][pending_id]
    marker = saved.pop('retry_probe')
    assert saved == before and marker['phase'] == 'completed'
    assert tokens == [marker['token']] and 'fence' not in marker
    assert owner.session._state()['flight'] is None
    assert generated.calls == calls and not generated.accepted
    assert generated.head == head and generated.publications == publications

    frozen = path.read_bytes()
    peer_client = Client(generated)
    peer_client._remote._transport._last_handshake['actor_id'] = 'local-failure-peer'
    peer = Timeline.open('p', 't', client=peer_client)
    peer_before = peer.session.outbox.path.read_bytes()
    with pytest.raises(TimelineEditError):
        peer.retry(pending_id)
    with pytest.raises(TimelineEditError):
        peer.retry(pending_id, lambda working: pytest.fail('competing owner evaluated'))
    assert peer.session.outbox.path.read_bytes() == peer_before

    reopened = Timeline.open('p', 't', client=client)
    result = reopened.retry(pending_id)
    assert result['status'] == 'refused' and result['pending_id'] == pending_id
    assert result['data']['code'] == 'saved_function_local_failure'
    assert message in result['summary']
    assert reopened.retry(pending_id) == result
    assert tokens == [marker['token']] and path.read_bytes() == frozen
    assert generated.calls == calls and not generated.accepted
    assert generated.head == head and generated.publications == publications

    if resolution == 'drop':
        dropped = reopened.pending_drop(pending_id, reason='explicit local failure resolution')
        assert dropped['state'] == 'dropped' and dropped['parts'] == before['parts']
        assert 'retry_probe' not in dropped
        assert tokens == [marker['token']]
        assert generated.calls == calls and not generated.accepted
        assert generated.head == head and generated.publications == publications
    else:
        def edit(working):
            working.move('parent/clip:a', 5)

        accepted = reopened.retry(pending_id, edit)
        assert accepted['status'] in {'accepted', 'merged', 'rebased', 'landed'}
        assert len(tokens) == 2 and tokens[0] != tokens[1]
        assert reopened.pending_show(pending_id)['state'] == 'landed'
        assert len(generated.calls) == len(calls) + 1 and len(generated.accepted) == 1
        assert generated.head != head and len(generated.publications) == len(publications) + 1


@pytest.mark.parametrize('operation', ['retry', 'function', 'preview_commit', 'submit'])
def test_completed_saved_retry_refuses_another_caller_before_any_effect(
    connected, monkeypatch, tmp_path, operation,
):
    """A returned preview still owns the saved part until explicit resolution."""
    from astrid.sdk.timeline import Timeline, retry as retry_module
    from astrid.sdk.timeline._common import TimelineEditError
    from astrid.sdk.timeline.sync import _part_identity
    from tests.sdk.test_timeline_sync import Client

    owner, _, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    probes = []
    monkeypatch.setattr(retry_module.clash, '_history',
                        lambda session, *args: (session._state()['base'], []))
    monkeypatch.setattr(retry_module, '_probe',
                        lambda *args: probes.append(1) or _saved_preview_reply(owner))
    monkeypatch.setattr(retry_module, '_preview_diff', lambda *args: {'changes': []})
    preview = owner.retry(pending_id)
    assert preview['status'] == 'preview'
    peer_client = Client(generated)
    peer_client._remote._transport._last_handshake['actor_id'] = 'completed-lease-peer'
    peer = Timeline.open('p', 't', client=peer_client)
    owner_before = owner.session.outbox.path.read_bytes()
    peer_before = peer.session.outbox.path.read_bytes()
    sends_before = list(generated.calls)
    callbacks = []

    def edit(working):
        callbacks.append(1)
        working.move('parent/clip:a', 8)

    saved = owner.session.outbox.read()['pending_changes'][pending_id]
    part = saved['parts'][saved.get('part', 0)]
    with pytest.raises(TimelineEditError):
        if operation == 'retry':
            peer.retry(pending_id)
        elif operation == 'function':
            peer.retry(pending_id, edit)
        elif operation == 'preview_commit':
            peer.commit(preview)
        else:
            peer.session.submit(
                part['commands'], label=part['commit_options']['label'],
                steps=part['commit_options']['steps'], merge='fields',
                expected_state=peer.session._state(), base=part['base'],
                pending_id=pending_id, pending_path=str(owner.session.outbox.path),
                pending_part=saved.get('part', 0), pending_identity=_part_identity(saved),
            )
    assert callbacks == [] and probes == [1]
    assert generated.calls == sends_before
    assert owner.session.outbox.path.read_bytes() == owner_before
    assert peer.session.outbox.path.read_bytes() == peer_before


def test_saved_retry_lease_write_failure_prevents_probe(connected, monkeypatch, tmp_path):
    from astrid.sdk.timeline import retry as retry_module

    owner, _, _, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    outbox = owner.session.outbox
    original_write = outbox.write
    before = outbox.path.read_bytes()
    attempts, probes = [], []

    def fail_lease_write(state):
        if 'retry_probe' in state['pending_changes'][pending_id]:
            attempts.append(1)
            raise OSError('lease fsync failed before probe')
        original_write(state)

    monkeypatch.setattr(outbox, 'write', fail_lease_write)
    monkeypatch.setattr(retry_module, '_probe',
                        lambda *args: probes.append(1) or _saved_preview_reply(owner))
    monkeypatch.setattr(retry_module, '_preview_diff', lambda *args: {'changes': []})
    with pytest.raises(OSError, match='lease fsync failed'):
        owner.retry(pending_id)
    assert attempts == [1] and probes == []
    assert outbox.path.read_bytes() == before


def test_saved_retry_completion_write_failure_keeps_unknown_custody(
    connected, monkeypatch, tmp_path,
):
    from astrid.sdk.timeline import Timeline, retry as retry_module
    from astrid.sdk.timeline._common import TimelineEditError

    owner, client, _, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    outbox = owner.session.outbox
    original_write = outbox.write
    attempts, probes = [], []

    def fail_completion_write(state):
        marker = state['pending_changes'][pending_id].get('retry_probe')
        if isinstance(marker, dict) and marker.get('phase') == 'completed':
            attempts.append(1)
            raise OSError('completed result fsync failed')
        original_write(state)

    monkeypatch.setattr(outbox, 'write', fail_completion_write)
    monkeypatch.setattr(retry_module, '_probe',
                        lambda *args: probes.append(1) or _saved_preview_reply(owner))
    monkeypatch.setattr(retry_module, '_preview_diff', lambda *args: {'changes': []})
    with pytest.raises(OSError, match='completed result fsync failed'):
        owner.retry(pending_id)
    assert attempts == [1] and probes == [1]
    frozen = outbox.path.read_bytes()
    saved = outbox.read()['pending_changes'][pending_id]
    assert saved['state'] == 'pending' and saved['retry_probe']['phase'] != 'completed'
    reopened = Timeline.open('p', 't', client=client)
    with pytest.raises(TimelineEditError) as unknown:
        reopened.retry(pending_id)
    assert unknown.value.outcome == 'unknown'
    with pytest.raises(TimelineEditError):
        reopened.pending_drop(pending_id)
    assert probes == [1] and outbox.path.read_bytes() == frozen


@pytest.mark.parametrize('reply', [None, {}, {'would_status': 'unavailable'},
                                 {'would_status': 'accepted'}, {'details': []}])
def test_saved_retry_malformed_success_stays_unknown(connected, monkeypatch, tmp_path, reply):
    from astrid.sdk.timeline import Timeline, retry as retry_module
    from astrid.sdk.timeline._common import TimelineEditError

    owner, client, _, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    probes = []
    monkeypatch.setattr(retry_module, '_probe', lambda *args: probes.append(1) or reply)
    with pytest.raises(TimelineEditError) as unknown:
        owner.retry(pending_id)
    assert unknown.value.outcome == 'unknown'
    frozen = owner.session.outbox.path.read_bytes()
    reopened = Timeline.open('p', 't', client=client)
    with pytest.raises(TimelineEditError):
        reopened.retry(pending_id)
    with pytest.raises(TimelineEditError):
        reopened.pending_drop(pending_id)
    assert probes == [1] and owner.session.outbox.path.read_bytes() == frozen
    saved = owner.session.outbox.read()['pending_changes'][pending_id]
    assert saved['state'] == 'pending' and saved['retry_probe']['phase'] == 'probe'


@pytest.mark.parametrize('kind', ['function', 'commands'])
@pytest.mark.parametrize('crash', [False, True])
def test_saved_direct_preview_recovers_completed_result(
    connected, monkeypatch, tmp_path, kind, crash,
):
    from astrid.sdk.timeline import Timeline

    owner, client, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    record = owner.session.outbox.read()['pending_changes'][pending_id]
    edit = (lambda working: working.move('parent/clip:a', 5)) if kind == 'function' else record['parts'][0]['commands']
    original_write = owner.session.outbox.write

    def interrupt_after_completed(state):
        original_write(state)
        if state['pending_changes'][pending_id].get('retry_probe', {}).get('phase') == 'completed':
            raise _SavedRetryCrash('saved direct preview is durable')

    if crash:
        monkeypatch.setattr(owner.session.outbox, 'write', interrupt_after_completed)
        with pytest.raises(_SavedRetryCrash, match='direct preview is durable'):
            owner.commit(edit, label='Saved preview', pending=pending_id, dry_run=True)
        expected = owner.session.outbox.read()['pending_changes'][pending_id]['retry_probe']['result']
    else:
        expected = owner.commit(edit, label='Saved preview', pending=pending_id, dry_run=True)
    assert expected['status'] == 'preview' and expected['receipt'] is None
    state = owner.session.outbox.read()
    assert state['flight'] is None and state['pending'] == []
    assert state['pending_changes'][pending_id]['retry_probe']['phase'] == 'completed'
    assert state['pending_changes'][pending_id]['state'] == 'pending'
    calls = list(generated.calls)
    reopened = Timeline.open('p', 't', client=client)
    assert reopened.retry(pending_id) == expected
    assert reopened.retry(pending_id) == expected
    assert generated.calls == calls
    reopened.pending_drop(pending_id, reason='explicitly declined the completed preview')
    assert 'retry_probe' not in reopened.session.outbox.read()['pending_changes'][pending_id]


def test_saved_foreign_preview_recovers_after_owner_write_before_caller_cleanup(
    connected, monkeypatch, tmp_path,
):
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline.outbox import Outbox
    from tests.sdk.test_timeline_sync import Client

    owner, _, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    peer_client = Client(generated)
    peer_client._remote._transport._last_handshake['actor_id'] = 'foreign-preview'
    peer = Timeline.open('p', 't', client=peer_client)
    generated.path = peer.session.outbox.path
    owner_path = owner.session.outbox.path
    original_write = Outbox.write

    def interrupt_between_outboxes(box, state):
        original_write(box, state)
        marker = state.get('pending_changes', {}).get(pending_id, {}).get('retry_probe', {})
        if box.path == owner_path and marker.get('phase') == 'completed':
            raise _SavedRetryCrash('owner completed before caller cleanup')

    monkeypatch.setattr(Outbox, 'write', interrupt_between_outboxes)
    with pytest.raises(_SavedRetryCrash, match='before caller cleanup'):
        peer.commit(lambda working: working.move('parent/clip:a', 5),
                    label='Foreign preview', pending=pending_id, dry_run=True)
    completed = owner.session.outbox.read()['pending_changes'][pending_id]['retry_probe']['result']
    assert peer.session.outbox.read()['flight'] is not None
    calls = list(generated.calls)
    reopened = Timeline.open('p', 't', client=peer_client)
    assert reopened.retry(pending_id) == completed
    assert reopened.session.outbox.read()['flight'] is None
    assert reopened.session.outbox.read()['pending'] == []
    assert generated.calls == calls


@pytest.mark.parametrize('kind', ['function', 'commands'])
def test_saved_direct_preview_refusal_retains_completed_result(
    connected, monkeypatch, tmp_path, kind,
):
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline.sync import CommitRefused

    owner, client, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    record = owner.session.outbox.read()['pending_changes'][pending_id]
    edit = (lambda working: working.move('parent/clip:a', 5)) if kind == 'function' else record['parts'][0]['commands']
    details = {'outcome': 'refused', 'status': 'refused', 'reason': 'invalid_command'}
    generated.refusal = ApiError(400, 'invalid_command', 'Definitive preview refusal', details=details)
    with pytest.raises(CommitRefused) as refused:
        owner.commit(edit, label='Refused saved preview', pending=pending_id, dry_run=True)
    assert refused.value.pending_id == pending_id and refused.value.failure['details'] == details
    state = owner.session.outbox.read()
    assert state['flight'] is None and state['pending'] == []
    assert state['pending_changes'][pending_id]['retry_probe']['phase'] == 'completed'
    calls = list(generated.calls)
    reopened = Timeline.open('p', 't', client=client)
    result = reopened.retry(pending_id)
    assert result['status'] == 'refused' and result['data'] == details
    assert reopened.retry(pending_id) == result and generated.calls == calls


def test_saved_retry_function_does_not_hold_locks_across_callback(
    connected, monkeypatch, tmp_path,
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from astrid.sdk.timeline import Timeline, retry as retry_module
    from astrid.sdk.timeline._common import TimelineEditError
    from tests.sdk.test_timeline_sync import Client

    owner, _, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    peer_client = Client(generated)
    peer_client._remote._transport._last_handshake['actor_id'] = 'callback-peer'
    peer = Timeline.open('p', 't', client=peer_client)
    monkeypatch.setattr(retry_module.clash, '_history', lambda *args: (owner.head, []))
    entered, release = Event(), Event()

    def callback(working):
        entered.set()
        assert release.wait(10)
        raise _SavedRetryCrash('callback interrupted')

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(owner.retry, pending_id, callback)
        try:
            assert entered.wait(10)
            second = pool.submit(peer.retry, pending_id)
            with pytest.raises(TimelineEditError):
                second.result(timeout=3)
        finally:
            release.set()
        with pytest.raises(_SavedRetryCrash, match='callback interrupted'):
            first.result(timeout=10)
    assert owner.session.outbox.read()['pending_changes'][pending_id]['retry_probe']['phase'] == 'function'


def test_saved_preview_staging_keeps_owner_and_caller_validation_atomic(
    connected, monkeypatch, tmp_path,
):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event
    from astrid.sdk.timeline import Timeline, retry as retry_module
    from astrid.sdk.timeline._common import TimelineEditError
    from tests.sdk.test_timeline_sync import Client

    owner, _, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    peer_client = Client(generated)
    peer_client._remote._transport._last_handshake['actor_id'] = 'staging-peer'
    peer = Timeline.open('p', 't', client=peer_client)
    generated.path = peer.session.outbox.path
    monkeypatch.setattr(retry_module, '_probe', lambda *args: _saved_preview_reply(owner))
    monkeypatch.setattr(retry_module, '_preview_diff', lambda *args: {'changes': []})
    preview = peer.retry(pending_id)
    original_write = peer.session.outbox.write
    staging, staged, sending, sent, competing = (Event() for _ in range(5))

    def pause_caller_stage(state):
        flight = state.get('flight')
        if flight and flight.get('pending_id') == pending_id:
            staging.set()
            assert staged.wait(10)
        original_write(state)

    def pause_network(*args, **kwargs):
        sending.set()
        assert sent.wait(10)
        raise _SavedRetryCrash('interrupted after atomic staging')

    def competing_retry():
        competing.set()
        return owner.retry(pending_id)

    monkeypatch.setattr(peer.session.outbox, 'write', pause_caller_stage)
    monkeypatch.setattr(generated, 'commit_timeline', pause_network)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(peer.commit, preview)
        try:
            assert staging.wait(10)
            second = pool.submit(competing_retry)
            assert competing.wait(10)
            # Owner validation cannot slip between its lease write and the
            # caller's durable flight write, even for different actor outboxes.
            with pytest.raises(TimeoutError):
                second.result(timeout=0.2)
            assert not sending.is_set()
            staged.set()
            assert sending.wait(10)
            with pytest.raises(TimelineEditError):
                second.result(timeout=3)
        finally:
            staged.set()
            sent.set()
        with pytest.raises(_SavedRetryCrash, match='after atomic staging'):
            first.result(timeout=10)
    saved = owner.session.outbox.read()['pending_changes'][pending_id]
    flight = peer.session.outbox.read()['flight']
    assert saved['state'] == 'pending' and saved['retry_probe']['phase'] == 'commit'
    assert saved['retry_probe']['fence'] == flight['fence']
    assert len(generated.accepted) == 0


def test_saved_preview_staging_revalidates_exact_completed_lease(
    connected, monkeypatch, tmp_path,
):
    import copy
    import uuid
    from astrid.sdk.timeline import Timeline, retry as retry_module
    from astrid.sdk.timeline._common import TimelineEditError
    from tests.sdk.test_timeline_sync import Client

    owner, _, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    peer_client = Client(generated)
    peer_client._remote._transport._last_handshake['actor_id'] = 'replacement-peer'
    peer = Timeline.open('p', 't', client=peer_client)
    generated.path = peer.session.outbox.path
    monkeypatch.setattr(retry_module, '_probe', lambda *args: _saved_preview_reply(owner))
    monkeypatch.setattr(retry_module, '_preview_diff', lambda *args: {'changes': []})
    preview = peer.retry(pending_id)
    original_submit = peer.session.submit
    caller_before = peer.session.outbox.path.read_bytes()
    replacements = []

    def replace_completed_lease_before_staging(*args, **kwargs):
        # A concurrent operation by this same caller finished with a new lease
        # after commit_preview validated the old result. The saved part and
        # caller outbox are unchanged, so their identities alone cannot fence it.
        with owner.session.outbox.locked():
            state = owner.session.outbox.read()
            marker = state['pending_changes'][pending_id]['retry_probe']
            marker['token'] = uuid.uuid4().hex
            replacements.append(copy.deepcopy(marker))
            owner.session.outbox.write(state)
        return original_submit(*args, **kwargs)

    monkeypatch.setattr(peer.session, 'submit', replace_completed_lease_before_staging)
    with pytest.raises(TimelineEditError):
        peer.commit(preview)
    assert len(replacements) == 1
    assert owner.session.outbox.read()['pending_changes'][pending_id]['retry_probe'] == replacements[0]
    assert peer.session.outbox.path.read_bytes() == caller_before
    assert generated.calls == []


@pytest.mark.parametrize('boundary', ['owner_lease', 'caller_flight'])
def test_saved_foreign_stage_write_failure_prevents_send(
    connected, monkeypatch, tmp_path, boundary,
):
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline._common import TimelineEditError
    from astrid.sdk.timeline.outbox import Outbox
    from astrid.sdk.timeline.sync import _part_identity
    from tests.sdk.test_timeline_sync import Client

    owner, _, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    peer_client = Client(generated)
    peer_client._remote._transport._last_handshake['actor_id'] = 'stage-fsync-peer'
    peer = Timeline.open('p', 't', client=peer_client)
    original_write = Outbox.write
    owner_before = owner.session.outbox.path.read_bytes()
    caller_before = peer.session.outbox.path.read_bytes()
    record = owner.session.outbox.read()['pending_changes'][pending_id]
    part = record['parts'][0]
    failures = []

    def fail_before_write(box, state):
        marker = state.get('pending_changes', {}).get(pending_id, {}).get('retry_probe')
        fail_owner = boundary == 'owner_lease' and box.path == owner.session.outbox.path and marker
        fail_caller = boundary == 'caller_flight' and box.path == peer.session.outbox.path and state.get('flight')
        if fail_owner or fail_caller:
            failures.append(boundary)
            raise OSError('saved stage fsync failed')
        original_write(box, state)

    monkeypatch.setattr(Outbox, 'write', fail_before_write)
    with pytest.raises(OSError, match='saved stage fsync failed'):
        peer.session.submit(
            part['commands'], label=part['commit_options']['label'],
            steps=part['commit_options']['steps'], reads=[], expected_state=peer.session._state(),
            base=part['base'], pending_id=pending_id, pending_path=str(owner.session.outbox.path),
            pending_part=0, pending_identity=_part_identity(record),
        )
    assert failures == [boundary] and generated.calls == []
    assert peer.session.outbox.path.read_bytes() == caller_before
    if boundary == 'owner_lease':
        assert owner.session.outbox.path.read_bytes() == owner_before
    else:
        saved = owner.session.outbox.read()['pending_changes'][pending_id]
        assert saved['state'] == 'pending' and saved['retry_probe']['phase'] == 'commit'
        assert peer.session.outbox.read()['flight'] is None
        frozen = owner.session.outbox.path.read_bytes()
        with pytest.raises(TimelineEditError):
            peer.retry(pending_id)
        with pytest.raises(TimelineEditError):
            owner.pending_drop(pending_id)
        assert owner.session.outbox.path.read_bytes() == frozen


def test_saved_retry_real_malformed_preview_response_stays_unknown(
    connected, monkeypatch, tmp_path,
):
    from types import SimpleNamespace
    from astrid.sdk.timeline._common import TimelineEditError

    owner, _, _, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    replies = []

    def incomplete_preview(*args, **kwargs):
        replies.append(1)
        return SimpleNamespace(ok=True, as_dict=lambda: {'data': {
            'status': 'preview', 'would_status': 'accepted', 'evaluated_head': owner.head,
        }})

    monkeypatch.setattr(owner.session.client.timelines, 'commit', incomplete_preview)
    with pytest.raises(TimelineEditError) as unknown:
        owner.retry(pending_id)
    assert unknown.value.outcome == 'unknown' and replies == [1]
    frozen = owner.session.outbox.path.read_bytes()
    with pytest.raises(TimelineEditError):
        owner.pending_drop(pending_id)
    assert owner.session.outbox.path.read_bytes() == frozen


@pytest.mark.parametrize('legacy_fence', [False, True])
def test_legacy_saved_preview_flight_acquires_lease_before_exact_replay(
    connected, monkeypatch, tmp_path, legacy_fence,
):
    import copy
    from astrid.sdk.timeline import Timeline

    owner, client, generated, pending_id = _saved_retry_case(connected, monkeypatch, tmp_path)
    original_commit = generated.commit_timeline
    before_send = []

    def crash_before_send(*args, **kwargs):
        before_send.append(owner.session.outbox.read()['flight'])
        raise _SavedRetryCrash('saved preview was staged')

    monkeypatch.setattr(generated, 'commit_timeline', crash_before_send)
    with pytest.raises(_SavedRetryCrash, match='preview was staged'):
        owner.commit(lambda working: working.move('parent/clip:a', 5),
                     label='Legacy saved preview', pending=pending_id, dry_run=True)
    with owner.session.outbox.locked():
        state = owner.session._state()
        state['pending_changes'][pending_id].pop('retry_probe')
        if legacy_fence:
            state['flight'].pop('fence')
        owner.session.outbox.write(state)
    original_flight = copy.deepcopy(state['flight'])
    inspected = []

    def verify_lease_before_replay(*args, **kwargs):
        durable = owner.session.outbox.read()
        marker = durable['pending_changes'][pending_id]['retry_probe']
        assert marker['phase'] == 'commit' and marker['fence'] == durable['flight']['fence']
        assert durable['flight']['body'] == original_flight['body']
        assert durable['flight']['key'] == original_flight['key']
        inspected.append(1)
        return original_commit(*args, **kwargs)

    monkeypatch.setattr(generated, 'commit_timeline', verify_lease_before_replay)
    reopened = Timeline.open('p', 't', client=client)
    from astrid.sdk.timeline._common import TimelineEditError
    frozen = reopened.session.outbox.path.read_bytes()
    with pytest.raises(TimelineEditError):
        reopened.pending_drop(pending_id)
    assert reopened.session.outbox.path.read_bytes() == frozen
    result = reopened.session.flush(dry_run=True)
    assert result['status'] == 'preview' and inspected == [1]
    assert reopened.session.outbox.read()['flight'] is None
    assert reopened.session.outbox.read()['pending_changes'][pending_id]['retry_probe']['phase'] == 'completed'
    assert reopened.retry(pending_id) == result
    assert len(generated.calls) == 1 and generated.accepted == {}


def test_late_saved_preview_cannot_replace_completed_result(real_runtime, tmp_path, monkeypatch):
    import copy
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event, Lock
    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline._common import TimelineEditError
    from astrid.sdk.timeline.capture import capture_move
    from astrid.sdk.timeline.outbox import request_bytes
    from tests.editing_conformance.test_commit_runtime_m1 import open_client
    from tests.sdk.timeline_moved_fixture import moved_case

    daemon, client, project, path, owner = moved_case(real_runtime, tmp_path)
    owner.commit(lambda working: working.add_text("Peer", at=0, hold=1, track="titles", id="b"),
                 label="Seed peer", idempotency_key="seed-peer")
    base = copy.deepcopy(owner.head)
    commands = [capture_move(owner.bundle, "parent/clip:a", 5)]
    interrupted = owner.session.save_interrupted(
        commands, base=base, label="Saved duplicate preview", key="saved-duplicate-preview",
        steps=[{"id": "saved-part", "label": "Saved duplicate preview", "intent": "", "tags": [],
                "command_ordinals": [0], "patch": []}],
        merge="fields", reads=[], evaluation={"kind": "list"},
    )
    pending_id = interrupted.pending_id
    assert pending_id
    original_record = copy.deepcopy(owner.session.outbox.read()["pending_changes"][pending_id])
    peer = Timeline.open(project, "film", client=open_client(daemon),
                         outbox_path=tmp_path / "disjoint-peer.json")
    replay = Timeline.open(project, "film", client=client, outbox_path=path)
    first_received, release_first = Event(), Event()
    request_lock = Lock()
    requests, replies = [], {}
    send = client.timelines.commit

    def delay_first_real_response(*args, **kwargs):
        with request_lock:
            index = len(requests)
            requests.append((request_bytes(args[2]).decode(), kwargs["idempotency_key"]))
        result = send(*args, **kwargs)
        raw = copy.deepcopy(result.as_dict())
        assert result.ok and raw["data"]["status"] == "preview", raw
        with request_lock:
            replies[index] = raw
        if index == 0:
            first_received.set()
            assert release_first.wait(30)
        return result

    monkeypatch.setattr(client.timelines, "commit", delay_first_real_response)
    late_error = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(owner.commit, commands, label="Saved duplicate preview",
                            pending=pending_id, dry_run=True)
        try:
            assert first_received.wait(30)
            flight = copy.deepcopy(owner.session.outbox.read()["flight"])
            peer_result = peer.commit(lambda working: working.move("parent/clip:b", 8),
                                      label="Disjoint peer", idempotency_key="disjoint-peer")
            peer_head = copy.deepcopy(peer.head)
            assert peer_result["receipt"]["receipt_id"] == peer_head["publication_id"]
            assert peer_head != base
            preview = replay.commit(dry_run=True)
            completed = copy.deepcopy(owner.session.outbox.read()["pending_changes"][pending_id]["retry_probe"])
            frozen = path.read_bytes()
            assert completed["phase"] == "completed" and completed["fence"] == flight["fence"]
            assert owner.session.outbox.read()["flight"] is None
            assert len(requests) == 2 and requests[0] == requests[1] == (flight["body"], flight["key"])
        finally:
            release_first.set()
        try:
            first.result(timeout=30)
        except TimelineEditError as exc:
            late_error = exc

    # Both replies are genuine previews of the same request, evaluated on
    # different real heads. Only the response that completed the flight wins.
    assert replies[0]["data"]["evaluated_head"] == base
    assert replies[1]["data"]["evaluated_head"] == peer_head
    assert path.read_bytes() == frozen
    assert late_error is not None
    saved = owner.session.outbox.read()["pending_changes"][pending_id]
    assert saved["retry_probe"] == completed
    assert saved["state"] == "pending" and saved["parts"] == original_record["parts"]
    assert preview["receipt"] is None and preview["data"]["evaluated_head"] == peer_head
    reopened = Timeline.open(project, "film", client=client, outbox_path=path)
    assert reopened.retry(pending_id) == preview
    assert reopened.retry(pending_id) == preview
    assert len(requests) == 2 and path.read_bytes() == frozen


@pytest.mark.parametrize("outcome, valid_status", [("refused", 400), ("moved", 409)])
def test_internal_http_status_preserves_error_envelope_and_classification(outcome, valid_status):
    from astrid_runtime_client import WorkspaceClient as GeneratedWorkspaceClient
    from astrid.sdk.contracts import DomainResult, ErrorObject
    from astrid.sdk.remote import _RemoteFamily
    from astrid.sdk.timeline.sync import _response, _uncertain_wire_failure
    from astrid.sdk.workspace_client import WorkspaceClient, WorkspaceClientError

    body = {"project_id": "p", "timeline_id": "t",
            "base_revision_id": "r0", "base_publication_id": "p0"}
    details = {"outcome": outcome, "provider_details": {"status": 503, "raw": ["unchanged"]}}
    if outcome == "moved":
        details.update(status="conflict", base={"revision_id": "r0", "publication_id": "p0"},
                       current={"revision_id": "r1", "publication_id": "p1"})
    public = {"code": "conflict", "message": "provider reply", "details": details}
    wire = json.dumps(public).encode()
    original = ErrorObject.from_dict(public)
    envelope = DomainResult.failure(original, idempotency_key="same-key")

    for status, expected_status, classification in (
            (valid_status, valid_status, None), (503, 503, "unknown"), (0, None, "unknown")):
        def transport(method, path, headers, raw):
            assert (method, path) == ("POST", "/v1/projects/p/timelines/t/commit")
            assert headers["Idempotency-Key"] == "same-key"
            assert json.loads(raw) == body
            return status, {}, wire

        facade = WorkspaceClient.__new__(WorkspaceClient)
        facade._generated = GeneratedWorkspaceClient("http://127.0.0.1:1", transport=transport)
        result = _RemoteFamily(facade)._typed(
            "commit_timeline", "p", "t", body, key="same-key", idempotency_key="same-key")
        assert not result.ok
        assert result.error._http_status == expected_status
        assert result.error.as_dict() == public
        assert set(result.error.as_dict()) == {"code", "message", "details"}
        assert result.error.to_json() == original.to_json()
        assert result.error == original and repr(result.error) == repr(original)
        assert result.as_dict() == envelope.as_dict()
        assert result.to_json() == envelope.to_json()
        with pytest.raises(WorkspaceClientError) as caught:
            _response(result)
        assert caught.value.status == expected_status
        assert caught.value.details == details
        assert _uncertain_wire_failure(caught.value, body) == classification

        restored = DomainResult.from_dict(result.as_dict())
        assert restored.error._http_status is None
        with pytest.raises(WorkspaceClientError) as absent:
            _response(restored)
        assert absent.value.status is None
        assert absent.value.details == details
        assert _uncertain_wire_failure(absent.value, body) == "unknown"

def test_same_head_reserved_identity_refusal_is_typed_on_wire(real_runtime, tmp_path, monkeypatch):
    import copy

    from astrid.sdk.timeline.sync import CommitRefused
    from tests.sdk.timeline_moved_fixture import moved_case

    _, client, project, path, owner = moved_case(real_runtime, tmp_path)
    owner.commit(lambda working: working.clip("a").remove(),
                 label="Retire clip", idempotency_key="retire-clip")
    base = copy.deepcopy(owner.head)
    send = client.timelines.commit
    replies, evaluations = [], []

    def observe(*args, **kwargs):
        result = send(*args, **kwargs)
        replies.append(result)
        return result

    monkeypatch.setattr(client.timelines, "commit", observe)

    def readd(working):
        evaluations.append(1)
        working.add_text("Retired id", at=0, hold=1, track="titles", id="a")

    with pytest.raises(CommitRefused) as caught:
        owner.commit(readd, label="Reallocate retired clip", idempotency_key="reallocate-clip")

    assert evaluations == [1] and len(replies) == 1
    reply = replies[0]
    assert not reply.ok and reply.error._http_status == 409
    raw = reply.error.as_dict()
    details = raw["details"]
    assert details["status"] == details["outcome"] == "refused"
    assert details["reason"] == "identity_collision"
    assert details["base"] == details["current"] == base
    assert raw["message"] == "created identity was already reserved"
    assert details["conflicts"][0]["ref"] == "parent/clip:a"
    assert caught.value.failure == raw
    assert "ids of removed clips stay reserved" in str(caught.value)
    state = json.loads(path.read_bytes())
    assert state["flight"] is None and not state["pending"]
    assert not state.get("pending_changes") and state["base"] == base
    assert owner.head == base

@pytest.mark.parametrize("current_known", [True, False], ids=["same-head", "missing-head"])
def test_untyped_reserved_identity_collision_keeps_exact_function_flight(connected, current_known):
    import copy

    from tests.sdk.test_timeline_open_commit_v2 import opened

    tl = opened(connected)
    _, generated, path = connected
    evaluations = []
    base = copy.deepcopy(generated.head)
    details = {"status": "conflict", "reason": "identity_collision",
               "code": "identity_collision", "base": base,
               "current": copy.deepcopy(base) if current_known else None,
               "conflicts": [{"kind": "identity_collision", "ref": "parent/clip:a", "path": []}]}
    generated.refusal = ApiError(409, "conflict", "created identity was already reserved", details=details)

    def edit(working):
        evaluations.append(1)
        working.move("parent/clip:a", 5)

    with pytest.raises(CommitOutcomeUnknown) as caught:
        tl.commit(edit, idempotency_key="reserved-id-unknown")
    state = json.loads(path.read_bytes())
    original = generated.calls[-1]
    assert caught.value.failure["details"] == details
    assert state["flight"]["key"] == original[1] == "reserved-id-unknown"
    assert state["flight"]["body"].encode() == original[0]
    assert state["pending"] == json.loads(original[0])["commands"]
    assert not state.get("pending_changes") and evaluations == [1]

    generated.refusal = None
    opened(connected).commit(edit, idempotency_key="reserved-id-unknown")
    assert generated.calls[-1] == original
    assert evaluations == [1]
    assert json.loads(path.read_bytes())["flight"] is None
