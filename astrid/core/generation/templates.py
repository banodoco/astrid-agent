"""Discovery and strict filling of installed generation request templates."""
from __future__ import annotations

import copy
import json
import math
import re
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


# A scalar tag selector must identify exactly one input. An explicitly
# indexed pair is ordered by its distinct authored positions, not list order.
_TAG = re.compile(
    r"inputs\[use=([a-z0-9-]+(?:\|[a-z0-9-]+)*)(?:,for=([a-zA-Z0-9_-]+))?(?:,at=(-?\d+))?\]"
    r"(?:\[(\d+)/(\d+)\])?(?:\.([a-z_]+))?"
)


def _shot_id(shot):
    occurrence = shot.get('occurrence') or {}
    return occurrence.get('shot_id') or shot.get('shot_id') or occurrence.get('occurrence_id') or '<unknown>'


def _tagged_value(hole, shot, selector):
    tags, target, at, index, count, field = selector.groups()
    tag_set = set(tags.split('|'))
    label = f"shot {_shot_id(shot)!r}, tag {tags!r}, hole {hole['name']!r}"
    inputs = (shot.get('shot') or {}).get('inputs', [])
    if not isinstance(inputs, list):
        raise ValueError(f"{label}: missing tagged input (convert the shot plan first)")
    matches = [row for row in inputs if isinstance(row, dict) and row.get('use') in tag_set
               and (target is None or row.get('for') == target)
               and (at is None or row.get('at') == int(at))]
    if not matches:
        raise ValueError(f"{label}: missing tagged input")
    if index is not None:
        i, n = int(index), int(count)
        if i >= n or len(matches) != n:
            problem = 'missing' if len(matches) < n else 'ambiguous'
            raise ValueError(f"{label}: {problem} tagged inputs; expected exactly {n}, found {len(matches)}")
        positions = [row.get('at') for row in matches]
        if (any(type(at) not in (int, float) or not math.isfinite(at) for at in positions)
                or len(set(positions)) != n):
            raise ValueError(f"{label}: ambiguous tagged inputs; distinct at positions are required")
        matches = [sorted(matches, key=lambda row: row['at'])[i]]
    for row in matches:
        for kind in ('clip', 'from'):
            if kind in row:
                raise ValueError(f"{label}: tag {row['use']!r}: {kind} input cannot be resolved by this path")
    if field is not None:
        if len(matches) != 1:
            raise ValueError(f"{label}: ambiguous tagged input ({len(matches)} matches)")
        if field not in matches[0] or 'make' in matches[0]:
            raise ValueError(f"{label}: missing tagged input field {field!r}")
        return matches[0][field]

    # Array holes deliberately admit several tagged inputs. The recipe owns
    # their request-field projection; the generic engine knows no model roles.
    projections = hole.get('tag_items')
    if not isinstance(projections, dict) or set(projections) != tag_set:
        raise ValueError(f"{label}: missing or invalid tag_items projection")

    def project(spec, row):
        if isinstance(spec, dict):
            if 'field' in spec:
                key = spec['field']
                if key not in row:
                    raise ValueError(f"{label}: missing tagged input field {key!r} for {row.get('use')!r}")
                # An optional field can gate a recipe-owned literal as well
                # as supply its own value (e.g. a ranged reference modality).
                return spec['literal'] if 'literal' in spec else row[key]
            return {key: project(value, row) for key, value in spec.items()
                    if not (isinstance(value, dict) and value.get('optional') is True
                            and value.get('field') not in row)}
        if isinstance(spec, list):
            return [project(value, row) for value in spec]
        return spec

    return [project(projections[row['use']], row) for row in matches]


def fill(document, assignments=(), shot=None):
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
        if not isinstance(next(iter(source.values())), str) or hole.get('type') not in ('string', 'number', 'integer', 'boolean', 'object', 'array') or not isinstance(hole.get('help'), str):
            raise ValueError(f'hole {name!r} has an invalid declaration; source {source!r}')
        holes[name] = hole
    values = {}
    def label(name):
        source = holes[name]['source']
        if shot is None and _TAG.fullmatch(source.get('shot', '')):
            return f"hole {name!r} (source --set {name}, tagged source {source!r})"
        return f"hole {name!r} (source {source!r})"
    for item in assignments:
        name, sep, raw = item.partition('=')
        if not sep or name not in holes:
            raise ValueError(f'unknown hole {name!r}; source --set {name}=JSON')
        if name in values:
            raise ValueError(f'duplicate fill for {label(name)}')
        source = holes[name]['source']
        tagged = _TAG.fullmatch(source.get('shot', ''))
        if source != {'set': name} and not (tagged and shot is None):
            if tagged and shot is not None:
                raise ValueError(f"shot {_shot_id(shot)!r}, tag {tagged.group(1)!r}: {label(name)} cannot be filled by --set")
            raise ValueError(f'{label(name)} cannot be filled by --set')
        try:
            values[name] = json.loads(raw, parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)))
        except ValueError as exc:
            raise ValueError(f'{label(name)} requires JSON: {exc}') from exc
    for name, hole in holes.items():
        source = hole['source']
        kind, key = next(iter(source.items()))
        tagged = _TAG.fullmatch(key) if kind == 'shot' else None
        if tagged:
            if shot is not None:
                values[name] = _tagged_value(hole, shot, tagged)
            elif name not in values and 'standalone_default' in hole:
                values[name] = hole['standalone_default']
        elif kind != 'set' and shot is not None:
            value = shot.get(kind)
            try:
                for part in key.split('.'):
                    value = value[part]
            except (KeyError, TypeError):
                raise ValueError(f'missing fill for {label(name)}') from None
            values[name] = value
        if name not in values:
            raise ValueError(f'missing fill for {label(name)}')
        value = values[name]
        typ = hole['type']
        good = {'string': lambda v: isinstance(v, str), 'number': lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v), 'integer': lambda v: isinstance(v, int) and not isinstance(v, bool), 'boolean': lambda v: isinstance(v, bool), 'object': lambda v: isinstance(v, dict), 'array': lambda v: isinstance(v, list)}[typ](value)
        if not good:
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
