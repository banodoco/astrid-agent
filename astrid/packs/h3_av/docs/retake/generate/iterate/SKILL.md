---
name: retake-generate-iterate
description: "Retake generate: iterate on a rejected take. Find what failed, fix it in the stage that owns it, and change approach rather than re-rolling."
---

[Retake](../../SKILL.md) › [Generate](../SKILL.md) › Iterate

# Retake iterate: when a take is rejected

A rejected take is information. Name what failed against the plan's `check`,
fix it where it was decided, and make one new take per change. Do not sweep
seeds or re-roll the same request hoping for a better draw; sweep seeds only
when asked.

## 1. Name the failure

Compare the take with the plan's `check`, its anchor and the
[staging sheet](../../align/previs/staging.md) row, frame by frame in
`visualize`. Write one sentence: what is wrong, where in the shot, and when.
Record the rejected take in the plan with that sentence as its `note`, so the
next attempt, and the next agent, can see what was tried.

## 2. Fix it where it was decided

| What failed | Owner | Change |
| --- | --- | --- |
| Motion, timing or action wrong; extra sound | Generate | The prompt (visible action only, no sound words), the edit's `during`, the seed once |
| The first frame, the look or a character is off-model | [Prepare](../../prepare/SKILL.md) | The anchor or reference: remake the still in [stills](../../prepare/materials/stills/SKILL.md) |
| Change leaks outside the region, or misses part of it | [Prepare](../../prepare/SKILL.md) | The mask in [materials](../../prepare/materials/SKILL.md) |
| Words, sync or the last syllable | [Prepare](../../prepare/SKILL.md) | The voice slice in [voice](../../prepare/voice/SKILL.md) |
| The model drifts late in the shot, or a transition is weak | [Prepare](../../prepare/shots/SKILL.md) | Add anchors to the one generation as references (a mid-shot still, the end) before splitting; a pinned frame that jumps or freezes becomes a reference; split only at a real cut ([shot types](../../prepare/shots/shot-types.md)). A start image alone drifts; add a mask to pin the rest |
| Staging, eyeline, screen direction or the beat itself | [Align](../../align/SKILL.md) | Previs or story, with the creator |

A change outside generate updates the shot plan first: the new input replaces
the old one, and the take is made again from the plan.

## 3. Change approach, not luck

Make one take per change. After two rejections on the same approach, move one
row down the table instead of trying a third variant: a different input, a
split, a different method. A shot that still fails goes back to the person
with the takes, their notes and a proposal.

Back: [generate](../SKILL.md).
