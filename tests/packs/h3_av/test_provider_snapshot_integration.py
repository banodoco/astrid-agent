"""Provider metadata follows one job through the real public workflow hooks."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.extensions.model import parse_contribution, parse_point
from astrid.packs.h3_av.shared.contributions import ProviderContribution, ProviderInputs

ROOT = Path(__file__).resolve().parents[3]


def _provider(fixture_root=None):
    fixture_root = fixture_root or ROOT / 'tests/fixtures/h3_provider/fixture'
    point = parse_point(ROOT / 'astrid/packs/h3_av/extensions/points/provider.yaml', owner='h3_av')
    path = fixture_root / 'extensions/h3_av.provider/palette.yaml'
    manifest = parse_contribution(path, pack='fixture', pack_root=fixture_root, scope='installed', point=point,
                                  text=path.read_text())
    return ProviderContribution(manifest.id, manifest.api,
        {'pack': manifest.pack, 'version': manifest.version, 'digest': manifest.digest}, manifest.fields)


def _inputs(**changes):
    provider = _provider()
    values = dict(contributions=(provider,), selected=(provider.id,),
                  admitted_actions=('fixture.make_palette',), available_requirements=('fixture.make_palette.image',))
    return ProviderInputs(**{**values, **changes})


def _hooks():
    path = ROOT / 'astrid/packs/h3_av/extensions/vibecomfy.workflows/hooks.py'
    spec = importlib.util.spec_from_file_location('provider_integration_hooks', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _engine(monkeypatch, inputs=None):
    from astrid.core.generation.engine_facts import comfyui_facts
    facts = comfyui_facts()
    engine = SimpleNamespace(**{**vars(facts), 'extension_facts': {}})
    inputs = inputs or _inputs()
    # Both direct and public hooks use the pack's private module namespace.
    # Only the injected engine gets these inputs; a restored worker still
    # uses the real host projection and does not inherit controller providers.
    contributions = _hooks()._shared('contributions')
    project = contributions.host_provider_inputs
    monkeypatch.setattr(contributions, 'host_provider_inputs',
                        lambda actual: inputs if actual is engine else project(actual))
    return engine


def _image(path):
    from PIL import Image
    Image.new('RGB', (64, 64), 'teal').save(path)
    return path


def _document(path):
    document = {'version': 2, 'prompt': 'The palette colours the scene.', 'duration': 1,
                'output': {'size': [64, 64]},
                'media': [{'asset': 'palette.png', 'role': 'reference', 'modality': 'image'}],
                'settings': {'turbo': {'enabled': False}}}
    path.write_text(json.dumps(document))
    return document


def test_public_hooks_preserve_single_snapshot_through_compile_reload_and_view(tmp_path, monkeypatch):
    from vibecomfy.cli_loader import load_workflow_any

    hooks = _hooks()
    engine = _engine(monkeypatch)
    contributions = hooks._shared('contributions')
    assembled = []
    real_assemble = contributions.assemble_snapshot
    def once(*args, **kwargs):
        snapshot = real_assemble(*args, **kwargs)
        assembled.append(snapshot)
        return snapshot
    monkeypatch.setattr(contributions, 'assemble_snapshot', once)
    description = hooks.capabilities(engine=engine)
    assert description['preprocessing_actions']['fixture.make_palette']['providers'][0]['id'] == 'fixture.palette'
    # Discovery is a separate query; count exactly one assembly for this job.
    assembled.clear()
    request_path = tmp_path / 'request.json'
    document = _document(request_path)
    image = _image(tmp_path / 'palette.png')
    built = hooks.build({'request': str(request_path), 'asset_map': {'palette.png': str(image)}}, {},
                        tmp_path / 'job', engine=engine)
    assert len(assembled) == 1
    snapshot = assembled[0]
    plan = built['plan']
    view = plan['resolved_job_view']
    assert plan['contribution_snapshot_digest'] == snapshot.digest
    assert view['contribution_snapshot_digest'] == snapshot.digest
    assert view['providers'] == plan['providers']
    assert view['provider_requirements'] == plan['provider_requirements']
    assert view['provider_model_requirements'] == plan['provider_model_requirements']
    assert plan['resolved_job']['contribution_snapshot']['document'] == snapshot.as_dict()
    assert 'fixture.palette' in snapshot.document['selected']
    assert 'h3_av.reference' in snapshot.document['selected']
    assert snapshot.document['requirements'] == ('fixture.make_palette.image',)
    selected = {row['id']: row for row in plan['providers']}
    assert selected['fixture.palette']['provenance'] == dict(_provider().provenance)
    assert plan['provider_requirements'] == snapshot.as_dict()['node_requirements']
    assert all(node['classes'] != ['FixtureConditioning'] for node in plan['provider_requirements'])
    compilation_path = tmp_path / 'job/h3/plan/compile/compilation.json'
    compilation = json.loads(compilation_path.read_text())
    assert compilation['contribution_snapshot_digest'] == snapshot.digest
    # Reload and view projection use the sealed value even with no installed provider.
    monkeypatch.setattr(contributions, 'assemble_snapshot', lambda *a, **k: pytest.fail('snapshot reassembled'))
    stages = hooks._shared('stages')
    loaded = stages.load_build_state(tmp_path / 'job/h3')
    assert loaded['preparation']['job']['contribution_snapshot']['digest'] == snapshot.digest
    assert stages._sealed_plan(compilation, preparation=loaded['preparation'])['providers'] == plan['providers']
    restored = contributions.snapshot_from_job(loaded['preparation']['job'])
    assert restored.digest == snapshot.digest
    with pytest.raises(TypeError):
        restored.document['providers'][0]['provenance']['version'] = 'changed'
    graph = load_workflow_any(compilation['workflow']['workflow.py']['path']).compile('api', run_inputs=compilation['workflow_inputs'])
    assert any(row['class_type'] == 'MiniMaxH3ReferenceToVideo' for row in graph.values())
    # The preprocessing action creates an ordinary image binding, no fake lever/node.
    assert all(row['class_type'] != 'FixtureConditioning' for row in graph.values())
    assert document['media'][0]['asset'] == 'palette.png'

    state_path = tmp_path / 'job/h3/build-state.json'
    state = json.loads(state_path.read_text())
    state['plan']['providers'][0]['provenance']['version'] = 'changed'
    state_path.write_text(json.dumps(state))
    with pytest.raises(ValueError, match='provider view differs'):
        stages.load_build_state(tmp_path / 'job/h3')


def test_preparation_snapshot_rejects_corruption_before_graph_artifacts(tmp_path):
    from astrid.packs.h3_av.shared.prepare import prepare_request, validate_resolved_job, PreparationError
    from astrid.packs.h3_av.shared.compile import compile_job, CompilationError
    from astrid.packs.h3_av.shared.request import normalize_request

    document = _document(tmp_path / 'request.json')
    prepared = prepare_request(normalize_request(document), asset_map={'palette.png': str(_image(tmp_path / 'palette.png'))},
                               provider_inputs=_inputs())
    prepared['job']['contribution_snapshot']['document']['selected'] = []
    with pytest.raises(PreparationError, match='digest mismatch'):
        validate_resolved_job(prepared)
    with pytest.raises(CompilationError, match='snapshot digest'):
        compile_job(prepared['job'], {key: prepared[key] for key in ('assets', 'occurrence_bindings', 'request_digest')}, tmp_path / 'compile')
    assert not (tmp_path / 'compile').exists()


@pytest.mark.parametrize('failure', ['duplicate', 'version', 'absence', 'conflict', 'requirement', 'admit', 'action', 'feature', 'cost', 'declared_pair'])
def test_injected_provider_refusals_precede_public_graph_compilation(tmp_path, monkeypatch, failure):
    from dataclasses import replace
    from astrid.core.generation import entries
    from astrid.core.generation import engine_facts as host_facts

    provider = _provider()
    injected = _inputs()
    if failure == 'duplicate':
        injected = replace(injected, contributions=(provider, provider))
        expected = 'duplicate contribution id'
    elif failure == 'version':
        injected = replace(injected, contributions=(replace(provider, api=2),))
        expected = 'unsupported H3 contribution API'
    elif failure == 'absence':
        injected = replace(injected, selected=('missing.provider',))
        expected = 'provider is absent'
    elif failure == 'conflict':
        fields = {**dict(provider.fields), 'sockets': ['guider']}
        first = replace(provider, fields=fields)
        other = ProviderContribution('other.guider', 1,
            {'pack': 'other', 'version': '1', 'digest': 'a' * 12}, {**fields, 'actions': []})
        injected = replace(injected, contributions=(first, other), selected=(first.id, other.id))
        expected = 'two guider writers'
    elif failure == 'requirement':
        injected = replace(injected, available_requirements=())
        expected = 'requirement is missing'
    elif failure == 'admit':
        injected = replace(injected, contributions=(replace(provider, admit=lambda facts: 'fixture admission refused'),))
        expected = 'admit refused: fixture admission refused'
    elif failure == 'feature':
        fields = {**dict(provider.fields), 'footprint': {**dict(provider.fields['footprint']), 'refuses': ['kind=reference']}}
        injected = replace(injected, contributions=(replace(provider, fields=fields),))
        expected = 'declared footprint refusal'
    elif failure == 'declared_pair':
        from tests.packs.h3_av.test_provider_conflicts import _pair
        from tests.packs.h3_av.test_provider_contributions import fixture
        from astrid.packs.h3_av.shared.contributions import thaw
        contribution = fixture()
        fields = thaw(contribution.fields)
        fields['capabilities']['fixture.tint']['conflicts'] = [_pair(['kind=prompt', 'kind=fixture.tint'])]
        contribution = replace(contribution, fields=fields)
        injected = ProviderInputs(contributions=(contribution,), used_kinds=('fixture.tint',),
            admitted_actions=('fixture.palette',), available_requirements=('fixture.palette',))
        expected = 'kind=fixture.tint and kind=prompt: fixture combinations are incompatible'
    elif failure == 'cost':
        from tests.packs.h3_av.test_provider_contributions import fixture
        from astrid.packs.h3_av.shared.contributions import thaw
        contribution = fixture()
        fields = thaw(contribution.fields)
        fields['footprint']['cost'] = 3
        contribution = replace(contribution, fields=fields)
        injected = ProviderInputs(contributions=(contribution,), used_kinds=('fixture.tint',),
            admitted_actions=('fixture.palette',), available_requirements=('fixture.palette',))
        expected = 'evaluations per step exceed aggregate cost limit'
    else:
        injected = replace(injected, admitted_actions=())
        expected = 'preprocessing action is absent or unadmitted'
    engine = _engine(monkeypatch, injected)
    monkeypatch.setattr(host_facts, 'comfyui_facts', lambda: engine)
    import astrid.packs.vibecomfy.extensions  # noqa: F401
    entry = entries.find_entry('h3')
    hook = entries.entry_hooks(entry)['build']
    compiler = hook.__globals__['_shared']('compile')
    monkeypatch.setattr(compiler, 'compile_preparation', lambda *a, **k: pytest.fail('provider refusal reached graph compilation'))
    path = tmp_path / 'request.json'
    _document(path)
    image = _image(tmp_path / 'palette.png')
    with pytest.raises(ValueError, match=expected):
        entries.build_entry(entry, {'request': str(path), 'asset_map': {'palette.png': str(image)}}, tmp_path / 'public-job')
    assert not list((tmp_path / 'public-job').rglob('workflow.py'))


def test_provider_absence_leaves_native_graph_and_requirements_unchanged(tmp_path):
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.compile import compile_preparation
    from astrid.packs.h3_av.shared.request import normalize_request
    from vibecomfy.cli_loader import load_workflow_any

    document = _document(tmp_path / 'request.json')
    files = {'palette.png': str(_image(tmp_path / 'palette.png'))}
    outputs = []
    for name, injected in [('base', ProviderInputs()), ('provider', _inputs())]:
        prepared = prepare_request(normalize_request(document), asset_map=files, provider_inputs=injected)
        compiled = compile_preparation(prepared, out_dir=tmp_path / name)
        graph = load_workflow_any(compiled['workflow']['workflow.py']['path']).compile('api', run_inputs=compiled['workflow_inputs'])
        outputs.append((graph, compiled, prepared))
    assert outputs[0][0] == outputs[1][0]
    assert outputs[0][1]['provider_requirements']['nodes'] == outputs[1][1]['provider_requirements']['nodes']
    assert outputs[0][1]['provider_requirements']['models'] == outputs[1][1]['provider_requirements']['models']
    assert outputs[0][2]['job']['contribution_snapshot']['document']['capabilities'] == outputs[1][2]['job']['contribution_snapshot']['document']['capabilities']


def test_post_admission_branch_change_refuses_exactly_before_compile(tmp_path):
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.compile import compile_job, CompilationError
    from astrid.packs.h3_av.shared.request import normalize_request

    document = _document(tmp_path / 'request.json')
    prepared = prepare_request(normalize_request(document), asset_map={'palette.png': str(_image(tmp_path / 'palette.png'))})
    prepared['job']['branches'] = [{'id': 'first', 'encoder': 'FirstFrame'}]
    with pytest.raises(CompilationError) as error:
        compile_job(prepared['job'], {key: prepared[key] for key in ('assets', 'occurrence_bindings', 'request_digest')}, tmp_path / 'refused')
    assert str(error.value) == 'resolved job does not match its admitted contribution snapshot'
    assert not (tmp_path / 'refused').exists()


def test_shared_action_discovery_preserves_every_admitted_provider_identity():
    from dataclasses import replace
    from astrid.packs.h3_av.shared.contributions import assemble_snapshot
    from astrid.packs.h3_av.shared.generation import LIMITS, describe_capabilities

    first = _provider()
    second = replace(first, id='fixture.second')
    snapshot = assemble_snapshot(LIMITS, [second, first], admitted_actions=['fixture.make_palette'])
    description = describe_capabilities(snapshot)
    assert [row['id'] for row in description['preprocessing_actions']['fixture.make_palette']['providers']] == ['fixture.palette', 'fixture.second']


@pytest.mark.parametrize('case', ['source-free', 'adapter', 'continuation', 'character-swap'])
def test_native_snapshot_pins_equal_exact_emitted_graph_inventory(tmp_path, case):
    from astrid.packs.h3_av.shared.prepare import prepare_request
    from astrid.packs.h3_av.shared.compile import compile_preparation
    from astrid.packs.h3_av.shared.request import normalize_request
    from astrid.packs.h3_av.shared.generation import CHARACTER_SWAP_FILENAME, CHARACTER_SWAP_SIZE_BYTES
    from tests.packs.h3_av.test_character_swap import _files, _request
    from vibecomfy.cli_loader import load_workflow_any

    if case in ('source-free', 'adapter'):
        document = _document(tmp_path / 'request.json')
        document['settings']['turbo']['enabled'] = case == 'adapter'
        files = {'palette.png': str(_image(tmp_path / 'palette.png'))}
    elif case == 'character-swap':
        document = _request(source=False, adapter=True, turbo=False)
        files = {key: str(path) for key, path in _files(tmp_path).items()}
    else:
        from tests.packs.h3_av.test_remote_prepared_source_handoff import _source
        source = tmp_path / 'continuation-source.mp4'
        _source(source)
        files = {'baseline.mp4': str(source)}
        document = {'version': 2, 'prompt': 'Continue the scene.', 'duration': 2, 'continuation': True,
                    'media': [{'asset': 'baseline.mp4', 'role': 'timeline', 'modality': 'video',
                               'at': {'frame': 0}, 'range': [0, 1.75]}]}
    prepared = prepare_request(normalize_request(document), asset_map=files, out_dir=tmp_path / 'prepare')
    compiled = compile_preparation(prepared, out_dir=tmp_path / 'compiled')
    graph = load_workflow_any(compiled['workflow']['workflow.py']['path'])
    declared = prepared['job']['contribution_snapshot']['document']['model_requirements']
    def node_pins(rows):
        grouped = {}
        for row in rows:
            key = (row.get('repository', row.get('url')), row['commit'])
            grouped.setdefault(key, set()).update(row['classes'])
        return {key: sorted(classes) for key, classes in grouped.items()}
    graph_nodes = graph.metadata['requirements'].get('custom_node_refs')
    if graph_nodes is None:
        graph_nodes = [{'repository': row['url'], 'commit': row['commit'], 'classes': row['classes_used']}
                       for row in graph.metadata['custom_node_packs'].values()]
    assert node_pins(prepared['job']['contribution_snapshot']['document']['node_requirements']) == node_pins(graph_nodes)
    assert sorted(declared, key=lambda row: row['name']) == sorted(graph.metadata['model_assets'], key=lambda row: row['name'])
    assert sorted(declared, key=lambda row: row['name']) == sorted(graph.requirements.models, key=lambda row: row['name'])
    expected_pins = json.loads((ROOT / 'tests/fixtures/h3_provider/native-model-pins.json').read_text())[case]
    assert sorted(declared, key=lambda row: row['name']) == expected_pins
    names = {row['name'] for row in declared}
    base = {'minimax_h3_ref2va_pruned_int8_convrot.safetensors', 'qwen3vl_32b_minimax_h3_int8_convrot.safetensors',
            'minimax_h3_video_vae_int8_convrot.safetensors', 'minimax_h3_audio_vae_fp32.safetensors'}
    if case == 'adapter':
        assert names == base | {'pika_h3_flex_turbo_8step_hd_ref2va.safetensors'}
    elif case == 'character-swap':
        assert names == base | {CHARACTER_SWAP_FILENAME}
        assert next(row['size_bytes'] for row in declared if row['name'] == CHARACTER_SWAP_FILENAME) == CHARACTER_SWAP_SIZE_BYTES == 155110320
    elif case == 'source-free':
        assert names == base
    else:
        assert names == base | {'pika_h3_flex_turbo_8step_hd_ref2va.safetensors'}


def test_character_swap_size_allows_real_managed_public_dry_run(tmp_path, monkeypatch):
    from astrid.core.generation import entries
    from astrid.sdk.generation import generate
    from tests.packs.h3_av.test_character_swap import _files, _request
    from astrid.packs.h3_av.shared.generation import CHARACTER_SWAP_FILENAME, CHARACTER_SWAP_SHA256

    document = _request(source=False, adapter=True, turbo=False)
    path = tmp_path / 'character-request.json'
    path.write_text(json.dumps(document))
    files = {key: str(value) for key, value in _files(tmp_path).items()}
    observed = {}
    real_build = entries.build_entry
    def capture(*args, **kwargs):
        built = real_build(*args, **kwargs)
        observed['model_pins'] = built['plan']['resolved_job']['contribution_snapshot']['document']['model_requirements']
        return built
    monkeypatch.setattr(entries, 'build_entry', capture)
    result = generate.video(entry='h3', placement='runpod', dry_run=True, request=str(path), asset_map=files)
    assert result['status'] == 'ready', result
    asset = next(row for row in observed['model_pins'] if row['name'] == CHARACTER_SWAP_FILENAME)
    assert asset['size_bytes'] == 155110320
    assert asset['sha256'] == CHARACTER_SWAP_SHA256


def test_synthetic_size_uses_validated_fixture_identity_instead_of_production(monkeypatch):
    from astrid.packs.h3_av.shared import generation

    digest = 'b' * 64
    monkeypatch.setenv('ASTRID_H3_T9_MODEL_SUBSTITUTE_PROFILE', '/fixture/profile.json')
    monkeypatch.setattr(generation, '_character_swap_asset_identity', lambda: (digest, 17))
    assert generation.character_swap_asset_size_bytes(digest) == 17
    assert generation.character_swap_asset_size_bytes(digest) != generation.CHARACTER_SWAP_SIZE_BYTES


def test_native_model_selection_reads_only_explicit_inputs(monkeypatch):
    import vibecomfy.templates  # Load the ordinary data class before guarding I/O.
    from astrid.packs.h3_av.shared import generation
    from astrid.core.generation.engine_facts import comfyui_facts

    locks = comfyui_facts().locked_models()
    monkeypatch.setattr(generation, 'facts', lambda: pytest.fail('pure selection read global facts'))
    monkeypatch.setattr(Path, 'read_text', lambda *a, **k: pytest.fail('pure selection read a file'))
    monkeypatch.setattr(Path, 'read_bytes', lambda *a, **k: pytest.fail('pure selection read a file'))
    _, pins = generation.select_native_model_pins(locks, {'model': {'adapters': []}, 'sampling': {'turbo': {'enabled': False}}})
    assert len(pins) == 4


def test_ordinary_preprocessing_action_is_host_admitted_then_bound_to_h3(tmp_path, monkeypatch):
    import shutil
    import sys
    from dataclasses import replace
    from PIL import Image
    from astrid.core.pack.canonical import validate_canonical_pack
    from astrid.core.execution.generic_host import GenericPackHost
    from tests.core.execution.test_generic_host_actions_v3 import FakeRuntime

    monkeypatch.setenv('ASTRID_SOURCE_STATE', str(tmp_path / 'absent-state.json'))
    monkeypatch.delenv('ASTRID_PACKS_PATH', raising=False)
    root = tmp_path / 'fixture'
    shutil.copytree(ROOT / 'tests/fixtures/h3_provider/fixture', root)
    canonical = validate_canonical_pack(root)
    assert canonical.definition.id == 'fixture'
    assert canonical.definition.actions['make_palette']['invocation']['path'] == 'actions/make_palette.py'
    host = GenericPackHost(pack_roots=[root], client=FakeRuntime())
    records = host.discover()
    assert [row.id for row in records] == ['fixture.make_palette']
    definition, admission = host.admit(capability_kind='executor', capability_id=records[0].id)
    provider = _provider(root)
    assert tuple(provider.fields['actions']) == (definition['id'],)
    assert admission['source_digest']
    attempt = tmp_path / 'palette-attempt'
    result = host.invoke_capability(capability_kind='executor', capability_id=definition['id'],
        request={'inputs': {}, 'out': str(attempt / 'outputs'), 'project': 'demo',
                 'project_was_auto_resolved': True, 'python_exec': sys.executable,
                 'verbose': True, 'dry_run': False, 'invocation': 'runtime'},
        attempt=attempt, definition=definition, admission=admission)
    assert result.ok
    assert len(result.outputs) == 1
    assert result.outputs[0]['name'] == 'image'
    image = Path(result.outputs[0]['path'])
    assert image == attempt / 'outputs/palette.png'
    assert image.is_file()
    with Image.open(image) as pixels:
        assert pixels.size == (64, 64)
        assert pixels.getpixel((0, 0)) == (30, 130, 140)
    # The IDs are derived from actual host discovery/admission, never invented
    # by H3. Bind source identity and the ordinary action result explicitly.
    provider = replace(provider, provenance={**provider.provenance, 'source_digest': admission['source_digest']})
    inputs = ProviderInputs(contributions=(provider,), selected=(provider.id,),
        admitted_actions=(definition['id'],),
        available_requirements=tuple(definition['id'] + '.' + row['name'] for row in result.outputs))
    path = tmp_path / 'request.json'
    _document(path)
    hooks = _hooks()
    built = hooks.build({'request': str(path), 'asset_map': {'palette.png': str(image)}}, {},
                        tmp_path / 'h3-after-action', engine=_engine(monkeypatch, inputs))
    selected = next(row for row in built['plan']['providers'] if row['id'] == provider.id)
    assert selected['provenance']['source_digest'] == admission['source_digest']
    assert built['plan']['resolved_job']['conditioning'][0]['asset'] == 'palette.png'
    state = json.loads((tmp_path / 'h3-after-action/h3/build-state.json').read_text())
    assert state['preparation']['occurrence_bindings'][0]['sha256'] == result.outputs[0]['content_hash'].removeprefix('sha256:')
    assert 'reference_0' in built['bindings']
    snapshot = built['plan']['resolved_job']['contribution_snapshot']['document']
    assert snapshot['requirements'] == ['fixture.make_palette.image']
    assert all(node.get('repository') != 'https://example.org/fixture/comfy-nodes.git'
               for node in snapshot['node_requirements'])

    from astrid.packs.h3_av.shared.contributions import thaw
    dangling = thaw(provider.fields)
    dangling['actions'] = ['fixture.missing_action']
    bad_inputs = replace(inputs, contributions=(replace(provider, fields=dangling),))
    monkeypatch.setattr(hooks._shared('compile'), 'compile_preparation',
                        lambda *a, **k: pytest.fail('dangling real-host action reference reached compilation'))
    with pytest.raises(ValueError, match='fixture.palette and fixture.missing_action.*absent or unadmitted'):
        hooks.build({'request': str(path), 'asset_map': {'palette.png': str(image)}}, {},
                    tmp_path / 'missing-host-action', engine=_engine(monkeypatch, bad_inputs))
    assert not list((tmp_path / 'missing-host-action').rglob('workflow.py'))
