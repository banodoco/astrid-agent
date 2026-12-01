---
name: recast-scene
description: Plan and review a scene with replaced characters or dialogue, shot by shot.
---

# Recast and re-voice a scene

## S0 — Start

## S1 — Sequencing

Notes from the scene brief for the stage author:

Describe the story and the intended changes in plain language. Identify the
source timeline and its shot occurrences, the script and line-to-shot mapping,
characters and voice references, and what must remain exact. For each shot,
record the intended method, media, masks, selected voice slice and review
criteria in its shot plan. Identify cuts that can grow and any unresolved
creative choices. Inspect source footage and listen to each selected voice slice
before making a take; seek the owner's judgment on the result.

## S2 — Map the cut and structure

## S3 — Choose a method

## S4 — Source material

## S5 — Voice track

## S6 — Takes

Notes from the scene brief for the stage author:

For each shot, in scene order:

1. Select its occurrence and cut, including whether it can grow. Note the source
   range and whether a continuation's lead-in belongs in the cut.
2. Choose the recipe: `h3:continuation` for an extension,
   `h3:character-swap` for a replacement performance,
   `h3:fixed-audio-redub` or `h3:shot-fixed-audio-redub` for a supplied voice
   slice, or an edit or reference recipe from the general guide. Inspect its
   holes with `templates show` and record the required values and their sources.
3. Inspect the actual mask edges across the shot and listen to the chosen voice
   slice. Check that it fits and includes the last word. Dry-run the filled
   recipe; correct named refusals before making a take.
4. Inspect the take across the changed region and listen for the exact words,
   voice and sync. Trim a continuation's lead-in at assembly if the preceding
   line already plays, so it is not heard twice. The owner approves the result.

## S7 — Edit

Assemble the approved takes in the source timeline, preserving its intended
order and cut points unless the creator approves a change. Match the picture
to the project (resolution, frame rate, aspect ratio, colour treatment and
grain); check every join for continuity, including screen direction, eyelines,
lighting, framing and motion. Look at the edited timeline, then inspect the
shot plans:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines shots plan list --project P --timeline T
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines visualize T --project P --preset overview --shot-plans
```

Resolve every `unplanned`, `invalid` and `not_approved` item before edit lock.
`K` (keep) shots do not need take approval. Show the creator the revised cut
and ask for explicit approval of the named revision before locking picture.
This edit-lock gate protects final picture takes; source references and voice
work may already have happened (see S4–S5).

## S8 — Sound

After edit lock, make the replacement dialogue intelligible and coherent with
the scene. Before considering SAM Audio, inspect the original and take audio
with `astrid generate describe FILE --json`; record which source is original
scene audio and which is the generated take. If separating dialogue from the
original scene audio is useful, use SAM Audio only after a dry run on the
creator's own placement:

```sh
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" generate workflow FILE --placement TARGET --inputs-json INPUTS.json --dry-run --json
```

Supply the original scene audio as the source audio and the take audio as the
target/reference audio, following the workflow's declared inputs. The saved
residual output is the bed (original sound with the target removed); the saved
target output is the isolated take/voice. Use the residual as the scene bed
and the target as dialogue, and mute the take's original audio when placing
the take video so it is not doubled. Record readiness exactly: blocked,
unreachable, and unresolved-model are distinct outcomes, and retain the
reported issues. In particular, the pinned fixture leaves
`facebook/sam-audio-large` unresolved; do not describe that as ready or claim
a live SAM result. Live proof remains unproven here; see Plan 56's WS-L.

Listen for residual speech in the bed, missing or surviving words in the
isolated target, dialogue level, room tone, and audible seams at every edit.
Loop or extend the bed to cover the edit and use an FFmpeg crossfade at joins
where a hard seam is audible; listen again across each join. Choose music and
sound effects only when they support the scene and are cleared for use. The
generation pack's `Generate Audio` action supports music; use a separate
sound-effects pack only if one is installed. Do not imply a dedicated SFX
generation action exists in the generation pack. Ask for explicit approval of
the named mixed revision at the mix gate before final review.

## S9 — Final review and delivery

Review the complete named revision from beginning to end in the App. Check
that the picture, dialogue, music and effects work together, that no source
audio is doubled, and that words, levels, cuts and continuity hold through
the ending. If the creator cannot use the App or asks for a render, render
that revision and identify the revision shown. Ask for explicit approval of
the named final revision (or rendered media ID); silence is not approval.
Record delivery destination and the delivered revision or media ID.

## S10 — Close-out

Record the final revision and delivery media ID in the checklist, close any
remaining notes with their outcome, and check in the project document. Leave
the shot plans and checklist pointing to the same final revision; retain the
document for the next session so the work can be resumed without duplicating
the scene checklist.

## Look, report, get feedback

## Gates
