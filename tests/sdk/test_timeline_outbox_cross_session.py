"""Agents sharing one Runtime actor must not resend or discard each other's flight.

Regression for banodoco/astrid-dev#1402. Agents that share one Runtime actor
share one default outbox (a tested recovery contract that stays). Each flight
is stamped with the SDK actor that sent it (``ASTRID_ACTOR``); a different
actor's resend or discard is refused with a typed error naming the owner and
the explicit adopt route, and only that adopt route takes the flight over.
Flights written before the stamp existed keep their historical recovery.

Assertions are structural only: exception types and typed fields, recorded
send bodies/keys and durable flight state, never message wording.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import pytest
from runtime_protocol import platform

from astrid.sdk.timeline._common import TimelineEditError
from astrid.sdk.timeline.sync import CommitOutcomeUnknown, TimelineSession
from tests.sdk.test_timeline_sync import Client, Generated

ALPHA, BETA = "agent:alpha", "agent:beta"


def _open_as(client, monkeypatch, actor):
    monkeypatch.setenv("ASTRID_ACTOR", actor)
    return TimelineSession.open("project-slug", "timeline-slug", client=client)


def _alpha_flight_with_lost_ack(monkeypatch, tmp_path):
    """Alpha sends one move whose acknowledgement is lost; its flight stays durable."""
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("ASTRID_SESSION", raising=False)
    generated = Generated(tmp_path / "unused.json")
    client = Client(generated)
    alpha = _open_as(client, monkeypatch, ALPHA)
    # The generated fake reads the durable flight from this one shared file.
    generated.path = alpha.outbox.path
    generated.lose_ack = True
    with pytest.raises(CommitOutcomeUnknown):
        alpha.move("parent/clip:a", 5, idempotency_key="alpha-move")
    generated.lose_ack = False
    first_body, first_key = generated.calls[-1]
    return client, generated, alpha, first_body, first_key


def _flight(session):
    return json.loads(session.outbox.path.read_bytes())["flight"]


def _assert_refused(excinfo, *, adopt):
    error = excinfo.value
    assert error.code == "flight_owned_by_another_actor"
    assert (error.owner, error.actor, error.key) == (ALPHA, BETA, "alpha-move")
    assert error.adopt == adopt


def test_flight_is_stamped_with_its_actor(tmp_path, monkeypatch):
    _client, _generated, alpha, _body, first_key = _alpha_flight_with_lost_ack(monkeypatch, tmp_path)
    flight = _flight(alpha)
    assert flight["key"] == first_key
    assert flight["actor"] == ALPHA


def test_other_actor_commit_is_refused_without_resending_first_flight(tmp_path, monkeypatch):
    client, generated, alpha, _body, first_key = _alpha_flight_with_lost_ack(monkeypatch, tmp_path)
    calls_before = list(generated.calls)

    beta = _open_as(client, monkeypatch, BETA)
    with pytest.raises(TimelineEditError) as excinfo:
        beta.move("parent/clip:b", 7, idempotency_key="beta-move")

    _assert_refused(excinfo, adopt="TimelineSession.flush(adopt=True)")
    assert generated.calls == calls_before
    assert _flight(alpha)["key"] == first_key and _flight(alpha)["actor"] == ALPHA


def test_other_actor_bare_flush_is_refused_and_sends_nothing(tmp_path, monkeypatch):
    client, generated, alpha, _body, first_key = _alpha_flight_with_lost_ack(monkeypatch, tmp_path)
    calls_before = list(generated.calls)

    beta = _open_as(client, monkeypatch, BETA)
    with pytest.raises(TimelineEditError) as excinfo:
        beta.flush()

    _assert_refused(excinfo, adopt="TimelineSession.flush(adopt=True)")
    # Alpha's flight was not replayed under alpha's key by beta.
    assert generated.calls == calls_before
    assert _flight(alpha)["key"] == first_key and _flight(alpha)["actor"] == ALPHA


def test_other_actor_discard_is_refused_and_keeps_the_flight(tmp_path, monkeypatch):
    client, generated, alpha, _body, first_key = _alpha_flight_with_lost_ack(monkeypatch, tmp_path)
    before = alpha.outbox.path.read_bytes()

    beta = _open_as(client, monkeypatch, BETA)
    with pytest.raises(TimelineEditError) as excinfo:
        beta.discard_in_flight()
    _assert_refused(excinfo, adopt="TimelineSession.discard_in_flight(adopt=True)")

    from astrid.packs.timeline.cli_working import _discard_recoverable_outbox

    with pytest.raises(TimelineEditError) as cli_excinfo:
        _discard_recoverable_outbox(beta.outbox, json.loads(before)["scope"])
    _assert_refused(cli_excinfo, adopt="TimelineSession.discard_in_flight(adopt=True)")
    assert alpha.outbox.path.read_bytes() == before


def test_other_actor_takes_over_only_through_explicit_adopt(tmp_path, monkeypatch):
    client, generated, alpha, first_body, first_key = _alpha_flight_with_lost_ack(monkeypatch, tmp_path)
    calls_before = list(generated.calls)

    beta = _open_as(client, monkeypatch, BETA)
    with pytest.raises(TimelineEditError):
        beta.flush()
    assert generated.calls == calls_before

    result = beta.flush(adopt=True)

    # The adopted flight is resent exactly: alpha's original body under alpha's key.
    assert generated.calls[len(calls_before):] == [(first_body, first_key)]
    assert result["receipt"]["idempotency_key"] == "alpha-move"
    assert _flight(beta) is None


def test_same_actor_new_session_recovers_its_own_flight(tmp_path, monkeypatch):
    client, generated, _alpha, first_body, first_key = _alpha_flight_with_lost_ack(monkeypatch, tmp_path)
    calls_before = list(generated.calls)

    monkeypatch.setenv("ASTRID_SESSION", "a-later-session")
    again = _open_as(client, monkeypatch, ALPHA)
    again.flush()

    assert generated.calls[len(calls_before):] == [(first_body, first_key)]
    assert _flight(again) is None


def test_legacy_unstamped_flight_is_recovered_and_resent_as_today(tmp_path, monkeypatch):
    client, generated, alpha, first_body, first_key = _alpha_flight_with_lost_ack(monkeypatch, tmp_path)
    # A flight persisted before actor stamping existed has no "actor" field.
    state = json.loads(alpha.outbox.path.read_bytes())
    state["flight"].pop("actor", None)
    alpha.outbox.write(state)
    calls_before = list(generated.calls)

    other = _open_as(client, monkeypatch, BETA)
    other.flush()

    assert generated.calls[len(calls_before):] == [(first_body, first_key)]
    assert _flight(other) is None


# --- Two live processes sharing one ASTRID_ACTOR (process session + liveness stamp) ---
#
# The actor stamp cannot tell two agents that share one actor string apart, so
# each flight and each queued command set is also stamped with the sending
# process's session id and a liveness key (pid, platform birth identity, pid
# namespace). Another live process never resends, discards, stages behind or sends
# it without ``adopt=True``; a dead owner's record (or one written before the
# stamp existed) recovers exactly as before.

SHARED = "agent:shared"
HELPER = r'''
import json, os, sys
from astrid.sdk.timeline._common import TimelineEditError
from astrid.sdk.timeline.sync import CommitOutcomeUnknown, TimelineSession
from tests.sdk.test_timeline_sync import Client, Generated


def sent(session):
    return [[raw.decode(), key] for raw, key in session.client.generated.calls]


def open_session():
    session = TimelineSession.open("project-slug", "timeline-slug", client=Client(Generated(None)))
    session.client.generated.path = session.outbox.path
    return session


mode, actions = sys.argv[1], sys.argv[2:]
if mode == "hold":  # leave a flight or only queued commands behind, then stay alive on the pipe
    session = open_session()
    if actions[0] == "flight":
        session.client.generated.lose_ack = True
        try:
            session.move("parent/clip:a", 5, idempotency_key="alpha-move")
        except CommitOutcomeUnknown:
            pass
    else:
        session.queue_move("parent/clip:a", 5)
    state = session._state()
    print(json.dumps({"outbox": str(session.outbox.path), "pid": os.getpid(), "calls": sent(session),
                      "session": (state.get("flight") or state.get("pending_owner") or {}).get("session")}), flush=True)
    for line in sys.stdin:
        if line.strip() == "calls":
            print(json.dumps({"calls": len(session.client.generated.calls)}), flush=True)
    sys.exit(0)

results = []
for action in actions:  # a second process: same actor string, its own Runtime fake
    session = open_session()
    before, outcome = session.outbox.path.read_bytes(), {"action": action}
    try:
        if action in ("flush", "flush-adopt"):
            outcome["receipt"] = session.flush(adopt=action == "flush-adopt")["receipt"]["idempotency_key"]
        elif action == "discard":
            outcome["result"] = session.discard_in_flight()
        elif action == "cli-discard":
            from astrid.packs.timeline.cli_working import _discard_recoverable_outbox

            outcome["result"] = _discard_recoverable_outbox(session.outbox, json.loads(before)["scope"])
        elif action == "stage-flight":
            outcome["result"] = session.move("parent/clip:b", 7, idempotency_key="beta-move")["receipt"]["idempotency_key"]
        elif action == "stage-queue":
            outcome["result"] = len(session.queue_move("parent/clip:b", 7))
        else:
            raise SystemExit(f"unknown action {action}")
    except TimelineEditError as exc:
        outcome["error"] = {"type": type(exc).__name__, "code": getattr(exc, "code", None), "fields": {
            name: getattr(exc, name, None) for name in ("owner", "actor", "key", "adopt", "session", "pid")}}
    outcome["calls"], outcome["unchanged"] = sent(session), session.outbox.path.read_bytes() == before
    results.append(outcome)
print(json.dumps(results), flush=True)
'''


def _run_helper(data_root, *args):
    """Run the helper with the shared actor and one Runtime data root (so one default outbox)."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    script = data_root.parent / "outbox_helper.py"
    script.write_text(HELPER)
    env = {**os.environ, "ASTRID_ACTOR": SHARED, "ASTRID_RUNTIME_DATA_ROOT": str(data_root)}
    env.pop("ASTRID_SESSION", None)
    env["PYTHONPATH"] = os.pathsep.join([str(repo), env.get("PYTHONPATH", "")])
    return subprocess.Popen([sys.executable, str(script), *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, cwd=repo, text=True)


class Holder:
    """A first process sharing the actor: it left a flight or queued commands and stays alive."""

    def __init__(self, tmp_path, kind):
        from astrid.sdk.timeline.outbox import Outbox

        self.root = tmp_path / f"holder-{len(list(tmp_path.iterdir()))}"  # one outbox per holder
        self.process = _run_helper(self.root, "hold", kind)
        self.report = json.loads(self.process.stdout.readline())
        self.outbox, self.pid, self.session = Outbox(self.report["outbox"]), self.report["pid"], self.report["session"]
        self.kind = kind

    @property
    def state(self):
        return json.loads(self.outbox.path.read_bytes())

    @property
    def bytes(self):
        return self.outbox.path.read_bytes()

    @property
    def stamp(self):
        return self.state["flight"] if self.kind == "flight" else self.state["pending_owner"]

    def calls(self):
        print("calls", file=self.process.stdin, flush=True)
        return json.loads(self.process.stdout.readline())["calls"]

    def close(self, *, kill=False):
        import signal

        if kill:
            self.process.send_signal(signal.SIGKILL)
        else:
            self.process.stdin.close()
        self.process.wait(timeout=30)


@pytest.fixture
def holders(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTRID_SESSION", raising=False)
    live = []

    def start(kind):
        live.append(Holder(tmp_path, kind))
        return live[-1]

    yield start
    for holder in live:
        holder.close(kill=True)


def _probe(holder, *actions):
    process = _run_helper(holder.root, "probe", *actions)
    out, err = process.communicate(timeout=120)
    assert process.returncode == 0, err
    return {outcome["action"]: outcome for outcome in json.loads(out)}


def _assert_session_refusal(outcome, holder, *, key, adopt):
    assert "error" in outcome, outcome  # the other live process's record was sent or changed
    error = outcome["error"]
    assert (error["type"], error["code"]) == ("FlightOwnedByAnotherActor", "flight_owned_by_another_actor")
    assert (error["fields"]["owner"], error["fields"]["actor"]) == (SHARED, SHARED)
    assert (error["fields"]["key"], error["fields"]["adopt"]) == (key, adopt)
    assert (error["fields"]["session"], error["fields"]["pid"]) == (holder.session, holder.pid)
    assert outcome["calls"] == [] and outcome["unchanged"] is True


def test_flight_and_queue_carry_the_process_session_and_liveness_stamp(holders):
    from astrid.sdk.timeline import sync

    for kind in ("flight", "pending"):
        holder = holders(kind)
        state = holder.state
        stamp = holder.stamp
        assert isinstance(stamp["session"], str) and stamp["session"]
        process = stamp["process"]
        assert process["pid"] == holder.pid
        # The platform birth identity of the live holder, as its reader observes it.
        assert process["birth_id"] == platform.process_identity(holder.pid)["birth_id"]
        assert process["pid_namespace"] == sync._pid_namespace()
        assert (state["flight"] is None) == (kind == "pending")
        assert state["pending_owner"]["session"] == stamp["session"]


def test_live_foreign_session_flight_and_queue_are_never_resent_discarded_or_staged(tmp_path, holders):
    holder = holders("flight")
    before, calls = holder.bytes, len(holder.report["calls"])
    probes = _probe(holder, "flush", "discard", "cli-discard", "stage-flight")
    for action, adopt in (("flush", "TimelineSession.flush(adopt=True)"),
                          ("discard", "TimelineSession.discard_in_flight(adopt=True)"),
                          ("cli-discard", "TimelineSession.discard_in_flight(adopt=True)"),
                          ("stage-flight", "TimelineSession.flush(adopt=True)")):
        _assert_session_refusal(probes[action], holder, key="alpha-move", adopt=adopt)
    assert holder.bytes == before and holder.calls() == calls

    holder = holders("pending")
    before = holder.bytes
    probes = _probe(holder, "flush", "cli-discard", "stage-queue")
    for action in ("flush", "cli-discard", "stage-queue"):
        adopt = ("TimelineSession.discard_in_flight(adopt=True)" if action == "cli-discard"
                 else "TimelineSession.flush(adopt=True)")
        _assert_session_refusal(probes[action], holder, key=None, adopt=adopt)
    assert holder.bytes == before and holder.calls() == 0


def test_killed_owner_flight_recovers_as_before(tmp_path, holders):
    holder = holders("flight")
    first_body, first_key = holder.report["calls"][0]
    holder.close(kill=True)

    outcome = _probe(holder, "flush")["flush"]

    assert outcome.get("receipt") == first_key
    assert outcome["calls"] == [[first_body, first_key]]
    assert json.loads(holder.bytes)["flight"] is None


def test_legacy_flight_and_queue_without_a_session_stamp_recover_as_before(tmp_path, holders):
    for kind in ("flight", "pending"):
        holder = holders(kind)
        state = holder.state
        (state["flight"] if kind == "flight" else state["pending_owner"]).pop("session")
        holder.outbox.write(state)

        outcome = _probe(holder, "flush")["flush"]

        assert "error" not in outcome, outcome
        assert len(outcome["calls"]) == 1
        if kind == "flight":
            assert outcome["calls"] == [holder.report["calls"][0]]


def test_explicit_adopt_takes_over_a_live_foreign_flight_and_queue(tmp_path, holders):
    holder = holders("flight")
    first_body, first_key = holder.report["calls"][0]
    outcome = _probe(holder, "flush-adopt")["flush-adopt"]
    assert outcome.get("receipt") == "alpha-move"
    assert outcome["calls"] == [[first_body, first_key]]
    assert json.loads(holder.bytes)["flight"] is None

    holder = holders("pending")
    outcome = _probe(holder, "flush-adopt")["flush-adopt"]
    assert "error" not in outcome and len(outcome["calls"]) == 1
    assert json.loads(holder.bytes)["pending"] == []


# --- Liveness key: platform birth identity and pid namespace; never a signal ---

FLUSH_ADOPT = "TimelineSession.flush(adopt=True)"
DISCARD_ADOPT = "TimelineSession.discard_in_flight(adopt=True)"


def _dead_pid():
    """A pid whose process is gone (reaped, so it is absent, not a zombie)."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def _another_birth(pid):
    """A well-formed birth identity of the same boot and namespace other than the live process's (another start)."""
    return re.sub(r"\d", lambda digit: str((int(digit.group()) + 1) % 10), platform.process_identity(pid)["birth_id"], count=1)


def _flight_of_a_gone_process(monkeypatch, tmp_path, *, dry_run=False):
    """Alpha's lost-ack flight, re-stamped as a same-actor process whose pid is gone; optionally a preview."""
    from astrid.sdk.timeline import sync
    from astrid.sdk.timeline.outbox import request_bytes

    client, generated, alpha, first_body, first_key = _alpha_flight_with_lost_ack(monkeypatch, tmp_path)
    state = json.loads(alpha.outbox.path.read_bytes())
    if dry_run:  # a preview whose process died before it could be released
        state["flight"]["body"] = request_bytes({**json.loads(state["flight"]["body"]), "dry_run": True}).decode()
    state["flight"].update(session="a-process-that-is-gone",
                           process={"pid": _dead_pid(), "birth_id": _another_birth(os.getpid())})
    alpha.outbox.write(state)
    return client, generated, first_body, first_key, sync


def test_liveness_probe_never_signals_a_process(monkeypatch):
    """Windows os.kill(pid, 0) is CTRL_C_EVENT: liveness is read from the platform identity only."""
    from astrid.sdk.timeline import sync

    def signal(*_args):
        raise AssertionError("os.kill was used as a liveness probe")

    monkeypatch.setattr(sync.os, "kill", signal)
    assert sync._process_alive({"pid": _dead_pid(), "birth_id": _another_birth(os.getpid())}) is False
    assert sync._process_alive({"pid": os.getpid(), "birth_id": sync._process_identity(os.getpid())["birth_id"]}) is True
    assert sync._process_alive({"pid": os.getpid(), "birth_id": _another_birth(os.getpid())}) is False


def test_recycled_pid_of_a_dead_owner_does_not_block_recovery(tmp_path, monkeypatch):
    """The owner died and its pid was reused: the same pid with another birth identity is a dead owner."""
    client, generated, first_body, first_key, sync = _flight_of_a_gone_process(monkeypatch, tmp_path)
    alpha = _open_as(client, monkeypatch, ALPHA)
    state = json.loads(alpha.outbox.path.read_bytes())
    state["flight"]["process"] = {"pid": os.getpid(), "birth_id": _another_birth(os.getpid())}
    alpha.outbox.write(state)
    calls_before = list(generated.calls)
    monkeypatch.setattr(sync, "_process_identity",
                        lambda pid: {"pid": pid, "birth_id": platform.process_identity(pid)["birth_id"]}, raising=False)

    _open_as(client, monkeypatch, ALPHA).flush()

    assert generated.calls[len(calls_before):] == [(first_body, first_key)]
    assert _flight(alpha) is None


def test_a_flight_stamped_in_another_pid_namespace_is_treated_as_live(tmp_path, monkeypatch):
    """Containers sharing one outbox see one boot id but cannot observe each other's pids."""
    client, generated, _body, _key, sync = _flight_of_a_gone_process(monkeypatch, tmp_path)
    alpha = _open_as(client, monkeypatch, ALPHA)
    state = json.loads(alpha.outbox.path.read_bytes())
    state["flight"].update(session="live-in-another-pid-namespace",
                           process={"pid": _dead_pid(), "birth_id": _another_birth(os.getpid()),
                                    "pid_namespace": "pid:[4026532200]"})
    alpha.outbox.write(state)
    before, calls_before = alpha.outbox.path.read_bytes(), list(generated.calls)
    monkeypatch.setattr(sync, "_pid_namespace", lambda: "pid:[4026531834]", raising=False)
    monkeypatch.setattr(sync, "_process_identity", lambda pid: None, raising=False)  # that pid is not observable here

    with pytest.raises(TimelineEditError) as excinfo:
        _open_as(client, monkeypatch, ALPHA).flush()

    error = excinfo.value
    assert error.code == "flight_owned_by_another_actor"
    assert (error.owner, error.actor, error.key, error.adopt) == (ALPHA, ALPHA, "alpha-move", FLUSH_ADOPT)
    assert generated.calls == calls_before and alpha.outbox.path.read_bytes() == before


def _live_queue_behind_a_dead_flight(monkeypatch, tmp_path, *, dry_run, reader_name):
    """Process B queued behind dead A's flight; the reader is another process, for which B is live."""
    from astrid.sdk.timeline import sync

    client, generated, _body, _key, sync = _flight_of_a_gone_process(monkeypatch, tmp_path, dry_run=dry_run)
    process_b = _open_as(client, monkeypatch, ALPHA)
    process_b.queue_move("parent/clip:b", 7)
    state = process_b._state()
    assert len(state["pending"]) == 2 and state["pending_owner"]["process"]["pid"] == os.getpid()
    monkeypatch.setattr(sync, "_session_id", lambda: reader_name)
    return client, generated, _open_as(client, monkeypatch, ALPHA), sync


def _assert_live_queue_refused(excinfo, reader_name):
    error = excinfo.value
    assert error.code == "flight_owned_by_another_actor"
    assert (error.owner, error.actor, error.key, error.adopt) == (ALPHA, ALPHA, None, DISCARD_ADOPT)
    assert error.session != reader_name and error.pid == os.getpid()


def test_discard_of_a_dead_flight_never_drops_a_live_process_queued_behind_it(tmp_path, monkeypatch):
    from astrid.packs.timeline.cli_working import _discard_recoverable_outbox

    for dry_run, cleared in ((True, "cleared_preview"), (False, "not_committed")):
        client, generated, reader, sync = _live_queue_behind_a_dead_flight(
            monkeypatch, tmp_path, dry_run=dry_run, reader_name=f"reader-{dry_run}")
        monkeypatch.setattr(sync, "_flight_committed", lambda *args: False)
        before, calls = reader.outbox.path.read_bytes(), list(generated.calls)
        with pytest.raises(TimelineEditError) as excinfo:
            reader.discard_in_flight()
        _assert_live_queue_refused(excinfo, f"reader-{dry_run}")
        with pytest.raises(TimelineEditError) as cli_excinfo:
            _discard_recoverable_outbox(reader.outbox, json.loads(before)["scope"])
        _assert_live_queue_refused(cli_excinfo, f"reader-{dry_run}")
        assert (reader.outbox.path.read_bytes(), generated.calls) == (before, calls)
        # Only the explicit adopt takes the dead flight and the live queue over.
        assert reader.discard_in_flight(adopt=True) == cleared
        assert json.loads(reader.outbox.path.read_bytes())["pending"] == [] and generated.calls == calls


UNDO = {"schema_version": 1, "op": "timeline.inverse", "version": "1", "select": None, "args": {"publications": ["pub-1"]}}
RESTORE = {"schema_version": 1, "op": "timeline.restore", "version": "1", "select": None,
           "args": {"revision_id": "rev-1", "content_digest": "digest-1"}}


@pytest.mark.parametrize("call, intent", [("undo", (["pub-1"],)), ("restore", ("rev-1", "digest-1"))])
def test_undo_and_restore_do_not_take_over_a_live_foreign_queue(tmp_path, monkeypatch, call, intent):
    """The queue already equals the undo/restore command, queued by another live process of this actor."""
    monkeypatch.setenv("ASTRID_RUNTIME_DATA_ROOT", str(tmp_path / "data"))
    monkeypatch.delenv("ASTRID_SESSION", raising=False)
    generated = Generated(tmp_path / "unused.json")
    client = Client(generated)
    alpha = _open_as(client, monkeypatch, ALPHA)
    generated.path = alpha.outbox.path
    alpha.queue_move("parent/clip:a", 5)
    state = json.loads(alpha.outbox.path.read_bytes())
    state["pending"] = [UNDO if call == "undo" else RESTORE]
    state["pending_owner"].update(session="another-live-process-of-alpha")  # this process's pid and birth: alive
    alpha.outbox.write(state)
    before, calls = alpha.outbox.path.read_bytes(), list(generated.calls)

    with pytest.raises(TimelineEditError) as excinfo:
        getattr(alpha, call)(*intent)

    error = excinfo.value
    assert error.code == "flight_owned_by_another_actor"
    assert (error.owner, error.actor, error.key, error.adopt) == (ALPHA, ALPHA, None, FLUSH_ADOPT)
    assert alpha.outbox.path.read_bytes() == before and generated.calls == calls


def test_legacy_queue_without_any_owner_key_recovers_as_before(tmp_path, holders):
    """A queued outbox saved before ``pending_owner`` existed has no such key at all."""
    holder = holders("pending")
    state = holder.state
    state.pop("pending_owner")
    holder.outbox.write(state)
    commands = state["pending"]

    outcome = _probe(holder, "flush")["flush"]

    assert "error" not in outcome, outcome
    assert len(outcome["calls"]) == 1
    assert json.loads(outcome["calls"][0][0])["commands"] == commands  # sent exactly as queued
    assert json.loads(holder.bytes)["pending"] == []
