"""Process-only helpers for cancellation of owned subprocesses."""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import sys
import time
import uuid
from collections.abc import Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from runtime_protocol import platform, process_binding

from astrid.core.execution.custody_broker import (
    CustodyError as CleanupUncertainError,
)
from astrid.core.execution.custody_broker import (
    CustodyLockBusy,
    ProcessCustody,
    RoleBoundCustodyBroker,
    _atomic_owner_json,
    _candidate_reconciliation_deadline,
    _darwin_process_records,
    _ps_lstart_birth,
)
from astrid.core.execution.platform_helpers import (
    _eligible_linux_clock,
    _linux_private_selectors,
    _linux_record_launch_ancestors,
    _read_linux_clock,
    _scoped_linux_census_complete,
    _scoped_linux_rows_excludable,
)


@dataclass(frozen=True)
class _ProcessInfo:
    pid: int
    ppid: int
    pgid: int
    birth: str
    status: int | None = None
    start_sec: int | None = None
    start_usec: int | None = None
    uid: int | None = None
    session: int | None = None


# ``ps`` reads the whole process table, which can take longer than a short
# deadline on a loaded machine.  Bounded retries tolerate that transient
# slowness; they do not change what a census proves (see _process_snapshot).
_CENSUS_TIMEOUT_SECONDS = 5.0
_CENSUS_ATTEMPTS = 3
_CENSUS_RETRY_DELAY_SECONDS = 0.1


class _Census(dict):
    """A process census. When it is empty, ``failure`` says why it failed.

    ``exited`` maps pid -> birth token for rows this census saw as unreaped
    zombies (Linux).  Such a row is not in the census proper, which lists live
    processes only; it is positive proof that exactly that incarnation exited.

    Linux ``status`` describes completion of the classified observation. Rows
    with readable topology but unavailable identity fields are recorded in
    ``identity_unavailable``; proven pre-observer rows in ``outside_scope``.
    Both retain their coverage obligations. Only the coverage helpers can
    establish completeness for a launch, never this status alone.
    """

    failure: str | None = None

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.exited: dict[int, str] = {}
        self.status = "complete"
        self.unknown: dict[int, str] = {}
        self.unverified_parents: frozenset[int] = frozenset()
        self.topology: dict[int, dict[str, Any]] = {}
        self.topology_scope: dict[str, Any] | None = None
        self.topology_clock: dict[str, Any] | None = None
        self.declined_edges: set[int] = set()
        # Classified against this observer, not discarded. A caller with an
        # older retained launch must recheck these rows against that launch.
        self.outside_scope: dict[int, str] = {}
        self.identity_unavailable: dict[int, str] = {}


def _failed_census(reason: str) -> _Census:
    census = _Census()
    census.failure = reason
    census.status = "unavailable"
    return census


def _census_message(message: str, census: Mapping[int, _ProcessInfo]) -> str:
    reason = getattr(census, "failure", None)
    return f"{message}: {reason}" if reason else message


def _process_snapshot() -> dict[int, _ProcessInfo]:
    """Read a process census without invoking a shell."""
    if sys.platform == "win32":
        raise CleanupUncertainError("Windows process trees require retained Job custody, not a POSIX census")
    if sys.platform == "darwin":
        return {
            row["pid"]: _ProcessInfo(row["pid"], row["parent_pid"], row["pgid"],
                                     _ps_lstart_birth(row["start_sec"]) if row["pid"] > 0 else "",
                                     row["status"], row["start_sec"], row["start_usec"], row.get("uid"))
            for row in _darwin_process_records()
        }
    if sys.platform.startswith("linux"):
        return _linux_process_snapshot()
    ps = next(
        (candidate for candidate in ("/bin/ps", "/usr/bin/ps") if os.path.isfile(candidate)),
        "ps",
    )
    outcomes: list[str] = []
    for attempt in range(_CENSUS_ATTEMPTS):
        if attempt:
            time.sleep(_CENSUS_RETRY_DELAY_SECONDS)
        try:
            result = subprocess.run(
                [ps, "-axo", "pid=,ppid=,pgid=,lstart="],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
                timeout=_CENSUS_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            outcomes.append(f"timed out after {_CENSUS_TIMEOUT_SECONDS:g}s")
            continue
        except (OSError, subprocess.SubprocessError) as exc:
            # A missing or unrunnable ps is not transient; do not retry.
            return _failed_census(f"ps could not run: {exc}")
        if result.returncode != 0:
            stderr = " ".join((result.stderr or "").split())[:200]
            outcomes.append(f"rc={result.returncode}" + (f": {stderr}" if stderr else ""))
            continue
        return _parse_census(result.stdout)
    if len(set(outcomes)) == 1:
        return _failed_census(f"ps {outcomes[0]} x{len(outcomes)}")
    return _failed_census("ps " + "; ".join(outcomes))


def linux_birth_scope(birth: Any) -> tuple[str, str, str] | None:
    """Validate a complete Runtime Linux birth, never infer missing scope.

    The old boot:tick encoding and bare registry ticks are diagnostic only.
    """
    if not isinstance(birth, str):
        return None
    match = re.fullmatch(r"proc-start-ticks:([0-9]+);boot:([^;:]+);pidns:([1-9][0-9]*)", birth)
    return match.groups() if match is not None else None


def release17_linux_birth(birth: Any) -> tuple[str, str] | None:
    """``(boot_id, start_ticks)`` of a Release 14-17 record, which always holds
    the kernel's canonical lowercase UUID boot id; any other token is not one."""
    legacy = re.fullmatch(r"([^\s:;]+):([0-9]+)", birth) if isinstance(birth, str) else None
    try:
        if legacy is None or str(uuid.UUID(legacy.group(1))) != legacy.group(1):
            return None
    except ValueError:
        return None
    return legacy.group(1), legacy.group(2)


def release17_refusal_hint(birth: Any, pgid: Any, marker: Any = None) -> str:
    """Operator remedy for an unadoptable Release 14-17 record; nothing is deleted."""
    if release17_linux_birth(birth) is None:
        return ""
    held = f"{marker} holds" if marker else "the task-scope journal holds"
    target = Path(marker).name if marker else "that journal entry"
    return (f"; {held} a Release 14-17 record of process group {pgid} that cannot be proved in this boot: "
            f"reboot, or delete {target} only after confirming no process of that group is alive "
            f"(check: `pgrep -g {pgid}` prints nothing)")


def adopt_release17_linux_birth(pid: Any, birth: Any) -> tuple[str, str | None]:
    """Bounded upgrade rule for a Release 14-17 ``<boot_id>:<start_ticks>`` journal.

    Returns ``("scoped", birth)`` for a complete birth, unchanged, or for an
    adopted one; ``("ended", None)`` when the record names another boot, whose
    processes cannot exist now; and ``("diagnostic", None)`` otherwise. A same
    boot record is adopted only from a live process with the recorded start
    ticks, in the observer's PID namespace, owned by the observer's UID. The
    record lacks namespace and owner, so absence or a mismatch proves nothing.
    Only a canonical UUID boot id is a Release 14-17 record.
    """
    if linux_birth_scope(birth) is not None:
        return "scoped", birth
    legacy = release17_linux_birth(birth)
    if legacy is None or type(pid) is not int or pid <= 1:
        return "diagnostic", None
    try:
        observer = scoped_linux_identity(os.getpid())
        if observer is None:
            return "diagnostic", None
        _, boot, pidns = linux_birth_scope(observer["birth_id"])
        if legacy[0] != boot:
            return "ended", None
        identity = scoped_linux_identity(pid)
    except OSError:
        return "diagnostic", None
    if (identity is None or linux_birth_scope(identity["birth_id"]) != (legacy[1], boot, pidns)
            or type(identity.get("uid")) is not int or identity["uid"] != observer.get("uid")):
        return "diagnostic", None
    return "scoped", identity["birth_id"]


def scoped_linux_identity(pid: int) -> Mapping[str, Any] | None:
    """Runtime observation with the complete scope required by Agent custody."""
    try:
        identity = platform.process_identity(pid)
    except (UnicodeError, ValueError, IndexError) as exc:
        raise OSError("Linux process identity observation malformed") from exc
    if identity is not None and (identity.get("pid") != pid
                                or linux_birth_scope(identity.get("birth_id")) is None):
        raise OSError("Linux process identity scope unavailable")
    return identity


def _linux_process_snapshot() -> _Census:
    """Adapt the producer's non-atomic, explicitly qualified observations."""
    try:
        observer_clock = _read_linux_clock()
        observer = scoped_linux_identity(os.getpid()) if observer_clock is not None else None
        if _read_linux_clock() != observer_clock:
            observer_clock = None
        # An older diagnostic pin cannot supply age evidence.
        observed = (process_binding.census(include_topology=True)
                    if callable(getattr(process_binding, "observation_clock", None))
                    else process_binding.census())
        entries = _Census()
        entries.topology = {pid: dict(row) for pid, row in getattr(observed, "topology", {}).items()}
        scope = getattr(observed, "topology_scope", None)
        entries.topology_scope = dict(scope) if isinstance(scope, Mapping) else None
        entries.topology_clock = _eligible_linux_clock(getattr(observed, "topology_clock", None))
        entries.status = observed.status
        entries.failure = observed.failure
        entries.unknown = dict(observed.unknown)
        entries.unverified_parents = frozenset(observed.unverified_parents)
        for pid, row in observed.live.items():
            if row.get("pid") != pid or linux_birth_scope(row.get("birth_id")) is None:
                raise OSError("Linux census row lacks complete birth scope")
            entries[pid] = _ProcessInfo(
                pid, row["parent_pid"], row["process_group"], row["birth_id"],
                uid=row["uid"], session=row["session_id"])
        for pid, birth in observed.exited.items():
            if linux_birth_scope(birth) is None:
                raise OSError("Linux zombie witness lacks complete birth scope")
            entries.exited[pid] = birth
        if entries.status not in {"complete", "partial", "unavailable"}:
            raise OSError("Linux census status unavailable")
        if entries.status == "complete" and (entries.unknown or entries.unverified_parents or entries.failure):
            raise OSError("Linux census status contradicts its observations")
        if observer is not None:
            _classify_linux_census_scope(entries, observer["pid"], observer["birth_id"], observer_clock)
        return entries
    except (OSError, ValueError, UnicodeError, KeyError, AttributeError, TypeError) as exc:
        return _failed_census(f"Linux census unavailable: {exc}")


def _census_complete(snapshot: Mapping[int, _ProcessInfo]) -> bool:
    return (bool(snapshot) and getattr(snapshot, "status", "complete") == "complete"
            and not getattr(snapshot, "failure", None) and not getattr(snapshot, "outside_scope", {})
            and not getattr(snapshot, "identity_unavailable", {}))


def _census_complete_for(snapshot, *, anchor_birth: Any, pid: int | None = None,
                         group: int | None = None, descendants_of: int | None = None) -> bool:
    """Whether a Linux census answers one journal-recovery question completely.

    ``_census_complete`` refuses every classified row, so on a non-root host
    (other users' processes are always ``outside_scope``) recovery could never
    succeed. Here a classified (``outside_scope`` or ``identity_unavailable``)
    row is excluded only when its own recorded topology proves it is not the
    target: not ``pid``, not a member of ``group``, not a descendant of
    ``descendants_of``. Anything unproven keeps the census incomplete:

    * no unknown row (no topology, never excluded) and no failure other
      than the producer's partial description; an unverified parent edge is
      allowed only on a row the census holds live, whose own group and pid
      are fully observed, and for ``descendants_of`` that row must pass the
      same ancestry proof as a classified row;
    * ``anchor_birth`` (the journal's birth, or this observer's own scoped
      birth when None) must be a scoped birth in the census's own boot and
      PID namespace, so the target numbers are the census's numbers;
    * each classified row must have an int ``pid`` equal to its key, int
      ``parent_pid``/``process_group``/``session_id`` >= 0, a digit
      ``start_ticks`` and kind ``live``/``exited``, agreeing with any live row
      or zombie witness for the same pid; a missing, malformed or
      contradictory field makes the row unproven;
    * ``pid``: the row's pid differs from the target;
    * ``group``: the row is not the group's leader pid and its recorded group
      differs (0 means its group has no pid in this namespace, so it cannot be
      the target group, which does);
    * ``descendants_of``: walking recorded parents from the row reaches pid 1
      or parent 0 (no visible parent), or a process older than the target's
      live row in this census, without reaching the target, an unresolved pid
      or a cycle, and each parent strictly older than its child (an equal or
      younger parent may be a reused pid, so the edge is unproven). A row
      whose chain reaches the target is a hidden member and is never excluded.
    """
    if _census_complete(snapshot):
        return True
    targets = tuple(value for value in (pid, group, descendants_of) if value is not None)
    status, edges = getattr(snapshot, "status", None), set(getattr(snapshot, "unverified_parents", ()))
    if (not sys.platform.startswith("linux") or not snapshot or not targets
            or any(type(value) is not int or value <= 1 for value in targets)
            or getattr(snapshot, "unknown", None)
            or not ((status == "complete" and not edges and not getattr(snapshot, "failure", None))
                    or (status == "partial" and edges))
            or any(type(edge) is not int or snapshot.get(edge) is None for edge in edges)):
        return False
    if anchor_birth is None:
        # The caller's own numbers: anchor them on this observer's namespace.
        try:
            anchor_birth = (scoped_linux_identity(os.getpid()) or {}).get("birth_id")
        except OSError:
            return False
    scope, observed = linux_birth_scope(anchor_birth), getattr(snapshot, "topology_scope", None)
    if (scope is None or not isinstance(observed, Mapping)
            or type(observed.get("pidns_inode")) is not int
            or (observed.get("boot_id"), str(observed["pidns_inode"])) != scope[1:]):
        return False
    rows = {}
    for row_pid in (set(getattr(snapshot, "outside_scope", {}))
                    | set(getattr(snapshot, "identity_unavailable", {}))):
        row = _classified_row(snapshot, row_pid)
        if row is None or row_pid == pid:
            return False
        if group is not None and (row_pid == group or row["process_group"] == group):
            return False
        rows[row_pid] = row
    if descendants_of is None:
        return True
    anchor = snapshot.get(descendants_of)
    anchor_scope = linux_birth_scope(getattr(anchor, "birth", None))
    anchor_ticks = int(anchor_scope[0]) if anchor_scope is not None else None
    return all(_proven_non_descendant(snapshot, rows, row_pid, descendants_of, anchor_ticks)
               for row_pid in set(rows) | edges)


def _classified_row(snapshot, pid: Any) -> dict[str, int] | None:
    """The row's own topology, or None when any field is unproven."""
    row = getattr(snapshot, "topology", {}).get(pid)
    if (type(pid) is not int or pid <= 0 or not isinstance(row, Mapping)
            or type(row.get("pid")) is not int or row["pid"] != pid
            or row.get("kind") not in {"live", "exited"}
            or any(type(row.get(key)) is not int or row[key] < 0
                   for key in ("parent_pid", "process_group", "session_id"))):
        return None
    ticks = row.get("start_ticks")
    if not isinstance(ticks, str) or not ticks.isascii() or not ticks.isdigit():
        return None
    live, witness = snapshot.get(pid), getattr(snapshot, "exited", {}).get(pid)
    if live is not None:
        live_scope = linux_birth_scope(live.birth)
        if (witness is not None or row["kind"] != "live" or live_scope is None or live_scope[0] != ticks
                or (live.ppid, live.pgid, live.session)
                != (row["parent_pid"], row["process_group"], row["session_id"])):
            return None
    if witness is not None:
        witness_scope = linux_birth_scope(witness)
        if row["kind"] != "exited" or witness_scope is None or witness_scope[0] != ticks:
            return None
    return {"parent_pid": row["parent_pid"], "process_group": row["process_group"],
            "session_id": row["session_id"], "start_ticks": int(ticks)}


def _proven_non_descendant(snapshot, rows, pid: int, target: int, target_ticks: int | None) -> bool:
    node, child_ticks, seen = pid, None, set()
    while True:
        if node == target or node in seen:
            return False  # A hidden member, or a cycle that proves nothing.
        if node == 1:
            return True  # The namespace's init is never a descendant of target.
        seen.add(node)
        if node in rows:
            parent, ticks = rows[node]["parent_pid"], rows[node]["start_ticks"]
        else:
            info = snapshot.get(node)
            scope = linux_birth_scope(getattr(info, "birth", None))
            if info is None or scope is None or type(info.ppid) is not int or info.ppid < 0:
                return False  # The chain leaves the census: unproven.
            parent, ticks = info.ppid, int(scope[0])
        if child_ticks is not None and not ticks < child_ticks:
            return False  # A parent that is not older may be a reused pid.
        if target_ticks is not None and ticks < target_ticks:
            return True  # Older than the target, so never its descendant.
        if parent == 0:
            return True  # No parent in this namespace, which holds target's tree.
        node, child_ticks = parent, ticks


def _classify_linux_census_scope(snapshot, observer_pid, observer_birth, observer_clock) -> None:
    """Classify scope and identity visibility without absence or custody.

    Native proc can describe an older process while denying its namespace or
    UID. Such a row is outside this observer's descendant scope, not an opaque
    possible descendant. Keep the topology and the reason: cleanup must still
    qualify it against every retained launch's original clock and birth.
    """
    if snapshot.status != "partial":
        return
    births = {(observer_pid, observer_birth)}
    clocks = {(observer_pid, observer_birth): observer_clock}
    unresolved = set(snapshot.unknown) | set(snapshot.unverified_parents)
    excluded = {
        pid for pid in unresolved
        if _scoped_linux_rows_excludable(snapshot, births, clocks, {pid})
    }
    # A denied namespace on the caller's parent leaves the caller's inbound
    # edge unverified. The exactly observed caller is not its own descendant;
    # retain this edge for the same per-launch recheck as the older rows.
    observer = snapshot.get(observer_pid)
    if (observer_pid in snapshot.unverified_parents and observer_pid not in snapshot.unknown
            and observer is not None and observer.birth == observer_birth
            and observer.ppid in excluded
            and _clock_for_birth(observer_birth, observer_clock) == snapshot.topology_clock
            and observer_clock is not None):
        excluded.add(observer_pid)
    for pid in excluded:
        snapshot.outside_scope[pid] = snapshot.unknown.pop(pid, "unverified parent edge")
    snapshot.unverified_parents -= excluded
    # The producer distinguishes unavailable identity fields from opaque
    # topology. Classify those visibility limits without inventing a birth or
    # claiming they are unrelated: the launch coverage check still refuses
    # every one that could be owned, including a younger inaccessible row.
    for pid, reason in tuple(snapshot.unknown.items()):
        row = snapshot.topology.get(pid)
        if (reason in {"Linux PID namespace observation unavailable",
                       "Linux effective UID observation unavailable"}
                and isinstance(row, Mapping) and row.get("pid") == pid
                and row.get("kind") in {"live", "exited"}
                and isinstance(row.get("start_ticks"), str)
                and row["start_ticks"].isascii() and row["start_ticks"].isdigit()
                and all(type(row.get(key)) is int and row[key] >= 0
                        for key in ("parent_pid", "process_group", "session_id"))):
            snapshot.identity_unavailable[pid] = snapshot.unknown.pop(pid)
    classified = excluded or snapshot.identity_unavailable
    if classified and snapshot and not snapshot.unknown and not snapshot.unverified_parents:
        snapshot.status = "complete"
        snapshot.failure = None
    elif classified:
        snapshot.failure = (f"Linux proc census partial: {len(snapshot.unknown)} unknown rows, "
                            f"{len(snapshot.unverified_parents)} unverified parent edges, "
                            f"{len(snapshot.outside_scope)} rows outside observer scope, "
                            f"{len(snapshot.identity_unavailable)} unavailable identities")


def _clock_for_birth(birth: str, clock: Any) -> dict[str, Any] | None:
    clock = _eligible_linux_clock(clock)
    scope = linux_birth_scope(birth)
    if clock is None or scope is None or scope[1:] != (clock["boot_id"], str(clock["pidns_inode"])):
        return None
    return clock


def _capture_linux_birth(read, pid: int) -> tuple[str, dict[str, Any] | None]:
    """Bracket the original synchronous read, never stamp an earlier birth."""
    before = _read_linux_clock()
    birth = read(pid)
    after = _read_linux_clock()
    return birth, _clock_for_birth(birth, before) if before is not None and before == after else None


def _remember_linux_birth(custody, pid: int, birth: str, clock: Any) -> None:
    if custody is not None and sys.platform.startswith("linux"):
        if not hasattr(custody, "_linux_birth_clocks"):
            custody._linux_birth_clocks = {}
        custody._linux_birth_clocks.setdefault((pid, birth), _clock_for_birth(birth, clock))


def _linux_coverage_births(process):
    custody = getattr(process, "_astrid_custody", None)
    births = set(getattr(process, "_astrid_tree_members", {}).items())
    births.update((pid, entry[0]) for pid, entry in getattr(custody, "_handles", {}).items())
    births.update(getattr(process, "_astrid_tree_exited", {}).keys())
    births.update((pid, record["birth_id"]) for pid, record in
                  getattr(custody, "_linux_unadmitted_terminal", {}).items())
    return custody, births


def _tree_census_complete(process, snapshot) -> bool:
    if _census_complete(snapshot):
        return True
    custody, births = _linux_coverage_births(process)
    root_birth = getattr(process, "_astrid_process_birth", None)
    if not isinstance(custody, ProcessCustody) or custody.process is not process:
        return False
    root_entry = custody._handles.get(process.pid)
    if (linux_birth_scope(root_birth) is None or root_entry is None
            or root_entry[0] != root_birth or root_entry[1] is None):
        return False
    groups, sessions = _linux_private_selectors(process)
    return _scoped_linux_census_complete(
        snapshot, births, getattr(custody, "_linux_birth_clocks", {}),
        groups=groups, sessions=sessions,
        launch_ancestors=getattr(process, "_astrid_launch_ancestors", None),
    )


def _can_refresh_reaped_root(process, snapshot) -> bool:
    """Permit one fresh observation, not an absence finding on this sample."""
    custody, births = _linux_coverage_births(process)
    pid = process.pid
    birth = getattr(process, "_astrid_process_birth", None)
    if (not sys.platform.startswith("linux") or not isinstance(custody, ProcessCustody)
            or custody.process is not process or custody._uncertain is not None
            or type(process.returncode) is not int or linux_birth_scope(birth) is None
            or not isinstance(snapshot, _Census) or snapshot.status != "partial"):
        return False
    entry = custody._handles.get(pid)
    if (entry is None or entry[0] != birth or entry[1] is None
            or snapshot.unknown.get(pid) != "process disappeared during census"
            or pid in snapshot or pid in snapshot.unverified_parents
            or snapshot.exited.get(pid) not in (None, birth)):
        return False
    if pid in snapshot.topology:
        # Runtime may retain corroborated history even when wait() raced
        # enumeration. It must describe our child, not a current or reused PID.
        row = _classified_row(snapshot, pid)
        history = snapshot.topology[pid]
        if (row is None or history.get("observation") != "before-disappearance"
                or history["start_ticks"] != linux_birth_scope(birth)[0]
                or row["parent_pid"] != os.getpid()):
            return False
    # The retained original child's wait is independent of the census.
    # All other unresolved rows must already meet the existing scoped rule.
    # The original sample remains partial; the caller must validate a fresh one.
    unresolved = (set(snapshot.unknown) | set(snapshot.unverified_parents)) - {pid}
    groups, sessions = _linux_private_selectors(process)
    return _scoped_linux_rows_excludable(
        snapshot, births, getattr(custody, "_linux_birth_clocks", {}), unresolved,
        groups=groups, sessions=sessions,
        ancestry=getattr(process, "_astrid_launch_ancestors", None),
    )


def _linux_parent_edge(parent: int, parent_birth: str, child: int, child_birth: str, *,
                       parent_uid: int | None = None, child_uid: int | None = None,
                       allow_decline: bool = False) -> bool:
    """Bracket a proposed edge with fresh, fully scoped parent observations.

    This is observation, not a handle. The caller must already retain the
    parent and must capture/revalidate the child before admitting it.
    """
    try:
        before = scoped_linux_identity(parent)
        current = scoped_linux_identity(child)
        after = scoped_linux_identity(parent)
    except OSError as exc:
        raise CleanupUncertainError("owned parent/child birth unavailable") from exc
    if (before is None or after is None
            or before["birth_id"] != parent_birth or after["birth_id"] != parent_birth
            or before["uid"] != after["uid"]
            or (parent_uid is not None and before["uid"] != parent_uid)):
        raise CleanupUncertainError("owned parent or child identity changed after census")
    if allow_decline and (current is None or current["birth_id"] != child_birth):
        return False  # Observation only; independent terminal proof is still required.
    if (current is None or (child_uid is not None and current["uid"] != child_uid)
            or current["birth_id"] != child_birth or current["parent_pid"] != parent):
        raise CleanupUncertainError("owned parent or child identity changed after census")
    return True


def _parse_census(stdout: str) -> _Census:
    # The Linux product path does not consume ps. For the diagnostic parity
    # reader, never splice stale ps topology onto a new native birth.
    entries = _Census()
    for line in stdout.splitlines():
        fields = line.strip().split(None, 3)
        if len(fields) != 4:
            continue
        try:
            pid, ppid, pgid = (int(value) for value in fields[:3])
        except ValueError:
            continue
        if sys.platform.startswith("linux"):
            try:
                identity = scoped_linux_identity(pid)
            except OSError:
                continue
            if identity is None or identity["parent_pid"] != ppid or identity["process_group"] != pgid:
                continue
            birth = identity["birth_id"]
        else:
            birth = "ps-lstart:" + fields[3]
        entries[pid] = _ProcessInfo(pid, ppid, pgid, birth)
    return entries


CLEANUP_LATCH_NAME = "generic-host.cleanup-uncertain.json"


def write_cleanup_latch(path: Path, *, notes: list[str], since: str) -> None:
    """Record a host's unresolved-cleanup notes for ``astrid doctor``.  Never raises.

    This file is a record only: it never gates admission.  Each note names
    something that remains (a process group, a credential copy, an attempt
    folder) after the task that caused it failed.
    """
    try:
        pid = os.getpid()
        info = _process_snapshot().get(pid) if sys.platform != "win32" else None
        record = {
            "pid": pid,
            "process_birth_id": (process_birth_identity(pid) if sys.platform == "win32"
                                 else info.birth if info is not None else None),
            "since": since,
            "notes": list(notes),
        }
        temporary = path.with_name(f"{path.name}.{pid}.tmp")
        temporary.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        os.replace(temporary, path)
    except Exception:
        return


def read_cleanup_latch(path: Path) -> dict[str, Any] | None:
    """Return the latch record while its host is alive, else ``None``.

    A record whose host pid is gone or was reused is stale and is ignored.  If
    the census itself is unavailable, the record is returned with
    ``liveness`` set to ``unverified`` instead of being dropped.
    """
    try:
        record = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or not isinstance(record.get("pid"), int):
        return None
    if sys.platform == "win32":
        try:
            birth = process_birth_identity(record["pid"])
        except OSError as exc:
            return {**record, "liveness": f"unverified: {exc}"}
        if not birth or record.get("process_birth_id") not in (None, birth):
            return None
        return {**record, "liveness": "verified" if record.get("process_birth_id") else "unverified: birth unknown"}
    try:
        census = _process_snapshot()
    except CleanupUncertainError as exc:
        return {**record, "liveness": f"unverified: {exc}"}
    if not census:
        reason = getattr(census, "failure", None) or "census empty"
        return {**record, "liveness": f"unverified: {reason}"}
    info = census.get(record["pid"])
    if sys.platform.startswith("linux") and linux_birth_scope(record.get("process_birth_id")) is None:
        return {**record, "liveness": "unverified: legacy or unscoped birth"}
    if info is None:
        if not _census_complete(census):
            return {**record, "liveness": "unverified: incomplete census"}
        return None
    if sys.platform.startswith("linux"):
        match = platform.process_birth_matches(record["process_birth_id"], info.birth)
        if match is None:
            return {**record, "liveness": "unverified: incomparable birth scopes"}
        if not match:
            return None
    elif record.get("process_birth_id") not in (None, info.birth):
        return None
    return {**record, "liveness": "verified" if record.get("process_birth_id") else "unverified: birth unknown"}


def describe_cleanup_latch(record: Mapping[str, Any]) -> str:
    """One doctor line for a host that holds unresolved cleanup notes."""
    return (f"pack host has unresolved cleanup since {record.get('since')} (still accepting work): "
            + "; ".join(str(note) for note in record.get("notes", [])))


def process_birth_identity(pid: int | None = None) -> str:
    """Return the Runtime birth of a live process; unavailable is not death."""
    process_id = int(pid if pid is not None else os.getpid())
    if process_id <= 0:
        return ""
    if sys.platform == "win32":
        identity = platform.process_identity(process_id)
        return str(identity["birth_id"]) if identity is not None else ""
    if sys.platform.startswith("linux"):
        try:
            identity = scoped_linux_identity(process_id)
        except OSError:
            return ""
        return str(identity["birth_id"]) if identity is not None else ""
    info = _process_snapshot().get(process_id)
    return info.birth if info is not None else ""


def _zombie_birth_identity(pid: int) -> str:
    """Observe an exact Runtime-scoped Z witness; never infer one from absence."""
    try:
        birth = process_binding.zombie_birth(pid)
    except (OSError, ValueError, AttributeError):
        return ""
    return birth if linux_birth_scope(birth) is not None else ""


def held_child_birth_identity(pid: int) -> str:
    """Birth token of a child we hold unreaped: live, or an exited zombie.

    An unreaped child's pid cannot be reused, so a child that already exited
    still has one definite incarnation; its exit is a known outcome, not a
    custody violation.  Empty only when the pid is gone or unreadable.
    """
    if sys.platform.startswith("linux"):
        return process_birth_identity(pid) or _zombie_birth_identity(pid)
    return process_birth_identity(pid)


def launch_exit_witnessed(process: subprocess.Popen, birth: str) -> bool:
    """True once a census listed *process* as an unreaped zombie of incarnation *birth*.

    Evidence is monotone (a zombie never becomes live again, and its pid cannot
    be reused before it is reaped), so a witness from any earlier census still
    explains the launch's absence from the live set.  Absence without a witness
    proves nothing and stays uncertain.
    """
    return bool(birth) and getattr(process, "_astrid_census_exited", {}).get(process.pid) == birth


def _record_launch_ancestors() -> dict | None:
    """The launcher's validated ancestor chain, or None (young rows then refuse)."""
    if not sys.platform.startswith("linux"):
        return None
    try:
        snapshot = _resampled(
            _process_snapshot(),
            lambda sample: _linux_record_launch_ancestors(sample) is not None, None)
        return _linux_record_launch_ancestors(snapshot)
    except (CleanupUncertainError, OSError, ValueError):
        return None


def popen_owned_process(argv: list[str], **kwargs: Any) -> subprocess.Popen:
    """Launch with retained custody while preserving the requested session."""
    options = dict(kwargs)
    new_session = bool(options.pop("start_new_session", False))
    detached = bool(options.pop("detached", False))
    delegate_inventory = options.pop("_delegate_inventory", True)
    if type(delegate_inventory) is not bool:
        raise CleanupUncertainError("inventory launch selection must be explicit")
    custody = ProcessCustody()
    context = {"environment": dict(os.environ if options.get("env") is None else options["env"]), "cwd": str(options.get("cwd") or os.getcwd())} if delegate_inventory else None
    wrapped, registration_env = custody.prepare_launch(argv, start_new_session=new_session, inventory_context=context)
    if registration_env:
        options["env"] = {**(os.environ if options.get("env") is None else options["env"]), **registration_env}
        options["start_new_session"] = False  # The Darwin custody wrapper creates it.
    else:
        options["start_new_session"] = new_session
    # Before the tree exists no orphan of it can exist: record who can adopt one.
    launch_ancestors = _record_launch_ancestors()
    try:
        process = platform.spawn_tree(wrapped, detached=detached, **options)
    except BaseException:
        custody.cleanup_failed_launch(signum=platform.TERM)
        raise
    process._astrid_custody = custody
    process._astrid_launch_ancestors = launch_ancestors
    if new_session:
        process._astrid_process_group_id = process.pid
    try:
        custody.bind_launch(process)
        process._astrid_process_birth = custody._handles[process.pid][0]
        if sys.platform == "win32":
            return process
        observe_tree(process)
        custody.start_observer()
        custody.start_inventory_owner()
        custody.release_launch()
    except BaseException as error:
        # Keep the initiating error and its retained obligation visible.
        error.process = process
        error.custody = custody
        try:
            custody.cleanup_failed_launch(signum=platform.TERM)
        except BaseException as cleanup_error:
            custody._uncertain = custody._uncertain or cleanup_error
            process._astrid_tree_uncertain = str(cleanup_error) or type(cleanup_error).__name__
            raise error from cleanup_error
        raise
    return process


def popen_owned_group(argv: list[str], **kwargs: Any) -> subprocess.Popen:
    """Launch a fresh session with individual incarnation-bound custody."""
    return popen_owned_process(argv, **{**kwargs, "start_new_session": True})


def _group_id(process: subprocess.Popen) -> int:
    return int(getattr(process, "_astrid_process_group_id", process.pid))


def _leader_birth(process: subprocess.Popen, snapshot: dict[int, _ProcessInfo]) -> str | None:
    birth = getattr(process, "_astrid_process_birth", None)
    if isinstance(birth, str):
        return birth
    info = snapshot.get(process.pid)
    if info is not None:
        birth = info.birth
        process._astrid_process_birth = birth  # type: ignore[attr-defined]
        return birth
    return None


def _snapshot_group(process: subprocess.Popen) -> dict[int, str]:
    """Capture current group members as ``pid -> birth token``."""
    group_id = _group_id(process)
    return {
        info.pid: info.birth
        for info in _process_snapshot().values()
        if info.pgid == group_id
    }


def _live_members(members: dict[int, str]) -> list[int]:
    """Return only PIDs whose birth token still matches a snapshot."""
    if not members:
        return []
    snapshot = _process_snapshot()
    return [
        pid
        for pid, birth in members.items()
        if (info := snapshot.get(pid)) is not None and info.birth == birth
    ]


class _PidfdExitProof:
    """Keep the bind-time kernel watch, never reconstruct it from fd metadata.

    epoll keys membership by (fd number, open file description). MOD therefore
    rejects a substituted pidfd even on kernels sharing one anonymous inode.
    Final file release removes the watch before that file can be recycled.
    The custody lock serializes capture, proof and close; this private epoll
    instance must remain owned and its membership must never be extended.
    """

    def __init__(self, descriptor: int):
        self._descriptor = descriptor
        self._watch: Any = None
        if sys.platform == "darwin":
            return
        try:
            self._watch = select.epoll()
            self._watch.register(descriptor, select.EPOLLIN)
        except (OSError, ValueError, AttributeError):
            self.close()  # Custody still retains the pidfd, without exit proof.

    def exited(self, descriptor: int) -> bool:
        if sys.platform == "darwin" or self._watch is None or descriptor != self._descriptor:
            return False
        try:
            self._watch.modify(descriptor, select.EPOLLIN)
            events = self._watch.poll(0)
            if (len(events) != 1 or events[0][0] != descriptor
                    or events[0][1] not in (select.EPOLLIN, select.EPOLLIN | select.EPOLLHUP)):
                return False
            self._watch.modify(descriptor, select.EPOLLIN)
        except (OSError, ValueError):
            return False
        return True

    def close(self) -> None:
        if self._watch is not None:
            self._watch.close()
            self._watch = None


def _retained_incarnation_exited(process: subprocess.Popen, pid: int, birth: str) -> bool:
    custody = getattr(process, "_astrid_custody", None)
    proof = getattr(custody, "retained_incarnation_exited", None)
    return bool(proof(pid, birth)) if callable(proof) else False


def _observation_exit_proven(process, pid, birth):
    custody = getattr(process, "_astrid_custody", None)
    if sys.platform.startswith("linux") and isinstance(custody, ProcessCustody):
        return custody._linux_final_exit_proven(pid, birth)
    return _retained_incarnation_exited(process, pid, birth)


def _linux_later_birth(previous: str, current: str, *, previous_clock=None, current_clock=None) -> bool:
    """Strictly later birth only under the original matching zero-offset clock."""
    if not sys.platform.startswith("linux"):
        return False
    old, new = linux_birth_scope(previous), linux_birth_scope(current)
    clock = _clock_for_birth(previous, previous_clock)
    return bool(clock is not None and _clock_for_birth(current, current_clock) == clock
                and old is not None and new is not None and old[1:] == new[1:]
                and int(new[0]) > int(old[0]))


def _group_members_owned(
    process: subprocess.Popen,
    known: dict[int, str],
    snapshot: dict[int, _ProcessInfo] | None = None,
) -> tuple[dict[int, str], bool]:
    """Refresh group members while rejecting a reused leader/group id."""
    snapshot = _process_snapshot() if snapshot is None else snapshot
    group_id = _group_id(process)
    birth = _leader_birth(process, snapshot)
    leader = snapshot.get(group_id)
    if leader is not None and birth is not None and leader.birth != birth:
        return {}, False
    if leader is not None and birth is None:
        if process.poll() is not None:
            return {}, False
        birth = leader.birth
        process._astrid_process_birth = birth  # type: ignore[attr-defined]
    members = {
        pid: info.birth
        for pid, info in snapshot.items()
        if info.pgid == group_id
    }
    known.update(members)
    return members, True


def group_exists(process: subprocess.Popen) -> bool:
    """Report direct-process liveness; group cleanup uses its own census."""
    return process.poll() is None


def signal_group(process: subprocess.Popen, sig: int) -> None:
    """Signal registered incarnations; a PGID is never signal authority."""
    if sys.platform == "win32":
        if getattr(process, "_runtime_job", None) is None:
            raise CleanupUncertainError("Windows signal lacks retained Job custody")
        platform.signal_tree(process, sig)
        return
    live = observe_tree(process)
    _signal_valid_tree_members(process, live, sig, strict=True)


def terminate_group(process: subprocess.Popen, *, grace_seconds: float = 1.0) -> None:
    """Clean the retained graph without signalling its numeric group."""
    terminate_tree(process, grace_seconds=grace_seconds)
    verify_tree_absent(process)


def _tree_members(
    process: subprocess.Popen,
    known: dict[int, str],
    snapshot: dict[int, _ProcessInfo] | None = None,
) -> dict[int, str]:
    """Refresh a process tree rooted at *process*, validating identities."""
    snapshot = _process_snapshot() if snapshot is None else snapshot
    root_birth = _leader_birth(process, snapshot)
    if root_birth is None:
        return {}
    root = snapshot.get(process.pid)
    reaped_root_reused = False
    if root is not None and root.birth != root_birth:
        if process.returncode is None:
            return {}
        reaped_root_reused = True
    known[process.pid] = root_birth
    children: dict[int, list[_ProcessInfo]] = {}
    for info in snapshot.values():
        children.setdefault(info.ppid, []).append(info)
    pending = [pid for pid in (process.pid, *known)
               if not (reaped_root_reused and pid == process.pid)]
    visited: set[int] = set()
    while pending:
        parent = pending.pop()
        if parent in visited:
            continue
        visited.add(parent)
        # A PID in ``known`` is only an identity, not a permanent process.
        # Revalidate that identity before following its children.  Without
        # this guard, a child that exits and whose PID is reused can make us
        # adopt and signal an unrelated process tree hanging off the reused
        # PID.  Missing parents are also a fail-closed boundary: retain
        # already-known descendants for cleanup, but never discover new ones.
        expected_birth = known.get(parent)
        if expected_birth is None:
            continue
        current = snapshot.get(parent)
        if current is None or current.birth != expected_birth:
            continue
        for info in children.get(parent, ()):
            prior = known.get(info.pid)
            if prior is not None and prior != info.birth:
                continue
            if prior is None:
                custody = getattr(process, "_astrid_custody", None)
                entry = getattr(custody, "_handles", {}).get(info.pid)
                edge_live = True
                if sys.platform.startswith("linux") and isinstance(snapshot, _Census):
                    if info.pid in snapshot.unverified_parents:
                        raise CleanupUncertainError("unverified child edge of owned parent")
                    edge_live = _linux_parent_edge(
                        parent, expected_birth, info.pid, info.birth, parent_uid=current.uid,
                        child_uid=info.uid, allow_decline=(isinstance(custody, ProcessCustody)
                            and (entry is None or entry[0] != info.birth)),
                    )
                known[info.pid] = info.birth
                # Rediscovery of a previously registered birth cannot stamp it.
                clock = None if entry is not None and entry[0] == info.birth else getattr(snapshot, "topology_clock", None)
                _remember_linux_birth(custody, info.pid, info.birth, clock)
                if not edge_live and isinstance(snapshot, _Census):
                    snapshot.declined_edges.add(info.pid)
                    continue  # Keep the first row for broker reconciliation; do not traverse it.
            pending.append(info.pid)
    live = {
        pid: birth
        for pid, birth in known.items()
        if (info := snapshot.get(pid)) is not None and info.birth == birth
    }
    if sys.platform.startswith("linux"):
        for pid in live:
            row = snapshot[pid]
            if row.pgid == pid:
                process._astrid_owned_groups = getattr(process, "_astrid_owned_groups", set()) | {pid}
            if row.session == pid:
                process._astrid_owned_sessions = getattr(process, "_astrid_owned_sessions", set()) | {pid}
    return live


def _ordinary_command_custody(custody) -> bool:
    broker = getattr(custody, "_launch_broker", None)
    return (sys.platform == "darwin" and isinstance(custody, ProcessCustody)
            and isinstance(broker, RoleBoundCustodyBroker) and broker.role == "command")


def observe_tree(process: subprocess.Popen, *, deadline: float | None = None,
                 _transaction=None) -> dict[int, str]:
    """Remember birth-fenced ancestry while parents still exist, across sessions.

    An empty or failed census is never evidence of absence.
    Never adopt children of a missing or recycled previously observed parent.
    """
    if sys.platform == "win32":
        job = getattr(process, "_runtime_job", None)
        if job is None:
            raise CleanupUncertainError("Windows process lacks retained Job custody")
        return ({process.pid: process._astrid_process_birth}
                if process.poll() is None else {})
    custody = getattr(process, "_astrid_custody", None)
    ordinary = _ordinary_command_custody(custody)
    bounded = (isinstance(custody, ProcessCustody) and sys.platform == "darwin"
               and (ordinary or deadline is not None))
    if ordinary and _transaction is None:
        deadline = _candidate_reconciliation_deadline(deadline)
    # Serialize census bookkeeping with registration and concurrent cleanup.
    try:
        guard = (custody._observation_guard(deadline, transaction=_transaction) if bounded
                 else getattr(custody, "_lock", nullcontext()))
        with guard as transaction:
            uncertainty = getattr(process, "_astrid_tree_uncertain", None)
            if uncertainty is not None:
                raise CleanupUncertainError(uncertainty)
            return _observe_tree(process, deadline=deadline if bounded else None,
                                 _transaction=transaction if bounded else None)
    except CustodyLockBusy:
        raise  # lock never taken: no observation, no uncertainty
    except BaseException as exc:
        if not getattr(process, "_astrid_tree_uncertain", None):
            process._astrid_tree_uncertain = str(exc) or type(exc).__name__
        raise


# A raced census row (it appeared, vanished or changed between the producer's
# two reads) carries no topology and is evidence of nothing; a parent edge the
# producer could not verify (its parent was not live in the same sample) is
# the same race seen from the child. Before a refusal
# such a row may explain, take a bounded number of fresh samples, never past
# the caller's deadline. Each sample is judged by the unchanged checks; what
# still fails after the last one is refused exactly as before.
_CENSUS_RESAMPLES = 2
_CENSUS_RESAMPLE_DELAY_SECONDS = 0.05


def _may_resample(snapshot, deadline: float | None) -> bool:
    return ((bool(getattr(snapshot, "unknown", None)) or bool(getattr(snapshot, "unverified_parents", None)))
            and (deadline is None or time.monotonic() + _CENSUS_RESAMPLE_DELAY_SECONDS < deadline))


# Reasons the census producer gives a row that raced its two reads.
_RACED_ROW_REASONS = frozenset({
    "process appeared during census",
    "process disappeared during census",
    "Linux process incarnation or topology changed across census",
    "Linux process incarnation, effective UID or topology changed during observation",
})


def _only_raced_rows_beside(process, snapshot) -> bool:
    """True when every unresolved row is a census race that a fresh sample settles.

    The reaped root's own row is the reaped-root refresh's question: it is
    raced evidence here only when the census itself shows that incarnation
    exited (a zombie witness, or its own topology row), or reports another
    race than the refresh's one disappearance.
    """
    unknown, root = getattr(snapshot, "unknown", {}), process.pid
    birth = getattr(process, "_astrid_process_birth", None)
    scope = linux_birth_scope(birth)
    row = getattr(snapshot, "topology", {}).get(root)
    witnessed = scope is not None and (
        getattr(snapshot, "exited", {}).get(root) == birth
        or (isinstance(row, Mapping) and row.get("kind") == "exited" and row.get("start_ticks") == scope[0]))
    if (not unknown or getattr(snapshot, "unverified_parents", ())
            or any(why not in _RACED_ROW_REASONS for why in unknown.values())):
        return False
    return bool(witnessed or set(unknown) != {root}
                or unknown[root] != "process disappeared during census")


def _resampled(snapshot, settled, deadline: float | None):
    for _ in range(_CENSUS_RESAMPLES):
        if settled(snapshot) or not _may_resample(snapshot, deadline):
            break
        time.sleep(_CENSUS_RESAMPLE_DELAY_SECONDS)
        snapshot = _process_snapshot()
    return snapshot


def _observe_tree(process: subprocess.Popen, *, deadline: float | None = None,
                  _transaction=None, _refresh_reaped_root: bool = True,
                  _resample: int = _CENSUS_RESAMPLES) -> dict[int, str]:
    snapshot = _process_snapshot()
    if getattr(getattr(process, "_astrid_custody", None), "_linux_unadmitted_terminal", None):
        # Terminal-candidate coverage needs a tree-complete sample.
        snapshot = _resampled(snapshot, lambda sample: _tree_census_complete(process, sample), deadline)
    if not snapshot or getattr(snapshot, "status", "complete") == "unavailable":
        raise CleanupUncertainError(_census_message("owned process census unavailable", snapshot))
    known = getattr(process, "_astrid_tree_members", None)
    root_previously_observed = bool(known and known.get(process.pid) == getattr(process, "_astrid_process_birth", None))
    if known is None:
        known = {}
        process._astrid_tree_members = known
    if not known and process.pid not in snapshot:
        # An unreaped leader that already exited is a known outcome when the
        # census lists exactly the incarnation custody bound at launch.
        bound = getattr(process, "_astrid_process_birth", None)

        def leader_observed(sample) -> bool:
            return process.pid in sample or bool(
                bound and getattr(sample, "exited", {}).get(process.pid) == bound)

        snapshot = _resampled(snapshot, leader_observed, deadline)
        if not snapshot or getattr(snapshot, "status", "complete") == "unavailable":
            raise CleanupUncertainError(_census_message("owned process census unavailable", snapshot))
        if not leader_observed(snapshot):
            raise CleanupUncertainError("owned leader exited before ancestry capture")
    custody = getattr(process, "_astrid_custody", None)
    clocks = getattr(custody, "_linux_birth_clocks", {})
    terminal = getattr(custody, "_linux_unadmitted_terminal", {})
    for pid, birth in tuple(known.items()):
        current = snapshot.get(pid)
        if pid in terminal and terminal[pid]["birth_id"] == birth:
            if current is not None and current.birth != terminal[pid].get("replacement_birth"):
                raise CleanupUncertainError("unadmitted terminal incarnation reappeared or changed")
            if any(info.ppid == pid and info.pid not in known for info in snapshot.values()):
                raise CleanupUncertainError("unverified child of unadmitted terminal candidate")
            continue
        if current is not None and current.birth != birth:
            # Popen.poll()/wait() positively reaps the original leader before
            # the final descendant census.  Its numeric PID may then already
            # belong to another incarnation; that replacement is not part of
            # the owned tree.  Linux pidfds provide the same positive exit
            # proof for observed descendants. An unreaped root always fails
            # closed; a census-only Linux descendant also has the later-birth
            # proof below, without acquiring authority over its replacement.
            custody = getattr(process, "_astrid_custody", None)
            entry = getattr(custody, "_handles", {}).get(pid)
            retained_exit = _observation_exit_proven(process, pid, birth)
            if pid == process.pid:
                if process.returncode is not None:
                    continue
            elif _linux_later_birth(birth, current.birth,
                                    previous_clock=clocks.get((pid, birth)),
                                    current_clock=getattr(snapshot, "topology_clock", None)):
                # A census-only child may exit before register() captures it.
                # Do not let its stale numeric PID poison a later census or
                # grant authority over the replacement's unrelated children.
                # A retained handle still needs its original exit proof.
                if entry is None or retained_exit:
                    retired = getattr(process, "_astrid_tree_exited", None)
                    if retired is None:
                        retired = {}
                        setattr(process, "_astrid_tree_exited", retired)
                    retired[(pid, birth)] = current.birth
                    del known[pid]
                    continue
            elif retained_exit:
                continue
            raise CleanupUncertainError(
                "owned process identity was reused "
                f"(pid={pid}, expected_birth={birth}, observed_birth={current.birth}, "
                f"parent_pid={current.ppid}, root={pid == process.pid}, "
                f"handle={type(entry[1]).__name__ if entry is not None else 'none'})"
            )
        if (current is None and not _census_complete(snapshot)
                and not (getattr(snapshot, "exited", {}).get(pid) == birth
                         or _observation_exit_proven(process, pid, birth)
                         or (pid == process.pid and process.returncode is not None))):
            raise CleanupUncertainError(_census_message("owned identity missing from incomplete census", snapshot))
        if current is None and any(
            info.ppid == pid and info.pid not in known for info in snapshot.values()
        ):
            raise CleanupUncertainError("unverified child of missing owned parent")
    live = _tree_members(process, known, snapshot)
    if (witness := getattr(snapshot, "exited", {}).get(process.pid)) is not None:
        # Only the retained child itself; other zombies are no one's evidence.
        process._astrid_census_exited = {process.pid: witness}  # type: ignore[attr-defined]
    if process.pid not in known:
        raise CleanupUncertainError("owned leader identity unavailable")
    custody = getattr(process, "_astrid_custody", None)
    if custody is None:
        raise CleanupUncertainError("owned tree lacks retained cleanup custody")
    if isinstance(custody, ProcessCustody):
        live = custody.observe_census(
            live, census=_census_evidence(snapshot),
            fresh_census=lambda: _census_evidence(_resampled(
                _process_snapshot(), lambda sample: _tree_census_complete(process, sample), deadline)),
            **({"deadline": deadline} if deadline is not None else {}),
            **({"_transaction": _transaction} if _transaction is not None else {}),
        )
        # Fresh reconciliation observations must survive subsequent reparenting.
        retired = getattr(process, "_astrid_tree_exited", {})
        known.update({pid: birth for pid, (birth, _) in custody._handles.items()
                      if (pid, birth) not in retired})
        if sys.platform == "darwin" and getattr(getattr(custody, "_launch_broker", None), "role", None) == "command":
            process._astrid_cleanup_semantics = {
                "coverage": "retained_observed_set_and_final_owned_group_checks",
                "complete_descendant_history": "UNPROVED",
                "unadmitted_evidence": str(custody.root / "observed-containment.json")
                    if custody._unadmitted_absent else None,
            }
    else:
        custody.observe(live)
    if not live:
        if not _tree_census_complete(process, snapshot):
            if (_refresh_reaped_root and root_previously_observed
                    and _can_refresh_reaped_root(process, snapshot)):
                # Do not erase the first sample's ownership checks, or treat
                # its partial result as complete. Retry the ordinary read once
                # inside the same custody guard before recording uncertainty.
                _validate_linux_private_live(process, snapshot)
                return _observe_tree(process, deadline=deadline, _transaction=_transaction,
                                     _refresh_reaped_root=False, _resample=_resample)
            if (_resample > 0 and _may_resample(snapshot, deadline)
                    and (not (root_previously_observed and process.returncode is not None)
                         or _only_raced_rows_beside(process, snapshot))):
                # A reaped root already observed is governed by the reaped-root
                # refresh above (one fresh read, only after every other row
                # qualifies); the bounded re-sample joins it only when every
                # other unresolved row is a census race, which carries no
                # evidence either way and which a fresh sample settles.
                # Keep this sample's ownership checks before a fresh one.
                _validate_linux_private_live(process, snapshot)
                time.sleep(_CENSUS_RESAMPLE_DELAY_SECONDS)
                return _observe_tree(process, deadline=deadline, _transaction=_transaction,
                                     _refresh_reaped_root=_refresh_reaped_root, _resample=_resample - 1)
            raise CleanupUncertainError(_census_message("owned tree absence is unproved by incomplete census", snapshot))
        if sys.platform.startswith("linux") and isinstance(custody, ProcessCustody):
            _validate_linux_private_live(process, snapshot)
    return live


class _CensusEvidence(dict):
    """Live rows for broker; separate original observation for Linux checks."""

    def __init__(self, snapshot):
        super().__init__({
            pid: {"pid": info.pid, "birth_id": info.birth, "parent_pid": info.ppid, "pgid": info.pgid,
                  **{key: value for key in ("status", "start_sec", "start_usec", "uid", "session")
                     if (value := getattr(info, key)) is not None}}
            for pid, info in snapshot.items()
        })
        self.snapshot = snapshot
        self.exited = dict(getattr(snapshot, "exited", {}))
        self.declined_edges = frozenset(getattr(snapshot, "declined_edges", ()))


def _census_evidence(snapshot):
    return _CensusEvidence(snapshot)


def _validate_linux_private_live(process, snapshot):
    groups, sessions = _linux_private_selectors(process)
    if any(info.pgid in groups or info.session in sessions for info in snapshot.values()):
        raise CleanupUncertainError("owned group or session members remain")


def _validate_linux_final_snapshot(process, snapshot):
    """A second absence sample must not bypass live or retained obligations."""
    custody, births = _linux_coverage_births(process)
    if isinstance(custody, ProcessCustody):
        custody._check_linux_terminal_census(_census_evidence(snapshot))
        for pid, (birth, _) in custody._handles.items():
            if not ((pid == process.pid and process.returncode is not None)
                    or custody._linux_final_exit_proven(pid, birth)):
                raise CleanupUncertainError("owned process terminal state is unproved")
    terminal = getattr(custody, "_linux_unadmitted_terminal", {})
    for pid, birth in births:
        row = snapshot.get(pid)
        if row is not None and row.birth == birth:
            raise CleanupUncertainError("owned command descendants remain")
        if row is None and any(info.ppid == pid for info in snapshot.values()):
            raise CleanupUncertainError("unverified child of missing owned parent")
        if pid in terminal:
            if (getattr(snapshot, "exited", {}).get(pid) == birth
                    or (row is not None and row.birth != terminal[pid].get("replacement_birth"))
                    or any(info.ppid == pid for info in snapshot.values())):
                raise CleanupUncertainError("unadmitted terminal candidate or its children remain")
        elif row is not None and not (
                (pid == process.pid and process.returncode is not None)
                or _observation_exit_proven(process, pid, birth)
                or (pid, birth) in getattr(process, "_astrid_tree_exited", {})):
            raise CleanupUncertainError("owned process identity changed before final census")
    _validate_linux_private_live(process, snapshot)
    return {(pid, birth) for pid, (birth, _) in getattr(custody, "_handles", {}).items()}


def verify_tree_absent(process: subprocess.Popen, *, deadline: float | None = None) -> None:
    """Fail closed unless tracked identities and a private owned group are gone."""
    try:
        _verify_tree_absent(process, deadline=deadline)
    except BaseException as exc:
        if not getattr(process, "_astrid_tree_uncertain", None):
            process._astrid_tree_uncertain = str(exc) or type(exc).__name__
        raise


def _verify_tree_absent(process: subprocess.Popen, *, deadline: float | None = None) -> None:
    if sys.platform == "win32":
        if process.poll() is None or not platform.tree_drained(process):
            raise CleanupUncertainError("Windows Job cleanup is unproved")
        return
    custody = getattr(process, "_astrid_custody", None)
    if isinstance(custody, ProcessCustody) and process.poll() is not None:
        custody.finish_inventory_owner()
    custody = getattr(process, "_astrid_custody", None)
    ordinary = _ordinary_command_custody(custody)
    bounded = (isinstance(custody, ProcessCustody) and sys.platform == "darwin"
               and (ordinary or deadline is not None))
    if ordinary:
        deadline = _candidate_reconciliation_deadline(deadline)
    guard = (custody._observation_guard(deadline) if bounded
             else getattr(custody, "_lock", nullcontext()))
    with guard as transaction:
        if observe_tree(process, **({"deadline": deadline, "_transaction": transaction} if bounded else {})):
            raise CleanupUncertainError("owned command descendants remain")
        if isinstance(custody, ProcessCustody) or hasattr(process, "_astrid_process_group_id"):
            snapshot = _resampled(_process_snapshot(),
                                  lambda sample: _tree_census_complete(process, sample), deadline)
            if not _tree_census_complete(process, snapshot):
                raise CleanupUncertainError(_census_message("owned group absence census unavailable", snapshot))
            if sys.platform.startswith("linux"):
                verified = _validate_linux_final_snapshot(process, snapshot)
            if isinstance(custody, ProcessCustody):
                custody.validate_final_census(_census_evidence(snapshot))
            if (hasattr(process, "_astrid_process_group_id")
                    and any(info.pgid == _group_id(process) for info in snapshot.values())):
                raise CleanupUncertainError("owned group members remain")
        # Release only after both observations and all retained exit checks,
        # inside the same custody guard, before another admission can occur.
        if (sys.platform.startswith("linux") and isinstance(custody, ProcessCustody)
                and process.poll() is not None):
            custody._release_verified_linux_tree(verified)
    if (not sys.platform.startswith("linux") and isinstance(custody, ProcessCustody)
            and process.poll() is not None):
        custody.release_pidfds()


# Floor of the cleanup budget beyond the grace period. It caps the wait, so a healthy
# cleanup is no slower; on a loaded host a census holding the custody lock can take
# over a second, and a 1 s floor turned Ctrl+C into a CustodyError.
_CLEANUP_FLOOR_SECONDS = 5.0

def terminate_tree(process: subprocess.Popen, *, grace_seconds: float = 1.0,
                   cleanup_deadline: float | None = None) -> None:
    """Stop a birth/ancestry-fenced tree, descendants before the leader.

    Unlike group cleanup this never signals a containing/inherited group.
    Ownership is remembered during execution, not recovered by name/path after
    a parent exits. Success certifies observed identities absent.
    """
    deadline = cleanup_deadline
    if deadline is None:
        deadline = time.monotonic() + max(0.0, grace_seconds) + max(_CLEANUP_FLOOR_SECONDS, grace_seconds)
    try:
        _terminate_tree(process, grace_seconds=grace_seconds, cleanup_deadline=deadline)
    except BaseException as exc:
        if not getattr(process, "_astrid_tree_uncertain", None):
            process._astrid_tree_uncertain = str(exc) or type(exc).__name__
        # The observation failure stays authoritative. This only tries the
        # capabilities retained before that failure, never a fresh PID census.
        contain_retained_handles(process, cleanup_deadline=deadline,
                                 first_error=process._astrid_tree_uncertain)
        raise


def contain_retained_handles(process: subprocess.Popen, *, cleanup_deadline: float,
                             first_error: str) -> None:
    """Best effort on retained capabilities; never certifies tree cleanup."""
    custody = getattr(process, "_astrid_custody", None)
    report: dict[str, Any] = {"status": "UNCERTAIN_RETAINED_HANDLES_ONLY", "first_error": first_error,
              "complete_descendant_history": "UNPROVED", "signals": [], "errors": [],
              "original_wait": None, "deadline": cleanup_deadline}
    process._astrid_retained_containment = report
    if not isinstance(custody, ProcessCustody):
        report["errors"].append({"stage": "retained-snapshot", "error": "no retained custody"})
        return
    frozen = ()
    remaining = max(0.0, cleanup_deadline - time.monotonic())
    if remaining > 0 and custody._lock.acquire(timeout=remaining):
        try:
            frozen = tuple((pid, entry[0]) for pid, entry in custody._handles.items())
        finally:
            custody._lock.release()
    else:
        report["errors"].append({"stage": "retained-snapshot", "error": "deadline expired"})
    members = tuple(row for row in reversed(frozen) if row[0] != process.pid)
    members += tuple(row for row in frozen if row[0] == process.pid)
    report["retained_members"] = [{"pid": pid, "birth": birth} for pid, birth in members]
    for signum in (platform.TERM, platform.KILL):
        for pid, birth in members:
            if time.monotonic() >= cleanup_deadline:
                report["errors"].append({"stage": "signal", "pid": pid, "signal": int(signum), "error": "deadline expired"})
                continue
            try:
                custody.signal(pid, birth, signum, cleanup_deadline=cleanup_deadline)
                report["signals"].append({"pid": pid, "signal": int(signum)})
            except BaseException as exc:
                report["errors"].append({"stage": "signal", "pid": pid, "signal": int(signum),
                                         "error_type": type(exc).__name__, "error": str(exc)[:600]})
        if signum == platform.TERM:
            remaining = max(0.0, cleanup_deadline - time.monotonic())
            try:
                report["original_wait"] = process.wait(timeout=remaining / 2)
            except BaseException as exc:
                report["errors"].append({"stage": "original-term-wait", "error_type": type(exc).__name__})
    try:
        report["original_wait"] = process.wait(timeout=max(0.0, cleanup_deadline - time.monotonic()))
    except BaseException as exc:
        report["errors"].append({"stage": "original-final-wait", "error_type": type(exc).__name__})
    try:
        custody.release_pidfds(only_exited=True)  # Exited incarnations need no capability.
    except BaseException as exc:  # noqa: BLE001 - like every stage here, containment must still write its report
        report["errors"].append({"stage": "release-exited-pidfds", "error_type": type(exc).__name__})
    report["deadline_expired"] = time.monotonic() > cleanup_deadline
    try:
        _atomic_owner_json(custody.root / "retained-cleanup-containment.json", report)
    except BaseException as exc:
        report["errors"].append({"stage": "evidence-persistence", "error_type": type(exc).__name__})


def _terminate_tree(process: subprocess.Popen, *, grace_seconds: float,
                    cleanup_deadline: float | None = None) -> None:
    if sys.platform == "win32":
        if getattr(process, "_runtime_job", None) is None:
            raise CleanupUncertainError("Windows process lacks retained Job custody")
        platform.stop_tree(process, grace=max(0.0, grace_seconds))
        return
    if cleanup_deadline is None:
        cleanup_deadline = time.monotonic() + max(0.0, grace_seconds) + max(_CLEANUP_FLOOR_SECONDS, grace_seconds)
    custody = getattr(process, "_astrid_custody", None)
    observation_options = ({"deadline": cleanup_deadline}
                           if isinstance(custody, ProcessCustody) and sys.platform == "darwin" else {})
    if isinstance(custody, ProcessCustody):
        custody.cancel_inventory_owner()
    linux_cleanup = sys.platform.startswith("linux") and isinstance(custody, ProcessCustody)
    # Taken before the first observation, so that observation follows the exit.
    root_exited = linux_cleanup and _whole_process_exited(process)
    live = observe_tree(process, **observation_options)
    known = process._astrid_tree_members
    descendants = {pid: birth for pid, birth in live.items() if pid != process.pid}
    # No descendant signal means no separate signal census or grace wait.
    # Keep the fresh pre-escalation observation and every actual signal check.
    if descendants or not linux_cleanup:
        _signal_valid_tree_members(process, descendants, platform.TERM, strict=True,
                                  **({"cleanup_deadline": cleanup_deadline} if observation_options else {}))
    deadline = min(cleanup_deadline, time.monotonic() + max(0.0, grace_seconds))
    while (descendants or not linux_cleanup) and time.monotonic() < deadline:
        live = observe_tree(process, **observation_options)
        if not any(pid != process.pid for pid in live):
            break
        time.sleep(min(0.02, max(0.0, deadline - time.monotonic())))
    # Keep the root alive through the descendant census and escalation. Late
    # same-group members remain covered by the caller's owned-group cleanup.
    # An exited process cannot fork (a zombie leader row alone is not that
    # proof; its threads may still run). With no live descendant observed after
    # the exit, nothing can have joined the tree: that observation is fresh.
    if descendants or not linux_cleanup or not root_exited:
        live = observe_tree(process, **observation_options)
        descendants = {pid: birth for pid, birth in live.items() if pid != process.pid}
    if descendants or not linux_cleanup:
        _signal_valid_tree_members(
            process, descendants, platform.KILL, strict=True,
            **({"cleanup_deadline": cleanup_deadline} if observation_options else {}),
        )
    # kill_deadline times the root's escalation (how long SIGTERM gets before SIGKILL);
    # signalling and reaping get the whole cleanup budget, because each signal waits for
    # the custody lock, which a census on a busy host can hold for over a second.
    kill_deadline = min(cleanup_deadline, time.monotonic() + max(1.0, grace_seconds))
    # A reaped Linux root has no incarnation left to signal. Its signal census
    # would only re-read rows that the absence observations below must settle.
    if not (linux_cleanup and process.poll() is not None):
        _signal_valid_tree_members(process, {process.pid: known[process.pid]}, platform.TERM,
                                  strict=True, cleanup_deadline=cleanup_deadline)
    # Wait only on the original child, reserving half the root budget for KILL.
    root_grace = min(max(0.0, grace_seconds), max(0.0, kill_deadline - time.monotonic()) / 2)
    if process.poll() is None and root_grace > 0:
        try:
            process.wait(timeout=root_grace)
        except subprocess.TimeoutExpired:
            pass
    # Nothing is left to wait for or kill when no live member was observed and
    # the root is reaped; the final verification takes the absence observation.
    settled = linux_cleanup and not descendants and root_exited and process.poll() is not None
    while not settled and time.monotonic() < cleanup_deadline:
        process.poll()  # reap our direct child before its absence check
        live = observe_tree(process, **observation_options)
        if not live and process.poll() is not None:
            break
        if process.pid not in live and process.poll() is None and isinstance(custody, ProcessCustody):
            # A zombie leader task can still have live threads; use its retained capability.
            custody.signal(process.pid, known[process.pid], platform.KILL,
                           cleanup_deadline=cleanup_deadline)
        _signal_valid_tree_members(process, live, platform.KILL,
                                  strict=True, cleanup_deadline=cleanup_deadline)
        time.sleep(0.02)
    try:
        process.wait(timeout=0)
    except subprocess.TimeoutExpired:
        raise CleanupUncertainError("owned leader survived bounded termination")
    if linux_cleanup:
        # Its first check is this same tree observation; do not take it twice.
        verify_tree_absent(process, **observation_options)
        return
    if observe_tree(process, **observation_options):
        raise CleanupUncertainError("owned descendants survived bounded termination")
    if isinstance(getattr(process, "_astrid_custody", None), ProcessCustody):
        verify_tree_absent(process, **observation_options)


def _whole_process_exited(process: subprocess.Popen) -> bool:
    """The retained child's whole-process exit, observed without reaping it."""
    if getattr(process, "returncode", None) is not None:
        return True
    if not isinstance(process, subprocess.Popen):
        return False
    try:
        return bool(platform.tree_exited(process))
    except ChildProcessError:
        return False


def _signal_valid_tree_members(
    process: subprocess.Popen,
    members: dict[int, str],
    sig: int,
    snapshot: dict[int, _ProcessInfo] | None = None,
    *, strict: bool = False, cleanup_deadline: float | None = None,
) -> None:
    snapshot = _process_snapshot() if snapshot is None else snapshot
    if strict and (not snapshot or getattr(snapshot, "status", "complete") == "unavailable"):
        raise CleanupUncertainError(_census_message("owned signal census unavailable", snapshot))
    for pid, birth in reversed(tuple(members.items())):
        info = snapshot.get(pid)
        if info is None:
            if strict and not _census_complete(snapshot) and not (
                getattr(snapshot, "exited", {}).get(pid) == birth
                or _retained_incarnation_exited(process, pid, birth)
                or (pid == process.pid and process.returncode is not None)
            ):
                raise CleanupUncertainError(_census_message("owned signal identity unobserved", snapshot))
            continue
        if info.birth != birth:
            if strict:
                raise CleanupUncertainError("owned signal identity was reused")
            continue
        try:
            custody = getattr(process, "_astrid_custody", None)
            if custody is None:
                raise CleanupUncertainError("owned signal lacks retained cleanup custody")
            if sys.platform.startswith("linux") and isinstance(snapshot, _Census):
                # Previously admitted detached children have independent native
                # handles. Where the census claims an owned parent edge, bracket
                # it again immediately before the retained signal operation.
                parent_entry = getattr(custody, "_handles", {}).get(info.ppid)
                if parent_entry is not None:
                    parent_row = snapshot.get(info.ppid)
                    if parent_row is None or info.pid in snapshot.unverified_parents:
                        raise CleanupUncertainError("owned signal parent edge unverified")
                    _linux_parent_edge(info.ppid, parent_entry[0], pid, birth,
                                       parent_uid=parent_row.uid, child_uid=info.uid)
            if isinstance(custody, ProcessCustody) and cleanup_deadline is not None:
                custody.signal(pid, birth, sig, cleanup_deadline=cleanup_deadline)
            else:
                custody.signal(pid, birth, sig)
        except ProcessLookupError:
            pass
        except (OSError, CleanupUncertainError) as exc:
            # GenericHost exposes this message as the task error. Preserve the
            # first signal callee/result without leaking capability bytes or
            # substituting a later host-stop failure for the original cause.
            result = getattr(exc, "result", None)
            observed_errno = getattr(exc, "observed_errno", getattr(exc, "errno", None))
            raise CleanupUncertainError(
                "owned process signal failed "
                f"(stage=custody-signal, candidate_pid={pid}, root_pid={process.pid}, "
                f"observer_pid={os.getpid()}, signal={int(sig)}, error_type={type(exc).__name__}, "
                f"kernel_result={result if type(result) is int else 'unknown'}, "
                f"errno={observed_errno if type(observed_errno) is int else 'unknown'}): "
                + str(exc)[:600]
            ) from exc


def release_group(process: subprocess.Popen) -> None:
    """Release a completed group, including descendants after leader exit."""
    terminate_group(process, grace_seconds=0.2)
