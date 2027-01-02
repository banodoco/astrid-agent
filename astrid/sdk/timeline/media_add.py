"""One parent media birth using managed import and the registered SDK recipes."""
from __future__ import annotations

import copy
import hashlib
import inspect
import uuid
from collections.abc import Mapping
from pathlib import Path

from astrid.core.timeline.track_appearance import stamp_new_track_appearance

from ._command_state import State
from ._common import TimelineEditError
from ._recording import active
from .capture import number
from .outbox import request_bytes


def existing_selectors(transport, project, digest):
    """Return the one catalog variant already holding this digest, else None.

    Zero or several matches return None so the caller falls back to the
    idempotent managed import instead of guessing between variants.
    """
    from astrid.sdk.pagination import paged_rows

    matches = []
    for generation in paged_rows(transport.list_generations, project) or []:
        for variant in paged_rows(transport.list_variants, generation['generation_id']) or []:
            if variant.get('object_id') == digest:
                matches.append({'asset': variant['variant_id'],
                                'generation_id': generation['generation_id'],
                                'variant_id': variant['variant_id']})
    return matches[0] if len(matches) == 1 else None


def _media_kind(source, verified):
    """The media kind for a local source, from the verified pin or the file name."""
    media_type = verified.get('media_type')
    if not isinstance(media_type, str) or '/' not in media_type:
        import mimetypes

        media_type = mimetypes.guess_type(Path(source).name)[0] or ''
    return media_type.split('/', 1)[0]


def _with_local_dimensions(verified, source, metadata=None):
    """Carry probed still dimensions into capture when Runtime omits them.

    A visual file whose resolution cannot be determined is refused rather than
    registered without one: a resolution-less image or video clip later renders
    as "property resolution is missing or invalid".
    """
    width, height = verified.get('width'), verified.get('height')
    if (type(width) is int and type(height) is int and width > 0 and height > 0):
        return verified
    probe_error = None
    if metadata is None:
        from astrid.core.media import MediaProbeError
        from astrid.sdk.authoring_media import _metadata

        try:
            metadata = _metadata(source)
        except (MediaProbeError, OSError, ValueError) as exc:
            metadata, probe_error = None, exc
    width, height = (metadata or {}).get('width'), (metadata or {}).get('height')
    if type(width) is int and type(height) is int and width > 0 and height > 0:
        return {**verified, 'width': width, 'height': height}
    if _media_kind(source, verified) in ('image', 'video'):
        detail = f': {probe_error}' if probe_error is not None else ''
        raise TimelineEditError(f'cannot determine the resolution of {str(source)!r}{detail}; '
                                'use a readable image or video file')
    return verified


def _pinned_selectors(transport, project, source):
    """The ``{asset, generation_id, variant_id}`` pin for a ``variant:<id>`` handle or import result.

    Plan 80 IP-1: a caller that already imported through
    :meth:`RemoteMedia.import_media_file` may place its result directly, and a
    ``variant:<id>`` handle names one existing catalog variant. Both resolve to
    the same immutable pin the local-file and handle paths produce.
    """
    from astrid.sdk.pagination import paged_rows
    from astrid.sdk.timeline_media_replacement import _SELECTION_KEYS

    if isinstance(source, str) and source.startswith('variant:'):
        variant_id = source[len('variant:'):]
        generations = paged_rows(transport.list_generations, project)
        if generations is None:
            raise TimelineEditError('could not read the project media catalog')
        for generation in generations:
            variants = paged_rows(transport.list_variants, generation['generation_id'])
            if variants is None:
                raise TimelineEditError('could not read the project media catalog')
            if any(variant.get('variant_id') == variant_id for variant in variants):
                return {'asset': variant_id, 'generation_id': generation['generation_id'],
                        'variant_id': variant_id}
        raise TimelineEditError(f'unknown variant handle variant:{variant_id}; use an existing '
                                'catalog variant, a timeline asset key, or a local file')
    if isinstance(source, Mapping) and not _SELECTION_KEYS <= set(source):
        variant_id = source.get('variant_id')
        generation_id = source.get('generation_id')
        if (isinstance(variant_id, str) and variant_id
                and isinstance(generation_id, str) and generation_id):
            return {'asset': variant_id, 'generation_id': generation_id, 'variant_id': variant_id}
    return None


def _selection(session, bundle, source):
    from astrid.core.media import MediaProbeError
    from astrid.sdk.authoring_media import _metadata, _staged_local_media
    from astrid.sdk.media_handles import resolve_media_handle
    from astrid.sdk.pagination import paged_rows
    from astrid.sdk.timeline_media_replacement import _SELECTION_KEYS, _plain, _verified

    transport, project = session.client._remote._transport, session.project_id
    selectors = _pinned_selectors(transport, project, source)
    if selectors is not None:
        pin = _plain(transport.get_project_media_selection(project, selectors))
        if not isinstance(pin, Mapping) or pin.get('variant_id') != selectors['variant_id']:
            raise TimelineEditError('media selection changed its variant identity; retry the import')
        return _verified(transport, project, pin)
    if isinstance(source, Mapping):
        return _verified(transport, project, source)
    path = Path(source).expanduser()
    transfer = None
    if path.is_file():
        from astrid.sdk.remote import _file_identity, clone_first_media_import

        try:
            metadata = _metadata(path)
        except (MediaProbeError, OSError, ValueError) as exc:
            raise TimelineEditError(f'invalid local media {str(path)!r}: {exc}; '
                                    'use a readable image, video, or audio file') from exc
        if metadata['media_type'].split('/')[0] not in ('image', 'video', 'audio'):
            raise TimelineEditError('media layers require an image, video, or audio file')
        # Timeline add keeps the digest: its cache and its idempotency key need
        # it, so it names the exact file the clone route must find, and the
        # stream it falls back to sends the same bytes under the same key.
        import_key = 'timeline-media-' + hashlib.sha256(request_bytes(metadata)).hexdigest()
        dimensions = {name: metadata[name] for name in ('width', 'height', 'duration_seconds') if name in metadata}

        def stream():
            with _staged_local_media(path, metadata, TimelineEditError(
                'local media changed during import; retry after the file is saved'
            )) as payload:
                return transport.import_project_media(
                    project, payload, size=metadata['size'],
                    media_type=metadata['media_type'], filename=metadata['filename'],
                    expected_digest=metadata['digest'], idempotency_key=import_key, **dimensions,
                )

        imported, transfer = clone_first_media_import(
            transport, project=project, path=path, identity=_file_identity(path),
            media_type=metadata['media_type'], filename=metadata['filename'],
            dimensions=dimensions, expected_digest=metadata['digest'],
            key=import_key, stream=stream,
        )
        imported = _plain(imported)
        selectors = {'asset': imported['variant_id'], 'generation_id': imported['generation_id'],
                     'variant_id': imported['variant_id']}
    else:
        entry = State(bundle).registry('parent').get('assets', {}).get(source)
        if isinstance(entry, Mapping) and entry.get('generationId') and entry.get('variantId'):
            selectors = {'asset': source, 'generation_id': entry['generationId'],
                         'variant_id': entry['variantId']}
        else:
            descriptor, _ = resolve_media_handle(session.client, project, source)
            digest = descriptor['digest']

            def catalog_matches():
                generations = paged_rows(transport.list_generations, project)
                if generations is None:
                    raise TimelineEditError('could not read the project media catalog')
                matches = []
                for generation in generations:
                    variants = paged_rows(transport.list_variants, generation['generation_id'])
                    if variants is None:
                        raise TimelineEditError('could not read the project media catalog')
                    for variant in variants:
                        if variant.get('object_id') == digest:
                            matches.append({'asset': variant['variant_id'],
                                            'generation_id': generation['generation_id'],
                                            'variant_id': variant['variant_id']})
                return matches

            matches = catalog_matches()
            if not matches:
                from .store import catalog_project_object

                catalog_project_object(transport, project, digest)
                matches = catalog_matches()
            if len(matches) != 1:
                raise TimelineEditError('media handle needs one exact catalog variant; use a local file '
                                        'or an existing timeline asset key')
            selectors = matches[0]
            pin = _plain(transport.get_project_media_selection(project, selectors))
            if not isinstance(pin, Mapping) or pin.get('object_id') != digest:
                raise TimelineEditError('media handle catalog selection changed its object identity')
            return _verified(transport, project, pin)
    pin = _plain(transport.get_project_media_selection(project, selectors))
    verified = _verified(transport, project, pin)
    if path.is_file():
        verified = (verified[0], {**_with_local_dimensions(verified[1], path, metadata),
                                  'transfer': transfer})
    return verified


def _placement_commands(bundle, pin, verified, *, on, duration, track, clip_id, values=None,
                        asset_alias=None, create_track=True, label=None):
    """Build the shared native track and media placement recipe.

    ``create_track`` lets a caller that already checked the track exists (a
    generation destination) refuse instead of quietly creating it, so a track
    deleted while a run was in flight is a reported failure, not a stray lane.
    """
    kind = verified['media_type'].split('/', 1)[0]
    if kind not in ('image', 'video', 'audio'):
        raise TimelineEditError('verified media must be an image, video, or audio file')
    state_view = State(bundle)
    if track is None:
        track = 'V1'
        if kind == 'audio':
            lane = next((candidate for candidate in state_view.collection('parent', 'track')
                         if candidate.get('kind') == 'audio' and candidate.get('role', 'output') == 'output'
                         and active(candidate)), None)
            if lane is not None:
                track = lane['id']
            else:
                existing = {row.get('id') for row in state_view.collection('parent', 'track')}
                suffix = 1
                while f'A{suffix}' in existing:
                    suffix += 1
                track = f'A{suffix}'
    lane = state_view.entity('parent/track:' + track, optional=True)
    expected_lane = 'audio' if kind == 'audio' else 'visual'
    if lane is not None and (lane.get('kind') != expected_lane or lane.get('role', 'output') != 'output'):
        suggestion = 'A1' if kind == 'audio' else 'V1'
        raise TimelineEditError(f'track {track!r} is not an {expected_lane} output track; use --track {suggestion}')
    if lane is not None and not active(lane):
        suggestion = 'A1' if kind == 'audio' else 'V1'
        raise TimelineEditError(f'track {track!r} is not active; use --track {suggestion}')
    if kind in ('video', 'audio'):
        media_duration = verified.get('duration_seconds')
        if (isinstance(media_duration, (int, float)) and not isinstance(media_duration, bool)
                and media_duration > 0 and duration > media_duration
                and round(duration * 1000) <= round(float(media_duration) * 1000)):
            # A hold rounded up by less than a millisecond ends at the media end.
            duration = float(media_duration)
    row = {'id': clip_id or 'clip-' + uuid.uuid4().hex,
           'clipType': 'audio' if kind == 'audio' else 'media', 'track': track,
           'asset': asset_alias or pin['asset'], 'at': on, 'hold': duration, **dict(values or {})}
    if label is not None:
        row['label'] = label
    if kind in ('video', 'audio'):
        row.update({'from': 0, 'to': duration, 'speed': 1})
    commands = []
    if lane is None:
        if not create_track:
            raise TimelineEditError(f'track {track!r} does not exist on this timeline')
        commands.append({'schema_version': 1, 'op': 'track.create', 'version': '1',
                         'select': 'parent', 'args': {'row': stamp_new_track_appearance(
                             {'id': track, 'kind': expected_lane, 'label': track})}})
    commands.append({'schema_version': 1, 'op': 'clip.add-media', 'version': '1',
                     'select': 'parent', 'args': {'row': row, 'media': pin}})
    return commands


def add_media(session, source, *, on, duration, track, clip_id, values,
              idempotency_key, dry_run, via, create_track=True):
    """Capture once, including IDs/import selection, then retry the original request.

    The editor's empty drop authors a parent clip, not a synthetic shot. A missing
    output track and the clip are one commit_many batch. Catalog import is the
    existing independent managed-media operation, never a timeline publication.
    """
    on, duration = number(on, 'on'), number(duration, 'duration', positive=True)
    if on < 0:
        raise TimelineEditError('on must not be negative')
    if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key.strip()):
        raise TimelineEditError('idempotency key must be nonempty')
    if track is not None and (not isinstance(track, str) or not track.strip()):
        raise TimelineEditError('media track must be a nonempty track ID')
    if {'id', 'clipType', 'track', 'asset', 'at', 'hold', 'from', 'to', 'speed'}.intersection(values or {}):
        raise TimelineEditError('media identity and timing must use the add_media arguments')
    intent = {'source': dict(source) if isinstance(source, Mapping) else str(source),
              'on': on, 'duration': duration, 'track': track,
              'clip_id': clip_id, 'values': dict(values or {})}
    with session.outbox.locked():
        state = session._state()
    previous = state.get('acknowledged', {}).get(idempotency_key)
    if previous is not None:
        return session.retry(idempotency_key, matches=lambda _: previous.get('media_input') == intent,
                             dry_run=dry_run, via=via)
    if state['pending'] or state['flight'] is not None:
        if state.get('media_input') != intent:
            raise TimelineEditError('pending intent differs; retry the original edit and key first')
        return session.flush(idempotency_key=idempotency_key, dry_run=dry_run, via=via)

    capture = getattr(session, '_capture_bundle', None)
    captured_parameter = inspect.signature(session.commit_many).parameters.get('_captured')
    paired_capture = (callable(capture) and captured_parameter is not None
                      and captured_parameter.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD,
                                                      inspect.Parameter.KEYWORD_ONLY))
    captured_bundle = capture(state, for_execution=True) if paired_capture else session._bundle(state)
    bundle = copy.deepcopy(captured_bundle)
    local_source = not isinstance(source, Mapping) and Path(source).expanduser().is_file()
    pin, verified = _selection(session, bundle, source)
    commands = _placement_commands(bundle, pin, verified, on=on, duration=duration,
                                   track=track, clip_id=clip_id, values=values,
                                   create_track=create_track)
    # Capture/validate the entire batch before persisting its input descriptor.
    from .commands import execute

    commands = execute(bundle, commands, verified_media=[verified]).commands
    imports = ([{
        'object_id': pin['object_id'],
        'generation_id': pin['generation_id'],
        'variant_id': pin['variant_id'],
        'catalog_write': True,
        'retained_on_undo': True,
    }] if local_source else [])
    with session.outbox.locked():
        if session._state() != state:
            raise TimelineEditError('outbox changed during capture; retry the original edit first')
        state['media_input'] = copy.deepcopy(intent)
        if imports:
            state['media_imports'] = copy.deepcopy(imports)
        else:
            state.pop('media_imports', None)
        session.outbox.write(state)
        captured_state = copy.deepcopy(state)
    capture_kwargs = {'_captured': (captured_state, captured_bundle)} if paired_capture else {}
    return session.commit_many(commands, idempotency_key=idempotency_key, dry_run=dry_run,
                               via=via, verified_media=[verified], label='Add media',
                               **capture_kwargs)
