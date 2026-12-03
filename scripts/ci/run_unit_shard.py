"""Keep both halves of the selected shard, including their duration records."""

import json
import os
import subprocess
import sys
from pathlib import Path


def main():
    durations = Path("tests/.test_durations")
    selected = Path(os.environ["ASTRID_CUSTODY_SHARD"])
    pytest = [*sys.argv[2:], "--store-durations", "--clean-durations"]
    ordinary = subprocess.run([
        *pytest, "--splits", "8", "--group", sys.argv[1],
        "--durations-path", str(durations), "-p", "scripts.ci.custody_shard",
    ])
    if not selected.exists():
        raise RuntimeError("Shard collection did not produce a custody case list")
    partition = json.loads(selected.read_text())
    nodeids = partition["custody"]
    if not nodeids:
        return ordinary.returncode
    custody_times = selected.with_name("custody-durations.json")
    custody = subprocess.run([
        "scripts/ci/with-delegated-cgroup.sh", *pytest,
        "--durations-path", str(custody_times), *nodeids,
    ])
    if custody_times.exists():
        measured = json.loads(durations.read_text())
        measured.update(json.loads(custody_times.read_text()))
        durations.write_text(json.dumps(measured, sort_keys=True, indent=4) + "\n")
    if ordinary.returncode == 5 and partition["ordinary"] == 0:
        return custody.returncode
    return ordinary.returncode or custody.returncode


if __name__ == "__main__":
    sys.exit(main())
