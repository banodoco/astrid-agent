"""Census scope: classification, completeness and coverage of a process census.

``process_group.py`` is held to a 1200-line budget
(``scripts/reshape/compare_execution_size.py``), so the Linux census helpers
that classify a Runtime census against one observer, decide whether it answers
one recovery question completely, and cover a launch's retained births live
here. Nothing changes about what a census proves: the helpers read the census
and the launch's retained records only, and never grant signal authority.

Every definition below is the one ``process_group`` held, moved unchanged: each
reads its collaborators and its former module globals through
``process_group`` at call time, so a monkeypatch on ``process_group`` reaches
it exactly as before. ``_census_complete_for_dated_target`` is the one
addition, kept apart from the moved definitions.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, cast

if TYPE_CHECKING:
    from .process_group import _Census, _ProcessInfo


def release17_linux_birth(birth: Any) -> tuple[str, str] | None:
    """``(boot_id, start_ticks)`` of a Release 14-17 record, which always holds
    the kernel's canonical lowercase UUID boot id; any other token is not one."""
    from . import process_group as pg

    legacy = pg.re.fullmatch(r"([^\s:;]+):([0-9]+)", birth) if isinstance(birth, str) else None
    try:
        if legacy is None or str(pg.uuid.UUID(legacy.group(1))) != legacy.group(1):
            return None
    except ValueError:
        return None
    return legacy.group(1), legacy.group(2)


def release17_refusal_hint(birth: Any, pgid: Any, marker: Any = None) -> str:
    """Operator remedy for an unadoptable Release 14-17 record; nothing is deleted."""
    from . import process_group as pg

    if pg.release17_linux_birth(birth) is None:
        return ""
    held = f"{marker} holds" if marker else "the task-scope journal holds"
    target = pg.Path(marker).name if marker else "that journal entry"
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
    from . import process_group as pg

    if pg.linux_birth_scope(birth) is not None:
        return "scoped", birth
    legacy = pg.release17_linux_birth(birth)
    if legacy is None or type(pid) is not int or pid <= 1:
        return "diagnostic", None
    try:
        observer = pg.scoped_linux_identity(pg.os.getpid())
        if observer is None:
            return "diagnostic", None
        _, boot, pidns = pg.linux_birth_scope(observer["birth_id"])
        if legacy[0] != boot:
            return "ended", None
        identity = pg.scoped_linux_identity(pid)
    except OSError:
        return "diagnostic", None
    if (identity is None or pg.linux_birth_scope(identity["birth_id"]) != (legacy[1], boot, pidns)
            or type(identity.get("uid")) is not int or identity["uid"] != observer.get("uid")):
        return "diagnostic", None
    return "scoped", identity["birth_id"]


def _linux_process_snapshot() -> _Census:
    """Adapt the producer's non-atomic, explicitly qualified observations."""
    from . import process_group as pg

    try:
        observer_clock = pg._read_linux_clock()
        observer = pg.scoped_linux_identity(pg.os.getpid()) if observer_clock is not None else None
        if pg._read_linux_clock() != observer_clock:
            observer_clock = None
        # An older diagnostic pin cannot supply age evidence.
        observed = (pg.process_binding.census(include_topology=True)
                    if callable(getattr(pg.process_binding, "observation_clock", None))
                    else pg.process_binding.census())
        entries = pg._Census()
        entries.topology = {pid: dict(row) for pid, row in getattr(observed, "topology", {}).items()}
        scope = getattr(observed, "topology_scope", None)
        entries.topology_scope = dict(scope) if isinstance(scope, pg.Mapping) else None
        entries.topology_clock = pg._eligible_linux_clock(getattr(observed, "topology_clock", None))
        entries.status = observed.status
        entries.failure = observed.failure
        entries.unknown = dict(observed.unknown)
        entries.unverified_parents = frozenset(observed.unverified_parents)
        for pid, row in observed.live.items():
            entries[pid] = _linux_live_row(pid, row)
        for pid, birth in observed.exited.items():
            if pg.linux_birth_scope(birth) is None:
                raise OSError("Linux zombie witness lacks complete birth scope")
            entries.exited[pid] = birth
        if entries.status not in {"complete", "partial", "unavailable"}:
            raise OSError("Linux census status unavailable")
        if entries.status == "complete" and (entries.unknown or entries.unverified_parents or entries.failure):
            raise OSError("Linux census status contradicts its observations")
        if observer is not None:
            pg._classify_linux_census_scope(entries, observer["pid"], observer["birth_id"], observer_clock)
        # Rows left unresolved are answered lazily, by the first caller that
        # needs a complete census; a caller that only reads rows never pays.
        entries.settled = not (entries.unknown or entries.unverified_parents) or entries.topology_clock is None
        entries.observer = None if observer is None else (observer["pid"], observer["birth_id"], observer_clock)
        return entries
    except (OSError, ValueError, UnicodeError, KeyError, AttributeError, TypeError) as exc:
        return pg._failed_census(f"Linux census unavailable: {exc}")


def _linux_live_row(pid, row) -> "_ProcessInfo":
    from . import process_group as pg

    if row.get("pid") != pid or pg.linux_birth_scope(row.get("birth_id")) is None:
        raise OSError("Linux census row lacks complete birth scope")
    return pg._ProcessInfo(pid, row["parent_pid"], row["process_group"], row["birth_id"],
                           uid=row["uid"], session=row["session_id"])


def _settle_raced_rows(entries: _Census) -> None:
    """Answer the rows the producer left unresolved from one fresh census, in place.

    A row that appeared, vanished or changed between the producer's two reads
    carries no topology, a row whose identity detail was unreadable at that
    instant keeps no classified topology, and an edge whose parent was not a
    live identity in the same sample stays unverified. On a shared host every
    sample has new ones, so a caller that re-reads the whole census may never
    settle. Each unresolved row is answered by its own row in one more producer
    census: a stable live row or an unreaped zombie enters this census with its
    topology, a vanished pid leaves the unknown set, and a row the fresh census
    still cannot read keeps that fresher evidence for the caller's bounded
    re-sample. Nothing here reads a pid the first census resolved, and a fresh
    census in other coordinates settles nothing.
    """
    from . import process_group as pg

    edges = set(entries.unverified_parents)
    unresolved = set(entries.unknown) | edges
    if not unresolved:
        return
    fresh = pg.process_binding.census(include_topology=True)
    if (fresh.topology_scope != entries.topology_scope
            or pg._eligible_linux_clock(fresh.topology_clock) != entries.topology_clock):
        return
    for pid in sorted(unresolved):
        entries.topology.pop(pid, None)
        if pid in fresh.live:
            entries[pid] = _linux_live_row(pid, fresh.live[pid])
            entries.exited.pop(pid, None)
        elif pid in fresh.exited and pid in fresh.topology and pg.linux_birth_scope(fresh.exited[pid]):
            entries.pop(pid, None)
            entries.exited[pid] = fresh.exited[pid]
        elif pid in fresh.unknown:
            # Still unreadable: keep only the fresh census's own evidence.
            entries.pop(pid, None)
            entries.exited.pop(pid, None)
            entries.unknown[pid] = fresh.unknown[pid]
        else:
            entries.pop(pid, None)  # Vanished: no live row and no witness.
            entries.exited.pop(pid, None)
            entries.unknown.pop(pid, None)
            continue
        if pid in fresh.topology:
            entries.topology[pid] = dict(fresh.topology[pid])
        entries.unknown.pop(pid, None)
    entries.unverified_parents = frozenset(
        pid for pid in edges if pid in entries and pid in fresh.unverified_parents)
    if entries.observer is not None:
        # Rows that gained a readable topology are classified like any other.
        pg._classify_linux_census_scope(entries, *entries.observer)
    if not entries.unknown and not entries.unverified_parents:
        entries.status, entries.failure = "complete", None
    else:
        entries.status = "partial"
        entries.failure = (f"Linux proc census partial: {len(entries.unknown)} unknown rows, "
                           f"{len(entries.unverified_parents)} unverified parent edges")


def _census_complete(snapshot: Mapping[int, _ProcessInfo]) -> bool:
    """Whether the census resolved every row; an adapter's raced rows are answered first."""
    if getattr(snapshot, "settled", True) is False:
        setattr(snapshot, "settled", True)  # Once per census, whether or not the fresh read settles it.
        _settle_raced_rows(cast("_Census", snapshot))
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
      the target group, which does), unless this census resolved the row's own
      incarnation: a live row agreeing with the record and carrying a scoped
      birth in this census's own boot and PID namespace. Such a row's group is
      read from the row itself, so the classification that lists it here --
      its inbound edge to an unattributable parent, on a host where that
      parent's namespace is denied -- leaves no other member unproven, and the
      row is a member the census did resolve. An unattributable member of the
      group has its own row here and still refuses;
    * ``descendants_of``: walking recorded parents from the row reaches pid 1
      or parent 0 (no visible parent), or a process older than the target's
      live row in this census, without reaching the target, an unresolved pid
      or a cycle, and each parent strictly older than its child (an equal or
      younger parent may be a reused pid, so the edge is unproven). A row
      whose chain reaches the target is a hidden member and is never excluded.
    """
    from . import process_group as pg

    if pg._census_complete(snapshot):
        return True
    targets = tuple(value for value in (pid, group, descendants_of) if value is not None)
    status, edges = getattr(snapshot, "status", None), set(getattr(snapshot, "unverified_parents", ()))
    if (not pg.sys.platform.startswith("linux") or not snapshot or not targets
            or any(type(value) is not int or value <= 1 for value in targets)
            or getattr(snapshot, "unknown", None)
            or not ((status == "complete" and not edges and not getattr(snapshot, "failure", None))
                    or (status == "partial" and edges))
            or any(type(edge) is not int or snapshot.get(edge) is None for edge in edges)):
        return False
    if anchor_birth is None:
        # The caller's own numbers: anchor them on this observer's namespace.
        try:
            anchor_birth = (pg.scoped_linux_identity(pg.os.getpid()) or {}).get("birth_id")
        except OSError:
            return False
    scope, observed = pg.linux_birth_scope(anchor_birth), getattr(snapshot, "topology_scope", None)
    if (scope is None or not isinstance(observed, pg.Mapping)
            or type(observed.get("pidns_inode")) is not int
            or (observed.get("boot_id"), str(observed["pidns_inode"])) != scope[1:]):
        return False
    rows = {}
    for row_pid in (set(getattr(snapshot, "outside_scope", {}))
                    | set(getattr(snapshot, "identity_unavailable", {}))):
        row = pg._classified_row(snapshot, row_pid)
        if row is None or row_pid == pid:
            return False
        if group is not None and (row_pid == group or row["process_group"] == group):
            # A resolved member: _classified_row has agreed this record with the
            # live row, whose own scoped birth must be in this census's boot and
            # PID namespace for its group to be the target group's. An
            # unattributable member keeps no live row and still refuses.
            live = snapshot.get(row_pid)
            live_scope = None if live is None else pg.linux_birth_scope(getattr(live, "birth", None))
            if live_scope is None or live_scope[1:] != scope[1:]:
                return False
        rows[row_pid] = row
    if descendants_of is None:
        return True
    anchor = snapshot.get(descendants_of)
    anchor_scope = pg.linux_birth_scope(getattr(anchor, "birth", None))
    anchor_ticks = int(anchor_scope[0]) if anchor_scope is not None else None
    return all(pg._proven_non_descendant(snapshot, rows, row_pid, descendants_of, anchor_ticks)
               for row_pid in set(rows) | edges)


def _census_complete_for_dated_target(snapshot, *, anchor_birth, group, descendants_of,
                                    target_birth) -> bool:
    """``_census_complete_for`` for a scope whose leader has no live row.

    ``_census_complete_for`` dates a ``descendants_of`` target by its live row,
    so once the leader is a zombie or reaped every classified row must instead
    walk a whole ancestry in which each parent is strictly older than its
    child; the kernel's own same-tick threads (pid 2 and its children) never
    show that, and no task scope could settle on a non-root host. Here the
    target is dated by ``target_birth``, its own journalled birth, which must
    be a scoped birth in this census's boot and PID namespace (the check the
    unchanged function applies to its anchor): a row started before it is no
    descendant of it, exactly as a row older than the target's live row is
    not. The pre-checks and the row validation are the unchanged function's,
    called without ``descendants_of``; only the target ticks handed to the
    walk differ. Without a journalled birth nothing dates the target, and the
    unchanged walk answers by the target's live row alone.
    """
    from . import process_group as pg

    if not pg._census_complete_for(snapshot, anchor_birth=anchor_birth, group=group):
        return False
    dated, observed = pg.linux_birth_scope(target_birth), getattr(snapshot, "topology_scope", None)
    if dated is None:
        return pg._census_complete_for(snapshot, anchor_birth=anchor_birth, group=group,
                                       descendants_of=descendants_of)
    if (not isinstance(observed, pg.Mapping)
            or (observed.get("boot_id"), str(observed.get("pidns_inode"))) != dated[1:]):
        return False  # a birth from another boot or namespace dates nothing
    rows = {row_pid: pg._classified_row(snapshot, row_pid)
            for row_pid in set(getattr(snapshot, "outside_scope", {}))
            | set(getattr(snapshot, "identity_unavailable", {}))}
    return all(pg._proven_non_descendant(snapshot, rows, row_pid, descendants_of, int(dated[0]))
               for row_pid in set(rows) | set(getattr(snapshot, "unverified_parents", ())))


def _classified_row(snapshot, pid: Any) -> dict[str, int] | None:
    """The row's own topology, or None when any field is unproven."""
    from . import process_group as pg

    row = getattr(snapshot, "topology", {}).get(pid)
    if (type(pid) is not int or pid <= 0 or not isinstance(row, pg.Mapping)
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
        live_scope = pg.linux_birth_scope(live.birth)
        if (witness is not None or row["kind"] != "live" or live_scope is None or live_scope[0] != ticks
                or (live.ppid, live.pgid, live.session)
                != (row["parent_pid"], row["process_group"], row["session_id"])):
            return None
    if witness is not None:
        witness_scope = pg.linux_birth_scope(witness)
        if row["kind"] != "exited" or witness_scope is None or witness_scope[0] != ticks:
            return None
    return {"parent_pid": row["parent_pid"], "process_group": row["process_group"],
            "session_id": row["session_id"], "start_ticks": int(ticks)}


def _proven_non_descendant(snapshot, rows, pid: int, target: int, target_ticks: int | None) -> bool:
    from . import process_group as pg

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
            scope = pg.linux_birth_scope(getattr(info, "birth", None))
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
    from . import process_group as pg

    if snapshot.status != "partial":
        return
    births = {(observer_pid, observer_birth)}
    clocks = {(observer_pid, observer_birth): observer_clock}
    unresolved = set(snapshot.unknown) | set(snapshot.unverified_parents)
    excluded = {
        pid for pid in unresolved
        if pg._scoped_linux_rows_excludable(snapshot, births, clocks, {pid})
    }
    # A denied namespace on the caller's parent leaves the caller's inbound
    # edge unverified. The exactly observed caller is not its own descendant;
    # retain this edge for the same per-launch recheck as the older rows.
    observer = snapshot.get(observer_pid)
    if (observer_pid in snapshot.unverified_parents and observer_pid not in snapshot.unknown
            and observer is not None and observer.birth == observer_birth
            and observer.ppid in excluded
            and pg._clock_for_birth(observer_birth, observer_clock) == snapshot.topology_clock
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
                and isinstance(row, pg.Mapping) and row.get("pid") == pid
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
    from . import process_group as pg

    clock = pg._eligible_linux_clock(clock)
    scope = pg.linux_birth_scope(birth)
    if clock is None or scope is None or scope[1:] != (clock["boot_id"], str(clock["pidns_inode"])):
        return None
    return clock


def _capture_linux_birth(read, pid: int) -> tuple[str, dict[str, Any] | None]:
    """Bracket the original synchronous read, never stamp an earlier birth."""
    from . import process_group as pg

    before = pg._read_linux_clock()
    birth = read(pid)
    after = pg._read_linux_clock()
    return birth, pg._clock_for_birth(birth, before) if before is not None and before == after else None


def _remember_linux_birth(custody, pid: int, birth: str, clock: Any) -> None:
    from . import process_group as pg

    if custody is not None and pg.sys.platform.startswith("linux"):
        if not hasattr(custody, "_linux_birth_clocks"):
            custody._linux_birth_clocks = {}
        custody._linux_birth_clocks.setdefault((pid, birth), pg._clock_for_birth(birth, clock))


def _linux_coverage_births(process):
    custody = getattr(process, "_astrid_custody", None)
    births = set(getattr(process, "_astrid_tree_members", {}).items())
    births.update((pid, entry[0]) for pid, entry in getattr(custody, "_handles", {}).items())
    births.update(getattr(process, "_astrid_tree_exited", {}).keys())
    births.update((pid, record["birth_id"]) for pid, record in
                  getattr(custody, "_linux_unadmitted_terminal", {}).items())
    return custody, births


def _tree_census_complete(process, snapshot) -> bool:
    from . import process_group as pg

    if pg._census_complete(snapshot):
        return True
    custody, births = pg._linux_coverage_births(process)
    root_birth = getattr(process, "_astrid_process_birth", None)
    if not isinstance(custody, pg.ProcessCustody) or custody.process is not process:
        return False
    root_entry = custody._handles.get(process.pid)
    if (pg.linux_birth_scope(root_birth) is None or root_entry is None
            or root_entry[0] != root_birth or root_entry[1] is None):
        return False
    groups, sessions = pg._linux_private_selectors(process)
    return pg._scoped_linux_census_complete(
        snapshot, births, getattr(custody, "_linux_birth_clocks", {}),
        groups=groups, sessions=sessions,
        launch_ancestors=getattr(process, "_astrid_launch_ancestors", None),
    )


def _can_refresh_reaped_root(process, snapshot) -> bool:
    """Permit one fresh observation, not an absence finding on this sample."""
    from . import process_group as pg

    custody, births = pg._linux_coverage_births(process)
    pid = process.pid
    birth = getattr(process, "_astrid_process_birth", None)
    if (not pg.sys.platform.startswith("linux") or not isinstance(custody, pg.ProcessCustody)
            or custody.process is not process or custody._uncertain is not None
            or type(process.returncode) is not int or pg.linux_birth_scope(birth) is None
            or not isinstance(snapshot, pg._Census) or snapshot.status != "partial"):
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
        row = pg._classified_row(snapshot, pid)
        history = snapshot.topology[pid]
        if (row is None or history.get("observation") != "before-disappearance"
                or history["start_ticks"] != pg.linux_birth_scope(birth)[0]
                or row["parent_pid"] != pg.os.getpid()):
            return False
    # The retained original child's wait is independent of the census.
    # All other unresolved rows must already meet the existing scoped rule.
    # The original sample remains partial; the caller must validate a fresh one.
    unresolved = (set(snapshot.unknown) | set(snapshot.unverified_parents)) - {pid}
    groups, sessions = pg._linux_private_selectors(process)
    return pg._scoped_linux_rows_excludable(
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
    from . import process_group as pg

    try:
        before = pg.scoped_linux_identity(parent)
        current = pg.scoped_linux_identity(child)
        after = pg.scoped_linux_identity(parent)
    except OSError as exc:
        raise pg.CleanupUncertainError("owned parent/child birth unavailable") from exc
    if (before is None or after is None
            or before["birth_id"] != parent_birth or after["birth_id"] != parent_birth
            or before["uid"] != after["uid"]
            or (parent_uid is not None and before["uid"] != parent_uid)):
        raise pg.CleanupUncertainError("owned parent or child identity changed after census")
    if allow_decline and (current is None or current["birth_id"] != child_birth):
        return False  # Observation only; independent terminal proof is still required.
    if (current is None or (child_uid is not None and current["uid"] != child_uid)
            or current["birth_id"] != child_birth or current["parent_pid"] != parent):
        raise pg.CleanupUncertainError("owned parent or child identity changed after census")
    return True


def _linux_census_child(process, known, snapshot, parent, parent_birth, parent_row, info) -> bool:
    """Record a child the census first showed under ``parent``; whether the walk follows it.

    The edge is bracketed again before the child is trusted. When that bracket
    declined, the first row is kept for the broker's reconciliation only when
    the child left a witness: an unreaped zombie, or a later birth now holding
    the pid. A child whose owner already reaped it left no trace: it is not a
    member, and the broker refuses one presented without a witness.
    """
    from . import process_group as pg

    custody = getattr(process, "_astrid_custody", None)
    entry = getattr(custody, "_handles", {}).get(info.pid)
    edge_live = True
    if pg.sys.platform.startswith("linux") and isinstance(snapshot, pg._Census):
        if info.pid in snapshot.unverified_parents:
            raise pg.CleanupUncertainError("unverified child edge of owned parent")
        edge_live = _linux_parent_edge(
            parent, parent_birth, info.pid, info.birth, parent_uid=parent_row.uid,
            child_uid=info.uid, allow_decline=(isinstance(custody, pg.ProcessCustody)
                and (entry is None or entry[0] != info.birth)),
        )
    if not edge_live and _linux_left_no_trace(info.pid):
        return False
    known[info.pid] = info.birth
    # Rediscovery of a previously registered birth cannot stamp it.
    clock = None if entry is not None and entry[0] == info.birth else getattr(snapshot, "topology_clock", None)
    pg._remember_linux_birth(custody, info.pid, info.birth, clock)
    if not edge_live:
        snapshot.declined_edges.add(info.pid)
        return False  # Keep the first row for broker reconciliation; do not traverse it.
    return True


def _linux_left_no_trace(pid: int) -> bool:
    """Whether nothing live or unreaped holds ``pid``.

    Runtime answers ``None`` only for a pid no task holds or one already
    exiting, and the zombie reader answers ``None`` only for a read that found
    no unreaped exit; a failed read is not a witness either way, so the child
    then keeps its row for the broker.
    """
    from . import process_group as pg

    try:
        return pg.scoped_linux_identity(pid) is None and pg.process_binding.zombie_birth(pid) is None
    except (OSError, ValueError, AttributeError):
        return False


def _observation_exit_proven(process, pid, birth):
    from . import process_group as pg

    custody = getattr(process, "_astrid_custody", None)
    if pg.sys.platform.startswith("linux") and isinstance(custody, pg.ProcessCustody):
        return custody._linux_final_exit_proven(pid, birth)
    return pg._retained_incarnation_exited(process, pid, birth)


def _linux_later_birth(previous: str, current: str, *, previous_clock=None, current_clock=None) -> bool:
    """Strictly later birth only under the original matching zero-offset clock."""
    from . import process_group as pg

    if not pg.sys.platform.startswith("linux"):
        return False
    old, new = pg.linux_birth_scope(previous), pg.linux_birth_scope(current)
    clock = pg._clock_for_birth(previous, previous_clock)
    return bool(clock is not None and pg._clock_for_birth(current, current_clock) == clock
                and old is not None and new is not None and old[1:] == new[1:]
                and int(new[0]) > int(old[0]))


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
    from . import process_group as pg

    return pg._CensusEvidence(snapshot)


def _validate_linux_private_live(process, snapshot):
    from . import process_group as pg

    groups, sessions = pg._linux_private_selectors(process)
    if any(info.pgid in groups or info.session in sessions for info in snapshot.values()):
        raise pg.CleanupUncertainError("owned group or session members remain")


def _validate_linux_final_snapshot(process, snapshot):
    """A second absence sample must not bypass live or retained obligations."""
    from . import process_group as pg

    custody, births = pg._linux_coverage_births(process)
    if isinstance(custody, pg.ProcessCustody):
        custody._check_linux_terminal_census(pg._census_evidence(snapshot))
        for pid, (birth, _) in custody._handles.items():
            if not ((pid == process.pid and process.returncode is not None)
                    or custody._linux_final_exit_proven(pid, birth)):
                raise pg.CleanupUncertainError("owned process terminal state is unproved")
    terminal = getattr(custody, "_linux_unadmitted_terminal", {})
    for pid, birth in births:
        row = snapshot.get(pid)
        if row is not None and row.birth == birth:
            raise pg.CleanupUncertainError("owned command descendants remain")
        if row is None and any(info.ppid == pid for info in snapshot.values()):
            raise pg.CleanupUncertainError("unverified child of missing owned parent")
        if pid in terminal:
            if (getattr(snapshot, "exited", {}).get(pid) == birth
                    or (row is not None and row.birth != terminal[pid].get("replacement_birth"))
                    or any(info.ppid == pid for info in snapshot.values())):
                raise pg.CleanupUncertainError("unadmitted terminal candidate or its children remain")
        elif row is not None and not (
                (pid == process.pid and process.returncode is not None)
                or pg._observation_exit_proven(process, pid, birth)
                or (pid, birth) in getattr(process, "_astrid_tree_exited", {})):
            raise pg.CleanupUncertainError("owned process identity changed before final census")
    pg._validate_linux_private_live(process, snapshot)
    return {(pid, birth) for pid, (birth, _) in getattr(custody, "_handles", {}).items()}
