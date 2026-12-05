# Timeline Visualize

This private backend implements the canonical `timelines visualize` operation.
It produces deterministic evidence by capturing bounded frames from the exact
admitted composition or reusing matching captured evidence. It is not a public
capability and must not be invoked directly. The output is evidence, not a
second timeline authority.

Use the canonical [Astrid timeline skill](../../../timeline/docs/SKILL.md) for
the end-to-end workflow and the [timeline cookbook](../../docs/references/timeline-cookbook.md)
for examples. Runtime keeps this executor registered as an internal execution
backend; it is never bound to or recorded in a timeline `manifest.json`.

## Window sheets and specialist views

The base view follows the requested window:

- No window shows the whole film, one tile per cut.
- `--range START..END` makes a scan. Consecutive identical frames collapse into
  a red HOLD tile, with findings below the frame grid.
- `--at TIME` or `--frame N` shows one large frame.
- `--cut N` makes that cut's motion sheet.

`--show audio`, `--show words`, and `--show tracks` add time-aligned strips
below the frames on the same page. `--hide` removes strips. Comma lists are
supported, and `--layer NAME` adds another registered layer. Defaults scale
with the frame count; `--columns` and `--size WIDTHxHEIGHT` let callers choose
the grid. Presets `motion`, `beat`, `cut`, `compare`, `overview`, `scan`, and
`frame` remain available for specialist sheets.

The `sync` layer combines audio levels, word/music/sound-effect rows, and
media/data track lanes with entry markers. The `audio`, `words`, and `tracks`
layers expose those parts independently for window sheets. Each returns a data
panel aligned to the grid width and selected time window.

```bash
python3 -m astrid timelines visualize main --project demo
python3 -m astrid timelines visualize main --project demo --range 10..20 \
  --show audio,words,tracks --columns 6
python3 -m astrid timelines visualize main --project demo --at 5.3 --size 1920x1080
python3 -m astrid timelines visualize main --project demo --cut 17
```

Frame capture uses bounded frames from the exact admitted composition and does
not create a full video. Capture runs as a host task. The frame index records
evidence source, requested and resolved frame/time, revision identity,
renderer, and resolution. `--plan` reports the requested evidence without
capture. Rerun a denser scan when you need frames that were not captured.

## Offline inspection

The materialized `manifest.json` supports bounded, runtime-free inspection:

```bash
python3 -m astrid timelines inspect --manifest <manifest_path> --section summary
python3 -m astrid timelines inspect --manifest <manifest_path> --section cards --limit 5
```

Sections are `summary`, `pages`, `cards`, `placements`, `audio`, and
`boundaries`. Selectors and half-open ranges are explicit, responses are capped
at 8 KiB, and `next_cursor` continues a query without loading the full JSON.
The receipt contains projections and hashed sidecar references; the frozen
snapshot remains a verified provenance sidecar.

## Read-only contract

The executor reads timeline rows/config/history from the workspace runtime and
materializes an attempt-local snapshot for rendering. It does not read or
repair project timeline files, append events, or update
`manifest.json.contributing_runs`. Existing timeline files remain outside the
product authority boundary.

The managed run ledger owns operational identity and retention. Its metadata
contains sorted `timeline_ids`, `evidence: true`, and the executor contract
digest. Run GC preserves evidence runs by default; removing them requires an
explicit evidence-inclusive GC pass with `--apply` (ledger-level tooling, not
a gateway command).

## Pack layout

The SDK verifies and extracts the published evidence bundle into a
deterministic project cache. Extraction stages files in a hidden sibling
directory and publishes only after every member passes integrity checks. The
runtime objects remain the durable authority, and the result manifest covers
every member. Local cache deletion does not change render authority; the view
can be rehydrated from the published bundle and its digest identities.
