"""Which batches carry the private capture, judged by Runtime's own verifier.

Every batch goes through the real commit store. A batch without the capture must
be one Runtime demands no proof for, and must survive acceptance, a restart,
exact replay, undo, redo and forgery checks on its records alone.
"""
from __future__ import annotations

import copy
import json
import shutil
import sqlite3

import pytest

from astrid.sdk.timeline._command_state import present
from astrid.sdk.timeline.commands import execute
from astrid.sdk.timeline.commit import bundle_from_document
from tests.editing_conformance import test_commit_runtime_source_copy
from tests.editing_conformance.test_doc_patch_sequential_rebase import peer_request, setup
from tests.editing_conformance.test_doc_patch_v2 import change, patch, step
from tests.sdk.test_timeline_restructure import flat_film

pytestmark = pytest.mark.integration
saved_source = test_commit_runtime_source_copy.saved_source

TIMELINE = {'kind': 'scope', 'ref': 'timeline', 'path': []}
CANVAS = ['config', 'theme_overrides', 'visual', 'canvas']
WIDTH = [patch(change([*CANVAS, 'width'], present(320), 640)),
         patch(change([*CANVAS, 'width'], present(640), 960))]
GAIN = [patch(change(['occurrences', 'occurrence_id:occ-film', 'gain'], present(1), 0.5)),
        patch(change(['occurrences', 'occurrence_id:occ-film', 'gain'], present(0.5), 0.25))]


def native(op, select, args):
    return {'schema_version': 1, 'op': op, 'version': '1', 'select': select, 'args': args}


def relabel(value):
    return native('track.set', 'parent/track:picture', {'values': {'label': value}, 'clear': []})


NATIVE = [native('track.create', 'parent', {'row': {'id': 'titles', 'kind': 'visual'}}),
          native('clip.add', 'parent', {'row': {'id': 'title', 'clipType': 'text', 'track': 'titles',
                                                'at': 0, 'hold': 1, 'text': {'content': 'First'}}}),
          relabel('Picture')]
TRACKS = [NATIVE[0], relabel('Picture')]


def empty_film():
    """The same timeline before any shot is placed: its closure is the parent alone."""
    film = flat_film()
    film.update(placements=[], base_placements={}, shots={})
    film['source_mapping'] = {'placements': {}, 'shots': {}}
    return film


@pytest.fixture
def world(saved_source, tmp_path, monkeypatch):
    """Record what the provider captures and what the real verifier demands."""
    from runtime_protocol import timeline_commit_auth as auth
    from runtime_protocol.timeline_commit_port import RequestCommitPort

    class World:
        def __init__(self):
            self.captures, self.demands = [], []

        def film(self, film):
            self.client, self.project, self.document, _ = saved_source(film)
            return self

        def request(self, commands, *, merge='fields', reads=(), steps=None):
            if commands[0]['op'] != 'doc.patch':  # Callers submit native commands with their captured claims.
                commands = execute(bundle_from_document(self.document('t')), commands).commands
            body = {**peer_request(self.client, self.project, commands[0]), 'commands': commands,
                    'label': 'Batch', 'merge': merge,
                    'steps': steps or [step(f'step-{i}', i, call) for i, call in enumerate(commands)]}
            if reads is None:  # An undeclared patch batch is atomic over its whole closure.
                del body['reads']
            else:
                body['reads'] = list(reads)
            return body

        def send(self, body, key='batch'):
            return self.client._remote._transport._generated.commit_timeline(
                self.project, 't', body, idempotency_key=key)

        def history(self):
            return self.client.timelines.history(self.project, 't', limit=100).data

        def connect(self):
            return sqlite3.connect(tmp_path / 'saved-source' / 'realm.sqlite3')

        def metadata(self, publication):
            with self.connect() as connection:
                return json.loads(connection.execute(
                    'SELECT metadata_json FROM timeline_commit_history WHERE publication_id=?',
                    (publication,)).fetchone()[0])

        def rows(self):
            with self.connect() as connection:
                return list(connection.iterdump())

        def restarted(self, check):
            """Run ``check`` on a Runtime with no memory of what it verified before."""
            from runtime_protocol.service import RuntimeService

            # The live service owns its realm; a new process would open these same bytes.
            root = tmp_path / f'restarted-{len(self.demands)}'
            shutil.copytree(tmp_path / 'saved-source', root)
            service = RuntimeService(root)
            try:
                return check(service)
            finally:
                service.close()

    world = World()
    receive, required = RequestCommitPort.capture_sequential_execution, auth.sequential_proof_required

    def capture(port, value):
        world.captures.append(value)
        return receive(port, value)

    def demand(*args):
        world.demands.append(required(*args))
        return world.demands[-1]

    monkeypatch.setattr(RequestCommitPort, 'capture_sequential_execution', capture)
    monkeypatch.setattr(auth, 'sequential_proof_required', demand)
    return world


ELIDED = [
    pytest.param(empty_film, {'commands': WIDTH}, id='fields'),
    pytest.param(empty_film, {'commands': WIDTH, 'reads': [TIMELINE]}, id='fields-timeline-read'),
    pytest.param(empty_film, {'commands': WIDTH, 'merge': 'atomic'}, id='atomic'),
    pytest.param(empty_film, {'commands': WIDTH, 'merge': 'atomic', 'reads': [TIMELINE]},
                 id='atomic-timeline-read'),
    pytest.param(empty_film, {'commands': WIDTH, 'merge': 'atomic', 'steps': [
        step('one', 0, WIDTH[0]), step('two', 1, WIDTH[1], reads=[TIMELINE])]}, id='atomic-step-timeline-read'),
    pytest.param(empty_film, {'commands': WIDTH, 'reads': None}, id='undeclared-reads'),
    pytest.param(empty_film, {'commands': TRACKS}, id='native'),
    pytest.param(empty_film, {'commands': NATIVE, 'merge': 'atomic', 'reads': [TIMELINE]}, id='native-atomic'),
    pytest.param(flat_film, {'commands': WIDTH, 'merge': 'atomic'}, id='atomic-beside-a-shot'),
    pytest.param(flat_film, {'commands': GAIN}, id='occurrence-row'),
    pytest.param(flat_film, {'commands': GAIN, 'merge': 'atomic'}, id='occurrence-row-atomic'),
]


@pytest.mark.parametrize('film,batch', ELIDED)
def test_same_head_parent_batch_needs_no_capture_through_replay_and_inverse(world, tmp_path, film, batch):
    from astrid.sdk.timeline.sync import TimelineSession

    world.film(film())
    before = copy.deepcopy(world.document('t'))
    request = world.request(**batch)

    accepted = world.send(request)

    assert accepted['data']['status'] == 'accepted'
    assert world.captures == []
    assert world.demands and not any(world.demands)
    publication = accepted['receipt']['receipt_id']
    assert '_sequential_execution' not in world.metadata(publication)
    after = copy.deepcopy(world.document('t'))
    assert after == accepted['data']['canonical_document'] != before

    history, demands = world.history(), len(world.demands)
    assert world.restarted(lambda service: service.list_timeline_commits(
        world.project, 't', limit=100, authorize=lambda: None)) == history
    assert len(world.demands) > demands and not any(world.demands)  # Really re-verified.
    assert world.send(request) == accepted
    assert world.history() == history

    session = TimelineSession.open(world.project, 't', client=world.client,
                                   outbox_path=tmp_path / 'outbox.json')
    undone = session.undo([publication])
    assert world.document('t')['parent_revision']['payload'] == before['parent_revision']['payload']
    session.undo([undone['receipt']['receipt_id']])
    assert world.document('t') == after
    assert not any(world.demands)


@pytest.mark.parametrize('damage', ['binding-digest', 'binding-image', 'effect', 'dependency', 'document'])
def test_forged_candidate_without_a_capture_is_refused_without_writes(world, monkeypatch, damage):
    from runtime_protocol.errors import RuntimeErrorBase
    from runtime_protocol.timeline_commit_port import RequestCommitPort

    from astrid.sdk.timeline.commit import _digest

    world.film(empty_film())
    accept = RequestCommitPort.accept

    def forged(port, prepared):
        prepared = copy.deepcopy(prepared)
        records = prepared['records']
        binding = records['commands'][1]['bindings'][0]
        if damage == 'binding-digest':
            binding['content_digest'] = 'sha256:' + '0' * 64
        elif damage == 'binding-image':
            binding['revision_id'] = 'foreign'
        elif damage == 'effect':
            records['steps'][0]['patch'][0]['value'] = 641
        elif damage == 'dependency':
            records['steps'][1]['dependencies'] = []
        else:
            parent = prepared['canonical_document']['parent_revision']
            parent['payload']['config']['theme_overrides']['visual']['canvas']['width'] = 1
            parent['content_digest'] = _digest(parent['payload'])
            prepared['document_digest'] = _digest(prepared['canonical_document'])
        return accept(port, prepared)

    monkeypatch.setattr(RequestCommitPort, 'accept', forged)
    rows = world.rows()
    with pytest.raises(RuntimeErrorBase) as error:
        world.send(world.request(WIDTH, merge='atomic', reads=[TIMELINE]))
    assert error.value.details['reason'] == 'invalid_records'
    assert world.captures == []
    assert world.rows() == rows


@pytest.mark.parametrize('damage', ['records', 'binding', 'effect'])
def test_forged_history_without_a_capture_is_refused_after_restart(world, monkeypatch, damage):
    from runtime_protocol.errors import RuntimeErrorBase

    from tests.helpers.runtime import runtime_checkout

    monkeypatch.syspath_prepend(str(runtime_checkout() / 'tests'))
    from history_forgery import forge_history_row

    world.film(empty_film())
    accepted = world.send(world.request(WIDTH, merge='atomic', reads=[TIMELINE]))
    assert world.captures == []
    publication = accepted['receipt']['receipt_id']
    with world.connect() as connection:
        records = json.loads(connection.execute(
            'SELECT records_json FROM timeline_commit_history WHERE publication_id=?',
            (publication,)).fetchone()[0])
        if damage == 'records':
            records = {}
        elif damage == 'binding':
            records['commands'][0]['bindings'][0]['content_digest'] = 'sha256:' + '0' * 64
        else:
            records['steps'][0]['patch'][0]['value'] = 641
        forge_history_row(connection, 'UPDATE timeline_commit_history SET records_json=? WHERE publication_id=?',
                          (json.dumps(records), publication))

    with pytest.raises(RuntimeErrorBase):
        world.restarted(lambda service: service.list_timeline_commits(
            world.project, 't', limit=100, authorize=lambda: None))


def retained(world, accepted):
    """The capture crossed the port, was verified, is stored, and replays after a restart."""
    assert len(world.captures) == 1
    stored = world.metadata(accepted['receipt']['receipt_id'])['_sequential_execution']
    assert stored['capture'] == world.captures[0]
    history = world.history()
    assert world.restarted(lambda service: service.list_timeline_commits(
        world.project, 't', limit=100, authorize=lambda: None)) == history


def test_moved_head_parent_batch_keeps_the_capture(world):
    world.film(empty_film())
    request = world.request(TRACKS)
    peer = patch(change([*CANVAS, 'fps'], present(30), 25))
    world.send(peer_request(world.client, world.project, peer), 'peer')
    accepted = world.send(request)
    assert accepted['data']['status'] == 'merged'
    retained(world, accepted)


@pytest.mark.parametrize('moved', [False, True])
def test_staged_internal_batch_keeps_the_capture(world, saved_source, moved):
    world.client, world.project, world.document, send, request, ref = setup(saved_source)
    if moved:
        peer = patch(change(['clips', 'id:late', 'params', 'text'], present('hi'), 'peer', ref=ref))
        world.send(peer_request(world.client, world.project, peer), 'peer')
    accepted = world.send(request)
    assert accepted['data']['status'] == ('merged' if moved else 'accepted')
    bindings = [binding for record in world.captures[0]['landing']['records']['commands']
                for binding in record['bindings']]
    assert any(binding['key'] == 'commit.materialization' for binding in bindings)
    retained(world, accepted)


def test_timeline_read_over_a_placed_shot_keeps_the_capture(world):
    """The read binds every physical image, so it depends on the shot it covers."""
    world.film(flat_film())
    accepted = world.send(world.request(WIDTH, merge='atomic', reads=[TIMELINE]))
    retained(world, accepted)


def test_step_without_an_effect_keeps_the_capture_runtime_needs(world, monkeypatch):
    """Runtime asks for no proof here, yet cannot project the idle step without it."""
    from runtime_protocol.errors import RuntimeErrorBase
    from runtime_protocol.timeline_commit_port import RequestCommitPort

    world.film(empty_film())
    world.send(peer_request(world.client, world.project, relabel('Same')), 'label')
    request = world.request([relabel('Same'), relabel('Other')])

    with monkeypatch.context() as patched:
        patched.setattr(RequestCommitPort, 'capture_sequential_execution', lambda port, value: None)
        with pytest.raises(RuntimeErrorBase, match='intermediate parent lacks an effect image'):
            world.send(request)
    assert world.demands and not any(world.demands)

    retained(world, world.send(request))
