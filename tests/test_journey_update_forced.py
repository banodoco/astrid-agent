import pytest

from scripts import journey_update_forced as forced


@pytest.mark.parametrize('fail', [False, True])
def test_fault_is_armed_for_hosted_click_and_always_unwinds(tmp_path, monkeypatch, fail):
    events = []
    class Fault:
        def __enter__(self): events.append('armed')
        def __exit__(self, *_): events.append('cleaned')
    def prepare(root, unit_config, fault_dir, *, served_release):
        assert served_release == 31
        events.append('prepared')
        return Fault()
    def window(status=None, final=False):
        events.append('window-final' if final else 'window')
    monkeypatch.setattr(forced, 'capture', lambda root, fault_dir, destination: events.append(destination.name))
    def update(**kwargs):
        assert events[-1] == 'armed'
        assert kwargs['expected_outcome'] == 'rolled_back'
        kwargs['tick']({'state': 'active'})
        if fail:
            raise RuntimeError('hosted failure')
        return {'outcome': 'rolled_back'}
    kwargs = dict(root=tmp_path / 'root', unit_config=tmp_path / 'user', fault_dir=tmp_path / 'fault',
                  evidence=tmp_path / 'evidence', window=window, python='python', app=tmp_path,
                  served_release=31, manifest=b'{}', door_base='http://127.0.0.1', dist=tmp_path,
                  after_rollback=lambda _: events.append('restoration-and-edit'),
                  prepare=prepare, hosted_update=update)
    if fail:
        with pytest.raises(RuntimeError, match='hosted failure'):
            forced.run(**kwargs)
    else:
        assert forced.run(**kwargs) == {'outcome': 'rolled_back'}
    expected = ['prepared', 'armed', 'window', 'worker-0000']
    if not fail:
        expected += ['window-final', 'worker-terminal', 'restoration-and-edit']
    assert events == expected + ['window-final', 'worker-final', 'cleaned']
    assert (tmp_path / 'evidence/journal-phases/watch-status.json').exists()


def test_wait_for_outcome_uses_linked_log_and_waits_for_summary(tmp_path, monkeypatch):
    import json
    root = tmp_path / 'root'
    root.mkdir()
    log = root / 'worker.log'
    log.write_text('verification in progress')
    (root / 'install.json').write_text(json.dumps({'update_job': {'log_path': str(log)}}))
    (root / 'update-transaction.json').write_text(json.dumps({'log_path': str(log)}))
    calls = []
    def sleep(_):
        calls.append(True)
        log.write_text('Astrid went back to Release 31.')
    monkeypatch.setattr(forced.time, 'sleep', sleep)
    forced.wait_for_installer_outcome(root, served_release=31)
    assert len(calls) == 1
