---
name: rhythm
short_description: "Derive a kick-event signal from an authorized selection, and keep drawn overrides in their own layer."
description: "Use the optional rhythm pack to read an authorized audio selection, derive kick events and a signal envelope, and keep drawn overrides in a separate layer that is re-matched after a song swap. Use it when you need an audio-driven signal without changing the soundtrack or the model conditioning. Before 149-RS1 this pack is fixture-level only: it reports no beat grid, no tempo and no phase it did not measure."
---

# Rhythm

The optional rhythm pack derives a **signal** from an authorized audio
selection. Detection belongs here, not in the `understanding` pack, and a kick
list is never reported as a beat grid.

## What it does

- **Reads only what was authorized.** An analysis is handed a `Selection` — a
  source digest, an optional stream and decode policy, and a half-open range on
  the decoded-audio timebase — together with the `Authorization` the creator
  granted. A selection outside it is refused by name — `selection_not_authorized`,
  `selection_out_of_range` or `selection_empty` — rather than widened.
- **Derives events, not a grid.** The producer emits `kick_onset` events with
  durable, time-derived ids. Tempo and phase are reported only when the fixture
  measured them; asking for a beat grid from a kick list is refused
  (`beat_grid_not_reported`).
- **Freezes provenance.** `made_by` carries the action, the fixture
  implementation digest and the resolved settings, so the same fixture reproduces
  the same envelope byte-for-byte.
- **Reuses the cache under the analysis key.** Source digest + stream + range +
  decode policy + implementation + settings decide reuse. The same key returns
  the first observation unchanged; a replaced source or a changed setting
  re-analyses.

## What it does not touch

Analysis reads the decoded fixture and nothing else. It adds no guide track, no
conditioning entry and no soundtrack change, so the audible output and the model
conditioning stay byte-identical. Drawn overrides are their own layer beside the
analysed signal: after a song swap an override whose `match`
(`time_authority` + `source_digest`) still holds is kept, and the rest are
flagged for the creator, never silently discarded.

## Scope before 149-RS1

This pack is **fixture-level**. It ships no installed audio-analysis adapter, no
model and no GPU job; the installed adapter lands after `149-RS1`, and it must
also close the code-digest gap MOD-2 recorded (`made_by.digest` is a fixture
implementation stamp, not a digest of the producer's code bytes).
