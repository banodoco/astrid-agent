"""Thin, identity-fenced facade over the installed workspace Runtime CLI.

Astrid deliberately owns no workspace catalog or process supervisor.  This
module resolves Astrid's stable support root, invokes ``astrid-runtime`` with
that root explicitly, and checks that lifecycle results still describe the
one Runtime-selected workspace.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from astrid.sdk.pinokio_start import is_pinokio_owned, pinokio_start_action
from astrid.sdk.storage_root import ensure_no_unmigrated_runtime, resolve_runtime_data_root

RUNTIME_COMMAND_ENV = "ASTRID_RUNTIME_CLI"
PROFILE = "astrid"
OBSERVE_EFFECTS = ("observe",)


class RuntimeCLIError(RuntimeError):
    """A typed failure at the installed Runtime command boundary."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "runtime_unavailable",
        result: Mapping[str, Any] | None = None,
        returncode: int = 1,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.result = dict(result or {})
        self.returncode = returncode


@dataclass(frozen=True)
class RuntimeResult:
    argv: tuple[str, ...]
    returncode: int
    data: Mapping[str, Any]
    stderr: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and self.data.get("ok", True) is not False


def _absolute_root(value: str | Path, *, label: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError(f"{label} must be an absolute path")
    path = Path(os.path.abspath(path))
    current = Path(path.anchor)
    for part in path.parts[1:]:
        current /= part
        if current.is_symlink():
            raise ValueError(f"{label} contains a symlink component: {path}")
    return path


def _runtime_command(env: Mapping[str, str] | None = None, *, windows: bool | None = None) -> tuple[str, ...]:
    target = os.environ if env is None else env
    configured = target.get(RUNTIME_COMMAND_ENV, "").strip()
    if configured:
        try:
            structured = json.loads(configured)
        except json.JSONDecodeError:
            structured = None
        if isinstance(structured, list) and all(isinstance(item, (str, int, float)) for item in structured):
            command = tuple(str(item) for item in structured)
        elif (os.name == "nt" if windows is None else windows):
            # A configured Windows executable path is commonly a single value
            # containing spaces. Structured JSON argv handles arguments; the
            # legacy string form is treated as one executable on Windows.
            command = (configured,)
        else:
            command = tuple(shlex.split(configured))
        if not command:
            raise RuntimeCLIError(f"{RUNTIME_COMMAND_ENV} is empty")
        return command
    installed = shutil.which("astrid-runtime")
    if installed:
        return (installed,)
    # This remains an installed-package invocation; it does not import or
    # duplicate Runtime implementation inside Astrid.
    return (sys.executable, "-m", "astrid_runtime")


def path_shadowing(
    selected: str,
    *,
    override_env: str,
    env: Mapping[str, str] | None = None,
) -> dict[str, str] | None:
    """Describe a PATH-selected ``astrid-runtime`` that may shadow the venv one.

    Diagnosis only: callers never switch executables or retry.  Returns
    ``None`` unless the executable was chosen by PATH (no ``override_env``
    override) and a distinct runnable ``astrid-runtime`` sits beside the
    current interpreter.
    """
    target = os.environ if env is None else env
    if target.get(override_env, "").strip() or shutil.which("astrid-runtime") != selected:
        return None
    for name in ("astrid-runtime", "astrid-runtime.exe"):
        sibling = Path(sys.executable).parent / name
        if not (sibling.is_file() and os.access(sibling, os.X_OK)):
            continue
        try:
            if os.path.samefile(selected, sibling):
                return None
        except OSError:
            pass
        sibling_path = str(sibling)
        if sibling_path == selected:
            return None
        value = sibling_path if os.name == "nt" else shlex.quote(sibling_path)
        return {
            "selected_executable": selected,
            "shadowed_sibling": sibling_path,
            "override_env": override_env,
            "note": (
                f"PATH selected {selected}, which may be shadowing the runnable "
                f"{sibling_path} beside the current interpreter; "
                f"set {override_env}={value} to use it explicitly"
            ),
        }
    return None


def _json_payload(
    stdout: str,
    stderr: str,
    *,
    diagnose: Callable[[], Mapping[str, str] | None] | None = None,
) -> Mapping[str, Any]:
    for text in (stdout, stderr):
        text = text.strip()
        if not text:
            continue
        try:
            value = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(value, Mapping):
            return dict(value)
    payload: dict[str, Any] = {
        "ok": False,
        "problem_code": "runtime_unavailable",
        "error": (stderr or stdout or "Runtime returned no JSON result").strip(),
    }
    shadowing = diagnose() if diagnose else None
    if shadowing:
        payload["error"] = f"{payload['error']}; {shadowing['note']}"
        payload.update({key: value for key, value in shadowing.items() if key != "note"})
    return payload


class RuntimeCLI:
    """Invoke, but never reimplement, the installed Runtime command surface."""

    def __init__(
        self,
        *,
        command: Sequence[str] | None = None,
        runner: Any = subprocess.run,
    ) -> None:
        self.command = tuple(command or _runtime_command())
        self._default_command = not command
        self._runner = runner

    def _path_shadowing(self) -> dict[str, str] | None:
        if not self._default_command or len(self.command) != 1:
            return None
        return path_shadowing(self.command[0], override_env=RUNTIME_COMMAND_ENV)

    def invoke(self, args: Sequence[str], *, timeout: float = 120.0) -> RuntimeResult:
        argv = (*self.command, *map(str, args))
        try:
            completed = self._runner(
                list(argv),
                capture_output=True,
                text=True,
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            code = "observation_timeout" if timeout <= 5.0 else "runtime_unavailable"
            raise RuntimeCLIError(
                f"the Astrid Runtime CLI timed out after {timeout:.3f}s",
                code=code,
                result={"ok": False, "problem_code": code},
                returncode=124,
            ) from exc
        except (OSError, subprocess.SubprocessError) as exc:
            message = f"could not run the Astrid Runtime CLI: {exc}"
            shadowing = self._path_shadowing()
            if shadowing:
                message = f"{message}; {shadowing['note']}"
            raise RuntimeCLIError(message) from exc
        data = _json_payload(completed.stdout, completed.stderr, diagnose=self._path_shadowing)
        return RuntimeResult(argv, int(completed.returncode), data, completed.stderr.strip())

    def inspect(
        self,
        *,
        support_root: str | Path,
        realm_root: str | Path | None = None,
        expected_realm_id: str | None = None,
        timeout: float = 120.0,
    ) -> RuntimeResult:
        support = _absolute_root(support_root, label="support root")
        args = ["workspace", "inspect", "--data-root", str(support)]
        if realm_root is not None:
            args.extend(("--realm-root", str(_absolute_root(realm_root, label="realm root"))))
        if expected_realm_id:
            args.extend(("--expected-realm-id", expected_realm_id))
        args.append("--json")
        return self.invoke(args, timeout=timeout)

    def configure(
        self,
        operation: str,
        *,
        support_root: str | Path,
        realm_root: str | Path,
        realm_id: str,
        display_name: str,
        source_manifest: str | Path | None = None,
    ) -> RuntimeResult:
        if operation not in {"create", "attach"}:
            raise ValueError("workspace operation must be create or attach")
        support = _absolute_root(support_root, label="support root")
        realm = _absolute_root(realm_root, label="realm root")
        args = [
            "workspace", operation,
            "--data-root", str(support),
            "--realm-root", str(realm),
            "--realm-id", realm_id,
            "--display-name", display_name,
        ]
        if source_manifest is not None:
            args.extend(("--source-manifest", str(_absolute_root(source_manifest, label="source manifest"))))
        args.append("--json")
        return self.invoke(args)

    def up(self, *, support_root: str | Path, expected_realm_id: str, realm_root: str | Path) -> RuntimeResult:
        support = _absolute_root(support_root, label="support root")
        realm = _absolute_root(realm_root, label="realm root")
        selected = self.inspect(support_root=support)
        if not selected.ok:
            raise RuntimeCLIError(
                str(selected.data.get("error") or "selected workspace is unavailable"),
                code=str(selected.data.get("problem_code") or "workspace_missing"),
                result=selected.data,
                returncode=selected.returncode,
            )
        validate_selected_workspace(
            selected.data,
            expected_realm_id=expected_realm_id,
            expected_realm_root=realm,
            expected_support_root=support,
        )
        result = self.invoke(("up", "--profile", PROFILE, "--data-root", str(support), "--json"))
        if result.ok:
            validate_started_workspace(
                result.data,
                expected_realm_id=expected_realm_id,
                expected_realm_root=realm,
                expected_support_root=support,
            )
        return result

    def observe(self, command: str, *, support_root: str | Path, timeout: float = 5.0) -> RuntimeResult:
        if command not in {"status", "doctor"}:
            raise ValueError("observer command must be status or doctor")
        support = _absolute_root(support_root, label="support root")
        return self.invoke((command, "--data-root", str(support), "--json"), timeout=timeout)


def _field(data: Mapping[str, Any], *names: str) -> Any:
    for name in names:
        value = data.get(name)
        if value not in (None, ""):
            return value
    workspace = data.get("workspace")
    if isinstance(workspace, Mapping):
        for name in names:
            value = workspace.get(name)
            if value not in (None, ""):
                return value
    return None


def validate_selected_workspace(
    data: Mapping[str, Any],
    *,
    expected_realm_id: str,
    expected_realm_root: str | Path,
    expected_support_root: str | Path,
) -> None:
    """Fail closed unless a Runtime result names one exact UUID/root pair."""

    realm_id = _field(data, "realm_id", "workspace_id", "selected_realm_id")
    realm_root = _field(data, "realm_root", "data_root")
    support_root = _field(data, "support_root")
    expected_realm = _absolute_root(expected_realm_root, label="realm root")
    expected_support = _absolute_root(expected_support_root, label="support root")
    if str(realm_id or "") != expected_realm_id:
        raise RuntimeCLIError(
            f"Runtime selected workspace {realm_id!r}, expected {expected_realm_id!r}",
            code="workspace_identity_mismatch",
            result=data,
        )
    if realm_root is None or _absolute_root(str(realm_root), label="selected realm root") != expected_realm:
        raise RuntimeCLIError(
            f"Runtime selected a different realm root; expected {expected_realm}",
            code="workspace_identity_mismatch",
            result=data,
        )
    if support_root is not None and _absolute_root(str(support_root), label="selected support root") != expected_support:
        raise RuntimeCLIError(
            f"Runtime selected a different support root; expected {expected_support}",
            code="workspace_identity_mismatch",
            result=data,
        )


def validate_started_workspace(
    data: Mapping[str, Any],
    *,
    expected_realm_id: str,
    expected_realm_root: str | Path,
    expected_support_root: str | Path,
) -> None:
    """Validate an ``up`` result while allowing its root to be omitted.

    The pre-start ``workspace inspect`` result is the authority for the exact
    realm-root pair.  ``astrid-runtime up --json`` may return only the realm
    UUID, so an omitted root is accepted only when the UUID matches and any
    optional discovery/credential paths remain beneath the already-validated
    support root.
    """

    if _field(data, "realm_root", "data_root") is not None:
        validate_selected_workspace(
            data,
            expected_realm_id=expected_realm_id,
            expected_realm_root=expected_realm_root,
            expected_support_root=expected_support_root,
        )
        return

    realm_id = _field(data, "realm_id", "workspace_id", "selected_realm_id")
    if str(realm_id or "") != expected_realm_id:
        raise RuntimeCLIError(
            f"Runtime selected workspace {realm_id!r}, expected {expected_realm_id!r}",
            code="workspace_identity_mismatch",
            result=data,
        )
    support = _absolute_root(expected_support_root, label="support root")
    reported_support = _field(data, "support_root")
    if reported_support is not None and _absolute_root(str(reported_support), label="selected support root") != support:
        raise RuntimeCLIError(
            f"Runtime selected a different support root; expected {support}",
            code="workspace_identity_mismatch",
            result=data,
        )
    for key in ("discovery_path", "credential_file"):
        value = data.get(key)
        if value in (None, ""):
            continue
        if not _absolute_root(str(value), label=f"Runtime {key}").is_relative_to(support):
            raise RuntimeCLIError(
                f"Runtime {key} is outside the selected support root {support}",
                code="workspace_identity_mismatch",
                result=data,
            )


def _wrapper_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="astrid-runtime",
        description="Selected-workspace facade over astrid-runtime (Runtime remains lifecycle authority).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("up", "status", "doctor", "restart"):
        command = sub.add_parser(name)
        command.add_argument("--profile", choices=(PROFILE,), default=PROFILE)
        command.add_argument("--data-root", type=Path)
        command.add_argument("--json", action="store_true")
    backup = sub.add_parser("backup")
    backup.add_argument("--data-root", type=Path)
    backup.add_argument("--destination", required=True, type=Path)
    backup.add_argument("--json", action="store_true")
    restore = sub.add_parser("restore")
    restore.add_argument("backup", type=Path)
    restore.add_argument("--data-root", type=Path)
    restore.add_argument("--destination", required=True, type=Path)
    restore.add_argument("--json", action="store_true")
    relocate = sub.add_parser("relocate")
    relocate.add_argument("--data-root", type=Path)
    relocate.add_argument("--destination", required=True, type=Path)
    relocate.add_argument("--backup", type=Path)
    relocate.add_argument("--plan", action="store_true")
    relocate.add_argument("--confirm")
    relocate.add_argument("--json", action="store_true")
    recovery = sub.add_parser("recovery")
    recovery.add_argument("--data-root", type=Path)
    recovery.add_argument("--expected-realm-id", required=True)
    recovery.add_argument("--expected-version", required=True, type=int)
    recovery.add_argument("--confirm")
    recovery.add_argument("--non-interactive", action="store_true")
    recovery.add_argument("--json", action="store_true")
    return parser


def _emit(data: Mapping[str, Any], *, json_mode: bool) -> None:
    if json_mode:
        print(json.dumps(dict(data), indent=2, sort_keys=True, default=str))
        return
    for key in sorted(data):
        value = data[key]
        if isinstance(value, (dict, list)):
            value = json.dumps(value, sort_keys=True)
        print(f"{key}: {value}")


# Thin wrapper kept so the old name still works.
def _pinokio_start_action(env: Mapping[str, Any] | None = None) -> str:
    return pinokio_start_action(env)


def _is_pinokio_owned(error: str = "", env: Mapping[str, Any] | None = None) -> bool:
    return is_pinokio_owned(error, env)


def _next_action(code: str, error: str = "", *, env: Mapping[str, Any] | None = None) -> str:
    """Return recovery advice that addresses the reported failure."""
    if "pinokio owns" in error.lower() or (code == "runtime_unavailable" and _is_pinokio_owned(error, env)):
        return _pinokio_start_action(env)
    return {
        "workspace_identity_mismatch": "check that the selected workspace matches the requested workspace",
        "workspace_ambiguous": "select one workspace with astrid projects select <project>",
        "observation_timeout": "retry the command; if it continues, inspect astrid doctor",
        "workspace_missing": "configure or select a workspace with astrid projects select <project>",
        "runtime_unavailable": "run the Astrid install line again",
    }.get(code, "check the error details and correct the reported configuration or path")


def main(argv: list[str] | None = None) -> int:
    args = _wrapper_parser().parse_args(argv)
    try:
        support = _absolute_root(args.data_root or resolve_runtime_data_root(), label="support root")
        ensure_no_unmigrated_runtime(support)
        runtime = RuntimeCLI()
        if args.command in {"status", "doctor"}:
            result = runtime.observe(args.command, support_root=support)
        elif args.command in {"up", "restart"}:
            selected = runtime.inspect(support_root=support)
            if not selected.ok:
                result = selected
            else:
                realm_id = str(_field(selected.data, "realm_id", "workspace_id", "selected_realm_id") or "")
                realm_root = _field(selected.data, "realm_root", "data_root")
                if not realm_id or realm_root is None:
                    raise RuntimeCLIError("Runtime workspace inspection did not return one selected UUID/root", code="workspace_ambiguous")
                validate_selected_workspace(
                    selected.data,
                    expected_realm_id=realm_id,
                    expected_realm_root=str(realm_root),
                    expected_support_root=support,
                )
                if args.command == "up":
                    result = runtime.up(support_root=support, expected_realm_id=realm_id, realm_root=str(realm_root))
                else:
                    result = runtime.invoke(("restart", "--profile", PROFILE, "--data-root", str(support), "--json"))
        else:
            forwarded = [args.command, "--data-root", str(support)]
            if args.command == "backup":
                forwarded.extend(("--destination", str(_absolute_root(args.destination, label="backup destination"))))
            elif args.command == "restore":
                forwarded.extend((str(_absolute_root(args.backup, label="backup path")), "--destination", str(_absolute_root(args.destination, label="restore destination"))))
            elif args.command == "relocate":
                forwarded.extend(("--profile", PROFILE, "--destination", str(_absolute_root(args.destination, label="relocation destination"))))
                if args.backup:
                    forwarded.extend(("--backup", str(_absolute_root(args.backup, label="backup destination"))))
                if args.plan:
                    forwarded.append("--plan")
                if args.confirm:
                    forwarded.extend(("--confirm", args.confirm))
            elif args.command == "recovery":
                forwarded.extend(("--expected-realm-id", args.expected_realm_id, "--expected-version", str(args.expected_version)))
                if bool(args.confirm) == bool(args.non_interactive):
                    raise ValueError("recovery requires exactly one of --confirm or --non-interactive")
                if args.confirm:
                    forwarded.extend(("--confirm", args.confirm))
                else:
                    forwarded.append("--non-interactive")
            forwarded.append("--json")
            result = runtime.invoke(forwarded)
        data = dict(result.data)
        if not result.ok:
            reported = f"{data.get('error') or ''} {data.get('message') or ''}"
            if "pinokio owns" in reported.lower() and "program/run" not in str(data.get("next_action") or ""):
                data["next_action"] = _pinokio_start_action()
        _emit(data, json_mode=args.json)
        return result.returncode
    except (RuntimeCLIError, ValueError) as exc:
        payload = {
            "ok": False,
            "problem_code": getattr(exc, "code", "runtime_unavailable"),
            "error": str(exc),
            "next_action": _next_action(getattr(exc, "code", "invalid_configuration"), str(exc)),
        }
        _emit(payload, json_mode=getattr(args, "json", False))
        return 1


__all__ = [
    "OBSERVE_EFFECTS",
    "PROFILE",
    "RUNTIME_COMMAND_ENV",
    "RuntimeCLI",
    "RuntimeCLIError",
    "RuntimeResult",
    "main",
    "validate_selected_workspace",
    "validate_started_workspace",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
