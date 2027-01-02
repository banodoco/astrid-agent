"""Task scopes: native containment of an ordinary command.

The command leader starts a new session, so its process group is its own.
Nothing observes the tree while the command runs.  Cleanup signals the group
only (``killpg(TERM)``, grace, ``killpg(KILL)``) and then confirms with
censuses that nothing remains, reporting ``settled`` or ``unresolved`` with the
survivors named.  A census is evidence, never signal authority: a process found
only by census (e.g. one that left the group with ``setsid``) is reported, not
signalled.

Runtime retains a Windows Job Object for the whole scope. POSIX cleanup uses
the unreaped group where available; after a caller reaps its leader, recovery
binds individual native identities after reconciling the original birth.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from runtime_protocol import platform
from runtime_protocol.dirfd import filesystem as os

from .platform_helpers import process_control_report, signal_observed_group

_DARWIN_ZOMBIE = 5


class TaskScopeUnresolved(RuntimeError):
    """Processes remained after KILL; fails the task, never the host."""

    def __init__(self, report: "ScopeReport"):
        self.report = report
        super().__init__(report.describe())


@dataclass(frozen=True)
class Survivor:
    pid: int
    command: str


@dataclass(frozen=True)
class ScopeReport:
    status: str  # "settled" | "unresolved"
    pgid: int
    survivors: tuple[Survivor, ...] = ()
    detail: str = ""

    def describe(self) -> str:
        names = ", ".join(f"{s.pid} ({s.command})" for s in self.survivors)
        return (f"cleanup unresolved for process group {self.pgid}"
                + (f": still running after KILL: {names}" if names else "")
                + (f" [{self.detail}]" if self.detail else ""))


# Crash-orphan journal: one owner-only file in the host's support root listing
# each live scope as {pid, start, pgid, task}.  An entry is removed when the
# scope settles; the next host start kills whatever a dead host left behind.
_journal: Path | None = None
_journal_lock = threading.Lock()
_owners: weakref.WeakValueDictionary[int, subprocess.Popen] = weakref.WeakValueDictionary()


def set_orphan_journal(path: Path | str | None) -> None:
    global _journal
    _journal = Path(path) if path is not None else None


def _journal_edit(path: Path, edit) -> None:
    """Read-modify-write the journal under a lock; never raises."""
    try:
        with _journal_lock:
            fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "r+") as stream:
                platform.owner_only(stream.fileno())
                platform.lock_file(stream.fileno())
                try:
                    entries = json.loads(stream.read() or "[]")
                    entries = entries if isinstance(entries, list) else []
                except ValueError:
                    entries = []
                entries = edit(entries)
                stream.seek(0)
                stream.truncate()
                stream.write(json.dumps(entries))
                stream.flush()
    except OSError:
        pass


def _birth(pid: int) -> str | None:
    """The scoped birth of the scope's own child, which the launcher holds unreaped.

    An unreaped child's pid cannot be reused, so its live or zombie identity is
    definite without a census: a command that already exited keeps its scope
    anchor instead of losing it to a raced whole-host sample.
    """
    from astrid.core.execution import process_group as pg

    try:
        if sys.platform.startswith("linux") or sys.platform == "win32":
            return pg.held_child_birth_identity(pid) or None
        info = pg._process_snapshot().get(pid)
    except Exception:
        return None
    return info.birth if info is not None else None


def reap_orphans(path: Path | str) -> list[str]:
    """Kill groups a crashed host left running, then clear the journal.

    A group is signalled only when its recorded leader still exists with the
    recorded start time, or the leader is gone and the group still has members
    (a live group keeps its pgid from being reused).  A pid now owned by an
    unrelated process is never signalled.  Returns notes for what was killed
    or could not be.
    """
    path = Path(path)
    try:
        entries = json.loads(path.read_text())
    except (OSError, ValueError):
        return []
    notes: list[str] = []
    remaining = []
    if sys.platform == "win32":
        # The dead host closed its last Job handles. A persisted PID is never
        # authority to acquire or terminate a replacement Windows process.
        for entry in entries if isinstance(entries, list) else []:
            try:
                pid, birth = int(entry["pid"]), entry.get("start")
                deadline = time.monotonic() + 3.0
                while True:
                    identity = platform.process_identity(pid)
                    if identity is None or (birth and identity["birth_id"] != birth):
                        break
                    if not birth:
                        remaining.append(entry)
                        notes.append(f"orphan scope {pid} unchecked: birth unavailable")
                        break
                    if time.monotonic() >= deadline:
                        remaining.append(entry)
                        notes.append(f"orphan scope {pid} still live after Job owner exit")
                        break
                    time.sleep(0.05)
            except (TypeError, ValueError, KeyError, OSError) as exc:
                remaining.append(entry)
                notes.append(f"orphan scope entry {entry!r} unchecked: {exc}")
        _journal_edit(path, lambda entries: remaining)
        return notes
    from astrid.core.execution import process_group as pg
    for entry in entries if isinstance(entries, list) else []:
        try:
            pid, pgid, start = int(entry["pid"]), int(entry["pgid"]), entry.get("start")
            if sys.platform.startswith("linux"):
                outcome, adopted = pg.adopt_release17_linux_birth(pid, start)
                if outcome == "ended":
                    continue  # recorded under another boot: the group cannot exist now
                start = adopted or start  # an unadopted record still cannot authorize a signal
            census = pg._process_snapshot()
            if not census:
                remaining.append(entry)
                notes.append(f"orphan scope {pgid} unchecked: census unavailable")
                continue
            leader = census.get(pid)
            if leader is not None and leader.status != _DARWIN_ZOMBIE and leader.birth != start:
                continue  # the pid belongs to an unrelated process now
            members, resolved = _group_members(census, pgid, pid, start)
            if not members:
                if not resolved:
                    remaining.append(entry)
                    notes.append(f"orphan scope {pgid} unchecked: census incomplete, members unresolved")
                continue
            for sig, wait in ((platform.TERM, 2.0), (platform.KILL, 3.0)):
                signal_observed_group(pgid, sig, leader_birth=start)
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline:
                    census = pg._resampled(pg._process_snapshot(), lambda sample: _group_members(sample, pgid, pid, start)[1], deadline)
                    members, resolved = _group_members(census, pgid, pid, start)
                    if not members and resolved:
                        break
                    time.sleep(0.05)
                if not members and resolved:
                    break
            notes.append(f"killed orphan task scope {pgid} ({entry.get('task')}) left by a crashed host"
                         if not members and resolved else
                         f"orphan task scope {pgid} ({entry.get('task')}) still running after KILL: "
                         + (f"{members}" if members else "census incomplete, members unresolved"))
            if members or not resolved:
                remaining.append(entry)
        except Exception as exc:
            remaining.append(entry)
            notes.append(f"orphan scope entry {entry!r} unchecked: {exc}")
    _journal_edit(path, lambda entries: remaining)
    return notes


def _group_members(census, pgid: int, pid: int, start) -> tuple[list[int], bool]:
    """Live members of ``pgid`` in one census, and whether that census settles the group.

    A partial census never settles a scope: a member the census could not
    resolve keeps the entry, so the next start looks again.
    """
    from astrid.core.execution import process_group as pg

    members = [p for p, i in census.items() if i.pgid == pgid and i.status != _DARWIN_ZOMBIE]
    return members, bool(members) or pg._census_complete_for(census, anchor_birth=start, pid=pid, group=pgid)


def spawn_for_host(argv: Sequence[str], **kwargs: Any) -> subprocess.Popen:
    """Use the foreground launch gate only for a supervised Darwin task."""
    if sys.platform == "darwin":
        from astrid.sdk.host_bootstrap import spawn_foreground_scope
        return spawn_foreground_scope(spawn, argv, **kwargs)
    return spawn(argv, **kwargs)


def spawn(argv: Sequence[str], **popen_kwargs: Any) -> subprocess.Popen:
    """Start ``argv`` as the leader of a new session and group."""
    from astrid.core.execution.process_group import _record_launch_ancestors

    # Before the tree exists no orphan of it can exist: record who can adopt one.
    launch_ancestors = _record_launch_ancestors()
    process = platform.spawn_tree(list(argv), **{**popen_kwargs, "start_new_session": True})
    setattr(process, "_astrid_launch_ancestors", launch_ancestors)
    setattr(process, "_astrid_task_scope", True)
    birth = _birth(process.pid)
    setattr(process, "_astrid_scope_birth", birth)
    _owners[process.pid] = process
    if _journal is not None:
        entry = {"pid": process.pid, "pgid": process.pid, "start": birth,
                 "task": str(popen_kwargs.get("cwd") or "")}
        _journal_edit(_journal, lambda entries: [*entries, entry])
    return process


@dataclass
class _ForegroundWait:
    pid: int
    guard: Any
    code: int | None = None
    settled: bool = False


def retain_foreground_wait(process: subprocess.Popen) -> None:
    """Reserve this gated child's original reaper before releasing exec."""
    owner = _ForegroundWait(process.pid, platform.validate_child_reaper(process))
    setattr(process, "_astrid_foreground_wait", owner)


def poll(process: subprocess.Popen) -> int | None:
    """Popen can translate ECHILD into success. Custody needs a consuming wait."""
    owner = getattr(process, "_astrid_foreground_wait", None)
    if not isinstance(owner, _ForegroundWait):
        return process.poll()
    with owner.guard:
        if (platform.validate_child_reaper(process) is not owner.guard or process.pid != owner.pid
                or getattr(process, "_runtime_retained_wait_ownership_lost", False)
                or process.returncode != owner.code):
            raise RuntimeError("foreground task wait ownership lost")
        if owner.code is not None:
            return owner.code
        pid, status = os.waitpid(owner.pid, os.WNOHANG)
        if not pid:
            return None
        if pid != owner.pid or not (os.WIFEXITED(status) or os.WIFSIGNALED(status)):
            raise RuntimeError("foreground task wait did not consume the original child")
        owner.code = process.returncode = os.waitstatus_to_exitcode(status)
        return owner.code


def exited(process: subprocess.Popen) -> bool:
    """Whether the leader has exited, without reaping the scope's anchor.

    A Linux scope proves a surviving member belongs to the journalled leader
    only through the leader's own unreaped zombie (see
    ``platform_helpers._linux_leaderless_walk_refusal``). Reaping the leader
    while the command still owns a live group destroys the only witness that
    the group's id is still the leader's, so ``poll`` must not run before
    ``stop`` has signalled the group and reaped it.
    """
    if sys.platform.startswith("linux"):
        return bool(platform.tree_exited(process))
    return poll(process) is not None


def wait(process: subprocess.Popen, timeout: float) -> int:
    if not isinstance(getattr(process, "_astrid_foreground_wait", None), _ForegroundWait):
        return process.wait(timeout=timeout)
    deadline = time.monotonic() + timeout
    while (code := poll(process)) is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(process.args, timeout)
        time.sleep(min(remaining, 0.02))
    return code


def reap_exit_result(process: subprocess.Popen, timeout: float = 5.0) -> int | None:
    """Consume the leader's exit result within ``timeout``, or ``None``.

    A command loop observes a leader's exit through ``exited``, which keeps the
    scope anchor unreaped so a live group can still be proved against the
    leader's own zombie. A render scope is launched with retained birth-fenced
    custody, whose cleanup fences its descendants from the retained birth
    rather than through that zombie, so its loop holds an unread result for a
    command that has already exited normally. This bounded wait is the only way
    left to learn that result; ``None`` means it was still unavailable, and the
    caller refuses such a command rather than inventing a status.
    """
    if process.returncode is not None:
        return process.returncode
    try:
        return wait(process, timeout)
    except subprocess.TimeoutExpired:
        return None


def _command_of(pid: int) -> str:
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=2, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out[:200] or "unknown"

def _scope_sample(pgid: int, leader: int, anchor_birth: str | None, seen: dict[int, str]):
    """One census that answers the whole scope, adding every member it proves to ``seen``.

    A census is evidence only when it answers the whole scope: an unresolved
    row could be a member, so a sample that leaves any raises instead of
    narrowing the scope. A raced sample is re-read a bounded number of times,
    as the owned-tree observation does. ``seen`` keeps what every sample did
    prove, so a caller that retries never loses a positively seen member.
    """
    from astrid.core.execution import process_group as pg

    def answered(sample):
        seen.update(_scope_members(sample, pgid, leader))
        return pg._census_complete_for_dated_target(sample, anchor_birth=anchor_birth, group=pgid,
                                                    descendants_of=pgid, target_birth=anchor_birth)

    census = pg._resampled(pg._process_snapshot(), answered, None)
    if not census:
        raise RuntimeError(pg._census_message("process census unavailable", census))
    if not answered(census):
        raise RuntimeError(pg._census_message("process census incomplete", census))
    return census


def _scope_members(census, pgid: int, leader: int) -> dict[int, str]:
    """``pid -> birth`` of the live processes one census shows in the group or descending from it."""
    live = {pid: info for pid, info in census.items()
            if pid != leader and info.status != _DARWIN_ZOMBIE}
    found = {pid for pid, info in live.items() if info.pgid == pgid}
    grew = True
    while grew:
        grew = False
        for pid, info in live.items():
            if pid not in found and info.ppid in (found | {leader}):
                found.add(pid)
                grew = True
    return {pid: live[pid].birth for pid in found}


def _scope_census(pgid: int, leader: int, anchor_birth: str | None = None) -> dict[int, str]:
    """``pid -> birth`` of live processes in the group or descending from it.

    Raises on a sample that cannot answer the whole scope (see ``_scope_sample``).
    """
    return _scope_members(_scope_sample(pgid, leader, anchor_birth, {}), pgid, leader)


def _alive(pgid: int, known: dict[int, str], anchor_birth: str | None = None) -> dict[int, str]:
    """Group members and descendants now, plus earlier-seen ones still alive.

    ``known`` is extended in place with every member the samples did prove, so a caller
    that keeps it across retries never loses a positively seen member. An earlier-seen
    member is dropped only when the sample positively settles it: the same incarnation
    is live, a zombie holds its pid, or no row of any kind names the pid. Anything
    unresolved keeps the scope unresolved.
    """
    from astrid.core.execution import process_group as pg

    census = _scope_sample(pgid, pgid, anchor_birth, known)
    if not all(_member_settled(census, pid, birth) for pid, birth in known.items()):
        raise RuntimeError(pg._census_message("process census incomplete", census))
    return {pid: birth for pid, birth in known.items()
            if (info := census.get(pid)) is not None and info.birth == birth
            and info.status != _DARWIN_ZOMBIE}


def _member_settled(census, pid: int, birth: str) -> bool:
    """Whether one census settles an earlier-seen member without discarding it unseen."""
    if pid in census or pid in getattr(census, "exited", {}):
        return True  # Live (kept only while it is still the same incarnation), or a zombie holds its pid.
    return not any(pid in getattr(census, name, {}) for name in ("unknown", "outside_scope", "identity_unavailable"))


def _killpg(pgid: int, sig: int) -> str:
    try:
        process = _owners.get(pgid)
        if process is None:
            return "process scope lacks its retained owner"
        try:
            platform.signal_tree(process, sig)
        except ProcessLookupError:
            # Some command callers already reaped the leader. Reconcile the
            # recorded birth before Runtime binds each remaining member.
            signal_observed_group(pgid, sig, leader_birth=getattr(process, "_astrid_scope_birth"))
    except ProcessLookupError:
        return ""
    except PermissionError as exc:  # a zombie-only group can answer EPERM on macOS
        return f"killpg({int(sig)}): {exc}{_signal_denied_cause()}"
    except (OSError, ValueError) as exc:
        return f"scope signal({int(sig)}): {exc}"
    return ""


def _signal_denied_cause() -> str:
    """Name the real cause when this platform cannot signal process groups at all."""
    if not sys.platform.startswith("linux"):
        return ""
    try:
        probe = process_control_report()
    except Exception:  # noqa: BLE001 - the report must still be written
        return ""
    return f" ({probe['reason']})" if not probe.get("ok") and probe.get("reason") else ""


def stop(process: subprocess.Popen, grace: float = 2.0, kill_wait: float = 3.0) -> ScopeReport:
    """TERM the group, wait ``grace``, KILL it, reap the leader, confirm absence."""
    report = _stop(process, grace, kill_wait)
    owner = getattr(process, "_astrid_foreground_wait", None)
    if isinstance(owner, _ForegroundWait):
        owner.settled = report.status == "settled" and owner.code is not None
        if report.status == "settled" and not owner.settled:
            return ScopeReport("unresolved", process.pid, detail="missing foreground task wait")
    if _journal is not None and report.status == "settled":
        _journal_edit(_journal, lambda entries: [e for e in entries if e.get("pgid") != report.pgid])
    return report


def _stop(process: subprocess.Popen, grace: float, kill_wait: float) -> ScopeReport:
    pgid = process.pid
    if sys.platform == "win32":
        try:
            if getattr(process, "_runtime_job", None) is None:
                raise RuntimeError("task scope lacks retained Job custody")
            platform.stop_tree(process, grace=max(grace, 0.0))
            return ScopeReport("settled", pgid)
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            return ScopeReport("unresolved", pgid, detail=str(exc))
    notes: list[str] = []
    anchor_birth = getattr(process, "_astrid_scope_birth", None)
    # Every member a sample proved, kept on the owner across retries and later stops until a
    # sample positively settles it: a later stop must not clear a member that no longer has a
    # row in the group or under the leader.
    members: dict[int, str] = getattr(process, "_astrid_scope_members", {})
    try:
        _scope_sample(pgid, pgid, anchor_birth, members)  # evidence for naming survivors
    except Exception as exc:
        notes.append(f"pre-census failed: {exc}")
    # A group member is signalled only through the anchored group.
    notes.append(_killpg(pgid, platform.TERM))
    escalated = False
    deadline = time.monotonic() + max(grace, 0.0)
    alive: dict[int, str] = dict(members)
    problem = ""
    while True:
        # Observed without reaping: the leader's unreaped zombie holds the group's pid until
        # the scope settles (a live leader may still fork in a TERM handler).
        leader_gone = platform.tree_exited(process)
        try:
            alive, problem = _alive(pgid, alive, anchor_birth), ""
        except Exception as exc:
            problem = f"census failed: {exc}"
        if (leader_gone and not alive and not problem) or time.monotonic() >= deadline:
            if (alive or problem or not leader_gone) and not escalated:
                notes.append(_killpg(pgid, platform.KILL))
                escalated = True
                deadline = time.monotonic() + kill_wait
            else:
                break
        time.sleep(0.02)
    setattr(process, "_astrid_scope_members", alive)  # what a later stop must still account for
    # Reap the leader last (a caller may already have reaped it).
    try:
        wait(process, timeout=kill_wait)
    except subprocess.TimeoutExpired:
        try:
            platform.signal_tree(process, platform.KILL)
            wait(process, timeout=kill_wait)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
        except PermissionError as exc:
            notes.append(f"final killpg({int(platform.KILL)}): {exc}{_signal_denied_cause()}")
    detail = "; ".join(n for n in (*notes, problem) if n)
    survivors = [Survivor(pid, _command_of(pid)) for pid in alive]
    if not platform.tree_exited(process):
        survivors.append(Survivor(pgid, _command_of(pgid)))  # the leader itself survived KILL and the waits
    if survivors or problem:
        return ScopeReport("unresolved", pgid, tuple(survivors), detail)
    return ScopeReport("settled", pgid)
