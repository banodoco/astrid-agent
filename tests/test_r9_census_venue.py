"""Read-only inventory of the ordinary hosted runner's containment facilities."""
import json
import os
from pathlib import Path
import subprocess


def test_runner_census_venue():
    mount = Path("/sys/fs/cgroup")
    unified = [line[3:] for line in Path("/proc/self/cgroup").read_text().splitlines() if line.startswith("0::")]
    current = mount / unified[0].lstrip("/") if len(unified) == 1 else None
    env = {"unified": bool(unified), "root_uid": os.geteuid() == 0,
           "user_bus": bool(os.environ.get("DBUS_SESSION_BUS_ADDRESS"))}
    if current is not None:
        env.update(leaf_exists=current.is_dir(), can_create_leaf=os.access(current, os.W_OK),
                   parent_migration=os.access(current / "cgroup.procs", os.W_OK),
                   freeze=(current / "cgroup.freeze").exists(), kill=(current / "cgroup.kill").exists())
    result = subprocess.run(["unshare", "--user", "--map-root-user", "--pid", "--fork", "--mount-proc", "true"],
                            capture_output=True, timeout=5)
    env["unprivileged_private_pid_proc"] = result.returncode == 0
    print(json.dumps(env, sort_keys=True))


def _probe_subreaper():
    import ctypes
    import errno

    enabled = ctypes.c_int()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(36, 1, 0, 0, 0) or libc.prctl(37, ctypes.byref(enabled), 0, 0, 0):
        return {"set_get_errno": ctypes.get_errno()}
    reader, writer = os.pipe()
    child = os.fork()
    if child == 0:
        os.close(writer)
        if os.fork() == 0:
            os.read(reader, 1)
            os._exit(0)
        os._exit(0)
    os.close(reader)
    direct_status = os.waitpid(child, 0)[1]
    os.close(writer)
    adopted, adopted_status = os.waitpid(-1, 0)
    try:
        os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOHANG)
    except ChildProcessError as exc:
        drained = exc.errno == errno.ECHILD
    else:
        drained = False
    return {"subreaper_enabled": enabled.value == 1, "direct_clean": direct_status == 0,
            "adopted_clean": adopted != child and adopted_status == 0, "drained": drained}


def test_runner_subreaper():
    import sys
    result = subprocess.run([sys.executable, __file__], capture_output=True, text=True, timeout=8)
    assert result.returncode == 0, result.stderr
    print(result.stdout.strip())


if __name__ == "__main__":
    print(json.dumps(_probe_subreaper(), sort_keys=True))
