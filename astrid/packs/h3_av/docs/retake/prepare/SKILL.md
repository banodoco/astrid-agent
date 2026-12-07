---
name: retake-prepare
description: "Retake prepare (stage 2): shot plans, materials, stills and voice, everything the model needs for each shot."
---

[Retake](../SKILL.md) › Prepare

# Retake prepare: guidance assets (stage 2)

**Answers:** what exactly does the model need to make each shot like that?

**Ends with:** shot plans complete, with nothing left to make; look plate, sheets, anchors, masks and main words approved.

Starts once [align](../align/SKILL.md) ends. Shots come first; then materials
and voice can proceed in parallel, and their approved outputs feed takes.

| Go to | When |
| --- | --- |
| [Shots](shots/SKILL.md) | Map cuts, plan shots and choose methods: one shot plan per shot (method, inputs, check). [Shot types](shots/shot-types.md) read the method, assets and splits off each shot's answers |
| [Materials](materials/SKILL.md) | The asset list, base references, look plate, character sheets, masks and anchors |
| ↳ [Stills](materials/stills/SKILL.md) | Every still made or changed with Ideogram V4.6 Edit: anchors from previs frames, and masked edits of source plates. Materials decides which stills are needed; stills makes them |
| [Voice](voice/SKILL.md) | Record and approve the voice and main words |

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
- *Must pass, per shot:* an input is stored as `media` in the shot plan only
  once the person has approved it; until then it stays `make`, with the
  candidate named in its note. Each mask is checked over its footage
  (`astrid media mask --preview-on`). A step with an input left to make does
  not go to generate; the materials gate is signed when no shot has one.
- *Hands on:* complete shot plans that a session can run without asking.

Next: [generate](../generate/SKILL.md), stage 3. Back: [align](../align/SKILL.md).
Process, reviews and gates: [run](../run/SKILL.md).
