"""An appeared owned child is observed and admitted, never discarded."""
from __future__ import annotations

import subprocess
import sys
from types import SimpleNamespace

import pytest

from astrid.core.execution import custody_broker
from astrid.core.execution import process_group as groups

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux census")
CLOCK = {"boot_id": "appearance", "pidns_inode": 42, "time_ns_inode": 7,
         "boottime_offset_ns": 0, "clock_ticks_per_second": 100}


def birth(pid):
    return f"proc-start-ticks:{pid};boot:appearance;pidns:42"


@pytest.fixture
def appeared(monkeypatch):
    rows = {pid: {"pid": pid, "birth_id": birth(pid), "parent_pid": parent,
                  "process_group": 100, "session_id": 100, "uid": 501}
            for pid, parent in [(100, 1), (200, 100), (300, 200)]}
    snapshot = groups._Census({100: groups._ProcessInfo(100, 1, 100, birth(100), uid=501, session=100)})
    snapshot.status, snapshot.failure = "partial", "appeared"
    snapshot.topology_clock = dict(CLOCK)
    snapshot.topology_scope = {"boot_id": "appearance", "pidns_inode": 42}
    snapshot.observer = {"pid": 100, "birth": birth(100), "clock": dict(CLOCK), "pgid": 100, "session": 100}
    snapshot.unknown[200] = "process appeared during census"
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: dict(CLOCK))
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda pid: dict(rows[pid]) if pid in rows else None)
    monkeypatch.setattr(groups, "_linux_observed_birth_clocks", {})
    return snapshot, rows


@pytest.mark.parametrize("depth", [1, 2])
def test_appeared_owned_child_is_live_obligation_before_coverage(appeared, depth):
    snapshot, _ = appeared
    if depth == 2:
        snapshot.unknown[300] = "process appeared during census"
    assert not groups._census_complete(snapshot)
    assert groups._registered_census_complete(snapshot, 100, birth(100))
    assert set(snapshot) == ({100, 200} if depth == 1 else {100, 200, 300})
    assert not snapshot.unknown and not snapshot.exited and not snapshot.vanished
    assert snapshot[200].ppid == 100 and snapshot[200].birth == birth(200)
    assert snapshot.topology[200]["kind"] == "live"


@pytest.mark.parametrize("fault", ["unknown", "init", "outside-parent", "missing-root", "reused-root",
                                    "unverified-child", "unverified-parent", "unverified-root", "child-reparented", "child-reused",
                                    "parent-reused", "uid-changed", "late-reparent", "missing-child", "clock", "clock-changes",
                                    "scope", "existing-topology", "unavailable"])
def test_appeared_owned_resolution_keeps_unproved_rows(appeared, monkeypatch, fault):
    snapshot, rows = appeared
    if fault == "unknown":
        snapshot.unknown[200] = "truly unclassified"
    elif fault in {"init", "outside-parent"}:
        rows[200]["parent_pid"] = 1 if fault == "init" else 999
        if fault == "outside-parent":
            rows[999] = {**rows[100], "pid": 999, "birth_id": birth(999)}
            snapshot[999] = groups._ProcessInfo(999, 1, 100, birth(999), uid=501, session=100)
    elif fault == "missing-root":
        rows.pop(100)
    elif fault == "reused-root":
        rows[100]["birth_id"] = birth(999)
    elif fault == "unverified-child":
        snapshot.unverified_parents = frozenset({200})
    elif fault == "unverified-root":
        snapshot.unverified_parents = frozenset({100})
    elif fault == "unverified-parent":
        snapshot[150] = groups._ProcessInfo(150, 100, 100, birth(150), uid=501, session=100)
        rows[150] = {**rows[200], "pid": 150, "birth_id": birth(150)}
        rows[200]["parent_pid"] = 150
        snapshot.unverified_parents = frozenset({150})
    elif fault in {"child-reparented", "child-reused", "parent-reused", "uid-changed", "late-reparent"}:
        calls = {}
        def identity(pid):
            calls[pid] = calls.get(pid, 0) + 1
            row = dict(rows[pid])
            changed = pid == (100 if fault == "parent-reused" else 200) and calls[pid] > (2 if fault == "late-reparent" else 1)
            if changed:
                key = {"child-reparented": "parent_pid", "late-reparent": "parent_pid", "uid-changed": "uid"}.get(fault, "birth_id")
                row[key] = 1 if key != "birth_id" else birth(999)
            return row
        monkeypatch.setattr(groups, "scoped_linux_identity", identity)
    elif fault == "missing-child":
        rows.pop(200)
    elif fault in {"clock", "clock-changes"}:
        clocks = iter([None] if fault == "clock" else [CLOCK, {**CLOCK, "time_ns_inode": 8}])
        monkeypatch.setattr(groups, "_read_linux_clock", lambda: next(clocks))
    elif fault == "scope":
        snapshot.topology_scope = None
    elif fault == "existing-topology":
        snapshot.topology[200] = {"pid": 200}
    elif fault == "unavailable":
        snapshot.status = "unavailable"
    groups._resolve_appeared_linux_descendants(snapshot, {(100, birth(100))})
    assert 200 in snapshot.unknown and 200 not in snapshot
    assert not groups._observer_census_complete(snapshot)


@pytest.mark.parametrize("fault", ["unknown", "younger-identity"])
def test_resolved_owned_child_cannot_hide_separate_unknown_or_younger_identity(appeared, fault):
    snapshot, _ = appeared
    if fault == "unknown":
        snapshot.unknown[400] = "unclassified row"
    else:
        snapshot.identity_unavailable[500] = "Linux PID namespace observation unavailable"
        snapshot.topology[500] = {"pid": 500, "parent_pid": 999, "process_group": 500,
                                  "session_id": 500, "start_ticks": "500", "kind": "live"}
    assert not groups._registered_census_complete(snapshot, 100, birth(100))
    assert 200 in snapshot and not groups._census_complete(snapshot)
    assert snapshot.unknown == ({400: "unclassified row"} if fault == "unknown" else {})
    assert bool(snapshot.identity_unavailable) == (fault == "younger-identity")


def test_tree_fresh_evidence_includes_appeared_child_before_conversion(appeared, tmp_path):
    snapshot, _ = appeared
    owner = custody_broker.ProcessCustody(scope_root=tmp_path)
    process = SimpleNamespace(pid=100, _astrid_custody=owner)
    owner.process = process
    owner._handles[100] = (birth(100), object())
    evidence = groups._tree_census_evidence(process, snapshot)
    assert evidence[200]["birth_id"] == birth(200)
    assert evidence[200]["parent_pid"] == 100
    assert set(owner._handles) == {100}  # Census completion grants no handle.


def test_missing_retained_owner_cannot_classify_tree_appearance(appeared):
    snapshot, _ = appeared
    evidence = groups._tree_census_evidence(SimpleNamespace(pid=100), snapshot)
    assert 200 not in evidence and snapshot.unknown


def test_native_appeared_owned_child_reaches_retained_admission(monkeypatch):
    root = subprocess.Popen(
        [sys.executable, "-c", "import subprocess,sys; "
         "c=subprocess.Popen([sys.executable,'-c','import sys;sys.stdin.read()'],stdin=subprocess.PIPE); "
         "print(c.pid,flush=True);sys.stdin.read();c.stdin.close();c.wait()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, start_new_session=True,
    )
    owner = custody_broker.ProcessCustody()
    try:
        owner.bind_launch(root)
        root._astrid_custody = owner
        child = int(root.stdout.readline())
        snapshot = groups._process_snapshot()
        observed = snapshot.pop(child)
        snapshot.topology.pop(child, None)
        snapshot.unknown[child] = "process appeared during census"
        snapshot.status, snapshot.failure = "partial", "child enumerated at end of sweep"
        monkeypatch.setattr(groups, "_process_snapshot", lambda: snapshot)
        live = groups.observe_tree(root)
        assert live[child] == observed.birth
        assert owner._handles[child][0] == observed.birth
        assert owner._handles[child][1] is not None
        assert root.poll() is None and not owner.retained_incarnation_exited(child, observed.birth)
    finally:
        root.stdin.close()
        root.wait(timeout=5)
        root.stdout.close()
        owner.release_pidfds()
