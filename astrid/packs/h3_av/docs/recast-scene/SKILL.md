---
name: recast-scene
description: Plan and review a scene with replaced characters or dialogue, shot by shot.
---

# Recast and re-voice a scene

## S0 — Start

Resolve the project and timeline first: use `astrid projects list` and
`astrid timelines list --project P`; ask if more than one fits. Then use
`astrid documents list --project P --kind h3_av.recast-checklist`. Show the
listed documents with `astrid documents show ID --project P` and reopen the
one for this scene; do not create a duplicate. If none matches, copy the
installed `checklist.md` template to a new local file, title it with the scene
name and fill in the project and timeline. Create it once with
`astrid documents create --project P --kind h3_av.recast-checklist --file FILE`.
Record the returned document ID in its header: check it out to a separate,
new working path with `astrid documents checkout ID --project P --file WORK`,
edit it, then save with `astrid documents checkin WORK`. Keep the working file
and its adjacent `.astrid.json` sidecar together until check-in succeeds. On a
conflict, preserve that copy, check out the current document to another new
path and reconcile before checking in. At each session start, show the same
document again and use a fresh checkout for changes.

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

## S8 — Sound

## S9 — Final review and delivery

## S10 — Close-out

## Look, report, get feedback

Look and listen to the changed range first. Report what changed, what you
checked, the timeline revision and time range, and an App editor link. The
timeline commit result has no link: build it from the project ID and timeline
as `https://astrid.haus/tools/video-editor?project=<project-id>&timeline=<timeline>`.
Use `http://127.0.0.1:5180/tools/video-editor?project=<project-id>&timeline=<timeline>`
only when the person is on the same machine as the source checkout. For a
reference, voice slice or take not yet on the timeline, offer a review cut or
a preview tied to its media ID. Render when requested or when the person cannot
use the App, and say which revision the render shows.

Ask a specific question about the result and apply the cadence recorded in the
checklist: after every change by default, or at the moments the person chose.
Record each answer once in the checklist's feedback log, except take approvals,
which belong in the shot plan.

## Gates

A gate is signed only when the person explicitly says yes to a named revision
or media ID; silence is not approval. Record who, when, the revision or media
ID, range and whether it was seen in the App or as a render in the feedback
log, and point the checklist's gate line to that decision. Take approval
lives only in the shot plan; use
`astrid timelines shots plan list --project P --timeline T` to see it. A later
change that touches a signed gate reopens it:
for example, a re-timed cut reopens the cut gate, and final-review notes can
reopen edit lock or the mix. Pending optional feedback does not block work
that does not depend on it.
