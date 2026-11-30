"""Declared provider pairs are admission rules, rather than discovery-only text."""
from dataclasses import replace
from itertools import product

import pytest

from astrid.packs.h3_av.shared.contributions import ProviderContribution, thaw, validate_pair_provenance
from tests.packs.h3_av.test_provider_contributions import admit, fixture


def _pair(features=('kind=prompt', 'fixture.other'), pair_kind='model_failure'):
    return {'pair_kind': pair_kind, 'features': list(features), 'reason': 'fixture combinations are incompatible',
            'fix': 'Remove the optional fixture.', 'source_kind': 'astrid_rule', 'source_ref': 'CC-13a pair fixture',
            'evidence': {'run_reference': 'fixture-observation', 'date': '2026-11-29'}}


def _providers(pair):
    first = fixture()
    fields = thaw(first.fields)
    fields['capabilities']['fixture.tint']['conflicts'] = [pair]
    first = replace(first, fields=fields)
    other = ProviderContribution('fixture.other', 1, first.provenance,
        {**thaw(first.fields), 'capabilities': {}})
    return first, other


@pytest.mark.parametrize('pair_kind', ['model_failure', 'arrangement_limit', 'capability_limit', 'request_validation'])
@pytest.mark.parametrize('reverse_features,reverse_providers', list(product((False, True), repeat=2)))
def test_all_provider_pair_forms_refuse_in_both_feature_and_provider_orders(pair_kind, reverse_features, reverse_providers):
    features = ['kind=prompt', 'fixture.other']
    if reverse_features:
        features.reverse()
    first, other = _providers(_pair(features, pair_kind))
    providers = [other, first] if reverse_providers else [first, other]
    with pytest.raises(ValueError) as error:
        admit(providers, used_kinds=['prompt', 'fixture.tint'], selected=[other.id])
    assert str(error.value) == ('fixture.other and kind=prompt: fixture combinations are incompatible; Remove the optional fixture.')


def test_exact_original_review_control_refuses_with_both_kind_labels():
    first, _ = _providers(_pair(['kind=prompt', 'kind=fixture.tint']))
    with pytest.raises(ValueError) as error:
        admit([first], used_kinds=['prompt', 'fixture.tint'])
    assert str(error.value) == ('kind=fixture.tint and kind=prompt: fixture combinations are incompatible; Remove the optional fixture.')


@pytest.mark.parametrize('missing', ['prompt', 'other', 'selected-row'])
def test_a_missing_feature_or_unused_row_does_not_refuse(missing):
    first, other = _providers(_pair())
    used = ['fixture.tint'] if missing == 'prompt' else ['prompt', 'fixture.tint']
    selected = [] if missing == 'other' else [other.id]
    if missing == 'selected-row':
        used = ['prompt']
        selected.append(first.id)
    assert admit([first, other], used_kinds=used, selected=selected)


def test_explicit_job_feature_is_matched_literally_without_prefix_or_expression_matching():
    first, _ = _providers(_pair(['settings.model=fixture', 'fixture.tint']))
    assert admit([first], used_kinds=['fixture.tint'], job_facts={'features': ['settings.model=fixture-other']})
    with pytest.raises(ValueError) as error:
        admit([first], used_kinds=['fixture.tint'], job_facts={'features': ['settings.model=fixture']})
    assert str(error.value) == ('fixture.tint and settings.model=fixture: fixture combinations are incompatible; Remove the optional fixture.')


def test_multiple_selected_pairs_have_deterministic_priority():
    first, other = _providers(_pair())
    fields = thaw(first.fields)
    pairs = [_pair(), _pair(['fixture.other', 'fixture.tint'])]
    errors = []
    for order in (pairs, list(reversed(pairs))):
        fields['capabilities']['fixture.tint']['conflicts'] = order
        with pytest.raises(ValueError) as error:
            admit([replace(first, fields=fields), other], used_kinds=['prompt', 'fixture.tint'], selected=[other.id])
        errors.append(str(error.value))
    assert errors == ['fixture.other and fixture.tint: fixture combinations are incompatible; Remove the optional fixture.'] * 2


@pytest.mark.parametrize('features', [None, 'kind=prompt', [], ['kind=prompt'], ['one', 'two', 'three'],
    ['kind=prompt', 'kind=prompt'], [None, 'kind=prompt'], [1, 'kind=prompt'], [{}, 'kind=prompt'],
    [['nested'], 'kind=prompt'], {'all': ['kind=prompt', 'fixture.tint']}, ['', 'kind=prompt'],
    [' ', 'kind=prompt'], [' kind=prompt', 'fixture.tint'], ['kind=prompt\n', 'fixture.tint'],
    ['kind=prompt', '\x00bad'], ['kind=prompt', '\x7fbad']])
def test_malformed_features_fail_closed_in_schema_and_independent_semantic_check(features):
    pair = _pair()
    pair['features'] = features
    with pytest.raises(ValueError, match='features'):
        validate_pair_provenance({'fixture.tint': {'conflicts': [pair]}})
    first, _ = _providers(pair)
    with pytest.raises(ValueError, match='features'):
        admit([first], used_kinds=['fixture.tint'])


@pytest.mark.parametrize('evidence', [None, {}, {'run_reference': 'fixture'},
    {'date': '2026-11-29'}, {'run_reference': ' ', 'date': '2026-11-29'},
    {'run_reference': 'fixture', 'date': 'yesterday'}])
@pytest.mark.parametrize('selected', [False, True])
def test_invalid_observation_provenance_never_becomes_an_admitted_rule(evidence, selected):
    pair = _pair()
    pair['evidence'] = evidence
    first, _ = _providers(pair)
    with pytest.raises(ValueError):
        admit([first], used_kinds=['fixture.tint'] if selected else ['prompt'])


@pytest.mark.parametrize('pair_kind', ['model_failure', 'arrangement_limit', 'capability_limit', 'request_validation'])
@pytest.mark.parametrize('reverse', [False, True])
def test_duplicate_feature_pair_diagnostics_have_a_complete_stable_order(pair_kind, reverse):
    first, _ = _providers(_pair(['kind=prompt', 'kind=fixture.tint'], pair_kind))
    fields = thaw(first.fields)
    pairs = [{**_pair(['kind=prompt', 'kind=fixture.tint'], pair_kind), 'reason': 'reason A', 'fix': 'fix A'},
             {**_pair(['kind=fixture.tint', 'kind=prompt'], pair_kind), 'reason': 'reason B', 'fix': 'fix B'}]
    fields['capabilities']['fixture.tint']['conflicts'] = list(reversed(pairs)) if reverse else pairs
    with pytest.raises(ValueError) as error:
        admit([replace(first, fields=fields)], used_kinds=['prompt', 'fixture.tint'])
    assert str(error.value) == 'kind=fixture.tint and kind=prompt: reason A; fix A'
