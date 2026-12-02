"""A post-epoch row can exit before terminal coverage is decided."""
from __future__ import annotations

import errno
import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from astrid.core.execution import process_group as groups

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux census")
CLOCK = {"boot_id": "late-exit", "pidns_inode": 42, "time_ns_inode": 7,
         "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
BIRTH = "proc-start-ticks:100;boot:late-exit;pidns:42"


def sample():
    census = groups._Census({100: groups._ProcessInfo(100, 1, 100, BIRTH, uid=501, session=100)})
    census.topology_clock = dict(CLOCK)
    census.topology_scope = {"boot_id": "late-exit", "pidns_inode": 42}
    census.observer = {"pid": os.getpid(), "birth": BIRTH, "clock": dict(CLOCK), "pgid": 100, "session": 100}
    census.status, census.failure = "partial", "post-epoch row"
    census.unknown[200] = "process appeared during census"
    return census


@pytest.mark.parametrize("decision", ["direct", "terminal", "scoped", "observer"])
def test_appeared_row_with_same_clock_stat_enoent_is_resolved(monkeypatch, decision):
    census = sample()
    monkeypatch.setattr(groups, "process_birth_identity", lambda _: BIRTH)
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda _: None)
    census.vanished = frozenset({199})
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: dict(CLOCK))
    def absent():
        raise FileNotFoundError(errno.ENOENT, "exited after enumeration")
    monkeypatch.setattr(groups, "Path", lambda _: SimpleNamespace(stat=absent))
    assert not groups._census_complete(census)
    if decision == "direct":
        groups._resolve_vanished_linux_rows(census, appeared_only=True)
    elif decision == "scoped":
        assert groups._scoped_linux_census_complete(census, {(100, BIRTH)}, {(100, BIRTH): dict(CLOCK)})
    elif decision == "observer":
        assert groups._observer_census_complete(census)
    else:
        assert groups._tree_census_complete(SimpleNamespace(pid=100), census)
    assert census.vanished == {199, 200}
    assert not census.unknown and not census.exited
    assert groups._census_complete(census)


@pytest.mark.parametrize("fault", ["exists", "permission", "io", "topology", "live", "edge",
                                    "clock", "clock-after", "scope", "unknown", "identity",
                                    "observer-missing", "observer-foreign", "observer-replaced", "native-visible",
                                    "native-enoent"])
def test_late_exit_keeps_every_unproved_row_unresolved(monkeypatch, fault):
    census = sample()
    monkeypatch.setattr(groups, "process_birth_identity", lambda _: BIRTH)
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda _: None)
    clocks = [dict(CLOCK), dict(CLOCK)]
    if fault == "topology":
        census.topology[200] = {"pid": 200}
    elif fault == "live":
        census[200] = groups._ProcessInfo(200, 1, 200, BIRTH)
    elif fault == "edge":
        census.unverified_parents = frozenset({200})
    elif fault == "clock":
        clocks[0] = None
    elif fault == "clock-after":
        clocks[1]["time_ns_inode"] = 8
    elif fault == "scope":
        census.topology_scope = None
    elif fault == "unknown":
        census.unknown[200] = "truly unclassified"
    elif fault == "identity":
        census.unknown.clear()
        census.identity_unavailable[200] = "Linux PID namespace observation unavailable"
        census.topology[200] = {"pid": 200, "start_ticks": "200", "kind": "live",
                                "parent_pid": 1, "process_group": 200, "session_id": 200}
    if fault == "observer-missing":
        census.observer = None
    elif fault == "observer-foreign":
        census.observer["pid"] += 1
    elif fault == "observer-replaced":
        monkeypatch.setattr(groups, "process_birth_identity", lambda _: BIRTH + "0")
    elif fault == "native-visible":
        monkeypatch.setattr(groups, "scoped_linux_identity", lambda _: {"birth_id": BIRTH})
    elif fault == "native-enoent":
        def native_error(_):
            raise FileNotFoundError(errno.ENOENT, "identity reader failed before stat")
        monkeypatch.setattr(groups, "scoped_linux_identity", native_error)
    reads = iter(clocks)
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: next(reads))
    def stat():
        if fault == "exists":
            return object()
        if fault in {"permission", "io"}:
            raise OSError(errno.EACCES if fault == "permission" else errno.EIO, "unreadable")
        raise FileNotFoundError(errno.ENOENT, "exited")
    monkeypatch.setattr(groups, "Path", lambda _: SimpleNamespace(stat=stat))
    assert not groups._tree_census_complete(SimpleNamespace(pid=100), census)
    assert not census.vanished and not groups._census_complete(census)
    assert 200 in (census.identity_unavailable if fault == "identity" else census.unknown)


def test_real_appeared_row_is_retained_until_its_native_stat_disappears():
    child = subprocess.Popen([sys.executable, "-c", "import sys;sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        census = groups._process_snapshot()
        census.pop(child.pid)
        census.topology.pop(child.pid, None)
        census.unknown[child.pid] = "process appeared during census"
        census.status, census.failure = "partial", "end-of-sweep appearance"
        process = SimpleNamespace(pid=child.pid)
        assert not groups._tree_census_complete(process, census)
        assert child.pid in census.unknown
        child.stdin.close()
        assert child.wait(timeout=5) == 0
        groups._tree_census_complete(process, census)
        assert child.pid not in census.unknown
        assert child.pid in census.vanished
        assert child.pid not in census.exited  # No birth or subtree proof is fabricated.
    finally:
        child.kill()
        child.wait()
        child.stdin.close()


@pytest.mark.parametrize("reason", ["truly unclassified", "process disappeared during census",
                                   "Linux process incarnation or topology changed across census"])
def test_resolved_appearance_keeps_other_unknown_obligations(monkeypatch, reason):
    census = sample()
    census.unknown[201] = reason
    monkeypatch.setattr(groups, "process_birth_identity", lambda _: BIRTH)
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda _: None)
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: dict(CLOCK))

    def absent():
        raise FileNotFoundError(errno.ENOENT, "exited")

    monkeypatch.setattr(groups, "Path", lambda _: SimpleNamespace(stat=absent))
    assert not groups._tree_census_complete(SimpleNamespace(pid=100), census)
    assert census.vanished == {200}
    assert census.unknown == {201: reason}
    assert not groups._census_complete(census)


@pytest.mark.parametrize("reason", ["process disappeared during census", "enumerated process disappeared",
                                   "Linux process incarnation or topology changed across census"])
def test_late_appearance_recheck_does_not_revisit_other_unknown_rows(monkeypatch, reason):
    census = sample()
    monkeypatch.setattr(groups, "process_birth_identity", lambda _: BIRTH)
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda _: None)
    census.unknown[200] = reason
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: dict(CLOCK))
    def unexpected_stat():
        pytest.fail("late appearance resolution must not revisit this row")
    monkeypatch.setattr(groups, "Path", lambda _: SimpleNamespace(stat=unexpected_stat))
    assert not groups._tree_census_complete(SimpleNamespace(pid=100), census)
    assert census.unknown == {200: reason}
    assert not census.vanished
