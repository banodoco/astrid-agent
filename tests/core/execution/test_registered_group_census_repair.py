"""Only exact registered group callers may qualify the classified inbound edge."""
from __future__ import annotations

import os
import sys

import pytest

from astrid.core.execution import platform_helpers as helpers
from astrid.core.execution import process_group as groups
from astrid.sdk import host_bootstrap

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux group census")
CLOCK = {"boot_id": "root-edge", "pidns_inode": 42, "time_ns_inode": 7,
         "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
BIRTH = "proc-start-ticks:100;boot:root-edge;pidns:42"


@pytest.fixture
def registered(monkeypatch):
    observer = os.getpid()
    pid = observer + 100
    observer_birth = BIRTH.replace("ticks:100", "ticks:50")
    sample = groups._Census({
        observer: groups._ProcessInfo(observer, 1, observer, observer_birth, uid=501, session=observer),
        pid: groups._ProcessInfo(pid, 1, pid, BIRTH, uid=501, session=pid),
    })
    sample.topology_clock = dict(CLOCK)
    sample.topology_scope = {"boot_id": "root-edge", "pidns_inode": 42}
    sample.observer = {"pid": observer, "birth": observer_birth, "clock": dict(CLOCK),
                       "pgid": observer, "session": observer}
    sample.topology = {
        1: {"pid": 1, "parent_pid": 0, "process_group": 1, "session_id": 1,
            "start_ticks": "1", "kind": "live"},
        pid: {"pid": pid, "parent_pid": 1, "process_group": pid, "session_id": pid,
              "start_ticks": "100", "kind": "live"},
    }
    sample.outside_scope = {1: "Linux PID namespace observation unavailable", pid: "unverified parent edge"}
    native = {"pid": pid, "birth_id": BIRTH, "parent_pid": 1, "process_group": pid,
              "session_id": pid, "uid": 501}
    monkeypatch.setattr(groups, "_process_snapshot", lambda: sample)
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: sample)
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: dict(CLOCK))
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda p: dict(native) if p == pid else None)
    monkeypatch.setattr(host_bootstrap, "_host_pid_alive", lambda _: True)
    return sample, pid, native


@pytest.mark.parametrize("caller", ["members", "signal"])
def test_registered_group_preserves_exact_root_obligations(registered, monkeypatch, caller):
    sample, pid, native = registered
    clocks = {(pid, BIRTH): dict(CLOCK)}
    signals = []
    monkeypatch.setattr(helpers.platform, "signal_process", lambda *args: signals.append(args))
    assert not groups._registered_census_complete(sample, pid, BIRTH, clocks=clocks, groups={pid}, sessions={pid})
    if caller == "members":
        assert host_bootstrap._group_survivors(pid, leader_birth=BIRTH, leader_clocks=clocks) == [pid]
    else:
        helpers._signal_linux_observed_group(pid, helpers.platform.TERM, BIRTH, clocks=clocks)
        assert len(signals) == 1 and signals[0][0]["birth_id"] == BIRTH
    assert sample[pid].birth == BIRTH
    assert sample.outside_scope[pid] == "unverified parent edge"
    assert not sample.exited and not sample.vanished and not groups._census_complete(sample)


@pytest.mark.parametrize("fault", ["missing-clock", "clock", "root-unknown", "root-edge", "root-exited",
                                   "root-unavailable", "missing-root", "wrong-birth", "wrong-parent",
                                   "wrong-group", "wrong-session", "wrong-uid", "root-topology",
                                   "parent-unclassified", "parent-young", "parent-private",
                                   "other-unknown", "observer-missing", "observer-root", "native-missing",
                                   "native-reused", "native-parent", "native-recheck"])
def test_registered_group_inbound_edge_keeps_refusals(registered, monkeypatch, fault):
    sample, pid, native = registered
    clocks = {(pid, BIRTH): dict(CLOCK)}
    if fault == "missing-clock":
        clocks.clear()
    elif fault == "clock":
        sample.topology_clock["time_ns_inode"] = 8
    elif fault == "root-unknown":
        sample.unknown[pid] = "truly unclassified"
    elif fault == "root-edge":
        sample.unverified_parents = frozenset({pid})
    elif fault == "root-exited":
        sample.exited[pid] = BIRTH
    elif fault == "root-unavailable":
        sample.identity_unavailable[pid] = "Linux PID namespace observation unavailable"
    elif fault == "missing-root":
        del sample[pid]
    elif fault == "wrong-birth":
        sample[pid] = groups._ProcessInfo(pid, 1, pid, BIRTH + "0", uid=501, session=pid)
    elif fault == "wrong-parent":
        sample[pid] = groups._ProcessInfo(pid, 2, pid, BIRTH, uid=501, session=pid)
    elif fault == "wrong-group":
        sample[pid] = groups._ProcessInfo(pid, 1, 1, BIRTH, uid=501, session=pid)
    elif fault == "wrong-session":
        sample[pid] = groups._ProcessInfo(pid, 1, pid, BIRTH, uid=501, session=1)
    elif fault == "wrong-uid":
        sample[pid] = groups._ProcessInfo(pid, 1, pid, BIRTH, session=pid)
    elif fault == "root-topology":
        del sample.topology[pid]
    elif fault == "parent-unclassified":
        del sample.outside_scope[1]
    elif fault == "parent-young":
        sample.topology[1]["start_ticks"] = "101"
    elif fault == "parent-private":
        sample.topology[1]["process_group"] = pid
    elif fault == "other-unknown":
        sample.unknown[pid + 1] = "truly unclassified"
    elif fault == "observer-missing":
        sample.observer = None
    elif fault == "observer-root":
        sample.observer["pid"] = pid
    elif fault == "native-missing":
        monkeypatch.setattr(groups, "scoped_linux_identity", lambda _: None)
    elif fault == "native-reused":
        native["birth_id"] += "0"
    elif fault == "native-parent":
        native["parent_pid"] = 2
    elif fault == "native-recheck":
        reads = []
        def identity(_):
            reads.append(True)
            return dict(native) if len(reads) == 1 else {**native, "birth_id": BIRTH + "0"}
        monkeypatch.setattr(groups, "scoped_linux_identity", identity)
    assert not groups._registered_group_census_complete(sample, pid, BIRTH, clocks=clocks)
    assert sample.outside_scope[pid] == "unverified parent edge"
