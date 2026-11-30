"""Admission checks for the served Release 15 start of the R16 journey."""
import hashlib
import json
from pathlib import Path
import subprocess

R15 = {'app': 'cc1d48f016fde55ad6b0609c619d8a4bcec56823',
       'agent': 'dc45d97c6bc2734cbfb9b2a25b43cb40ed5757e5',
       'runtime': '686ca695469bda48cd40a70824c4ccef2a137284'}


def installed_manifest_bytes(raw: bytes) -> bytes:
    """Reproduce the installer's sorted JSON write, retaining every manifest field."""
    return (json.dumps(json.loads(raw), indent=2, sort_keys=True) + '\n').encode('utf-8')


def admit_served_manifest(raw: bytes, *, served_app_sha: str) -> dict:
    """Caller must independently capture the served App identity; do not infer it from its manifest."""
    if served_app_sha != R15['app']:
        raise ValueError('served App identity is not published Release 15')
    manifest = json.loads(raw)
    if not isinstance(manifest, dict) or type(manifest.get('release')) is not int or manifest['release'] != 15:
        raise ValueError('served manifest is not Release 15')
    for name in ('agent', 'runtime'):
        value = manifest.get(name)
        if not isinstance(value, dict) or value.get('sha') != R15[name]:
            raise ValueError(f'served {name} identity is not published Release 15')
    return {'app': served_app_sha, 'agent': R15['agent'], 'runtime': R15['runtime'],
            'release': 15, 'manifest_sha256': hashlib.sha256(raw).hexdigest()}


def admit_candidate(manifest: dict, candidate: dict, raw: bytes) -> None:
    """Require the exact supplied candidate manifest and a release newer than R15."""
    import re
    if not isinstance(candidate, dict) or any(not isinstance(candidate.get(k), str) or
            not re.fullmatch(r'[0-9a-f]{40}', candidate[k]) for k in ('app', 'agent', 'runtime')):
        raise ValueError('candidate requires full App, Agent and Runtime SHAs')
    if not isinstance(manifest, dict) or type(manifest.get('release')) is not int or manifest['release'] <= 15:
        raise ValueError('candidate must be newer than Release 15')
    if hashlib.sha256(raw).hexdigest() != candidate.get('manifest_sha256'):
        raise ValueError('candidate manifest hash mismatch')
    if json.loads(raw) != manifest:
        raise ValueError('candidate manifest document differs from hashed bytes')
    for name in ('agent', 'runtime'):
        if not isinstance(manifest.get(name), dict) or manifest[name].get('sha') != candidate[name]:
            raise ValueError(f'candidate {name} pin mismatch')


def export_release15(app: Path, output: Path, *, served_app_sha: str) -> tuple[Path, dict]:
    """Export pinned git blobs, bound to an independently captured served App SHA."""
    if app.is_symlink() or not app.is_dir():
        raise ValueError('R15 App checkout must be a non-symlink directory')
    def git(*args):
        return subprocess.run(['git', '-C', str(app), *args], check=True, capture_output=True).stdout
    actual = git('rev-parse', 'HEAD').decode().strip()
    if actual != R15['app']:
        raise ValueError('R15 App checkout is not the pinned commit')
    raw = git('show', f'{actual}:public/install-manifest.json')
    receipt = admit_served_manifest(raw, served_app_sha=served_app_sha)
    output.mkdir(parents=True, exist_ok=True)
    blobs = {'install-manifest.json': raw}
    for name in ('install', 'install.ps1'):
        blobs[name] = git('show', f'{actual}:public/{name}')
    (output / 'public').mkdir(exist_ok=True)
    (output / 'install-manifest.json').write_bytes(raw)
    for name in ('install', 'install.ps1'):
        (output / 'public' / name).write_bytes(blobs[name])
    receipt['bootstrap_sha256'] = {name: hashlib.sha256(body).hexdigest() for name, body in blobs.items()
                                   if name != 'install-manifest.json'}
    return output / 'install-manifest.json', receipt
