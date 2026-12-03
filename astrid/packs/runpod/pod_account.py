"""Root-in-container setup for the dedicated RunPod workload account."""
from __future__ import annotations

import json
import os
import re
import tempfile
import shlex
import stat
import subprocess
from pathlib import Path

WORKER_UID = 41038
WORKER_GID = 41038
WORKER_NAME = "astrid-worker"
POD_ROOT = "/var/lib/astrid-worker"
VENV = POD_ROOT + "/venv"
# Siblings under root-owned /var/lib cannot be renamed by the worker. A
# container-lifetime store keeps paid allocation fences out of tmpfiles cleanup.
OWNERSHIP_ROOT = "/var/lib/astrid-runpod-worker-owners"
OWNER_RECORD = Path("/var/lib/astrid-runpod-owner.json")
LEGACY_OWNERS = "/tmp/astrid-runpod-worker-owners"


def worker_command(command: str) -> str:
    """Check identity before opening a workload executable, shell redirect or credential."""
    return (f'test "$(/usr/bin/id -u)" = {WORKER_UID} && '
            f'test "$(/usr/bin/id -g)" = {WORKER_GID} && '
            'test -z "${RUNPOD_API_KEY+x}" && '
            f'exec /bin/bash -c {shlex.quote(command)} "$0"')


def _owned_directory(path: Path) -> None:
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        pass
    else:
        os.chown(path, WORKER_UID, WORKER_GID, follow_symlinks=False)
    info = path.lstat()
    if not (stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
            and info.st_uid == WORKER_UID and info.st_gid == WORKER_GID):
        raise RuntimeError(f"existing owner, locks and fence require reconciliation at {path}")


def verify_owner_store(pod_id: str) -> None:
    directory = Path(OWNERSHIP_ROOT)
    info = directory.lstat()
    marker = OWNER_RECORD.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != WORKER_UID
            or info.st_gid != WORKER_GID or stat.S_IMODE(info.st_mode) != 0o700
            or not stat.S_ISREG(marker.st_mode) or marker.st_uid != 0
            or marker.st_nlink != 1 or marker.st_mode & 0o022 or marker.st_size > 4096):
        raise RuntimeError("physical worker owner store is unverified")
    if json.loads(OWNER_RECORD.read_bytes()) != [pod_id, info.st_dev, info.st_ino]:
        raise RuntimeError("physical worker owner store differs from allocation")


def _publish_owner_store(pod_id: str) -> None:
    directory = Path(OWNERSHIP_ROOT)
    directory.mkdir(mode=0o700)
    os.chown(directory, WORKER_UID, WORKER_GID)
    info = directory.stat()
    with tempfile.NamedTemporaryFile(dir=OWNER_RECORD.parent, mode="w") as stream:
        json.dump([pod_id, info.st_dev, info.st_ino], stream)
        stream.flush()
        os.fchmod(stream.fileno(), 0o644)
        os.fsync(stream.fileno())
        os.link(stream.name, OWNER_RECORD)
    parent = os.open(directory.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        os.fsync(parent)
    finally:
        os.close(parent)


def provision(installer: Path, pod_id: str) -> None:
    """Run once at image startup before opening the pod transport."""
    import grp
    import pwd

    if os.geteuid() != 0:
        raise RuntimeError("RunPod account provisioning requires image startup as root")
    # Legacy owners did not retain descendant custody. The new account must
    # never create a second authoritative lock or recreate a fence by copying.
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", pod_id):
        raise RuntimeError("invalid allocation identity")
    for legacy in (Path("/root/astrid"), Path(LEGACY_OWNERS)):
        try:
            legacy.lstat()
        except FileNotFoundError:
            continue
        raise RuntimeError("legacy RunPod workspace present; closure not proven")
    fresh = not any(os.path.lexists(path) for path in (POD_ROOT, OWNERSHIP_ROOT, OWNER_RECORD))
    if not fresh:
        verify_owner_store(pod_id)
    if not installer.is_absolute():
        raise RuntimeError("expected an absolute path to the image-owned Runtime installer")
    for item in (installer, *installer.parents):
        info = item.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid or info.st_mode & 0o022:
            raise RuntimeError(f"untrusted Runtime installer path: {item}")
    try:
        group = grp.getgrnam(WORKER_NAME)
    except KeyError:
        subprocess.run(["/usr/sbin/groupadd", "--gid", str(WORKER_GID), WORKER_NAME], check=True)
        group = grp.getgrnam(WORKER_NAME)
    if group.gr_gid != WORKER_GID:
        raise RuntimeError("existing RunPod group identity differs from the image profile")
    try:
        user = pwd.getpwnam(WORKER_NAME)
    except KeyError:
        subprocess.run(["/usr/sbin/useradd", "--uid", str(WORKER_UID), "--gid", str(WORKER_GID),
                        "--home-dir", POD_ROOT, "--no-create-home", "--shell", "/usr/sbin/nologin",
                        WORKER_NAME], check=True)
        user = pwd.getpwnam(WORKER_NAME)
    if (user.pw_uid, user.pw_gid, user.pw_dir) != (WORKER_UID, WORKER_GID, POD_ROOT):
        raise RuntimeError("existing RunPod account identity differs from the image profile")
    subprocess.run([str(installer), "--uid", str(WORKER_UID)], check=True,
                   env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root"}, cwd="/")
    _owned_directory(Path(POD_ROOT))
    if fresh:
        _publish_owner_store(pod_id)
    verify_owner_store(pod_id)


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-installer", required=True, type=Path)
    parser.add_argument("--pod-id", required=True)
    args = parser.parse_args()
    provision(args.runtime_installer, args.pod_id)
