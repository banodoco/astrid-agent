<!-- Copy of astrid-dev plans/133-modal-execution/evidence/ms3-live-run-spec.md (portable-generation lane, astrid-dev PR #4629 / #4632), for workers without astrid-dev access. The astrid-dev file is the record. -->

# MS3: one live H3 run through the Plan 133 Modal provider (spec)

Source read: astrid-agent `release/18/plan-133` at `53f9bb7bd97e8a3169063f26c10429e544a4a3f2` (M1, M2 and M3 joined), smoke branch `modal-smoke/r18` at `a5b7c4d6b`, astrid-dev main at `d62571127` (plans/133 and plans/34). The pinned SDK `modal==1.7.0` was installed only in a throwaway venv to read its source. No provider was called.

Plan 34 `tasks.md` has rows MS1 and MS2 but no MS3 row yet. The row below is a proposal, and the Lead has to record it before anyone runs it.

---

## 0. Verdict

**M3 as it stands cannot run one H3 job end to end on Modal.** M3 is the client half: it registers the machine, admits the job, checks the price and the approval, resolves the pinned function, and handles spawn, poll, cancel and fetch. Nothing in the bundle can run on Modal, and the job document it sends carries no input bytes. These are the gaps, all checked in the code:

| # | Gap | Evidence |
|---|---|---|
| B1 | **No deployable worker app.** No file defines `modal.App("astrid-cloud-tools")` or an `@app.function` named `run_job`. The only `import modal` in the tree is the client lazy import. | `grep -rn "modal.App\|@app.function"` finds nothing. `transport.py:216` |
| B2 | **The M2 "worker" is not a Modal function.** `worker.py:193 run_job(paths, work)` is a local helper that takes a `JobPaths` and a callable and publishes the staging dir. It has no `payload: bytes -> bytes` entry. `worker-manifest.json` lists only `transfer.py` and `worker.py`. It has no image recipe, no ComfyUI, torch, ffmpeg, Astrid or H3 pack. | `worker.py:178-215`, `worker-manifest.json` |
| B3 | **No image, GPU or price.** The pin ships `image_id`, `usd_micros_per_second`, `setup_usd_micros`, `storage_usd_micros` and `transfer_usd_micros` as `None`. Nothing names a GPU type. | `machine.py:42-53`; `test_submit.py:347-355` asserts they stay unset |
| B4 | **Input files are never shipped.** `_Driver.submit` sends `job.worker_document()` as is. That document has `"inputs": {}` and `admission.file_sha256: {}`, and its own docstring says "Transports fill in the public inputs ... and remap file inputs to worker paths". RunPod does this (`packs/runpod/machine.py:877-915`). Modal M3 does not: `test_submit.py:230` asserts `uploads == []`. The worker would get the H3 `workflow.py`, `workflow.vibe.json`, `source.json` and `entry_inputs` only by digest. | `machine.py:216-220`; `core/execution/machine_run.py:144-191` |
| B5 | **Nothing produces the result document.** `_publish` expects `astrid.cloud_tools.result/v1`: a `manifest` with `outputs[{path, content_hash, bytes}]` and base64 `outputs`. No worker code builds it, and none builds the `vibecomfy.run` manifest that the host import expects after `fetch`. | `machine.py:151-181` |
| B6 | **H3 weights and nodes.** The pin names Volume `astrid-model-cache`, not `astrid-r18-h3av-weights`. Astrid's source-free H3 graph needs the Pika turbo LoRA `loras/pika_h3_flex_turbo_8step_hd_ref2va.safetensors` (about 3.9 GB, `h3_av/shared/generation.py:523,918`; `runpod/models.lock.json`), which is **not** in the smoke Volume (it holds the `fl2v_turbo_8step` LoRA). The graph also needs custom nodes ComfyUI-H3-Motion-Context-MultiRef `361624fb` and VideoHelperSuite `4ee72c06` (`generation.py:235`). The smoke image has no custom nodes. Condition 2 (a pre-GPU `/object_info` check) does not exist anywhere. | `machine.py:47`, smoke `h3_av_smoke.py:38-44`, `README.md:100-102` |
| B7 | **No product path issues a paid approval.** `PaidCallApproval.read` reads `<runtime data root>/machine-attempts/<ref>.approval.json` and `<binding>.account.json`. Only the test double `OfflineApprover` (`tests/core/generation/test_placement_refused.py:45-76`) writes them. The CLI cannot pass `approval_ref` either: `--placement modal` becomes `{"kind": "modal"}` (`placement.py:161-173`), so the paid run must go through the Python SDK facade. | `placement.py:306-382`; `sdk/generation.py:566-595` |
| B8 | **"Ephemeral app" conflicts with the M3 design.** `resolve()` uses `Function.from_name(app, fn, environment_name=...)`, which finds only a **deployed** app. An ephemeral `modal run` app cannot be addressed. Plan D1 ("operator-deployed, pinned worker") and condition 8 ("`modal run` or ephemeral apps only") contradict each other. M6 owns that conflict. | `transport.py:264-296`; plans/133 `inputs.md` D1 and condition 8 |
| B9 | **The 10-minute timeout is not sent to Modal.** `CallRequest.timeout_seconds` is set (`machine.py:219`) but `spawn(request.payload)` ignores it (`transport.py:301`). The only real limit is the deployed function's `timeout=`. `resolve()` does not check it, nor `max_retries`, `gpus`, the Volume mount or `min_containers`, although `Function.info()` exposes timeout, retries and GPUs in SDK 1.7.0. | `transport.py:273` |

The order the plan intends is: an M5-class deployable worker that rebuilds the approved bundle (B1, B2, B4, B5), a pinned image with H3 nodes and weights (B3, B6), and a host-side approval issuer (B7). Until those land, the Lead has two choices:

* **Option A (recommended): move MS3 after M5.** Run it as written in section 2A once B1 to B7 are closed.
* **Option B: run MS3-T now ("transport only", section 2B).** This exercises the live Modal behaviour of M3's real code: `ModalTransport.resolve`, the image and volume checks, `spawn`, `status` through `get(timeout=0)`, `fetch`, and `_publish` with hash verification. The GPU side is a throwaway, uncommitted worker that runs the MS1 smoke graph. It stays outside the pack, so plan.md's "never compile an alternate H3 graph in this pack" still holds. It costs about USD 0.2 and proves the SDK assumptions that the intercepted stub could not (section 4). It is **not** "imported through the provider": nothing reaches a project. Claims left: inputs shipping, the worker, host import, and the approval issuer.

---

## 1. Operator preparation (shared by A and B)

### 1.1 Environment

* Use an astrid-agent checkout at `53f9bb7bd` (or later), in a **scratch worktree**. For option A the pin edit changes the pack digest; do not commit it, and the release owner records the real pin.
* Install `pip install -e ".[dev]"`. It pins `modal[api-proxy-support]==1.7.0` (`pyproject.toml:83`), and the extra is needed behind the session proxy (condition 1).
* Use the Modal tokens in `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET` only. Never use `MODAL_PROXY_TOKEN`. For option A, also put them in Astrid's shared `astrid.env` so that the Runtime host process sees them (`docs/SKILL.md` step 2).
* Check the environment name: `modal environment list`. The pin uses environment `main`. The Volume and the app must both be in it: `modal volume list -e main` must show `astrid-r18-h3av-weights`. If the workspace default environment is not `main`, set the pin `environment` to the one that holds the Volume.

### 1.2 Volume mapping

* MS1's Volume `astrid-r18-h3av-weights` (53.5 GB, kept by the owner) becomes the pin's `cache_volume`. M3's default `astrid-model-cache` is just a name, and `resolve()` only checks that it exists (`transport.py:288-295`). Pin `"cache_volume": "astrid-r18-h3av-weights"`. Do not create `astrid-model-cache`.
* The layout is the smoke layout: the Volume is mounted at `/models` and holds `diffusion_models/…`, `text_encoders/…`, `vae/…` and `loras/…` (`h3_av_smoke.py:38-47`). ComfyUI is started with `--models-directory /models`.
* For option A only: add `loras/pika_h3_flex_turbo_8step_hd_ref2va.safetensors` (repository `Pika-Labs/Pika-H3-Flex-Turbo-LoRA`, revision `dcacd93a…`, 3 912 311 400 bytes, sha256 `dfe46d97…`). Add it with a **CPU-only** download function, never on a GPU (condition 3). Alternatively, set `settings.turbo` off, which raises the step count and the cost.

### 1.3 Price card and the USD 5 cap

Modal per-second rates: L40S GPU USD 0.000553/s (the figure supplied for MS1). CPU is USD 0.0000131 per physical core per second and memory is USD 0.00000222 per GiB per second. **Recheck all three on modal.com/pricing on the day; no budget.py exists for Modal on either branch.** The worker shape is MS1's: `gpu="L40S", cpu=8, memory=65536` (`h3_av_smoke.py:126-127`).

```
per second = 553 + 8 x 13.1 + 64 x 2.22 = 553 + 104.8 + 142.1 = 799.9 micro-USD/s  -> pin 800 (int, rounded up)
compute    = ceil(800 x max_run_seconds 600)      = 480 000
setup      = startup_timeout 180 s x 800          = 144 000 -> pin 150 000   (image pull + boot, billed outside `timeout`)
storage    = Volume, free at today's rates (owner, 13 Dec) -> reserve 20 000
transfer   = one MP4 of a few MB, no egress line on MS1    -> reserve 10 000
conservative_ceiling (machine.py:84-94)          = 660 000 micro-USD = USD 0.66
```

These are the pin values to record (`machine.py:42-53`), for A (or passed in a dict for B):

```python
DEPLOYMENT = MappingProxyType({
    "app": "astrid-cloud-tools", "environment": "main", "function": "run_job",
    "image_id": "<im-… read in 1.4>", "cache_volume": "astrid-r18-h3av-weights",
    "max_run_seconds": 600,
    "usd_micros_per_second": 800, "setup_usd_micros": 150000,
    "storage_usd_micros": 20000, "transfer_usd_micros": 10000,
})
```

* **Per-call approval (option A):** `max_usd_micros` is 1 000 000 (USD 1). The components are compute 480 000, setup 150 000, storage 20 000 and transfer 10 000. Their sum, 660 000, must be no more than `max_usd_micros` (`placement.py:377-382`), and so must the ceiling (`machine.py:207-211`).
* **Row cap:** USD 5 for everything MS3 spends, including the image build, a failed attempt and idle time. Stop and report as soon as the billing report shows USD 4, and allow **at most 2 GPU attempts**. Two worst-case calls come to USD 1.32, which leaves room for the image build.
* MS1's measured cost was USD 0.14 for one 3 s 608x352 clip (about 175 s billed). Expect USD 0.10 to 0.25 per attempt.

### 1.4 Deploy the worker and read its `image_id`

For option A, deploy the M5 worker module (it does not exist yet; see B1). For option B, deploy the throwaway worker in section 2B.1. Either worker must declare all of the following:

```
modal.App("astrid-cloud-tools", tags={"astrid": "ms3"})
@app.function(name="run_job", gpu="L40S", cpu=8, memory=65536,
              volumes={"/models": modal.Volume.from_name("astrid-r18-h3av-weights")},  # no create_if_missing
              timeout=600, startup_timeout=180, retries=0,
              min_containers=0, max_containers=1, scaledown_window=2)
def run_job(payload: bytes) -> bytes: ...
```

Then deploy and read the pin values without printing any secret:

```bash
modal deploy -e main <worker>.py
python - <<'PY'
import modal
f = modal.Function.from_name("astrid-cloud-tools", "run_job", environment_name="main")
i = f.info(refresh=True)
print({"image_id": i.image_info.image_id, "timeout": i.timeout, "max_retries": i.max_retries, "gpus": i.gpus})
PY
```

**Go/no-go:** `timeout == 600`, `max_retries in (None, 0)`, `gpus == [("L40S", 1)]` (or equivalent), and `image_id` starts with `im-`. Copy `image_id` into the pin. M3 checks only `image_id` itself (B9), so this manual check is the guard for the other three.

`modal app list -e main` should now show `astrid-cloud-tools` as deployed with 0 containers. An idle deployed app with `min_containers=0` costs nothing.

---

## 2A. Full MS3 through the facade (option A, after B1 to B7 are closed)

1. **Pin.** Edit `DEPLOYMENT` as in 1.3, in the scratch worktree. Run `bash scripts/worker-env/agent-pytest.sh tests/packs/cloud_tools/test_submit.py`. Only `test_the_shipped_unpinned_deployment_refuses…` is expected to fail, because the pin is now set. Do the pin edit **before** the quote, because the pack digest goes into `provider_binding` (`placement.py:277-279`, `machine_host.py:173-176`).
2. **Request.** Write `ms3-request.json` and fix the seed so that the quote and the live digest match:
   ```json
   {"version": 2, "prompt": "A woman in a red raincoat stands on a rainy city street at night and says \"It's finally working.\" Rain patters, distant traffic hums.",
    "duration": 3.0, "output": {"size": [608, 352]}, "settings": {"seed": 1234}, "media": []}
   ```
   The request uses the `h3:source-free` recipe, `astrid/packs/h3_av/docs/recipes/source-free.json`.
3. **Quote (no spend).** `astrid generate video --entry h3 --request ms3-request.json --placement modal --project <slug> --dry-run --json`. From `target`, record `provider_binding` and `request_sha256` (`sdk/generation.py:2630-2638`). Also record the project's canonical `project_id` (not the slug; `sdk/generation.py:2172-2183`).
4. **Approve.** This step is operator-as-host, because no product issuer exists (B7). Write two private files under `$ASTRID_RUNTIME_DATA_ROOT/machine-attempts/` (directory mode 0700, files 0600, nlink 1, outside the repo):
   ```python
   import hashlib, json, os, time
   from pathlib import Path
   from astrid.core.foundation.hash import canonical_json_digest
   from astrid.sdk.storage_root import resolve_runtime_data_root
   d = resolve_runtime_data_root() / "machine-attempts"; d.mkdir(mode=0o700, parents=True, exist_ok=True)
   account = hashlib.sha256(b"modal\x00" + os.environ["MODAL_TOKEN_ID"].strip().encode()).hexdigest()  # machine.py:125
   rec = dict(account_id=account, project_id="<project_id>", provider_binding="<provider_binding>",
              request_sha256="<request_sha256>", expires_at=int(time.time()) + 1800,     # 30 min expiry
              max_usd_micros=1_000_000, compute_usd_micros=480_000, setup_usd_micros=150_000,
              storage_usd_micros=20_000, transfer_usd_micros=10_000)
   ref = canonical_json_digest(rec)
   for name, body in ((f"{rec['provider_binding']}.account.json", {"account_id": account}), (f"{ref}.approval.json", rec)):
       p = d / name; p.write_text(json.dumps(body)); p.chmod(0o600)
   print(ref)  # approval_ref
   ```
5. **Submit, wait, fetch and import** in one call. The paid placement needs a mapping, so use the SDK, not the CLI:
   ```bash
   timeout 900 python - <<'PY'
   from astrid.sdk.generation import GenerationFacade
   r = GenerationFacade().video(entry="h3", request="ms3-request.json", project="<slug>",
                                placement={"kind": "modal", "engine": "comfyui", "approval_ref": "<approval_ref>"},
                                wait=True, out="ms3-out")
   print(r)
   PY
   ```
   The host journals the intent, spawns once, records the `fc-…` call ID, polls, fetches, verifies the manifest hashes (`machine.py:151-181`) and imports through `media.import_file` with a digest check (`sdk/generation.py:133-175`). The 10-minute limit is the deployed `timeout=600` plus pin `max_run_seconds: 600`. The `timeout 900` wrapper is only a client-side watchdog.
6. Teardown and record: section 3.

## 2B. MS3-T, transport only (option B, can run on M3 today)

### 2B.1 Throwaway worker (scratch only, never committed)

Save it as `/tmp/…/ms3/ms3_worker.py`. Copy `comfy_image` (lines 55-64), `_graph` (90-118) and `_get` (121-123) **verbatim** from `scripts/modal_smoke/h3_av_smoke.py@a5b7c4d6b`, then add:

```python
app = modal.App("astrid-cloud-tools", tags={"astrid": "ms3"})
weights = modal.Volume.from_name("astrid-r18-h3av-weights")          # must already exist; never create

@app.function(name="run_job", image=comfy_image, gpu="L40S", cpu=8, memory=65536,
              volumes={"/models": weights}, timeout=600, startup_timeout=180, retries=0,
              min_containers=0, max_containers=1, scaledown_window=2)
def run_job(payload: bytes) -> bytes:
    req = json.loads(payload)                       # {"prompt", "seed"} only; 608x352, 73 frames, 8 steps
    # body of h3_av_smoke.generate() lines 130-180 with _graph(req["prompt"], 608, 352, 73, 8, req["seed"]),
    # but raise RuntimeError (not TimeoutError) on every failure, then:
    media = Path("/tmp/h3_smoke.mp4").read_bytes()
    doc = {"schema": "astrid.cloud_tools.result/v1", "process_id": proc.pid, "returncode": 0,
           "manifest": {"outputs": [{"path": "clip.mp4", "bytes": len(media),
                                     "content_hash": "sha256:" + hashlib.sha256(media).hexdigest()}]},
           "outputs": [{"path": "clip.mp4", "content_b64": base64.b64encode(media).decode()}]}
    return json.dumps(doc).encode()
```

Deploy it and read the `image_id` as in 1.4.

### 2B.2 Drive M3's own transport and publisher

Run this from the scratch checkout. It does not edit the pin: it passes the record into `ModalTransport` directly.

```bash
timeout 900 python - <<'PY'
import importlib.util, json, os, time
from pathlib import Path
from astrid.packs.cloud_tools.transport import ModalTransport, CallRequest, CallState
spec = importlib.util.spec_from_file_location("ms3_machine",
        "astrid/packs/cloud_tools/extensions/generation.machine/machine.py")
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
pin = {**m.DEPLOYMENT, "image_id": "<im-…>", "cache_volume": "astrid-r18-h3av-weights", "max_run_seconds": 600,
       "usd_micros_per_second": 800, "setup_usd_micros": 150000, "storage_usd_micros": 20000, "transfer_usd_micros": 10000}
assert m.conservative_ceiling(pin) <= 1_000_000          # USD 1 per attempt; row cap USD 5
t = ModalTransport(pin, token_id=os.environ["MODAL_TOKEN_ID"], token_secret=os.environ["MODAL_TOKEN_SECRET"])
d = t.resolve()                                          # FunctionGet, FunctionGetById, VolumeGetOrCreate; no spend
payload = json.dumps({"prompt": "A woman in a red raincoat ... distant traffic hums.", "seed": 1234}).encode()
h = t.submit(CallRequest(job_id="ms3:1", target="astrid-cloud-tools/run_job@main", payload=payload,
                         timeout_seconds=600.0), deployment=d)
print("CALL_ID", h.call_id, flush=True)                 # record before anything else
t0 = time.time()
while True:
    s = t.status(h.call_id); print(round(time.time()-t0), s.state.value, flush=True)
    if s.is_terminal or time.time() - t0 > 780: break
    time.sleep(10)
if s.state is not CallState.SUCCEEDED:
    print("CANCEL", t.cancel(h.call_id)); raise SystemExit(1)
out = Path("ms3-out"); out.mkdir(exist_ok=True)
print(m._publish(t.fetch(h.call_id), out))               # hash-verified write + manifest.json
PY
ffprobe -v error -show_entries stream=codec_type,width,height,duration -of json ms3-out/clip.mp4
```

Also run a **refusal pre-check, before the paid run, at no cost**: repeat `t.resolve()` with `image_id="im-wrong"` (expect `ImageMismatchError`) and with `cache_volume="astrid-ms3-absent"` (expect `CacheMissingError`). Afterwards `modal app list` must show no new call and no container.

---

## 3. Pass/fail, budget guard, teardown and what to record

### Before the paid call (all must hold, otherwise stop at zero spend)

- [ ] `modal billing report --for today -r h --show-resources --json > ms3-billing-before.json` saved.
- [ ] `modal app list -e main` and `modal container list` show no running container from this workspace's Astrid apps.
- [ ] `info()` shows timeout 600, retries 0/None, a single L40S and an `im-…` image matching the pin.
- [ ] The refusal pre-checks raised `ImageMismatchError` and `CacheMissingError` (option A: also `UnknownPriceError` on the unpinned record and `ConsentMissingError` without `approval_ref`) with no `fc-` call created.
- [ ] Ceiling USD 0.66, no more than the approval (A) or USD 1 (B); row total so far, from the billing report, under USD 4.

### Pass

- [ ] Exactly **one** spawn: one `fc-…` ID, printed (B) or in the host journal (A), and Modal shows one input for `run_job`.
- [ ] The call reached `succeeded` within 600 s of function time. Record the poll trace with `running`, then `succeeded`.
- [ ] `fetch` and `_publish` wrote `clip.mp4` and `manifest.json`, and `manifest_sha256` matches. ffprobe shows video at 608x352, about 3 s, and an audio stream, and the clip plays.
- [ ] Option A only: one media row is imported into the project, its digest equals the manifest `content_hash`, there is no second import, and RunPod is untouched.
- [ ] Settled cost from `modal billing report` (not wall clock, condition 7) is no more than the ceiling (USD 0.66) for the attempt, and no more than USD 5 for the row.
- [ ] After teardown, `astrid-cloud-tools` is stopped and `modal container list` is empty.

### Fail, stop at once

Any of these is a fail, and you must stop immediately:

- A second spawn, or a call still `running` past 660 s of wall time from spawn. That points to B9 or the `FunctionTimeoutError` mapping in section 4, item 1.
- A container alive more than 60 s after the call is terminal.
- A billing report line over the ceiling.
- Any GPU second spent on a graph refused by ComfyUI. This is billed GPU time with no pre-GPU check; record it as a condition 2 finding.

### Budget guard

* Run the client under `timeout 900`. In a second shell, run `sleep 840; modal app stop astrid-cloud-tools -e main -y` as a dead-man stop, independent of Astrid (condition 8; M3 has no reaper).
* If the client dies after `CALL_ID` is printed, do not resubmit: M3's `recover()` returns `None` (`machine.py:222-226`). Run `modal app stop astrid-cloud-tools -e main -y` straight away. This also covers option A's "uncertain" attempt.
* Allow at most 2 GPU attempts in total. Stop and report at USD 4 billed.

### Teardown (always, pass or fail)

```bash
modal app stop astrid-cloud-tools -e main -y
modal app list -e main                     # astrid-cloud-tools: stopped, 0 tasks
modal container list                       # empty
modal volume list -e main                  # astrid-r18-h3av-weights still present; do NOT delete (owner, 13 Dec)
modal billing report --for today -r h --show-resources --json > ms3-billing-after.json
# billing report shows only full intervals: rerun the next UTC day, --start <run date> --end <run date + 1>
```

### Record (on the MS3 report; no tokens, no token-derived digests)

* The agent SHA and the worker file sha256. For B, add the smoke SHA `a5b7c4d6b` and the copied line ranges.
* The full pin as used (image_id, prices, max_run_seconds, volume, environment) and the `info()` output.
* For A: `approval_ref`, `request_sha256`, `provider_binding`, the expiry and the approved maximum. The approval files themselves stay private.
* The call ID, the state trace with timestamps, cold start, ComfyUI start, generation and mux times (from the worker log tail), and total wall time.
* The output sha256, size, ffprobe streams, whether the clip plays, `manifest_sha256` and, for A, the imported media id.
* Billed USD from both billing reports, per resource (L40S, CPU, memory). Note any image-build line.
* Teardown evidence from `app list` and `container list`, and which refusal pre-checks ran.
* "Claims left". For B: no input shipping, no Astrid-built H3 graph, no host import, no product approval issuer, and the custom nodes and Pika LoRA are unproven. For A: cancellation timing and restart reattach (M4) are untested live.

---

## 4. Problems in M3 that offline tests cannot show

1. **A remote timeout reports as "running" forever.** In SDK 1.7.0, `modal.exception.FunctionTimeoutError` subclasses `modal.exception.TimeoutError`. `_outcome` catches `(errors.TimeoutError, TimeoutError)` first and maps it to `RUNNING` (`transport.py:316-317`). A call that hits the 600 s limit therefore polls as running forever, and `fetch` raises `CallNotReadyError`. The host loop (`machine_attempts.py:533+`) has no deadline of its own. A builtin `TimeoutError` raised inside the worker does the same, because `socket.timeout` is a `TimeoutError`. The ordering puts `OutputExpiredError` first, so that case is fine.
2. **Worker exceptions bypass the state mapping.** The SDK re-raises a user exception from the remote function as its own type, for example `RuntimeError("ComfyUI died")` (`modal/_utils/function_utils.py:543-590`). That is not a `modal.exception.Error`, so `transport.py:320` misses it and it escapes `status()` and `poll()` raw, not as `CallState.FAILED` or `MachineRunError`. The stub test only produced `GENERIC_STATUS_FAILURE` with no pickled exception.
3. **Nothing bounds the run except the deploy.** `timeout_seconds` is never sent (B9). `resolve()` ignores `info().timeout`, `max_retries` and `gpus`, and whether the Volume is mounted. A worker deployed with `timeout=3600`, `retries=2`, an H100 or `min_containers=1` passes every check while the real spend exceeds the ceiling the approval priced.
4. **Cancellation may not stop the GPU.** `FunctionCall.cancel()` is called with the default `terminate_containers=False` (`transport.py:333`). A worker blocked on a ComfyUI subprocess can keep the L40S billed until it returns or the container scales down. Prefer `terminate_containers=True` in M4.
5. **Ephemeral apps are impossible and there is no reaper.** M3 needs a deployed app (B8), `recover()` is a no-op, and there is no tag or reaper (M6). A crashed client leaves the call running to its timeout. The only protection is the deployed `timeout` and a manual `modal app stop`.
6. **A new client on every operation.** `_Owner.transport()` builds a new `ModalTransport`, and with it a new `Client.from_credentials`, for every `poll`, `cancel` and `fetch` (`machine.py:143-145, 228-242`). None is closed. A 10-minute wait at a 5 s poll opens about 120 gRPC clients through the proxy, a likely source of hangs or connection errors that the stub cannot show. Each successful `status()` also downloads the whole result payload (`get(timeout=0)`, `transport.py:313`).
7. **Wrong return type only shows after payment.** `ResultFormatError` (`transport.py:344-345`) and manifest mismatches (`machine.py:160-174`) are detected only after the full GPU run has been paid for. The worker must return `bytes`, not a dict as MS1's `generate` did.
8. **No pre-GPU graph check (condition 2), missing LoRA and nodes (B6).** A refused graph or a missing model file is found only after container start and model load, which is about 60 to 120 s of billed L40S per attempt.
9. **Pin, digest and expiry coupling.** Editing the pin changes the pack digest and invalidates any earlier quote. A redeploy that changes the image gives `ImageMismatchError`, a safe refusal at no spend that still costs a rebuild. The approval expiry is wall-clock based, so the quote, approval and submit must all happen within `expires_at`.
10. **Environment and proxy.** If the Volume lives in a different Modal environment than `main`, you get `CacheMissingError` with no spend. A client without `api-proxy-support` behind the session proxy fails at `Client.from_credentials`. Option A needs `modal` installed in the **Runtime's** interpreter, not just in the caller's.
