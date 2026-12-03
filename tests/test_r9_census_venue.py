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
