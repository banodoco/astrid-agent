import json

from scripts.journey_update_window import CandidateWindow


def test_candidate_save_is_only_accepted_while_same_transaction_is_switched(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    operation = 'a' * 32
    (root / 'install.json').write_text(json.dumps({'update_job': {'operation_id': operation}}))
    journal = {'step': 'switched', 'operation_id': 'b' * 32, 'candidate': {'root': '/versions/new'},
               'update_job': {'operation_id': operation}}
    path = root / 'update-transaction.json'
    path.write_text(json.dumps(journal))
    candidate = {'release': 22, 'agent': 'agent', 'runtime': 'runtime'}
    observed = {'version_id': 'new', 'tuple': candidate, 'health': {'status': 'ok'}}
    calls = []
    def save():
        calls.append(True)
        path.write_text(json.dumps({**journal, 'step': 'recovering'}))
        return {'revision': 'r2'}
    window = CandidateWindow(root, tmp_path / 'evidence', candidate=candidate,
                             observe=lambda: observed, save_and_project=save)
    window()
    window()
    assert calls == [True]
    assert window.result['status'] == 'failed' and 'missed' in window.result['error']
    assert json.loads((tmp_path / 'evidence/candidate-window.json').read_text())['saved']['revision'] == 'r2'


def test_missing_window_is_recorded_on_terminal(tmp_path):
    window = CandidateWindow(tmp_path, tmp_path / 'evidence', candidate={},
                             observe=lambda: None, save_and_project=lambda: None)
    window()
    assert window.result is None
    window(final=True)
    assert window.result['status'] == 'failed'
    assert 'not observed' in window.result['error']


def test_candidate_readiness_is_retried_and_success_is_timed(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    op = 'a' * 32
    (root / 'install.json').write_text(json.dumps({'update_job': {'operation_id': op}}))
    (root / 'update-transaction.json').write_text(json.dumps({'step': 'switched', 'operation_id': 'b' * 32,
        'candidate': {'root': '/versions/new'}, 'update_job': {'operation_id': op}}))
    candidate = {'release': 22, 'agent': 'a', 'runtime': 'r'}
    observations = iter([{'version_id': 'new', 'tuple': candidate, 'health': {'status': 'starting'}},
                         {'version_id': 'new', 'tuple': candidate, 'health': {'status': 'ok'}}])
    ticks = iter([100, 200])
    window = CandidateWindow(root, tmp_path / 'evidence', candidate=candidate, observe=lambda: next(observations),
                             save_and_project=lambda: {'revision': 'r2'}, clock=lambda: next(ticks))
    window()
    assert window.result is None
    window()
    assert window.result['status'] == 'pass'
    assert (window.result['started_ns'], window.result['finished_ns']) == (100, 200)
