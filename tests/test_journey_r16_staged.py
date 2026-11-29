import json

import pytest

from scripts.journey_r16_receipts import STAGES
from scripts.journey_r16_staged import execute
from tests.test_journey_r16_complete_receipt import complete_receipt


def setup():
    receipt = complete_receipt()
    collectors = {row['stage']: (lambda _, row=row: {k: v for k, v in row.items() if k != 'stage'})
                  for row in receipt['stages']}
    validators = {name: lambda _: [] for name in STAGES}
    return receipt, collectors, validators


def run(tmp_path, receipt, collectors, validators, cleanup=lambda: None):
    return execute(candidate=receipt['candidate'], expected=receipt['expected'], collectors=collectors,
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
