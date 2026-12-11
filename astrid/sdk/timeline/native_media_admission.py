"""Explicit media inputs for guarded document patches, captured by Runtime."""
from __future__ import annotations

import copy

from ._command_state import CommandError, equal
from ._preexisting import split_findings

PIN = {
    'type': 'object', 'additionalProperties': False,
    'required': ['media_id', 'content_digest'],
    'properties': {key: {'type': 'string', 'pattern': '^sha256:[0-9a-f]{64}$'}
                   for key in ('media_id', 'content_digest')},
}
SELECTION = {
    'type': 'object', 'additionalProperties': False,
    'required': ['asset', 'generation_id', 'variant_id', 'object_id', 'catalog_digest'],
    'properties': {key: {'type': 'string', 'minLength': 1} for key in
                   ('asset', 'generation_id', 'variant_id', 'object_id', 'catalog_digest')},
}
PARAMETERS = {
    'type': 'object', 'additionalProperties': False, 'required': ['inputs'],
    'properties': {'inputs': {'type': 'array', 'minItems': 1, 'uniqueItems': True,
        'items': {'type': 'object', 'additionalProperties': False, 'required': ['pin'],
                  'properties': {'pin': PIN, 'selection': SELECTION}}}},
}


def _registry_entries(bundle):
    """Yield ``((scope, asset), entry)`` for entries naming a catalog association."""
    parent = bundle['parent']
    scopes = [(('parent',), parent), (('config',), parent.get('config', {})),
              *((('shot', shot_id), shot['internal_timeline']) for shot_id, shot in bundle['shots'].items())]
    for scope_key, scope in scopes:
        registry = scope.get('registry') if isinstance(scope, dict) else None
        assets = registry.get('assets') if isinstance(registry, dict) else None
        if not isinstance(assets, dict):
            continue  # Registry shape is checked by the existing document rules.
        for asset, entry in assets.items():
            if isinstance(entry, dict) and ('generationId' in entry or 'variantId' in entry):
                yield (scope_key, asset), entry


def registry_selections(bundle):
    """Complete catalog associations in authored registries, without digest lookup.

    Incomplete entries are not associations; ``check_registry_associations``
    judges them, so reading any bundle (including an unchanged base) never raises.
    """
    for (_, asset), entry in _registry_entries(bundle):
        if entry.get('generationId') and entry.get('variantId'):
            yield {'asset': asset, 'generation_id': entry['generationId'],
                   'variant_id': entry['variantId'], 'object_id': entry.get('media_id')}


def check_registry_associations(candidate, base):
    """Refuse an incomplete association the candidate introduces or changes.

    An entry already incomplete and identical in ``base`` is pre-existing and
    stays editable (#387 pattern).
    """
    def incomplete(bundle):
        return {key: (entry.get('generationId'), entry.get('variantId'), entry.get('media_id'))
                for key, entry in _registry_entries(bundle)
                if not (entry.get('generationId') and entry.get('variantId'))}

    introduced, _ = split_findings(incomplete(candidate), incomplete(base))
    if introduced:
        raise CommandError('catalog association requires both generation and variant')


def capture_media_admissions(port, calls):
    """Called only by the provider with the authenticated request-private port."""
    from runtime_protocol.errors import ConflictError, NotFoundError, ValidationError

    def capture(reader, value, path):
        try:
            return reader(copy.deepcopy(value))
        except (ConflictError, NotFoundError, ValidationError) as exc:
            raise CommandError(str(exc), kind='dependency_changed' if isinstance(exc, ConflictError)
                               else 'invalid_media_selection', path=path) from exc

    verified = []
    for ordinal, call in enumerate(calls):
        if call['op'] != 'media.admit':
            continue
        for index, value in enumerate(call['args']['inputs']):
            pin = value['pin']
            path = ['commands', str(ordinal), 'args', 'inputs', str(index)]
            raw = capture(port.raw_media_info, pin, [*path, 'pin'])
            if raw.get('object_id') != pin['media_id'] or pin['content_digest'] != pin['media_id']:
                raise CommandError('Runtime raw media differs from the exact pin', kind='dependency_changed')
            verified.append({**raw, 'pin': copy.deepcopy(pin)})
            if 'selection' in value:
                selected = capture(port.selected_media, value['selection'], [*path, 'selection'])
                if (selected.get('selection') != value['selection']
                        or value['selection']['object_id'] != pin['media_id']):
                    raise CommandError('Runtime catalog selection differs from the media pin', kind='dependency_changed')
                verified.append(selected)
    return verified


def admit(ctx, command):
    if command['select'] is not None:
        raise CommandError('media admission has no document selection')
    for value in command['args']['inputs']:
        pin = value['pin']
        matches = [row for row in ctx.verified_media if equal(row.get('pin'), pin)]
        identity_fields = ('object_id', 'media_type', 'size', 'width', 'height', 'duration_seconds')
        if pin['media_id'] != pin['content_digest'] or not matches:
            raise CommandError('media admission requires exact Runtime input: no matching verified row',
                               kind='dependency_changed')
        differing = [key for key in identity_fields if any(
            not equal(row.get(key), matches[0].get(key))
            for row in matches[1:] if key in row or key in matches[0])]
        if matches[0].get('object_id') != pin['media_id'] or differing:
            fields = ', '.join(differing or ['object_id'])
            raise CommandError('media admission requires exact Runtime input: verified rows differ '
                               f'in {fields}', kind='dependency_changed')
        if not any(equal(row['pin'], pin) for row in ctx.record['dependencies']):
            ctx.dependency('media.input:' + pin['media_id'], 'media', pin)
        if 'selection' in value:
            selected = value['selection']
            if (selected['object_id'] != pin['media_id']
                    or not any(equal(row.get('selection'), selected) for row in ctx.verified_media)):
                raise CommandError('media admission requires exact Runtime catalog input', kind='dependency_changed')
            ctx.dependency('media.selection:' + selected['catalog_digest'], 'media', selected)


class CandidateAdmissionError(CommandError):
    """Deterministic missing/unused candidate evidence, not a head-move guard."""


def validate_admissions(bundle, calls, *, baseline=None, verified_media=None):
    """Check explicit-admission batches during detached/staged execution.

    Local callers execute patches and admission commands in separate stages.
    The provider reconciles the complete canonical candidate even when this
    stage has no explicit inputs. Supplying unrelated captures never declares
    a selection, and all existing explicit consumption checks still apply.
    """
    from astrid.core.timeline.authoring_bundle import compile_authoring_candidate

    inputs = [value for call in calls if call['op'] == 'media.admit' for value in call['args']['inputs']]
    if not inputs:
        return
    media = compile_authoring_candidate(bundle).publication['dependency_manifest']['media']
    if baseline is None:
        from .commit import bundle_from_document

        baseline = bundle_from_document(bundle['source_mapping']['_runtime_document'])
    try:
        check_registry_associations(bundle, baseline)
    except CommandError as exc:
        raise CandidateAdmissionError(str(exc), kind=exc.kind, ref=exc.ref, path=exc.path) from exc
    associations = list(registry_selections(bundle))
    evidence = list(registry_selections(baseline))
    if verified_media is None:
        # The legacy pure helper has no port/captures. Production execution
        # always supplies the captures; keep its detached shape check usable.
        evidence.extend(_association(value['selection']) for value in inputs if 'selection' in value)
    else:
        evidence.extend(_declared_selections(calls, verified_media))
    if _missing_association(associations, evidence):
        raise CandidateAdmissionError('new catalog association requires exact Runtime admission',
                                      kind='dependency_changed')
    for value in inputs:
        if value['pin'] not in media:
            raise CandidateAdmissionError('admitted media is not referenced by the candidate',
                                          kind='dependency_changed')
        if 'selection' in value and not any(equal(_association(value['selection']), row)
                                           for row in associations):
            raise CandidateAdmissionError('admitted catalog association is not referenced by the candidate',
                                          kind='dependency_changed')


# Exactly the existing native port-selection operations, not a document rule registry.
NATIVE_MEDIA_OPERATIONS = (
    'clip.add-media', 'clip.duplicate-media', 'clip.swap-media',
    'occurrence.add-media', 'occurrence.swap-media', 'placement.create', 'shot.pool',
)


def _association(selection, *, asset=None):
    return {'asset': selection['asset'] if asset is None else asset,
            'generation_id': selection['generation_id'], 'variant_id': selection['variant_id'],
            'object_id': selection['object_id']}


def _missing_association(associations, evidence):
    # Valid exact catalog identities are strings. Index them once, while
    # retaining the existing equality behavior for malformed legacy entries.
    def key(row):
        fields = tuple(row[name] for name in ('asset', 'generation_id', 'variant_id', 'object_id'))
        return fields if all(isinstance(value, str) for value in fields) else None

    exact, legacy = set(), []
    for row in evidence:
        identity = key(row)
        if identity is None:
            legacy.append(row)
        else:
            exact.add(identity)
    for row in associations:
        identity = key(row)
        if identity is not None:
            if identity not in exact:
                return True
        elif not any(equal(row, item) for item in legacy):
            return True
    return False


def _declared_selections(calls, verified_media):
    """Only exact authenticated captures declared by the commands can be evidence."""
    def verified(selection):
        return any(equal(row.get('selection'), selection) for row in verified_media)

    for call in calls:
        op, args = call['op'], call['args']
        if op == 'media.admit':
            for value in args['inputs']:
                if 'selection' in value and verified(value['selection']):
                    yield _association(value['selection'])
        elif op in NATIVE_MEDIA_OPERATIONS and 'media' in args:
            # The old selection in a swap/duplicate and a pool removal are
            # guards, not authority to introduce another registry binding.
            if op == 'shot.pool' and args.get('action') == 'remove':
                continue
            selection = args['media']
            if verified(selection):
                # Native parent birth explicitly supports this authored alias.
                alias = args['row']['asset'] if op == 'clip.add-media' else None
                yield _association(selection, asset=alias)


def _snapshot(bundle):
    """Use occurrence identity across physical sharing/forking and canonical reopen."""
    if 'placements' in bundle:
        bundle = {'parent': bundle['parent'], 'shots': {
            row['occurrence_id']: bundle['shots'][row['shot_id']]
            for row in bundle['placements']}}
    return {key: copy.deepcopy((entry.get('generationId'), entry.get('variantId'),
                                entry.get('media_id')))
            for key, entry in _registry_entries(bundle)}


def _document_snapshot(document):
    """Read the actual reachable canonical closure, not orphan working-copy shots."""
    parent = document['parent_revision']['payload']
    shots = {(row['shot_id'], row['revision_id']): row for row in document['shot_revisions']}
    internals = {row['revision_id']: row['payload'] for row in document['internal_timeline_revisions']}
    return _snapshot({'parent': parent, 'shots': {
        row['occurrence_id']: {'internal_timeline': internals[
            shots[row['shot_id'], row['shot_revision_id']]['internal_timeline_revision_id']]}
        for row in parent['occurrences']}})


def _complete(snapshot):
    return [{'asset': asset, 'generation_id': gen, 'variant_id': variant, 'object_id': obj}
            for (_, asset), (gen, variant, obj) in snapshot.items() if gen and variant]


def _incomplete(snapshot):
    return {key: value for key, value in snapshot.items() if not (value[0] and value[1])}


def _source_command(call):
    return (call['op'] in ('timeline.inverse', 'timeline.restore', 'timeline.duplicate')
            or call['op'] == 'occurrence.place-shared' and 'source_ref' in call['args'])


def _local_copy(call):
    return (call['op'] in ('occurrence.duplicate', 'occurrence.fork', 'timeline.restructure')
            or call['op'] == 'occurrence.place-shared' and 'source_ref' not in call['args'])


def capture_association_boundaries(resolver, calls, boundaries):
    """Observe trusted execution inputs only for history/copy operations.

    The next command's input (or final canonical output) is the executed
    transition. Never use a request's claimed after image as authority.
    Ordinary media edits do not pay for per-command snapshots.
    """
    if not any(_source_command(call) or _local_copy(call) for call in calls):
        return resolver

    def capture(ctx):
        boundaries.append(_snapshot(ctx.state.bundle))
        return resolver(ctx)

    return capture


def _source_evidence(calls, boundaries, final, baseline, sequential):
    """Preserve already authenticated closure and native structural authority.

    Source operations may introduce the exact associations they actually
    restore/copy. Local copies can carry an unchanged incomplete entry only
    from an already authorized input; they cannot launder a staged free edit.
    No ordinary patch obtains an exemption because it shares a batch with
    a restore, inverse or copy.
    """
    complete, incomplete = [], _incomplete(baseline)
    if not boundaries:
        return complete, incomplete
    if len(boundaries) != len(calls):
        raise CommandError('media association execution boundary is unavailable', kind='history_unavailable')
    if sequential:
        # V2 already captures actual canonical command boundaries. Use those
        # for physical doc.patch images instead of attributing their projection
        # to a later history/copy command. This is generated provider state.
        if [item['boundary']['command_ordinal'] for item in sequential] != list(range(len(calls))):
            raise CommandError('media association execution boundary is unavailable', kind='history_unavailable')
        transitions = [(_document_snapshot(item['input']), _document_snapshot(item['output']))
                       for item in sequential]
    else:
        transitions = zip(boundaries, [*boundaries[1:], final])
    for call, (before, after) in zip(calls, transitions):
        changed = {key: value for key, value in after.items()
                   if key not in before or not equal(before[key], value)}
        if _source_command(call):
            complete.extend(_complete(changed))
            incomplete.update(_incomplete(changed))
        elif _local_copy(call):
            for key, value in _incomplete(changed).items():
                if call['op'] == 'timeline.restructure':
                    retained = any(old_key[1] == key[1] and equal(old, value)
                                   and equal(before.get(old_key), old)
                                   for old_key, old in incomplete.items())
                else:
                    source = (('shot', call['select'].removeprefix('occurrence:')), key[1])
                    retained = (source in incomplete and equal(incomplete[source], value)
                                and equal(before.get(source), value))
                if retained:
                    incomplete[key] = value
    return complete, incomplete


def _referenced_media(document):
    # The canonical manifest also contains retained inputs. Those alone cannot
    # consume a redundant explicit admission; require a reachable payload.
    from astrid.core.timeline.authoring_bundle import _collect_media, _timeline_media_view, _without_meta

    return (_collect_media(_timeline_media_view(document['parent_revision']['payload'],
                                                include_parent_locations=True))
            | set().union(*(_collect_media(_without_meta(row['payload']))
                            for row in document['shot_revisions']))
            | set().union(*(_collect_media(_timeline_media_view(row['payload']))
                            for row in document['internal_timeline_revisions'])))


def reconcile_candidate_admissions(base_document, document, calls, verified_media, *, boundaries=(), sequential=()):
    """Reconcile the request-private evidence against the actual candidate.

    This is the provider's final gate, including batches with zero explicit
    admissions. Native selections and explicit admissions are one evidence set.
    No new/changed incomplete association may hide behind an unrelated edit.
    """
    baseline, final = _document_snapshot(base_document), _document_snapshot(document)
    associations = _complete(final)
    historical, incomplete = _source_evidence(calls, boundaries, final, baseline, sequential)
    evidence = [*_complete(baseline), *historical, *_declared_selections(calls, verified_media)]
    introduced, _ = split_findings(_incomplete(final), incomplete)
    if introduced:
        raise CommandError('catalog association requires both generation and variant',
                           kind='invalid_media_selection')
    if _missing_association(associations, evidence):
        raise CommandError('new catalog association requires exact Runtime admission',
                           kind='invalid_media_selection')
    inputs = [value for call in calls if call['op'] == 'media.admit' for value in call['args']['inputs']]
    if not inputs:
        return
    media = _referenced_media(document)
    for value in inputs:
        pin = value['pin']
        if (pin['media_id'] != pin['content_digest']
                or not any(equal(row.get('pin'), pin) and row.get('object_id') == pin['media_id']
                           for row in verified_media)):
            raise CommandError('media admission requires exact Runtime input', kind='invalid_media_selection')
        if pin['media_id'] not in media:
            raise CommandError('admitted media is not referenced by the candidate', kind='invalid_media_selection')
        if 'selection' in value:
            selected = value['selection']
            if (selected['object_id'] != pin['media_id']
                    or not any(equal(row.get('selection'), selected) for row in verified_media)):
                raise CommandError('media admission requires exact Runtime catalog input',
                                   kind='invalid_media_selection')
            if not any(equal(_association(selected), row) for row in associations):
                raise CommandError('admitted catalog association is not referenced by the candidate',
                                   kind='invalid_media_selection')
