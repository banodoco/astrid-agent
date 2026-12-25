# MAINodes de-rope (beta)

An optional H3 provider for the de-rope recipe: read where a clip's motion is too fast, stretch only those frames, re-denoise the stretched copy in a second pass, then return to the real length. It depends on H3 only and installs nothing. The upstream source is [ComfyUI-MAINodes at e019112ad20cdec3b1483c68fc1aefff401d2452](https://github.com/matlowai/ComfyUI-MAINodes/tree/e019112ad20cdec3b1483c68fc1aefff401d2452) (GPL-3.0-or-later); every step runs that commit's node class. The proof is on CPU with a stand-in sampler: it says nothing about motion quality, seams or recovered-audio quality, which need a separately authorized live check.

Use two passes. Pass 2 starts from pass 1's decoded output, declares `budget` (`max_frames` and `max_model_calls`) because the Jerk Oracle's hold map sets its length, and lists the Jerk Oracle as an action `after` pass 1 that `emits` a `hold_map`. A pass that re-denoises a stretched copy starts part-way down its schedule (`denoise.start`, about 0.55). Consent covers the budget. Time Smear, Exact Recover and Audio Recover are media transforms and run by their declarations.

The four steps run beside the compiled graph, as plain functions in `runners.py` over the pinned node classes, so a selected provider adds no graph node and no host node-source check: the worker must have ComfyUI-MAINodes at the pinned commit, and the pass receipt records that pin on every transform.

True Clock and DyRoPE are not exposed: they patch the model class, which the pack test kit refuses. Model profiles come from the pinned `data/model_profile.json`, never from an environment variable, a user registry, a sidecar or a dump directory.

**Limits.** A pass record can set only seed, steps, sampler and scheduler today, so a compiled job cannot yet carry the second pass's `denoise.start`; the schedule that start gives is built by H3's generation entry and proved there. Nothing here is a live run: the samplers in the proof are stand-ins, and motion quality, seams and recovered-audio quality are for a separately authorized check.

## Jerk Oracle

Action after the base pass. It reads the pass latent (jerk of the latent over time) and emits `{"holds": [...], "world_len": N}`: how many times each real frame is held. `q` (jerk quantile, default 0.75), `d_max` (peak hold, default 4), `ramp` and `bridge` are its settings. It runs no model: zero extra model calls, one window.

## Time Smear

Media transform at `init`, IMAGE, `emits` the time map, exact. Each frame is repeated by its hold and the length is raised to the next 17k+5 length by holding the last frame longer. The stretched length, not the real one, is what pass 2 samples and what the budget bounds, so check the dry run's per-pass ceiling.

## Exact Recover

Media transform after decode, IMAGE, `inverts` the time map, exact. It keeps the first frame of every hold group: selection, never resampling. The result has the real length. Kept frames still come from the source, not from this output.

## Audio Recover

Media transform after decode, AUDIO, `inverts` the time map, **soft**. Each hold run is compressed with a phase vocoder, so the length is exact but the samples are not the source samples. A soft transform cannot feed a kept audio span: a request that keeps source audio samples is refused while this transform is selected.

See [the intent template](templates/de-rope-a-clip.md).
