"""38-L8 prep: retirement needs independent current group proof, never inference.

Retirement may signal only a registration whose group membership is completely
and currently observed.  An incomplete census, a reused leader, a surviving
member or a changed locked registration blocks it.  A Runtime-supervised
foreground registration is retired only against this process's own receipt.
"""
from __future__ import annotations

import json
import os

import pytest

from astrid.core.execution.process_group import _ProcessInfo
from astrid.sdk import host_bootstrap

SCOPED_BIRTH = "proc-start-ticks:1000;boot:12345678-1234-4234-8234-123456789abc;pidns:5"


class PartialCensus(dict):
    status = "partial"


def _census(*rows, status="complete"):
    census = PartialCensus() if status == "partial" else dict()
    for row in rows:
        census[row.pid] = row
    return census


def _row(pid, pgid, birth=SCOPED_BIRTH):
    return _ProcessInfo(pid=pid, ppid=pid, pgid=pgid, birth=birth, status=0)


def test_group_survivors_refuses_an_incomplete_census(monkeypatch):
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: _census(status="partial"))
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="process group census incomplete"):
        host_bootstrap._group_survivors(4321, leader_birth=SCOPED_BIRTH)


def test_group_survivors_refuses_a_reused_leader(monkeypatch):
    monkeypatch.setattr(host_bootstrap, "_process_snapshot",
                        lambda: _census(_row(4321, 4321, birth="proc-start-ticks:9;boot:other;pidns:5")))
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="pid was reused"):
        host_bootstrap._group_survivors(4321, leader_birth=SCOPED_BIRTH)


def test_group_survivors_reports_every_live_member(monkeypatch):
    monkeypatch.setattr(host_bootstrap, "_process_snapshot",
                        lambda: _census(_row(4321, 4321), _row(4322, 4321), _row(5000, 5000)))
    monkeypatch.setattr(host_bootstrap, "_host_pid_alive", lambda _pid: True)

    survivors = host_bootstrap._group_survivors(4321, leader_birth=SCOPED_BIRTH)

    assert survivors == [4321, 4322]


def test_absence_is_not_inferred_from_an_incomplete_census(monkeypatch):
    monkeypatch.setattr(host_bootstrap, "_process_snapshot", lambda: _census(status="partial"))
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="absence unproved"):
        host_bootstrap._registered_host_status({"pid": 4321, "process_birth_id": SCOPED_BIRTH})


@pytest.mark.parametrize("pgid", [0, 1, -1])
def test_stop_group_refuses_an_unsafe_group(pgid):
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="unsafe process group"):
        host_bootstrap._stop_group(pgid)


def test_stop_group_refuses_the_callers_own_group():
    from runtime_protocol import platform

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="unsafe process group"):
        host_bootstrap._stop_group(platform.process_group(os.getpid()))


def test_stop_group_refuses_when_a_member_survives_sigkill(monkeypatch):
    monkeypatch.setattr(host_bootstrap, "_group_survivors", lambda *_args, **_kwargs: [4322])
    monkeypatch.setattr(host_bootstrap, "_GROUP_GRACE_SECONDS", 0.0)
    monkeypatch.setattr(host_bootstrap, "signal_observed_group", lambda *_args, **_kwargs: None)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="survived SIGKILL"):
        host_bootstrap._stop_group(4321, leader_birth=SCOPED_BIRTH)


def test_retirement_refuses_a_changed_locked_registration(tmp_path):
    state = {"pid": 4321, "process_birth_id": SCOPED_BIRTH, "support_root": str(tmp_path),
             "runtime_instance_id": "instance-1"}
    state_path = tmp_path / "generic-host.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    ready = tmp_path / "generic-host.ready.json"
    ready.write_text("{}", encoding="utf-8")

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="inconsistent host support directory"):
        host_bootstrap._retire_host_locked({**state, "pid": 9999}, tmp_path)

    assert state_path.exists() and ready.exists()


def test_foreign_registration_is_dropped_without_signalling(tmp_path, monkeypatch):
    state = {"pid": 4321, "process_birth_id": SCOPED_BIRTH, "support_root": str(tmp_path)}
    state_path = tmp_path / "generic-host.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    (tmp_path / "generic-host.ready.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "foreign")
    monkeypatch.setattr(host_bootstrap, "_stop_group",
                        lambda *_args, **_kwargs: pytest.fail("signalled a foreign pid"))

    host_bootstrap._retire_host_locked(state, tmp_path)

    assert not state_path.exists()


def test_unscoped_registration_cannot_be_retired(tmp_path):
    state = {"pid": 4321, "process_birth_id": "legacy", "support_root": str(tmp_path)}
    state_path = tmp_path / "generic-host.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="diagnostic only"):
        host_bootstrap._retire_host_locked(state, tmp_path)

    assert state_path.exists()


def _live_receipt(support_root, attempt):
    return {"pid": os.getpid(), "process_birth_id": host_bootstrap._host_birth_identity(os.getpid()),
            "runtime_service_launch_id": attempt, "runtime_instance_id": "instance-1",
            "support_root": str(support_root), "pgid": os.getpid(), "sid": os.getpid()}


def test_supervised_foreground_retirement_requires_a_current_receipt(tmp_path, monkeypatch):
    """A Runtime-supervised foreground host is retired only against a different live attempt."""
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    state = {"pid": 4321, "process_birth_id": SCOPED_BIRTH, "support_root": str(tmp_path),
             "runtime_service_launch_id": "f" * 32, "runtime_instance_id": "instance-1"}
    state_path = tmp_path / "generic-host.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    (tmp_path / "generic-host.ready.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(host_bootstrap, "_SERVICE_LAUNCH", _live_receipt(tmp_path, "f" * 32))
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    monkeypatch.setattr(host_bootstrap, "_stop_group", lambda *_args, **_kwargs: False)

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="current launch receipt"):
        host_bootstrap._retire_host_locked(state, tmp_path, foreground=True,
                                           current_runtime_instance_id="instance-1")

    assert state_path.exists()


def test_supervised_foreground_retirement_accepts_a_different_live_attempt(tmp_path, monkeypatch):
    """The receipt this live process consumed for a new attempt retires the old registration."""
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    state = {"pid": 4321, "process_birth_id": SCOPED_BIRTH, "support_root": str(tmp_path),
             "runtime_service_launch_id": "f" * 32, "runtime_instance_id": "instance-1"}
    state_path = tmp_path / "generic-host.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    (tmp_path / "generic-host.ready.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(host_bootstrap, "_SERVICE_LAUNCH", _live_receipt(tmp_path, "a" * 32))
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    monkeypatch.setattr(host_bootstrap, "_stop_group", lambda *_args, **_kwargs: False)

    host_bootstrap._retire_host_locked(state, tmp_path, foreground=True,
                                       current_runtime_instance_id="instance-1")

    assert not state_path.exists()


def test_stop_registered_host_refuses_a_supervised_registration_without_a_receipt(tmp_path, monkeypatch):
    """The lifecycle-lock helper cannot retire a Runtime-supervised registration receipt-free."""
    monkeypatch.delenv("ASTRID_RUNTIME_SERVICE_NAME", raising=False)
    state = {"pid": 4321, "process_birth_id": SCOPED_BIRTH, "support_root": str(tmp_path),
             "runtime_service_launch_id": "f" * 32, "runtime_instance_id": "instance-1"}
    state_path = tmp_path / "generic-host.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    (tmp_path / "generic-host.ready.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    monkeypatch.setattr(host_bootstrap, "_stop_group",
                        lambda *_args, **_kwargs: pytest.fail("signalled a supervised host"))

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="current launch receipt"):
        host_bootstrap._stop_registered_host(state)

    assert state_path.exists()
