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
