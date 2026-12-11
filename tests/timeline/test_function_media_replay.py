"""Function media identity through real Runtime commits, undo, and restart."""
from __future__ import annotations

import copy
import json
import subprocess

import pytest
from PIL import Image

from astrid.sdk.authoring_media import _metadata
from astrid.sdk.timeline.commit_session import Timeline
from astrid.sdk.timeline.sync import CommitOutcomeUnknown
from tests.timeline.test_audio_import_runtime import realm, session_for, wav  # noqa: F401


def opened(session):
    return Timeline.open(session.project_id, session.timeline_id, client=session.client,
                         outbox_path=session.outbox.path)


def watch_imports(session, monkeypatch):
    transport = session.client._remote._transport
    original = transport.import_project_media
    calls = []

    def imported(*args, **kwargs):
        calls.append(copy.deepcopy(kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(transport, 'import_project_media', imported)
    return calls


def test_existing_catalog_image_and_cached_reuse_have_resolution(realm, tmp_path, monkeypatch):
    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    picture = tmp_path / 'previously-imported.png'
    Image.new('RGBA', (16, 12), (255, 0, 0, 128)).save(picture)
    imported = service.import_media(session.project_id, picture.read_bytes(), media_type='image/png',
                                    actor_id='owner', idempotency_key='previous-import')['data']
    metadata = service.get_generation(imported['generation_id'])['metadata']
    metadata['params']['width'] = metadata['params']['height'] = None
    service.store.conn.execute('UPDATE generations SET metadata_json=? WHERE id=?',
                               (json.dumps(metadata), imported['generation_id']))
    imports = watch_imports(session, monkeypatch)
    tl = opened(session)

    def place(t):
        t.add(picture, at=0, hold=1, track='V1', id='first')
        t.add(picture, at=1, hold=1, track='V1', id='second')

    result = tl.commit(place, idempotency_key='reuse-image')
    parent = result['data']['canonical_document']['parent_revision']['payload']
    first, second = parent['clips']
    assert first['asset'] == second['asset']
    assert parent['registry']['assets'][first['asset']]['resolution'] == '16x12'
    assert imports == []


def test_media_on_a_new_visual_track_lands_above_the_picture(realm, tmp_path):  # noqa: F811
    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    overlay, voice = tmp_path / 'overlay.png', wav(tmp_path / 'voice.wav')
    Image.new('RGBA', (16, 12), (255, 0, 0, 128)).save(overlay)
    tl = opened(session)
    before = [row['id'] for row in tl.bundle['parent']['config']['tracks']]
    assert before == ['V1', 'A1']

    def place(t):
        t.add(overlay, at=0, hold=1, track='OV', id='overlay')
        t.add(voice, at=0, hold=1, track='A2', id='voice')

    result = tl.commit(place, idempotency_key='overlay-track')
    parent = result['data']['canonical_document']['parent_revision']['payload']
    assert [row['id'] for row in parent['config']['tracks']] == ['OV', 'V1', 'A1', 'A2']
    assert {row['id']: row['track'] for row in parent['clips']} == {'overlay': 'OV', 'voice': 'A2'}
    undone = tl.undo(publications=[result['receipt']['receipt_id']])
    assert [row['id'] for row in undone['data']['canonical_document']['parent_revision']['payload']
            ['config']['tracks']] == before


def test_function_content_imports_one_commit_and_exact_undo(realm, tmp_path, monkeypatch):  # noqa: F811
    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    tl = opened(session)
    imports = watch_imports(session, monkeypatch)
    picture = tmp_path / 'picture.png'
    Image.new('RGB', (16, 12), 'red').save(picture)
    same_content = tmp_path / 'another-name.png'
    same_content.write_bytes(picture.read_bytes())
    voice = wav(tmp_path / 'voice.wav')
    project, timeline = session.project_id, session.timeline_id
    history = writer.list_timeline_commits(project, timeline)
    before = service._timeline_commits()[0].revision_closure(
        project, timeline, history['head']['revision_id'])

    def place(t):
        t.add(voice, at=0, hold=1, id='voice')
        t.add(picture, at=0, hold=1, id='picture-1')
        t.add(same_content, at=2, hold=1, id='picture-2')

    result = tl.commit(place, idempotency_key='place-media')
    assert len(imports) == len(result['imports']) == 2
    assert all(row['catalog_write'] and row['retained_on_undo'] for row in result['imports'])
    parent = result['data']['canonical_document']['parent_revision']['payload']
    assert [row['id'] for row in parent['clips']] == ['voice', 'picture-1', 'picture-2']
    assert parent['clips'][1]['asset'] == parent['clips'][2]['asset']
    assert parent['clips'][0]['clipType'] == 'audio'
    assert parent['clips'][0]['hold'] == parent['clips'][0]['to'] == 1
    assert len(writer.list_timeline_commits(project, timeline)['items']) == len(history['items']) + 1
    undone = tl.undo(publications=[result['receipt']['receipt_id']])
    assert undone['data']['canonical_document'] == before
    assert len(writer.list_timeline_commits(project, timeline)['items']) == len(history['items']) + 2
    assert len(service.list_generations(project)['items']) == 2


def test_conflict_then_lost_ack_restart_replays_original_media_bytes(
        realm, tmp_path, monkeypatch):  # noqa: F811
    from runtime_protocol.errors import RuntimeErrorBase

    service, writer, candidate = realm
    path = tmp_path / 'outbox.json'
    session = session_for(service, writer, candidate, path)
    tl = opened(session)
    imports = watch_imports(session, monkeypatch)
    source = wav(tmp_path / 'voice.wav')
    original_send = writer.commit_timeline
    sent, evaluations, conflicts = [], [], []

    def send(project, timeline, body, **kwargs):
        sent.append((copy.deepcopy(body), kwargs['idempotency_key']))
        if len(sent) == 1:
            peer = session_for(service, writer, candidate, tmp_path / 'peer.json')
            peer.commit({'schema_version': 1, 'op': 'track.create', 'version': '1',
                         'select': 'parent', 'args': {'row': {'id': 'peer', 'kind': 'visual'}}},
                        idempotency_key='peer-edit')
            source.write_bytes(b'changed local bytes after the verified import')
        try:
            result = original_send(project, timeline, body, **kwargs)
        except RuntimeErrorBase as exc:
            conflicts.append(exc.details)
            raise
        if kwargs['idempotency_key'] != 'peer-edit':
            raise ConnectionError('lost function acknowledgement')
        return result

    monkeypatch.setattr(writer, 'commit_timeline', send)

    def place(t):
        evaluations.append(t.head)
        t.add(source, at=0, hold=1, id='voice')

    with pytest.raises(CommitOutcomeUnknown, match='No reply could be verified'):
        tl.commit(place, idempotency_key='logical-place')
    assert len(evaluations) == 2 and len(imports) == 1
    conflict, = conflicts
    assert conflict["status"] == "conflict"
    assert conflict["reason"] == "atomic_scope_changed"
    assert conflict["base"] == evaluations[0]
    assert conflict["current"] == evaluations[1] != evaluations[0]
    state = json.loads(path.read_bytes())
    frozen = copy.deepcopy(state['flight'])
    accepted_request = sent[-1]
    history = writer.list_timeline_commits(session.project_id, session.timeline_id)
    source.rename(tmp_path / 'removed.wav')
    monkeypatch.setattr(writer, 'commit_timeline', original_send)
    restarted = opened(session_for(service, writer, candidate, path))

    def forbidden(*args, **kwargs):
        pytest.fail('replay evaluated intent or selected/imported media')

    transport = restarted.session.client._remote._transport
    monkeypatch.setattr(transport, 'import_project_media', forbidden)
    monkeypatch.setattr(transport, 'get_project_media_selection', forbidden)
    monkeypatch.setattr(transport, 'get_project_verified_media', forbidden)
    result = restarted.commit(forbidden, idempotency_key='logical-place')
    assert writer.requests[-1] == accepted_request[0] == json.loads(frozen['body'])
    assert result['receipt']['idempotency_key'] == accepted_request[1] == frozen['key']
    assert result['imports'] == frozen['imports']
    assert len(evaluations) == 2 and len(imports) == 1
    assert writer.list_timeline_commits(session.project_id, session.timeline_id) == history

    restarted.undo(publications=[result['receipt']['receipt_id']])
    latest = opened(restarted.session)
    latest_head, latest_bundle = latest.head, copy.deepcopy(latest.bundle)
    replay = latest.commit(forbidden, idempotency_key='logical-place')
    assert replay['receipt'] == result['receipt']
    assert replay['imports'] == result['imports']
    assert latest.head == latest_head and latest.bundle == latest_bundle
    assert len(evaluations) == 2 and len(imports) == 1


def test_conflict_reevaluation_reuses_generated_clip_identity(realm, tmp_path, monkeypatch):  # noqa: F811
    service, writer, candidate = realm
    session = session_for(service, writer, candidate, tmp_path / 'outbox.json')
    tl = opened(session)
    imports = watch_imports(session, monkeypatch)
    source = wav(tmp_path / 'voice.wav')
    original_send = writer.commit_timeline
    sent, generated_ids, generated_assets, evaluations = [], [], [], []
    original_append = Timeline._append

    def capture_append(self, commands, **kwargs):
        generated_ids.extend(command['args']['row']['id'] for command in commands
                             if command.get('op') == 'clip.add-media')
        generated_assets.extend(command['args']['row']['asset'] for command in commands
                                if command.get('op') == 'clip.add-media')
        return original_append(self, commands, **kwargs)

    def send(project, timeline, body, **kwargs):
        if kwargs['idempotency_key'] == 'peer-edit':
            return original_send(project, timeline, body, **kwargs)
        sent.append(copy.deepcopy(body))
        if len(sent) == 1:
            peer = session_for(service, writer, candidate, tmp_path / 'peer.json')
            peer.commit({'schema_version': 1, 'op': 'track.create', 'version': '1',
                         'select': 'parent', 'args': {'row': {'id': 'peer', 'kind': 'visual'}}},
                        idempotency_key='peer-edit')
        result = original_send(project, timeline, body, **kwargs)
        if len(sent) == 2:
            raise ConnectionError('lost generated-media acknowledgement')
        return result

    monkeypatch.setattr(Timeline, '_append', capture_append)
    monkeypatch.setattr(writer, 'commit_timeline', send)

    def place(t):
        evaluations.append(t.head)
        t.add(source, at=0, hold=1)

    with pytest.raises(CommitOutcomeUnknown, match='No reply could be verified'):
        tl.commit(place, idempotency_key='generated-media')
    assert len(sent) == len(evaluations) == 2
    assert len(generated_ids) == 2 and generated_ids[0] == generated_ids[1]
    assert len(generated_assets) == 2 and generated_assets[0] == generated_assets[1]
    for body, identity, asset in zip(sent, generated_ids, generated_assets):
        command = next(command for command in body['commands'] if command['op'] == 'clip.add-media')
        assert command['args']['row']['id'] == identity
        assert command['args']['row']['asset'] == asset

    accepted_request = copy.deepcopy(sent[-1])
    restarted = opened(session_for(service, writer, candidate, tmp_path / 'outbox.json'))

    def forbidden(*args, **kwargs):
        pytest.fail('restart replay evaluated generated media intent')

    monkeypatch.setattr(writer, 'commit_timeline', original_send)
    result = restarted.commit(forbidden, idempotency_key='generated-media')
    assert result['receipt']['receipt_id']
    assert writer.requests[-1] == accepted_request
    assert len(evaluations) == len(generated_ids) == 2
    assert len(imports) == 1


def test_repeated_media_after_undo_keeps_fresh_clip_ids(realm, tmp_path):  # noqa: F811
    from PIL import Image

    _service, _writer, candidate = realm
    session = session_for(_service, _writer, candidate, tmp_path / 'outbox.json')
    tl = opened(session)
    source = tmp_path / 'frame.png'
    Image.new('RGB', (16, 12), 'red').save(source)

    first = tl.commit(lambda t: [t.add(source, at=index * 2, hold=1, id=f'first-{index}')
                                 for index in range(20)], key='first')
    first_asset = first['data']['canonical_document']['parent_revision']['payload']['clips'][0]['asset']
    tl.undo(publications=[first['receipt']['receipt_id']])
    second = tl.commit(lambda t: [t.add(source, at=1000 + index * 2, hold=1, id=f'second-{index}')
                                  for index in range(20)], key='second')
    assert second['receipt']['receipt_id']
    clips = second['data']['canonical_document']['parent_revision']['payload']['clips']
    assert {row['asset'] for row in clips} == {clips[0]['asset']}
    assert clips[0]['asset'] != first_asset


def test_restart_at_conflict_reuses_saved_content_import(realm, tmp_path, monkeypatch):  # noqa: F811
    service, writer, candidate = realm
    path = tmp_path / 'outbox.json'
    session = session_for(service, writer, candidate, path)
    tl = opened(session)
    imports = watch_imports(session, monkeypatch)
    source = wav(tmp_path / 'voice.wav')
    original_send = writer.commit_timeline
    evaluations, sent = [], []

    def send(project, timeline, body, **kwargs):
        sent.append(kwargs['idempotency_key'])
        if len(sent) == 1:
            peer = session_for(service, writer, candidate, tmp_path / 'peer.json')
            peer.commit({'schema_version': 1, 'op': 'track.create', 'version': '1',
                         'select': 'parent', 'args': {'row': {'id': 'peer', 'kind': 'visual'}}},
                        idempotency_key='peer-edit')
        return original_send(project, timeline, body, **kwargs)

    monkeypatch.setattr(writer, 'commit_timeline', send)

    def place(t):
        evaluations.append(t.head)
        if len(evaluations) == 2:
            raise InterruptedError('interrupted reevaluation')
        t.add(source, at=0, hold=1, id='voice')

    with pytest.raises(InterruptedError, match='interrupted reevaluation'):
        tl.commit(place, idempotency_key='logical-place')
    state = json.loads(path.read_bytes())
    assert state['evaluation']['count'] == 1
    cached = next(iter(state['evaluation']['media_cache'].values()))
    assert len(imports) == 1
    source.rename(tmp_path / 'removed-before-restart.wav')
    monkeypatch.setattr(writer, 'commit_timeline', original_send)
    transport = session.client._remote._transport
    monkeypatch.setattr(transport, 'import_project_media',
                        lambda *a, **kw: pytest.fail('reimported saved content after restart'))
    monkeypatch.setattr(transport, 'get_project_media_selection',
                        lambda *a, **kw: pytest.fail('reselected saved content after restart'))
    result = opened(session).commit(place)
    assert result['imports'] == cached['imports']
    assert result['receipt']['idempotency_key'] != 'logical-place'
    assert len(evaluations) == 3
    replay = opened(session).commit(lambda t: pytest.fail('reevaluated acknowledged function'),
                                    idempotency_key='logical-place')
    assert replay['receipt'] == result['receipt']


@pytest.mark.parametrize("free_edit", [False, True, "trim", "trim-nonzero"])
def test_function_preimported_video_and_audio(realm, tmp_path, free_edit):  # noqa: F811
    service, writer, candidate = realm
    project, timeline_id = candidate["project_id"], "fresh-media"
    service.create_timeline(project, timeline_id, idempotency_key="create-fresh-media")
    session = session_for(service, writer, {**candidate, "timeline_id": timeline_id}, tmp_path / "outbox.json")
    opened(session)
    video = tmp_path / "picture.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=red:s=16x16:d=1", "-c:v", "libx264", str(video)], check=True)
    audio = wav(tmp_path / "voice.wav")
    for source in (video, audio):
        metadata = _metadata(source)
        service.import_media(
            session.project_id, source.read_bytes(), original_name=source.name,
            actor_id="author", idempotency_key=source.name,
            **{key: metadata[key] for key in ("media_type", "duration_seconds", "width", "height")
               if key in metadata},
        )
    evaluations = []

    def place(t):
        evaluations.append(t.head)
        t.add(video, at=0, track="V1", id="video")
        if free_edit is True:
            t.bundle["parent"]["config"]["authoring_note"] = "Between adds"
        if free_edit in ("trim", "trim-nonzero"):
            start, end = (0, 0.5) if free_edit == "trim" else (0.25, 0.75)
            t.add(video, at=2, track="V1", id="video-again").trim(start, end)
        t.add(audio, at=0, track="A1", id="audio")
        if free_edit not in ("trim", "trim-nonzero"):
            t.add(video, at=2, track="V1", id="video-again")

    timeline = opened(session)
    result = timeline.commit(place, key="place-preimported")
    assert result["data"]["status"] == "accepted"
    parent = result["data"]["canonical_document"]["parent_revision"]["payload"]
    clips = {row["id"]: row for row in parent["clips"]}
    if free_edit in ("trim", "trim-nonzero"):
        assert list(clips) == ["video", "video-again", "audio"]
        assert clips["video-again"]["hold"] == 0.5
        assert clips["video-again"]["to"] == (0.5 if free_edit == "trim" else 0.75)
    else:
        assert list(clips) == ["video", "audio", "video-again"]
    assert clips["video"]["asset"] == clips["video-again"]["asset"]
    if free_edit is True:
        assert parent["config"]["authoring_note"] == "Between adds"
    assert not result.get("imports")
    assert not session.outbox.read().get("pending_changes")
    assert len(evaluations) == 1

    admissions = [item for call in writer.requests[-1]["commands"] if call["op"] == "media.admit"
                  for item in call["args"]["inputs"]]
    assets = parent["registry"]["assets"]
    expected = []
    for clip_id, source in (("video", video), ("audio", audio)):
        clip = clips[clip_id]
        asset = assets[clip["asset"]]
        selection = writer.get_project_media_selection(project, {
            "asset": clip["asset"], "generation_id": asset["generationId"],
            "variant_id": asset["variantId"],
        })
        digest = _metadata(source)["digest"]
        assert selection["object_id"] == digest
        expected.append({"pin": {"media_id": digest, "content_digest": digest}, "selection": selection})
    if free_edit:
        assert admissions == expected
    else:
        assert not admissions
        selections = [call["args"]["media"] for call in writer.requests[-1]["commands"]
                      if call["op"] == "clip.add-media"]
        assert len(selections) == 3 and selections[0] == selections[2]
        for selected, admitted in zip(selections[:2], expected):
            assert {key: selected[key] for key in ("generation_id", "variant_id", "object_id")} == {
                key: admitted["selection"][key] for key in ("generation_id", "variant_id", "object_id")}
    replay = opened(session).commit(place, key="place-preimported")
    assert replay["receipt"] == result["receipt"]
    assert len(evaluations) == 1
    timeline.undo(publications=[result["receipt"]["receipt_id"]])
    assert not opened(session).bundle["parent"]["clips"]


@pytest.mark.parametrize("start,end", [(0, 0.5), (0.25, 0.75)], ids=["zero", "nonzero"])
def test_function_audio_before_trimmed_readd_exact_undo(realm, tmp_path, start, end):  # noqa: F811
    """#2608: the last admission-only step must not borrow a later inverse image."""
    from runtime_protocol.util import canonical_json

    service, writer, candidate = realm
    project, timeline_id = candidate["project_id"], "audio-before-trim"
    service.create_timeline(project, timeline_id, idempotency_key="create-audio-before-trim")
    session = session_for(service, writer, {**candidate, "timeline_id": timeline_id}, tmp_path / "outbox.json")
    video = tmp_path / "picture.mp4"
    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i",
                    "color=red:s=16x16:d=1", "-c:v", "libx264", str(video)], check=True)
    audio = wav(tmp_path / "voice.wav")
    for source in (video, audio):
        metadata = _metadata(source)
        service.import_media(
            project, source.read_bytes(), original_name=source.name,
            actor_id="author", idempotency_key=source.name,
            **{key: metadata[key] for key in ("media_type", "duration_seconds", "width", "height")
               if key in metadata},
        )

    store = service._timeline_commits()[0]
    history = writer.list_timeline_commits(project, timeline_id)
    before = store.revision_closure(project, timeline_id, history["head"]["revision_id"])
    catalog = service.list_generations(project)["items"]
    assert len(catalog) == 2
    evaluations = []

    def place(t):
        evaluations.append(t.head)
        t.add(video, at=0, track="V1", id="video")
        t.add(audio, at=0, track="A1", id="audio")
        t.add(video, at=2, track="V1", id="video-again").trim(start, end)

    result = opened(session).commit(place, key="audio-before-trim")
    assert result["data"]["status"] == "accepted"
    publication = result["receipt"]["receipt_id"]
    published = result["data"]["canonical_document"]
    assert canonical_json(store.revision_closure(project, timeline_id,
                          result["data"]["accepted_revision_id"])) == canonical_json(published)
    parent = published["parent_revision"]["payload"]
    clips = {row["id"]: row for row in parent["clips"]}
    assert list(clips) == ["video", "audio", "video-again"]
    assert clips["video"]["asset"] == clips["video-again"]["asset"]
    assert (clips["video-again"]["from"], clips["video-again"]["to"],
            clips["video-again"]["hold"]) == (start, end, end - start)
    assert not result.get("imports")
    assert evaluations == [history["head"]]

    selections = []
    for clip_id, source in (("video", video), ("audio", audio)):
        asset_id = clips[clip_id]["asset"]
        asset = parent["registry"]["assets"][asset_id]
        query = {"asset": asset_id, "generation_id": asset["generationId"], "variant_id": asset["variantId"]}
        selection = writer.get_project_media_selection(project, query)
        assert selection["object_id"] == _metadata(source)["digest"]
        selections.append((query, selection))

    forward = store.history_entry(project, timeline_id, publication)["records"]
    commands, steps = forward["commands"], forward["steps"]
    assert [record["ordinal"] for record in commands] == list(range(len(commands)))
    assert [ordinal for step in steps for ordinal in step["command_ordinals"]] == list(range(len(commands)))
    adds = [record["command"]["args"]["row"]["id"] for record in commands
            if record["command"]["op"] == "clip.add-media"]
    assert adds == ["video", "audio", "video-again"]
    admission = steps[-1]
    assert admission["patch"] == []
    assert all(commands[ordinal]["command"]["op"] == "media.admit"
               and not commands[ordinal]["writes"] and not commands[ordinal]["derived_writes"]
               for ordinal in admission["command_ordinals"])

    def assert_landing(value, expected, count):
        assert value["data"]["status"] == "accepted"
        assert canonical_json(value["data"]["canonical_document"]) == canonical_json(expected)
        page = writer.list_timeline_commits(project, timeline_id)
        assert len(page["items"]) == len(history["items"]) + count
        assert page["head"] == {"revision_id": expected["parent_revision"]["revision_id"],
                                "publication_id": value["receipt"]["receipt_id"]}
        assert canonical_json(store.revision_closure(project, timeline_id, page["head"]["revision_id"])) == (
            canonical_json(expected))
        assert canonical_json(service.list_generations(project)["items"]) == canonical_json(catalog)
        for query, selection in selections:
            assert writer.get_project_media_selection(project, query) == selection
        assert not session.outbox.read().get("pending_changes")
        assert session.outbox.read()["flight"] is None
        return page

    accepted_history = assert_landing(result, published, 1)
    replay = opened(session).commit(place, key="audio-before-trim")
    assert replay["receipt"] == result["receipt"]
    assert evaluations == [history["head"]]
    assert writer.list_timeline_commits(project, timeline_id) == accepted_history

    undone = opened(session).undo(publications=[publication], idempotency_key="audio-before-trim-undo")
    undo_body = copy.deepcopy(writer.requests[-1])
    undo_history = assert_landing(undone, before, 2)
    undo_id = undone["receipt"]["receipt_id"]
    inverse = store.history_entry(project, timeline_id, undo_id)["records"]
    assert inverse["undo_of"] == [publication]
    assert len(inverse["commands"]) == len(inverse["steps"]) == 1
    record = inverse["commands"][0]
    assert record["ordinal"] == 0 and inverse["steps"][0]["command_ordinals"] == [0]
    stages = [binding["boundary"] for binding in record["bindings"] if binding["key"] == "inverse.stage"]
    assert [(stage["publication_id"], stage["step_id"], stage["command_ordinals"]) for stage in stages] == [
        (publication, step["id"], step["command_ordinals"]) for step in reversed(steps)]
    assert stages[0]["native_write_range"] == stages[0]["effect_range"] == [0, 0]
    for key, size in (("native_write_range", len(record["writes"])),
                      ("effect_range", len(inverse["steps"][0]["patch"]))):
        cursor = 0
        for stage in stages:
            first, last = stage[key]
            assert first == cursor and first <= last <= size
            cursor = last
        assert cursor == size

    # Replaying the exact inverse request returns its sealed receipt without a new effect.
    replay = writer.commit_timeline(project, timeline_id, undo_body,
                                    idempotency_key=undone["receipt"]["idempotency_key"])
    assert replay["receipt"] == undone["receipt"]
    assert writer.list_timeline_commits(project, timeline_id) == undo_history

    redone = opened(session).undo(publications=[undo_id], idempotency_key="audio-before-trim-redo")
    redo_body = copy.deepcopy(writer.requests[-1])
    redo_history = assert_landing(redone, published, 3)
    redo = store.history_entry(project, timeline_id, redone["receipt"]["receipt_id"])["records"]
    assert redo["undo_of"] == [undo_id]
    assert len(redo["commands"]) == len(redo["steps"]) == 1
    redo_record = redo["commands"][0]
    assert redo_record["ordinal"] == 0 and redo["steps"][0]["command_ordinals"] == [0]
    redo_stages = [binding["boundary"] for binding in redo_record["bindings"] if binding["key"] == "inverse.stage"]
    assert len(redo_stages) == len(stages)
    assert all(stage["publication_id"] == undo_id and stage["step_id"] == inverse["steps"][0]["id"]
               and stage["command_ordinals"] == [0] for stage in redo_stages)
    for key, size in (("native_write_range", len(redo_record["writes"])),
                      ("effect_range", len(redo["steps"][0]["patch"]))):
        cursor = 0
        for stage in redo_stages:
            first, last = stage[key]
            assert first == cursor and first <= last <= size
            cursor = last
        assert cursor == size
        assert redo_stages[-1][key] == [size, size]

    replay = writer.commit_timeline(project, timeline_id, redo_body,
                                    idempotency_key=redone["receipt"]["idempotency_key"])
    assert replay["receipt"] == redone["receipt"]
    assert writer.list_timeline_commits(project, timeline_id) == redo_history
    assert canonical_json(store.history_entry(project, timeline_id, publication)["records"]) == canonical_json(forward)
    assert canonical_json(store.history_entry(project, timeline_id, undo_id)["records"]) == canonical_json(inverse)
    assert evaluations == [history["head"]]
