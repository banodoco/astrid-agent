from __future__ import annotations

import errno
import hashlib
import threading
import os
import sys
import subprocess
from types import SimpleNamespace

import pytest

from runtime_protocol import platform
from astrid.core.execution import custody_broker, platform_helpers, process_group, task_scope


def test_windows_owner_check_uses_handle_not_stat_uid(monkeypatch):
    from contextlib import contextmanager
    from runtime_protocol import windows_security

    monkeypatch.setattr(platform_helpers, "sys", SimpleNamespace(platform="win32"))
    seen = []
    monkeypatch.setattr(platform, "is_owner_only", lambda fd: seen.append(fd) or fd == 123)
    @contextmanager
    def retained(fd):
        yield fd, None
    def validate(fd, *, owner_only):
        assert owner_only is True
        seen.append(fd)
        if fd != 123:
            raise PermissionError("foreign SID")
    monkeypatch.setattr(windows_security, "_handle", retained)
    monkeypatch.setattr(windows_security, "_validate_handle", validate)
    metadata = SimpleNamespace(st_uid=0, st_mode=0o666)
    assert platform_helpers.owned_by_current_user(123, metadata, mode=0o600)
    assert not platform_helpers.owned_by_current_user(124, metadata)
    assert not platform_helpers.owned_by_current_user(None, metadata)
    assert platform_helpers.owned_by_current_user(123, metadata)
    assert seen == [123, 124, 123]


@pytest.mark.parametrize("mode, expected", [(0o600, True), (0o640, False), (0o666, False)])
def test_posix_owner_check_preserves_permissions(monkeypatch, mode, expected):
    monkeypatch.setattr(platform_helpers, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(platform, "is_current_user", lambda info: info.st_uid == 7)
    metadata = SimpleNamespace(st_uid=7, st_mode=mode)
    assert platform_helpers.owned_by_current_user(123, metadata, mode=0o600) is expected
    metadata.st_uid = 8
    assert not platform_helpers.owned_by_current_user(123, metadata, mode=mode)


def test_scope_spawn_delegates_to_runtime(monkeypatch):
    class Child:
        pid = 123
    process = Child()
    seen = []
    monkeypatch.setattr(task_scope, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(platform, "spawn_tree", lambda argv, **kw: seen.append((argv, kw)) or process)
    assert task_scope.spawn(["worker"], cwd="attempt") is process
    assert seen == [(["worker"], {"cwd": "attempt", "start_new_session": True})]
    assert process._astrid_task_scope


def test_windows_task_stop_closes_job_without_posix_census(monkeypatch):
    process = SimpleNamespace(pid=123, _runtime_job=object())
    seen = []
    monkeypatch.setattr(task_scope, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(platform, "stop_tree", lambda child, **kw: seen.append((child, kw)))
    monkeypatch.setattr(task_scope, "_scope_census", lambda *_: pytest.fail("POSIX census on Windows"))
    assert task_scope.stop(process, grace=0.25).status == "settled"
    assert seen == [(process, {"grace": 0.25})]


@pytest.mark.parametrize("configured_base", [False, True])
def test_windows_attempt_directory_is_private_from_creation(tmp_path, monkeypatch, configured_base):
    from astrid.core.execution import generic_host
    from astrid.sdk import storage_root
    host = object.__new__(generic_host.GenericPackHost)
    host.executor_id = "test-executor"
    host._process_lock = threading.RLock()
    monkeypatch.setattr(storage_root, "resolve_runtime_data_root", lambda **_: tmp_path)
    monkeypatch.setattr(platform, "is_owner_only", lambda *args, **kwargs: True)
    host.attempt_base = tmp_path / "attempts" if configured_base else None
    host.attempt_root = None
    monkeypatch.setattr(generic_host, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(generic_host.tempfile, "gettempdir", lambda: str(tmp_path))
    created = []
    def private(path):
        created.append(path)
        path.mkdir()
    monkeypatch.setattr(platform, "private_directory", private)
    root = host._allocate_attempt_root("task", "attempt")
    default_base = tmp_path / "attempts" / hashlib.sha256(host.executor_id.encode()).hexdigest()[:16]
    assert root.exists() and created == ([root] if configured_base else [default_base.parent, default_base, root])
    assert root.parent == (host.attempt_base or default_base)


def test_windows_task_stop_reports_job_failure(monkeypatch):
    monkeypatch.setattr(task_scope, "sys", SimpleNamespace(platform="win32"))
    def fail(*args, **kwargs):
        raise OSError("job termination failed")
    monkeypatch.setattr(platform, "stop_tree", fail)
    report = task_scope.stop(SimpleNamespace(pid=123, _runtime_job=object()))
    assert report.status == "unresolved"
    assert "job termination failed" in report.detail


@pytest.mark.parametrize("failure", ["still-live", "observation-error"])
def test_windows_orphan_recovery_preserves_unresolved_obligations(tmp_path, monkeypatch, failure):
    import json
    journal = tmp_path / "scopes.json"
    entry = {"pid": 123, "pgid": 123, "start": "windows-creation:7", "task": "attempt"}
    journal.write_text(json.dumps([entry]))
    monkeypatch.setattr(task_scope, "sys", SimpleNamespace(platform="win32"))
    ticks = iter([0.0, 4.0])
    monkeypatch.setattr(task_scope.time, "monotonic", lambda: next(ticks))
    def identity(pid):
        assert pid == 123
        if failure == "observation-error":
            raise PermissionError("identity denied")
        return {"birth_id": entry["start"]}
    monkeypatch.setattr(platform, "process_identity", identity)
    monkeypatch.setattr(platform, "signal_process", lambda *_: pytest.fail("journal granted signal authority"))
    notes = task_scope.reap_orphans(journal)
    assert len(notes) == 1
    assert ("still live" if failure == "still-live" else "unchecked") in notes[0]
    assert json.loads(journal.read_text()) == [entry]


def test_isolated_custody_wrapper_imports_runtime_without_site_initialization():
    environment = dict(os.environ)
    environment.pop("ASTRID_RUNTIME_CUSTODY_TARGET_B64", None)
    result = subprocess.run(custody_broker.custody_wrapper_argv(sys.executable),
                            env=environment, capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert "custody target argv is invalid" in result.stderr


def test_windows_owned_launch_retains_job_and_bypasses_pidfd(monkeypatch, tmp_path):
    monkeypatch.setattr(process_group, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(custody_broker, "sys", SimpleNamespace(platform="win32"))
    owner = custody_broker.ProcessCustody(scope_root=tmp_path)
    monkeypatch.setattr(process_group, "ProcessCustody", lambda: owner)
    process = SimpleNamespace(pid=123, _runtime_job=object())
    seen = []
    monkeypatch.setattr(platform, "spawn_tree", lambda argv, **kw: seen.append((argv, kw)) or process)
    monkeypatch.setattr(platform, "process_identity", lambda pid: {"birth_id": "windows-creation:7"})
    monkeypatch.setattr(owner, "start_observer", lambda: pytest.fail("POSIX observer on Windows"))
    assert process_group.popen_owned_group(["worker"], detached=True) is process
    assert process._astrid_custody is owner
    assert owner._handles[123] == ("windows-creation:7", process)
    assert seen[0][1]["detached"] is True
    signals = []
    monkeypatch.setattr(platform, "signal_tree", lambda child, sig: signals.append((child, sig)))
    owner.signal(123, "windows-creation:7", platform.TERM)
    assert signals == [(process, platform.TERM)]
    with pytest.raises(custody_broker.CustodyError, match="exact process capability"):
        owner.signal(123, "replacement", platform.KILL)


def test_windows_cleanup_accepts_exited_leader_and_drained_job(monkeypatch):
    monkeypatch.setattr(process_group, "sys", SimpleNamespace(platform="win32"))
    job = SimpleNamespace(handle=42)
    process = SimpleNamespace(pid=123, _runtime_job=job, poll=lambda: 0)
    observed = []

    def drain(child):
        assert child is process
        assert child._runtime_job.handle == 42
        child._runtime_job.handle = None
        observed.append(child)
        return True

    monkeypatch.setattr(platform, "tree_drained", drain, raising=False)

    process_group.verify_tree_absent(process)

    assert observed == [process]


def test_windows_cleanup_rejects_live_job_descendants(monkeypatch):
    monkeypatch.setattr(process_group, "sys", SimpleNamespace(platform="win32"))
    process = SimpleNamespace(pid=123, poll=lambda: 0)
    monkeypatch.setattr(platform, "tree_drained", lambda _child: False, raising=False)
    with pytest.raises(process_group.CleanupUncertainError, match="unproved"):
        process_group.verify_tree_absent(process)


def test_windows_cleanup_requires_a_job(monkeypatch):
    monkeypatch.setattr(process_group, "sys", SimpleNamespace(platform="win32"))
    process = SimpleNamespace(pid=123, poll=lambda: 0)

    def no_job(_child):
        raise ProcessLookupError("process has no Windows Job Object")

    monkeypatch.setattr(platform, "tree_drained", no_job, raising=False)
    with pytest.raises(ProcessLookupError, match="no Windows Job Object"):
        process_group.verify_tree_absent(process)


def test_windows_cleanup_checks_leader_exit_before_job(monkeypatch):
    monkeypatch.setattr(process_group, "sys", SimpleNamespace(platform="win32"))
    process = SimpleNamespace(pid=123, poll=lambda: None)
    monkeypatch.setattr(platform, "tree_drained", lambda _child: pytest.fail("queried Job before leader exit"), raising=False)

    with pytest.raises(process_group.CleanupUncertainError, match="unproved"):
        process_group.verify_tree_absent(process)


@pytest.fixture
def agent_census_walk(monkeypatch):
    """Off Linux the agent still walks its own census; Linux uses Runtime's walk."""
    monkeypatch.setattr(platform_helpers.sys, "platform", "darwin")


@pytest.mark.parametrize("birth", [None, "old"])
def test_recovered_group_refuses_missing_or_reused_birth(agent_census_walk, monkeypatch, birth):
    monkeypatch.setattr(platform, "process_group", lambda pid: 10)
    monkeypatch.setattr(process_group, "_process_snapshot", lambda: {
        100: SimpleNamespace(birth="new", pgid=100),
    })
    monkeypatch.setattr(platform, "signal_process", lambda *_: pytest.fail("foreign process signalled"))
    with pytest.raises((ValueError, ProcessLookupError)):
        platform_helpers.signal_observed_group(100, platform.KILL, leader_birth=birth)


def test_recovered_group_signals_only_runtime_bound_members(agent_census_walk, monkeypatch):
    monkeypatch.setattr(platform, "process_group", lambda pid: 10)
    census = {100: SimpleNamespace(birth="root", pgid=100),
              101: SimpleNamespace(birth="child", pgid=100),
              102: SimpleNamespace(birth="escapee", pgid=102)}
    monkeypatch.setattr(process_group, "_process_snapshot", lambda: census)
    monkeypatch.setattr(platform, "process_identity", lambda pid: {"pid": pid, "birth_id": str(pid)})
    sent = []
    monkeypatch.setattr(platform, "signal_process", lambda identity, sig: sent.append((identity, sig)))
    platform_helpers.signal_observed_group(100, platform.KILL, leader_birth="root")
    assert sent == [({"pid": 101, "birth_id": "101"}, platform.KILL),
                    ({"pid": 100, "birth_id": "100"}, platform.KILL)]


@pytest.mark.parametrize("change", ["birth", "group", "missing"])
def test_recovered_group_refuses_member_drift_before_any_signal(agent_census_walk, monkeypatch, change):
    monkeypatch.setattr(platform, "process_group", lambda pid: 10)
    original = {100: SimpleNamespace(birth="root", pgid=100),
                101: SimpleNamespace(birth="child", pgid=100)}
    changed = {100: original[100]}
    if change != "missing":
        changed[101] = SimpleNamespace(
            birth="replacement" if change == "birth" else "child",
            pgid=200 if change == "group" else 100,
        )
    observations = iter([original, original, changed])
    monkeypatch.setattr(process_group, "_process_snapshot", lambda: next(observations))
    monkeypatch.setattr(platform, "process_identity", lambda pid: {"pid": pid, "birth_id": str(pid)})
    monkeypatch.setattr(platform, "signal_process", lambda *_: pytest.fail("changed group signalled"))

    with pytest.raises(ProcessLookupError, match="member changed"):
        platform_helpers.signal_observed_group(100, platform.KILL, leader_birth="root")


# Linux journals: the Agent walk over Runtime observations (38-06), with the
# Release 14-17 ``<boot_id>:<start_ticks>`` journal kept as an upgrade vector.
# Release 14-17 always wrote the kernel boot id: a canonical lowercase UUID.
BOOT, EARLIER, PIDNS, OWNER = "7f1d03e2-fdcd-4efb-9579-050eb5f308ee", "0b7e6f60-2c1d-4f6a-9d0e-3a5b8c9d1e2f", "7", 1000


def _scoped(ticks, *, boot=BOOT, pidns=PIDNS):
    return f"proc-start-ticks:{ticks};boot:{boot};pidns:{pidns}"


@pytest.fixture
def linux_walk(monkeypatch):
    """Mocked Runtime identities and census; records every Runtime signal."""
    monkeypatch.setattr(platform_helpers.sys, "platform", "linux")
    monkeypatch.setattr(platform, "process_group", lambda pid: 10)
    world = SimpleNamespace(identities={}, census=process_group._Census(), sent=[])

    def live(pid, ticks, *, pgid=100, uid=OWNER, pidns=PIDNS):
        row = {"pid": pid, "uid": uid, "birth_id": _scoped(ticks, pidns=pidns), "process_group": pgid}
        world.identities[pid] = row
        world.census[pid] = process_group._ProcessInfo(pid, 1, pgid, row["birth_id"], uid=uid, session=pgid)

    world.live = live
    live(os.getpid(), 1, pgid=10)  # the observer: current boot, PID namespace and owner

    def identity(pid):
        row = world.identities.get(pid)
        return dict(row) if row is not None else None

    monkeypatch.setattr(platform, "process_identity", identity)
    monkeypatch.setattr(process_group, "_process_snapshot", lambda: world.census)
    monkeypatch.setattr(platform, "signal_process",
                        lambda target, sig: world.sent.append((target["pid"], target["birth_id"], sig)))
    return world


def test_linux_recovery_uses_runtime_walk_with_checked_leader(linux_walk):
    # Upgrade: a Release 14-17 journal of a live leader in this boot, PID
    # namespace and owner is adopted as that leader's scoped birth.
    linux_walk.live(100, 5)
    linux_walk.live(101, 6)
    platform_helpers.signal_observed_group(100, platform.KILL, leader_birth=f"{BOOT}:5")
    assert linux_walk.sent == [(101, _scoped(6), platform.KILL), (100, _scoped(5), platform.KILL)]


def test_linux_recovery_with_a_scoped_journal_uses_the_same_walk(linux_walk):
    linux_walk.live(100, 5)
    linux_walk.live(101, 6)
    platform_helpers.signal_observed_group(100, platform.TERM, leader_birth=_scoped(5))
    assert linux_walk.sent == [(101, _scoped(6), platform.TERM), (100, _scoped(5), platform.TERM)]


def test_linux_recovery_refuses_a_replaced_leader_before_any_signal(linux_walk):
    # Same boot, different start ticks: the PID was reused. Never adopted.
    linux_walk.live(100, 9)
    linux_walk.live(101, 10)
    with pytest.raises(OSError, match="legacy or unscoped") as refused:
        platform_helpers.signal_observed_group(100, platform.KILL, leader_birth=f"{BOOT}:5")
    assert str(refused.value) == (
        "legacy or unscoped process group journal cannot authorize signalling; the task-scope journal holds "
        "a Release 14-17 record of process group 100 that cannot be proved in this boot: reboot, or delete "
        "that journal entry only after confirming no process of that group is alive "
        "(check: `pgrep -g 100` prints nothing)")
    with pytest.raises(OSError, match="absent or changed"):
        platform_helpers.signal_observed_group(100, platform.KILL, leader_birth=_scoped(5))
    assert linux_walk.sent == []


@pytest.mark.parametrize("leader_state", ["reaped", "left-group"])
def test_linux_recovery_without_its_leader_signals_no_member(linux_walk, leader_state):
    # 38-06 replaced the members-only walk: a journal is not a retained
    # handle, so a group whose leader is absent or moved is never signalled.
    if leader_state == "left-group":
        linux_walk.live(100, 5, pgid=300)
    linux_walk.live(101, 6)
    expected = "legacy or unscoped" if leader_state == "reaped" else "absent or changed"
    with pytest.raises(OSError, match=expected):
        platform_helpers.signal_observed_group(100, platform.TERM, leader_birth=f"{BOOT}:5")
    assert linux_walk.sent == []


def test_linux_recovery_of_an_empty_group_stays_quiet(linux_walk):
    # A Release 14-17 journal from an earlier boot: its group cannot exist.
    platform_helpers.signal_observed_group(100, platform.TERM, leader_birth=f"{EARLIER}:5")
    # A scoped journal whose group has no member left.
    platform_helpers.signal_observed_group(100, platform.TERM, leader_birth=_scoped(5))
    assert linux_walk.sent == []


def test_linux_recovery_of_an_earlier_boot_journal_never_observes_or_signals(linux_walk, monkeypatch):
    # PID 100 and its group now belong to this boot's processes.
    linux_walk.live(100, 5)
    linux_walk.live(101, 6)
    monkeypatch.setattr(process_group, "_process_snapshot", lambda: pytest.fail("census for an ended boot"))
    platform_helpers.signal_observed_group(100, platform.KILL, leader_birth=f"{EARLIER}:5")
    assert linux_walk.sent == []


@pytest.mark.parametrize("change", ["uid", "pidns"])
def test_linux_recovery_refuses_a_release17_journal_outside_the_owner_scope(linux_walk, change):
    linux_walk.live(100, 5, **({"uid": OWNER + 1} if change == "uid" else {"pidns": "8"}))
    linux_walk.live(101, 6)
    with pytest.raises(OSError, match="legacy or unscoped"):
        platform_helpers.signal_observed_group(100, platform.KILL, leader_birth=f"{BOOT}:5")
    assert linux_walk.sent == []


@pytest.mark.parametrize("pid,birth,expected", [
    (100, f"{BOOT}:5", ("scoped", _scoped(5))),
    (100, _scoped(5), ("scoped", _scoped(5))),
    (100, f"{EARLIER}:5", ("ended", None)),        # a valid UUID that is not this boot
    (100, f"{BOOT}:6", ("diagnostic", None)),      # same boot, PID reused
    (101, f"{BOOT}:5", ("diagnostic", None)),      # other owner
    (102, f"{BOOT}:5", ("diagnostic", None)),      # other PID namespace
    (103, f"{BOOT}:5", ("diagnostic", None)),      # absent: its namespace is unknown
    (100, None, ("diagnostic", None)),            # missing record
    (100, "", ("diagnostic", None)),
    (100, f"{BOOT}:5:6", ("diagnostic", None)),    # contradictory or malformed record
    (100, f"{BOOT}:", ("diagnostic", None)),
    (100, ":5", ("diagnostic", None)),
    (100, f"{BOOT}:5x", ("diagnostic", None)),
    (100, f" {BOOT}:5", ("diagnostic", None)),
    (100, f"proc-start-ticks:5;boot:{BOOT}", ("diagnostic", None)),
    (100, f"{BOOT}:5;pidns:7", ("diagnostic", None)),
    # Only the kernel's canonical lowercase UUID is a Release 14-17 boot id;
    # any other token is never evidence that a boot ended.
    (100, "proc-start-ticks:123", ("diagnostic", None)),
    (100, "garbage:5", ("diagnostic", None)),
    (100, "boot:5", ("diagnostic", None)),
    (100, "windows-creation:5", ("diagnostic", None)),
    (100, f"{BOOT.upper()}:5", ("diagnostic", None)),
    (100, f"{EARLIER.upper()}:5", ("diagnostic", None)),
    (100, f"{BOOT.replace('-', '')}:5", ("diagnostic", None)),
    (100, f"{{{BOOT}}}:5", ("diagnostic", None)),
    (100, f"urn:uuid:{BOOT}:5", ("diagnostic", None)),
    (100, f"{BOOT.replace('-', '')}----:5", ("diagnostic", None)),  # UUID() parses it; not canonical
    (100, "-" * 36 + ":5", ("diagnostic", None)),                    # UUID() refuses it
    ("100", f"{BOOT}:5", ("diagnostic", None)),
    (1, f"{BOOT}:5", ("diagnostic", None)),
    (0, f"{EARLIER}:5", ("diagnostic", None)),
])
def test_release17_birth_adoption_is_bounded_and_owner_scoped(linux_walk, pid, birth, expected):
    linux_walk.live(100, 5)
    linux_walk.live(101, 5, uid=OWNER + 1)
    linux_walk.live(102, 5, pidns="8")
    assert process_group.adopt_release17_linux_birth(pid, birth) == expected


@pytest.mark.parametrize("observer", ["denied", "unscoped", "absent", "no-uid", "neither-uid"])
def test_release17_birth_adoption_needs_a_scoped_observer(linux_walk, monkeypatch, observer):
    linux_walk.live(100, 5)
    me = linux_walk.identities[os.getpid()]
    if observer == "denied":
        monkeypatch.setattr(platform, "process_identity", lambda pid: (_ for _ in ()).throw(PermissionError("denied")))
    elif observer == "unscoped":
        me["birth_id"] = f"{BOOT}:1"
    elif observer == "absent":
        del linux_walk.identities[os.getpid()]
    else:
        del me["uid"]
        if observer == "neither-uid":  # owner scope needs a positive UID match
            del linux_walk.identities[100]["uid"]
    assert process_group.adopt_release17_linux_birth(100, f"{BOOT}:5") == ("diagnostic", None)
    assert process_group.adopt_release17_linux_birth(100, f"{EARLIER}:5") == (
        ("ended", None) if observer.endswith("uid") else ("diagnostic", None))


def test_scoped_birth_needs_no_observation_to_pass_adoption(monkeypatch):
    monkeypatch.setattr(platform, "process_identity", lambda pid: pytest.fail("observed a scoped journal"))
    assert process_group.adopt_release17_linux_birth(100, _scoped(5)) == ("scoped", _scoped(5))


@pytest.mark.parametrize("journal,leader,signalled", [
    (f"{EARLIER}:5", True, False),   # dropped: that boot ended
    (f"{EARLIER}:5", False, False),  # dropped, although this boot reused the PGID
    (f"{BOOT}:5", True, True),            # adopted: the crashed host's live group is reaped
    (f"{BOOT}:4", True, False),           # same boot, PID reused: unrelated, never signalled
])
def test_linux_orphan_journal_from_release17_is_adopted_or_dropped(linux_walk, monkeypatch, tmp_path,
                                                                   journal, leader, signalled):
    import json
    path = tmp_path / "scopes.json"
    path.write_text(json.dumps([{"pid": 100, "pgid": 100, "start": journal, "task": "attempt"}]))
    if leader:
        linux_walk.live(100, 5)
    linux_walk.live(101, 6)

    def stopped(target, sig):
        linux_walk.sent.append((target["pid"], target["birth_id"], sig))
        linux_walk.census.pop(target["pid"], None)
    monkeypatch.setattr(platform, "signal_process", stopped)
    notes = task_scope.reap_orphans(path)
    assert json.loads(path.read_text()) == []
    if signalled:
        assert linux_walk.sent == [(101, _scoped(6), platform.TERM), (100, _scoped(5), platform.TERM)]
        assert notes and "killed orphan task scope 100" in notes[0]
    else:
        assert linux_walk.sent == [] and notes == []


@pytest.mark.linux_native
@pytest.mark.parametrize("continuity", ["reaped-unpinned", "unreaped-zombie", "pinned"])
def test_linux_recovery_of_a_real_group_without_a_live_leader_needs_positive_continuity(continuity):
    """A journalled leader's group is walked only while its own incarnation holds the pid."""
    import signal
    import time

    code = ("import subprocess,sys,time; "
            "[subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']) for _ in range(2)]; "
            "time.sleep(60)")
    leader = subprocess.Popen([sys.executable, "-c", code], start_new_session=True)
    pgid = leader.pid
    birth = process_group.process_birth_identity(pgid)
    anchor = platform_helpers.pin_process_pid(pgid) if continuity == "pinned" else None
    assert (anchor is not None) is (continuity == "pinned")

    def members():
        return [p for p, info in process_group._process_snapshot().items()
                if info.pgid == pgid and platform.process_identity(p) is not None]  # zombies are gone

    deadline = time.monotonic() + 10
    while len(members()) < 3 and time.monotonic() < deadline:
        time.sleep(0.02)
    leader.kill()
    if continuity != "unreaped-zombie":
        leader.wait(timeout=5)  # reaped: the pgid no longer names a live leader
    assert members()
    try:
        if continuity == "reaped-unpinned":
            with pytest.raises(OSError, match="reaped and unpinned"):
                platform_helpers.signal_observed_group(pgid, platform.KILL, leader_birth=birth)
            assert members()  # an unverified group is reported, never signalled
        else:
            platform_helpers.signal_observed_group(pgid, platform.KILL, leader_birth=birth, anchor=anchor)
            deadline = time.monotonic() + 10
            while members() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not members()
    finally:
        for pid in members():
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        if anchor is not None:
            platform_helpers.release_process_pid(anchor)
        if leader.poll() is None:
            leader.kill()
        leader.wait(timeout=5)


WINDOWS_ONLY = pytest.mark.windows_native


@WINDOWS_ONLY
def test_windows_scope_job_kills_descendants_after_leader_exit(tmp_path):
    marker = tmp_path / "child.pid"
    code = ("import subprocess,sys,pathlib; "
            "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']); "
            "pathlib.Path(sys.argv[1]).write_text(str(c.pid))")
    process = task_scope.spawn([sys.executable, "-c", code, str(marker)])
    try:
        assert process.wait(timeout=10) == 0
        child = int(marker.read_text())
        assert platform.process_identity(child) is not None
        assert task_scope.stop(process, grace=0.1).status == "settled"
        import time
        deadline = time.monotonic() + 10
        while platform.process_identity(child) is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert platform.process_identity(child) is None
    finally:
        platform.stop_tree(process, grace=0.1)


@WINDOWS_ONLY
def test_windows_lock_and_owner_permissions_are_native(tmp_path):
    path = tmp_path / "owner.lock"
    with platform.file_lock(path) as fd:
        assert platform.is_owner_only(fd)
        second = os.open(path, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                platform.lock_file(second, blocking=False)
        finally:
            os.close(second)
    with platform.file_lock(path, blocking=False):
        pass


@WINDOWS_ONLY
def test_windows_scope_dies_when_owner_process_exits(tmp_path):
    marker = tmp_path / "child.pid"
    code = ("import os,sys,pathlib; from astrid.core.execution import task_scope; "
            "c=task_scope.spawn([sys.executable,'-c','import time;time.sleep(60)']); "
            "pathlib.Path(sys.argv[1]).write_text(str(c.pid)); os._exit(0)")
    result = subprocess.run([sys.executable, "-c", code, str(marker)], timeout=10)
    assert result.returncode == 0
    child = int(marker.read_text())
    import time
    deadline = time.monotonic() + 10
    while platform.process_identity(child) is not None and time.monotonic() < deadline:
        time.sleep(0.02)
    assert platform.process_identity(child) is None


def test_capability_children_configure_from_the_hosts_support_root(tmp_path, monkeypatch):
    from runtime_protocol import process_control

    process_control.write_setting(tmp_path, "sandbox")
    monkeypatch.setattr(platform, "_process_control", None)
    monkeypatch.setattr(platform_helpers, "_support_root", None)
    monkeypatch.setenv(platform_helpers.PROCESS_CONTROL_SUPPORT_ENV, str(tmp_path))
    platform_helpers._configure_from_environment()
    assert platform.process_control() == "sandbox"
    assert platform_helpers.process_control_support() == str(tmp_path)
