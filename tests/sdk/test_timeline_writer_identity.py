"""Caller-bound default outboxes; authenticated scope and wire custody stay intact."""
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from astrid import mcp_server
from astrid.packs.timeline import cli
from astrid.sdk import storage_root
from astrid.sdk.timeline import Timeline
from astrid.sdk.timeline._common import TimelineEditError
from astrid.sdk.timeline.outbox import request_bytes
from astrid.sdk.timeline.sync import CommitOutcomeUnknown, CommitRefused, TimelineSession
from astrid_runtime_client import ApiError
from tests.packs.timeline.test_cli_commit_move import command  # noqa: F401
from tests.sdk.test_timeline_sync import Client, connected as sync_connection  # noqa: F401

SCOPE = {"realm_id": "realm", "actor_id": "actor", "project_id": "p", "timeline_id": "t"}
FIXTURE = Path(__file__).parents[1] / "fixtures/runtime-responses/commit_outcomes.json"
CASES = json.loads(FIXTURE.read_text())


def _expected_path(root, session=None):
    value = {**SCOPE, "caller_session": session} if session else SCOPE
    return root / "timeline-outbox" / (hashlib.sha256(request_bytes(value)).hexdigest() + ".json")


def _root(connection, monkeypatch):
    root = connection[2].parent
    monkeypatch.setattr(storage_root, "resolve_runtime_data_root", lambda: root)
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(root))
    return root


def _open(client):
    return TimelineSession.open("p", "t", client=client)


def test_same_actor_siblings_are_independent_and_same_writer_restarts_exactly(
        sync_connection, monkeypatch):
    client, generated, _ = sync_connection
    root = _root(sync_connection, monkeypatch)
    monkeypatch.setenv("ASTRID_SESSION", "writer-a")
    first = _open(client)
    assert first.outbox.path == _expected_path(root, "writer-a")
    assert first.outbox.read()["scope"] == SCOPE
    generated.path = first.outbox.path
    generated.lose_ack = True
    send, observed = generated.commit_timeline, []

    def observe(*args, **kwargs):
        observed.append(generated.path.read_bytes())
        return send(*args, **kwargs)

    monkeypatch.setattr(generated, "commit_timeline", observe)
    with pytest.raises(CommitOutcomeUnknown):
        first.move("parent/clip:a", 5, idempotency_key="a-original")
    first_bytes = first.outbox.path.read_bytes()
    flight = json.loads(first_bytes)["flight"]
    assert flight["fence"] and flight["key"] == "a-original"
    assert generated.calls[0] == (flight["body"].encode(), flight["key"])
    assert len(generated.accepted) == 1

    monkeypatch.setenv("ASTRID_SESSION", "writer-b")
    second = _open(Client(generated))
    assert second.outbox.path == _expected_path(root, "writer-b")
    assert second.outbox.path != first.outbox.path
    second_state = second.outbox.read()
    assert second_state["scope"] == SCOPE
    assert second_state["base"] == generated.head
    assert second_state["flight"] is None and second_state["pending"] == []
    generated.path = second.outbox.path
    second.move("parent/clip:b", 7, idempotency_key="b-original")
    assert len(generated.accepted) == 2
    assert first.outbox.path.read_bytes() == first_bytes
    second_bytes = second.outbox.path.read_bytes()

    monkeypatch.setenv("ASTRID_SESSION", "writer-a")
    restarted = Client(generated)
    restarted._remote._transport._last_handshake["session_id"] = "new-handshake"
    reopened = _open(restarted)
    assert reopened.outbox.path == first.outbox.path
    assert reopened.outbox.path.read_bytes() == first_bytes
    generated.path = reopened.outbox.path
    reopened.flush(idempotency_key="a-original")
    assert generated.calls[-1] == generated.calls[0]
    assert json.loads(observed[-1])["flight"] == flight
    final = reopened.outbox.read()
    assert final["flight"] is None and final["pending"] == []
    assert final["acknowledged"]["a-original"] == flight
    assert len(generated.accepted) == 2
    assert second.outbox.path.read_bytes() == second_bytes


def test_explicit_path_and_authenticated_scope_are_not_replaced_by_caller_session(
        sync_connection, monkeypatch):
    client, generated, explicit_path = sync_connection
    root = _root(sync_connection, monkeypatch)
    monkeypatch.delenv("ASTRID_SESSION", raising=False)
    legacy = _open(client)
    assert legacy.outbox.path == _expected_path(root)
    legacy.queue_move("parent/clip:b", 3)
    legacy_bytes = legacy.outbox.path.read_bytes()
    monkeypatch.setenv("ASTRID_SESSION", "")
    assert _open(client).outbox.path == legacy.outbox.path

    monkeypatch.setenv("ASTRID_SESSION", "named")
    named = _open(client)
    assert named.outbox.path == _expected_path(root, "named")
    assert named.outbox.read()["scope"] == SCOPE
    explicit = TimelineSession.open("p", "t", client=client, outbox_path=explicit_path)
    assert explicit.outbox.path == explicit_path
    assert explicit.outbox.read()["scope"] == SCOPE
    monkeypatch.setenv("ASTRID_SESSION", "other-name")
    assert TimelineSession.open("p", "t", client=client, outbox_path=explicit_path).outbox.path == explicit_path
    assert legacy.outbox.path.read_bytes() == legacy_bytes

    named.queue_move("parent/clip:a", 5)
    named_bytes = named.outbox.path.read_bytes()
    client._remote._transport._last_handshake["actor_id"] = "different-actor"
    with pytest.raises(TimelineEditError, match="identity changed"):
        named.flush()
    with pytest.raises(TimelineEditError, match="different realm, actor"):
        TimelineSession.open("p", "t", client=client, outbox_path=named.outbox.path)
    assert named.outbox.path.read_bytes() == named_bytes
    assert generated.calls == []


def test_automatic_pending_key_is_writer_bound_but_explicit_recovery_is_unchanged(
        sync_connection, monkeypatch):
    client, generated, _ = sync_connection
    _root(sync_connection, monkeypatch)
    case = next(c for c in CASES if c["id"] == "terminal-invalid")
    generated.refusal = ApiError(case["http_status"], case["code"], case["message"],
                                 details=case["details"])
    monkeypatch.setenv("ASTRID_SESSION", "owner")
    owner = Timeline.open("p", "t", client=client)
    generated.path = owner.session.outbox.path
    with pytest.raises(CommitRefused) as exc:
        owner.session.move("parent/clip:a", 5, idempotency_key="shared-key")
    owner_id = exc.value.pending_id
    owner_record = owner._resolve_pending_key("shared-key")
    assert owner_id and owner_record[0] == owner_id
    owner_bytes = owner.session.outbox.path.read_bytes()

    monkeypatch.setenv("ASTRID_SESSION", "peer")
    peer = Timeline.open("p", "t", client=Client(generated))
    assert peer.session.outbox.path != owner.session.outbox.path
    assert peer._resolve_pending_key("shared-key") is None
    assert peer._resolve_pending(owner_id) == owner_record
    generated.path = peer.session.outbox.path
    with pytest.raises(CommitRefused) as peer_exc:
        peer.session.move("parent/clip:b", 7, idempotency_key="shared-key")
    peer_id = peer_exc.value.pending_id
    assert peer_id and peer_id != owner_id
    assert peer._resolve_pending_key("shared-key")[0] == peer_id
    assert owner._resolve_pending_key("shared-key") == owner_record
    assert peer._resolve_pending(owner_id) == owner_record
    assert owner.session.outbox.path.read_bytes() == owner_bytes


def test_named_cli_status_and_discard_only_touch_its_outbox(
        command, sync_connection, monkeypatch, capsys):
    run, generated = command
    client, _, path = sync_connection
    root = _root(sync_connection, monkeypatch)
    with monkeypatch.context() as legacy_env:
        legacy_env.delenv("ASTRID_SESSION", raising=False)
        legacy = _open(client)
        legacy.queue_move("parent/clip:b", 3)
        legacy.queue_move("parent/clip:a", 2)
    legacy_bytes = legacy.outbox.path.read_bytes()
    assert legacy.outbox.path == _expected_path(root)
    named_path = _expected_path(root, "cli-test-writer")
    assert generated.path == named_path

    # A missing named outbox is not created by status/discard and must not
    # fall through to the existing, unconfigured sibling.
    assert run("status", "t", "--project", "p", "--json") == 0
    assert "connected_session" not in json.loads(capsys.readouterr().out)["data"]
    assert run("discard", "t", "--project", "p") == 0
    capsys.readouterr()
    assert not named_path.exists()
    assert not named_path.with_suffix(".json.lock").exists()
    assert legacy.outbox.path.read_bytes() == legacy_bytes

    named = _open(client)
    assert named.outbox.path == named_path
    named.queue_move("parent/clip:a", 5)
    before = named_path.read_bytes()
    assert run("status", "t", "--project", "p", "--json") == 0
    status = json.loads(capsys.readouterr().out)["data"]["connected_session"]
    assert status == {"status": "pending", "command_count": 1, "pending_changes": 0}
    assert named_path.read_bytes() == before
    assert run("discard", "t", "--project", "p") == 0
    assert "discarded recoverable connected-session commands" in capsys.readouterr().out
    assert named.outbox.read()["pending"] == []
    assert named.outbox.read()["flight"] is None
    assert legacy.outbox.path.read_bytes() == legacy_bytes
    assert generated.calls == []



@pytest.mark.parametrize("route", ["sdk", "cli"])
@pytest.mark.parametrize("existing_named", [False, True], ids=["new-path", "existing-path"])
def test_pre_update_actor_wide_flight_requires_explicit_recovery(
        route, existing_named, command, sync_connection, monkeypatch, capsys):
    run, generated = command
    client, _, _ = sync_connection
    root = _root(sync_connection, monkeypatch)
    legacy_path = _expected_path(root)
    named_path = _expected_path(root, "cli-test-writer")
    assert generated.path == named_path
    # Keep the already-configured logical writer throughout the upgrade.
    # An explicit old filename models the pre-change default selection.
    if existing_named:
        named = _open(client)
        assert named.outbox.path == named_path
    named_before = named_path.read_bytes() if existing_named else None
    legacy = TimelineSession.open("p", "t", client=client, outbox_path=legacy_path)
    generated.path = legacy_path
    generated.lose_ack = True
    key = "pre-upgrade-original"
    with pytest.raises(CommitOutcomeUnknown):
        legacy.move("parent/clip:a", 5.0, idempotency_key=key,
                    via="cli" if route == "cli" else "python")
    before = legacy_path.read_bytes()
    flight = json.loads(before)["flight"]
    assert flight["key"] == key and flight["fence"]
    assert generated.calls == [(flight["body"].encode(), key)]
    assert len(generated.accepted) == 1
    original_head = generated.head.copy()

    restarted = Client(generated)
    with pytest.raises(TimelineEditError, match="Legacy actor-wide outbox requires explicit recovery") as exc:
        _open(restarted)
    assert str(legacy_path) in str(exc.value)
    assert "outbox_path" in str(exc.value)
    assert restarted.bundle_reads == []

    args = ("edit", "t", "--project", "p", "--clip", "a", "--on", "5",
            "--idempotency-key", key, "--json")
    assert run("status", "t", "--project", "p", "--json") == 0
    status = json.loads(capsys.readouterr().out)["data"]["connected_session"]
    assert status["status"] == "in_flight" and status["outcome"] == "unknown"
    assert status["key"] == key and status["legacy_outbox"] == str(legacy_path)
    assert "explicit recovery" in status["recovery"]
    assert "ASTRID_SESSION" in status["recovery"]
    assert run("discard", "t", "--project", "p") == 0
    assert "explicit recovery" in capsys.readouterr().err
    reads = list(client.bundle_reads)
    assert run(*args) == 1
    refusal = json.loads(capsys.readouterr().out)
    assert not refusal["ok"]
    assert "explicit recovery" in refusal["error"]["message"]
    assert client.bundle_reads == reads
    assert generated.calls == [(flight["body"].encode(), key)]
    assert generated.head == original_head and len(generated.accepted) == 1
    assert legacy_path.read_bytes() == before
    assert (named_path.read_bytes() if named_path.exists() else None) == named_before

    observed = []
    send = generated.commit_timeline

    def observe(*args, **kwargs):
        observed.append(legacy.outbox.read()["flight"])
        return send(*args, **kwargs)

    monkeypatch.setattr(generated, "commit_timeline", observe)
    if route == "sdk":
        recovered = TimelineSession.open("p", "t", client=restarted, outbox_path=legacy_path)
        assert recovered.outbox.path == legacy_path
        assert legacy_path.read_bytes() == before
        recovered.flush(idempotency_key=key)
    else:
        # CLI's existing unconfigured default is an explicit choice here, not
        # a fallback to an outbox with unproven historical ownership.
        with monkeypatch.context() as recovery:
            recovery.setenv("ASTRID_SESSION", "")
            assert run(*args) == 0
            assert json.loads(capsys.readouterr().out)["ok"]
    assert observed == [flight]
    assert generated.calls == [(flight["body"].encode(), key)] * 2
    assert len(generated.accepted) == 1 and generated.head == original_head
    final = legacy.outbox.read()
    assert final["flight"] is None and final["pending"] == []
    assert final["acknowledged"][key] == flight
    assert (named_path.read_bytes() if named_path.exists() else None) == named_before
    assert _open(Client(generated)).outbox.path == named_path


def test_mcp_child_process_inherits_explicit_session(sync_connection, monkeypatch, tmp_path):
    _root(sync_connection, monkeypatch)
    monkeypatch.setenv("ASTRID_SESSION", "mcp-writer")
    result = mcp_server._run(
        [sys.executable, "-c", "import os; print(os.environ['ASTRID_SESSION'])"], tmp_path)
    assert isinstance(result, subprocess.CompletedProcess)
    assert result.returncode == 0 and result.stdout.strip() == "mcp-writer"


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
@pytest.mark.parametrize("route", ["sdk", "cli", "mcp"])
def test_named_writer_uses_shared_reply_fixture_and_exact_retry(
        case, route, command, sync_connection, monkeypatch, capsys):
    run, generated = command
    client, _, _ = sync_connection
    root = _root(sync_connection, monkeypatch)
    session = _open(client)
    assert session.outbox.path == generated.path == _expected_path(root, "cli-test-writer")
    assert session.outbox.read()["scope"] == SCOPE
    generated.refusal = ApiError(case["http_status"], case["code"], case["message"],
                                 details=case["details"])
    observed = []
    send = generated.commit_timeline

    def observe(*args, **kwargs):
        observed.append(session.outbox.read()["flight"])
        return send(*args, **kwargs)

    monkeypatch.setattr(generated, "commit_timeline", observe)
    args = ("edit", "t", "--project", "p", "--clip", "a", "--on", "5",
            "--idempotency-key", "fixture-key", "--json")
    tools = mcp_server._tools_for_parsers({"timelines": cli.build_parser(client)})
    mcp_args = {"ref": "t", "project": "p", "clip": "a", "on": "5",
                "idempotency_key": "fixture-key"}

    def mcp_cli_child(argv, *, env, **kwargs):
        # The real MCP subprocess seam supplies the child environment/argv.
        # Replace only process execution with the real in-process CLI parser
        # and the same generated Runtime fixture; no second outcome decoder.
        assert env["ASTRID_SESSION"] == "cli-test-writer"
        with monkeypatch.context() as child:
            child.setenv("ASTRID_SESSION", env["ASTRID_SESSION"])
            code = run(*argv[argv.index("timelines") + 1:])
            output = capsys.readouterr()
        return subprocess.CompletedProcess(argv, code, output.out, output.err)

    if route == "mcp":
        monkeypatch.setattr(mcp_server.subprocess, "run", mcp_cli_child)

    def cli_envelope():
        if route == "cli":
            code = run(*args)
            envelope = json.loads(capsys.readouterr().out)
            return code != 0, envelope
        result = mcp_server.call_tool(tools["timelines_edit"], mcp_args)
        return result["isError"], result["structuredContent"]

    terminal = case["expected"] == "refused"
    if route == "sdk":
        error_type = CommitRefused if terminal else CommitOutcomeUnknown
        with pytest.raises(error_type) as caught:
            session.move("parent/clip:a", 5, idempotency_key="fixture-key")
        presentation = caught.value.presentation
    else:
        failed, envelope = cli_envelope()
        assert failed and envelope["ok"] is False
        assert set(envelope) == {"ok", "data", "error", "receipt", "idempotency_key"}
        presentation = envelope["error"]["details"]

    assert presentation["outcome"] == ("not_applied" if terminal else "unknown")
    assert presentation["cause"]["details"] == case["details"]
    assert len(observed) == 1
    assert generated.calls[0] == (observed[0]["body"].encode(), "fixture-key")
    assert observed[0]["fence"]
    state = session.outbox.read()
    assert state["scope"] == SCOPE
    if terminal:
        assert state["flight"] is None and len(state["pending_changes"]) == 1
        assert not generated.accepted
        return

    assert state["flight"] == observed[0]
    assert not state.get("pending_changes")
    assert not generated.accepted
    generated.refusal = None
    if route == "sdk":
        restarted = _open(Client(generated))
        assert restarted.outbox.path == session.outbox.path
        restarted.flush(idempotency_key="fixture-key")
    else:
        failed, envelope = cli_envelope()
        assert not failed and envelope["ok"] is True
        assert set(envelope) == {"ok", "data", "error", "receipt", "idempotency_key"}
    assert observed[0] == observed[1]
    assert generated.calls[0] == generated.calls[1]
    assert len(generated.accepted) == 1
    assert session.outbox.read()["flight"] is None
