"""An incomplete catalog association blocks only when a change introduces or touches it."""
from __future__ import annotations

import copy

import pytest

from astrid.sdk.timeline.commands import CommandError
from astrid.sdk.timeline.native_media_admission import (
    check_registry_associations, registry_selections, validate_admissions)
from astrid.sdk.timeline.publish import _media_admission_inputs

HALF = {'media_id': 'sha256:' + '4a' * 32, 'generationId': 'gen-1', 'variantId': None}


def _bundle(**assets):
    return {'parent': {'registry': {'assets': copy.deepcopy(assets)}, 'config': {}}, 'shots': {}}


def test_reading_an_incomplete_entry_never_raises_and_yields_nothing():
    assert list(registry_selections(_bundle(a=HALF))) == []
    complete = {**HALF, 'variantId': 'var-1'}
    assert list(registry_selections(_bundle(a=complete))) == [
        {'asset': 'a', 'generation_id': 'gen-1', 'variant_id': 'var-1', 'object_id': HALF['media_id']}]


def test_unchanged_half_entry_is_preexisting_and_does_not_block():
    base = _bundle(a=HALF)
    candidate = _bundle(a=HALF, other={'media_id': 'sha256:' + 'bb' * 32})
    check_registry_associations(candidate, base)


def test_new_half_entry_refuses():
    with pytest.raises(CommandError, match='requires both generation and variant'):
        check_registry_associations(_bundle(a=HALF), _bundle())


def test_changed_half_entry_refuses():
    changed = {**HALF, 'generationId': 'gen-2'}
    with pytest.raises(CommandError, match='requires both generation and variant'):
        check_registry_associations(_bundle(a=changed), _bundle(a=HALF))
    with pytest.raises(CommandError):
        check_registry_associations(_bundle(a={**HALF, 'generationId': None, 'variantId': 'v'}),
                                    _bundle(a=HALF))


def test_half_entry_in_a_shot_scope_is_keyed_by_shot():
    def with_shot(entry):
        bundle = _bundle()
        bundle['shots'] = {'s1': {'internal_timeline': {'registry': {'assets': {'a': entry}}}}}
        return bundle

    check_registry_associations(with_shot(HALF), with_shot(HALF))
    with pytest.raises(CommandError):
        check_registry_associations(with_shot(HALF), _bundle(a=HALF))


def test_publish_with_unchanged_half_entry_in_the_base_is_not_blocked(monkeypatch):
    from astrid.core.timeline import authoring_bundle

    monkeypatch.setattr(authoring_bundle, 'compile_authoring_candidate',
                        lambda candidate: type('C', (), {'publication': {'dependency_manifest': {'media': []}}})())
    monkeypatch.setattr('astrid.sdk.timeline.commit.bundle_from_document', lambda document: _bundle(a=HALF))
    base = {'source_mapping': {'_runtime_document': {'dependency_manifest': {'media': []}}}}
    assert _media_admission_inputs(base, _bundle(a=HALF), client=None) == []
    with pytest.raises(CommandError):
        _media_admission_inputs(base, _bundle(a={**HALF, 'generationId': 'gen-2'}), client=None)


def test_clip_add_media_style_admission_ignores_unchanged_half_entry(monkeypatch):
    monkeypatch.setattr('astrid.sdk.timeline.commit.bundle_from_document', lambda document: _bundle(a=HALF))
    pin = {'media_id': 'sha256:' + 'cc' * 32, 'content_digest': 'sha256:' + 'cc' * 32}
    monkeypatch.setattr('astrid.core.timeline.authoring_bundle.compile_authoring_candidate',
                        lambda bundle: type('C', (), {'publication': {'dependency_manifest': {'media': [pin]}}})())
    bundle = {**_bundle(a=HALF), 'source_mapping': {'_runtime_document': {}}}
    validate_admissions(bundle, [{'op': 'media.admit', 'args': {'inputs': [{'pin': pin}]}}])
    bundle['parent']['registry']['assets']['new'] = {**HALF, 'generationId': 'gen-9'}
    with pytest.raises(CommandError):
        validate_admissions(bundle, [{'op': 'media.admit', 'args': {'inputs': [{'pin': pin}]}}])


def _canonical(scope, entries):
    parent = {'config': {}, 'occurrences': []}
    document = {'parent_revision': {'payload': parent}, 'shot_revisions': [],
                'internal_timeline_revisions': [], 'dependency_manifest': {'media': []}}
    if scope == 'parent':
        parent['registry'] = {'assets': copy.deepcopy(entries)}
    elif scope == 'config':
        parent['config']['registry'] = {'assets': copy.deepcopy(entries)}
    else:
        parent['occurrences'] = [{'occurrence_id': 'occ', 'shot_id': 'shot',
                                  'shot_revision_id': 'shot-rev'}]
        document['shot_revisions'] = [{'shot_id': 'shot', 'revision_id': 'shot-rev',
                                       'internal_timeline_revision_id': 'child-rev', 'payload': {}}]
        document['internal_timeline_revisions'] = [{'revision_id': 'child-rev',
            'payload': {'registry': {'assets': copy.deepcopy(entries)}}}]
    return document


@pytest.mark.parametrize('scope', ['parent', 'config', 'shot'])
def test_provider_candidate_reconciles_each_scope_even_without_explicit_admission(scope):
    from astrid.sdk.timeline.native_media_admission import reconcile_candidate_admissions

    complete = {**HALF, 'variantId': 'var-1'}
    base = _canonical(scope, {'old': HALF})
    unrelated = _canonical(scope, {'old': HALF, 'raw': {'media_id': HALF['media_id']}})
    reconcile_candidate_admissions(base, unrelated, [], [])
    changed_half = _canonical(scope, {'old': {**HALF, 'generationId': 'changed'}})
    with pytest.raises(CommandError, match='requires both generation and variant'):
        reconcile_candidate_admissions(base, changed_half, [], [])

    candidate = _canonical(scope, {'old': HALF, 'new': complete})
    selection = {'asset': 'new', 'generation_id': complete['generationId'],
                 'variant_id': complete['variantId'], 'object_id': complete['media_id'],
                 'catalog_digest': 'sha256:' + 'b' * 64}
    pin = {'media_id': complete['media_id'], 'content_digest': complete['media_id']}
    raw = {'object_id': pin['media_id'], 'pin': pin}
    selected = {'selection': selection}
    with pytest.raises(CommandError, match='requires exact Runtime admission'):
        reconcile_candidate_admissions(base, candidate, [], [selected])
    admission = {'op': 'media.admit', 'args': {'inputs': [{'pin': pin}]}}
    with pytest.raises(CommandError, match='requires exact Runtime admission'):
        reconcile_candidate_admissions(base, candidate, [admission], [raw, selected])
    admission['args']['inputs'][0]['selection'] = selection
    reconcile_candidate_admissions(base, candidate, [admission], [raw, selected])
    wrong_alias = _canonical(scope, {'old': HALF, 'other': complete})
    with pytest.raises(CommandError, match='requires exact Runtime admission'):
        reconcile_candidate_admissions(base, wrong_alias, [admission], [raw, selected])
    # A retained manifest pin alone is not final authored consumption.
    retained_only = _canonical(scope, {})
    retained_only['dependency_manifest']['media'] = [pin]
    with pytest.raises(CommandError, match='admitted media is not referenced'):
        reconcile_candidate_admissions(base, retained_only, [admission], [raw, selected])
    # The raw object can remain referenced while its catalog association is
    # removed; explicit catalog evidence must still be consumed.
    raw_only = _canonical(scope, {'raw': {'media_id': pin['media_id']}})
    with pytest.raises(CommandError, match='admitted catalog association is not referenced'):
        reconcile_candidate_admissions(base, raw_only, [admission], [raw, selected])


def test_provider_source_authority_does_not_exempt_later_patch():
    from astrid.sdk.timeline.native_media_admission import _document_snapshot, reconcile_candidate_admissions

    base = _canonical('parent', {})
    restored = _canonical('parent', {'history': {**HALF, 'variantId': 'accepted'}})
    forged = _canonical('parent', {'history': {**HALF, 'variantId': 'accepted'},
                                    'forged': {**HALF, 'variantId': 'unadmitted'}})
    inverse = {'op': 'timeline.inverse', 'args': {}}
    patch = {'op': 'doc.patch', 'args': {}}
    # Unit witness for the already-authenticated provider execution boundary:
    # only the actual source transition supplies its restored association.
    reconcile_candidate_admissions(base, restored, [inverse], [],
                                   boundaries=[_document_snapshot(base)])
    with pytest.raises(CommandError, match='requires exact Runtime admission'):
        reconcile_candidate_admissions(base, forged, [inverse, patch], [],
                                       boundaries=[_document_snapshot(base), _document_snapshot(restored)])
