import json
import subprocess

from scripts.journey_update_fault_evidence import JournalWatch, capture, proof_errors


def test_preserves_worker_records_and_actual_installer_last_run(tmp_path):
    root, fault, logs = (tmp_path / name for name in ('root', 'fault', 'logs'))
    for path in (root, fault, logs):
        path.mkdir()
    operation = 'a' * 32
    (root / 'install.json').write_text(json.dumps({'update_job': {'operation_id': operation, 'log_path': str(logs / 'worker')}}))
    (root / 'update-transaction.json').write_text(json.dumps({'step': 'rolled_back', 'log_path': str(logs / 'install.log')}))
    (logs / 'worker').write_bytes(b'worker\n')
    (logs / 'install.log').write_bytes(b'traceback\n')
    (fault / 'reject.log').write_bytes(b'errno=ECONNREFUSED\n')
    maps = tmp_path / 'proc' / '123' / 'maps'
    maps.parent.mkdir(parents=True)
    maps.write_bytes(b'worker-fault-connect.so\n')
    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, b'DropInPaths=/x\nMainPID=123\n' if argv[0] == 'systemctl' else b'journal\n', b'')
    out = tmp_path / 'out'
    assert capture(root, fault, out, run=run, proc=tmp_path / 'proc') == {}
    assert (out / 'installer.log').read_bytes() == b'traceback\n'
    assert (out / 'worker.maps').read_bytes() == maps.read_bytes()
    assert (out / 'journalctl.stdout').read_bytes() == b'journal\n'


def test_missing_records_are_reported_and_available_raw_bytes_survive(tmp_path):
    root = tmp_path / 'root'
    root.mkdir()
    (root / 'install.json').write_bytes(b'{broken')
    fault = tmp_path / 'fault'
    fault.mkdir()
    (fault / 'reject.log').write_bytes(b'partial witness')
    out = tmp_path / 'out'
    errors = capture(root, fault, out)
    assert 'install.json:parse' in errors and 'update-transaction.json' in errors
    assert (out / 'install.json').read_bytes() == b'{broken'
    assert (out / 'reject.log').read_bytes() == b'partial witness'
    assert json.loads((out / 'capture-errors.json').read_text()) == errors


def test_journal_watch_keeps_observed_raw_phases_and_timestamps(tmp_path):
    import time
    root = tmp_path / 'root'
    root.mkdir()
    out = tmp_path / 'journal'
    def wait_for(path):
        deadline = time.monotonic() + 2
        while not path.exists() and time.monotonic() < deadline:
            time.sleep(0.005)
        assert path.exists()
    with JournalWatch(root, out, interval=0.005):
        (root / 'update-transaction.json').write_bytes(b'{"step":"switched"}')
        wait_for(out / '00000.time.json')
        pending = root / 'pending.json'
        pending.write_bytes(b'{"step":"rollback_selected"}')
        pending.replace(root / 'update-transaction.json')
        wait_for(out / '00001.time.json')
    assert (out / '00000.json').read_bytes() == b'{"step":"switched"}'
    assert (out / '00001.json').read_bytes() == b'{"step":"rollback_selected"}'
    assert json.loads((out / 'watch-status.json').read_text()) == {'error': None}


def test_fault_proof_requires_linked_worker_phases_traceback_and_native_refusal():
    import copy
    op, tx = 'a' * 32, 'b' * 32
    journal = {'format': 'astrid-install-update/v1', 'operation_id': tx, 'step': 'rolled_back',
               'update_job': {'operation_id': op}, 'log_path': '/program/logs/update.log', 'candidate': {'root': '/program/versions/new'}}
    data = {'job': {'operation_id': op, 'transaction_id': tx, 'state': 'rolled_back', 'format': 'astrid-update-job/v1', 'old_identity': {'release': 31}, 'target_release': 32, 'log_path': '/program/logs/update.log'},
            'journal': journal, 'phases': [{**journal, 'step': step} for step in ('switched', 'rollback_selected', 'rolled_back')],
            'witness': f'reject epoch=1 boot=1 pid=42 operation={op} step=switched current=new port=17340 errno=ECONNREFUSED\n',
            'installer_log': 'Traceback (most recent call last)\nverify\nVerificationError: expected endpoint: http://127.0.0.1:17340; discovery runtime_instance_id: candidate\nAstrid did NOT update: the new version didn\'t start.\nAstrid went back to Release 31.',
            'port': 17340, 'candidate_instance': 'candidate', 'candidate_release': 32, 'served_release': 31}
    assert proof_errors(**data) == []
    for field, replacement in [('phases', [data['phases'][0], data['phases'][2]]),
                               ('witness', data['witness'].replace(op, 'c' * 32)),
                               ('installer_log', data['installer_log'].replace('VerificationError', 'OtherError')),
                               ('job', {**data['job'], 'target_release': 33}),
                               ('installer_log', data['installer_log'].replace('Release 31', 'Release 30'))]:
        bad = copy.deepcopy(data)
        bad[field] = replacement
        assert proof_errors(**bad), field
