"""Pack-owned payload for the existing RunPod bootstrap/install transport.

Keep the shell in a Python module so the installed package ships it without
requiring checkout-level scripts or an additional package-data allow-list.
The source and GPU checks remain fail closed in the relocated pack helpers.
"""

SCRIPT = r'''#!/usr/bin/env bash
# On-pod bootstrap (once per pod). Run from the directory that holds the four
# uploaded source dirs: src/astrid-runtime src/runpod-lifecycle src/astrid-agent
# src/VibeComfy. The runpod SDK is installed from PyPI at the pin in the Agent lock
# (src/astrid-agent/requirements/runtime.lock), never from a source dir. Idempotent.
# Takes no auth input.
# Job budget: every job start and execute is one agent job record (cap 128); poll with `job poll` (GET state, no record).
set -euo pipefail

PY_VERSION="3.12.10"
VENV="${ASTRID_VENV:-/opt/astrid}"
AGENT_LOCK="src/astrid-agent/requirements/runtime.lock"
SRC_DIRS=(src/astrid-runtime src/runpod-lifecycle src/astrid-agent src/VibeComfy)
PACKAGES=(runpod astrid-runtime runpod-lifecycle astrid vibecomfy)
# Runtime and Agent execute from the persistent transported Git checkouts, which
# own their source-profile identity. Dependencies use disposable writable copies.
staged_uv_install() (
  local mode="$1" stage source
  shift
  # Keep the array nonempty: Bash 3.2 treats empty arrays as unset under -u.
  local -a install_args=(--python "$VENV")
  [ "$mode" != reinstall ] || install_args+=(--reinstall-package astrid)
  [ "$mode" != repair ] || install_args+=(--reinstall-package runpod-lifecycle)
  # Callers check our status, so errexit is disabled here. Check each fallible step.
  stage="$(mktemp -d "$BOOTSTRAP_ROOT/.install.XXXXXXXX")" || exit $?
  trap 'rm -rf "$stage"' EXIT
  tar --exclude=.git -cf - "$@" | tar -xf - -C "$stage" || exit $?
  chmod -R u+w "$stage" || exit $?
  for source in "$@"; do
    case "$source" in
      src/astrid-agent|src/astrid-runtime) install_args+=(-e "$(pwd)/$source") ;;
      *) install_args+=("$stage/$source") ;;
    esac
  done
  uv pip install "${install_args[@]}" || exit $?
)

source_install_current() {
  "$VENV/bin/python" -I -B - "$(pwd)/src/astrid-agent" "$(pwd)/src/astrid-runtime" <<'PY'
import importlib.util, pathlib, sys
agent, runtime = map(pathlib.Path, sys.argv[1:])
for name, root in (("astrid", agent), ("astrid_runtime_client", agent),
                   ("astrid_runtime", runtime), ("runtime_protocol", runtime)):
    expected = root / name / "__init__.py"
    spec = importlib.util.find_spec(name)
    if (spec is None or spec.origin != str(expected) or not expected.is_file()
            or list(spec.submodule_search_locations or ()) != [str(expected.parent)]):
        sys.exit(1)
PY
}

# The one runpod route: the SDK comes from PyPI at the Agent lock's pin (version, markers and
# hashes), the same lock file the local installer installs from. Nothing here names a version.
install_runpod_from_lock() {
  local req
  [ -f "$AGENT_LOCK" ] || { echo "pod_bootstrap: missing Agent lock $AGENT_LOCK" >&2; return 1; }
  req="$(mktemp "$BOOTSTRAP_ROOT/.runpod-req.XXXXXXXX")" || return $?
  # A lock entry is its "runpod==" line plus the continuation lines that carry its hashes.
  awk '/^runpod==/ { keep = 1 } keep { print } keep && !/\\$/ { keep = 0 }' "$AGENT_LOCK" > "$req"
  if ! grep -q '^runpod==' "$req"; then
    rm -f "$req"
    echo "pod_bootstrap: no runpod pin in $AGENT_LOCK" >&2
    return 1
  fi
  uv pip install --python "$VENV" -r "$req" || { rm -f "$req"; return 1; }
  rm -f "$req"
}

# Headless Runtime setup. The data root follows astrid_runtime/paths.py on Linux.
# One explicit pod data root (the pod-side run and the reset use the same one; without it the
# launcher falls back to /root/.astrid-data, which has no workspace).
DATA_ROOT="${ASTRID_RUNTIME_DATA_ROOT:-/root/astrid/runtime-data}"
export ASTRID_RUNTIME_DATA_ROOT="$DATA_ROOT"
SOURCE_MANIFEST="${ASTRID_RUNTIME_SOURCE_MANIFEST:-/root/astrid/source-manifest.json}"
export ASTRID_RUNTIME_SOURCE_MANIFEST="$SOURCE_MANIFEST"
# No pod Runtime takes the door port; the one Runtime picks its own port.
export ASTRID_RUNTIME_DOOR_PORT=0
# Warm-machine reset state (astrid.packs.runpod.pod_reset).
REALM_TEMPLATE=/root/astrid/realm-template
READY_MARKER=/root/astrid/ready.json
PREPARED_CONNECTION=/root/astrid/prepared-connection.json
REALM_ROOT="${ASTRID_REALM_ROOT:-/root/astrid/realm}"
BOOTSTRAP_ROOT="${ASTRID_BOOTSTRAP_ROOT:-/root/astrid/bootstrap}"
ENGINE_ROOT="${ASTRID_ENGINE_ROOT:-/root/astrid/engines/comfyui}"
# uv caches and managed Pythons live under the data root unless the caller set them.
export UV_CACHE_DIR="${UV_CACHE_DIR:-$DATA_ROOT/uv-cache}"
export UV_PYTHON_INSTALL_DIR="${UV_PYTHON_INSTALL_DIR:-$DATA_ROOT/uv-python}"

# Create a directory we own, or fail clearly. Never chown, never needs root.
ensure_dir() {
  if ! mkdir -p "$1" 2>/dev/null || [ ! -d "$1" ] || [ ! -w "$1" ]; then
    echo "pod_bootstrap: cannot create or write $1 as $(id -un); point the matching ASTRID_* variable at a path you own (this script does not chown)" >&2
    exit 1
  fi
}

for d in "${SRC_DIRS[@]}"; do
  [ -d "$d" ] || { echo "pod_bootstrap: missing source dir $d" >&2; exit 1; }
done

# Digest of the source trees (content + relative path), so the marker is per source set.
digest="$(
  for d in "${SRC_DIRS[@]}"; do
    find "$d" -type f -not -path '*/.git/*' -not -name '*.pyc' -not -path '*/__pycache__/*' -print0
  done | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -c1-16
)"
marker_dir="$BOOTSTRAP_ROOT/$digest"
marker="$marker_dir/ok"
ensure_dir "$BOOTSTRAP_ROOT"
ensure_dir "$DATA_ROOT"
ensure_dir "$(dirname "$REALM_ROOT")"

# Headless Runtime setup: a source profile plus a configured workspace. It never runs
# `astrid-runtime up`: the first pod_reset (after install) starts the one long-lived Runtime,
# takes the empty-realm template and writes the prepared connection each job then opens.
# Nothing on the pod needs the door port (17340).
setup_runtime() {
  local profile="$DATA_ROOT/runtime/source-profiles/astrid.json"
  local runtime_src agent_src
  runtime_src="$(cd src/astrid-runtime && pwd)"
  agent_src="$(cd src/astrid-agent && pwd)"
  mkdir -p "$(dirname "$profile")"
  if "$VENV/bin/python" - "$profile" "$runtime_src" "$agent_src" "$VENV" <<'PY'
import json, sys
path, runtime, agent, env = sys.argv[1:]
want = {"profile": "astrid", "runtime_checkout": runtime, "source_checkout": agent, "runtime_environment": env}
try:
    with open(path, encoding="utf-8") as fh:
        sys.exit(0 if json.load(fh) == want else 1)
except (OSError, ValueError):
    sys.exit(1)
PY
  then
    echo "pod_bootstrap: source profile already current ($profile)"
  else
    "$VENV/bin/python" - "$profile" "$runtime_src" "$agent_src" "$VENV" <<'PY'
import json, os, sys
path, runtime, agent, env = sys.argv[1:]
tmp = path + ".tmp"
fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w", encoding="utf-8") as fh:
    json.dump({"profile": "astrid", "runtime_checkout": runtime, "source_checkout": agent, "runtime_environment": env}, fh)
os.replace(tmp, path)
PY
    echo "pod_bootstrap: wrote source profile ($profile)"
  fi
  # The launcher's source manifest: the same identity, at one fixed path the pod-side run exports.
  cp "$profile" "$SOURCE_MANIFEST.tmp" && chmod 600 "$SOURCE_MANIFEST.tmp" && mv "$SOURCE_MANIFEST.tmp" "$SOURCE_MANIFEST"
  # Fail before workspace admission and, in pod_session, before engine downloads.
  # Use the same source-profile identity and producer-lock checks as the launcher.
  "$VENV/bin/python" src/astrid-agent/astrid/packs/runpod/pod_source_identity.py "$(cd src && pwd)" "$profile"
  if [ -e "$REALM_ROOT/realm.sqlite3" ]; then
    echo "pod_bootstrap: workspace already exists ($REALM_ROOT)"
  else
    mkdir -p "$(dirname "$REALM_ROOT")"
    "$VENV/bin/astrid-runtime" workspace create --data-root "$DATA_ROOT" --realm-root "$REALM_ROOT" --json
  fi
}

# The engine's FIX-RECEIPT-PROBE change lives in these two astrid modules. astrid is installed
# editable, bound to src/astrid-agent: a hand-copied file or
# any other drift would run the old probe with no warning. Compare the modules by sha256 and
# reinstall astrid only on a mismatch or a missing copy. Cheap enough to run on every bootstrap.
PROBE_MODULES=(engine_runner.py engine_runner_target.py)
verify_astrid_install() {
  local rel want got site
  site="$("$VENV/bin/python" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
  for rel in "${PROBE_MODULES[@]}"; do
    want="$(sha256sum "src/astrid-agent/astrid/core/generation/$rel" | cut -d' ' -f1)"
    got="$(sha256sum "$site/astrid/core/generation/$rel" 2>/dev/null | cut -d' ' -f1)" || got=""
    if [ "$want" != "$got" ]; then
      echo "pod_bootstrap: installed astrid differs from src/astrid-agent ($rel); reinstalling astrid"
      staged_uv_install reinstall src/astrid-agent || exit $?
      return 0
    fi
  done
  echo "pod_bootstrap: installed astrid matches src/astrid-agent"
}

# GPU sanity (bf16/fp16/fp32 GEMM) under the engine's own child env. Runs only when the engine venv
# already exists; a fresh claim has none yet, so it says so and skips. Fails closed (exit 2).
run_gpu_sanity() {
  local engine_venv="$ENGINE_ROOT/runtime/venv" py=python3
  if [ ! -x "$engine_venv/bin/python" ]; then
    echo "pod_bootstrap: gpu sanity skipped: no engine venv yet (it runs on a rerun, or inside the engine install)"
    return 0
  fi
  [ -x "$VENV/bin/python" ] && py="$VENV/bin/python"
  "$py" src/astrid-agent/astrid/packs/runpod/gpu_sanity.py --venv "$engine_venv" || {
    echo "pod_bootstrap: gpu sanity FAILED for $engine_venv" >&2
    exit 2
  }
}

# Engine install hook: engine_runner.install_engine runs this command (plus --venv <engine venv>) after the
# environment steps and before the model downloads, and aborts the install if it fails. Absolute path, so the
# install may run from any cwd. Export it in the shell that runs `astrid engines install`.
SANITY_PY="$VENV/bin/python"
[ -x "$SANITY_PY" ] || SANITY_PY=python3
export ASTRID_ENGINE_SANITY_CMD="$SANITY_PY $(cd src/astrid-agent && pwd)/astrid/packs/runpod/gpu_sanity.py"
echo "pod_bootstrap: for the engine install run: export ASTRID_ENGINE_SANITY_CMD='$ASTRID_ENGINE_SANITY_CMD'"

if [ -f "$marker" ]; then
  echo "pod_bootstrap: already done ($marker)"
  run_gpu_sanity
  if "$VENV/bin/python" -c 'import runpod_lifecycle' >/dev/null 2>&1; then
    if ! source_install_current; then
      staged_uv_install reinstall src/astrid-runtime src/astrid-agent || exit $?
    fi
    source_install_current || { echo "pod_bootstrap: Runtime/Agent imports differ from transported sources" >&2; exit 1; }
    verify_astrid_install
    setup_runtime
    exit 0
  fi
  echo "pod_bootstrap: runpod_lifecycle is missing or broken; repairing packages"
else
  # Fresh claim: no engine venv yet, so this says so and skips.
  run_gpu_sanity
fi

# uv is never fetched here (no piping a download into a shell): use the one on PATH or stop.
if ! command -v uv >/dev/null 2>&1; then
  echo "pod_bootstrap: uv not found on PATH. Install uv (https://docs.astral.sh/uv/getting-started/installation/) and rerun; this script does not download it." >&2
  exit 1
fi
ensure_dir "$UV_CACHE_DIR"
ensure_dir "$UV_PYTHON_INSTALL_DIR"
ensure_dir "$(dirname "$VENV")"

have_all() {
  [ -x "$VENV/bin/python" ] || return 1
  local installed
  installed="$(uv pip list --python "$VENV" --format freeze 2>/dev/null)" || return 1
  local p
  for p in "${PACKAGES[@]}"; do
    grep -qiE "^${p//-/[-_]}==" <<< "$installed" || return 1
  done
  "$VENV/bin/python" -c 'import runpod_lifecycle' >/dev/null 2>&1 || return 1
  source_install_current
}

if have_all; then
  echo "pod_bootstrap: $VENV already has the packages; skipping install"
else
  mode=fresh
  if [ -x "$VENV/bin/python" ] && ! "$VENV/bin/python" -c 'import runpod_lifecycle' >/dev/null 2>&1; then
    mode=repair
  fi
  if [ ! -x "$VENV/bin/python" ]; then
    uv python install "$PY_VERSION"
    uv venv --python "$PY_VERSION" "$VENV"
  fi
  install_runpod_from_lock || exit $?
  staged_uv_install "$mode" "${SRC_DIRS[@]}" || exit $?
fi

# pip in the venv. The engine install's helper runs `python3 -m pip` for its uv bootstrap, and a
# venv made by `uv venv` has no pip. This sits outside the if above, so a venv that already holds
# the packages gets it too. Avoid an installer invocation when pip is already present.
installed="$(uv pip list --python "$VENV" --format freeze 2>/dev/null || true)"
if ! grep -qiE '^pip==' <<< "$installed"; then
  uv pip install --python "$VENV" pip
fi
verify_astrid_install
source_install_current || { echo "pod_bootstrap: Runtime/Agent imports differ from transported sources" >&2; exit 1; }
"$VENV/bin/python" -c 'import runpod_lifecycle'

# New source bytes: the long-lived Runtime, its template and the prepared connection
# belong to the old sources. Stop it and drop them; the next pod_reset rebuilds all three.
rm -f "$READY_MARKER" "$PREPARED_CONNECTION"
"$VENV/bin/astrid-runtime" down --profile astrid --data-root "$DATA_ROOT" --json >/dev/null 2>&1 || true
rm -rf "$REALM_TEMPLATE"

setup_runtime

mkdir -p "$marker_dir"
date -u +%Y-%m-%dT%H:%M:%SZ > "$marker"
echo "pod_bootstrap: ok ($marker)"

# Keep the installed virtual environment on the pinned volume under the recipe and lock digests
# (SP-20). A later pod on the same volume restores it and skips the uv install below, so a first
# job on a used volume does not install the environment again. The marker is written last, so a
# pod that dies mid-publish leaves a record no restore will read. Nothing here runs without the
# caller's own volume root and key.
publish_environment() {
  local volume_dir part members root
  [ -n "${ASTRID_BOOTSTRAP_VOLUME_ROOT:-}" ] || return 0
  [ -n "${ASTRID_BOOTSTRAP_KEY:-}" ] || return 0
  volume_dir="$ASTRID_BOOTSTRAP_VOLUME_ROOT/$ASTRID_BOOTSTRAP_KEY"
  if [ -f "$volume_dir/ok" ]; then
    echo "pod_bootstrap: environment already on the volume ($volume_dir)"
    return 0
  fi
  # Absolute, space-free paths, kept in one word-split list: nothing here is a shell array,
  # so an empty one cannot trip `set -u` on the bash 3.2 this payload also targets.
  members=""
  for root in "$VENV" "${UV_PYTHON_INSTALL_DIR:-}"; do
    if [ -n "$root" ] && [ -e "$root" ]; then members="$members ${root#/}"; fi
  done
  if [ -z "$members" ]; then
    echo "pod_bootstrap: no environment to publish" >&2
    return 0
  fi
  if ! mkdir -p "$volume_dir" 2>/dev/null || [ ! -w "$volume_dir" ]; then
    echo "pod_bootstrap: cannot publish the environment to $volume_dir" >&2
    return 0
  fi
  part="$volume_dir/env.tar.part"
  rm -f "$part" "$volume_dir/env.tar" "$volume_dir/ok"
  # shellcheck disable=SC2086 # $members is the space-separated path list built above
  if tar -czf "$part" -C / $members && mv "$part" "$volume_dir/env.tar"; then
    date -u +%Y-%m-%dT%H:%M:%SZ > "$volume_dir/ok"
    echo "pod_bootstrap: environment published to the volume ($volume_dir)"
  else
    rm -f "$part"
    echo "pod_bootstrap: environment publish failed" >&2
  fi
}

publish_environment
'''
