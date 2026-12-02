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
    assert receipt['commit'] == '9cd012022cd3381010a991761d47b152dd55e3a5'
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
    from astrid.core.pack.canonical import validate_canonical_pack
    canonical = validate_canonical_pack(PACK).definition
    invocation = canonical.actions['mask_profile']['invocation']
    assert invocation['kind'] == 'python'
    assert invocation['path'] == 'actions/mask_profile.py'
    assert invocation['function'] == 'run_mask_profile'
    assert (PACK / invocation['path']).is_file()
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


def test_group_installed_experiments_reach_public_intent_and_remove_cleanly(tmp_path, monkeypatch):
    """Use the exact external pack bytes and the real group/host admission path."""
    import shutil

    from astrid.core.extensions.registry import ExtensionRegistry
    from astrid.core.generation import entries
    from astrid.core.generation.engine_facts import comfyui_facts
    from astrid.core.pack.identity import pack_digest, read_pin
    from astrid.core.pack.install import PackInstallError
    from astrid.core.pack.transaction import install_group, read_group
    from astrid.packs.h3_av.shared.contributions import host_provider_inputs
    from tests.core.pack.test_transaction import Repository, accepted_refresh, install
    from tests.packs.h3_av.test_provider_snapshot_integration import _document, _image

    monkeypatch.delenv('ASTRID_PACKS_PATH', raising=False)
    pack_id = 'h3_experiments'
    identifiers = {f'{pack_id}.{key}' for key in CLASSES}
    collection = Path.home() / 'Astrid/packs'
    repository = Repository(tmp_path / 'experiments-repository')
    candidate = repository.work / 'packs' / pack_id
    receipt = json.loads((FIXTURE / 'source.json').read_text(encoding='utf-8'))
    # Publish only the source receipt's authored bytes, never generated pycache
    # or a rewritten manifest. The local Git source is a test venue, not the
    # approved production release pin.
    for relative, expected in receipt['blobs'].items():
        target = candidate / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(PACK / relative, target)
        data = target.read_bytes()
        assert hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest() == expected
    repository.publish()
    digest = pack_digest(candidate)
    consent = []
    options = dict(packs={pack_id: f'packs/{pack_id}'},
                   expected_digests={pack_id: digest}, refresh=accepted_refresh)
    request_path = tmp_path / 'request.json'
    document = _document(request_path)
    document['settings']['seed'] = 123
    request_path.write_text(json.dumps(document), encoding='utf-8')
    image = _image(tmp_path / 'palette.png')
    values = {'request': str(request_path), 'asset_map': {'palette.png': str(image)}}

    def public_projection(name):
        description = entries.describe_entry('h3', mode='i2v', intent=True)
        entry = entries.find_entry('h3')
        assert entry is not None
        output = tmp_path / name
        built = entries.build_entry(entry, values, output)
        assert built is not None
        compilation = json.loads(
            (output / 'h3/retained-compilation/compilation.json').read_text(encoding='utf-8'))
        job = built['plan']['resolved_job']
        snapshot = job['contribution_snapshot']['document']
        return description, snapshot, _api(compilation)

    baseline, base_snapshot, base_graph = public_projection('before')
    assert identifiers.isdisjoint(baseline['capabilities'])
    assert identifiers.isdisjoint({p['id'] for p in base_snapshot['providers']})
    with pytest.raises(PackInstallError) as refused:
        install(repository, collection, **options,
                consent=lambda preview: consent.append(preview) or False)
    assert refused.value.code == 'user_cancelled'
    assert consent
    assert pack_id not in read_group(collection).paths

    result = install(repository, collection, **options,
                     consent=lambda preview: consent.append(preview) or True)
    assert len(consent) == 2
    installed = result.paths[pack_id]
    assert read_group(collection).paths[pack_id] == installed
    assert pack_digest(installed) == digest
    pin = read_pin(installed / 'PIN')
    assert pin['commit'] == repository.commit and pin['digest'] == digest
    registry = ExtensionRegistry().load()
    host = comfyui_facts(registry)
    projected = host_provider_inputs(host)
    providers = {provider.id: provider for provider in projected.contributions
                 if provider.id in identifiers}
    assert set(providers) == identifiers
    assert projected.selected == projected.used_kinds == ()
    assert projected.parameters == {}
    assert MASK_ACTION in projected.admitted_actions
    for key in CLASSES:
        identifier = f'{pack_id}.{key}'
        contribution = registry.resolve('h3_av.provider', identifier)
        assert contribution.path == installed / 'extensions/h3_av.provider' / f'{key}.yaml'
        assert host.extension_facts[identifier]['group_identity']['sourceDigest'] == digest
        assert host.extension_metadata[identifier]['digest'] == contribution.digest
        assert thaw(providers[identifier].fields) == thaw(_provider(key).fields)
        # P1-B is metadata-only. Merely having a declared admit reference is
        # not authorization to run it or to claim the selected capability.
        assert providers[identifier].admit is None
        with pytest.raises(ValueError, match='host has not resolved declared admit function'):
            assemble_snapshot(LIMITS, projected.contributions, selected=[identifier],
                              admitted_actions=projected.admitted_actions)

    present, present_snapshot, present_graph = public_projection('present')
    intent = {row['id']: (group['intent'], row) for group in present['intent_index']
              for row in group['contributions'] if row['id'] in identifiers}
    assert set(intent) == identifiers
    for identifier, (line, row) in intent.items():
        assert line.startswith('Beta') and row['choose_when'] and PIN in row['gives_up']
        assert present['capabilities'][identifier]['source_ref'] == (
            providers[identifier].fields['capabilities'][identifier]['source_ref'])
        assert row['capabilities'] == [{'kind': identifier, 'status':
            'compiles' if identifier == TIMELINE else 'unavailable'}]
        assert row['provenance']['digest'] == providers[identifier].provenance['digest']
    assert [row['id'] for row in present['capabilities']['preprocessing_actions']
            [MASK_ACTION]['providers']] == [MASK_ACTION]
    assert identifiers.issubset({row['id'] for row in present_snapshot['providers']})
    assert identifiers.isdisjoint(present_snapshot['selected'])
    for field in ('selected', 'node_requirements', 'model_requirements', 'requirements', 'cost', 'footprints'):
        assert present_snapshot[field] == base_snapshot[field]
    assert present_graph == base_graph
    assert not any(row['class_type'] in CLASSES.values() for row in present_graph.values())

    # Use the actual explicit group-removal owner, not a deleted directory or
    # a fabricated empty registry. This is not the installed-version subset
    # reconciliation controlled by the separate all-pins guard.
    install_group(source=repository.bare, packs={}, packs_root=collection,
                  python_packages={}, remove=(pack_id,), refresh=accepted_refresh)
    assert pack_id not in read_group(collection).paths
    assert pack_id in read_group(collection).removals
    after, after_snapshot, after_graph = public_projection('after')
    assert identifiers.isdisjoint({p.id for p in host_provider_inputs(comfyui_facts()).contributions})
    assert after['capabilities'] == baseline['capabilities']
    assert after['intent_index'] == baseline['intent_index']
    assert after_snapshot == base_snapshot
    assert after_graph == base_graph


def test_offset_requires_real_worker_source_pin_before_compilation(tmp_path):
    from astrid.packs.h3_av.shared import engine_facts
    from astrid.packs.h3_av.shared.errors import CompilationError

    # No test-only custom-node source is inserted in this negative control.
    assert all(pin.repository != REPO for pin in engine_facts.facts().custom_node_sources().values())
    provider = _provider('timeline_offset')
    inputs = ProviderInputs(contributions=(provider,), selected=(provider.id,),
                            parameters={provider.id: {'forward_seconds': 2.0}})
    job, bindings = _prepared(tmp_path, provider_inputs=inputs)
    destination = tmp_path / 'refused'
    with pytest.raises(CompilationError, match='custom node sources drift') as error:
        compile_job(job, bindings, destination)
    assert REPO in str(error.value) and PIN in str(error.value)
    assert not list(destination.rglob('workflow.py'))
    assert not (destination / 'compilation.json').exists()
