"""A late enumeration-only row needs independent absence in the original coordinates."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

from astrid.core.execution import platform_helpers as helpers
from astrid.core.execution import process_group as groups

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux census")
CLOCK = {"boot_id": "late-row", "pidns_inode": 42, "time_ns_inode": 7,
         "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
BIRTH = "proc-start-ticks:100;boot:late-row;pidns:42"
OWNED_BIRTH = BIRTH.replace("ticks:100", "ticks:150")
REASON = "process appeared during census"


@pytest.fixture
def late(monkeypatch):
    observer = os.getpid()
    # Synthetic PIDs are distinct from the actual observer.
    owned, appeared, child = (observer + n for n in (100, 200, 300))
    census = groups._Census({observer: groups._ProcessInfo(
        observer, 1, observer, BIRTH, uid=os.getuid(), session=observer)})
    census.topology_clock = dict(CLOCK)
    census.topology_scope = {"boot_id": "late-row", "pidns_inode": 42}
    census.observer = {"pid": observer, "birth": BIRTH, "clock": dict(CLOCK),
                       "pgid": observer, "session": observer}
    census.status, census.failure = "partial", "post-epoch row"
    census.unknown[appeared] = REASON
    native = {"pid": observer, "birth_id": BIRTH, "process_group": observer,
              "session_id": observer, "parent_pid": 1, "uid": os.getuid()}
    monkeypatch.setattr(helpers, "_read_linux_clock", lambda: dict(CLOCK))
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda pid: dict(native) if pid == observer else None)
    calls = []
    def absent(pid, clock):
        calls.append((pid, clock))
        return pid == appeared and clock == CLOCK
    monkeypatch.setattr(helpers, "_linux_kernel_pid_absent", absent)
    return census, observer, owned, appeared, child, native, calls


def decide(census, owned, *, clocks=None, groups_=(), sessions=()):
    births = {(owned, OWNED_BIRTH)}
    return helpers._scoped_linux_census_complete(
        census, births, {(owned, OWNED_BIRTH): CLOCK} if clocks is None else clocks,
        groups=groups_, sessions=sessions, late_absence=True)


def test_late_row_absence_qualifies_only_this_scoped_decision(late):
    census, observer, owned, appeared, child, native, calls = late
    assert not groups._census_complete(census)
    assert not groups._observer_census_complete(census)
    assert decide(census, owned)
    assert calls == [(appeared, CLOCK)]
    assert census.unknown == {appeared: REASON}
    assert not census.vanished and not census.exited
    assert census.status == "partial"
    assert not groups._census_complete(census)


@pytest.mark.parametrize("fault", ["owned", "group", "session", "edge", "topology", "live", "zombie",
                                   "child", "child-topology", "other-unknown", "identity-unavailable",
                                   "wrong-reason", "observer-missing", "observer-foreign", "observer-replaced",
                                   "native-visible", "native-error", "kernel-visible", "clock", "clock-after",
                                   "scope", "original-clock", "observer-changed-after"])
def test_late_row_absence_preserves_refusals(late, monkeypatch, fault):
    census, observer, owned, appeared, child, native, calls = late
    options = {}
    if fault == "owned":
        owned = appeared
    elif fault == "group":
        options["groups_"] = {appeared}
    elif fault == "session":
        options["sessions"] = {appeared}
    elif fault == "edge":
        census.unverified_parents = frozenset({appeared})
    elif fault == "topology":
        census.topology[appeared] = {"pid": appeared}
    elif fault == "live":
        census[appeared] = groups._ProcessInfo(appeared, 1, appeared, OWNED_BIRTH)
    elif fault == "zombie":
        census.exited[appeared] = OWNED_BIRTH
    elif fault == "child":
        census[child] = groups._ProcessInfo(child, appeared, child, OWNED_BIRTH)
    elif fault == "child-topology":
        census.topology[child] = {"pid": child, "parent_pid": appeared, "kind": "exited"}
    elif fault == "other-unknown":
        census.unknown[child] = "truly unclassified"
    elif fault == "identity-unavailable":
        census.identity_unavailable[child] = "Linux PID namespace observation unavailable"
    elif fault == "wrong-reason":
        census.unknown[appeared] = "truly unclassified"
    elif fault == "observer-missing":
        census.observer = None
    elif fault == "observer-foreign":
        census.observer["pid"] = child
    elif fault == "observer-replaced":
        native["birth_id"] += "0"
    elif fault == "native-visible":
        monkeypatch.setattr(groups, "scoped_linux_identity", lambda pid: dict(native) if pid == observer else {
            "pid": appeared, "birth_id": OWNED_BIRTH, "parent_pid": 1,
            "process_group": appeared, "session_id": appeared})
    elif fault == "native-error":
        def identity(pid):
            if pid == observer:
                return dict(native)
            raise OSError("identity unavailable")
        monkeypatch.setattr(groups, "scoped_linux_identity", identity)
    elif fault == "kernel-visible":
        monkeypatch.setattr(helpers, "_linux_kernel_pid_absent", lambda *_: False)
    elif fault == "clock":
        monkeypatch.setattr(helpers, "_read_linux_clock", lambda: None)
    elif fault == "clock-after":
        monkeypatch.setattr(helpers, "_linux_kernel_pid_absent",
                            lambda *_: (monkeypatch.setattr(helpers, "_read_linux_clock", lambda: None) or True))
    elif fault == "scope":
        census.topology_scope = None
    elif fault == "original-clock":
        options["clocks"] = {}
    elif fault == "observer-changed-after":
        def absence(*_):
            native["birth_id"] += "0"
            return True
        monkeypatch.setattr(helpers, "_linux_kernel_pid_absent", absence)
    assert not decide(census, owned, **options)
    assert appeared in census.unknown
    assert not census.vanished


def test_native_late_row_requires_child_to_be_reaped():
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        pid = os.getpid()
        native = groups.scoped_linux_identity(pid)
        clock = helpers._read_linux_clock()
        assert native is not None and clock is not None
        census = groups._Census({pid: groups._ProcessInfo(
            pid, native["parent_pid"], native["process_group"], native["birth_id"],
            uid=native["uid"], session=native["session_id"])})
        census.observer = {"pid": pid, "birth": native["birth_id"], "clock": clock,
                           "pgid": native["process_group"], "session": native["session_id"]}
        census.topology_clock = clock
        census.topology_scope = {"boot_id": clock["boot_id"], "pidns_inode": clock["pidns_inode"]}
        census.status, census.failure = "partial", "post-epoch row"
        census.unknown[child.pid] = REASON
        assert not helpers._late_appeared_linux_row_absent(census, child.pid, {pid})
        child.stdin.close()
        os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
        assert not helpers._late_appeared_linux_row_absent(census, child.pid, {pid})
        assert child.wait(timeout=5) == 0
        assert helpers._late_appeared_linux_row_absent(census, child.pid, {pid})
        assert census.unknown == {child.pid: REASON}
        assert not census.exited and not census.vanished
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        child.stdin.close()


def test_default_scope_never_uses_late_absence(late):
    census, observer, owned, appeared, child, native, calls = late
    assert not helpers._scoped_linux_census_complete(
        census, {(owned, OWNED_BIRTH)}, {(owned, OWNED_BIRTH): CLOCK})
    assert not calls


def test_late_row_reappearance_after_native_absence_is_refused(late, monkeypatch):
    census, observer, owned, appeared, child, native, calls = late
    # The helper imports the callable once; mutate the simulated native state,
    # rather than rebinding the module attribute after that import.
    identities = {observer: native}
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda pid: (
        dict(identities[pid]) if pid in identities else None))
    def absent(*_):
        identities[appeared] = {
            "pid": appeared, "birth_id": OWNED_BIRTH, "parent_pid": 1,
            "process_group": appeared, "session_id": appeared}
        return True
    monkeypatch.setattr(helpers, "_linux_kernel_pid_absent", absent)
    assert not decide(census, owned)
    assert appeared in census.unknown


def test_other_unresolved_row_refuses_before_late_absence(late):
    census, observer, owned, appeared, child, native, calls = late
    census.unknown[child] = "unclassified"
    assert not decide(census, owned)
    assert not calls


@pytest.mark.parametrize("fault", ["none", "native-visible", "kernel-unproved", "clock", "earlier-row"])
def test_first_refusal_diagnostic_preserves_decision_and_probe_order(late, monkeypatch, fault):
    census, observer, owned, appeared, child, native, calls = late
    probes = []
    def identity(pid):
        probes.append(("identity", pid))
        if pid == observer:
            return dict(native)
        if fault == "native-visible" and pid == appeared:
            return {"pid": appeared, "birth_id": OWNED_BIRTH, "parent_pid": 1,
                    "process_group": appeared, "session_id": appeared}
        return None
    def clock():
        probes.append(("clock",))
        return None if fault == "clock" else dict(CLOCK)
    def kernel(pid, value):
        probes.append(("kernel", pid))
        return fault != "kernel-unproved"
    monkeypatch.setattr(groups, "scoped_linux_identity", identity)
    monkeypatch.setattr(helpers, "_read_linux_clock", clock)
    monkeypatch.setattr(helpers, "_linux_kernel_pid_absent", kernel)
    if fault == "earlier-row":
        census.identity_unavailable[child] = "Linux PID namespace observation unavailable"
        census.topology[child] = {"pid": child, "parent_pid": 1, "process_group": child,
                                  "session_id": child, "start_ticks": "300", "kind": "live"}

    def decide_with(**kwargs):
        return helpers._scoped_linux_census_complete(
            census, {(owned, OWNED_BIRTH)}, {(owned, OWNED_BIRTH): CLOCK},
            late_absence=True, **kwargs)
    expected = decide_with()
    expected_probes = list(probes)
    probes.clear()
    record = {}
    assert decide_with(diagnostic=record) is expected
    assert probes == expected_probes
    assert census.unknown == {appeared: REASON}
    assert not census.vanished and not census.exited
    if fault == "none":
        assert expected and "reason" not in record
    elif fault == "earlier-row":
        assert not expected and record["row"]["pid"] == child
        assert record["row"]["topology"]["start_ticks"] == "300"
        assert record["late"] == "uncalled" and not probes
    else:
        assert not expected and record["row"]["pid"] == appeared
        assert record["late"]["reason"] == {
            "native-visible": "native-visible", "kernel-unproved": "kernel-absence-unproved",
            "clock": "missing-or-different-current-clock",
        }[fault]
        if fault in {"native-visible", "clock"}:
            assert record["late"]["kernel_absence"] == "uncalled"


def test_first_refusal_record_survives_census_message_without_new_probes(late, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from astrid.core.execution import custody_broker

    census, observer, owned, appeared, child, native, calls = late
    owner = custody_broker.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=owned, returncode=None, _astrid_process_birth=OWNED_BIRTH,
                              _astrid_custody=owner)
    owner.process = process
    owner._handles[owned] = (OWNED_BIRTH, object())
    owner._linux_birth_clocks[(owned, OWNED_BIRTH)] = dict(CLOCK)
    owner._linux_unadmitted_terminal[child] = {"birth_id": BIRTH}
    # Missing original clock for a retained terminal birth refuses before any
    # late probes. A second failed call must not overwrite this first record.
    assert not groups._tree_census_complete(process, census, phase="terminal-fresh-0")
    assert not calls
    first = groups._census_message("terminal coverage unresolved", census)
    assert '"reason": "original-clock-missing-or-different"' in first
    assert '"phase": "terminal-fresh-0"' in first
    assert '"returncode": null' in first
    process.returncode = -15
    assert not groups._tree_census_complete(process, census, phase="later")
    assert not calls
    assert groups._census_message("terminal coverage unresolved", census) == first
    assert census.unknown == {appeared: REASON}


@pytest.mark.parametrize("fault,reason", [
    ("none", None), ("native-absent", "native-absent"),
    ("owned-parent", "owned-private-parent"), ("parent-missing", "parent-unavailable"),
    ("subreaper", "subreaper-unproved"), ("child-change", "closing-child-changed"),
    ("parent-change", "closing-parent-changed"), ("clock-change", "closing-clock-changed"),
    ("native-error", "native-probe-error"),
])
def test_appeared_trace_preserves_decision_and_existing_probe_order(late, monkeypatch, fault, reason):
    census, observer, owned, appeared, child, native, calls = late
    row = {"pid": appeared, "birth_id": OWNED_BIRTH, "parent_pid": observer,
           "process_group": appeared, "session_id": appeared, "uid": native["uid"]}
    probes = []
    def identity(pid):
        probes.append(("identity", pid))
        if pid == appeared:
            if fault == "native-error":
                raise OSError("secret sentinel must not be copied")
            if fault == "native-absent":
                return None
            if fault == "owned-parent":
                return {**row, "parent_pid": owned}
            if fault == "child-change" and probes.count(("identity", pid)) > 1:
                return {**row, "parent_pid": 1}
            return dict(row)
        if pid == observer:
            if fault == "parent-missing":
                return None
            if fault == "parent-change" and probes.count(("identity", pid)) > 1:
                return {**native, "birth_id": OWNED_BIRTH}
            return dict(native)
        return None
    def clock():
        probes.append(("clock",))
        if fault == "clock-change" and probes.count(("clock",)) > 1:
            return None
        return dict(CLOCK)
    def subreaper(pid):
        probes.append(("subreaper", pid))
        return None if fault == "subreaper" else False
    monkeypatch.setattr(groups, "scoped_linux_identity", identity)
    monkeypatch.setattr(helpers, "_read_linux_clock", clock)
    monkeypatch.setattr(helpers, "_linux_parent_subreaper", subreaper)
    expected = helpers._linux_appeared_row_excludable(census, appeared, {owned})
    expected_probes = list(probes)
    probes.clear()
    record = {}
    assert helpers._linux_appeared_row_excludable(census, appeared, {owned}, diagnostic=record) is expected
    assert probes == expected_probes
    assert expected is (fault == "none")
    assert record.get("reason") == reason
    assert "secret sentinel" not in repr(record)
    assert census.unknown == {appeared: REASON} and not census.exited and not census.vanished


def test_compact_first_refusal_survives_actual_engine_sanitizer(late, tmp_path, monkeypatch):
    import json
    from types import SimpleNamespace
    from astrid.core.execution import custody_broker
    from astrid.core.generation.engine_custody import _cleanup_failure

    census, observer, owned, appeared, child, native, calls = late
    owner = custody_broker.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=owned, returncode=0, _astrid_process_birth=OWNED_BIRTH,
                              _astrid_custody=owner)
    owner.process = process
    owner._handles[owned] = (OWNED_BIRTH, object())
    owner._linux_birth_clocks[(owned, OWNED_BIRTH)] = dict(CLOCK)
    secret = "secret-sentinel-that-must-not-cross-boundary"
    census.failure = "untrusted diagnostic " + secret + (" unrelated detail" * 100)
    assert not groups._tree_census_complete(process, census)
    assert not calls  # terminal-only absence path is off
    message = groups._census_message("owned group absence census unavailable", census)
    result = _cleanup_failure("terminate", custody_broker.CustodyError(message), secrets=(secret,))
    assert len(result["message"]) <= 600
    assert secret not in result["message"]
    summary = json.loads(result["message"].split("first_refusal_summary=", 1)[1].split("; ", 1)[0])
    assert summary == {"phase": "second-final", "reason": "missing-topology", "root": owned,
                       "rc": 0, "row": appeared, "late": False, "appeared": "native-absent"}
    assert census.unknown == {appeared: REASON}
    assert not census.exited and not census.vanished
