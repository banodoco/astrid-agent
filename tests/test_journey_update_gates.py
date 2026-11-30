import copy

import pytest

from scripts import journey_update_gates as gates
from tests.test_journey_update_complete_receipt import complete_receipt


@pytest.mark.parametrize('stage', ['admission', 'fixture'])
def test_valid_stage(stage):
    receipt = complete_receipt()
    index = next(i for i, row in enumerate(receipt['stages']) if row['stage'] == stage)
    receipt['stages'] = receipt['stages'][:index + 1]
    assert getattr(gates, stage)(receipt) == []


@pytest.mark.parametrize('stage,key,value', [
    ('admission', 'served_app_sha', '0' * 40),
    ('admission', 'installed', {}),
    ('admission', 'manifest', '{}'),
    ('fixture', 'media', ['video']),
    ('fixture', 'media', ['video', 'video', 'audio', 'image']),
    ('fixture', 'revision', ''),
    ('fixture', 'digest', None),
])
def test_invalid_stage_fails_before_next(stage, key, value):
    receipt = complete_receipt()
    row = copy.deepcopy(next(row for row in receipt['stages'] if row['stage'] == stage))
    row[key] = value
    receipt['stages'] = [row]
    assert getattr(gates, stage)(receipt)


@pytest.mark.parametrize('stage', ['admission', 'fixture'])
def test_missing_evidence_is_rejected(stage):
    assert getattr(gates, stage)({'stages': [{'stage': stage}]})
    assert getattr(gates, stage)({'stages': []})
