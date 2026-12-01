import copy

import pytest

from scripts.journey_update_driver import JourneyError, run
from scripts.journey_update_receipts import STAGES
from tests.test_journey_update_complete_receipt import complete_receipt


class Fake:
    def __init__(self, data, calls, *, fail=None, invalid=None):
        self.data, self.calls, self.fail, self.invalid = data, calls, fail, invalid

    def __getattr__(self, name):
        def invoke(context):
            assert [stage['stage'] for stage in context['stages']] == list(STAGES[:STAGES.index(name)])
            self.calls.append(name)
            if name == self.fail:
                raise RuntimeError('injected failure')
            if name == self.invalid:
                return None
            item = copy.deepcopy(self.data['stages'][STAGES.index(name)])
            del item['stage']
            return item
        return invoke


def invoke(*, fail=None, invalid=None, corrupt=None):
    data, calls = complete_receipt(), []
    if corrupt:
        data['stages'][STAGES.index(corrupt)] = {'stage': corrupt}
    fake = Fake(data, calls, fail=fail, invalid=invalid)
    def run_it():
        return run(candidate=data['candidate'], served=data['served'], expected=data['expected'], installer=fake,
                   hosted=fake, runtime=fake, projection=fake)
    return data, calls, run_it


def test_happy_path_calls_each_stage_and_checks_receipt():
    data, calls, run_it = invoke()
    assert run_it() == data
    assert calls == list(STAGES)


@pytest.mark.parametrize('stage', STAGES)
def test_each_stage_exception_stops_journey(stage):
    _, calls, run_it = invoke(fail=stage)
    with pytest.raises(JourneyError, match=stage):
        run_it()
    assert calls == list(STAGES[:STAGES.index(stage) + 1])


@pytest.mark.parametrize('stage', STAGES)
def test_each_stage_invalid_result_stops_journey(stage):
    _, calls, run_it = invoke(invalid=stage)
    with pytest.raises(JourneyError, match=stage):
        run_it()
    assert calls == list(STAGES[:STAGES.index(stage) + 1])


@pytest.mark.parametrize('stage', STAGES)
def test_each_partial_receipt_is_rejected(stage):
    _, calls, run_it = invoke(corrupt=stage)
    with pytest.raises(JourneyError, match='receipt rejected'):
        run_it()
    assert calls == list(STAGES)
