"""Admission checks for the served Release 15 start of the R16 journey."""
import hashlib
import json

R15 = {'app': 'cc1d48f016fde55ad6b0609c619d8a4bcec56823',
       'agent': 'dc45d97c6bc2734cbfb9b2a25b43cb40ed5757e5',
       'runtime': '686ca695469bda48cd40a70824c4ccef2a137284'}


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
