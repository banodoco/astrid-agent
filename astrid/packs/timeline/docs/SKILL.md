---
name: timeline
description: >-
  Edit and inspect Astrid video timelines: place, trim, move, and remove clips,
  then look at the result and report it.
---
# Timeline

A timeline is the film's source of truth: what plays when, on which track, with which words and plan. Work it in a loop:

- **Show** reads it as structure and text: cuts, clips, words, assets, plans, history. Load `timeline-show`.
- **Visualize** looks at it as pictures and sound, without rendering. Load `timeline-visualize`; for close study of a shot (frame by frame, words against picture, regions, masks, takes) load `timeline-visualize-advanced`.
- **Edit** changes it through commits, one undo each. Load `timeline-editing`.

Show to find, visualize to see, edit to change, then visualize to check. The quick start covers the common path.

Commands use the launcher; paths by OS are in [astrid-setup: Launcher paths](../../setup/docs/SKILL.md#launcher-paths). Blocks show Linux.

Start with the Astrid skill for this project. Find timelines with
`"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines list --recent`; if several fit,
ask the user and name the candidates. Never guess from files. Run SDK scripts
with the same Python that runs Astrid.

Tracks are named like `V1`, `V2`, `A1`, and `titles`. Clip times are timeline
seconds; video and audio also have source-file seconds. One commit is one undo.

## Editing a timeline

Read the current timeline first and edit only the timeline the person named; use the guarded native command route through `Timeline.commit` (or its direct CLI equivalent), not a detached checkout writer. On a build containing the accepted DS-4 and CC-4b route, use an explicitly configured, stable `ASTRID_SESSION` for each writer and keep it across recovery; do not assume unnamed writers or installed MCP variants are qualified. Use a function for an intent and a reviewed list for an exact decision, with one idempotency key per change. Use the same four outcome names as the editor: **`accepted`** — keep the receipt, read back and report the change; **`moved`** — read the new head, re-evaluate function intent or preview and review a new exact list before submitting a changed-basis attempt; **`refused`** — read the reason, preserve any pending record, correct or drop the edit rather than blindly retrying; **`unavailable`** — no verified result, including when Runtime is unavailable or busy: make the same call again with the same key and writer, retaining the exact saved request and fence; do not build a new request or re-evaluate the function while that attempt is unresolved, and tell the person if it stays unavailable. If the installed route lacks these guarantees, report the limitation; do not assume deferred precise-read tracking or direct/detached bundle publication is enabled. To test timeline behavior, write only to a sandbox or duplicate, never to the timeline the owner is viewing.

## Open and edit

```python
from astrid.sdk.timeline.api import CommitConflict, Timeline

tl = Timeline.open("<project>", "<timeline>")

def tighten_intro(t):
    intro = t.clip("intro")
    intro.trim(1.0, 5.0)
    # Bundled text-card; stores the caption in params.content.
    t.add_text("Chapter one", at=intro.end, hold=2, id="ch1")

try:
    r = tl.commit(tighten_intro, label="Tighten intro", idempotency_key="tighten-intro-ep01")
except CommitConflict as err:
    r = tl.retry(err, tighten_intro)
print(r["summary"])
```

The function runs on the latest timeline. For a confirmed moved outcome, `tl.retry`
can re-evaluate the function on top of that edit. For an unresolved attempt,
follow [Editing a timeline](#editing-a-timeline) instead.

## Create a timeline

```bash
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines create --project <project> --slug <timeline> --name "Opening"
python3 -c '
from astrid.sdk.timeline.api import Timeline; tl = Timeline.open("<project>", "<timeline>")
clips = [("<clip-one>", 0), ("<clip-two>", 4)]; tl.commit(lambda t: [t.add(path, at=at, track="V1") for path, at in clips], label="Add clips", idempotency_key="opening-clips")'
```

Add files in one commit so one undo removes them. `t.add(path)` imports or reuses media by digest; pre-importing is optional.
Set the canvas at creation with `--canvas WxH` (default 1920x1080; vertical: `--canvas 1080x1920`); it cannot change after that yet.
From a source checkout, run the CLI as a Python module instead of the launcher; see [running from source](https://github.com/banodoco/astrid-agent/blob/main/docs/setup/run-from-source.md).

## Look and report

```bash
"${XDG_DATA_HOME:-$HOME/.local/share}/astrid/run-astrid" timelines visualize <timeline> --project <project> --at 0
```

For a vague span such as "the intro", look first, clarify, then edit. Report the
edit summary, what you inspected, and the editor link. Build it from the ids:
`https://astrid.haus/tools/video-editor?project=<project-id>&timeline=<timeline>`
for installed setups, or `http://127.0.0.1:5180/tools/video-editor?project=<project-id>&timeline=<timeline>`
from source. Then ask a specific question about it, after every change unless the
person chose a lighter cadence or said not to. Render when asked, or when they cannot
use the App.

Load `timeline-narrated` for words, beats, shots, or music beds;
`timeline-review` when a person approves exact values first; `timeline-series`
for one edit across many timelines.
Load `timeline-shots` to label sections, reuse shots, and arrange occurrences.
