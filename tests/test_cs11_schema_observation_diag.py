"""One-off isolated R15/R16 real installer schema observation; never merge."""
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

import pytest


@pytest.mark.timeout(1800)
def test_real_r15_r16_schema_observation(tmp_path):
    from astrid.installer.backend import Backend
    from astrid.installer.core import Version, inspect_schema, read_json, schema_unchanged

    agent = Path(__file__).resolve().parents[1]
    assert subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=agent, text=True).strip()
    root = tmp_path / 'program'
    data = tmp_path / 'data'
    home = tmp_path / 'witness-home'
    root.mkdir(); data.mkdir(); home.mkdir()
    os.environ.update(HOME=str(home), USERPROFILE=str(home), ASTRID_NO_BROWSER='1')
    uv = Path(shutil.which('uv')).resolve()
    raw = 'https://raw.githubusercontent.com/banodoco/astrid-app/a8f175583d94d42c6d637189743816b11dd126a2/public/install-manifest.json'
    with urllib.request.urlopen(raw, timeout=60) as response:
        previous = json.load(response)
    assert previous['agent']['sha'] == 'dc45d97c6bc2734cbfb9b2a25b43cb40ed5757e5'
    assert previous['runtime']['sha'] == '686ca695469bda48cd40a70824c4ccef2a137284'
    app = tmp_path / 'app'
    subprocess.run(['git', 'clone', '--quiet', 'https://github.com/banodoco/astrid-app.git', str(app)], check=True)
    subprocess.run(['git', 'checkout', '--quiet', 'a8f175583d94d42c6d637189743816b11dd126a2'], cwd=app, check=True)
    source = tmp_path / 'R15.json'; source.write_text(json.dumps(previous))
    tuple_path = tmp_path / 'tuple.json'
    subprocess.run(['node', 'scripts/installer/pin.mjs', 'a6f77f8357a19c8193531f4cfa2940ba1984e427', '--in', str(source), '--out', str(tuple_path)], cwd=app, check=True)
    candidate = json.loads(tuple_path.read_text())
    assert candidate['runtime']['sha'] == '6edc705decbd5218ac9bb4278d7655e6e7f67537'
    candidate['release'] = 16
    candidate['packs'] = {name: {'repo':'https://github.com/banodoco/poms_packs', 'commit':'601ae1a2ea19079191c410085f6b4fa1af403a9e', 'digest_rule':'pack-tree-v1', 'digest':digest} for name, digest in [('astrid_motion','be6abd1feb9759eca56364c6a2ccded470977aaf965a8e208cdd4f1bedcf77cf'), ('h3_nkd_steering','faeb64cae20990eb1c8859f299dac7e5c623df22ddaec33d218cbee90df22c52')]}
    # The historical installer is used to stage the historical release and
    # create its real workspace. Its result crosses only a JSON boundary.
    oldsrc = tmp_path / 'oldsrc'
    subprocess.run(['git', 'worktree', 'add', '--detach', str(oldsrc), previous['agent']['sha']], cwd=agent, check=True)
    out = tmp_path / 'prior.json'
    script = '''import json,sys\nfrom pathlib import Path\nfrom astrid.installer.backend import Backend\nfrom astrid.installer.core import switch\nroot,data,uv,manifest,out=map(Path,sys.argv[1:])\nb=Backend(root,root/'prior.log',uv)\nv=b.stage(json.loads(manifest.read_text()),root,data)\nrealm=b.create(v,data)\nswitch(root,v)\nout.write_text(json.dumps({'version':v.document(),'realm':realm}))\n'''
    env = dict(os.environ, PYTHONPATH=str(oldsrc))
    subprocess.run([sys.executable, '-c', script, str(root), str(data), str(uv), str(source), str(out)], cwd=oldsrc, env=env, check=True, timeout=3600)
    record = json.loads(out.read_text()); old = Version.load(record['version']); realm = record['realm']
    backend = Backend(root, root / 'candidate.log', uv)
    new = backend.stage(candidate, root, data)
    a = inspect_schema(backend, old, realm, require_current=False)
    b = inspect_schema(backend, new, realm, require_current=False)
    result = schema_unchanged(backend, old, new, realm)
    assert result == (a == b and b['identity']['version'] == b['target'])
    print('SCHEMA-OBSERVATION ' + json.dumps({'agent_previous':previous['agent']['sha'], 'agent_candidate':candidate['agent']['sha'], 'runtime_previous':previous['runtime']['sha'], 'runtime_candidate':candidate['runtime']['sha'], 'old_observation':a,'candidate_observation':b,'schema_unchanged':result}, sort_keys=True), flush=True)
