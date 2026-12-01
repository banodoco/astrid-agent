"""Agent retained-handle callers work when Linux Python omits pidfd wrappers."""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from runtime_protocol import platform

from astrid.core.execution import custody_broker as custody
from astrid.core.execution import process_group as groups


@pytest.fixture
def without_stdlib_pidfds(monkeypatch):
    monkeypatch.delattr(os, "pidfd_open", raising=False)
    monkeypatch.delattr(signal, "pidfd_send_signal", raising=False)
    assert not hasattr(os, "pidfd_open")
    assert not hasattr(signal, "pidfd_send_signal")


@pytest.fixture
def runtime_pidfd_provider(without_stdlib_pidfds, monkeypatch):
    monkeypatch.setattr(custody.sys, "platform", "linux")
    provider = SimpleNamespace(pidfd_open=Mock(return_value=73), pidfd_send_signal=Mock())
    monkeypatch.setattr(platform, "pidfd_open", provider.pidfd_open)
    monkeypatch.setattr(platform, "pidfd_send_signal", provider.pidfd_send_signal)
    monkeypatch.setattr(os, "kill", lambda *_: pytest.fail("numeric PID fallback"))
    monkeypatch.setattr(os, "killpg", lambda *_: pytest.fail("numeric process-group fallback"), raising=False)
    monkeypatch.setattr(custody, "process_control_report", lambda: {"ok": True, "pidfd": "available"})
    return provider


@pytest.fixture
def sandbox_mode(monkeypatch):
    """Sandbox process control with pidfd_open answering ENOSYS, as in OpenShell."""
    monkeypatch.setattr(platform, "_process_control", "sandbox")
    monkeypatch.setattr(platform, "_fallbacks_noted", set())

    def enosys(*_args):
        raise OSError(errno.ENOSYS, "pidfd_open failed: Function not implemented")

    monkeypatch.setattr(platform, "pidfd_open", enosys)
    monkeypatch.setattr(platform, "pidfd_send_signal", lambda *_: pytest.fail("pidfd signal without a pidfd"))
    monkeypatch.setattr(custody, "process_control_report", lambda: {"ok": True, "signalling": "pid-with-start-time-check"})


@pytest.mark.parametrize("reason", [None, "Runtime cannot stop processes safely here (pidfd: enosys, ...); install with --sandbox"])
def test_custody_launch_refuses_when_the_probe_cannot_signal(tmp_path, monkeypatch, runtime_pidfd_provider, reason):
    report = {"ok": False, "pidfd": "enosys"}
    if reason:
        report["reason"] = reason
    monkeypatch.setattr(custody, "process_control_report", lambda: report)
    owner = custody.ProcessCustody(scope_root=tmp_path)
    with pytest.raises(custody.CustodyError, match="--sandbox" if reason else "kernel custody is unavailable"):
        owner.prepare_launch([sys.executable, "-c", "pass"], start_new_session=True)
    runtime_pidfd_provider.pidfd_open.assert_not_called()
    runtime_pidfd_provider.pidfd_send_signal.assert_not_called()


@pytest.mark.parametrize("group_kill", ["allowed", "denied"])
def test_custody_retains_runtime_pidfd_and_preserves_signal_fences(tmp_path, monkeypatch, runtime_pidfd_provider, group_kill):
    provider = runtime_pidfd_provider
    monkeypatch.setattr(platform, "_process_control", "strict")
    monkeypatch.setattr(custody, "process_control_report", lambda: {
        "process_control": "strict", "pidfd": "available", "signalling": "pidfd",
        "process_group_kill": group_kill,
        "group_signalling": "killpg" if group_kill == "allowed" else "unavailable",
        "ok": group_kill == "allowed",
    })
    owner = custody.ProcessCustody(scope_root=tmp_path)
    argv = [sys.executable, "-c", "pass"]
    assert owner.prepare_launch(argv, start_new_session=True) == (argv, {})
    provider.pidfd_open.assert_not_called()  # Preflight acquires no incidental handle.
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else "child")
    monkeypatch.setattr(groups, "held_child_birth_identity", lambda _pid: "child")
    inheritable, closed = Mock(), Mock()
    monkeypatch.setattr(custody.os, "set_inheritable", inheritable)
    monkeypatch.setattr(custody.os, "close", closed)
    owner.bind_launch(SimpleNamespace(pid=123))
    assert owner._handles[123] == ("child", 73)
    provider.pidfd_open.assert_called_once_with(123)
    inheritable.assert_called_once_with(73, False)
    with pytest.raises(custody.CustodyError, match="retained exact process"):
        owner.signal(123, "replacement", platform.TERM)
    monkeypatch.setattr(groups, "process_birth_identity", lambda *_: "replacement-actor")
    with pytest.raises(custody.CustodyError, match="actor incarnation changed"):
        owner.signal(123, "child", platform.TERM)
    provider.pidfd_send_signal.assert_not_called()
    monkeypatch.setattr(groups, "process_birth_identity", lambda *_: "actor")
    owner.signal(123, "child", platform.TERM)
    provider.pidfd_send_signal.assert_called_once_with(73, platform.TERM)
    owner.release_pidfds()
    closed.assert_called_once_with(73)


@pytest.mark.parametrize("failure", [errno.ENOSYS, errno.EPERM, errno.ESRCH])
def test_custody_open_failure_cannot_acquire_signal_authority(tmp_path, monkeypatch, runtime_pidfd_provider, failure):
    provider = runtime_pidfd_provider
    provider.pidfd_open.side_effect = OSError(failure, "native pidfd failure")
    owner = custody.ProcessCustody(scope_root=tmp_path)
    monkeypatch.setattr(groups, "process_birth_identity", lambda *_: "child")
    monkeypatch.setattr(groups, "held_child_birth_identity", lambda _pid: "child")
    with pytest.raises(OSError) as error:
        owner.bind_launch(SimpleNamespace(pid=123))
    assert error.value.errno == failure
    assert not owner._handles and owner._uncertain is error.value
    provider.pidfd_send_signal.assert_not_called()


def test_custody_birth_drift_after_open_closes_unadmitted_handle(tmp_path, monkeypatch, runtime_pidfd_provider):
    owner = custody.ProcessCustody(scope_root=tmp_path)
    births = iter(("child", "replacement"))
    monkeypatch.setattr(groups, "process_birth_identity", lambda *_: next(births))
    closed = Mock()
    monkeypatch.setattr(custody.os, "close", closed)
    owner.register(123, "child")
    assert not owner._handles
    closed.assert_called_once_with(73)
    runtime_pidfd_provider.pidfd_send_signal.assert_not_called()


@pytest.mark.parametrize("entry", ["register", "bind-launch"])
@pytest.mark.parametrize("stage", ["identity", "inheritability"])
def test_custody_post_open_failure_closes_untransferred_handle(
    tmp_path, monkeypatch, runtime_pidfd_provider, entry, stage,
):
    provider = runtime_pidfd_provider
    owner = custody.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=123)
    failure = OSError(errno.EIO, f"post-open {stage} failure")

    def identify(pid):
        if stage == "identity" and provider.pidfd_open.called:
            raise failure
        return "child"

    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else identify(pid))
    monkeypatch.setattr(groups, "held_child_birth_identity", identify)
    monkeypatch.setattr(custody.os, "set_inheritable", Mock(side_effect=failure if stage == "inheritability" else None))
    closed = Mock()
    monkeypatch.setattr(custody.os, "close", closed)
    with pytest.raises(OSError) as error:
        if entry == "register":
            owner.register(process.pid, "child")
        else:
            owner.bind_launch(process)
    assert error.value is failure
    provider.pidfd_open.assert_called_once_with(123)
    provider.pidfd_send_signal.assert_not_called()
    assert not owner._handles
    closed.assert_called_once_with(73)
    owner.release_pidfds()
    closed.assert_called_once_with(73)
    if entry == "bind-launch":
        assert owner._uncertain is failure
        assert process._astrid_tree_uncertain == str(failure)
    else:
        assert owner._uncertain is None


@pytest.mark.integration
@pytest.mark.linux_native
def test_pack_host_and_retained_custody_without_stdlib_pidfds(tmp_path, without_stdlib_pidfds):
    from astrid.core.execution.generic_host import GenericPackHost

    host = GenericPackHost(pack_roots=[], attempt_root=tmp_path / "attempts")
    owner = custody.ProcessCustody(scope_root=tmp_path / "custody")
    argv = [sys.executable, "-c", "import time; time.sleep(60)"]
    wrapped, environment = owner.prepare_launch(argv, start_new_session=True)
    assert wrapped == argv and environment == {}
    child = subprocess.Popen(wrapped, start_new_session=True)
    try:
        owner.bind_launch(child)
        birth, descriptor = owner._handles[child.pid]
        assert not os.get_inheritable(descriptor)
        owner.signal(child.pid, birth, 0)
        assert child.poll() is None
        with pytest.raises(custody.CustodyError, match="retained exact process"):
            owner.signal(child.pid, "replacement", platform.TERM)
        assert child.poll() is None
        owner.signal(child.pid, birth, platform.TERM)
        assert child.wait(timeout=5) == -platform.TERM
        owner.release_pidfds(only_exited=True)
        with pytest.raises(OSError) as closed:
            os.fstat(descriptor)
        assert closed.value.errno == errno.EBADF
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        owner.release_pidfds()
        host.shutdown()


# --- sandbox process control: pidfd_open answers ENOSYS -----------------------

def test_strict_custody_never_falls_back_when_pidfd_open_is_missing(tmp_path, monkeypatch, runtime_pidfd_provider):
    runtime_pidfd_provider.pidfd_open.side_effect = OSError(errno.ENOSYS, "pidfd_open failed")
    monkeypatch.setattr(platform, "_process_control", "strict")
    monkeypatch.setattr(groups, "held_child_birth_identity", lambda _pid: "boot:5")
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else "boot:5")
    owner = custody.ProcessCustody(scope_root=tmp_path)
    with pytest.raises(OSError) as error:
        owner.bind_launch(SimpleNamespace(pid=123))
    assert error.value.errno == errno.ENOSYS and not owner._handles


@pytest.mark.linux_native
def test_sandbox_held_launch_is_signalled_through_its_popen(tmp_path, monkeypatch, sandbox_mode):
    monkeypatch.setattr(groups, "held_child_birth_identity", lambda _pid: "boot:5")
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else "boot:5")
    monkeypatch.setattr(platform, "signal_process", lambda *_: pytest.fail("held launch signalled by PID"))
    process = SimpleNamespace(pid=123, send_signal=Mock(), poll=Mock(return_value=None))
    owner = custody.ProcessCustody(scope_root=tmp_path)
    owner.bind_launch(process)
    birth, target = owner._handles[123]
    assert birth == "boot:5" and isinstance(target, custody._CheckedPidTarget) and target.identity is None
    owner.signal(123, "boot:5", platform.TERM)
    process.send_signal.assert_called_once_with(platform.TERM)
    owner.release_pidfds(only_exited=True)
    assert owner._handles[123][1] is not custody._PIDFD_RELEASED  # still running: still the obligation
    process.poll.return_value = 0
    owner.release_pidfds(only_exited=True)
    assert owner._handles[123][1] is custody._PIDFD_RELEASED
    owner.signal(123, "boot:5", platform.KILL)  # released: a no-op
    process.send_signal.assert_called_once()


@pytest.mark.linux_native
def test_sandbox_descendant_binds_runtime_identity_and_signals_through_runtime(tmp_path, monkeypatch, sandbox_mode):
    identity = {"pid": 456, "uid": 1000, "birth_id": "proc-start-ticks:77;boot:boot;pidns:1234", "process_group": 123}
    monkeypatch.setattr(platform, "process_identity", lambda pid: dict(identity) if pid == 456 else None)
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else "proc-start-ticks:77;boot:boot;pidns:1234")
    sent = []
    monkeypatch.setattr(platform, "signal_process", lambda expected, sig: sent.append((expected, sig)))
    owner = custody.ProcessCustody(scope_root=tmp_path)
    owner._actor_birth = "actor"
    owner.register(456, "proc-start-ticks:77;boot:boot;pidns:1234")
    target = owner._handles[456][1]
    assert isinstance(target, custody._CheckedPidTarget) and target.identity == identity
    owner.signal(456, "proc-start-ticks:77;boot:boot;pidns:1234", platform.TERM)
    assert sent == [(identity, platform.TERM)]


@pytest.mark.linux_native
@pytest.mark.parametrize("runtime_birth", [
    "proc-start-ticks:99;boot:boot;pidns:1234",  # changed start ticks
    "proc-start-ticks:77;boot:another-boot;pidns:1234",
    "proc-start-ticks:77",  # scope unavailable
    "proc-start-ticks:77;pidns:1234",  # boot unavailable
    "proc-start-ticks:77;boot:boot",  # namespace unavailable
    "proc-start-ticks:77;boot:;pidns:1234",
    "proc-start-ticks:77;boot:boot;pidns:",
    "proc-start-ticks:77;boot:boot;pidns:unknown",
    "proc-start-ticks:77;boot:boot;pidns:0",
    "proc-start-ticks:77;boot:another-boot;boot:boot;pidns:1234",
    "proc-start-ticks:77;boot:boot;pidns:1234;pidns:5678",
    None,
])
def test_sandbox_descendant_with_unproved_scope_is_not_admitted(tmp_path, monkeypatch, sandbox_mode, runtime_birth):
    monkeypatch.setattr(platform, "process_identity",
                        lambda pid: {"pid": pid, "uid": 1000, "birth_id": runtime_birth})
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else "proc-start-ticks:77;boot:boot;pidns:1234")
    monkeypatch.setattr(platform, "signal_process", lambda *_: pytest.fail("unadmitted descendant signalled"))
    owner = custody.ProcessCustody(scope_root=tmp_path)
    owner.register(456, "proc-start-ticks:77;boot:boot;pidns:1234")
    assert 456 not in owner._handles
    with pytest.raises(custody.CustodyError, match="retained exact process"):
        owner.signal(456, "proc-start-ticks:77;boot:boot;pidns:1234", platform.TERM)


@pytest.mark.linux_native
@pytest.mark.parametrize("changed_birth", [
    "proc-start-ticks:77;boot:another-boot;pidns:1234",
    "proc-start-ticks:77;boot:boot;pidns:5678",
    "proc-start-ticks:77;pidns:1234",
    "proc-start-ticks:77;boot:boot",
    "proc-start-ticks:77",
])
def test_sandbox_retained_scope_change_prevents_runtime_signal(tmp_path, monkeypatch, sandbox_mode, changed_birth):
    identity = {"pid": 456, "uid": 1000, "birth_id": "proc-start-ticks:77;boot:boot;pidns:1234"}
    current = dict(identity)
    monkeypatch.setattr(platform, "process_identity", lambda pid: dict(current))
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else "proc-start-ticks:77;boot:boot;pidns:1234")
    kill = Mock()
    monkeypatch.setattr(platform.os, "kill", kill)
    owner = custody.ProcessCustody(scope_root=tmp_path)
    owner._actor_birth = "actor"
    owner.register(456, "proc-start-ticks:77;boot:boot;pidns:1234")
    target = owner._handles[456][1]
    assert target.identity == identity
    owner.signal(456, "proc-start-ticks:77;boot:boot;pidns:1234", platform.TERM)
    kill.assert_called_once_with(456, platform.TERM)
    kill.reset_mock()

    current["birth_id"] = changed_birth
    owner.signal(456, "proc-start-ticks:77;boot:boot;pidns:1234", platform.KILL)  # Real Runtime recheck refuses it.
    kill.assert_not_called()
    assert owner._handles[456] == ("proc-start-ticks:77;boot:boot;pidns:1234", target)
    assert target.identity == identity  # Never refresh authority to the new scope.


@pytest.mark.linux_native
@pytest.mark.parametrize("stage", ["registration", "signal"])
def test_sandbox_unreadable_runtime_identity_never_signals(tmp_path, monkeypatch, sandbox_mode, stage):
    identity = {"pid": 456, "uid": 1000, "birth_id": "proc-start-ticks:77;boot:boot;pidns:1234"}
    monkeypatch.setattr(platform, "process_identity", lambda pid: dict(identity))
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else "proc-start-ticks:77;boot:boot;pidns:1234")
    kill = Mock()
    monkeypatch.setattr(platform.os, "kill", kill)
    owner = custody.ProcessCustody(scope_root=tmp_path)
    owner._actor_birth = "actor"
    if stage == "signal":
        owner.register(456, "proc-start-ticks:77;boot:boot;pidns:1234")

    def unreadable(pid):
        raise PermissionError(errno.EACCES, "identity unreadable")

    monkeypatch.setattr(platform, "process_identity", unreadable)
    if stage == "registration":
        with pytest.raises(PermissionError, match="identity unreadable"):
            owner.register(456, "proc-start-ticks:77;boot:boot;pidns:1234")
        assert not owner._handles
    else:
        with pytest.raises(custody.CustodyError, match="start-time-checked signal failed"):
            owner.signal(456, "proc-start-ticks:77;boot:boot;pidns:1234", platform.TERM)
        owner.release_pidfds(only_exited=True)
        assert owner._handles[456][1].identity == identity
    kill.assert_not_called()


@pytest.mark.linux_native
def test_sandbox_signal_to_an_exited_descendant_is_not_an_error(tmp_path, monkeypatch, sandbox_mode):
    # The existing synthetic fully scoped later birth needs the signed
    # original/observation clock contract; no native clock claim here.
    clock = {"boot_id": "boot", "pidns_inode": 1234, "time_ns_inode": 7,
             "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
    monkeypatch.setattr(groups.process_binding, "observation_clock", lambda: dict(clock), raising=False)
    identity = {"pid": 456, "uid": 1000, "birth_id": "proc-start-ticks:77;boot:boot;pidns:1234"}
    current = {"value": dict(identity)}
    monkeypatch.setattr(platform, "process_identity", lambda pid: current["value"])
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else "proc-start-ticks:77;boot:boot;pidns:1234")
    owner = custody.ProcessCustody(scope_root=tmp_path)
    owner._actor_birth = "actor"
    owner.register(456, "proc-start-ticks:77;boot:boot;pidns:1234")

    def changed(*_):
        raise OSError("process incarnation changed")

    monkeypatch.setattr(platform, "signal_process", changed)
    owner.signal(456, "proc-start-ticks:77;boot:boot;pidns:1234", platform.TERM)  # exited (pid maybe reused): nothing of ours to signal
    # A tick-only observation cannot establish that the scoped target exited.
    current["value"] = {"pid": 456, "uid": 1000, "birth_id": "proc-start-ticks:500"}
    owner.release_pidfds(only_exited=True)
    assert owner._handles[456][1].identity == identity
    # A later fully scoped incarnation of that PID is the genuine exit witness.
    current["value"] = {"pid": 456, "uid": 1000, "birth_id": "proc-start-ticks:500;boot:boot;pidns:1234"}
    owner.release_pidfds(only_exited=True)
    assert owner._handles[456][1] is custody._PIDFD_RELEASED

    def denied(*_):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    owner._handles[456] = ("proc-start-ticks:77;boot:boot;pidns:1234", custody._CheckedPidTarget(identity))
    monkeypatch.setattr(platform, "signal_process", denied)
    with pytest.raises(custody.CustodyError, match="start-time-checked signal failed"):
        owner.signal(456, "proc-start-ticks:77;boot:boot;pidns:1234", platform.TERM)


@pytest.mark.linux_native
def test_sandbox_custody_stops_a_real_tree_without_pidfds(tmp_path, monkeypatch, sandbox_mode):
    """End to end in sandbox mode: the launch and a real descendant, no pidfd anywhere."""
    owner = custody.ProcessCustody(scope_root=tmp_path)
    marker = tmp_path / "child.pid"
    reaped = tmp_path / "child.reaped"
    code = ("import subprocess,sys,pathlib,time; "
            "c=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
            "pathlib.Path(sys.argv[1]).write_text(str(c.pid)); "
            "status=c.wait(); receipt=pathlib.Path(sys.argv[2]); "
            "pending=receipt.with_suffix('.tmp'); pending.write_text(str(status)); "
            "pending.replace(receipt); time.sleep(60)")
    argv, _ = owner.prepare_launch([sys.executable, "-c", code, str(marker), str(reaped)], start_new_session=True)
    root = subprocess.Popen(argv, start_new_session=True)
    try:
        owner.bind_launch(root)
        import time
        deadline = time.monotonic() + 10
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        child = int(marker.read_text())
        child_birth = groups.process_birth_identity(child)
        owner.register(child, child_birth)
        assert isinstance(owner._handles[child][1], custody._CheckedPidTarget)
        retained = owner._handles[child][1].identity
        ticks, boot, _namespace = groups.linux_birth_scope(child_birth)
        namespace = Path(f"/proc/{child}/ns/pid").stat().st_ino
        assert retained["birth_id"] == f"proc-start-ticks:{ticks};boot:{boot};pidns:{namespace}"
        # A visible, live child must not satisfy the absence premise.
        assert platform.process_group(child) == root.pid
        assert platform.session_id(child) == root.pid
        assert not reaped.exists()
        owner.signal(child, child_birth, platform.KILL)
        # Keep the actual parent alive to wait/reap its child, rather than
        # orphaning a possibly unreaped Z leader before checking retirement.
        deadline = time.monotonic() + 10
        while not reaped.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert reaped.is_file(), "fixture parent did not reap child"
        assert int(reaped.read_text()) == -platform.KILL
        assert root.poll() is None
        # Independent read-only kernel evidence, not proc visibility or the
        # product's retirement predicate. Denial or a live PID is not ESRCH.
        for query in (platform.process_group, platform.session_id):
            assert query(os.getpid()) > 0
            with pytest.raises(OSError) as missing:
                query(child)
            assert missing.value.errno == errno.ESRCH
            assert query(os.getpid()) > 0
        owner.signal(root.pid, owner._handles[root.pid][0], platform.KILL)
        assert root.wait(timeout=10) == -platform.KILL
        deadline = time.monotonic() + 10
        while platform.process_identity(child) is not None and time.monotonic() < deadline:
            time.sleep(0.02)
        assert platform.process_identity(child) is None
        owner.release_pidfds(only_exited=True)
        assert all(handle is custody._PIDFD_RELEASED for _, handle in owner._handles.values())
    finally:
        if root.poll() is None:
            root.kill()
            root.wait(timeout=5)


# Parent coverage retained during the Release-1 + Timeline merge.
@pytest.mark.linux_native
def test_sandbox_descendant_with_another_start_time_is_not_admitted(tmp_path, monkeypatch, sandbox_mode):
    monkeypatch.setattr(platform, "process_identity",
                        lambda pid: {"pid": pid, "uid": 1000, "birth_id": "proc-start-ticks:99"})
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else "proc-start-ticks:77;boot:boot;pidns:1234")
    owner = custody.ProcessCustody(scope_root=tmp_path)
    owner.register(456, "proc-start-ticks:77;boot:boot;pidns:1234")
    assert 456 not in owner._handles


def test_parent_replacement_during_capture_closes_unadmitted_pidfd(tmp_path, monkeypatch, runtime_pidfd_provider):
    provider = runtime_pidfd_provider
    owner = custody.ProcessCustody(scope_root=tmp_path)
    parent_birth = "proc-start-ticks:100;boot:boot;pidns:1234"
    child_birth = "proc-start-ticks:200;boot:boot;pidns:1234"
    replacement = "proc-start-ticks:300;boot:boot;pidns:1234"
    parent_handle = object()
    owner._handles[100] = (parent_birth, parent_handle)
    census = {100: {"pid": 100, "birth_id": parent_birth, "uid": 1000, "parent_pid": 1},
              200: {"pid": 200, "birth_id": child_birth, "uid": 1000, "parent_pid": 100}}

    def identity(pid):
        row = dict(census[pid])
        if pid == 100 and provider.pidfd_open.called:
            row["birth_id"] = replacement
        return row

    monkeypatch.setattr(platform, "process_identity", identity)
    monkeypatch.setattr(custody.os, "set_inheritable", Mock())
    closed = Mock()
    monkeypatch.setattr(custody.os, "close", closed)
    with pytest.raises(custody.CustodyError, match="parent or child identity changed"):
        owner.observe_census({100: parent_birth, 200: child_birth}, census=census, fresh_census=lambda: census)
    assert owner._handles == {100: (parent_birth, parent_handle)}
    provider.pidfd_open.assert_called_once_with(200)
    closed.assert_called_once_with(73)
    provider.pidfd_send_signal.assert_not_called()
    assert owner._uncertain is not None


@pytest.mark.parametrize("origin", ["zero", "changed", "nonzero", "missing", "missing-receipt"])
def test_direct_registration_preserves_original_clock_on_tree_rediscovery(
    tmp_path, monkeypatch, runtime_pidfd_provider, origin,
):
    boot = "12345678-1234-4234-8234-123456789abc"
    clock = {"boot_id": boot, "pidns_inode": 42, "time_ns_inode": 7,
             "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
    root_birth = f"proc-start-ticks:100;boot:{boot};pidns:42"
    child_birth = root_birth.replace("ticks:100", "ticks:200")
    owner = custody.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=100, returncode=None, _astrid_process_birth=root_birth,
                              _astrid_custody=owner, _astrid_process_group_id=100,
                              _astrid_tree_members={100: root_birth})
    owner.process = process
    monkeypatch.setattr(groups.process_binding, "observation_clock", lambda: dict(clock), raising=False)
    root, provenance = groups._capture_linux_birth(lambda _: root_birth, 100)
    groups._remember_linux_birth(owner, 100, root, provenance)
    owner._handles[100] = (root, object())
    before, after = dict(clock), dict(clock)
    if origin == "changed":
        after["time_ns_inode"] = 8
    elif origin == "nonzero":
        before["boottime_offset_ns"] = after["boottime_offset_ns"] = -40500000000
    elif origin == "missing":
        before = after = None
    readings = iter((before, after))
    monkeypatch.setattr(groups.process_binding, "observation_clock", lambda: next(readings), raising=False)
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid: child_birth)
    monkeypatch.setattr(groups, "_PidfdExitProof", lambda fd: Mock())
    monkeypatch.setattr(custody.os, "set_inheritable", Mock())
    owner.register(200, child_birth)
    original = clock if origin in {"zero", "missing-receipt"} else None
    assert owner._handles[200] == (child_birth, 73)
    assert owner._linux_birth_clocks[(200, child_birth)] == original
    if origin == "missing-receipt":
        # A preexisting retained entry from the old consumer had no receipt.
        del owner._linux_birth_clocks[(200, child_birth)]
        original = None
    snapshot = groups._Census({
        100: groups._ProcessInfo(100, 1, 100, root_birth, uid=501, session=100),
        200: groups._ProcessInfo(200, 100, 100, child_birth, uid=501, session=100),
    })
    snapshot.status = "partial"
    snapshot.failure = "modeled unrelated denied row"
    snapshot.unknown = {20: "denied identity"}
    snapshot.topology_scope = {"boot_id": boot, "pidns_inode": 42}
    snapshot.topology_clock = dict(clock)
    snapshot.topology = {20: {"pid": 20, "parent_pid": 1, "process_group": 1,
                              "session_id": 1, "start_ticks": "99", "kind": "live"}}
    monkeypatch.setattr(groups.process_binding, "observation_clock", lambda: dict(clock), raising=False)
    rows = groups._census_evidence(snapshot)
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda pid: rows[pid])
    assert groups._tree_members(process, process._astrid_tree_members, snapshot) == {
        100: root_birth, 200: child_birth,
    }
    assert owner._linux_birth_clocks[(200, child_birth)] == original
    assert groups._tree_census_complete(process, snapshot) is (origin == "zero")
    runtime_pidfd_provider.pidfd_open.assert_called_once_with(200)
    runtime_pidfd_provider.pidfd_send_signal.assert_not_called()


@pytest.mark.parametrize("case", ["kernel-absent", "later-birth", "hidden", "zombie-leader",
                                  "denied", "unavailable", "one-query-only", "missing-origin",
                                  "changed-clock", "nonzero-clock", "control-denied", "unscoped"])
def test_checked_target_exit_requires_independent_evidence(tmp_path, monkeypatch, sandbox_mode, case):
    monkeypatch.setattr(custody.sys, "platform", "linux")
    owner = custody.ProcessCustody(scope_root=tmp_path)
    boot = "12345678-1234-4234-8234-123456789abc"
    birth = f"proc-start-ticks:100;boot:{boot};pidns:42"
    clock = {"boot_id": boot, "pidns_inode": 42, "time_ns_inode": 7,
             "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
    identity = {"pid": 456, "uid": 501, "birth_id": birth}
    observed = {"value": identity}
    monkeypatch.setattr(groups.process_binding, "observation_clock",
                        lambda: None if case == "missing-origin" else dict(clock), raising=False)
    monkeypatch.setattr(platform, "process_identity", lambda pid: observed["value"])
    owner.register(456, birth)
    target = owner._handles[456][1]
    assert isinstance(target, custody._CheckedPidTarget)
    assert owner._linux_birth_clocks[(456, birth)] == (None if case == "missing-origin" else clock)
    observed["value"] = None  # The same proc result for hidden, Z and absent.
    if case == "later-birth":
        observed["value"] = {**identity, "birth_id": birth.replace("ticks:100", "ticks:200")}
    elif case == "unscoped":
        observed["value"] = {**identity, "birth_id": "proc-start-ticks:200"}
    elif case == "changed-clock":
        monkeypatch.setattr(groups.process_binding, "observation_clock",
                            lambda: {**clock, "time_ns_inode": 8}, raising=False)
    elif case == "nonzero-clock":
        monkeypatch.setattr(groups.process_binding, "observation_clock",
                            lambda: {**clock, "boottime_offset_ns": 1}, raising=False)
    monkeypatch.setattr(groups.process_binding, "zombie_birth",
                        lambda pid: birth if case == "zombie-leader" else None)
    calls = []
    def query(which, pid):
        calls.append((which, pid))
        if pid == os.getpid():
            if case == "control-denied":
                raise OSError(errno.ESRCH, "unusable query venue")
            return 1
        if case in {"hidden", "zombie-leader"} or (case == "one-query-only" and which == "sid"):
            return 77  # Kernel sees target despite proc invisibility / Z.
        if case == "denied":
            raise PermissionError(errno.EPERM, "denied")
        if case == "unavailable":
            raise OSError(errno.ENOSYS, "unavailable")
        raise ProcessLookupError(errno.ESRCH, "no such kernel PID")
    monkeypatch.setattr(platform, "process_group", lambda pid: query("pgid", pid))
    monkeypatch.setattr(platform, "session_id", lambda pid: query("sid", pid))
    monkeypatch.setattr(platform, "signal_process", lambda *_: pytest.fail("exit proof signalled a PID"))
    monkeypatch.setattr(custody.os, "kill", lambda *_: pytest.fail("exit proof sent a signal"))
    eligible = case in {"kernel-absent", "later-birth"}
    assert owner._linux_final_exit_proven(456, birth) is eligible
    owner.release_pidfds(only_exited=True)
    if eligible:
        assert owner._handles[456] == (birth, custody._PIDFD_RELEASED)
        assert owner._linux_final_exit_proven(456, birth)
        assert not owner._linux_final_exit_proven(456, birth + "-wrong")
    else:
        assert owner._handles[456] == (birth, target)
        assert not owner._linux_checked_terminal
        owner.release_pidfds()
        assert owner._handles[456] == (birth, target)
    if case == "kernel-absent":
        assert ("pgid", 456) in calls and ("sid", 456) in calls


@pytest.mark.linux_native
@pytest.mark.parametrize("coverage", ["resolved", "unknown", "younger-unavailable", "missing-parent-child"])
def test_native_binding_remembers_root_before_wait_without_claiming_descendant_absence(tmp_path, monkeypatch, coverage):
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux native launch binding")
    owner = custody.ProcessCustody(scope_root=tmp_path)
    child = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.readline(); sys.exit(97)"],
        stdin=subprocess.PIPE, text=True, start_new_session=True,
    )
    child._astrid_custody = owner
    child._astrid_process_group_id = child.pid
    try:
        owner.bind_launch(child)
        birth = owner._handles[child.pid][0]
        child._astrid_process_birth = birth
        assert child._astrid_tree_members == {child.pid: birth}
        assert child.returncode is None
        assert child.stdin is not None
        child.stdin.write("exit\n")
        child.stdin.flush()
        assert child.wait(timeout=5) == 97
        assert owner.retained_incarnation_exited(child.pid, birth)

        # Explicit resolved coverage is independent of the actual leader wait.
        observer = groups.scoped_linux_identity(os.getpid())
        assert observer is not None
        census = groups._Census({os.getpid(): groups._ProcessInfo(
            os.getpid(), observer["parent_pid"], observer["process_group"],
            observer["birth_id"], uid=observer["uid"], session=observer["session_id"],
        )})
        census.topology_clock = dict(owner._linux_birth_clocks[(child.pid, birth)])
        census.topology_scope = {key: census.topology_clock[key] for key in ("boot_id", "pidns_inode")}
        unknown_pid = 99999999
        tick = str(int(groups.linux_birth_scope(birth)[0]) + 1)
        if coverage == "unknown":
            census.status, census.failure = "partial", "truly unclassified row"
            census.unknown[unknown_pid] = "truly unclassified row"
        elif coverage == "younger-unavailable":
            census.status, census.failure = "partial", "young identity unavailable"
            census.identity_unavailable[unknown_pid] = "Linux PID namespace observation unavailable"
            census.topology[unknown_pid] = {
                "pid": unknown_pid, "parent_pid": 1, "process_group": unknown_pid,
                "session_id": unknown_pid, "start_ticks": tick, "kind": "live",
            }
        elif coverage == "missing-parent-child":
            census[unknown_pid] = groups._ProcessInfo(
                unknown_pid, child.pid, child.pid,
                birth.replace("ticks:" + groups.linux_birth_scope(birth)[0], "ticks:" + tick),
                uid=observer["uid"], session=child.pid,
            )
        monkeypatch.setattr(groups, "_process_snapshot", lambda: census)
        monkeypatch.setattr(owner, "signal", lambda *_a, **_k: pytest.fail("exit proof sent a signal"))
        if coverage == "resolved":
            assert groups.observe_tree(child) == {}
            groups.verify_tree_absent(child)
        else:
            with pytest.raises(custody.CustodyError):
                groups.observe_tree(child)
        assert set(owner._handles) == {child.pid}
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
        owner.release_pidfds()
        if child.stdin is not None:
            child.stdin.close()


@pytest.mark.parametrize("fault", ["open-fails", "conflicting-root"])
def test_native_launch_binding_never_seeds_an_unbound_or_conflicting_root(
    tmp_path, monkeypatch, runtime_pidfd_provider, fault,
):
    owner = custody.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=123)
    birth = "proc-start-ticks:100;boot:boot;pidns:42"
    monkeypatch.setattr(groups, "held_child_birth_identity", lambda _pid: birth)
    monkeypatch.setattr(groups, "process_birth_identity", lambda pid=None: "actor" if pid is None else birth)
    monkeypatch.setattr(custody.os, "set_inheritable", Mock())
    fake_descriptor = 1000073
    runtime_pidfd_provider.pidfd_open.return_value = fake_descriptor
    native_close = custody.os.close
    monkeypatch.setattr(custody.os, "close",
                        lambda descriptor: None if descriptor == fake_descriptor else native_close(descriptor))
    if fault == "open-fails":
        runtime_pidfd_provider.pidfd_open.side_effect = OSError(errno.EPERM, "binding denied")
    else:
        process._astrid_tree_members = {123: "different-root"}
    try:
        with pytest.raises((OSError, custody.CustodyError)):
            owner.bind_launch(process)
        assert getattr(process, "_astrid_tree_members", {}) == (
            {} if fault == "open-fails" else {123: "different-root"}
        )
        assert owner._uncertain is not None
    finally:
        owner.release_pidfds()
