"""Scope retirement keeps the original Linux group authority through stop."""
from __future__ import annotations

import gc
import os
import signal
import subprocess
import sys
import weakref
from concurrent.futures import ThreadPoolExecutor

import pytest
from runtime_protocol import platform

from astrid.core.execution import task_scope

pytestmark = [pytest.mark.posix_native,
              pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux wait ownership")]


def launch():
    return task_scope.spawn([sys.executable, "-c", "import sys;sys.stdin.read();sys.exit(97)"],
                            stdin=subprocess.PIPE)


def finish(process):
    if process.stdin is not None:
        process.stdin.close()
    task_scope.stop(process, 0.1)


def test_scope_wait_reports_exit_and_only_stop_reaps_original_kernel_child():
    process = launch()
    duplicate = os.dup(process._astrid_scope_anchor.fd)
    try:
        process.stdin.close()
        assert process.wait(timeout=5) == 97
        assert process.poll() == 97
        observed = os.waitid(os.P_PIDFD, duplicate, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        assert observed.si_pid == process.pid and observed.si_status == 97
        assert task_scope.stop(process, 0.1).status == "settled"
        assert process._astrid_scope_anchor.fd is None
        with pytest.raises(ChildProcessError):
            os.waitid(os.P_PIDFD, duplicate, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        assert process.wait(timeout=0) == 97
        assert task_scope.stop(process, 0).status == "settled"
    finally:
        finish(process)
        os.close(duplicate)


def test_scope_wait_timeout_keeps_a_live_original_anchor():
    process = launch()
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=0.01)
        assert process.poll() is None
        anchor = process._astrid_scope_anchor
        assert os.waitid(os.P_PIDFD, anchor.fd, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None
        assert anchor.returncode is None
    finally:
        finish(process)


def test_concurrent_scope_waiters_observe_one_exit_without_consuming_the_anchor():
    process = launch()
    try:
        with ThreadPoolExecutor(max_workers=3) as pool:
            waits = [pool.submit(process.wait, timeout=5) for _ in range(3)]
            process.stdin.close()
            assert [future.result(timeout=5) for future in waits] == [97, 97, 97]
        anchor = process._astrid_scope_anchor
        assert anchor._waitpid_lock is process._waitpid_lock
        assert anchor.returncode is None
        assert os.waitid(os.P_PIDFD, anchor.fd, os.WEXITED | os.WNOWAIT).si_status == 97
        assert task_scope.stop(process, 0.1).status == "settled"
    finally:
        finish(process)


def test_scope_stop_and_caller_wait_share_the_same_native_wait_owner():
    process = launch()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            waiting = pool.submit(process.wait, timeout=5)
            assert task_scope.stop(process, 0.1).status == "settled"
            assert waiting.result(timeout=5) == -signal.SIGTERM
        assert process._astrid_scope_anchor.fd is None
    finally:
        finish(process)


def test_external_reap_cannot_authorize_signalling_a_replacement_numeric_group(monkeypatch):
    process = launch()
    anchor = process._astrid_scope_anchor
    try:
        process.stdin.close()
        assert process.wait(timeout=5) == 97
        assert os.waitid(os.P_PIDFD, anchor.fd, os.WEXITED).si_status == 97
        signals = []
        monkeypatch.setattr(platform, "signal_tree", lambda *args: signals.append(args))
        with pytest.raises(ChildProcessError):
            anchor.signal(signal.SIGKILL)
        assert not signals
        assert task_scope.stop(process, 0).status == "unresolved"
        assert not signals
    finally:
        if anchor.fd is not None:
            os.close(anchor.fd)
            anchor.fd = None


def test_discarded_exited_scope_retires_its_kernel_wait_and_descriptor():
    process = launch()
    duplicate = os.dup(process._astrid_scope_anchor.fd)
    process.stdin.close()
    assert process.wait(timeout=5) == 97
    reference = weakref.ref(process)
    del process
    gc.collect()
    try:
        assert reference() is None
        with pytest.raises(ChildProcessError):
            os.waitid(os.P_PIDFD, duplicate, os.WEXITED | os.WNOHANG | os.WNOWAIT)
    finally:
        try:
            os.waitid(os.P_PIDFD, duplicate, os.WEXITED | os.WNOHANG)
        except ChildProcessError:
            pass
        os.close(duplicate)


def test_scope_anchor_binding_failure_stops_and_reaps_the_original_child(monkeypatch):
    children = []
    original = platform.spawn_tree
    def record(*args, **kwargs):
        process = original(*args, **kwargs)
        children.append(process)
        return process
    monkeypatch.setattr(platform, "spawn_tree", record)
    monkeypatch.setattr(platform, "pidfd_open", lambda *_: (_ for _ in ()).throw(OSError("binding denied")))
    with pytest.raises(OSError, match="binding denied"):
        task_scope.spawn([sys.executable, "-c", "import time;time.sleep(60)"])
    assert len(children) == 1 and children[0].returncode == -signal.SIGKILL


def test_scope_anchor_refuses_a_changed_birth_around_native_binding(monkeypatch):
    from astrid.core.execution import process_group

    births = iter(("proc-start-ticks:1;boot:boot;pidns:1", "proc-start-ticks:2;boot:boot;pidns:1"))
    monkeypatch.setattr(process_group, "held_child_birth_identity", lambda _: next(births))
    process = None
    try:
        with pytest.raises(OSError, match="original child identity changed"):
            process = task_scope.spawn([sys.executable, "-c", "import time;time.sleep(60)"])
    finally:
        if process is not None:
            finish(process)


def test_helper_forking_after_caller_wait_is_still_in_the_held_group():
    helper_code = ("import subprocess,sys,time;sys.stdin.readline();"
                   "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
                   "print(c.pid,flush=True);time.sleep(60)")
    code = ("import subprocess,sys;"
            f"c=subprocess.Popen([sys.executable,'-c',{helper_code!r}]);"
            "print(c.pid,flush=True)")
    process = task_scope.spawn([sys.executable, "-c", code], stdin=subprocess.PIPE,
                               stdout=subprocess.PIPE, text=True)
    children = []
    try:
        children.append(int(process.stdout.readline()))
        assert process.wait(timeout=5) == 0
        process.stdin.write("fork\n")
        process.stdin.flush()
        children.append(int(process.stdout.readline()))
        assert all(platform.process_identity(pid) is not None for pid in children)
        assert task_scope.stop(process, 0.1).status == "settled"
        assert all(platform.process_identity(pid) is None for pid in children)
    finally:
        anchor = process._astrid_scope_anchor
        if anchor.fd is not None:
            anchor.signal(signal.SIGKILL)
        task_scope.stop(process, 0.1)
        process.stdin.close()
        process.stdout.close()
