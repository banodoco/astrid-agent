# The one dependency ledger — `OH3-1` row

Kept by Plan 149 `MOD-1`; `plans/**` is read-only for this worker, so the row is recorded here
and in the PR body for the planner to fold in. Format: upstream artifact, exact revision,
passing or failing case, owning card, first consumer.

| Upstream artifact | Exact revision | Case | Owning card | Consumer |
| --- | --- | --- | --- | --- |
| `Steerable-Motion` `extensions/points/provider.schema.json` (canonical point schema; the Agent copy is generated from exactly these bytes) | `release/18/main@0a9f98e5d621be274ddefa69f405a929ee8fd4a9`, sha256 `002d2feebc7ac386dfe2be1f953afe5eb79eede7fd89c8b2e8ad10f4ec4ad89c` | **passing** — `test_both_schemas_admit_identical_canonical_fixtures`, `test_the_generated_agent_copy_is_the_canonical_bytes_plus_the_declared_vocabulary`, `test_the_declared_vocabulary_is_the_only_divergence` | R18 / `EX-13` (canonical schema generation) | `OH3-1` |

## Divergence this row closes

`inputs.md` records two diverging copies: `Steerable-Motion` **1,125 lines (`002d2fee`)** and
astrid-agent **1,068 lines (`e4248493`)**, where the Agent copy **lacks `occurrences`**. The Agent
copy is now the canonical bytes plus exactly this card's declared vocabulary
(`optimized_attention_override`, the two attention verbs `pull`/`share`, `may_skip_inner`) and the
canonical `occurrences`/`occurrence` definitions, proved byte for byte rather than asserted, so
extending the two copies can no longer double the work.

## Refusals retained, not absorbed

* `share` on a non-`attention` resource is refused rather than absorbed into another domain.
* A second `share` on intersecting rows is refused before loading, naming both controls and one remedy.
* `may_skip_inner` on a non-chain wrapper, and a forecasting wrapper beside an every-step consumer, are refused.
* An observation from outside the pass, or naming an absent contribution, is refused by name.
