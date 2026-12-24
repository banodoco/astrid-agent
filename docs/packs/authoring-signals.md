# Author a signal pack

Plan 149 makes a beat, a drawn curve or a measured movement reusable: a
**producer** authors a *Signal* (what changes, and when), a pack declares a
*Target* (what can be controlled), and a creator writes a *Binding* (how one
drives the other). This guide is the published route for an **outside author**:
it shows how to add a producer and a target to your own pack with **zero edits
to Astrid's core or host**.

Nothing here is private API. The manifest surface is
[`pack.yaml`](creating-packs.md); the evaluation surface is the signal SDK at
`astrid/sdk/signals.py`. Read [Creating Astrid Packs](creating-packs.md) for the
manifest fields themselves and
[Discovery for Agents](../guides/discovery-for-agents.md) for how a cold agent
finds what you publish.

The three scenarios below are the ones the plan's completion criteria name. Each
one is a small pack; the repository's own copies live under
`tests/fixtures/authoring_packs/` and are run by
`tests/packs/test_author_docs_scenarios.py`.

## Before you start

```bash
# Scaffold a pack. Repeat --role for a mixed pack.
python3 -m astrid.core.pack.cli new acme_ops --role action

# Validate it. Validation reads the manifest as data; it never imports or runs
# your code.
python3 -m astrid.core.pack.cli validate acme_ops
```

Two rules keep authorship honest, and both are enforced for you:

- **Declare, never infer.** A producer declares its **time authority**
  (`decoded_audio`, `cfr_video_frames`, …); a consumer refuses on that authority
  rather than on your type. `timing_uncertainty` is always `unknown` and is
  never derived from resolution or authority.
- **Address, never name.** Every input is a full typed reference
  (`{signal, follow}` or `{pinned}`), never a bare name, so a song swap
  recomputes against the current source instead of a stale grid.

Your pack needs no permission for any of this, and no dependency on an Astrid
pack: everything below is manifest data plus pure Python.

## 1. A custom signal source (about ten lines)

A signal source is a pack action that publishes a Signal. Decorate it with
`@signal(kind=..., quantity=..., time_authority=...)`; the decorator records the
declaration and **never runs your producer**, and the host fills in digests, the
rational timebase, provenance, settings and UI parameter controls.

`acme_source/actions/peaks.py`:

```python
import struct
from astrid.sdk import signals as sig

THRESHOLD = 30_000


@sig.signal(kind="events", quantity="kick_onset", time_authority="decoded_audio")
def peaks(pcm: bytes, *, sample_rate: int) -> list[int]:
    """Return the sample index of each 16-bit peak, one per 10 ms window."""
    gap = sample_rate // 100
    hits = [i // 2 for i in range(0, len(pcm) - 1, 2)
            if abs(struct.unpack_from("<h", pcm, i)[0]) >= THRESHOLD]
    return [hit for index, hit in enumerate(hits)
            if index == 0 or hit - hits[index - 1] >= gap]
```

Declare it as an ordinary action in `pack.yaml` (`pack_api: "2.0"` required):

```yaml
schema_version: 3
id: acme_source
name: Acme Signal Source
version: 0.1.0
pack_api: "2.0"
actions:
  peaks:
    name: Peaks
    version: "1.0"
    description: Emit the sample index of every 16-bit peak above the detection threshold.
    invocation:
      kind: python
      path: actions/peaks.py
      function: peaks
    inputs:
      - {name: pcm, type: string, required: true, description: Raw little-endian 16-bit mono PCM bytes.}
      - {name: sample_rate, type: integer, required: true, description: Sample rate of the decoded audio, in Hz.}
    outputs: {type: object, properties: {events: {type: array, items: {type: integer}}}}
resources:
  - {kind: implementation, path: actions/peaks.py}
```

A kick list is never a beat grid: report phase and tempo only where you actually
measured them. Your source declares `quantity` (`kick_onset`), `unit`
(`normalized`) and `normalization` as distinct facts, so no consumer has to guess
what a value means.

> **Current state — your source cannot install yet.** The pack import policy
> admits only the frozen `astrid.sdk` surface
> (`frozenset(astrid.sdk.__all__)`), and the authoring module
> `astrid.sdk.signals` is **not in it**, so `from astrid.sdk import signals` is
> refused as a `deep_import`. Exposing it is a **core** change — one name in
> `astrid/sdk/__init__.py` — which is out of scope for this card. The
> documentation shows the correct authoring spelling; the fix is owned by the
> SDK-polish work on Plan 149 (`MOD-2b` / `RS1`).
> `tests/packs/test_author_docs_scenarios.py` pins the exact refusal
> (`actions/peaks.py`, `astrid.sdk.signals`, `deep_import`) so the fix is
> verifiable.
>
> Everything else in this guide installs and validates today.

## 2. A multi-input custom operator that survives a song swap

An operator is a **pure** action that takes Signals and emits a derived Signal.
Declare it under the pack-owned `operator` extension point — no core `shape`
change and no new capability kind:

```yaml
extensions:
  operator:
    operators:
      - name: acme_ops.swell
        version: "1"
        inputs: [primary, sidechain]
```

The declaration is what discovery reads. The implementation is ordinary pure
Python — **no I/O, no undeclared randomness**, and no Astrid import, so the pack
installs under the import policy without an exemption:

```python
def swell(primary, sidechain):
    """Duck ``primary`` by the sidechain, one output per primary sample."""
    return [round(p * (1.0 - s) + s, 6) for p, s in zip(primary, sidechain)]
```

Because an operator declares named inputs as **typed signal references**, a
creator composes it inside `shape` and never touches your implementation:

```yaml
shape:
  - {envelope: {attack: 2, release: 12}}
  - use: acme_ops.swell@1
    with: {tension: 0.4}
    inputs:
      sidechain: {signal: rhythm.energy_curve_v1, follow: occ:song#chorus}
```

Four properties follow, and all four hold without a core edit:

- **It survives a song swap.** Every input — primary or auxiliary — is a typed
  reference, so after a swap the auxiliary `sidechain` resolves to the *current*
  source, not a stale grid (`resolve_operator_inputs`). A followed signal the
  current source set does not carry is refused **by name**
  (`unresolved_operator_input`), never silently dropped.
- **Its code digest enters the projection key.** The host fills the digest from
  the pack-digest custody of *your* pack, so one changed byte of operator code,
  or one re-bound input, is a different key and an edited operator can never
  reuse a stale result.
- **Removing your pack never breaks a retry.** The evaluated output is frozen
  with each take; a **retry** replays the frozen resolution, while a
  **regenerate** resolves the project now and refuses your operator **by name**
  (`operator_not_installed`) when the pack is gone.
- **A name that needs I/O is not an operator.** If it needs I/O, a model or
  hidden state, it becomes an action with the same recompute rule.

## 3. A new pack-namespaced target

A target is data: a descriptor, a sampling spec, a lowering preset and an
observed-application report. Declare it under the pack-owned `target` extension
point:

```yaml
extensions:
  target:
    targets:
      - target: camrig.orbit@1
        sampling:
          cells: shots          # grouping is host data, not a core term
          reduction: center     # the target owns the reducer
        lowering:
          preset: scalar_per_frame
```

Rules the loader enforces for you:

- A target id is a **namespaced, versioned** reference (`<namespace>.<name>@<version>`).
  A bare name (`orbit`) is refused by name.
- The **target owns the reducer** (`mean`, `peak` or `center`) and the
  precision, so retargeting one signal from a Dial (`mean`) to your target
  (`center`) can never carry the wrong reduction — and no creator ever names one.
- Permitted lowering presets are `scalar_per_frame`, `scalar_per_group`,
  `constant_only` and `events_per_frame`, plus a `custom` escape hatch that
  requires a versioned pack reference.
- `sampling.cells` is required: the grouping is host data, so no preset carries a
  resource or pack identity.

Your target then appears **in agent discovery** with no new core adapter and no
closed kind list: `astrid.sdk.discover()` reports it under its pack namespace
beside its descriptor fields.

```python
import astrid.sdk as sdk

for record in sdk.discover().targets:
    if record["pack_id"] == "acme_camrig":
        print(record["target"], record["sampling"]["reduction"])
```

> **App UI is out of this lane.** The App inspector half — showing requested
> cues, effective spans, cost and the effective reducer from the same
> descriptor-driven discovery — is a separate, dependent step owned by the App
> workstream (`MOD-8` App half). It is **not** implemented or claimed here.

## Verify your own work

The focused proof reads your pack through the public path only:

```bash
python3 -m pytest -o addopts= -q tests/packs/test_author_docs_scenarios.py
```

It installs and discovers each fixture, asserts the target and operator appear
under their pack namespace, checks the operator's auxiliary input resolves to
the current source after a swap, retries a removed pack's frozen output while a
regenerate refuses by name, and checks the operator digest changes the
projection key. Removing a pack leaves prior takes and unrelated generation
untouched, because a take keeps the identity it was resolved under.

## Out-of-lane dependents

These are named and tracked, not silently skipped:

1. **Expose the authoring SDK to packs** — one name in `astrid/sdk/__init__.py`,
   owned by the Plan 149 SDK-polish work (`MOD-2b` / `RS1`). Until then a source
   pack cannot install (see scenario 1).
2. **App inspector** — the UI half of the pack-namespaced target (scenario 3).
3. **Live engine and real installed adapters** — `MOD-5`…`MOD-7`, `MOD-10`
   installed probes land after `149-RS1`; a feasibility demonstration is not
   completion.
4. **The rehearsal-video swap itself** — a live-engine step. The small
   independent constant-frame-rate **movement analyser** it uses is delivered and
   tested here: it admits CFR movement with **frame-index** time authority and
   refuses VFR, optical flow and MIDI **by name**, and it makes **no
   onset-accuracy claim**.

## See also

- [Creating Astrid Packs](creating-packs.md) — the manifest reference.
- [Pack contract](contract.md) — identity, placement and discovery.
- [Discovery for Agents](../guides/discovery-for-agents.md) — the agent surface.
- [Astrid Python SDK](../reference/sdk.md) — the public SDK entry points.
