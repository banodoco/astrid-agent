"""Stable user terminal launchers for the selected installed version."""

from __future__ import annotations

import importlib
import ntpath
import os
import shlex
import sys
from pathlib import Path
from typing import Any

from ..core.util import process as _process

SHIM_MARKER = "Astrid managed command shim"
PATH_HINT = 'Add ~/.local/bin to your PATH to run astrid from anywhere: export PATH="$HOME/.local/bin:$PATH"'


def owned_shim(path: Path) -> bool:
    try:
        return not path.is_symlink() and any(line in {f"# {SHIM_MARKER}", f"rem {SHIM_MARKER}"}
                                             for line in path.read_text(encoding="utf-8").splitlines())
    except (OSError, UnicodeError):
        return False


def _windows_path_key(value: str) -> str:
    return ntpath.normcase(ntpath.normpath(ntpath.expandvars(value.strip().strip('"'))))


def _in_installer_prefix(candidate: Path) -> bool:
    try:
        return candidate.resolve().is_relative_to(Path(sys.prefix).resolve())
    except (OSError, RuntimeError):
        return False


def _registry_path(machine: bool = False) -> str:
    winreg: Any = importlib.import_module("winreg")  # Windows only; mypy pins platform=darwin.

    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE if machine else winreg.HKEY_CURRENT_USER,
                            r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment" if machine else "Environment") as key:
            return str(winreg.QueryValueEx(key, "Path")[0])
    except FileNotFoundError:
        return ""


def _update_user_path(service, *, add: bool, owned_entry: str | None = None) -> str | None:
    winreg: Any = importlib.import_module("winreg")  # Windows only; mypy pins platform=darwin.

    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0,
                           winreg.KEY_READ | winreg.KEY_WRITE) as key:
        try:
            previous, kind = winreg.QueryValueEx(key, "Path")
        except FileNotFoundError:
            previous, kind = "", winreg.REG_EXPAND_SZ
        root = str(service.root.absolute())
        parts = previous.split(";") if previous else []
        if add:
            # Preserve every pre-existing equivalent entry byte-for-byte. Only
            # claim a path when this call appends the exact root spelling.
            if any(part and _windows_path_key(part) == _windows_path_key(root) for part in parts):
                return None
            parts.append(root)
            changed_entry = root
        else:
            # The ownership receipt is an exact string, not a normalized path.
            # Remove one appended occurrence only; edits and duplicate user
            # entries must survive.
            try:
                index = len(parts) - 1 - parts[::-1].index(owned_entry) if owned_entry else -1
            except ValueError:
                index = -1
            if index < 0:
                return None
            removed = parts.pop(index)
            changed_entry = removed
        updated = ";".join(parts)
        if updated == previous:
            return None
        winreg.SetValueEx(key, "Path", 0, kind, updated)
    service.powershell('''Add-Type -TypeDefinition 'using System; using System.Runtime.InteropServices;
public class AstridEnvironment { [DllImport("user32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
public static extern IntPtr SendMessageTimeout(IntPtr h, uint m, UIntPtr w, string l, uint f, uint t, out UIntPtr r); }';
$result=[UIntPtr]::Zero;
[AstridEnvironment]::SendMessageTimeout([IntPtr]0xffff, 0x001a, [UIntPtr]::Zero, 'Environment', 2, 5000, [ref]$result) | Out-Null''')
    return changed_entry


def install_shim(service, *, say=print, manage_path: bool = True,
                 details: dict[str, Any] | None = None) -> tuple[Path | None, str | None]:
    """Expose the stable launcher without replacing another command."""
    windows = service.system == "win32"
    root = service.root.absolute()
    target = root / "astrid.cmd" if windows else service.home / ".local" / "bin" / "astrid"
    paths = [os.environ.get("PATH", "")]
    if windows:
        paths.append(";".join((_registry_path(True), _registry_path(), str(root))))
    clash = target if os.path.lexists(target) and not owned_shim(target) else None
    for path in paths:
        if clash:
            break
        for entry in path.split(";" if windows else ":"):
            folder = Path(ntpath.expandvars(entry.strip('"')) if windows else entry).absolute()
            names = ["astrid" + ext.lower() for ext in os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD").split(";")] if windows else ["astrid"]
            for name in names:
                candidate = folder / name
                if _in_installer_prefix(candidate):
                    continue
                if candidate.is_file() and (windows or os.access(candidate, os.X_OK)) and not owned_shim(candidate):
                    clash = candidate
                    break
            if clash or (_windows_path_key(str(folder)) == _windows_path_key(str(target.parent)) if windows else folder == target.parent):
                break
    if clash:
        if details is not None:
            details.update(shim_change="skipped", path_added=None, path_present=False)
        say(f"Astrid command shim skipped: {clash} already exists and is not managed by Astrid; use {root / ('run-astrid.cmd' if windows else 'run-astrid')}.")
        return None, None
    existed = os.path.lexists(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if windows:
        target.write_text(f'@echo off\r\nrem {SHIM_MARKER}\r\n"%~dp0run-astrid.cmd" %*\r\n', encoding="utf-8", newline="")
        path_added = _update_user_path(service, add=True) if manage_path else None
        path_present = any(_windows_path_key(part) == _windows_path_key(str(root))
                           for part in _registry_path().split(";") if part)
        if details is not None:
            details.update(shim_change="updated" if existed else "created",
                           path_added=path_added, path_present=path_present)
        hint = ("Open a new terminal, then run astrid." if path_present else
                f"Add {root} to your user PATH, then open a new terminal and run astrid.")
        return target, hint
    target.write_text(f'#!/bin/sh\n# {SHIM_MARKER}\nexec {shlex.quote(str(root / "run-astrid"))} "$@"\n', encoding="utf-8", newline="\n")
    target.chmod(0o755)
    on_path = any(Path(entry).absolute() == target.parent for entry in paths[0].split(":"))
    if details is not None:
        details.update(shim_change="updated" if existed else "created",
                       path_added=None, path_present=on_path)
    return target, None if on_path else PATH_HINT


def remove_owned_command(service, shim_path: str | None, path_entry: str | None) -> dict[str, bool]:
    """Remove receipt-backed artifacts or the exact install-bound legacy POSIX shim."""
    windows = service.system == "win32"
    expected = service.root.absolute() / "astrid.cmd" if windows else service.home / ".local" / "bin" / "astrid"
    removed_shim = False
    receipt_matches = bool(shim_path and Path(shim_path) == expected)
    legacy_posix = not windows and shim_path is None
    if (receipt_matches or legacy_posix) and owned_shim(expected):
        if windows:
            contents = expected.read_text(encoding="utf-8").splitlines()
            valid = contents == ["@echo off", f"rem {SHIM_MARKER}", '"%~dp0run-astrid.cmd" %*']
        else:
            expected_content = (f'#!/bin/sh\n# {SHIM_MARKER}\n'
                                f'exec {shlex.quote(str(service.root.absolute() / "run-astrid"))} "$@"\n')
            valid = expected.read_bytes() == expected_content.encode("utf-8")
        if valid:
            expected.unlink()
            removed_shim = True
    removed_path = False
    if windows and path_entry:
        removed_path = _update_user_path(service, add=False, owned_entry=path_entry) is not None
    return {"shim": removed_shim, "path": removed_path}


_RUNNER = '''import json, os, re, sys
from pathlib import Path

root = Path(__file__).resolve().parent
if sys.argv[1:2] == ["install"] and not any(arg in {"--help", "-h"} for arg in sys.argv[2:]):
    pending = root / "update-transaction.json"
    transaction = json.loads(pending.read_text(encoding="utf-8")) if pending.exists() else {}
    if (transaction.get("step") not in {"complete", "rolled_back"}
            and (transaction.get("step") == "deferred" or "deferred_update" in transaction)):
        # R15's installer does not understand deferred intent and would enter
        # its old rollback/stop path. Never import it for this request.
        raise SystemExit("A prepared Astrid update is pending. After the old Runtime exits normally, "
                         "start Astrid with the astrid command to continue it before installing or removing anything.")
if (not any(arg in {"--help", "-h", "--version"} for arg in sys.argv[1:])
        and sys.argv[1:2] not in (["credential"], ["install"], ["doctor"], ["help"],
                                 ["auth"], ["login"], ["setup"], ["status"], ["logout"], ["revoke"])):
    launch_continuation(root)
name = (root / "current").read_text(encoding="utf-8").strip()
if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", name):
    raise SystemExit("Astrid's current version pointer is invalid.")
version_root = root / "versions" / name
record = json.loads((version_root / "version.json").read_text(encoding="utf-8"))
if Path(record["root"]).resolve() != version_root.resolve():
    raise SystemExit("Astrid's current version points outside its program folder.")
python = str(Path(record["python"]))
env = dict(os.environ)
env.update({str(key): str(value) for key, value in record["env"].items()})
env["ASTRID_INSTALL_PROGRAM_ROOT"] = str(root)
if (not isinstance(record["env"].get("ASTRID_INSTALL_RELEASE"), str)
        or not re.fullmatch(r"0|[1-9][0-9]*", record["env"]["ASTRID_INSTALL_RELEASE"])
        or record["env"].get("ASTRID_INSTALL_MANAGED_BY") not in ("", "pinokio")):
    raise SystemExit("Astrid's selected install identity needs repair; run the install line again.")
if sys.argv[1:2] == ["credential"]:
    os.environ.update(env)
    from astrid.core.util.credential_store import main
    raise SystemExit(main(sys.argv[2:]))
if sys.argv[1:2] == ["python"]:
    replace_process([python, *sys.argv[2:]], env)
replace_process([python, "-X", "utf8", "-I", "-m", "astrid.omp_agent", *sys.argv[1:]], env)
'''


def publish_continuation(root: Path) -> Path:
    """Publish the ordinary terminal entry before accepting deferred intent."""
    import inspect

    from runtime_protocol import platform

    from .core import absolute
    from .deferred import launch_continuation

    root = absolute(root)
    runner = absolute(root / "run_astrid.py")
    source = (Path(_process.__file__).read_text(encoding="utf-8") + "\n"
              + inspect.getsource(launch_continuation) + "\n" + _RUNNER)
    fd, pending = platform.private_temporary(root, ".run_astrid.py.")
    temporary = Path(pending)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
        platform.durable_replace(temporary, runner)
    finally:
        temporary.unlink(missing_ok=True)
    return runner


def publish_runtime_runner(root: Path) -> Path:
    """Durably publish current admission before an update can stop or migrate."""
    from runtime_protocol import platform

    from . import custody, foreground, service

    root = Path(root).absolute()
    runtime_runner = root / "run_runtime.py"
    # The retained version supplies only the interpreter and Runtime. Carry the
    # complete current launcher so an older installed Agent is never imported.
    import inspect

    prelude_source = service._launch_prelude_source()
    service_source = (
        prelude_source + '\n'
        'from runtime_protocol import platform\n'
        f'LABEL={service.LABEL!r}\nSERVICE_SETTINGS=frozenset({sorted(service.SERVICE_SETTINGS)!r})\n'
        f'_EMBEDDED_LAUNCH_PRELUDE={prelude_source!r}\n'
        + "\n".join(inspect.getsource(function) for function in (
            service.default_program_root, service.installer_lock_path, service.pinokio_lock_paths,
            service.command,
        ))
    )
    # Keep the generated foreground self-contained: retained release-0 Agents
    # do not provide the current installer modules.  The ticket client uses the
    # already-embedded admission helpers, so it never imports the retained Agent.
    custody_attach_source = '''import hashlib,hmac,secrets,socket
def _custody_send(stream, value):
    stream.write(json.dumps(value).encode() + b"\\n")
    stream.flush()

def _custody_receive(stream):
    line = stream.readline(65537)
    if not line or len(line) > 65536:
        raise ValueError("The stopped-update lock owner disconnected.")
    return json.loads(line)

def _custody_identity_matches(expected, observed):
    return (isinstance(expected, dict) and isinstance(observed, dict)
            and all(expected.get(field) == observed.get(field)
                    for field in ("pid", "uid", "birth_id")))

def _CUSTODY_ATTACH(ticket, root, version, data):
    try:
        root, data = absolute(root), absolute(data)
        marker = read_json(root / "install.json")
        if (marker.get("owner") != "haus.astrid.runtime" or marker.get("managed_by") != "pinokio"
                or absolute(marker["data_root"]) != data or current(root) != version
                or not launch_admission(version, data, custody=True)):
            raise ValueError("The stopped update does not authorize this foreground activation.")
        journal = read_json(root / "update-transaction.json")
        try:
            with (root / ".app-update.lock").open("r+b") as operation_lock:
                try:
                    platform.lock_file(operation_lock.fileno(), blocking=False)
                except BlockingIOError:
                    pass
                else:
                    platform.unlock_file(operation_lock.fileno())
                    raise ValueError("The stopped update no longer owns activation admission.")
        except FileNotFoundError:
            raise ValueError("The stopped update no longer owns activation admission.") from None
        binding = {"root": str(root), "data": str(data), "version": version.document(),
                   "operation_id": journal["operation_id"], "step": journal["step"]}
        if binding != ticket["binding"]:
            raise ValueError("The stopped-update activation identity changed.")
        receipt = json.loads((root / ".app-update-custody.json").read_text(encoding="utf-8"))
        observed = platform.process_identity(receipt["identity"]["pid"])
        if (receipt["port"] != ticket["port"] or receipt["root"] != str(root.resolve())
                or receipt["lock"] != ticket["lock"]
                or not _custody_identity_matches(receipt["identity"], observed)):
            raise ValueError("The stopped-update lock owner identity changed.")
        challenge = secrets.token_hex(32)
        connection = socket.create_connection(("127.0.0.1", ticket["port"]), timeout=10)
        try:
            with connection.makefile("rwb", buffering=0) as stream:
                _custody_send(stream, {"token": ticket["token"], "binding": binding,
                                       "challenge": challenge})
                reply = _custody_receive(stream)
                proof = hmac.new(bytes.fromhex(receipt["key"]), challenge.encode(), hashlib.sha256).hexdigest()
                if reply.get("accepted") is not True or not hmac.compare_digest(reply.get("proof", ""), proof):
                    raise ValueError("The stopped-update activation ticket was refused.")
            connection.settimeout(None)
            return connection
        except BaseException:
            connection.close()
            raise
    except (OSError, KeyError, TypeError) as exc:
        raise ValueError("The stopped-update activation ticket was refused.") from exc
'''
    foreground_source = "\n".join(inspect.getsource(function) for function in (
        foreground._probe_operation_lock, foreground.launch, foreground._run,
    ))
    source = (
        service_source + '\n'
        + custody_attach_source + '\n'
        + f'_CUSTODY_KEEPER_SOURCE = {inspect.getsource(custody.keeper)!r}\n'
        + '# <Astrid foreground launcher>\n'
        + foreground_source + '\n'
        + 'launch(Path(__file__).resolve().parent, sys.argv[1:])\n'
    )
    fd, temporary = platform.private_temporary(root, ".run_runtime.py.")
    temporary = Path(temporary)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
        platform.durable_replace(temporary, runtime_runner)
    finally:
        temporary.unlink(missing_ok=True)
    return runtime_runner


def install_runtime(root: Path) -> None:
    """Refresh Runtime admission without replacing the retained terminal command."""
    root = Path(root).absolute()
    publish_runtime_runner(root)
    # Both renderings are useful for packaging/review; only the native one
    # is invoked. They follow current just like the agent launcher below.
    (root / "run.cmd").write_text(
        '@echo off\r\nsetlocal\r\n'
        'set "ASTRID_PROGRAM_ROOT=%~dp0"\r\n'
        'for /f "usebackq delims=" %%V in ("%ASTRID_PROGRAM_ROOT%current") do set "ASTRID_VERSION=%%V"\r\n'
        '"%ASTRID_PROGRAM_ROOT%versions\\%ASTRID_VERSION%\\py\\Scripts\\python.exe" -X utf8 -I "%ASTRID_PROGRAM_ROOT%run_runtime.py" %*\r\n'
        'exit /b %errorlevel%\r\n',
        encoding="utf-8", newline="",
    )
    runtime_launcher = root / "run"
    runtime_launcher.write_text(
        '#!/bin/sh\nset -eu\n'
        'root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)\n'
        'version=$(cat "$root/current")\n'
        'case "$version" in *[!A-Za-z0-9._-]*|"") echo "Astrid current version pointer is invalid." >&2; exit 2;; esac\n'
        'exec "$root/versions/$version/py/bin/python" -X utf8 -I "$root/run_runtime.py" "$@"\n',
        encoding="utf-8", newline="\n",
    )
    runtime_launcher.chmod(0o755)


def install(root: Path) -> tuple[Path, ...]:
    """Write stable launchers after the selected version has identity stamps."""
    root = Path(root).absolute()
    install_runtime(root)
    runner = root / "run_astrid.py"
    # The selected package may predate the process helper. Embed it so the
    # runner also works after a failed update or rollback.
    publish_continuation(root)
    if os.name == "nt":
        launcher = root / "run-astrid.cmd"
        launcher.write_text(
            '@echo off\r\n'
            'set "ASTRID_PROGRAM_ROOT=%~dp0"\r\n'
            'for /f "usebackq delims=" %%V in ("%ASTRID_PROGRAM_ROOT%current") do set "ASTRID_VERSION=%%V"\r\n'
            '"%ASTRID_PROGRAM_ROOT%versions\\%ASTRID_VERSION%\\py\\Scripts\\python.exe" -X utf8 -I "%ASTRID_PROGRAM_ROOT%run_astrid.py" %*\r\n',
            encoding="utf-8", newline="",
        )
        return launcher, runner
    launcher = root / "run-astrid"
    launcher.write_text(
        '#!/bin/sh\n'
        'set -eu\n'
        'root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)\n'
        'version=$(cat "$root/current")\n'
        'case "$version" in *[!A-Za-z0-9._-]*|"") echo "Astrid current version pointer is invalid." >&2; exit 2;; esac\n'
        'exec "$root/versions/$version/py/bin/python" -X utf8 -I "$root/run_astrid.py" "$@"\n',
        encoding="utf-8", newline="\n",
    )
    launcher.chmod(0o755)
    return launcher, runner
