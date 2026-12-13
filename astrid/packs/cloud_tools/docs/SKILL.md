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
