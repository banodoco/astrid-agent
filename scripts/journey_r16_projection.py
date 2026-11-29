"""Fail-closed adapter for row 4's *proposed* version 1 snapshot projection.

The executable interface and selected fields are pending row 4; this module only
validates and compares its documented output, never fabricates a projection.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
from pathlib import Path

SHA = re.compile(r'^[0-9a-f]{40}$')
DIGEST = re.compile(r'^[0-9a-f]{64}$')
SNAPSHOTS = ('before-update', 'after-rollback', 'after-re-update')


def load_snapshot(path: Path, *, snapshot: str, agent_sha: str, app_sha: str, bundle: Path) -> dict:
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or type(data.get('format_version')) is not int or data['format_version'] != 1:
        raise ValueError('missing or unsupported projection format')
    if snapshot not in SNAPSHOTS or data.get('snapshot') != snapshot:
        raise ValueError('snapshot identity mismatch')
    for key, expected in (('agent_sha', agent_sha), ('app_sha', app_sha)):
        if not isinstance(expected, str) or not SHA.fullmatch(expected) or data.get(key) != expected:
            raise ValueError(f'{key} identity mismatch')
    actual = hashlib.sha256(bundle.read_bytes()).hexdigest()
    if not DIGEST.fullmatch(str(data.get('source_bundle_sha256', ''))) or data['source_bundle_sha256'] != actual:
        raise ValueError('bundle digest mismatch')
    if not isinstance(data.get('projection'), dict) or not data['projection']:
        raise ValueError('projection missing or empty')
    if not isinstance(data.get('excluded_fields'), list):
        raise ValueError('excluded_fields missing')
    for item in data['excluded_fields']:
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) and item[k] for k in ('path', 'reason', 'source')):
            raise ValueError('excluded field needs path, reason and source evidence')
    return data


def differences(left, right, path='$') -> list[str]:
    if type(left) is not type(right):
        return [path]
    if isinstance(left, dict):
        return [p for key in sorted(left.keys() | right.keys()) for p in
                ([f'{path}.{key}'] if key not in left or key not in right else differences(left[key], right[key], f'{path}.{key}') )]
    if isinstance(left, list):
        result = []
        for index in range(max(len(left), len(right))):
            child = f'{path}[{index}]'
            result.extend([child] if index >= len(left) or index >= len(right) else differences(left[index], right[index], child))
        return result
    return [] if left == right else [path]


def compare(snapshots: list[dict]) -> dict:
    if len(snapshots) != 3 or [s.get('snapshot') for s in snapshots] != list(SNAPSHOTS):
        raise ValueError('all three ordered snapshots are required')
    changes = {s['snapshot']: differences(snapshots[0]['projection'], s['projection']) for s in snapshots[1:]}
    return {'ok': not any(changes.values()), 'differences': changes,
            'excluded_fields': {s['snapshot']: s['excluded_fields'] for s in snapshots}}


def project(command: list[str], *, snapshot: str, bundle: Path, agent_sha: str, app_sha: str, output: Path) -> dict:
    """Assumed CLI until row 4 supplies one; command must write an output file."""
    if not command:
        raise ValueError('row 4 projection command is required')
    output.unlink(missing_ok=True)
    subprocess.run([*command, '--snapshot', snapshot, '--bundle', str(bundle), '--agent-sha', agent_sha,
                    '--app-sha', app_sha, '--out', str(output)], check=True)
    return load_snapshot(output, snapshot=snapshot, agent_sha=agent_sha, app_sha=app_sha, bundle=bundle)
