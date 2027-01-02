"""Agent policy composed from Runtime's native platform primitives.

Candidates to upstream: ownership checks accepting both an open handle and
existing metadata, and recovery of an observed, birth-anchored POSIX group.
"""
from __future__ import annotations

import errno
import os
import stat
import sys
from collections.abc import Mapping
from typing import Any

from runtime_protocol import platform, process_binding
from runtime_protocol.platform import owner_only as owner_only
from runtime_protocol.platform import (
    spawn_tree as spawn_tree,
)


def runtime_dirfd_filesystem():
    """Return Runtime's directory-relative filesystem implementation."""
    from runtime_protocol.dirfd import filesystem

    return filesystem


def owned_by_current_user(path_or_fd, metadata, *, mode: int | None = None,
                          forbidden: int = 0) -> bool:
    # Windows stat.st_uid has no SID. Keep ownership-only checks distinct
    # from private-state DACL checks, as on POSIX (media may be shared).
    if sys.platform == "win32":
        if path_or_fd is None:
            return False
        if mode is not None or forbidden:
            return platform.is_owner_only(path_or_fd)
        from runtime_protocol import windows_security
        try:
            with windows_security._handle(path_or_fd) as (handle, _info):
                windows_security._validate_handle(handle, owner_only=True)
            return True
        except OSError:
            return False
    return (platform.is_current_user(metadata)
            and (mode is None or stat.S_IMODE(metadata.st_mode) == mode)
            and not metadata.st_mode & forbidden)


_probes: dict[str, dict] = {}
# Capability children are separate processes: the host names its support root
# here so they read the same process-control.json (the file decides the mode).
PROCESS_CONTROL_SUPPORT_ENV = "ASTRID_PROCESS_CONTROL_SUPPORT"
_support_root: str | None = None


def process_control_report() -> dict:
    """Runtime's live signalling probe, taken once per process (and mode).

    The one answer to "can we signal safely here": custody and exact-stop
    gates read it instead of checking whether pidfd wrappers are callable,
    which they are in seccomp sandboxes where the syscall itself fails.
    """
    mode = platform.process_control()
    report = _probes.get(mode)
    if report is None:
        report = _probes[mode] = platform.process_control_probe()
    return report


def configure_process_control(support_root, *, announce: bool = True) -> str:
    """Fix this process's signalling mode from Runtime support before spawning.

    Runtime's process-control.json (``workspace create|attach --process-control``)
    is the only switch; missing means strict. Hosts announce the live probe once.
    """
    from runtime_protocol import process_control

    global _support_root
    mode = process_control.configure_from(support_root)
    _support_root = str(support_root)
    if announce:
        process_control.announce(process_control_report())
    return mode


def configure_process_control_from_install() -> None:
    """Signal like the selected Runtime install (strict unless it was set up --sandbox).

    For entry points Runtime does not start (the CLI, omp_invoke). Best effort: a
    root that cannot be resolved or a setting that cannot be read leaves this
    process strict; Runtime itself refuses to start on a broken setting.
    """
    if platform.process_control() != "strict":
        return
    try:
        from runtime_protocol import process_control

        from astrid.sdk.storage_root import resolve_runtime_data_root

        support = resolve_runtime_data_root() / "runtime"
        if process_control.setting_path(support).exists():
            configure_process_control(support, announce=False)
    except Exception:  # noqa: BLE001 - strict is the safe default
        pass


def process_control_support() -> str | None:
    """The support root this process configured from, for its children."""
    return _support_root


def _configure_from_environment() -> None:
    support = os.environ.get(PROCESS_CONTROL_SUPPORT_ENV)
    if support and platform.process_control() == "strict":
        try:
            configure_process_control(support, announce=False)
        except Exception:  # noqa: BLE001 - an unreadable setting leaves strict, which fails closed
            pass


def signal_observed_group(pgid: int, signum: int, *, leader_birth: str | None) -> None:
    """Recover a journalled group without granting signal authority to a PGID.

    Each member is revalidated by Runtime while binding its kernel signal
    handle. A reused leader invalidates the entire observation. On Linux the
    observation is the Runtime census; each signal uses Runtime's checked
    native operation. A legacy or unscoped journal is not a birth anchor.
    """
    from .process_group import _process_snapshot

    if pgid <= 1 or pgid == platform.process_group(os.getpid()) or not leader_birth:
        raise ValueError("process group lacks a safe birth anchor")
    if sys.platform.startswith("linux"):
        _signal_linux_observed_group(pgid, signum, leader_birth)
        return
    census = _process_snapshot()
    if not census:
        raise OSError("process census unavailable")
    leader = census.get(pgid)
    if leader is not None and leader.birth != leader_birth:
        raise ProcessLookupError("process group leader was replaced")
    expected = []
    for pid, info in census.items():
        if info.pgid != pgid:
            continue
        identity = platform.process_identity(pid)
        if identity is None:
            continue
        # Preserve the non-Linux comparison against a fresh census.
        current = _process_snapshot().get(pid)
        if current is None or current.birth != info.birth or current.pgid != pgid:
            raise ProcessLookupError("process group member changed")
        expected.append(identity)
    for identity in reversed(expected):
        try:
            platform.signal_process(identity, signum)
        except ProcessLookupError:
            pass


def _eligible_linux_clock(value: Any) -> dict[str, Any] | None:
    """Copy only explicit, comparable Release 16 zero-offset provenance."""
    keys = {"boot_id", "pidns_inode", "time_ns_inode", "boottime_offset_ns", "clock_ticks_per_second"}
    if not isinstance(value, Mapping) or set(value) != keys:
        return None
    if (not isinstance(value["boot_id"], str) or not value["boot_id"]
            or type(value["boottime_offset_ns"]) is not int or value["boottime_offset_ns"] != 0
            or any(type(value[key]) is not int or value[key] <= 0
                   for key in ("pidns_inode", "time_ns_inode", "clock_ticks_per_second"))):
        return None
    return dict(value)


def _read_linux_clock() -> dict[str, Any] | None:
    reader = getattr(process_binding, "observation_clock", None)
    if not sys.platform.startswith("linux") or not callable(reader):
        return None
    try:
        return _eligible_linux_clock(reader())
    except (OSError, ValueError, AttributeError, NotImplementedError):
        return None


def _scoped_linux_census_complete(snapshot, births, clocks, *, groups=(), sessions=(),
                                  launch_ancestors=None) -> bool:
    """Qualify all unresolved and observer-excluded rows for this launch."""
    from .process_group import _census_complete

    if _census_complete(snapshot):
        return True
    if (not sys.platform.startswith("linux") or not snapshot
            or getattr(snapshot, "status", None) not in {"partial", "complete"}):
        return False
    unresolved = (set(getattr(snapshot, "unknown", {}))
                  | set(getattr(snapshot, "unverified_parents", ()))
                  | set(getattr(snapshot, "outside_scope", {}))
                  | set(getattr(snapshot, "identity_unavailable", {})))
    if not unresolved:
        return False  # An unexplained partial result cannot be excluded.
    return _scoped_linux_rows_excludable(snapshot, births, clocks, unresolved,
                                         groups=groups, sessions=sessions, ancestry=launch_ancestors)


def _scoped_linux_rows_excludable(snapshot, births, clocks, unresolved, *, groups=(), sessions=(),
                                  ancestry=None) -> bool:
    """Check specified unresolved rows; this alone never certifies a census."""
    from .process_group import _clock_for_birth, linux_birth_scope

    if (not sys.platform.startswith("linux") or not snapshot
            or getattr(snapshot, "status", None) not in {"partial", "complete"}):
        return False
    clock = _eligible_linux_clock(getattr(snapshot, "topology_clock", None))
    if clock is None or not births or getattr(snapshot, "topology_scope", None) != {
        "boot_id": clock["boot_id"], "pidns_inode": clock["pidns_inode"],
    }:
        return False
    if any(_clock_for_birth(birth, clocks.get((pid, birth))) != clock
           for pid, birth in births):
        return False
    oldest = min(int(linux_birth_scope(birth)[0]) for _, birth in births)
    owned = {pid for pid, _ in births}
    topology = getattr(snapshot, "topology", {})
    # ``ancestry`` is the launcher's ancestor chain recorded before the launch;
    # without it (observer classification, or no record) young rows refuse.
    adopters = _linux_launch_adopters(snapshot, ancestry) if ancestry is not None else None
    for pid in (set(unresolved) | set(getattr(snapshot, "outside_scope", {}))
                | set(getattr(snapshot, "identity_unavailable", {}))):
        row = topology.get(pid)
        if not isinstance(row, Mapping) or pid in owned:
            return False
        if _linux_kernel_row_excluded(row, pid, groups, sessions):
            continue
        if (type(pid) is not int or pid <= 0 or type(row.get("pid")) is not int or row["pid"] != pid
                or any(type(row.get(key)) is not int or row[key] < 0
                       for key in ("parent_pid", "process_group", "session_id"))
                or row.get("kind") not in {"live", "exited"}):
            return False
        tick = row.get("start_ticks")
        if (not isinstance(tick, str) or not tick.isascii() or not tick.isdigit()
                or row["parent_pid"] in owned
                or row["process_group"] in groups or row["session_id"] in sessions):
            return False
        live = snapshot.get(pid)
        if live is not None:
            scope = linux_birth_scope(live.birth)
            if (scope is None or scope[0] != tick or row["kind"] != "live"
                    or (live.ppid, live.pgid, live.session) !=
                    (row["parent_pid"], row["process_group"], row["session_id"])):
                return False
        witness = getattr(snapshot, "exited", {}).get(pid)
        if witness is not None:
            scope = linux_birth_scope(witness)
            if scope is None or scope[0] != tick or row["kind"] != "exited":
                return False
        if int(tick) >= oldest and not (adopters is not None and _linux_outside_launch_proven(
                snapshot, pid, oldest, owned, groups, sessions, adopters)):
            return False
    return True


def _linux_kernel_row_excluded(row, pid, groups, sessions) -> bool:
    """Whether this row's own recorded topology proves it is no launch member.

    A kernel thread is kthreadd's (pid 2) direct child and has no process
    group and no session: 0 is not a pid in any namespace, so such a row can
    never be this launch's child, a member of one of its owned groups, or a
    member of one of its owned sessions. Its own topology is the whole proof;
    requiring launch-ancestry proof as well refuses it on any host whose
    kernel threads an unprivileged observer cannot describe, and the row is
    no candidate for the owned tree.

    Nothing else is excluded here: every field must be the row's own, the
    start tick must be observed, and an owned group or session that is 0
    (which would make the row a genuine member) keeps the existing path. A row
    that is our child or a real group or session member still refuses.
    """
    tick = row.get("start_ticks")
    return (type(pid) is int and pid > 0 and row.get("pid") == pid
            and type(row.get("parent_pid")) is int and row["parent_pid"] == 2
            and type(row.get("process_group")) is int and row["process_group"] == 0
            and type(row.get("session_id")) is int and row["session_id"] == 0
            and isinstance(tick, str) and tick.isascii() and tick.isdigit()
            and 0 not in groups and 0 not in sessions)


def _linux_chain_record(snapshot, pid):
    """(parent, start ticks, group, session) from the census's own record, else None."""
    from .process_group import _classified_row, linux_birth_scope

    row = getattr(snapshot, "topology", {}).get(pid)
    if row is not None:
        record = _classified_row(snapshot, pid)  # agrees with any live row or witness
        return None if record is None else (record["parent_pid"], record["start_ticks"],
                                            record["process_group"], record["session_id"])
    info = snapshot.get(pid) if type(pid) is int else None
    scope = linux_birth_scope(getattr(info, "birth", None))
    if (scope is None or any(type(value) is not int or value < 0
                             for value in (info.ppid, info.pgid, info.session))):
        return None
    return info.ppid, int(scope[0]), info.pgid, info.session


def _linux_ancestor_chain(snapshot, start: int):
    """[(pid, start ticks)] from ``start`` up its recorded parents, or None.

    Every link must be the census's own validated record, not an unknown
    (raced) row, and each parent must have started strictly before its
    child: an equal or younger parent may be a reused pid, and accepting it
    would drop a real ancestor. A parent the producer could not verify only
    because it is not a live identity row is answered by its own validated
    topology and the same ordering. A cycle or an overlong walk proves nothing.

    One exception to strict ordering: a parent started in the same clock tick
    as its child (a shell that forks its command at once) is accepted only
    when the producer itself verified that edge: both are live identity rows
    of this census and the child's parent edge is not unverified. A pid
    reused by another process within that same tick is not excluded by the
    census; it would need the pid space to wrap inside one tick.
    """
    chain, node, child, child_ticks = [], start, None, None
    limit = len(getattr(snapshot, "topology", {})) + len(snapshot) + 1
    unknown = getattr(snapshot, "unknown", {})
    unverified = getattr(snapshot, "unverified_parents", ())
    while node != 0:
        if len(chain) > limit or any(node == pid for pid, _ in chain) or node in unknown:
            return None
        record = _linux_chain_record(snapshot, node)
        if record is None:
            return None
        if child_ticks is not None and not record[1] < child_ticks and not (
                record[1] == child_ticks and child in snapshot and node in snapshot
                and child not in unverified):
            return None
        chain.append((node, record[1]))
        node, child, child_ticks = record[0], node, record[1]
    return chain


def _linux_record_launch_ancestors(snapshot) -> dict | None:
    """This process's ancestor chain, to be recorded before it starts a tree."""
    scope = getattr(snapshot, "topology_scope", None)
    chain = _linux_ancestor_chain(snapshot, os.getpid()) if snapshot else None
    if chain is None or not isinstance(scope, Mapping):
        return None
    return {"scope": (scope.get("boot_id"), scope.get("pidns_inode")), "chain": tuple(chain)}


def _linux_launch_adopters(snapshot, recorded):
    """Every live (pid, start ticks) that can hold an orphan of this launch.

    Linux reparents an orphan only to a subreaper among its ancestors inside
    its PID namespace, else to that namespace's init. Outside the tree those
    ancestors are this launching process and its ancestors. A process can
    stop being a subreaper, or be exiting, after adopting, so the current
    chain alone is not enough; but this process only ever moves up to an
    ancestor it already had, so every possible adopter is on the chain
    recorded before the launch (taken where it is still the same incarnation:
    same pid and start ticks) or on the current chain, or is pid 1. None when
    the record is missing or in other coordinates, or the current chain is
    unproven.
    """
    scope = getattr(snapshot, "topology_scope", None)
    current = _linux_ancestor_chain(snapshot, os.getpid())
    if (current is None or not isinstance(recorded, Mapping) or not isinstance(scope, Mapping)
            or recorded.get("scope") != (scope.get("boot_id"), scope.get("pidns_inode"))
            or not isinstance(recorded.get("chain"), tuple) or not recorded["chain"]):
        return None
    # Pairs, not pids: a reused pid (other start ticks) is another process and
    # holds nothing of ours, so it never matches a recorded ancestor.
    return set(current) | set(recorded["chain"])


def _linux_outside_launch_proven(snapshot, pid, oldest, owned, groups, sessions, adopters) -> bool:
    """A row started at or after the launch, proved never to be in its tree.

    Walk recorded parents, each strictly older than its child, to the first
    process started before the oldest launch birth. That process predates the
    launch, so it is not in the tree; if it is also not a possible adopter
    (this process, its ancestors, pid 1), nothing in the chain was ever
    reparented out of the tree, so the row is not and never was a member.
    A parent outside this namespace (0) likewise holds no orphan of the tree,
    whose orphans go to an ancestor inside the namespace. Any owned pid,
    private group or session, missing or contradictory record, cycle, or
    parent that is not strictly older keeps the row unproven.
    """
    node, child_ticks, seen = pid, None, set()
    while True:
        if node in owned or node in seen or node == 0:
            return False
        seen.add(node)
        record = _linux_chain_record(snapshot, node)
        if record is None:
            return False
        parent, ticks, group, session = record
        if child_ticks is not None and not ticks < child_ticks:
            return False  # an equal or younger parent may be a reused pid
        if ticks < oldest:
            return node != 1 and (node, ticks) not in adopters
        if group in groups or session in sessions:
            return False
        if parent == 0:
            return True
        node, child_ticks = parent, ticks


def _linux_kernel_pid_absent(pid: int, original_clock) -> bool:
    """Independent kernel lookup in verified PID coordinates, never a signal."""
    before = _read_linux_clock()
    if before is None or before != _eligible_linux_clock(original_clock):
        return False
    try:
        # Positive control: both queries must actually work in this venue.
        if platform.process_group(os.getpid()) <= 0 or platform.session_id(os.getpid()) <= 0:
            return False
        for query in (platform.process_group, platform.session_id):
            try:
                query(pid)
            except OSError as exc:
                if exc.errno != errno.ESRCH:
                    return False
            else:
                return False  # Includes an unreaped Z leader with live threads.
        if platform.process_group(os.getpid()) <= 0 or platform.session_id(os.getpid()) <= 0:
            return False
    except (OSError, ValueError, TypeError):
        return False
    return _read_linux_clock() == before


def _linux_private_selectors(process):
    """One set of private group/session selectors for all census evidence."""
    groups = set(getattr(process, "_astrid_owned_groups", ()))
    sessions = set(getattr(process, "_astrid_owned_sessions", ()))
    if hasattr(process, "_astrid_process_group_id"):
        launch_group = int(process._astrid_process_group_id)
        groups.add(launch_group)
        sessions.add(launch_group)
    return groups, sessions


def _validate_linux_terminal_replacement(process, snapshot, custody, record, birth,
                                         parent, group, session, *, observed_members=()):
    """A later sample may identify only the same comparable unrelated replacement."""
    from .process_group import CleanupUncertainError, _clock_for_birth

    origin = _clock_for_birth(birth, record.get("replacement_clock"))
    current = _clock_for_birth(birth, getattr(snapshot, "topology_clock", None))
    groups, sessions = _linux_private_selectors(process)
    owned = set(getattr(custody, "_handles", {})) | set(getattr(custody, "_linux_unadmitted_terminal", {}))
    owned.update(getattr(process, "_astrid_tree_members", {}))
    owned.update(pid for pid, _ in getattr(process, "_astrid_tree_exited", {}))
    owned.update(observed_members)
    if (birth != record.get("replacement_birth") or origin is None or current != origin
            or getattr(snapshot, "topology_scope", None) != {
                "boot_id": origin["boot_id"], "pidns_inode": origin["pidns_inode"]}
            or any(type(value) is not int or value < 0 for value in (parent, group, session))
            or parent in owned or group in groups or session in sessions):
        raise CleanupUncertainError("terminal replacement clock or private ancestry unresolved")


def _linux_zombie_ancestry(snapshot, pid, birth):
    """Use only the producer's scoped, matching Z topology as ancestry evidence."""
    from .process_group import CleanupUncertainError, linux_birth_scope

    row = getattr(snapshot, "topology", {}).get(pid)
    if row is None:
        return None
    scope = getattr(snapshot, "topology_scope", None)
    parsed = linux_birth_scope(birth)
    if (not isinstance(scope, Mapping) or parsed is None
            or scope.get("boot_id") != parsed[1]
            or type(scope.get("pidns_inode")) is not int or scope["pidns_inode"] <= 0
            or not isinstance(row, Mapping) or row.get("pid") != pid
            or row.get("kind") != "exited" or row.get("start_ticks") != parsed[0]
            or any(type(row.get(key)) is not int or row[key] < 0
                   for key in ("parent_pid", "process_group", "session_id"))):
        raise CleanupUncertainError("canonical zombie ancestry contradicts census")
    return row


def _validate_linux_zombies(process, snapshot, custody, *, observed_members=(), exited=None):
    """Z rows are never live/admitted members, but their ancestry can block."""
    from .process_group import CleanupUncertainError, linux_birth_scope

    handles = getattr(custody, "_handles", {})
    known = dict(getattr(process, "_astrid_tree_members", {}))
    known.update({pid: entry[0] for pid, entry in handles.items()})
    terminal = getattr(custody, "_linux_unadmitted_terminal", {})
    owned = set(known) | set(terminal) | set(observed_members)
    owned.update(pid for pid, _ in getattr(process, "_astrid_tree_exited", {}))
    root_scope = linux_birth_scope(known.get(getattr(process, "pid", None)))
    scope = getattr(snapshot, "topology_scope", None)
    coordinates_match = (root_scope is not None and isinstance(scope, Mapping)
                         and (scope.get("boot_id"), str(scope.get("pidns_inode"))) == root_scope[1:])
    groups, sessions = _linux_private_selectors(process)
    exits = getattr(snapshot, "exited", {}) if exited is None else exited
    for pid, birth in exits.items():
        if pid in snapshot:
            raise CleanupUncertainError("canonical zombie contradicts live census")
        row = _linux_zombie_ancestry(snapshot, pid, birth)
        relevant = row is not None and (row["parent_pid"] in owned
                                          or row["process_group"] in groups
                                          or row["session_id"] in sessions)
        if pid in terminal:
            record = terminal[pid]
            replacement = record.get("replacement_birth")
            if birth != (replacement or record["birth_id"]):
                raise CleanupUncertainError("unadmitted terminal candidate zombie identity changed")
            if replacement is not None:
                if row is None or not coordinates_match or relevant:
                    raise CleanupUncertainError("terminal replacement zombie ancestry unresolved")
                _validate_linux_terminal_replacement(
                    process, snapshot, custody, record, birth, row["parent_pid"],
                    row["process_group"], row["session_id"], observed_members=observed_members,
                )
            continue  # Exact terminal observation, not a retained process exit.
        if pid in known:
            if birth != known[pid]:
                raise CleanupUncertainError("retained or observed zombie identity changed")
            if pid not in handles:
                raise CleanupUncertainError("unadmitted observed zombie ancestry unresolved")
            continue  # Final verification independently proves retained exit.
        # A child of a live owned incarnation that exited before any census saw it
        # live is an exited descendant awaiting that owner's reap; its exit is
        # positively witnessed, and nothing of it remains to admit or signal.
        awaiting = (row is not None and row["parent_pid"] in known
                    and _linux_live_birth(snapshot, known[row["parent_pid"]], row["parent_pid"]))
        if row is None or not coordinates_match or pid in owned or (relevant and not awaiting):
            raise CleanupUncertainError("unverified zombie child or private group member")


def _linux_live_birth(snapshot, birth: str | None, pid: int) -> bool:
    """Whether this census reads ``pid`` live as exactly ``birth``."""
    row = snapshot.get(pid) if birth is not None else None
    return row is not None and row.birth == birth


def _linux_leaderless_walk_refusal(snapshot, pgid: int, leader_birth: str, members) -> str:
    """Why the journalled group's ``members`` may not be walked without a live
    leader; ``""`` when they may.

    Row evidence alone never admits: session == group == the journalled pid,
    started no earlier than the leader, is equally true of a session that took
    the pid over after the leader was reaped and the pid counter wrapped
    without a live witness. The walk needs the group's id positively tied to
    the journalled leader, and only the leader's own unreaped zombie of the
    exact journalled birth gives that: the kernel keeps a pid number allocated
    until every task of its group and session is gone, so while that zombie
    holds it the id cannot name another session. A launcher's pidfd does not
    hold the number (it keeps the kernel's pid record, which the kernel
    detaches from the number as soon as its last task is gone), so a reaped
    leader refuses the walk and nothing is signalled.

    Given that anchor, each member must still show from its own row that it
    belongs to the leader's session and group: no row of any kind holds the
    group's pid; the census is in the journal's boot and PID namespace; and
    every member is a live row of this user with session == group == the
    journalled pid, started no earlier than the leader. Any row (live, zombie
    or classified topology) started after the leader with a lower pid is
    evidence of a pid counter wrap since the leader and also refuses the walk.
    """
    from .process_group import linux_birth_scope

    scope, observed = linux_birth_scope(leader_birth), getattr(snapshot, "topology_scope", None)
    if (scope is None or not isinstance(observed, Mapping)
            or (observed.get("boot_id"), str(observed.get("pidns_inode"))) != scope[1:]):
        return "the census is not in the journal's boot and PID namespace"
    if pgid in snapshot:
        return "the census held a live row at the group's pid that is no longer observable"
    if any(pgid in getattr(snapshot, name, {}) for name in ("unknown", "outside_scope", "identity_unavailable")):
        return "an unresolved row holds the group's pid"
    witness = getattr(snapshot, "exited", {}).get(pgid)
    if witness is None:
        return ("the journalled leader is reaped: no unreaped incarnation holds the group's pid, "
                "which may name another session")
    if witness != leader_birth:
        return "another incarnation's zombie holds the group's pid"
    leader_ticks = int(scope[0])
    started = {pid: linux_birth_scope(info.birth) for pid, info in snapshot.items()}
    if any(type(pid) is not int or pid < pgid and (birth is None or int(birth[0]) > leader_ticks)
           for pid, birth in started.items()):
        return "the pid counter wrapped since the leader (or a lower pid has an unreadable start)"
    for pid, row in getattr(snapshot, "topology", {}).items():
        ticks = row.get("start_ticks") if isinstance(row, Mapping) else None
        if (type(pid) is not int or pid < pgid
                and (not isinstance(ticks, str) or not ticks.isdigit() or int(ticks) > leader_ticks)):
            return "the pid counter wrapped since the leader"
    for row in members.values():
        member = linux_birth_scope(row.birth)
        if (member is None or member[1:] != scope[1:] or int(member[0]) < leader_ticks
                or row.pgid != pgid or row.session != pgid or row.uid != os.geteuid()):
            return "a member is not proved to be the journalled leader's"
    return ""


def _signal_linux_observed_group(pgid: int, signum: int, leader_birth: str) -> None:
    from .process_group import (
        _census_complete_for,
        _process_snapshot,
        _resampled,
        adopt_release17_linux_birth,
        release17_refusal_hint,
        scoped_linux_identity,
    )

    outcome, adopted = adopt_release17_linux_birth(pgid, leader_birth)
    if outcome == "ended":
        return  # Recorded under another boot: no member can exist now.
    if adopted is None:
        raise OSError("legacy or unscoped process group journal cannot authorize signalling"
                      + release17_refusal_hint(leader_birth, pgid))
    leader_birth = adopted

    def answered(sample):
        return _census_complete_for(sample, anchor_birth=leader_birth, group=pgid)

    snapshot = _resampled(_process_snapshot(), answered, None)
    if not answered(snapshot):
        raise OSError("process group census incomplete")
    members = {pid: row for pid, row in snapshot.items() if row.pgid == pgid}
    if not members:
        return
    refusal = _linux_leaderless_walk_refusal(snapshot, pgid, leader_birth, members)

    def verify_leader():
        leader = scoped_linux_identity(pgid)
        if leader is None and not refusal:
            return None  # The leader's unreaped zombie holds the group's pid: nothing was reused.
        if leader is None or leader["birth_id"] != leader_birth or leader["process_group"] != pgid:
            raise OSError("process group leader is absent or changed")
        return leader

    if scoped_linux_identity(pgid) is None and refusal:
        # Refused before anything is signalled.
        raise OSError(f"process group leader is absent or changed: {refusal}; nothing was signalled")
    verify_leader()
    # A journal is not a retained handle. Never widen a historical group
    # observation to a new leader; recheck its full birth around each member.
    for pid, row in sorted(members.items(), key=lambda item: item[0] == pgid):
        verify_leader()
        identity = scoped_linux_identity(pid)
        if (identity is None or identity["birth_id"] != row.birth or identity["process_group"] != pgid
                or identity["uid"] != row.uid or (not refusal and identity.get("session_id") != pgid)):
            raise OSError("process group member changed")
        verify_leader()
        platform.signal_process(identity, signum)


_configure_from_environment()
