"""Inverse effect inputs retain the exact preceding physical closure image."""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace

import pytest

from astrid.sdk.timeline._command_state import ABSENT, CommandError
from astrid.sdk.timeline._commit_patch import CommitPatch
from astrid.sdk.timeline._recording import Recording
from astrid.sdk.timeline.commit import bundle_from_document
from tests.editing_conformance.test_pristine_initialize import empty_document


def test_inverse_stage_input_keeps_original_canonical_revision():
    document = empty_document()
    bundle = bundle_from_document(document)
    historical = copy.deepcopy(document)
    historical['parent_revision']['revision_id'] = 'earlier-equal-image'
    call = {'schema_version': 1, 'op': 'timeline.inverse', 'version': '1',
            'select': None, 'args': {'publications': ['accepted-undo']}}
    request = {'api_version': 1, 'project_id': document['project_id'], 'timeline_id': 'film',
               'base_revision_id': document['parent_revision']['revision_id'],
               'base_publication_id': 'accepted-undo', 'commands': [call], 'label': 'Redo'}
    metadata = CommitPatch(request, [call], bundle)
    ctx = Recording(bundle, call, 0)
    metadata.before(ctx)
    ctx.inverse_sources = [bundle_from_document(historical)]
    ctx.inverse_stages = [(copy.deepcopy(bundle), copy.deepcopy(bundle)),
                          (copy.deepcopy(bundle), copy.deepcopy(bundle))]
    metadata.after(ctx)
    first, second = metadata.inverse_stages[0]
    assert first[0].images['parent'] == document['parent_revision']
    assert first[1].images['parent'] == historical['parent_revision']
    assert second[0] is first[1]
    assert second[0].images == first[1].images


def _prepared_inverse_stage(executed, captured):
    bundle = bundle_from_document(empty_document())
    call = {'schema_version': 1, 'op': 'timeline.inverse', 'version': '1',
            'select': None, 'args': {'publications': ['accepted-undo']}}
    patch = CommitPatch({'label': 'Redo'}, [call], bundle)
    ctx = Recording(copy.deepcopy(bundle), call, 0)
    patch.before(ctx)

    ctx.state.bundle['parent'].update(executed)
    stage = {'key': 'inverse.stage', 'boundary': {}}
    ctx.record['bindings'].append(stage)
    ctx.inverse_sources = []
    ctx.inverse_stages = [(bundle, ctx.state.bundle)]
    ctx.inverse_effects = [captured]
    patch.after(ctx)
    return patch, SimpleNamespace(records=[ctx.record]), stage


@pytest.mark.parametrize(('executed', 'sealed', 'accepted'), [
    pytest.param({'from': [0, 2]}, {'from': [0.0, 2]}, True, id='equal-int-float'),
    pytest.param({'from': [1]}, {'from': [1.5]}, False, id='unequal-numbers'),
    pytest.param({'from': [True]}, {'from': [1]}, False, id='bool-number'),
    pytest.param({'from': [0, 2]}, {'from': [2, 0.0]}, False, id='position-difference'),
    pytest.param({'from': [0]}, {'to': [0.0]}, False, id='key-difference'),
    pytest.param({'from': [[0, 'clip-a']]}, {'from': [[0.0, 'clip-b']]}, False, id='nested-mismatch'),
])
def test_finish_compares_nested_inverse_effects(executed, sealed, accepted):
    captured = [{'op': 'set', 'ref': 'parent', 'path': ['control'],
                 'before': ABSENT.copy(), 'value': sealed}]
    sealed_bytes = json.dumps(captured).encode()
    patch, plan, stage = _prepared_inverse_stage({'control': executed}, captured)

    if not accepted:
        with pytest.raises(CommandError, match='nested inverse effects differ from execution') as error:
            patch.finish(plan)
        assert error.value.kind == 'capture_mismatch'
        return

    assert patch.finish(plan) is plan
    assert stage['boundary']['effect_range'] == [0, 1]
    assert json.dumps(plan.steps[0]['patch']).encode() == sealed_bytes
    assert json.dumps(captured).encode() == sealed_bytes


@pytest.mark.parametrize(('sealed', 'accepted'), [
    pytest.param(2, True, id='exact-permutation'),
    pytest.param(3, False, id='changed-value-refuses'),
])
def test_finish_compares_permuted_inverse_effects(sealed, accepted):
    captured = [
        {'op': 'set', 'ref': 'parent', 'path': ['control-b'], 'before': ABSENT.copy(), 'value': sealed},
        {'op': 'set', 'ref': 'parent', 'path': ['control-a'], 'before': ABSENT.copy(), 'value': 1},
    ]
    sealed_bytes = json.dumps(captured).encode()
    patch, plan, stage = _prepared_inverse_stage({'control-a': 1, 'control-b': 2}, captured)

    if not accepted:
        with pytest.raises(CommandError, match='nested inverse effects differ from execution') as error:
            patch.finish(plan)
        assert error.value.kind == 'capture_mismatch'
        return

    assert patch.finish(plan) is plan
    assert stage['boundary']['effect_range'] == [0, 2]
    assert json.dumps(plan.steps[0]['patch']).encode() == sealed_bytes
    assert json.dumps(captured).encode() == sealed_bytes
