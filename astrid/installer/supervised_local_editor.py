"""One explicitly approved local editor, scoped to its graphical host's lifetime.

This is an in-process entry for the selected installation's trusted presenter.
No discovery document, URL, command option or environment value can select a
timeline. The presenter receives only public metadata and can only withdraw.
"""
from __future__ import annotations

import os
import select
import subprocess
import sys
import threading
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path
from typing import Callable

from . import foreground, local_editor
from .core import read_json

Presenter = Callable[[dict, int], AbstractContextManager[None]]


def _desktop() -> tuple[str, str] | None:
    """Require the caller's own foreground, unlocked local graphical seat."""
    try:
        result = subprocess.run(
            ["/usr/bin/loginctl", "--no-pager", "show-session", "self",
             *("--property=" + key for key in ("Id", "User", "Class", "Active", "Remote",
                                                "Type", "Seat", "LockedHint"))],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=1, check=True, env={"LANG": "C", "PATH": "/usr/bin:/bin"},
        )
        fields = {}
        for line in result.stdout.decode("ascii").splitlines():
            key, value = line.split("=", 1)
            if key in fields:
                return None
            fields[key] = value
        if (fields["Class"] != "user" or fields["Type"] not in ("x11", "wayland")
                or fields["Active"] != "yes" or fields["Remote"] != "no"
                or fields["LockedHint"] != "no" or fields["User"] != str(os.getuid())
                or not fields["Seat"] or not fields["Id"]):
            return None
        return fields["Id"], fields["Seat"]
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        return None


def _foreground(tty: int) -> bool:
    try:
        return (os.isatty(tty) and os.isatty(0)
                and os.tcgetpgrp(tty) == os.tcgetpgrp(0) == os.getpgrp())
    except OSError:
        return False


def _installation() -> Path:
    if (sys.platform != "linux" or not sys.flags.isolated or not sys.flags.utf8_mode
            or os.getuid() != os.geteuid() or os.geteuid() == 0
            or any(key in os.environ for key in ("ASTRID_INSTALL_CUSTODY", "ASTRID_APP_PAIRED_RELAY_ORIGIN",
                                                 "SSH_TTY", "SSH_CLIENT", "SSH_CONNECTION", "CI"))
            or os.environ.get("ASTRID_APP_LOOPBACK_ORIGIN") not in (None, "off")):
        raise ValueError("A local interactive installation is required.")
    version = Path(sys.prefix).parent
    root = version.parent.parent
    marker = root.parent / "install-mode.json"
    mode = read_json(marker)
    if (version.parent.name != "versions" or Path(sys.prefix).name != "py"
            or any(not Path(path).resolve().is_relative_to(version)
                   for path in (__file__, local_editor.__file__))
            or marker.is_symlink() or type(mode.get("schema_version")) is not int
            or mode != {"schema_version": 1, "mode": "local"}):
        raise ValueError("A fully local Pinokio installation is required.")
    return root


@contextmanager
def _lifetime(picker, presenter: Presenter, metadata: dict, tty: int, seat: tuple[str, str]):
    """No messages are accepted. Any data, close, failure or hangup retires."""
    done = threading.Event()
    with ExitStack() as stack:
        try:
            if picker.retired or not _foreground(tty) or _desktop() != seat:
                raise ValueError("The local desktop is unavailable.")
            # This generation always creates its own pipe. Hand the native owner
            # only the write end, and release our copy before admitting the view.
            fd, writer = os.pipe()
            stack.callback(os.close, fd)
            try:
                stack.enter_context(presenter(metadata, writer))
            finally:
                os.close(writer)
            events = select.poll()
            events.register(fd, select.POLLIN)
            events.register(tty, 0)  # Hangups and errors are reported even without a read request.
            if _desktop() != seat or events.poll(0) or not _foreground(tty) or picker.retired:
                raise ValueError("The supervised view closed during startup.")

            def monitor_window():
                while not done.is_set() and not picker.retired:
                    if events.poll(100) or not _foreground(tty):
                        return

            def monitor_seat():
                # Keep slow system service queries off the disconnect path.
                while not done.wait(2) and not picker.retired:
                    if _desktop() != seat:
                        return

            def watch(monitor):
                try:
                    monitor()
                except (OSError, ValueError):
                    return
                finally:
                    picker.retire()
                    done.set()

            for monitor in (monitor_window, monitor_seat):
                watcher = threading.Thread(target=watch, args=(monitor,), daemon=True)
                watcher.start()
                stack.callback(watcher.join)
            yield
        finally:
            # Always fence before waiting for native teardown. Never retire a successor.
            picker.retire()
            done.set()


def launch_local_window(present: Presenter) -> None:
    """Start only from the trusted, selected in-process local UI owner.

    present(metadata, writer) opens one supervised view. Before yielding, pass
    the borrowed writer to the native supervisor alone. Do not retain it in
    the launcher or pass it to the browser. The supervisor closes its copy on
    withdrawal, disconnect, page replacement or window close. The presenter
    closes its view on context exit. Ordinary launch never calls this entry.
    """
    from runtime_protocol.local_reference_host import ManagedLocalEditorPicker

    root = _installation()
    seat = _desktop()
    if not callable(present) or not seat:
        raise ValueError("An active, local graphical session and presenter are required.")
    with ExitStack() as stack:
        tty = os.open("/dev/tty", os.O_RDONLY | os.O_CLOEXEC | os.O_NOCTTY)
        stack.callback(os.close, tty)
        if not _foreground(tty):
            raise ValueError("An interactive foreground terminal is required.")

        def approve(rows):
            if not _foreground(tty) or _desktop() != seat:
                return None
            row = local_editor.approve_local_editor(rows)
            return row if row is not None and _foreground(tty) and _desktop() == seat else None

        def show(metadata):
            return _lifetime(picker, present, metadata, tty, seat)

        picker = ManagedLocalEditorPicker(approve, show)
        foreground.launch(root, ["--hosted-origin", "off"], local_editor=picker)
