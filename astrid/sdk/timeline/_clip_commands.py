"""Literal parent clip creation; media and occurrence authoring follow separately.

The row is authored JSON, appended exactly as supplied. As in main's
authoring-bundle compiler, at/hold are seconds and are not quantized or
normalized at creation. Frame rounding belongs to timing evaluation.
"""
from __future__ import annotations

import copy

from ._command_state import CommandError
from ._recording import active
from .capture import RELATIONS, number
from .units import LIVE_SCENE, live_scene_duration


def _check_world_window(row):
    """A world clip may start inside its scene: 0 <= from < to <= manifest.duration, speed > 0."""
    if row.get('speed') is not None:
        number(row['speed'], 'row.speed', positive=True)
    source_in = None if row.get('from') is None else number(row['from'], 'row.from')
    source_out = None if row.get('to') is None else number(row['to'], 'row.to')
    if source_in is not None and source_in < 0:
        raise CommandError('row.from must not be negative', kind='unsupported_timing')
    if source_in is not None and source_out is not None and source_out <= source_in:
        raise CommandError('row.to must be greater than row.from', kind='unsupported_timing')
    limit = live_scene_duration(row.get('app'))
    if limit is None:
        return
    if source_out is not None and source_out > limit:
        raise CommandError(f'row.to {source_out:g} s is beyond the scene duration ({limit:g} s)',
                           kind='unsupported_timing')
    if source_in is not None and source_in >= limit:
        raise CommandError(f'row.from {source_in:g} s must be inside the scene (0-{limit:g} s)',
                           kind='unsupported_timing')


def _check_new_clip_size(row):
    """The byte cap is for newly authored clips; clip.move/set/trim/split/delete never apply it."""
    from .prepared_scene import check_clip_byte_cap

    try:
        check_clip_byte_cap(row)
    except ValueError as exc:
        raise CommandError(str(exc), kind='unsupported_size') from exc


def clip_add(ctx, command):
    if command['select'] != 'parent':
        raise CommandError('clip.add v1 requires parent ownership; occurrence creation is unsupported')
    row = command['args']['row']
    number(row['at'], 'row.at')
    number(row['hold'], 'row.hold', positive=True)
    if row['at'] < 0:
        raise CommandError('row.at must not be negative')
    if row['clipType'].lower() in ('media', 'image', 'video', 'audio'):
        raise CommandError('clip.add v1 does not support media clips', kind='unsupported_media')
    # Main treats even a null media-selector key as a selection. Do not turn
    # it into absence or silently manufacture registry/media authority.
    for key in ('asset', 'asset_id', 'media_id', 'object_id'):
        if key in row:
            raise CommandError(f'clip.add v1 does not support {key}', kind='unsupported_media')
    world = row['clipType'] == LIVE_SCENE
    if world:
        _check_world_window(row)
        _check_new_clip_size(row)
    for key in ('sourceURL', 'sourceUrl', 'source_url', 'src', 'source_uuid', 'source',
                *(() if world else ('from', 'to')), 'from_ms', 'to_ms', 'at_ms', 'duration', 'duration_ms',
                'time_map', 'timeMap', 'clips', 'children', 'clip_type', 'anchor'):
        if row.get(key) is not None:
            raise CommandError(f'clip.add v1 does not support {key}', kind='unsupported_timing')
    if not world and row.get('speed') is not None and (isinstance(row['speed'], bool) or row['speed'] != 1):
        raise CommandError('clip.add v1 requires literal hold timing without speed changes',
                           kind='unsupported_timing')
    app = row.get('app')
    if app is not None and not isinstance(app, dict):
        raise CommandError('clip.add intent container must be object or null')
    nested = app.get('astrid') if isinstance(app, dict) else None
    if nested is not None and not isinstance(nested, dict):
        raise CommandError('clip.add intent container must be object or null')
    for container in (row, app, nested):
        if isinstance(container, dict):
            for key in (*RELATIONS, 'anchor', 'standin', 'standin_intent'):
                if container.get(key) is not None:
                    raise CommandError(f'clip.add v1 does not support {key}', kind='unsupported_timing')
    ref = 'parent/track:' + row['track']
    for key in ('id', 'kind', 'role', 'enabled', 'active', 'disabled', 'hidden', 'deleted'):
        ctx.read(ref, [key])
    track = ctx.state.entity(ref, optional=True)
    if track is None:
        raise CommandError('clip.add destination track is missing', kind='identity_conflict', ref=ref)
    if track.get('kind') not in ('visual', 'audio') or track.get('role', 'output') != 'output':
        raise CommandError('clip.add requires an output track', ref=ref)
    if not active(track):
        raise CommandError('clip.add requires an active track', ref=ref)
    ctx.bind('add.track', ref)
    ctx.create('parent', 'clip', row)


def capture_clip_add(bundle, owner, row):
    """Capture through native execution; the caller allocates row.id beforehand."""
    from .commands import execute

    return execute(bundle, [{'schema_version': 1, 'op': 'clip.add', 'version': '1',
                             'select': owner, 'args': {'row': copy.deepcopy(row)},
                             'intent': {}}]).commands[0]
