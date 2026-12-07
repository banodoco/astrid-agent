---
name: retake-edit
description: "Retake edit (stage 4): the first-pass edit and picture lock with the main words."
---

[Retake](../SKILL.md) › Edit

# Retake edit: first-pass edit and picture lock (stage 4)

**Covers:** first-pass edit, then picture lock.

**Ends with:** picture lock with the main words.

After picture lock: [audio](audio/SKILL.md), stage 5, for SAM Audio clean-up,
sound, mix, final review and delivery.

Own the first-pass edit, picture lock with the main words in place, the
[audio finish](audio/SKILL.md) (SAM Audio clean-up and mix), final delivery and
[close-out](../run/SKILL.md#s10--close-out). Return story changes to
[story](../align/story/SKILL.md); reopen affected gates.

## S7 — Edit

**First pass.** Work on the alignment timeline: replace each previs shot as its
material arrives, first with its approved anchor as a still, then with its take,
and render the whole film with its contact sheet after each pass. Keep previs
on a lower track so any shot can fall back to it. When every shot is a take,
tighten timing to the main words, then ask for picture lock.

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
Show the creator the revised cut
and ask for explicit approval of the named revision before edit lock. The S5
voice gate protects making final picture takes; edit lock follows assembly
and protects the sound pass.

**Checklist:** S7.1–S7.4; gate S7. Then [Look, report, get feedback](../run/SKILL.md#look-report-get-feedback).

Next: [audio](audio/SKILL.md), stage 5. Back: [generate](../generate/SKILL.md).

