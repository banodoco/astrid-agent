"""CC-13R: exact inverse address/refusal equivalence and canonicalization work bound."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

from astrid.sdk.timeline import _commit_patch as patch
from astrid.sdk.timeline._command_state import CommandError, equal, present
from astrid.sdk.timeline._commit_patch import (
    Closure, _managed_boundaries, _materialization_sites, canonical_site,
)
from astrid.sdk.timeline.commit import bundle_from_document


# Frozen pre-index resolver from a13adcf1, including its original linear scan.
def _reference_resolver(entries, head_bundle, *, load_boundary, load_history=None):
    """Normalize inverse captures at their accepted boundary through R1 edge proofs."""
    from types import SimpleNamespace

    from astrid.sdk.timeline._command_state import logical_address
    from astrid.sdk.timeline._step_undo import validate_nested_history

    landing = Closure(head_bundle)
    transitions, missing, contexts, owners = [], set(), {}, {}
    for entry in entries:
        validate_nested_history(entry, load_history)
        before, after = (Closure(bundle) for bundle in load_boundary(entry))
        for old_images, old_rows, new_images, new_rows, records, step in _managed_boundaries(entry, before, after):
            _materialization_sites(entry, old_images, old_rows, new_images, new_rows, records, step,
                                   transitions, missing, [], include_inverse_stages=True)
            boundary = SimpleNamespace(images={'parent': before.images['parent'], **old_images},
                document={'parent_revision': {'payload': {'occurrences': old_rows}}})
            output = SimpleNamespace(images={'parent': after.images['parent'], **new_images},
                document={'parent_revision': {'payload': {'occurrences': new_rows}}})
            boundary.resolve = lambda ref, scope=boundary: Closure.resolve(scope, ref)
            output.resolve = lambda ref, scope=output: Closure.resolve(scope, ref)
            for record in records:
                for capture in [*record['writes'], *record['reads'], *record['derived_writes'],
                                *record['selections'], *record['bindings']]:
                    stage = step.get('_inverse_stage') if step is not None else None
                    if stage is not None and capture in record['writes']:
                        start, end = stage['boundary']['native_write_range']
                        if not any(capture is write for write in record['writes'][start:end]):
                            continue
                    if any(capture is write for write in record['writes']):
                        contexts[id(capture)] = boundary, output
                    else:
                        contexts.setdefault(id(capture), (boundary, output))
            if step is not None:
                for dependency in step.get('dependencies', []):
                    if id(dependency) in contexts:
                        continue
                    contexts[id(dependency)] = boundary, output
                    # Generated field dependencies retain the native read's
                    # owner only when that exact input site has one provenance.
                    if dependency['kind'] == 'field' and not any(
                            binding.get('key') == 'commit.read' and binding.get('dependency') == dependency
                            for record in records for binding in record['bindings']):
                        sources = {read['ref'].split('/', 1)[0] if read['ref'].startswith('occurrence:')
                                   and '/' in read['ref'] else None
                                   for record in records for read in record['reads']
                                   if canonical_site(boundary, read['ref'], read['path'])
                                   == (dependency['ref'], dependency['path'])
                                   and equal(read['state'], dependency['state'])}
                        if len(sources) == 1:
                            owners[id(dependency)] = sources.pop()

    def continuation(ref, owner):
        seen = set()
        while ref not in landing.images and ref not in ('parent', 'timeline'):
            if ref in seen:
                raise CommandError('cyclic inverse materialization history', kind='history_unavailable', ref=ref)
            seen.add(ref)
            successors = {new for old, new, source_owner in transitions
                          if old == ref and (owner is None or source_owner == owner)}
            if ref in missing:
                raise CommandError('missing authenticated materialization history', kind='history_unavailable', ref=ref)
            if not successors:
                break  # An authenticated removal keeps its immutable identity.
            if len(successors) != 1:
                raise CommandError('inverse image has ambiguous successors', kind='binding_changed', ref=ref)
            ref = successors.pop()
        return ref

    def resolve(capture, ref, path):
        boundary, output = contexts.get(id(capture), (None, None))
        if boundary is None:
            boundary = output = landing  # Earlier commands in this new batch.
        owner = owners.get(id(capture))
        if ref.startswith('occurrence:') and '/' in ref:
            owner = ref.split('/', 1)[0]
        elif capture.get('key') == 'commit.materialization':
            owner = capture['owner'].removesuffix('/shot')
        return site(boundary, output, ref, path, owner)

    def site(boundary, output, ref, path, owner):
        if ref.startswith(('internal-revision:', 'shot-revision:')):
            physical, path = ref, list(path)
        else:
            try:
                physical, path = canonical_site(boundary, ref, path)
            except CommandError as exc:
                if exc.kind != 'outside_closure':
                    raise
                physical, path = canonical_site(output, ref, path)
            except KeyError:
                physical, path = canonical_site(output, ref, path)
        if physical == 'timeline' and ref.startswith('shot:'):
            # Native aggregate roots retain their allocation identity. They
            # include authored shot and internal data, unlike a payload ref.
            return logical_address(ref, path)
        if '/collection:' in ref:
            path = [*path, ('shape',)]
        path = tuple(('id', token[3:]) if isinstance(token, str) and token.startswith('id:')
                     else ('occurrence_id', token[14:]) if isinstance(token, str)
                     and token.startswith('occurrence_id:') else token for token in path)
        return logical_address(continuation(physical, owner), path)

    return resolve


CORPUS_PATH = 'tests/fixtures/long_lived/large-shots-616.json'
CORPUS_COMMIT = 'a36ce1171b512e271583c21877b494158a9ba4ed'
CORPUS_DIGEST = '25c2065848ae49130ae44f9d16d24da5bacd7ad49e509bce2e11febc0c660f94'


def _corpus():
    root = Path(__file__).resolve().parents[2]
    path = root / CORPUS_PATH
    # The CC-13R task base precedes the Plan 63 corpus merge. The Focused
    # checkout has full Git history, including the retained Plan 63 task ref.
    # Read that immutable blob without fetching, writing or changing any pin.
    raw = (path.read_bytes() if path.is_file() else subprocess.check_output(
        ['git', 'show', f'{CORPUS_COMMIT}:{CORPUS_PATH}'], cwd=root))
    assert hashlib.sha256(raw).hexdigest() == CORPUS_DIGEST
    return json.loads(raw)


def _bytes(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'),
                      ensure_ascii=False, allow_nan=False).encode('utf-8')


def _result(action):
    try:
        return {'address': action()}
    except CommandError as exc:
        return {'refusal': exc.to_json(), 'message': str(exc)}


def _entry(reads, dependencies, bindings=()):
    record = {'ordinal': 0, 'command': {'op': 'fixture'}, 'writes': [],
              'derived_writes': [], 'reads': reads, 'selections': [],
              'created': [], 'bindings': list(bindings)}
    return {'publication_id': 'fixture', 'records': {'commands': [record],
            'steps': [{'id': 'fixture-step', 'command_ordinals': [0],
                       'patch': [], 'dependencies': dependencies}]}}


def _read_pair(reads, dependencies, native, native_path, physical, physical_path, value):
    read = {'ref': native, 'path': native_path, 'state': present(value)}
    dependency = {'kind': 'field', 'ref': physical, 'path': physical_path,
                  'state': present(value)}
    reads.append(read)
    dependencies.append(dependency)


def test_large_shots_resolver_index_equivalence(monkeypatch):
    # Real verified corpus boundary, with field observations over every parent
    # and child clip plus each occurrence. This is a resolver control, not a
    # claim that these synthetic captures are Runtime-authenticated history.
    document = _corpus()
    bundle = bundle_from_document(document)
    closure = Closure(bundle)
    images = closure.images
    parent = closure.document['parent_revision']['payload']
    assert len(parent['clips']) == 616
    assert len(parent['occurrences']) == 49
    reads, dependencies = [], []
    for row in parent['clips']:
        identity = row['id']
        for field in ('at', 'hold'):
            if field in row:
                _read_pair(reads, dependencies, 'parent/clip:' + identity, [field],
                           'parent', ['config', 'clips', 'id:' + identity, field],
                           row[field])
    child_count = 0
    for row in parent['occurrences']:
        occurrence = 'occurrence:' + row['occurrence_id']
        _read_pair(reads, dependencies, occurrence, ['duration_ms'], 'parent',
                   ['occurrences', 'occurrence_id:' + row['occurrence_id'], 'duration_ms'],
                   row['duration_ms'])
        shot = images['shot-revision:' + row['shot_revision_id']]
        internal = 'internal-revision:' + shot['internal_timeline_revision_id']
        for clip in images[internal]['payload']['clips']:
            child_count += 1
            _read_pair(reads, dependencies, occurrence + '/clip:' + clip['id'], [],
                       internal, ['clips', 'id:' + clip['id']], clip)
    assert child_count == 188
    assert len(reads) == len(dependencies) > 800

    entry = _entry(reads, dependencies)
    before_bytes = _bytes(entry)
    def load_boundary(_entry):
        return bundle, bundle

    reference = _reference_resolver([entry], bundle, load_boundary=load_boundary)
    real_site = patch.canonical_site
    calls = 0

    def counted(*args):
        nonlocal calls
        calls += 1
        return real_site(*args)

    with monkeypatch.context() as m:
        m.setattr(patch, 'canonical_site', counted)
        indexed = patch.inverse_address_resolver([entry], bundle, load_boundary=load_boundary)
    # All fixture reads use non-recursive native aliases. Initialization must
    # canonicalize each exactly once, rather than once per field dependency.
    assert calls == len(reads)

    probes = [(capture, capture['ref'], capture['path'])
              for capture in [*reads, *dependencies]]
    # Exercise exact refusal payloads as well as successful addresses, including
    # the historical input/output fallback on a missing root alias.
    probes += [({}, 'internal:cc13r-missing', []),
               ({}, 'shot:cc13r-missing', ['payload', 'name'])]
    accepted = refused = 0
    for capture, ref, path in probes:
        expected = _result(lambda: reference(capture, ref, path))
        actual = _result(lambda: indexed(capture, ref, path))
        assert _bytes(actual) == _bytes(expected), (ref, path)
        if 'refusal' in expected:
            assert expected['refusal']['kind'] == 'outside_closure'
            refused += 1
        else:
            accepted += 1
    assert accepted == len(reads) + len(dependencies)
    assert refused == 2
    assert _bytes(entry) == before_bytes


def test_index_preserves_owner_ambiguity_and_equal_semantics(monkeypatch):
    # Controlled continuation edges isolate provenance selection from their
    # separate authentication: an old shared root has two distinct successors.
    # Keep the real canonical-site, continuation and dependency logic in both
    # resolvers. No Runtime proof is implied by these synthetic edge inputs.
    old = 'internal-revision:old'
    left, right = 'internal-revision:left', 'internal-revision:right'
    rows = [{'occurrence_id': owner, 'shot_revision_id': 'shared'}
            for owner in ('a', 'b')]
    parent = {'payload': {'occurrences': rows}}
    boundary_images = {'parent': parent, old: {'content_digest': 'old', 'timeline_id': 'old'},
                       'shot-revision:shared': {'content_digest': 'shot', 'shot_id': 'shared',
                                                'internal_timeline_revision_id': 'old'}}
    landing_images = {'parent': parent, left: {}, right: {}}

    class FixtureClosure:
        def __init__(self, images):
            self.images = images
            self.document = {'parent_revision': images['parent']}

        resolve = Closure.resolve

    def edges(entry, old_images, old_rows, new_images, new_rows, records, step,
              transitions, missing, sites, *, include_inverse_stages=False):
        transitions.extend([(old, left, 'occurrence:a'), (old, right, 'occurrence:b')])

    for name, value in (('Closure', FixtureClosure), ('_materialization_sites', edges)):
        monkeypatch.setattr(patch, name, value)
        monkeypatch.setitem(_reference_resolver.__globals__, name, value)

    reads = [
        {'ref': 'occurrence:a/source', 'path': ['value'], 'state': present({'n': 0})},
        {'ref': 'occurrence:b/source', 'path': ['value'], 'state': present({'n': True})},
        {'ref': 'occurrence:a/source', 'path': ['shared'], 'state': present(1)},
        {'ref': 'occurrence:b/source', 'path': ['shared'], 'state': present(1.0)},
        {'ref': 'occurrence:a/source', 'path': ['fixed'], 'state': present(2)},
        {'ref': 'occurrence:a/source', 'path': ['mixed'], 'state': present(3)},
        {'ref': old, 'path': ['mixed'], 'state': present(3)},
    ]
    deps = [{'kind': 'field', 'ref': old, 'path': [field], 'state': present(value)}
            for field, value in (('value', {'n': 0.0}), ('value', {'n': True}),
                                 ('shared', 1), ('missing', 4), ('fixed', 2), ('mixed', 3))]
    entry = _entry(reads, deps, [{'key': 'commit.read', 'dependency': deps[4]}])

    def load_boundary(_entry):
        return boundary_images, boundary_images

    reference = _reference_resolver([entry], landing_images, load_boundary=load_boundary)
    indexed = patch.inverse_address_resolver([entry], landing_images, load_boundary=load_boundary)
    results = []
    for dep in deps:
        expected = _result(lambda: reference(dep, dep['ref'], dep['path']))
        actual = _result(lambda: indexed(dep, dep['ref'], dep['path']))
        assert _bytes(actual) == _bytes(expected)
        results.append(actual)
    assert [row['address'][0] for row in results[:2]] == [left, right]
    assert [row['refusal']['kind'] for row in results[2:]] == ['binding_changed'] * 4

    # A bad read used to refuse only when an unbound field dependency caused
    # the provenance scan. Keep both that refusal and the lazy no-scan case.
    bad = [{'ref': 'internal:missing', 'path': [], 'state': present(0)}]
    for generated in ([], [deps[0]]):
        entry = _entry(bad, generated)
        expected = _result(lambda: _reference_resolver(
            [entry], landing_images, load_boundary=load_boundary)({}, left, []))
        actual = _result(lambda: patch.inverse_address_resolver(
            [entry], landing_images, load_boundary=load_boundary)({}, left, []))
        assert _bytes(actual) == _bytes(expected)
        if generated:
            assert actual['refusal']['kind'] == 'outside_closure'
        else:
            assert actual['address'][0] == left
