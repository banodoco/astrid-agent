"""Agent policy composed from Runtime's native platform primitives.

Candidates to upstream: ownership checks accepting both an open handle and
existing metadata, and recovery of an observed, birth-anchored POSIX group.
"""
from __future__ import annotations

import os
import stat
import sys
from collections.abc import Mapping
from typing import Any

from runtime_protocol import platform, process_binding
from runtime_protocol.platform import owner_only, spawn_tree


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


def _signal_linux_observed_group(pgid: int, signum: int, leader_birth: str) -> None:
    from .process_group import _census_complete, _process_snapshot, linux_birth_scope, scoped_linux_identity

    if linux_birth_scope(leader_birth) is None:
        raise OSError("legacy or unscoped process group journal cannot authorize signalling")
    snapshot = _process_snapshot()
    if not _census_complete(snapshot):
        raise OSError("process group census incomplete")
    members = {pid: row for pid, row in snapshot.items() if row.pgid == pgid}
    if not members:
        return

    def verify_leader():
        leader = scoped_linux_identity(pgid)
        if leader is None or leader["birth_id"] != leader_birth or leader["process_group"] != pgid:
            raise OSError("process group leader is absent or changed")
        return leader

    verify_leader()
    # A journal is not a retained handle. Never widen a historical group
    # observation to a new leader; recheck its full birth around each member.
    for pid, row in sorted(members.items(), key=lambda item: item[0] == pgid):
        verify_leader()
        identity = scoped_linux_identity(pid)
        if (identity is None or identity["birth_id"] != row.birth or identity["process_group"] != pgid
                or identity["uid"] != row.uid):
            raise OSError("process group member changed")
        verify_leader()
        platform.signal_process(identity, signum)


_configure_from_environment()
