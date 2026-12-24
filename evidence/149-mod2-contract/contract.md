# Plan 149 MOD-2 — Candidate contract (`astrid.signal/candidate-1`, `binding_version: 2`)

**Plan:** Composable signals and modulation (Plan 149), card **MOD-2** — "Specify the smallest transferable result and the authoring surface", route **S**, depends on MOD-1.
**Revision under specification:** `schema: astrid.signal/candidate-1` and `binding_version: 2` — the candidate revision that `149-RS1` evaluates. It is **not frozen**; the review may change it, and a change updates the version and replays the consumers deliberately.
**Status of these definitions:** normative for the candidate only. No persisted format exists before `149-RS1` passes, and no creator-authored field here may be added without going through that review.

### Citation convention

| Short tag | Full source (authority) |
| --- | --- |
| `[inputs.md §Worked example]` | `plans/149-composable-signals-and-modulation/inputs.md`, section `### Worked example` (the YAML block and the trailing normative note). |
| `[inputs.md §Technical questions …]` | `inputs.md`, section `### Technical questions to resolve by experiment` (cite the row title). |
| `[inputs.md §Approach]` / `§Challenge` / `§Prior art` / `§Proof and limits` | `inputs.md`, section `## Planning evidence`, the named paragraph. |
| `[inputs.md §Counterexamples …]` | `inputs.md`, section `### Counterexamples to keep` (numbered item). |
| `[plan.md §<bold lead>]` | `plan.md`, the bold-led paragraph of the named `##` section, e.g. `§Existing work and decision → "One pipeline, three stages"`, `§Pre-RS1 host-neutral resource contract → "Generic resource expression"`. |
| `[tasks.md MOD-n]` / `[tasks.md RS1]` | `tasks.md`, the task-table row with that id. |
| `[tasks.md §149-RS1 evidence bar Tnn]` | `tasks.md`, section `### 149-RS1 evidence bar (T01–T34)`, bullet `Tnn`. |
| `[tasks.md §Plan 140 cases dispatched …]` | `tasks.md`, section `### Plan 140 cases dispatched` (the named card row). |
| `[tasks.md §Changes while upstream work is moving]` | `tasks.md`, that section. |
| `[agent @ 6ad208bee]` | `banodoco/astrid-agent` checkout `release/19/plan-149`, HEAD `6ad208bee`, file path given inline. |

`MUST` / `MUST NOT` / `SHOULD` / `MAY` are used in the RFC 2119 sense. Anything that is a clarification rather than a transcription of the sources is marked `[MOD-2 proposes]`. Operation names (`dial.mix@1`, `rhythm.detect`, `rhythm.scurve@1`) and numeric constants appear only where the sources already contain them.

## 1. Signal

A **Signal** is the producer-authored record of *what changes, and when* — authored or measured, never declared by a consumer `[plan.md §Decided scope (D1)]`, `[plan.md table under §Existing work and decision]`. The candidate shape is the `signal:` block of the worked example `[inputs.md §Worked example]`.

A Signal MUST carry every field below. Unless a source is cited for a constraint, the field name and the example value are taken verbatim from `[inputs.md §Worked example]`.

- **`schema`** — MUST be `astrid.signal/candidate-1` for this revision `[inputs.md §Worked example]`.
- **`id`** — a stable producer-chosen identity (`kick_events_v1` in the example). Bindings and overrides refer to the signal by this `id`; producers publish it `[plan.md table under §Developer extension surface]`.
- **`kind`** — MUST be `events` or `curve` `[inputs.md §Worked example]`. v1 supports time-stamped events and scalar curves `[plan.md §Proposed first release]`.
- **`source`** — `{digest, stream, decode_policy}` `[inputs.md §Worked example]`. `source` + `stream` + range + `decode_policy` + implementation + settings together form the **analysis key** that decides cache reuse — one of five identities that MUST stay apart `[plan.md §Five identities, kept apart]`.
- **`time_authority`** — REQUIRED, and MUST be **declared by the producer, never inferred**: the example's own comment is "declared by `@signal`, never inferred" `[inputs.md §Worked example]`; "each `@signal` declares its **time authority** (`decoded_audio`, `cfr_video_frames`, …) and a consumer refuses on that authority rather than on the producer's type" `[plan.md §One pipeline, three stages]`.
  - **Values named in the plan:** `decoded_audio` and `cfr_video_frames` `[inputs.md §Worked example]`, `[plan.md §One pipeline, three stages]`, `[tasks.md MOD-4]`. A constant-frame-rate **rehearsal-video movement curve** additionally carries a **frame-index** time authority and makes no onset-accuracy claim (the analyser is MOD-10) `[plan.md §Proposed first release]`, `[tasks.md MOD-4]`. The plan's own enumeration is open (`…`), but every value MUST be declared, not inferred, and a consumer MUST refuse an authority it does not support **by name**.
  - v1 exact sync is limited to "decoded audio at a constant positive speed, constant frame rate and a single H3 pass"; "optical flow, MIDI, VFR, live OSC and generated-time beat bindings need their own time authority; refuse exact sync and name the missing authority rather than approximating it" `[inputs.md §Technical questions → "Which sources are in scope for exact sync?"]`, `[tasks.md MOD-4]`.
  - v1 advertises neither `reference_media_time` nor `out_of_canvas_position`; anything needing one MUST bring its own time authority instead of inheriting a clock v1 never offered `[plan.md §Pre-RS1 host-neutral resource contract → "Removed clocks"]`.
- **`timebase`** — a **rational** rate plus a **half-open** range: `{rate: [48000, 1], range: [0, 240000]}` `[inputs.md §Worked example]`. The host fills the rational timebase `[plan.md §Developer extension surface]`. Rational ticks do not repair timestamps already rounded to milliseconds, so the timebase MUST be declared rather than reconstructed by rounding `[plan.md §One pipeline, three stages]`, and local and composition time MUST stay separate `[inputs.md §Coverage of the cited sources → Teimlein]`.
- **`quantity`** — what is measured (`kick_onset`); a physical/derived quantity, distinct from unit, normalization and resolution `[inputs.md §Worked example]`, `[plan.md §One pipeline, three stages]`.
- **`unit`** — the unit of the values (`normalized`) `[inputs.md §Worked example]`.
- **`normalization`** — `{range, rule}` (`{range: [0, 240000], rule: min_max}`) `[inputs.md §Worked example]`.
- **`observation_resolution`** — the observation granularity (`480`). It MUST NOT be used to infer timing uncertainty or a time authority `[inputs.md §Worked example]`.
- **`timing_uncertainty`** — MUST be `unknown`, and "never inferred from resolution or time authority" `[inputs.md §Worked example]`; uncertainty defaults to `unknown` in the authoring envelope `[plan.md §Developer extension surface]`.
- **payload** — `events: [{id, at, value}]` when `kind: events` (`[{id: k1, at: 3000, value: 1}]`); each event keeps a durable `id` because event identity survives holds, padding and overlapping windows `[inputs.md §Worked example]`, `[tasks.md §Changes while upstream work is moving]`. When `kind: curve` the payload is `keys: [{at, value}]`, mirroring the override layer's key shape `[MOD-2 proposes]` — the sources support "time-stamped events and scalar curves" `[plan.md §Proposed first release]` and show the `{at, value}` key shape only in the override layer `[inputs.md §Worked example]`.
- **`made_by`** — provenance: `{action, digest, settings}` (`{action: rhythm.detect, digest: …, settings: …}`); the host fills provenance and settings `[inputs.md §Worked example]`, `[plan.md §Developer extension surface]`.

**Invariants.** Resolution, timing uncertainty, quantity and normalization MUST stay distinct facts `[plan.md §One pipeline, three stages]`. A Signal MUST be a **stateless pure function of sigma or clip time**: the same step evaluates to the same value whether it runs once, is repeated or is skipped, so no per-step call-counting machinery is part of the contract `[plan.md §Post-review simplifications → "Signals are stateless pure functions of sigma or clip time"]`, `[tasks.md MOD-2]`. A kick list MUST NOT be reported as a beat grid, and no operator input is named a grid `[inputs.md §Worked example §note]`, `[plan.md §Boundaries this revision fixes]`.

**Authoring envelope.** The SDK entry point `astrid/sdk/signals.py` carries `@signal(kind=..., quantity=..., time_authority=...)`, with the host filling digests, rational timebase, provenance, settings and UI parameter controls, and uncertainty defaulting to `unknown` `[plan.md §Developer extension surface]`, `[tasks.md MOD-2]`. (The module does not exist in the pinned checkout yet — `[agent @ 6ad208bee]`, `astrid/sdk/` contains no `signals.py` — which is exactly the MOD-2 deliverable.)

## 2. Scalar samples and exact units

**A scalar sample** is one `{at, value}` pair: `at` is a time on the signal's declared rational `timebase` (never a rounded millisecond), and `value` is a plain scalar `[inputs.md §Worked example]`, `[plan.md §One pipeline, three stages]`. A curve is a list of such keys; an event is such a pair plus a durable `id` `[inputs.md §Worked example]`.

**"Exact units"** means three things, all required:

1. A sample carries its `quantity`, `unit` and `normalization` as declared facts, not as an implied convention — so a consumer never has to guess whether `3000` is a sample index or a normalized coordinate `[inputs.md §Worked example]`, `[plan.md §One pipeline, three stages]`.
2. **Scalar operations stay frozen.** `reference.strength@1` "is a number from 0 to 1"; temporal support is negotiated explicitly "instead of widening `value` in place" `[inputs.md §Worked example §note]`, `[plan.md §One pipeline, three stages]`. A numeric parameter gains no new capability merely by being numeric `[plan.md §Later extensions]`.
3. **Unit incompatibility is refused at admission.** The candidate test rejects "cycles, **incompatible units** and duplicate writers" `[tasks.md MOD-2]`.

**Outside-range rule (required behaviour).** The contract keeps two distinct, both-required rules:

- **At projection (per target, pack-declared).** How a sample that falls outside the target's declared domain is handled is the **pack's** field to declare in the target descriptor: the worked example sets `outside: clamp` alongside `padded: pad_with_last_value` `[inputs.md §Worked example]`, and the sampling spec is what `Project` applies `[plan.md §One pipeline, three stages]`. The creator MUST NOT choose this behaviour — the pack owns `projection` `[inputs.md §Worked example §note]`.
- **On a frozen scalar operation (refuse, never coerce).** A value authored against an operation like `reference.strength@1` that is outside its declared domain MUST be **refused**: "Strength refuses an object, a numeric string, a boolean, an **out-of-range number** and an unpermitted null. **Never default or coerce.**" `[tasks.md §Plan 140 cases dispatched → SM-5, SM-7a]`. Likewise a dynamic binding sent to a scalar-only operation MUST be refused **before submission** (T14) `[tasks.md §149-RS1 evidence bar T14]`.
- `[MOD-2 proposes]` the disambiguation of the two: the descriptor's `outside` field governs **projection-time** samples that the target's declared domain rejects (clamp in the candidate), whereas SM-5/SM-7a's refusal governs a **value authored directly** on a frozen scalar operation. In both cases the outcome is declared (by the pack or by the operation), never silently chosen per use.

**Held frames.** A held frame MAY repeat a value but MUST NOT refire its event `[plan.md §One pipeline, three stages]`. For the HP-4 example `[0, 1, 1, 2]` both held frames read the same curve value; the recovery form is `[0, 1, 3]`, and an event keeps its identity across the hold (T10) `[tasks.md §149-RS1 evidence bar T10]`, `[tasks.md §Changes while upstream work is moving]`. Neither padding nor overlapping window context may create an extra beat `[tasks.md §Changes while upstream work is moving]`.

## 3. Overrides

Drawn overrides are a **separate layer, not part of the analysed signal** `[inputs.md §Worked example]`.

- **Shape.** `{signal: <id>, match: {…}, keys: [{at, value}]}` — `{signal: kick_events_v1, match: {time_authority: decoded_audio, source_digest: sha256:…}, keys: [{at: 3000, value: 1.0}, {at: 8000, value: 0.4}]}` `[inputs.md §Worked example]`. `at` is on the same declared timebase as the signal `[inputs.md §Worked example]`.
- **Match key.** The `match` object is `{time_authority, source_digest}` — the override is bound to the authority and source it was drawn against, not to a re-derived curve `[inputs.md §Worked example]`.
- **Re-match rule after a song swap.** After re-analysis on a song swap, an override that **still matches** its signal's `time_authority` and `source_digest` is **kept**, and the rest are **flagged for the creator** — never silently discarded `[plan.md §Five identities, kept apart]`, `[inputs.md §Worked example §note]`, `[tasks.md MOD-3]`.
- The overrides layer is distinct from the binding's `overrides` block (§4): this layer edits the signal, that block narrows a target field the target explicitly exposes.

## 4. Binding

A **Binding** is what the creator writes: *how one drives the other* `[plan.md table under §Existing work and decision]`. The creator writes only `target`, `input.source`, `shape` and the overrides the target exposes — nothing else `[plan.md §One pipeline, three stages]`.

- **`binding_version`** — MUST be `2` for this candidate `[inputs.md §Worked example]`; `149-RS1` approves or rejects `astrid.signal/candidate-1` together with `binding_version: 2`, "because a late change would redo every consumer" `[tasks.md RS1]`.
- **Exactly one primary source.** "One primary source per binding" `[inputs.md §Worked example §note]`; v1 keeps "exactly one dynamic axis per binding, alongside the fixed `blocks` and `progress` selectors" `[plan.md §Pre-RS1 → "One dynamic axis, target-declared multi-parameter composition"]`.
- **`input.source`** — MUST be a full reference, either `{signal: <id>, follow: <occurrence>}` or `{pinned: <digest>}`, and **never a bare name** such as the old `kick_grid`, "so a song swap recomputes against the current source rather than a stale one" `[inputs.md §Worked example §note]`. Bindings **follow the song by default and pinning is explicit**; sliding, trimming or gaining inside the analysed coverage only reprojects `[plan.md §Five identities, kept apart]`.
- **Auxiliary inputs are typed references too.** Auxiliary operator inputs are typed signal references included in the **projection key**; "every input — primary or auxiliary — is a full reference … never a bare name" so a song swap recomputes them against the current source `[plan.md §One dynamic axis per binding in v1]`, `[inputs.md §Worked example §note]` (proved by T27) `[tasks.md §149-RS1 evidence bar T27]`.
- **`input.kind`** — `signal` in the candidate `[inputs.md §Worked example]`.
- **`shape`** — an ordered list in which **the drawn envelope comes first, then pack operators**: `shape: [{envelope: {attack: 2, release: 12}}, {use: rhythm.scurve@1, with: {tension: 0.4}, inputs: {sidechain: {signal: energy_curve_v1, follow: song_occurrence_2}}}]` `[inputs.md §Worked example]`. The core `shape` list stays closed but accepts pack-owned pure operators as `{use: mypack.op@1, with: {...}, inputs: {...}}` with named multiple inputs (sidechains), no I/O and no undeclared randomness `[plan.md §Developer extension surface]`, `[tasks.md MOD-2]`. Creative mixing belongs upstream in operators `[plan.md §One dynamic axis per binding in v1]`.
- **`overrides`** — "the artist may only touch fields the target **explicitly exposes**", e.g. `mix: {range: [0, 0.6]}` `[inputs.md §Worked example]`. `[MOD-2 proposes]` the normative consequence that a field the target does not expose is refused rather than silently dropped; the sources state the permission ("may only touch") and require that "every refusal names **both conflicting controls and one concrete remedy**" `[plan.md §One writer per artifact]`. The contract test rejects duplicate writers on one exposed field `[tasks.md MOD-2]`.
- **`target`** — `{family, instance, field, operation, version}` (`{family: dial, instance: rack_1/row_b, field: mix, operation: dial.mix, version: 1}`) `[inputs.md §Worked example]`. `dial.mix@1` is **illustrative; no such public operation exists yet** `[inputs.md §Worked example §note]`.
- **Projection is not the creator's.** "Projection belongs to the pack's target descriptor, not the creator's binding" `[plan.md §One pipeline, three stages]`; see §5.

## 5. Target descriptor

The **pack declares the target and its sampling spec; the consumer owns projection** `[inputs.md §Worked example]`. The descriptor below is taken **verbatim** from the worked example `[inputs.md §Worked example]`:

```yaml
target_descriptor:
  target: dial.mix@1
  sampling:
    stage: project
    axis: frame
    origin: clip_start
    cells: h3_groups
    reduction: mean
    interpolation: hold
    event_assignment: floor        # an event lands in the cell that contains its start time
    precision: f32
    held: repeat_value_no_refire
    kept: keep_event_ids
    padded: pad_with_last_value
    outside: clamp
  lowering: {preset: scalar_per_h3_group}
```

Field-by-field constraints:

| Field | Candidate value | Constraint and source |
| --- | --- | --- |
| `stage` | `project` | `Project` turns the signal, the exact time map and the consumer's sampling spec into coefficients that retain event IDs `[plan.md §One pipeline, three stages]`. |
| `axis` | `frame` | The axis the spec samples; part of the projection identity `[plan.md §Post-review simplifications → "The projection identity is (`occurrence`, `axis`, `origin`, frame map, `reducer`)"]`. |
| `origin` | `clip_start` | The axis origin; part of the projection identity (ibid.). |
| `cells` | `h3_groups` | Grouping is **data** on the wire, not an H3 core term — the `Wan` probe proves "a non-H3 resource groups temporally through data, not an H3 core term" `[tasks.md §Pre-RS1 resource contract probes]`. |
| `reduction` | `mean` | The **target-owned reducer**: Kent's envelope keeps `peak`, a Dial keeps `mean`, a third target may declare `center`; "no author ever names one" `[plan.md §Post-review simplifications]`, `[tasks.md MOD-2]`, `[tasks.md MOD-4]`. |
| `interpolation` | `hold` | Held frames use the held rule below `[plan.md §One pipeline, three stages]`. |
| `event_assignment` | `floor` | "`event_assignment` (floor in v1)"; an event lands in the cell that contains its start time `[plan.md §One pipeline, three stages]`, `[inputs.md §Worked example]`. Sampling 17000 at 48 kHz against 24 fps H3 gives frame 8.5 → group 2; rounding half up would give group 3 `[tasks.md §149-RS1 evidence bar T04]`. |
| `precision` | `f32` | Declared by the pack, so retargeting cannot carry the wrong precision `[inputs.md §Worked example §note]`. |
| `held` | `repeat_value_no_refire` | A held frame may repeat a value but must never refire its event `[plan.md §One pipeline, three stages]`. |
| `kept` | `keep_event_ids` | Coefficients retain event IDs so lineage survives collision and hold `[plan.md §One pipeline, three stages]`, `[tasks.md §149-RS1 evidence bar T12]`. |
| `padded` | `pad_with_last_value` | Padding is explicit and pack-declared; T11 sweeps 120 visible frames into 124 sampled and requires "an explicit padding policy" that creates no extra beat `[tasks.md §149-RS1 evidence bar T11]`, `[tasks.md §Changes while upstream work is moving]`. |
| `outside` | `clamp` | Pack-declared out-of-domain behaviour (§2) `[inputs.md §Worked example]`. |
| `lowering.preset` | `scalar_per_h3_group` | Lower turns the coefficients into the consumer's real representation `[plan.md §One pipeline, three stages]`. Permitted presets are `scalar_per_frame`, `scalar_per_h3_group`, `constant_only`, `events_per_frame`, plus a **custom-lowering escape hatch** `[plan.md §Developer extension surface]`, `[tasks.md MOD-2]`, exercised by T29 `[tasks.md §149-RS1 evidence bar T29]`. Colour uses `events_per_frame` (or explicit custom lowering) because the FFmpeg renderer consumes discrete events `[tasks.md MOD-4]`. |

The descriptor is what keeps retargeting honest: "retargeting from a Dial (mean) to Kent (peak) must not carry the wrong reduction" `[inputs.md §Worked example §note]`. The pack also owns the **observed-application report** `[plan.md table under §Developer extension surface]`.

## 6. Capability negotiation and address-per-use

**How a target advertises what it accepts.** Quoting the plan:

- A requirement is "a stable, namespaced, versioned target ID that resolves through a host-supplied **plural** footprint and declared capabilities, **never a single hard-coded slot**" `[plan.md §Pre-RS1 host-neutral resource contract → "Generic resource expression"]`.
- "The **resource vocabulary is versioned independently of the core schema**: H3's terms live in the H3 adapter, and a **required resource the host does not know is refused by name** rather than defaulted or ignored." (ibid.) The invented-third-party probe proves exactly this: an unseen resource name composes deterministically and a conflicting second writer is refused by name, with **zero core wire-format edits** `[tasks.md §Pre-RS1 resource contract probes]`.
- "**Arbitration is deterministic dispatch to a named policy**, so two writers over one slot get a defined rule or an intelligible refusal, never silent last-writer-wins." (ibid.; T31) `[tasks.md §149-RS1 evidence bar T31]`.
- A target **declares whether and how independently bound parameters compose**; "a target that does not declare the combination refuses it before sampling", and reference time is explicitly **not** clip time `[plan.md §Pre-RS1 → "One dynamic axis, target-declared multi-parameter composition"]` (T34) `[tasks.md §149-RS1 evidence bar T34]`.
- "The host supplies the frame map, and a **one-to-many canvas-to-sampled map is refused by name**." `[plan.md §Pre-RS1 → "Host-supplied frame map and receipts"]`, `[tasks.md MOD-4]` (T33) `[tasks.md §149-RS1 evidence bar T33]`.
- "Receipts separate `scheduled` from `fired` — any provider that can skip an inner call declares `may_skip_inner: true` — and `declared` from `observed`, so a scheduled-but-skipped step is never reported as influence." `[plan.md §Pre-RS1 → "Host-supplied frame map and receipts"]`, `[tasks.md MOD-9a]` (T32) `[tasks.md §149-RS1 evidence bar T32]`.
- Capability negotiation is itself a named RS1 challenge surface: RS1 must "challenge state ownership, time bases, optional dependencies, **capability negotiation** and whether the examples require host exceptions" `[tasks.md RS1]`.
- Every refusal names **both conflicting controls and one concrete remedy** `[plan.md §One writer per artifact]`.

**How each use is addressed.**

- "**Each editable leaf has its own address**, so Context Smashing's two mixes stay separate fields that resolve to one reducer, and two uses of one provider stay two occurrences." `[plan.md §Five identities, kept apart]`
- "**Stable reference occurrence IDs.** Every reference occurrence carries a durable ID that survives reorder, retry and removal. Positional indices are refused as durable identities, because more than one producer can append into the same list — a modulation/reference producer such as RefMod, timed references, and host continuation — so an index means different things in different producers and after any edit." `[plan.md §Pre-RS1 → "Stable reference occurrence IDs"]`
- The same provider with the same asset bound twice stays **two occurrences with two independent effective applications** (T02), and unsupported saved rows are preserved with an explicit reset `[tasks.md §149-RS1 evidence bar T02]`, `[tasks.md §Plan 140 cases dispatched → SM-5]`.
- The **projection identity** is (`occurrence`, `axis`, `origin`, frame map, `reducer`), and the reducer is **target-owned**, so one signal projects differently per target "without the creator ever choosing a reduction" `[plan.md §Post-review simplifications]`, `[tasks.md MOD-4]`, `[tasks.md RS1]`.
- A pack-namespaced target (e.g. `camrig.orbit@1`) MUST appear in both UI and agent discovery from its descriptor alone, with zero core edits `[tasks.md MOD-2]`, `[tasks.md MOD-8]`, `[plan.md §Completion]`.
- The five identities stay apart: **analysis key**, **observation digest**, **projection key** (including any pack operator implementation digest), **execution identity** (including the resolved seeds and the mask digest) and **attempt identity** `[plan.md §Five identities, kept apart]`, `[tasks.md MOD-5]`.

## 7. Host-neutral `operator` and `target` extension points

Both extension points are **agent-owned and host-neutral**: "a pack registers an agent-owned `operator` and `target` point the same way `sidecar.py` discovers new points, and `registry.py::_check_protocol` must need no new `generation.machine`-style branch" `[plan.md §Developer extension surface]`, `[tasks.md MOD-2]`.

**Code basis** `[agent @ 6ad208bee]`:

- `astrid/core/extensions/sidecar.py` — "List extension manifest files in a pack folder, without importing anything"; a pack declares points at `<pack>/extensions/points/*.yaml` (kind `point`) and contributions at `<pack>/extensions/<point>/*.yaml` (kind `contribution`), with no recursion and no import. Registering a new `operator`/`target` point is therefore a **manifest-level** operation.
- `astrid/core/extensions/model.py` — `ExtensionPoint` carries `id` (`"<owner>.<name>"`), `owner`, `name`, `version`, `min_supported`, `side: Literal["client", "agent"]`, `cardinality`, `effects_allowed`, `io_allowed`, `schema`, `protocol` (`None` = data-only). The `side` and `io_allowed` fields are what let a point declare that it is host-neutral and I/O-free.
- `astrid/core/extensions/registry.py::_check_protocol` — the **only** point special-cased by id is `generation.machine`; every other point is validated generically by inspecting the protocol members and their signatures. A new `operator`/`target` point therefore needs **no new branch** — the MOD-2 requirement is satisfied by the existing generic path.

**`operator` — pure, inside `shape`.**

- Authored as `{use: <pack>.<op>@<version>, with: {...}, inputs: {...}}` `[inputs.md §Worked example]`, `[plan.md §Developer extension surface]`.
- MUST be "a **pure action** that takes Signals and emits a derived Signal", added **without changes to the core `shape` list** `[plan.md table under §Developer extension surface]`.
- MUST have **named inputs** (multiple, as typed signal references / sidechains) `[plan.md §Developer extension surface]`.
- MUST do **no I/O** and MUST use **no undeclared randomness** (an operator declaring I/O or undeclared randomness is refused) `[tasks.md MOD-2]`, `[plan.md §Developer extension surface]`.
- MUST be **recomputed under `follow`**, so a song swap recomputes the auxiliary input against the current source rather than a stale grid (T27) `[tasks.md §149-RS1 evidence bar T27]`, `[plan.md §Developer extension surface]`.
- Its **contribution digest covers its code, not just its manifest**, and **enters the projection key**; "the evaluated output is **frozen with each take** so removing the pack never breaks a retry" (T28: retry with the frozen output succeeds, regenerate refuses the operator by name) `[plan.md §Developer extension surface]`, `[tasks.md MOD-2]`, `[tasks.md §149-RS1 evidence bar T28]`.
- "If an operator needs I/O, models or hidden state it **becomes an action** with the same recompute rule." `[inputs.md §Technical questions → "When may pack code run inside a binding?"]`

**`target` — pack-namespaced.**

- A pack target supplies "descriptor, sampling spec, lowering preset and observed-application report", with **no changes to producers** `[plan.md table under §Developer extension surface]`.
- Targets are **namespaced and versioned** (e.g. `camrig.orbit@1`) and carry a lowering preset (`scalar_per_frame`, `scalar_per_h3_group`, `constant_only`, `events_per_frame`) plus a **custom-lowering escape hatch**, "which replaces the host-owned operation table the current reference-shaped seam depends on" `[plan.md §Developer extension surface]`, `[tasks.md MOD-2]`.
- `provider.schema.json`'s `occurrence.components` is **optional** for non-media targets such as `camrig.orbit@1` `[tasks.md MOD-2]`, `[tasks.md MOD-5]`.
- The open `providers/reference_contract.py` (defined by MOD-2, implemented by MOD-5) makes `HOST_OPERATIONS` resolve **from pack descriptors** instead of only the hardcoded `reference.strength@1` `[tasks.md MOD-2]`, `[tasks.md MOD-5]`. (Neither file exists in the pinned checkout yet — `[agent @ 6ad208bee]`.)

**What is NOT in the kernel (explicit).**

1. **No host-specific term.** "No H3 term, node name or pack identity appears in the core wire format." `[plan.md §Pre-RS1 host-neutral resource contract]`
2. **No fixed resource list.** The kernel freezes "**how** a resource requirement is expressed, never a fixed list of H3 resource names." (ibid.)
3. **No single hard-coded slot.** Resolution always goes through the host-supplied **plural** footprint. `[plan.md §Pre-RS1 → "Generic resource expression"]`
4. **No host-owned operation table.** Pack-namespaced targets with lowering presets replace it. `[plan.md §Developer extension surface]`
5. **No per-step call counting.** "There is **no per-step call-counting machinery**", and "no step counter is trusted in place of the engine's own record". `[plan.md §Post-review simplifications]`, `[tasks.md MOD-9a]`, `[tasks.md MOD-9b]`
6. **No removed clocks.** Neither `reference_media_time` nor `out_of_canvas_position` is advertised. `[plan.md §Pre-RS1 → "Removed clocks"]`
7. **No spatial-mask vocabulary in v1.** A spatial attention mask is never confused with a temporal `hold` and refuses cleanly in v1. `[tasks.md §Pre-RS1 resource contract probes]`, `[inputs.md §Pre-RS1 resource contract probes]`
8. **No detection model.** Detection belongs to the optional `rhythm` pack, the `understanding` pack is untouched, and a kick list is never reported as a beat grid. `[plan.md §Boundaries this revision fixes]`, `[inputs.md §Approach]`
9. **No new `model.py` status.** "`model.py`'s status set stays closed (`active | experimental | deprecated`)". `[plan.md §Developer extension surface]`
10. **No projection ownership.** "The pack, not the creator, owns `projection` (cells, reduction, precision, held and `event_assignment: floor`)". `[inputs.md §Worked example §note]`
11. **No implicit core review bypass.** "Only a genuinely new socket, clock or write surface needs core review" — and anything that does need one "returns to core review" rather than being smuggled in as a pack operator. `[plan.md §Developer extension surface]`, `[inputs.md §Technical questions → "When may pack code run inside a binding?"]`

## 8. Open questions

The technical questions that remain open, transcribed from `[inputs.md §Technical questions to resolve by experiment]`, with the evidence that would close each. A row is closed only when that evidence is recorded: **row 1 is closed by the retained P4 result** (see below), while the remaining rows stay open — the 22 December checks "did not run an installed Astrid GPU job", and the plan still records that the four resource-contract probes "are plan-level CPU fixtures on a private harness; none has been run" `[inputs.md §Proof and limits]`.

| # | Open question | What closes it (evidence) | Task hook |
| --- | --- | --- | --- |
| 1 | Action-result **handle** or typed **curve asset**? | **Closed — store a typed curve asset and keep the action-result handle as a reference.** The required side-by-side comparison is recorded (`evidence/149-mod2-contract/comparison.md`), and the retained **P4** run reports the managed curve asset beating the action-result handle on every named axis for one constant-only reference, two Dials and one colour effect — the plan's own rule, applied. Evidence: the Wave-1 handoff comment `astrid-dev#5476#issuecomment-7957812008` (22 December 2026); the P4 raw output is **not** kept in this repository. | MOD-2; P4 `[tasks.md MOD-2]` |
| 2 | How can a song drive motion **silently**? | Reading a selected authorized range for analysis independently of audible output and H3 conditioning. If the only available input adds a guide or changes the soundtrack, stop that route and extend the source contract — never silently add an audio reference. | MOD-3; T24 `[tasks.md §149-RS1 evidence bar T24]` |
| 3 | Can a Dial consume **precomputed** data? | Translating projected samples to step keys when equivalent, comparing holds, normalized duration, audio protection, precision and payload size. A dedicated curve input is added only if the translation loses fidelity or becomes impractical. | MOD-7 |
| 4 | Can **two providers stack**? | Building the call order and worst-case evaluations per step before submission. Unknown ordering, overlapping writes or an unbounded total require refusal; verified independence can simplify budgeting. | MOD-9b; T22, T34 `[tasks.md §149-RS1 evidence bar T22, T34]` |
| 5 | Will the **motion adapter transfer**? | Checking Kent's FL2VA example against the selected Ref2VA route separately. If keys, token layout, base weights or quality differ, restrict support to a proven combination and report the gap; separate Audio-CFG needs an audio-latent and preservation design, so v1 counts its cost only. | MOD-6; MOD-9b |
| 6 | **When may pack code run** inside a binding? | Pure operators only — named inputs, no I/O, no undeclared randomness, recomputed under `follow`, output frozen with each take. An operator needing I/O, models or hidden state becomes an action with the same recompute rule; a target needing a genuinely new socket, clock or write surface returns to core review. | MOD-2 SDK; P5; T27/T28 `[tasks.md §149-RS1 evidence bar T27, T28]` |
| 7 | How much proof does a **local draft** need? | A draft runs immediately with an "application unobserved" warning while timing, conflict, permission and spend checks still apply. A draft cannot be published or support a sync claim; promotion waits until `pack check` reports every requirement as met. | MOD-2b; T30 `[tasks.md §149-RS1 evidence bar T30]` |
| 8 | How are **colour collisions** resolved? | Advancing state for every event and emitting the final colour for that frame, preserving event lineage. If dropping a cue would shift every later colour or break the integrated-composition proof (T12), keep the advancing rule. | MOD-4; T12 `[tasks.md §149-RS1 evidence bar T12]` |
| 9 | Which sources are **in scope for exact sync**? | Decoded audio at constant positive speed, constant frame rate and a single H3 pass; a constant-frame-rate rehearsal video also qualifies as a movement curve with frame-index time authority and no onset-accuracy claim. Optical flow, MIDI, VFR, live OSC and generated-time beat bindings need their own time authority — refuse exact sync and name the missing authority rather than approximating it. | MOD-4 |
| 10 | Is a **private feasibility slice** enough for completion? | No — it proves timing, refused routes and one private fixture only. Completion needs a real Dial, a compatible motion LoRA, exact colour, bounded stacking and live qualification, and the slice's own format is deleted afterwards. | MOD-11a/11b; R `[plan.md §Completion]` |

Two further items are pending rather than technical, and both gate persisted work: the **review budget** ("the owner confirms the review budget, which is separate from the Wave 1 investigation authorization") and **no plan run is authorized** yet `[inputs.md §Review rounds]`, `[inputs.md §Run start]`.

---

### Verbatim source: the worked example `[inputs.md §Worked example]`

Reproduced exactly as it appears in `plans/149-composable-signals-and-modulation/inputs.md`; it is **not frozen** and `149-RS1` evaluates it.

```yaml
signal:
  schema: astrid.signal/candidate-1
  id: kick_events_v1
  kind: events                 # or curve
  source: {digest: sha256:…, stream: a0, decode_policy: …}
  time_authority: decoded_audio   # or cfr_video_frames, …; declared by @signal, never inferred
  timebase: {rate: [48000, 1], range: [0, 240000]}   # half-open
  quantity: kick_onset
  unit: normalized
  normalization: {range: [0, 240000], rule: min_max}
  observation_resolution: 480
  timing_uncertainty: unknown  # never inferred from resolution or time authority
  events: [{id: k1, at: 3000, value: 1}]
  made_by: {action: rhythm.detect, digest: …, settings: …}

# Drawn overrides are a separate layer, not part of the analysed signal.
overrides:
  signal: kick_events_v1
  match: {time_authority: decoded_audio, source_digest: sha256:…}
  keys: [{at: 3000, value: 1.0}, {at: 8000, value: 0.4}]

# The creator writes only the target, the source and shape; the pack owns projection.
binding:
  binding_version: 2
  target: {family: dial, instance: rack_1/row_b, field: mix, operation: dial.mix, version: 1}
  input:
    kind: signal
    source: {signal: kick_events_v1, follow: song_occurrence_2}   # one primary source; or {pinned: sha256:…}
    shape: [{envelope: {attack: 2, release: 12}},                 # the drawn envelope comes first
            {use: rhythm.scurve@1, with: {tension: 0.4},
             inputs: {sidechain: {signal: energy_curve_v1, follow: song_occurrence_2}}}]
  overrides:                      # the artist may only touch fields the target explicitly exposes
    mix: {range: [0, 0.6]}

# The pack declares the target and its sampling spec; the consumer owns projection.
target_descriptor:
  target: dial.mix@1
  sampling:
    stage: project
    axis: frame
    origin: clip_start
    cells: h3_groups
    reduction: mean
    interpolation: hold
    event_assignment: floor        # an event lands in the cell that contains its start time
    precision: f32
    held: repeat_value_no_refire
    kept: keep_event_ids
    padded: pad_with_last_value
    outside: clamp
  lowering: {preset: scalar_per_h3_group}
```

The three sentences that immediately follow the block in the source are authoritative and are restated here for completeness: `dial.mix@1` is illustrative and no such public operation exists yet; scalar operations stay frozen (`reference.strength@1` is a number from 0 to 1) and temporal support is negotiated explicitly; one primary source per binding; auxiliary operator inputs are typed signal references included in the projection key; every input is a full reference `{signal: <id>, follow: <occurrence>}` or `{pinned: <digest>}`, never a bare name; the pack, not the creator, owns `projection`; drawn overrides sit in their own layer and are re-matched after a song swap; a kick list is never reported as a beat grid; and v1 advertises no `reference_media_time` or `out_of_canvas_position` clock `[inputs.md §Worked example §note]`.
