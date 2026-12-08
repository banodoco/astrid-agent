"""Discovery and strict filling of installed generation request templates."""
from __future__ import annotations

import copy
import json
import math
from pathlib import Path


def installed():
    from astrid.skills.discovery import list_extras, list_skills
    mains = list_skills()
    rows = []
    for skill in [*mains, *list_extras(mains)]:
        # A pack's main skill is also its pack recipe directory. Use the
        # generation entry id as its namespace when a matching entry exists.
        namespace = skill.skill_id
        if skill.skill is None:
            candidates = [p for p in (skill.skill_dir / 'recipes').glob('*.json')]
            for path in candidates:
                document = read(path)
                namespace = document['template'].get('namespace', skill.skill_id)
                rows.append((f"{namespace}:{document['template']['name']}", path, document))
        else:
            for path in (skill.skill_dir / 'recipes').glob('*.json'):
                document = read(path)
                rows.append((f"{namespace}:{document['template']['name']}", path, document))
    return sorted(rows, key=lambda row: row[0])


def read(path):
    document = json.loads(Path(path).expanduser().read_text(encoding='utf-8'))
    if not isinstance(document, dict) or not isinstance(document.get('template'), dict) or not isinstance(document.get('request'), dict):
        raise ValueError(f'{path}: recipe needs template and request objects')
    meta = document['template']
    if not isinstance(meta.get('name'), str) or not isinstance(meta.get('purpose'), str) or not isinstance(meta.get('holes'), list):
        raise ValueError(f'{path}: recipe needs a name, purpose and holes')
    return document


def find(name):
    path = Path(name).expanduser()
    if path.is_file():
        return read(path)
    rows = installed()
    matches = [row for row in rows if row[0] == name or (':' not in name and row[0].split(':', 1)[1] == name)]
    if len(matches) > 1:
        raise ValueError(f"ambiguous template {name!r}; choose: " + ', '.join(row[0] for row in matches))
    if not matches:
        raise ValueError(f'unknown template {name!r}')
    return matches[0][2]


_TYPE_CHECKS = {
    'string': lambda v: isinstance(v, str),
    'number': lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v),
    'integer': lambda v: isinstance(v, int) and not isinstance(v, bool),
    'boolean': lambda v: isinstance(v, bool),
    'object': lambda v: isinstance(v, dict),
    'array': lambda v: isinstance(v, list),
}


def fill(document, assignments=(), shot=None):
    """Fill a recipe's holes; an unfilled hole takes its declared ``default``."""
    holes = {}
    for hole in document['template']['holes']:
        if not isinstance(hole, dict) or not isinstance(hole.get('name'), str):
            raise ValueError('invalid hole declaration')
        name = hole['name']
        if name in holes:
            raise ValueError(f'duplicate hole declaration {name!r}')
        source = hole.get('source')
        if not isinstance(source, dict) or len(source) != 1 or next(iter(source)) not in ('set', 'shot', 'occurrence'):
            raise ValueError(f'hole {name!r} needs exactly one set, shot or occurrence source')
        if not isinstance(next(iter(source.values())), str) or hole.get('type') not in _TYPE_CHECKS or not isinstance(hole.get('help'), str):
            raise ValueError(f'hole {name!r} has an invalid declaration; source {source!r}')
        # A declared default is checked even when a fill replaces it, so a bad
        # recipe fails for every caller rather than only for those who omit it.
        if 'default' in hole and not _TYPE_CHECKS[hole['type']](hole['default']):
            raise ValueError(f"hole {name!r} (source {source!r}) default {hole['default']!r} requires {hole['type']}")
        holes[name] = hole
    values = {}
    def label(name):
        return f"hole {name!r} (source {holes[name]['source']!r})"
    for item in assignments:
        name, sep, raw = item.partition('=')
        if not sep or name not in holes:
            raise ValueError(f'unknown hole {name!r}; source --set {name}=JSON')
        if name in values:
            raise ValueError(f'duplicate fill for {label(name)}')
        if holes[name]['source'] != {'set': name}:
            raise ValueError(f'{label(name)} cannot be filled by --set')
        try:
            values[name] = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except ValueError as exc:
            raise ValueError(f'{label(name)} requires JSON: {exc}') from exc
    for name, hole in holes.items():
        source = hole['source']
        kind, key = next(iter(source.items()))
        if kind != 'set' and shot is not None:
            value = shot.get(kind)
            try:
                for part in key.split('.'):
                    value = value[part]
            except (KeyError, TypeError):
                if 'default' not in hole:
                    raise ValueError(f'missing fill for {label(name)}') from None
            else:
                values[name] = value
        if name not in values:
            if 'default' not in hole:
                raise ValueError(f'missing fill for {label(name)}')
            values[name] = copy.deepcopy(hole['default'])
        value = values[name]
        typ = hole['type']
        if not _TYPE_CHECKS[typ](value):
            raise ValueError(f'{label(name)} requires {typ}')
    def reject_nested_markers(value, name):
        if isinstance(value, dict):
            if '$hole' in value:
                raise ValueError(f"leftover marker {value['$hole']!r} in {label(name)}")
            for child in value.values():
                reject_nested_markers(child, name)
        elif isinstance(value, list):
            for child in value:
                reject_nested_markers(child, name)
    for name, value in values.items():
        reject_nested_markers(value, name)
    used = set()
    def substitute(value):
        if isinstance(value, dict):
            if '$hole' in value:
                name = value['$hole']
                if len(value) != 1 or not isinstance(name, str) or name not in holes:
                    raise ValueError(f'leftover marker {name!r}; source undeclared')
                used.add(name)
                return copy.deepcopy(values[name])
            return {k: substitute(v) for k, v in value.items()}
        if isinstance(value, list):
            return [substitute(v) for v in value]
        return value
    result = substitute(document['request'])
    unused = set(holes) - used
    if unused:
        name = sorted(unused)[0]
        raise ValueError(f'{label(name)} has no marker')
    return result


def occurrence_media(shot, occurrence):
    """Project a single placed media clip; refuse compositions needing editorial choice."""
    from astrid.core.timeline.shot_composition_projection import (
        _placement_speed,
        _source_offset_seconds,
        _timeline_clip,
    )

    internal = shot.get('internal_timeline') or shot.get('base_internal_timeline') or {}
    tracks = {row.get('id'): row.get('kind') for row in internal.get('tracks', [])}
    clips = [row for row in internal.get('clips', [])
             if (row.get('asset') or row.get('asset_id')) and tracks.get(row.get('track')) not in ('audio', 'voice', 'voiceover', 'vo', 'music', 'sound', 'sfx')]
    if len(clips) != 1:
        choices = ', '.join(str(row.get('id') or row.get('asset')) for row in clips) or 'none'
        raise ValueError(f'occurrence {occurrence.get("occurrence_id")!r} needs one visual media clip; choices: {choices}')
    clip = _timeline_clip(clips[0], path='occurrence.clip')
    if clip.get('clipType', clip.get('type', 'media')) != 'media':
        raise ValueError(f'occurrence {occurrence.get("occurrence_id")!r} clip {clip.get("id")!r} is not plain media')
    if _placement_speed(occurrence.get('speed', 1), path='occurrence') != 1 or clip.get('speed', 1) != 1:
        raise ValueError('occurrence media requires unit playback speed')
    offset = _source_offset_seconds(occurrence, path='occurrence')
    duration = occurrence.get('duration_ms', 0) / 1000
    clip_at = clip.get('at', 0)
    if clip_at != 0:
        raise ValueError(f'occurrence {occurrence.get("occurrence_id")!r} clip {clip.get("id")!r} does not start at the shot origin')
    start = clip.get('from', 0) + offset
    end = start + duration
    if start < clip.get('from', 0) or not duration or 'to' not in clip or end > clip['to']:
        raise ValueError(f'occurrence {occurrence.get("occurrence_id")!r} is not covered by clip {clip.get("id")!r}')
    asset = (internal.get('registry') or {}).get('assets', {}).get(clip['asset'], {})
    media = asset.get('media_id')
    if not isinstance(media, str) or not media:
        raise ValueError(f'occurrence {occurrence.get("occurrence_id")!r} clip {clip.get("id")!r} has no media_id in its registry')
    return {'media': media, 'range': [start, end], 'clip_id': clip.get('id')}
