#!/usr/bin/env bash
# WIP (Release 18 paused 13 Dec 2026): MS3, one H3 job through Astrid's Modal provider (Plan 133 M3-M7).
# Steps 0-3 ran live and worked. Step 4 FAILED on 6e9956a2 (see the note there). Steps 5-8 have not run yet.
# Needs MODAL_TOKEN_ID / MODAL_TOKEN_SECRET (never MODAL_PROXY_TOKEN). Run from a scratch dir.
set -euo pipefail
SHA=${SHA:-6e9956a2acc1234bb05a5fa377fe2262860f897e}   # release/18/plan-133 with M7; needs the fix in step 4
WORK=${WORK:-$PWD/ms3}; mkdir -p "$WORK"; cd "$WORK"

# 0. Environment setup (what this cloud session needed)
#    python3 -m venv venv && venv/bin/pip install -e "<agent>[dev]"   # pulls modal[api-proxy-support]==1.7.0 (proxy needs python-socks)
#    astrid-runtime at runtime.lock.json source_commit, --no-deps (machine.py imports runtime_protocol):
#      git init rt && git -C rt fetch --depth=1 https://github.com/banodoco/astrid-runtime <commit> && git -C rt checkout FETCH_HEAD
#      venv/bin/pip install --no-deps ./rt ./rt/packages/python
[ -d agent ] || git clone -q https://github.com/banodoco/astrid-agent agent
git -C agent fetch -q origin "$SHA" && git -C agent checkout -q --detach "$SHA"
[ -x venv/bin/python ] || python3 -m venv venv
venv/bin/pip install -q -e "agent[dev]"
RT=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["source_commit"])' agent/runtime.lock.json)
[ -d rt ] || { git init -q rt && git -C rt fetch -q --depth=1 https://github.com/banodoco/astrid-runtime "$RT" && git -C rt checkout -q --detach FETCH_HEAD; }
venv/bin/pip install -q --no-deps ./rt ./rt/packages/python
MODAL=venv/bin/modal

# 1. Weights: Volume astrid-r18-h3av-weights already holds all six files, including the Pika LoRA
#    (3,912,311,400 bytes, sha256 dfe46d97...). On a fresh account: scripts/modal_smoke/h3_av_smoke.py::download,
#    then the Pika CPU download (see the MS3 report).

# 2. Deploy M7's worker (~5 min the first time; layers cached afterwards). min_containers 0: nothing stays up.
(cd agent && ../$MODAL deploy -e main astrid/packs/cloud_tools/modal_worker.py)

# 3. Go/no-go and image_id. Expect run_job: timeout 600, retries 0, [("L40S", 1)].
IMAGE=$(cd agent && ../venv/bin/python - <<'PY'
import modal
i = modal.Function.from_name("astrid-cloud-tools", "run_job", environment_name="main").info(refresh=True)
assert i.timeout == 600 and i.max_retries in (None, 0) and i.gpus == [("L40S", 1)], (i.timeout, i.max_retries, i.gpus)
print(i.image_info.image_id)
PY
)
echo "image_id $IMAGE"

# 4. CPU check (check_job). FAILED on 6e9956a2: the container crash-loops on import, with
#    FileNotFoundError /root/pyproject.toml (astrid/version.py). The cause: add_local_python_source("astrid")
#    ships only *.py (modal 1.7.0 default ignore=NON_PYTHON_FILES).
#    Fix needed in modal_worker.worker_image(): add_local_python_source("astrid", ignore=[]) (or add_local_dir)
#    plus add_local_file("pyproject.toml", "/root/pyproject.toml").
#    Caution: check.remote() hangs on a crash-looping function, so always use a client timeout.
#    TODO: once fixed, call check_job with native_h3_continuation/source.json and expect {"checked": true, "problems": []}.

# 5. TODO pin (scratch only): image_id=$IMAGE, cache_volume astrid-r18-h3av-weights, max_run_seconds 600,
#    prices 800/150000/20000/10000 (ceiling USD 0.66).
# 6. TODO: astrid projects create ms3-modal; dry-run quote (--placement modal --dry-run --json) gives
#    provider_binding and request_sha256; approve with modal_worker.PaidCallIssuer (30 min, max USD 1).
# 7. TODO: GenerationFacade().video(entry="h3", request=ms3-request.json, project="ms3-modal",
#    placement={"kind":"modal","engine":"comfyui","approval_ref":...}, wait=True), under timeout 900,
#    with the dead-man `sleep 840; modal app stop astrid-cloud-tools -e main -y`.

# 8. Teardown (always)
$MODAL app stop astrid-cloud-tools -e main -y || true
$MODAL app list -e main
$MODAL container list
