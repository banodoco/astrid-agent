"""Fail-closed adapter for row 4's saved-provider snapshot projection."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

SHA = re.compile(r'^[0-9a-f]{40}$')
DIGEST = re.compile(r'^[0-9a-f]{64}$')
SNAPSHOTS = ('before-update', 'after-rollback', 'after-re-update')


def load_snapshot(path: Path, *, snapshot: str, agent_sha: str, app_sha: str, seed: Path) -> dict:
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or type(data.get('format_version')) is not int or data['format_version'] != 1:
        raise ValueError('missing or unsupported projection format')
    if snapshot not in SNAPSHOTS or data.get('snapshot') != snapshot:
        raise ValueError('snapshot identity mismatch')
    for key, expected in (('agent_sha', agent_sha), ('app_sha', app_sha)):
        if not isinstance(expected, str) or not SHA.fullmatch(expected) or data.get(key) != expected:
            raise ValueError(f'{key} identity mismatch')
    # Use JavaScript's JSON number/string encoding, exactly as the projection does.
    js = """const fs=require('fs'),c=require('crypto');
const s=v=>Array.isArray(v)?v.map(s):v&&typeof v==='object'?Object.fromEntries(Object.keys(v).sort().map(k=>[k,s(v[k])])):v;
const x=JSON.parse(fs.readFileSync(process.argv[1],'utf8'));
if (!x.config || !x.registry || !x.bundle) throw Error('missing saved provider seed');
process.stdout.write(c.createHash('sha256').update(JSON.stringify(s(x.bundle))).digest('hex'));"""
    actual = subprocess.run(['node', '-e', js, str(seed)], check=True, capture_output=True, text=True).stdout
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


def expected_move(projection: dict, *, clip_id: str, old_start: float, new_start: float) -> dict:
    """Apply the one documented placement edit to an independently captured projection."""
    import copy
    import math
    if not isinstance(projection, dict) or not isinstance(clip_id, str) or not clip_id:
        raise ValueError('a projection and clip id are required')
    if any(type(value) not in (int, float) or not math.isfinite(value) or value < 0
           for value in (old_start, new_start)):
        raise ValueError('clip positions must be finite nonnegative seconds')
    result = copy.deepcopy(projection)
    clips, rows = result.get('clips'), result.get('rows')
    if not isinstance(clips, list) or not isinstance(rows, list):
        raise ValueError('projection clips and rows are required')
    matches = [clip for clip in clips if isinstance(clip, dict) and clip.get('id') == clip_id]
    actions = [action for row in rows if isinstance(row, dict) and isinstance(row.get('actions'), list)
               for action in row['actions'] if isinstance(action, dict) and action.get('id') == clip_id]
    if len(matches) != 1 or len(actions) != 1:
        raise ValueError('the edited clip and action must each appear exactly once')
    clip, action = matches[0], actions[0]
    start, end = action.get('start'), action.get('end')
    if (type(clip.get('at')) not in (int, float) or clip['at'] != old_start
            or type(start) not in (int, float) or start != old_start
            or type(end) not in (int, float) or not math.isfinite(end) or end < start):
        raise ValueError('the starting clip and action placement must match')
    clip['at'], action['start'], action['end'] = new_start, new_start, end + (new_start - old_start)
    return result


def compare(snapshots: list[dict], *, expected: dict, candidate_saved: dict) -> dict:
    """Compare each stage to its own expected state and rollback to candidate save.

    The caller must capture expected states independently and document edits.
    """
    if len(snapshots) != 3 or [s.get('snapshot') for s in snapshots] != list(SNAPSHOTS):
        raise ValueError('all three ordered snapshots are required')
    if not isinstance(expected, dict) or set(expected) != set(SNAPSHOTS) or not isinstance(candidate_saved, dict) or not candidate_saved:
        raise ValueError('independent expected states and candidate-saved projection are required')
    if any(not isinstance(expected[name], dict) or not expected[name] for name in SNAPSHOTS):
        raise ValueError('each expected projection must be present')
    changes = {s['snapshot']: differences(expected[s['snapshot']], s['projection']) for s in snapshots}
    changes['candidate-saved-to-rollback'] = differences(candidate_saved, snapshots[1]['projection'])
    return {'ok': not any(changes.values()), 'differences': changes,
            'excluded_fields': {s['snapshot']: s['excluded_fields'] for s in snapshots}}


def project(command: list[str], *, snapshot: str, seed: Path, agent_sha: str, app_sha: str,
            edited_clip_id: str, edited_start_seconds: float, output: Path, app: Path) -> dict:
    """Run the row 4 positional CLI from its App checkout and validate stdout."""
    if not command:
        raise ValueError('row 4 projection command is required')
    import os
    output.unlink(missing_ok=True)
    env = dict(os.environ, ASTRID_APP_ROOT=str(app.resolve()), TSX_TSCONFIG_PATH=str(app.resolve() / 'tsconfig.json'))
    result = subprocess.run([*command, str(seed.resolve()), snapshot, agent_sha, app_sha,
                             edited_clip_id, str(edited_start_seconds)], cwd=app, env=env,
                            check=True, capture_output=True, text=True)
    if not result.stdout.strip():
        raise ValueError('projection returned empty output')
    output.write_text(result.stdout, encoding='utf-8')
    return load_snapshot(output, snapshot=snapshot, agent_sha=agent_sha, app_sha=app_sha, seed=seed)
