#!/usr/bin/env bash
# CC-14 CPU proof lane. Never resets an existing environment.
set -euo pipefail
checkout=$(pwd -P)
proof_env="$checkout.env"
python="$proof_env/venv/bin/python"
mode=${1:-run}
if [ "$#" -gt 0 ]; then shift; fi
if [ "$mode" = setup ]; then
  if [ ! -e "$proof_env" ]; then bash scripts/worker-env/agent-setup.sh; fi
  test -x "$python" || { echo "ENV: existing environment is incomplete; repair it without reset" >&2; exit 3; }
  engine="$proof_env/comfyui"
  revision=$("$python" -c 'import json; print(json.load(open("astrid/packs/h3_av/testkit/engine.json"))["comfyui"]["revision"])')
  if [ ! -e "$engine" ]; then
    git init -q "$engine"
    git -C "$engine" fetch -q --depth=1 https://github.com/Comfy-Org/ComfyUI.git "$revision"
    git -C "$engine" checkout -q --detach FETCH_HEAD
  fi
  test "$(git -C "$engine" rev-parse HEAD)" = "$revision" || { echo "ENV: existing ComfyUI differs from CPU proof pin" >&2; exit 3; }
  "$python" -m pip install --disable-pip-version-check 'torch==2.10.0+cpu' 'torchvision==0.25.0+cpu' --index-url https://download.pytorch.org/whl/cpu
  mapfile -t packages < <("$python" -c 'import json; p=json.load(open("astrid/packs/h3_av/testkit/engine.json"))["packages"]; print("\n".join(k+"=="+v for k,v in p.items() if k not in ("torch", "torchvision")))')
  "$python" -m pip install --disable-pip-version-check "${packages[@]}"
  exit
fi
[ "$mode" = run ] || { echo 'usage: h3-engine-deps.sh setup | run [pytest selectors/options]' >&2; exit 2; }
test -x "$python" || { echo 'ENV: run h3-engine-deps.sh setup once first' >&2; exit 3; }
if [ "$#" -eq 0 ]; then set -- tests/packs/h3_av/test_pack_testkit.py; fi
exec env -i PATH="$proof_env/venv/bin:$(cat "$proof_env/uv-dir"):/usr/local/bin:/usr/bin:/bin" \
  HOME="$proof_env/home" TMPDIR="$proof_env/tmp" XDG_CACHE_HOME="$proof_env/cache" LANG=C.UTF-8 \
  PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1 CUDA_VISIBLE_DEVICES='' \
  PYTHONPATH="$proof_env/vibecomfy" ASTRID_RUNTIME_CHECKOUT="$proof_env/runtime" \
  ASTRID_VIBECOMFY_CHECKOUT="$proof_env/vibecomfy" ASTRID_TEST_LIFECYCLE_CHECKOUT="$proof_env/lifecycle" \
  ASTRID_H3_TESTKIT_ENGINE="$proof_env/comfyui" PYTEST_ADDOPTS="${PYTEST_ADDOPTS:-}" \
  "$python" -m pytest -p no:cacheprovider -o addopts='' -m engine_deps \
  --basetemp="$proof_env/basetemp/h3-$(date +%s%N)" "$@"
