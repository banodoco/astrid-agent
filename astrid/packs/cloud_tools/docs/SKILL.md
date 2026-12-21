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
| 1 | What is deployed in `astrid-cloud-tools/main`, and is it priced? | `astrid cloud_tools status --json` — image, GPUs, autoscaler, cache volume and the pin's `pricing` |
| 2 | Import a raw ComfyUI API workflow, declaring its custom nodes | `astrid generate import <wf.api.json> --out <dir> --add <repo_url>@<40-hex>:<ClassA,ClassB> --json` |
| 3 | Preview what that workflow needs (models, digests, nodes) | `astrid generate requirements <wf.api.json> --placement modal --dry-run --json` |
| 4 | Compile the resolved plan into an overlay, offline | `astrid cloud_tools emit-overlay <plan.json> --name <name> --out <overlay.json>` |
| 5 | Deploy the layered Modal image (operator) | `astrid cloud_tools deploy --overlay <name_or_path> --dry-run --json`, then re-run without `--dry-run` |
| 6 | Fetch and verify the overlay's SHA-256 checkpoints on CPU (operator) | `astrid cloud_tools sync-models --overlay <name_or_path> --dry-run --json`, then re-run without `--dry-run` |
| 7 | Quote one paid call, read-only | `astrid generate workflow <dir>/workflow.py --placement modal --max-lifetime 600 --input seed=1234 --input image=<path> --dry-run --json` |
| 8 | Approve the spend (human operator only — see the boundary below) | the agent stops at the ready quote and hands the operator its `provider_binding`, `request_sha256` and `project_id`; the operator returns `--approval-ref <64-hex>` |
| 9 | Inspect any run, succeeded or failed | `astrid generate inspect [task_id] --json` (`--nodes <name>` narrows to one node, `--trace` adds the event trail) |

### More situations

| Situation | Command |
| --- | --- |
| Is the pinned worker deployed at all? | `astrid cloud_tools status` — exits `2`, `not deployed`, when it is not |
| Run an unregistered bundle or UI workflow | `astrid generate workflow <bundle>` |
| Which checkpoints is this deployment missing? | `astrid cloud_tools sync-models --overlay NAME_OR_PATH --dry-run` |
| What did one attempt actually queue, and did it deliver? | `astrid generate inspect [TARGET] --json` |

## The spend-approval boundary

Every step above is read-only, offline or `--dry-run` until an operator runs step 5 or 6 for real.
No command here deploys, syncs or spends on its own, and no command here approves, widens or reads a
paid call approval — consent stays the host's job (Plan 133 custody).

An autonomous agent MUST STOP at step 7. A ready quote is not a licence to spend: the agent cannot
mint `--approval-ref`, and fabricating, guessing or reusing one is refused. Instead it hands the
human operator exactly three things — the quote's `provider_binding`, its `request_sha256` and the
`project_id` — and waits. The operator approves the spend out of band and returns the 64-hex
`--approval-ref`; only then does the agent re-run step 7 without `--dry-run`.

## Pricing is authoritative, or explicitly unknown

`astrid cloud_tools status --json` carries a `pricing` object computed only from the pin's recorded
price card (`DEPLOYMENT` in `machine.py`), never synthesized:

```json
{"priced": false, "conservative_ceiling_usd_micros": null,
 "conservative_ceiling_usd": null, "max_run_seconds": 600}
```

While no price card is recorded the ceiling stays `null` — never `0` — and the human block reads
`pricing: unpriced (operator pin required)`. Once an operator records all four prices
(`usd_micros_per_second`, `setup_usd_micros`, `storage_usd_micros` and `transfer_usd_micros`) the
same command reports `priced: true` with the conservative ceiling, e.g. `conservative ceiling
$0.660000 for <=600s`. Never invent a price, and never read an unpriced job as free.

`cloud_tools` contributes the `modal` generation machine. Each approved
generation job becomes one call of the pinned Modal worker
(`run_job` in app `astrid-cloud-tools`, environment `main`), mounted on the
approved model cache volume. Generation with `--placement modal` is the only
entry; there are no pack actions.

Nothing in this pack deploys, builds images or spends money on its own. It
submits only against a host-issued paid call approval (Plan 32 F3), and only
to the pinned worker.

## Set up

1. Install the pinned SDK. `modal` is pinned in the project's `dev` extra
   (`pip install -e ".[dev]"`). A missing SDK is refused as
   `the Modal SDK is not installed`.
2. Store the Modal token once in Astrid's shared `astrid.env` (or the
   process environment): `MODAL_TOKEN_ID` and `MODAL_TOKEN_SECRET`.
3. Deploy the pinned worker image, and create the approved model cache
   volume (`astrid-model-cache`), in environment `main` of the account
   Astrid uses.
4. Record the deployment in the pack pin
   (`astrid/packs/cloud_tools/extensions/generation.machine/machine.py`,
   `DEPLOYMENT`): the deployed function's `image_id`, and its approved
   prices `usd_micros_per_second`, `setup_usd_micros`, `storage_usd_micros`
   and `transfer_usd_micros`. The record ships with the image and prices
   unset, so every submission is refused until a release owner records them.
   Confirm the pin took effect with `astrid cloud_tools status --json`: `pricing.priced` turns
   `true` only once all four prices are recorded, and stays `false` (never a `0` ceiling) until
   then.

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

## What a submission checks

In this order, before anything is uploaded or spawned:

- **Consent.** The job must carry the host's `approval_ref`. Missing consent is
  refused with `ConsentMissingError`.
- **Current approval.** The approval must still exist, be unexpired and belong
  to the same account (`ApprovalStaleError`).
- **Known price.** The pin must carry a complete price card
  (`UnknownPriceError`).
- **Cost ceiling.** Compute for the full `max_run_seconds`, plus setup,
  storage and transfer, must stay within the approved maximum
  (`CostOverageError`).
- **Pinned deployment.** The function, its approved image and the cache volume
  must exist on Modal (`DeploymentMissingError`, `ImageMismatchError`,
  `CacheMissingError`), each with the setup step that fixes it.

Once past these checks the host records the submission intent in its attempt
journal, spawns the call and records Modal's call ID against the attempt. If
Astrid stops between the spawn and that record, the attempt is reported as
uncertain and is never submitted a second time.

## Result documents

The worker returns `astrid.cloud_tools.result/v1`: a `vibecomfy.run` manifest,
base64 outputs, the worker `process_id` and `returncode`. The pack writes the
manifest and each hash-verified output into the attempt's output directory.

## Refusals

A worker that cannot run the job returns `astrid.cloud_tools.refusal/v1` instead
of a result: `{"schema", "code", "message"}` with `code` either `worker_refusal`
(the payload, graph or overlay is not what the deployment admits) or
`worker_error` (anything else). The host reads that envelope and fails the
attempt with the worker's own `message`, so a refusal never arrives as Modal's
deserialization failure.
