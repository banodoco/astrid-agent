"""A known live root's resolved inbound edge never hides the root itself."""
from __future__ import annotations

import sys

import pytest

from astrid.core.execution import platform_helpers as helpers
from astrid.core.execution import process_group as groups
from astrid.sdk import host_bootstrap

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux root census")
CLOCK = {"boot_id": "root-edge", "pidns_inode": 42, "time_ns_inode": 7,
         "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
BIRTH = "proc-start-ticks:100;boot:root-edge;pidns:42"


@pytest.fixture
def census(monkeypatch):
    sample = groups._Census({100: groups._ProcessInfo(100, 1, 100, BIRTH, uid=501, session=100)})
    sample.topology_clock = dict(CLOCK)
    sample.topology_scope = {"boot_id": "root-edge", "pidns_inode": 42}
    sample.topology = {
        1: {"pid": 1, "parent_pid": 0, "process_group": 1, "session_id": 1,
            "start_ticks": "1", "kind": "live"},
        100: {"pid": 100, "parent_pid": 1, "process_group": 100, "session_id": 100,
              "start_ticks": "100", "kind": "live"},
    }
    sample.outside_scope = {1: "Linux PID namespace observation unavailable", 100: "unverified parent edge"}
    monkeypatch.setattr(groups, "_process_snapshot", lambda: sample)
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: sample)
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: dict(CLOCK))
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda pid: {
        "pid": pid, "birth_id": BIRTH, "parent_pid": 1, "process_group": 100,
        "session_id": 100, "uid": 501,
    })
    monkeypatch.setattr(host_bootstrap, "_host_pid_alive", lambda _: True)
    return sample


@pytest.mark.parametrize("caller", ["coverage", "members", "signal"])
def test_classified_root_inbound_edge_keeps_live_root_obligations(census, monkeypatch, caller):
    clocks = {(100, BIRTH): dict(CLOCK)}
    signals = []
    monkeypatch.setattr(helpers.platform, "signal_process", lambda *args: signals.append(args))
    assert not groups._census_complete(census)
    if caller == "coverage":
        assert groups._registered_census_complete(census, 100, BIRTH, clocks=clocks,
                                                  groups={100}, sessions={100})
    elif caller == "members":
        assert host_bootstrap._group_survivors(100, leader_birth=BIRTH, leader_clocks=clocks) == [100]
    else:
        helpers._signal_linux_observed_group(100, helpers.platform.TERM, BIRTH, clocks=clocks)
        assert len(signals) == 1 and signals[0][0]["birth_id"] == BIRTH
    assert census[100].birth == BIRTH and not census.exited and not census.vanished
    assert census.outside_scope[100] == "unverified parent edge"
    assert not groups._census_complete(census)


@pytest.mark.parametrize("fault", ["unknown", "unverified", "identity", "absent", "changed-birth",
                                    "changed-parent", "topology", "tick", "zombie", "exited", "uid",
                                    "unclassified-parent", "younger-parent", "private-parent",
                                    "clock", "missing-clock", "other-unknown", "younger-identity", "orphan"])
def test_registered_root_edge_resolution_preserves_refusals(census, fault):
    clocks = {(100, BIRTH): dict(CLOCK)}
    if fault in {"unknown", "unverified", "identity"}:
        if fault == "unknown":
            census.unknown[100] = "truly unclassified"
        elif fault == "unverified":
            census.unverified_parents = frozenset({100})
        else:
            census.identity_unavailable[100] = "Linux PID namespace observation unavailable"
    elif fault == "absent":
        del census[100]
    elif fault == "changed-birth":
        census[100] = groups._ProcessInfo(100, 1, 100, BIRTH.replace("ticks:100", "ticks:101"), uid=501, session=100)
        census.topology[100]["start_ticks"] = "101"
    elif fault == "changed-parent":
        census[100] = groups._ProcessInfo(100, 2, 100, BIRTH, uid=501, session=100)
    elif fault == "topology":
        census.topology.pop(100)
    elif fault == "tick":
        census.topology[100]["start_ticks"] = "101"
    elif fault == "zombie":
        census.topology[100]["kind"] = "exited"
    elif fault == "exited":
        census.exited[100] = BIRTH
    elif fault == "uid":
        census[100] = groups._ProcessInfo(100, 1, 100, BIRTH, session=100)
    elif fault == "unclassified-parent":
        census.outside_scope.pop(1)
    elif fault == "younger-parent":
        census.topology[1]["start_ticks"] = "101"
    elif fault == "private-parent":
        census.topology[1]["process_group"] = 100
    elif fault == "clock":
        census.topology_clock["time_ns_inode"] = 8
    elif fault == "missing-clock":
        clocks.clear()
    elif fault == "other-unknown":
        census.unknown[300] = "truly unclassified"
    else:
        census.topology[300] = {"pid": 300, "parent_pid": 1, "process_group": 300,
                                "session_id": 300, "start_ticks": "150", "kind": "live"}
        if fault == "younger-identity":
            census.identity_unavailable[300] = "Linux PID namespace observation unavailable"
        else:
            census.outside_scope[300] = "unverified parent edge"
            census[300] = groups._ProcessInfo(300, 1, 300, BIRTH.replace("ticks:100", "ticks:150"), uid=501, session=300)
    assert not groups._registered_census_complete(census, 100, BIRTH, clocks=clocks,
                                                 groups={100}, sessions={100})


def test_scoped_root_edge_requires_explicit_registration(census):
    assert not groups._scoped_linux_census_complete(
        census, {(100, BIRTH)}, {(100, BIRTH): dict(CLOCK)}, groups={100}, sessions={100})


def test_registered_root_edge_never_excludes_observers_own_edge(census):
    census.observer = {"pid": 100, "birth": BIRTH, "clock": dict(CLOCK),
                       "pgid": 100, "session": 100}
    assert not groups._registered_census_complete(
        census, 100, BIRTH, clocks={(100, BIRTH): dict(CLOCK)}, groups={100}, sessions={100})
