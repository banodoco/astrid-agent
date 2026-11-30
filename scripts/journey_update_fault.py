"""candidate-Q-12 Linux fault prototype. Not wired into the journey or qualified.

Only the harness's systemd drop-in and private artifacts are written. Native
connect rejection consults the product journal on every call, never a watcher.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import time


DROPIN = "astrid-update-.service.d/90-worker-fault.conf"


def _command(argv):
    return subprocess.run(argv, check=True, text=True, capture_output=True, timeout=60)


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _path(path):
    path = Path(path).absolute()
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path)) or ".." in path.parts:
        raise ValueError("Prototype requires simple absolute paths (no spaces, colon, or specifiers).")
    return path


def build_library(artifacts: Path, config: dict, *, run=_command) -> Path:
    """Compile the actual syscall interposer; tests may supply a fake cgroup file."""
    names = {"CURRENT": "current", "JOURNAL": "journal", "OLD": "old",
             "CGROUP": "cgroup", "ARMED": "armed", "LOG": "log",
             "PORT": "port", "EXPIRES": "expires"}
    header = artifacts / "worker-fault-config.h"
    header.write_text("".join(f"#define FAULT_{name} {json.dumps(config[key])}\n"
                              for name, key in names.items()), encoding="ascii")
    library = artifacts / "worker-fault-connect.so"
    run(["gcc", "-std=c11", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
         "-include", str(header), str(Path(__file__).with_name("journey_update_fault_connect.c")),
         "-o", str(library), "-ldl"])
    return library


class WorkerDoorFault:
    """One disposable user manager, one update, no simultaneous update requests.

    The caller owns SIGTERM handling and a workflow `always()` cleanup step.
    SIGKILL cannot run finally; the native lease also bounds that case.
    """

    def __init__(self, artifacts, plan, *, run=_command):
        self.artifacts, self.plan, self.run = Path(artifacts), plan, run
        self.state = "prepared"

    @classmethod
    def prepare(cls, root, unit_config, artifacts, *, served_release, ttl=3600, run=_command,
                now=lambda: time.clock_gettime(time.CLOCK_BOOTTIME)):
        root, unit_config, artifacts = map(_path, (root, unit_config, artifacts))
        if not 1 <= ttl <= 7200:
            raise ValueError("Fault lease must be between one second and two hours.")
        if os.environ.get("LD_PRELOAD"):
            raise ValueError("An ambient preload would make attribution ambiguous.")
        old = (root / "current").read_text(encoding="ascii").strip()
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", old):
            raise ValueError("Invalid baseline current pointer.")
        version = _read(root / "versions" / old / "version.json")
        if (type(served_release) is not int or served_release < 1
                or version.get("identity") != {"release": served_release, "managed_by": None}
                or Path(version["root"]) != root / "versions" / old):
            raise ValueError("Admit an installed, direct served-release baseline before preparing the fault.")
        env = version["env"]
        port = int(env["ASTRID_RUNTIME_DOOR_PORT"])
        if not 1 <= port <= 65535 or "LD_PRELOAD" in env:
            raise ValueError("The served install must have a fixed healthy door port and no saved preload.")
        marker = _read(root / "install.json")
        if marker.get("update_job", {}).get("state") in {"accepted", "launching", "active"}:
            raise ValueError("An update is already in progress.")
        dropin = unit_config / DROPIN
        if dropin.parent.exists() or dropin.parent.is_symlink():
            raise FileExistsError("The prototype requires its own previously absent drop-in directory.")
        artifacts.mkdir(mode=0o700, parents=True, exist_ok=False)
        config = {"current": str(root / "current"), "journal": str(root / "update-transaction.json"),
                  "old": old, "cgroup": "/proc/self/cgroup", "armed": str(artifacts / "armed"),
                  "log": str(artifacts / "reject.log"), "port": port, "expires": int(now()) + ttl}
        library = build_library(artifacts, config, run=run)
        plan = {"format": "update-worker-door-fault/v1", "config": config, "dropin": str(dropin),
                "content": f'[Service]\nEnvironment="LD_PRELOAD={library}"\n'}
        (artifacts / "fault-plan.json").write_text(json.dumps(plan, indent=2) + "\n", encoding="ascii")
        return cls(artifacts, plan, run=run)

    def arm(self):
        if self.state != "prepared":
            raise RuntimeError("Fault can be armed only once.")
        config = self.plan["config"]
        if (Path(config["current"]).read_text(encoding="ascii").strip() != config["old"]
                or time.clock_gettime(time.CLOCK_BOOTTIME) >= config["expires"]):
            raise RuntimeError("Baseline changed or fault lease expired before arm.")
        path = Path(self.plan["dropin"])
        # Directory ownership is exclusive: never adopt somebody else's file.
        path.parent.mkdir(mode=0o700, parents=False, exist_ok=False)
        self.state = "arming"
        try:
            path.write_text(self.plan["content"], encoding="ascii")
            Path(self.plan["config"]["armed"]).touch(mode=0o600, exist_ok=False)
            self.run(["systemctl", "--user", "daemon-reload"])
            self.state = "armed"
        except BaseException:
            self.cleanup()
            raise
        return self

    def cleanup(self):
        # Disable already loaded libraries first; no daemon-reload can change
        # the inherited environment of a live worker. Idempotent crash recovery.
        Path(self.plan["config"]["armed"]).unlink(missing_ok=True)
        self.state = "inert"
        path = Path(self.plan["dropin"])
        if path.is_symlink():
            raise RuntimeError("Refusing to remove a replaced fault drop-in.")
        if path.exists():
            if path.read_text(encoding="ascii") != self.plan["content"]:
                raise RuntimeError("Refusing to remove a changed fault drop-in.")
            path.unlink()
        if path.parent.exists():
            path.parent.rmdir()  # unexpected files are a cleanup failure
        self.run(["systemctl", "--user", "daemon-reload"])
        self.state = "clean"

    def __enter__(self):
        return self.arm()

    def __exit__(self, *_):
        self.cleanup()



@contextmanager
def unwind_on_sigterm():
    """Turn SIGTERM into an exception so armed context managers unwind."""
    previous = signal.getsignal(signal.SIGTERM)

    def terminate(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminate)
    try:
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def cleanup_persisted(artifacts: Path, *, run=_command):
    """Independent workflow cleanup, including when prepare never completed."""
    artifacts = _path(artifacts)
    plan = artifacts / "fault-plan.json"
    if not plan.exists():
        if artifacts.exists():
            raise RuntimeError("Fault artifacts exist without a persisted plan")
        return False
    fault = WorkerDoorFault(artifacts, _read(plan), run=run)
    fault.cleanup()
    if Path(fault.plan["config"]["armed"]).exists() or Path(fault.plan["dropin"]).exists():
        raise RuntimeError("Fault remains armed after cleanup")
    return True

def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    prepare = sub.add_parser("prepare")
    prepare.add_argument("--root", required=True, type=Path)
    prepare.add_argument("--unit-config", required=True, type=Path)
    prepare.add_argument("--artifacts", required=True, type=Path)
    prepare.add_argument("--ttl", type=int, default=3600)
    prepare.add_argument("--served-release", type=int, required=True)
    for name in ("arm", "cleanup"):
        sub.add_parser(name).add_argument("--artifacts", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "prepare":
        fault = WorkerDoorFault.prepare(args.root, args.unit_config, args.artifacts, served_release=args.served_release, ttl=args.ttl)
    elif args.command == "cleanup":
        cleaned = cleanup_persisted(args.artifacts)
        print(json.dumps({"state": "clean" if cleaned else "not-prepared", "artifacts": str(args.artifacts)}))
        return 0
    else:
        fault = WorkerDoorFault(args.artifacts, _read(args.artifacts / "fault-plan.json"))
        fault.arm()
    print(json.dumps({"state": fault.state, "artifacts": str(fault.artifacts)}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
