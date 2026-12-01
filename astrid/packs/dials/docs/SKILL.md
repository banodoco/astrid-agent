# Dials (optional beta, not activated)

Use a dial to steer one quality while preserving the authored prompt's other
details. This is an independent optional H3 companion, not part of H3's default
selection. Source: [ComfyUI-Dials](https://github.com/matlowai/ComfyUI-Dials/tree/a0a8a8f6ebe3f2b78904a6a106501f1bfdcb3a0c), AGPL-3.0 for
the node code. The bundled tensor references have the separate [MiniMax H3
Community License](https://github.com/matlowai/ComfyUI-Dials/blob/a0a8a8f6ebe3f2b78904a6a106501f1bfdcb3a0c/dials/LICENSE-NOTICE.md#L1-L8); no tensor or
upstream source is copied into this pack.

## Dial library

Select by qualified data point ID, not a worker filename. The pinned inventory
in `data/library.json` contains whole-file SHA256 values and lengths. The
ten upstream headers do not contain `dial_info`; both labels, useful/overcook
strengths, kind and evidence are unknown. Do not silently substitute the
Make Dial widget defaults as calibration. A future dial-only content pack may
supply its own pinned bytes with real v2 dial_info; the controller metadata
reader validates exact bytes and projects the recorded per-side strengths.
The generic data-point installation and intent projection need combined-base
proof; the library here is a declaration, not a receipt.

## Make Dial

Choose matched positive/negative prompts, images or videos whose difference is
the intended quality. The pinned prompt, picture and video nodes return a
DIAL object. A nonempty name writes to the model LoRA directory, not the
attempt's managed outputs ([core.py](https://github.com/matlowai/ComfyUI-Dials/blob/a0a8a8f6ebe3f2b78904a6a106501f1bfdcb3a0c/dials/core.py#L301-L308)).
Empty names do not save an asset. All three are unavailable pending a managed
action that produces an actual dial asset; do not start a GPU job to test this.

## Dial Rack

A row names a qualified dial data point and finite strength; negative strength
moves toward the negative end. Envelopes use denoising progress, time keys use
clip-time seconds or normalized time (audio curves require bound audio), and
block profiles use model block depth. A hold protects a post-refiner direction;
it is not a timeline hold map. Holds cannot share step envelopes or time curves.
Time-curve rows cannot also have envelopes or blocks; pre-refiner dials cannot
take holds or those schedules. Rack changes are model-global, never per branch.
Time curves depend on sampler latent shapes: refuse a loop owning its arrangement.
The Hold Map is intentionally not exposed.

See `data/source-contract.json` for the pinned class inventory, routes and
source-derived possible surfaces. Cost for active time groups is at most 1 + G
model calls per step while the groups are live, with source shortcuts for zero
and a single all-one group. These are not measured effective footprints. In
particular, the pinned rack accepts JSON **filenames** and reads the LoRA root,
and the actual compiler accepts top-level typed scalar bindings rather than an
asset-resolving rack encoder. Until the host supplies verified owner and asset
bindings and exact row-dependent footprint/cost evidence, the rack refuses
before claim. MAINodes has priority for overlapping MAIDial classes; standalone
receipts cannot authorize that copy. Import registers routes; none may be served
or depended on in a worker. Dial info writes remain off. No live or CPU model
execution is claimed.

The intent-named `templates/motion-rack.json` is an example of the proposed
typed provider parameters, not a runnable request while the rack is unavailable.
