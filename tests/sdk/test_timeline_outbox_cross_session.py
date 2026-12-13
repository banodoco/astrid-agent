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

import pytest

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
