"""Lead 7313766588: resolve observed exits without hiding opaque rows."""
from __future__ import annotations

import errno
import sys
from types import SimpleNamespace

import pytest

from astrid.core.execution import process_group as groups

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux census")
CLOCK = {"boot_id": "boot", "pidns_inode": 42, "time_ns_inode": 7,
         "boottime_offset_ns": 0, "clock_ticks_per_second": 100}
BIRTH = "proc-start-ticks:100;boot:boot;pidns:42"


def sample():
    result = groups._Census({100: groups._ProcessInfo(100, 1, 100, BIRTH, uid=501, session=100)})
    result.topology_clock = dict(CLOCK)
    result.topology_scope = {"boot_id": "boot", "pidns_inode": 42}
    result.status = "partial"
    result.unknown[200] = "process disappeared during census"
    result.failure = "partial"
    return result


def test_vanished_row_resolves_as_exited_without_inventing_birth(monkeypatch):
    census = sample()
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: dict(CLOCK))

    def absent(path):
        assert str(path) == "/proc/200/stat"
        raise FileNotFoundError(errno.ENOENT, "vanished")

    monkeypatch.setattr(groups, "Path", lambda path: SimpleNamespace(stat=lambda: absent(path)))
    groups._resolve_vanished_linux_rows(census)
    assert census.vanished == {200}
    assert census.unknown == {}
    assert census.exited == {}  # No invented birth, handle, or descendant history.
    assert groups._census_complete(census)


@pytest.mark.parametrize("fault", ["exists", "permission", "io", "topology", "live", "edge",
                                    "clock", "clock-changes", "scope", "unknown", "unavailable"])
def test_vanished_resolution_requires_actual_absence_and_comparable_coordinates(monkeypatch, fault):
    census = sample()
    clocks = [dict(CLOCK), dict(CLOCK)]
    if fault == "topology":
        census.topology[200] = {"pid": 200}
    elif fault == "live":
        census[200] = groups._ProcessInfo(200, 100, 100, BIRTH)
    elif fault == "edge":
        census.unverified_parents = frozenset({200})
    elif fault == "clock":
        clocks[0] = None
    elif fault == "clock-changes":
        clocks[1]["time_ns_inode"] += 1
    elif fault == "scope":
        census.topology_scope = None
    elif fault == "unknown":
        census.unknown[200] = "unclassified row"
    elif fault == "unavailable":
        census.status = "unavailable"
    iterator = iter(clocks)
    monkeypatch.setattr(groups, "_read_linux_clock", lambda: next(iterator))

    def stat(_path):
        if fault == "exists":
            return object()
        if fault in {"permission", "io"}:
            raise OSError(errno.EACCES if fault == "permission" else errno.EIO, "unreadable")
        raise FileNotFoundError(errno.ENOENT, "vanished")

    monkeypatch.setattr(groups, "Path", lambda path: SimpleNamespace(stat=lambda: stat(path)))
    groups._resolve_vanished_linux_rows(census)
    assert not census.vanished
    assert 200 in census.unknown
    assert not groups._observer_census_complete(census)
    assert not groups._scoped_linux_census_complete(census, {(100, BIRTH)}, {(100, BIRTH): CLOCK})


def appeared_sample(monkeypatch, *, parent=100, subreaper=False):
    from astrid.core.execution import platform_helpers as helpers

    census = sample()
    census.unknown[200] = "process appeared during census"
    census.observer = {"pid": 100, "birth": BIRTH, "clock": dict(CLOCK), "pgid": 100, "session": 100}
    if parent == 1:
        census[1] = groups._ProcessInfo(1, 0, 1, BIRTH.replace("ticks:100", "ticks:1"), uid=0, session=1)
    rows = {
        200: {"pid": 200, "parent_pid": parent, "process_group": 200, "session_id": 200,
              "birth_id": BIRTH.replace("ticks:100", "ticks:200"), "uid": 501},
        parent: {"pid": parent, "parent_pid": 0, "process_group": parent, "session_id": parent,
                 "birth_id": census[parent].birth, "uid": 501},
    }
    monkeypatch.setattr(helpers, "_read_linux_clock", lambda: dict(CLOCK))
    monkeypatch.setattr(helpers, "_linux_parent_subreaper", lambda pid: subreaper)
    monkeypatch.setattr(groups, "scoped_linux_identity", lambda pid: dict(rows[pid]))
    return census, rows


def test_post_epoch_row_with_proven_outside_non_subreaper_parent_is_resolved(monkeypatch):
    census, _ = appeared_sample(monkeypatch)
    birth = BIRTH.replace("ticks:100", "ticks:150")
    assert groups._scoped_linux_census_complete(census, {(300, birth)}, {(300, birth): CLOCK},
                                                groups={300}, sessions={300})
    assert not groups._census_complete(census)
    assert census.unknown == {200: "process appeared during census"}
    assert not census.exited  # No invented exit or signal authority.


@pytest.mark.parametrize("parent,subreaper", [(1, False), (100, True), (100, None)])
def test_post_epoch_reparented_orphan_or_unproved_subreaper_refuses(monkeypatch, parent, subreaper):
    census, _ = appeared_sample(monkeypatch, parent=parent, subreaper=subreaper)
    assert not groups._scoped_linux_census_complete(census, {(300, BIRTH)}, {(300, BIRTH): CLOCK})


@pytest.mark.parametrize("fault", ["owned-parent", "owned-pid", "observer-group", "observer-session",
                                    "launch-group", "launch-session", "retained-group", "retained-session", "unverified-edge", "unknown",
                                    "parent-changed", "child-changed", "clock", "launch-clock"])
def test_post_epoch_resolution_keeps_every_ownership_and_observation_guard(monkeypatch, fault):
    from astrid.core.execution import platform_helpers as helpers

    census, rows = appeared_sample(monkeypatch)
    owned = 100 if fault == "owned-parent" else 200 if fault == "owned-pid" else 300
    if fault in {"observer-group", "observer-session", "launch-group", "launch-session"}:
        key = "process_group" if fault.endswith("group") else "session_id"
        rows[200][key] = 100 if fault.startswith("observer") else 300
    elif fault in {"retained-group", "retained-session"}:
        census[300] = groups._ProcessInfo(300, 100, 250, BIRTH, uid=501, session=260)
        rows[200]["process_group" if fault == "retained-group" else "session_id"] = (
            250 if fault == "retained-group" else 260
        )
    elif fault == "unverified-edge":
        census.unverified_parents = frozenset({200})
    elif fault == "unknown":
        census.unknown[200] = "truly unclassified"
    elif fault == "parent-changed":
        rows[100]["birth_id"] = BIRTH.replace("ticks:100", "ticks:500")
    elif fault == "child-changed":
        calls = []

        def identity(pid):
            calls.append(pid)
            return {**rows[pid], "parent_pid": 1} if pid == 200 and calls.count(pid) > 1 else dict(rows[pid])

        monkeypatch.setattr(groups, "scoped_linux_identity", identity)
    elif fault == "clock":
        monkeypatch.setattr(helpers, "_read_linux_clock", lambda: None)
    clocks = {} if fault == "launch-clock" else {(owned, BIRTH): CLOCK}
    assert not groups._scoped_linux_census_complete(census, {(owned, BIRTH)}, clocks,
                                                    groups={300}, sessions={300})


def test_remote_parent_subreaper_status_is_never_guessed():
    from astrid.core.execution import platform_helpers as helpers

    assert helpers._linux_parent_subreaper(1) is None
    assert type(helpers._linux_parent_subreaper(helpers.os.getpid())) is bool
