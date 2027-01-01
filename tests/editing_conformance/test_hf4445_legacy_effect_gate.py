"""Legacy ABI-1 fork commits carry native bindings only; other legacy commits keep effect pins."""
from __future__ import annotations

from astrid.sdk.timeline._command_state import present
from astrid.sdk.timeline.commit import bundle_from_document
from astrid.sdk.timeline.native_occurrence_fork import capture_occurrence_fork
from tests.editing_conformance.test_doc_patch_v2 import change, patch, step, submit
from tests.editing_conformance.test_recipe_occurrence_fork import fork_document
from tests.sdk.test_timeline_commit_provider import DetachedRealm
from tests.sdk.test_timeline_commit_provider import runtime_abi as runtime_abi
from tests.sdk.test_timeline_commit_provider_document import document_fixture


FORK_ROLES = (('collection.owner:collection.clips', 'occurrence:occ-0'),
              ('collection.owner:collection.tracks', 'occurrence:occ-0'),
              ('fork.source', 'occurrence:occ-0/source'),
              ('fork.owner', 'occurrence:occ-0'))


def native(ref, field, value, *, op='track.set'):
    return {'schema_version': 1, 'op': op, 'version': '1', 'select': ref,
            'args': {'values': {field: value}, 'clear': []}}


def effects(node):
    if isinstance(node, dict):
        if node.get('key') == 'commit.effect':
            yield node
        for value in node.values():
            yield from effects(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from effects(value)


def test_legacy_fork_records_only_the_four_native_bindings():
    document = fork_document()
    realm = DetachedRealm(document)
    call = capture_occurrence_fork(
        bundle_from_document(realm.documents[realm.head['revision_id']]), 'occurrence:occ-0', 'shot-fork')
    # No label/steps/merge/reads: this is a plain ABI-1 request.
    created = submit(realm, call)
    assert created['data']['status'] == 'accepted'
    records = realm.entries[-1]['records']
    assert records['schema_version'] == 1
    assert [binding for binding in records['commands'][0]['bindings']] == [
        {'key': key, 'ref': ref, 'policy': 'fixed', 'dependencies': []} for key, ref in FORK_ROLES]
    assert list(effects(records)) == []


def test_legacy_non_fork_commit_keeps_effect_pins_for_inverse():
    realm = DetachedRealm(document_fixture(shared=False))
    realm.call([native('occurrence:occ-a/track:picture', 'label', 'Changed')])
    records = realm.entries[-1]['records']
    assert records['schema_version'] == 1
    record = records['commands'][0]
    materializations = [binding for binding in record['bindings']
                        if binding['key'] == 'commit.materialization']
    assert len(materializations) == 2
    for source in materializations:
        assert any(binding['key'] == 'commit.effect'
                   and binding['physical_ref'] == source['physical_ref']
                   and binding['revision_id'] == source['revision_id']
                   and binding['content_digest'] == source['content_digest']
                   and binding['boundary']['side'] == 'before'
                   for binding in record['bindings'])
    assert not any(binding.get('key') in {role[0] for role in FORK_ROLES}
                   for binding in record['bindings'])


def test_v2_doc_patch_keeps_effect_pins_including_after_side():
    document = document_fixture()
    realm = DetachedRealm(document)
    call = patch(change(['name'], present(document['parent_revision']['payload']['name']), 'Patched Film'))
    created = submit(realm, call, label='Rename film', merge='fields', reads=[],
                     steps=[step('rename', 0, call)])
    assert created['data']['status'] == 'accepted'
    records = realm.entries[-1]['records']
    assert records['steps'][0]['id'] == 'rename'
    record = records['commands'][0]
    pins = [binding for binding in record['bindings'] if binding['key'] == 'commit.effect']
    assert {binding['boundary']['side'] for binding in pins} == {'before', 'after'}
    after = [binding for binding in pins
             if binding['boundary']['side'] == 'after' and binding['physical_ref'] == 'parent']
    assert after
    assert after[0]['path'] == ['name']
    assert after[0]['step_id'] == 'rename'


def _fork_call(realm):
    return capture_occurrence_fork(
        bundle_from_document(realm.documents[realm.head['revision_id']]), 'occurrence:occ-0', 'shot-fork')


def test_v2_fork_step_keeps_its_effect_pins():
    # HF-4445a item (1): a v2 commit's fork step keeps its effect pins. Deleting
    # the `self.v2` arm of the gate would drop them, because the step is a fork.
    realm = DetachedRealm(fork_document())
    call = _fork_call(realm)
    created = submit(realm, call, label='Fork', steps=[
        {'id': 'fork', 'label': 'Fork', 'intent': '', 'tags': [], 'command_ordinals': [0], 'patch': []}])
    assert created['data']['status'] == 'accepted'
    records = realm.entries[-1]['records']
    pins = [binding for binding in records['commands'][0]['bindings'] if binding['key'] == 'commit.effect']
    assert pins
    assert {binding['boundary']['side'] for binding in pins} == {'before', 'after'}


def test_legacy_fork_and_edit_batch_keeps_the_edit_effect_pins():
    # HF-4445a item (2): a legacy `[fork, edit]` batch keeps the edit record's
    # effect pins. Only a pure fork capture holds to the four native bindings.
    realm = DetachedRealm(fork_document())
    edit = {'schema_version': 1, 'op': 'clip.set', 'version': '1',
            'select': 'occurrence:occ-1/clip:clip-a', 'args': {'values': {'hold': 3}, 'clear': []}}
    created = submit(realm, _fork_call(realm), edit)
    assert created['data']['status'] == 'accepted'
    records = realm.entries[-1]['records']
    assert [command['command']['op'] for command in records['commands']] == ['occurrence.fork', 'clip.set']
    assert [binding['key'] for binding in records['commands'][0]['bindings']] == [role[0] for role in FORK_ROLES]
    pins = [binding for binding in records['commands'][1]['bindings'] if binding['key'] == 'commit.effect']
    assert pins
