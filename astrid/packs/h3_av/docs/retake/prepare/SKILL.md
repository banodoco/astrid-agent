---
name: retake-prepare
description: "Retake prepare (stage 2): shot plans, materials, stills and voice, everything the model needs for each shot."
---

# Retake prepare

## Stage requirements

**2. Guidance assets: what the model needs.**

- *Decides:* the final look and every input to each take: method, anchors,
  references, masks, voice slices.
- *Make:* start from each shot's answers and [shot types](shots/shot-types.md),
  which give the method, the assets and any splitting; then, with materials and
  voice in parallel, the look plate, character sheets, one anchor per segment,
  masks, reflection composites and main words. The previs frame from the same world is the first
  reference for every new-picture anchor; do not re-stage a shot here.
- *Enough:* model-ready inputs; this is where fidelity belongs.
- *Must pass:* each anchor matches its previs frame and the staging sheet (same
  sides, hands, facing, scale); the strip of anchors in scene order is continuous.
  A disagreement is fixed in the anchor, or returns to stage 1, never left in.
- *Hands on:* complete shot plans that a session can run without asking.
