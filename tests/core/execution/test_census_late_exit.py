"""A post-epoch row can exit before terminal coverage is decided."""
from __future__ import annotations

import errno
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
    census.status, census.failure = "partial", "post-epoch row"
    census.unknown[200] = "process appeared during census"
    return census


@pytest.mark.parametrize("decision", ["initial", "terminal"])
def test_appeared_row_with_same_clock_stat_enoent_is_resolved(monkeypatch, decision):
    census = sample()
    census.vanished = frozenset({199})
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: dict(CLOCK))
    def absent():
        raise FileNotFoundError(errno.ENOENT, "exited after enumeration")
    monkeypatch.setattr(groups, "Path", lambda _: SimpleNamespace(stat=absent))
    assert not groups._census_complete(census)
    if decision == "initial":
        groups._resolve_vanished_linux_rows(census)
    else:
        assert groups._tree_census_complete(SimpleNamespace(pid=100), census)
    assert census.vanished == {199, 200}
    assert not census.unknown and not census.exited
    assert groups._census_complete(census)


@pytest.mark.parametrize("fault", ["exists", "permission", "io", "topology", "live", "edge",
                                    "clock", "clock-after", "scope", "unknown", "identity"])
def test_late_exit_keeps_every_unproved_row_unresolved(monkeypatch, fault):
    census = sample()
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
