"""Task scopes: native containment of an ordinary command.

The command leader starts a new session, so its process group is its own.
Nothing observes the tree while the command runs.  Cleanup signals the group
only (``killpg(TERM)``, grace, ``killpg(KILL)``) and then confirms with
censuses that nothing remains, reporting ``settled`` or ``unresolved`` with the
survivors named.  A census is evidence, never signal authority: a process found
only by census (e.g. one that left the group with ``setsid``) is reported, not
signalled.

Runtime retains a Windows Job Object for the whole scope. POSIX cleanup uses
the unreaped group where available. Linux scope wait/poll report the leader's
exit without retiring that group anchor; stop reaps it after the last signal.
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


class _LinuxScopeAnchor:
    """Own the kernel wait separately from the caller's exit-status query."""

    def __init__(self, process):
        from .process_group import held_child_birth_identity

        self.pid = process.pid
        self.returncode = None
        self.fd = None
        # The child has not been published to a caller yet. Both the scope
        # and Runtime use this one guard, including nested group signalling.
        original_guard = platform.validate_child_reaper(process)
        with original_guard:
            self._waitpid_lock = threading.RLock()
            birth = held_child_birth_identity(self.pid)
            descriptor = platform.pidfd_open(self.pid)
            try:
                if not birth or held_child_birth_identity(self.pid) != birth:
                    raise OSError("task scope original child identity changed")
                os.waitid(os.P_PIDFD, descriptor, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            except BaseException:
                os.close(descriptor)
                raise
            self.fd = descriptor
            setattr(process, "_waitpid_lock", self._waitpid_lock)

    @staticmethod
    def _exit_status(result):
        return result.si_status if result.si_code == os.CLD_EXITED else -result.si_status

    def poll(self, process):
        with self._waitpid_lock:
            if process.returncode is not None:
                return process.returncode
            if self.fd is None:
                raise OSError("task scope original wait authority unavailable")
            result = os.waitid(os.P_PIDFD, self.fd, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            if result is not None:
                process.returncode = self._exit_status(result)
            return process.returncode

    def wait(self, process, timeout=None):
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        while True:
            result = self.poll(process)
            if result is not None:
                return result
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                raise subprocess.TimeoutExpired(process.args, timeout)
            time.sleep(0.01 if remaining is None else min(0.01, remaining))

    def signal(self, signum):
        with self._waitpid_lock:
            if self.returncode is not None:
                raise ProcessLookupError("task scope anchor already retired")
            if self.fd is None:
                raise OSError("task scope original wait authority unavailable")
            # An external reaper cannot make a replacement child with this
            # numeric PID into the scope's original waitable group anchor.
            os.waitid(os.P_PIDFD, self.fd, os.WEXITED | os.WNOHANG | os.WNOWAIT)
            platform.signal_tree(self, signum)

    def reap(self):
        with self._waitpid_lock:
            if self.returncode is not None:
                return True
            if self.fd is None:
                raise OSError("task scope original wait authority unavailable")
            result = os.waitid(os.P_PIDFD, self.fd, os.WEXITED | os.WNOHANG)
            if result is None:
                return False
            self.returncode = self._exit_status(result)
            os.close(self.fd)
            self.fd = None
            return True

    def __del__(self):
        # Popen keeps a live abandoned child in subprocess._active. Once
        # that child exits, releasing its scope also retires the kernel wait.
        descriptor = getattr(self, "fd", None)
        if descriptor is not None:
            try:
                os.waitid(os.P_PIDFD, descriptor, os.WEXITED | os.WNOHANG)
            except OSError:
                pass
            finally:
                os.close(descriptor)
                self.fd = None


class _LinuxScopeProcess(subprocess.Popen):
    """Popen's streams and exit status with scope-owned Linux reaping."""

    _astrid_scope_anchor: _LinuxScopeAnchor

    def _internal_poll(self, _deadstate=None):
        try:
            return self._astrid_scope_anchor.poll(self)
        except OSError:
            if _deadstate is None:
                raise
            self.returncode = _deadstate  # Popen finalization only, never cleanup evidence.
            return _deadstate

    def _wait(self, timeout=None):
        return self._astrid_scope_anchor.wait(self, timeout)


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
    from astrid.core.execution import process_group as pg
    try:
        if sys.platform == "win32" or sys.platform.startswith("linux"):
            # Select the launched process directly and retain its original
            # Linux observation clock; global enumeration can miss a new row.
            return pg.process_birth_identity(pid) or None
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
            census = pg._process_snapshot()
            if not census:
                remaining.append(entry)
                notes.append(f"orphan scope {pgid} unchecked: census unavailable")
                continue
            leader = census.get(pid)
            if leader is not None and leader.status != _DARWIN_ZOMBIE and leader.birth != start:
                continue  # the pid belongs to an unrelated process now
            members = [p for p, i in census.items() if i.pgid == pgid and i.status != _DARWIN_ZOMBIE]
            if not members:
                continue
            for sig, wait in ((platform.TERM, 2.0), (platform.KILL, 3.0)):
                clock_options = ({"leader_clocks": {(pid, start): entry["start_clock"]}}
                                 if "start_clock" in entry else {})
                signal_observed_group(pgid, sig, leader_birth=start, **clock_options)
                deadline = time.monotonic() + wait
                while time.monotonic() < deadline:
                    members = [p for p, i in pg._process_snapshot().items()
                               if i.pgid == pgid and i.status != _DARWIN_ZOMBIE]
                    if not members:
                        break
                    time.sleep(0.05)
                if not members:
                    break
            notes.append(f"killed orphan task scope {pgid} ({entry.get('task')}) left by a crashed host"
                         if not members else
                         f"orphan task scope {pgid} ({entry.get('task')}) still running after KILL: {members}")
            if members:
                remaining.append(entry)
        except Exception as exc:
            remaining.append(entry)
            notes.append(f"orphan scope entry {entry!r} unchecked: {exc}")
    _journal_edit(path, lambda entries: remaining)
    return notes


def _retain_linux_scope_wait(process):
    process._astrid_scope_anchor = _LinuxScopeAnchor(process)
    process.__class__ = _LinuxScopeProcess


def spawn(argv: Sequence[str], **popen_kwargs: Any) -> subprocess.Popen:
    """Start ``argv`` as the leader of a new session and group."""
    process = platform.spawn_tree(list(argv), **{**popen_kwargs, "start_new_session": True})
    if sys.platform.startswith("linux"):
        try:
            _retain_linux_scope_wait(process)
        except BaseException:
            platform.signal_tree(process, platform.KILL)
            process.wait(timeout=5)
            raise
    setattr(process, "_astrid_task_scope", True)
    birth = _birth(process.pid)
    setattr(process, "_astrid_scope_birth", birth)
    _owners[process.pid] = process
    if _journal is not None:
        entry = {"pid": process.pid, "pgid": process.pid, "start": birth,
                 "task": str(popen_kwargs.get("cwd") or "")}
        if sys.platform.startswith("linux"):
            from astrid.core.execution.process_group import _observed_linux_birth_clock
            entry["start_clock"] = _observed_linux_birth_clock(process.pid, birth)
        _journal_edit(_journal, lambda entries: [*entries, entry])
    return process


def _command_of(pid: int) -> str:
    try:
        out = subprocess.run(["ps", "-o", "command=", "-p", str(pid)], stdin=subprocess.DEVNULL, capture_output=True,
                             text=True, timeout=2, check=False).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return out[:200] or "unknown"


def _scope_census(pgid: int, leader: int) -> dict[int, str]:
    """``pid -> birth`` of live processes in the group or descending from it."""
    from astrid.core.execution import process_group as pg
    census = pg._process_snapshot()
    if not census:
        raise RuntimeError(pg._census_message("process census unavailable", census))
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


def _alive(pgid: int, known: dict[int, str]) -> dict[int, str]:
    """Group members and descendants now, plus earlier-seen ones still alive."""
    now = _scope_census(pgid, pgid)
    from astrid.core.execution import process_group as pg
    census = pg._process_snapshot()
    kept = {pid: birth for pid, birth in known.items()
            if (info := census.get(pid)) is not None and info.birth == birth
            and info.status != _DARWIN_ZOMBIE}
    return {**kept, **now}


def _killpg(pgid: int, sig: int) -> str:
    try:
        process = _owners.get(pgid)
        if process is None:
            return "process scope lacks its retained owner"
        anchor = getattr(process, "_astrid_scope_anchor", None)
        if isinstance(anchor, _LinuxScopeAnchor):
            anchor.signal(sig)
            return ""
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
    anchor = getattr(process, "_astrid_scope_anchor", None)
    if isinstance(anchor, _LinuxScopeAnchor):
        try:
            if not anchor.reap():
                raise OSError("task scope leader has not exited after the final signal")
        except OSError as exc:
            detail = "; ".join(part for part in (report.detail, str(exc)) if part)
            report = ScopeReport("unresolved", report.pgid, report.survivors, detail)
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
    try:
        members = _scope_census(pgid, pgid)  # evidence for naming survivors
    except Exception as exc:
        members, _ = {}, notes.append(f"pre-census failed: {exc}")
    # A group member is signalled only through the anchored group.
    notes.append(_killpg(pgid, platform.TERM))
    escalated = False
    deadline = time.monotonic() + max(grace, 0.0)
    alive: dict[int, str] = dict(members)
    problem = ""
    while True:
        # Retain the unreaped group anchor until the final descendant signal.
        # A live leader may still fork in a TERM handler.
        leader_gone = platform.tree_exited(process)
        try:
            alive, problem = _alive(pgid, members), ""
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
    # Reap the leader after the final descendant signal.
    try:
        process.wait(timeout=kill_wait)
    except subprocess.TimeoutExpired:
        try:
            platform.signal_tree(process, platform.KILL)
            process.wait(timeout=kill_wait)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            pass
        except PermissionError as exc:
            notes.append(f"final killpg({int(platform.KILL)}): {exc}{_signal_denied_cause()}")
    detail = "; ".join(n for n in (*notes, problem) if n)
    if alive or problem:
        return ScopeReport("unresolved", pgid,
                           tuple(Survivor(pid, _command_of(pid)) for pid in alive), detail)
    return ScopeReport("settled", pgid)
