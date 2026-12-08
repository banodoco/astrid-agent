# Retake blockout: the motion guide for a new shot

A new shot whose motion matters (a camera move, or an action with timing: a
reach, a touch, a transformation, a leap, an object flying in) gets a blockout
by default: a short, flat previs video of that motion, given to H3 as a video
reference. Text and stills alone gave cuts, jump zooms and a subject that
shuffled position. On a shrink-into-the-palm shot, the takes guided by a
blockout caught the swoop and the continuous push-in; the stills-only takes cut.

## What it carries

- **Motion, not look.** Flat, simple shapes: blocks for the characters, props
  and set, in roughly the right place and scale. The blockout carries the camera
  move, positions and timing only; the look comes from the stills. Real-looking
  previs frames risk being copied as the look, so a flat blockout is the default
  (this is being A/B tested).
- **The action itself, not just the camera.** Animate the key motion: the
  shrink along its curve, the orb flying in from the distance. A previs that
  only moved the camera and swapped the big figure for the small one left H3 to
  invent the swoop.
- **One continuous camera move.** The take copies the guide's cuts and jumps.

## Make it

- **From the scene's world.** A three.js world's `render()` accepts a free
  camera `view` (position, quaternion, fov) at any world time (see the
  [world authoring guide](../../../../rendering/docs/references/worlds-authoring.md)).
  Render frame by frame along one camera path; do not render through the shot
  list, which bakes in its cuts. Give the blocks flat colours.
- **2D and pixel-art scenes.** Flat layers moved with one camera transform (pan,
  scale) work the same way.
- **Sound.** H3 refuses a reference video with no audio stream. Add a silent
  track longer than the picture, and do not use `-shortest`:
  `ffmpeg -framerate 24 -i f%04d.png -f lavfi -t SECONDS_PLUS_1 -i anullsrc=r=48000:cl=stereo -c:v libx264 -pix_fmt yuv420p -c:a aac blockout.mp4`.
- **Review it** with the creator before any take: the motion, its timing and
  the camera path. Import it and record it in the shot plan's `inputs.references`.

## Use it in the take

Add it to the request as a video reference trimmed to the shot,
`{"id": "blockout", "asset": "blockout.mp4", "role": "reference", "modality": "video", "range": [0, SECONDS]}`,
and say in the prompt what to take from it: "Follow the camera move, timing and
action of `<Video 1>` exactly, but in the look of the stills, not the flat block
shapes of `<Video 1>`." Then number what happens, in order (1. he reaches,
2. touches the palm, 3. shrinks along a curve into it, 4. the camera keeps
pushing in, without a cut). Pin the first and last stills
([exact-first-last](../../recipes/exact-first-last.json)); pin an interior
still only where a pose must be exact. Interior stills snap to chunk starts
(frame 17c or 17c+1+4k).

- **Clean the stills of anything that competes with the motion.** A second copy
  of an object that should appear (a background orb, when the orb must fly in)
  makes H3 pick the wrong one: remove it from the stills.
- **Words bleed.** "Pixel-art" in the prompt for two tiny figures put a pixel
  grid on real skin. Say which things are pixel art and that everything else
  stays photographic.

## When the motion is wrong

Iterate on the blockout, not the prompt. If the timing, the path or the camera
(arriving too early, say) is wrong, change the blockout's motion, render it
again and make one new take from it. The rest of the loop is in
[iterating a take](../takes/SKILL.md#iterating-a-take).

Planned in [shots](../shots/SKILL.md#s3--choose-a-method); made with [materials](SKILL.md); used in [takes](../takes/SKILL.md).
