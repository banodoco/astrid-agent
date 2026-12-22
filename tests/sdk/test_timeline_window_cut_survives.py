"""A cut last use keeps its window through Agent save, publish and restructure (Plan 136 SWN-3a).

The two-use film places one shared shot twice: u1 (occ-film, 0-3 s) and u2 (occ-u2, 3-6 s); its last picture
ends 3 s into the shot. A committed cut sets u2's window to 2500 ms. The film-length sync used to rewrite the
last window to follow its picture (3000 ms), silently reverting the cut on save, publish and restructure."""
from __future__ import annotations

import copy

import pytest

from astrid.sdk import timeline_intent as intent
from astrid.sdk.timeline._command_state import CommandError, present
from astrid.sdk.timeline.checkout import Checkout
from astrid.sdk.timeline.commands import execute
from astrid.sdk.timeline.commit import bundle_from_document
from astrid.sdk.timeline.emitter import emit_document_commands
from astrid.sdk.timeline.native_occurrence_shared import capture_occurrence_place_shared
from tests.editing_conformance.test_doc_patch_v2 import change, patch
from tests.sdk import test_timeline_restructure
from tests.sdk.test_scene_save_core import no_renderer  # noqa: F401

restructure_runtime = test_timeline_restructure.restructure_runtime

SHARED = ('shot_revisions', 'internal_timeline_revisions')
RESTRUCTURE = {'schema_version': 1, 'op': 'timeline.restructure', 'version': '1', 'select': 'parent', 'args': {}}


def commit(env, commands, key):
    head = env.client.timelines.history(env.project, 't', limit=1).data['head']
    body = {'api_version': 1, 'project_id': env.project, 'timeline_id': 't',
            'base_revision_id': head['revision_id'], 'base_publication_id': head['publication_id'],
            'commands': commands, 'label': key, 'merge': 'atomic',
            'steps': [{'id': key, 'label': key, 'intent': '', 'tags': [],
                       'command_ordinals': list(range(len(commands))),
                       'patch': [c for call in commands if call['op'] == 'doc.patch'
                                 for c in call['args']['changes']]}]}
    result = env.send(env.project, 't', body, idempotency_key=key)
    assert result['data']['status'] == 'accepted'
    return result


def window(occurrence_id, before_ms, duration_ms):
    return patch(change(['occurrences', f'occurrence_id:{occurrence_id}', 'duration_ms'],
                        present(before_ms), duration_ms))


def rows(document):
    return {row['occurrence_id']: row for row in document['parent_revision']['payload']['occurrences']}


def windows(bundle):
    return {row['occurrence_id']: row['duration_ms'] for row in bundle['placements']}


def two_use_film_with_cut(env):
    """No chapters; every clip of the shared shot ends by 3 s; u1 runs 3000 ms; u2 is a second use of the same
    shot at 3 s; then u2's window is cut to 2500 ms (below its 3000 ms picture)."""
    base = bundle_from_document(env.document())
    candidate = copy.deepcopy(base)
    intent.set_chapters(candidate, [])
    times = {'p1': (0.0, 1.0), 'p2': (1.0, 1.0), 'p3': (2.0, 1.0), 'cross': (0.5, 1.0),
             'inside': (1.5, 0.5), 'late': (2.0, 0.5)}
    for clip in candidate['shots']['film']['internal_timeline']['clips']:
        if clip['id'] in times:
            clip['at'], clip['hold'] = times[clip['id']]
        elif clip['id'] == 'vo2':
            clip['at'] = 0.5
        elif clip['id'] == 'bed':
            clip['to'] = 3.0
    commit(env, emit_document_commands(base, candidate) + [window('occ-film', 12000, 3000)], 'two-use-content')
    base = bundle_from_document(env.document())
    commit(env, [capture_occurrence_place_shared(base, 'occurrence:occ-film', 'occ-u2', on=3)], 'second-use')
    assert rows(env.document())['occ-u2']['duration_ms'] == 3000
    commit(env, [window('occ-u2', 3000, 2500)], 'cut-last-use')
    cut = copy.deepcopy(env.document())
    assert rows(cut)['occ-u2']['duration_ms'] == 2500
    assert rows(cut)['occ-u2']['shot_id'] == rows(cut)['occ-film']['shot_id']
    env.calls.clear()
    env.replies.clear()
    return cut


def assert_cut_kept(env, cut):
    document = env.document()
    assert windows(bundle_from_document(document)) == {'occ-film': 3000, 'occ-u2': 2500}
    assert rows(document)['occ-u2'] == rows(cut)['occ-u2']
    assert rows(document)['occ-film'] == rows(cut)['occ-film']
    for key in SHARED:
        assert document[key] == cut[key]


def test_cut_last_use_survives_checkout_save_publish_and_restructure(restructure_runtime, tmp_path, request):
    env = restructure_runtime
    cut = two_use_film_with_cut(env)

    checkout = Checkout.open(env.project, 't', client=env.client)
    assert checkout._sync_film_length() == []
    saved = checkout.save(tmp_path / 'draft.json', quiet=True)
    assert windows(checkout.bundle) == {'occ-film': 3000, 'occ-u2': 2500}
    assert windows(Checkout.load(saved).bundle) == {'occ-film': 3000, 'occ-u2': 2500}
    assert not any('the film now runs' in note for note in checkout.notes)

    request.getfixturevalue('no_renderer')
    checkout.publish('Keep the cut', client=env.client, idempotency_key='keep-cut')
    assert_cut_kept(env, cut)
    for body, _key in env.calls:  # no publish call ever wrote a window
        for command in body['commands']:
            if command['op'] == 'doc.patch':
                assert all(item['path'][-1] != 'duration_ms' for item in command['args']['changes'])

    # The native verb never writes 3000: on this two-use film it has nothing to restructure and refuses.
    before = copy.deepcopy(env.document())
    restructure = Checkout.open(env.project, 't', client=env.client)
    with pytest.raises(CommandError, match='no chapter restructure is pending'):
        restructure.publish('Restructure', client=env.client, restructure=True, idempotency_key='restructure')
    assert env.document() == before
    with pytest.raises(CommandError, match='no chapter restructure is pending'):
        execute(bundle_from_document(env.document()), [copy.deepcopy(RESTRUCTURE)])
    assert_cut_kept(env, cut)


def test_restructure_of_the_fresh_cut_never_writes_the_picture_length(restructure_runtime, request):
    env = restructure_runtime
    cut = two_use_film_with_cut(env)
    request.getfixturevalue('no_renderer')
    checkout = Checkout.open(env.project, 't', client=env.client)
    with pytest.raises(CommandError, match='no chapter restructure is pending'):
        checkout.publish('Restructure', client=env.client, restructure=True, idempotency_key='fresh-restructure')
    assert windows(checkout.bundle) == {'occ-film': 3000, 'occ-u2': 2500}
    assert env.document() == cut
    assert_cut_kept(env, cut)
