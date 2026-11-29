"""Independent provider manifests enter the same admission authority as natives."""
from pathlib import Path

import pytest
import yaml

from astrid.core.extensions.model import parse_contribution, parse_point
from astrid.packs.h3_av.shared.contributions import (
    ProviderContribution, assemble_snapshot, thaw,
)

ROOT = Path(__file__).resolve().parents[3]
POINT = ROOT / 'astrid/packs/h3_av/extensions/points/provider.yaml'
FIXTURE = ROOT / 'tests/fixtures/h3_provider/conditioning.yaml'


def fixture(**changes):
    raw = yaml.safe_load(FIXTURE.read_text())
    for key in ('api', 'summary', 'example', 'version', 'effects'):
        raw.pop(key)
    raw.update(changes)
    if 'loop' in raw['sockets']:
        raw['loop'] = {'length': 1, 'time_map': [0], 'arrangement': 'one branch'}
    if 'media' in raw['sockets']:
        raw['media'] = {'wire_type': 'IMAGE', 'at': 'init', 'time_map': 'preserves', 'exactness': 'soft'}
    return ProviderContribution('fixture.tint', 1,
        {'pack': 'fixture', 'version': '1.0.0', 'digest': 'a' * 64}, raw)


def base():
    return {'prompt': {'status': 'compiles', 'node_requirements': [],
        'footprint': {'writes': [], 'requirements': [], 'refuses': [], 'cost': 0}}}


def admit(providers=(), **kwargs):
    return assemble_snapshot(base(), providers, admitted_actions=['fixture.palette'],
        available_requirements=['fixture.palette'], **kwargs)


@pytest.mark.parametrize('sockets', [['actions'], ['conditioning'], ['model'], ['guider'],
    ['sampler_wrap'], ['loop'], ['media'], ['model', 'conditioning']])
def test_existing_registry_validates_each_socket_without_import(tmp_path, sockets):
    point = parse_point(POINT, owner='h3_av')
    raw = yaml.safe_load(FIXTURE.read_text())
    raw['sockets'] = sockets
    raw.update({k: v for k, v in thaw(fixture(sockets=sockets).fields).items() if k in ('loop', 'media')})
    path = tmp_path / 'extensions/h3_av.provider/tint.yaml'
    path.parent.mkdir(parents=True)
    contribution = parse_contribution(path, pack='fixture', pack_root=tmp_path,
        scope='installed', point=point, text=yaml.safe_dump(raw))
    snapshot = admit([ProviderContribution(contribution.id, contribution.api,
        {'pack': contribution.pack, 'version': contribution.version, 'digest': contribution.digest}, contribution.fields)],
        used_kinds=['prompt', 'fixture.tint'])
    assert snapshot.document['selected'] == ('fixture.tint', 'h3_av.prompt')
    assert len(snapshot.document['node_requirements']) == 1
    assert snapshot.document['requirements'] == ('fixture.palette',)


def test_snapshot_is_deeply_immutable_and_order_independent():
    p = fixture()
    original = thaw(p.fields)
    first = admit([p], used_kinds=['fixture.tint', 'prompt'])
    second = admit([p], used_kinds=['prompt', 'fixture.tint'])
    assert first.digest == second.digest
    with pytest.raises(TypeError):
        first.capabilities['prompt']['status'] = 'unavailable'
    with pytest.raises(TypeError):
        p.fields['footprint']['writes'][0]['mode'] = 'exclusive'
    exported = first.as_dict()
    exported['capabilities']['prompt']['status'] = 'unavailable'
    assert first.capabilities['prompt']['status'] == 'compiles'
    assert thaw(p.fields) == original


def test_absent_optional_provider_preserves_base_and_used_requirements():
    native = admit(used_kinds=['prompt'])
    optional = admit([fixture()], used_kinds=['prompt'])
    assert native.capabilities['prompt'] == optional.capabilities['prompt']
    assert optional.document['node_requirements'] == ()
    assert optional.document['requirements'] == ()
    assert optional.document['cost'] == (0.0,)
    with pytest.raises(ValueError, match='fixture.tint.*absent'):
        admit(selected=['fixture.tint'])


def test_duplicate_and_unsupported_api_are_refused_deterministically():
    with pytest.raises(ValueError, match='fixture.tint.*duplicate'):
        admit([fixture(), fixture()])
    p = fixture()
    with pytest.raises(ValueError, match='unsupported.*API'):
        admit([ProviderContribution(p.id, 2, p.provenance, p.fields)])


def test_duplicate_capability_is_not_shadowed():
    p = fixture()
    with pytest.raises(ValueError, match='fixture.tint.*duplicate capability'):
        admit([p, ProviderContribution('other.tint', 1, {**p.provenance, 'pack': 'other'}, {**p.fields, 'actions': []})])


@pytest.mark.parametrize('mode', ['exclusive', 'single'])
def test_exclusive_patch_writers_name_both(mode):
    p = fixture()
    f = thaw(p.fields)
    f['capabilities'] = {}
    f['footprint']['writes'][0]['mode'] = mode
    first = ProviderContribution(p.id, 1, p.provenance, f)
    other = ProviderContribution('other.tint', 1, {**p.provenance, 'pack': 'other'}, {**f, 'actions': []})
    with pytest.raises(ValueError, match=r'other.tint and fixture.tint.*object_patch:fixture.tint'):
        admit([other, first], selected=[other.id, first.id])


@pytest.mark.parametrize('socket', ['guider', 'loop'])
def test_exclusive_socket_even_without_patch_writes(socket):
    p = fixture(sockets=[socket], capabilities={})
    other = ProviderContribution('other.tint', 1, {**p.provenance, 'pack': 'other'}, {**p.fields, 'actions': []})
    with pytest.raises(ValueError, match=f'two {socket} writers'):
        admit([p, other], selected=[p.id, other.id])


def test_missing_requirement_refused_feature_and_failed_admit():
    p = fixture()
    with pytest.raises(ValueError, match='fixture.tint and fixture.palette.*missing'):
        assemble_snapshot(base(), [p], selected=[p.id], admitted_actions=['fixture.palette'])
    with pytest.raises(ValueError, match='fixture.tint and feature.incompatible'):
        admit([p], selected=[p.id], job_facts={'features': ['feature.incompatible']})
    failing = ProviderContribution(p.id, 1, p.provenance, p.fields, lambda facts: 'wrong branch count')
    with pytest.raises(ValueError, match='admit refused: wrong branch count'):
        admit([failing], selected=[p.id])


def test_cost_at_limit_and_past_limit_uses_job_steps_and_sum():
    p = fixture()
    f = thaw(p.fields)
    f['footprint']['cost'] = [1, 2]
    at = ProviderContribution(p.id, 1, p.provenance, f)
    assert admit([at], used_kinds=['fixture.tint'], job_facts={'steps': 2}).document['cost'] == (1.0, 2.0)
    f['footprint']['cost'] = [1, 3]
    over = ProviderContribution(p.id, 1, p.provenance, f)
    with pytest.raises(ValueError, match='fixture.tint and fixture.tint.*cost limit'):
        admit([over], used_kinds=['fixture.tint'], job_facts={'steps': 2})
    f['capabilities'] = {}
    f['footprint']['cost'] = [1, 1]
    other = ProviderContribution('other.tint', 1, {**p.provenance, 'pack': 'other'}, {**f, 'actions': []})
    with pytest.raises(ValueError, match='other.tint.*fixture.tint.*cost limit'):
        admit([at, other], used_kinds=['fixture.tint'], selected=[other.id], job_facts={'steps': 2})
    # No limit is imposed by native prompt; high provider cost remains admitted.
    assert admit([over], used_kinds=['prompt'], selected=[over.id], job_facts={'steps': 2}).document['cost'] == (1.0, 3.0)


def test_preprocessing_action_only_needs_no_fake_lowering():
    p = fixture(sockets=['actions'], capabilities={})
    assert admit([p], selected=[p.id]).capabilities == admit().capabilities
    with pytest.raises(ValueError, match='fixture.tint and fixture.palette.*unadmitted'):
        assemble_snapshot(base(), [p])


@pytest.mark.parametrize('banned', ['module_patches', 'class_patches', 'outside_scratch',
    'http_dependency', 'environment_reads', 'user_folder_reads', 'noise_mask'])
def test_forbidden_patch_surface_never_admitted(banned):
    p = fixture()
    f = thaw(p.fields)
    f['footprint'][banned] = True
    with pytest.raises(ValueError, match='invalid H3 contribution'):
        admit([ProviderContribution(p.id, 1, p.provenance, f)], selected=[p.id])


def test_provider_requirement_pins_and_parameter_schema_fail_closed():
    p = fixture()
    f = thaw(p.fields)
    f['nodes'][0]['commit'] = 'main'
    with pytest.raises(ValueError, match='invalid H3 contribution'):
        admit([ProviderContribution(p.id, 1, p.provenance, f)])
    with pytest.raises(ValueError, match='fixture.tint and job parameters'):
        admit([p], selected=[p.id], job_facts={'parameters': {p.id: {'amount': 2}}})


def test_requirements_only_include_matching_native_conditions():
    rows = base()
    rows['prompt']['node_requirements'] = [
        {'when': 'used', 'repository': 'repo', 'commit': 'pin', 'classes': ['Used']},
        {'when': 'unused', 'repository': 'repo', 'commit': 'pin', 'classes': ['Unused']}]
    snapshot = assemble_snapshot(rows, used_kinds=['prompt'], requirement_conditions=['used'])
    assert [node['classes'] for node in snapshot.document['node_requirements']] == [('Used',)]


def test_dependency_and_unavailable_kind_refuse_before_admit():
    p = fixture(dependencies=['other.required'])
    with pytest.raises(ValueError, match='fixture.tint and other.required'):
        admit([p], selected=[p.id])
    rows = base()
    rows['prompt']['status'] = 'unavailable'
    with pytest.raises(ValueError, match='prompt and job.*unavailable'):
        assemble_snapshot(rows, used_kinds=['prompt'])


def test_snapshot_round_trip_refuses_corruption_and_preserves_digest():
    from astrid.packs.h3_av.shared.contributions import ContributionSnapshot

    snapshot = admit([fixture()], used_kinds=['fixture.tint'])
    assert ContributionSnapshot.restore(snapshot.as_dict(), snapshot.digest) == snapshot
    corrupted = snapshot.as_dict()
    corrupted['selected'] = []
    with pytest.raises(ValueError, match='snapshot digest'):
        ContributionSnapshot.restore(corrupted, snapshot.digest)


def test_model_requirements_are_pinned_and_selected_only():
    model = {'id': 'fixture.model', 'repository': 'fixture/model', 'revision': 'b' * 40,
             'path': 'weights.safetensors', 'sha256': 'c' * 64}
    p = fixture(models=[model])
    assert admit([p]).document['model_requirements'] == ()
    assert admit([p], selected=[p.id]).as_dict()['model_requirements'] == [model]


def test_parameter_schema_cannot_fetch_external_references():
    p = fixture(parameters_schema={'$ref': 'https://example.org/remote-schema.json'})
    with pytest.raises(ValueError, match='references must stay inside'):
        admit([p], selected=[p.id])


@pytest.mark.parametrize('key', ['diffusion_model.blocks.0.weight', 'encoder.bias', 'nested/key', '*'])
def test_native_weight_wildcard_overlaps_every_measured_key(key):
    from astrid.packs.h3_av.shared.contributions import surfaces_overlap
    from astrid.packs.h3_av.shared.generation import LIMITS

    assert surfaces_overlap('weights:*', f'weights:{key}')
    assert surfaces_overlap(f'weights:{key}', 'weights:*')
    assert not surfaces_overlap('weights:*', 'object_patch:model')
    p = fixture()
    f = thaw(p.fields)
    f['footprint']['writes'] = [{'surface': f'weights:{key}', 'mode': 'exclusive'}]
    measured = ProviderContribution(p.id, 1, p.provenance, f)
    with pytest.raises(ValueError, match='h3_av.lora and fixture.tint.*weights:'):
        assemble_snapshot(LIMITS, [measured], used_kinds=['LoRA'], selected=[p.id],
            admitted_actions=['fixture.palette'], available_requirements=['fixture.palette'])
    # The same native adapter alone remains admitted, with no second writer.
    assert assemble_snapshot(LIMITS, used_kinds=['LoRA']).document['selected'] == ('h3_av.lora',)


def test_direct_snapshot_construction_freezes_and_validates_identity():
    from astrid.packs.h3_av.shared.contributions import ContributionSnapshot

    original = admit(used_kinds=['prompt'])
    mutable = original.as_dict()
    direct = ContributionSnapshot(mutable, original.digest)
    mutable['capabilities']['prompt']['status'] = 'unavailable'
    assert direct.capabilities['prompt']['status'] == 'compiles'
    with pytest.raises(TypeError):
        direct.document['capabilities']['prompt']['status'] = 'unavailable'
    with pytest.raises(ValueError, match='snapshot digest'):
        ContributionSnapshot(original.as_dict(), 'arbitrary')


@pytest.mark.parametrize('provenance', [
    {'pack': 'other', 'version': '1', 'digest': 'a' * 12},
    {'pack': 'fixture', 'version': 1, 'digest': 'a' * 12},
    {'pack': 'fixture', 'version': '', 'digest': 'a' * 12},
    {'pack': 'fixture', 'version': '1', 'digest': 'not-a-digest'},
    {'pack': 'fixture', 'version': '1', 'digest': 'a' * 40},
])
def test_provenance_refuses_mismatched_pack_and_invalid_registry_identity(provenance):
    p = fixture()
    with pytest.raises(ValueError, match='provenance must match'):
        admit([ProviderContribution(p.id, 1, provenance, p.fields)])


@pytest.mark.parametrize('missing', ['run_reference', 'date'])
def test_live_tested_provider_requires_same_evidence_as_native_rows(missing):
    p = fixture()
    fields = thaw(p.fields)
    row = fields['capabilities']['fixture.tint']
    row.update(status='live-tested', run_reference='runs/fixture-render', date='2026-11-29')
    assert admit([ProviderContribution(p.id, 1, p.provenance, fields)]).capabilities['fixture.tint']['status'] == 'live-tested'
    del row[missing]
    with pytest.raises(ValueError, match=f'{missing}.*required'):
        admit([ProviderContribution(p.id, 1, p.provenance, fields)])


def test_live_tested_date_must_be_a_calendar_date():
    p = fixture()
    fields = thaw(p.fields)
    fields['capabilities']['fixture.tint'].update(
        status='live-tested', run_reference='runs/fixture-render', date='yesterday')
    with pytest.raises(ValueError, match='not a.*date'):
        admit([ProviderContribution(p.id, 1, p.provenance, fields)])


def test_preprocessing_action_cannot_spoof_another_pack_owner():
    provider = fixture(actions=['other.palette'])
    with pytest.raises(ValueError, match='fixture.tint and other.palette.*belong to its provider pack'):
        assemble_snapshot(base(), [provider], admitted_actions=['other.palette'])


def test_each_contribution_needs_an_intent_named_template():
    with pytest.raises(ValueError, match='invalid H3 contribution'):
        admit([fixture(templates=[])])


def test_branch_scopes_must_name_real_branches_and_keep_exclusive_writes_local():
    p = fixture(capabilities={})
    first = thaw(p.fields)
    first['footprint']['writes'][0].update(mode='exclusive', scope='left')
    second = thaw(p.fields)
    second['footprint']['writes'][0].update(mode='exclusive', scope='right')
    left = ProviderContribution(p.id, 1, p.provenance, first)
    right = ProviderContribution('fixture.right', 1, p.provenance, second)
    facts = {'branches': [{'id': 'left'}, {'id': 'right'}]}
    assert admit([left, right], selected=[left.id, right.id], job_facts=facts).document['selected'] == (right.id, left.id)
    with pytest.raises(ValueError, match='fixture.tint and left.*branch is absent'):
        admit([left], selected=[left.id])


def test_duplicate_ids_have_the_same_priority_for_different_api_orderings():
    from dataclasses import replace

    provider = fixture()
    incompatible = replace(provider, api=2)
    errors = []
    for order in ((provider, incompatible), (incompatible, provider)):
        with pytest.raises(ValueError) as error:
            admit(order)
        errors.append(str(error.value))
    assert errors == ['fixture.tint and fixture.tint: duplicate contribution id; remove one contribution or change the request.'] * 2
