"""Preliminary refresh witness; other writers remain unimplemented."""
import json
import os
import subprocess
from argparse import Namespace
from pathlib import Path

from astrid.packs.timeline import cli_working
from astrid.sdk.timeline import words
from astrid.sdk.timeline_checkout import Checkout
from tests.sdk.test_timeline_transcript_refresh import MEDIA_A, _bundle, _clip, _stored

APP = Path(__file__).resolve().parents[3] / 'astrid-app'
BRIDGE = Path(__file__).parent / 'app_open' / 'open-bundle.mts'


def open_bundle(path):
    env = dict(os.environ, TSX_TSCONFIG_PATH=str(APP / 'tsconfig.json'))
    return subprocess.run([str(APP / 'node_modules/.bin/tsx'), str(BRIDGE), str(path)],
                          cwd=APP, env=env, text=True, capture_output=True)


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
    assert cli_working._cmd_transcripts_refresh(args) == 0
    reloaded = Checkout.load(working.path)
    bundle = reloaded.bundle['parent']['config']['bundle']
    assert bundle['transcriptReferences']['associations'][0]['assetId'] == 'a'
    seed = {'bundle': bundle}
    path = tmp_path / 'seed.json'
    path.write_text(json.dumps(seed))
    result = open_bundle(path)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)['transcriptReferences'] == bundle['transcriptReferences']
    del bundle['transcriptReferences']['associations'][0]['assetId']
    path.write_text(json.dumps(seed))
    result = open_bundle(path)
    assert result.returncode != 0 and 'assetId' in result.stderr
    print('assetId mutation diagnostic:', result.stderr)
    bundle['transcriptReferences']['associations'][0]['assetId'] = 'a'
    del bundle['schema_version']
    path.write_text(json.dumps(seed))
    result = open_bundle(path)
    assert result.returncode != 0 and 'schema_version' in result.stderr
    print('schema mutation diagnostic:', result.stderr)


def test_recipe_saved_provider_has_three_media(tmp_path, monkeypatch):
    from tests.editing_conformance.app_open.fixture_recipe import build

    checkout = build(tmp_path / 'first')
    build(tmp_path / 'second')
    first = json.loads((tmp_path / 'first' / 'manifest.json').read_text())
    second = json.loads((tmp_path / 'second' / 'manifest.json').read_text())
    assert first['media'] == second['media']
    checkout.clip('video').on(2)
    checkout.save(quiet=True)
    source = words.default_source_order()[0]
    media = checkout.bundle['parent']['registry']['assets']['audio']['media_id']
    stored = {media: {source: _stored(media, source, [(0, 0.5, 'fixture')])}}
    monkeypatch.setattr(Checkout, 'open', classmethod(lambda cls, project, ref, client: checkout))
    monkeypatch.setattr(cli_working, 'working_copy', lambda parsed, create: (checkout, True))
    monkeypatch.setattr(words, 'load_timeline_transcripts', lambda *args, **kwargs: stored)
    args = Namespace(client=object(), project='p', ref='cut', shot=None, run_missing=False,
                     placement=None, dry_run=False, draft=None, use_source=source, use_document=None)
    assert cli_working._cmd_transcripts_refresh(args) == 0
    parent = Checkout.load(checkout.path).bundle['parent']
    assert parent['config']['bundle']['transcriptReferences']['associations']
    seed = {'config': parent['config'], 'registry': parent['registry'], 'bundle': parent['config']['bundle']}
    path = tmp_path / 'seed.json'
    path.write_text(json.dumps(seed))
    result = open_bundle(path)
    assert result.returncode == 0, result.stderr
    loaded = json.loads(result.stdout)
    assert loaded['clipOrder']['picture'] == ['image', 'video']
    assert loaded['clipOrder']['sound'] == ['audio']
    assert next(action for row in loaded['rows'] for action in row['actions'] if action['id'] == 'video')['start'] == 2
