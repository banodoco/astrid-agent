"""Offline Agent writer, checkout and App parser/loader conformance tests."""
import json
import os
import subprocess
import socket
import pytest
from argparse import Namespace
from pathlib import Path

from astrid.packs.timeline import cli_working
from astrid.sdk.timeline import words
from astrid.sdk.timeline_checkout import Checkout
from tests.sdk.test_timeline_transcript_refresh import MEDIA_A, _bundle, _clip, _stored
from tests.editing_conformance.app_open.expectations import json_equal

pytestmark = pytest.mark.app_checkout

APP = Path(os.environ.get('ASTRID_APP_ROOT') or Path(__file__).resolve().parents[3] / 'astrid-app')
BRIDGE = Path(__file__).parent / 'app_open' / 'open-bundle.mts'


@pytest.fixture(autouse=True)
def network_and_preflight(monkeypatch):
    from tests.editing_conformance.app_open.preflight import check
    check(APP)
    old_connect = socket.socket.connect
    old_connect_ex = socket.socket.connect_ex
    old_sendto = socket.socket.sendto
    old_sendmsg = socket.socket.sendmsg
    def connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError('app-open network denied')
        return old_connect(sock, address)
    def connect_ex(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError('app-open network denied')
        return old_connect_ex(sock, address)
    def sendto(sock, *args):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError('app-open network denied')
        return old_sendto(sock, *args)
    def sendmsg(sock, *args):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError('app-open network denied')
        return old_sendmsg(sock, *args)
    def deny_dns(*args, **kwargs):
        raise OSError('app-open network denied')
    monkeypatch.setattr(socket.socket, 'connect', connect)
    monkeypatch.setattr(socket.socket, 'connect_ex', connect_ex)
    monkeypatch.setattr(socket.socket, 'sendto', sendto)
    monkeypatch.setattr(socket.socket, 'sendmsg', sendmsg)
    monkeypatch.setattr(socket, 'getaddrinfo', deny_dns)
    guard = BRIDGE.parent
    existing = os.environ.get('PYTHONPATH', '')
    monkeypatch.setenv('PYTHONPATH', str(guard / 'python_guard') + os.pathsep + existing)
    monkeypatch.setenv('NODE_OPTIONS', (os.environ.get('NODE_OPTIONS', '') + ' --require=' + str(guard / 'node-guard.cjs')).strip())


def fixture_stored(media, source, project="p"):
    from astrid.sdk.media_transcript import build_transcript, transcript_document_id
    stored = _stored(media, source, [(0, 0.5, 'fixture')])
    stored['content'] = build_transcript(media, 'seg', 'fixture', [(0, 0.5, 'fixture')], source_id=source)
    stored['document_id'] = transcript_document_id(project, media, source)
    stored['project_id'] = project
    return stored


def read_saved_draft(draft):
    return json.loads(Path(draft).read_text(encoding='utf-8'))


def saved_envelopes(draft):
    """Collect envelopes from the bytes written, including the stored restructure form."""
    saved = read_saved_draft(draft)
    documents = [('', saved)]
    if 'structure_base' in saved:
        from astrid.sdk.timeline_restructure import split
        documents.extend([('structure_base/', saved['structure_base']),
                          ('stored/', split(saved))])
    envelopes = []
    for prefix, document in documents:
        parent = document['parent']
        config = parent['config']
        envelopes.append({'name': prefix + 'parent', 'config': config,
                          'registry': parent.get('registry', {'assets': {}}),
                          'bundle': config.get('bundle')})
        for shot_id, shot in document['shots'].items():
            child = shot['internal_timeline']
            envelopes.append({'name': f'{prefix}shot:{shot_id}', 'config': child,
                              'registry': child.get('registry', {'assets': {}}),
                              'bundle': child.get('bundle')})
    return envelopes


def assert_numeric_slots(value, fields, path='$', *, skip_bundles=False, required=()):
    """Reject JSON booleans and other non-numbers in known numeric slots."""
    if isinstance(value, dict):
        for key, item in value.items():
            here = f'{path}.{key}'
            if (skip_bundles and key == 'bundle') or key == 'params':
                continue
            if key in fields and (item is not None or key in required):
                assert type(item) in (int, float), f'{here}: expected number, got {item!r}'
            else:
                assert_numeric_slots(item, fields, here, skip_bundles=skip_bundles)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            assert_numeric_slots(item, fields, f'{path}[{index}]', skip_bundles=skip_bundles)


def audit_config_numbers(config, path):
    for index, clip in enumerate(config.get('clips', [])):
        # These are clip geometry, not the word-expression strings in app metadata.
        assert_numeric_slots({k: v for k, v in clip.items() if k in
                              ('at', 'from', 'to', 'hold', 'start', 'end', 'duration', 'speed', 'volume', 'opacity', 'clip_order')},
                             {'at', 'from', 'to', 'hold', 'start', 'end', 'duration', 'speed', 'volume', 'opacity', 'clip_order'},
                             f'{path}.clips[{index}]', required={'at'})
        astrid = (clip.get('app') or {}).get('astrid') or {}
        for key in ('for', 'sequence_index'):
            if key in astrid and astrid[key] is not None and not isinstance(astrid[key], str):
                assert_numeric_slots({key: astrid[key]}, {key}, f'{path}.clips[{index}].app.astrid')
    for index, track in enumerate(config.get('tracks', [])):
        assert_numeric_slots({k: v for k, v in track.items() if k in ('order', 'clipOrder') and not isinstance(v, list)},
                             {'order', 'clipOrder'}, f'{path}.tracks[{index}]')
    output = config.get('output', {})
    if isinstance(output, dict):
        assert_numeric_slots({k: v for k, v in output.items() if k in ('width', 'height')},
                             {'width', 'height'}, f'{path}.output')
        fps = output.get('fps')
        if isinstance(fps, dict):
            assert_numeric_slots(fps, {'numerator', 'denominator'}, f'{path}.output.fps')
        elif 'fps' in output:
            assert_numeric_slots({'fps': fps}, {'fps'}, f'{path}.output', required={'fps'})


def audit_saved_numbers(draft, envelopes):
    saved = read_saved_draft(draft)
    # Milliseconds and numeric timing metadata in the saved draft, including
    # retained shots and restructure base; string IDs and word expressions are excluded.
    assert_numeric_slots(saved, {'schema_version', 'start', 'end', 'duration', 'start_ms', 'end_ms', 'duration_ms',
                                  'at_ms', 'from_ms', 'to_ms'}, '$draft', skip_bundles=True)
    assert_numeric_slots(saved.get('source_mapping', {}).get('pinned_documents', []),
                         {'start', 'end', 'duration', 'start_ms', 'end_ms', 'duration_ms', 'byte_size'},
                         '$draft.source_mapping.pinned_documents')
    def visit_clips(value, path='$draft'):
        if isinstance(value, dict):
            if isinstance(value.get('clips'), list):
                audit_config_numbers(value, path)
            for key, item in value.items():
                if key != 'bundle':
                    visit_clips(item, f'{path}.{key}')
        elif isinstance(value, list):
            for index, item in enumerate(value):
                visit_clips(item, f'{path}[{index}]')
    visit_clips(saved)
    for envelope in envelopes:
        audit_config_numbers(envelope['config'], envelope['name'])
        bundle = envelope.get('bundle')
        if bundle is not None:
            path = envelope['name'] + '.bundle'
            assert_numeric_slots({'schema_version': bundle.get('schema_version')}, {'schema_version'}, path)
            for schema_ref, items in bundle.get('itemsBySchemaRef', {}).items():
                for index, item in enumerate(items):
                    assert_numeric_slots(item.get('extent', {}), {'start', 'end'},
                                         f'{path}.itemsBySchemaRef[{schema_ref!r}][{index}].extent')


def audit_action_numbers(loaded):
    for row in loaded['rows']:
        for action in row['actions']:
            for key in ('start', 'end'):
                assert key in action and type(action[key]) in (int, float), (
                    f"action {action.get('id')!r}.{key}: expected number, got {action.get(key)!r}")
            assert_numeric_slots(action, {'start', 'end', 'at', 'from', 'to', 'hold', 'duration'}, 'action')


def open_bundle(path=None, draft=None):
    envelopes = saved_envelopes(draft) if draft is not None else []
    if draft is not None:
        audit_saved_numbers(draft, envelopes)
    if path is not None:
        seed = json.loads(Path(path).read_text())
        audit_config_numbers(seed.get('config', {}), 'seed')
        assert_numeric_slots(seed.get('registry', {}), {'duration', 'start', 'end'}, 'seed.registry')
    env = dict(os.environ, TSX_TSCONFIG_PATH=str(APP / 'tsconfig.json'))
    command = [os.environ['ASTRID_APP_NODE'], str(APP / 'node_modules/.bin/tsx'), str(BRIDGE)]
    if path is not None:
        command.append(str(path))
    result = subprocess.run(command, cwd=APP, env=env, text=True, capture_output=True,
                            input=json.dumps(envelopes))
    if result.returncode == 0 and result.stdout.strip():
        audit_action_numbers(json.loads(result.stdout))
    return result


def test_numeric_guard_rejects_boolean_substitutions():
    import copy
    config = {'clips': [{'id': 'bed', 'from': 0}, {'id': 'inside', 'hold': 1},
                        {'id': 'vo2', 'from': 0}, {'id': 'video', 'at': 1}]}
    audit_config_numbers(config, 'control')
    for index, field in ((0, 'from'), (1, 'hold'), (2, 'from'), (3, 'at'), (3, 'at')):
        corrupted = copy.deepcopy(config)
        corrupted['clips'][index][field] = bool(config['clips'][index][field])
        with pytest.raises(AssertionError, match='expected number'):
            audit_config_numbers(corrupted, 'control')
    with pytest.raises(AssertionError, match='expected number'):
        assert_numeric_slots({'content': {'segments': [{'start': False}]}}, {'start', 'end'}, 'pin')
    for field in ('start', 'end'):
        action = {'id': 'video', 'start': 1, 'end': 2}
        action[field] = True
        with pytest.raises(AssertionError, match='expected number'):
            audit_action_numbers({'rows': [{'actions': [action]}]})
    audit_action_numbers({'rows': [{'actions': [{'id': 'video', 'start': 1, 'end': 2.0}]}]})



def test_typed_item_payload_accepts_arbitrary_data(tmp_path):
    from tests.editing_conformance.app_open.fixture_recipe import build
    checkout = build(tmp_path)
    item = {'id': 'caption-1', 'shape': 'interval', 'domain': 'source_seconds',
            'extent': {'start': 0, 'end': 1}, 'schemaRef': 'captions/v1',
            'payload': {'start': 'opening words', 'end': 'closing words', 'start_ms': 'verbatim source value', 'clips': [{'from': 'left'}]},
            'sourceArtifactRef': {'assetId': 'audio'},
            'provenance': {'adapterId': 'review', 'adapterVersion': '1'}}
    checkout.bundle['parent']['config']['bundle']['itemsBySchemaRef'] = {'captions/v1': [item]}
    checkout.save(quiet=True)  # The save hook opens parent and children in the App.
    saved = read_saved_draft(checkout.path)
    assert json_equal(saved['parent']['config']['bundle']['itemsBySchemaRef']['captions/v1'][0], item)
    for field in ('start', 'end'):
        saved['parent']['config']['bundle']['itemsBySchemaRef']['captions/v1'][0]['extent'][field] = True
        bad = tmp_path / f'bad-extent-{field}.json'
        bad.write_text(json.dumps(saved))
        with pytest.raises(AssertionError, match='expected number'):
            open_bundle(draft=bad)
        saved['parent']['config']['bundle']['itemsBySchemaRef']['captions/v1'][0]['extent'][field] = item['extent'][field]

def test_assertion_helpers_use_strict_json_equality():
    # Helper assertions comparing draft subscripts must use json_equal. Filters
    # selecting string IDs and the comparator's own implementation are separate.
    import ast
    module = ast.parse(Path(__file__).read_text())
    for function in (n for n in module.body if isinstance(n, ast.FunctionDef)
                     and n.name.startswith('assert_')):
        for assertion in (n for n in ast.walk(function) if isinstance(n, ast.Assert)):
            for node in ast.walk(assertion.test):
                if isinstance(node, ast.Compare) and any(isinstance(op, (ast.Eq, ast.NotEq)) for op in node.ops):
                    pytest.fail(f'{function.name}:{node.lineno}: use json_equal for JSON values')


class DraftSaveAudit:
    def __init__(self):
        self.writes = 0
        self.checks = 0

    def check(self, draft):
        self.checks += 1
        result = open_bundle(draft=draft)
        assert json_equal(result.returncode, 0), result.stderr

    def verify(self):
        assert json_equal(self.writes, self.checks), (
            f'{self.writes} draft saves but {self.checks} envelope checks')


@pytest.fixture(autouse=True)
def check_every_saved_draft(monkeypatch):
    audit = DraftSaveAudit()
    save_locked = Checkout._save_locked
    restore_draft = Checkout._restore_draft

    def checked_save(checkout, target, **kwargs):
        result = save_locked(checkout, target, **kwargs)
        audit.writes += 1
        audit.check(result)
        return result

    def checked_restore(checkout, *args, **kwargs):
        result = restore_draft(checkout, *args, **kwargs)
        audit.writes += 1
        audit.check(checkout.path)
        return result

    monkeypatch.setattr(Checkout, '_save_locked', checked_save)
    monkeypatch.setattr(Checkout, '_restore_draft', checked_restore)
    yield audit
    audit.verify()


def test_draft_save_audit_detects_missing_check(tmp_path, monkeypatch, check_every_saved_draft):
    from tests.editing_conformance.app_open.fixture_recipe import build
    audit = DraftSaveAudit()
    save_locked = Checkout._save_locked

    def missing_check(checkout, target, **kwargs):
        result = save_locked(checkout, target, **kwargs)
        audit.writes += 1
        return result

    monkeypatch.setattr(Checkout, '_save_locked', missing_check)
    build(tmp_path).save(quiet=True)
    assert json_equal((check_every_saved_draft.writes, check_every_saved_draft.checks), (1, 1))
    with pytest.raises(AssertionError, match='1 draft saves but 0 envelope checks'):
        audit.verify()


def retained_child_state(bundle):
    """The unrelated shot B revision and its parent placement must survive a parent edit."""
    return {
        'shot': bundle['shots']['B'],
        'placements': [row for row in bundle['placements'] if row['shot_id'] == 'B'],
    }


def assert_retained_child_state(checkout, expected):
    assert json_equal(retained_child_state(read_saved_draft(checkout.path)), expected)


def assert_app_actions_on_tracks(loaded, expected_tracks, expected_clips):
    """Check that every authored clip is rendered as an App action on its track."""
    rows = {row['id']: row['actions'] for row in loaded['rows']}
    # Clip track references are authoritative for action presence. Including
    # them independently of track definitions catches a missing track whose
    # clips remain authored against it.
    track_ids = dict.fromkeys([
        *(track['id'] for track in expected_tracks),
        *(clip['track'] for clip in expected_clips),
    ])
    expected_by_track = {
        track_id: [clip['id'] for clip in expected_clips if clip['track'] == track_id]
        for track_id in track_ids
    }
    for track_id, expected_clip_ids in expected_by_track.items():
        assert track_id in rows, f'App did not create a row for track {track_id!r}'
        actual_clip_ids = [action['id'] for action in rows[track_id]]
        assert json_equal(actual_clip_ids, expected_clip_ids), (
            f'App actions on track {track_id!r}: expected {expected_clip_ids!r}, '
            f'got {actual_clip_ids!r}')



def assert_action_interval(loaded, clip_id, start, duration):
    import math
    action = next(a for row in loaded['rows'] for a in row['actions'] if a['id'] == clip_id)
    assert math.isclose(action['start'], start, rel_tol=1e-6, abs_tol=1e-12), f'{clip_id}: action start'
    assert math.isclose(action['end'] - action['start'], duration, rel_tol=1e-6, abs_tol=1e-12), f'{clip_id}: action duration'

def test_saved_refresh_parser_mutations(monkeypatch, tmp_path):
    source = words.default_source_order()[0]
    raw = _bundle({'s1': (MEDIA_A, [_clip('c1', to=4.0)])})
    raw['parent']['config'] = {'bundle': {'schema_version': 1, 'itemsBySchemaRef': {}}}
    working = Checkout(raw, path=tmp_path / 'draft.json')
    stored = {MEDIA_A: {source: _stored(MEDIA_A, source, [(0, 1, 'x')])}}
    monkeypatch.setattr(Checkout, 'open', classmethod(lambda cls, project, ref, client: working))
    monkeypatch.setattr(cli_working, 'working_copy', lambda parsed, create: (working, True))
    monkeypatch.setattr(words, 'load_timeline_transcripts', lambda *args, **kwargs: stored)
    args = Namespace(client=object(), project='p', ref='cut', shot=None, run_missing=False,
                     placement=None, dry_run=False, draft=None, use_source=source, use_document=None)
    assert json_equal(cli_working._cmd_transcripts_refresh(args), 0)
    reloaded = Checkout.load(working.path)
    bundle = reloaded.bundle['parent']['config']['bundle']
    assert json_equal(bundle['transcriptReferences']['associations'][0]['assetId'], 'a')
    seed = {'bundle': bundle}
    path = tmp_path / 'seed.json'
    path.write_text(json.dumps(seed))
    (tmp_path / 'good.json').write_text(json.dumps(seed))
    result = open_bundle(path, working.path)
    assert json_equal(result.returncode, 0), result.stderr
    assert json_equal(json.loads(result.stdout)['transcriptReferences'], bundle['transcriptReferences'])
    del bundle['transcriptReferences']['associations'][0]['assetId']
    (tmp_path / 'missing-asset.json').write_text(json.dumps(seed))
    path.write_text(json.dumps(seed))
    result = open_bundle(path)
    assert result.returncode != 0 and 'assetId' in result.stderr
    print('assetId mutation diagnostic:', result.stderr)
    bundle['transcriptReferences']['associations'][0]['assetId'] = 'a'
    del bundle['schema_version']
    (tmp_path / 'missing-schema.json').write_text(json.dumps(seed))
    path.write_text(json.dumps(seed))
    result = open_bundle(path)
    assert result.returncode != 0 and 'schema_version' in result.stderr
    print('schema mutation diagnostic:', result.stderr)


def test_recipe_saved_provider_has_three_media(tmp_path, monkeypatch):
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path / 'first')
    assert checkout._check_core().valid, checkout._check_core().brief()
    build(tmp_path / 'second')
    first = json.loads((tmp_path / 'first' / 'manifest.json').read_text())
    second = json.loads((tmp_path / 'second' / 'manifest.json').read_text())
    assert json_equal(first['media'], second['media'])
    checkout.clip('video').on(2)
    checkout.save(quiet=True)
    source = words.default_source_order()[0]
    media = checkout.bundle['parent']['registry']['assets']['audio']['media_id']
    stored = {media: {source: fixture_stored(media, source)}}
    monkeypatch.setattr(Checkout, 'open', classmethod(lambda cls, project, ref, client: checkout))
    monkeypatch.setattr(cli_working, 'working_copy', lambda parsed, create: (checkout, True))
    monkeypatch.setattr(words, 'load_timeline_transcripts', lambda *args, **kwargs: stored)
    args = Namespace(client=object(), project='p', ref='cut', shot=None, run_missing=False,
                     placement=None, dry_run=False, draft=None, use_source=source, use_document=None)
    assert json_equal(cli_working._cmd_transcripts_refresh(args), 0)
    parent = Checkout.load(checkout.path).bundle['parent']
    assert parent['config']['bundle']['transcriptReferences']['associations']
    seed = {'config': parent['config'], 'registry': parent['registry'], 'bundle': parent['config']['bundle']}
    path = tmp_path / 'seed.json'
    path.write_text(json.dumps(seed))
    result = open_bundle(path, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    assert json_equal(loaded['clipOrder']['picture'], ['image', 'video'])
    assert json_equal(loaded['clipOrder']['sound'], ['audio'])
    assert json_equal(next(action for row in loaded['rows'] for action in row['actions'] if json_equal(action['id'], 'video'))['start'], 2)


# Golden inputs are real authenticated command-engine examples. These are pure
# engine outputs until a route persists them; no Runtime publication is claimed.

@pytest.mark.parametrize('fixture', [
    'recipe_m2_clip_split.json', 'recipe_m2_clip_trim.json',
    'recipe_m2_clip_add.json', 'recipe_m2_parent_media.json',
])
def test_native_golden_command_round_trip(fixture, tmp_path):
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
    from tests.editing_conformance.fixture_loader import load_fixture

    golden = load_fixture(Path(__file__).parent / 'fixtures' / fixture)
    original = bundle_from_document(golden['input'])
    plan = execute(original, golden['commands'], verified_media=golden.get('verified_media', ()))
    assert json_equal(plan.records, golden['records'])
    document = document_from_bundle(plan.bundle)
    assert json_equal(document, golden['output'])
    path = tmp_path / 'pure-command-output.json'
    path.write_text(json.dumps(document, sort_keys=True))
    assert json_equal(document_from_bundle(bundle_from_document(json.loads(path.read_text()))), document)


@pytest.mark.parametrize('fixture', [
    'recipe_m1_move.json', 'recipe_m1_occurrence.json', 'recipe_m2_shot_set.json',
    'recipe_m2_occurrence_delete.json', 'recipe_m2_occurrence_duplicate.json',
    'recipe_clip_delete.json', 'recipe_m2_scalar_track.json',
    'recipe_m2_scalar_params_object.json', 'recipe_m2_clip_set_element.json',
])
def test_native_bundle_golden(fixture, tmp_path):
    from astrid.sdk.timeline.commands import execute
    from tests.editing_conformance.fixture_loader import load_fixture

    source = Path(__file__).parent / 'fixtures' / fixture
    if fixture == 'recipe_m2_shot_set.json':
        from tests.editing_conformance.test_recipe_shot_set import FIXTURES
        source = FIXTURES / fixture
    golden = load_fixture(source)
    plan = execute(golden['bundle'], [golden['command']],
                   verified_media=golden.get('verified_media', ()),
                   schema_inputs=golden.get('schema_inputs', ()), realm_id='realm')
    assert json_equal(plan.bundle, golden['after_bundle'])
    output = tmp_path / 'pure-bundle.json'
    output.write_text(json.dumps(plan.bundle, sort_keys=True))
    assert json_equal(json.loads(output.read_text()), golden['after_bundle'])


@pytest.mark.parametrize(('fixture', 'case'), [
    ('recipe_m2_occurrence_media.json', 'add'),
    ('recipe_m2_occurrence_media.json', 'swap'),
    ('recipe_m2_placement_create_unplace.json', 'create'),
    ('recipe_m2_placement_create_unplace.json', 'unplace'),
])
def test_native_nested_golden(fixture, case, tmp_path):
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
    from tests.editing_conformance.fixture_loader import load_fixture

    golden = load_fixture(Path(__file__).parent / 'fixtures' / fixture)[case]
    plan = execute(bundle_from_document(golden['input']), golden['commands'],
                   verified_media=golden.get('verified_media', ()))
    assert json_equal(plan.records, golden['records'])
    output = document_from_bundle(plan.bundle)
    assert json_equal(output, golden['output'])
    path = tmp_path / 'pure-command-output.json'
    path.write_text(json.dumps(output, sort_keys=True))
    assert json_equal(document_from_bundle(bundle_from_document(json.loads(path.read_text()))), output)


def test_detached_cli_edit_saved_app_loader(tmp_path):
    from astrid.packs.timeline import cli as timeline_cli
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    checkout.save(quiet=True)
    retained = retained_child_state(read_saved_draft(checkout.path))
    parsed = timeline_cli.build_parser(None).parse_args([
        'edit', '--file', str(checkout.path), '--clip', 'video', '--at', '2'])
    assert json_equal(parsed.handler(parsed), 0)
    assert_retained_child_state(checkout, retained)
    parent = Checkout.load(checkout.path).bundle['parent']
    path = tmp_path / 'provider.json'
    path.write_text(json.dumps({'config': parent['config'], 'registry': parent['registry'],
                                'bundle': parent['config']['bundle']}))
    result = open_bundle(path, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    assert json_equal(next(action for row in loaded['rows'] for action in row['actions'] if json_equal(action['id'], 'video'))['start'], 2)


def test_row3_projection_and_path_diff(tmp_path):
    import sys
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    checkout.clip('video').on(2)
    checkout.save(quiet=True)
    parent = Checkout.load(checkout.path).bundle['parent']
    seed = tmp_path / 'seed.json'
    seed.write_text(json.dumps({'config': parent['config'], 'registry': parent['registry'],
                                'bundle': parent['config']['bundle']}))
    opened = open_bundle(seed, checkout.path)
    assert json_equal(opened.returncode, 0), opened.stderr
    script = BRIDGE.with_name('project-snapshot.mts')
    env = dict(os.environ, TSX_TSCONFIG_PATH=str(APP / 'tsconfig.json'))
    files = []
    for name in ('before-update', 'after-rollback', 'after-re-update'):
        result = subprocess.run([os.environ['ASTRID_APP_NODE'], str(APP / 'node_modules/.bin/tsx'), str(script), str(seed), name,
                                 'a' * 40, 'b' * 40, 'video', '2'],
                                cwd=APP, env=env, text=True, capture_output=True)
        assert json_equal(result.returncode, 0), result.stderr
        doc = json.loads(result.stdout)
        assert json_equal((doc['snapshot'], doc['format_version']), (name, 1))
        target = tmp_path / (name + '.json')
        target.write_text(result.stdout)
        files.append(target)
    diff = BRIDGE.with_name('diff-projections.py')
    result = subprocess.run([sys.executable, str(diff), *map(str, files)], text=True, capture_output=True)
    assert json_equal(result.returncode, 0), result.stderr
    assert all(not rows for rows in json.loads(result.stdout)['differences_from_before_update'].values())
    doc = json.loads(files[1].read_text())
    doc['projection']['clips'][1]['at'] = 3
    files[1].write_text(json.dumps(doc))
    result = subprocess.run([sys.executable, str(diff), *map(str, files)], text=True, capture_output=True)
    assert json_equal(result.returncode, 1)
    assert json_equal(json.loads(result.stdout)['differences_from_before_update']['after-rollback'][0]['path'], '$.clips[1].at')


def test_detached_cli_undo_redo_app_loader(tmp_path, monkeypatch):
    from astrid.packs.timeline import cli as timeline_cli
    from tests.editing_conformance.app_open.fixture_recipe import build

    from astrid.sdk.timeline import store
    from astrid.sdk.timeline._common import TimelineEditError
    monkeypatch.setattr(store, 'drafts_root', lambda: tmp_path)
    checkout = build(tmp_path)
    checkout.save(quiet=True)
    parser = timeline_cli.build_parser(None)
    edit = parser.parse_args(['edit', '--file', str(checkout.path), '--clip', 'video', '--at', '2'])
    assert json_equal(edit.handler(edit), 0)
    monkeypatch.setattr(timeline_cli, '_edit_checkout', lambda parsed: Checkout.load(checkout.path))
    for verb, start in [('undo', 1), ('redo', 2)]:
        parsed = parser.parse_args([verb, '--project', 'p', 'cut'])
        assert json_equal(parsed.handler(parsed), 0)
        Checkout.load(checkout.path).clip('video')
        parent = Checkout.load(checkout.path).bundle['parent']
        missing = read_saved_draft(checkout.path)
        del next(c for c in missing['parent']['clips'] if c['id'] == 'video')['at']
        missing_path = tmp_path / f'{verb}-missing-at.json'
        missing_path.write_text(json.dumps(missing))
        with pytest.raises(TimelineEditError):
            Checkout.load(missing_path).clip('video')
        path = tmp_path / f'{verb}.json'
        path.write_text(json.dumps({'config': parent['config'], 'registry': parent['registry'],
                                    'bundle': parent['config']['bundle']}))
        result = open_bundle(path, checkout.path)
        assert json_equal(result.returncode, 0), result.stderr
        loaded = json.loads(result.stdout)
        assert json_equal(next(action for row in loaded['rows'] for action in row['actions'] if json_equal(action['id'], 'video'))['start'], start)
        # Replay the null in both serialized parent clip lists after each restore.
        corrupt = read_saved_draft(checkout.path)
        for clips in (corrupt['parent']['clips'], corrupt['parent']['config']['clips']):
            next(c for c in clips if c['id'] == 'video')['at'] = None
        corrupt_path = tmp_path / f'{verb}-null.json'
        corrupt_path.write_text(json.dumps(corrupt))
        with pytest.raises(AssertionError, match='expected number'):
            open_bundle(draft=corrupt_path)
        # Check each real restored state through the same open path.
        seed = json.loads(path.read_text())
        next(c for c in seed['config']['clips'] if c['id'] == 'video')['at'] = True
        path.write_text(json.dumps(seed))
        with pytest.raises(AssertionError, match='expected number'):
            open_bundle(path, checkout.path)
        action = next(a for row in loaded['rows'] for a in row['actions'] if a['id'] == 'video')
        action['start'] = True
        with pytest.raises(AssertionError, match='expected number'):
            audit_action_numbers(loaded)


@pytest.mark.parametrize('fixture', ['recipe_parent_media.json', 'recipe_m2_app_clip_scalar_fields.json'])
def test_native_multi_command_golden(fixture, tmp_path):
    from astrid.sdk.timeline.commands import execute
    from tests.editing_conformance.fixture_loader import load_fixture

    golden = load_fixture(Path(__file__).parent / 'fixtures' / fixture)
    plan = execute(golden['bundle'], golden['commands'], verified_media=golden.get('verified_media', ()))
    assert json_equal(plan.bundle, golden['after_bundle'])
    assert json_equal(plan.records, golden['records'])
    path = tmp_path / 'pure-bundle.json'
    path.write_text(json.dumps(plan.bundle, sort_keys=True))
    assert json_equal(json.loads(path.read_text()), golden['after_bundle'])


@pytest.mark.parametrize('index', [0, 1])
def test_native_placement_move_golden(index, tmp_path):
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
    from tests.editing_conformance.fixture_loader import load_fixture

    case = load_fixture(Path(__file__).parent / 'fixtures' / 'recipe_m2_placement.json')['cases'][index]
    plan = execute(bundle_from_document(case['input']), [case['command']])
    assert json_equal(plan.records, case['records'])
    output = document_from_bundle(plan.bundle)
    assert json_equal(output, case['output'])
    path = tmp_path / 'pure-command-output.json'
    path.write_text(json.dumps(output, sort_keys=True))
    assert json_equal(document_from_bundle(bundle_from_document(json.loads(path.read_text()))), output)


def test_native_occurrence_create_and_inverse(tmp_path):
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
    from tests.editing_conformance.test_recipe_m1_commands import inverse
    from tests.editing_conformance.test_recipe_occurrence_create import birth, empty_bundle
    from tests.editing_conformance.test_recipe_occurrence_duplicate import accepted

    original = empty_bundle()
    plan = execute(original, [birth(original, on=1)])
    output = document_from_bundle(plan.bundle)
    path = tmp_path / 'pure-command-output.json'
    path.write_text(json.dumps(output, sort_keys=True))
    reloaded = bundle_from_document(json.loads(path.read_text()))
    undone = inverse(reloaded, accepted(plan.records, original, reloaded))
    assert json_equal(document_from_bundle(undone.bundle, source_bundles=(original, reloaded)), document_from_bundle(original))


def test_native_shot_pool_pure_output(tmp_path):
    from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
    from tests.editing_conformance.test_recipe_m2_shot_pool import build, pool, step

    _, bundle, action, pin, verified = build('add-first')
    command, plan = step(bundle, action, pin, verified)
    assert json_equal(command['op'], 'shot.pool')
    assert pool(plan.bundle)
    output = document_from_bundle(plan.bundle)
    path = tmp_path / 'pure-command-output.json'
    path.write_text(json.dumps(output, sort_keys=True))
    assert json_equal(document_from_bundle(bundle_from_document(json.loads(path.read_text()))), output)


@pytest.mark.parametrize('operation', ['timeline.init', 'occurrence.fork', 'occurrence.place-shared', 'producer.guard', 'text-binding.set'])
def test_native_additional_pure_writers(operation, tmp_path):
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle

    if operation == 'timeline.init':
        from tests.editing_conformance.test_pristine_initialize import CURRENT, batch, empty_document
        original = bundle_from_document(empty_document())
        plan = execute(original, batch(original))
        assert json_equal(plan.records, CURRENT['records'])
    elif operation in ('occurrence.fork', 'occurrence.place-shared'):
        from tests.editing_conformance.test_recipe_occurrence_fork import fork, fork_document
        original = bundle_from_document(fork_document())
        if operation == 'occurrence.fork':
            command = fork(original)
        else:
            from tests.editing_conformance.test_occurrence_shared_d20 import shared
            command = shared(original)
        plan = execute(original, [command])
        assert plan.records[0]['created']
    elif operation == 'producer.guard':
        from astrid.sdk.timeline import build_producer_batch
        from tests.editing_conformance.test_producer_guard import source_bundle
        from tests.editing_conformance.test_settled_proposal_contract import golden, settled_proposal
        original = source_bundle()
        plan = execute(original, build_producer_batch(settled_proposal())['commands'])
        assert json_equal(plan.records[0]['dependencies'], [golden()['dependency']])
        assert json_equal(plan.records[0]['writes'], [])
    else:
        from tests.editing_conformance.test_recipe_text_binding_native import _attach_authenticated_source, apply, bundle, payload
        original = bundle(shared=False)
        payload(original)['text_bindings'] = []
        plan = apply(_attach_authenticated_source(original))
        assert json_equal(plan.commands[0]['op'], operation)
        assert plan.records[0]['writes']
    path = tmp_path / 'pure-bundle.json'
    path.write_text(json.dumps(plan.bundle, sort_keys=True))
    assert json_equal(json.loads(path.read_text()), plan.bundle)


def test_native_doc_patch_pure(tmp_path):
    from astrid.sdk.timeline._command_state import ABSENT
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
    from tests.editing_conformance.test_doc_patch_v2 import bundle, change, patch

    plan = execute(bundle(), [patch(change(['unknown', 'qualifier'], ABSENT, 'fixture'))])
    output = document_from_bundle(plan.bundle)
    assert json_equal(output['parent_revision']['payload']['unknown']['qualifier'], 'fixture')
    path = tmp_path / 'pure-command-output.json'
    path.write_text(json.dumps(output, sort_keys=True))
    assert json_equal(document_from_bundle(bundle_from_document(json.loads(path.read_text()))), output)


def test_native_word_anchor_pure(tmp_path):
    from astrid.sdk.timeline.commands import execute
    from tests.editing_conformance.test_native_word_anchor_vectors import FIXTURE, fixture, vector

    expected = json.loads(FIXTURE.read_text())['a']
    assert json_equal(vector('a'), expected)
    original, _, _ = fixture()
    plan = execute(original, [expected['command']])
    assert json_equal(plan.records, expected['records'])
    assert json_equal(plan.bundle['parent']['clips'][0], expected['clip'])
    path = tmp_path / 'pure-bundle.json'
    path.write_text(json.dumps(plan.bundle, sort_keys=True))
    assert json_equal(json.loads(path.read_text()), plan.bundle)


@pytest.mark.parametrize('operation', ['clip.swap-media', 'clip.duplicate-media'])
def test_native_parent_media_pure(operation, tmp_path):
    from astrid.sdk.timeline._command_state import State
    from astrid.sdk.timeline.commands import execute

    if operation == 'clip.swap-media':
        from astrid.sdk.timeline.native_occurrence_media_commands import capture_parent_swap_media
        from tests.editing_conformance.test_recipe_parent_media import TARGET, parent_input
        bundle, old, new, verified = parent_input()
        command = capture_parent_swap_media(bundle, TARGET, old, new, verified_media=verified)
        ref = TARGET
    else:
        from tests.editing_conformance.test_prepared_video_birth import capture, case
        bundle, old, new, verified = case()
        command = capture(bundle, old, new, verified)
        ref = 'parent/clip:born'
    plan = execute(bundle, [command], verified_media=verified)
    assert json_equal(State(plan.bundle).entity(ref)['asset'], new['asset'])
    path = tmp_path / 'pure-bundle.json'
    path.write_text(json.dumps(plan.bundle, sort_keys=True))
    assert json_equal(json.loads(path.read_text()), plan.bundle)


def test_native_media_admission_dependency_only(tmp_path):
    from astrid.sdk.timeline.commands import execute
    from tests.editing_conformance.test_doc_patch_v2 import bundle

    from tests.sdk.test_timeline_commit_provider_document import MEDIA
    media = MEDIA
    pin = {'media_id': media, 'content_digest': media}
    command = {'schema_version': 1, 'op': 'media.admit', 'version': '1', 'select': None,
               'args': {'inputs': [{'pin': pin}]}}
    original = bundle()
    plan = execute(original, [command], verified_media=[{'object_id': media, 'pin': pin}])
    assert json_equal(plan.bundle, original)
    assert json_equal(plan.records[0]['writes'], [])
    assert json_equal(plan.records[0]['dependencies'][0]['pin'], pin)
    path = tmp_path / 'pure-guard-record.json'
    path.write_text(json.dumps(plan.records, sort_keys=True))
    assert json_equal(json.loads(path.read_text()), plan.records)


def test_native_restore_pure_record(tmp_path):
    from astrid.sdk.timeline.commands import execute
    from tests.editing_conformance.test_doc_patch_v2 import bundle

    original = bundle()
    pin = original['base_parent']
    command = {'schema_version': 1, 'op': 'timeline.restore', 'version': '1', 'select': None,
               'args': {key: pin[key] for key in ('revision_id', 'content_digest')}}
    plan = execute(original, [command], closures={pin['revision_id']: original})
    assert json_equal(plan.records[0]['command']['op'], 'timeline.restore')
    assert plan.records[0]['writes']
    path = tmp_path / 'restore-record.json'
    path.write_text(json.dumps(plan.records, sort_keys=True))
    assert json_equal(json.loads(path.read_text()), plan.records)


def test_detached_cli_apply_sheet_app_loader(tmp_path, monkeypatch):
    from astrid.packs.timeline import cli as timeline_cli
    from astrid.sdk.timeline_sheet import render_sheet
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    checkout.save(quiet=True)
    retained = retained_child_state(read_saved_draft(checkout.path))
    sheet = render_sheet(Checkout.load(checkout.path))
    old = '  1.00   picture  video   media       video'
    new = '  1.00   picture  video   media       video  on c1 +2s'
    assert old in sheet
    sheet_path = tmp_path / 'edit.sheet'
    sheet_path.write_text(sheet.replace(old, new))
    monkeypatch.setattr(timeline_cli, '_edit_checkout', lambda parsed: Checkout.load(checkout.path))
    parsed = timeline_cli.build_parser(None).parse_args(['apply', 'cut', str(sheet_path), '--project', 'p'])
    assert json_equal(parsed.handler(parsed), 0)
    assert_retained_child_state(checkout, retained)
    parent = Checkout.load(checkout.path).bundle['parent']
    seed = tmp_path / 'provider.json'
    seed.write_text(json.dumps({'config': parent['config'], 'registry': parent['registry'],
                                'bundle': parent['config']['bundle']}))
    result = open_bundle(seed, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    assert json_equal(next(action for row in loaded['rows'] for action in row['actions'] if json_equal(action['id'], 'video'))['start'], 2)


def test_cli_checkout_saved_app_loader(tmp_path, monkeypatch):
    import copy
    from astrid.packs.timeline import cli as timeline_cli
    from astrid.sdk.timeline import store
    from tests.editing_conformance.app_open.fixture_recipe import build

    fixture = build(tmp_path / 'fixture')
    monkeypatch.setattr(store, 'drafts_root', lambda: tmp_path / 'drafts')
    monkeypatch.setattr(store, 'resolve_ids', lambda project, timeline, client=None: ('p', 't', 'rev-0'))
    monkeypatch.setattr(store, 'fetch_bundle', lambda project, timeline, revision_id=None, client=None: copy.deepcopy(fixture.bundle))
    parsed = timeline_cli.build_parser(None).parse_args(['checkout', 't', '--project', 'p'])
    assert json_equal(parsed.handler(parsed), 0)
    path = store.draft_path('p', 't')
    parent = Checkout.load(path).bundle['parent']
    seed = tmp_path / 'provider.json'
    seed.write_text(json.dumps({'config': parent['config'], 'registry': parent['registry'],
                                'bundle': parent['config']['bundle']}))
    result = open_bundle(seed, path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    assert json_equal(loaded['clipOrder']['picture'], ['image', 'video'])
    assert json_equal(loaded['clipOrder']['sound'], ['audio'])


def test_detached_cli_trim_app_loader(tmp_path):
    from astrid.packs.timeline import cli as timeline_cli
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    checkout.save(quiet=True)
    retained = retained_child_state(read_saved_draft(checkout.path))
    parsed = timeline_cli.build_parser(None).parse_args([
        'edit', '--file', str(checkout.path), '--clip', 'video', '--trim-in', '0.2', '--trim-out', '0.8'])
    assert json_equal(parsed.handler(parsed), 0)
    assert_retained_child_state(checkout, retained)
    parent = Checkout.load(checkout.path).bundle['parent']
    path = tmp_path / 'provider.json'
    path.write_text(json.dumps({'config': parent['config'], 'registry': parent['registry'],
                                'bundle': parent['config']['bundle']}))
    result = open_bundle(path, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    clip = next(row for row in loaded['config']['clips'] if row['id'] == 'video')
    assert (clip['from'], clip['to']) == pytest.approx((0.2, 0.8))
    assert any(json_equal(action['id'], 'video') for row in loaded['rows'] if json_equal(row['id'], 'picture') for action in row['actions'])


def test_detached_cli_add_media_app_loader(tmp_path, monkeypatch):
    from astrid.packs.timeline import cli as timeline_cli, cli_sweep
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    child = checkout.bundle['shots']['A']['internal_timeline']
    child['tracks'].append({'id': 'sound', 'kind': 'audio'})
    child['registry']['assets']['audio'] = checkout.bundle['parent']['registry']['assets']['audio'].copy()
    child['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
    checkout.save(quiet=True)
    monkeypatch.setattr(timeline_cli, '_edit_checkout', lambda parsed: Checkout.load(checkout.path))
    monkeypatch.setattr(cli_sweep, 'touched_cuts', lambda *args: set())
    monkeypatch.setattr(cli_sweep, 'auto_sweep_after_edit', lambda *args, **kwargs: 0)
    parsed = timeline_cli.build_parser(None).parse_args([
        'edit', 'cut', '--project', 'p', '--add-media', 'audio', '--track', 'sound', '--on', 'c1 +2s', '--id', 'added-audio'])
    assert json_equal(parsed.handler(parsed), 0)
    child = read_saved_draft(checkout.path)['shots']['A']['internal_timeline']
    path = tmp_path / 'provider.json'
    path.write_text(json.dumps({'config': child, 'registry': child['registry'], 'bundle': child['bundle']}))
    result = open_bundle(path, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    assert 'added-audio' in loaded['clipOrder']['sound']
    added, = [clip for clip in loaded['config']['clips'] if clip['id'] == 'added-audio']
    assert json_equal((added['asset'], added['at']), ('audio', 2))
    assert any(json_equal(action['id'], 'added-audio') for row in loaded['rows'] if json_equal(row['id'], 'sound') for action in row['actions'])


def test_detached_cli_add_layer_app_loader(tmp_path, monkeypatch):
    from astrid.packs.timeline import cli as timeline_cli, cli_sweep
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    checkout.bundle['shots']['A']['internal_timeline']['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
    checkout.save(quiet=True)
    monkeypatch.setattr(timeline_cli, '_edit_checkout', lambda parsed: Checkout.load(checkout.path))
    monkeypatch.setattr(cli_sweep, 'touched_cuts', lambda *args: set())
    monkeypatch.setattr(cli_sweep, 'auto_sweep_after_edit', lambda *args, **kwargs: 0)
    parsed = timeline_cli.build_parser(None).parse_args([
        'edit', 'cut', '--project', 'p', '--add-layer', 'type', '--track', 'type',
        '--on', 'c1 +2s', '--id', 'added-layer', '--for', '1', '--set', 'text=hello'])
    assert json_equal(parsed.handler(parsed), 0)
    child = read_saved_draft(checkout.path)['shots']['A']['internal_timeline']
    path = tmp_path / 'provider.json'
    path.write_text(json.dumps({'config': child, 'registry': child['registry'], 'bundle': child['bundle']}))
    result = open_bundle(path, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    assert 'added-layer' in loaded['clipOrder']['type']
    added, = [clip for clip in loaded['config']['clips'] if clip['id'] == 'added-layer']
    assert json_equal((added['clipType'], added['track'], added['at'], added['params']), (
        'am-type', 'type', 2, {'text': 'hello'}))
    assert json_equal(added['app']['astrid']['for'], 1)


@pytest.mark.parametrize(('fps', 'seconds'), [(30, 1 / 30), ({'numerator': 30000, 'denominator': 1001}, 1001 / 30000)])
def test_occurrence_one_frame_integer_milliseconds(fps, seconds):
    from astrid.sdk.timeline._command_state import State
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
    from tests.editing_conformance.test_recipe_occurrence_create import birth, empty_bundle

    original = empty_bundle(fps=fps)
    result = execute(original, [birth(original, on=seconds)])
    reloaded = bundle_from_document(document_from_bundle(result.bundle))
    occurrence = State(reloaded).occurrence('occurrence:first-occurrence')
    value = occurrence['placement']['start_ms']
    assert type(value) is int, f'$.placements[first-occurrence].placement.start_ms={value!r}'
    assert json_equal(value, 33), f'$.placements[first-occurrence].placement.start_ms={value!r}'
    assert abs(value / 1000 - seconds) <= 0.0005, f'$.placements[first-occurrence].placement.start_ms={value!r}'
    duration = occurrence['duration_ms']
    assert type(duration) is int, f'$.placements[first-occurrence].duration_ms={duration!r}'


def test_app_shot_composition_rejects_fractional_occurrence_time(tmp_path):
    composition = json.loads((APP / 'src/tools/video-editor/data/shotComposition.fixture.json').read_text())
    path = tmp_path / 'composition.json'
    seed = {'bundle': {'schema_version': 1, 'itemsBySchemaRef': {}}, 'composition': composition}
    path.write_text(json.dumps(seed))
    result = open_bundle(path)
    assert json_equal(result.returncode, 0), result.stderr
    seed['composition']['occurrences'][0]['at_ms'] = 33.5
    path.write_text(json.dumps(seed))
    result = open_bundle(path)
    assert result.returncode != 0 and 'at_ms' in result.stderr and 'integer' in result.stderr
    print('composition mutation diagnostic:', result.stderr)


def test_network_denial_python_and_node():
    import sys
    with pytest.raises(OSError, match='app-open network denied'):
        socket.socket().connect(('1.1.1.1', 443))
    with pytest.raises(OSError, match='app-open network denied'):
        socket.socket(type=socket.SOCK_DGRAM).sendto(b'x', ('1.1.1.1', 53))
    python = subprocess.run([sys.executable, '-c',
        "import socket; socket.socket().connect(('1.1.1.1',443))"], text=True, capture_output=True)
    assert python.returncode != 0 and 'app-open network denied' in python.stderr
    node = subprocess.run([os.environ['ASTRID_APP_NODE'], '-e', "require('node:net').connect(443,'1.1.1.1')"], text=True, capture_output=True)
    assert node.returncode != 0 and 'app-open network denied' in node.stderr
    print('python denial:', python.stderr.strip())
    print('node denial:', node.stderr.strip())


@pytest.mark.parametrize('missing', ['checkout', 'node_modules', 'parser'])
def test_negative_app_preflights(missing, tmp_path):
    import sys
    app = tmp_path / 'app'
    if missing != 'checkout':
        app.mkdir()
    if missing == 'parser':
        for name in ('node_modules/.bin/tsx', 'tsconfig.json'):
            path = app / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('placeholder')
    result = subprocess.run([sys.executable, str(BRIDGE.parent / 'preflight.py'), str(app)],
                            text=True, capture_output=True)
    assert not json_equal(result.returncode, 0)
    assert {'checkout': 'App checkout missing', 'node_modules': 'App node_modules missing',
            'parser': 'timelineBundle.ts'}[missing] in result.stderr
    print(f'{missing} preflight:', result.stderr.strip())


def test_native_timeline_duplicate_pure_with_source_fixture(tmp_path):
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.commit import bundle_from_document
    from tests.sdk.test_timeline_commit_provider_document import document_fixture
    from tests.editing_conformance.test_pristine_initialize import empty_document

    source_doc = document_fixture(shared=False)
    source = bundle_from_document(source_doc)
    target_doc = empty_document()
    target_doc['timeline_id'] = 'destination'
    target = bundle_from_document(target_doc)
    parent = source_doc['parent_revision']
    source_ref = {'project_id': source_doc['project_id'], 'timeline_id': source_doc['timeline_id'],
                  'revision_id': parent['revision_id'], 'content_digest': parent['content_digest'],
                  'publication_id': 'fixture-publication'}
    command = {'schema_version': 1, 'op': 'timeline.duplicate', 'version': '1', 'select': 'parent',
               'args': {'source_ref': source_ref, 'shots': {'chapter-shot': 'copied-shot'},
                        'occurrences': {'occ-a': 'copied-occurrence'}}}
    def fixture_source(ctx):
        ctx.source_copy = source
        return []
    plan = execute(target, [command], resolve_inputs=fixture_source)
    assert json_equal(plan.bundle['placements'][0]['occurrence_id'], 'copied-occurrence')
    path = tmp_path / 'pure-bundle.json'
    path.write_text(json.dumps(plan.bundle, sort_keys=True))
    assert json_equal(json.loads(path.read_text()), plan.bundle)


def test_refresh_default_saved_three_media_app_loader(tmp_path, monkeypatch):
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    checkout.save(quiet=True)
    source = words.default_source_order()[0]
    media = checkout.bundle['parent']['registry']['assets']['audio']['media_id']
    monkeypatch.setattr(Checkout, 'open', classmethod(lambda cls, project, ref, client: checkout))
    monkeypatch.setattr(cli_working, 'working_copy', lambda parsed, create: (checkout, True))
    monkeypatch.setattr(words, 'load_timeline_transcripts', lambda *args, **kwargs: {
        media: {source: fixture_stored(media, source)}})
    # Seed an association through the actual explicit writer; the default
    # status-only call must preserve the saved bytes; identical-byte writes are not detected.
    args = Namespace(client=object(), project='p', ref='cut', shot=None, run_missing=False,
                     placement=None, dry_run=False, draft=None, use_source=source, use_document=None)
    assert json_equal(cli_working._cmd_transcripts_refresh(args), 0)
    before = checkout.path.read_bytes()
    args.use_source = None
    assert json_equal(cli_working._cmd_transcripts_refresh(args), 0)
    assert json_equal(checkout.path.read_bytes(), before)
    parent = Checkout.load(checkout.path).bundle['parent']
    associations = parent['config']['bundle']['transcriptReferences']['associations']
    assert any(json_equal(row['assetId'], 'audio') for row in associations)
    seed = tmp_path / 'provider.json'
    seed.write_text(json.dumps({'config': parent['config'], 'registry': parent['registry'],
                                'bundle': parent['config']['bundle']}))
    result = open_bundle(seed, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    assert json_equal(loaded['clipOrder']['picture'], ['image', 'video'])
    assert json_equal(loaded['clipOrder']['sound'], ['audio'])


def test_cli_pending_drop_changes_outbox_not_bundle(tmp_path, monkeypatch):
    from astrid.packs.timeline import cli as timeline_cli, cli_pending
    from tests.sdk.test_timeline_pending_records import _scope, _session, _timeline

    session = _session(tmp_path / 'outbox.json')
    identity = 'pc_0123456789ab'
    record = {'id': identity, 'state': 'pending', 'rev': 2, 'key': 'recut',
              'parts': [{'commands': [{'op': 'clip.move', 'select': 'clip:a', 'args': {'on': 3}}]}]}
    session.outbox.write({'scope': _scope(), 'pending': [], 'flight': None,
                          'pending_changes': {identity: record}})
    monkeypatch.setattr(cli_pending, '_open', lambda parsed: _timeline(session))
    parsed = timeline_cli.build_parser(None).parse_args([
        'pending', 'drop', 'timeline', identity, '--project', 'project', '--reason', 'qualifier', '--json'])
    assert json_equal(parsed.handler(parsed), 0)
    saved = json.loads(session.outbox.path.read_text())
    assert json_equal(saved['pending_changes'][identity]['state'], 'dropped')
    assert json_equal(saved['pending_changes'][identity]['parts'], record['parts'])
    assert 'bundle' not in saved


def test_restructure_pure_transform_only(tmp_path):
    from astrid.sdk.timeline_restructure import assert_equivalent, split
    from tests.sdk.test_timeline_restructure import flat_film

    original = flat_film()
    transformed = split(original)
    assert_equivalent(original, transformed)
    assert json_equal(len(transformed['placements']), 3)
    path = tmp_path / 'pure-transform.json'
    path.write_text(json.dumps(transformed, sort_keys=True))
    assert json_equal(json.loads(path.read_text()), transformed)


def assert_schema_milliseconds(document, *, require_fields=False):
    """Check saved occurrence geometry, never arbitrary typed-item payloads."""
    checked = []
    documents = [document]
    if isinstance(document.get('structure_base'), dict):
        documents.append(document['structure_base'])
    for doc in documents:
        base = doc.get('base_placements', {})
        occurrence_lists = [doc.get('placements', []), base.values() if isinstance(base, dict) else base]
        for key in ('parent', 'base_parent_payload'):
            occurrence_lists.append((doc.get(key) or {}).get('occurrences', []))
        for index, occurrence in enumerate(row for rows in occurrence_lists for row in rows):
            for holder, key, path in (
                    (occurrence, 'duration_ms', f'placements[{index}].duration_ms'),
                    (occurrence, 'at_ms', f'placements[{index}].at_ms'),
                    (occurrence.get('placement') or {}, 'start_ms', f'placements[{index}].placement.start_ms')):
                if key in holder and holder[key] is not None:
                    assert type(holder[key]) is int, f'{path}={holder[key]!r}'
                    checked.append(path)
    if require_fields:
        assert checked, 'fixture must contain millisecond fields'


def test_saved_edit_non_null_occurrence_milliseconds_are_integers(tmp_path):
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    checkout.clip('video').on(2)
    checkout.save(quiet=True)
    document = json.loads(checkout.path.read_text())
    assert_schema_milliseconds(document, require_fields=True)


@pytest.mark.parametrize('case', ['saved-edit', 'native-move'])
def test_millisecond_checks_allow_typed_payload(case, tmp_path, monkeypatch):
    from astrid.sdk.timeline import checkout as checkout_module

    serialize = checkout_module._serialize
    def with_payload(document):
        raw = json.loads(serialize(document))
        for clips in (raw['parent']['clips'], raw['parent']['config']['clips']):
            next(c for c in clips if c['id'] == 'video').setdefault('params', {})['start'] = 'opening credits'
        bundle = raw['parent']['config'].setdefault('bundle', {'schema_version': 1, 'itemsBySchemaRef': {}})
        bundle.setdefault('itemsBySchemaRef', {})['captions/v1'] = [{
            'id': 'caption-control', 'shape': 'interval', 'domain': 'source_seconds',
            'extent': {'start': 0, 'end': 1}, 'schemaRef': 'captions/v1',
            'payload': {'start_ms': 'verbatim source value'},
            'sourceArtifactRef': {'assetId': 'audio'},
            'provenance': {'adapterId': 'review', 'adapterVersion': '1'}}]
        return json.dumps(raw)
    monkeypatch.setattr(checkout_module, '_serialize', with_payload)
    if case == 'saved-edit':
        test_saved_edit_non_null_occurrence_milliseconds_are_integers(tmp_path)
    else:
        test_native_three_media_saved_loader('clip.move', tmp_path, monkeypatch)
    saved = read_saved_draft(tmp_path / ('draft.json' if case == 'saved-edit' else 'native-draft.json'))
    assert saved['parent']['config']['bundle']['itemsBySchemaRef']['captions/v1'][0]['payload']['start_ms'] == 'verbatim source value'
    assert next(c for c in saved['parent']['config']['clips'] if c['id'] == 'video')['params']['start'] == 'opening credits'
    for field in ('duration_ms', 'start_ms'):
        import copy
        corrupt = copy.deepcopy(saved)
        target = corrupt['placements'][0] if field == 'duration_ms' else corrupt['placements'][0]['placement']
        target[field] = 1.5
        with pytest.raises(AssertionError, match=field):
            assert_schema_milliseconds(corrupt)


def test_native_clip_delete_saved_app_loader(tmp_path):
    from astrid.sdk.timeline.commands import execute
    from tests.editing_conformance.fixture_loader import load_fixture

    golden = load_fixture(Path(__file__).parent / 'fixtures' / 'recipe_clip_delete.json')
    original = golden['bundle']
    original['parent']['config']['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
    plan = execute(original, [golden['command']])
    selected = golden['command']['select'].split('/clip:')[-1]
    checkout = Checkout(plan.bundle, path=tmp_path / 'draft.json')
    checkout.save(quiet=True)
    parent = Checkout.load(checkout.path).bundle['parent']
    seed = tmp_path / 'provider.json'
    seed.write_text(json.dumps({'config': parent['config'], 'registry': parent['registry'],
                                'bundle': parent['config']['bundle']}))
    result = open_bundle(seed, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    assert selected not in {action['id'] for row in loaded['rows'] for action in row['actions']}
    assert sum(len(row['actions']) for row in loaded['rows']) > 0


@pytest.mark.parametrize('fixture', ['recipe_m2_clip_split.json', 'recipe_m2_clip_trim.json',
                                    'recipe_m2_clip_add.json', 'recipe_m2_parent_media.json'])
def test_native_golden_saved_app_loader(fixture, tmp_path):
    import copy
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.commit import _digest, bundle_from_document
    from tests.editing_conformance.fixture_loader import load_fixture

    golden = load_fixture(Path(__file__).parent / 'fixtures' / fixture)
    source = golden['input']
    payload = source['parent_revision']['payload']
    payload['config']['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
    source['parent_revision']['content_digest'] = _digest(payload)
    plan = execute(bundle_from_document(source), golden['commands'], verified_media=golden.get('verified_media', ()))
    authored_clips = copy.deepcopy(plan.bundle['parent']['config']['clips'])
    authored_tracks = copy.deepcopy(plan.bundle['parent']['config'].get('tracks', []))
    checkout = Checkout(plan.bundle, path=tmp_path / 'draft.json')
    checkout.save(quiet=True)
    parent = Checkout.load(checkout.path).bundle['parent']
    path = tmp_path / 'provider.json'
    path.write_text(json.dumps({'config': parent['config'], 'registry': parent.get('registry', {'assets': {}}),
                                'bundle': parent['config']['bundle']}))
    result = open_bundle(path, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    for track in parent['config'].get('tracks', []):
        expected = [clip['id'] for clip in parent['config']['clips'] if clip['track'] == track['id']]
        assert json_equal(loaded['clipOrder'][track['id']], expected)
    assert_app_actions_on_tracks(loaded, authored_tracks, authored_clips)
    assert any(loaded['clipOrder'].values())
    fields = ('id', 'track', 'at', 'from', 'to', 'hold')
    authored = [{key: clip[key] for key in fields if key in clip}
                for clip in authored_clips]
    opened = [{key: clip[key] for key in fields if key in clip} for clip in loaded['config']['clips']]
    assert json_equal(opened, authored)


@pytest.mark.parametrize('fixture', ['recipe_parent_media.json', 'recipe_m2_app_clip_scalar_fields.json',
                                    'recipe_m2_occurrence_delete.json', 'recipe_m2_occurrence_duplicate.json'])
def test_native_bundle_saved_app_loader(fixture, tmp_path):
    import copy
    from astrid.sdk.timeline.commands import execute
    from tests.editing_conformance.fixture_loader import load_fixture

    golden = load_fixture(Path(__file__).parent / 'fixtures' / fixture)
    original = golden['bundle']
    original['parent']['config']['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
    commands = golden.get('commands', [golden.get('command')])
    plan = execute(original, commands, verified_media=golden.get('verified_media', ()))
    authored = copy.deepcopy(plan.bundle['parent']['config']['clips'])
    authored_tracks = copy.deepcopy(plan.bundle['parent']['config'].get('tracks', []))
    checkout = Checkout(plan.bundle, path=tmp_path / 'draft.json')
    checkout.save(quiet=True)
    parent = Checkout.load(checkout.path).bundle['parent']
    path = tmp_path / 'provider.json'
    path.write_text(json.dumps({'config': parent['config'], 'registry': parent['registry'],
                                'bundle': parent['config']['bundle']}))
    result = open_bundle(path, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    fields = ('id', 'track', 'at', 'from', 'to', 'hold')
    assert json_equal([{k: c[k] for k in fields if k in c} for c in loaded['config']['clips']], [
        {k: c[k] for k in fields if k in c} for c in authored])
    for track in parent['config'].get('tracks', []):
        assert json_equal(loaded['clipOrder'][track['id']], [c['id'] for c in authored if json_equal(c['track'], track['id'])])
    assert_app_actions_on_tracks(loaded, authored_tracks, authored)
    assert any(loaded['clipOrder'].values())


def assert_stored_bed_from(document):
    parent = document['parent']
    bed = next(c for c in (parent.get('clips') or parent['config']['clips']) if c['id'] == 'bed')
    assert type(bed.get('from')) in (int, float), 'stored bed.from: expected number'


def test_native_restructure_saved_app_loader(tmp_path):
    import copy
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.commit import _digest, _manifest, bundle_from_document
    from tests.sdk.test_timeline_restructure import flat_film

    film = flat_film()
    source_internal = film['shots']['film']['internal_timeline']
    occurrence = copy.deepcopy(film['placements'][0])
    occurrence['shot_revision_id'] = 'shot-r'
    shot_source = film['shots']['film']
    internal = copy.deepcopy(shot_source['internal_timeline'])
    internal['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
    for index, entry in enumerate(internal['registry']['assets'].values(), start=1):
        entry['media_id'] = 'sha256:' + str(index) * 64
    internal_revision = {'timeline_id': 't', 'revision_id': 'internal-r', 'payload': internal,
                         'content_digest': _digest(internal)}
    shot_payload = copy.deepcopy(shot_source['payload'])
    shot_payload['internal_timeline_revision_id'] = 'internal-r'
    shot = {'shot_id': 'film', 'revision_id': 'shot-r', 'internal_timeline_revision_id': 'internal-r',
            'payload': shot_payload, 'content_digest': _digest(shot_payload)}
    parent = copy.deepcopy(film['parent'])
    parent['config']['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
    parent['occurrences'] = [occurrence]
    parent_revision = {'revision_id': 'parent-r', 'payload': parent, 'content_digest': _digest(parent)}
    media = [{'media_id': entry['media_id'], 'content_digest': entry['media_id']}
             for entry in internal['registry']['assets'].values()]
    document = {'schema_version': 1, 'project_id': 'p', 'timeline_id': 't', 'parent_revision': parent_revision,
                'shot_revisions': [shot], 'internal_timeline_revisions': [internal_revision],
                'dependency_manifest': _manifest([shot], [internal_revision], media, [])}
    command = {'schema_version': 1, 'op': 'timeline.restructure', 'version': '1', 'select': 'parent', 'args': {}}
    plan = execute(bundle_from_document(document), [command])
    assert json_equal(len(plan.bundle['placements']), 3)
    checkout = Checkout(plan.bundle, path=tmp_path / 'draft.json')
    checkout.save(quiet=True)
    saved = Checkout.load(checkout.path).stored_document()
    assert json_equal(saved['placements'], plan.bundle['placements'])
    parent = saved['parent']
    assert_stored_bed_from(saved)
    assert json_equal(parent['registry']['assets'].get('Q', {}).get('media_id'), internal['registry']['assets']['Q']['media_id'])
    null_saved = copy.deepcopy(saved)
    for holder in (null_saved['parent'], null_saved['parent']['config']):
        for clip in holder.get('clips', []):
            if clip['id'] == 'bed':
                clip['from'] = None
    null_saved['parent']['registry']['assets']['Q']['duration'] = 12
    with pytest.raises(AssertionError, match='stored bed.from: expected number'):
        assert_stored_bed_from(null_saved)
    assert json_equal(parent['config']['bundle'], plan.bundle['parent']['config']['bundle'])
    config = {**parent['config'], 'clips': parent.get('clips') or parent['config'].get('clips', [])}
    parent_path = tmp_path / 'provider-parent.json'
    parent_path.write_text(json.dumps({'config': config, 'registry': parent['registry'],
                                       'bundle': config['bundle']}))
    parent_result = open_bundle(parent_path, checkout.path)
    assert json_equal(parent_result.returncode, 0), parent_result.stderr
    loaded_parent = json.loads(parent_result.stdout)
    assert json_equal(loaded_parent['registry'], parent['registry'])
    assert json_equal(loaded_parent['clipOrder']['music'], ['bed'])
    bed, = loaded_parent['config']['clips']
    assert json_equal({key: bed[key] for key in ('id', 'track', 'at', 'from', 'to', 'asset')}, {
        'id': 'bed', 'track': 'music', 'at': 0, 'from': 0, 'to': 12, 'asset': 'Q',
    })
    assert json_equal(parent['registry']['assets'].get('Q', {}).get('media_id'), internal['registry']['assets']['Q']['media_id'])
    chapter_ids = [row['shot_id'] for row in saved['placements']]
    assert 'film' not in chapter_ids
    # Derive the chapter contract from the pre-edit source, independently of
    # the writer plan and saved output. The fixture's three plate cuts define
    # chapter names and positions. Source clip intervals then determine
    # membership and expected chapter-relative geometry; a split piece carries
    # its source identity in the restructuring provenance marker.
    from astrid.sdk.timeline_intent import chapters as source_chapters
    chapter_rows = source_chapters(film)
    assert json_equal(len(chapter_rows), 3)
    plates_by_cut = {clip['app']['astrid']['cut']: clip for clip in source_internal['clips']
                     if clip.get('clipType') == 'am-snap-plate'}
    assert json_equal(set(plates_by_cut), {row['from'] for row in chapter_rows})
    expected_names = [row['name'] for row in chapter_rows]
    assert len(chapter_ids) == len(set(chapter_ids)) == len(chapter_rows)
    assert json_equal([saved['shots'][shot_id]['payload']['name'] for shot_id in chapter_ids], expected_names)
    boundaries = [plates_by_cut[row['from']]['at'] for row in chapter_rows]
    film_end = film['placements'][0]['duration_ms'] / 1000
    chapter_intervals = [(start, boundaries[i + 1] if i + 1 < len(boundaries) else film_end)
                         for i, start in enumerate(boundaries)]
    def source_duration(clip):
        audit_config_numbers({'clips': [clip]}, 'duration')
        return (clip['hold'] if 'hold' in clip else clip['to'] - clip.get('from', 0)) / clip.get('speed', 1)
    source_clips = {clip['id']: clip for clip in source_internal['clips']}
    expected_sources = []
    expected_assets = []
    for start, end in chapter_intervals:
        membership = {}
        assets = set()
        for source_id, clip in source_clips.items():
            if clip.get('track') == 'music':
                continue  # film level music stays on the parent timeline
            clip_start = clip['at']
            clip_end = clip_start + source_duration(clip)
            lo, hi = max(start, clip_start), min(end, clip_end)
            if hi <= lo:
                continue
            membership[source_id] = (lo - start, hi - lo)
            if clip.get('asset'):
                assets.add(clip['asset'])
        expected_sources.append(membership)
        expected_assets.append(assets)
    source_assets = internal['registry']['assets']
    for shot_id, membership, asset_ids, (chapter_start, _) in zip(
            chapter_ids, expected_sources, expected_assets, chapter_intervals):
        child = saved['shots'][shot_id]['internal_timeline']
        # Split pieces expose the source clip id in their lineage marker; all
        # unsplit clips retain their source id. This catches losses and
        # duplicates while checking timing from source interval intersections.
        actual = {}
        for clip in child['clips']:
            marker = clip.get('app', {}).get('astrid', {}).get('timeline_restructure_piece', {})
            source_id = marker.get('id', clip['id'])
            assert source_id not in actual
            actual[source_id] = clip
        assert json_equal(set(actual), set(membership))
        for source_id, (expected_at, expected_hold) in membership.items():
            output = actual[source_id]
            assert output['at'] == pytest.approx(expected_at)
            assert source_duration(output) == pytest.approx(expected_hold)
            assert json_equal(output.get('asset'), source_clips[source_id].get('asset'))
        assert json_equal(set(child['registry']['assets']), asset_ids)
        assert json_equal(child['registry']['assets'], {asset_id: source_assets[asset_id] for asset_id in asset_ids})
    retained = saved['shots']['film']['internal_timeline']
    assert json_equal(retained['bundle'], internal['bundle'])
    assert json_equal(retained['clips'], internal['clips'])
    # Negative controls use the real stored parent, chapter and retained film.
    for config_to_mutate, clip_id, field, boolean in (
            (config, 'bed', 'from', False),
            (saved['shots'][chapter_ids[0]]['internal_timeline'], 'inside', 'hold', True),
            (retained, 'vo2', 'from', False)):
        mutated = copy.deepcopy(config_to_mutate)
        candidates = [c for c in mutated['clips'] if c['id'] == clip_id or
                      c.get('app', {}).get('astrid', {}).get('timeline_restructure_piece', {}).get('id') == clip_id]
        if not candidates and clip_id == 'inside':
            # The clip can occur in another generated chapter.
            mutated = next(copy.deepcopy(saved['shots'][sid]['internal_timeline']) for sid in chapter_ids
                           if any(c['id'] == 'inside' or c.get('app', {}).get('astrid', {}).get(
                               'timeline_restructure_piece', {}).get('id') == 'inside'
                                  for c in saved['shots'][sid]['internal_timeline']['clips']))
            candidates = [c for c in mutated['clips'] if c['id'] == 'inside' or c.get('app', {}).get(
                'astrid', {}).get('timeline_restructure_piece', {}).get('id') == 'inside']
        assert candidates
        candidates[0][field] = boolean
        corrupt_path = tmp_path / f'corrupt-{clip_id}.json'
        corrupt_path.write_text(json.dumps({'config': mutated, 'registry': mutated.get('registry', {}),
                                            'bundle': mutated.get('bundle')}))
        with pytest.raises(AssertionError, match='expected number'):
            open_bundle(corrupt_path, checkout.path)

    speed_control_checked = False
    for shot_id in [*chapter_ids, 'film']:
        child = saved['shots'][shot_id]['internal_timeline']
        assert json_equal(child['clips'], plan.bundle['shots'][shot_id]['internal_timeline']['clips'])
        if shot_id in chapter_ids:
            assert 'bundle' not in child
        path = tmp_path / f'provider-{shot_id}.json'
        path.write_text(json.dumps({'config': child, 'registry': child['registry'],
                                    'bundle': child.get('bundle')}))
        result = open_bundle(path, checkout.path)
        assert json_equal(result.returncode, 0), result.stderr
        loaded_child = json.loads(result.stdout)
        assert json_equal(
            [{k: v for k, v in c.items() if k != '_timeline'} for c in loaded_child['config']['clips']],
            [{k: v for k, v in c.items() if k != '_timeline'} for c in child['clips']])
        assert json_equal(loaded_child['registry'], child['registry'])
        assert_app_actions_on_tracks(loaded_child, child['tracks'], child['clips'])
        if shot_id in chapter_ids:
            membership = expected_sources[chapter_ids.index(shot_id)]
            for clip in child['clips']:
                source_id = clip.get('app', {}).get('astrid', {}).get('timeline_restructure_piece', {}).get('id', clip['id'])
                assert_action_interval(loaded_child, clip['id'], *membership[source_id])
            vo2 = next((c for c in child['clips'] if c['id'] == 'vo2'), None)
            if vo2:
                speed_control_checked = True
                corrupt = copy.deepcopy(child)
                next(c for c in corrupt['clips'] if c['id'] == 'vo2')['speed'] = 2
                wrong = load_provider_seed(tmp_path / 'wrong-chapter-speed.json',
                                           {'config': corrupt, 'registry': corrupt['registry'], 'bundle': corrupt.get('bundle')})
                with pytest.raises(AssertionError, match='action duration'):
                    assert_action_interval(wrong, 'vo2', *membership['vo2'])
    assert speed_control_checked


@pytest.mark.parametrize('fixture', ['recipe_m1_move.json', 'recipe_m2_scalar_track.json'])
def test_native_parent_move_or_track_saved_loader(fixture, tmp_path):
    import copy
    import hashlib
    from tests.editing_conformance.app_open.fixture_recipe import build
    from astrid.sdk.timeline.commands import execute
    from tests.editing_conformance.fixture_loader import load_fixture

    golden = load_fixture(Path(__file__).parent / 'fixtures' / fixture)
    original = golden['bundle']
    parent = original['parent']
    parent['config']['clips'] = copy.deepcopy(parent['clips'])
    parent['config']['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
    build(tmp_path / 'media')
    media_path = tmp_path / 'media' / 'image.png'
    media_id = 'sha256:' + hashlib.sha256(media_path.read_bytes()).hexdigest()
    parent['registry'] = {'assets': {}}
    for clip in parent['clips']:
        if clip.get('asset'):
            parent['registry']['assets'][clip['asset']] = {'file': str(media_path), 'type': 'image', 'media_id': media_id}
    plan = execute(original, [golden['command']])
    authored = copy.deepcopy(plan.bundle['parent']['config'])
    checkout = Checkout(plan.bundle, path=tmp_path / 'draft.json')
    checkout.save(quiet=True)
    saved = Checkout.load(checkout.path).bundle['parent']
    path = tmp_path / 'provider.json'
    path.write_text(json.dumps({'config': saved['config'], 'registry': saved['registry'],
                                'bundle': saved['config']['bundle']}))
    result = open_bundle(path, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    assert json_equal([(c['id'], c['at']) for c in loaded['config']['clips']], [
        (c['id'], c['at']) for c in authored['clips']])
    assert json_equal([(t['id'], t.get('label')) for t in loaded['tracks']], [
        (t['id'], t.get('label')) for t in authored['tracks']])
    assert any(loaded['clipOrder'].values())


def test_native_occurrence_move_saved_child_loader(tmp_path):
    from astrid.sdk.timeline._command_state import State
    from astrid.sdk.timeline.commands import execute
    from tests.editing_conformance.fixture_loader import load_fixture

    golden = load_fixture(Path(__file__).parent / 'fixtures' / 'recipe_m1_occurrence.json')
    original = golden['bundle']
    for shot in original['shots'].values():
        shot['internal_timeline']['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
        shot['internal_timeline']['registry'] = {'assets': {}}
    plan = execute(original, [golden['command']])
    ref = golden['command']['select']
    owner = ref.split('/clip:')[0]
    shot_id = State(plan.bundle).occurrence(owner)['shot_id']
    expected = golden['after_bundle']['shots'][shot_id]['internal_timeline']['clips']
    checkout = Checkout(plan.bundle, path=tmp_path / 'draft.json')
    checkout.save(quiet=True)
    child = Checkout.load(checkout.path).bundle['shots'][shot_id]['internal_timeline']
    path = tmp_path / 'provider.json'
    path.write_text(json.dumps({'config': child, 'registry': child['registry'], 'bundle': child['bundle']}))
    result = open_bundle(path, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    loaded = json.loads(result.stdout)
    assert json_equal([(clip['id'], clip['at']) for clip in loaded['config']['clips']], [
        (clip['id'], clip['at']) for clip in expected])
    assert any(loaded['clipOrder'].values())


def test_native_params_saved_child_loader(tmp_path):
    from astrid.sdk.timeline.commands import execute
    from tests.editing_conformance.fixture_loader import load_fixture

    golden = load_fixture(Path(__file__).parent / 'fixtures' / 'recipe_m2_scalar_params_object.json')
    original = golden['bundle']
    for shot in original['shots'].values():
        internal = shot['internal_timeline']
        internal['bundle'] = {'schema_version': 1, 'itemsBySchemaRef': {}}
        internal['registry'] = {'assets': {}}
    plan = execute(original, [golden['command']])
    checkout = Checkout(plan.bundle, path=tmp_path / 'draft.json')
    checkout.save(quiet=True)
    saved_shots = Checkout.load(checkout.path).bundle['shots']
    expected_shots = golden['after_bundle']['shots']
    assert json_equal(saved_shots.keys(), expected_shots.keys())
    for index, (shot_id, expected) in enumerate(expected_shots.items()):
        child = saved_shots[shot_id]['internal_timeline']
        loaded = load_provider_seed(tmp_path / f'provider-{index}.json', {
            'config': child, 'registry': child['registry'], 'bundle': child['bundle'],
        }, checkout.path)
        assert json_equal([(clip['id'], clip.get('params')) for clip in loaded['config']['clips']], [
            (clip['id'], clip.get('params')) for clip in expected['internal_timeline']['clips']
        ]), shot_id


def assert_dependencies(record):
    dependencies = record['dependencies']
    assert isinstance(dependencies, list) and dependencies
    assert all(isinstance(item, dict) for item in dependencies)


def assert_qualifier(loaded):
    assert json_equal(loaded['config'].get('qualifier'), {'value': 1})


def assert_requested_parent_edit(operation, loaded):
    """Check the requested result, independently of the writer's output."""
    clips = {clip['id']: clip for clip in loaded['config']['clips']}
    if operation in ('clip.move', 'placement.move'):
        assert json_equal(clips['video']['at'], 2)
    elif operation == 'clip.trim':
        assert json_equal(tuple(clips['video'].get(k) for k in ('at', 'from', 'to', 'hold')), (1, 0.2, 0.8, 0.6))
    elif operation == 'clip.split':
        assert json_equal(tuple(clips['video'][k] for k in ('at', 'from', 'to')), (1, 0, 0.5))
        assert json_equal(tuple(clips['video-right'][k] for k in ('at', 'from', 'to')), (1.5, 0.5, 1))
    elif operation == 'clip.set':
        assert json_equal(clips['video'].get('hold'), 0.5)
    elif operation == 'clip.set-params':
        assert json_equal(clips['video'].get('params'), {'fixture': 1})
    elif operation == 'clip.add':
        assert 'extra-image' in clips
        assert json_equal({k: clips['extra-image'].get(k) for k in ('id', 'clipType', 'track', 'at', 'hold', 'params')}, {
            'id': 'extra-image', 'clipType': 'text', 'track': 'picture', 'at': 3,
            'hold': 1, 'params': {'text': 'fixture'}})
    elif operation == 'clip.delete':
        assert 'extra-image' not in clips
    elif operation == 'track.create':
        assert any(json_equal(t['id'], 'extra') and json_equal(t['kind'], 'visual') for t in loaded['tracks'])
    elif operation == 'track.set':
        assert json_equal(next(t for t in loaded['tracks'] if json_equal(t['id'], 'picture')).get('label'), 'Qualified')


def replacement_media(directory, *, video):
    import hashlib

    filename = directory / ('replacement.mkv' if video else 'replacement.png')
    codec = ['-c:v', 'ffv1'] if video else ['-frames:v', '1']
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi',
                    '-i', 'color=c=green:s=16x16:r=30:d=1', *codec, '-threads', '1',
                    '-fflags', '+bitexact', '-flags:v', '+bitexact',
                    '-map_metadata', '-1', '-y', str(filename)], check=True, capture_output=True)
    data = filename.read_bytes()
    return 'sha256:' + hashlib.sha256(data).hexdigest(), len(data)


def assert_media_selection(loaded, pin, clip_id=None):
    alias = pin['asset']
    if clip_id is not None:
        assert json_equal([clip['asset'] for clip in loaded['config']['clips'] if json_equal(clip['id'], clip_id)], [alias])
    asset = loaded['registry']['assets'].get(alias)
    assert asset is not None, f'missing registry entry for {alias}'
    assert json_equal(asset.get('media_id'), pin['object_id']), f'{alias} media_id'
    assert json_equal(asset.get('generationId'), pin['generation_id']), f'{alias} generationId'
    assert json_equal(asset.get('variantId'), pin['variant_id']), f'{alias} variantId'


def registry_entries(bundle):
    parent = bundle['parent']
    scopes = [('parent', parent), ('parent/config', parent.get('config', {})),
              *((f'shot:{shot_id}', shot['internal_timeline']) for shot_id, shot in bundle['shots'].items())]
    for scope, timeline in scopes:
        for alias, asset in timeline.get('registry', {}).get('assets', {}).items():
            yield scope, (alias, asset.get('media_id'), asset.get('generationId'), asset.get('variantId'))


def selection_entry(pin):
    return pin['asset'], pin['object_id'], pin['generation_id'], pin['variant_id']


def assert_saved_references(saved, expected_registry, expected_transcript):
    from astrid.sdk.timeline.commit import _digest
    from astrid.sdk.timeline_transcript_refresh import resolve_asset_ids

    catalog_media = {(alias, media) for alias, media, generation, variant in expected_registry
                     if generation or variant}
    for scope, entry in registry_entries(saved):
        alias, media, generation, variant = entry
        if generation is not None or variant is not None or (alias, media) in catalog_media:
            assert entry in expected_registry, f'{scope}/{alias}: unexpected generation/variant reference {entry[1:]}'

    parent = saved['parent']
    holders = {'parent': parent, **{
        f'shot:{shot_id}': shot['internal_timeline'] for shot_id, shot in saved['shots'].items()
    }}
    documents = saved.get('source_mapping', {}).get('pinned_documents', [])
    for holder_id, holder in holders.items():
        assets = holder['registry']['assets']
        config = holder.get('config', {})
        for clip in [*holder.get('clips', []), *config.get('clips', [])]:
            if 'asset' in clip:
                assert clip['asset'] in assets, f'{holder_id}/{clip["id"]}: missing asset {clip["asset"]!r}'
            anchors = clip.get('app', {}).get('astrid', {}).get('word_anchors', {})
            for anchor in anchors.values():
                pin = anchor['document']
                matches = [capture['document'] for capture in documents if json_equal(capture['pin'], pin)]
                assert json_equal(len(matches), 1), f'{holder_id}/{clip["id"]}: missing or ambiguous pinned transcript {pin}'
                document, = matches
                assert json_equal(document.get('kind'), 'media.transcript'), (
                    f'{holder_id}/{clip["id"]}: pinned document is not a transcript')
                assert json_equal((document.get('document_id'), document.get('version')), (
                    expected_transcript['document_id'], expected_transcript['version'])), (
                        f'{holder_id}/{clip["id"]}: captured transcript identity/version mismatch')
                assert json_equal((pin.get('document_id'), pin.get('version')), (
                    expected_transcript['document_id'], expected_transcript['version'])), (
                        f'{holder_id}/{clip["id"]}: transcript pin identity/version mismatch')
                assert json_equal(_digest(document['content']), pin['content_digest']), pin
                word_ids = {word['id'] for segment in document['content']['segments'] for word in segment['words']}
                assert set(anchor['word_ids']) <= word_ids, f'{holder_id}/{clip["id"]}: unknown transcript word'
        timeline_cfg = config if 'config' in holder else holder
        for alias in timeline_cfg.get('app', {}).get('astrid', {}).get('pool', []):
            assert alias in assets, f'{holder_id}: missing pool asset {alias!r}'

    for reference in words.reference_rows(saved):
        assert json_equal(reference['documentId'], expected_transcript['document_id']), (
            f'transcript association documentId does not match fixture identity: {reference}')
        assert reference['assetId'] in resolve_asset_ids(saved, reference['mediaId']), (
            f'transcript association has no matching registry asset: {reference}'
        )


def assert_text_binding(bindings, pin):
    assert json_equal([binding for binding in bindings if json_equal(binding.get('kind'), 'voiceover_script')
            and binding.get('slot') is None], [{
                'kind': 'voiceover_script', 'slot': None, 'media_id': pin['object_id'],
                'content_hash': pin['digest'], 'byte_size': pin['size'], 'mime_type': pin['media_type'],
            }])


def assert_pool_selection(loaded, pin):
    assert json_equal(loaded['config'].get('app', {}).get('astrid', {}).get('pool'), [pin['asset']])
    assert_media_selection(loaded, pin)


def assert_word_anchor(loaded, choice):
    clip = next(c for c in loaded['config']['clips'] if c['id'] == 'video')
    anchors = clip.get('app', {}).get('astrid', {}).get('word_anchors', {})
    assert json_equal(anchors.get('on'), choice)


def load_provider_seed(path, seed, draft=None):
    path.write_text(json.dumps(seed))
    result = open_bundle(path, draft) if draft is not None else open_bundle(path)
    assert json_equal(result.returncode, 0), result.stderr
    return json.loads(result.stdout)


def assert_corrupt_media_selection_rejected(tmp_path, seed, pin, clip_id):
    import copy

    corrupted = copy.deepcopy(seed)
    del corrupted['registry']['assets'][pin['asset']]
    loaded = load_provider_seed(tmp_path / 'missing-media.json', corrupted)
    with pytest.raises(AssertionError, match='missing registry entry'):
        assert_media_selection(loaded, pin, clip_id)

    for field, value in (('media_id', 'sha256:' + 'f' * 64), ('generationId', 'wrong-generation'),
                         ('variantId', 'wrong-variant')):
        corrupted = copy.deepcopy(seed)
        corrupted['registry']['assets'][pin['asset']][field] = value
        loaded = load_provider_seed(tmp_path / f'wrong-{field}.json', corrupted)
        with pytest.raises(AssertionError, match=field):
            assert_media_selection(loaded, pin, clip_id)


@pytest.mark.parametrize('operation', ['doc.patch', 'media.admit', 'producer.guard', 'timeline.init', 'timeline.assembled-target', 'timeline.duplicate', 'shot.set', 'text-binding.set', 'timeline.inverse', 'timeline.restore', 'occurrence.create', 'occurrence.delete', 'occurrence.duplicate',
                                       'occurrence.fork', 'occurrence.place-shared', 'clip.anchor', 'occurrence.add-media', 'occurrence.swap-media', 'shot.pool', 'placement.create', 'placement.unplace', 'placement.move', 'clip.move', 'clip.trim', 'clip.split', 'clip.set', 'clip.set-params',
                                       'clip.add', 'clip.set-element', 'clip.add-media', 'clip.swap-media', 'clip.duplicate-media', 'clip.delete', 'track.create', 'track.set'])
def test_native_three_media_saved_loader(operation, tmp_path, monkeypatch):
    import copy
    from astrid.sdk.timeline._clip_commands import capture_clip_add
    from astrid.sdk.timeline._clip_scalar_commands import capture_clip_set
    from astrid.sdk.timeline._scalar_commands import capture_clip_set_params, capture_track_set
    from astrid.sdk.timeline._trim_commands import capture_clip_trim
    from astrid.sdk.timeline._split_commands import capture_clip_split
    from astrid.sdk.timeline.capture import capture_clip_delete, capture_move, capture_track_create
    from astrid.sdk.timeline.commands import execute
    from astrid.sdk.timeline.native_parent_media_commands import capture_clip_add_media
    from tests.editing_conformance.app_open.fixture_recipe import build

    placement_case = operation in ('placement.create', 'placement.unplace', 'occurrence.add-media', 'occurrence.swap-media', 'shot.pool')
    fixture_project = 'project-1' if operation == 'clip.set-element' else 'p'
    checkout = build(tmp_path, no_child_intent=operation == 'clip.delete' or placement_case,
                     placement_ready=placement_case,
                     no_video_file=operation in ('clip.swap-media', 'clip.duplicate-media'),
                     project_id=fixture_project, video_effect=operation == 'clip.set-element')
    checkout.save(quiet=True)
    source = words.default_source_order()[0]
    media = checkout.bundle['parent']['registry']['assets']['audio']['media_id']
    monkeypatch.setattr(Checkout, 'open', classmethod(lambda cls, project, ref, client: checkout))
    monkeypatch.setattr(cli_working, 'working_copy', lambda parsed, create: (checkout, True))
    monkeypatch.setattr(words, 'load_timeline_transcripts', lambda *args, **kwargs: {
        media: {source: fixture_stored(media, source, fixture_project)}})
    args = Namespace(client=object(), project=fixture_project, ref='cut', shot=None, run_missing=False,
                     placement=None, dry_run=False, draft=None, use_source=source, use_document=None)
    assert json_equal(cli_working._cmd_transcripts_refresh(args), 0)
    original = Checkout.load(checkout.path).bundle
    expected_registry = {entry for _, entry in registry_entries(original)}
    ref = 'parent/clip:video'
    row = {'id': 'extra-image', 'clipType': 'text', 'track': 'picture',
           'at': 3, 'hold': 1, 'params': {'text': 'fixture'}}
    verified = ()
    inverse_records = ()
    extra_commands = []
    closures = None
    schema_inputs = ()
    realm_id = None
    resolver = None
    if operation == 'media.admit':
        pin = {'media_id': media, 'content_digest': media}
        verified = [{'object_id': media, 'pin': pin}]
        command = {'schema_version': 1, 'op': 'media.admit', 'version': '1', 'select': None,
                   'args': {'inputs': [{'pin': pin}]}}
    elif operation == 'producer.guard':
        from tests.editing_conformance.test_settled_proposal_contract import golden
        command = golden()['commands'][0]
        extra_commands = [capture_move(original, ref, 2)]
    elif operation == 'timeline.init':
        from astrid.sdk.timeline._command_state import ABSENT
        from astrid.sdk.timeline.commit import bundle_from_document
        from astrid.sdk.timeline.native_initialize import capture_initialize
        from tests.editing_conformance.test_doc_patch_v2 import change, patch
        from tests.editing_conformance.test_pristine_initialize import GOLDEN, empty_document
        source_bundle = original
        bootstrap = empty_document()
        bootstrap.update(project_id='p', timeline_id='fixture-init')
        original = bundle_from_document(bootstrap)
        expected_registry.clear()
        init = capture_initialize(original, name='Fixture init', slug='fixture-init',
                                  output=GOLDEN['app_parent']['config']['output'])
        initial_plan = execute(original, [init])
        assert json_equal(initial_plan.commands[0]['op'], 'timeline.init')
        initialized = Checkout(initial_plan.bundle, path=tmp_path / 'initialized-draft.json')
        initialized.save(quiet=True)
        original = Checkout.load(initialized.path).bundle
        initial_parent = original['parent']
        assert json_equal(initial_parent['name'], 'Fixture init')
        assert json_equal(initial_parent['slug'], 'fixture-init')
        assert json_equal(initial_parent['config']['output'], GOLDEN['app_parent']['config']['output'])
        assert json_equal(initial_parent['config']['clips'], []) and json_equal(initial_parent['config']['tracks'], [])
        assert json_equal(initial_parent['registry']['assets'], {})
        assert 'bundle' not in initial_parent['config']
        # The initialized parent has no typed envelope. Exercise the App loader
        # after authoring media and sourcing the transcript envelope.
        for track in ({'id': 'picture', 'kind': 'visual'}, {'id': 'sound', 'kind': 'audio'}):
            original = execute(original, [capture_track_create(original, 'parent', track)]).bundle
        for identity, kind, filename, mime, track, at in (
                ('image', 'image', 'image.png', 'image/png', 'picture', 0),
                ('video', 'video', 'video.mkv', 'video/x-matroska', 'picture', 1),
                ('audio', 'audio', 'audio.wav', 'audio/wav', 'sound', 0)):
            media_id = source_bundle['parent']['registry']['assets'][identity]['media_id']
            pin = {'asset': identity, 'generation_id': 'fixture-' + identity, 'variant_id': 'fixture-' + identity,
                   'object_id': media_id, 'catalog_digest': 'sha256:' + {'image': 'a', 'video': 'b', 'audio': 'c'}[identity] * 64}
            item = {'selection': pin, 'media_type': mime, 'size': (tmp_path / filename).stat().st_size}
            expected_registry.add(selection_entry(pin))
            if kind != 'image':
                item['duration_seconds'] = 1
            media_row = {'id': identity, 'clipType': kind, 'track': track, 'asset': identity, 'at': at, 'hold': 1}
            if kind != 'image':
                media_row.update({'from': 0, 'to': 1})
            call = capture_clip_add_media(original, media_row, pin, verified_media=[item])
            original = execute(original, [call], verified_media=[item]).bundle
        from astrid.sdk.timeline_transcript_refresh import record_choice, resolve_asset_ids
        envelope_source = copy.deepcopy(original)
        document_id = fixture_stored(media, source, fixture_project)['document_id']
        asset_ids = resolve_asset_ids(envelope_source, media)
        assert json_equal(asset_ids, ['audio'])
        envelope = record_choice(envelope_source, media, set(), document_id, source, asset_ids)
        command = patch(change(['config', 'bundle'], ABSENT, envelope))
    elif operation == 'timeline.duplicate':
        from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
        from tests.editing_conformance.test_pristine_initialize import empty_document
        source_doc = document_from_bundle(original)
        source_bundle = bundle_from_document(source_doc)
        parent_image = source_doc['parent_revision']
        target_doc = empty_document()
        target_doc.update(project_id='p', timeline_id='fixture-destination')
        original = bundle_from_document(target_doc)
        source_ref = {'project_id': 'p', 'timeline_id': source_doc['timeline_id'],
                      'revision_id': parent_image['revision_id'], 'content_digest': parent_image['content_digest'],
                      'publication_id': 'fixture-publication'}
        command = {'schema_version': 1, 'op': 'timeline.duplicate', 'version': '1', 'select': 'parent',
                   'args': {'source_ref': source_ref,
                            'shots': {s['shot_id']: 'copy-' + s['shot_id'] for s in source_doc['shot_revisions']},
                            'occurrences': {o['occurrence_id']: 'copy-' + o['occurrence_id']
                                            for o in parent_image['payload']['occurrences']}}}
        def resolver(ctx):
            ctx.source_copy = source_bundle
            return []
    elif operation == 'timeline.restore':
        from astrid.sdk.timeline.commit import bundle_from_document, document_from_bundle
        historical = bundle_from_document(document_from_bundle(original))
        pin = historical['base_parent']
        closures = {pin['revision_id']: historical}
        moved = execute(historical, [capture_move(historical, ref, 2)])
        original = moved.bundle
        command = {'schema_version': 1, 'op': 'timeline.restore', 'version': '1',
                   'select': None, 'args': {key: pin[key] for key in ('revision_id', 'content_digest')}}
    elif operation == 'timeline.inverse':
        moved = execute(original, [capture_move(original, ref, 2)])
        original, inverse_records = moved.bundle, moved.records
        command = {'schema_version': 1, 'op': 'timeline.inverse', 'version': '1',
                   'select': None, 'args': {'publications': ['fixture-publication']}}
    elif operation == 'shot.set':
        from astrid.sdk.timeline._shot_commands import capture_shot_set
        command = capture_shot_set(original, 'occurrence:occ-A/shot', values={'name': 'Edited shot'})
    elif operation == 'text-binding.set':
        from astrid.sdk.timeline.native_text_binding import capture_text_binding_set
        from tests.editing_conformance.test_recipe_text_binding_native import descriptor
        text_path = tmp_path / 'narration.txt'
        text_path.write_bytes(b'fixture narration')
        text_pin = descriptor(text_path.read_bytes())
        verified = [{**text_pin, 'utf8': True}]
        command = capture_text_binding_set(original, 'occurrence:occ-A',
                                           {'kind': 'voiceover_script', 'slot': None},
                                           text=text_pin, verified_text=verified)
    elif operation == 'timeline.assembled-target':
        from astrid.sdk.timeline._command_state import State
        members = ['parent/clip:' + row['id'] for row in State(original).collection('parent', 'clip')]
        command = {'schema_version': 1, 'op': 'timeline.assembled-target', 'version': '1',
                   'select': ref, 'args': {'replace_clips': members}}
    elif operation == 'doc.patch':
        from astrid.sdk.timeline._command_state import ABSENT
        from tests.editing_conformance.test_doc_patch_v2 import change, patch
        command = patch(change(['config', 'qualifier'], ABSENT, {'value': 1}))
    elif operation == 'occurrence.create':
        from astrid.sdk.timeline.native_occurrence_create import capture_occurrence_create
        command = capture_occurrence_create(original, 'fixture-born-occ', 'fixture-born-shot',
                                            name='Fixture born', track='picture', on=4, duration=1)
    elif operation == 'occurrence.delete':
        from astrid.sdk.timeline.native_occurrence_delete import capture_occurrence_delete
        command = capture_occurrence_delete(original, 'occurrence:occ-B')
    elif operation == 'occurrence.duplicate':
        from astrid.sdk.timeline.native_occurrence_duplicate import capture_occurrence_duplicate
        command = capture_occurrence_duplicate(original, 'occurrence:occ-A', 'copy-occ', 'copy-shot')
    elif operation == 'occurrence.fork':
        from astrid.sdk.timeline.native_occurrence_fork import capture_occurrence_fork
        command = capture_occurrence_fork(original, 'occurrence:occ-A', 'fork-shot')
    elif operation == 'occurrence.place-shared':
        from astrid.sdk.timeline.native_occurrence_shared import capture_occurrence_place_shared
        command = capture_occurrence_place_shared(original, 'occurrence:occ-A', 'shared-occ', on=8)
    elif placement_case:
        from astrid.sdk.timeline.native_placement_commands import capture_placement_create, capture_placement_unplace
        pin = {'asset': 'placed-image', 'generation_id': 'fixture-generation', 'variant_id': 'fixture-variant',
               'object_id': original['parent']['registry']['assets']['image']['media_id'],
               'catalog_digest': 'sha256:' + 'b' * 64}
        verified = [{'selection': pin, 'media_type': 'image/png', 'size': (tmp_path / 'image.png').stat().st_size}]
        if operation == 'occurrence.add-media':
            from astrid.sdk.timeline.native_occurrence_media_commands import capture_occurrence_add_media
            child_row = {'id': 'placed-image', 'clipType': 'image', 'asset': pin['asset'],
                         'track': 'picture', 'at': 1, 'hold': 1}
            command = capture_occurrence_add_media(original, 'occurrence:occ-A', child_row, pin, verified_media=verified)
        elif operation == 'shot.pool':
            from astrid.sdk.timeline.native_shot_pool_commands import capture_shot_pool
            command = capture_shot_pool(original, 'occurrence:occ-A', 'add', pin,
                                        ownership='occurrence', verified_media=verified)
        else:
            command = capture_placement_create(original, 'occurrence:occ-A', 'placed-image', pin, 1, 1,
                                               ownership='occurrence', verified_media=verified)
        if operation == 'occurrence.swap-media':
            from astrid.sdk.timeline.native_occurrence_media_commands import capture_occurrence_swap_media
            original = execute(original, [command], verified_media=verified).bundle
            replacement_id, replacement_size = replacement_media(tmp_path, video=False)
            assert not json_equal(replacement_id, pin['object_id'])
            replacement = {**pin, 'asset': 'replacement-image', 'variant_id': 'fixture-variant-2',
                           'object_id': replacement_id, 'catalog_digest': 'sha256:' + 'c' * 64}
            verified = [*verified, {'selection': replacement, 'media_type': 'image/png',
                                    'size': replacement_size}]
            command = capture_occurrence_swap_media(original, 'occurrence:occ-A/clip:placed-image',
                                                    pin, replacement, verified_media=verified)
        if operation == 'placement.unplace':
            created = command
            expected_registry.add(selection_entry(pin))
            original = execute(original, [created], verified_media=verified).bundle
            command = capture_placement_unplace(original, 'occurrence:occ-A', 'placed-image', ownership='occurrence')
            verified = ()
    elif operation == 'placement.move':
        from astrid.sdk.timeline.native_placement_commands import capture_placement
        command = capture_placement(original, 'parent', 'video', 2, ownership='parent')
    elif operation == 'clip.anchor':
        from astrid.sdk.timeline.commit import _digest
        from astrid.sdk.timeline.native_word_anchor import capture_anchor
        stored = fixture_stored(media, source)
        pin = {'document_id': stored['document_id'], 'version': stored['version'],
               'content_digest': _digest(stored['content'])}
        document = {**stored, 'kind': 'media.transcript', 'content_digest': pin['content_digest']}
        original['source_mapping'].setdefault('pinned_documents', []).append({'pin': pin, 'document': document})
        choice = {'source': 'occurrence:occ-A/clip:a-music', 'document': pin,
                  'word_ids': [stored['content']['segments'][0]['words'][0]['id']]}
        command = capture_anchor(original, ref, 'on', 'fixture', choice)
    elif operation == 'clip.move':
        command = capture_move(original, ref, 2)
    elif operation == 'clip.trim':
        command = capture_clip_trim(original, ref, in_s=0.2, out_s=0.8)
    elif operation == 'clip.split':
        command = capture_clip_split(original, ref, on=1.5, right_id='video-right')
    elif operation == 'clip.set':
        command = capture_clip_set(original, ref, values={'hold': 0.5})
    elif operation == 'clip.set-params':
        command = capture_clip_set_params(original, ref, values={'fixture': 1})
    elif operation == 'clip.add':
        command = capture_clip_add(original, 'parent', row)
    elif operation == 'clip.set-element':
        from astrid.sdk.timeline._clip_scalar_commands import capture_clip_set_element
        from tests.editing_conformance.test_recipe_clip_set_element import ADMITTED, PIN, INPUTS
        schema_inputs = INPUTS['schema_inputs']
        realm_id = INPUTS['realm_id']
        command = capture_clip_set_element(original, ref, element=ADMITTED, schema_source=PIN,
                                            schema_inputs=schema_inputs, realm_id=realm_id)
    elif operation == 'clip.add-media':
        pin = {'asset': 'extra-video', 'generation_id': 'fixture-generation', 'variant_id': 'fixture-variant',
               'object_id': original['parent']['registry']['assets']['video']['media_id'],
               'catalog_digest': 'sha256:' + 'b' * 64}
        verified = [{'selection': pin, 'media_type': 'video/x-matroska', 'size': (tmp_path / 'video.mkv').stat().st_size,
                     'duration_seconds': 1}]
        media_row = {'id': 'extra-video', 'clipType': 'video', 'track': 'picture',
                     'asset': pin['asset'], 'at': 3, 'from': 0, 'to': 1, 'hold': 1}
        command = capture_clip_add_media(original, media_row, pin, verified_media=verified)
    elif operation in ('clip.swap-media', 'clip.duplicate-media'):
        from astrid.sdk.timeline.native_occurrence_media_commands import capture_parent_swap_media
        from astrid.sdk.timeline.native_parent_media_commands import capture_clip_duplicate_media
        video_id = original['parent']['registry']['assets']['video']['media_id']
        old_pin = {'asset': 'video', 'generation_id': 'fixture-old', 'variant_id': 'fixture-old',
                   'object_id': video_id, 'catalog_digest': 'sha256:' + 'a' * 64}
        replacement_id, replacement_size = replacement_media(tmp_path, video=True)
        assert not json_equal(replacement_id, video_id)
        new_pin = {'asset': 'replacement-video', 'generation_id': 'fixture-new', 'variant_id': 'fixture-new',
                   'object_id': replacement_id, 'catalog_digest': 'sha256:' + 'b' * 64}
        verified = [{'selection': selection, 'media_type': 'video/x-matroska',
                     'size': size, 'duration_seconds': 1}
                    for selection, size in ((old_pin, (tmp_path / 'video.mkv').stat().st_size),
                                            (new_pin, replacement_size))]
        if operation == 'clip.swap-media':
            command = capture_parent_swap_media(original, ref, old_pin, new_pin, verified_media=verified)
        else:
            command = capture_clip_duplicate_media(original, ref, 'video-copy', old_pin, new_pin, verified_media=verified)
    elif operation == 'clip.delete':
        original = execute(original, [capture_clip_add(original, 'parent', row)]).bundle
        command = capture_clip_delete(original, 'parent/clip:extra-image')
    elif operation == 'track.create':
        command = capture_track_create(original, 'parent', {'id': 'extra', 'kind': 'visual'})
    else:
        command = capture_track_set(original, 'parent/track:picture', values={'label': 'Qualified'})
    # The original state is a concrete no-op witness. Run the same App and
    # requested-result assertion against it before executing the command.
    if operation in ('clip.move', 'placement.move', 'clip.trim', 'clip.split', 'clip.set',
                     'clip.set-params', 'clip.add', 'clip.delete', 'track.create', 'track.set'):
        before_parent = original['parent']
        before_path = tmp_path / 'before-provider.json'
        before_path.write_text(json.dumps({'config': before_parent['config'],
                                           'registry': before_parent['registry'],
                                           'bundle': before_parent['config']['bundle']}))
        before_result = open_bundle(before_path)
        assert json_equal(before_result.returncode, 0), before_result.stderr
        before_loaded = json.loads(before_result.stdout)
        # This was the old self-comparison: it accepts the unedited state.
        fields = ('id', 'track', 'asset', 'at', 'from', 'to', 'hold', 'volume', 'opacity', 'params')
        assert json_equal([{k: c[k] for k in fields if k in c} for c in before_loaded['config']['clips']], [
            {k: c[k] for k in fields if k in c} for c in before_parent['config']['clips']])
        with pytest.raises((AssertionError, KeyError)):
            assert_requested_parent_edit(operation, before_loaded)
    expected_registry.update(selection_entry(item['selection']) for item in verified if 'selection' in item)
    plan = execute(original, [command, *extra_commands], verified_media=verified, inverse_records=inverse_records, closures=closures, resolve_inputs=resolver, schema_inputs=schema_inputs, realm_id=realm_id)
    assert json_equal(plan.commands[0]['op'], 'doc.patch' if operation == 'timeline.init' else operation)
    if operation == 'timeline.assembled-target':
        assert json_equal(plan.records[0]['writes'], [])
    if operation == 'media.admit':
        assert json_equal(plan.records[0]['writes'], [])
        assert_dependencies(plan.records[0])
        with pytest.raises(AssertionError):
            assert_dependencies({'dependencies': 'invalid'})
    if operation == 'producer.guard':
        assert json_equal(plan.records[0]['writes'], [])
        assert_dependencies(plan.records[0])
        with pytest.raises(AssertionError):
            assert_dependencies({'dependencies': 'invalid'})
    (tmp_path / 'native-command-output.json').write_text(json.dumps(plan.bundle, sort_keys=True))
    authored = copy.deepcopy(plan.bundle['parent']['config'])
    authored_children = {
        shot_id: copy.deepcopy(shot['internal_timeline'])
        for shot_id, shot in plan.bundle['shots'].items()
    }
    edited = Checkout(plan.bundle, path=tmp_path / 'native-draft.json')
    edited.save(quiet=True)
    saved = read_saved_draft(edited.path)
    from tests.editing_conformance.app_open.expectations import assert_closure, assert_retained_parent_geometry
    closure_source = source_bundle if operation == 'timeline.duplicate' else None
    assert_closure(operation, saved, original, closure_source)
    assert_retained_parent_geometry(operation, saved, original, closure_source)
    if saved['placements']:
        missing = copy.deepcopy(saved)
        lost = missing['placements'].pop()
        missing['shots'].pop(lost['shot_id'], None)
        with pytest.raises(AssertionError):
            assert_closure(operation, missing, original, closure_source)
    if saved['placements']:
        missing = copy.deepcopy(saved)
        missing['placements'] = []
        with pytest.raises(AssertionError):
            assert_closure(operation, missing, original, closure_source)
    assert_schema_milliseconds(saved)
    if operation == 'occurrence.create':
        born = next(row for row in saved['placements'] if row['occurrence_id'] == 'fixture-born-occ')
        assert json_equal(born['shot_id'], 'fixture-born-shot')
        assert json_equal(saved['shots']['fixture-born-shot']['payload']['name'], 'Fixture born')
    elif operation == 'occurrence.delete':
        assert all(not json_equal(row['occurrence_id'], 'occ-B') for row in saved['placements'])
    elif operation == 'occurrence.duplicate':
        copied = next(row for row in saved['placements'] if row['occurrence_id'] == 'copy-occ')
        assert json_equal(copied['shot_id'], 'copy-shot')
    elif operation == 'occurrence.place-shared':
        shared = next(row for row in saved['placements'] if row['occurrence_id'] == 'shared-occ')
        source_placement = next(row for row in saved['placements'] if row['occurrence_id'] == 'occ-A')
        assert json_equal(shared['shot_id'], source_placement['shot_id'])
    elif operation == 'timeline.duplicate':
        assert json_equal(saved['timeline_id'], 'fixture-destination')
        assert json_equal([(row['occurrence_id'], row['shot_id']) for row in saved['placements']], [
            ('copy-' + row['occurrence_id'], 'copy-' + row['shot_id']) for row in source_bundle['placements']])
    elif operation == 'occurrence.fork':
        forked = next(row for row in saved['placements'] if row['occurrence_id'] == 'occ-A')
        assert json_equal(forked['shot_id'], 'fork-shot')
    elif operation == 'shot.set':
        from astrid.sdk.timeline._command_state import State
        owner_shot = State(saved).occurrence('occurrence:occ-A')['shot_id']
        assert json_equal(saved['shots'][owner_shot]['payload']['name'], 'Edited shot')
    elif operation == 'text-binding.set':
        from astrid.sdk.timeline._command_state import State
        owner_shot = State(saved).occurrence('occurrence:occ-A')['shot_id']
        bindings = saved['shots'][owner_shot]['payload'].get('text_bindings', [])
        assert_text_binding(bindings, text_pin)
        corrupted = copy.deepcopy(bindings)
        binding = next(binding for binding in corrupted if json_equal(binding.get('kind'), 'voiceover_script'))
        binding['media_id'] = 'sha256:' + 'f' * 64
        with pytest.raises(AssertionError):
            assert_text_binding(corrupted, text_pin)
    parent = saved['parent']
    assert_saved_references(saved, expected_registry, fixture_stored(media, source, fixture_project))
    if operation == 'occurrence.create':
        new_child = saved['shots']['fixture-born-shot']['internal_timeline']
        assert json_equal(new_child['clips'], [])
        assert 'bundle' not in new_child

    copied_shots = {}
    copy_source = original
    if operation in ('occurrence.duplicate', 'occurrence.fork'):
        source_shot = next(row['shot_id'] for row in original['placements'] if row['occurrence_id'] == 'occ-A')
        copied_shots = {source_shot: 'copy-shot' if operation == 'occurrence.duplicate' else 'fork-shot'}
    elif operation == 'timeline.duplicate':
        copy_source = source_bundle
        copied_shots = command['args']['shots']
    def assert_copied_child_bundle(copy_id, child, expected_bundle):
        assert json_equal(child.get('bundle'), expected_bundle), f'{copy_id}: copied child bundle changed'

    for source_id, copy_id in copied_shots.items():
        expected_bundle = copy_source['shots'][source_id]['internal_timeline']['bundle']
        assert expected_bundle is not None
        copied_child = saved['shots'][copy_id]['internal_timeline']
        assert_copied_child_bundle(copy_id, copied_child, expected_bundle)
        missing = copy.deepcopy(saved)
        missing['shots'][copy_id]['internal_timeline']['clips'] = []
        with pytest.raises(AssertionError):
            assert_closure(operation, missing, original, closure_source)
        with pytest.raises(AssertionError, match=f'{copy_id}: copied child bundle changed'):
            assert_copied_child_bundle(copy_id, {**copied_child, 'bundle': None}, expected_bundle)

    for shot_id, shot in saved['shots'].items():
        child = shot['internal_timeline']
        if operation != 'occurrence.create' or shot_id != 'fixture-born-shot':
            assert child.get('bundle') is not None, f'{shot_id}: child bundle missing'
        child_path = tmp_path / f'child-{shot_id}.json'
        child_path.write_text(json.dumps({'config': child, 'registry': child['registry'],
                                          'bundle': child.get('bundle')}))
        child_result = open_bundle(child_path, edited.path)
        assert json_equal(child_result.returncode, 0), f'{shot_id}: {child_result.stderr}'
        loaded_child = json.loads(child_result.stdout)
        assert json_equal(
            [{k: v for k, v in c.items() if k != '_timeline'} for c in loaded_child['config']['clips']],
            [{k: v for k, v in c.items() if k != '_timeline'} for c in child['clips']])
        assert json_equal(loaded_child['registry'], child['registry'])
        for association in loaded_child.get('transcriptReferences', {}).get('associations', []):
            assert json_equal(association['documentId'], fixture_stored(media, source, fixture_project)['document_id'])
        assert json_equal([c['id'] for c in loaded_child['config']['clips']], [c['id'] for c in child['clips']])
        expected_child = authored_children[shot_id]
        assert_app_actions_on_tracks(loaded_child, expected_child['tracks'], expected_child['clips'])
        for track in child['tracks']:
            assert json_equal(loaded_child['clipOrder'][track['id']], [c['id'] for c in child['clips'] if json_equal(c['track'], track['id'])])
    if placement_case:
        from astrid.sdk.timeline._command_state import State
        shot_id = State(saved).occurrence('occurrence:occ-A')['shot_id']
        child = saved['shots'][shot_id]['internal_timeline']
        child_seed = {'config': child, 'registry': child['registry'], 'bundle': child['bundle']}
        loaded_child = load_provider_seed(tmp_path / 'child-provider.json', child_seed, edited.path)
        assert json_equal(
            [{k: v for k, v in c.items() if k != '_timeline'} for c in loaded_child['config']['clips']],
            [{k: v for k, v in c.items() if k != '_timeline'} for c in child['clips']])
        assert json_equal(loaded_child['registry'], child['registry'])
        if operation == 'placement.unplace':
            assert all(not json_equal(clip['id'], 'placed-image') for clip in loaded_child['config']['clips'])
            assert_media_selection(loaded_child, pin)
        elif operation == 'shot.pool':
            assert_pool_selection(loaded_child, pin)
            corrupted = copy.deepcopy(child_seed)
            other_alias = next(alias for alias in child_seed['registry']['assets'] if alias != pin['asset'])
            corrupted['config']['app']['astrid']['pool'] = [other_alias]
            wrong_pool = load_provider_seed(tmp_path / 'wrong-pool.json', corrupted)
            with pytest.raises(AssertionError):
                assert_pool_selection(wrong_pool, pin)
        else:
            selected = replacement if operation == 'occurrence.swap-media' else pin
            assert_media_selection(loaded_child, selected, 'placed-image')
            placed_clip = next(c for c in loaded_child['config']['clips'] if c['id'] == 'placed-image')
            assert json_equal((placed_clip['track'], placed_clip['at'], placed_clip['hold']), ('picture', 1, 1))
            if operation == 'occurrence.swap-media':
                assert_media_selection(loaded_child, pin)
            assert_corrupt_media_selection_rejected(tmp_path, child_seed, selected, 'placed-image')
    seed = {'config': parent['config'], 'registry': parent['registry'],
            'bundle': parent['config']['bundle']}
    loaded = load_provider_seed(tmp_path / 'provider.json', seed, edited.path)
    assert json_equal(loaded['registry'], parent['registry'])
    assert json_equal(loaded['config']['clips'], parent['config']['clips'])
    assert {'image', 'video', 'audio'}.issubset({clip['id'] for clip in loaded['config']['clips']})
    assert_app_actions_on_tracks(loaded, authored['tracks'], authored['clips'])
    assert loaded['transcriptReferences']['associations']
    for association in loaded['transcriptReferences']['associations']:
        assert json_equal(association['documentId'], fixture_stored(media, source, fixture_project)['document_id'])
    assert_requested_parent_edit(operation, loaded)
    if operation in ('clip.set-params', 'clip.trim', 'clip.add'):
        corrupt = copy.deepcopy(loaded)
        clip_id = 'extra-image' if operation == 'clip.add' else 'video'
        clip = next(c for c in corrupt['config']['clips'] if c['id'] == clip_id)
        if operation == 'clip.set-params':
            clip['params']['fixture'] = True
        elif operation == 'clip.trim':
            clip['at'] = True
        else:
            clip['hold'] = True
        with pytest.raises(AssertionError):
            assert_requested_parent_edit(operation, corrupt)
    if operation == 'timeline.init':
        assert json_equal((parent['name'], parent['slug']), ('Fixture init', 'fixture-init'))
        assert json_equal(loaded['config']['output'], GOLDEN['app_parent']['config']['output'])
    if operation == 'doc.patch':
        assert_qualifier(loaded)
        corrupt = copy.deepcopy(loaded)
        corrupt['config']['qualifier']['value'] = True
        with pytest.raises(AssertionError):
            assert_qualifier(corrupt)
    if operation == 'producer.guard':
        assert json_equal(next(c for c in loaded['config']['clips'] if json_equal(c['id'], 'video'))['at'], 2)
    if operation == 'clip.anchor':
        assert_word_anchor(loaded, choice)
        anchored = next(c for c in loaded['config']['clips'] if c['id'] == 'video')
        assert json_equal((anchored['at'], anchored['hold']), (0, 1))
        corrupted = copy.deepcopy(seed)
        clip = next(c for c in corrupted['config']['clips'] if c['id'] == 'video')
        clip['app']['astrid']['word_anchors']['on']['word_ids'] = ['wrong-word']
        wrong_anchor = load_provider_seed(tmp_path / 'wrong-anchor.json', corrupted)
        with pytest.raises(AssertionError):
            assert_word_anchor(wrong_anchor, choice)
    if operation == 'timeline.inverse':
        assert json_equal(next(c for c in loaded['config']['clips'] if json_equal(c['id'], 'video'))['at'], 1)
    if operation == 'timeline.restore':
        assert json_equal(next(c for c in loaded['config']['clips'] if json_equal(c['id'], 'video'))['at'], 1)
    if operation == 'clip.set-element':
        assert json_equal(next(c for c in loaded['config']['clips'] if json_equal(c['id'], 'video'))['elementRef'], ADMITTED)
    if operation in ('clip.swap-media', 'clip.duplicate-media'):
        edited_clip_id = 'video' if operation == 'clip.swap-media' else 'video-copy'
        assert_media_selection(loaded, new_pin, edited_clip_id)
        assert json_equal(loaded['registry']['assets']['video']['media_id'], old_pin['object_id'])
        if operation == 'clip.duplicate-media':
            video = next(c for c in loaded['config']['clips'] if c['id'] == 'video')
            assert json_equal(video['asset'], 'video')
            duplicate = next(c for c in loaded['config']['clips'] if c['id'] == 'video-copy')
            source_video = next(c for c in original['parent']['config']['clips'] if c['id'] == 'video')
            assert json_equal((duplicate['track'], duplicate['at'], duplicate['from'], duplicate['to']), (
                source_video['track'], source_video['at'] + source_video['to'] - source_video['from'],
                source_video['from'], source_video['to']))
        assert_corrupt_media_selection_rejected(tmp_path, seed, new_pin, edited_clip_id)
    if operation == 'clip.add-media':
        assert_media_selection(loaded, pin, 'extra-video')
        added = next(c for c in loaded['config']['clips'] if c['id'] == 'extra-video')
        assert json_equal((added['track'], added['at'], added['from'], added['to'], added['hold']), ('picture', 3, 0, 1, 1))
        assert_action_interval(loaded, 'extra-video', media_row['at'], media_row['hold'] / media_row.get('speed', 1))
        corrupt = copy.deepcopy(seed)
        next(c for c in corrupt['config']['clips'] if c['id'] == 'extra-video')['speed'] = 2
        wrong = load_provider_seed(tmp_path / 'wrong-add-media-speed.json', corrupt)
        with pytest.raises(AssertionError, match='action duration'):
            assert_action_interval(wrong, 'extra-video', media_row['at'], media_row['hold'] / media_row.get('speed', 1))
        assert_corrupt_media_selection_rejected(tmp_path, seed, pin, 'extra-video')
    fields = ('id', 'track', 'asset', 'at', 'from', 'to', 'hold', 'volume', 'opacity', 'params')
    assert json_equal([{k: c[k] for k in fields if k in c} for c in loaded['config']['clips']], [
        {k: c[k] for k in fields if k in c} for c in authored['clips']])
    assert json_equal([(t['id'], t.get('label')) for t in loaded['tracks']], [
        (t['id'], t.get('label')) for t in authored['tracks']])


def test_refresh_use_document_saved_app_loader(tmp_path, monkeypatch):
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    checkout.save(quiet=True)
    source = words.default_source_order()[0]
    media = checkout.bundle['parent']['registry']['assets']['audio']['media_id']
    stored = fixture_stored(media, source)
    monkeypatch.setattr(Checkout, 'open', classmethod(lambda cls, project, ref, client: checkout))
    monkeypatch.setattr(cli_working, 'working_copy', lambda parsed, create: (checkout, True))
    monkeypatch.setattr(words, 'load_timeline_transcripts', lambda *args, **kwargs: {media: {source: stored}})
    args = Namespace(client=object(), project='p', ref='cut', shot=None, run_missing=False,
                     placement=None, dry_run=False, draft=None, use_source=None, use_document=stored['document_id'])
    assert json_equal(cli_working._cmd_transcripts_refresh(args), 0)
    parent = Checkout.load(checkout.path).bundle['parent']
    associations = parent['config']['bundle']['transcriptReferences']['associations']
    assert any(json_equal(row['documentId'], stored['document_id']) and json_equal(row['assetId'], 'audio') for row in associations)
    seed = tmp_path / 'provider.json'
    seed.write_text(json.dumps({'config': parent['config'], 'registry': parent['registry'],
                                'bundle': parent['config']['bundle']}))
    result = open_bundle(seed, checkout.path)
    assert json_equal(result.returncode, 0), result.stderr
    assert json_equal(json.loads(result.stdout)['clipOrder']['sound'], ['audio'])


def test_refresh_default_without_choice_is_status_only(tmp_path, monkeypatch):
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    checkout.save(quiet=True)
    before = checkout.path.read_bytes()
    source = words.default_source_order()[0]
    media = checkout.bundle['parent']['registry']['assets']['audio']['media_id']
    monkeypatch.setattr(Checkout, 'open', classmethod(lambda cls, project, ref, client: checkout))
    monkeypatch.setattr(cli_working, 'working_copy', lambda parsed, create: (checkout, True))
    monkeypatch.setattr(words, 'load_timeline_transcripts', lambda *args, **kwargs: {
        media: {source: fixture_stored(media, source)}})
    args = Namespace(client=object(), project='p', ref='cut', shot=None, run_missing=False,
                     placement=None, dry_run=False, draft=None, use_source=None, use_document=None)
    assert json_equal(cli_working._cmd_transcripts_refresh(args), 0)
    assert json_equal(checkout.path.read_bytes(), before)
    assert 'transcriptReferences' not in Checkout.load(checkout.path).bundle['parent']['config']['bundle']


@pytest.mark.parametrize('mode', ['source', 'document', 'default'])
def test_cli_refresh_parsing_and_saved_loader(mode, tmp_path, monkeypatch):
    from astrid.packs.timeline import cli as timeline_cli
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path)
    checkout.save(quiet=True)
    source = words.default_source_order()[0]
    media = checkout.bundle['parent']['registry']['assets']['audio']['media_id']
    stored = fixture_stored(media, source)
    monkeypatch.setattr(Checkout, 'open', classmethod(lambda cls, project, ref, client: checkout))
    monkeypatch.setattr(cli_working, 'working_copy', lambda parsed, create: (checkout, True))
    monkeypatch.setattr(words, 'load_timeline_transcripts', lambda *args, **kwargs: {media: {source: stored}})
    parser = timeline_cli.build_parser(None)
    if mode == 'default':
        seed = parser.parse_args(['transcripts', 'refresh', 'cut', '--project', 'p', '--use-source', source])
        assert json_equal(seed.handler(seed), 0)
    argv = ['transcripts', 'refresh', 'cut', '--project', 'p']
    if mode == 'source':
        argv += ['--use-source', source]
    elif mode == 'document':
        argv += ['--use-document', stored['document_id']]
    before = checkout.path.read_bytes()
    parsed = parser.parse_args(argv)
    assert json_equal(parsed.handler(parsed), 0)
    if mode == 'default':
        assert json_equal(checkout.path.read_bytes(), before)
    parent = Checkout.load(checkout.path).bundle['parent']
    expected_associations = [{
        'assetId': asset_id, 'documentId': stored['document_id'],
        'mediaId': media, 'sourceId': source,
    } for asset_id in ('audio', 'Q')]
    assert json_equal(parent['config']['bundle']['transcriptReferences']['associations'], expected_associations)
    loaded = load_provider_seed(tmp_path / 'provider.json', {
        'config': parent['config'], 'registry': parent['registry'], 'bundle': parent['config']['bundle'],
    }, checkout.path)
    assert json_equal(loaded['transcriptReferences']['associations'], expected_associations)
    assert json_equal(loaded['clipOrder'], {'picture': ['image', 'video'], 'sound': ['audio']})
    assert json_equal([(clip['id'], clip['asset']) for clip in loaded['config']['clips']], [
        ('image', 'image'), ('video', 'video'), ('audio', 'audio'),
    ])


def test_node_version_preflight(monkeypatch, tmp_path):
    from tests.editing_conformance.app_open.preflight import check
    node = tmp_path / 'node'
    node.write_text('#!/bin/sh\nprintf "v22.23.5\\n"\n')
    node.chmod(0o755)
    monkeypatch.setenv('ASTRID_APP_NODE', str(node))
    with pytest.raises(RuntimeError, match=r'Node version must be v20\.19\.4; got v22\.23\.5'):
        check(APP)
    monkeypatch.delenv('ASTRID_APP_NODE')
    with pytest.raises(RuntimeError, match='ASTRID_APP_NODE must name an absolute'):
        check(APP)


@pytest.mark.parametrize(('case', 'envelope_name'), [
    ('detached-move', 'shot:A'),
    ('cli-add-media', 'parent'),
    ('golden-duplicate', 'shot:shot-copy'),
], ids=['detached-move', 'cli-add-media', 'golden-duplicate'])
def test_saved_draft_rejects_malformed_unselected_envelope(case, envelope_name, tmp_path, monkeypatch):
    save_locked = Checkout._save_locked

    def corrupt_before_save(checkout, target, **kwargs):
        if case == 'golden-duplicate':
            shot_id = 'shot-copy'
            holder = checkout.bundle['shots'][shot_id]['internal_timeline']
            holder['bundle'] = {'itemsBySchemaRef': {}}
        elif target.is_file():
            # Leave the seed save valid. Corrupt the draft emitted by the edit.
            if case == 'detached-move':
                holder = checkout.bundle['shots']['A']['internal_timeline']
            else:
                holder = checkout.bundle['parent']['config']
            assert json_equal(holder['bundle'].pop('schema_version'), 1)
        return save_locked(checkout, target, **kwargs)

    monkeypatch.setattr(Checkout, '_save_locked', corrupt_before_save)
    diagnostic = rf'saved envelope {envelope_name}: TimelineBundleParseError:.*schema_version'
    with pytest.raises(AssertionError, match=diagnostic):
        if case == 'detached-move':
            test_detached_cli_edit_saved_app_loader(tmp_path)
        elif case == 'cli-add-media':
            test_detached_cli_add_media_app_loader(tmp_path, monkeypatch)
        else:
            test_native_bundle_saved_app_loader('recipe_m2_occurrence_duplicate.json', tmp_path)

    saved = json.loads((tmp_path / 'draft.json').read_text())
    if case == 'cli-add-media':
        envelope = saved['parent']['config']['bundle']
    else:
        shot_id = 'A' if case == 'detached-move' else 'shot-copy'
        assert any(json_equal(placement['shot_id'], shot_id) for placement in saved['placements'])
        envelope = saved['shots'][shot_id]['internal_timeline']['bundle']
    assert json_equal(envelope, {'itemsBySchemaRef': {}})


@pytest.mark.parametrize('case', ['raw-association', 'stored-extra', 'init-refresh',
                                  'milliseconds', 'default-refresh'])
def test_saved_draft_review_counterexamples(case, tmp_path, monkeypatch):
    import copy
    from astrid.sdk.timeline import checkout as checkout_module

    serialize = checkout_module._serialize
    corrupted = []

    def corrupt_serialized(document):
        text = serialize(document)
        raw = json.loads(text)
        parent = raw['parent']['config'].get('bundle') or {}
        associations = parent.get('transcriptReferences', {}).get('associations', [])
        if case == 'raw-association' and associations:
            associations[0]['_timeline'] = {'start': 0}
        elif case == 'init-refresh' and associations:
            del parent['schema_version']
        elif case == 'stored-extra' and 'structure_base' in raw:
            stored = raw['structure_base']
            extra = copy.deepcopy(stored['shots']['film'])
            extra['internal_timeline']['bundle'] = {'itemsBySchemaRef': {}}
            stored['shots']['unplaced-extra'] = extra
            assert all(not json_equal(row['shot_id'], 'unplaced-extra') for row in stored['placements'])
        elif case in ('milliseconds', 'default-refresh'):
            raw['shots']['A']['internal_timeline']['bundle'] = {'itemsBySchemaRef': {}}
        else:
            return text
        corrupted.append(raw)
        return json.dumps(raw)

    monkeypatch.setattr(checkout_module, '_serialize', corrupt_serialized)
    name = {'raw-association': 'parent', 'stored-extra': 'structure_base/shot:unplaced-extra',
            'init-refresh': 'parent', 'milliseconds': 'shot:A', 'default-refresh': 'shot:A'}[case]
    error = '_timeline' if case == 'raw-association' else 'schema_version'
    with pytest.raises(AssertionError, match=rf'saved envelope {name}: TimelineBundleParseError:.*{error}'):
        if case == 'raw-association':
            test_cli_refresh_parsing_and_saved_loader('source', tmp_path, monkeypatch)
        elif case == 'stored-extra':
            test_native_restructure_saved_app_loader(tmp_path)
        elif case == 'init-refresh':
            test_native_three_media_saved_loader('timeline.init', tmp_path, monkeypatch)
        elif case == 'milliseconds':
            test_saved_edit_non_null_occurrence_milliseconds_are_integers(tmp_path)
        else:
            test_refresh_default_without_choice_is_status_only(tmp_path, monkeypatch)
    assert json_equal(len(corrupted), 1)
    assert any(json_equal(json.loads(path.read_text()), corrupted[0]) for path in tmp_path.rglob('draft.json'))
