"""Import a self-contained prepared live scene through Runtime and Timeline."""
from __future__ import annotations

import hashlib
import json
import math
import re
from pathlib import Path


def _digest(data):
    return 'sha256:' + hashlib.sha256(data).hexdigest()


def _finite_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def parse_prepared_scene(data: bytes) -> dict:
    try:
        text = data.decode('utf-8-sig', errors='strict')
    except UnicodeDecodeError as exc:
        raise ValueError('Prepared scene package is not valid UTF-8') from exc
    try:
        value = json.loads(text, parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)))
    except ValueError as exc:
        raise ValueError('Prepared scene package is not valid JSON') from exc
    if not isinstance(value, dict) or set(value) != {'manifest', 'entry', 'assets', 'html'}:
        raise ValueError('Prepared scene package has missing or unsupported fields')
    manifest, entry, html = value['manifest'], value['entry'], value['html']
    if not isinstance(manifest, dict) or set(manifest) != {'formatVersion', 'entry', 'duration', 'authoredFps'}:
        raise ValueError('Invalid prepared scene manifest or unsupported fields')
    name = manifest['entry']
    if (type(manifest['formatVersion']) not in (int, float) or manifest['formatVersion'] != 1
        or not isinstance(name, str) or not re.fullmatch(r'[a-zA-Z0-9_./-]+\.html', name)
        or '..' in name.split('/')
        or any(not _finite_number(manifest[k]) or manifest[k] <= 0
               for k in ('duration', 'authoredFps'))):
        raise ValueError('Invalid prepared scene manifest or timing')
    if value['assets'] != [] or not isinstance(value['assets'], list):
        raise ValueError('Prepared scene package must contain assets: []')
    if not isinstance(html, str) or not html:
        raise ValueError('Prepared scene package HTML entry is empty')
    try:
        html_bytes = html.encode('utf-8')
    except UnicodeEncodeError as exc:
        raise ValueError('Prepared scene HTML contains invalid UTF-8 text') from exc
    if (not isinstance(entry, dict) or set(entry) != {'digest', 'media_type', 'size', 'filename'}
        or not isinstance(entry.get('digest'), str) or not re.fullmatch(r'sha256:[0-9a-f]{64}', entry['digest'])
        or not _finite_number(entry.get('size'))
        or int(entry['size']) != entry['size'] or not 0 <= entry['size'] <= 9007199254740991
        or entry.get('filename') != name or entry.get('media_type') != 'text/html'):
        raise ValueError('Invalid prepared scene entry metadata')
    if entry['size'] != len(html_bytes) or entry['digest'] != _digest(html_bytes):
        raise ValueError('Prepared scene entry digest or size mismatch')
    return value


def _ingest(client, project, data, filename, media_type):
    result = client.media.import_bytes(project=project, data=data, filename=filename, media_type=media_type)
    if not result.ok:
        raise ValueError(f'Project object ingestion failed: {result.error.message}')
    row = result.data
    if not isinstance(row, dict) or not isinstance(row.get('object_id'), str) or not row['object_id']:
        raise ValueError('Project object ingestion returned invalid metadata')
    if row.get('digest') != _digest(data) or row.get('size') != len(data) or row.get('media_type') != media_type:
        raise ValueError('Project object ingestion metadata mismatch')
    if client.media.read_bytes(row['object_id']) != data:
        raise ValueError('Project object ingestion readback mismatch')
    return {'object_id': row['object_id'], 'digest': row['digest'], 'media_type': media_type,
            'size': len(data), 'filename': filename}


def import_prepared_scene(project, timeline, path, *, at=0, track='V1', clip_id=None, client=None,
                          from_=None, to=None):
    """Validate, ingest and commit a prepared scene; return the placement and receipt."""
    from .commit_session import open as open_timeline
    from astrid.packs.rendering.shared.live_scenes.package import validate_package

    prepared = parse_prepared_scene(Path(path).read_bytes())
    if not _finite_number(at) or at < 0:
        raise ValueError('at must be a finite nonnegative number')
    if not isinstance(track, str) or not track.strip():
        raise ValueError('track must be a nonempty string')
    if clip_id is not None and (not isinstance(clip_id, str) or not clip_id.strip()):
        raise ValueError('clip_id must be a nonempty string')
    duration = prepared['manifest']['duration']
    window = {}
    if from_ is not None or to is not None:
        start = 0 if from_ is None else from_
        end = duration if to is None else to
        if not _finite_number(start) or not _finite_number(end) or not 0 <= start < end <= duration:
            raise ValueError(f'source window must satisfy 0 <= from < to <= scene duration ({duration:g} s)')
        window = {'from': start, 'hold': end - start}
        if to is not None:
            window['to'] = to
    session = open_timeline(project, timeline, client=client)
    client = session.session.client
    project_id = session.session.project_id
    entry = _ingest(client, project_id, prepared['html'].encode('utf-8'), prepared['manifest']['entry'], 'text/html')
    body = json.dumps({'manifest': prepared['manifest'], 'entry': entry, 'assets': []}, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
    package = _ingest(client, project_id, body.encode('utf-8'), 'scene.package.json', 'application/json')
    scene = {'revision': package['digest'], 'source': {'objectId': package['object_id'], 'revision': package['digest']},
             'packageBody': body, 'html': prepared['html']}
    validate_package(scene)
    selected = {}
    def place(t):
        from astrid.core.timeline.track_appearance import stamp_new_track_appearance
        from ._command_state import State

        state = State(t.bundle)
        tracks = state.collection('parent', 'track')
        match = next((item for item in tracks if item.get('id') == track), None)
        if match is None:
            t.command({'schema_version': 1, 'op': 'track.create', 'version': '1',
                       'select': 'parent', 'args': {'row': stamp_new_track_appearance(
                           {'id': track, 'kind': 'visual', 'label': track})}}, label='Create track')
        elif match.get('kind') != 'visual':
            raise ValueError(f'Prepared scene placement track {track} is not visual')
        ids = {row.get('id') for row in State(t.bundle).collection('parent', 'clip')}
        chosen = clip_id or 'live-scene-import'
        if clip_id is None:
            suffix = 2
            while chosen in ids:
                chosen = f'live-scene-import-{suffix}'
                suffix += 1
        elif chosen in ids:
            raise ValueError(f'Prepared scene placement ID collision: {chosen}')
        row = {'id': chosen, 'track': track, 'at': at, 'clipType': 'haus.astrid.liveScene',
               'hold': duration, 'app': {'liveScene': scene}}
        row.update(window)
        t.command({'schema_version': 1, 'op': 'clip.add', 'version': '1',
                   'select': 'parent', 'args': {'row': row}}, label='Add prepared scene')
        selected['clip_id'] = chosen
    receipt = session.commit(place, label='Import prepared scene')
    return {'project_id': project_id, 'timeline_id': session.session.timeline_id, 'clip_id': selected['clip_id'],
            'revision': package['digest'], 'entry': entry, 'package': package, 'commit': receipt}
