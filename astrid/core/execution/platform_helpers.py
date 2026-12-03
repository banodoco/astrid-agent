"""Agent policy composed from Runtime's native platform primitives.

Candidates to upstream: ownership checks accepting both an open handle and
existing metadata, and recovery of an observed, birth-anchored POSIX group.
"""
from __future__ import annotations

import ctypes
import errno
import os
import stat
import sys
from collections.abc import Mapping
from typing import Any

from runtime_protocol import platform, process_binding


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


def signal_observed_group(pgid: int, signum: int, *, leader_birth: str | None,
                          leader_clocks=None, checked_signal=False, leader_exit_deadline=None,
                          bound_root=None) -> None:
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
        _signal_linux_observed_group(pgid, signum, leader_birth, clocks=leader_clocks, checked_signal=checked_signal,
                                     leader_exit_deadline=leader_exit_deadline, bound_root=bound_root)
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
                                  late_absence=False, diagnostic=None, checked_root=None, before_proof=None, bound_root=None) -> bool:
    """Qualify all unresolved and observer-excluded rows for this launch."""
    from .process_group import _census_complete

    if _census_complete(snapshot):
        return True
    if (not sys.platform.startswith("linux") or not snapshot
            or getattr(snapshot, "status", None) not in {"partial", "complete"}):
        if diagnostic is not None:
            diagnostic["reason"] = "invalid-census"
        return False
    unresolved = (set(getattr(snapshot, "unknown", {}))
                  | set(getattr(snapshot, "unverified_parents", ()))
                  | set(getattr(snapshot, "outside_scope", {}))
                  | set(getattr(snapshot, "identity_unavailable", {})))
    if not unresolved:
        if diagnostic is not None:
            diagnostic["reason"] = "unexplained-partial"
        return False  # An unexplained partial result cannot be excluded.
    # Qualify the original clocks and non-churn obligations first. A late
    # row can disappear during those checks; its independent native absence
    # is tested at the coverage decision, never during observer classification.
    return _scoped_linux_rows_excludable(snapshot, births, clocks, unresolved,
                                         groups=groups, sessions=sessions, late_absence=late_absence,
                                         checked_root=checked_root, before_proof=before_proof, bound_root=bound_root,
                                         **({"diagnostic": diagnostic} if diagnostic is not None else {}))


def _late_appeared_linux_row_absent(snapshot, pid, owned, *, groups=(), sessions=(), diagnostic=None) -> bool:
    """Recheck only a post-epoch row with no captured identity or child edge.

    This qualifies an enumeration-churn obligation for one scoped decision;
    it never mutates the census, invents a birth/exit witness or admits a PID.
    The optional record describes only the original decision's probes.
    """
    from .process_group import _clock_for_birth, scoped_linux_identity

    if diagnostic is not None:
        diagnostic.update(native="uncalled", kernel_absence="uncalled",
                          closing_identity="uncalled", closing_observer="uncalled",
                          closing_clock="uncalled")

    def refuse(reason):
        if diagnostic is not None:
            diagnostic["reason"] = reason
        return False

    if (not sys.platform.startswith("linux") or type(pid) is not int or pid <= 0
            or getattr(snapshot, "status", None) != "partial"
            or getattr(snapshot, "unknown", {}).get(pid) != "process appeared during census"):
        return refuse("late-ineligible")
    if pid in owned or pid in groups or pid in sessions or pid == os.getpid():
        return refuse("owned-private-or-observer-pid")
    if (pid in snapshot or pid in getattr(snapshot, "topology", {})
            or pid in getattr(snapshot, "exited", {})
            or pid in getattr(snapshot, "unverified_parents", ())
            or pid in getattr(snapshot, "outside_scope", {})
            or pid in getattr(snapshot, "identity_unavailable", {})):
        return refuse("not-enumeration-only")
    if (any(row.ppid == pid for row in snapshot.values())
            or any(not isinstance(row, Mapping) or row.get("parent_pid") == pid
                   for row in getattr(snapshot, "topology", {}).values())):
        return refuse("child-relation")
    clock = _eligible_linux_clock(getattr(snapshot, "topology_clock", None))
    observer = getattr(snapshot, "observer", None)
    if clock is None or _read_linux_clock() != clock:
        return refuse("missing-or-different-current-clock")
    if (getattr(snapshot, "topology_scope", None) != {
                "boot_id": clock["boot_id"], "pidns_inode": clock["pidns_inode"]}
            or not isinstance(observer, Mapping) or observer.get("pid") != os.getpid()
            or _clock_for_birth(observer.get("birth"), observer.get("clock")) != clock):
        return refuse("invalid-scope-or-observer")
    observed = snapshot.get(os.getpid())
    if (observed is None or observed.birth != observer["birth"]
            or observed.pgid != observer.get("pgid") or observed.session != observer.get("session")):
        return refuse("observer-sample-mismatch")
    try:
        native = scoped_linux_identity(os.getpid())
        if (native is None or native.get("birth_id") != observed.birth
                or native.get("process_group") != observed.pgid
                or native.get("session_id") != observed.session):
            return refuse("observer-native-mismatch")
        visible = scoped_linux_identity(pid) is not None
        if diagnostic is not None:
            diagnostic["native"] = "visible" if visible else "absent"
        if visible:
            return refuse("native-visible")
        # Independently require ESRCH from both Runtime kernel queries;
        # identity unavailability or an unreaped zombie alone proves nothing.
        absent = _linux_kernel_pid_absent(pid, clock)
        if diagnostic is not None:
            diagnostic["kernel_absence"] = "proved" if absent else "unproved"
        if not absent:
            return refuse("kernel-absence-unproved")
        absent = scoped_linux_identity(pid) is None
        if diagnostic is not None:
            diagnostic["closing_identity"] = "absent" if absent else "visible"
        if not absent:
            return refuse("closing-identity-changed")
        same_observer = scoped_linux_identity(os.getpid()) == native
        if diagnostic is not None:
            diagnostic["closing_observer"] = "same" if same_observer else "changed"
        if not same_observer:
            return refuse("closing-observer-changed")
        same_clock = _read_linux_clock() == clock
        if diagnostic is not None:
            diagnostic["closing_clock"] = "same" if same_clock else "changed"
        if not same_clock:
            return refuse("closing-clock-changed")
        return True
    except (OSError, ValueError, KeyError, TypeError) as exc:
        if diagnostic is not None:
            diagnostic["probe_error_type"] = type(exc).__name__
        return refuse("native-probe-error")


def _scoped_linux_rows_excludable(snapshot, births, clocks, unresolved, *, groups=(), sessions=(),
                                  late_absence=False, diagnostic=None, checked_root=None, before_proof=None, bound_root=None) -> bool:
    """Check specified unresolved rows; this alone never certifies a census."""
    from .process_group import _clock_for_birth, linux_birth_scope

    def refuse(reason):
        if diagnostic is not None:
            diagnostic["reason"] = reason
        return False

    if (not sys.platform.startswith("linux") or not snapshot
            or getattr(snapshot, "status", None) not in {"partial", "complete"}):
        return refuse("invalid-census")
    clock = _eligible_linux_clock(getattr(snapshot, "topology_clock", None))
    if clock is None or not births or getattr(snapshot, "topology_scope", None) != {
        "boot_id": clock["boot_id"], "pidns_inode": clock["pidns_inode"],
    }:
        return refuse("missing-clock-births-or-scope")

    def original_clock_matches(pid, birth):
        original = clocks.get((pid, birth))
        equal = _clock_for_birth(birth, original) == clock
        if diagnostic is not None:
            checks = diagnostic.setdefault("birth_clock_checks", [])
            if len(checks) < 16:
                checks.append({"pid": pid, "original_present": original is not None, "equal": equal})
            if not equal:
                diagnostic["refused_birth"] = {"pid": pid, "birth": str(birth)[:160],
                                               "original_present": original is not None}
        return equal

    if diagnostic is not None:
        diagnostic["birth_count"] = len(births)
    if any(not original_clock_matches(pid, birth) for pid, birth in births):
        return refuse("original-clock-missing-or-different")
    oldest = min(int(linux_birth_scope(birth)[0]) for _, birth in births)
    owned = {pid for pid, _ in births}
    topology = getattr(snapshot, "topology", {})
    rows = (set(unresolved) | set(getattr(snapshot, "outside_scope", {}))
            | set(getattr(snapshot, "identity_unavailable", {})))
    if diagnostic is not None:
        diagnostic["earliest_birth_tick"] = oldest
        diagnostic["unresolved_count"] = len(rows)
    if late_absence:
        late = {pid for pid in rows
                if getattr(snapshot, "unknown", {}).get(pid) == "process appeared during census"}
        ordered = [*(rows - late), *late]
    else:
        ordered = list(rows)
    def row_refuse(reason):
        if diagnostic is not None:
            # Read only retained sample metadata, never repeat a native probe.
            categories = [name for name in ("unknown", "outside_scope", "identity_unavailable")
                          if pid in getattr(snapshot, name, {})]
            original_reason = next((getattr(snapshot, name, {}).get(pid) for name in categories), None)
            known_reasons = {
                "process appeared during census", "process disappeared during census",
                "enumerated process disappeared", "Linux PID namespace observation unavailable",
                "Linux process incarnation or topology changed across census",
                "unverified parent edge", "dying process is not a zombie witness",
            }
            data = {"pid": pid, "categories": categories,
                    "original_reason": original_reason if isinstance(original_reason, str)
                    and original_reason in known_reasons else "other-or-unavailable",
                    "owned": pid in owned, "private_group": pid in groups,
                    "private_session": pid in sessions,
                    "unverified_parent": pid in getattr(snapshot, "unverified_parents", ())}
            if isinstance(row, Mapping):
                data["topology"] = {
                    key: row.get(key) if type(row.get(key)) is int else
                    row.get(key) if key == "kind" and row.get(key) in ("live", "exited") else
                    row.get(key)[:24] if key == "start_ticks" and isinstance(row.get(key), str)
                    and row.get(key).isascii() and row.get(key).isdigit() else None
                    for key in ("parent_pid", "process_group", "session_id", "start_ticks", "kind")
                }
                data.update(parent_owned=type(row.get("parent_pid")) is int and row["parent_pid"] in owned,
                            group_private=type(row.get("process_group")) is int and row["process_group"] in groups,
                            session_private=type(row.get("session_id")) is int and row["session_id"] in sessions)
            diagnostic["row"] = data
            diagnostic["late"] = late_record if attempted_late else "uncalled"
            diagnostic["appeared_exclusion"] = "refused"
            diagnostic["appeared"] = appeared_record if appeared_record is not None else "uncalled"
            diagnostic["row_order"] = "late" if attempted_late else "ordinary-before-late"
        return refuse(reason)

    denied_kthread_pids = []
    for pid in ordered:
        attempted_late = late_absence and pid in late
        late_record = {} if diagnostic is not None and attempted_late else None
        if (attempted_late
                and _late_appeared_linux_row_absent(snapshot, pid, owned, groups=groups, sessions=sessions,
                                                  **({"diagnostic": late_record} if late_record is not None else {}))):
            continue
        appeared_record = {} if diagnostic is not None and (
            getattr(snapshot, "unknown", {}).get(pid) == "process appeared during census") else None
        if _linux_appeared_row_excludable(
                snapshot, pid, owned, groups=groups, sessions=sessions,
                **({"diagnostic": appeared_record} if appeared_record is not None else {})):
            continue
        row = topology.get(pid)


        if not isinstance(row, Mapping) or pid in owned:
            return row_refuse("owned-row" if pid in owned else "missing-topology")
        if (type(pid) is not int or pid <= 0 or type(row.get("pid")) is not int or row["pid"] != pid
                or any(type(row.get(key)) is not int or row[key] < 0
                       for key in ("parent_pid", "process_group", "session_id"))
                or row.get("kind") not in {"live", "exited"}):
            return row_refuse("invalid-topology")
        tick = row.get("start_ticks")
        if (not isinstance(tick, str) or not tick.isascii() or not tick.isdigit()
                or row["parent_pid"] in owned
                or row["process_group"] in groups or row["session_id"] in sessions):
            return row_refuse("age-or-owned-private-relation")
        if int(tick) >= oldest:
            if (not checked_root or births != {checked_root} or int(tick) == oldest
                    or pid in snapshot or pid in getattr(snapshot, "exited", {})
                    or pid in getattr(snapshot, "unverified_parents", ())
                    or {mapping[pid] for mapping in (snapshot.unknown, snapshot.identity_unavailable,
                                                      snapshot.outside_scope) if pid in mapping}
                       != {"Linux PID namespace observation unavailable"}):
                return row_refuse("age-or-owned-private-relation")
            denied_kthread_pids.append(pid)
        live = snapshot.get(pid)
        if live is not None:
            scope = linux_birth_scope(live.birth)
            if (scope is None or scope[0] != tick or row["kind"] != "live"
                    or (live.ppid, live.pgid, live.session) !=
                    (row["parent_pid"], row["process_group"], row["session_id"])):
                return row_refuse("live-topology-mismatch")
        witness = getattr(snapshot, "exited", {}).get(pid)
        if witness is not None:
            scope = linux_birth_scope(witness)
            if scope is None or scope[0] != tick or row["kind"] != "exited":
                return row_refuse("exit-topology-mismatch")
    # R16 trusts the observer's procfs for lineage. The inbound leader check
    # precedes this batch, and signalling rechecks the leader for each target.
    if denied_kthread_pids:
        try:
            native = snapshot.native_snapshot
            if any(native.topology.get(pid) != topology.get(pid) or native.unknown.get(pid) !=
                   "Linux PID namespace observation unavailable" for pid in denied_kthread_pids):
                return refuse("native-denied-row-mismatch")
            if before_proof is not None and not before_proof():
                return refuse("native-root-recheck")
            proved = process_binding.prove_namespace_denied_kthreads(
                native, denied_pids=tuple(denied_kthread_pids),
                custody_root_pid=checked_root[0], custody_root_birth_id=checked_root[1],
                custody_process_group=checked_root[0], custody_session_id=checked_root[0],
                custody_observation_clock=clock, **({"bound_root": bound_root} if bound_root is not None else {}))
        except Exception:
            proved = False
        if bound_root is not None:
            try:
                import json
                root_pid = checked_root[0]
                flags = {
                    "diagnostic": "astrid.checked_term_denied_batch",
                    "root_live": root_pid in snapshot,
                    "root_exited": root_pid in snapshot.exited,
                    "root_unknown": root_pid in snapshot.unknown,
                    "denied_count": len(denied_kthread_pids),
                    "proved": proved is True,
                }
                print(json.dumps(flags, sort_keys=True), file=sys.stderr, flush=True)
            except Exception:
                pass
        if proved is not True:
            return refuse("native-denied-batch-refused")
    return True


def _linux_parent_subreaper(pid: int) -> bool | None:
    """Read a kernel fact only where Linux exposes it: the calling process.

    PR_GET_CHILD_SUBREAPER has no target-PID argument. A remote parent is
    unknown, never assumed non-adopting from its name or current children.
    """
    if pid != os.getpid():
        return None
    try:
        prctl = ctypes.CDLL(None, use_errno=True).prctl
        prctl.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
        prctl.restype = ctypes.c_int
        value = ctypes.c_int()
        if prctl(37, ctypes.byref(value), 0, 0, 0) == 0 and value.value in (0, 1):
            return bool(value.value)
    except (OSError, AttributeError):
        pass
    return None


def _linux_appeared_row_excludable(snapshot, pid, owned, *, groups=(), sessions=(), diagnostic=None) -> bool:
    """Qualify a post-epoch row without granting it ancestry or signal authority."""
    from .process_group import _clock_for_birth, scoped_linux_identity

    if diagnostic is not None:
        diagnostic.update(native="uncalled", parent_native="uncalled", subreaper="uncalled",
                          closing_identity="uncalled", closing_parent="uncalled",
                          closing_subreaper="uncalled", closing_clock="uncalled")

    def refuse(reason):
        if diagnostic is not None:
            diagnostic["reason"] = reason
        return False

    if (getattr(snapshot, "unknown", {}).get(pid) != "process appeared during census"
            or pid in owned or pid in snapshot or pid in getattr(snapshot, "topology", {})
            or pid in getattr(snapshot, "unverified_parents", ())):
        return refuse("ineligible-row")
    clock = _eligible_linux_clock(getattr(snapshot, "topology_clock", None))
    observer = getattr(snapshot, "observer", None)
    if clock is None or _read_linux_clock() != clock:
        return refuse("clock-mismatch")
    if (not isinstance(observer, Mapping) or observer.get("clock") != clock
            or any(type(observer.get(key)) is not int for key in ("pgid", "session"))):
        return refuse("invalid-observer")
    try:
        row = scoped_linux_identity(pid)
        if diagnostic is not None:
            diagnostic["native"] = "absent" if row is None else "visible"
        if row is None:
            return refuse("native-absent")
        if (_clock_for_birth(row["birth_id"], clock) != clock
                or any(type(row.get(key)) is not int or row[key] < 0
                               for key in ("parent_pid", "process_group", "session_id"))):
            return refuse("native-malformed")
        parent = row["parent_pid"]
        retained = [snapshot[member] for member in owned if member in snapshot]
        retained_groups = set(groups) | {member.pgid for member in retained}
        retained_sessions = set(sessions) | {member.session for member in retained}
        if diagnostic is not None:
            diagnostic["native_topology"] = {
                "parent": parent, "group": row["process_group"], "session": row["session_id"],
                "parent_owned": parent in owned,
                "group_private": row["process_group"] in retained_groups,
                "session_private": row["session_id"] in retained_sessions,
            }
        if (parent <= 1 or parent in owned or parent == pid
                or row["process_group"] in {*retained_groups, observer["pgid"]}
                or row["session_id"] in {*retained_sessions, observer["session"]}):
            return refuse("owned-private-parent")
        original_parent = snapshot.get(parent)
        before = scoped_linux_identity(parent)
        if diagnostic is not None:
            diagnostic["parent_native"] = "absent" if before is None else "visible"
        if original_parent is None or before is None:
            return refuse("parent-unavailable")
        if before["birth_id"] != original_parent.birth:
            return refuse("parent-mismatch")
        subreaper = _linux_parent_subreaper(parent)
        if diagnostic is not None:
            diagnostic["subreaper"] = "no" if subreaper is False else "yes" if subreaper is True else "unproved"
        if subreaper is not False:
            return refuse("subreaper-unproved")
        # Reparenting, reuse and a changing subreaper flag cannot make an
        # orphan look like a new independent process in this observation.
        same = scoped_linux_identity(pid) == row
        if diagnostic is not None:
            diagnostic["closing_identity"] = "same" if same else "changed"
        if not same:
            return refuse("closing-child-changed")
        same = scoped_linux_identity(parent) == before
        if diagnostic is not None:
            diagnostic["closing_parent"] = "same" if same else "changed"
        if not same:
            return refuse("closing-parent-changed")
        subreaper = _linux_parent_subreaper(parent)
        if diagnostic is not None:
            diagnostic["closing_subreaper"] = "no" if subreaper is False else "yes" if subreaper is True else "unproved"
        if subreaper is not False:
            return refuse("closing-subreaper")
    except OSError as exc:
        if diagnostic is not None:
            diagnostic["error_type"] = type(exc).__name__ if type(exc).__name__ in {
                "OSError", "PermissionError", "ProcessLookupError", "FileNotFoundError",
            } else "OSError"
        return refuse("native-probe-error")
    same = _read_linux_clock() == clock
    if diagnostic is not None:
        diagnostic["closing_clock"] = "same" if same else "changed"
    if not same:
        return refuse("closing-clock-changed")
    return True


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


def _reap_linux_adopted_zombie(pid, birth):
    """Wait only on an exact child incarnation, without installing custody."""
    from .process_group import _zombie_birth_identity

    if _zombie_birth_identity(pid) != birth:
        return False
    descriptor = platform.pidfd_open(pid)
    try:
        os.set_inheritable(descriptor, False)
        if _zombie_birth_identity(pid) != birth:
            return False
        result = os.waitid(os.P_PIDFD, descriptor, os.WEXITED | os.WNOHANG)
        return result is not None and result.si_pid == pid
    finally:
        os.close(descriptor)


def _validate_linux_zombies(process, snapshot, custody, *, observed_members=(), exited=None):
    """Z rows are never live/admitted members, but their ancestry can block."""
    from .process_group import CleanupUncertainError, _linux_stat_absence_clock, linux_birth_scope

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
        if (row is None and _linux_stat_absence_clock(
                pid, birth, previous_clock=getattr(snapshot, "topology_clock", None)) is not None):
            continue  # A reaped row has no remaining incarnation to admit.
        if row is None or not coordinates_match or relevant or pid in owned:
            private = row is not None and (row["process_group"] in groups or row["session_id"] in sessions)
            if (row is not None and coordinates_match
                    and custody._record_linux_owned_zombie(snapshot, pid, birth, row, private=private)):
                continue
            raise CleanupUncertainError(
                "unverified zombie child or private group member"
                f"; pid={pid}; birth={birth}; topology={row!r}")


def _signal_linux_observed_group(pgid: int, signum: int, leader_birth: str, *, clocks=None,
                                 checked_signal=False, leader_exit_deadline=None, bound_root=None) -> None:
    from .process_group import (
        _census_message,
        _process_snapshot,
        _registered_group_census_complete,
        linux_birth_scope,
        scoped_linux_identity,
    )

    if linux_birth_scope(leader_birth) is None:
        raise OSError("legacy or unscoped process group journal cannot authorize signalling")
    snapshot = _process_snapshot(checked_members=True) if checked_signal else _process_snapshot()
    if not _registered_group_census_complete(snapshot, pgid, leader_birth, clocks=clocks,
                                             caller="signal", checked_members=checked_signal):
        raise OSError(_census_message("process group census incomplete", snapshot))
    members = {pid: row for pid, row in snapshot.items() if row.pgid == pgid}
    if not members:
        return

    def verify_leader():
        leader = scoped_linux_identity(pgid)
        if leader is None or leader["birth_id"] != leader_birth or leader["process_group"] != pgid:
            raise OSError("process group leader is absent or changed")
        return leader

    verify_leader()
    # The transaction pidfd was opened before the fresh native check. A clean
    # post-census poll closes the authorization window before any target signal.
    if bound_root is not None:
        if bound_root.pid != pgid or bound_root.exited():
            raise OSError("transaction-bound host root exited before signal")
        bound_root.verify(process_group=pgid, session_id=pgid)
    # A journal is not a retained handle. Never widen a historical group
    # observation to a new leader; recheck its full birth around each member.
    for pid, row in sorted(members.items(), key=lambda item: item[0] == pgid):
        verify_leader()
        identity = scoped_linux_identity(pid)
        if (identity is None or identity["birth_id"] != row.birth or identity["process_group"] != pgid
                or identity["uid"] != row.uid):
            raise OSError("process group member changed")
        verify_leader()
        if bound_root is not None and pid == pgid:
            bound_root.signal(signum, linux_exit_deadline=(
                leader_exit_deadline if signum == platform.TERM
                and members.keys() == {pgid} else None))
            continue
        if leader_exit_deadline is not None and signum == platform.TERM and members.keys() == {pgid}:
            platform.signal_process(identity, signum, linux_exit_deadline=leader_exit_deadline)
        else:
            platform.signal_process(identity, signum)


_configure_from_environment()
