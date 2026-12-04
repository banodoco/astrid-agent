"""Runtime-backed multipart retry race regressions."""

from __future__ import annotations

import copy
import json
import threading

import pytest

from tests.sdk.test_timeline_editing_acceptance_runtime import _media_file

pytest_plugins = ("tests.sdk.test_timeline_editing_acceptance_runtime",)


@pytest.mark.parametrize("reply", ["initial_conflict", "losing_refusal"])
def test_legacy_multipart_conflict_retains_original_flight_and_caller_suffix(
    editing_case, tmp_path, monkeypatch, reply,
):
    daemon, client, project, timeline = editing_case
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "multipart-race-data"))

    from astrid.sdk.timeline import Timeline
    from astrid.sdk.timeline.sync import CommitOutcomeUnknown
    from astrid.sdk.timeline._common import TimelineEditError
    from astrid_runtime_client import ApiError
    from tests.editing_conformance.test_commit_runtime_m1 import open_client

    source = _media_file(tmp_path / "multipart-race-target.png")
    timeline.commit(
        lambda t: t.add(source, at=0, hold=3, track="V1", id="multipart-race-target"),
        label="Seed multipart race target", key="multipart-race-seed",
    )
    timeline = Timeline.open(project, "film", client=client)
    outbox_path = timeline.session.outbox.path
    entered, release = threading.Event(), threading.Event()
    generated = client._remote._transport._generated
    original = generated.commit_timeline

    _, credential = daemon.credentials.provision("multipart-race-peer", [
        "handshake", "projects:read", "projects:write", "objects:read", "objects:write",
        "tasks:read", "tasks:write",
    ])
    peer_client = open_client(daemon, actor="multipart-race-peer", credential=credential)

    def conflict_after_caller_queues_suffix(project_id, timeline_id, body, **kwargs):
        entered.set()
        if not release.wait(timeout=60):
            raise TimeoutError("multipart prefix was not released after caller queued suffix")
        if reply == "initial_conflict":
            raise ApiError(409, "conflict", "simulated retryable conflict", details={
                "status": "conflict", "reason": "injected_conflict",
                "conflicts": [], "current": dict(timeline.head),
            })
        raise ApiError(409, "refused", "losing multipart retry refused", details={
            "status": "refused", "reason": "injected_refusal",
        })

    monkeypatch.setattr(generated, "commit_timeline", conflict_after_caller_queues_suffix)
    prefix = timeline.session.queue_move("parent/clip:multipart-race-target", 5)
    outcomes = []

    def send_prefix():
        try:
            timeline.session.commit(
                prefix, idempotency_key="multipart-race-prefix", label="Multipart race prefix"
            )
        except Exception as exc:  # Preserve the worker thread's outcome for assertions.
            outcomes.append(exc)

    worker = threading.Thread(target=send_prefix)
    worker.start()
    try:
        assert entered.wait(timeout=60)
        suffix_caller = Timeline.open(
            project, "film", client=client, outbox_path=outbox_path,
        )
        suffix = suffix_caller.session.queue_move(
            "parent/clip:multipart-race-target", 7,
        )
        assert suffix_caller.session._state()["pending"] == [prefix, suffix]
    finally:
        release.set()
        worker.join(timeout=60)

    assert not worker.is_alive(), "multipart prefix did not finish after conflict"
    assert len(outcomes) == 1 and isinstance(outcomes[0], CommitOutcomeUnknown), outcomes
    frozen = outbox_path.read_bytes()
    state = json.loads(frozen)
    flight = state["flight"]
    assert flight is not None and flight["key"] == "multipart-race-prefix"
    assert json.loads(flight["body"])["commands"] == [prefix]
    assert state["pending"] == [prefix, suffix] and not state.get("pending_changes")
    assert outcomes[0].failure["details"] == ({
        "status": "conflict", "reason": "injected_conflict",
        "conflicts": [], "current": dict(timeline.head),
    } if reply == "initial_conflict" else {"status": "refused", "reason": "injected_refusal"})
    with pytest.raises(TimelineEditError):
        timeline.pending_drop("multipart-race-prefix")
    assert outbox_path.read_bytes() == frozen
    monkeypatch.setattr(generated, "commit_timeline", original)
    before = client.timelines.history(project, "film", limit=100).data
    accepted = timeline.session.flush(idempotency_key="multipart-race-prefix")
    assert accepted["receipt"]["idempotency_key"] == flight["key"]
    assert json.loads(outbox_path.read_bytes())["pending"] == [suffix]
    assert json.loads(outbox_path.read_bytes())["flight"] is None
    after = client.timelines.history(project, "film", limit=100).data
    assert len(after["items"]) == len(before["items"]) + 1


def _multipart_saved_case(editing_case, tmp_path, monkeypatch):
    from astrid.sdk.timeline import Timeline
    from tests.editing_conformance.test_commit_runtime_m1 import open_client
    from tests.sdk.test_timeline_retry import _saved_retry_record

    daemon, client, project, timeline = editing_case
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "saved-multipart-data"))
    source = _media_file(tmp_path / "saved-multipart-target.png")
    timeline.commit(lambda t: t.add(source, at=0, hold=3, track="V1", id="multipart-race-target"),
                    label="Seed multipart race target", key="multipart-race-seed")
    timeline = Timeline.open(project, "film", client=client)
    prefix = timeline.session.queue_move("parent/clip:multipart-race-target", 5)
    suffix = timeline.session.queue_move("parent/clip:multipart-race-target", 7)
    record = _saved_retry_record(timeline, [prefix], label="Multipart race prefix", key="multipart-race-prefix")
    state = timeline.session._state()
    record = state["pending_changes"][record["id"]]
    second = copy.deepcopy(record["parts"][0])
    second["commands"] = [suffix]
    second["commit_options"]["steps"][0]["id"] = "saved-suffix"
    record["parts"].append(second)
    # Historical pending fixture: captured parts already left the active queue.
    # No unknown wire reply is being promoted to a new pending record here.
    state["pending"] = []
    timeline.session.outbox.write(state)
    _, credential = daemon.credentials.provision("multipart-race-peer", [
        "handshake", "projects:read", "projects:write", "objects:read", "objects:write",
        "tasks:read", "tasks:write",
    ])
    peer = Timeline.open(project, "film", client=open_client(daemon, actor="multipart-race-peer", credential=credential))
    return timeline, peer, client, project, record["id"], prefix, suffix


def test_multipart_retry_lease_refuses_competing_owner_before_work(editing_case, tmp_path, monkeypatch):
    from astrid.sdk.timeline import retry as retry_module
    from astrid.sdk.timeline._common import TimelineEditError

    timeline, peer, client, project, pending_id, prefix, suffix = _multipart_saved_case(editing_case, tmp_path, monkeypatch)
    outbox_path = timeline.session.outbox.path
    peer_preview = peer.retry(pending_id)
    assert peer_preview["status"] == "preview"
    assert peer_preview["_retry_path"] == str(outbox_path)
    snapshots = {caller.session.outbox.path: caller.session.outbox.path.read_bytes() for caller in (timeline, peer)}
    monkeypatch.setattr(retry_module, "_probe", lambda *args: pytest.fail("competing owner reached probe"))
    callback = lambda working: pytest.fail("competing owner invoked saved function")
    saved = timeline.session._state()["pending_changes"][pending_id]
    attempts = [lambda: timeline.retry(pending_id), lambda: timeline.retry(pending_id, callback),
                lambda: timeline.commit(peer_preview),
                lambda: timeline.session.submit([prefix], label="Multipart race prefix",
                    steps=saved["parts"][0]["commit_options"]["steps"], expected_state=timeline.session._state(),
                    pending_id=pending_id, pending_path=str(outbox_path), pending_part=0,
                    pending_identity=retry_module._part_identity(saved))]
    for attempt in attempts:
        with pytest.raises(TimelineEditError):
            attempt()
        assert all(path.read_bytes() == raw for path, raw in snapshots.items())
    before = client.timelines.history(project, "film", limit=100).data
    winning = [peer.commit(peer_preview)]
    assert winning[0]["status"] == "part_landed"
    winning_receipt_id = winning[0]["data"]["accepted_publication_id"]
    saved = timeline.session._state()["pending_changes"][pending_id]
    assert saved["state"] == "pending" and saved["part"] == 1
    assert saved["receipts"] == [winning_receipt_id]
    assert [part["commands"] for part in saved["parts"]] == [[prefix], [suffix]]
    assert "retry_probe" not in saved
    after = client.timelines.history(project, "film", limit=100).data
    assert len(after["items"]) == len(before["items"]) + 1


def test_losing_multipart_retry_keeps_caller_suffix_after_winner_advances_part(
    editing_case, tmp_path, monkeypatch,
):
    # Lead #7425306782: retain all suffix/winner/part assertions as a separate
    # legacy durable-winner recovery; new competing operations refuse above.
    from astrid.sdk.timeline import Timeline
    from tests.sdk.test_timeline_retry import _legacy_retry_flight, _restore_legacy_retry_flight

    timeline, peer, client, project, pending_id, prefix, suffix = _multipart_saved_case(editing_case, tmp_path, monkeypatch)
    assert pending_id
    outbox_path = timeline.session.outbox.path
    saved_packet = json.loads(outbox_path.read_text(encoding="utf-8"))
    assert [part["commands"] for part in saved_packet["pending_changes"][pending_id]["parts"]] == [[prefix], [suffix]]
    record = saved_packet["pending_changes"][pending_id]
    legacy_flight = _legacy_retry_flight(timeline, record, "legacy-multipart-loser")
    peer_preview = peer.retry(pending_id)
    assert peer_preview["status"] == "preview"
    assert peer_preview["_retry_path"] == str(outbox_path)
    winning = [peer.commit(peer_preview)]
    assert winning[0]["status"] == "part_landed"
    _restore_legacy_retry_flight(timeline, legacy_flight)
    assert json.loads(outbox_path.read_text(encoding="utf-8"))["flight"] is not None
    caller = Timeline.open(project, "film", client=client, outbox_path=outbox_path)
    caller_suffix = [caller.session.queue_move("parent/clip:multipart-race-target", 9)]
    before_history = client.timelines.history(project, "film", limit=100).data
    monkeypatch.setattr(timeline.session.client.timelines, "commit",
                        lambda *args, **kwargs: pytest.fail("re-sent legacy losing multipart request"))
    loser = timeline.retry(pending_id)
    state = json.loads(outbox_path.read_text(encoding="utf-8"))
    saved = state["pending_changes"][pending_id]
    winning_receipt_id = winning[0]["data"]["accepted_publication_id"]
    assert winning_receipt_id
    assert state["flight"] is None
    assert saved["state"] == "pending"
    assert saved["part"] == 1
    assert saved["receipts"] == [winning_receipt_id]
    assert [part["commands"] for part in saved["parts"]] == [[prefix], [suffix]]
    assert state["pending"] == caller_suffix
    assert len(caller_suffix) == 1
    assert caller_suffix[0] != prefix and caller_suffix[0] != suffix
    assert loser["status"] == "part_landed"
    assert loser["record"]["receipts"] == [winning_receipt_id]
    assert loser["data"]["receipt"] == winning[0]["data"]["receipt"]
    assert client.timelines.history(project, "film", limit=100).data == before_history
