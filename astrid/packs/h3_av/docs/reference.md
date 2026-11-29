# H3 reference

The [shot guide](SKILL.md) explains the creative choices and names installed
recipes. `astrid generate describe --entry h3` is the current machine-readable
capability and field reference; the public [v2 schema](../schemas/request.v2.json)
and admission checks govern a request. Not every combination in the schema is
lowered by a current route. Dry-run the actual request and resolve its refusals.

Reference conditioning accepts up to nine images, three videos and three audio
clips, twelve inputs total. Selected video and audio clips are 2–15 seconds,
with separate 15-second totals; enabled video soundtracks count toward audio.
References influence the result, so evaluate identity, voice and lip sync.
Character Swap requires a video reference and a replacement image; additional
references are accepted but untested. Its adapter is selected by
`settings.adapter.id` as `character_swap_v1`.

`output.size` dimensions are multiples of 32 from 32 through 16384. Continuation
uses the default 1024×576. The documented CPU examples at 512×288 and 768×448
compile; accepted sizes and CPU admission do not establish inference quality.
Video edits can use full-frame, rectangle or image/video asset masks subject to
the route. White permits change. When several regions need incompatible
references, intervals or seeds, make separate passes. Fixed replacement audio
must have the same duration as its output edit. Check each pass and its sound.

The H3 orchestrator prepares, compiles, validates, executes, composes and
verifies a request. Do not submit a second hand-written workflow for it. Resume
an interrupted operation with the same inputs and output directory and
`--resume`; use a new empty output directory for a fresh operation. A dry run
is an admission preview, not evidence of GPU execution, transfer or quality.
See the [pack overview](../README.md), [compute profiles](../../../../docs/reference/compute-profiles.md),
and action-specific stage documentation for operational contracts.
