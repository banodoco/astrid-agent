"""RN-15: Linux census parity without spawning an observer process."""

import json
import subprocess
import sys

import pytest

from astrid.core.execution import process_group as groups
from runtime_protocol import linux_process_binding as provider

_BOOT = "12345678-1234-4234-8234-123456789abc"

def _birth(path, tick):
    return groups.platform.linux_birth_id(str(tick), boot_id=_BOOT, pidns_inode=(path / "ns/pid").stat().st_ino)

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux /proc census")


def _proc_tree(tmp_path, monkeypatch):
    boot = tmp_path / "sys/kernel/random/boot_id"
    boot.parent.mkdir(parents=True)
    boot.write_text(_BOOT + "\n")
    monkeypatch.setattr(provider, "_proc_root", lambda: tmp_path)
    return tmp_path


def _row(root, pid, *, ppid=0, pgid=100, session=100, tick=500, state="S", comm="name (with) ) (", uid=123):
    path = root / str(pid)
    path.mkdir(exist_ok=True)
    (path / "ns").mkdir(exist_ok=True)
    (path / "ns/pid").touch(exist_ok=True)
    fields = [state, str(ppid), str(pgid), str(session), *(["0"] * 15), str(tick)]
    (path / "stat").write_bytes(f"{pid} ({comm}) {' '.join(fields)}\n".encode())
    (path / "status").write_text(f"Name:\t{comm}\nUid:\t456\t{uid}\t456\t456\n")
    return path


@pytest.mark.parametrize("comm", ["space name", "nested (x) ) (", "newline\n) name", "non-ascii café"])
def test_proc_record_keeps_topology_birth_and_effective_uid_with_tricky_comm(tmp_path, monkeypatch, comm):
    root = _proc_tree(tmp_path, monkeypatch)
    row = _row(root, 100, comm=comm, pgid=81, session=71)
    birth = _birth(row, 500)
    uid = 123  # producer reads effective UID from status, never proc-directory ownership
    monkeypatch.setattr(groups.subprocess, "run", lambda *_a, **_k: pytest.fail("census spawned ps"))

    snapshot = groups._process_snapshot()
    assert snapshot == {100: groups._ProcessInfo(100, 0, 81, birth, uid=uid, session=71)}
    assert groups._census_evidence(snapshot)[100] == {
        "pid": 100, "parent_pid": 0, "pgid": 81, "birth_id": birth, "uid": uid, "session": 71,
    }


def test_proc_census_keeps_only_exact_zombie_witnesses(tmp_path, monkeypatch):
    root = _proc_tree(tmp_path, monkeypatch)
    _row(root, 100)
    zombie = _row(root, 200, ppid=100, state="Z", tick=501)
    _row(root, 300, ppid=100, state="X", tick=502)
    (root / "400").mkdir()  # vanished after enumeration: no stat, no witness

    snapshot = groups._process_snapshot()
    assert set(snapshot) == {100}
    assert snapshot.exited == {200: _birth(zombie, 501)}
    assert snapshot.status == "partial"
    assert {300, 400} <= set(snapshot.unknown)
    # A clean follow-up retains the exact same zombie evidence, never a fake exit.
    import shutil
    shutil.rmtree(root / "300")
    shutil.rmtree(root / "400")
    complete = groups._process_snapshot()
    assert complete.failure is None and complete.exited == snapshot.exited


def test_proc_census_refreshes_a_child_reparented_during_enumeration(tmp_path, monkeypatch):
    root = _proc_tree(tmp_path, monkeypatch)
    _row(root, 100)
    _row(root, 300, ppid=200)
    read = provider._read_census_record
    calls = 0

    def reparent(path, pid, boot):
        nonlocal calls
        info = read(path, pid, boot)
        if pid == 300:
            calls += 1
            if calls == 1:
                _row(root, 300, ppid=100)
        return info

    monkeypatch.setattr(provider, "_read_census_record", reparent)
    snapshot = groups._process_snapshot()
    assert 300 not in snapshot and 300 in snapshot.unknown
    assert snapshot.status == "partial"
    assert calls == 2
    fresh = groups._process_snapshot()
    assert fresh[300].ppid == 100
    assert fresh[300].birth == _birth(root / "300", 500)


def test_proc_census_never_splices_reused_child_birth_and_parent(tmp_path, monkeypatch):
    root = _proc_tree(tmp_path, monkeypatch)
    _row(root, 100)
    _row(root, 300, ppid=200)
    read = provider._read_census_record

    def reuse(path, pid, boot):
        info = read(path, pid, boot)
        if pid == 300:
            _row(root, 300, ppid=100, tick=900)
        return info

    monkeypatch.setattr(provider, "_read_census_record", reuse)
    assert 300 not in groups._process_snapshot()


@pytest.mark.parametrize("failure", ["stat", "uid", "boot", "permission", "namespace"])
def test_proc_census_read_errors_are_unavailable_not_absence(tmp_path, monkeypatch, failure):
    root = _proc_tree(tmp_path, monkeypatch)
    path = _row(root, 100)
    if failure == "stat":
        (path / "stat").write_text("malformed")
    elif failure == "uid":
        (path / "status").write_text("Uid: unknown")
    elif failure == "namespace":
        (path / "ns/pid").unlink()
    elif failure == "boot":
        (root / "sys/kernel/random/boot_id").write_text("")
    else:
        def denied(*_):
            raise PermissionError(13, "process census denied")
        monkeypatch.setattr(provider, "_read_census_record", denied)
    snapshot = groups._process_snapshot()
    assert not snapshot
    assert snapshot.status in {"partial", "unavailable"}
    assert snapshot.failure
    assert not snapshot.exited


def test_live_proc_tree_matches_ps_fields_and_legacy_births_without_spawning(monkeypatch):
    child_code = (
        "import ctypes,os,time; "
        "ctypes.CDLL(None).prctl(15,b'rn15) child (',0,0,0); "
        "print(os.getpid(),flush=True); time.sleep(30)"
    )
    root_code = (
        "import ctypes,json,os,subprocess,sys; "
        "ctypes.CDLL(None).prctl(15,b'rn15 (root) )',0,0,0); "
        f"child=subprocess.Popen([sys.executable,'-c',{child_code!r}],stdout=subprocess.PIPE,text=True); "
        "pid=int(child.stdout.readline()); print(json.dumps([os.getpid(),pid]),flush=True); "
        "sys.stdin.readline(); child.terminate(); child.wait()"
    )
    root = subprocess.Popen([sys.executable, "-c", root_code], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, text=True, start_new_session=True)
    try:
        pids = json.loads(root.stdout.readline())
        selectors = ",".join(map(str, pids))
        fields = subprocess.run(["ps", "-p", selectors, "-o", "pid=,ppid=,pgid=,sid=,euid="],
                                capture_output=True, text=True, check=True)
        legacy = subprocess.run(["ps", "-p", selectors, "-o", "pid=,ppid=,pgid=,lstart="],
                                capture_output=True, text=True, check=True)
        old = groups._parse_census(legacy.stdout)
        monkeypatch.setattr(groups.subprocess, "run", lambda *_a, **_k: pytest.fail("census spawned ps"))
        snapshot = groups._process_snapshot()
        assert snapshot.failure is None
        assert snapshot.status == "complete"
        assert not (set(pids) & set(snapshot.unknown))
        rows = [tuple(map(int, row.split())) for row in fields.stdout.splitlines()]
        assert {row[0] for row in rows} == set(pids)
        for pid, ppid, pgid, session, uid in rows:
            info = snapshot[pid]
            assert (info.pid, info.ppid, info.pgid, info.session, info.uid) == (pid, ppid, pgid, session, uid)
            assert info.birth == old[pid].birth == groups.process_birth_identity(pid)
        assert snapshot[pids[1]].ppid == pids[0]
        assert snapshot[pids[0]].pgid == snapshot[pids[0]].session == pids[0]
    finally:
        root.communicate("stop\n", timeout=5)
        assert root.returncode == 0


_SCOPE_CLOCK = {"boot_id": _BOOT, "pidns_inode": 42, "time_ns_inode": 7,
                "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
_BOUND = "proc-start-ticks:100;boot:" + _BOOT + ";pidns:42"


def _scoped_snapshot():
    snapshot = groups._Census({
        1: groups._ProcessInfo(1, 0, 1, "proc-start-ticks:1;boot:" + _BOOT + ";pidns:42",
                               uid=0, session=1),
    })
    snapshot.status = "partial"
    snapshot.failure = "Linux proc census partial"
    snapshot.unknown = {20: "PID namespace observation unavailable"}
    snapshot.topology_scope = {"boot_id": _BOOT, "pidns_inode": 42}
    snapshot.topology_clock = dict(_SCOPE_CLOCK)
    snapshot.topology = {20: {"pid": 20, "parent_pid": 1, "process_group": 1,
                              "session_id": 1, "start_ticks": "99", "kind": "live"}}
    return snapshot


def _original_clock(monkeypatch, owner, birth=_BOUND):
    monkeypatch.setattr(groups.process_binding, "observation_clock",
                        lambda: dict(_SCOPE_CLOCK), raising=False)
    observed, clock = groups._capture_linux_birth(lambda _: birth, 100)
    groups._remember_linux_birth(owner, 100, observed, clock)
    return owner._linux_birth_clocks


def test_observer_scope_classification_keeps_launch_coverage_obligations():
    snapshot = _scoped_snapshot()
    groups._classify_linux_census_scope(snapshot, 100, _BOUND, _SCOPE_CLOCK)
    assert snapshot.status == "complete" and snapshot.failure is None
    assert snapshot.unknown == {}
    assert snapshot.outside_scope == {20: "PID namespace observation unavailable"}
    assert 20 not in snapshot and 20 not in snapshot.exited
    assert not groups._census_complete(snapshot)
    assert groups._scoped_linux_census_complete(
        snapshot, {(100, _BOUND)}, {(100, _BOUND): _SCOPE_CLOCK})
    older = _BOUND.replace("ticks:100", "ticks:98")
    assert not groups._scoped_linux_census_complete(
        snapshot, {(101, older)}, {(101, older): _SCOPE_CLOCK})
    assert not groups._scoped_linux_census_complete(
        snapshot, {(100, _BOUND)}, {(100, _BOUND): _SCOPE_CLOCK}, sessions={1})


def test_observer_inbound_edge_is_classified_but_never_proves_its_own_cleanup():
    snapshot = _scoped_snapshot()
    snapshot[100] = groups._ProcessInfo(100, 20, 100, _BOUND, uid=123, session=100)
    snapshot.topology[100] = {**snapshot.topology[20], "pid": 100,
                              "parent_pid": 20, "start_ticks": "100",
                              "process_group": 100, "session_id": 100}
    snapshot.unverified_parents = frozenset({100})
    groups._classify_linux_census_scope(snapshot, 100, _BOUND, _SCOPE_CLOCK)
    assert snapshot.status == "complete" and snapshot.failure is None
    assert set(snapshot.outside_scope) == {20, 100}
    assert not snapshot.unverified_parents
    assert not groups._tree_census_complete(object(), snapshot)
    assert not groups._scoped_linux_census_complete(
        snapshot, {(100, _BOUND)}, {(100, _BOUND): _SCOPE_CLOCK})
    child = _BOUND.replace("ticks:100", "ticks:101")
    assert groups._scoped_linux_census_complete(
        snapshot, {(101, child)}, {(101, child): _SCOPE_CLOCK}, groups={101}, sessions={101})


@pytest.mark.parametrize("field", ["PID namespace", "effective UID"])
@pytest.mark.parametrize("opaque", [False, True])
def test_unavailable_identity_is_classified_without_excluding_a_possible_descendant(field, opaque):
    snapshot = _scoped_snapshot()
    reason = f"Linux {field} observation unavailable"
    snapshot.unknown[20] = reason
    snapshot.topology[20]["start_ticks"] = "101"
    snapshot.topology[20]["parent_pid"] = 100
    if opaque:
        snapshot.topology.clear()
    groups._classify_linux_census_scope(snapshot, 100, _BOUND, _SCOPE_CLOCK)
    assert snapshot.status == ("partial" if opaque else "complete")
    assert snapshot.identity_unavailable == ({} if opaque else {20: reason})
    assert snapshot.outside_scope == {}
    assert not groups._census_complete(snapshot)
    assert not groups._scoped_linux_census_complete(
        snapshot, {(100, _BOUND)}, {(100, _BOUND): _SCOPE_CLOCK})
    assert 20 not in snapshot and 20 not in snapshot.exited


@pytest.mark.parametrize("fault", ["opaque", "equal", "newer", "child", "clock", "unavailable"])
def test_observer_scope_never_classifies_possible_descendants(fault):
    snapshot = _scoped_snapshot()
    clock = _SCOPE_CLOCK
    if fault == "opaque":
        snapshot.topology.clear()
    elif fault in {"equal", "newer"}:
        snapshot.topology[20]["start_ticks"] = "100" if fault == "equal" else "101"
    elif fault == "child":
        snapshot.topology[20]["parent_pid"] = 100
    elif fault == "clock":
        clock = None
    else:
        snapshot.status = "unavailable"
    groups._classify_linux_census_scope(snapshot, 100, _BOUND, clock)
    assert snapshot.status != "complete" and snapshot.failure
    assert snapshot.unknown == {20: "PID namespace observation unavailable"}
    assert snapshot.outside_scope == {}


def test_scoped_census_excludes_only_older_unrelated_rows(monkeypatch):
    from types import SimpleNamespace
    snapshot = _scoped_snapshot()
    clocks = _original_clock(monkeypatch, SimpleNamespace())
    # Also an unverified edge from a fully identified, independently older row.
    snapshot[21] = groups._ProcessInfo(21, 20, 1, _BOUND.replace("ticks:100", "ticks:98"),
                                       uid=0, session=1)
    snapshot.unverified_parents = frozenset({21})
    snapshot.topology[21] = {**snapshot.topology[20], "pid": 21, "parent_pid": 20,
                             "start_ticks": "98"}
    assert groups._scoped_linux_census_complete(
        snapshot, {(100, _BOUND)}, clocks, groups={100}, sessions={100})
    assert snapshot.status == "partial" and snapshot.unknown == {20: "PID namespace observation unavailable"}
    assert snapshot.unverified_parents == {21}
    assert not groups._census_complete(snapshot)
    assert 20 not in snapshot and 20 not in snapshot.exited


@pytest.mark.parametrize("fault", [
    "known", "owned-edge", "group", "session", "equal", "newer", "missing-row",
    "bad-row", "dying", "scope", "missing-clock", "time-ns", "tick-rate",
    "negative-clock", "positive-clock", "missing-origin", "nonzero-origin",
    "second-bound-origin", "changed-origin", "unavailable", "empty",
    "unverified-edge", "contradictory-live",
])
def test_scoped_census_keeps_unresolved_obligations(monkeypatch, fault):
    from types import SimpleNamespace
    snapshot = _scoped_snapshot()
    clocks = _original_clock(monkeypatch, SimpleNamespace())
    births = {(100, _BOUND)}
    row = snapshot.topology[20]
    if fault == "known":
        births.add((20, _BOUND.replace("ticks:100", "ticks:99")))
        clocks[(20, _BOUND.replace("ticks:100", "ticks:99"))] = dict(_SCOPE_CLOCK)
    elif fault == "owned-edge":
        row["parent_pid"] = 100
    elif fault == "group":
        row["process_group"] = 100
    elif fault == "session":
        row["session_id"] = 100
    elif fault in {"equal", "newer"}:
        row["start_ticks"] = "100" if fault == "equal" else "101"
    elif fault == "missing-row":
        snapshot.topology.clear()
    elif fault == "bad-row":
        row["pid"] = 21
    elif fault == "dying":
        row["kind"] = "dying"
    elif fault == "scope":
        snapshot.topology_scope["pidns_inode"] = 43
    elif fault == "missing-clock":
        snapshot.topology_clock = None
    elif fault == "time-ns":
        snapshot.topology_clock["time_ns_inode"] = 8
    elif fault == "tick-rate":
        snapshot.topology_clock["clock_ticks_per_second"] = 250
    elif fault in {"negative-clock", "positive-clock"}:
        offset = -40500000000 if fault == "negative-clock" else 1
        snapshot.topology_clock["boottime_offset_ns"] = offset
        clocks[(100, _BOUND)] = dict(snapshot.topology_clock)
    elif fault == "missing-origin":
        clocks.clear()
    elif fault == "nonzero-origin":
        clocks[(100, _BOUND)]["boottime_offset_ns"] = -1
    elif fault == "second-bound-origin":
        births.add((102, _BOUND.replace("ticks:100", "ticks:102")))
    elif fault == "changed-origin":
        clocks[(100, _BOUND)]["time_ns_inode"] = 8
    elif fault == "unavailable":
        snapshot.status = "unavailable"
    elif fault == "empty":
        snapshot.clear()
    elif fault == "unverified-edge":
        snapshot.unverified_parents = frozenset({21})
        snapshot[21] = groups._ProcessInfo(21, 100, 100, _BOUND.replace("ticks:100", "ticks:101"))
    elif fault == "contradictory-live":
        snapshot[20] = groups._ProcessInfo(20, 100, 1, _BOUND.replace("ticks:100", "ticks:99"),
                                           uid=0, session=1)
    assert not groups._scoped_linux_census_complete(
        snapshot, births, clocks, groups={100}, sessions={100})
    assert snapshot.status != "complete"


def test_clock_provenance_is_original_and_zero_offset_only(monkeypatch):
    from types import SimpleNamespace
    owner = SimpleNamespace()
    samples = iter((dict(_SCOPE_CLOCK), {**_SCOPE_CLOCK, "time_ns_inode": 8}))
    monkeypatch.setattr(groups.process_binding, "observation_clock", lambda: next(samples), raising=False)
    birth, clock = groups._capture_linux_birth(lambda _: _BOUND, 100)
    assert birth == _BOUND and clock is None
    groups._remember_linux_birth(owner, 100, birth, clock)
    # A later valid sample cannot retroactively make the original read eligible.
    _original_clock(monkeypatch, owner)
    assert owner._linux_birth_clocks[(100, birth)] is None
    assert not groups._scoped_linux_census_complete(
        _scoped_snapshot(), {(100, birth)}, owner._linux_birth_clocks)
    later = _BOUND.replace("ticks:100", "ticks:101")
    assert groups._linux_later_birth(birth, later, previous_clock=_SCOPE_CLOCK,
                                    current_clock=_SCOPE_CLOCK)
    assert not groups._linux_later_birth(birth, later, previous_clock=None,
                                        current_clock=_SCOPE_CLOCK)


def test_equal_negative_clock_unsigned_wrap_cannot_exclude_later_descendant():
    snapshot = _scoped_snapshot()
    wrapped = _BOUND.replace("ticks:100", "ticks:1844674407320")
    snapshot.topology[20]["start_ticks"] = "50"
    snapshot.topology_clock["boottime_offset_ns"] = -40500000000
    clock = dict(snapshot.topology_clock)
    assert 50 < 1844674407320  # The unsafe raw predicate from the S HOLD.
    assert not groups._scoped_linux_census_complete(
        snapshot, {(100, wrapped)}, {(100, wrapped): clock}, groups={100}, sessions={100})
    assert not groups._linux_later_birth(_BOUND, _BOUND.replace("ticks:100", "ticks:200"),
                                        previous_clock=clock, current_clock=clock)


def test_scoped_final_sample_cannot_erase_new_owned_child(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from astrid.core.execution import custody_broker
    owner = custody_broker.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=100, returncode=0, poll=lambda: 0,
                              _astrid_process_birth=_BOUND,
                              _astrid_process_group_id=100,
                              _astrid_tree_members={100: _BOUND}, _astrid_custody=owner)
    owner.process = process
    owner._handles[100] = (_BOUND, object())
    _original_clock(monkeypatch, owner)
    first = _scoped_snapshot()
    final = _scoped_snapshot()
    final[101] = groups._ProcessInfo(101, 100, 100, _BOUND.replace("ticks:100", "ticks:101"),
                                    uid=501, session=100)
    samples = iter((first, final))
    monkeypatch.setattr(groups, "_process_snapshot", lambda: next(samples))
    monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("topology authorized signal"))
    with pytest.raises(groups.CleanupUncertainError, match="unverified child|owned group"):
        groups.verify_tree_absent(process)
    assert process._astrid_tree_uncertain
    assert set(owner._handles) == {100}


def test_scoped_absence_positive_uses_distinct_final_sample(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from astrid.core.execution import custody_broker
    owner = custody_broker.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=100, returncode=0, poll=lambda: 0,
                              _astrid_process_birth=_BOUND,
                              _astrid_process_group_id=100,
                              _astrid_tree_members={100: _BOUND}, _astrid_custody=owner)
    owner.process = process
    owner._handles[100] = (_BOUND, object())
    _original_clock(monkeypatch, owner)
    first, final = _scoped_snapshot(), _scoped_snapshot()
    calls = []
    def sample():
        calls.append(1)
        return (first, final)[len(calls) - 1]
    monkeypatch.setattr(groups, "_process_snapshot", sample)
    monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("topology authorized signal"))
    groups.verify_tree_absent(process)
    assert calls == [1, 1]
    assert first.status == final.status == "partial"
    assert not getattr(process, "_astrid_tree_uncertain", None)


def test_unadmitted_zombie_observation_never_settles_final_tree(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from astrid.core.execution import custody_broker
    owner = custody_broker.ProcessCustody(scope_root=tmp_path)
    child = _BOUND.replace("ticks:100", "ticks:103")
    process = SimpleNamespace(pid=100, returncode=0, poll=lambda: 0,
                              _astrid_process_birth=_BOUND,
                              _astrid_process_group_id=100,
                              _astrid_tree_members={100: _BOUND, 103: child}, _astrid_custody=owner)
    owner.process = process
    owner._handles[100] = (_BOUND, object())
    owner._linux_unadmitted_terminal[103] = {
        "birth_id": child, "witness": "exact-zombie", "replacement_birth": None,
        "capability": "NONE", "subtree": "UNPROVED",
    }
    snapshot = groups._Census({1: groups._ProcessInfo(1, 0, 1,
        _BOUND.replace("ticks:100", "ticks:1"), uid=0, session=1)})
    snapshot.exited[103] = child
    monkeypatch.setattr(groups, "_process_snapshot", lambda: snapshot)
    monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("terminal witness authorized signal"))
    with pytest.raises(groups.CleanupUncertainError, match="terminal candidate"):
        groups.verify_tree_absent(process)
    assert 103 not in owner._handles
    assert process._astrid_tree_uncertain


@pytest.mark.linux_native
def test_native_scoped_cleanup_clock_is_usable():
    # This is the actual capability gate, not the producer's
    # available-or-unavailable contract test. No mocked clock can satisfy it.
    birth, clock = groups._capture_linux_birth(groups.process_birth_identity, __import__("os").getpid())
    assert clock is not None, "verified zero-offset birth clock unavailable in this venue"
    assert groups._clock_for_birth(birth, clock) == clock
    snapshot = groups._process_snapshot()
    assert snapshot.topology_clock == clock, "verified comparable sweep clock unavailable in this venue"
    assert snapshot[__import__("os").getpid()].birth == birth


def test_zombie_leader_witness_is_not_final_process_terminal_evidence(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from astrid.core.execution import custody_broker
    owner = custody_broker.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=100, returncode=None, poll=lambda: None,
                              _astrid_process_birth=_BOUND,
                              _astrid_process_group_id=100,
                              _astrid_tree_members={100: _BOUND}, _astrid_custody=owner)
    owner.process = process
    owner._handles[100] = (_BOUND, object())
    snapshot = groups._Census({1: groups._ProcessInfo(1, 0, 1,
        _BOUND.replace("ticks:100", "ticks:1"), uid=0, session=1)})
    snapshot.exited[100] = _BOUND
    monkeypatch.setattr(groups, "_process_snapshot", lambda: snapshot)
    with pytest.raises(groups.CleanupUncertainError, match="owned process terminal state is unproved"):
        groups.verify_tree_absent(process)
    assert process._astrid_tree_uncertain


def _modeled_bound_owner(tmp_path, monkeypatch, *, reaped=True):
    from types import SimpleNamespace
    from astrid.core.execution import custody_broker
    owner = custody_broker.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=100, returncode=0 if reaped else None,
                              _astrid_process_birth=_BOUND, _astrid_process_group_id=100,
                              _astrid_custody=owner)
    process.poll = lambda: process.returncode
    owner.process = process
    _original_clock(monkeypatch, owner)
    owner._handles[100] = (_BOUND, object())
    return owner, process


@pytest.mark.parametrize("anchor", ["bound", "neither", "missing-birth", "missing-handle",
                                    "mismatch", "empty-handle"])
def test_partial_scope_requires_positively_bound_root(tmp_path, monkeypatch, anchor):
    owner, process = _modeled_bound_owner(tmp_path, monkeypatch)
    process._astrid_tree_members = {100: _BOUND}
    # An otherwise excludable partial sample has another valid bound receipt.
    child = _BOUND.replace("ticks:100", "ticks:103")
    groups._remember_linux_birth(owner, 103, child, dict(_SCOPE_CLOCK))
    owner._handles[103] = (child, object())
    if anchor in {"neither", "missing-birth"}:
        del process._astrid_process_birth
    if anchor in {"neither", "missing-handle"}:
        del owner._handles[100]
    elif anchor == "mismatch":
        owner._handles[100] = (child, object())
    elif anchor == "empty-handle":
        owner._handles[100] = (_BOUND, None)
    assert groups._tree_census_complete(process, _scoped_snapshot()) is (anchor == "bound")


def _final_snapshot(partial):
    sample = _scoped_snapshot()
    if not partial:
        sample.status = "complete"
        sample.failure = None
        sample.unknown.clear()
        sample.topology.clear()
    return sample


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("exited", [False, True])
def test_retained_zombie_descendant_requires_exit_before_release(tmp_path, monkeypatch, partial, exited):
    from types import SimpleNamespace
    from astrid.core.execution import custody_broker
    owner, process = _modeled_bound_owner(tmp_path, monkeypatch)
    child = _BOUND.replace("ticks:100", "ticks:103")
    observed, clock = groups._capture_linux_birth(lambda _: child, 103)
    groups._remember_linux_birth(owner, 103, observed, clock)
    owner._handles[103] = (child, 76)
    process._astrid_tree_members = {100: _BOUND, 103: child}
    closed, watches = [], []
    proof = SimpleNamespace(exited=lambda fd: fd == 76 and exited, close=lambda: watches.append(76))
    owner._pidfd_exit_proofs[103] = proof
    real_close = custody_broker.os.close
    monkeypatch.setattr(custody_broker.os, "close",
                        lambda fd: closed.append(fd) if fd == 76 else real_close(fd))
    monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("Z authorized signal"))
    first, final = _final_snapshot(partial), _final_snapshot(partial)
    first.exited[103] = child
    calls = []
    def snapshot():
        calls.append(1)
        return (first, final)[len(calls) - 1]
    monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    if exited:
        groups.verify_tree_absent(process)
        assert owner._handles[103] == (child, custody_broker._PIDFD_RELEASED)
        assert not owner._pidfd_exit_proofs
        assert closed == watches == [76]
        assert not getattr(process, "_astrid_tree_uncertain", None)
    else:
        with pytest.raises(groups.CleanupUncertainError, match="owned process terminal state is unproved"):
            groups.verify_tree_absent(process)
        assert owner._handles[103] == (child, 76)
        assert owner._pidfd_exit_proofs[103] is proof
        assert closed == watches == []
        assert process._astrid_tree_uncertain
    assert calls == [1, 1]


def _zombie_with_ancestry(snapshot, pid, birth, *, parent=100, pgid=100, session=100):
    snapshot.exited[pid] = birth
    snapshot.topology[pid] = {"pid": pid, "parent_pid": parent, "process_group": pgid,
                              "session_id": session, "start_ticks": groups.linux_birth_scope(birth)[0],
                              "kind": "exited"}


@pytest.mark.parametrize("sample_index", [0, 1])
@pytest.mark.parametrize("fault", ["child", "retained-identity", "terminal-replacement"])
def test_final_census_canonical_zombie_evidence_is_not_erased(tmp_path, monkeypatch, sample_index, fault):
    owner, process = _modeled_bound_owner(tmp_path, monkeypatch)
    child = _BOUND.replace("ticks:100", "ticks:103")
    replacement = _BOUND.replace("ticks:100", "ticks:200")
    process._astrid_tree_members = {100: _BOUND}
    samples = [_final_snapshot(False), _final_snapshot(False)]
    bad = samples[sample_index]
    if fault == "child":
        _zombie_with_ancestry(bad, 103, child)
    elif fault == "retained-identity":
        _zombie_with_ancestry(bad, 100, replacement, parent=1)
    else:
        owner._linux_unadmitted_terminal[103] = {
            "birth_id": child, "witness": "verified-later-birth", "replacement_birth": replacement,
            "capability": "NONE", "subtree": "UNPROVED",
        }
        process._astrid_tree_members[103] = child
        _zombie_with_ancestry(bad, 103, child, parent=1, pgid=103, session=103)
    monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("Z authorized signal"))
    monkeypatch.setattr(groups.platform, "pidfd_open", lambda *_: pytest.fail("Z granted a pidfd"))
    monkeypatch.setattr(groups, "_process_snapshot", lambda: samples.pop(0))
    with pytest.raises(groups.CleanupUncertainError, match="zombie|terminal"):
        groups.verify_tree_absent(process)
    assert process._astrid_tree_uncertain
    assert set(owner._handles) == {100}
    with pytest.raises(groups.CleanupUncertainError):
        groups.verify_tree_absent(process)


@pytest.mark.parametrize("survivor", ["first-zombie", "final", "none"])
def test_first_observed_zombie_root_keeps_launch_session_selector(tmp_path, monkeypatch, survivor):
    owner, process = _modeled_bound_owner(tmp_path, monkeypatch, reaped=False)
    initial = _final_snapshot(False)
    initial.exited[100] = _BOUND
    # The launch SID is private even when no live leader has been observed.
    member = groups._ProcessInfo(103, 1, 501, _BOUND.replace("ticks:100", "ticks:103"),
                                 uid=501, session=100)
    monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("session authorized signal"))
    monkeypatch.setattr(groups.platform, "pidfd_open", lambda *_: pytest.fail("session granted a pidfd"))
    monkeypatch.setattr(groups, "_process_snapshot", lambda: initial)
    if survivor == "first-zombie":
        initial[103] = member
        with pytest.raises(groups.CleanupUncertainError, match="session members remain"):
            groups.observe_tree(process)
        assert process._astrid_tree_uncertain
    else:
        assert groups.observe_tree(process) == {}
        assert groups.launch_exit_witnessed(process, _BOUND)
        assert not getattr(process, "_astrid_owned_sessions", ())
        process.returncode = 0
        first, final = _final_snapshot(False), _final_snapshot(False)
        if survivor == "final":
            final[103] = member
        samples = iter((first, final))
        monkeypatch.setattr(groups, "_process_snapshot", lambda: next(samples))
        if survivor == "final":
            with pytest.raises(groups.CleanupUncertainError, match="session members remain"):
                groups.verify_tree_absent(process)
            assert process._astrid_tree_uncertain
        else:
            groups.verify_tree_absent(process)
            assert not getattr(process, "_astrid_tree_uncertain", None)
    assert set(owner._handles) == {100}


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("conditional", [False, True])
def test_public_group_cleanup_repeats_with_one_close(tmp_path, monkeypatch, partial, conditional):
    from types import SimpleNamespace
    from astrid.core.execution import custody_broker
    owner, process = _modeled_bound_owner(tmp_path, monkeypatch)
    process.wait = lambda **_: 0
    child = _BOUND.replace("ticks:100", "ticks:103")
    observed, clock = groups._capture_linux_birth(lambda _: child, 103)
    groups._remember_linux_birth(owner, 103, observed, clock)
    owner._handles[103] = (child, 76)
    process._astrid_tree_members = {100: _BOUND, 103: child}
    closed, watches = [], []
    proof = SimpleNamespace(exited=lambda fd: fd == 76, close=lambda: watches.append(76))
    owner._pidfd_exit_proofs[103] = proof
    real_close = custody_broker.os.close
    monkeypatch.setattr(custody_broker.os, "close",
                        lambda fd: closed.append(fd) if fd == 76 else real_close(fd))
    monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("exited target signalled"))
    calls = []
    def sample():
        calls.append(1)
        return _final_snapshot(partial)
    monkeypatch.setattr(groups, "_process_snapshot", sample)
    if conditional:
        owner.release_pidfds(only_exited=True)
    groups.terminate_group(process, grace_seconds=0)
    first_calls = len(calls)
    assert first_calls >= 2
    assert owner._handles[103] == (child, custody_broker._PIDFD_RELEASED)
    assert owner.retained_incarnation_exited(103, child) is conditional
    assert (103, child) in owner._linux_final_dispositions
    groups.terminate_group(process, grace_seconds=0)
    assert len(calls) > first_calls
    assert closed == watches == [76]
    assert owner.retained_incarnation_exited(103, child) is conditional
    assert not owner._pidfd_exit_proofs
    assert not getattr(process, "_astrid_tree_uncertain", None)

    # Repeated verification still reads the census, not merely a receipt.
    later = _final_snapshot(partial)
    later[104] = groups._ProcessInfo(104, 1, 501, _BOUND.replace("ticks:100", "ticks:104"),
                                    uid=501, session=100)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: later)
    with pytest.raises(groups.CleanupUncertainError, match="session members remain"):
        groups.verify_tree_absent(process)
    assert process._astrid_tree_uncertain
    assert closed == watches == [76]


def test_unproved_unconditional_release_is_not_final_disposition(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from astrid.core.execution import custody_broker
    owner, process = _modeled_bound_owner(tmp_path, monkeypatch)
    child = _BOUND.replace("ticks:100", "ticks:103")
    owner._handles[103] = (child, 76)
    process._astrid_tree_members = {100: _BOUND, 103: child}
    owner._pidfd_exit_proofs[103] = SimpleNamespace(exited=lambda _: False, close=lambda: None)
    real_close = custody_broker.os.close
    monkeypatch.setattr(custody_broker.os, "close", lambda fd: None if fd == 76 else real_close(fd))
    owner.release_pidfds()
    assert owner._handles[103] == (child, custody_broker._PIDFD_RELEASED)
    assert not owner.retained_incarnation_exited(103, child)
    assert (103, child) not in owner._linux_final_dispositions
    monkeypatch.setattr(groups, "_process_snapshot", lambda: _final_snapshot(False))
    with pytest.raises(groups.CleanupUncertainError, match="terminal state is unproved"):
        groups.verify_tree_absent(process)
    assert process._astrid_tree_uncertain


@pytest.mark.parametrize("kind", ["live", "zombie"])
@pytest.mark.parametrize("fault", ["unrelated", "session", "missing-clock", "changed-clock"])
def test_last_terminal_replacement_rechecks_clock_and_session(tmp_path, monkeypatch, kind, fault):
    owner, process = _modeled_bound_owner(tmp_path, monkeypatch)
    child = _BOUND.replace("ticks:100", "ticks:103")
    replacement = _BOUND.replace("ticks:100", "ticks:200")
    process._astrid_tree_members = {100: _BOUND, 103: child}
    owner._linux_unadmitted_terminal[103] = {
        "birth_id": child, "replacement_birth": replacement, "replacement_clock": dict(_SCOPE_CLOCK),
        "witness": "verified-later-birth", "capability": "NONE", "subtree": "UNPROVED",
    }
    first, final = _final_snapshot(False), _final_snapshot(False)
    session = 100 if fault == "session" else 700
    if kind == "live":
        final[103] = groups._ProcessInfo(103, 1, 700, replacement, uid=501, session=session)
    else:
        _zombie_with_ancestry(final, 103, replacement, parent=1, pgid=700, session=session)
    if fault == "missing-clock":
        final.topology_clock = None
    elif fault == "changed-clock":
        final.topology_clock["time_ns_inode"] += 1
    samples = iter((first, final))
    monkeypatch.setattr(groups, "_process_snapshot", lambda: next(samples))
    monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("replacement authorized signal"))
    if fault == "unrelated":
        groups.verify_tree_absent(process)
        assert not getattr(process, "_astrid_tree_uncertain", None)
    else:
        with pytest.raises(groups.CleanupUncertainError, match="replacement|private ancestry|zombie"):
            groups.verify_tree_absent(process)
        assert process._astrid_tree_uncertain
    assert set(owner._handles) == {100}


@pytest.mark.parametrize("fault", [
    "none", "unreaped", "other-reason", "missing-clock", "unknown-child",
    "unknown-edge", "first-private", "fresh-unknown", "fresh-private", "fresh-root",
])
def test_reaped_root_refresh_is_bounded_and_preserves_other_obligations(tmp_path, monkeypatch, fault):
    # Modeled read-only samples: native reaping and clock qualification have
    # separate native controls. No signal or new capability may be acquired.
    owner, process = _modeled_bound_owner(tmp_path, monkeypatch, reaped=fault != "unreaped")
    process._astrid_tree_members = {100: _BOUND}
    initial, fresh, final = _scoped_snapshot(), _scoped_snapshot(), _scoped_snapshot()
    initial.unknown[100] = "process disappeared during census"
    member = groups._ProcessInfo(103, 1, 501, _BOUND.replace("ticks:100", "ticks:103"),
                                 uid=501, session=100)
    if fault == "other-reason":
        initial.unknown[100] = "permission denied"
    elif fault == "missing-clock":
        initial.topology_clock = None
    elif fault == "unknown-child":
        initial.unknown[103] = "unresolved child"
    elif fault == "unknown-edge":
        initial.unverified_parents = frozenset({103})
    elif fault == "first-private":
        initial[103] = member
    elif fault == "fresh-unknown":
        fresh.unknown[103] = "unresolved child"
    elif fault == "fresh-private":
        fresh[103] = member
    elif fault == "fresh-root":
        fresh.unknown[100] = "process disappeared during census"
    calls = []
    samples = (initial, fresh, final)

    def sample():
        calls.append(1)
        return samples[len(calls) - 1]

    monkeypatch.setattr(groups, "_process_snapshot", sample)
    monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("observation authorized signal"))
    monkeypatch.setattr(groups.platform, "pidfd_open", lambda *_: pytest.fail("observation authorized admission"))
    if fault == "none":
        groups.verify_tree_absent(process)
        assert calls == [1, 1, 1]  # Failed first sample, fresh observation, final verification.
        assert not getattr(process, "_astrid_tree_uncertain", None)
        assert owner._linux_final_dispositions == {(100, _BOUND)}
    else:
        with pytest.raises(groups.CleanupUncertainError):
            groups.verify_tree_absent(process)
        assert len(calls) == (2 if fault.startswith("fresh-") else 1)
        assert process._astrid_tree_uncertain
        assert not owner._linux_final_dispositions
    assert initial.status == "partial" and 100 in initial.unknown
    assert not groups._tree_census_complete(process, initial)
    assert set(owner._handles) == {100}


def test_linux_root_only_cleanup_avoids_empty_descendant_signal_sweeps(tmp_path, monkeypatch):
    # A modeled lifecycle, not a native timing result. Preserve the fresh
    # pre-escalation census, the real signal helper and final verification.
    import time
    owner, process = _modeled_bound_owner(tmp_path, monkeypatch, reaped=False)
    process._astrid_tree_members = {100: _BOUND}
    process.wait = lambda **_: process.returncode
    calls, signals = [], []
    deadline = time.monotonic() + 5

    def sample():
        snapshot = _final_snapshot(False)
        calls.append(process.returncode)
        if process.returncode is None:
            snapshot[100] = groups._ProcessInfo(100, 1, 100, _BOUND, uid=501, session=100)
        return snapshot

    def record_signal(pid, birth, signum, **kwargs):
        assert (pid, birth, signum) == (100, _BOUND, groups.platform.TERM)
        assert calls == [None, None, None]  # Observe, fresh escalation read, signal read.
        assert kwargs["cleanup_deadline"] == deadline
        signals.append(signum)
        process.returncode = 0

    monkeypatch.setattr(groups, "_process_snapshot", sample)
    monkeypatch.setattr(owner, "signal", record_signal)
    groups.terminate_tree(process, grace_seconds=.01, cleanup_deadline=deadline)
    assert signals == [groups.platform.TERM]
    assert len(calls) >= 5 and all(result == 0 for result in calls[3:])
    assert owner._linux_final_dispositions == {(100, _BOUND)}
    assert not getattr(process, "_astrid_tree_uncertain", None)


@pytest.mark.parametrize("fault", ["already-reaped", "owner-reaps", "still-running", "permission",
                                    "missing-clock", "missing-handle", "unknown-row", "unverified-edge",
                                    "fresh-unknown", "fresh-private", "fresh-root"])
def test_owner_reaped_root_transition_allows_only_one_verified_refresh(tmp_path, monkeypatch, fault):
    owner, process = _modeled_bound_owner(tmp_path, monkeypatch, reaped=fault == "already-reaped")
    process._astrid_tree_members = {100: _BOUND}
    initial, fresh, final = _scoped_snapshot(), _scoped_snapshot(), _scoped_snapshot()
    initial.unknown[100] = "Linux process incarnation or topology changed across census"
    polls = []

    def poll():
        polls.append(True)
        if fault != "still-running":
            process.returncode = 7
        return process.returncode

    process.poll = poll
    monkeypatch.setattr(owner, "retained_incarnation_exited", lambda pid, birth: (pid, birth) == (100, _BOUND))
    monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("refresh authorized signal"))
    monkeypatch.setattr(groups.platform, "pidfd_open", lambda *_: pytest.fail("refresh authorized admission"))
    if fault == "permission":
        initial.unknown[100] = "permission denied"
    elif fault == "missing-clock":
        owner._linux_birth_clocks.clear()
    elif fault == "missing-handle":
        owner._handles.clear()
    elif fault == "unknown-row":
        initial.unknown[103] = "truly unclassified"
    elif fault == "unverified-edge":
        initial.unverified_parents = frozenset({103})
    elif fault == "fresh-unknown":
        fresh.unknown[103] = "truly unclassified"
    elif fault == "fresh-private":
        fresh[103] = groups._ProcessInfo(103, 1, 100, _BOUND.replace("ticks:100", "ticks:103"),
                                       uid=501, session=100)
    elif fault == "fresh-root":
        fresh.unknown[100] = initial.unknown[100]
    samples = [initial, fresh, final]
    reads = []

    def snapshot():
        reads.append(True)
        return samples[len(reads) - 1]

    monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    if fault in {"already-reaped", "owner-reaps"}:
        groups.verify_tree_absent(process)
        assert len(reads) == 3
        assert owner._linux_final_dispositions == {(100, _BOUND)}
        assert not getattr(process, "_astrid_tree_uncertain", None)
    else:
        with pytest.raises(groups.CleanupUncertainError):
            groups.verify_tree_absent(process)
        assert len(reads) == (2 if fault.startswith("fresh-") else 1)
        assert process._astrid_tree_uncertain
        assert not owner._linux_final_dispositions
    assert initial.status == "partial" and 100 in initial.unknown
    assert not groups._tree_census_complete(process, initial)
    if fault == "owner-reaps":
        assert process.returncode == 7 and polls


@pytest.mark.parametrize("caller,opt_in,provider,expected_calls,complete", [
    ("members", True, True, 1, True),
    ("members", True, False, 1, False),
    ("signal", True, True, 1, True),
    ("signal", False, True, 0, False),
    ("members", False, True, 0, False),
])
def test_checked_group_census_can_classify_denied_row(monkeypatch, caller, opt_in, provider,
                                                      expected_calls, complete):
    from types import SimpleNamespace

    snapshot = _scoped_snapshot()
    snapshot[100] = groups._ProcessInfo(100, 1, 100, _BOUND, uid=123, session=100)
    snapshot.topology[20]["start_ticks"] = "101"
    snapshot.unknown[20] = "Linux PID namespace observation unavailable"
    snapshot.native_snapshot = SimpleNamespace(topology=snapshot.topology, unknown=dict(snapshot.unknown))
    observed = []
    def prove(native, **fields):
        assert native is snapshot.native_snapshot
        assert fields == dict(denied_pids=(20,), custody_root_pid=100, custody_root_birth_id=_BOUND,
                              custody_process_group=100, custody_session_id=100,
                              custody_observation_clock=_SCOPE_CLOCK)
        observed.append(native)
        return provider
    monkeypatch.setattr(groups.process_binding, "prove_namespace_denied_kthreads", prove)
    assert groups._registered_group_census_complete(
        snapshot, 100, _BOUND, clocks={(100, _BOUND): _SCOPE_CLOCK}, caller=caller,
        checked_members=opt_in) is complete
    assert len(observed) == expected_calls
    assert snapshot.unknown == {20: "Linux PID namespace observation unavailable"}
    assert 20 not in snapshot


@pytest.mark.parametrize("fault", ["none", "false", "error", "in-group", "descendant",
                                   "other-unknown", "unverified-parent"])
def test_checked_signal_targets_only_registered_members(monkeypatch, fault):
    from types import SimpleNamespace
    from astrid.core.execution import platform_helpers as helpers

    proofs = []
    sent = []
    def sample(*, checked_members):
        assert checked_members is True
        rows = _scoped_snapshot()
        rows[100] = groups._ProcessInfo(100, 1, 100, _BOUND, uid=123, session=100)
        rows.topology[20]["start_ticks"] = "101"
        rows.unknown[20] = "Linux PID namespace observation unavailable"
        if fault == "in-group":
            rows.topology[20]["process_group"] = 100
        if fault == "descendant":
            rows.topology[21] = dict(rows.topology[20], pid=21, parent_pid=20, process_group=100)
        if fault == "other-unknown":
            rows.unknown[21] = "missing stat"
        if fault == "unverified-parent":
            rows.unverified_parents = {20}
        rows.native_snapshot = SimpleNamespace(topology=rows.topology, unknown=dict(rows.unknown))
        return rows

    def prove(native, *, denied_pids, custody_process_group, **fields):
        proofs.append(native)
        if fault == "error":
            raise PermissionError()
        return fault != "false" and not any(
            row["parent_pid"] in denied_pids and row["process_group"] == custody_process_group
            for row in native.topology.values())

    monkeypatch.setattr(groups, "_process_snapshot", sample)
    monkeypatch.setattr(groups.process_binding, "prove_namespace_denied_kthreads", prove)
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda pid: dict(
        pid=pid, birth_id=_BOUND, process_group=100, uid=123))
    monkeypatch.setattr(helpers.platform, "signal_process", lambda identity, sig: sent.append((identity["pid"], sig)))
    def signal():
        helpers.signal_observed_group(100, 15, leader_birth=_BOUND, checked_signal=True,
                                      leader_clocks={(100, _BOUND): _SCOPE_CLOCK})
    if fault == "none":
        signal()
        signal()
        assert len(proofs) == 2 and proofs[0] is not proofs[1]
        assert sent == [(100, 15), (100, 15)]
    else:
        with pytest.raises(OSError, match="census incomplete"):
            signal()
        assert sent == []


def test_checked_members_submits_both_adapted_denials_in_one_batch(monkeypatch):
    from types import SimpleNamespace

    snapshot = _scoped_snapshot()
    snapshot[100] = groups._ProcessInfo(100, 1, 100, _BOUND, uid=123, session=100)
    reason = "Linux PID namespace observation unavailable"
    snapshot.unknown.pop(20, None)
    snapshot.outside_scope[20] = reason
    snapshot.identity_unavailable[21] = reason
    snapshot.topology[20]["start_ticks"] = "101"
    snapshot.topology[21] = dict(snapshot.topology[20], pid=21, start_ticks="102")
    snapshot.native_snapshot = SimpleNamespace(topology=snapshot.topology, unknown={20: reason, 21: reason})
    batches = []
    def prove(native, *, denied_pids, **fields):
        batches.append(set(denied_pids))
        return True
    monkeypatch.setattr(groups.process_binding, "prove_namespace_denied_kthreads", prove)
    assert groups._registered_group_census_complete(
        snapshot, 100, _BOUND, clocks={(100, _BOUND): _SCOPE_CLOCK}, caller="members", checked_members=True)
    assert batches == [{20, 21}]


@pytest.mark.parametrize("caller,extra_edge,expected", [
    ("members", False, True), ("members", True, False), ("signal", False, False),
])
def test_post_term_member_proof_preserves_independent_edges(monkeypatch, caller, extra_edge, expected):
    from types import SimpleNamespace

    snapshot = _scoped_snapshot()
    snapshot.exited = {100: _BOUND}
    reason = "Linux PID namespace observation unavailable"
    snapshot.outside_scope = {20: reason}
    snapshot.unknown = {}
    snapshot.topology[20]["start_ticks"] = "101"
    if extra_edge:
        snapshot.unverified_parents = {99}
    native = SimpleNamespace(topology=snapshot.topology, unknown={20: reason})
    snapshot.native_snapshot = native
    root = object()

    def prove(sample, **kwargs):
        return (sample is native and kwargs.get("bound_root") is root
                and kwargs["denied_pids"] == (20,))

    monkeypatch.setattr(groups.process_binding, "prove_namespace_denied_kthreads", prove)
    assert groups._registered_group_census_complete(
        snapshot, 100, _BOUND, clocks={(100, _BOUND): _SCOPE_CLOCK}, caller=caller,
        checked_members=True, bound_root=root) is expected
