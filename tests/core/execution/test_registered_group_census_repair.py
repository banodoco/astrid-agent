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


@pytest.mark.parametrize("caller", ["members", "signal"])
@pytest.mark.parametrize("fault,stage", [
    ("missing-clock", "original_clock_missing"),
    ("root-unknown", "registered_coverage_or_root_classification"),
    ("wrong-group", "root_topology"),
    ("other-unknown", "remaining_coverage"),
    ("native-missing", "native_root"),
])
def test_registered_group_reports_refusal_without_granting_authority(
        registered, monkeypatch, capsys, caller, fault, stage):
    import json

    sample, pid, native = registered
    clocks = {(pid, BIRTH): dict(CLOCK)}
    secret = "secret-sentinel-must-not-be-printed"
    signals = []
    monkeypatch.setattr(helpers.platform, "signal_process", lambda *args: signals.append(args))
    if fault == "missing-clock":
        clocks.clear()
    elif fault == "root-unknown":
        sample.unknown[pid] = secret
    elif fault == "wrong-group":
        sample[pid] = groups._ProcessInfo(pid, 1, 1, BIRTH, uid=501, session=pid)
    elif fault == "other-unknown":
        sample.unknown[pid + 1] = secret
    elif fault == "native-missing":
        monkeypatch.setattr(groups, "scoped_linux_identity", lambda _: None)
    if caller == "members":
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="process group census incomplete"):
            host_bootstrap._group_survivors(pid, leader_birth=BIRTH, leader_clocks=clocks)
    else:
        with pytest.raises(OSError, match="process group census incomplete"):
            helpers._signal_linux_observed_group(pid, helpers.platform.TERM, BIRTH, clocks=clocks)
    raw = capsys.readouterr().err
    record = json.loads(raw)
    assert record["diagnostic"] == "astrid.registered_group_census_refusal"
    assert record["caller"] == caller and record["stage"] == stage
    assert record["root_outside_edge"] is True
    assert record["original_clock"] is (fault != "missing-clock")
    assert record["clock_equal"] is (fault != "missing-clock")
    assert secret not in raw and BIRTH not in raw
    assert "pid" not in record and "birth" not in record
    assert not signals and sample.outside_scope[pid] == "unverified parent edge"


def test_registered_group_refusal_diagnostic_output_failure_keeps_refusal(registered, monkeypatch):
    sample, pid, native = registered
    def failed_print(*args, **kwargs):
        raise OSError("closed stderr")
    monkeypatch.setattr(groups, "print", failed_print, raising=False)
    assert not groups._registered_group_census_complete(sample, pid, BIRTH, clocks={}, caller="members")
    assert sample.outside_scope[pid] == "unverified parent edge"


def test_registered_group_success_no_diagnostic_or_extra_native_reads(registered, monkeypatch, capsys):
    sample, pid, native = registered
    reads = []
    def identity(p):
        reads.append(p)
        return dict(native) if p == pid else None
    monkeypatch.setattr(groups, "scoped_linux_identity", identity)
    assert groups._registered_group_census_complete(
        sample, pid, BIRTH, clocks={(pid, BIRTH): dict(CLOCK)}, caller="members")
    assert reads == [pid, pid]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("extra,signum,wait", [(False, helpers.platform.TERM, True),
                                               (True, helpers.platform.TERM, False),
                                               (False, helpers.platform.KILL, False)])
def test_checked_stop_wait_targets_only_a_sole_signalled_leader(registered, monkeypatch, extra, signum, wait):
    sample, pid, native = registered
    if extra:
        child = pid + 1
        child_birth = BIRTH.replace("ticks:100", "ticks:101")
        sample[child] = groups._ProcessInfo(child, pid, pid, child_birth, uid=501, session=pid)
        lookup = groups.scoped_linux_identity
        monkeypatch.setattr(groups, "scoped_linux_identity", lambda p: (
            dict(native, pid=child, parent_pid=pid, birth_id=child_birth) if p == child else lookup(p)))
    signals = []
    monkeypatch.setattr(helpers.platform, "signal_process",
                        lambda identity, sig, **kwargs: signals.append((identity["pid"], sig, kwargs)))
    helpers._signal_linux_observed_group(pid, signum, BIRTH, clocks={(pid, BIRTH): CLOCK}, leader_exit_deadline=10)
    expected = [(pid, signum, {"linux_exit_deadline": 10} if wait else {})]
    if extra:
        expected.insert(0, (child, signum, {}))
    assert signals == expected


def test_observed_reused_leader_refuses_before_unrelated_coverage(registered, monkeypatch):
    sample, pid, native = registered
    sample.unknown[pid + 1] = "unclassified"
    wrong_birth = BIRTH.replace("ticks:100", "ticks:99")
    assert wrong_birth != BIRTH
    monkeypatch.setattr(helpers.platform, "signal_process", lambda *_: pytest.fail("signalled reused PID"))
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="registered host pid was reused"):
        host_bootstrap._stop_group(pid, leader_birth=wrong_birth, leader_clocks={(pid, wrong_birth): dict(CLOCK)})
