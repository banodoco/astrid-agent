[Retake](../../SKILL.md) › [Prepare](../SKILL.md) › [Shots](SKILL.md) › Shot types

# Retake shot types: from a shot's answers to its method and assets

Every shot is a few answers. Record them in the shot plan, then read the method,
the guidance assets and any splitting off the tables below. The only judgement
left should be taste (camera, performance, look).

## 1. Answer these for every shot

| Answer | Values | Shot-plan field |
| --- | --- | --- |
| Source | `keep` existing footage · `edit` existing footage · `new` picture | `source` |
| Length | seconds; can the cut grow? | `duration`, `can_grow` |
| Camera | locked · move · continuous move across beats | `camera` |
| Beats | the actions in order (e.g. reach, touch, shrink, land), and which join continuously and which are real cuts | `beats` |
| Speech | who speaks, and is their mouth visible? | `speaker`, `mouth_visible` |
| Changes | nothing · a region (object, reflection) · a whole new image | `changes` |
| In frame | characters and props present (never neighbours from other shots) | `in_frame` |
| Neighbours | the shots before and after, for continuity | `neighbours` |
| Previs | previs shot name and world-time range, for new picture | `previs` |

## 2. Read off the method

Work down the list; the first rule that fits decides, and rules combine where noted.

1. Nothing changes → **K keep**. No assets.
2. Speech, mouth not visible (off-screen, back to camera, a non-human or pixel
   character) → **V voice-over**. Picture follows its own rule below; the voice
   comes from the voice recording (see [voice](../voice/SKILL.md)).
3. Speech, mouth visible:
   - real footage of the speaker exists and the cut can grow → **LC continuation**;
   - the filmed frames must stay → **LM mouth mask with fixed audio**.
4. A region of existing footage changes (object, reflection, sign) → **R region
   replace**, as its own pass after any LC/LM pass.
5. New picture → **M**: one generation per run of continuous action. Beats that
   flow with no real cut (same camera move or continuous action: a touch, a
   transformation, a push-in, a fall through changing worlds) go in **one**
   generation, because the model must make the motion and transitions between
   beats. Approved anchors guide it as references, not separate shots
   (section 4). A single beat from one start still is the simple case.
6. Split only at a real cut: a change of camera angle, a reverse shot, a jump in
   time or place. Never split just because there are several beats. Where a cut
   follows other footage, join by cutting, or by continuing from the previous take.
7. Existing footage too short for its words or beat → **E extend** (continuation).
8. POV or reflection → derive the view physically in previs (camera at the eyes
   or lens), make that frame as an anchor, then composite it into the surface (R).

## 3. Assets each method needs

| Method | Picture assets | Sound assets | H3 recipe |
| --- | --- | --- | --- |
| K | none | none | none |
| V | none (picture per its own method) | voice slice | none for the voice |
| LC | the real clip and its range | the line, or the voice slice as fixed audio | `continuation` |
| LM | the real clip, a mouth mask | voice slice (same length as the edit) | `shot-fixed-audio-redub` / `fixed-audio-redub` |
| R | the shot, a region mask, a reference still of the replacement | none | `regional-mask`, `edit-lens-reference` |
| M, one beat | one anchor (first frame) | silence or a sound cue only | `first-frame-via-still` |
| M, continuous run | the start and end anchors (and any mid-shot anchor) as references, up to 9 with look, worlds and characters; pin an exact still only where an exact frame is required | cues for the whole run | `references`; `exact-first-last`, `exact-mid-shot-still` only for exact frames |
| E | the real clip | the line if it speaks | `continuation` |

Every anchor is made in [materials](../materials/SKILL.md) from the previs frame,
the look plate, the character sheet and the previous anchor.

## 4. One generation, anchors as references; limits that really split shots

A generation should capture the motion, so do not cut continuous action into
one-beat, one-anchor pieces of 1–2.5 s and stitch them: the model then never
makes the hard part. H3 jobs run 5.2–15 s and 124–362 frames is the tested
range, so one-beat shots of 1–2.5 s fall below it. Group the beats into one
generation and guide it with the approved anchors:

- **Prefer references for the anchors.** Give the start and end anchors (and a
  mid-shot anchor if needed) as reference images, name them in the prompt
  ("It opens exactly like <Picture 1> … ends as in <Picture 2>") and describe the
  motion between them. Up to 9 images for a fresh generation, 2 when continuing
  placed footage. The take lands close to the anchors, not on them exactly.
- **Pin an exact still only when an exact frame is required**, such as a match
  across a cut. Exact stills go at frame 0, at mid-shot frames on 4-frame chunk
  boundaries (1+4k, e.g. 37, 57, 113) or at the last frame (`-1`), with
  `"hold": "chunk"`; see `exact-first-last.json` and `exact-mid-shot-still.json`
  in [recipes](../../../recipes/). Expect a colour step after a pinned frame 0
  (trim that frame in the edit), and a forced ending at a pinned `-1`: the
  last chunk freezes and the frame before it flashes as the model is pulled in.
  A pinned mid-shot still whose framing is off the camera path becomes a hard
  cut.
- **Do not mix the two for one move.** A pinned start with a reference end
  weighted them badly: the take kept the start and never reached the end.
- A single-frame hold (`"hold": "frame"`) is a soft timed anchor; it is
  admitted but its live behaviour is untested.
- Light: say that lighting and brightness stay as in the first frame; otherwise
  a dark room can dim mid-shot.
- Split only at real cuts (section 2, rule 6).

Live evidence (Minkhole, Dec 2026): s15 palm-to-hole, 3–4 s. Start and end pinned:
colour step at frame 1, the room darkened by half mid-shot, and the last frames
froze after a flash. Pinned start with reference end: steady light, but the
figures never left the palm. Both as references: smooth, steady light, and it
ended on the hole composition, the best take. s08 with four pinned stills cut
hard at the two mid-shot pins.

Read current limits with `astrid generate describe --entry h3`; these were true
for H3 in Release 16:

| Limit | Value | Consequence |
| --- | --- | --- |
| Frame grid | 24 fps | Cut points and ranges on whole frames |
| Reference clips | video/audio 2–15 s each, 15 s totals | Voice references of 2–15 s; one voice recording ≤ 15 s |
| Continuation size | 1024×576 | Continuations are upscaled/cropped to the project frame |
| Timeline still | A 1- or 4-frame still can sit at frame 0, on a chunk boundary (1+4k) or at -1; the rest is generated | Pin only frames that must be exact; give other anchors as references |
| Length | 5.2–15 s jobs; 124–362 frames tested | Group continuous beats to reach it; do not cut below it |
| References | ≤ 9 images fresh, 2 when continuing placed footage; ≤ 3 videos, 3 audio, 12 total | Anchors, look plate and sheets for a fresh run; fewer on a continuation |

Splitting rule: one generation per run of continuous action, up to 15 s; start
a new shot at a real cut, or where a limit (length, 9 references) is reached,
and then cut on action so the join is invisible.

## 5. Archetypes, with examples from the Minkhole recast

| Archetype | Example | Answers → method → assets |
| --- | --- | --- |
| Keep | The ident and setup shots | keep → K → none |
| Voice-over | Tiny pixel man: "What?" | speech, no human mouth → V → voice slice; picture is its own anchor shot |
| Lip sync on real footage | Guide: "Get out of here! …" over his close-up | speech, mouth visible, frames stay → LM → mask + voice slice, then R for the lenses |
| Continuation | Extending a real reaction to fit a longer line | edit, can grow → LC/E → clip + line |
| Still to motion | Guilt close-up: the mink looks up, then down | new, continuous → M → one generation, start still (pin the second pose if it must be exact) |
| Continuous action | s08: reach → touch → he shrinks into a pixel sprite → lands on the palm → push-in to the mink close-up | new, continuous → M → one generation from the touch to the landing, the two anchors as references (four pinned stills cut hard at the mid-shot pins); the close-up is its own shot |
| Jump | s15: the jump into the hole | new, continuous → M → one generation, palm still and hole still as references |
| POV / reflection composite | The guide's lenses showing his palm and the two figures | POV → physical previs view → anchor → R composite into both lenses |
| Worlds in one run | s16–s20: falling and running through four painted worlds | new, continuous → M → one 252-frame generation from an empty first-world plate, the four world anchors as references |
