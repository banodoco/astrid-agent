from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from astrid.core.execution import generic_host, task_scope
from astrid.core.execution import process_group as pg
from astrid.core.execution.task_scope import TaskScopeUnresolved, spawn

PY = sys.executable
pytestmark = pytest.mark.posix_native

GRANDCHILDREN = (
    "import subprocess,sys,time;"
    "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
    "print(c.pid,flush=True);time.sleep(60)"
)
STUBBORN = (
    "import signal,sys,time,subprocess;"
    "signal.signal(signal.SIGTERM,signal.SIG_IGN);"
    "c=subprocess.Popen([sys.executable,'-c','import signal,time;"
    "signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(60)']);"
    "print(c.pid,flush=True);time.sleep(60)"
)
ESCAPEE = (
    "import subprocess,sys,time;"
    "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)'],start_new_session=True);"
    "print(c.pid,flush=True);time.sleep(60)"
)


def alive(pid: int) -> bool:
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


def launch(code: str):
    process = spawn([PY, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return process, int(process.stdout.readline())


def test_group_with_grandchildren_is_killed_at_teardown():
    process, child = launch(GRANDCHILDREN)
    assert alive(child)
    assert task_scope.stop(process, 1.0).status == "settled"
    assert not alive(child) and process.returncode is not None


def test_kill_escalation_for_term_ignorers(monkeypatch):
    process, child = launch(STUBBORN)
    time.sleep(0.3)
    sent = []
    killpg = task_scope._killpg

    def record_signal(pgid, sig):
        sent.append(sig)
        return killpg(pgid, sig)

    monkeypatch.setattr(task_scope, "_killpg", record_signal)
    report = task_scope.stop(process, 0.3)
    assert report.status == "settled"
    assert signal.SIGKILL in sent
    assert not alive(child)
    assert process.returncode is not None


def test_cancel_midrun_leaves_nothing():
    process, child = launch(GRANDCHILDREN)
    assert process.poll() is None
    generic_host._terminate_process_group(process, grace_seconds=0.5)
    assert not alive(child) and not alive(process.pid)


LEADER_EXITS_BEFORE_HELPER = (
    "import subprocess,sys;"
    "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
    "print(c.pid,flush=True)"
)


def _record_scope_signals(monkeypatch):
    """Record every ``killpg`` the scope path asks the kernel for, unchanged."""
    sent = []
    killpg = os.killpg
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: sent.append((pgid, sig)) or killpg(pgid, sig))
    return sent


def test_leader_exits_before_helper(monkeypatch):
    """A reaped leader no longer pins its PGID, so the scope refuses to signal by number.

    Once the caller has reaped the leader, nothing proves the numeric group still
    names this scope's session (the pid may name another one). The surviving
    helper is reported unresolved and nothing is signalled.
    """
    process, helper = launch(LEADER_EXITS_BEFORE_HELPER)
    sent = _record_scope_signals(monkeypatch)
    try:
        process.wait()
        assert alive(helper)
        report = task_scope.stop(process, 0.5)
        assert report.status == "unresolved"
        assert [s.pid for s in report.survivors] == [helper]
        assert "nothing was signalled" in report.detail
        assert sent == []  # no PGID signal after the caller's reap
    finally:
        if alive(helper):
            os.kill(helper, 9)


def test_unreaped_leader_keeps_its_group_pinned_and_stop_settles_the_helper(monkeypatch):
    """While the leader's unreaped zombie holds the pid, the PGID cannot name another session.

    The kernel keeps a pid allocated until every task of its group and session
    is gone, so the scope still signals its group and settles the helper, then
    reaps the leader.
    """
    from runtime_protocol import platform

    process, helper = launch(LEADER_EXITS_BEFORE_HELPER)
    sent = _record_scope_signals(monkeypatch)
    try:
        deadline = time.monotonic() + 5
        while not platform.tree_exited(process) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert platform.tree_exited(process) and process.returncode is None
        assert alive(helper) and os.getpgid(helper) == process.pid
        report = task_scope.stop(process, 0.5)
        assert report.status == "settled" and report.survivors == ()
        assert (process.pid, signal.SIGTERM) in sent
        assert not alive(helper)
        assert process.returncode == 0  # reaped by the stop, after the helper settled
    finally:
        if alive(helper):
            os.kill(helper, 9)


def test_setsid_escapee_is_reported_unresolved_and_not_signalled():
    process, escapee = launch(ESCAPEE)
    try:
        with pytest.raises(TaskScopeUnresolved) as raised:
            generic_host._terminate_process_group(process, grace_seconds=0.3)
        report = raised.value.report
        assert report.status == "unresolved"
        assert [s.pid for s in report.survivors] == [escapee]
        assert str(escapee) in str(raised.value)
        assert alive(escapee)  # a census finding is never signal authority
        # Unresolved fails the task, it is not a host-latching custody error.
        assert not issubclass(TaskScopeUnresolved, generic_host.CleanupUncertainError)
    finally:
        os.kill(escapee, 9)


def test_setsid_escapee_stays_unresolved_across_consecutive_stops(tmp_path):
    """A member a sample proved is kept on its owner across stops until a sample settles it.

    The first stop reaps the leader and reports the escapee. The next stop finds nothing
    in the group or under the reaped leader, and must still not clear the scope while
    the escapee lives; once the escapee is gone a later stop settles and clears it.
    """
    journal = tmp_path / "scopes.json"
    task_scope.set_orphan_journal(journal)
    process, escapee = launch(ESCAPEE)
    try:
        first = task_scope.stop(process, 0.3, 0.3)
        assert first.status == "unresolved" and [s.pid for s in first.survivors] == [escapee]
        assert process.returncode is not None  # the unresolved stop still reaped the leader
        second = task_scope.stop(process, 0.3, 0.3)
        assert alive(escapee)
        assert second.status == "unresolved" and [s.pid for s in second.survivors] == [escapee]
        assert json.loads(journal.read_text())  # a live proved member keeps the scope journalled
        os.kill(escapee, 9)
        deadline = time.monotonic() + 5
        while alive(escapee) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not alive(escapee)
        assert task_scope.stop(process, 0.3, 0.3).status == "settled"
        assert json.loads(journal.read_text()) == []
    finally:
        task_scope.set_orphan_journal(None)
        if alive(escapee):
            os.kill(escapee, 9)


def test_stop_never_settles_while_the_leader_is_still_live(monkeypatch):
    """Denied signalling and expired waits leave the leader alive: an unresolved scope, never settled."""
    process = spawn([PY, "-c", "import time;time.sleep(60)"])
    try:
        monkeypatch.setattr(task_scope.platform, "signal_tree", lambda _process, _sig: None)
        report = task_scope.stop(process, 0.0, 0.0)
        assert process.returncode is None and alive(process.pid)
        assert report.status == "unresolved"
        assert [s.pid for s in report.survivors] == [process.pid]
    finally:
        process.kill()
        process.wait()


# --- crash-orphan journal ---------------------------------------------------

def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_journal_records_scope_owner_only_and_clears_on_settle(tmp_path):
    journal = tmp_path / "scopes.json"
    task_scope.set_orphan_journal(journal)
    try:
        process = spawn([PY, "-c", "import time;time.sleep(60)"], cwd=str(tmp_path))
        import json, stat
        entries = json.loads(journal.read_text())
        assert [(e["pid"], e["pgid"]) for e in entries] == [(process.pid, process.pid)]
        assert entries[0]["start"] and entries[0]["task"] == str(tmp_path)
        assert stat.S_IMODE(journal.stat().st_mode) == 0o600
        assert task_scope.stop(process, 0.3).status == "settled"
        assert json.loads(journal.read_text()) == []
    finally:
        task_scope.set_orphan_journal(None)


def test_startup_kills_recorded_live_group_from_a_crashed_host(tmp_path):
    journal = tmp_path / "scopes.json"
    task_scope.set_orphan_journal(journal)
    try:
        process = spawn([PY, "-c", GRANDCHILDREN.replace("time.sleep(60)", "time.sleep(60)")],
                        stdout=subprocess.PIPE, text=True)
        grandchild = int(process.stdout.readline())
    finally:
        task_scope.set_orphan_journal(None)  # the host "crashed": no stop, entry stays
    try:
        notes = task_scope.reap_orphans(journal)
        assert notes and "killed orphan task scope" in notes[0]
        process.wait(timeout=5)
        deadline = time.monotonic() + 5
        while not _gone(grandchild) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _gone(grandchild)
        assert journal.read_text() == "[]"
    finally:
        for pid in (process.pid, grandchild):
            try:
                os.killpg(pid, 9)
            except (ProcessLookupError, PermissionError):
                pass


def test_managed_stdin_eof_waits_for_host_task_tree_cleanup(tmp_path):
    from astrid.core.execution.generic_host import _ManagedStdinShutdown

    journal = tmp_path / "scopes.json"
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, "r", encoding="utf-8")
    host = generic_host.GenericPackHost(pack_roots=[], client=None)
    process = None
    task_scope.set_orphan_journal(journal)
    try:
        process = spawn(
            [PY, "-c", GRANDCHILDREN], cwd=str(tmp_path), stdout=subprocess.PIPE, text=True
        )
        assert process.stdout is not None
        grandchild = int(process.stdout.readline())
        host._track_process(process)
        lifecycle = _ManagedStdinShutdown(host, stream)
        lifecycle.start()
        os.close(write_fd)
        write_fd = -1

        assert lifecycle.run_loop(lambda: host._shutdown.wait(timeout=5))
        assert process.wait(timeout=5) is not None
        deadline = time.monotonic() + 5
        while not _gone(grandchild) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert _gone(grandchild)
        assert journal.read_text() == "[]"
    finally:
        if write_fd >= 0:
            os.close(write_fd)
        stream.close()
        if process is not None and process.poll() is None:
            task_scope.stop(process, 0.5)
        if process is not None and process.stdout is not None:
            process.stdout.close()
        task_scope.set_orphan_journal(None)


def test_startup_never_signals_a_recorded_pid_now_owned_by_an_unrelated_process(tmp_path):
    import json
    bystander = subprocess.Popen([PY, "-c", "import time;time.sleep(60)"], start_new_session=True)
    try:
        # Same pid and group number as the bystander, but a different start time:
        # the recorded owner died and the pid was reused.
        journal = tmp_path / "scopes.json"
        journal.write_text(json.dumps([{"pid": bystander.pid, "pgid": bystander.pid,
                                        "start": "long-ago", "task": "t"}]))
        assert task_scope.reap_orphans(journal) == []
        assert bystander.poll() is None
        assert journal.read_text() == "[]"
    finally:
        bystander.kill()
        bystander.wait()


# --- 38-LR3: census completeness for one recovery question, bounded re-sample ---
# Hand-built censuses in the Runtime producer's shape. The module's ``sys`` is
# pinned to Linux so the Linux-only rules run on every POSIX venue.

BOOT, PIDNS = "b007-1d", 4026531836
TARGET = 500  # journal group, registered pid and host pid in these fixtures


def _birth(ticks, pidns=PIDNS):
    return f"proc-start-ticks:{ticks};boot:{BOOT};pidns:{pidns}"


def _row(pid, ppid, pgid, sid, ticks, kind="live"):
    return {"pid": pid, "parent_pid": ppid, "process_group": pgid, "session_id": sid,
            "start_ticks": str(ticks), "kind": kind}


def _census(live=(), outside=(), unavailable=(), *, unknown=None, edges=(), status=None, failure=None):
    """live/outside/unavailable rows are (pid, ppid, pgid, sid, ticks)."""
    census = pg._Census()
    census.topology_scope = {"boot_id": BOOT, "pidns_inode": PIDNS}
    for pid, ppid, pgid, sid, ticks in live:
        census[pid] = pg._ProcessInfo(pid, ppid, pgid, _birth(ticks), uid=1000, session=sid)
        census.topology[pid] = _row(pid, ppid, pgid, sid, ticks)
    for bucket, rows in ((census.outside_scope, outside), (census.identity_unavailable, unavailable)):
        for pid, ppid, pgid, sid, ticks in rows:
            census.topology[pid] = _row(pid, ppid, pgid, sid, ticks)
            bucket[pid] = "Linux PID namespace observation unavailable"
    census.unknown = dict(unknown or {})
    census.unverified_parents = frozenset(edges)
    census.status = status or ("partial" if census.unknown or edges else "complete")
    census.failure = failure
    return census


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(pg, "sys", SimpleNamespace(**{**vars(sys), "platform": "linux"}))


HOST = (TARGET, 1, TARGET, TARGET, 1000)          # the anchor: host / group leader
OTHER_USER = (40, 1, 40, 40, 10)                 # an older daemon of another user
YOUNG_OTHER = (900, 1, 900, 900, 2000)           # younger than the host, parent is init
SIBLING = (60, 1, 60, 60, 20)                    # an unrelated, fully observed process


def test_strict_census_gate_still_refuses_classified_rows(linux):
    census = _census(live=[HOST], outside=[OTHER_USER])
    assert census and census.status == "complete"
    assert not pg._census_complete(census)  # unchanged: only the scoped helper may exclude


def test_proven_non_members_are_excluded_per_question(linux):
    census = _census(live=[HOST, (501, TARGET, TARGET, TARGET, 1001)],
                     outside=[OTHER_USER, YOUNG_OTHER, (901, 900, 900, 900, 2001)],
                     unavailable=[(902, 0, 0, 0, 2002)])
    anchor = _birth(1000)
    assert pg._census_complete_for(census, anchor_birth=anchor, group=TARGET)
    assert pg._census_complete_for(census, anchor_birth=anchor, descendants_of=TARGET)
    assert pg._census_complete_for(_census(live=[SIBLING], outside=[OTHER_USER, YOUNG_OTHER]),
                                   anchor_birth=anchor, pid=TARGET)
    # Group 0 (no group id in this namespace) cannot be the target group.
    assert pg._census_complete_for(_census(live=[HOST], outside=[(41, 1, 0, 0, 5)]),
                                   anchor_birth=anchor, group=TARGET)


@pytest.mark.parametrize("question", ["pid", "group", "descendants_of"])
def test_hidden_member_is_never_excluded(linux, question):
    anchor = _birth(1000)
    hidden = {
        "pid": _census(live=[SIBLING], outside=[(TARGET, 1, 77, 77, 1000)]),    # the target itself
        "group": _census(live=[HOST], outside=[(903, 1, TARGET, TARGET, 2003)]),  # a member
        "descendants_of": _census(live=[HOST], outside=[(904, TARGET, 904, 904, 2004)]),  # a child
    }[question]
    assert not pg._census_complete_for(hidden, anchor_birth=anchor, **{question: TARGET})


def test_hidden_group_leader_pid_and_grandchild_are_not_excluded(linux):
    anchor = _birth(1000)
    leader_moved = _census(live=[SIBLING], outside=[(TARGET, 1, 77, 77, 1000)])
    assert not pg._census_complete_for(leader_moved, anchor_birth=anchor, group=TARGET)
    grandchild = _census(live=[HOST, (501, TARGET, 501, 501, 1001)], outside=[(905, 501, 905, 905, 2005)])
    assert not pg._census_complete_for(grandchild, anchor_birth=anchor, descendants_of=TARGET)
    via_classified = _census(live=[HOST], outside=[(906, TARGET, 906, 906, 2006), (907, 906, 907, 907, 2007)])
    assert not pg._census_complete_for(via_classified, anchor_birth=anchor, descendants_of=TARGET)


@pytest.mark.parametrize("breakage", [
    "no-topology", "pid-mismatch", "group-not-int", "negative-parent", "ticks-missing", "ticks-not-digits",
    "kind-unknown", "live-disagrees", "live-ticks-disagree", "witness-on-live-row", "witness-ticks-disagree",
])
def test_unproven_row_keeps_census_incomplete(linux, breakage):
    census = _census(live=[HOST], outside=[YOUNG_OTHER])
    row = census.topology[900]
    if breakage == "no-topology":
        del census.topology[900]
    elif breakage == "pid-mismatch":
        row["pid"] = 901
    elif breakage == "group-not-int":
        row["process_group"] = "900"
    elif breakage == "negative-parent":
        row["parent_pid"] = -1
    elif breakage == "ticks-missing":
        del row["start_ticks"]
    elif breakage == "ticks-not-digits":
        row["start_ticks"] = "2e3"
    elif breakage == "kind-unknown":
        row["kind"] = "dying"
    elif breakage == "live-disagrees":
        census[900] = pg._ProcessInfo(900, 1, TARGET, _birth(2000), uid=1000, session=900)
    elif breakage == "live-ticks-disagree":
        census[900] = pg._ProcessInfo(900, 1, 900, _birth(2001), uid=1000, session=900)
    elif breakage == "witness-on-live-row":
        census.exited[900] = _birth(2000)
    elif breakage == "witness-ticks-disagree":
        row["kind"] = "exited"
        census.exited[900] = _birth(1999)
    anchor = _birth(1000)
    for question in ("pid", "group", "descendants_of"):
        assert not pg._census_complete_for(census, anchor_birth=anchor, **{question: TARGET}), question


@pytest.mark.parametrize("breakage", [
    "unknown-row", "unknown-row-beside-live-edge", "failure", "unavailable", "partial-without-edges", "edge-not-live",
    "anchor-legacy", "anchor-other-pidns", "anchor-other-boot", "no-topology-scope", "no-target", "target-1",
])
def test_unproven_census_or_anchor_keeps_census_incomplete(linux, breakage):
    kwargs = {"group": TARGET}
    anchor = _birth(1000)
    census = _census(live=[HOST], outside=[OTHER_USER])
    if breakage == "unknown-row":
        census.unknown = {903: "Linux process incarnation or topology changed across census"}
        census.status = "partial"
    elif breakage == "failure":
        census.failure = "Linux proc census unavailable"
    elif breakage == "unavailable":
        census.status = "unavailable"
    elif breakage == "partial-without-edges":
        census.status = "partial"
    elif breakage == "unknown-row-beside-live-edge":
        census[920] = pg._ProcessInfo(920, 1, 920, _birth(2020), uid=1000, session=920)
        census.unverified_parents = frozenset({920})
        census.unknown = {903: "process appeared during census"}
        census.status = "partial"
    elif breakage == "edge-not-live":
        census.unverified_parents = frozenset({903})
        census.status = "partial"
    elif breakage == "anchor-legacy":
        anchor = f"{BOOT}:1000"
    elif breakage == "anchor-other-pidns":
        anchor = _birth(1000, pidns=PIDNS + 1)
    elif breakage == "anchor-other-boot":
        anchor = anchor.replace(BOOT, "another-boot")
    elif breakage == "no-topology-scope":
        census.topology_scope = None
    elif breakage == "no-target":
        kwargs = {}
    elif breakage == "target-1":
        kwargs = {"group": 1}
    assert not pg._census_complete_for(census, anchor_birth=anchor, **kwargs)


def test_descendant_proof_refuses_unordered_or_broken_ancestry(linux):
    anchor = _birth(1000)
    same_tick_parent = _census(live=[HOST], outside=[(910, 1, 910, 910, 2010), (911, 910, 911, 911, 2010)])
    assert not pg._census_complete_for(same_tick_parent, anchor_birth=anchor, descendants_of=TARGET)
    missing_parent = _census(live=[HOST], outside=[(912, 7777, 912, 912, 2012)])
    assert not pg._census_complete_for(missing_parent, anchor_birth=anchor, descendants_of=TARGET)
    cycle = _census(live=[HOST], outside=[(913, 914, 913, 913, 2014), (914, 913, 914, 914, 2013)])
    assert not pg._census_complete_for(cycle, anchor_birth=anchor, descendants_of=TARGET)
    # Without the host's live row there is no age proof; a young row needs its chain.
    assert pg._census_complete_for(_census(live=[SIBLING], outside=[YOUNG_OTHER]),
                                   anchor_birth=anchor, descendants_of=TARGET)
    # An older row is proved by age alone, even when its parent is not in the census.
    assert pg._census_complete_for(_census(live=[HOST], outside=[(916, 7777, 916, 916, 9)]),
                                   anchor_birth=anchor, descendants_of=TARGET)
    assert not pg._census_complete_for(_census(live=[SIBLING], outside=[(915, 916, 915, 915, 9)]),
                                       anchor_birth=anchor, descendants_of=TARGET)


def test_unverified_parent_edge_on_a_live_row_answers_only_with_its_own_proof(linux):
    anchor = _birth(1000)
    orphan = (920, 1, TARGET, TARGET, 2020)  # a group member reparented to an opaque init
    census = _census(live=[HOST, orphan], edges=[920])
    assert pg._census_complete_for(census, anchor_birth=anchor, group=TARGET)  # it is in members
    assert pg._census_complete_for(census, anchor_birth=anchor, descendants_of=TARGET)
    child = _census(live=[(921, TARGET, 921, 921, 2021)], edges=[921])  # its parent is not live
    assert not pg._census_complete_for(child, anchor_birth=anchor, descendants_of=TARGET)


def test_anchor_defaults_to_this_observers_scope(linux, monkeypatch):
    census = _census(live=[HOST], outside=[OTHER_USER])
    monkeypatch.setattr(pg, "scoped_linux_identity", lambda pid: {"pid": pid, "birth_id": _birth(3)})
    assert pg._census_complete_for(census, anchor_birth=None, group=TARGET)
    monkeypatch.setattr(pg, "scoped_linux_identity", lambda pid: {"pid": pid, "birth_id": _birth(3, PIDNS + 1)})
    assert not pg._census_complete_for(census, anchor_birth=None, group=TARGET)

    def unavailable(_pid):
        raise OSError("Linux process identity scope unavailable")

    monkeypatch.setattr(pg, "scoped_linux_identity", unavailable)
    assert not pg._census_complete_for(census, anchor_birth=None, group=TARGET)


def test_group_signal_recovery_uses_the_group_question(linux, monkeypatch):
    from astrid.core.execution import platform_helpers

    member = (501, TARGET, TARGET, TARGET, 1001)
    census = _census(live=[HOST, member], outside=[OTHER_USER])
    monkeypatch.setattr(platform_helpers, "sys", SimpleNamespace(**{**vars(sys), "platform": "linux"}))
    monkeypatch.setattr(pg, "_process_snapshot", lambda: census)
    monkeypatch.setattr(pg, "scoped_linux_identity", lambda pid: {
        "pid": pid, "birth_id": census[pid].birth, "process_group": census[pid].pgid, "uid": 1000})
    sent = []
    monkeypatch.setattr(platform_helpers.platform, "signal_process", lambda identity, sig: sent.append(identity["pid"]))
    platform_helpers._signal_linux_observed_group(TARGET, signal.SIGTERM, _birth(1000))
    assert sent == [501, TARGET]  # members first, then the leader
    census.topology[40]["process_group"] = TARGET  # the other user's row would be a hidden member
    with pytest.raises(OSError, match="process group census incomplete"):
        platform_helpers._signal_linux_observed_group(TARGET, signal.SIGTERM, _birth(1000))
    assert sent == [501, TARGET]


def _raced(extra=()):
    return _census(live=[HOST, *extra], unknown={950: "Linux process incarnation or topology changed across census"})


def test_resample_converges_when_the_raced_row_settles_within_the_deadline(monkeypatch):
    samples = [_census(live=[HOST])]
    monkeypatch.setattr(pg, "_process_snapshot", lambda: samples.pop(0))
    monkeypatch.setattr(pg.time, "sleep", lambda _s: None)
    settled = pg._resampled(_raced(), lambda census: not census.unknown, time.monotonic() + 30)
    assert not settled.unknown and samples == []


def test_resample_is_bounded_and_the_last_sample_still_fails(monkeypatch):
    calls = []
    monkeypatch.setattr(pg, "_process_snapshot", lambda: calls.append(1) or _raced())
    monkeypatch.setattr(pg.time, "sleep", lambda _s: None)
    still = pg._resampled(_raced(), lambda census: not census.unknown, None)
    assert still.unknown and len(calls) == pg._CENSUS_RESAMPLES == 2
    calls.clear()
    pg._resampled(_raced(), lambda census: not census.unknown, time.monotonic() - 1)  # deadline spent
    assert calls == []
    pg._resampled(_census(live=[HOST]), lambda census: False, None)  # nothing raced: no re-sample
    assert calls == []
    pg._resampled(_raced(), lambda census: True, None)  # settled despite an unrelated race
    assert calls == []
    edge_only = _census(live=[HOST, (920, 1, 920, 920, 2020)], edges=[920])
    pg._resampled(edge_only, lambda census: False, None)  # an unverified edge is the same race
    assert len(calls) == 2


class _Observed:
    def __init__(self, pid, birth):
        self.pid, self._astrid_process_birth, self.returncode = pid, birth, None


def _tree_fakes(monkeypatch, samples, *, complete=lambda census: not census.unknown):
    monkeypatch.setattr(pg, "sys", SimpleNamespace(**{**vars(sys), "platform": "linux"}))
    monkeypatch.setattr(pg.time, "sleep", lambda _s: None)
    taken = []

    def snapshot():
        taken.append(samples[0] if len(samples) == 1 else samples.pop(0))
        return taken[-1]

    def members(process, known, census):
        if process.pid in census:
            known.setdefault(process.pid, census[process.pid].birth)
        return {}

    monkeypatch.setattr(pg, "_process_snapshot", snapshot)
    monkeypatch.setattr(pg, "_tree_members", members)
    monkeypatch.setattr(pg, "_tree_census_complete", lambda process, census: complete(census))
    monkeypatch.setattr(pg, "_can_refresh_reaped_root", lambda process, census: False)
    return taken


def test_leader_raced_at_first_capture_is_resampled_then_refused_only_if_unsettled(monkeypatch):
    process = _Observed(TARGET, _birth(1000))
    process._astrid_custody = SimpleNamespace(observe=lambda live: None)
    raced = _census(live=[SIBLING], unknown={TARGET: "process appeared during census"})
    taken = _tree_fakes(monkeypatch, [raced, _census(live=[HOST])])
    assert pg._observe_tree(process) == {}
    assert len(taken) == 2
    taken = _tree_fakes(monkeypatch, [raced])
    process = _Observed(TARGET, _birth(1000))
    with pytest.raises(pg.CleanupUncertainError, match="owned leader exited before ancestry capture"):
        pg._observe_tree(process)
    assert len(taken) == 1 + pg._CENSUS_RESAMPLES


def test_tree_absence_is_resampled_then_refused_only_if_unsettled(monkeypatch):
    process = _Observed(TARGET, _birth(1000))
    process._astrid_custody = SimpleNamespace(observe=lambda live: None)
    taken = _tree_fakes(monkeypatch, [_raced(), _census(live=[HOST])])
    assert pg._observe_tree(process) == {}
    assert len(taken) == 2
    process = _Observed(TARGET, _birth(1000))
    process._astrid_custody = SimpleNamespace(observe=lambda live: None)
    taken = _tree_fakes(monkeypatch, [_raced()])
    with pytest.raises(pg.CleanupUncertainError, match="owned tree absence is unproved by incomplete census"):
        pg._observe_tree(process)
    assert len(taken) == 1 + pg._CENSUS_RESAMPLES
    process = _Observed(TARGET, _birth(1000))
    process._astrid_custody = SimpleNamespace(observe=lambda live: None)
    taken = _tree_fakes(monkeypatch, [_raced()])
    with pytest.raises(pg.CleanupUncertainError, match="owned tree absence is unproved"):
        pg._observe_tree(process, deadline=time.monotonic() - 1)  # no time left: no re-sample
    assert len(taken) == 1


def test_terminal_candidate_coverage_gets_a_settled_sample_first(monkeypatch):
    process = _Observed(TARGET, _birth(1000))
    process._astrid_custody = SimpleNamespace(observe=lambda live: None,
                                              _linux_unadmitted_terminal={950: {"birth_id": _birth(2050)}})
    taken = _tree_fakes(monkeypatch, [_raced(), _census(live=[HOST])])
    seen, members = [], pg._tree_members
    monkeypatch.setattr(pg, "_tree_members", lambda p, known, census: seen.append(census) or members(p, known, census))
    pg._observe_tree(process)
    assert len(taken) == 2 and not seen[0].unknown  # the raced sample was never read


def test_fresh_terminal_census_is_resampled(monkeypatch):
    from astrid.core.execution.custody_broker import ProcessCustody

    custody = object.__new__(ProcessCustody)
    custody._handles = {}
    fresh = []

    def observe_census(self, live, *, census, fresh_census, **_kwargs):
        fresh.append(fresh_census())
        return live

    monkeypatch.setattr(ProcessCustody, "observe_census", observe_census)
    process = _Observed(TARGET, _birth(1000))
    process._astrid_custody = custody
    taken = _tree_fakes(monkeypatch, [_census(live=[HOST]), _raced(), _census(live=[HOST])])
    pg._observe_tree(process)
    assert len(taken) == 3 and not fresh[0].snapshot.unknown


def test_final_group_absence_census_is_resampled(monkeypatch):
    process = _Observed(TARGET, _birth(1000))
    process._astrid_process_group_id = TARGET
    taken = _tree_fakes(monkeypatch, [_raced(), _census(live=[(40, 1, 40, 40, 10)])])
    monkeypatch.setattr(pg, "observe_tree", lambda process, **_kwargs: {})
    monkeypatch.setattr(pg, "_validate_linux_final_snapshot", lambda process, census: None)
    pg._verify_tree_absent(process)
    assert len(taken) == 2
    taken = _tree_fakes(monkeypatch, [_raced()])
    with pytest.raises(pg.CleanupUncertainError, match="owned group absence census unavailable"):
        pg._verify_tree_absent(process)
    assert len(taken) == 1 + pg._CENSUS_RESAMPLES


def _leaderless(monkeypatch, members, *, leader_now=None, extra=None):
    from astrid.core.execution import platform_helpers

    census = _census(live=[SIBLING, *members])
    for key, value in (extra or {}).items():
        setattr(census, key, value) if not isinstance(value, dict) else getattr(census, key).update(value)
    monkeypatch.setattr(platform_helpers, "sys", SimpleNamespace(**{**vars(sys), "platform": "linux"}))
    monkeypatch.setattr(platform_helpers.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(pg, "_process_snapshot", lambda: census)

    def identity(pid):
        if pid == TARGET:
            return leader_now
        row = census.get(pid)
        return row and {"pid": pid, "birth_id": row.birth, "process_group": row.pgid,
                        "session_id": row.session, "uid": row.uid}

    monkeypatch.setattr(pg, "scoped_linux_identity", identity)
    sent = []
    monkeypatch.setattr(platform_helpers.platform, "signal_process", lambda ident, sig: sent.append(ident["pid"]))
    return platform_helpers, census, sent


REAPED = ("the journalled leader is reaped: no unreaped incarnation holds the group's pid, "
          "which may name another session")
UNPROVEN_MEMBER = "a member is not proved to be the journalled leader's"
WRAPPED = "the pid counter wrapped since the leader"
WRAPPED_LIVE_ROW = f"{WRAPPED} (or a lower pid has an unreadable start)"


@pytest.mark.parametrize("continuity", ["reaped", "unreaped-zombie"])
def test_group_without_a_live_leader_is_walked_only_while_its_zombie_holds_the_pid(linux, monkeypatch, continuity):
    """The journalled leader's own unreaped zombie must still hold the group's pid.

    A session that took a reaped leader's pid over after an unwitnessed pid wrap looks
    exactly like the leader's own orphans: same session, same group, same user, started
    after the leader. Row evidence cannot tell them apart, so it never admits. The kernel
    keeps the number allocated only while a task of the leader's own incarnation holds it,
    and a launcher's pidfd keeps the kernel's pid record, not the number.
    """
    member = (930, 1, TARGET, TARGET, 1001)  # the leader's session and group, reparented to init
    extra = {"exited": {TARGET: _birth(1000)}} if continuity == "unreaped-zombie" else None
    helpers, census, sent = _leaderless(monkeypatch, [member], extra=extra)
    assert helpers._linux_leaderless_walk_refusal(
        census, TARGET, _birth(1000), {930: census[930]}) == ("" if extra else REAPED)
    if extra:
        helpers._signal_linux_observed_group(TARGET, signal.SIGKILL, _birth(1000))
        assert sent == [930]
    else:
        with pytest.raises(OSError) as raised:
            helpers._signal_linux_observed_group(TARGET, signal.SIGKILL, _birth(1000))
        assert str(raised.value) == f"process group leader is absent or changed: {REAPED}; nothing was signalled"
        assert sent == []  # an unverified group is reported, never signalled


@pytest.mark.parametrize("breakage", [
    "other-session", "older-than-leader", "other-user", "other-pidns-member",
    "other-zombie-at-pid", "classified-row-at-pid", "census-other-boot", "pid-reappears",
    "replaced-leader-then-gone", "session-changed-before-signal",
])
def test_reaped_leader_group_walk_refuses_unproven_membership(linux, monkeypatch, breakage):
    """The leader's exact zombie holds the pid, so each refusal is the membership itself."""
    member, leader_now, refusal = (930, 1, TARGET, TARGET, 1001), None, UNPROVEN_MEMBER
    extra = {"exited": {TARGET: _birth(1000)}}  # the exact journalled leader, unreaped
    if breakage == "other-session":
        member = (930, 1, TARGET, 77, 1001)
    elif breakage == "older-than-leader":
        member = (930, 1, TARGET, TARGET, 999)
    elif breakage == "other-zombie-at-pid":
        extra = {"exited": {TARGET: _birth(1500)}}
        refusal = "another incarnation's zombie holds the group's pid"
    elif breakage == "classified-row-at-pid":
        extra = {"identity_unavailable": {TARGET: "Linux effective UID observation unavailable"}}
        refusal = "an unresolved row holds the group's pid"
    elif breakage == "census-other-boot":
        extra = {"topology_scope": {"boot_id": "another-boot", "pidns_inode": PIDNS}}
        refusal = "the census is not in the journal's boot and PID namespace"
    elif breakage == "pid-reappears":
        leader_now, refusal = {"pid": TARGET, "birth_id": _birth(5000), "process_group": TARGET, "uid": 1000}, ""
    helpers, census, sent = _leaderless(monkeypatch, [member], leader_now=leader_now, extra=extra)
    if breakage == "other-user":
        census[930] = pg._ProcessInfo(930, 1, TARGET, _birth(1001), uid=0, session=TARGET)
    elif breakage == "other-pidns-member":
        census[930] = pg._ProcessInfo(930, 1, TARGET, _birth(1001, PIDNS + 1), uid=1000, session=TARGET)
    elif breakage == "replaced-leader-then-gone":  # a live replacement in the census, gone by signal time
        census[TARGET] = pg._ProcessInfo(TARGET, 1, TARGET, _birth(5000), uid=1000, session=TARGET)
        refusal = "the census held a live row at the group's pid that is no longer observable"
    elif breakage == "session-changed-before-signal":
        signalled = pg.scoped_linux_identity
        monkeypatch.setattr(pg, "scoped_linux_identity",
                            lambda pid: signalled(pid) and {**signalled(pid), "session_id": 77})
        refusal = ""
    assert helpers._linux_leaderless_walk_refusal(census, TARGET, _birth(1000), {930: census[930]}) == refusal
    expected = {
        "classified-row-at-pid": "process group census incomplete",  # the census gate, before the walk
        "pid-reappears": "process group leader is absent or changed",
        "session-changed-before-signal": "process group member changed",
    }.get(breakage, f"process group leader is absent or changed: {refusal}; nothing was signalled")
    with pytest.raises(OSError) as raised:
        helpers._signal_linux_observed_group(TARGET, signal.SIGKILL, _birth(1000))
    assert str(raised.value) == expected
    assert sent == []


@pytest.mark.parametrize("witness", [
    ("live", 400, 1500), ("classified", 400, 1500), ("zombie", 400, 1500),
])
def test_reaped_leader_walk_refuses_on_pid_wrap_evidence(linux, monkeypatch, witness):
    kind, pid, ticks = witness
    member = (930, 1, TARGET, TARGET, 1001)
    extra = {
        "live": {"exited": {TARGET: _birth(1000)}},
        "classified": {"exited": {TARGET: _birth(1000)}, "outside_scope": {pid: "Linux PID namespace observation unavailable"}},
        "zombie": {"exited": {TARGET: _birth(1000), pid: _birth(ticks)}},
    }[kind]
    helpers, census, sent = _leaderless(monkeypatch, [member], extra=extra)
    if kind == "live":
        census[pid] = pg._ProcessInfo(pid, 1, pid, _birth(ticks), uid=1000, session=pid)
    if kind != "live":  # a live row is wrap evidence by itself, even without its topology row
        census.topology[pid] = _row(pid, 1, pid, pid, ticks, "exited" if kind == "zombie" else "live")
    # Started after the leader with a lower pid: the pid counter wrapped since the leader.
    # A live row is refused by its own start; a classified or zombie row by its topology row.
    wrapped = WRAPPED_LIVE_ROW if kind == "live" else WRAPPED
    assert helpers._linux_leaderless_walk_refusal(census, TARGET, _birth(1000), {930: census[930]}) == wrapped
    with pytest.raises(OSError) as raised:
        helpers._signal_linux_observed_group(TARGET, signal.SIGKILL, _birth(1000))
    assert str(raised.value) == f"process group leader is absent or changed: {wrapped}; nothing was signalled"
    assert sent == []


@pytest.mark.parametrize("row", [(400, 999), (400, 1000), (600, 1500)])
def test_reaped_leader_walk_ignores_rows_that_are_no_wrap_evidence(linux, monkeypatch, row):
    pid, ticks = row  # lower pid started no later than the leader, or a higher pid started after it
    member = (930, 1, TARGET, TARGET, 1001)
    helpers, census, sent = _leaderless(monkeypatch, [member, (pid, 1, pid, pid, ticks)],
                                        extra={"exited": {TARGET: _birth(1000)}})
    assert helpers._linux_leaderless_walk_refusal(census, TARGET, _birth(1000), {930: census[930]}) == ""
    helpers._signal_linux_observed_group(TARGET, signal.SIGKILL, _birth(1000))
    assert sent == [930]


def test_descendant_age_proof_needs_a_strictly_older_row(linux):
    anchor = _birth(1000)
    same_tick = _census(live=[HOST], outside=[(917, 7777, 917, 917, 1000)])  # parent outside the census
    assert not pg._census_complete_for(same_tick, anchor_birth=anchor, descendants_of=TARGET)
    older = _census(live=[HOST], outside=[(917, 7777, 917, 917, 999)])
    assert pg._census_complete_for(older, anchor_birth=anchor, descendants_of=TARGET)


def test_reaped_descendant_target_is_dated_only_by_its_own_journalled_birth(linux):
    """A reaped leader's descendants are still proved by age, but only against the leader's recorded birth."""
    anchor = _birth(1000)
    orphan_older_row = _census(live=[SIBLING], outside=[(915, 916, 915, 915, 9)])
    # The unchanged walk cannot date a target without a live row: the chain leaves the census.
    assert not pg._census_complete_for(orphan_older_row, anchor_birth=anchor, descendants_of=TARGET)
    dated = dict(anchor_birth=anchor, group=TARGET, descendants_of=TARGET)
    assert pg._census_complete_for_dated_target(orphan_older_row, target_birth=anchor, **dated)
    # A young row still needs its chain, and a birth from another namespace dates nothing.
    young = _census(live=[SIBLING], outside=[(915, 916, 915, 915, 2000)])
    assert not pg._census_complete_for_dated_target(young, target_birth=anchor, **dated)
    other_ns = _census(live=[SIBLING], outside=[(915, 916, 915, 915, 9)])
    assert not pg._census_complete_for_dated_target(other_ns, target_birth=_birth(1000, PIDNS + 1), **dated)
    # Without a journalled birth the unchanged walk answers, by the target's live row alone.
    assert pg._census_complete_for_dated_target(_census(live=[HOST], outside=[OTHER_USER]), target_birth=None, **dated)


SWEEP_CASES = ["unreaped-zombie", "reaped", "other-session", "wrap-evidence", "reallocated-leader-pid"]


def _scope_case(monkeypatch, case):
    member = (930, 1, TARGET, 77 if case == "other-session" else TARGET, 1001)
    helpers, census, sent = _leaderless(monkeypatch, [member], extra={"exited": {TARGET: _birth(1000)}})
    if case == "reaped":
        census.exited.clear()  # the leader was reaped: no incarnation holds the group's pid
    elif case == "wrap-evidence":
        census[400] = pg._ProcessInfo(400, 1, 400, _birth(1500), uid=1000, session=400)
        census.topology[400] = _row(400, 1, 400, 400, 1500)
    elif case == "reallocated-leader-pid":
        census[TARGET] = pg._ProcessInfo(TARGET, 1, TARGET, _birth(5000), uid=1000, session=TARGET)
    monkeypatch.setattr(task_scope, "signal_observed_group", helpers.signal_observed_group)

    def signalled(identity, sig):
        sent.append(identity["pid"])
        census.pop(identity["pid"], None)  # the member exits on the signal

    monkeypatch.setattr(helpers.platform, "signal_process", signalled)
    return census, sent


def test_launch_side_stop_after_the_caller_reaped_the_leader(linux, monkeypatch):
    """task_scope._killpg: a caller that reaped the leader leaves no zombie holding the pid, so nothing is signalled."""
    census, sent = _scope_case(monkeypatch, "reaped")

    class Owner:  # a retained Popen stand-in (the owner table holds weak references)
        pid, _astrid_scope_birth = TARGET, _birth(1000)

    owner = Owner()
    monkeypatch.setitem(task_scope._owners, TARGET, owner)

    def reaped(process, sig):
        raise ProcessLookupError("leader reaped")

    monkeypatch.setattr(task_scope.platform, "signal_tree", reaped)
    note = task_scope._killpg(TARGET, signal.SIGTERM)
    assert note.startswith("scope signal(15):") and REAPED in note
    assert sent == []  # the member is reported by the scope's census, never signalled


@pytest.mark.parametrize("case", SWEEP_CASES)
def test_orphan_sweep_after_a_crashed_host(linux, monkeypatch, tmp_path, case):
    """task_scope.reap_orphans: only the leader's unreaped zombie lets a member walk."""
    census, sent = _scope_case(monkeypatch, case)
    monkeypatch.setattr(task_scope, "sys", SimpleNamespace(**{**vars(sys), "platform": "linux"}))
    journal = tmp_path / "scopes.json"
    journal.write_text(json.dumps([{"pid": TARGET, "pgid": TARGET, "start": _birth(1000), "task": "t"}]))
    notes = task_scope.reap_orphans(journal)
    if case == "unreaped-zombie":
        assert sent == [930] and json.loads(journal.read_text()) == []
        assert any("killed orphan task scope" in note for note in notes)
    elif case == "reallocated-leader-pid":
        assert sent == []  # the sweep itself sees an unrelated process at the pid and skips the entry
        assert json.loads(journal.read_text()) == []
    else:
        assert sent == [] and json.loads(journal.read_text()) != []
        assert any("unchecked" in note for note in notes)


# --- a partial census never settles a task scope ---

def test_scope_census_refuses_a_partial_sample_instead_of_narrowing_the_scope(linux, monkeypatch):
    """task_scope._scope_census: a member the census could not resolve is never dropped from the scope."""
    member, hidden = (930, 1, TARGET, TARGET, 1001), (931, 1, TARGET, TARGET, 1002)
    complete = _census(live=[HOST, member, hidden])
    partial = _census(live=[HOST, member], unknown={931: "Linux process incarnation or topology changed across census"})
    monkeypatch.setattr(pg, "_process_snapshot", lambda: complete)
    assert set(task_scope._scope_census(TARGET, TARGET, _birth(1000))) == {930, 931}
    monkeypatch.setattr(pg, "_process_snapshot", lambda: partial)
    with pytest.raises(RuntimeError, match="process census incomplete"):
        task_scope._scope_census(TARGET, TARGET, _birth(1000))


def test_alive_keeps_an_earlier_seen_member_a_sample_cannot_resolve(linux, monkeypatch):
    """task_scope._alive: a known member absent from a sample counts as gone only when the sample settles it."""
    settled = _census(live=[HOST])  # the member left with no trace: gone
    monkeypatch.setattr(pg, "_process_snapshot", lambda: settled)
    assert task_scope._alive(TARGET, {930: _birth(1001)}, _birth(1000)) == {}
    zombie = _census(live=[HOST])
    zombie.exited[930] = _birth(1001)  # its unreaped zombie holds the pid
    monkeypatch.setattr(pg, "_process_snapshot", lambda: zombie)
    assert task_scope._alive(TARGET, {930: _birth(1001)}, _birth(1000)) == {}
    still = _census(live=[HOST, (930, 1, 77, 77, 1001)])  # alive, but it left the group: reported, not signalled
    monkeypatch.setattr(pg, "_process_snapshot", lambda: still)
    assert task_scope._alive(TARGET, {930: _birth(1001)}, _birth(1000)) == {930: _birth(1001)}
    for unresolved in (
        _census(live=[HOST], unknown={930: "process disappeared during census"}),
        _census(live=[HOST], outside=[(930, 1, 77, 77, 1001)]),
        _census(live=[HOST], unavailable=[(930, 1, 77, 77, 1001)]),
    ):
        monkeypatch.setattr(pg, "_process_snapshot", lambda: unresolved)
        with pytest.raises(RuntimeError, match="process census incomplete"):
            task_scope._alive(TARGET, {930: _birth(1001)}, _birth(1000))


def test_orphan_sweep_keeps_an_entry_whose_members_a_partial_census_cannot_resolve(linux, monkeypatch, tmp_path):
    """task_scope.reap_orphans: a partial census with no visible member keeps the journal entry."""
    monkeypatch.setattr(task_scope, "sys", SimpleNamespace(**{**vars(sys), "platform": "linux"}))
    journal = tmp_path / "scopes.json"
    entry = {"pid": TARGET, "pgid": TARGET, "start": _birth(1000), "task": "t"}
    journal.write_text(json.dumps([entry]))
    monkeypatch.setattr(pg, "_process_snapshot", lambda: _census(
        live=[SIBLING], unknown={930: "process disappeared during census"}))
    notes = task_scope.reap_orphans(journal)
    assert json.loads(journal.read_text()) == [entry]  # left for the next start, never assumed empty
    assert any("census incomplete" in note for note in notes)
    monkeypatch.setattr(pg, "_process_snapshot", lambda: _census(live=[SIBLING]))  # complete and empty
    assert task_scope.reap_orphans(journal) == [] and json.loads(journal.read_text()) == []


def test_stop_keeps_a_member_a_partial_pre_census_saw_and_never_settles_while_it_lives(linux, monkeypatch, tmp_path):
    """A partial pre-census keeps what it proved; a positively seen member is tracked until resolved.

    The pre-census sees the leader and member 930 in the group but cannot resolve 931.
    After TERM the leader is gone and 930 is still live with the same birth, reparented to
    init in its own session: it is reported as a survivor, the scope does not settle and
    the journal entry stays.
    """
    monkeypatch.setattr(pg.time, "sleep", lambda _s: None)
    partial = _census(live=[HOST, (930, TARGET, TARGET, TARGET, 1001)],
                      unknown={931: "Linux process incarnation or topology changed across census"})
    after = _census(live=[SIBLING, (930, 1, 930, 930, 1001)])  # same birth, own session, parent is init
    samples = [partial] * (1 + pg._CENSUS_RESAMPLES) + [after]
    monkeypatch.setattr(pg, "_process_snapshot", lambda: samples.pop(0) if samples else after)

    class Leader:
        pid, _astrid_scope_birth = TARGET, _birth(1000)

        def poll(self):
            return 0

        def wait(self, timeout=None):
            return 0

    leader = Leader()
    monkeypatch.setitem(task_scope._owners, TARGET, leader)
    monkeypatch.setattr(task_scope.platform, "signal_tree", lambda process, sig: None)
    monkeypatch.setattr(task_scope.platform, "tree_exited", lambda process: True)
    journal = tmp_path / "scopes.json"
    journal.write_text(json.dumps([{"pid": TARGET, "pgid": TARGET, "start": _birth(1000), "task": "t"}]))
    task_scope.set_orphan_journal(journal)
    try:
        report = task_scope.stop(leader, 0.0, 0.0)
    finally:
        task_scope.set_orphan_journal(None)
    assert report.status == "unresolved" and [s.pid for s in report.survivors] == [930]
    assert json.loads(journal.read_text())  # an unresolved scope stays journalled for the next start


@pytest.mark.parametrize("loss", ["external", "cached", "flag"])
def test_foreground_scope_requires_the_original_wait(loss):
    process = subprocess.Popen([PY, "-I", "-c", "import sys; sys.stdin.buffer.read()"],
                               stdin=subprocess.PIPE, start_new_session=True)
    try:
        task_scope.retain_foreground_wait(process)
        process.stdin.close()
        if loss == "external":
            assert os.waitpid(process.pid, 0) == (process.pid, 0)
        elif loss == "cached":
            assert process.wait(timeout=5) == 0
        else:
            process._runtime_retained_wait_ownership_lost = True
        with pytest.raises((ChildProcessError, RuntimeError)):
            task_scope.poll(process)
        assert not process._astrid_foreground_wait.settled
        assert process._astrid_foreground_wait.code is None
    finally:
        process.stdin.close()
        process.wait(timeout=5)
