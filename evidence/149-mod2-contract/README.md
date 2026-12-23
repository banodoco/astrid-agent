# Plan 149 · MOD-2 — candidate contract, comparison and extension-point confirmation

**Card:** MOD-2 "Specify the smallest transferable result and the authoring surface" ([tasks.md](https://github.com/banodoco/astrid-dev/blob/main/plans/149-composable-signals-and-modulation/tasks.md), route **S**, depends on MOD-1).
**Project:** Composable signals and modulation (Plan 149), Release 19 `open-h3` lane.
**Owner-decided scope:** D1–D3, 22 Dec 2026 ([inputs.md](https://github.com/banodoco/astrid-dev/blob/main/plans/149-composable-signals-and-modulation/inputs.md#owner-decisions)); immediate CPU-only prep authorised by owner ruling `astrid-dev#5678#issuecomment-7996478437` and Lead ruling `astrid-dev#5678#issuecomment-7996769077`.
**Read-only, `$0`, CPU-only:** dev evidence. Nothing here authorises a wire change, a schema edit, a release placement or a GPU run.

## What this increment delivers, and what it does not

MOD-2 is a route-`S` card. Its full deliverable is a **candidate contract revision** (`astrid.signal/candidate-1`, `binding_version: 2`) *and* the authoring SDK `astrid/sdk/signals.py`, published for `149-RS1` to accept or reject. This increment lands the **contract half**: the candidate specification, the storage comparison the plan requires before any choice, and an independent confirmation of the host-neutral extension points against the pinned code.

**Not in this increment (recorded, not dropped):**

- `astrid/sdk/signals.py` — the authoring envelope (`@signal(kind=, quantity=, time_authority=)`). Absent from the pinned checkout (`astrid/sdk/` has no `signals.py`); the plan assigns it to MOD-2. It is the remaining product half and is scoped for an `S`-route worker.
- `providers/reference_contract.py` (MOD-2 defines it; MOD-5 implements it) — also absent from the pinned checkout.
- The candidate pack fixtures and the pack proof (`tests/test_signal_sources.py`) belong to MOD-3.
- No `tasks.md` row is ticked by this artifact; MOD-2 is not complete.

## Contents

| File | What it is |
| --- | --- |
| [`contract.md`](contract.md) | Normative candidate specification: Signal, scalar samples and exact units, overrides, binding, target descriptor, capability negotiation and address-per-use, the host-neutral `operator`/`target` extension points, and the open-question table. Every claim cited; three fields marked `[MOD-2 proposes]`. |
| [`comparison.md`](comparison.md) | The plan's required side-by-side of **envelope + action-result handle** vs **envelope + typed curve asset**, across eight dimensions, using one constant-only reference, two Dials and one colour effect. No choice frozen; presented to `149-RS1`. |
| [`extension-points.md`](extension-points.md) | Independent, cited confirmation against `banodoco/astrid-agent` @ `6ad208bee` that a pack-owned pure `operator` and a pack-namespaced `target` are admissible with no new `generation.machine`-style branch, plus the remaining `[GAP]`s. |
| [`commands.txt`](commands.txt) | The read-only commands used to produce and verify this artifact. |

## Findings that `149-RS1` should see

1. **`needs new generation.mapping: no`** — confirmed against the pinned code. `_check_protocol` (`astrid/core/extensions/registry.py:527-575`) enforces only what each point's own protocol declares; its sole id-specific branch is `generation.machine` (`:535-539`). No `generation.mapping` token exists anywhere in the repo.
2. **`[GAP]` a pack cannot declare `operator`/`target` in `pack.yaml` today.** The extension-point route (point manifest + contribution) already admits both, but no top-level pack key exists (`astrid/core/pack/permissions.py:126-146`, `:285-289`; `validate.py:589-593`).
3. **`[GAP]` code-digest custody.** A contribution's digest covers only its manifest bytes (`astrid/core/extensions/model.py:603-604`); only `generation.machine` pins executable bytes (`registry.py:456-500`). The plan requires the operator digest to cover its **code** and enter the projection key — the one place the "no new branch" claim is at risk.
4. **Plan/table discrepancy.** `plan.md` calls the modulation operator "a pure action" while the MOD-2 card calls it "an extension point" — two different surfaces; RS1 should pin one.
5. **Row 6 (payload size)** in the comparison has no threshold anywhere in the plan, so it cannot be settled from plan text alone.

Companion artifacts on this branch: [`evidence/149-mod1-dependency-ledger/`](../149-mod1-dependency-ledger/ledger.md) (MOD-1) and [`evidence/149-t31-t34-resource-contract-probes/`](../149-t31-t34-resource-contract-probes/) (T31–T34).
