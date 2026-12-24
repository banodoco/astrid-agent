# Plan 151 `OH3-1` — one admission module and observed enforcement

**Repository** `banodoco/astrid-agent` · **branch** `task/151/OH3-1` ·
**base** `a368effed` (`release/19/plan-151`, the RS1.2/RS1.5/RS1.8 merge), rebased from
`cd19cfe55`

**Scope** Consolidate the duplicate `astrid-agent/packs/h3_av` admission copy into one module,
make the bans observed rather than self-attested, and prove it with CPU-only fixtures. Zero
writes to `release/18/*`. No GPU, no browser, no ComfyUI, nothing installed, nothing rendered.

## The `C7` case, reproduced then caught

On the pre-RS1 base the bans are **self-attested**. `scenarios-red.txt` runs the card's cases
against `cd19cfe55`; `pytest-red.txt` is stage 1 of this PR — the proof module run before any
product code, failing to import the enforcement API at all.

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

Docs: `scenarios-red.txt` (`3/16`, exit 1), `pytest-red.txt` (`16 failed, 2 passed`).

## Rebase resolution — both intents kept

`release/19/plan-151` had moved to `a368effed`, which carries the RS1 review's findings
(`RS1.2` attention-resource spelling, `RS1.5` attention-algebra fixture, `RS1.8` reference
identity) on top of the earlier card work. This PR's consolidation is replayed onto it as one
commit:

| Conflict | Resolution |
| --- | --- |
| `astrid/packs/h3_av/shared/contributions.py` | **this card wins the shape**: the admission implementation moves out to `astrid/core/pack/provider_admission.py` and this file becomes the `h3_av.provider` adapter over it. RS1.2's canonical-resource reading travels with it — `_surface_parts`, `resource_of`, `_attention_rows`, `_competes`, the engine's tuple-repr `patch_replace` spelling and the host-fixed `RESOURCE_ORDER`. |
| `astrid/packs/h3_av/extensions/points/provider.schema.json` | **plan-151 wins**: the RS1-frozen generated copy, R18 canonical bytes plus exactly the declared vocabulary (`optimized_attention_override`, `pull`, `share`, `may_skip_inner`). The proof proves that derivation byte for byte, so the draft spelling (`attention:` surfaces, a third `redistribute` verb) is not re-added. |
| `tests/core/pack/test_admission_enforcement.py` | **add/add, both kept**: plan-151's merged RS1.2/RS1.5/RS1.8 suite in full, with this PR's own cases folded on top under their own names (`C7` orders, `E15`/`E16` overlap, `E25` shares, `E03` redistribution, the write journal, `E17` order, the identity backstop, the single grammar). |
| `evidence/oh3-1-admission-enforcement/*` | **this card's** bundle, with the captures regenerated on the rebased head. |

Three draft spellings from this PR were superseded by the RS1-frozen contract and the folded
cases assert the frozen one: rows are named by the block path that reaches them (`patch_replace:`
/ `forward_hook:`) rather than a `rows:a-b` scope; the two attention verbs are `pull` and `share`,
so a third redistribution verb is refused by name; and `attention` is a **resource**, not a
declarable surface — an author declares the writer they really install. Nothing else about the
card narrowed.

## What changed

| Path | Kind |
| --- | --- |
| `astrid/core/pack/provider_admission.py` | **new** — the single admission authority: write grammar bound from the point schema, structured overlap, declared-write ledger, canonical `attention` resource, host-fixed wrapper order, refusal vocabulary, the write journal and the enforcement projection |
| `astrid/packs/h3_av/shared/contributions.py` | the `h3_av.provider` **adapter** — binds `POINT_DIR`, re-publishes the admission surface, projects host extension facts. No admission copy remains here |
| `astrid/packs/h3_av/extensions/points/provider.schema.json` | the generated copy: R18 canonical bytes plus this card's declared vocabulary |
| `tests/core/pack/test_admission_enforcement.py` | the merged proof — **94 cases** |
| `tests/packs/h3_av/test_provider_contributions.py` | the reference-keyword guard now patches the one module (`provider_admission._local_schema`) |
| `tests/packs/h3_av/fixtures/canonical_provider.schema.json`, `…provenance.json` | R18's canonical schema (`release/18/main@0a9f98e5`, sha256 `002d2fee…`) with provenance |

The module no longer re-spells the write grammar in Python: the surface pattern and the declared
verbs are read from the generated point schema through `write_grammar()`, so the vocabulary has
one home and the schema is the thing proved against R18. It owns: undeclared-mutating-capability
refusal against the host's `job.observed_writes`, structured wildcard/nesting overlap, one
canonical `attention` resource (the override slot, block replacements, `attn.forward` and the
host's own setter), host-fixed wrapper order by resource type, `may_skip_inner` refusal, raw-node
isolation, the `ProtectedWrites` write journal, the boundary identity backstop,
`enforcement_plan()` and `execution_counters()`.

## What the tests prove

`pytest-green.txt`: **218 passed** across the four focused modules —
`test_admission_enforcement.py` (94), `test_attention_algebra_fixture.py` (RS1.5),
`test_reference_occurrence_registry.py` (RS1.8) and `test_provider_contributions.py` (78);
`collect-only.txt` lists the proof module's node ids.

* `C7` — the empty-footprint self-attestation is refused in **both declaration orders**; the
  truthful override-slot name is admitted verbatim, a false `object_patch` label is refused, and
  a genuine collision is refused in either order.
* **Observed enforcement** (`E14`) — a transient `mutate -> restore` patch and a persistent
  mutation are both caught by write instrumentation, with the host's observation the only input;
  a declaration that reaches the observed rows stays admitted, so the ban is not blanket.
* **Structured overlap** (`E15`, `E16`) — `double_block/*` conflicts with `double_block/3` and
  `blocks.3.attn` with `blocks.3.attn.forward`, in both orders; disjoint blocks stay admissible.
* **One canonical `attention` resource** — the override slot, block replacements and `attn.forward`
  all resolve to `attention`, including the engine's `('double_block', 3)` key spelling; a `share`
  on the override slot claims the whole resource and two `share`s on intersecting rows are refused
  **before loading**, naming both controls and one remedy, in both declaration orders (`E25`).
* **Host-fixed wrapper order** (`E17`, `E18`, `E19`) — a rename does not move the order; two
  wrappers on one call with no declared order refuse; a forecasting wrapper beside an every-step
  consumer refuses; `may_skip_inner` requires a chain wrapper.
* **Fire counters** (`E20`) — a patch that installed but never ran reports zero fires with a
  named finding; every admitted write appears in `protected`.
* **Raw-node isolation and the identity backstop** — raw nodes are listed apart from the
  declarative resources, and a moved boundary core function is refused, by fingerprint and by
  live object identity.
* **Consolidation** — the Agent's generated copy equals R18's canonical bytes plus exactly the
  declared vocabulary, identical admission fixtures produce identical decisions through both
  schemas, and the point schema's pattern and verbs are the module's, so the grammar cannot
  diverge.

## Commands

See `commands.txt`. `red-green-scenarios.py` is the red/green scenario list; run it from a
worktree holding the module under test.

## Remaining gaps

* The draft spellings this PR originally shipped — `attention:` surfaces, a `rows:a-b` scope and a
  third `redistribute` verb — were dropped in favour of the RS1-frozen contract, as the merge
  resolution above records. If RS1 later freezes row addresses, the folded `E25` cases move with
  it.
* `tests/packs/h3_av/test_size_contract.py::test_published_rows_and_snapshot_digest_are_unchanged`
  takes 106–114 s on this host (114 s on the base revision) and only tripped the 120 s
  `pytest-timeout` when two files ran in one session. Pre-existing host slowness, not a
  regression.
* Retiring the pack admission *path* in favour of `Steerable-Motion`'s generic module is
  R18/RS1-side, cross-repository work and was not widened into here; this card delivered the
  astrid-agent side with a proved, non-diverging generated copy.
* No existing assertion was loosened, skipped, xfailed or deleted.
