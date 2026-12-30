"""Declare Astrid's services for the Runtime's generic profile supervisor."""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def prepare_pack_host_shutdown(*, support_root: Path, source_checkout: Path,
                               runtime_instance_id: str | None):
    """Bind Runtime down to this owner's registered host, before any effects.

    Canonical services are reaped by Runtime's supervisor. The SDK can also
    launch a resident host; its existing registration/retirement owner handles
    that process, under the same lock used by host startup.
    """
    from astrid.sdk import host_bootstrap as hosts
    from runtime_protocol import platform

    support_root = support_root.resolve()
    state_path = support_root / "generic-host.json"

    def read_state():
        value = hosts._read_object(state_path)
        if value is None and (state_path.exists() or state_path.is_symlink()):
            raise hosts.PackHostBootstrapError("pack host registration is unreadable; shutdown unresolved")
        return value

    state = read_state()
    kernel_host = None
    managed = bool(state and state.get("runtime_service_launch_id"))
    # A registration bound to a different Runtime instance is a predecessor
    # hand-over only with positive supersession evidence: the registration
    # records its owner's instance but no owner pid, so consistency of the
    # registration/ready pair alone (which every real host satisfies) proves
    # nothing. The selected owner must be the live owner positively named by
    # both owner publications (discovery.json and instance.lock agreeing on
    # pid, birth and instance, with that incarnation alive); only then has a
    # new Runtime superseded the recorded one in this support root. Anything
    # else -- a live foreign owner, or absent/disagreeing publications --
    # still refuses before effects.
    def _selected_owner_published_alive() -> bool:
        discovery = hosts._read_object(support_root / "discovery.json")
        owner_lock = hosts._read_object(support_root / "instance.lock")
        if discovery is None or owner_lock is None:
            return False
        pid, birth = discovery.get("pid"), discovery.get("process_birth_id")
        if (type(pid) is not int or pid <= 0 or not isinstance(birth, str) or not birth
                or discovery.get("runtime_instance_id") != runtime_instance_id
                or owner_lock.get("pid") != pid
                or owner_lock.get("process_birth_id") != birth
                or owner_lock.get("runtime_instance_id") != runtime_instance_id):
            return False
        observed = platform.process_identity(pid)
        return bool(observed and observed.get("birth_id")
                    and platform.process_birth_matches(birth, str(observed["birth_id"])) is True)

    ready = hosts._read_object(support_root / "generic-host.ready.json") if state is not None else None
    predecessor = bool(
        state is not None and runtime_instance_id
        and state.get("runtime_instance_id") != runtime_instance_id
        and ready is not None
        and ready.get("runtime_instance_id") == state.get("runtime_instance_id")
        and str(ready.get("pid")) == str(state.get("pid"))
        and str(ready.get("process_birth_id")) == str(state.get("process_birth_id"))
        and _selected_owner_published_alive())
    if state is not None:
        if (not runtime_instance_id
                or (state.get("runtime_instance_id") != runtime_instance_id and not predecessor)
                or state.get("support_root") != str(support_root)
                or state.get("source_checkout") != str(source_checkout.resolve())):
            raise hosts.PackHostBootstrapError("pack host registration differs from the selected Runtime owner")
        status = hosts._registered_host_status(state)
        if status == "foreign":
            raise hosts.PackHostBootstrapError("registered process is not this pack host; shutdown refused")
        if status != "ours":
            # The legacy registration has no PID-namespace scope. An
            # unreachable PID is not evidence that its host exited.
            raise hosts.PackHostBootstrapError(
                f"registered host process scope is unverified at {state_path}; "
                "retry down from the owning launcher after host readiness"
            )
        kernel_host = platform.process_identity(int(state["pid"]))
        if (kernel_host is None or not kernel_host.get("birth_id")
                or platform.process_birth_matches(kernel_host["birth_id"], kernel_host["birth_id"]) is not True
                or hosts._registered_host_status(state) != "ours"):
            raise hosts.PackHostBootstrapError("pack host kernel identity changed before Runtime shutdown")

    def verify_exit():
        if kernel_host is not None:
            observed = platform.process_identity(int(kernel_host["pid"]))
            if (observed is not None
                    and platform.process_birth_matches(kernel_host["birth_id"], observed.get("birth_id", "")) is not False):
                raise hosts.PackHostBootstrapError("pack host exit remains unverified after Runtime shutdown")

    def stop():
        with (support_root / "generic-host.lock").open("a+") as lock:
            platform.owner_only(lock.fileno())
            platform.lock_file(lock.fileno())
            current = read_state()
            # A supervised host can remove its own registration while Runtime
            # drains it. An independent replacement must pass a fresh down.
            if current is not None and current != state:
                raise hosts.PackHostBootstrapError("pack host registration changed during Runtime shutdown")
            if state is not None:
                if hosts._registered_host_status(state) == "foreign":
                    raise hosts.PackHostBootstrapError("registered process changed during Runtime shutdown")
                if managed and not predecessor:
                    # Runtime owns the supervised Job. Its next foreground
                    # service owns consumption of the existing drain receipt.
                    # A predecessor's supervisor is gone with its owner
                    # Runtime, so nobody will reap it: the selected owner
                    # retires it below like an unmanaged host (which still
                    # refuses on Windows without retained Job custody).
                    verify_exit()
                else:
                    hosts._terminate_old_host(state)
                    verify_exit()
                    # Keep registration custody until exit is positively
                    # observed, then let its existing owner remove markers.
                    hosts._retire_host_locked(state, support_root)

    return stop


# The pack host's entry point, run from a checkout instead of an installation. The
# Runtime starts a declared service on the declaration's own interpreter and discards
# the caller's ``PYTHONPATH`` (``runtime_protocol/services.py``), so a service whose
# product is a checkout must name its roots itself. ``alter_sys`` is what makes this
# the ``-m astrid.core.execution.generic_host`` run rather than a second copy of it:
# the module registers itself under its dotted name, which the ``--service`` branch
# and ``run_pack_host_foreground`` both rely on.
_PACK_HOST_MODULE = "astrid.core.execution.generic_host"
_PACK_HOST_BOOTSTRAP = (
    "import json,runpy,sys;sys.path[:0]=json.loads(sys.argv.pop(1));"
    f"runpy.run_module({_PACK_HOST_MODULE!r},run_name='__main__',alter_sys=True)"
)


def _imported_root(name: str) -> Path | None:
    """The directory *name* is imported from in this process, or ``None`` if it is not importable."""
    import importlib.util

    module = sys.modules.get(name)
    spec = getattr(module, "__spec__", None)
    if spec is None:
        try:
            spec = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            return None
    origin = getattr(spec, "origin", None)
    if not isinstance(origin, str) or not origin.endswith(".py"):
        return None
    return Path(origin).resolve().parent.parent


# Asked without ``PYTHONPATH``, like the Runtime asks it: an installed product (including an
# editable install in the declared environment) answers yes and needs nothing from here.
_PRODUCT_PROBE = (
    "import importlib.util,sys;sys.exit(0 if all("
    "importlib.util.find_spec(name) for name in ('astrid','runtime_protocol')) else 1)"
)


def _declared_interpreter_imports_product(python: str) -> bool:
    """Whether *python* imports the pack host's product with no help from this process."""
    environment = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    try:
        done = subprocess.run(
            [python, "-E", "-c", _PRODUCT_PROBE], env=environment, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=120, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _declared_checkout_roots(python: str) -> tuple[str, ...]:
    """The checkout roots the pack host needs, empty when *python* has the product installed.

    A declaration is only as good as the interpreter running it, so this asks that
    interpreter rather than guessing from the layout: an installation in its own
    environment keeps the plain ``-m`` form and the declaration is unchanged.
    """
    if _declared_interpreter_imports_product(python):
        return ()
    roots = (_imported_root("astrid"), _imported_root("runtime_protocol"))
    return tuple(dict.fromkeys(str(root) for root in roots if root is not None))


def service_declaration(
    *, source_checkout: Path, data_root: Path, python: str | None = None, bun: str | None = None,
    chat_cwd: Path | None = None,
) -> dict[str, Any]:
    """Return contract/schemas/services.json v1 with concrete, shell-free argv."""
    if not source_checkout.is_absolute() or not data_root.is_absolute():
        raise ValueError("source checkout and data root must be absolute")
    python = python or sys.executable
    bun = bun or shutil.which("bun")
    if not bun:
        raise ValueError("Bun 1.3.14 is required for Astrid chat")
    if not Path(python).is_absolute() or not Path(bun).is_absolute():
        raise ValueError("service interpreters must be absolute")
    chat_cwd = chat_cwd or Path(os.environ.get("ASTRID_ACP_CWD") or data_root / "chat")
    if not chat_cwd.is_absolute():
        raise ValueError("chat cwd must be absolute")
    chat_options = {key: os.environ[key] for key in (
        "ASTRID_ACP_PROFILE", "ASTRID_ACP_SESSION_DIR", "ASTRID_ACP_SYSTEM_PROMPT_FILE",
        "ASTRID_ACP_BRIDGE_PORT",
    ) if os.environ.get(key, "").strip()}
    discovery = data_root / "runtime" / "discovery.json"
    env = {
        "ASTRID_RUNTIME_DATA_ROOT": str(data_root),
        "ASTRID_SUPPORT_ROOT": str(data_root),
        "ASTRID_WORKSPACE_DISCOVERY": str(discovery),
        "ASTRID_SERVICE_PYTHON": python,
    }
    host_env = dict(env)
    # These paths bind the installed Python product to source-only resources
    # that are intentionally provisioned beside the candidate checkout.
    for key in (
        "ASTRID_HOST_EXECUTION_PROFILE",
        "ASTRID_SOURCE_PROVENANCE_ROOT",
        "ASTRID_REMOTION_PROJECT_DIR",
        "ASTRID_TIMELINE_SCHEMA_PYTHONPATH",
        "ASTRID_CAPABILITY_MATRIX_PATH",
        "ASTRID_INSTALL_UV",
    ):
        value = os.environ.get(key, "").strip()
        if value:
            host_env[key] = value
    if program_root := os.environ.get("ASTRID_INSTALL_PROGRAM_ROOT"):
        env["ASTRID_INSTALL_PROGRAM_ROOT"] = program_root
        host_env["ASTRID_INSTALL_PROGRAM_ROOT"] = program_root
    # The Windows console entry point belongs to this selected environment.
    # Resolve it at declaration time so the supervised bridge cannot select an
    # older launcher through the Scheduled Task's inherited PATH.
    default_agent_command = str(Path(python).with_name("astrid.exe")) if sys.platform == "win32" else "astrid"
    checkout_roots = _declared_checkout_roots(python)
    pack_host = [python, "-X", "utf8"]
    pack_host += (
        ["-c", _PACK_HOST_BOOTSTRAP, json.dumps(list(checkout_roots))] if checkout_roots
        else ["-m", _PACK_HOST_MODULE]
    )
    pack_host += ["--service", "--source-checkout", str(source_checkout),
                  "--support-root", str(discovery.parent)]
    return {"version": 1, "services": [
        {"name": "pack-host", "argv": pack_host,
            "env": {**host_env, "ASTRID_PACK_HOST_PYTHON": python}, "restart": "always",
            "ready": {"file": "generic-host.ready.json", "timeout_seconds": 300}},
        {"name": "chat", "argv": [bun, str(Path(__file__).parent / "chat" / "service.mjs")],
            "env": {**env, **chat_options, "ASTRID_ACP_CWD": str(chat_cwd),
                "ASTRID_ACP_COMMAND": os.environ.get("ASTRID_ACP_COMMAND") or default_agent_command,
                "PATH": os.pathsep.join((str(Path(python).parent), str(Path(bun).parent), os.environ.get("PATH", ""))),
                "ASTRID_ACP_LOCAL_MEDIA_ONLY": "1"}, "restart": "always",
            "ready": {"file": "chat.json", "timeout_seconds": 30}},
    ]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    declare = sub.add_parser("declare")
    declare.add_argument("--source-checkout", type=Path, required=True)
    declare.add_argument("--data-root", type=Path, required=True)
    declare.add_argument("--python")
    declare.add_argument("--bun")
    declare.add_argument("--chat-cwd", type=Path)
    host = sub.add_parser("pack-host")
    host.add_argument("--source-checkout", type=Path, required=True)
    host.add_argument("--support-root", type=Path, required=True)
    secure = sub.add_parser("secure-file")
    secure.add_argument("path", type=Path)
    args = parser.parse_args(argv)
    if args.command == "declare":
        print(json.dumps(service_declaration(source_checkout=args.source_checkout,
            data_root=args.data_root, python=args.python, bun=args.bun, chat_cwd=args.chat_cwd), indent=2))
        return 0
    if args.command == "secure-file":
        from runtime_protocol import platform

        platform.owner_only(args.path)
        return 0
    from astrid.core.execution.platform_helpers import configure_process_control
    from astrid.sdk.host_bootstrap import run_pack_host_foreground

    discovery = Path(os.environ["ASTRID_WORKSPACE_DISCOVERY"])
    if not discovery.is_absolute() or not args.source_checkout.is_absolute():
        parser.error("discovery and source checkout must be absolute")
    if discovery.parent != args.support_root:
        parser.error("support root must match the Runtime discovery directory")
    configure_process_control(args.support_root)
    value = json.loads(discovery.read_text(encoding="utf-8"))
    value["source_checkout"] = str(args.source_checkout)
    return run_pack_host_foreground(value)


if __name__ == "__main__":
    raise SystemExit(main())


def managed_runtime_lifecycle(*, action: str, source_checkout: Path, data_root: Path,
                              wait: bool = False) -> dict | None:
    """Route a managed Runtime launch through its installation owner."""
    from astrid.installer.runtime_lifecycle import managed_runtime_lifecycle as lifecycle

    return lifecycle(action=action, source_checkout=source_checkout, data_root=data_root, wait=wait)
