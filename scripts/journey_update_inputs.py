"""Validate the caller-selected served release and candidate identities."""
from __future__ import annotations

import hashlib
import json
import re

_SHA = re.compile(r'[0-9a-f]{40}')


def admit_served(raw: bytes, *, release: int, app: str, observed_app: str) -> dict:
    """Bind a captured App build and manifest to independently supplied inputs."""
    if type(release) is not int or release < 1:
        raise ValueError('served release must be a positive integer')
    if not isinstance(app, str) or not _SHA.fullmatch(app) or observed_app != app:
        raise ValueError('served App build identity differs from input')
    manifest = json.loads(raw)
    if not isinstance(manifest, dict) or type(manifest.get('release')) is not int or manifest['release'] != release:
        raise ValueError('served manifest release differs from input')
    pins = {}
    for name in ('agent', 'runtime'):
        value = manifest.get(name)
        sha = value.get('sha') if isinstance(value, dict) else None
        if not isinstance(sha, str) or not _SHA.fullmatch(sha):
            raise ValueError(f'served {name} pin is missing or malformed')
        pins[name] = sha
    return {'app': app, **pins, 'release': release, 'manifest_sha256': hashlib.sha256(raw).hexdigest()}


def admit_candidate(raw: bytes, candidate: dict, *, served_release: int) -> dict:
    """Bind the candidate tuple and manifest bytes, and enforce update direction."""
    if type(served_release) is not int or served_release < 1:
        raise ValueError('served release must be a positive integer')
    if not isinstance(candidate, dict) or any(not isinstance(candidate.get(k), str)
            or not _SHA.fullmatch(candidate[k]) for k in ('app', 'agent', 'runtime', 'pinokio')):
        raise ValueError('candidate requires full App, Agent, Runtime and Pinokio SHAs')
    if hashlib.sha256(raw).hexdigest() != candidate.get('manifest_sha256'):
        raise ValueError('candidate manifest hash mismatch')
    manifest = json.loads(raw)
    if not isinstance(manifest, dict) or type(manifest.get('release')) is not int or manifest['release'] <= served_release:
        raise ValueError('candidate release must be newer than served release')
    for name in ('agent', 'runtime'):
        pin = manifest.get(name)
        if not isinstance(pin, dict) or pin.get('sha') != candidate[name]:
            raise ValueError(f'candidate {name} pin mismatch')
    return manifest
