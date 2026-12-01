"""116-U4: exact independent source fixture; no node install or GPU execution."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.extensions.model import parse_contribution, parse_point
from astrid.packs.h3_av.shared.compile import compile_job
from astrid.packs.h3_av.shared.contributions import (
    ProviderContribution, ProviderInputs, assemble_snapshot, thaw,
)
from astrid.packs.h3_av.shared.generation import LIMITS, describe_intent_index
from tests.packs.h3_av.test_socket_assembly import _api, _class_id, _prepared


ROOT = Path(__file__).resolve().parents[3]
FIXTURE = ROOT / 'tests/fixtures/h3_experiments_package'
PACK = FIXTURE / 'h3_experiments'
POINT = ROOT / 'astrid/packs/h3_av/extensions/points/provider.yaml'
PIN = '14cc4824d965f7c900b427b4d2d0241c8e7df58c'
REPO = 'https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment.git'
CLASSES = {
    'mask_profile': 'H3ExperimentsMaskProfile',
    'omni_reference_blend': 'H3ExperimentsOmniReferenceBlend',
    'virtual_head_start': 'H3ExperimentsVirtualHeadStart',
    'timeline_offset': 'H3ExperimentsGeneratedTimelineOffset',
}
MASK_ACTION = 'h3_experiments.mask_profile'
TIMELINE = 'h3_experiments.timeline_offset'


def _rules():
    spec = importlib.util.spec_from_file_location('h3_experiments_admit', PACK / 'admit.py')
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _provider(key):
    point = parse_point(POINT, owner='h3_av')
    path = PACK / 'extensions/h3_av.provider' / f'{key}.yaml'
    manifest = parse_contribution(path, pack='h3_experiments', pack_root=PACK,
                                  scope='installed', point=point, text=path.read_text(encoding='utf-8'))
    assert manifest.fields['admit'] == f'admit.py:admit_{key}'
    return ProviderContribution(manifest.id, manifest.api,
        {'pack': manifest.pack, 'version': manifest.version, 'digest': manifest.digest},
        manifest.fields, getattr(_rules(), f'admit_{key}'))


def _snapshot(providers=(), **kwargs):
    return assemble_snapshot(LIMITS, providers, admitted_actions=(MASK_ACTION,), **kwargs)


def test_exact_source_bytes_and_four_beta_classes():
    receipt = json.loads((FIXTURE / 'source.json').read_text())
    assert receipt['repository'] == 'banodoco/poms_packs'
    assert receipt['commit'] == '6f2ac0fa8049d622570df560f96a6bd69c5a8420'
    assert receipt['subpath'] == PACK.name
    assert set(receipt['blobs']) == {p.relative_to(PACK).as_posix()
                                    for p in PACK.rglob('*') if p.is_file()}
    for path, digest in receipt['blobs'].items():
        data = (PACK / path).read_bytes()
        assert hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest() == digest
    pack = json.loads((PACK / 'pack.yaml').read_text(encoding='utf-8'))
    assert pack['dependencies']['packs'] == ['h3_av']
    assert pack['permissions'] == []
    assert pack['agent']['normal_entrypoints'] == []
    assert set(pack['actions']) == {'mask_profile'}
    node_source = json.loads((PACK / 'node-source.json').read_text())
    assert node_source['commit'] == PIN and node_source['repository'] == REPO
    assert node_source['license'] == 'MIT'
    assert set(node_source['object_info']['classes']) == set(CLASSES.values())
    for key, klass in CLASSES.items():
        p = _provider(key)
        assert p.id == f'h3_experiments.{key}'
        assert thaw(p.fields['nodes']) == [{'repository': REPO, 'commit': PIN, 'classes': [klass]}]
        assert PIN in p.fields['capabilities'][p.id]['source_ref']
        assert p.fields['footprint']['noise_mask'] is False
        assert p.fields['intent']['line'].startswith('Beta')


def test_discovery_only_adds_intent_not_job_requirements():
    providers = tuple(_provider(key) for key in CLASSES)
    native = _snapshot(used_kinds=('prompt',))
    optional = _snapshot(providers, used_kinds=('prompt',))
    for field in ('selected', 'node_requirements', 'model_requirements', 'requirements', 'cost', 'footprints'):
        assert optional.document[field] == native.document[field]
    for key, row in native.capabilities.items():
        assert optional.capabilities[key] == row
    groups = describe_intent_index(optional)
    discovered = {row['id']: (group['intent'], row) for group in groups
                  for row in group['contributions'] if row['id'].startswith('h3_experiments.')}
    assert set(discovered) == {p.id for p in providers}
    for key, (line, row) in discovered.items():
        assert line.startswith('Beta') and row['choose_when'] and PIN in row['gives_up']
        assert row['capabilities'] == [{'kind': key, 'status': 'compiles' if key == TIMELINE else 'unavailable'}]
        assert (PACK / row['skill_section'].split('#')[0]).is_file()
        assert all((PACK / path).is_file() for path in row['templates'])
    assert optional.document['combination_status'] == 'untested'


@pytest.mark.parametrize(('key', 'reason'), [
    ('mask_profile', 'managed standalone action'),
    ('omni_reference_blend', 'two separate singleton conditioning values'),
    ('virtual_head_start', 'frame-zero latent anchor'),
])
def test_unavailable_contributions_refuse_before_claim(key, reason):
    provider = _provider(key)
    with pytest.raises(ValueError, match=reason):
        _snapshot([provider], selected=[provider.id])
    with pytest.raises(ValueError, match='capability is unavailable'):
        _snapshot([provider], used_kinds=[provider.id])
    assert not provider.fields.get('lowerings')
    if key == 'virtual_head_start':
        assert provider.fields['clocks']['head_start_seconds']['clock'] == 'out_of_canvas_position'
        for encoder in ('Omni', 'FirstFrame'):
            with pytest.raises(ValueError, match='no explicit source/spatial mapping'):
                _snapshot([provider], selected=[provider.id],
                          job_facts={'branches': [{'id': 'first', 'encoder': encoder}]})


def test_mask_action_refuses_without_outputs(tmp_path, monkeypatch):
    action_root = tmp_path / 'mask-action'
    action_root.mkdir()
    monkeypatch.chdir(action_root)
    before = set(tmp_path.rglob('*'))
    with pytest.raises(ValueError, match='two complementary MASK outputs'):
        _rules().run_mask_profile()
    assert not list(action_root.iterdir())
    assert set(tmp_path.rglob('*')) == before


def test_offset_parameter_and_single_wrapper_admission():
    provider = _provider('timeline_offset')
    surface = 'wrapper:DIFFUSION_MODEL/h3_experiments_generated_timeline_offset'
    snapshot = _snapshot([provider], selected=[provider.id], job_facts={
        'steps': 2, 'parameters': {provider.id: {'forward_seconds': 2}}})
    footprint = snapshot.as_dict()['footprints'][provider.id]
    assert footprint['writes'] == [{'surface': surface, 'mode': 'single', 'scope': 'global'}]
    assert footprint['cost'] == [0, 0]
    assert snapshot.document['combination_status'] == 'untested'
    for value, reason in [(0, 'disables the keyed wrapper'), (-1, 'job parameters'), (16, 'job parameters')]:
        with pytest.raises(ValueError, match=reason):
            _snapshot([provider], selected=[provider.id],
                      job_facts={'parameters': {provider.id: {'forward_seconds': value}}})
    with pytest.raises(ValueError, match='host has not resolved declared admit function'):
        _snapshot([replace(provider, admit=None)], selected=[provider.id])
    other_fields = thaw(provider.fields)
    other_fields['capabilities'] = {}
    other = ProviderContribution('other.offset', 1,
        {'pack': 'other', 'version': '1', 'digest': 'a' * 64}, other_fields, provider.admit)
    with pytest.raises(ValueError, match='incompatible writes'):
        _snapshot([provider, other], selected=[provider.id, other.id])


def test_offset_pinned_typed_graph_cpu(tmp_path, monkeypatch):
    # This injects only the source identity into the existing test host. It is
    # not a cache capture, installed-node claim or execution of the upstream node.
    from astrid.packs.h3_av.shared import engine_facts

    provider = _provider('timeline_offset')
    native = engine_facts.facts()
    sources = native.custom_node_sources()
    sources['ComfyUI-MiniMaxH3-Experiment'] = SimpleNamespace(repository=REPO, revision=PIN)
    monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(**{
        **vars(native), 'custom_node_sources': lambda: sources}))
    inputs = ProviderInputs(contributions=(provider,), selected=(provider.id,),
                            parameters={provider.id: {'forward_seconds': 2.0}})
    job, bindings = _prepared(tmp_path, provider_inputs=inputs)
    result = compile_job(job, bindings, tmp_path / 'compiled')
    graph = _api(result)
    ident = _class_id(graph, CLASSES['timeline_offset'])
    assert graph[ident]['inputs'] == {
        'model': [_class_id(graph, 'MiniMaxH3SigmaShift'), 0], 'forward_seconds': 2.0}
    assert graph['schedule']['inputs']['model'] == [ident, 0]
    assert graph[_class_id(graph, 'BasicGuider')]['inputs']['model'] == [ident, 0]
    assert {'repository': REPO, 'commit': PIN, 'classes': [CLASSES['timeline_offset']]} in result['provider_requirements']['nodes']
    assert result['socket_assembly']['receipt_labels']['combination_status'] == 'untested'
    assert result['contribution_snapshot_digest'] == job['contribution_snapshot']['digest']
