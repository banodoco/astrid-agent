# Plan 149 — pre-RS1 resource-contract probes (RS1 evidence-bar CPU half)

Proof receipt for the `149-RS1` evidence bar's CPU/contract half. This promotes
the four host-neutral resource-contract probes and the `T31–T34` cases from
disposable harnesses into their named home, `tests/core/pack/test_resource_contract.py`
(Plan 149 test inventory: *"The four resource-contract probes join MOD-2 and RS1
and are carried by a new `tests/core/pack/test_resource_contract.py`."*).

## Provenance

| | |
| --- | --- |
| Repository | `banodoco/astrid-agent` |
| Base commit | `af77c06532a97be3ab22e32aaf9a77272640ce5a` (head of `release/19/plan-149`) |
| Runtime pin | `759fa41ed83e8004abd610966379a6e942902c29` (`runtime.lock.json`) |
| Interpreter | CPython 3.12.3 |
| Dependencies | Python standard library only |
| Host | CPU only — no GPU, no live rendering, no network, no browser |
| Core edits | **zero** — one new test file, no product code, no schema, no `astrid/...` source |

## Command

```
python3 -m pytest -q tests/core/pack/test_resource_contract.py
```

## Result — 23 passed

```
23 passed, 1 warning in 2.44s
```

The warning is the harness's own (`PytestConfigWarning: Unknown config option:
timeout` — `pytest-timeout` is not installed on this host); the CI runner installs
it. No test is skipped, xfailed or deselected.

## What the module fixes as fixtures

| Probe | Test ids | Proves |
| --- | --- | --- |
| **`Wan` temporal grouping** | `test_rp1_*` | A non-H3 resource groups temporally with the grouping carried as **data** (`group_size`/`group_mode` in `parameters`); a bad grouping is refused **by name**. |
| **`H3-AudioRefine` `hold`** | `test_rp2_*` | Video and audio hold **independently**; holds combine by elementwise **`min`** (a hard zero stays zero); a partly covered tick rounds **toward protection**; a claim that would freeze two domains is refused **by name**. |
| **`BFSNodes` spatial mask** | `test_rp3_*` | A spatial mask is a **distinct kind** from a temporal hold and is refused **cleanly in v1**; an unregistered kind is refused by name. |
| **Invented third-party resource** | `test_rp4_*` | An unseen resource name **composes deterministically** (arrival-order invariant) and a conflicting second writer is **refused by name**. |
| **`T31` arbitration** | `test_t31_*` | Two writers over one span dispatch to a **named policy**, invariant under arrival order, never silent last-writer-wins; conflicting policies and an unregistered policy are refused by name. |
| **`T32` scheduled vs fired** | `test_t32_*` | A bound control on a skipped step is `scheduled=True fired=False observed.influence=none`; the stateless signal makes the skipped step equal a fired one. |
| **`T33` host frame map** | `test_t33_*` | A well-formed 1:1 map is accepted and sampled; a one-to-many and a many-to-one map are refused by name **before sampling** (`sampler.calls == 0`). |
| **`T34` composition** | `test_t34_*` | A target's **declared** composition applies in recorded order with effective values and target-owned reducers; a target with no declared composition refuses the stack by name. |
| **Host-neutrality** | `test_core_grammar_*`, `test_sample_wires_*` | The core grammar and sample wires carry **0** of 22 blocklisted H3/pack terms (whole-token match). |

## Limits — what this does not claim

- **Fixtures, not the installed engine.** These prove the host-neutral resource
  contract *can express* and *behaves as specified* for these cases. They do not
  exercise the installed production adapters (MOD-5/6/7/10), which stay strictly
  after `RS1`.
- **No product code, no schema.** Zero core wire-format edits: the core grammar
  here is the module's own generic expression of the contract, as the plan's
  "private harness" wording allows.
- **No GPU, GUI or rendering.** No live-capability, timing-accuracy or
  onset-alignment claim is made.
- **`T01–T18`, `T22`, `T23`** (the rest of the RS1 bar) are carried by
  `tests/core/pack/test_signal_contract.py`, the MOD-3 pool and the MOD-4
  timing/colour proofs; this module adds the resource-contract slice, not a
  replacement.

## Unverified

None. All 23 cases ran and passed on the recorded base.
