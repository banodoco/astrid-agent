from argparse import Namespace
from types import SimpleNamespace
import time
import pytest
from astrid.sdk.contracts import DomainResult
from astrid.core.cli.domain_tasks import _cmd_show
from astrid.sdk.autobootstrap import _lifecycle_result, AutoBootstrapError

HINT = 'Runtime-owned stuck task hint: python -m astrid_runtime tasks clear --confirm-stopped task-1'


@pytest.mark.parametrize('stuck', [None, {'hint': HINT}])
def test_tasks_show_prints_runtime_hint_on_its_own_line(stuck, capsys):
    task = {'task_id': 'task-1', 'state': 'cancel_requested'}
    if stuck:
        task['stuck'] = stuck
    result = DomainResult.success(task)
    args = Namespace(task_id='task-1', project=None, json=False,
                     client=SimpleNamespace(tasks=SimpleNamespace(show=lambda _: result, list=lambda **kw: None)))
    assert _cmd_show(args) == 0
    lines = capsys.readouterr().out.splitlines()
    assert (HINT in lines) == bool(stuck)


@pytest.mark.parametrize('stuck', [None, {'task-1': {'hint': HINT}}])
def test_identity_refusal_uses_runtime_hint_when_restart_is_blocked(stuck, monkeypatch):
    monkeypatch.setattr('astrid.sdk.autobootstrap.sys.prefix', '/usr')
    details = {'code': 'identity_mismatch'}
    if stuck:
        details['stuck_tasks'] = stuck
    value = {'ok': False, 'error': {'message': 'An older Astrid is still running. Restart it.', 'details': details}}
    with pytest.raises(AutoBootstrapError) as caught:
        _lifecycle_result(value, action='connect', started=time.monotonic(), allowed_statuses=frozenset())
    error = caught.value
    if stuck:
        assert str(error) == 'An older Astrid is still running.\n' + HINT
        assert error.next_action == HINT
    else:
        assert HINT not in str(error)
        assert error.next_action == 'astrid-runtime restart'


def test_unlaunched_installed_sdk_identity_refusal_points_to_sdk_runner(monkeypatch):
    monkeypatch.delenv('ASTRID_INSTALL_RELEASE', raising=False)
    monkeypatch.delenv('ASTRID_INSTALL_MANAGED_BY', raising=False)
    monkeypatch.setattr('astrid.sdk.autobootstrap.sys.prefix', '/opt/astrid/versions/v13/py')
    value = {'ok': False, 'error': {'message': 'identity mismatch',
                                    'details': {'code': 'identity_mismatch'}}}
    with pytest.raises(AutoBootstrapError, match='started outside the Astrid launcher') as caught:
        _lifecycle_result(value, action='connect', started=time.monotonic(), allowed_statuses=frozenset())
    assert caught.value.next_action == 'run-astrid python'
