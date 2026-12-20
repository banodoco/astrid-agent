---
name: cloud_tools
description: >
  Run approved generation jobs on an operator-deployed Modal worker as one paid
  call per attempt. Use when `astrid generate ... --placement modal` refuses on
  price, approval, image, deployment or cache, and to set up the pinned worker.
---

# Cloud Tools (Modal)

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
4. Record the deployment in the pack pin
   (`astrid/packs/cloud_tools/extensions/generation.machine/machine.py`,
   `DEPLOYMENT`): the deployed `run_job` function's `image_id`, its
   approved prices `usd_micros_per_second`, `setup_usd_micros`,
   `storage_usd_micros` and `transfer_usd_micros`, plus `cache_volume`
   `astrid-r18-h3av-weights`, `gpu` `L40S` and `max_run_seconds` 600.
   The record ships with the image and prices unset, so every submission
   is refused until a release owner records them.

## What a submission checks

In this order, before anything is uploaded or spawned:

- **Declared lifetime.** The job must declare `max_lifetime_s`, and it
  must cover the deployed function's own timeout. A missing or shorter
  lifetime is refused before any approval read or provider call.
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
