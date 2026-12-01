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
