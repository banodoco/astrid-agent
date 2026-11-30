import json

import pytest

from scripts.journey_update_receipts import STAGES
from scripts.journey_update_staged import execute
from tests.test_journey_update_complete_receipt import complete_receipt


def setup():
    receipt = complete_receipt()
    collectors = {row['stage']: (lambda _, row=row: {k: v for k, v in row.items() if k != 'stage'})
                  for row in receipt['stages']}
    validators = {name: lambda _: [] for name in STAGES}
    return receipt, collectors, validators


def run(tmp_path, receipt, collectors, validators, cleanup=lambda: None):
    return execute(candidate=receipt['candidate'], served=receipt['served'], expected=receipt['expected'], collectors=collectors,
                   validators=validators, evidence=tmp_path, cleanup=cleanup)


def test_complete_receipt_is_the_only_pass(tmp_path):
    receipt, collectors, validators = setup()
    report = run(tmp_path, receipt, collectors, validators)
    assert report['status'] == 'pass'
    assert all(value == 'pass' for value in report['stages'].values())
    assert json.loads((tmp_path / 'partial-receipt.json').read_text()) == receipt


@pytest.mark.parametrize('stage', STAGES)
def test_rejected_stage_is_saved_and_subsequent_stages_are_not_run(tmp_path, stage):
    receipt, collectors, validators = setup()
    validators[stage] = lambda _: ['bad observation']
    calls = []
    report = run(tmp_path, receipt, collectors, validators, lambda: calls.append('cleanup'))
    index = STAGES.index(stage)
    assert report['status'] == 'failed' and stage in report['failure']
    assert report['stages'][stage] == 'failed'
    assert all(report['stages'][name] == 'not-run' for name in STAGES[index + 1:])
    assert (tmp_path / f'{stage}.json').exists()
    assert len(json.loads((tmp_path / 'partial-receipt.json').read_text())['stages']) == index + 1
    assert calls == ['cleanup']


def test_missing_validator_stops_before_collector(tmp_path):
    receipt, collectors, validators = setup()
    del validators['fixture']
    collectors['fixture'] = lambda _: pytest.fail('must not run')
    report = run(tmp_path, receipt, collectors, validators)
    assert report['stages']['fixture'] == 'not-run'
    assert 'fixture' in report['failure'] and report['status'] == 'failed'


def test_collector_and_cleanup_errors_are_recorded(tmp_path):
    receipt, collectors, validators = setup()
    def fail(_):
        raise RuntimeError('collector broke')
    def cleanup():
        raise RuntimeError('cleanup broke')
    collectors['fixture'] = fail
    report = run(tmp_path, receipt, collectors, validators, cleanup)
    assert 'fixture: RuntimeError: collector broke' in report['failure']
    assert 'cleanup failed' in report['failure'] and 'cleanup broke' in report['cleanup']
    assert json.loads((tmp_path / 'report.json').read_text()) == report


def test_complete_checker_rejects_forged_stage_passes(tmp_path):
    receipt, collectors, validators = setup()
    collectors['fixture'] = lambda _: {}
    report = run(tmp_path, receipt, collectors, validators)
    assert report['status'] == 'failed'
    assert report['failure'].startswith('complete receipt:')


def test_independent_stage_runs_after_projection_failure_and_dependents_skip(tmp_path):
    receipt, collectors, validators = setup()
    validators['before_projection'] = lambda _: ['bundle-dropped-on-save']
    dependencies = {name: STAGES[:i] for i, name in enumerate(STAGES)}
    dependencies['failure'] = ('admission', 'fixture')
    dependencies['rollback'] = ('failure',)
    calls = []
    for name in ('failure', 'rollback'):
        original = collectors[name]
        collectors[name] = lambda receipt, name=name, original=original: (calls.append(name), original(receipt))[1]
    report = execute(candidate=receipt['candidate'], served=receipt['served'], expected=receipt['expected'], collectors=collectors,
                     validators=validators, dependencies=dependencies, evidence=tmp_path, cleanup=lambda: None)
    assert calls == ['failure', 'rollback']
    assert report['stages']['before_projection'] == 'failed'
    assert report['stages']['update'] == 'skipped-dependent'
    assert report['stages']['failure'] == report['stages']['rollback'] == 'pass'
    assert report['status'] == 'failed' and 'bundle-dropped-on-save' in report['failure']
    assert (tmp_path / 'failure.json').exists() and (tmp_path / 'rollback.json').exists()


def test_independent_failures_are_all_recorded(tmp_path):
    receipt, collectors, validators = setup()
    dependencies = {name: STAGES[:i] for i, name in enumerate(STAGES)}
    dependencies['failure'] = ('admission', 'fixture')
    validators['before_projection'] = lambda _: ['missing bundle']
    validators['failure'] = lambda _: ['missing witness']
    report = execute(candidate=receipt['candidate'], served=receipt['served'], expected=receipt['expected'], collectors=collectors,
                     validators=validators, dependencies=dependencies, evidence=tmp_path, cleanup=lambda: None)
    assert 'missing bundle' in report['failures']['before_projection']
    assert 'missing witness' in report['failures']['failure']
    assert (tmp_path / 'failure.json').exists()
