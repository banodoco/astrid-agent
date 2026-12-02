# Previs playbook: skip to the end

1. Start from the world template and follow the [world authoring guide](../../../../rendering/docs/references/worlds-authoring.md).
   Recreate the real room at real scale, including furniture and practical lights.
2. Place faceless stand-ins and props at their actual positions. Make hands
   readable. Put character sprites on billboards at previs scale; embed each
   sprite as a data URI so the world carries its assets. Use these as blocking
   placeholders, not final composites.
3. Put actions and changes on the world clock. Give each beat one continuous
   camera move and match the source's lens, angles, lighting and visual motifs.
   Adjust a stand-in's posture rather than moving the room's furniture.
4. For POVs and reflections put a camera at the eyes or lens, place cut-outs at
   the characters' physical positions and render what is actually visible.
5. Render frames at the shot's world times. Splice the previs into the full cut
   with scratch audio using `timelines import-scene` when available, or a
   rendered clip otherwise. Render the entire film and inspect its contact
   sheet with `timelines visualize --view contact`.
6. Review the full cut with the creator. Loop between story and blocking until
   creative alignment, then pass shot names, world-time ranges and frames to
   shot plans and materials. Revisit story when a later pass changes the beat.

## Worked example: Minkhole pill scene

Begin with a guilt-face close-up. On the world clock, block a reach, touch and
shrink as one continuous push-in, then cut to face close-ups. Finish with the
guide's POV jumping into a pixel hole: put the camera at the guide's eyes and
show only what occupies that view. Keep the original room geometry and source
cinematography throughout; splice these beats into the full cut with scratch
voice and review the sequence before generating anchors.

## What we learned building it

- Scale and spacing first: measure the room from the source (chair distance,
  seat height, how far a hand can reach). If an arm looks too long, fix the
  posture (lean the torso from the hips) before moving furniture.
- Sprites: one billboard per character, nearest-neighbour filtering, a small
  contact-shadow disc, yaw-only facing toward the camera. Swap textures per beat
  for the views the shot needs (front face, side facing the other character,
  running). Scale them to the agreed size relationship and check it in every
  shot.
- Cameras: when the layout changes, re-check every shot. Cameras that sat in
  open space can end up inside furniture or figures.
- Effects that carry a beat (a burst, a hole opening) deserve simple animation
  in the previs: staggered pops, overshoot and glow read far better than a
  scale-up.
- Render the previs to frames headlessly at each shot's times (or the whole
  sequence at the cut's frame rate) and review it inside the full cut with
  scratch voice and sound effects, not on its own. Most notes come from
  watching it in context.
- Keep the world, its sprites and the shot list under version control next to
  the project so a later session can rebuild any frame.
