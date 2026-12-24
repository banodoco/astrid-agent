# Plan 151 `OH3-1` — one admission module and observed enforcement

**Repository** `banodoco/astrid-agent` · **branch** `task/151/OH3-1-admission` ·
**base** `cd19cfe55` (`release/19/plan-151`)

**Scope** Consolidate the duplicate `astrid-agent/packs/h3_av` admission copy, make the bans
observed rather than self-attested, and prove it with CPU-only contract fixtures. Zero writes to
`release/18/*`. No GPU, no browser, no ComfyUI, nothing installed, nothing rendered.

## The `C7` case, reproduced then caught

On the base revision the bans are **self-attested**. `scenarios-red.txt` runs the card's cases
against `cd19cfe55`; `pytest-red.txt` shows the proof module failing to import the enforcement
API at all.

| Case | Observed on the base `cd19cfe55` |
| --- | --- |
| `E14` empty footprint beside an observed transient `mutate -> restore` patch | admitted |
| `E14` empty footprint beside an observed persistent mutation | admitted |
| `C7` false `object_patch:` label on `optimized_attention_override` | admitted |
| `C7` truthful `optimized_attention_override` declaration | refused — no surface in the grammar names it |
| `E15` `double_block/*` beside `double_block/3` | admitted as non-overlapping |
| `E16` `blocks.3.attn` beside `blocks.3.attn.forward` | admitted as non-overlapping |
| `E18` two wrappers on one call, no declared order | admitted |
| `E19` forecasting wrapper beside an every-step consumer | refused by the schema (`may_skip_inner` unexpected), not by enforcement |
| `E25` two `share`s on intersecting rows | refused by the schema (`share` not a verb), not by enforcement |
| `E17`, `E20`, canonical `attention` resource, raw-node isolation | no such API — `3/16 scenarios behave as the card requires`, 4 symbols absent |

Docs: `scenarios-red.txt` (`3/16`, exit 1), `pytest-red.txt` (collection error:
`cannot import name 'enforcement_plan'`).

## What changed

| Path | Kind |
| --- | --- |
| `astrid/packs/h3_av/shared/contributions.py` | the single admission module — grammar, overlap, ledger, wrapper order, execution instrumentation |
| `astrid/packs/h3_av/extensions/points/provider.schema.json` | the generated copy: R18 canonical bytes plus this card's declared vocabulary |
| `tests/core/pack/test_admission_enforcement.py` | **new** — the card's proof, 46 cases |
| `tests/packs/h3_av/fixtures/canonical_provider.schema.json`, `…provenance.json` | **new** — R18's canonical schema (`release/18/main@0a9f98e5`, sha256 `002d2fee…`) with provenance |

The module no longer re-spells the write grammar in Python: the surface pattern and the declared
verbs (`exclusive`, `additive`, `chain`, `single`, `pull`, `share`) are read from the generated
point schema, so the vocabulary has one home and the schema is the thing proved against R18. It
owns: undeclared-mutating-capability refusal against the host's `job.observed_writes`, structured
wildcard/nesting overlap, one canonical `attention` resource (the override slot, block
replacements, `attn.forward` and the host's own setter), host-fixed wrapper order by resource
type, `may_skip_inner` refusal, raw-node isolation, the boundary core-function identity backstop,
`enforcement_plan()` and `execution_counters()`.

## What the tests prove

`pytest-green.txt`: `124 passed` (`test_admission_enforcement.py` alone: **46 passed**;
`collect-only.txt` lists the node ids). One case per plan requirement:

* `C7` — the empty-footprint self-attestation is refused in **both declaration orders**; the
  truthful override-slot name is admitted verbatim, a false `object_patch` label is refused, and
  a genuine collision is refused in either order.
* **Observed enforcement** (`E14`) — a transient `mutate -> restore` patch and a persistent
  mutation are both caught by write instrumentation, with the host's observation the only input;
  a declaration that reaches the observed rows stays admitted, so the ban is not blanket.
* **Structured overlap** (`E15`, `E16`) — `double_block/*` conflicts with `double_block/3` and
  `blocks.3.attn` with `blocks.3.attn.forward`, in both orders; disjoint blocks stay admissible.
* **One canonical `attention` resource** — the override slot, block replacements and `attn.forward`
  all resolve to `attention`; a `share` on the override slot claims the whole resource and two
  `share`s on intersecting rows are refused **before loading**, naming both controls and one
  remedy, in both declaration orders (`E25`).
* **Host-fixed wrapper order** (`E17`, `E18`, `E19`) — a rename does not move the order; two
  wrappers on one call with no declared order refuse; a forecasting wrapper beside an every-step
  consumer refuses; `may_skip_inner` requires a chain wrapper.
* **Fire counters** (`E20`) — a patch that installed but never ran reports zero fires with a
  named finding; every admitted write appears in `protected`.
* **Raw-node isolation and the identity backstop** — raw nodes are listed apart from the
  declarative resources, and a moved boundary core function is refused.
* **Consolidation** — the Agent's generated copy equals R18's canonical bytes plus exactly the
  declared vocabulary, and identical admission fixtures produce identical decisions through both
  schemas (the declared vocabulary is the only divergence).

## Commands

See `commands.txt`. `red-green-scenarios.py` is the red/green scenario list; run it from a
worktree holding the module under test.

## Remaining gaps

* `tests/packs/h3_av/test_size_contract.py::test_published_rows_and_snapshot_digest_are_unchanged`
  takes 106–114 s on this host (114 s on the base revision) and only tripped the 120 s
  `pytest-timeout` when two files ran in one session. Pre-existing host slowness, not a
  regression.
* Retiring the pack admission *path* in favour of `Steerable-Motion`'s generic module is
  R18/RS1-side, cross-repository work and was not widened into here; this card delivered the
  astrid-agent side with a proved, non-diverging generated copy.
* No existing assertion was loosened, skipped, xfailed or deleted.
