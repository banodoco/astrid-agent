#!/usr/bin/env bash
# Run just this command inside an isolated, runner-owned cgroup v2 subtree.
set -euo pipefail
read -r mount fsroot < <(findmnt --raw --noheadings --types cgroup2 --output TARGET,FSROOT)
[[ $fsroot == / ]]
[[ $(stat --file-system --format=%T "$mount") == cgroup2fs ]]
cg=$(sudo -n mktemp -d "$mount/astrid-custody.XXXXXXXX")
cleanup() {
    # Reap any leftover workloads only in this invocation's private subtree.
    # Tests have finished by this point and keep their original exit status.
    printf '1\n' | sudo -n tee "$cg/cgroup.kill" >/dev/null
    for _ in {1..100}; do
        if grep -qx 'populated 0' "$cg/cgroup.events"; then break; fi
        sleep 0.05
    done
    grep -qx 'populated 0' "$cg/cgroup.events"
    sudo -n find "$cg" -depth -type d -exec rmdir -- {} +
}
trap cleanup EXIT
sudo -n chown "$(id -u):$(id -g)" "$cg" "$cg/cgroup.procs" "$cg/cgroup.threads" "$cg/cgroup.subtree_control"
# The existing shell remains outside for cleanup. Initial migration crosses
# a root-owned common ancestor and therefore requires a privileged writer.
bash -euc '
    cg=$1
    relative=$2
    shift 2
    printf "%s\n" "$$" | sudo -n tee "$cg/cgroup.procs" >/dev/null
    grep -Fxq "0::$relative" /proc/self/cgroup
    echo "Custody pytest delegated to $cg as uid $(id -u)"
    exec "$@"
' _ "$cg" "${cg#"$mount"}" "$@"
