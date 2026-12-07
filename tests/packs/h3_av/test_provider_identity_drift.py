"""Frozen admission identities are reconciled before publishing compile claims."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.packs.h3_av.shared import engine_facts, generation
from astrid.packs.h3_av.shared.compile import CompilationError, compile_preparation
from astrid.packs.h3_av.shared.prepare import prepare_request
from astrid.packs.h3_av.shared.request import normalize_request


def _prepared(tmp_path, case, *, silent=False):
    from tests.packs.h3_av.test_provider_snapshot_integration import _document, _image
    if case in ('source-free', 'adapter'):
        document = _document(tmp_path / 'request.json')
        document['settings']['turbo']['enabled'] = case == 'adapter'
        files = {'palette.png': str(_image(tmp_path / 'palette.png'))}
    elif case == 'character-swap':
        from tests.packs.h3_av.test_character_swap import _files, _request
        document = _request(source=False, adapter=True, turbo=False)
        files = {key: str(path) for key, path in _files(tmp_path).items()}
    else:
        from tests.packs.h3_av.test_remote_prepared_source_handoff import _ffmpeg, _source
        source = tmp_path / 'source.mp4'
        if silent:
            _ffmpeg('-f', 'lavfi', '-i', 'testsrc2=size=640x480:rate=24000/1001:duration=3',
                    '-map', '0:v:0', '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-an', str(source))
        else:
            _source(source)
        files = {'baseline.mp4': str(source)}
        document = {'version': 2, 'prompt': 'Continue.', 'duration': 2,
                    'media': [{'asset': 'baseline.mp4', 'role': 'timeline', 'modality': 'video',
                               'at': {'frame': 0}, 'range': [0, 1.75]}]}
    return prepare_request(normalize_request(document), asset_map=files, out_dir=tmp_path / 'prepare')


def _assert_refusal(prepared, tmp_path, kind, claimed, actual):
    with pytest.raises(CompilationError) as error:
        compile_preparation(prepared, out_dir=tmp_path / 'compiled')
    assert str(error.value) == (f'H3 admitted {kind} drift: claimed {json.dumps(claimed, sort_keys=True)}; '
                                f'actual {json.dumps(actual, sort_keys=True)}; prepare the request again')
    assert not (tmp_path / 'compiled/compilation.json').exists()
    assert (tmp_path / 'compiled').is_dir()
    assert list((tmp_path / 'compiled').iterdir()) == []


@pytest.mark.parametrize('case', ['source-free', 'adapter', 'continuation', 'character-swap'])
@pytest.mark.parametrize('field', ['repository', 'revision'])
def test_host_node_drift_refuses_each_native_case(tmp_path, monkeypatch, case, field):
    prepared = _prepared(tmp_path, case)
    host = engine_facts.facts()
    sources = dict(host.custom_node_sources())
    key = 'ComfyUI-H3-Motion-Context-MultiRef'
    old = sources[key]
    sources[key] = replace(old, **{field: '1' * 40 if field == 'revision' else 'https://example.org/drift.git'})
    monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(**{**vars(host), 'custom_node_sources': lambda: sources}))
    _assert_refusal(prepared, tmp_path, 'custom node sources',
        [{'repository': old.repository, 'commit': old.revision}],
        [{'repository': sources[key].repository, 'commit': sources[key].revision}])


def test_worker_pin_drift_refuses_before_graph(tmp_path, monkeypatch):
    prepared = _prepared(tmp_path, 'source-free')
    host = engine_facts.facts()
    claimed = generation.native_runtime_requirements()
    monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(**{**vars(host), 'comfy_commit': lambda: '1' * 40}))
    _assert_refusal(prepared, tmp_path, 'worker pins', claimed, {**claimed, 'comfy_commit': '1' * 40})


@pytest.mark.parametrize('case', ['source-free', 'adapter', 'continuation', 'character-swap'])
def test_model_lock_drift_refuses_each_native_case(tmp_path, monkeypatch, case):
    prepared = _prepared(tmp_path, case)
    host = engine_facts.facts()
    locks = dict(host.locked_models())
    destination = next(name for name in locks if 'minimax_h3_ref2va_pruned' in name)
    locks[destination] = replace(locks[destination], sha256='1' * 64)
    monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(**{**vars(host), 'locked_models': lambda: locks}))
    native = next(row['fields'] for row in prepared['job']['contribution_snapshot']['document']['providers']
                  if row['id'] == 'h3_av.settings')
    claimed = native['host_lock_identity']
    actual = deepcopy(claimed)
    actual[destination]['sha256'] = '1' * 64
    _assert_refusal(prepared, tmp_path, 'host lock identity', claimed, actual)


def test_adapter_asset_drift_refuses_before_graph(tmp_path, monkeypatch):
    prepared = _prepared(tmp_path, 'character-swap')
    monkeypatch.setenv('ASTRID_H3_T9_MODEL_SUBSTITUTE_PROFILE', '/fixture/profile.json')
    monkeypatch.setattr(generation, '_character_swap_asset_identity', lambda: ('b' * 64, 17))
    claimed = prepared['job']['contribution_snapshot']['document']['model_requirements']
    actual = deepcopy(claimed)
    next(row for row in actual if row['name'] == generation.CHARACTER_SWAP_FILENAME).update(sha256='b' * 64, size_bytes=17)
    _assert_refusal(prepared, tmp_path, 'model pins', claimed, actual)


@pytest.mark.parametrize('case', ['source-free', 'continuation'])
@pytest.mark.parametrize('missing', [False, True])
def test_workflow_source_bytes_drift_refuses_before_loading(tmp_path, monkeypatch, case, missing):
    prepared = _prepared(tmp_path, case, silent=case == 'continuation')
    native = next(row['fields'] for row in prepared['job']['contribution_snapshot']['document']['providers']
                  if row['id'] == 'h3_av.settings')
    claimed = native['workflow_sources']
    relative = ('shared/compile.py' if case == 'continuation' else 'shared/generation.py')
    target = Path(generation.__file__).resolve().parents[1] / relative
    read_bytes = Path.read_bytes
    def changed_bytes(path):
        if path == target:
            if missing:
                raise FileNotFoundError(path)
            return b'drift'
        return read_bytes(path)
    monkeypatch.setattr(Path, 'read_bytes', changed_bytes)
    import hashlib
    _assert_refusal(prepared, tmp_path, 'workflow sources', claimed,
                    {**claimed, relative: None if missing else hashlib.sha256(b'drift').hexdigest()})


@pytest.mark.parametrize('identity', ['node repository', 'node revision', 'node class', 'model digest', 'worker pin'])
def test_emitted_graph_drift_cannot_republish_old_claim(tmp_path, monkeypatch, identity):
    prepared = _prepared(tmp_path, 'source-free')
    build = generation.build_generation_workflow
    expected = {}
    def changed(inputs):
        graph = build(inputs)
        if identity in ('node repository', 'node revision'):
            expected['kind'] = 'native node references'
            expected['claimed'] = sorted([{'repository': row['url'], 'commit': row['commit'], 'classes': sorted(row['classes'])}
                for row in graph.requirements.custom_node_refs], key=lambda row: (row['repository'], row['commit']))
        elif identity == 'node class':
            expected['kind'] = 'native node usage'
            expected['claimed'] = sorted({name for row in graph.requirements.custom_node_refs for name in row['classes']})
            expected['actual'] = [name for name in expected['claimed'] if name != 'MiniMaxH3AudioVAECompatibility']
        elif identity == 'model digest':
            expected['kind'] = 'graph model pins'
            expected['claimed'] = deepcopy(sorted(graph.requirements.models, key=lambda row: row['name']))
        else:
            expected['kind'] = 'graph worker pins'
            expected['claimed'] = graph.requirements.runtime.to_dict()
        if identity.startswith('node '):
            row = graph.requirements.custom_node_refs[0]
            if identity == 'node repository':
                row['url'] = 'https://example.org/graph.git'
            elif identity == 'node revision':
                row['commit'] = '1' * 40
            else:
                node = next(node for node in graph.nodes.values() if node.class_type == 'MiniMaxH3AudioVAECompatibility')
                node.class_type = 'ChangedCompatibility'
        elif identity == 'model digest':
            graph.requirements.models[0]['sha256'] = '1' * 64
        else:
            graph.requirements.runtime = replace(graph.requirements.runtime, comfy_commit='1' * 40)
        if identity in ('node repository', 'node revision'):
            expected['actual'] = sorted([{'repository': row['url'], 'commit': row['commit'], 'classes': sorted(row['classes'])}
                for row in graph.requirements.custom_node_refs], key=lambda row: (row['repository'], row['commit']))
        elif identity == 'model digest':
            expected['actual'] = deepcopy(sorted(graph.requirements.models, key=lambda row: row['name']))
        elif identity == 'worker pin':
            expected['actual'] = graph.requirements.runtime.to_dict()
        return graph
    monkeypatch.setattr(generation, 'build_generation_workflow', changed)
    with pytest.raises(CompilationError) as error:
        compile_preparation(prepared, out_dir=tmp_path / 'compiled')
    assert str(error.value) == (f"H3 admitted {expected['kind']} drift: claimed {json.dumps(expected['claimed'], sort_keys=True)}; "
                                f"actual {json.dumps(expected['actual'], sort_keys=True)}; prepare the request again")
    path = tmp_path / 'compiled/compilation.json'
    if path.exists():
        assert 'providers' not in json.loads(path.read_text())


@pytest.mark.parametrize('missing_base', [False, True])
def test_prefix_continuation_pins_host_locked_models_and_refuses_absent_entries(tmp_path, monkeypatch, missing_base):
    """A silent prefix compiles natively, so its models carry host lock pins.

    The retired captured graph kept null model sizes and admitted a base model
    absent from the host lock; the native selection refuses that absence.
    """
    host = engine_facts.facts()
    locks = dict(host.locked_models())
    destination = next(name for name in locks if 'minimax_h3_ref2va_pruned' in name)
    if missing_base:
        del locks[destination]
        monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(**{**vars(host), 'locked_models': lambda: locks}))
        with pytest.raises(ValueError, match=f'H3 model lock is missing destination: {destination}'):
            _prepared(tmp_path, 'continuation', silent=True)
        return
    prepared = _prepared(tmp_path, 'continuation', silent=True)
    document = prepared['job']['contribution_snapshot']['document']
    native = next(row['fields'] for row in document['providers'] if row['id'] == 'h3_av.settings')
    selected = {f"{row['subdir']}/{row['name']}" for row in document['model_requirements']}
    assert set(native['host_lock_identity']) == selected
    assert native['host_lock_identity'][destination] is not None
    base = next(row for row in document['model_requirements'] if row['name'] == Path(destination).name)
    assert base['sha256'] == locks[destination].sha256.removeprefix('sha256:')
    assert base['size_bytes'] == locks[destination].bytes
    compiled = compile_preparation(prepared, out_dir=tmp_path / 'compiled')
    assert compiled['provider_requirements']['models'] == document['model_requirements']


def _inventory_prepared(tmp_path, case):
    if case in ('source-free', 'adapter', 'continuation', 'character-swap'):
        return _prepared(tmp_path, case)
    from PIL import Image
    if case in ('still', 'still-speaker'):
        Image.new('RGB', (64, 64), 'yellow').save(tmp_path / 'still.png')
        media = [{'asset': 'still.png', 'role': 'timeline', 'modality': 'image', 'at': {'frame': 0}}]
        files = {'still.png': str(tmp_path / 'still.png')}
        if case == 'still-speaker':
            from tests.packs.h3_av.test_remote_prepared_source_handoff import _source
            _source(tmp_path / 'speaker.mp4')
            media.append({'asset': 'speaker.mp4', 'role': 'reference', 'modality': 'video',
                          'range': [0, 3], 'audio': True})
            files['speaker.mp4'] = str(tmp_path / 'speaker.mp4')
    else:
        from tests.packs.h3_av.test_remote_prepared_source_handoff import _ffmpeg
        _ffmpeg('-f', 'lavfi', '-i', 'color=s=64x64:r=24:d=1',
                '-f', 'lavfi', '-i', 'sine=sample_rate=48000:duration=1',
                '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
                '-shortest', tmp_path / 'source.mp4')
        media = [{'asset': 'source.mp4', 'role': 'timeline', 'modality': 'video',
                  'at': {'frame': 0}, 'range': [0, 1],
                  'edit': [{'stream': 'video', 'during': [0, 1]}]}]
        if case == 'joint-audio':
            media[0]['edit'].append({'stream': 'audio', 'during': [0, 1]})
        files = {'source.mp4': str(tmp_path / 'source.mp4')}
    return prepare_request(normalize_request({'version': 2, 'duration': 1,
        'prompt': 'Animate.', 'output': {'size': [64, 64]}, 'media': media}), asset_map=files)


@pytest.mark.parametrize('case', ['still', 'still-speaker', 'temporal', 'joint-audio', 'source-free', 'adapter', 'continuation', 'character-swap'])
def test_admitted_native_inventory_matches_emitted_graph(tmp_path, case):
    from vibecomfy.cli_loader import load_workflow_any
    from astrid.packs.h3_av.shared.compile import _node_identities
    prepared = _inventory_prepared(tmp_path, case)
    snapshot = prepared['job']['contribution_snapshot']['document']
    compiled = compile_preparation(prepared, out_dir=tmp_path / 'compiled')
    graph = load_workflow_any(compiled['workflow']['workflow.py']['path'])
    nodes = graph.requirements.custom_node_refs or graph.metadata['requirements'].get('custom_node_refs')
    if nodes is None:
        nodes = graph.metadata.get('custom_node_packs', {}).values()
    assert _node_identities(snapshot['node_requirements']) == _node_identities(nodes)
    declared = {name for row in snapshot['node_requirements'] for name in row['classes']}
    assert declared <= {node.class_type for node in graph.nodes.values()}
    assert compiled['provider_requirements']['nodes'] == snapshot['node_requirements']
    if case in ('still', 'still-speaker'):
        assert prepared['job']['grants'] == []
        assert 'edit' not in snapshot['used_kinds']
        assert {'H3V2VGranularFractionalDenoise', 'MiniMaxH3SetAVNoiseMask'} <= declared


@pytest.mark.parametrize('case', ['still', 'temporal', 'joint-audio'])
def test_implicit_source_node_revision_drift_refuses(tmp_path, monkeypatch, case):
    prepared = _inventory_prepared(tmp_path, case)
    host = engine_facts.facts()
    sources = dict(host.custom_node_sources())
    key = 'ComfyUI-H3-Motion-Context-MultiRef'
    old = sources[key]
    sources[key] = replace(old, revision='1' * 40)
    monkeypatch.setattr(engine_facts, '_FACTS', SimpleNamespace(**{**vars(host), 'custom_node_sources': lambda: sources}))
    _assert_refusal(prepared, tmp_path, 'custom node sources',
        [{'repository': old.repository, 'commit': old.revision}],
        [{'repository': old.repository, 'commit': '1' * 40}])
