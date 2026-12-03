from __future__ import annotations

import signal
import subprocess
import os
import platform
import sys
import select
import json
from pathlib import Path
from types import SimpleNamespace
import threading
import time

import pytest

from astrid.core.execution import process_group as groups
from astrid.core.execution import custody_broker as custody


class FakeCustody:
    def __init__(self):
        self.registered = {}
        self.signal_owner = lambda *_: None

    def observe(self, members):
        self.registered.update(members)

    def signal(self, pid, birth, signum):
        assert self.registered[pid] == birth
        self.signal_owner(pid, signum)


def test_private_member_diagnostic_uses_sample_and_preserves_refusal(monkeypatch):
    snapshot = groups._Census({7: groups._ProcessInfo(7, 1, 42, "birth", session=42)})
    snapshot.unknown[99] = "raw diagnostic detail must stay private"
    process = SimpleNamespace(
        _astrid_custody=SimpleNamespace(_handles={}),
        _astrid_tree_members={},
    )
    monkeypatch.setattr(groups, "_linux_private_selectors", lambda _: ({42}, {42}))

    class CapturingLogger:
        def warning(self, _format, payload):
            self.payload = payload

    logger = CapturingLogger()
    with monkeypatch.context() as diagnostic_patch:
        diagnostic_patch.setattr(groups.logging, "getLogger", lambda *_: logger)
        with pytest.raises(groups.CleanupUncertainError, match="^owned group or session members remain$"):
            groups._validate_linux_private_live(process, snapshot)
    fields = json.loads(logger.payload)
    assert fields["sampled_private_members"] == 1
    assert fields["sampled_unknown_rows"] == 1
    assert "raw diagnostic detail" not in logger.payload

    class BrokenLogger:
        def warning(self, *args, **kwargs):
            raise RuntimeError("diagnostic sink unavailable")

    with monkeypatch.context() as diagnostic_patch:
        diagnostic_patch.setattr(groups.logging, "getLogger", lambda *_: BrokenLogger())
        with pytest.raises(groups.CleanupUncertainError) as caught:
            groups._validate_linux_private_live(process, snapshot)
    assert str(caught.value) == "owned group or session members remain"


def _unadmitted_process(tmp_path, monkeypatch):
    process = _process()
    broker = object.__new__(custody.RoleBoundCustodyBroker)
    broker.role = "command"
    owner = object.__new__(custody.ProcessCustody)
    owner.root, owner.owner_epoch = tmp_path / "custody", "fake-owner-epoch"
    owner._lock, owner._uncertain = threading.RLock(), None
    owner._handles = {100: ("root", broker)}
    owner._unadmitted_absent, owner._census_sequence = {}, 0
    owner._launch_broker, owner.process = broker, process
    owner.actor = SimpleNamespace(verify=lambda: {"pid": 99, "uid": 501, "birth_id": "actor"})
    process._astrid_custody, process._astrid_process_group_id = owner, 100
    monkeypatch.setattr(custody.sys, "platform", "darwin")
    monkeypatch.setattr(custody, "default_process_identity", lambda _: None)
    monkeypatch.setattr(custody, "ordinary_candidate_observation", lambda _: {"outcome": "ABSENT"})
    monkeypatch.setattr(custody, "current_process_audit_token", lambda *_: pytest.fail("unadmitted token capture"))
    monkeypatch.setattr(custody, "_darwin_process_records", lambda *_: pytest.fail("fake vector queried native census"))
    return process, owner


def test_unadmitted_disappearance_reconciles_and_cleanup_waits_only_retained_root(tmp_path, monkeypatch):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    initial = _snapshot()
    fresh = {100: initial[100], 900: initial[900]}
    snapshots = iter((initial, fresh))
    monkeypatch.setattr(groups, "_process_snapshot", lambda: next(snapshots))
    assert groups.observe_tree(process) == {100: "root"}
    assert 200 in process._astrid_tree_members and 200 not in owner._handles
    assert process._astrid_cleanup_semantics["complete_descendant_history"] == "UNPROVED"
    assert owner._unadmitted_absent[200]["exit_reap"] == "UNPROVED"
    assert not hasattr(process, "_astrid_tree_uncertain")
    calls, waits = [], []
    def signal_root(pid, birth, signum, **kwargs):
        assert (pid, birth) == (100, "root")
        calls.append((pid, signum))
        fresh.pop(100)
    owner.signal = signal_root
    process.poll = lambda: 0 if 100 not in fresh else None
    process.wait = lambda **kw: waits.append(kw) or 0
    monkeypatch.setattr(groups, "_process_snapshot", lambda: fresh)
    groups.terminate_tree(process, grace_seconds=0)
    groups.verify_tree_absent(process)
    assert calls == [(100, signal.SIGTERM)] and waits == [{"timeout": 0}]
    assert owner._unadmitted_absent[200]["subtree"] == "UNPROVED"


@pytest.mark.parametrize("failure", ["reappeared", "reused", "missing-parent-child", "fresh-census-error"])
def test_unadmitted_fresh_census_contradictions_block_tree_cleanup(tmp_path, monkeypatch, failure):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    initial = _snapshot()
    fresh = {100: initial[100], 900: initial[900]}
    if failure == "reappeared":
        fresh[200] = initial[200]
    elif failure == "reused":
        fresh[200] = groups._ProcessInfo(200, 1, 200, "replacement")
    elif failure == "missing-parent-child":
        fresh[300] = groups._ProcessInfo(300, 200, 300, "unverified-child")
    snapshots = iter((initial, fresh))
    def snapshot():
        row = next(snapshots)
        if row is fresh and failure == "fresh-census-error":
            raise OSError("census failed")
        return row
    monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    with pytest.raises((custody.CustodyError, OSError)):
        groups.observe_tree(process)
    assert owner._uncertain is not None and process._astrid_tree_uncertain
    assert 200 not in owner._handles
    owner.signal = lambda *_: pytest.fail("unresolved tree signalled")
    monkeypatch.setattr(groups, "_process_snapshot", lambda: {900: initial[900]})
    with pytest.raises(custody.CustodyError):
        groups.terminate_tree(process, grace_seconds=0)


def test_concurrent_census_reconciliation_is_serial_and_tombstone_is_not_erased(tmp_path, monkeypatch):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    initial = _snapshot()
    fresh = {100: initial[100], 900: initial[900]}
    calls = []
    def snapshot():
        calls.append(threading.get_ident())
        return initial if len(calls) == 1 else fresh
    monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    results, errors = [], []
    def observe():
        try:
            results.append(groups.observe_tree(process))
        except BaseException as error:
            errors.append(error)
    workers = [threading.Thread(target=observe) for _ in range(2)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(2)
        assert not worker.is_alive()
    assert not errors and results == [{100: "root"}, {100: "root"}]
    assert owner._unadmitted_absent[200]["disposition"] == "UNADMITTED_ABSENT"
    assert owner._unadmitted_absent[200]["observation_sequence"] == 1


@pytest.mark.parametrize("contradiction", ["reappearance", "reuse", "missing-parent-child", "admitted-detached"])
def test_final_census_cannot_bypass_retained_obligations_outside_owned_group(tmp_path, monkeypatch, contradiction):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    initial = _snapshot()
    fresh = {100: initial[100], 900: initial[900]}
    samples = iter((initial, fresh))
    monkeypatch.setattr(groups, "_process_snapshot", lambda: next(samples))
    groups.observe_tree(process)
    absent = {900: initial[900]}
    final = dict(absent)
    if contradiction == "missing-parent-child":
        final[300] = groups._ProcessInfo(300, 200, 777, "child")
    elif contradiction == "admitted-detached":
        owner._handles[300] = ("retained", object())
        process._astrid_tree_members[300] = "retained"
        final[300] = groups._ProcessInfo(300, 1, 777, "retained")
    else:
        final[200] = groups._ProcessInfo(200, 1, 777, "detached-child" if contradiction == "reappearance" else "replacement")
    samples = iter((absent, final))
    monkeypatch.setattr(groups, "_process_snapshot", lambda: next(samples))
    with pytest.raises(custody.CustodyError):
        groups.verify_tree_absent(process)
    assert owner._uncertain is not None and process._astrid_tree_uncertain


def test_fresh_only_child_enters_tree_bookkeeping_before_reparenting(tmp_path, monkeypatch):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    initial = _snapshot()
    fresh = {100: initial[100], 900: initial[900],
             300: groups._ProcessInfo(300, 100, 300, "fresh-child")}
    reparented = {**fresh, 300: groups._ProcessInfo(300, 1, 300, "fresh-child")}
    original = owner.register
    def register(pid, birth, **kwargs):
        if pid == 300:
            owner._handles[pid] = (birth, object())
        else:
            original(pid, birth, **kwargs)
    monkeypatch.setattr(owner, "register", register)
    samples = iter((initial, fresh, reparented))
    monkeypatch.setattr(groups, "_process_snapshot", lambda: next(samples))
    assert groups.observe_tree(process) == {100: "root", 300: "fresh-child"}
    assert process._astrid_tree_members[300] == "fresh-child"
    monkeypatch.setattr(groups, "_process_snapshot", lambda: reparented)
    assert groups.observe_tree(process) == {100: "root", 300: "fresh-child"}


@pytest.mark.darwin_native
def test_native_multiple_exec_keeps_birth_anchor_and_cleans_with_fresh_token():
    source = (
        "import os,sys,time; stage=int(sys.argv[1]); "
        "print('ready:'+str(stage),flush=True); "
        "sys.stdin.readline() if stage<3 else time.sleep(30); "
        "os.execv(sys.executable,[sys.executable,'-c',sys.argv[2],str(stage+1),sys.argv[2]])"
    )
    process = groups.popen_owned_process(
        [sys.executable, "-c", source, "0", source], stdin=subprocess.PIPE,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    broker = process._astrid_custody._launch_broker
    authority = broker.role_authority
    anchor = dict(authority._live_start_anchor)
    suspended_token = list(broker.registration["audit_token_words"])
    try:
        for stage in range(4):
            assert select.select([process.stdout], [], [], 5)[0], "target phase timed out"
            assert process.stdout.readline().strip() == f"ready:{stage}"
            assert custody._start_anchor(custody._darwin_process_start(process.pid)) == anchor
            if stage < 3:
                process.stdin.write("exec\n")
                process.stdin.flush()
        original_reference = authority.reference()["target"]
        with pytest.raises(custody.AuditTokenSignalError) as stale:
            custody.signal_audit_token(suspended_token, signal.SIGTERM)
        assert stale.value.result == 3
        groups.terminate_tree(process, grace_seconds=0)
        assert process.poll() == -signal.SIGTERM
        refreshed = authority.reference()["target"]
        assert refreshed["audit_token_pidversion"] != original_reference["audit_token_pidversion"]
        assert refreshed["birth_id"] == original_reference["birth_id"]
        assert authority._live_start_anchor == anchor
    finally:
        if process.poll() is None:
            groups.terminate_tree(process, grace_seconds=0)


def _process():
    return SimpleNamespace(pid=100, _astrid_process_birth="root", poll=lambda: None,
                           wait=lambda **_: 0, _astrid_custody=FakeCustody())


def _snapshot():
    return {
        100: groups._ProcessInfo(100, 1, 100, "root"),
        200: groups._ProcessInfo(200, 100, 200, "detached-child"),
        900: groups._ProcessInfo(900, 1, 900, "unrelated-census-process"),
    }


@pytest.mark.parametrize("failure", ["first-census", "leader-missing", "pid-reuse", "parent-missing"])
def test_observation_uncertainty_persists_without_adopting_unknown_children(monkeypatch, failure):
    process = _process()
    census = _snapshot()
    if failure in {"pid-reuse", "parent-missing"}:
        monkeypatch.setattr(groups, "_process_snapshot", lambda: census)
        groups.observe_tree(process)
    bad = dict(census)
    if failure == "first-census":
        bad = {}
    elif failure == "leader-missing":
        # The escaped writer is now reparented and cannot be adopted by name.
        bad = {200: groups._ProcessInfo(200, 1, 200, "detached-child"), 900: census[900]}
    elif failure == "pid-reuse":
        bad[200] = groups._ProcessInfo(200, 1, 200, "reused-child")
        bad[300] = groups._ProcessInfo(300, 200, 200, "unrelated-grandchild")
    else:
        del bad[200]
        bad[300] = groups._ProcessInfo(300, 200, 300, "unverified-escaped-child")
    monkeypatch.setattr(groups, "_process_snapshot", lambda: bad)
    monkeypatch.setattr(groups.os, "kill", lambda *_: pytest.fail("uncertain tree was signalled"))
    with pytest.raises(groups.CleanupUncertainError):
        groups.observe_tree(process)
    assert 300 not in getattr(process, "_astrid_tree_members", {})
    if failure == "first-census":
        assert not hasattr(process, "_astrid_tree_members")
    monkeypatch.setattr(groups, "_process_snapshot", lambda: census)
    with pytest.raises(groups.CleanupUncertainError):
        groups.verify_tree_absent(process)
    with pytest.raises(groups.CleanupUncertainError):
        groups.terminate_tree(process, grace_seconds=0)


def test_reaped_root_pid_reuse_does_not_poison_final_tree_observation(monkeypatch):
    """A reaped root replacement is unrelated; known descendants remain fenced."""
    process = SimpleNamespace(
        pid=100,
        returncode=0,
        _astrid_process_birth="root",
        _astrid_tree_members={100: "root", 200: "child"},
        _astrid_custody=FakeCustody(),
    )
    monkeypatch.setattr(groups, "_process_snapshot", lambda: {
        100: groups._ProcessInfo(100, 1, 100, "replacement-root"),
        200: groups._ProcessInfo(200, 1, 200, "child"),
        900: groups._ProcessInfo(900, 1, 900, "unrelated"),
    })

    assert groups.observe_tree(process) == {200: "child"}
    assert not hasattr(process, "_astrid_tree_uncertain")
    process._astrid_custody.retained_incarnation_exited = (
        lambda pid, birth: pid == 200 and birth == "child"
    )
    monkeypatch.setattr(groups, "_process_snapshot", lambda: {
        100: groups._ProcessInfo(100, 1, 100, "replacement-root"),
        200: groups._ProcessInfo(200, 1, 200, "replacement-child"),
    })
    assert groups.observe_tree(process) == {}
    assert not hasattr(process, "_astrid_tree_uncertain")
    process._astrid_custody.retained_incarnation_exited = lambda *_: False
    with pytest.raises(groups.CleanupUncertainError, match="owned process identity was reused"):
        groups.observe_tree(process)


def test_keyboard_interrupt_during_first_census_fails_closed(monkeypatch):
    process = _process()
    signals = []

    def interrupted_census():
        raise KeyboardInterrupt()

    monkeypatch.setattr(groups, "_process_snapshot", interrupted_census)
    process._astrid_custody.signal_owner = lambda *args: signals.append(args)
    with pytest.raises(KeyboardInterrupt):
        groups.observe_tree(process)
    assert process._astrid_tree_uncertain == "KeyboardInterrupt"

    monkeypatch.setattr(groups, "_process_snapshot", _snapshot)
    with pytest.raises(groups.CleanupUncertainError):
        groups.terminate_tree(process, grace_seconds=0)
    assert signals == []


@pytest.mark.parametrize("failure", ["signal-census", "signal-permission", "survivor"])
def test_termination_uncertainty_is_persistent(monkeypatch, failure):
    process = _process()
    census = _snapshot()
    calls = []

    def snapshot():
        return {} if failure == "signal-census" and calls else census

    def kill(pid, sig):
        calls.append((pid, sig))
        if failure == "signal-permission":
            raise PermissionError("injected test signal denial")

    if failure == "signal-census":
        snapshots = iter((census, {}))
        monkeypatch.setattr(groups, "_process_snapshot", lambda: next(snapshots))
    else:
        monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    process._astrid_custody.signal_owner = kill
    ticks = iter(index * 0.2 for index in range(100))
    monkeypatch.setattr(groups.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(groups.time, "sleep", lambda _: None)
    if failure == "survivor":
        def wait(**_):
            raise subprocess.TimeoutExpired("owned test leader", 0)
        process.wait = wait
    with pytest.raises(groups.CleanupUncertainError):
        groups.terminate_tree(process, grace_seconds=0)
    assert hasattr(process, "_astrid_tree_uncertain")
    monkeypatch.setattr(groups, "_process_snapshot", lambda: {900: census[900]})
    with pytest.raises(groups.CleanupUncertainError):
        groups.verify_tree_absent(process)
    assert all(pid != 900 for pid, _ in calls)


@pytest.mark.parametrize("failure", ["kernel", "registration"])
def test_first_signal_callee_metadata_survives_task_wrapper_without_clearing_uncertainty(monkeypatch, failure):
    process = _process()
    census = _snapshot()
    monkeypatch.setattr(groups, "_process_snapshot", lambda: census)
    original = (custody.AuditTokenSignalError(3, 0) if failure == "kernel"
                else custody.CustodyError("custody target identity observation is absent (stage=signal-identity)"))
    process._astrid_custody.signal_owner = lambda *_: (_ for _ in ()).throw(original)
    with pytest.raises(groups.CleanupUncertainError) as error:
        groups.terminate_tree(process, grace_seconds=0)
    message = str(error.value)
    assert "candidate_pid=200" in message and "root_pid=100" in message
    assert "stage=custody-signal" in message and f"signal={int(signal.SIGTERM)}" in message
    assert f"error_type={type(original).__name__}" in message
    assert ("kernel_result=3, errno=0" if failure == "kernel" else "kernel_result=unknown") in message
    assert error.value.__cause__ is original
    assert process._astrid_tree_uncertain == message
    monkeypatch.setattr(groups, "_process_snapshot", lambda: {900: census[900]})
    with pytest.raises(groups.CleanupUncertainError):
        groups.verify_tree_absent(process)


def test_verified_detached_tree_stops_leaves_before_ancestors_and_leader(monkeypatch):
    process = _process()
    exited = False
    process.poll = lambda: 0 if exited else None
    census = _snapshot()
    census[300] = groups._ProcessInfo(300, 200, 200, "node")
    census[400] = groups._ProcessInfo(400, 300, 400, "browser")
    census[500] = groups._ProcessInfo(500, 400, 400, "worker")
    monkeypatch.setattr(groups, "_process_snapshot", lambda: dict(census))
    calls = []

    def kill(pid, sig):
        nonlocal exited
        calls.append((pid, sig))
        del census[pid]
        if pid == process.pid:
            exited = True

    process._astrid_custody.signal_owner = kill
    groups.terminate_tree(process, grace_seconds=0)
    groups.verify_tree_absent(process)
    assert calls == [(pid, signal.SIGTERM) for pid in (500, 400, 300, 200, 100)]
    assert list(census) == [900]


def test_previously_observed_detached_child_remains_owned_after_leader_exit(monkeypatch):
    process = _process()
    census = _snapshot()
    monkeypatch.setattr(groups, "_process_snapshot", lambda: dict(census))
    groups.observe_tree(process)
    del census[100]
    census[200] = groups._ProcessInfo(200, 1, 200, "detached-child")
    process.poll = lambda: 0
    calls = []

    def kill(pid, sig):
        calls.append((pid, sig))
        del census[pid]

    process._astrid_custody.signal_owner = kill
    groups.terminate_tree(process, grace_seconds=0)
    groups.verify_tree_absent(process)
    assert calls == [(200, signal.SIGTERM)]
    assert list(census) == [900]


@pytest.mark.parametrize("failure", ["group-census", "group-survivor"])
def test_final_verification_uncertainty_cannot_be_cleared_by_a_later_census(monkeypatch, failure):
    process = _process()
    process._astrid_process_group_id = process.pid
    census = _snapshot()
    monkeypatch.setattr(groups, "_process_snapshot", lambda: census)
    groups.observe_tree(process)
    absent = {900: census[900]}
    bad = {} if failure == "group-census" else {
        **absent, 700: groups._ProcessInfo(700, 1, 100, "late-group-member"),
    }
    snapshots = iter((absent, bad))
    monkeypatch.setattr(groups, "_process_snapshot", lambda: next(snapshots))
    with pytest.raises(groups.CleanupUncertainError):
        groups.verify_tree_absent(process)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: absent)
    with pytest.raises(groups.CleanupUncertainError):
        groups.verify_tree_absent(process)


@pytest.mark.darwin_native
def test_target_code_waits_until_suspended_launch_observer_is_ready(monkeypatch, tmp_path):
    from astrid.core.execution import custody_broker

    marker = tmp_path / "target-started"
    observer_ready = []
    original = custody_broker.ProcessCustody.start_observer

    def start_observer_while_suspended(owner):
        assert not marker.exists()
        original(owner)
        observer_ready.append(True)
        assert not marker.exists()

    monkeypatch.setattr(custody_broker.ProcessCustody, "start_observer", start_observer_while_suspended)
    code = "from pathlib import Path; import sys; Path(sys.argv[1]).write_text('started')"
    process = groups.popen_owned_process(
        [sys.executable, "-c", code, str(marker)], start_new_session=True,
    )
    try:
        assert observer_ready == [True]
        assert os.getpgid(process.pid) == process.pid
        assert process.wait(timeout=5) == 0
        assert marker.read_text() == "started"
        groups.verify_tree_absent(process)
    finally:
        if process.poll() is None:
            groups.terminate_tree(process, grace_seconds=0.1)


def test_darwin_snapshot_has_no_spawned_observer_and_keeps_all_public_rows(monkeypatch):
    monkeypatch.setattr(groups.sys, "platform", "darwin")
    monkeypatch.setattr(groups.subprocess, "run", lambda *_a, **_kw: pytest.fail("ps observer spawned"))
    rows = [{"pid": 0, "parent_pid": 0, "pgid": 0, "start_sec": 0},
            {"pid": 100, "parent_pid": 1, "pgid": 100, "start_sec": 1791421200},
            {"pid": 200, "parent_pid": 100, "pgid": 200, "start_sec": 1791421201, "status": 5},
            {"pid": 900, "parent_pid": 1, "pgid": 900, "start_sec": 1791421202, "uid": 0}]
    for row in rows:
        row.setdefault("status", 2)
        row["start_usec"] = 0
    monkeypatch.setattr(groups, "_darwin_process_records", lambda: rows)
    snapshot = groups._process_snapshot()
    assert set(snapshot) == {0, 100, 200, 900}
    assert snapshot[0].birth == "" and snapshot[200].ppid == 100
    assert snapshot[100].birth == custody._ps_lstart_birth(1791421200)
    assert groups.process_birth_identity(100) == snapshot[100].birth


def test_native_census_error_latches_existing_tree_uncertainty(monkeypatch):
    process = _process()
    monkeypatch.setattr(groups.sys, "platform", "darwin")
    def failed(): raise custody.CustodyError("sysctl read incomplete")
    monkeypatch.setattr(groups, "_darwin_process_records", failed)
    with pytest.raises(custody.CustodyError, match="incomplete"):
        groups.observe_tree(process)
    monkeypatch.setattr(groups, "_darwin_process_records", lambda: [])
    with pytest.raises(custody.CustodyError, match="incomplete"):
        groups.observe_tree(process)
    assert process._astrid_tree_uncertain == "sysctl read incomplete"


def _terminal_process(tmp_path, monkeypatch):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    sec, usec = 1791433449, 654321
    birth = custody._ps_lstart_birth(sec)
    native = {"pid": 200, "uid": 501, "parent_pid": 100, "pgid": 200,
              "status": 5, "start_sec": sec, "start_usec": usec}
    monkeypatch.setattr(custody, "ordinary_candidate_observation", lambda _: {
        "outcome": "ZOMBIE", "native": native,
        "identity": {"pid": 200, "uid": 501, "parent_pid": 100, "birth_id": birth}})
    snapshot = _snapshot()
    snapshot[200] = groups._ProcessInfo(200, 100, 200, birth, 5, sec, usec)
    return process, owner, snapshot


def test_terminal_candidate_is_not_actionable_but_present_group_cannot_be_clean(tmp_path, monkeypatch):
    process, owner, census = _terminal_process(tmp_path, monkeypatch)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: census)
    assert groups.observe_tree(process) == {100: "root"}
    assert 200 in process._astrid_tree_members and 200 not in owner._handles
    assert groups.observe_tree(process) == {100: "root"}
    assert 200 in owner._unadmitted_absent and 200 not in owner._handles
    # Even inherited-group callers must validate retained terminal observations.
    del process._astrid_process_group_id
    child = census[200]
    remaining = {200: groups._ProcessInfo(200, 1, child.pgid, child.birth,
                                         child.status, child.start_sec, child.start_usec),
                 900: census[900]}
    monkeypatch.setattr(groups, "_process_snapshot", lambda: remaining)
    with pytest.raises(custody.CustodyError, match="terminal candidate remains"):
        groups.verify_tree_absent(process)
    assert owner._uncertain is not None


def test_terminal_observation_disappears_without_manufactured_descendant_wait(tmp_path, monkeypatch):
    process, owner, census = _terminal_process(tmp_path, monkeypatch)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: census)
    groups.observe_tree(process)
    absence = {900: census[900]}
    monkeypatch.setattr(groups, "_process_snapshot", lambda: absence)
    groups.verify_tree_absent(process)
    assert owner._unadmitted_absent[200]["absence_observed"]
    assert owner._unadmitted_absent[200]["exit_reap"] == "UNPROVED"
    assert 200 not in owner._handles and not hasattr(owner, "descendant_wait_exit")


def test_terminal_census_concurrent_observers_retain_one_non_authority_record(tmp_path, monkeypatch):
    process, owner, census = _terminal_process(tmp_path, monkeypatch)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: census)
    errors, results = [], []
    def observe():
        try: results.append(groups.observe_tree(process))
        except BaseException as error: errors.append(error)
    workers = [threading.Thread(target=observe) for _ in range(2)]
    for worker in workers: worker.start()
    for worker in workers:
        worker.join(2)
        assert not worker.is_alive()
    assert not errors and results == [{100: "root"}, {100: "root"}]
    assert len(owner._unadmitted_absent) == 1 and not owner._unadmitted_absent[200]["admitted"]
    assert owner._unadmitted_absent[200]["observation_sequence"] == 1


def test_native_census_preserves_terminal_status_and_precise_birth(monkeypatch):
    row = {"pid": 103, "parent_pid": 100, "pgid": 103, "uid": 501,
           "status": 5, "start_sec": 1791433449, "start_usec": 987654}
    monkeypatch.setattr(groups.sys, "platform", "darwin")
    monkeypatch.setattr(groups, "_darwin_process_records", lambda: [row])
    info = groups._process_snapshot()[103]
    assert (info.status, info.start_sec, info.start_usec) == (5, row["start_sec"], 987654)
    evidence = groups._census_evidence({103: info})[103]
    assert evidence["start_usec"] == 987654 and evidence["status"] == 5
    assert evidence["birth_id"] == custody._ps_lstart_birth(row["start_sec"])


@pytest.mark.darwin_native
def test_native_vibe_birth_observation_owned_child_has_no_helper_descendants(tmp_path):
    import json
    child = tmp_path / "native_observer.py"
    source_root = Path(__file__).resolve().parents[3]
    child.write_text("""import sys,os,subprocess
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from astrid.core.execution.vibecomfy_engine_adapter import _ObservationSubprocess,_file_pin
class Original:
 def run(self,*a,**kw): raise AssertionError('native observation spawned helper')
 def __getattr__(self,n): return getattr(subprocess,n)
boundary=_ObservationSubprocess(Original(),{'ps':_file_pin(Path('/bin/ps').resolve())})
for _ in range(8):
 result=boundary.run(['ps','-p',str(os.getpid()),'-o','lstart='],capture_output=True,text=True,check=False,timeout=2)
 assert result.returncode==0 and result.stdout.strip()
print('native-ready',flush=True)
sys.stdin.readline()
""")
    process = groups.popen_owned_process([sys.executable, "-I", "-B", str(child), str(source_root)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True)
    try:
        assert select.select([process.stdout], [], [], 5)[0]
        assert process.stdout.readline().strip() == "native-ready"
        observed = groups.observe_tree(process)
        assert observed == {process.pid: process._astrid_process_birth}
        owner = process._astrid_custody
        assert not getattr(process, "_astrid_tree_uncertain", None)
        process.stdin.write("exit\n");process.stdin.flush();assert process.wait(timeout=5) == 0
        groups.verify_tree_absent(process)
        retained = owner.root / "observed-containment.json"
        if retained.exists():
            assert json.loads(retained.read_text())["capture_failures"] == []
        (tmp_path / "native-owned-graph-proof.json").write_text(json.dumps({"original_wait":0,"positive_tree_absence":True,"native_observations":8,"spawned_helpers":0,"capture_failures":0,"no_preimage_custody_failure_forced":True}))
    finally:
        if process.poll() is None: groups.terminate_tree(process, grace_seconds=0)
        for stream in (process.stdin, process.stdout, process.stderr): stream.close()

@pytest.mark.parametrize('stubborn', [False, True])
def test_original_root_term_wait_precedes_kill_and_preserves_escalation_budget(monkeypatch, stubborn):
    process = _process()
    initial = _snapshot()
    census = {100: initial[100], 900: initial[900]}
    monkeypatch.setattr(groups, '_process_snapshot', lambda: dict(census))
    events = []
    exited = False
    def signal_root(pid, sig):
        nonlocal exited
        assert pid == 100
        events.append(('signal', sig))
        if sig == signal.SIGKILL:
            census.pop(100)
            exited = True
    def wait(*, timeout):
        nonlocal exited
        events.append(('wait', timeout))
        if not exited:
            if stubborn: raise subprocess.TimeoutExpired(['original-root'], timeout)
            assert timeout > 0
            census.pop(100)
            exited = True
        return 0
    process._astrid_custody.signal_owner = signal_root
    process.poll = lambda: 0 if exited else None
    process.wait = wait
    groups.terminate_tree(process, grace_seconds=1)
    signal_events = [event for event in events if event[0] == 'signal']
    assert signal_events == ([('signal', signal.SIGTERM), ('signal', signal.SIGKILL)] if stubborn else [('signal', signal.SIGTERM)])
    first_wait = next(index for index, event in enumerate(events) if event[0] == 'wait')
    assert 0 < events[first_wait][1] <= .5
    if stubborn: assert first_wait < events.index(('signal', signal.SIGKILL))
    assert events[-1] == ('wait', 0)
    assert 100 not in census and 900 in census

@pytest.mark.darwin_native
def test_native_original_root_term_wait_avoids_unnecessary_kill(monkeypatch, tmp_path):
    import json, select, sys
    assert sys.platform == 'darwin'
    code = "import signal,sys\ndef stop(signum,frame):\n print('TERM-EXIT',flush=True)\n raise SystemExit(0)\nsignal.signal(signal.SIGTERM,stop)\nprint('READY',flush=True)\nsys.stdin.read()\n"
    process = groups.popen_owned_process([sys.executable, '-I', '-B', '-c', code], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True, _delegate_inventory=False)
    owner = process._astrid_custody
    events = []
    original_signal = owner.signal
    def retained_signal(pid, birth, signum, **kwargs):
        events.append({'pid': pid, 'signal': int(signum), 'original_root': pid == process.pid})
        return original_signal(pid, birth, signum, **kwargs)
    monkeypatch.setattr(owner, 'signal', retained_signal)
    trace = {'proof': 'actual original-root TERM handler, bounded original wait, final native absence'}
    try:
        assert select.select([process.stdout], [], [], 5)[0], 'original root readiness timeout'
        assert process.stdout.readline().strip() == 'READY'
        groups.terminate_tree(process, grace_seconds=1)
        assert process.returncode == 0
        assert process.stdout.read().strip() == 'TERM-EXIT'
        assert events == [{'pid': process.pid, 'signal': int(signal.SIGTERM), 'original_root': True}]
        groups.verify_tree_absent(process)
        assert not hasattr(process, '_astrid_tree_uncertain')
        trace.update(original_wait=0, signals=events, final_tree_absent=True)
    finally:
        if process.poll() is None: groups.terminate_tree(process, grace_seconds=.2)
        for stream in (process.stdin, process.stdout, process.stderr):
            if stream is not None: stream.close()
        (tmp_path / 'native-root-term-trace.json').write_text(json.dumps(trace, indent=2) + '\n')


def test_terminal_member_birth_mismatch_cannot_be_filtered_away(tmp_path, monkeypatch):
    process, owner, census = _terminal_process(tmp_path, monkeypatch)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: census)
    assert groups.observe_tree(process) == {100: "root"}
    evidence = groups._census_evidence(census)
    with pytest.raises(custody.CustodyError, match="candidate lacks its first census identity"):
        owner.observe_census({100: "root", 200: "replacement"}, census=evidence, fresh_census=lambda: evidence)
    assert owner._uncertain is not None and 200 not in owner._handles


@pytest.mark.parametrize("case", ["suspended", "reap-timeout", "unvalidated", "authority-failure", "released"])
def test_failed_launch_preserves_admission_error_and_original_custody(monkeypatch, case):
    admission_error = RuntimeError("observer admission failed")
    cleanup_error = custody.CustodyError("exact authority refused cleanup")
    events = []
    process = SimpleNamespace(pid=103, returncode=None)

    def original_wait(*, timeout):
        events.append(("original-wait", timeout))
        if case == "reap-timeout":
            raise subprocess.TimeoutExpired("retained-child", timeout)
        process.returncode = -signal.SIGKILL
        return process.returncode

    process.wait = original_wait
    broker = object.__new__(custody.RoleBoundCustodyBroker)
    broker.error = admission_error if case == "released" else None
    broker._post_exec_authority_validated = case != "unvalidated"
    broker._release_sent = case == "released"
    broker.registration = {"identity": {"pid": process.pid}}
    broker.cleanup_actor, broker.custody_generation = object(), 7

    def exact_signal(**kwargs):
        assert kwargs["actor"] is broker.cleanup_actor
        assert kwargs["generation"] == 7 and kwargs["expected_target"] == {"pid": 103}
        events.append(("exact-signal", kwargs["signum"]))
        if case == "authority-failure":
            raise cleanup_error

    broker.role_authority = SimpleNamespace(signal=exact_signal, reference=lambda: {"target": {"pid": 103}})
    owner = object.__new__(custody.ProcessCustody)
    owner.process, owner._launch_broker, owner._inventory_owner, owner._uncertain = None, broker, None, None
    owner._handles = {103: ("retained-birth", broker)}
    owner.prepare_launch = lambda argv, **_: (argv, {})
    owner.bind_launch = lambda child: setattr(owner, "process", child)
    owner.start_observer = lambda: (_ for _ in ()).throw(admission_error)
    owner.release_launch = lambda: pytest.fail("unadmitted target was released")
    monkeypatch.setattr(groups, "ProcessCustody", lambda: owner)
    monkeypatch.setattr(groups.subprocess, "Popen", lambda *_a, **_kw: process)
    monkeypatch.setattr(groups, "observe_tree", lambda _: {})
    monkeypatch.setattr(os, "kill", lambda *_: pytest.fail("PID fallback used"))
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("group fallback used"))

    with pytest.raises(RuntimeError) as caught:
        groups.popen_owned_process(["unused-executable"], _delegate_inventory=False)
    assert caught.value is admission_error
    assert caught.value.process is process and caught.value.custody is owner
    assert owner.process is process and process._astrid_custody is owner
    if case in {"suspended", "reap-timeout"}:
        assert events == [("exact-signal", signal.SIGKILL),
                          ("original-wait", custody._FAILED_LAUNCH_REAP_TIMEOUT_SECONDS)]
        if case == "suspended":
            assert process.returncode == -signal.SIGKILL and owner._uncertain is None
            return
        assert isinstance(caught.value.__cause__, subprocess.TimeoutExpired)
    elif case == "released":
        assert events == [("exact-signal", signal.SIGTERM)]
        assert process.returncode is None and owner._uncertain is None
        return
    elif case == "unvalidated":
        assert events == [] and process.returncode is None
        assert "no validated post-exec authority" in str(caught.value.__cause__)
    else:
        assert events == [("exact-signal", signal.SIGKILL)]
        assert caught.value.__cause__ is cleanup_error
    assert owner._uncertain is caught.value.__cause__
    assert process._astrid_tree_uncertain == str(caught.value.__cause__)


@pytest.mark.darwin_native
def test_failed_suspended_admission_kills_and_reaps_original_child(monkeypatch):
    admission_error = RuntimeError("injected observer admission failure")
    retained, signals, waits = [], [], []
    real_signal = custody.RoleBoundCustodyBroker.signal_failed_admission
    real_wait = subprocess.Popen.wait

    def fail_before_release(owner):
        retained.append(owner)
        assert owner._launch_broker._post_exec_authority_validated
        assert not owner._launch_broker._release_sent
        rows = custody._darwin_process_records(owner.process.pid)
        assert len(rows) == 1 and rows[0]["status"] == 4
        raise admission_error

    def exact_signal(broker, signum, *, expected_pid):
        signals.append((signum, expected_pid))
        return real_signal(broker, signum, expected_pid=expected_pid)

    def original_wait(process, timeout=None):
        result = real_wait(process, timeout=timeout)
        waits.append((process, timeout, result))
        return result

    monkeypatch.setattr(custody.ProcessCustody, "start_observer", fail_before_release)
    monkeypatch.setattr(custody.RoleBoundCustodyBroker, "signal_failed_admission", exact_signal)
    monkeypatch.setattr(subprocess.Popen, "wait", original_wait)
    try:
        with pytest.raises(RuntimeError) as caught:
            groups.popen_owned_process(["/bin/sleep", "30"], start_new_session=True,
                                       _delegate_inventory=False)
        owner = retained[0]
        process = owner.process
        assert caught.value is admission_error
        assert caught.value.process is process and caught.value.custody is owner
        assert not owner._launch_broker._release_sent
        assert signals == [(signal.SIGKILL, process.pid)]
        assert waits == [(process, custody._FAILED_LAUNCH_REAP_TIMEOUT_SECONDS, -signal.SIGKILL)]
        assert process.returncode == -signal.SIGKILL
        groups.verify_tree_absent(process)
    finally:
        # Also settle the exact retained test child when run against old code.
        # This never resumes it or uses a PID/group destructive fallback.
        if retained and retained[0].process.returncode is None:
            owner = retained[0]
            real_signal(owner._launch_broker, signal.SIGKILL, expected_pid=owner.process.pid)
            real_wait(owner.process, timeout=5)


@pytest.mark.parametrize("signal_failure", [False, True])
def test_sticky_cleanup_contains_only_frozen_retained_handles_and_keeps_first_error(tmp_path, monkeypatch, signal_failure):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    owner.root.mkdir()
    owner._handles[150] = ("known-child", object())
    owner._uncertain = custody.CustodyError("first acquisition failure")
    process._astrid_tree_uncertain = "first acquisition failure"
    process._astrid_tree_members = {100: "root", 150: "known-child", 200: "UNADMITTED"}
    calls, waits = [], []
    process.wait = lambda *, timeout: waits.append(timeout) or -signal.SIGTERM
    def send(pid, birth, signum, *, cleanup_deadline):
        assert pid in {100, 150} and pid != 200
        calls.append((pid, birth, signum, cleanup_deadline))
        if signal_failure and pid == 150:
            raise custody.CustodyError("injected retained child signal failure")
    owner.signal = send
    def fail(original, **kwargs):
        assert original is process
        assert type(kwargs["deadline"]) is float
        raise owner._uncertain
    monkeypatch.setattr(groups, "observe_tree", fail)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: pytest.fail("sticky cleanup performed a census"))
    with pytest.raises(custody.CustodyError, match="first acquisition failure"):
        groups.terminate_tree(process, grace_seconds=0)
    assert [(pid, sig) for pid, _, sig, _ in calls] == [
        (150, signal.SIGTERM), (100, signal.SIGTERM),
        (150, signal.SIGKILL), (100, signal.SIGKILL)]
    assert len({row[3] for row in calls}) == 1 and len(waits) == 2
    assert process._astrid_tree_uncertain == "first acquisition failure"
    assert owner._uncertain is not None and 200 not in owner._handles
    import json
    report = json.loads((owner.root / "retained-cleanup-containment.json").read_text())
    assert report["status"] == "UNCERTAIN_RETAINED_HANDLES_ONLY"
    assert report["first_error"] == "first acquisition failure"
    assert report["original_wait"] == -signal.SIGTERM
    assert [row["pid"] for row in report["retained_members"]] == [150, 100]
    assert any(row["stage"] == "signal" for row in report["errors"]) is signal_failure


def test_retained_cleanup_uses_one_deadline_and_never_starts_late_signal(tmp_path, monkeypatch):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    owner.root.mkdir()
    owner._handles[150] = ("known-child", object())
    clock = [10.0]
    monkeypatch.setattr(groups.time, "monotonic", lambda: clock[0])
    calls, waits = [], []
    def send(pid, birth, signum, *, cleanup_deadline):
        assert cleanup_deadline == 11.0
        calls.append(pid)
        clock[0] = 11.0
        raise custody.CustodyError("bounded signal used remaining budget")
    owner.signal = send
    def wait(*, timeout):
        waits.append(timeout)
        raise subprocess.TimeoutExpired("owned-root", timeout)
    process.wait = wait
    groups.contain_retained_handles(process, cleanup_deadline=11.0, first_error="sticky")
    assert calls == [150] and waits == [0.0, 0.0]
    report = process._astrid_retained_containment
    assert any(row.get("pid") == 100 and row.get("error") == "deadline expired" for row in report["errors"])
    assert report["original_wait"] is None and report["status"].startswith("UNCERTAIN")



def test_tree_parent_deadline_includes_first_census_and_remains_sticky(tmp_path, monkeypatch):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    now = [10.0]
    monkeypatch.setattr(custody.time, "monotonic", lambda: now[0])
    def snapshot():
        now[0] = 10.2
        return _snapshot()
    monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    with pytest.raises(custody.CustodyError, match="deadline"):
        groups.observe_tree(process, deadline=10.1)
    assert owner._uncertain is not None and process._astrid_tree_uncertain
    assert 200 not in owner._handles


class _CountedObservationLock:
    def __init__(self):
        self.lock = threading.RLock()
        self.acquisitions = 0

    def acquire(self, *, timeout):
        self.acquisitions += 1
        return self.lock.acquire(timeout=timeout)

    def release(self):
        self.lock.release()

    def _is_owned(self):
        return self.lock._is_owned()

    def __enter__(self):
        return self.lock.__enter__()

    def __exit__(self, *args):
        return self.lock.__exit__(*args)


@pytest.mark.parametrize("operation", ["observe_tree", "verify_tree_absent"])
@pytest.mark.parametrize("parent_budget,spent", [(None, 1.25), (0.125, 0.25)])
def test_nested_census_exhaustion_reports_spent_budget_under_owned_lock(
        tmp_path, monkeypatch, operation, parent_budget, spent):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    owner._lock = lock = _CountedObservationLock()
    now, owned_at_census = [10.0], []
    monkeypatch.setattr(custody.time, "monotonic", lambda: now[0])

    def snapshot():
        owned_at_census.append(lock._is_owned())
        now[0] += spent
        return _snapshot()

    monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    deadline = None if parent_budget is None else 10.0 + parent_budget
    with pytest.raises(custody.CustodyError) as caught:
        getattr(groups, operation)(process, deadline=deadline)
    assert owned_at_census == [True]
    assert not isinstance(caught.value, custody.CustodyLockBusy)
    assert "acquiring custody lock" not in str(caught.value), (
        f"expiry while census owns the lock: {caught.value}")
    assert "reconciliation budget ran out" in str(caught.value)
    assert f"{spent:.6f}s" in str(caught.value)
    assert "deadline" in str(caught.value)
    assert lock.acquisitions == 1 and not lock._is_owned()
    assert owner._uncertain is caught.value
    assert process._astrid_tree_uncertain == str(caught.value)
    assert set(owner._handles) == {100} and not owner._unadmitted_absent


def test_nested_census_reuses_outer_guard_within_budget(tmp_path, monkeypatch):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    owner._lock = lock = _CountedObservationLock()
    now = [10.0]
    monkeypatch.setattr(custody.time, "monotonic", lambda: now[0])

    def snapshot():
        assert lock._is_owned()
        now[0] = 10.25
        return {100: _snapshot()[100]}

    monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    assert groups.observe_tree(process) == {100: "root"}
    assert lock.acquisitions == 1 and not lock._is_owned()
    assert owner._uncertain is None
    assert not getattr(process, "_astrid_tree_uncertain", None)


@pytest.mark.parametrize("invalid", ["inactive", "custody", "thread", "deadline"])
def test_observation_transaction_cannot_escape_its_guard(tmp_path, monkeypatch, invalid):
    _, owner = _unadmitted_process(tmp_path, monkeypatch)
    monkeypatch.setattr(custody.time, "monotonic", lambda: 10.0)

    def reject(transaction, target=owner, deadline=11.0):
        with pytest.raises(custody.CustodyError, match="invalid custody observation transaction"):
            with target._observation_guard(deadline, transaction=transaction):
                pytest.fail("invalid transaction entered the guard")

    with owner._observation_guard(11.0) as transaction:
        if invalid == "custody":
            _, other = _unadmitted_process(tmp_path / "other", monkeypatch)
            reject(transaction, target=other)
        elif invalid == "thread":
            errors = []
            def reuse_from_other_thread():
                try:
                    reject(transaction)
                except BaseException as error:
                    errors.append(error)
            thread = threading.Thread(target=reuse_from_other_thread)
            thread.start()
            thread.join(timeout=1)
            assert not thread.is_alive() and not errors
        elif invalid == "deadline":
            reject(transaction, deadline=12.0)
    assert not transaction.active and not owner._lock._is_owned()
    if invalid == "inactive":
        reject(transaction)


def test_competing_holder_expires_at_parent_deadline_without_observation(tmp_path, monkeypatch):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: pytest.fail("lock was never acquired"))
    release, thread = _hold_custody_lock(owner)
    assert thread.is_alive()
    deadline = time.monotonic() + 0.05
    try:
        with pytest.raises(custody.CustodyLockBusy, match="acquiring custody lock"):
            groups.observe_tree(process, deadline=deadline)
        assert time.monotonic() >= deadline
        assert owner._uncertain is None
        assert not getattr(process, "_astrid_tree_uncertain", None)
        assert set(owner._handles) == {100}
    finally:
        release.set()
        thread.join()


def test_renderer_expiry_during_census_finishes_custody_then_cleans_owned_tree(tmp_path, monkeypatch):
    from astrid.core.rendering import transport
    from astrid.core.rendering.errors import RendererTimeoutError

    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    owner._handles[200] = ("detached-child", object())
    live = _snapshot()
    now = [10.0]
    events, signals, waits = [], [], []
    process.returncode = None
    process.poll = lambda: process.returncode
    process.wait = lambda **kwargs: waits.append(kwargs) or process.returncode

    def snapshot():
        events.append("census")
        now[0] = 10.6  # Past renderer expiry, inside the unchanged custody cap.
        return dict(live)

    def signal_member(pid, birth, signum, **kwargs):
        assert owner._uncertain is None
        assert events.count("census") >= 2  # Cleanup takes its own fresh census.
        assert owner._handles[pid][0] == birth
        signals.append((pid, signum))
        live.pop(pid)
        if pid == process.pid:
            process.returncode = -signum

    def communicate(*, timeout):
        assert process.returncode is not None  # No extra renderer wait after expiry.
        events.append("pipes-after-reap")
        return "", ""

    owner.signal = signal_member
    process.communicate = communicate
    monkeypatch.setattr(groups.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    monkeypatch.setattr(transport, "popen_owned_process", lambda *args, **kwargs: process)
    request = tmp_path / "request.json"
    request.write_text("{}")

    with pytest.raises(RendererTimeoutError) as caught:
        transport.CommandTransport("test.renderer", termination_grace=0.05).run(
            "render", [sys.executable], request_path=request,
            result_path=tmp_path / "result.json", cwd=tmp_path, timeout=0.5,
        )

    assert caught.value.details["timeout_seconds"] == 0.5
    assert signals == [(200, signal.SIGTERM), (100, signal.SIGTERM)]
    assert live == {900: _snapshot()[900]}  # Host/sibling census member survives.
    assert waits and events[-1] == "pipes-after-reap"
    assert owner._uncertain is None and not getattr(process, "_astrid_tree_uncertain", None)


def test_termination_passes_existing_total_deadline_without_extension(monkeypatch):
    process = _process()
    monkeypatch.setattr(groups.time, "monotonic", lambda: 10.0)
    calls = []
    monkeypatch.setattr(groups, "_terminate_tree", lambda process, **kw: calls.append(kw))
    groups.terminate_tree(process, grace_seconds=1.0)
    assert calls == [{"grace_seconds": 1.0, "cleanup_deadline": 10.0 + 1.0 + groups._CLEANUP_FLOOR_SECONDS}]


@pytest.mark.parametrize("role", ["command", "renderer", "lookalike-command"])
@pytest.mark.parametrize("parent_deadline", [None, 10.1])
def test_reconciliation_local_cap_is_only_for_actual_ordinary_command(tmp_path, monkeypatch, role, parent_deadline):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    if role == "lookalike-command":
        owner._launch_broker = SimpleNamespace(role="command")
        owner._handles[100] = ("root", owner._launch_broker)
    else:
        owner._launch_broker.role = role
    now = [10.0]
    monkeypatch.setattr(custody.time, "monotonic", lambda: now[0])
    def snapshot():
        now[0] = 12.0
        return {100: _snapshot()[100]}
    monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    if role == "command" or parent_deadline is not None:
        with pytest.raises(custody.CustodyError, match="deadline"):
            groups.observe_tree(process, deadline=parent_deadline)
        assert owner._uncertain is not None and process._astrid_tree_uncertain
    else:
        assert groups.observe_tree(process) == {100: "root"}
        assert owner._uncertain is None
        assert not getattr(process, "_astrid_tree_uncertain", None)


@pytest.mark.parametrize("operation", ["observe_tree", "verify_tree_absent"])
def test_expired_parent_deadline_preserves_first_process_uncertainty(tmp_path, monkeypatch, operation):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    first = custody.CustodyError("original capture failure")
    owner._uncertain = first
    process._astrid_tree_uncertain = str(first)
    monkeypatch.setattr(custody.time, "monotonic", lambda: 10.0)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: pytest.fail("expired deadline queried census"))
    with pytest.raises(custody.CustodyError, match="deadline"):
        getattr(groups, operation)(process, deadline=9.0)
    assert owner._uncertain is first
    assert process._astrid_tree_uncertain == "original capture failure"


def _hold_custody_lock(owner):
    held, release = threading.Event(), threading.Event()
    def hold():
        with owner._lock:
            held.set(); release.wait(5)
    thread = threading.Thread(target=hold); thread.start(); held.wait(5)
    return release, thread


def test_observe_tree_lock_busy_is_retryable_and_not_sticky(tmp_path, monkeypatch):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    initial = _snapshot()
    snapshots = iter((initial, {100: initial[100], 900: initial[900]}))
    monkeypatch.setattr(groups, "_process_snapshot", lambda: next(snapshots))
    monkeypatch.setattr(groups, "_candidate_reconciliation_deadline", lambda d: time.monotonic() + 0.05)
    release, thread = _hold_custody_lock(owner)
    try:
        with pytest.raises(custody.CustodyLockBusy):
            groups.observe_tree(process)
    finally:
        release.set(); thread.join()
    assert not getattr(process, "_astrid_tree_uncertain", None) and owner._uncertain is None
    monkeypatch.setattr(groups, "_candidate_reconciliation_deadline", lambda d: time.monotonic() + 5)
    assert groups.observe_tree(process)[100] == "root"


def test_final_verification_still_fails_closed_when_lock_stays_busy(tmp_path, monkeypatch):
    process, owner = _unadmitted_process(tmp_path, monkeypatch)
    monkeypatch.setattr(groups, "_process_snapshot", lambda: _snapshot())
    release, thread = _hold_custody_lock(owner)
    try:
        with pytest.raises(custody.CustodyError, match="acquiring custody lock"):
            groups.verify_tree_absent(process, deadline=time.monotonic() + 0.05)
    finally:
        release.set(); thread.join()
    assert process._astrid_tree_uncertain


linux_only = pytest.mark.linux_native


def _ready_owned_child(code):
    process = groups.popen_owned_group(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        _delegate_inventory=False,
    )
    try:
        assert select.select([process.stdout], [], [], 5)[0], "child readiness timed out"
        assert process.stdout.readline().strip() == b"READY"
    except BaseException:
        _close_owned_child(process)
        raise
    return process


def _close_owned_child(process):
    try:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
    finally:
        process._astrid_custody.release_pidfds()
        process.stdout.close()
        process.stderr.close()


@linux_only
def test_zombie_leader_with_live_thread_is_killed_and_reaped(monkeypatch):
    # SYS_exit ends just the calling task, unlike Python's process-wide exit.
    sys_exit = {"x86_64": 60, "aarch64": 93, "riscv64": 93, "i386": 1,
                "i686": 1, "armv7l": 1, "ppc64": 1, "ppc64le": 1, "s390x": 1}[platform.machine()]
    code = """
import ctypes, os, signal, threading, time
libc = ctypes.CDLL(None)
def worker():
    time.sleep(20)
    os._exit(0)
threading.Thread(target=worker).start()
def term(*_):
    libc.syscall(%d, 0)  # exit the leader task, leaving the worker alive
signal.signal(signal.SIGTERM, term)
print('READY', flush=True)
while True: time.sleep(.01)
""" % sys_exit
    process = _ready_owned_child(code)
    observed_states = []
    original_observe = groups.observe_tree
    def observe(*args, **kwargs):
        live = original_observe(*args, **kwargs)
        if process.pid not in live and process.poll() is None:
            tasks = Path(f"/proc/{process.pid}/task")
            observed_states.append({p.name: (p / "stat").read_text().rsplit(")", 1)[1].split()[0]
                                    for p in tasks.iterdir()})
        return live
    monkeypatch.setattr(groups, "observe_tree", observe)
    try:
        groups.terminate_tree(process, grace_seconds=.1, cleanup_deadline=time.monotonic() + 8)
        assert any(states.get(str(process.pid)) == "Z" and
                   any(tid != str(process.pid) and state not in {"Z", "X"}
                       for tid, state in states.items()) for states in observed_states)
        assert process.returncode == -signal.SIGKILL
        assert not Path(f"/proc/{process.pid}").exists()
        groups.verify_tree_absent(process)
        assert not getattr(process, "_astrid_tree_uncertain", None)
    finally:
        _close_owned_child(process)


@linux_only
@pytest.mark.parametrize("ignore_term,expected", [(False, -signal.SIGTERM), (True, -signal.SIGKILL)])
def test_real_original_root_term_and_kill_controls(monkeypatch, ignore_term, expected):
    setup = "signal.signal(signal.SIGTERM, signal.SIG_IGN);" if ignore_term else ""
    process = _ready_owned_child("import signal,time;" + setup + "print('READY',flush=True);time.sleep(20)")
    owner = process._astrid_custody
    original_signal = owner.signal
    signals = []
    def record_signal(pid, birth, signum, **kwargs):
        signals.append((pid, signum))
        return original_signal(pid, birth, signum, **kwargs)
    monkeypatch.setattr(owner, "signal", record_signal)
    try:
        groups.terminate_tree(process, grace_seconds=.1, cleanup_deadline=time.monotonic() + 8)
        assert process.returncode == expected
        assert signals == ([(process.pid, signal.SIGTERM), (process.pid, signal.SIGKILL)]
                           if ignore_term else [(process.pid, signal.SIGTERM)])
        assert not Path(f"/proc/{process.pid}").exists()
        groups.verify_tree_absent(process)
        assert not getattr(process, "_astrid_tree_uncertain", None)
    finally:
        _close_owned_child(process)


@linux_only
def test_real_cleanup_deadline_exhaustion_still_raises(monkeypatch):
    process = _ready_owned_child(
        "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
        "print('READY',flush=True);time.sleep(20)"
    )
    owner = process._astrid_custody
    original_signal = owner.signal
    signals = []
    def withhold_kill(pid, birth, signum, **kwargs):
        signals.append((pid, signum))
        if signum != signal.SIGKILL:
            return original_signal(pid, birth, signum, **kwargs)
    monkeypatch.setattr(owner, "signal", withhold_kill)
    deadline = time.monotonic() + .3
    try:
        with pytest.raises(groups.CleanupUncertainError, match="owned leader survived bounded termination"):
            groups.terminate_tree(process, grace_seconds=.03, cleanup_deadline=deadline)
        assert time.monotonic() >= deadline
        assert process.poll() is None
        assert (process.pid, signal.SIGTERM) in signals
        assert (process.pid, signal.SIGKILL) in signals
        assert process._astrid_tree_uncertain == "owned leader survived bounded termination"
    finally:
        _close_owned_child(process)


_BOUND_OWNERS: list = []


@pytest.fixture(autouse=True)
def _release_bound_sleeper_pidfds():
    """Each test kills and reaps its sleeper; release the pidfds its custody retained."""
    yield
    while _BOUND_OWNERS:
        _BOUND_OWNERS.pop().release_pidfds()


def _bound_sleeper():
    """A bound, once-observed child under real custody, as popen_owned_process leaves it."""
    owner = custody.ProcessCustody()
    _BOUND_OWNERS.append(owner)
    argv, _env = owner.prepare_launch([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    process = subprocess.Popen(argv, start_new_session=True)
    process._astrid_custody = owner
    process._astrid_process_group_id = process.pid
    owner.bind_launch(process)
    process._astrid_process_birth = owner._handles[process.pid][0]
    groups.observe_tree(process)
    return owner, process


def _exit_without_reaping(process):
    process.kill()
    os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)


@linux_only
@pytest.mark.parametrize("during", [False, True])
def test_native_reaped_root_between_census_reads_can_refresh(monkeypatch, during):
    from runtime_protocol import linux_process_binding as provider

    owner, process = _bound_sleeper()
    _exit_without_reaping(process)
    reads = []
    original = provider._census_pids
    snapshots = []
    original_snapshot = groups._linux_process_snapshot

    def snapshot():
        result = original_snapshot()
        snapshots.append(result)
        return result

    def read_pids(root):
        pids = original(root)
        reads.append(pids)
        if during and len(reads) == 1:
            assert process.pid in pids and process.returncode is None
            assert process.wait(timeout=5) == -signal.SIGKILL
        return pids

    try:
        if not during:
            assert process.wait(timeout=5) == -signal.SIGKILL
        monkeypatch.setattr(provider, "_census_pids", read_pids)
        monkeypatch.setattr(groups, "_linux_process_snapshot", snapshot)
        assert groups.observe_tree(process) == {}
        assert process.returncode == -signal.SIGKILL
        assert process.pid not in reads[-1]
        if during:
            assert len(reads) >= 2
            assert process.pid in snapshots[0].vanished
            assert process.pid not in snapshots[0].unknown
        assert owner._uncertain is None
        assert not getattr(process, "_astrid_tree_uncertain", None)
        groups.verify_tree_absent(process)
        assert (process.pid, process._astrid_process_birth) in owner._linux_final_dispositions
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)


@linux_only
def test_retained_pidfd_exit_proof_rejects_lost_or_substituted_descriptor():
    owner, process = _bound_sleeper()
    birth, descriptor = owner._handles[process.pid]
    try:
        os.close(descriptor)
        assert process.poll() is None
        assert not owner.retained_incarnation_exited(process.pid, birth)
        owner.release_pidfds(only_exited=True)
        assert owner._handles[process.pid][1] == descriptor

        replacement = os.open(os.devnull, os.O_RDONLY)
        if replacement != descriptor:
            os.dup2(replacement, descriptor)
            os.close(replacement)
        assert process.poll() is None
        assert not owner.retained_incarnation_exited(process.pid, birth)
        owner.release_pidfds(only_exited=True)
        assert owner._handles[process.pid][1] == descriptor
    finally:
        process.kill()
        process.wait()


@linux_only
def test_retained_pidfd_exit_proof_accepts_genuine_exit_and_terminal_release():
    owner, process = _bound_sleeper()
    birth = owner._handles[process.pid][0]
    try:
        assert not owner.retained_incarnation_exited(process.pid, birth)
        process.terminate()
        process.wait()
        assert owner.retained_incarnation_exited(process.pid, birth)
        owner.release_pidfds(only_exited=True)
        assert owner._handles[process.pid][1] is custody._PIDFD_RELEASED
        assert owner.retained_incarnation_exited(process.pid, birth)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


@linux_only
@pytest.mark.parametrize("duplicate_original", [False, True])
@pytest.mark.parametrize("fault", ["live", "closed", "ordinary", "other-live", "other-exited"])
def test_pidfd_kernel_watch_refuses_descriptor_faults_with_shared_metadata(monkeypatch, duplicate_original, fault):
    # Model the pre-pidfs shared inode from binding onward. All descriptor,
    # process-lifetime and readiness operations remain real kernel operations.
    shared = os.stat(os.devnull)
    monkeypatch.setattr(os, "fstat", lambda _: shared)
    owner, process = _bound_sleeper()
    birth, descriptor = owner._handles[process.pid]
    duplicate = os.dup(descriptor) if duplicate_original else None
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    replacement = os.pidfd_open(other.pid)
    try:
        assert os.fstat(descriptor) == os.fstat(replacement)
        assert os.readlink(f"/proc/self/fd/{descriptor}") == os.readlink(f"/proc/self/fd/{replacement}")
        if fault == "closed":
            os.close(descriptor)
        elif fault == "ordinary":
            with open(os.devnull, "rb") as ordinary:
                os.dup2(ordinary.fileno(), descriptor)
        elif fault.startswith("other-"):
            if fault == "other-exited":
                other.kill()
                other.wait()
            os.dup2(replacement, descriptor)
            if fault == "other-exited":
                poller = select.poll()
                poller.register(descriptor, select.POLLIN)
                assert poller.poll(0) == [(descriptor, select.POLLIN | select.POLLHUP)]
        assert process.poll() is None
        assert not owner.retained_incarnation_exited(process.pid, birth)
        assert not owner.retained_incarnation_exited(process.pid, birth + "-wrong")
        assert not owner.retained_incarnation_exited(-1, birth)
        owner.release_pidfds(only_exited=True)
        assert owner._handles[process.pid] == (birth, descriptor)
        assert process.pid not in owner._pidfd_terminal_births
        snapshot = groups._process_snapshot()
        snapshot[process.pid] = groups._ProcessInfo(process.pid, 1, process.pid, birth + "-reused")
        monkeypatch.setattr(groups, "_process_snapshot", lambda: snapshot)
        with pytest.raises(groups.CleanupUncertainError, match="identity was reused"):
            groups.observe_tree(process)
        owner.release_pidfds()
        assert not owner.retained_incarnation_exited(process.pid, birth)
        assert not owner._pidfd_exit_proofs
    finally:
        process.kill()
        process.wait()
        other.kill()
        other.wait()
        os.close(replacement)
        if duplicate is not None:
            os.close(duplicate)


@linux_only
@pytest.mark.parametrize("during_poll", [False, True])
def test_pidfd_watch_rejects_substitution_even_when_original_watch_is_ready(monkeypatch, during_poll):
    owner, process = _bound_sleeper()
    birth, descriptor = owner._handles[process.pid]
    duplicate = os.dup(descriptor)  # Keep the old watch alive after dup2.
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    replacement = os.pidfd_open(other.pid)
    proof = owner._pidfd_exit_proofs[process.pid]
    watch = proof._watch
    try:
        process.kill()
        process.wait()
        assert watch.poll(0) == [(descriptor, select.EPOLLIN | select.EPOLLHUP)]
        if during_poll:
            def substitute(timeout):
                events = watch.poll(timeout)
                os.dup2(replacement, descriptor)
                return events
            monkeypatch.setattr(proof, "_watch", SimpleNamespace(
                modify=watch.modify, poll=substitute, close=watch.close))
        else:
            os.dup2(replacement, descriptor)
        assert not owner.retained_incarnation_exited(process.pid, birth)
        owner.release_pidfds(only_exited=True)
        assert owner._handles[process.pid] == (birth, descriptor)
        assert process.pid not in owner._pidfd_terminal_births
    finally:
        other.kill()
        other.wait()
        os.close(replacement)
        os.close(duplicate)


@linux_only
def test_pidfd_watch_unavailable_cannot_prove_exit(monkeypatch):
    def unavailable():
        raise OSError("epoll unavailable")
    monkeypatch.setattr(select, "epoll", unavailable)
    owner, process = _bound_sleeper()
    birth, descriptor = owner._handles[process.pid]
    process.kill()
    process.wait()
    assert not owner.retained_incarnation_exited(process.pid, birth)
    owner.release_pidfds(only_exited=True)
    assert owner._handles[process.pid] == (birth, descriptor)
    assert not owner._pidfd_terminal_births


@linux_only
@pytest.mark.parametrize("event", [select.POLLERR, select.POLLHUP,
                                  select.POLLIN | select.POLLERR, "wrong-fd", "duplicate", "empty", "error"])
def test_pidfd_watch_refuses_errors_and_malformed_events(monkeypatch, event):
    owner, process = _bound_sleeper()
    birth, descriptor = owner._handles[process.pid]
    process.kill()
    process.wait()
    proof = owner._pidfd_exit_proofs[process.pid]
    watch = proof._watch
    def poll(_):
        if event == "error":
            raise OSError("epoll wait failed")
        if event == "empty":
            return []
        if event == "wrong-fd":
            return [(descriptor + 100, select.EPOLLIN)]
        if event == "duplicate":
            return [(descriptor, select.EPOLLIN)] * 2
        return [(descriptor, event)]
    monkeypatch.setattr(proof, "_watch", SimpleNamespace(modify=watch.modify, poll=poll, close=watch.close))
    assert not owner.retained_incarnation_exited(process.pid, birth)
    owner.release_pidfds(only_exited=True)
    assert owner._handles[process.pid] == (birth, descriptor)
    assert not owner._pidfd_terminal_births


@linux_only
def test_pidfd_watch_closes_with_custody_and_on_failed_capture():
    owner, process = _bound_sleeper()
    birth, descriptor = owner._handles[process.pid]
    proof = owner._pidfd_exit_proofs[process.pid]
    watch = proof._watch
    assert not os.get_inheritable(watch.fileno())
    assert not os.get_inheritable(descriptor)
    process.kill()
    process.wait()
    owner.release_pidfds(only_exited=True)
    assert watch.closed and proof._watch is None
    assert owner.retained_incarnation_exited(process.pid, birth)
    with pytest.raises(OSError):
        os.fstat(descriptor)
    before = set(os.listdir("/proc/self/fd"))
    with open(os.devnull, "rb") as ordinary:
        unavailable = groups._PidfdExitProof(ordinary.fileno())
        assert unavailable._watch is None and not unavailable.exited(ordinary.fileno())
    assert set(os.listdir("/proc/self/fd")) == before


@linux_only
@pytest.mark.parametrize("released", [False, True])
def test_exact_exited_descendant_allows_reused_pid_cleanup_without_adoption(monkeypatch, released):
    owner, process = _bound_sleeper()
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        birth = groups.process_birth_identity(child.pid)
        owner.register(child.pid, birth)
        process._astrid_tree_members[child.pid] = birth
        _exit_without_reaping(child)
        assert owner.retained_incarnation_exited(child.pid, birth)
        child.wait()
        assert owner.retained_incarnation_exited(child.pid, birth)
        if released:
            owner.release_pidfds(only_exited=True)
            assert owner._handles[child.pid][1] is custody._PIDFD_RELEASED
        assert owner.retained_incarnation_exited(child.pid, birth)
        assert not owner.retained_incarnation_exited(child.pid, birth + "-wrong")
        snapshot = groups._process_snapshot()
        replacement = child.pid
        descendant = max(snapshot) + 1000
        snapshot[replacement] = groups._ProcessInfo(replacement, 1, replacement, birth + "-reused")
        snapshot[descendant] = groups._ProcessInfo(descendant, replacement, replacement, "unowned")
        monkeypatch.setattr(groups, "_process_snapshot", lambda: snapshot)
        assert groups.observe_tree(process) == {process.pid: process._astrid_process_birth}
        assert descendant not in process._astrid_tree_members
        process.kill()
        process.wait()
        del snapshot[process.pid]
        groups.verify_tree_absent(process)
        assert owner.retained_incarnation_exited(child.pid, birth) is released
        assert not owner._pidfd_exit_proofs
        assert not hasattr(process, "_astrid_tree_uncertain")
    finally:
        process.kill()
        process.wait()
        child.kill()
        child.wait()


@linux_only
def test_census_witnesses_an_unreaped_zombie_without_listing_it_live():
    owner, process = _bound_sleeper()
    try:
        birth = owner._handles[process.pid][0]
        _exit_without_reaping(process)
        census = groups._process_snapshot()
        assert process.pid not in census
        assert census.exited[process.pid] == birth
    finally:
        process.kill()
        process.wait()


@linux_only
def test_first_observer_census_accepts_a_launch_with_zombie_witness():
    owner, process = _bound_sleeper()
    try:
        _exit_without_reaping(process)
        owner.start_observer()  # exited after ancestry capture; same-census zombie of the bound birth
        assert owner._uncertain is None
    finally:
        process.wait()


@linux_only
def test_first_observer_census_still_fails_closed_without_witness():
    owner, process = _bound_sleeper()
    process.kill()
    process.wait()  # reaped: absent, and no zombie row proves the exit
    with pytest.raises(custody.CustodyError, match="observer census is unresolved") as raised:
        owner.start_observer()
    assert "omitted the suspended launch" in str(raised.value.__cause__)


@linux_only
def test_zombie_witness_requires_the_exact_bound_incarnation():
    owner, process = _bound_sleeper()
    try:
        _exit_without_reaping(process)
        groups._observe_tree(process)
        birth = owner._handles[process.pid][0]
        assert groups.launch_exit_witnessed(process, birth)
        assert not groups.launch_exit_witnessed(process, birth + "0")
        assert not groups.launch_exit_witnessed(process, "")
    finally:
        process.wait()


def test_instantly_exiting_launches_are_a_known_outcome_not_a_custody_error(monkeypatch):
    # Leader exit and global descendant absence are separate facts. Supply
    # explicitly resolved coverage for this launch/exit witness, while keeping
    # real kernel identity, custody binding, wait status and final verification.
    launched = []
    original_bind = custody.ProcessCustody.bind_launch

    def bind(owner, process, *args, **kwargs):
        result = original_bind(owner, process, *args, **kwargs)
        launched.append(process)
        return result

    def resolved_census():
        snapshot = groups._Census()
        for pid in (os.getpid(), *(process.pid for process in launched)):
            identity = groups.platform.process_identity(pid)
            if identity is not None:
                snapshot[pid] = groups._ProcessInfo(
                    pid, identity["parent_pid"], identity["process_group"], identity["birth_id"],
                    uid=identity["uid"], session=identity["session_id"],
                )
            elif (birth := groups._zombie_birth_identity(pid)):
                snapshot.exited[pid] = birth
        return snapshot

    if sys.platform.startswith("linux"):
        monkeypatch.setattr(custody.ProcessCustody, "bind_launch", bind)
        monkeypatch.setattr(groups, "_process_snapshot", resolved_census)
    for _ in range(40):
        process = groups.popen_owned_process(["/bin/sh", "-c", "exit 97"], stdout=subprocess.DEVNULL)
        try:
            assert process.wait(timeout=10) == 97
            assert groups._observation_exit_proven(process, process.pid, process._astrid_process_birth)
            groups.terminate_group(process)
        finally:
            groups.release_group(process)
            launched.clear()


@linux_only
def test_real_unknown_row_refuses_even_after_retained_leader_exit(monkeypatch):
    from runtime_protocol import linux_process_binding as provider

    owner, process = _bound_sleeper()
    opaque = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    read = provider._read_census_record

    def unavailable(root, pid, boot):
        if pid == opaque.pid:
            raise OSError("unclassified live row")
        return read(root, pid, boot)

    try:
        process.kill()
        assert process.wait(timeout=5) == -signal.SIGKILL
        monkeypatch.setattr(provider, "_read_census_record", unavailable)
        snapshot = groups._process_snapshot()
        assert snapshot.unknown[opaque.pid] == "unclassified live row"
        assert opaque.pid not in snapshot.topology
        assert not groups._tree_census_complete(process, snapshot)
        with pytest.raises(groups.CleanupUncertainError, match="incomplete census"):
            groups.verify_tree_absent(process)
    finally:
        opaque.kill()
        opaque.wait(timeout=5)
        owner.release_pidfds()


def test_held_child_birth_identity_names_an_exited_unreaped_child(monkeypatch):
    monkeypatch.setattr(groups.sys, "platform", "linux")
    monkeypatch.setattr(groups, "process_birth_identity", lambda *_: "")
    monkeypatch.setattr(groups, "_zombie_birth_identity", lambda *_: "boot:123")
    assert groups.held_child_birth_identity(7) == "boot:123"
    monkeypatch.setattr(groups, "_zombie_birth_identity", lambda *_: "")
    assert groups.held_child_birth_identity(7) == ""


@linux_only
def test_native_wait_reaps_owned_zombie_before_bounded_census_refresh(monkeypatch):
    owner, process = _bound_sleeper()
    birth = process._astrid_process_birth
    clock = owner._linux_birth_clocks[(process.pid, birth)]
    observer = groups.scoped_linux_identity(os.getpid())
    assert observer is not None and clock is not None
    row = groups._ProcessInfo(observer["pid"], observer["parent_pid"], observer["process_group"],
                              observer["birth_id"], uid=observer["uid"], session=observer["session_id"])
    samples = [groups._Census({row.pid: row}) for _ in range(4)]
    for sample in samples:
        sample.topology_clock = dict(clock)
        sample.topology_scope = {"boot_id": clock["boot_id"], "pidns_inode": clock["pidns_inode"]}
    initial = samples[0]
    initial.status = "partial"
    initial.unknown[process.pid] = "Linux process incarnation or topology changed across census"
    reads = []

    def snapshot():
        reads.append(True)
        return samples[len(reads) - 1]

    try:
        _exit_without_reaping(process)
        assert process.returncode is None
        assert groups._zombie_birth_identity(process.pid) == birth
        monkeypatch.setattr(groups, "_process_snapshot", snapshot)
        assert groups.observe_tree(process) == {}
        groups.verify_tree_absent(process)
        assert process.returncode == -signal.SIGKILL
        assert len(reads) == 4
        assert (process.pid, birth) in owner._linux_final_dispositions
        assert process.pid in initial.unknown and initial.status == "partial"
        assert not groups._census_complete(initial)
    finally:
        if process.poll() is None:
            process.kill()
        process.wait(timeout=5)
