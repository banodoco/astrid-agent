"""38-L11: the current contract a cooperative Darwin host shutdown must build on.

This file is inert. It changes no product behaviour and adds no interface. It
pins today's facts, at the landed Agent/Runtime pair, that the 38-L11 design
record relies on when a detached Darwin pack host must be stopped by a later,
ordinary ``down`` that holds no launch handle:

* Runtime refuses a Darwin signal that carries no retained native authority,
  and delivers nothing. A later caller therefore cannot stop the original host
  by signalling it; it is not authority.
* A later ``down`` of a live, registered, detached Darwin host is refused and
  keeps both markers. Nothing is delivered and nothing is escalated to KILL.
* A registration replaced before or under the lifecycle lock is refused before
  any census or signal.
* A gone leader whose group still has a member is refused, keeps both markers
  and delivers nothing. Leader loss is never treated as completion.
* A gone leader with an empty group retires cleanly and nothing is signalled.

The later-caller cooperative request itself is not implemented (38-L12). It is
not marked here: tests/lanes.py turns every xfail into a failure and declares
no expected-failure lane, so the missing request has no test in this file.

Darwin is simulated at the existing seams (the BSD census rows, the Runtime
identity and audit-token readers) with ``sys.platform`` patched to ``darwin``,
as the Windows cases in tests/sdk/test_host_recovery.py patch it to ``win32``.
Runtime's own refusal (``signal_audit_token`` and the Darwin binding's
``signal``) runs unpatched; only its native delivery is replaced by a recorder.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest
from astrid_runtime import custody_broker as runtime_custody
from runtime_protocol import darwin_process_binding
from runtime_protocol import platform as runtime_platform

from astrid import services
from astrid.core.execution import custody_broker as agent_custody
from astrid.core.execution import process_group
from astrid.sdk import host_bootstrap

pytestmark = pytest.mark.posix_native  # the lifecycle lock is a POSIX flock here

HOST, MEMBER = 700001, 700002
HOST_START, MEMBER_START = 1_765_000_000, 1_765_000_005
REFUSAL = "retained native authority"


def _birth(start_sec: int) -> str:
    return agent_custody._ps_lstart_birth(start_sec)


class FakeDarwin:
    """A Darwin process table behind the real Agent and Runtime seams."""

    def __init__(self, tmp_path: Path, monkeypatch) -> None:
        self.uid = os.getuid()
        self.rows: dict[int, dict] = {}
        self.attempts: list[tuple[int, int]] = []  # signals Runtime was asked to send
        self.delivered: list[tuple[int, int]] = []  # signals that reached native delivery
        self.census_reads = 0
        self.support = (tmp_path / "support").resolve()
        self.support.mkdir()
        self.source = (tmp_path / "source").resolve()
        self.source.mkdir()

        monkeypatch.setattr(host_bootstrap.sys, "platform", "darwin")
        monkeypatch.setattr(host_bootstrap, "_GROUP_GRACE_SECONDS", 0.0)
        monkeypatch.setattr(agent_custody, "_darwin_process_records", self._records)
        monkeypatch.setattr(process_group, "_darwin_process_records", self._records)
        # This test process's own group: never a registered host's group.
        monkeypatch.setattr(runtime_platform, "process_group", lambda _pid: 8765)
        monkeypatch.setattr(runtime_platform, "process_identity", self._identity)
        monkeypatch.setattr(host_bootstrap, "_ps_command", self._command)
        monkeypatch.setattr(runtime_custody, "current_process_audit_token",
                            lambda pid: {"words": [pid] + [self.uid] * 7})
        monkeypatch.setattr(runtime_custody, "audit_token_details",
                            lambda words: {"pid": words[0], "uid": self.uid})
        refuse_or_sign = runtime_custody.signal_audit_token

        def attempt(words, signum, *, authority=None):
            self.attempts.append((words[0], signum))
            return refuse_or_sign(words, signum, authority=authority)

        monkeypatch.setattr(runtime_custody, "signal_audit_token", attempt)
        monkeypatch.setattr(darwin_process_binding, "_send_signal",
                            lambda words, signum: self.delivered.append((words[0], signum)))

    def _records(self, pid: int | None = None) -> list[dict]:
        self.census_reads += 1
        return [dict(row) for row in self.rows.values() if pid is None or row["pid"] == pid]

    def _identity(self, pid: int):
        row = self.rows.get(pid)
        if row is None:
            return None
        return {"pid": pid, "uid": self.uid, "birth_id": _birth(row["start_sec"])}

    def _command(self, pid: int) -> str:
        if pid != HOST or HOST not in self.rows:
            return ""
        return f"{sys.executable} -m {host_bootstrap._HOST_MODULE} run --support-root {self.support}"

    def process(self, pid: int, start_sec: int, *, parent: int, pgid: int = HOST) -> None:
        self.rows[pid] = {"pid": pid, "parent_pid": parent, "pgid": pgid, "start_sec": start_sec,
                          "start_usec": 0, "status": 2, "uid": self.uid}

    def register(self) -> dict:
        """The markers a detached SDK launch leaves behind after its launcher exited."""
        state = {"pid": HOST, "process_birth_id": _birth(HOST_START), "support_root": str(self.support),
                 "source_checkout": str(self.source), "runtime_instance_id": "instance-1"}
        self.write_markers(state)
        return state

    def write_markers(self, state: dict) -> None:
        (self.support / "generic-host.json").write_text(json.dumps(state), encoding="utf-8")
        (self.support / "generic-host.ready.json").write_text(json.dumps(state), encoding="utf-8")

    def markers(self) -> tuple[str | None, ...]:
        return tuple((self.support / name).read_text(encoding="utf-8")
                     if (self.support / name).exists() else None
                     for name in ("generic-host.json", "generic-host.ready.json"))


@pytest.fixture
def darwin(tmp_path, monkeypatch) -> FakeDarwin:
    return FakeDarwin(tmp_path, monkeypatch)


def _chain(error: BaseException | None) -> str:
    text = []
    while error is not None:
        text.append(str(error))
        error = error.__cause__
    return " | ".join(text)


def _later_down(darwin: FakeDarwin):
    return services.prepare_pack_host_shutdown(support_root=darwin.support, source_checkout=darwin.source,
                                               runtime_instance_id="instance-1")


def test_runtime_refuses_a_darwin_signal_without_retained_authority(darwin):
    with pytest.raises(runtime_custody.CustodyError, match=REFUSAL) as raised:
        runtime_custody.signal_audit_token([HOST] + [darwin.uid] * 7, runtime_platform.TERM)
    assert isinstance(raised.value.__cause__, darwin_process_binding.DarwinBindingError)
    assert darwin.delivered == []


def test_later_down_of_a_live_detached_darwin_host_is_refused_and_keeps_markers(darwin):
    darwin.process(HOST, HOST_START, parent=1)
    darwin.process(MEMBER, MEMBER_START, parent=HOST)
    darwin.register()
    before = darwin.markers()

    stop = _later_down(darwin)  # the live original host is recognised as ours
    with pytest.raises((runtime_custody.CustodyError, host_bootstrap.PackHostBootstrapError)) as raised:
        stop()

    assert REFUSAL in _chain(raised.value)
    assert darwin.markers() == before
    assert darwin.attempts and all(signum == runtime_platform.TERM for _pid, signum in darwin.attempts)
    assert darwin.delivered == []
    assert set(darwin.rows) == {HOST, MEMBER}


def test_later_down_refuses_a_registration_replaced_before_the_lock(darwin):
    darwin.process(HOST, HOST_START, parent=1)
    state = darwin.register()
    stop = _later_down(darwin)
    replacement = {**state, "pid": MEMBER, "process_birth_id": _birth(MEMBER_START)}
    darwin.write_markers(replacement)
    before = darwin.markers()

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="changed during Runtime shutdown"):
        stop()

    assert darwin.markers() == before
    assert darwin.attempts == [] and darwin.delivered == []


def test_retirement_refuses_a_changed_registration_before_any_census(darwin):
    darwin.process(MEMBER, MEMBER_START, parent=1)
    state = darwin.register()
    darwin.write_markers({**state, "runtime_instance_id": "instance-2"})
    before = darwin.markers()
    darwin.census_reads = 0

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="inconsistent"):
        host_bootstrap._stop_registered_host(state)

    assert darwin.markers() == before
    assert darwin.census_reads == 0
    assert darwin.attempts == [] and darwin.delivered == []


def test_darwin_gone_leader_with_a_surviving_member_is_refused_and_keeps_markers(darwin):
    darwin.process(MEMBER, MEMBER_START, parent=1)  # the leader is gone; its member was reparented
    state = darwin.register()
    before = darwin.markers()

    with pytest.raises((runtime_custody.CustodyError, host_bootstrap.PackHostBootstrapError)) as raised:
        host_bootstrap._stop_registered_host(state)

    assert REFUSAL in _chain(raised.value) or "leader is gone" in _chain(raised.value)
    assert darwin.markers() == before
    assert all(signum == runtime_platform.TERM for _pid, signum in darwin.attempts)
    assert darwin.delivered == []
    assert set(darwin.rows) == {MEMBER}


def test_darwin_gone_leader_with_an_empty_group_retires_without_signal(darwin):
    state = darwin.register()

    host_bootstrap._stop_registered_host(state)

    assert darwin.markers() == (None, None)
    assert darwin.attempts == [] and darwin.delivered == []
