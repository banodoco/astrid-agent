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
