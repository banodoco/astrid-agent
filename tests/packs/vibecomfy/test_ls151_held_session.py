"""Plan 55 LS-15.1: the LS-5 review's obligations, held for one target.

LS-5 left three things to the resident session, and this is them: the held pair
belongs to a *target* rather than a job, so two jobs running beside each other
share it without waiting for one another's downloads; a ComfyUI that restarts is
used over the websocket again on the next job instead of keeping the fallback
the restart installed; and a job whose POST comes after a long idle starts
cleanly, on a connection the engine still holds — never on a keep-alive ComfyUI
has already closed, which is what LS-5's per-job pair risked once it was kept.

Every probe runs against the real aiohttp peer (`tests.helpers.ls5_comfy_peer`)
on real sockets: a real websocket, a real keep-alive that expires, and a real
history body held open mid-download.
"""
from __future__ import annotations

import select
import socket
import threading
import time

import pytest

from astrid.core.generation.backends import comfy_held
from astrid.core.generation.backends.comfy_held import ComfyTargetSession
from astrid.core.generation.backends.comfy_target import ComfyTarget
from astrid.packs.vibecomfy import fast_lane
from tests.helpers.ls5_comfy_peer import ComfyPeer

#: One installation identity, so a target's session is decided by the target.
INSTALLATION = "ls151-installation"


def _held_pair(peer: ComfyPeer) -> ComfyTargetSession:
    """This target's held pair, taken exactly as the pack's local run takes it."""
    lane = fast_lane.LocalFastLane(installation=INSTALLATION)
    session = lane.session_for(target=peer.url)
    assert lane.session_for(target=peer.url) is session, "a target has one session, not one per job"
    owner = session.held_transport(lambda: ComfyTargetSession(ComfyTarget(peer.url, "attached")))
    assert session.held_transport(lambda: pytest.fail("a job opened its own transport pair")) is owner
    return owner


def _until(condition, what: str, timeout: float = 10.0) -> None:
    """Wait for a real event on the peer (a drop, a reap), never for a fixed sleep."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.01)
    raise AssertionError(f"timed out waiting for {what}")


def _peer_reaped_the_keep_alive(owner: ComfyTargetSession) -> None:
    """Wait for the peer's own keep-alive expiry, without consuming the EOF."""
    sock = owner.pool.warm.connection.sock
    assert select.select([sock], [], [], 5)[0], "the peer never reaped its idle HTTP connection"
    assert sock.recv(1, socket.MSG_PEEK) == b""


def _posts(peer: ComfyPeer) -> list[int]:
    """The connection each accepted prompt arrived on, in order."""
    return [connection for path, connection in peer.connections if path == "/prompt"]


def test_two_concurrent_jobs_share_one_held_session_without_waiting_on_each_other():
    with ComfyPeer(auto_complete=False) as peer:
        owner = _held_pair(peer)
        try:
            first = owner.client()
            one = first.submit_prompt({"prompt": {}})
            peer.complete(one["prompt_id"])
            # The first job's history read is held open by the peer.
            peer.hold_path = f"/history/{one['prompt_id']}"

            downloaded = {}

            def read_history():
                downloaded["history"] = first.history(one["prompt_id"])

            reader = threading.Thread(target=read_history, name="ls151-first-job")
            reader.start()
            assert peer.hold_started.wait(10), "the first job never reached its history download"

            # A second job on the same target starts while that download is open.
            posted = {}

            def submit():
                posted["prompt"] = owner.client().submit_prompt({"prompt": {}})

            second = threading.Thread(target=submit, name="ls151-second-job")
            second.start()
            second.join(timeout=10)

            assert not second.is_alive(), "the second job waited for the first job's download"
            assert not peer.hold_release.is_set(), "the first job's download finished first"
            assert posted["prompt"]["prompt_id"] == "prompt-2"
            assert peer.counts()["POST /prompt"] == 2

            # One pair served both jobs, and the second job did not queue behind
            # the first job's download on the first job's connection.
            assert peer.counts()["GET /ws"] == 1
            assert first.held_session is owner
            assert first.generation is owner.generation
            first_connection, second_connection = _posts(peer)
            assert first_connection != second_connection

            peer.hold_release.set()
            reader.join(timeout=10)
            assert not reader.is_alive()
            assert downloaded["history"][one["prompt_id"]]["outputs"] == peer.outputs
        finally:
            owner.close()


def test_a_restarted_comfyui_uses_the_websocket_again_on_the_next_job():
    with ComfyPeer(auto_complete=False) as peer:
        owner = _held_pair(peer)
        try:
            first = owner.client()
            assert first.held_session is owner
            assert first.submit_prompt({"prompt": {}})["prompt_id"] == "prompt-1"
            assert peer.counts()["GET /ws"] == 1

            # ComfyUI restarts: the held route drops...
            peer.drop()
            _until(lambda: owner.generation.retired, "the restart to drop the held route")

            # ...and while it is starting up its websocket refuses, so this job
            # is served by the labelled bounded poll the review requires to stay.
            peer.mode = "unsupported"
            degraded = owner.client()
            assert degraded.held_session is None
            assert owner.fallback_reason is not None
            assert degraded.submit_prompt({"prompt": {}})["prompt_id"] == "prompt-2"

            # Fully back: the next job must use the websocket again, not keep the
            # fallback the restart installed.
            peer.mode = "success"
            attempts = peer.counts()["GET /ws"]
            third = owner.client()
            assert owner.fallback_reason is None
            assert third.held_session is owner
            assert third.generation is owner.generation
            assert peer.counts()["GET /ws"] == attempts + 1
            assert third.submit_prompt({"prompt": {}})["prompt_id"] == "prompt-3"
            assert peer.counts()["POST /prompt"] == 3
        finally:
            owner.close()


def test_two_jobs_through_run_local_server_share_the_targets_one_pair(monkeypatch, tmp_path):
    """The pack's own job entrypoint, in the retained child, hands both jobs one pair."""
    from astrid.packs.vibecomfy import local_server_engine

    sessions = []
    with ComfyPeer() as peer:
        def prepare(_resolved, _destination, *, session, **_kwargs):
            sessions.append(session)
            client = session.client()
            client.object_info()
            posted = client.submit_prompt({"prompt": {}})
            return {posted["prompt_id"]: {"outputs": peer.outputs}}

        monkeypatch.setattr(local_server_engine, "_run_local_server", prepare)
        monkeypatch.setenv(fast_lane.RESIDENT_ENV, "1")
        try:
            for attempt in range(2):
                local_server_engine.run_local_server(
                    object(), tmp_path, comfy_url=peer.url, comfy_output_dir="",
                    task_identity="ls151", attempt_identity=f"attempt-{attempt}", run_inputs=None)

            assert sessions[0] is sessions[1], "a second job on this target opened its own pair"
            assert sessions[0].generation is sessions[1].generation
            assert peer.counts()["GET /ws"] == 1
            assert peer.counts()["POST /prompt"] == 2
        finally:
            sessions[0].close()


def test_a_warm_post_after_a_long_idle_starts_cleanly(monkeypatch):
    class AdvancedClock:
        """The pair's own clock, past the plan's 120 s idle without waiting for it."""

        def monotonic(self):
            return time.monotonic() + 120

    with ComfyPeer(keepalive_timeout=1) as peer:
        owner = _held_pair(peer)
        try:
            first = owner.client()
            assert first.submit_prompt({"prompt": {}})["prompt_id"] == "prompt-1"
            assert peer.counts()["GET /ws"] == 1

            # ComfyUI reaps the idle keep-alive; the next job's POST comes long
            # afterwards (the plan's 120 s).
            _peer_reaped_the_keep_alive(owner)
            monkeypatch.setattr(comfy_held, "time", AdvancedClock())
            second = owner.client()
            monkeypatch.undo()

            assert second.submit_prompt({"prompt": {}})["prompt_id"] == "prompt-2"

            # The POST was written on a fresh connection, and the pair — its
            # websocket included — was never retired to get there.
            first_connection, second_connection = _posts(peer)
            assert first_connection != second_connection
            assert not owner.generation.retired
            assert peer.counts()["GET /ws"] == 1
        finally:
            owner.close()
