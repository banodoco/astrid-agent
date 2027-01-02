---
name: cloud_tools
description: >
  Run approved generation jobs on an operator-deployed Modal worker as one paid
  call per attempt. Use when `astrid generate ... --placement modal` refuses on
  price, approval, image, deployment or cache, and to set up the pinned worker.
---

# Cloud Tools (Modal)

## Situation → command

The canonical CLI is **`astrid generate ...`**: every generation step is spelled `astrid generate
<verb>`, never `astrid generation`. Operator and deployment steps are spelled `astrid cloud_tools
<verb>`. `astrid generate <command> --help` and `astrid cloud_tools <command> --help` list each
command's flags; every command here takes `--json`.

### The golden path, in order

| # | Situation | Command |
| --- | --- | --- |
| 1 | What is deployed in `astrid-cloud-tools/main`, and is it priced? | `astrid cloud_tools status --json` — image, GPUs, autoscaler, cache volume, the resolved `pin` and the pin's `pricing` |
| 2 | Import a raw ComfyUI API workflow, declaring its custom nodes | `astrid generate import <wf.api.json> --out <dir> --add <repo_url>@<40-hex>:<ClassA,ClassB> --json` |
| 3 | Preview what that workflow needs (models, digests, nodes) | `astrid generate requirements <wf.api.json> --placement modal --dry-run --json` |
| 4 | Compile the resolved plan into an overlay, offline | `astrid cloud_tools emit-overlay <plan.json> --name <name> --out <overlay.json>` |
| 5 | Deploy the layered Modal image (operator) | `astrid cloud_tools deploy --overlay <name_or_path> --dry-run --json`, then re-run without `--dry-run` |
| 6 | Record the deployed build as an approved pin (operator) | `astrid cloud_tools pin --profile <name> --image-id <im-...> --base-engine-revision <40-hex> --recipe <recipe> --overlay-code-digest sha256:<64-hex> --gpu L40S --baked-manifest-sha256 sha256:<64-hex> --object-info-sha256 sha256:<64-hex> --usd-micros-per-second <n> --json` |
| 7 | Fetch and verify the overlay's SHA-256 checkpoints on CPU (operator) | `astrid cloud_tools sync-models --overlay <name_or_path> --dry-run --json`, then re-run without `--dry-run` |
| 8 | Quote one paid call, read-only | `astrid generate workflow <dir>/workflow.py --placement modal --max-lifetime 600 --input seed=1234 --input image=<path> --dry-run --json` |
| 9 | Approve the spend (human operator only — see the boundary below) | the agent stops at the ready quote and hands the operator its `provider_binding`, `request_sha256` and `project_id`; the operator returns `--approval-ref <64-hex>` |
| 10 | Inspect any run, succeeded or failed | `astrid generate inspect [task_id] --json` (`--nodes <name>` narrows to one node, `--trace` adds the event trail) |

### More situations

| Situation | Command |
| --- | --- |
| Is the pinned worker deployed at all? | `astrid cloud_tools status` — exits `2`, `not deployed`, when it is not |
| Run an unregistered bundle or UI workflow | `astrid generate workflow <bundle>` |
| Which checkpoints is this deployment missing? | `astrid cloud_tools sync-models --overlay NAME_OR_PATH --dry-run` |
| What did one attempt actually queue, and did it deliver? | `astrid generate inspect [TARGET] --json` |

## The spend-approval boundary

Every step above is read-only, offline or `--dry-run` until an operator runs step 5, 6 or 7 for
real. No command here deploys, syncs, pins or spends on its own, and no command here approves,
widens or reads a paid call approval — consent stays the host's job (Plan 133 custody).

An autonomous agent MUST STOP at step 8. A ready quote is not a licence to spend: the agent cannot
mint `--approval-ref`, and fabricating, guessing or reusing one is refused. Instead it hands the
human operator exactly three things — the quote's `provider_binding`, its `request_sha256` and the
`project_id` — and waits. The operator approves the spend out of band and returns the 64-hex
`--approval-ref`; only then does the agent re-run step 8 without `--dry-run`.

## Pricing is authoritative, or explicitly unknown

The deployed worker is pinned by a runtime-data-root registry, not by a literal in the pack source.
`astrid cloud_tools pin --profile <name> ...` records one approved build per `build_identity =
(base_engine_revision, recipe, overlay_code_digest, gpu)` in
`resolve_runtime_data_root()/deployments/<name>.json`, outside every repository root, so recording or
redeploying never changes the pack's own `pack_digest`. `astrid cloud_tools deploy` never auto-pins:
a deploy builds and ships an image but records no pin. The `--profile` name is opaque and allowlisted
(`^[a-z0-9][a-z0-9_-]{0,63}$`); a raw path or an `image_id` is refused, not read.

`astrid cloud_tools status --json` reports the resolved `pin` beside a `pricing` object — the machine's
`deployment_pricing()` reference, read from the pack's own table in
`astrid/packs/cloud_tools/reference_pricing.py`, never synthesized:

```json
{"priced": false, "conservative_ceiling_usd_micros": null,
 "conservative_ceiling_usd": null, "max_run_seconds": 600}
```

While no deployment is pinned, or the pin names a GPU this pack ships no price for, the reference
stays `null` — never `0` — and the human block reads `pricing: unpriced (operator pin required)`.
Once a profile is pinned the same command reports `priced: true` with the pack's conservative
ceiling, e.g. `conservative ceiling $0.325200 for <=600s`. Never invent a price, and never read an
unpriced job as free.

Because the runtime data root is agent-writable, the pinned card is never trusted alone at the spend
boundary. The reference is pack source, covered by the pack digest like every other constant the pack
ships, so recording, redeploying or editing a pin never moves it; the pin's operator-recorded card is
the other operand. `PaidCallApproval` renders the pinned `price_card` side by side with the reference,
flags any divergence and names the pin's `source`, and the machine prices the admitted call on this one
path: the bound is `max(pinned, reference)`, so an understated pin cannot slip beneath an approved
maximum. A pin naming a GPU the pack prices no reference for fails closed — the call is refused rather
than priced from the pinned card alone. The pack records the provider's own list rate; a list-price
change is a pack change, reviewed like any other.

`cloud_tools` contributes the `modal` generation machine. Each approved
generation job becomes one call of the pinned Modal worker
(`run_job` in app `astrid-cloud-tools`, environment `main`): one L40S,
the `astrid-r18-h3av-weights` models Volume mounted at `/models`, a
600-second timeout, no retries and no warm containers. A CPU-only
`check_job` in the same app preflights a job's graph before any GPU call.
Generation with `--placement modal` is the only entry; there are no pack
actions.

Nothing in this pack deploys, builds images or spends money on its own. It
submits only against a host-issued paid call approval (Plan 32 F3), and only
to the pinned worker. A refusal, failure or uncertain outcome ends that
attempt: it is never silently rerun on another provider. Fix the named
cause, then submit a new job with a fresh approval.

## Set up

1. Install the pinned SDK. `modal` is pinned in the project's `dev` extra
   (`pip install -e ".[dev]"`). A missing SDK is refused as
   `the Modal SDK is not installed`. The dev extra serves contributors
   only: it does not by itself establish that creators can install
   Astrid with Modal support. Before that claim is made, the release pin
   owner must provide a user-installable Modal SDK extra and regenerated
   locks (the M3 ruling on Plan 133, issue 4089).
2. Store the Modal token once in Astrid's shared `astrid.env` (or the
   process environment): `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`.
3. Deploy the pinned worker and confirm the approved model cache volume
   (`astrid-r18-h3av-weights`) exists in environment `main`:
   `modal deploy astrid/packs/cloud_tools/modal_worker.py`.
4. Record the deployed build with `astrid cloud_tools pin`: the deployed
   `run_job` function's `image_id`, its build identity
   (`base_engine_revision`, `recipe`, `overlay_code_digest`, `gpu`) and the
   four approved prices (`usd_micros_per_second`, `setup_usd_micros`,
   `storage_usd_micros`, `transfer_usd_micros`), plus the baked
   `baked_manifest_sha256`/`object_info_sha256` seals and the header
   (`cache_volume` `astrid-r18-h3av-weights`, `gpu` `L40S`,
   `max_run_seconds` 600). Add `--dry-run` to see the document first. The pin
   is written only under `resolve_runtime_data_root()/deployments/<name>.json`;
   `deploy` never writes it. No profile is selected until an operator exports
   `ASTRID_MODAL_DEPLOYMENT_PROFILE=<name>`, so every submission stays refused
   until then.
   Confirm the pin took effect with `astrid cloud_tools status --json`: `pricing.priced` turns
   `true` once a profile is pinned and the pack prices its GPU, and stays `false` (never a `0`
   ceiling) until then, and the `pin` block reports the resolved build beside the reference.

## Layered overlays

An experiment that needs more of the engine than the recipe installs — one more
custom node, one more checkpoint — names an *overlay* when it deploys:

    ASTRID_MODAL_OVERLAY=mozart-exp1 modal deploy astrid/packs/cloud_tools/modal_worker.py

A profile is one document under `astrid/packs/cloud_tools/profiles/<name>.json`:
the custom nodes it adds (`name`, `repository`, `revision`, `pip_packages`) and
the checkpoints they load (`dest`, `repo_id`, `filename`, `sha256`). `overlay.py`
owns the schema and validates every field; neither a node's filtered
`requirements.txt` nor its `pip_packages` may replace the engine image's own
`torch`, `numpy` or ComfyUI packages.

The nodes layer *after* the recipe's cached layers, so the base engine and Agent
pip layers are never rebuilt, and the image records what it was baked with at
`/astrid-baked/overlay.json` (`name`, `code_digest`, `full_digest`). With
`ASTRID_MODAL_OVERLAY` unset the image is exactly the recipe's.

Checkpoints are not part of the image, and a generation never fetches one:

    modal run astrid/packs/cloud_tools/modal_worker.py::sync_models \
        --overlay-json "$(cat astrid/packs/cloud_tools/profiles/mozart-exp1.json)"

`sync_models` holds no GPU. It downloads each file into the models Volume's own
staging directory, verifies it against the digest the profile pins, publishes it
with one atomic rename and commits the Volume. A file already there is left
alone, so it is safe to re-run.

## API-format prompts

An imported graph is ComfyUI's **API format**: one object per node keyed by node
id, each with its `class_type` and a flat `inputs` object. A dynamic combo — the
`COMFY_DYNAMICCOMBO_V3` input a node declares with `options` — takes the chosen
option's **key string**, never a nested object, and that option's own widgets are
separate `inputs` entries whose names are **dotted under the controller**,
exactly as the deployment's `/object_info` declares them. The engine flattens
those dotted names out of `object_info` and rebuilds the nested value it hands
the node from them (its `dynamic_paths`), so the nesting is never written by
hand.

`SaveVideo`'s `format` is one: it declares the options `auto`, `mp4`, `mkv` and
`webm`, whose `codec` child (`auto`, `h264`, `av1`) nests an `encoding` child
(`auto`, `re-encode`) with a `crf` under `re-encode`. Selecting `mp4` with codec
`av1` and a custom CRF is:

```json
{
  "3": {
    "class_type": "SaveVideo",
    "inputs": {
      "video": ["2", 0],
      "filename_prefix": "video/ComfyUI",
      "format": "mp4",
      "format.codec": "av1",
      "format.codec.encoding": "re-encode",
      "format.codec.encoding.crf": 24.0
    }
  }
}
```

The value of `format` is that option's key, each `format.*` name is one of the
child widgets that option declares, and `"format": "auto"` is the same shape —
one declared key string, with the deeper `format.*` values left out. The node is
called with
`{"format": {"format": "mp4", "codec": {"codec": "av1", "encoding": {"encoding": "re-encode", "crf": 24.0}}}}`,
which is where its own `format["format"]` and `codec["codec"]` reads find their
values.

Writing that nesting into the prompt instead of the dotted names is refused: a
controller's value must be one of its declared option keys, so this is invalid —

```json
{"3": {"class_type": "SaveVideo", "inputs": {"format": {"format": "mp4", "codec": "av1"}}}}
```

— `value_not_in_enum`, because `format` is not one of `auto`, `mp4`, `mkv` or
`webm`. The graph preflight under "What a submission checks" reads node classes
and model files only, so check a new graph's dynamic-combo values against the
deployment's `/object_info` yourself before submitting it.

## What a submission checks

In this order, before anything is uploaded or spawned:

- **Declared lifetime.** The job must declare `max_lifetime_s`, and it
  must cover the deployed function's own timeout. A missing or shorter
  lifetime is refused before any approval read or provider call.
- **Consent.** The job must carry the host's `approval_ref`. Missing consent is
  refused with `ConsentMissingError`.
- **Current approval.** The approval must still exist, be unexpired and belong
  to the same account (`ApprovalStaleError`).
- **Known price.** The pin must carry a complete price card, and the pack its
  own reference for the pinned GPU (`UnknownPriceError`).
- **Cost ceiling.** Compute for the full `max_run_seconds`, plus setup,
  storage and transfer, must stay within the approved maximum
  (`CostOverageError`). The bound is `max(pinned, reference)` — the pinned
  card and the pack's own `deployment_pricing()` reference — so a low pinned
  card cannot understate the ceiling; a missing reference entry fails closed.
- **Pinned deployment.** The function, its approved image and the cache volume
  must exist on Modal (`DeploymentMissingError`, `ImageMismatchError`,
  `CacheMissingError`), each with the setup step that fixes it.
- **Bounded deployment.** The deployed function must keep no machine
  alive between calls: `min_containers` 0, `max_containers` at most 1,
  `retries` 0, and `scaledown_window` at most 60 seconds. Each breach is
  refused naming the field to change.
- **Pinned GPU.** The deployment must request exactly one `L40S` — the
  GPU the price card covers (`GpuMismatchError`).
- **Graph preflight.** A job shipping a ComfyUI graph (`source` or
  `companion` JSON) first runs the CPU-only `check_job` against the
  deployment's `/object_info` and Volume listing. A graph naming a node
  or model file the deployment does not have is refused before any GPU
  call is spawned.

Every input then ships by its admitted digest. A local input changed
since admission is refused before the spawn, and the worker refuses
bytes that differ from the admitted digest before anything runs.

## Call, recovery and cancel

Once past these checks the host records the submission intent in its attempt
journal, spawns the call and records Modal's call ID against the attempt.
That durable call ID is the only way back to a call:

- A restarted host reattaches by call ID and fetches the result without
  submitting again. If Astrid stopped between the spawn and recording the
  ID, the attempt is reported as uncertain and is never submitted a
  second time.
- The host polls with its own deadline: a call the provider still
  reports as running past `max_run_seconds` plus a grace period ends the
  run instead of polling forever. The provider's own timeout ends the
  call as `expired`, which is distinct from `failed` (the worker ran and
  reported an error) and from `cancelled` (you asked, and the provider
  confirmed).
- Cancelling stops only that call — and terminates its containers. It
  counts as cancelled only once the provider acknowledges the stop; a
  call that completed while the stop was in flight keeps its own state.

## Result documents

The worker returns `astrid.cloud_tools.result/v1`: a `vibecomfy.run` manifest,
base64 outputs, the worker `process_id` and `returncode`. The pack writes the
manifest and each hash-verified output into the attempt's output directory.

Only outputs the manifest declares are imported, and each one must match
its manifest `content_hash` and size before anything is written; a
mismatch publishes nothing. Files the worker left in its output tree
that the manifest does not declare are never fetched. The verified
import happens once: the publication receipt lets a restarted host
reconcile the attempt from the journal without fetching or publishing
again.

## Verifying a result

Check three digests separately, and do not conflate them:

- **Build digest.** The job the worker staged must be the job the host
  admitted: the envelope's `worker_sha256` is the digest of the worker
  job document, and the worker refuses a payload whose document does
  not match it. For an H3 job, the build's own compilation digest (in
  its build state) pins the compiled workflow the same way.
- **Output digest.** Each imported file must match its manifest
  `content_hash` and byte count, as above. Record the encoder the media
  actually carries (for example H.264 video and AAC audio, probed from
  the imported bytes) together with that digest, and probe the
  dimensions, frame rate, duration and sample rate against the request.
- **Provider digest.** Record the result document's `manifest_sha256`
  with the publication receipt. Plan 34 pins provider results by it;
  a restarted host reconciles from it without fetching again.

A digest mismatch at any step refuses the attempt and publishes
nothing. There is no fallback provider and no automatic resubmission:
fix the named cause, then submit a new job with a fresh approval.
## Refusals

A worker that cannot run the job returns `astrid.cloud_tools.refusal/v1` instead
of a result: `{"schema", "code", "message"}` with `code` either `worker_refusal`
(the payload, graph or overlay is not what the deployment admits) or
`worker_error` (anything else). The host reads that envelope and fails the
attempt with the worker's own `message`, so a refusal never arrives as Modal's
deserialization failure.
