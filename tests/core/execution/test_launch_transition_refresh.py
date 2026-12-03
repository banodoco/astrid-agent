"""A bound unreaped launch transition permits one new ordinary census."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from copy import deepcopy

import pytest

from astrid.core.execution import custody_broker as custody
from astrid.core.execution import process_group as groups

pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='Linux launch transition')
BIRTH_FOR_TEST = 'proc-start-ticks:300;boot:unrelated;pidns:42'


@pytest.fixture
def transition(monkeypatch):
    owner = custody.ProcessCustody()
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)
    process._astrid_custody = owner
    process._astrid_process_group_id = process.pid
    try:
        owner.bind_launch(process)
        birth = owner._handles[process.pid][0]
        process._astrid_process_birth = birth
        clock = owner._linux_birth_clocks[(process.pid, birth)]
        process.kill()
        os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
        observer = groups.scoped_linux_identity(os.getpid())
        first = groups._Census({os.getpid(): groups._ProcessInfo(
            os.getpid(), observer['parent_pid'], observer['process_group'], observer['birth_id'],
            uid=observer['uid'], session=observer['session_id'])})
        first.topology_clock = dict(clock)
        first.topology_scope = {'boot_id': clock['boot_id'], 'pidns_inode': clock['pidns_inode']}
        fresh = deepcopy(first)
        fresh.exited[process.pid] = birth
        fresh.topology[process.pid] = {
            'pid': process.pid, 'parent_pid': os.getpid(), 'process_group': process.pid,
            'session_id': process.pid, 'start_ticks': groups.linux_birth_scope(birth)[0], 'kind': 'exited'}
        first.status = 'partial'
        first.failure = 'launch transition'
        first.unknown[process.pid] = 'Linux process incarnation or topology changed across census'
        calls = []

        def snapshot():
            calls.append(None)
            return first if len(calls) == 1 else fresh

        monkeypatch.setattr(groups, '_process_snapshot', snapshot)
        yield owner, process, first, fresh, calls
    finally:
        process.kill()
        process.wait()
        for proof in owner._pidfd_exit_proofs.values():
            proof.close()
        for _, handle in owner._handles.values():
            if type(handle) is int:
                try:
                    os.close(handle)
                except OSError:
                    pass


@pytest.mark.parametrize("already_observed", [False, True])
def test_launch_transition_refresh_observes_exact_zombie_without_reaping(transition, already_observed):
    owner, process, first, fresh, calls = transition
    if already_observed:
        process._astrid_tree_members = {process.pid: owner._handles[process.pid][0]}
    assert groups.observe_tree(process) == {}
    assert len(calls) == 2
    assert first.unknown == {process.pid: 'Linux process incarnation or topology changed across census'}
    assert not first.exited and not first.topology
    assert groups.launch_exit_witnessed(process, owner._handles[process.pid][0])
    assert process.returncode is None
    assert os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT).si_pid == process.pid


@pytest.mark.parametrize('fault', ['repeat', 'other-unknown', 'unverified', 'no-proof', 'wrong-birth',
                                   'clock', 'topology', 'prior-descendant', 'first-private',
                                   'first-child-topology', 'fresh-unknown', 'fresh-private',
                                   'fresh-absent', 'fresh-wrong-birth', 'expired'])
def test_launch_transition_refresh_keeps_refusal_obligations(transition, monkeypatch, fault):
    owner, process, first, fresh, calls = transition
    if fault == 'repeat':
        fresh.status, fresh.failure = first.status, first.failure
        fresh.unknown = dict(first.unknown)
        fresh.exited.clear()
        fresh.topology.clear()
    elif fault == 'other-unknown':
        first.unknown[300] = 'truly unclassified'
    elif fault == 'unverified':
        first.unverified_parents = frozenset({process.pid})
    elif fault == 'no-proof':
        owner._pidfd_exit_proofs[process.pid].close()
    elif fault == 'wrong-birth':
        process._astrid_process_birth += '0'
    elif fault == 'clock':
        first.topology_clock['time_ns_inode'] += 1
    elif fault == 'topology':
        first.topology[process.pid] = dict(fresh.topology[process.pid])
    elif fault == 'prior-descendant':
        process._astrid_tree_members = {process.pid: owner._handles[process.pid][0], 300: BIRTH_FOR_TEST}
    elif fault == 'first-private':
        first[300] = groups._ProcessInfo(300, 1, process.pid, BIRTH_FOR_TEST, uid=os.getuid(), session=process.pid)
    elif fault == 'first-child-topology':
        first.topology[300] = {'pid': 300, 'parent_pid': process.pid, 'process_group': 300,
                               'session_id': 300, 'start_ticks': '300', 'kind': 'exited'}
    elif fault == 'fresh-wrong-birth':
        fresh.exited[process.pid] += '0'
    elif fault == 'fresh-unknown':
        fresh.unknown[300] = 'truly unclassified'
        fresh.status, fresh.failure = 'partial', 'fresh unknown'
    elif fault == 'fresh-absent':
        fresh.exited.clear()
        fresh.topology.clear()
    elif fault == 'fresh-private':
        birth = owner._handles[process.pid][0]
        fresh[300] = groups._ProcessInfo(300, process.pid, process.pid, birth, uid=os.getuid(), session=process.pid)
    with pytest.raises(custody.CustodyError):
        groups.observe_tree(process, deadline=time.monotonic() - 1 if fault == 'expired' else None)
    assert len(calls) == (2 if fault in {'repeat', 'fresh-unknown', 'fresh-private', 'fresh-absent', 'fresh-wrong-birth'} else 1)

def test_refresh_does_not_accept_missing_zombie_after_prior_observation(transition):
    owner, process, first, fresh, calls = transition
    process._astrid_tree_members = {process.pid: owner._handles[process.pid][0]}
    fresh.exited.clear()
    fresh.topology.clear()
    with pytest.raises(custody.CustodyError, match="fresh exact zombie witness"):
        groups.observe_tree(process)
    assert len(calls) == 2
    assert process.returncode is None
    assert not groups.launch_exit_witnessed(process, owner._handles[process.pid][0])


def test_refresh_honors_deadline_consumed_by_fresh_census(transition, monkeypatch):
    owner, process, first, fresh, calls = transition
    clock = [0.0]
    monkeypatch.setattr(groups.time, "monotonic", lambda: clock[0])
    def snapshot():
        calls.append(None)
        if len(calls) == 1:
            return first
        clock[0] = 2.0
        return fresh
    monkeypatch.setattr(groups, "_process_snapshot", snapshot)
    with pytest.raises(custody.CustodyError, match="fresh exact zombie witness"):
        groups.observe_tree(process, deadline=1.0)
    assert len(calls) == 2
    assert process.returncode is None


def test_linux_launch_uses_observer_initial_census_without_duplicate_scan(monkeypatch):
    # The observer's initial readiness is still mandatory. Count calls on
    # their actual threads; a caller-side extra scan is the old latency cost.
    import threading
    original = groups.observe_tree
    caller = threading.current_thread()
    reads, launched = [], []
    original_bind = custody.ProcessCustody.bind_launch

    def bind(owner, process, **kwargs):
        result = original_bind(owner, process, **kwargs)
        launched.append(process)
        return result

    def census():
        # Use real native identities for the exact no-fork fixture, as in the
        # existing instantly-exiting launch control. Isolate census count
        # from unrelated hosted PID churn, not from ownership or wait checks.
        result = groups._Census()
        for pid in (os.getpid(), *(p.pid for p in launched)):
            row = groups.scoped_linux_identity(pid)
            if row is not None:
                result[pid] = groups._ProcessInfo(pid, row["parent_pid"], row["process_group"],
                                                  row["birth_id"], uid=row["uid"], session=row["session_id"])
            elif birth := groups._zombie_birth_identity(pid):
                result.exited[pid] = birth
        return result

    def observe(process, **kwargs):
        reads.append(threading.current_thread())
        return original(process, **kwargs)

    monkeypatch.setattr(custody.ProcessCustody, "bind_launch", bind)
    monkeypatch.setattr(groups, "_process_snapshot", census)
    monkeypatch.setattr(groups, "observe_tree", observe)
    process = groups.popen_owned_group(
        [sys.executable, "-c", "import sys; sys.stdin.read()"],
        stdin=subprocess.PIPE, _delegate_inventory=False)
    try:
        assert reads and caller not in reads
        assert process._astrid_live_root_observed
        assert process._astrid_custody._uncertain is None
        assert process.poll() is None
    finally:
        process.stdin.close()
        process.wait(timeout=5)
        groups.terminate_tree(process)


@pytest.mark.parametrize("fault", ["none", "second-unknown", "final-unknown", "final-private"])
def test_reaped_root_cleanup_keeps_both_final_observations(transition, monkeypatch, fault):
    owner, process, first, fresh, calls = transition
    birth = owner._handles[process.pid][0]
    process._astrid_tree_members = {process.pid: birth}
    process.wait(timeout=5)
    assert owner.retained_incarnation_exited(process.pid, birth)
    fresh.exited.clear()
    fresh.topology.clear()
    samples = [deepcopy(fresh) for _ in range(3)]
    if fault.endswith("unknown"):
        sample = samples[1 if fault == "second-unknown" else 2]
        sample.status = "partial"
        sample.unknown[300] = "truly unclassified"
    elif fault == "final-private":
        samples[2][300] = groups._ProcessInfo(300, 1, process.pid, BIRTH_FOR_TEST,
                                              uid=os.getuid(), session=process.pid)
    def sample():
        calls.append(None)
        return samples[len(calls) - 1]
    monkeypatch.setattr(groups, "_process_snapshot", sample)
    monkeypatch.setattr(groups, "_signal_valid_tree_members", lambda *_a, **_kw: pytest.fail("unnecessary escalation"))
    if fault == "none":
        groups._terminate_tree(process, grace_seconds=0, cleanup_deadline=time.monotonic() + 5)
        assert len(calls) == 3
        assert (process.pid, birth) in owner._linux_final_dispositions
    else:
        with pytest.raises(custody.CustodyError):
            groups._terminate_tree(process, grace_seconds=0, cleanup_deadline=time.monotonic() + 5)
        assert len(calls) == (2 if fault == "second-unknown" else 3)
        assert not owner._linux_final_dispositions


@pytest.mark.parametrize("fault", [None, "unretained", "first-child-edge", "fresh-child-birth",
                                   "fresh-root-birth", "fresh-child-session", "fresh-clock"])
def test_retained_child_reparenting_needs_both_incarnations(transition, fault):
    owner, process, first, fresh, calls = transition
    root = process.pid
    birth = process._astrid_process_birth
    child = max(root, os.getpid()) + 10000
    child_birth = birth.replace("ticks:", "ticks:1")
    child_fd = os.dup(owner._handles[root][1])
    owner._handles[child] = (child_birth, child_fd)
    owner._linux_birth_clocks[(child, child_birth)] = first.topology_clock
    process._astrid_tree_members = {root: birth, child: child_birth}
    process._astrid_live_root_observed = True
    first.unknown[child] = first.unknown[root]
    fresh[child] = groups._ProcessInfo(child, 1, root, child_birth if fault != "fresh-child-birth" else birth,
                                       uid=os.getuid(), session=1 if fault == "fresh-child-session" else root)
    if fault == "unretained":
        del owner._handles[child]
        os.close(child_fd)
    if fault == "first-child-edge":
        first[child + 1] = groups._ProcessInfo(child + 1, child, root, child_birth, uid=os.getuid(), session=root)
    if fault == "fresh-root-birth":
        fresh.exited[root] = child_birth
    if fault == "fresh-clock":
        fresh.topology_clock["time_ns_inode"] += 1
    # Consume the first census via the same call sequence as the observer.
    assert groups._process_snapshot() is first
    if fault is None:
        assert groups._refresh_retained_reparenting(process, first, None) is fresh
    elif fault.startswith("fresh-"):
        with pytest.raises(custody.CustodyError, match="fresh exact census"):
            groups._refresh_retained_reparenting(process, first, None)
    else:
        assert groups._refresh_retained_reparenting(process, first, None) is first
    assert len(calls) == (1 if fault in ("unretained", "first-child-edge") else 2)
    assert process.returncode is None


@pytest.mark.parametrize("fault", ["none", "absent", "wrong-birth", "private", "unknown"])
def test_first_observer_keeps_exact_closing_zombie_after_validated_reconciliation(
        transition, monkeypatch, fault):
    owner, process, first, fresh, calls = transition
    root = process.pid
    birth = owner._handles[root][0]
    # Get the exact exit witness from Runtime while the original Linux child
    # remains unreaped. The opening sample models the previously live root
    # and a child that exits before its admission can bind.
    native = groups.process_binding.census(include_topology=True)
    assert native.exited[root] == birth
    first.status, first.failure = "complete", None
    first.unknown.clear()
    first[root] = groups._ProcessInfo(root, os.getpid(), root, birth, uid=os.getuid(), session=root)
    child = 2**30
    child_birth = birth.replace("proc-start-ticks:", "proc-start-ticks:1", 1)
    first[child] = groups._ProcessInfo(child, root, root, child_birth, uid=os.getuid(), session=root)
    monkeypatch.setattr(groups, "_linux_parent_edge", lambda *_a, **_k: False)
    monkeypatch.setattr(owner, "_linux_terminal_candidate", lambda *_a, **_k: {
        "pid": child, "birth_id": child_birth, "parent_pid": root, "parent_birth": birth,
        "replacement_birth": None, "witness": "exact-zombie", "capability": "NONE", "subtree": "UNPROVED",
    })
    fresh.exited[root] = native.exited[root]
    if fault == "absent":
        fresh.exited.clear()
        fresh.topology.clear()
    elif fault == "wrong-birth":
        fresh.exited[root] = child_birth
    elif fault == "private":
        fresh[child + 1] = groups._ProcessInfo(child + 1, 1, root, child_birth, uid=os.getuid(), session=root)
    elif fault == "unknown":
        fresh.status, fresh.failure = "partial", "opaque"
        fresh.unknown[child + 1] = "opaque"
    if fault == "none":
        owner.start_observer()
    else:
        with pytest.raises(custody.CustodyError):
            owner.start_observer()
    assert len(calls) == 2
    assert owner._launch_exit_witnessed() is (fault == "none")
    assert process.returncode is None
    assert os.waitid(os.P_PID, root, os.WEXITED | os.WNOWAIT).si_pid == root
