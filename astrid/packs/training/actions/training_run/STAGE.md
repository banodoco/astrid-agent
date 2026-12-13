# training.training_run

Generic built-in LoRA training orchestration. The action consumes a
training-run config and a prepared dataset manifest, then coordinates compute,
remote trainer execution, artifact pulls, checkpoint review, registration, and
teardown through registry-declared backends and actions.

This stage intentionally keeps provider-specific work behind backends and
action dependencies. Generic code must not call RunPod helper functions
directly.

## Dry Run

Dry-run is unavailable: `training.training_run` refuses with
`generation_action_unavailable` until checkpoint review sampling exists
(`training.checkpoint_review_sampler` is declared unavailable in
`astrid/packs/training/pack.yaml`). Do not run dry-run; it produces no local
planning output while the refusal stands.

## Smoke

Smoke mode is unavailable for the same reason as dry-run: the action refuses
with `generation_action_unavailable` until checkpoint review sampling exists.
Do not run smoke mode while the refusal stands.

## Seinfeld Example

`examples/configs/training/seinfeld-training.yaml` carries the current Seinfeld
LoRA defaults as config for `training.training_run`. Its wired vocabulary lives
at `docs/examples/seinfeld/vocabulary.yaml`; active runs should use this built-in
action and explicit example config.

## Live Run

Live mode is unavailable: `training.training_run` refuses with
`generation_action_unavailable` before loading the config or provisioning,
until checkpoint review sampling exists. Do not run live mode, and do not pass
`--confirm-spend`, while the refusal stands.

## Resume

Resume is unavailable for new runs: the run modes refuse with
`generation_action_unavailable` until checkpoint review sampling exists, so no
run can reach the paused checkpoint-review state that resume continues from.
Do not run resume while the refusal stands.

## Outputs

- `last_run.json`: run state and resumability metadata.
- `manifests/ai-toolkit-ltx/manifest.json`: normalized training-owned manifest.
- `trainer/ai-toolkit-ltx/config.yaml`: generated ai-toolkit trainer config.
- `planned_cost.json`: local estimated-cost and capability planning output.
- `review/index.html`: local review index for downloaded sample assets.
- `registered/registered_lora.json`: metadata for the selected registered checkpoint.
