# Plan 149 — pre-RS1 resource-contract probes T31–T34

CPU contract probes for [Plan 149 *Composable signals and modulation*](https://github.com/banodoco/astrid-dev/blob/main/plans/149-composable-signals-and-modulation/tasks.md#pre-rs1-resource-contract-probes)
(tasks [T31–T34](https://github.com/banodoco/astrid-dev/blob/main/plans/149-composable-signals-and-modulation/tasks.md#149-rs1-evidence-bar-t01-t34)),
exercising the five decisions in the plan's [`## Pre-RS1 host-neutral resource
contract`](https://github.com/banodoco/astrid-dev/blob/main/plans/149-composable-signals-and-modulation/plan.md#pre-rs1-host-neutral-resource-contract). They run **before the wire freeze** and join the `149-RS1` evidence
bar alongside T01–T30.

## Provenance

| | |
| --- | --- |
| Repository | `banodoco/astrid-agent` |
| Base commit | `6756b836cde7e6232dbf7cd2649ec665939cc935` (head of `release/19/plan-149`) |
| Branch | `task/149/T31-T34` |
| Interpreter | CPython 3.12.3 |
| Dependencies | Python standard library only |
| Host | CPU only — no GPU, no live rendering, no network, no browser |
| Core edits | **zero** — new files only; no product code, no schema, no `astrid/...` source, no `astrid-dev` planning file touched |

## What these probes are

A resource requirement is a **stable, namespaced, versioned target ID** that
resolves through a **host-supplied plural footprint** and declared capabilities
— never a single hard-coded slot. Arbitration is **deterministic dispatch to a
named policy**; receipts separate `scheduled` from `fired` and `declared` from
`observed`; the host supplies the **frame map**; a target **declares** how its
independently bound parameters compose. Each probe is a self-contained,
deterministic CPU harness that names the refusal it covers rather than only
round-tripping a valid shape.

The **shared generic core** (between the `BEGIN/END shared generic core`
markers in each harness) is vendored **verbatim** into all four probes —
byte-identical (`sha256 ed994cc8a7e25b2bf9240f8f3dbc473a9492059d8f9d194a809d5f3760dcad96`)
and containing **none** of the host vocabulary (`sha256` of `CORE_GRAMMAR`
canonical JSON: `894460b9cea71f8d0524693083b2d79d13c1f6e27c92ca8042cba08ad468f3b9`,
identical in all four outputs). The core never names a concrete resource; the
adapter supplies the H3 vocabulary as data.

## Summary — one row per probe

| Probe | What it proves | Refusal under test | Exact observed result | State |
| --- | --- | --- | --- | --- |
| **T31** `t31/t31_arbitration.py` | Two attention writers over one span get **deterministic dispatch to a named policy** (arrival-order invariant), and a policy disagreement is **refused naming both writers and both policies**; a policy the host does not register is refused **by name**. Never silent last-writer-wins. | `conflicting_writers` (writers disagree on policy); `unknown_policy` (host does not register the policy) | `ARBITRATION: span=acme.attention@1 :: res:attention.temporal@[0,8) policy=elementwise.min order=['binding:b1', 'binding:b2'] value=0.2500` — arbitrated `0.2500` ≠ last-writer-wins `0.9000`; `REFUSAL: code=conflicting_writers … writers=[binding:b1, binding:b2] policies=[elementwise.min, sum_saturating]`; `REFUSAL: code=unknown_policy writer=binding:b9 policy=pack_alpha.squash@3` | **PASS** (CPU fixture) |
| **T32** `t32/t32_scheduled_not_fired.py` | A bound control on a step the engine **skips** is recorded `scheduled` and **not** `fired` (`may_skip_inner: true`) and claims **no influence**; a scheduling-derived receipt wrongly claims influence; the skipped step evaluates to the value a full run would produce (statelessness). | `may_skip_inner: true` — scheduled-but-skipped must not be reported as influence | `RECEIPT: step=s2 scheduled=True fired=False may_skip_inner=True declared.influence=scheduled observed.influence=none value=0.5000`; naive claim `applied` (wrong); `step=s2: skipped-run value=0.5000 fired-run value=0.5000 equal=True` | **PASS** (CPU fixture) |
| **T33** `t33/t33_frame_map.py` | A **one-to-many canvas-to-sampled frame map is refused by name before sampling** (sampler call count stays 0); a well-formed **one-to-one** map is accepted and sampled; a many-to-one map is refused by the same rule. | `frame_map_not_one_to_one` — one canvas frame mapping to many sampled frames | `ACCEPTED: map=host.canvas_to_sampled shape=1:1 canvas_frames=4 -> sampled=[0, 1, 2, 3]`; `REFUSAL: code=frame_map_not_one_to_one map=host.canvas_to_sampled canvas_frame=2 sampled=[2, 3]` with `sampler_calls=0 (refused before sampling)` | **PASS** (CPU fixture) |
| **T34** `t34/t34_stacked_composition.py` | A timed Dial stacked with Turbo applies the target's **declared composition** (`product` over `[axis_a, axis_b]`) in a **recorded order** with **effective values** and target-owned reducers; a target that declares **no** composition refuses the stack by name **before sampling**. | `composition_not_declared` — stacked bindings on a target with no declared combination | `COMPOSITION: target=acme.motion@1 op=product order=['axis_a', 'axis_b'] effective=1.0000` with `step axis=axis_a … reducer=mean in=0.5000 out=0.5000`, `step axis=axis_b … reducer=peak in=2.0000 out=1.0000`; `REFUSAL: code=composition_not_declared target=acme.motion_strict@1 params=[axis_a, axis_b]` with `sampler_calls=0 (refused before sampling)` | **PASS** (CPU fixture) |

## T31 — arbitration dispatch vs refusal

```
writers: binding:b1 policy=elementwise.min value=0.2500 ; binding:b2 policy=elementwise.min value=0.9000
ARBITRATION: span=acme.attention@1 :: res:attention.temporal@[0,8) policy=elementwise.min order=['binding:b1', 'binding:b2'] value=0.2500
  arrival [binding:b1,binding:b2] arbitrated=0.2500 last-writer-wins=0.9000 differ=True
  arrival [binding:b2,binding:b1] arbitrated=0.2500 last-writer-wins=0.2500 differ=False
  arbitrated invariant under arrival order: True ; last-writer-wins invariant: False

REFUSAL: code=conflicting_writers span=acme.attention@1 :: res:attention.temporal@[0,8) writers=[binding:b1, binding:b2] policies=[elementwise.min, sum_saturating]
  remedy=give every writer the same named policy, or bind a single writer

REFUSAL: code=unknown_policy writer=binding:b9 policy=pack_alpha.squash@3
```

The arbitrated value is invariant under the writers' arrival order while
last-writer-wins is not; the conflicting case is refused, naming both writers
**and** both policies; the unregistered policy is refused by name, never
defaulted or ignored. Target `acme.attention@1` resolves through a **plural**
footprint (`res:attention.temporal@[0,8)`, `res:attention.spatial@[0,1)`).

## T32 — scheduled, not fired, no influence

```
RECEIPT: step=s0 scheduled=True fired=True may_skip_inner=True declared.influence=scheduled observed.influence=applied value=0.0000
RECEIPT: step=s1 scheduled=True fired=True may_skip_inner=True declared.influence=scheduled observed.influence=applied value=0.5000
RECEIPT: step=s2 scheduled=True fired=False may_skip_inner=True declared.influence=scheduled observed.influence=none value=0.5000

naive claim for step=s2: observed.influence=applied (wrong)
correct claim for step=s2: observed.influence=none

for every row: fired == (observed.influence == 'applied'); not fired => observed.influence == 'none'  [holds]

step=s2: skipped-run value=0.5000 fired-run value=0.5000 equal=True
```

`declared` is separated from `observed`, `scheduled` from `fired`; the skipped
step claims no influence, and the stateless signal makes the skipped step's
value identical to the value a full run produces — no per-step call counting.

## T33 — one-to-many frame map refused by name

```
ACCEPTED: map=host.canvas_to_sampled shape=1:1 canvas_frames=4 -> sampled=[0, 1, 2, 3]
  coefficients=[0, 1, 2, 3] sampler_calls=4

REFUSAL: code=frame_map_not_one_to_one map=host.canvas_to_sampled canvas_frame=2 sampled=[2, 3]
  detail=map host.canvas_to_sampled: canvas frame 2 maps to 2 sampled frames [2, 3]
  remedy=supply a one-to-one canvas-to-sampled map (exactly one sampled frame per canvas frame)
  sampler_calls=0 (refused before sampling)

REFUSAL: code=frame_map_not_one_to_one map=host.canvas_to_sampled
  detail=map host.canvas_to_sampled: canvas frames 1 and 2 both map to sampled frame 1
  sampler_calls=0 (refused before sampling)
```

The refusal names the map (`host.canvas_to_sampled`) and the offending canvas
frame, and the sampler is never invoked (`sampler_calls=0`).

## T34 — declared composition, recorded order, effective values

```
adapter legend: {'dial': 'axis_a', 'turbo': 'axis_b'}

COMPOSITION: target=acme.motion@1 op=product order=['axis_a', 'axis_b'] effective=1.0000
  step axis=axis_a op=product reducer=mean in=0.5000 out=0.5000
  step axis=axis_b op=product reducer=peak in=2.0000 out=1.0000

REFUSAL: code=composition_not_declared target=acme.motion_strict@1 params=[axis_a, axis_b]
  detail=target acme.motion_strict@1 does not declare a composition for params ['axis_a', 'axis_b']
  remedy=bind one dynamic axis, or use a target that declares the combination
  sampler_calls=0 (refused before sampling)

ACCEPTED: target=acme.motion_strict@1 order=['axis_a'] effective=0.5000
```

The composition is applied in the declared order with each step's effective
value and the **target-owned** reducer (`mean`, `peak`); a single binding needs
no composition; a target that declares none refuses the stack by name before
sampling. The pack nouns (`dial`, `turbo`) live only in the adapter legend —
`axis_a`/`axis_b` are what the core sees.

## Host-neutrality — 0 H3 terms, node names or pack identities in the core wire format

Each harness serialises its **core grammar** and a complete **wire instance**
(requirement + receipt) and scans both for a blocklist of H3 node classes and
pack identities (`h3`, `openh3`, `h3av`, `minimax`, `hunyuan`, `kent`,
`kentskooking`, `steerable`, `lora`, `ref2va`, `refmod`, `contextsmashing`,
`bfsnodes`, `wan`, `wanvideo`, `comfy`, `comfyui`, `dial`, `turbo`, `ramp`),
matching whole tokens only. All four print:

```
host-neutrality [core grammar]: 34 core grammar terms scanned, 0 blocked-term hits []
host-neutrality [case A wire]: 34 core grammar terms scanned, 0 blocked-term hits []
```

So a host-neutral core wire format — one that names no H3 term, node or pack —
is possible: the invented third-party targets (`acme.attention@1`,
`acme.stepwise@1`, `acme.motion@1`, `acme.motion_strict@1`) exercise the same
core path the adapter uses, and the H3 vocabulary exists only as adapter data
(the plural footprint and the pack-noun legend), never in the core.

## Determinism and reproduction

Each harness runs its whole evaluation **twice** and asserts the two outputs are
byte-identical before printing (`determinism: two evaluations byte-identical`).
Re-running the recorded command reproduces `output.txt` byte-for-byte:

| Probe | Command (from the probe directory) | `exit` | `output.txt` sha256 |
| --- | --- | --- | --- |
| T31 | `python3 t31_arbitration.py` | 0 | `1c1ea52807f5308c09ad6616b368ac77f53c27845bb81e6a0699d49f58d60a3f` |
| T32 | `python3 t32_scheduled_not_fired.py` | 0 | `0e940278d85cbe56beb5dd32e44940915d7752ed4d21f51f23128b214cb2fe00` |
| T33 | `python3 t33_frame_map.py` | 0 | `b668403a4a60c35fa58af79ac8cfdd0643af38d5034cad6226250ab9e31634e2` |
| T34 | `python3 t34_stacked_composition.py` | 0 | `c62a4bed2075fa02bbac8914200101032cd0fca0cbe5bf0bc1191087dbacab51` |

Harness file hashes:

| File | sha256 |
| --- | --- |
| `t31/t31_arbitration.py` | `c48b536b3974790ad19b0d9a87fc9245338d959d31a67f514d8b78416def498e` |
| `t32/t32_scheduled_not_fired.py` | `082bf2702b731aa7b15e16f7dfeaa6f6bcc76821bd636db7649aef03dbfa6ad8` |
| `t33/t33_frame_map.py` | `a0e155876135856071831b17a669b37b1eb95f352b7d8afa62e1297476f8f762` |
| `t34/t34_stacked_composition.py` | `859feac967dff17ff7813e64810a7def041476c7ffad6ac247c93305b342db7f` |
| shared core block (in all four) | `ed994cc8a7e25b2bf9240f8f3dbc473a9492059d8f9d194a809d5f3760dcad96` |

Each probe directory holds `commands.txt` (the exact command) and `output.txt`
(the captured output).

## Limits — what these probes do not claim

- **Fixtures, not the installed engine.** These prove that the host-neutral
  resource contract *can express* and *behaves as specified* for the four cases,
  on disposable adapter fixtures. They do **not** exercise the installed
  production adapters (MOD-5, MOD-6, MOD-7, MOD-10), which stay strictly after
  RS1, nor the `MOD-2` SDK/`astrid.signal/candidate-1` wire candidate, which is
  Wave 2 and not yet landed at this base.
- **No product code, no schema.** Zero core wire-format edits were made; the
  core grammar here is the probes' own generic expression of the contract.
- **No GUI, GPU or rendering.** No live capability, timing-accuracy or
  onset-alignment claim is made.

## Unverified

None. All four probes ran and exited 0 with byte-identical re-run output; no row
is blocked.
