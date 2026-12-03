"""Launch-qualified completeness at each strict census consumer."""
from __future__ import annotations

import json
import sys
from types import SimpleNamespace

import pytest

from astrid.core.execution import custody_broker, platform_helpers
from astrid.core.execution import process_group as groups
from astrid.sdk import host_bootstrap

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux census scope")

CLOCK = {"boot_id": "scope-boot", "pidns_inode": 42, "time_ns_inode": 7,
         "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
BIRTH = "proc-start-ticks:100;boot:scope-boot;pidns:42"


def snapshot(*, live=False, fault="none"):
    value = groups._Census({1: groups._ProcessInfo(1, 0, 1, BIRTH.replace("ticks:100", "ticks:1"),
                                                 uid=0, session=1)})
    value.topology_scope = {"boot_id": "scope-boot", "pidns_inode": 42}
    value.topology_clock = dict(CLOCK)
    value.topology[20] = {"pid": 20, "parent_pid": 1, "process_group": 1,
                          "session_id": 1, "start_ticks": "99", "kind": "live"}
    value.outside_scope[20] = "Linux PID namespace observation unavailable"
    if live:
        value[100] = groups._ProcessInfo(100, 1, 100, BIRTH, uid=501, session=100)
    if fault == "unknown":
        value.status = "partial"
        value.unknown[30] = "process disappeared during census"
        value.failure = "Linux proc census partial"
    elif fault == "descendant":
        value.topology[20]["parent_pid"] = 100
    elif fault == "clock":
        value.topology_clock["time_ns_inode"] += 1
    elif fault == "identity":
        value.identity_unavailable = value.outside_scope
        value.outside_scope = {}
    return value


@pytest.fixture
def original_clock(monkeypatch):
    monkeypatch.setattr(groups, "_linux_observed_birth_clocks", {})
    monkeypatch.setattr(platform_helpers, "_read_linux_clock", lambda: dict(CLOCK))
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: dict(CLOCK))
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda pid: {
        "pid": pid, "birth_id": BIRTH, "parent_pid": 1, "process_group": 100,
        "session_id": 100, "uid": 501,
    })
    assert groups.process_birth_identity(100) == BIRTH


def bound_owner(tmp_path):
    owner = custody_broker.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=100, returncode=None, _astrid_process_birth=BIRTH,
                              _astrid_process_group_id=100, _astrid_tree_members={100: BIRTH},
                              _astrid_custody=owner)
    owner.process = process
    owner._handles[100] = (BIRTH, object())
    groups._remember_linux_birth(owner, 100, BIRTH, CLOCK)
    return owner, process


@pytest.mark.parametrize("caller", ["group-signal", "host-status", "host-descendants", "host-group",
                                    "cleanup-latch", "tree-observe", "tree-signal", "terminal-census"])
@pytest.mark.parametrize("fault", ["none", "identity", "unknown", "descendant", "clock"])
def test_strict_callers_qualify_classified_rows(tmp_path, monkeypatch, original_clock, caller, fault):
    sample = snapshot(live=caller in {"group-signal", "host-descendants"}, fault=fault)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: sample)
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: sample)
    monkeypatch.setattr(groups, "_observation_exit_proven", lambda *_: False)
    owner, process = bound_owner(tmp_path)
    monkeypatch.setattr(owner, "retained_incarnation_exited", lambda *_: False)
    signals = []
    monkeypatch.setattr(platform_helpers.platform, "signal_process", lambda *args: signals.append(args))
    allowed = fault in {"none", "identity"}

    def decide():
        if caller == "group-signal":
            platform_helpers._signal_linux_observed_group(100, groups.platform.TERM, BIRTH)
            return True
        if caller == "host-status":
            return host_bootstrap._registered_host_status({"pid": 100, "process_birth_id": BIRTH}) == "gone"
        if caller == "host-descendants":
            return host_bootstrap._descendant_snapshot(100) == {}
        if caller == "host-group":
            return host_bootstrap._group_survivors(100, leader_birth=BIRTH) == []
        if caller == "cleanup-latch":
            path = tmp_path / "latch.json"
            path.write_text(json.dumps({"pid": 100, "process_birth_id": BIRTH, "notes": ["pending"]}))
            return groups.read_cleanup_latch(path) is None
        if caller == "tree-observe":
            return groups._observe_tree(process) == {}
        if caller == "tree-signal":
            groups._signal_valid_tree_members(process, {100: BIRTH}, groups.platform.TERM,
                                             snapshot=sample, strict=True)
            return True
        child = BIRTH.replace("ticks:100", "ticks:101")
        owner._linux_unadmitted_terminal[101] = {"birth_id": child, "replacement_birth": None}
        groups._remember_linux_birth(owner, 101, child, CLOCK)
        owner._check_linux_terminal_census(groups._census_evidence(sample))
        return True

    if allowed or caller == "cleanup-latch":
        assert decide() is allowed
    else:
        with pytest.raises((OSError, groups.CleanupUncertainError, host_bootstrap.PackHostBootstrapError)):
            decide()
    assert len(signals) == (1 if allowed and caller == "group-signal" else 0)
    assert sample.outside_scope or sample.identity_unavailable
    assert not groups._census_complete(sample)


@pytest.mark.parametrize("reason", ["process appeared during census", "process disappeared during census",
                                    "Linux process incarnation or topology changed across census",
                                    "dying process is not a zombie witness"])
def test_churn_without_stable_topology_remains_unknown(reason):
    sample = snapshot(fault="unknown")
    sample.unknown[30] = reason
    groups._classify_linux_census_scope(sample, 100, BIRTH, CLOCK)
    assert sample.unknown == {30: reason}
    assert not groups._scoped_linux_census_complete(sample, {(100, BIRTH)}, {(100, BIRTH): CLOCK})


def test_registered_clock_is_not_invented_after_the_original_read(monkeypatch, original_clock):
    sample = snapshot()
    assert groups._registered_census_complete(sample, 100, BIRTH)
    groups._linux_observed_birth_clocks.clear()
    assert not groups._registered_census_complete(sample, 100, BIRTH)
    groups._linux_observed_birth_clocks[(100, BIRTH)] = None
    assert groups.process_birth_identity(100) == BIRTH
    assert not groups._registered_census_complete(sample, 100, BIRTH)
    assert groups._registered_census_complete(sample, 100, BIRTH, clocks={(100, BIRTH): CLOCK})


@pytest.mark.parametrize("fault", ["none", "identity", "unknown", "descendant", "clock"])
def test_declined_candidate_initial_census_uses_original_clocks(tmp_path, monkeypatch, original_clock, fault):
    owner, process = bound_owner(tmp_path)
    child = BIRTH.replace("ticks:100", "ticks:101")
    sample = snapshot(live=True, fault=fault)
    sample[101] = groups._ProcessInfo(101, 100, 100, child, uid=501, session=100)
    fresh = snapshot(live=True)
    monkeypatch.setattr(owner, "register", lambda *_a, **_k: None)
    monkeypatch.setattr(owner, "_linux_terminal_candidate", lambda *_a, **_k: {
        "pid": 101, "birth_id": child, "replacement_birth": None, "witness": "exact-zombie",
        "capability": "NONE", "subtree": "UNPROVED",
    })
    calls = []

    def refresh():
        calls.append(True)
        return groups._census_evidence(fresh)

    if fault in {"none", "identity"}:
        assert owner._observe_linux_census({100: BIRTH, 101: child}, groups._census_evidence(sample),
                                           refresh) == {100: BIRTH}
        assert calls == [True]
    else:
        sample.failure = "/private/path/to/census"
        monkeypatch.setattr(groups, "_census_message", lambda *_: pytest.fail("raw diagnostic formatter called"))
        with pytest.raises(groups.CleanupUncertainError,
                           match="^initial terminal candidate descendant coverage is unresolved$"):
            owner._observe_linux_census({100: BIRTH, 101: child}, groups._census_evidence(sample), refresh)
        assert calls == []
    assert set(owner._handles) == {100}
    assert owner._linux_unadmitted_terminal[101]["capability"] == "NONE"


def test_host_registration_persists_original_clock_for_a_restarted_reader(monkeypatch, original_clock):
    monkeypatch.setattr(host_bootstrap, "_host_birth_identity", groups.process_birth_identity)
    record = host_bootstrap._host_birth_record(100)
    assert record == {"pid": 100, "process_birth_id": BIRTH, "process_birth_clock": CLOCK}
    groups._linux_observed_birth_clocks.clear()
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: snapshot())
    assert host_bootstrap._registered_host_status(json.loads(json.dumps(record))) == "gone"
    record["process_birth_clock"] = {**CLOCK, "time_ns_inode": 8}
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="incomplete census"):
        host_bootstrap._registered_host_status(record)


def test_cleanup_latch_persists_its_birth_observation_clock(tmp_path, monkeypatch, original_clock):
    path = tmp_path / "cleanup.json"
    monkeypatch.setattr(groups.os, "getpid", lambda: 100)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: snapshot(live=True))
    groups.write_cleanup_latch(path, notes=["pending"], since="today")
    record = json.loads(path.read_text())
    assert record["process_birth_id"] == BIRTH
    assert record["process_birth_clock"] == CLOCK
    groups._linux_observed_birth_clocks.clear()
    monkeypatch.setattr(groups, "_process_snapshot", lambda: snapshot())
    assert groups.read_cleanup_latch(path) is None


def test_group_signal_uses_saved_clock_without_replacing_it(monkeypatch, original_clock):
    groups._linux_observed_birth_clocks.clear()
    monkeypatch.setattr(groups, "_process_snapshot", lambda: snapshot(live=True))
    signals = []
    monkeypatch.setattr(platform_helpers.platform, "signal_process", lambda *args: signals.append(args))
    platform_helpers._signal_linux_observed_group(100, groups.platform.TERM, BIRTH,
                                                 clocks={(100, BIRTH): CLOCK})
    assert len(signals) == 1
    with pytest.raises(OSError, match="census incomplete"):
        platform_helpers._signal_linux_observed_group(100, groups.platform.TERM, BIRTH,
            clocks={(100, BIRTH): {**CLOCK, "time_ns_inode": 8}})
    assert len(signals) == 1


def test_task_journal_carries_original_clock_to_recovery(tmp_path, monkeypatch, original_clock):
    from astrid.core.execution import task_scope
    path = tmp_path / "scopes.json"
    monkeypatch.setattr(task_scope, "_journal", path)
    monkeypatch.setattr(task_scope, "_owners", {})
    monkeypatch.setattr(task_scope, "_birth", groups.process_birth_identity)
    monkeypatch.setattr(task_scope.platform, "spawn_tree", lambda *_a, **_k: SimpleNamespace(pid=100))
    monkeypatch.setattr(task_scope, "_retain_linux_scope_wait", lambda _process: None)
    task_scope.spawn(["example"])
    entry = json.loads(path.read_text())[0]
    assert entry["start_clock"] == CLOCK
    groups._linux_observed_birth_clocks.clear()
    samples = iter([snapshot(live=True), snapshot(), snapshot()])
    monkeypatch.setattr(groups, "_process_snapshot", lambda: next(samples))
    calls = []
    monkeypatch.setattr(task_scope, "signal_observed_group", lambda *args, **kwargs: calls.append((args, kwargs)))
    assert task_scope.reap_orphans(path) == ["killed orphan task scope 100 () left by a crashed host"]
    assert calls[0][1] == {"leader_birth": BIRTH, "leader_clocks": {(100, BIRTH): CLOCK}}


def test_unavailable_original_clock_survives_other_identity_observations(monkeypatch, original_clock):
    groups._linux_observed_birth_clocks[100, BIRTH] = None
    for pid in range(1000, 5200):
        assert groups.process_birth_identity(pid) == BIRTH
    assert groups.process_birth_identity(100) == BIRTH
    assert not groups._registered_census_complete(snapshot(), 100, BIRTH)


@pytest.mark.parametrize("fault", ["none", "root-live", "missing-child-proof", "parent-birth",
                                   "unknown-latest", "fresh-private", "untracked-initial"])
def test_reconciled_private_uv_root_and_child_keep_both_epochs(tmp_path, monkeypatch, fault):
    owner, process = bound_owner(tmp_path)
    child = BIRTH.replace("ticks:100", "ticks:101")
    initial = groups._Census({100: groups._ProcessInfo(100, 1, 100, BIRTH, uid=501, session=100),
                              101: groups._ProcessInfo(101, 100, 100, child, uid=501, session=100)})
    process._astrid_tree_members[101] = child
    latest = groups._Census({1: groups._ProcessInfo(1, 0, 1, child, uid=0, session=1)})
    monkeypatch.setattr(owner, "_linux_final_exit_proven", lambda pid, birth: (
        pid == 100 and birth == BIRTH and fault != "root-live"))
    owner._linux_unadmitted_terminal = {101: {
        "pid": 101, "birth_id": child, "parent_pid": 100,
        "parent_birth": BIRTH if fault != "parent-birth" else None, "witness": "exact-zombie",
        "replacement_birth": None, "capability": "NONE", "subtree": "UNPROVED",
    }}
    if fault == "missing-child-proof":
        owner._linux_unadmitted_terminal.clear()
    if fault == "unknown-latest":
        latest.status, latest.failure = "unavailable", "failed"
    if fault == "fresh-private":
        latest[103] = groups._ProcessInfo(103, 1, 100, child, uid=501, session=100)
    if fault == "untracked-initial":
        initial[103] = groups._ProcessInfo(103, 1, 100, child, uid=501, session=100)
    if fault == "none":
        groups._validate_linux_private_live(process, initial, latest_snapshot=latest)
    else:
        with pytest.raises(groups.CleanupUncertainError):
            groups._validate_linux_private_live(process, initial, latest_snapshot=latest)


def observer_snapshot(*, fault="none", live=False):
    sample = snapshot(live=live)
    observer_birth = BIRTH.replace("ticks:100", "ticks:200")
    sample[200] = groups._ProcessInfo(200, 1, 200, observer_birth, uid=501, session=200)
    # Capture the observer's actual original birth/clock through the classifier.
    sample.status = "partial"
    sample.unknown = {20: "Linux PID namespace observation unavailable"}
    sample.outside_scope.clear()
    groups._classify_linux_census_scope(sample, 200, observer_birth, CLOCK)
    if fault in {"identity", "younger", "equal", "group", "session", "clock", "parent"}:
        sample.identity_unavailable = sample.outside_scope
        sample.outside_scope = {}
        sample.topology[20]["start_ticks"] = "199"
        if fault == "younger":
            sample.topology[20]["start_ticks"] = "201"
        elif fault == "equal":
            sample.topology[20]["start_ticks"] = "200"
        elif fault == "group":
            sample.topology[20]["process_group"] = 200
        elif fault == "session":
            sample.topology[20]["session_id"] = 200
        elif fault == "parent":
            sample.topology[20]["parent_pid"] = 200
        elif fault == "clock":
            sample.topology_clock["time_ns_inode"] += 1
    elif fault == "unknown":
        sample.status = "partial"
        sample.unknown[30] = "process disappeared during census"
    elif fault == "parent-edge":
        sample.status = "partial"
        sample.unverified_parents = frozenset({30})
    return sample


@pytest.mark.parametrize("fault", ["none", "identity", "younger", "equal", "unknown", "parent-edge",
                                  "group", "session", "clock", "parent"])
def test_observer_completeness_keeps_unknown_and_younger_identity_refusals(fault):
    sample = observer_snapshot(fault=fault)
    assert groups._observer_census_complete(sample) is (fault in {"none", "identity"})
    assert not groups._census_complete(sample)
    assert sample.outside_scope or sample.identity_unavailable


@pytest.mark.parametrize("caller", ["group-signal", "host-status", "host-group", "host-descendants", "cleanup-latch"])
@pytest.mark.parametrize("fault", ["none", "identity", "younger", "unknown"])
def test_journal_callers_without_retained_clock_use_observer_scope(
    tmp_path, monkeypatch, original_clock, caller, fault,
):
    sample = observer_snapshot(fault=fault, live=caller == "group-signal")
    groups._linux_observed_birth_clocks.clear()
    monkeypatch.setattr(groups, "_process_snapshot", lambda: sample)
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: sample)
    signals = []
    monkeypatch.setattr(platform_helpers.platform, "signal_process", lambda *args: signals.append(args))
    allowed = fault in {"none", "identity"}

    def decide():
        if caller == "group-signal":
            platform_helpers._signal_linux_observed_group(100, groups.platform.TERM, BIRTH)
            return True
        if caller == "host-status":
            return host_bootstrap._registered_host_status({"pid": 100, "process_birth_id": BIRTH}) == "gone"
        if caller == "host-group":
            return host_bootstrap._group_survivors(100, leader_birth=BIRTH) == []
        if caller == "host-descendants":
            return host_bootstrap._descendant_snapshot(100) == {}
        path = tmp_path / "latch.json"
        path.write_text(json.dumps({"pid": 100, "process_birth_id": BIRTH}))
        return groups.read_cleanup_latch(path) is None

    if allowed or caller == "cleanup-latch":
        assert decide() is allowed
    else:
        with pytest.raises((OSError, host_bootstrap.PackHostBootstrapError)):
            decide()
    assert len(signals) == (1 if allowed and caller == "group-signal" else 0)


def test_retained_launch_cannot_borrow_the_later_observer_scope(tmp_path):
    owner, process = bound_owner(tmp_path)
    sample = observer_snapshot(fault="identity")
    assert groups._observer_census_complete(sample)
    assert not groups._tree_census_complete(process, sample)
    owner._linux_birth_clocks.clear()
    assert not groups._tree_census_complete(process, sample)
@pytest.mark.parametrize("fault", ["none", "younger", "private", "unknown", "missing-original-clock",
                                    "historical-birth", "clock-changed"])
def test_host_group_query_captures_its_first_selected_birth_before_census(monkeypatch, fault):
    sample = groups._Census({100: groups._ProcessInfo(100, 50, 100, BIRTH, uid=501, session=100)})
    sample.topology_scope = {"boot_id": "scope-boot", "pidns_inode": 42}
    sample.topology_clock = dict(CLOCK)
    sample.observer = {"pid": 50, "birth": BIRTH.replace("ticks:100", "ticks:50"),
                       "clock": dict(CLOCK), "pgid": 50, "session": 50}
    sample.identity_unavailable[80] = "Linux PID namespace observation unavailable"
    sample.topology[80] = {"pid": 80, "parent_pid": 1, "process_group": 80, "session_id": 80,
                           "start_ticks": "80", "kind": "live"}
    if fault == "younger":
        sample.topology[80]["start_ticks"] = "101"
    elif fault == "private":
        sample.topology[80]["session_id"] = 100
    elif fault == "unknown":
        sample.status = "partial"
        sample.unknown[200] = "truly unclassified"
    cache = {(100, BIRTH): None} if fault == "missing-original-clock" else {}
    monkeypatch.setattr(groups, "_linux_observed_birth_clocks", cache)
    reads = []
    def identity(pid):
        assert pid == 100
        reads.append("identity")
        return {"pid": 100, "parent_pid": 50, "process_group": 100, "session_id": 100,
                "birth_id": BIRTH, "uid": 501}
    monkeypatch.setattr(groups, "scoped_linux_identity", identity)
    if fault == "clock-changed":
        clocks = iter([dict(CLOCK), {**CLOCK, "time_ns_inode": 8}])
        monkeypatch.setattr(groups, "_read_linux_clock", lambda: next(clocks))
    else:
        monkeypatch.setattr(groups, "_read_linux_clock", lambda: dict(CLOCK))
    def census():
        reads.append("census")
        return sample
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", census)
    options = {"leader_birth": BIRTH} if fault == "historical-birth" else {}
    if fault == "none":
        assert host_bootstrap._group_survivors(100, **options) == [100]
        assert reads[:2] == ["identity", "census"]
        assert cache[(100, BIRTH)] == CLOCK
    else:
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="census incomplete"):
            host_bootstrap._group_survivors(100, **options)
        if fault == "historical-birth":
            assert reads == ["census"] and not cache
        elif fault in {"missing-original-clock", "clock-changed"}:
            assert cache[(100, BIRTH)] is None
