# Recast checklist

Make one copy of this template for each scene. Add rows where the project needs
them and delete optional defaults that do not apply. Keep this checklist with
the project; shot-specific inputs, methods, takes, and approvals belong in shot
plans.

| Scene | Project ID | Timeline | Document ID | Feedback cadence |
| --- | --- | --- | --- | --- |
|  |  |  |  | after every change |

Inspect and report each change. The cadence controls optional questions only;
ask for an explicit yes at every project gate, including with gates-only
cadence. A changed-shot take also needs explicit approval in its shot plan.
For `K`, record the method in the shot plan and make no take or take-approval
request. If the creator asks to reuse this cadence for future scenes in the
project, persist it with `astrid preferences checkout --scope project --project
P --file FILE` and `astrid preferences checkin FILE`, after reading it with
`astrid preferences project --project P`; copy it into each new scene
checklist. Otherwise it applies to this scene only.

### Scene questions

Use this section for questions and open decisions. Keep resolved questions here
as pointers such as `See feedback log: Tone direction`; write the answer only in
that log.

| Question | Feedback-log pointer or unresolved question |
| --- | --- |
| What stays exact? |  |
| Which shot carries each line? |  |
| Which cuts can grow? |  |
| What still needs the creator's judgment? |  |

Use `Progress` for `[ ]` not started, `[~]` in progress, or `[x]` done. The
`Done when` column says what evidence closes each item. At creation, record the
creator-provided brief and its constraints once in the feedback log. Record each
later project-level answer there too. In progress rows, including creator-added
rows, point to the relevant entry instead of copying its answer. A direction-only
answer is not a gate and does not need a revision or media ID. A gate is complete
only when the creator has answered yes for the named revision or media ID.

### Feedback log

Record each project-level decision once. For a direction-only answer that is
not a media review, use `N/A` for revision and range and `N/A (direction only)`
for `Seen in`; this does not imply approval. For review gates, write `App` or
`render` in `Seen in` and name the revision or media ID.

| Decision / gate | Who | Date | Revision or media ID | Range | Seen in (App or render) | Answer |
| --- | --- | --- | --- | --- | --- | --- |
|  |  |  |  |  |  |  |

## S0 — Start
Guide: Recast skill S0 — Start.


| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S0.1 | Confirm the scene, project, and source timeline | The header identifies the scene, project ID, and timeline | [ ] |
| S0.2 | Set the feedback cadence | The creator's chosen cadence is in the header (default: after every change; gates always need an explicit yes) | [ ] |
| S0.3 | Create or reopen this scene's project checklist document | Its document ID is in the header | [ ] |
| S0.4 | Optional default — confirm the brief: intent, tone, audience, delivery format, and target length | Creator-provided brief constraints are in the feedback log; this row points to the entry; skip an optional question here for gates-only cadence | [ ] |
| S0.5 | Optional default — confirm rights and consent | Rights for source footage and consent for each real person's face and voice are checked and recorded | [ ] |
| S0.6 | Optional default — set budget and placement | Budget and chosen generation placement are recorded; creator-provided values point to feedback-log entries | [ ] |
| S0.7 | Import or confirm source footage | Source footage is project media and its media IDs are noted | [ ] |
| S0.8 | Add your own |  | [ ] |

## S1 — Sequencing
Guide: Recast skill S1 — Sequencing.


| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S1.1 | Confirm the scene questions in the header | Questions point to feedback-log entries or remain marked open | [ ] |
| S1.2 | Make the script and low-fidelity cut | The cut follows the intended sequence and each line is placed for review | [ ] |
| S1.3 | Review the sequence with the creator | The creator's decision is recorded once in the feedback log for the named revision or media ID | [ ] |
| S1.4 | Optional default — confirm the brief | Purpose and intended changes are resolved or point to feedback-log entries | [ ] |
| S1.5 | Add your own |  | [ ] |

**S1 gate:** See the sequencing decision in the feedback log.

## S2 — Map the cut and structure
Guide: Recast skill S2 — Map the cut and structure.


| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S2.1 | Map each line to its shot occurrence | The cut's lines and occurrences are accounted for in the shot plans | [ ] |
| S2.2 | Identify who is on screen, whose mouth is visible, and the timed words | These details are captured in the relevant shot plans | [ ] |
| S2.3 | Mark reused shots and decide which need their own plan | Each planned occurrence has the right shot plan | [ ] |
| S2.4 | Add your own |  | [ ] |

## S3 — Choose a method
Guide: Recast skill S3 — Choose a method.


| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S3.1 | Choose a method for each planned shot | Each shot plan has a method and a reason that fits the shot | [ ] |
| S3.2 | Add your own |  | [ ] |

**S3 gate:** See the method decision in the feedback log.

## S4 — Source material
Guide: Recast skill S4 — Source material.

Resolve the creator's placement before either image-generation route. If S0.6 has no placement, ask the creator to choose one and record it there; then copy it exactly into `--placement` for both routes, including an attached target's URL.

| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S4.1 | List the source material this scene needs | Each needed image, edit, mask, voice reference, or shared reference has a source and destination | [ ] |
| S4.2 | Prepare and check the source material | The media is attached to its shot plan or marked as shared scene material here | [ ] |
| S4.3 | Optional default — make a continuity sheet | Wardrobe, props, lighting, and eyeline are captured in a shared reference | [ ] |
| S4.4 | Add your own |  | [ ] |

**S4 gate:** See the source-material decision in the feedback log.

## S5 — Voice track
Guide: Recast skill S5 — Voice track.


| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S5.1 | Build and review the whole voice performance | The words and timing work across the scene before final picture takes | [ ] |
| S5.2 | Add your own |  | [ ] |

**S5 gate:** See the voice-track decision in the feedback log.

## S6 — Takes
Guide: Recast skill S6 — Takes.


| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S6.1 | Track changed-shot takes in the shot plans | Changed shots have an explicitly approved take in the shot plan; `K` shots have no take and need no take approval | [ ] |
| S6.2 | Add your own |  | [ ] |

Take approval lives in shot plans. See `timelines shots plan list` for the
scene's shot-plan status; do not add a checklist sign-off here.

## S7 — Edit
Guide: Recast skill S7 — Edit.


| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S7.1 | Assemble the edit and check picture match | Resolution, frame rate, aspect, colour, and grain fit the source | [ ] |
| S7.2 | Check continuity and shot-plan readiness | Shot plans have no `unplanned`, `invalid`, or `not_approved` results | [ ] |
| S7.3 | Review and lock the edit | The creator's decision is recorded once in the feedback log for the named revision or media ID | [ ] |
| S7.4 | Optional default — check continuity | Relevant scene details and references are available to the team | [ ] |
| S7.5 | Optional default — confirm picture match | The intended picture match is agreed for this project | [ ] |
| S7.6 | Add your own |  | [ ] |

**S7 gate:** See the edit-lock decision in the feedback log.

## S8 — Sound
Guide: Recast skill S8 — Sound.


| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S8.1 | Check dialogue, sound effects, and music against the edit | Sound fits the picture and the intended scene | [ ] |
| S8.2 | Optional default — plan music and SFX | Needed music is identified for the generation pack's Generate Audio action; source SFX from a separate pack if one is installed or from creator-provided material | [ ] |
| S8.3 | Add your own |  | [ ] |

**S8 gate:** See the mix decision in the feedback log.

## S9 — Final review and delivery
Guide: Recast skill S9 — Final review and delivery.


| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S9.1 | Review the finished scene with the creator | The creator's final decision is recorded once in the feedback log for the named revision or media ID | [ ] |
| S9.2 | Prepare the agreed delivery | The delivery matches the creator's requested format and destination | [ ] |
| S9.3 | Optional default — confirm delivery | Format, aspect ratio, platform, and destination are agreed | [ ] |
| S9.4 | Optional default — captions and archive | Add captions if wanted and archive the approved revision | [ ] |
| S9.5 | Add your own |  | [ ] |

**S9 gate:** See the final-review decision in the feedback log.

## S10 — Close-out
Guide: Recast skill S10 — Close-out.


| ID | Task | Done when | Progress |
| --- | --- | --- | --- |
| S10.1 | Confirm the scene and its project document are ready to close | The agreed delivery is recorded and the checklist is up to date | [ ] |
| S10.2 | Record what the skill got wrong and what you fixed | The guide is corrected or the remaining issue is filed | [ ] |
| S10.3 | Add your own |  | [ ] |

## Project-specific

Add independent source facts and observations here, such as media IDs, timeline
heads, and inspection results. For creator-provided brief constraints or later
answers, write only a pointer to the feedback-log entry. Feedback cadence is a
setting recorded in the header; do not repeat it here. Keep shot-specific details
in shot plans.
