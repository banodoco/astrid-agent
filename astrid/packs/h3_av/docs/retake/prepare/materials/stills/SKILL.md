---
name: retake-prepare-materials-stills
description: Retake stills workstream. Make every still with Ideogram V4.6 Edit - new anchors from previs frames, and masked changes to source plates.
---

[Retake](../../../SKILL.md) › [Prepare](../../SKILL.md) › [Materials](../SKILL.md) › Stills

# Retake stills with Ideogram

Every still in a Retake is made with Ideogram V4.6 Edit: anchors, look plates, character placements, reflections, expression changes and removals. It follows reference images closely, and with a mask it keeps everything outside the mask exactly as it was. Most stills land in one or two tries when they are set up as below. [Materials](../SKILL.md) decides which stills are needed; this workstream makes them.

There are two kinds of still:

- **A new picture** (a new shot's anchor, a look plate). The image is the shot's previs frame, edited whole with no mask, so camera, framing, positions and scale come from the previs. The references are the look plate, the character cut-out, the previous anchor and any face crop.
- **A change to a source plate** (a character added to the original footage, an expression, a reflection, a removal). The image is the clean source frame, and a mask covers only what changes.

Ideogram's text-to-image model takes no reference images, so do not use it for characters. Use it only for something with no design to match, such as a prop on a transparent background.

## Rules of thumb

0. **Go back to the source material.** When a still is wrong, do not reword the prompt. Find which input caused it and fix that input, then make the still again from it:
   - **The source frame.** Take it from the shot's original clip in the timeline or project media, never from a render, a previs composite or an earlier edit, which carry their mistakes into the new still.
   - **The previs.** If the layout is wrong, fix the previs world and render the frame again. In the Minkhole recast the tiny man looked as if he floated beside the palm; the previs had landed him on the edge of the hand, so the fix was his landing spot in the previs, not the prompt.
   - **The references and the mask.** A wrong framing or a copied picture usually comes from a reference (rule 14); a wrong size from the mask (rule 2).

   Fixing a still one try at a time leads further off. When a still keeps going wrong, stop and go back to the material it came from.
1. **Always mask a change to a source plate.** Without a mask, the change spreads to anything that looks related; for example, a character asked for in one lens also appears in the other. Outside a mask the picture is mostly unchanged, but not exactly: a face outside the mask can still be redrawn. Paste the result back only inside a softened copy of the mask.
2. **The mask sets the size.** The model fills the white area, so draw the mask the size and shape the result should be, not the space around it.
3. **One change per pass.** Change faces in one pass, then add the character in the next, using the first result as the source. One prompt asking for several changes gets each of them worse.
4. **Mask only the features that change.** For an expression, mask the eyes and brows, and the mouth, not the whole head. A whole-face mask redraws the person: younger, smoother, a different nose.
5. **Keep a person's identity with their own face.** Pass crops of the person's face from the source frame as reference images, and say to keep their identity, skin, grain and lighting, and not to smooth or brighten.
6. **Never describe a character in words alone.** Pass the approved character sheet and a clean cut-out of the exact view needed (side, front, back three-quarter) as references. Name the view in the prompt ("seen from behind, its back-three-quarter view").
7. **Clean references only.** A halo, a stray outline or a cream fringe on a reference comes back in the result. Cut views out on plain transparent or dark ground, at whole-number scale.
8. **Every word can appear in the mask.** "Sunglasses" in a prompt about eyes put glasses on the man. Describe only what belongs inside the mask, and say plainly what must not be added: "no circle, frame, glow or new background".
9. **Direction comes from the staging sheet.** Write facing and eyelines relative to the camera and to the other characters: "back to the camera, facing the man", "eyes down and to his left". Check the [staging sheet](../../../align/previs/staging.md) first; do not decide it here.
10. **Same subject, same pass.** A face seen twice (two lenses, a mirror) is edited in one pass with both regions masked, and the prompt says both are identical.
11. **Say how much.** Give the strength: "faint", "subtle, not wide-eyed", "slightly lowered brows". Without it, expressions come out too strong.
12. **Know when to paste instead.** A tiny or flat graphic (a pixel sprite a few dozen pixels high in a reflection) is more accurate pasted from the approved sheet than generated. Generate when the character must take light, cast a shadow or sit behind something: a hand, fingers, a table edge.
13. **Words do not stage a picture.** Ideogram cannot place hands, arms or facing from a description; it draws a plausible hand, often the wrong one. Take the layout from the source or the previs frame, and use Ideogram only to change what is inside it.
14. **A reference carries its framing.** With a small mask, a reference that is a full frame (an earlier anchor, a look plate) is pasted into the mask as a little picture. Without a mask, a full-frame reference pulls the new picture back to its framing: close-ups made with the wide anchor as a reference came back wide. For a new framing, pass only cut-outs of the characters and a crop of the surface or skin, or paste the character (rule 12).
15. **A box mask on a dark ground draws a box.** For a small subject on a near-black area, the model draws a frame around the mask's shape. Remove the old subject in one pass, then paste the new one.
16. **A close-up is a new picture, not a zoom.** Enlarging a crop of a wide still looks soft. Use the crop as the layout (the image), give Ideogram the skin or surface crop and the character cut-outs as references, and edit the whole frame so it redraws at full resolution. A camera tilt also comes from the layout or the previs: asked for in words, it changed the hand into a different one.
17. **Ground every character.** Look at the feet at full size before review: they must stand on the surface (not on the background behind it), with a dark line where they meet it, a soft contact shadow and light bounced from the surface. A still that looks fine small can show a character standing on nothing when enlarged.
18. **Check the sheet's Do and Don't list, and count limbs.** Before showing a character still, compare it with the approved sheet, including its mistakes to avoid (too upright, tail tip too light), and count paws, hands and legs; a redrawn pose can gain an extra one.
19. **Generate, then touch up.** Make characters, shadows and light with Ideogram; pasted sprites and painted shadows look stuck on. Edit pixels by hand only for one-pixel fixes in pixel art (an eye, a mouth, a stray leg), and say so in the shot plan's notes.

## Make one edit

1. **Find the source frame.** Take it from the shot's original clip, not from a render or an earlier edit (rule 0).
2. **Write the change.** Say in one line what the still shows, or what changes and what stays, taken from the shot plan's `intent` and `check`. Read facing and eyelines off the staging sheet. For a new picture, the image is the previs frame; for a change, it is the clean source frame.
3. **Prepare references.** Use the look plate when there is one, plus a clean cut-out of the needed character view from the base references, and face crops of any person whose expression changes. Use at most 3 references with a mask, 4 without.
4. **Draw the mask** (changes only). The mask is the same size as the source; white is edited and black is kept. Draw one region per change, sized to the result. Check it over the source before spending a try. A new picture from a previs frame needs no mask; say instead that camera, framing, positions and sizes stay as in the image.
5. **Write the prompt** in this order:
   1. what the picture is;
   2. what changes in the mask, with view, facing and strength;
   3. what stays (identity, texture, light, background);
   4. what must not be added.
6. **Run the edit.** Use resolution `2k`, quality `medium`, about $0.06 a try.
7. **Look at the result at full size,** beside the source, and with the edited regions enlarged. Check:
   - identity;
   - facing;
   - scale;
   - nothing added outside the change;
   - matching regions agree.
8. **Import and record it.** Import the result with `astrid media import FILE --project P --json`. Record it in the shot plan's `inputs.references` with `timelines shots plan set`, and write the prompt, mask, references and cost into the shot plan's notes, so the next try starts from what was learned.

## The request

Ideogram V4.6 Edit is a hosted WaveSpeed model. It needs `WAVESPEED_API_KEY`.

```text
POST https://api.wavespeed.ai/api/v3/ideogram-ai/ideogram-v4.6/edit
Authorization: Bearer $WAVESPEED_API_KEY
{"image": URL, "prompt": TEXT, "mask_url": URL, "reference_images": [URL, ...],
 "resolution": "2k", "quality": "medium"}
```

- **Image inputs** take a public URL. Upload a local file with `POST /api/v3/media/upload/binary` (multipart field `file`) and use the returned `data.download_url`.
- **Polling:** poll `GET /api/v3/predictions/{id}/result` every few seconds, until `data.status` is `completed`, `failed`, `cancelled`, `timeout` or `deleted`. Download `data.outputs[0]`.
- **Don't retry the submit:** each submit is billed.
- **Output size:** with a mask, the output keeps the source's size.

**Checklist:** record each approved edit under S4 with the rest of the materials. Then go to [Look, report, get feedback](../../../run/SKILL.md#look-report-get-feedback).

Up: [materials](../SKILL.md).
