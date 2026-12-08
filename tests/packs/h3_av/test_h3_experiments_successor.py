"""CS-12: exact successor source and pre-claim refusal (not runtime capture)."""
from __future__ import annotations

import hashlib
import json
import runpy
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.extensions.model import parse_contribution, parse_point
from astrid.packs.h3_av.shared.compile import compile_job
from astrid.packs.h3_av.shared.contributions import (
    ProviderContribution, ProviderInputs, assemble_snapshot, thaw,
)
from astrid.packs.h3_av.shared.generation import LIMITS, describe_intent_index
from tests.packs.h3_av.test_h3_experiments_provider import (
    ROOT, POINT, PIN, REPO, MASK_ACTION, TIMELINE, CLASSES as U4,
)
from tests.packs.h3_av.test_socket_assembly import _api, _class_id, _prepared


FIXTURE = ROOT / 'tests/fixtures/h3_experiments_successor'
PACK = FIXTURE / 'h3_experiments'
SOURCE = 'c21d15b03899ae71d201743a01b91eb5fa303b2f'
U5 = {
    'masked_conditioning_guider': 'H3ExperimentsMaskedConditioningGuider',
    'regional_attention_guider': 'H3ExperimentsRegionalAttentionGuider',
    'regional_interaction_guider': 'H3ExperimentsRegionalInteractionGuider',
    'continuation_sampler': 'H3ExperimentsContinuationSampler',
}
CLASSES = {**U4, **U5}


def _provider(key):
    path = PACK / 'extensions/h3_av.provider' / f'{key}.yaml'
    manifest = parse_contribution(path, pack=PACK.name, pack_root=PACK,
                                  scope='installed', point=parse_point(POINT, owner='h3_av'),
                                  text=path.read_text(encoding='utf-8'))
    script = 'admit_u5.py' if key in U5 else 'admit.py'
    function = f'admit_{key}'
    assert manifest.fields['admit'] == f'{script}:{function}'
    rule = runpy.run_path(str(PACK / script))[function]
    return ProviderContribution(manifest.id, manifest.api,
        {'pack': manifest.pack, 'version': manifest.version, 'digest': manifest.digest},
        manifest.fields, rule)


def _snapshot(providers=(), **kwargs):
    return assemble_snapshot(LIMITS, providers, admitted_actions=(MASK_ACTION,), **kwargs)


def test_successor_exact_source_and_static_refusal_receipt():
    from astrid.core.pack.canonical import validate_canonical_pack
    receipt = json.loads((FIXTURE / 'source.json').read_text())
    assert receipt['repository'] == 'banodoco/poms_packs'
    assert receipt['commit'] == SOURCE and receipt['subpath'] == PACK.name
    assert set(receipt['blobs']) == {p.relative_to(PACK).as_posix()
                                    for p in PACK.rglob('*') if p.is_file()}
    for path, digest in receipt['blobs'].items():
        data = (PACK / path).read_bytes()
        assert hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest() == digest
    old = json.loads((ROOT / 'tests/fixtures/h3_experiments_package/source.json').read_text())
    for path, digest in old['blobs'].items():
        if path not in ('pack.yaml', 'docs/SKILL.md',
                        'extensions/h3_av.provider/timeline_offset.yaml'):
            assert receipt['blobs'][path] == digest
    validate_canonical_pack(PACK)
    manifest = json.loads((PACK / 'pack.yaml').read_text())
    assert manifest['dependencies']['packs'] == ['h3_av']
    assert manifest['permissions'] == [] and set(manifest['actions']) == {'mask_profile'}
    assert manifest['agent']['normal_entrypoints'] == []
    old_source = json.loads((PACK / 'node-source.json').read_text())
    assert set(old_source['object_info']['classes']) == set(U4.values())
    new_source = json.loads((PACK / 'node-source-u5.json').read_text())
    assert new_source['repository'] == REPO and new_source['commit'] == PIN
    assert new_source['license'] == 'MIT' and new_source['object_info_capture'] is None
    assert new_source['prior_four_class_capture']['retained'] is True
    assert new_source['exports']['git_blob'] == '1ea36f268c2a6a570d9d91619eea90dcee17fb92'
    assert {k: v['git_blob'] for k, v in new_source['classes'].items()} == {
        U5['masked_conditioning_guider']: '349a08619b733b35729fc0d3a57a276614917733',
        U5['regional_attention_guider']: '6bb36c4e2ba1d9bc3998c90db423e0f64e17d8c8',
        U5['regional_interaction_guider']: 'a01bbc81e356d94f5e596fb6e2529948d6e51f88',
        U5['continuation_sampler']: '719c6a6bc497ca3be73b173b9ee868ce6a05fcea',
    }
    assert {p.stem for p in (PACK / 'extensions/h3_av.provider').glob('*.yaml')} == set(CLASSES)
    for key, klass in CLASSES.items():
        p = _provider(key)
        assert p.id == f'h3_experiments.{key}'
        assert thaw(p.fields['nodes']) == [{'repository': REPO, 'commit': PIN, 'classes': [klass]}]
        cap = p.fields['capabilities'][p.id]
        assert PIN in cap['source_ref'] and p.fields['intent']['line'].startswith('Beta')
        assert p.fields['footprint']['noise_mask'] is False
        if key in U5:
            row = new_source['classes'][klass]
            assert row['contribution'] == p.id and row['status'] == 'refused_before_claim'
            assert cap['status'] == 'unavailable' and cap['source_ref'] == row['source_ref']
            assert cap['limits']['reason'] == row['reason'] == p.fields['intent']['gives_up']
            assert cap['limits']['source_footprint'] == row['source_footprint']
            assert cap['limits']['live_only'] == row['live_only']
            assert not p.fields.get('lowerings') and not p.fields['footprint']['writes']
            assert not cap['node_requirements'] and not cap['footprint']['writes']


@pytest.mark.parametrize(('key', 'reason'), [
    ('masked_conditioning_guider', 'requires joint H3 AV latents'),
    ('regional_attention_guider', 'requires the native MiniMaxH3Model'),
    ('regional_interaction_guider', 'requires the native MiniMaxH3Model'),
    ('continuation_sampler', 'construct a joint noise_mask'),
    ('mask_profile', 'managed standalone action'),
    ('omni_reference_blend', 'two separate singleton conditioning values'),
    ('virtual_head_start', 'frame-zero latent anchor'),
])
def test_successor_refuses_before_claim_no_files(key, reason, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.rglob('*'))
    provider = _provider(key)
    with pytest.raises(ValueError, match=reason):
        _snapshot([provider], selected=[provider.id])
    with pytest.raises(ValueError, match='capability is unavailable'):
        _snapshot([provider], used_kinds=[provider.id])
    assert not provider.fields.get('lowerings')
    assert set(tmp_path.rglob('*')) == before


def test_continuation_checkpoint_and_cycle_contract_remains_refused(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    before = set(tmp_path.rglob('*'))
    p = _provider('continuation_sampler')
    assert p.fields['sockets'] == ()
    assert 'loop' not in p.fields and not p.fields.get('lowerings')
    capability = p.fields['capabilities'][p.id]
    assert capability['status'] == 'unavailable' and not capability['node_requirements']
    assert '7483620151' in capability['limits']['representation']
    parameters = p.fields['parameters_schema']['properties']
    assert thaw(parameters['save_checkpoints']) == {'type': 'boolean', 'const': False, 'default': False}
    assert 'checkpoint_prefix' not in parameters and 'resume_state' not in parameters
    limits = p.fields['capabilities'][p.id]['limits']
    assert 'W+(N-1)*(W-C)' in limits['source_arrangement']
    assert 'modulo 2**64' in limits['source_seed_rule']
    assert 'Neither regional guider is admitted' in limits['reason']
    assert 'sole-writer contract' in limits['reason']
    assert 'defaults to true' in limits['reason']
    assert not p.fields.get('lowerings')
    with pytest.raises(ValueError, match='job parameters'):
        _snapshot([p], selected=[p.id], job_facts={'parameters': {
            p.id: {'save_checkpoints': True}}})
    with pytest.raises(ValueError, match='construct a joint noise_mask') as refused:
        _snapshot([p], selected=[p.id], job_facts={'parameters': {
            p.id: {'cycles': 2, 'save_checkpoints': False}}})
    assert p.id in str(refused.value)
    assert limits['reason'] in str(refused.value)
    source = f'https://github.com/Kentskooking/ComfyUI-MiniMaxH3-Experiment/blob/{PIN}/sampling/continuation.py'
    assert capability['source_ref'] == f'{source}#L280-L378'
    assert f'{source}#L280-L320' in str(refused.value)
    assert f'{source}#L330-L378' in str(refused.value)
    assert set(tmp_path.rglob('*')) == before


def test_successor_offset_source_surface():
    p = _provider('timeline_offset')
    snapshot = _snapshot([p], selected=[p.id], job_facts={
        'steps': 2, 'parameters': {p.id: {'forward_seconds': 2}}})
    assert snapshot.as_dict()['footprints'][p.id]['writes'] == [{
        'surface': 'wrapper:diffusion_model/h3_experiments_generated_timeline_offset',
        'mode': 'single', 'scope': 'global'}]


def test_successor_discovery_only_adds_intent_not_job_requirements():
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


def test_successor_offset_pinned_typed_graph_cpu(tmp_path, monkeypatch):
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


def test_successor_optional_consent_intent_and_removal_preserve_h3_and_nkd(tmp_path, monkeypatch):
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
    nkd_fixture = ROOT / 'tests/fixtures/h3_nkd_package'
    nkd_id = 'h3_nkd_steering'
    nkd_provider = f'{nkd_id}.nkd'
    nkd_candidate = repository.work / 'packs' / nkd_id
    for relative, expected in json.loads((nkd_fixture / 'source.json').read_text())['blobs'].items():
        target = nkd_candidate / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(nkd_fixture / nkd_id / relative, target)
        data = target.read_bytes()
        assert hashlib.sha1(f'blob {len(data)}\0'.encode() + data).hexdigest() == expected
    repository.publish()
    nkd_digest = pack_digest(nkd_candidate)
    install(repository, collection, packs={nkd_id: f'packs/{nkd_id}'},
            expected_digests={nkd_id: nkd_digest}, refresh=accepted_refresh,
            consent=lambda preview: True)
    nkd_pin = read_pin(read_group(collection).paths[nkd_id] / 'PIN')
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
    assert nkd_provider in {p['id'] for p in base_snapshot['providers']}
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
    remaining_nkd = read_group(collection).paths[nkd_id]
    assert pack_digest(remaining_nkd) == nkd_digest
    assert read_pin(remaining_nkd / 'PIN') == nkd_pin
    after, after_snapshot, after_graph = public_projection('after')
    assert identifiers.isdisjoint({p.id for p in host_provider_inputs(comfyui_facts()).contributions})
    assert after['capabilities'] == baseline['capabilities']
    assert after['intent_index'] == baseline['intent_index']
    assert after_snapshot == base_snapshot
    assert after_graph == base_graph


def test_successor_offset_requires_real_worker_source_pin_before_compilation(tmp_path):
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
