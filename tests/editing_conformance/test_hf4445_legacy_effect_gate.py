"""Legacy fork records stay native; v2 patch requests keep effect bindings."""
from __future__ import annotations

from astrid.sdk.timeline._command_state import ABSENT
from tests.editing_conformance.test_doc_patch_v2 import change, patch, step, submit
from tests.editing_conformance.test_provider_occurrence_fork import fork
from tests.editing_conformance.test_recipe_occurrence_fork import fork_document
from tests.sdk.test_timeline_commit_provider import DetachedRealm


NATIVE_FORK_BINDINGS = [
    {'key': key, 'ref': ref, 'policy': 'fixed', 'dependencies': []}
    for key, ref in (
        ('collection.owner:collection.clips', 'occurrence:occ-0'),
        ('collection.owner:collection.tracks', 'occurrence:occ-0'),
        ('fork.source', 'occurrence:occ-0/source'),
        ('fork.owner', 'occurrence:occ-0'))]


def test_legacy_fork_request_records_exactly_native_bindings():
    realm = DetachedRealm(fork_document())
    call = fork(realm)

    # No label/steps/merge/reads controls: this is the ABI-1 legacy request.
    result = submit(realm, call)

    assert result['data']['status'] == 'accepted'
    records = realm.entries[-1]['records']
    assert records['commands'][0]['bindings'] == NATIVE_FORK_BINDINGS
    assert not any(binding.get('key') == 'commit.effect'
                   for record in records['commands'] for binding in record['bindings'])


def test_v2_doc_patch_request_still_records_effect_bindings():
    realm = DetachedRealm()
    call = patch(change(['meta'], ABSENT, {'org.example': {'note': 'kept'}}))

    result = submit(realm, call, label='Note', merge='fields', reads=[],
                    steps=[step('note', 0, call)])

    assert result['data']['status'] == 'accepted'
    records = realm.entries[-1]['records']
    effects = [binding for record in records['commands']
               for binding in record['bindings'] if binding['key'] == 'commit.effect']
    assert effects
    assert any(binding['boundary']['side'] == 'after' for binding in effects)
